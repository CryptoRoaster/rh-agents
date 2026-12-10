"""Incremental, budgeted wallet analysis over a provider port. No provider client here.

A run takes a bounded list of wallets (primary creators) and, per wallet:

1. reads what the memory already holds (checkpoint, listed signatures,
   cached transactions) and only asks for what is new or missing:
   newer signatures (`until` the newest known), older ones (`before` the oldest
   read) while the profile allows pages, and known gaps;
2. decodes up to the profile's number of listed transactions — from the
   **global transaction cache** when any wallet's analysis already fetched
   them (one fetch per transaction, never one per wallet);
3. records each decoded transaction as on-chain evidence and the wallet
   relations it proves as edges (`decoder.wallet_edges`);
4. updates the checkpoint in the same transaction as the data, so a restart
   continues where it stopped (idempotent: every row has a deterministic key);
5. follows at most `max_funders_followed` funders one hop (never recursively),
   skipping services, potential hubs and non-system accounts.

Every provider request passes `BudgetedPort`: reserved in the shared ledger
before it is sent, settled after. A refusal (budget, approval, clock) stops
the run cleanly: the wallet is marked ANALYSIS_BUDGET_EXHAUSTED and every
wallet not reached is reported as such — nothing is silently skipped. No
retry loop exists: a failing wallet counts an attempt (consecutive failures;
a successful pass resets the count); after the profile's attempts it is not
asked again. A transaction that cannot be decoded is marked as such and not
fetched again; the history stays PARTIAL. There is exactly one provider port
per run: no fallback to another provider.

Real and fixture data never steer each other: a run only touches wallets,
checkpoints, listed signatures and cached transactions of its own kind, and
a real run ignores synthetic service labels.
"""

import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.providerbudget.ledger import BudgetRefused, Consumer, SharedBudget
from src.solana.wallets.address import AddressKind, canonical
from src.solana.wallets.decoder import (
    DECODER_VERSION,
    STRONG,
    SYSTEM_PROGRAM,
    DecodedTransaction,
    DecodeError,
    decode,
    wallet_edges,
)
from src.solana.wallets.history import (
    EXPECTED,
    RESERVED,
    AnalysisProfile,
    Coverage,
    HistoryError,
    SignatureInfo,
    choose_transactions,
    coverage_of,
    parse_page,
)
from src.solana.wallets.rules import CHAIN, EvidenceType, Finality, Relation, canonical_json, digest
from src.solana.wallets.sql import (
    analysis_checkpoints,
    analysis_queue,
    analysis_runs,
    edges,
    provider_calls,
    tx_cache,
    wallet_signatures,
    wallets,
)
from src.solana.wallets.store import (
    EdgeSpec,
    EvidenceSpec,
    SourceSpec,
    account_kind,
    add_edge,
    add_evidence,
    ensure_source,
    insert_ignore,
    service_addresses,
)

MAX_WINDOWS: Final = 50  # page reads kept per checkpoint (most recent)
HUB_FAN_OUT: Final = 100  # a funder with more outgoing value edges is a potential hub
EVIDENCE_TRANSFERS: Final = 20  # transfers kept in one evidence row's content (at most)
EVIDENCE_BYTES: Final = 3_500  # below the store's 4096-byte content bound, with room
MAX_GAPS: Final = 20  # known gaps kept per checkpoint; beyond, the two newest merge
VALUE_RELATIONS: Final = (
    Relation.FUNDING_PROVEN.value,
    Relation.SOL_TRANSFER.value,
    Relation.TOKEN_TRANSFER.value,
)


class ProviderUnavailable(RuntimeError):
    """The provider did not answer usably; the wallet counts an attempt."""


class ProviderPort(Protocol):
    async def signatures(
        self, address: str, *, before: str | None, until: str | None, limit: int
    ) -> object: ...

    async def transaction(self, signature: str, *, commitment: str) -> Mapping[str, Any] | None: ...

    async def multiple_accounts(self, addresses: Sequence[str]) -> Sequence[object]: ...


@dataclass
class CallRecord:
    address: str | None
    method: str
    reservation_id: UUID | None
    reserved: int
    expected: int
    outcome: str
    at: datetime
    counted: bool = False  # already added into its wallet's checkpoint


class BudgetedPort:
    """The only way an analysis reaches a provider: reserve, send, settle."""

    def __init__(
        self,
        port: ProviderPort,
        budget: SharedBudget,
        *,
        approval_id: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.port, self.budget, self.approval_id, self._clock = port, budget, approval_id, clock
        self.calls: list[CallRecord] = []

    async def _call(
        self, method: str, address: str | None, send: Callable[[], Awaitable[Any]]
    ) -> Any:
        reservation = await self.budget.reserve(
            consumer=Consumer.WALLET_INTEL,
            approval_id=self.approval_id,
            method=method,
            reserved=RESERVED[method],
            expected=EXPECTED[method],
            wallet=address,
        )
        try:
            answer = await send()
        except Exception as error:  # sent (or maybe sent): its credits stay counted
            # Recorded first: the run's audit holds the request even if settling fails.
            self._record(address, method, reservation.id, "PROVIDER_ERROR")
            await self.budget.settle(reservation.id, sent=True, outcome="PROVIDER_ERROR")
            raise ProviderUnavailable(f"{method} failed: {type(error).__name__}") from None
        self._record(address, method, reservation.id, "OK")
        await self.budget.settle(reservation.id, sent=True, outcome="OK")
        return answer

    def _record(self, address: str | None, method: str, reservation: UUID, outcome: str) -> None:
        self.calls.append(
            CallRecord(
                address=address,
                method=method,
                reservation_id=reservation,
                reserved=RESERVED[method],
                expected=EXPECTED[method],
                outcome=outcome,
                at=self._clock(),
            )
        )

    async def signatures(
        self, address: str, *, before: str | None, until: str | None, limit: int
    ) -> object:
        return await self._call(
            "getSignaturesForAddress",
            address,
            lambda: self.port.signatures(address, before=before, until=until, limit=limit),
        )

    async def transaction(
        self, signature: str, address: str, *, commitment: str
    ) -> Mapping[str, Any] | None:
        result: Mapping[str, Any] | None = await self._call(
            "getTransaction",
            address,
            lambda: self.port.transaction(signature, commitment=commitment),
        )
        return result

    async def multiple_accounts(self, addresses: Sequence[str], address: str) -> Sequence[object]:
        result: Sequence[object] = await self._call(
            "getMultipleAccounts", address, lambda: self.port.multiple_accounts(addresses)
        )
        return result


@dataclass
class WalletResult:
    address: str
    hop: int
    coverage: str
    new_signatures: int = 0
    transactions_fetched: int = 0
    cache_hits: int = 0
    edges_added: int = 0
    pending: int = 0
    skipped_reason: str | None = None
    error: str | None = None
    budget_stopped: str | None = None
    interrupted: str | None = None  # the run stopped while this wallet was open
    undecodable: int = 0
    pages_read: int = 0


@dataclass
class RunReport:
    run_id: UUID
    profile: str
    approval_id: str
    planned: list[str]
    results: list[WalletResult] = field(default_factory=list)
    not_reached: list[str] = field(default_factory=list)
    stop_reason: str | None = None

    def summary(self) -> dict[str, Any]:
        coverage: dict[str, int] = {}
        for item in self.results:
            coverage[item.coverage] = coverage.get(item.coverage, 0) + 1
        return {
            "planned": len(self.planned),
            "analysed": len(self.results),
            "not_reached": len(self.not_reached),
            "coverage": dict(sorted(coverage.items())),
            "transactions_fetched": sum(item.transactions_fetched for item in self.results),
            "cache_hits": sum(item.cache_hits for item in self.results),
            "edges_added": sum(item.edges_added for item in self.results),
            "stop_reason": self.stop_reason,
        }


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class WalletAnalyzer:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        port: BudgetedPort,
        *,
        profile: AnalysisProfile,
        source: SourceSpec,
        ledger_id: UUID | None,
        finality: Finality = Finality.FINALIZED,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        duration_seconds: int | None = None,
    ) -> None:
        if not profile.enabled:
            raise ValueError(f"Profile {profile.name} is not enabled")
        if finality.value not in STRONG:
            raise ValueError("Funding evidence needs confirmed or finalized transactions")
        self.sessions, self.port, self.profile, self.source = sessions, port, profile, source
        self.ledger_id, self.finality = ledger_id, finality
        self._clock, self._monotonic = clock, monotonic
        limit = min(profile.max_duration_seconds, duration_seconds or profile.max_duration_seconds)
        self._duration = limit
        self._deadline = 0.0

    def _now(self) -> datetime:
        return self._clock()

    def _check_time(self) -> None:
        if self._monotonic() >= self._deadline:
            raise _Stop("TIME_LIMIT")

    # -- run -----------------------------------------------------------------

    async def run(self, addresses: Sequence[str], *, queue_batch: UUID | None = None) -> RunReport:
        wanted = list(dict.fromkeys(canonical(item) for item in addresses))
        planned = wanted[: self.profile.max_primary_wallets]
        report = RunReport(
            run_id=uuid4(),
            profile=self.profile.name,
            approval_id=self.port.approval_id,
            planned=planned,
            not_reached=wanted[self.profile.max_primary_wallets :],
        )
        now = self._now()
        try:
            await self._open_run(report, now)
        except IntegrityError:  # a concurrent run took the approval first
            raise BudgetRefused("APPROVAL_ALREADY_USED_IN_THIS_MEMORY") from None
        self._deadline = self._monotonic() + self._duration
        try:
            for index, address in enumerate(planned):
                if report.stop_reason is not None:
                    report.not_reached.extend(planned[index:])
                    break
                result = await self._wallet(address, hop=0, report=report)
                report.results.append(result)
                if (
                    report.stop_reason is None
                    and self.profile.max_hops >= 1
                    and not result.skipped_reason
                ):
                    for funder in await self._funders(address, report):
                        if report.stop_reason is not None:
                            break
                        report.results.append(await self._wallet(funder, hop=1, report=report))
        except Exception as error:
            # Unexpected: the run is recorded as FAILED with every call it made,
            # then the error is raised (fail closed, never silently continued).
            done = {item.address for item in report.results}
            report.not_reached.extend(item for item in planned if item not in done)
            report.stop_reason = f"ERROR:{type(error).__name__}"
            await self._finish(report, queue_batch, failed=True)
            raise
        await self._finish(report, queue_batch)
        return report

    async def _open_run(self, report: RunReport, now: datetime) -> None:
        async with self.sessions.begin() as session:
            used = (
                await session.execute(
                    select(func.count())
                    .select_from(analysis_runs)
                    .where(analysis_runs.c.approval_id == self.port.approval_id)
                )
            ).scalar_one()
            if used:  # a second, local guard: one approval, one run, in this memory
                raise BudgetRefused("APPROVAL_ALREADY_USED_IN_THIS_MEMORY")
            await ensure_source(session, self.source, now)
            await session.execute(
                analysis_runs.insert().values(
                    run_id=report.run_id,
                    profile=self.profile.name,
                    approval_id=self.port.approval_id,
                    ledger_id=self.ledger_id,
                    started_at=now,
                    status="RUNNING",
                    summary={},
                    is_fixture=self.source.is_fixture,
                )
            )

    async def _finish(
        self, report: RunReport, queue_batch: UUID | None, *, failed: bool = False
    ) -> None:
        now = self._now()
        async with self.sessions.begin() as session:
            for call in self.port.calls:
                await session.execute(
                    provider_calls.insert().values(
                        id=uuid4(),
                        run_id=report.run_id,
                        address=call.address,
                        method=call.method,
                        reservation_id=call.reservation_id,
                        reserved=call.reserved,
                        expected=call.expected,
                        outcome=call.outcome,
                        at=call.at,
                        is_fixture=self.source.is_fixture,
                    )
                )
            self.port.calls.clear()
            await session.execute(
                update(analysis_runs)
                .where(analysis_runs.c.run_id == report.run_id)
                .values(
                    finished_at=now,
                    status="FAILED" if failed else "STOPPED" if report.stop_reason else "FINISHED",
                    stop_reason=report.stop_reason,
                    summary=report.summary(),
                )
            )
            if queue_batch is not None:
                for item in report.results:
                    if item.hop != 0:
                        continue
                    state, note = _queue_outcome(item)
                    await _queue_state(session, queue_batch, item.address, state, note, now)
                for address in report.not_reached:
                    note = f"NOT_REACHED: {report.stop_reason or 'PROFILE_LIMIT'}"
                    await _queue_state(session, queue_batch, address, "QUEUED", note, now)
        # One approval, one run: the ledger's approval is consumed here, so no
        # other memory can spend its remainder. An approval the ledger already
        # ended (expired, revoked) stays as it is.
        try:
            await self.port.budget.finish(
                self.port.approval_id, actor=f"wallet-analysis:{report.run_id}"
            )
        except BudgetRefused:
            pass
        except Exception:
            if not failed:
                raise
            # A failed run raises its own error; the ledger then keeps the
            # approval until it expires (its caps still bind).

    # -- one wallet ----------------------------------------------------------

    async def _wallet(self, address: str, *, hop: int, report: RunReport) -> WalletResult:
        pages = (
            self.profile.max_signature_pages
            if hop == 0
            else self.profile.max_funder_signature_pages
        )
        tx_limit = (
            self.profile.max_transactions_per_wallet
            if hop == 0
            else self.profile.max_funder_transactions
        )
        result = WalletResult(address=address, hop=hop, coverage=Coverage.ANALYSIS_PENDING.value)
        async with self.sessions() as session:
            kind = await account_kind(session, address)
            checkpoint = await _checkpoint(session, address)
            registered = (
                await session.execute(
                    select(wallets.c.is_fixture).where(
                        wallets.c.chain == CHAIN, wallets.c.address == address
                    )
                )
            ).scalar_one_or_none()
        if kind is not AddressKind.SIGNING_KEY:
            result.skipped_reason = f"NOT_A_SIGNING_KEY:{kind.value}"
            return result
        mine = self.source.is_fixture
        if (registered is not None and bool(registered) != mine) or (
            checkpoint is not None and bool(checkpoint["is_fixture"]) != mine
        ):
            # A synthetic run never writes into a real wallet's analysis, nor
            # a real run into a synthetic one.
            result.skipped_reason = "FIXTURE_REAL_MISMATCH"
            return result
        if (
            checkpoint is not None
            and checkpoint["error"]
            and checkpoint["attempts"] >= self.profile.max_attempts_per_wallet
        ):
            result.skipped_reason = "ATTEMPTS_USED"
            result.coverage = checkpoint["coverage"]  # what was read stays what it was
            return result
        state = checkpoint or _fresh(
            address, self.profile.name, hop, self._now(), self.source.is_fixture
        )
        state["profile"], state["error"] = self.profile.name, None
        try:
            await self._history(address, state, pages, result)
            await self._transactions(address, state, tx_limit, result)
        except BudgetRefused as refused:
            result.budget_stopped = refused.code
            report.stop_reason = f"BUDGET:{refused.code}"
        except _Stop as stop:
            result.interrupted = stop.reason
            report.stop_reason = stop.reason
        except (ProviderUnavailable, HistoryError) as error:
            result.error = str(error)[:120]
            state["error"] = result.error
            state["attempts"] += 1  # consecutive failures
        else:
            state["attempts"] = 0  # a clean pass: earlier failures no longer count
        await self._save(address, state, result)
        return result

    async def _history(
        self, address: str, state: dict[str, Any], pages: int, result: WalletResult
    ) -> None:
        limit = self.profile.page_size
        used = 0
        # Toward the start first: where a wallet's funding came from is what a
        # page budget is for. Newer signatures are checked once the start is
        # reached, or when the profile allows more than one page.
        # With a single page, known gaps are filled before the next newer
        # check (which could open another gap), so they cannot starve.
        check_newer = (state["reached_start"] and (pages > 1 or not state["gaps"])) or (
            state["newest_signature"] is not None and pages > 1
        )
        if check_newer and used < pages:
            self._check_time()
            known = state["newest_signature"]  # None: an empty history, asked again
            page = parse_page(
                await self.port.signatures(address, before=None, until=known, limit=limit),
                limit=limit,
            )
            used += 1
            result.new_signatures += await self._store_page(address, page, state)
            if page:
                if known is None:
                    # The history was empty and now is not: read like a first page.
                    state["oldest_signature"], state["oldest_slot"] = (
                        page[-1].signature,
                        page[-1].slot,
                    )
                    state["reached_start"] = len(page) < limit
                elif len(page) == limit:  # more newer ones than one page: a known gap
                    _add_gap(state, {"before": page[-1].signature, "until": known})
                state["newest_signature"], state["newest_slot"] = page[0].signature, page[0].slot
            _window(state, "newer", None, page)
            result.pages_read += 1
        while used < pages and not state["reached_start"]:
            self._check_time()
            page = parse_page(
                await self.port.signatures(
                    address, before=state["oldest_signature"], until=None, limit=limit
                ),
                limit=limit,
            )
            used += 1
            result.new_signatures += await self._store_page(address, page, state)
            if page:
                if state["newest_signature"] is None:
                    state["newest_signature"], state["newest_slot"] = (
                        page[0].signature,
                        page[0].slot,
                    )
                state["oldest_signature"], state["oldest_slot"] = page[-1].signature, page[-1].slot
            if len(page) < limit:
                state["reached_start"] = True
            _window(state, "older", state["oldest_signature"], page)
            result.pages_read += 1
        while used < pages and state["gaps"]:
            self._check_time()
            gap = state["gaps"][0]
            page = parse_page(
                await self.port.signatures(
                    address, before=gap["before"], until=gap["until"], limit=limit
                ),
                limit=limit,
            )
            used += 1
            result.new_signatures += await self._store_page(address, page, state)
            if len(page) < limit:
                state["gaps"].pop(0)
            else:
                gap["before"] = page[-1].signature
            _window(state, "gap", gap["before"], page)
            result.pages_read += 1

    async def _store_page(
        self, address: str, page: Sequence[SignatureInfo], state: dict[str, Any]
    ) -> int:
        now = self._now()
        added = 0
        async with self.sessions.begin() as session:
            for item in page:
                added += await insert_ignore(
                    session,
                    wallet_signatures,
                    {
                        "chain": CHAIN,
                        "address": address,
                        "signature": item.signature,
                        "slot": item.slot,
                        "block_time": item.block_time,
                        "failed": item.failed,
                        "confirmation": item.confirmation,
                        "seen_at": now,
                        # A failed transaction moved nothing: nothing to fetch for it.
                        "processed_at": now if item.failed else None,
                        "is_fixture": self.source.is_fixture,
                    },
                    ["chain", "address", "signature"],
                )
        state["signatures_seen"] += added
        return added

    async def _transactions(
        self, address: str, state: dict[str, Any], limit: int, result: WalletResult
    ) -> None:
        async with self.sessions() as session:
            open_rows = (
                await session.execute(
                    select(wallet_signatures).where(
                        wallet_signatures.c.chain == CHAIN,
                        wallet_signatures.c.address == address,
                        wallet_signatures.c.processed_at.is_(None),
                        wallet_signatures.c.is_fixture.is_(self.source.is_fixture),
                    )
                )
            ).all()
        listed = [
            SignatureInfo(
                row.signature, int(row.slot), row.block_time, row.failed, row.confirmation
            )
            for row in open_rows
        ]
        for signature in choose_transactions(listed, limit):
            decoded = await self._cached(signature)
            if decoded is not None:
                result.cache_hits += 1
                state["cache_hits"] += 1
            else:
                self._check_time()
                raw = await self.port.transaction(
                    signature, address, commitment=self.finality.value.lower()
                )
                result.transactions_fetched += 1
                state["transactions_fetched"] += 1
                if raw is None:
                    continue  # not found at this commitment: stays pending
                try:
                    decoded = await self._remember(raw, signature)
                except DecodeError as error:
                    # This one transaction is set aside (never fetched again);
                    # the wallet's analysis goes on and its history stays PARTIAL.
                    await self._undecodable(address, signature, str(error))
                    result.undecodable += 1
                    continue
            result.edges_added += await self._apply(address, decoded)

    async def _cached(self, signature: str) -> DecodedTransaction | None:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(tx_cache.c.finality, tx_cache.c.decoded).where(
                        tx_cache.c.chain == CHAIN,
                        tx_cache.c.signature == signature,
                        tx_cache.c.decoder_version == DECODER_VERSION,
                        tx_cache.c.finality.in_(sorted(STRONG)),
                        tx_cache.c.is_fixture.is_(self.source.is_fixture),
                    )
                )
            ).all()
        if not rows:
            return None
        best = max(rows, key=lambda row: row.finality == "FINALIZED")
        return DecodedTransaction.from_document(best.decoded)

    async def _remember(self, raw: Mapping[str, Any], asked: str) -> DecodedTransaction:
        now = self._now()
        decoded = decode(
            raw, finality=self.finality.value, received_at=now, is_fixture=self.source.is_fixture
        )
        if decoded.signature != asked:
            # A provider fault, not this transaction's: it stays open and the
            # wallet counts an attempt (no answer for another signature is kept).
            raise ProviderUnavailable("getTransaction answered for another signature")
        async with self.sessions.begin() as session:
            await insert_ignore(
                session,
                tx_cache,
                {
                    "chain": CHAIN,
                    "signature": decoded.signature,
                    "finality": decoded.finality,
                    "decoder_version": DECODER_VERSION,
                    "slot": decoded.slot,
                    "block_time": decoded.block_time,
                    "success": decoded.success,
                    "raw_sha256": digest(canonical_json(raw)),
                    "decoded": decoded.document(),
                    "fetched_at": now,
                    "source_key": self.source.source_key,
                    "is_fixture": self.source.is_fixture,
                },
                ["chain", "signature", "finality", "decoder_version"],
            )
        return decoded

    async def _undecodable(self, address: str, signature: str, reason: str) -> None:
        now = self._now()
        async with self.sessions.begin() as session:
            await session.execute(
                update(wallet_signatures)
                .where(
                    wallet_signatures.c.chain == CHAIN,
                    wallet_signatures.c.address == address,
                    wallet_signatures.c.signature == signature,
                )
                .values(processed_at=now, decode_error=reason[:120])
            )

    async def _apply(self, address: str, decoded: DecodedTransaction) -> int:
        """Evidence and edges for one decoded transaction; marks it processed for `address`."""
        now = self._now()
        found, skipped = wallet_edges(decoded)
        added = 0
        async with self.sessions.begin() as session:
            evidence_id, _ = await add_evidence(
                session,
                EvidenceSpec(
                    evidence_type=EvidenceType.ONCHAIN_TRANSACTION,
                    source_key=self.source.source_key,
                    subject_kind="TRANSACTION",
                    subject=decoded.signature,
                    known_at=now,
                    observed_at=decoded.block_time,
                    observed_at_basis="BLOCK_TIME",
                    slot=decoded.slot,
                    signature=decoded.signature,
                    finality=Finality(decoded.finality),
                    provider=None if self.source.is_fixture else "HELIUS_FREE",
                    content=_evidence_content(decoded, skipped),
                    is_fixture=self.source.is_fixture,
                ),
                now,
            )
            for edge in found:
                _, created = await add_edge(
                    session,
                    EdgeSpec(
                        source_address=edge.source,
                        target_address=edge.target,
                        relation=Relation(edge.relation),
                        evidence_id=evidence_id,
                        source_key=self.source.source_key,
                        known_at=now,
                        asset=edge.asset,
                        amount_raw=edge.amount_raw,
                        signature=decoded.signature,
                        instruction_index=edge.outer_index,
                        inner_instruction_index=edge.inner_index,
                        slot=decoded.slot,
                        occurred_at=decoded.block_time,
                        is_fixture=self.source.is_fixture,
                    ),
                )
                added += int(created)
            await session.execute(
                update(wallet_signatures)
                .where(
                    wallet_signatures.c.chain == CHAIN,
                    wallet_signatures.c.address == address,
                    wallet_signatures.c.signature == decoded.signature,
                )
                .values(processed_at=now)
            )
        return added

    async def _save(self, address: str, state: dict[str, Any], result: WalletResult) -> None:
        now = self._now()
        async with self.sessions.begin() as session:
            pending = (
                await session.execute(
                    select(func.count())
                    .select_from(wallet_signatures)
                    .where(
                        wallet_signatures.c.chain == CHAIN,
                        wallet_signatures.c.address == address,
                        or_(
                            wallet_signatures.c.processed_at.is_(None),
                            wallet_signatures.c.decode_error.is_not(None),
                        ),
                    )
                )
            ).scalar_one()
            spent = [
                call for call in self.port.calls if call.address == address and not call.counted
            ]
            read = result.pages_read or result.transactions_fetched or result.cache_hits
            if not state["error"] or read:  # a pass that read nothing keeps the read time
                state["analysed_at"] = now
            state.update(
                updated_at=now,
                pending_transactions=int(pending),
                requests=state["requests"] + len(spent),
                credits_reserved=state["credits_reserved"] + sum(call.reserved for call in spent),
                credits_expected=state["credits_expected"] + sum(call.expected for call in spent),
                stop_reason=result.budget_stopped,
            )
            state["coverage"] = coverage_of(
                pages_read=len(state["windows"]),
                reached_start=state["reached_start"],
                gaps=state["gaps"],
                pending=int(pending),
                error=state["error"],
                budget_stopped=result.budget_stopped is not None,
            ).value
            if (
                state["error"]
                and state["attempts"] >= self.profile.max_attempts_per_wallet
                and not state["windows"]
            ):
                # Never read at all. A history read before keeps its coverage:
                # a later failure does not undo what was read.
                state["coverage"] = Coverage.HISTORY_UNAVAILABLE.value
            for call in spent:
                call.counted = True
            await session.execute(
                analysis_checkpoints.delete().where(
                    analysis_checkpoints.c.chain == CHAIN, analysis_checkpoints.c.address == address
                )
            )
            await session.execute(analysis_checkpoints.insert().values(**state))
        result.coverage, result.pending = state["coverage"], int(pending)

    # -- one hop ---------------------------------------------------------------

    async def _funders(self, address: str, report: RunReport) -> list[str]:
        """At most `max_funders_followed` funders of `address`, one hop, earliest
        first. A funder already analysed takes its place without being asked
        again (a later sender never moves up in its stead); services and
        potential hubs are passed over."""
        mine = self.source.is_fixture
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(edges.c.source_address)
                    .where(
                        edges.c.chain == CHAIN,
                        edges.c.target_address == address,
                        edges.c.relation.in_(
                            [Relation.FUNDING_PROVEN.value, Relation.SOL_TRANSFER.value]
                        ),
                        edges.c.is_fixture.is_(mine),
                    )
                    .order_by(edges.c.occurred_at, edges.c.slot, edges.c.id)
                    .limit(50)
                )
            ).scalars()
            candidates = list(dict.fromkeys(rows))
            services = await service_addresses(session, candidates, include_fixture=mine)
            analysed = set(
                (
                    await session.execute(
                        select(analysis_checkpoints.c.address).where(
                            analysis_checkpoints.c.chain == CHAIN,
                            analysis_checkpoints.c.address.in_(candidates or [""]),
                        )
                    )
                ).scalars()
            )
            chosen: list[str] = []
            places = 0
            for candidate in candidates:
                if places >= self.profile.max_funders_followed:
                    break
                if candidate == address or candidate in services:
                    continue
                fan_out = (
                    await session.execute(
                        select(func.count()).select_from(
                            select(edges.c.id)
                            .where(
                                edges.c.chain == CHAIN,
                                edges.c.source_address == candidate,
                                edges.c.relation.in_(VALUE_RELATIONS),
                                edges.c.is_fixture.is_(mine),
                            )
                            .limit(HUB_FAN_OUT + 1)
                            .subquery()
                        )
                    )
                ).scalar_one()
                if fan_out > HUB_FAN_OUT:
                    continue  # a potential hub is never followed
                places += 1
                if candidate not in analysed:
                    chosen.append(candidate)
        if not chosen:
            return []
        try:
            self._check_time()
            accounts = await self.port.multiple_accounts(chosen, address)
        except BudgetRefused as refused:
            report.stop_reason = f"BUDGET:{refused.code}"
            return []
        except _Stop as stop:
            report.stop_reason = stop.reason
            return []
        except ProviderUnavailable:
            return []
        finally:
            await self._book(address)
        return [
            item
            for item, account in zip(chosen, accounts, strict=False)
            if isinstance(account, Mapping)
            and account.get("owner") == SYSTEM_PROGRAM
            and account.get("executable") is False
        ]

    async def _book(self, address: str) -> None:
        """Add calls made for `address` after its checkpoint was saved (the
        account check of its funders) to that checkpoint."""
        spent = [call for call in self.port.calls if call.address == address and not call.counted]
        if not spent:
            return
        async with self.sessions.begin() as session:
            await session.execute(
                update(analysis_checkpoints)
                .where(
                    analysis_checkpoints.c.chain == CHAIN,
                    analysis_checkpoints.c.address == address,
                )
                .values(
                    requests=analysis_checkpoints.c.requests + len(spent),
                    credits_reserved=analysis_checkpoints.c.credits_reserved
                    + sum(call.reserved for call in spent),
                    credits_expected=analysis_checkpoints.c.credits_expected
                    + sum(call.expected for call in spent),
                    updated_at=self._now(),
                )
            )
        for call in spent:
            call.counted = True


def _fresh(address: str, profile: str, hop: int, now: datetime, is_fixture: bool) -> dict[str, Any]:
    return {
        "chain": CHAIN,
        "address": address,
        "profile": profile,
        "hop": hop,
        "analysed_at": now,
        "newest_signature": None,
        "newest_slot": None,
        "oldest_signature": None,
        "oldest_slot": None,
        "reached_start": False,
        "gaps": [],
        "windows": [],
        "signatures_seen": 0,
        "pending_transactions": 0,
        "transactions_fetched": 0,
        "cache_hits": 0,
        "coverage": Coverage.ANALYSIS_PENDING.value,
        "stop_reason": None,
        "error": None,
        "attempts": 0,
        "requests": 0,
        "credits_reserved": 0,
        "credits_expected": 0,
        "is_fixture": is_fixture,
        "updated_at": now,
    }


async def _checkpoint(session: AsyncSession, address: str) -> dict[str, Any] | None:
    row = (
        await session.execute(
            select(analysis_checkpoints).where(
                analysis_checkpoints.c.chain == CHAIN, analysis_checkpoints.c.address == address
            )
        )
    ).one_or_none()
    if row is None:
        return None
    state = dict(row._mapping)
    state["gaps"] = [dict(item) for item in state["gaps"] or []]
    state["windows"] = list(state["windows"] or [])
    return state


def _add_gap(state: dict[str, Any], gap: dict[str, Any]) -> None:
    """Record a known gap; beyond MAX_GAPS the two newest merge into one wider
    gap (re-reading what lies between is harmless: storing is idempotent)."""
    state["gaps"].append(gap)
    if len(state["gaps"]) > MAX_GAPS:
        older, newer = state["gaps"][-2], state["gaps"][-1]
        state["gaps"][-2:] = [{"before": newer["before"], "until": older["until"]}]


def _window(
    state: dict[str, Any], kind: str, cursor: str | None, page: Sequence[SignatureInfo]
) -> None:
    state["windows"] = [
        *state["windows"],
        {
            "kind": kind,
            "cursor": cursor,
            "count": len(page),
            "newest_slot": page[0].slot if page else None,
            "oldest_slot": page[-1].slot if page else None,
        },
    ][-MAX_WINDOWS:]


def _evidence_content(decoded: DecodedTransaction, skipped: Sequence[str]) -> dict[str, Any]:
    """The transaction as evidence, within the evidence size bound: as many
    transfers as fit (a batch withdrawal can hold hundreds); the count of all
    of them is kept, and every edge still names the transaction's signature."""
    kept = min(EVIDENCE_TRANSFERS, len(decoded.transfers))
    while True:
        content = _content(decoded, skipped, kept)
        if len(canonical_json(content).encode()) <= EVIDENCE_BYTES or kept == 0:
            return content
        kept = kept // 2


def _content(decoded: DecodedTransaction, skipped: Sequence[str], kept: int) -> dict[str, Any]:
    return {
        "signature": decoded.signature,
        "success": decoded.success,
        "version": decoded.version,
        "fee_payer": decoded.fee_payer,
        "signers": list(decoded.signers[:8]),
        "transfers": [
            {
                "movement": item.movement.value,
                "source": item.source,
                "target": item.target,
                "amount_raw": str(item.amount_raw),
                "asset": item.asset,
                "position": [item.outer_index, item.inner_index],
            }
            for item in decoded.transfers[:kept]
        ],
        "transfers_total": len(decoded.transfers),
        "transfers_kept": kept,
        "unsupported": list(decoded.unsupported)[:10],
        "left_out": sorted(set(skipped))[:10],
        "lookup_table_addresses": decoded.lookup_table_addresses,
        "decoder_version": decoded.decoder_version,
    }


def _queue_outcome(item: WalletResult) -> tuple[str, str | None]:
    """DONE only for a wallet whose pass ended cleanly; anything else says why."""
    if item.skipped_reason:
        return "SKIPPED", item.skipped_reason[:200]
    if item.budget_stopped:
        return "STOPPED", f"BUDGET:{item.budget_stopped}"[:200]
    if item.interrupted:
        return "STOPPED", item.interrupted[:200]
    if item.error:
        return "STOPPED", f"ERROR:{item.error}"[:200]
    return "DONE", None


async def _queue_state(
    session: AsyncSession, batch: UUID, address: str, state: str, note: str | None, now: datetime
) -> None:
    await session.execute(
        update(analysis_queue)
        .where(analysis_queue.c.batch_id == batch, analysis_queue.c.address == address)
        .values(state=state, note=note, updated_at=now)
    )


__all__ = [
    "BudgetedPort",
    "CallRecord",
    "ProviderPort",
    "ProviderUnavailable",
    "RunReport",
    "WalletAnalyzer",
    "WalletResult",
]
