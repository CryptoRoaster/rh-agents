"""Turn already-fetched transactions into stored launches, trades and phases.

One transaction at a time, one store transaction per event. Every outcome is
counted in `IngestStats`, which is what the discovery metrics report: a
failed transaction skipped, a payload that is not the JSON-RPC shape, the
same event by its second carrier in one transaction, an event the store held
already (a replay or redelivery), an event of a known program this stage
does not decode, a decode error, a refusal, a launch, a duplicate launch, a
mint seen under another launch, a trade, an orphaned trade, a phase change and
a phase that would have moved backwards.

The request counters (`rpc_requests`, `http_requests`) count what the source
of the payloads spent. Offline ingestion of fixtures spends nothing and says
so: the counters stay zero because no request was made, not because none was
counted.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from src.solana.discovery import launchlab, meteora_dbc, pumpfun
from src.solana.discovery.common import AdapterRefusal, EventContext
from src.solana.discovery.models import (
    LaunchDetected,
    LaunchPhase,
    PhaseChanged,
    TradeObserved,
)
from src.solana.discovery.store import LaunchRecord, LaunchStore, StoreTransaction
from src.solana.layouts import LayoutError, decode_struct, known_event_name, layout_for
from src.solana.programs import (
    METEORA_DBC_PROGRAM,
    PROGRAMS,
    PUMP_FUN_PROGRAM,
    RAYDIUM_LAUNCHLAB_PROGRAM,
)
from src.solana.transactions import (
    EnvelopeKind,
    PayloadError,
    TransactionEnvelope,
    extract_events,
    from_get_transaction,
    from_logs_notification,
)

MINT_SEEN_IN_OTHER_LAUNCH = "MINT_SEEN_IN_OTHER_LAUNCH"
ENRICHED_FROM_REDELIVERY = "ENRICHED_FROM_REDELIVERY"
ENRICHMENT_CONFLICT = "ENRICHMENT_CONFLICT"
EVENT_FACTS_INVALID = "EVENT_FACTS_INVALID"
# Creation facts a richer delivery of the same event may add.
_ENRICHABLE = (
    "mint",
    "quote_mint",
    "token_program",
    "creator",
    "decimals",
    "supply_raw",
    "created_at",
)

_ADAPTERS = {
    PUMP_FUN_PROGRAM: pumpfun.decode,
    RAYDIUM_LAUNCHLAB_PROGRAM: launchlab.decode,
    METEORA_DBC_PROGRAM: meteora_dbc.decode,
}


@dataclass
class IngestStats:
    envelopes: int = 0
    payload_errors: int = 0
    failed_transactions_skipped: int = 0
    events_seen: int = 0
    # The same event by its second carrier (log line and self-CPI) in one transaction.
    carrier_echoes: int = 0
    # An event the store already held: a replay or a redelivery.
    duplicate_events: int = 0
    undecoded_events: Counter[str] = field(default_factory=Counter)
    # Events the pinned IDL names but discovery does not use, by "SOURCE:Name".
    ignored_events: Counter[str] = field(default_factory=Counter)
    decode_errors: Counter[str] = field(default_factory=Counter)
    refusals: Counter[str] = field(default_factory=Counter)
    log_flags: Counter[str] = field(default_factory=Counter)
    launches_new: int = 0
    launches_enriched: int = 0
    duplicate_launches: int = 0
    cross_launch_mints: int = 0
    trades_recorded: int = 0
    orphan_trades: int = 0
    phase_changes: int = 0
    phase_regressions_ignored: int = 0
    rpc_requests: int = 0
    http_requests: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            name: dict(sorted(value.items())) if isinstance(value, Counter) else value
            for name, value in vars(self).items()
        }


class DiscoveryIngest:
    def __init__(self, store: LaunchStore) -> None:
        self.store = store
        self.stats = IngestStats()

    async def ingest_payload(
        self,
        kind: EnvelopeKind,
        payload: Mapping[str, Any],
        *,
        received_at: datetime,
        is_fixture: bool,
    ) -> None:
        parse = (
            from_get_transaction if kind == EnvelopeKind.GET_TRANSACTION else from_logs_notification
        )
        try:
            envelope = parse(payload, received_at=received_at, is_fixture=is_fixture)
        except (PayloadError, TypeError, ValueError, OverflowError):
            # Untrusted provider JSON: any shape error is one counted payload
            # error, never an aborted run.
            self.stats.payload_errors += 1
            return
        await self.ingest(envelope)

    async def ingest(self, envelope: TransactionEnvelope) -> None:
        self.stats.envelopes += 1
        if envelope.failed:
            self.stats.failed_transactions_skipped += 1
            return
        extraction = extract_events(envelope)
        self.stats.log_flags.update(extraction.flags)
        carried: set[tuple[str, str]] = set()
        for raw in extraction.events:
            self.stats.events_seen += 1
            if (raw.program_id, raw.digest) in carried:
                self.stats.carrier_echoes += 1
                continue
            carried.add((raw.program_id, raw.digest))
            source = PROGRAMS[raw.program_id].source.value
            layout = layout_for(raw.program_id, raw.payload[:8])
            if layout is None:
                name = known_event_name(raw.program_id, raw.payload[:8])
                if name is not None:
                    self.stats.ignored_events[f"{source}:{name}"] += 1
                else:
                    self.stats.undecoded_events[source] += 1
                continue
            context = EventContext(envelope, raw, layout.name)
            try:
                decoded = _ADAPTERS[raw.program_id](
                    decode_struct(layout.struct, raw.payload[8:]), context
                )
            except LayoutError:
                self.stats.decode_errors[source] += 1
                continue
            except AdapterRefusal as refusal:
                self.stats.refusals[refusal.code] += 1
                continue
            except ValidationError:
                self.stats.refusals[EVENT_FACTS_INVALID] += 1
                continue
            if decoded is None:  # pragma: no cover - every listed layout has an adapter case
                self.stats.undecoded_events[source] += 1
                continue
            async with self.store.transaction() as transaction:
                if isinstance(decoded, LaunchDetected):
                    await self._launch(transaction, decoded, envelope)
                    continue
                # A trade or phase is bound to its launch before its event is
                # marked as seen: one that arrives before its creation stays
                # unrecorded, so a redelivery after the creation still binds.
                record = await self._bound(transaction, decoded)
                if record is None:
                    if isinstance(decoded, TradeObserved):
                        self.stats.orphan_trades += 1
                    else:
                        self.stats.refusals["PHASE_FOR_UNKNOWN_LAUNCH"] += 1
                    continue
                if not await transaction.record_event(decoded.evidence, decoded.network):
                    self.stats.duplicate_events += 1
                    continue
                if isinstance(decoded, TradeObserved):
                    await self._trade(transaction, record, decoded)
                else:
                    await self._phase(transaction, record, decoded)

    async def _launch(
        self, transaction: StoreTransaction, launch: LaunchDetected, envelope: TransactionEnvelope
    ) -> None:
        if not await transaction.record_event(launch.evidence, launch.network):
            self.stats.duplicate_events += 1
            # The same event again, possibly in a richer shape (a full
            # transaction after a logs-only notification): fill what was UNKNOWN.
            existing = await transaction.launch(launch.network, launch.source, launch.curve_account)
            if existing is not None:
                await self._enrich(transaction, existing, launch)
            return
        record = LaunchRecord(
            id=uuid4(),
            network=launch.network,
            source=launch.source,
            curve_kind=launch.curve_kind,
            curve_account=launch.curve_account,
            mint=launch.mint,
            quote_mint=launch.quote_mint,
            creator=launch.creator,
            token_program=launch.token_program,
            name=launch.name,
            symbol=launch.symbol,
            uri=launch.uri,
            decimals=launch.decimals,
            supply_raw=launch.supply_raw,
            created_at=launch.created_at,
            created_at_basis=launch.created_at_basis,
            first_detected_at=envelope.received_at,
            first_signature=envelope.signature,
            phase=launch.phase,
            price=launch.price,
            liquidity_quote_raw=launch.liquidity_quote_raw,
            latest_slot=envelope.slot,
            latest_evidence_at=launch.evidence.evidence_at,
            latest_evidence_basis=launch.evidence.evidence_basis,
            missing_at_detection=launch.missing,
            flags=launch.flags,
            is_fixture=launch.evidence.is_fixture,
        )
        if launch.mint is not None and await transaction.other_launches_with_mint(
            launch.network, launch.mint, record.id
        ):
            self.stats.cross_launch_mints += 1
            record = record.model_copy(update={"flags": (*record.flags, MINT_SEEN_IN_OTHER_LAUNCH)})
        if not await transaction.add_launch(record):
            self.stats.duplicate_launches += 1
            return
        self.stats.launches_new += 1

    async def _enrich(
        self, transaction: StoreTransaction, record: LaunchRecord, launch: LaunchDetected
    ) -> None:
        """Fill a stored launch's UNKNOWN facts from a redelivery of its own event.

        Only `None` is ever filled; a known value is never replaced. A
        redelivery that states a different known value is flagged, not applied.
        """
        changes: dict[str, object] = {}
        flags = list(record.flags)
        for name in _ENRICHABLE:
            stored, offered = getattr(record, name), getattr(launch, name)
            if offered is None:
                continue
            if stored is None:
                changes[name] = offered
            elif stored != offered and ENRICHMENT_CONFLICT not in flags:
                flags.append(ENRICHMENT_CONFLICT)
        if "created_at" in changes:
            changes["created_at_basis"] = launch.created_at_basis
        if not changes:
            if flags != list(record.flags):
                await transaction.update_launch(record.model_copy(update={"flags": tuple(flags)}))
            return
        if "mint" in changes:
            flags = [flag for flag in flags if not flag.startswith("MINT_UNRESOLVED")]
            if await transaction.other_launches_with_mint(
                record.network, str(changes["mint"]), record.id
            ):
                self.stats.cross_launch_mints += 1
                flags.append(MINT_SEEN_IN_OTHER_LAUNCH)
        if "quote_mint" in changes:
            flags = [flag for flag in flags if not flag.startswith("QUOTE_MINT_UNRESOLVED")]
        flags.append(ENRICHED_FROM_REDELIVERY)
        changes["flags"] = tuple(dict.fromkeys(flags))
        self.stats.launches_enriched += 1
        await transaction.update_launch(record.model_copy(update=changes))

    async def _bound(
        self, transaction: StoreTransaction, item: TradeObserved | PhaseChanged
    ) -> LaunchRecord | None:
        if item.curve_account is not None:
            return await transaction.launch(item.network, item.source, item.curve_account)
        assert item.mint is not None  # a trade names its curve or its mint
        matches = await transaction.launches_by_mint(item.network, item.source, item.mint)
        # A mint under two launches of one source binds to neither: a guess
        # would credit one launch with another's trading.
        return matches[0] if len(matches) == 1 else None

    def _advanced(self, record: LaunchRecord, phase: LaunchPhase | None) -> LaunchRecord:
        if phase is None or phase == record.phase:
            return record
        if phase.rank < record.phase.rank:
            self.stats.phase_regressions_ignored += 1
            return record
        self.stats.phase_changes += 1
        return record.model_copy(update={"phase": phase})

    async def _trade(
        self, transaction: StoreTransaction, record: LaunchRecord, trade: TradeObserved
    ) -> None:
        trade = trade.model_copy(
            update={"curve_account": record.curve_account, "mint": trade.mint or record.mint}
        )
        await transaction.add_trade(record.id, trade)
        self.stats.trades_recorded += 1
        updated = self._advanced(record, trade.phase)
        if trade.evidence.slot >= record.latest_slot:
            changes: dict[str, object] = {
                "latest_slot": trade.evidence.slot,
                "latest_evidence_at": trade.evidence.evidence_at,
                "latest_evidence_basis": trade.evidence.evidence_basis,
            }
            if trade.price is not None:
                changes["price"] = trade.price
            if trade.liquidity_quote_raw is not None:
                changes["liquidity_quote_raw"] = trade.liquidity_quote_raw
            updated = updated.model_copy(update=changes)
        if updated != record:
            await transaction.update_launch(updated)

    async def _phase(
        self, transaction: StoreTransaction, record: LaunchRecord, change: PhaseChanged
    ) -> None:
        updated = self._advanced(record, change.phase)
        if updated != record:
            await transaction.update_launch(updated)


__all__ = [
    "ENRICHED_FROM_REDELIVERY",
    "ENRICHMENT_CONFLICT",
    "EVENT_FACTS_INVALID",
    "MINT_SEEN_IN_OTHER_LAUNCH",
    "DiscoveryIngest",
    "IngestStats",
]
