"""Import an observation database copy into the wallet memory: offline, read-only.

What is imported is what the observation actually recorded — nothing is
inferred to fill a gap:

- launch row → `wi_launches` (one per mint) and `wi_launch_sources` (per source);
- decoded CreateEvent (logs, schema v1) → ONCHAIN_TRANSACTION, role EVENT_CREATOR;
- decoded curve read, its `creator` field → ONCHAIN_ACCOUNT_READ, role CURVE_CREATOR;
- PumpPortal claim `traderPublicKey` → PROVIDER_CLAIM, role CREATE_SIGNER_CLAIMED;
- decoded mint read → ONCHAIN_ACCOUNT_READ on the launch (+ authority roles if set);
- holder aggregate read → ONCHAIN_ACCOUNT_READ on the launch (owners were not stored);
- decoded TradeEvent → ONCHAIN_TRANSACTION, role TRADER;
- outcome window and its quality → `wi_launch_outcomes` (a reference, not a verdict).

Never created: funding edges (the observations hold no transfers), incidents,
reputation levels, service labels. A price loss, missing reserves or the
Mayhem mode is not turned into anything.

Bounded: the source is counted first and refused if it exceeds `ImportLimits`;
nothing is imported partially. The source is read through READ ONLY
transactions only (see `persistence.read_only`). Idempotent: a second import
of the same source (or of another copy of it — the source key is derived from
the observer run ids, not from the server) adds no business row.
"""

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery import sql as obs
from src.solana.persistence import MIGRATIONS as OBSERVATION_MIGRATIONS
from src.solana.persistence import schema_version as observation_version
from src.solana.wallets.address import AddressError, canonical
from src.solana.wallets.rules import (
    RULES_VERSION,
    EvidenceType,
    Finality,
    WalletRole,
    digest,
    finality_of,
    verification_of,
)
from src.solana.wallets.sql import import_runs
from src.solana.wallets.store import (
    EvidenceSpec,
    LaunchSpec,
    RoleSpec,
    SourceSpec,
    add_evidence,
    add_launch_source,
    add_outcome,
    add_role,
    creator_addresses,
    ensure_source,
    refresh_creators,
    refresh_wallets,
    upsert_launch,
)

# Account reads by the enrichment pass were made at this commitment
# (`src.solana.live.enrichment.READ_COMMITMENT`).
ACCOUNT_READ_FINALITY: Final = Finality.CONFIRMED


class ImportRefused(RuntimeError):
    """The source is outside the import limits or not a readable observation."""


@dataclass(frozen=True)
class ImportLimits:
    launches: int = 50_000
    trades: int = 200_000
    snapshots: int = 200_000
    claims: int = 100_000
    windows: int = 400_000
    events: int = 400_000
    finality: int = 400_000
    runs: int = 1_000


DEFAULT_LIMITS: Final = ImportLimits()


@dataclass
class ImportReport:
    source_key: str
    label: str
    schema_version: int
    counts: dict[str, int] = field(default_factory=dict)
    created: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    run_id: str = ""

    def bump(self, bucket: str, name: str, amount: int = 1) -> None:
        target = getattr(self, bucket)
        target[name] = target.get(name, 0) + amount

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _address(value: object) -> str | None:
    try:
        return canonical(value)
    except AddressError:
        return None


async def _count(session: AsyncSession, table: Any) -> int:
    return int((await session.execute(select(func.count()).select_from(table))).scalar_one())


@dataclass
class _Source:
    version: int
    runs: list[Any]
    launches: list[Any]
    create_events: dict[str, Any]
    finality: dict[str, str]
    trades: list[Any]
    trade_events: dict[tuple[str, str], Any]
    claims: list[Any]
    snapshots: list[Any]
    windows: list[Any]
    quality: Any


async def read_source(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, limits: ImportLimits
) -> _Source:
    """Everything the import needs, read in READ ONLY transactions, bounded."""
    async with sessions() as session:
        connection = await session.connection()
        version = await observation_version(connection)
        if version is None or not 1 <= version <= len(OBSERVATION_MIGRATIONS):
            raise ImportRefused(f"Source schema version {version} is not importable")
        sizes = {
            "launches": await _count(session, obs.launches),
            "trades": await _count(session, obs.trades),
            "windows": await _count(session, obs.outcome_windows),
            "events": await _count(session, obs.events),
            "finality": await _count(session, obs.signature_finality),
            "runs": await _count(session, obs.observer_runs),
        }
        if version >= 2:
            sizes["snapshots"] = await _count(session, obs.account_snapshots)
            sizes["claims"] = await _count(session, obs.provider_claims)
        for name, size in sizes.items():
            if size > getattr(limits, name):
                raise ImportRefused(
                    f"Source has {size} {name}, above the limit {getattr(limits, name)}"
                )
        runs = (
            await session.execute(
                select(obs.observer_runs).order_by(obs.observer_runs.c.started_at)
            )
        ).all()
        launch_rows = (
            await session.execute(select(obs.launches).order_by(obs.launches.c.first_detected_at))
        ).all()
        events = (await session.execute(select(obs.events))).all()
        finality = {
            row.signature: row.status
            for row in (await session.execute(select(obs.signature_finality))).all()
        }
        trades = (await session.execute(select(obs.trades).order_by(obs.trades.c.slot))).all()
        windows = (await session.execute(select(obs.outcome_windows))).all()
        claims: list[Any] = []
        snapshots: list[Any] = []
        if version >= 2:
            claims = list((await session.execute(select(obs.provider_claims))).all())
            snapshots = list(
                (
                    await session.execute(
                        select(obs.account_snapshots).order_by(obs.account_snapshots.c.read_at)
                    )
                ).all()
            )
    quality = None
    if version >= 2:
        from src.solana.live.quality_store import assess

        quality = await assess(sessions, now=now)
    return _Source(
        version=version,
        runs=list(runs),
        launches=list(launch_rows),
        create_events={row.signature: row for row in events if row.event_name == "CreateEvent"},
        finality=finality,
        trades=list(trades),
        trade_events={
            (row.signature, row.payload_sha256): row
            for row in events
            if row.event_name == "TradeEvent"
        },
        claims=list(claims),
        snapshots=list(snapshots),
        windows=list(windows),
        quality=quality,
    )


def source_identity(source: _Source, label: str, database: str | None) -> SourceSpec:
    """A key from the observer run ids: a copy and its original are one source."""
    run_ids = sorted(str(row.run_id) for row in source.runs)
    anchor = run_ids or sorted(str(row.id) for row in source.launches[:1])
    fingerprint = digest("observation", anchor)
    provenance = {
        "label": label,
        "database_name": database,
        "schema_version": source.version,
        "observer_runs": [
            {
                "run_id": str(row.run_id),
                "mode": row.mode,
                "commitment": row.commitment,
                "started_at": _utc(row.started_at).isoformat() if row.started_at else None,  # type: ignore[union-attr]
                "stopped_at": _utc(row.stopped_at).isoformat() if row.stopped_at else None,  # type: ignore[union-attr]
                "is_fixture": row.is_fixture,
            }
            for row in source.runs[:10]
        ],
        "launches": len(source.launches),
        "note": "Imported offline from a read-only copy; no provider was called.",
    }
    return SourceSpec(
        source_key=f"obs:{fingerprint[:24]}",
        kind="OBSERVATION_DB",
        label=label,
        fingerprint=fingerprint,
        provenance=provenance,
        is_fixture=bool(source.runs) and all(row.is_fixture for row in source.runs),
    )


def _run_finality(source: _Source) -> Finality:
    commitments = {finality_of(row.commitment) for row in source.runs}
    return commitments.pop() if len(commitments) == 1 else Finality.UNKNOWN


async def import_observation(
    source_sessions: async_sessionmaker[AsyncSession],
    wallet_sessions: async_sessionmaker[AsyncSession],
    *,
    label: str,
    now: datetime,
    database: str | None = None,
    limits: ImportLimits = DEFAULT_LIMITS,
) -> ImportReport:
    source = await read_source(source_sessions, now=now, limits=limits)
    spec = source_identity(source, label, database)
    report = ImportReport(source_key=spec.source_key, label=label, schema_version=source.version)
    run_finality = _run_finality(source)
    fixture = spec.is_fixture
    touched: set[str] = set()
    mints: list[str] = []
    claims_by_launch: dict[UUID, list[Any]] = {}
    for claim in source.claims:
        if claim.launch_id is not None and claim.kind == "NEW_TOKEN":
            claims_by_launch.setdefault(claim.launch_id, []).append(claim)
    snaps_by_launch: dict[UUID, list[Any]] = {}
    for snap in source.snapshots:
        snaps_by_launch.setdefault(snap.launch_id, []).append(snap)
    trades_by_launch: dict[UUID, list[Any]] = {}
    for trade in source.trades:
        trades_by_launch.setdefault(trade.launch_id, []).append(trade)
    quality = source.quality

    async with wallet_sessions() as session, session.begin():
        await ensure_source(session, spec, now)
        mint_of: dict[UUID, str] = {}
        launch_id_of: dict[UUID, UUID] = {}
        for row in source.launches:
            mint = _address(row.mint)
            if mint is None:
                report.bump("skipped", "launch_without_valid_mint")
                continue
            report.bump("counts", "launches")
            mint_of[row.id] = mint
            mints.append(mint)
            assessed = quality.launches.get(row.id) if quality is not None else None
            snaps = snaps_by_launch.get(row.id, [])
            mint_reads = [
                item for item in snaps if item.kind == "MINT" and item.status == "DECODED"
            ]
            holder_reads = [
                item for item in snaps if item.kind == "HOLDERS" and item.status == "DECODED"
            ]
            create = source.create_events.get(row.first_signature)
            launch_spec = LaunchSpec(
                mint=mint,
                first_known_at=_utc(row.first_detected_at),  # type: ignore[arg-type]
                curve_account=_address(row.curve_account),
                program_id=create.program_id if create is not None else None,
                launch_signature=row.first_signature,
                launch_slot=create.slot if create is not None else None,
                launched_at=_utc(row.created_at),
                launched_at_basis=row.created_at_basis,
                launch_mode=assessed.mode.value if assessed else "UNKNOWN",
                mode_basis=assessed.mode_basis
                if assessed
                else f"SCHEMA_V{source.version}_NO_ACCOUNT_READS",
                mode_evidence_at=assessed.mode_evidence_at if assessed else None,
                price_quality=assessed.price.value if assessed else "UNKNOWN",
                liquidity_quality=assessed.liquidity.value if assessed else "UNKNOWN",
                quality_evidence_at=assessed.latest.read_at
                if assessed and assessed.latest
                else None,
                quality_rules_version=None if assessed is None else "dq-v1",
                is_fixture=fixture or row.is_fixture,
            )
            if mint_reads:
                facts = mint_reads[0].facts
                launch_spec.mint_authority = _address(facts.get("mint_authority"))
                launch_spec.freeze_authority = _address(facts.get("freeze_authority"))
                launch_spec.authority_status = "READ"
                launch_spec.authority_evidence_at = _utc(mint_reads[0].read_at)
            if holder_reads:
                launch_spec.holder_evidence = {
                    key: holder_reads[0].facts.get(key)
                    for key in (
                        "scope",
                        "accounts_seen",
                        "top1_share_excl_curve",
                        "top10_share_excl_curve",
                        "curve_held_share",
                        "creator_among_top",
                        "owners_unknown",
                    )
                } | {"read_at": _utc(holder_reads[0].read_at).isoformat(), "owners_stored": False}  # type: ignore[union-attr]
            launch_id, created = await upsert_launch(session, launch_spec, now)
            launch_id_of[row.id] = launch_id
            report.bump(
                "created" if created else "skipped", "launches" if created else "launch_known"
            )
            if await add_launch_source(
                session,
                launch_id,
                spec.source_key,
                source_launch_id=row.id,
                first_detected_at=_utc(row.first_detected_at),  # type: ignore[arg-type]
                first_signature=row.first_signature,
                facts={
                    "creator_column": row.creator,
                    "curve_account": row.curve_account,
                    "phase": row.phase,
                    "flags": list(row.flags or [])[:20],
                    "created_at_basis": row.created_at_basis,
                },
                now=now,
            ):
                report.bump("created", "launch_sources")

            async def evidence_and_role(
                spec_: EvidenceSpec, role: WalletRole | None, address: str | None
            ) -> None:
                evidence_id, made = await add_evidence(session, spec_, now)
                report.bump("created" if made else "skipped", f"evidence_{spec_.evidence_type}")
                if role is not None and address is not None:
                    if await add_role(
                        session,
                        RoleSpec(
                            address=address,
                            role=role,
                            evidence_id=evidence_id,
                            known_at=spec_.known_at,
                            verification=verification_of(spec_.evidence_type),
                            observed_at=spec_.observed_at,
                            launch_mint=spec_.launch_mint,
                        ),
                    ):
                        report.bump("created", f"role_{role}")
                    touched.add(address)

            # 1. On-chain CreateEvent (logs): the creator field of the event.
            if create is not None and _address(row.creator):
                await evidence_and_role(
                    EvidenceSpec(
                        evidence_type=EvidenceType.ONCHAIN_TRANSACTION,
                        source_key=spec.source_key,
                        subject_kind="WALLET",
                        subject=row.creator,
                        launch_mint=mint,
                        known_at=_utc(create.received_at),  # type: ignore[arg-type]
                        observed_at=_utc(row.created_at),
                        observed_at_basis=row.created_at_basis,
                        slot=create.slot,
                        signature=create.signature,
                        finality=finality_of(source.finality.get(create.signature))
                        if create.signature in source.finality
                        else run_finality,
                        content={
                            "event": "CreateEvent",
                            "field": "creator",
                            "program_id": create.program_id,
                            "carrier": create.carrier,
                            "payload_sha256": create.payload_sha256,
                        },
                        is_fixture=fixture,
                    ),
                    WalletRole.EVENT_CREATOR,
                    row.creator,
                )
            # 2. Curve account reads: each distinct creator value is its own evidence.
            curve_reads = [
                item for item in snaps if item.kind == "CURVE" and item.status == "DECODED"
            ]
            by_value: dict[str, list[Any]] = {}
            for item in curve_reads:
                value = _address(item.facts.get("creator"))
                if value is not None:
                    by_value.setdefault(value, []).append(item)
                else:
                    report.bump("skipped", "curve_read_without_creator")
            for value, reads in by_value.items():
                first = reads[0]
                await evidence_and_role(
                    EvidenceSpec(
                        evidence_type=EvidenceType.ONCHAIN_ACCOUNT_READ,
                        source_key=spec.source_key,
                        provider=first.provider,
                        subject_kind="WALLET",
                        subject=value,
                        launch_mint=mint,
                        known_at=_utc(first.read_at),  # type: ignore[arg-type]
                        observed_at=_utc(first.read_at),
                        observed_at_basis="ACCOUNT_READ",
                        slot=first.slot,
                        finality=ACCOUNT_READ_FINALITY,
                        # Only facts fixed by the first read: a later, longer copy of
                        # the same recording must not make this a new statement.
                        content={
                            "account": row.curve_account,
                            "field": "creator",
                            "first_read_slot": first.slot,
                        },
                        is_fixture=fixture,
                    ),
                    WalletRole.CURVE_CREATOR,
                    value,
                )
            # 3. Provider claim: who sent the create transaction, as the provider says.
            for claim in claims_by_launch.get(row.id, []):
                value = _address(claim.facts.get("creator"))
                if value is None:
                    report.bump("skipped", "claim_without_valid_creator")
                    continue
                await evidence_and_role(
                    EvidenceSpec(
                        evidence_type=EvidenceType.PROVIDER_CLAIM,
                        source_key=spec.source_key,
                        provider=claim.provider,
                        subject_kind="WALLET",
                        subject=value,
                        launch_mint=mint,
                        known_at=_utc(claim.received_at),  # type: ignore[arg-type]
                        signature=claim.signature,
                        content={
                            "provider_field": "traderPublicKey",
                            "meaning": "provider statement: who sent the create transaction",
                            "stated_commitment": claim.stated_commitment,
                            "payload_sha256": claim.payload_sha256,
                        },
                        is_fixture=fixture,
                    ),
                    WalletRole.CREATE_SIGNER_CLAIMED,
                    value,
                )
            # 4. Mint authorities and holder aggregates: evidence on the launch.
            for read in mint_reads[:1]:
                facts = read.facts
                content = {
                    "account": mint,
                    "mint_authority": facts.get("mint_authority"),
                    "freeze_authority": facts.get("freeze_authority"),
                    "token_program": facts.get("token_program"),
                    "extensions": list(facts.get("extensions") or [])[:20],
                    "restrictive_extensions": list(facts.get("restrictive_extensions") or [])[:20],
                }
                base = EvidenceSpec(
                    evidence_type=EvidenceType.ONCHAIN_ACCOUNT_READ,
                    source_key=spec.source_key,
                    provider=read.provider,
                    subject_kind="LAUNCH",
                    subject=mint,
                    launch_mint=mint,
                    known_at=_utc(read.read_at),  # type: ignore[arg-type]
                    observed_at=_utc(read.read_at),
                    observed_at_basis="ACCOUNT_READ",
                    slot=read.slot,
                    finality=ACCOUNT_READ_FINALITY,
                    content=content,
                    is_fixture=fixture,
                )
                await evidence_and_role(base, None, None)
                for role, key in (
                    (WalletRole.MINT_AUTHORITY, "mint_authority"),
                    (WalletRole.FREEZE_AUTHORITY, "freeze_authority"),
                ):
                    holder = _address(facts.get(key))
                    if holder is not None:
                        await evidence_and_role(base, role, holder)
            for read in holder_reads[:1]:
                await evidence_and_role(
                    EvidenceSpec(
                        evidence_type=EvidenceType.ONCHAIN_ACCOUNT_READ,
                        source_key=spec.source_key,
                        provider=read.provider,
                        subject_kind="LAUNCH",
                        subject=mint,
                        launch_mint=mint,
                        known_at=_utc(read.read_at),  # type: ignore[arg-type]
                        observed_at=_utc(read.read_at),
                        observed_at_basis="ACCOUNT_READ",
                        slot=read.slot,
                        finality=ACCOUNT_READ_FINALITY,
                        content={"holder_aggregate": launch_spec.holder_evidence},
                        is_fixture=fixture,
                    ),
                    None,
                    None,
                )
            # 5. Traders of decoded TradeEvents.
            for trade in trades_by_launch.get(row.id, []):
                trader = _address(trade.trader)
                if trader is None:
                    report.bump("skipped", "trade_without_valid_trader")
                    continue
                event_row = source.trade_events.get((trade.signature, trade.payload_sha256))
                known = _utc(event_row.received_at) if event_row is not None else None
                if known is None:
                    report.bump("skipped", "trade_without_receipt_time")
                    continue
                await evidence_and_role(
                    EvidenceSpec(
                        evidence_type=EvidenceType.ONCHAIN_TRANSACTION,
                        source_key=spec.source_key,
                        subject_kind="WALLET",
                        subject=trader,
                        launch_mint=mint,
                        known_at=known,
                        observed_at=_utc(trade.occurred_at),
                        observed_at_basis="EVENT" if trade.occurred_at else None,
                        slot=trade.slot,
                        signature=trade.signature,
                        finality=finality_of(source.finality.get(trade.signature))
                        if trade.signature in source.finality
                        else run_finality,
                        content={
                            "event": "TradeEvent",
                            "side": trade.side,
                            "base_raw": str(int(trade.base_raw)),
                            "payload_sha256": trade.payload_sha256,
                        },
                        is_fixture=fixture,
                    ),
                    WalletRole.TRADER,
                    trader,
                )
        # 6. Outcome references (never rewritten: the source's stored windows).
        outcome_quality = {}
        if quality is not None:
            outcome_quality = {
                (item.launch_id, item.window_seconds): item for item in quality.outcomes
            }
        for window in source.windows:
            target_launch = launch_id_of.get(window.launch_id)
            if target_launch is None:
                continue
            assessed_window = outcome_quality.get((window.launch_id, window.window_seconds))
            created = await add_outcome(
                session,
                {
                    "launch_id": target_launch,
                    "source_key": spec.source_key,
                    "window_seconds": window.window_seconds,
                    "stored_status": window.status,
                    "measured_at": _utc(window.measured_at),
                    "comparable": bool(assessed_window and assessed_window.comparable),
                    "launch_mode": assessed_window.mode.value if assessed_window else "UNKNOWN",
                    "price_evidence": assessed_window.price_evidence.value
                    if assessed_window
                    else "UNKNOWN",
                    "price_change": assessed_window.price_change if assessed_window else None,
                    "reasons": list(assessed_window.reasons)[:20]
                    if assessed_window
                    else [f"SCHEMA_V{source.version}_NOT_ASSESSED"],
                    "rules_version": "dq-v1" if assessed_window else RULES_VERSION,
                },
            )
            report.bump("counts", "outcome_windows")
            report.bump(
                "created" if created else "skipped", "outcomes" if created else "outcome_known"
            )
        await refresh_creators(session, mints, now)
        # A launch this import turned CONFLICTING changes the summaries of creators
        # known from earlier imports too, not only of the addresses read now.
        report.counts["wallets_touched"] = await refresh_wallets(
            session, set(touched) | await creator_addresses(session, mints), now
        )
        report.run_id = str(uuid4())
        await session.execute(
            import_runs.insert().values(
                run_id=UUID(report.run_id),
                source_key=spec.source_key,
                started_at=now,
                finished_at=datetime.now(UTC),
                status="COMPLETED",
                rules_version=RULES_VERSION,
                limits=asdict(limits),
                counts={
                    "counts": report.counts,
                    "created": report.created,
                    "skipped": report.skipped,
                },
                truncated=False,
            )
        )
    return report


__all__ = [
    "ACCOUNT_READ_FINALITY",
    "ImportLimits",
    "ImportRefused",
    "ImportReport",
    "import_observation",
    "read_source",
    "source_identity",
]
