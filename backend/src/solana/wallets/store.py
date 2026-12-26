"""Writes to the wallet memory: idempotent inserts, rule-checked judgements.

Every write goes through this module. It never trusts a caller's description
of evidence: a reputation, an incident classification or an edge names
evidence *ids*, and the rule inputs (type, finality, current status, known_at)
are read back from the database before `rules.py` decides.

Inserts of imported facts are ON CONFLICT DO NOTHING on deterministic keys,
so a repeated import is a no-op. Summaries (`wi_wallets`, the derived columns
of `wi_launches`, `wi_incidents.status`) are recomputed from the append-only
rows, never edited by hand.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.wallets.address import (
    AddressKind,
    CurvePoint,
    address_kind,
    can_hold_wallet_role,
    canonical,
    curve_point,
)
from src.solana.wallets.rules import (
    CHAIN,
    FUNDING_RELATIONS,
    RULES_VERSION,
    WITHDRAWN,
    AssessmentKind,
    ClassificationRefused,
    CreatorObservation,
    CreatorStatus,
    EvidenceRef,
    EvidenceType,
    Finality,
    IncidentStatus,
    IncidentType,
    Relation,
    ReputationInput,
    RiskLevel,
    ServiceKind,
    Verification,
    WalletRole,
    canonical_json,
    check_incident_status,
    check_reputation,
    creator_status,
    digest,
    evidence_quality,
    verification_of,
)
from src.solana.wallets.sql import (
    edges,
    evidence,
    evidence_status,
    external_labels,
    incident_evidence,
    incident_history,
    incident_wallets,
    incidents,
    launch_outcomes,
    launch_sources,
    launches,
    reputation,
    service_labels,
    service_roles,
    sources,
    wallet_activity,
    wallet_roles,
    wallets,
)

MAX_CONTENT_BYTES: Final = 4096
MAX_TEXT: Final = 500
MAX_SOURCES_PER_WALLET: Final = 20
TRANSFER_RELATIONS: Final = FUNDING_RELATIONS | {Relation.FEE_PAYER}


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def bounded_text(value: object, limit: int = MAX_TEXT) -> str:
    """Untrusted text, kept as data: control and invisible characters replaced, cut."""
    text = "" if value is None else str(value)
    cleaned = "".join(
        "�"
        if (
            ord(ch) < 32
            or 0x7F <= ord(ch) <= 0x9F
            or ch in _INVISIBLE
            or 0xD800 <= ord(ch) <= 0xDFFF
        )
        else ch
        for ch in text[: limit * 2]
    )
    return cleaned[:limit]


_INVISIBLE: Final = frozenset(
    chr(code)
    for code in (
        *range(0x200B, 0x2010),
        0x2028,
        0x2029,
        *range(0x202A, 0x202F),
        *range(0x2060, 0x2065),
        *range(0x2066, 0x206A),
        0xFEFF,
        0x061C,
        0x180E,
    )
)


def bounded_content(content: Mapping[str, Any]) -> dict[str, Any]:
    """Evidence content is a reference, not a dump: refuse anything oversized."""
    text = canonical_json(content)
    if len(text.encode()) > MAX_CONTENT_BYTES:
        raise ValueError(f"Evidence content exceeds {MAX_CONTENT_BYTES} bytes")
    loaded: dict[str, Any] = dict(content)
    return loaded


def _insert(session: AsyncSession, table: Any) -> Any:
    return (pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert)(table)


async def insert_ignore(
    session: AsyncSession, table: Any, values: Mapping[str, Any], keys: Sequence[str]
) -> bool:
    """Insert unless a row with the same unique key exists; True if inserted."""
    statement = (
        _insert(session, table).values(**values).on_conflict_do_nothing(index_elements=list(keys))
    )
    result = await session.execute(statement)
    return bool(getattr(result, "rowcount", 0))


# --- sources -------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSpec:
    source_key: str
    kind: str  # OBSERVATION_DB, EXTERNAL_DATASET, MANUAL, FIXTURE
    label: str
    fingerprint: str
    provenance: Mapping[str, Any]
    license: str | None = None
    is_fixture: bool = False


async def ensure_source(session: AsyncSession, spec: SourceSpec, now: datetime) -> bool:
    return await insert_ignore(
        session,
        sources,
        {
            "source_key": spec.source_key,
            "kind": spec.kind,
            "label": bounded_text(spec.label, 80),
            "fingerprint": spec.fingerprint,
            "provenance": bounded_content(spec.provenance),
            "license": None if spec.license is None else bounded_text(spec.license, 120),
            "first_imported_at": now,
            "is_fixture": spec.is_fixture,
        },
        ["source_key"],
    )


# --- evidence ------------------------------------------------------------------


@dataclass(frozen=True)
class EvidenceSpec:
    evidence_type: EvidenceType
    source_key: str
    subject_kind: str
    subject: str
    known_at: datetime
    content: Mapping[str, Any]
    finality: Finality = Finality.NOT_APPLICABLE
    provider: str | None = None
    launch_mint: str | None = None
    observed_at: datetime | None = None
    observed_at_basis: str | None = None
    slot: int | None = None
    signature: str | None = None
    is_fixture: bool = False

    def key(self) -> str:
        # The identity of a fact *from a source*: two sources stating one
        # fact are two evidence rows (provenance kept); one source stating it
        # twice (a re-import) is one.
        return digest(
            self.source_key,
            self.evidence_type,
            self.subject_kind,
            self.subject,
            self.launch_mint,
            self.slot,
            self.signature,
            canonical_json(self.content),
        )


async def add_evidence(
    session: AsyncSession, spec: EvidenceSpec, now: datetime
) -> tuple[UUID, bool]:
    content = bounded_content(spec.content)
    key = spec.key()
    finality = spec.finality
    if spec.evidence_type not in {
        EvidenceType.ONCHAIN_ACCOUNT_READ,
        EvidenceType.ONCHAIN_TRANSACTION,
    }:
        finality = Finality.NOT_APPLICABLE
    created = await insert_ignore(
        session,
        evidence,
        {
            "id": uuid4(),
            "evidence_key": key,
            "chain": CHAIN,
            "evidence_type": spec.evidence_type,
            "source_key": spec.source_key,
            "provider": spec.provider,
            "subject_kind": spec.subject_kind,
            "subject": spec.subject,
            "launch_mint": spec.launch_mint,
            "observed_at": spec.observed_at,
            "observed_at_basis": spec.observed_at_basis,
            "known_at": spec.known_at,
            "imported_at": now,
            "slot": spec.slot,
            "signature": spec.signature,
            "finality": finality,
            "verification": verification_of(spec.evidence_type),
            "quality": evidence_quality(spec.evidence_type, finality),
            "content": content,
            "content_sha256": digest(content),
            "rules_version": RULES_VERSION,
            "is_fixture": spec.is_fixture,
        },
        ["evidence_key"],
    )
    found = (
        await session.execute(select(evidence.c.id).where(evidence.c.evidence_key == key))
    ).scalar_one()
    return found, created


async def set_evidence_status(
    session: AsyncSession,
    evidence_id: UUID,
    status: Verification,
    *,
    reason: str,
    actor: str,
    at: datetime,
) -> None:
    """A later judgement about evidence; the evidence row itself never changes."""
    aware(at)
    if not reason.strip():
        raise ClassificationRefused("An evidence status change needs a reason")
    exists = (
        await session.execute(select(evidence.c.id).where(evidence.c.id == evidence_id))
    ).scalar_one_or_none()
    if exists is None:
        raise ClassificationRefused("Unknown evidence")
    await session.execute(
        evidence_status.insert().values(
            id=uuid4(),
            evidence_id=evidence_id,
            status=status,
            reason=bounded_text(reason),
            changed_at=at,
            actor=bounded_text(actor, 80),
            rules_version=RULES_VERSION,
        )
    )
    # Summaries resting on this evidence are recomputed (register and creators).
    touched = (
        await session.execute(
            select(wallet_roles.c.address, wallet_roles.c.launch_mint).where(
                wallet_roles.c.evidence_id == evidence_id
            )
        )
    ).all()
    mints = {item.launch_mint for item in touched if item.launch_mint}
    if mints:
        await refresh_creators(session, mints, at)
    await refresh_wallets(
        session, await creator_addresses(session, mints) | {item.address for item in touched}, at
    )


async def creator_addresses(session: AsyncSession, mints: Iterable[str]) -> set[str]:
    """Every address holding a creator role on these launches."""
    wanted = sorted(set(mints))
    found: set[str] = set()
    for start in range(0, len(wanted), 500):
        found |= set(
            (
                await session.execute(
                    select(wallet_roles.c.address)
                    .where(
                        wallet_roles.c.launch_mint.in_(wanted[start : start + 500]),
                        wallet_roles.c.role.in_([role.value for role in _CREATOR_ROLES]),
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
    return found


async def evidence_refs(
    session: AsyncSession, ids: Iterable[UUID], *, as_of: datetime | None = None
) -> list[EvidenceRef]:
    """Rule inputs read back from the database, with each row's latest status."""
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return []
    rows = (
        await session.execute(
            select(
                evidence.c.id,
                evidence.c.evidence_type,
                evidence.c.finality,
                evidence.c.verification,
                evidence.c.known_at,
            ).where(evidence.c.id.in_(wanted))
        )
    ).all()
    if len(rows) != len(wanted):
        raise ClassificationRefused("Unknown evidence referenced")
    statuses = (
        await session.execute(
            select(
                evidence_status.c.evidence_id,
                evidence_status.c.status,
                evidence_status.c.changed_at,
            )
            .where(evidence_status.c.evidence_id.in_(wanted))
            .order_by(evidence_status.c.changed_at)
        )
    ).all()
    latest: dict[UUID, str] = {}
    for row in statuses:
        if as_of is None or _utc(row.changed_at) <= as_of:  # type: ignore[operator]
            latest[row.evidence_id] = row.status
    refs = []
    for row in rows:
        known = _utc(row.known_at)
        assert known is not None
        if as_of is not None and known > as_of:
            raise ClassificationRefused("Evidence known only after the assessment time")
        refs.append(
            EvidenceRef(
                evidence_id=str(row.id),
                evidence_type=EvidenceType(row.evidence_type),
                finality=Finality(row.finality),
                verification=Verification(latest.get(row.id, row.verification)),
                known_at=known,
            )
        )
    return refs


# --- wallets and roles ---------------------------------------------------------


@dataclass(frozen=True)
class RoleSpec:
    address: str
    role: WalletRole
    evidence_id: UUID
    known_at: datetime
    verification: Verification
    observed_at: datetime | None = None
    launch_mint: str | None = None


async def add_role(session: AsyncSession, spec: RoleSpec) -> bool:
    canonical(spec.address)
    return await insert_ignore(
        session,
        wallet_roles,
        {
            "id": uuid4(),
            "chain": CHAIN,
            "address": spec.address,
            "role": spec.role,
            "launch_mint": spec.launch_mint,
            "evidence_id": spec.evidence_id,
            "observed_at": spec.observed_at,
            "known_at": spec.known_at,
            "verification": spec.verification,
        },
        ["chain", "address", "role", "evidence_id"],
    )


_ONCHAIN_CREATOR: Final = frozenset(
    {WalletRole.CURVE_CREATOR.value, WalletRole.EVENT_CREATOR.value}
)
_VERIFICATION_RANK: Final = {
    Verification.VERIFIED_ONCHAIN: 0,
    Verification.MANUAL: 1,
    Verification.DERIVED: 2,
    Verification.PROVIDER_STATED: 3,
    Verification.EXTERNAL_UNVERIFIED: 4,
}


async def withdrawn_evidence(
    session: AsyncSession, ids: Iterable[UUID], *, as_of: datetime | None = None
) -> set[UUID]:
    """Evidence whose latest status (at `as_of`) is CONTRADICTED or RETRACTED."""
    wanted = list(dict.fromkeys(ids))
    latest: dict[UUID, str] = {}
    for start in range(0, len(wanted), 500):
        query = select(evidence_status.c.evidence_id, evidence_status.c.status).where(
            evidence_status.c.evidence_id.in_(wanted[start : start + 500])
        )
        if as_of is not None:
            query = query.where(evidence_status.c.changed_at <= as_of)
        for row in (await session.execute(query.order_by(evidence_status.c.changed_at))).all():
            latest[row.evidence_id] = row.status
    return {key for key, value in latest.items() if value in WITHDRAWN}


def summarise_roles(items: Sequence[Any], withdrawn: set[UUID]) -> dict[str, Any]:
    """Verification and sighting fields from observed roles (withdrawn evidence ignored).

    Each item has: verification, observed_at, evidence_id, slot."""
    standing = [item for item in items if item.evidence_id not in withdrawn]
    observed = [_utc(item.observed_at) for item in standing if item.observed_at is not None]
    verified_slots = [
        item.slot
        for item in standing
        if item.slot is not None and item.verification == Verification.VERIFIED_ONCHAIN
    ]
    best = (
        min(
            (Verification(item.verification) for item in standing),
            key=lambda value: _VERIFICATION_RANK.get(value, 9),
        )
        if standing
        else Verification.CONTRADICTED
    )
    return {
        "verification": best,
        "first_seen_at": min(observed) if observed else None,  # type: ignore[type-var]
        "last_seen_at": max(observed) if observed else None,  # type: ignore[type-var]
        "last_verified_slot": max(verified_slots) if verified_slots else None,
    }


def aware(value: datetime) -> datetime:
    """Refuse a naive time: it would be read as local time by the database driver."""
    if value.tzinfo is None:
        raise ClassificationRefused("Times must carry a time zone")
    return value


async def account_kind(session: AsyncSession, address: str) -> AddressKind:
    """The kind of one address with indexed lookups (never all mints): a mint is
    on the curve (looked up by the unique mint index); a curve account is a PDA."""
    mint = (
        await session.execute(
            select(launches.c.mint)
            .where(launches.c.chain == CHAIN, launches.c.mint == address)
            .limit(1)
        )
    ).scalar_one_or_none()
    curves: frozenset[str] = frozenset()
    if curve_point(address) is CurvePoint.OFF_CURVE:
        curve = (
            await session.execute(
                select(launches.c.curve_account).where(launches.c.curve_account == address).limit(1)
            )
        ).scalar_one_or_none()
        curves = frozenset({address}) if curve is not None else frozenset()
    return address_kind(
        address, mints=frozenset({address}) if mint is not None else frozenset(), curves=curves
    )


async def known_accounts(session: AsyncSession) -> tuple[frozenset[str], frozenset[str]]:
    rows = (await session.execute(select(launches.c.mint, launches.c.curve_account))).all()
    return (
        frozenset(row.mint for row in rows),
        frozenset(row.curve_account for row in rows if row.curve_account),
    )


async def refresh_wallets(session: AsyncSession, addresses: Iterable[str], now: datetime) -> int:
    """Recompute `wi_wallets` rows from roles and evidence (idempotent)."""
    wanted = sorted(set(addresses))
    if not wanted:
        return 0
    mints, curves = await known_accounts(session)
    count = 0
    for start in range(0, len(wanted), 500):
        chunk = wanted[start : start + 500]
        rows = (
            await session.execute(
                select(
                    wallet_roles.c.address,
                    wallet_roles.c.role,
                    wallet_roles.c.verification,
                    wallet_roles.c.observed_at,
                    wallet_roles.c.known_at,
                    wallet_roles.c.launch_mint,
                    wallet_roles.c.evidence_id,
                    evidence.c.slot,
                    evidence.c.source_key,
                    evidence.c.is_fixture,
                )
                .join(evidence, evidence.c.id == wallet_roles.c.evidence_id)
                .where(wallet_roles.c.chain == CHAIN, wallet_roles.c.address.in_(chunk))
            )
        ).all()
        grouped: dict[str, list[Any]] = {}
        for row in rows:
            grouped.setdefault(row.address, []).append(row)
        withdrawn = await withdrawn_evidence(session, [row.evidence_id for row in rows])
        role_mints = sorted({row.launch_mint for row in rows if row.launch_mint})
        conflicting: set[str] = set()
        for mint_start in range(0, len(role_mints), 500):
            conflicting |= set(
                (
                    await session.execute(
                        select(launches.c.mint).where(
                            launches.c.mint.in_(role_mints[mint_start : mint_start + 500]),
                            launches.c.creator_status == CreatorStatus.CONFLICTING,
                        )
                    )
                )
                .scalars()
                .all()
            )
        # A trader's sightings are its trades (`wi_wallet_activity`), not only
        # the first trade per source its role rests on.
        traded = {
            str(row.address): row
            for row in (
                await session.execute(
                    select(
                        wallet_activity.c.address,
                        wallet_activity.c.first_trade_at,
                        wallet_activity.c.last_trade_at,
                    ).where(wallet_activity.c.chain == CHAIN, wallet_activity.c.address.in_(chunk))
                )
            ).all()
        }
        for address, items in grouped.items():
            known = [_utc(item.known_at) for item in items]
            seen = summarise_roles(items, withdrawn)
            if address in traded:
                activity = traded[address]
                firsts = [v for v in (seen["first_seen_at"], _utc(activity.first_trade_at)) if v]
                lasts = [v for v in (seen["last_seen_at"], _utc(activity.last_trade_at)) if v]
                seen["first_seen_at"], seen["last_seen_at"] = min(firsts), max(lasts)
            values = {
                "address_kind": address_kind(address, mints=mints, curves=curves),
                **seen,
                "first_known_at": min(known),  # type: ignore[type-var]
                "last_known_at": max(known),  # type: ignore[type-var]
                "roles": sorted({item.role for item in items}),
                # A launch whose on-chain creator reads disagree is no one's verified launch.
                "creator_launches": len(
                    {
                        item.launch_mint
                        for item in items
                        if item.role in _ONCHAIN_CREATOR
                        and item.launch_mint
                        and item.launch_mint not in conflicting
                        and item.evidence_id not in withdrawn
                    }
                ),
                "claimed_launches": len(
                    {
                        item.launch_mint
                        for item in items
                        if item.role == WalletRole.CREATE_SIGNER_CLAIMED
                        and item.launch_mint
                        and item.evidence_id not in withdrawn
                    }
                ),
                "sources": sorted({item.source_key for item in items})[:MAX_SOURCES_PER_WALLET],
                "updated_at": now,
                "is_fixture": all(item.is_fixture for item in items),
            }
            inserted = await insert_ignore(
                session,
                wallets,
                {"chain": CHAIN, "address": address, **values},
                ["chain", "address"],
            )
            if not inserted:
                await session.execute(
                    update(wallets)
                    .where(wallets.c.chain == CHAIN, wallets.c.address == address)
                    .values(**values)
                )
            count += 1
    return count


async def mark_analyzed(session: AsyncSession, addresses: Iterable[str], at: datetime) -> None:
    wanted = sorted(set(addresses))
    for start in range(0, len(wanted), 500):
        await session.execute(
            update(wallets)
            .where(wallets.c.chain == CHAIN, wallets.c.address.in_(wanted[start : start + 500]))
            .values(last_analyzed_at=at, last_analysis_rules=RULES_VERSION)
        )


# --- launches (creator history) --------------------------------------------------


@dataclass
class LaunchSpec:
    mint: str
    first_known_at: datetime
    curve_account: str | None = None
    program_id: str | None = None
    launch_signature: str | None = None
    launch_slot: int | None = None
    launched_at: datetime | None = None
    launched_at_basis: str | None = None
    launch_mode: str = "UNKNOWN"
    mode_basis: str = "NOT_ASSESSED"
    mode_evidence_at: datetime | None = None
    price_quality: str = "UNKNOWN"
    liquidity_quality: str = "UNKNOWN"
    quality_evidence_at: datetime | None = None
    quality_rules_version: str | None = None
    mint_authority: str | None = None
    freeze_authority: str | None = None
    authority_status: str = "NOT_READ"
    authority_evidence_at: datetime | None = None
    holder_evidence: Mapping[str, Any] | None = None
    is_fixture: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


_MODE_KNOWN: Final = {"STANDARD", "MAYHEM"}


_MERGED_AS_GROUP: Final = frozenset(
    {
        "launch_mode",
        "mode_basis",
        "mode_evidence_at",
        "price_quality",
        "liquidity_quality",
        "quality_evidence_at",
        "quality_rules_version",
        "mint_authority",
        "freeze_authority",
        "authority_status",
        "authority_evidence_at",
    }
)


async def upsert_launch(
    session: AsyncSession, spec: LaunchSpec, now: datetime
) -> tuple[UUID, bool]:
    """One launch per (chain, mint) whatever the number of sources.

    A second source fills what the first left UNKNOWN; where two sources
    disagree on the mode, the launch's mode becomes UNKNOWN with the basis
    CONFLICTING_SOURCES (each source's view stays in `wi_launch_sources`).
    """
    canonical(spec.mint)
    values = {
        "curve_account": spec.curve_account,
        "program_id": spec.program_id,
        "launch_signature": spec.launch_signature,
        "launch_slot": spec.launch_slot,
        "launched_at": spec.launched_at,
        "launched_at_basis": spec.launched_at_basis,
        "launch_mode": spec.launch_mode,
        "mode_basis": spec.mode_basis,
        "mode_evidence_at": spec.mode_evidence_at,
        "price_quality": spec.price_quality,
        "liquidity_quality": spec.liquidity_quality,
        "quality_evidence_at": spec.quality_evidence_at,
        "quality_rules_version": spec.quality_rules_version,
        "mint_authority": spec.mint_authority,
        "freeze_authority": spec.freeze_authority,
        "authority_status": spec.authority_status,
        "authority_evidence_at": spec.authority_evidence_at,
        "holder_evidence": None
        if spec.holder_evidence is None
        else bounded_content(spec.holder_evidence),
    }
    created = await insert_ignore(
        session,
        launches,
        {
            "id": uuid4(),
            "chain": CHAIN,
            "mint": spec.mint,
            "first_known_at": spec.first_known_at,
            "creator_status": "UNKNOWN",
            "updated_at": now,
            "is_fixture": spec.is_fixture,
            **values,
        },
        ["chain", "mint"],
    )
    row = (
        await session.execute(
            select(launches).where(launches.c.chain == CHAIN, launches.c.mint == spec.mint)
        )
    ).one()
    if created:
        return row.id, True
    merged: dict[str, Any] = {}
    for name, value in values.items():
        if name in _MERGED_AS_GROUP:
            continue  # NULL there can be a reading (e.g. a revoked authority), not a gap
        current = getattr(row, name)
        if current is None and value is not None:
            merged[name] = value
    if (
        row.launch_mode in _MODE_KNOWN
        and spec.launch_mode in _MODE_KNOWN
        and row.launch_mode != spec.launch_mode
    ):
        merged.update(launch_mode="UNKNOWN", mode_basis="CONFLICTING_SOURCES")
    elif (
        row.launch_mode == "UNKNOWN"
        and row.mode_basis != "CONFLICTING_SOURCES"
        and spec.launch_mode in _MODE_KNOWN
    ):
        merged.update(
            launch_mode=spec.launch_mode,
            mode_basis=spec.mode_basis,
            mode_evidence_at=spec.mode_evidence_at,
        )
    if row.price_quality == "UNKNOWN" and spec.price_quality != "UNKNOWN":
        merged.update(
            price_quality=spec.price_quality,
            liquidity_quality=spec.liquidity_quality,
            quality_evidence_at=spec.quality_evidence_at,
            quality_rules_version=spec.quality_rules_version,
        )
    if row.authority_status == "NOT_READ" and spec.authority_status == "READ":
        merged.update(
            mint_authority=spec.mint_authority,
            freeze_authority=spec.freeze_authority,
            authority_status="READ",
            authority_evidence_at=spec.authority_evidence_at,
        )
    elif (
        row.authority_status == "READ"
        and spec.authority_status == "READ"
        and (row.mint_authority, row.freeze_authority)
        != (spec.mint_authority, spec.freeze_authority)
    ):
        merged.update(
            authority_status="CONFLICTING_SOURCES",
            authority_evidence_at=max(
                item
                for item in (_utc(row.authority_evidence_at), spec.authority_evidence_at)
                if item is not None
            )
            if (row.authority_evidence_at or spec.authority_evidence_at)
            else None,
        )
    first_known = _utc(row.first_known_at)
    if first_known is not None and spec.first_known_at < first_known:
        merged["first_known_at"] = spec.first_known_at
    if merged:
        merged["updated_at"] = now
        await session.execute(update(launches).where(launches.c.id == row.id).values(**merged))
    return row.id, False


async def add_launch_source(
    session: AsyncSession,
    launch_id: UUID,
    source_key: str,
    *,
    source_launch_id: UUID,
    first_detected_at: datetime,
    first_signature: str | None,
    facts: Mapping[str, Any],
    now: datetime,
) -> bool:
    return await insert_ignore(
        session,
        launch_sources,
        {
            "launch_id": launch_id,
            "source_key": source_key,
            "source_launch_id": source_launch_id,
            "first_detected_at": first_detected_at,
            "first_signature": first_signature,
            "facts": bounded_content(facts),
            "imported_at": now,
        },
        ["launch_id", "source_key"],
    )


async def add_outcome(session: AsyncSession, values: Mapping[str, Any]) -> bool:
    return await insert_ignore(
        session, launch_outcomes, dict(values), ["launch_id", "source_key", "window_seconds"]
    )


MAX_INCIDENT_WALLETS: Final = 1000

_CREATOR_ROLES: Final = (
    WalletRole.CURVE_CREATOR,
    WalletRole.EVENT_CREATOR,
    WalletRole.CREATE_SIGNER_CLAIMED,
)


async def creators_at(
    session: AsyncSession, mints: Iterable[str], *, as_of: datetime | None = None
) -> dict[str, tuple[CreatorStatus, str | None, str | None]]:
    """Each launch's (creator status, on-chain creator, claimed signer) from the
    creator roles known at `as_of`; withdrawn evidence carries nothing."""
    wanted = sorted(set(mints))
    result: dict[str, tuple[CreatorStatus, str | None, str | None]] = {}
    for start in range(0, len(wanted), 500):
        chunk = wanted[start : start + 500]
        query = (
            select(
                wallet_roles.c.launch_mint,
                wallet_roles.c.address,
                wallet_roles.c.role,
                wallet_roles.c.evidence_id,
                evidence.c.evidence_type,
                wallet_roles.c.known_at,
            )
            .join(evidence, evidence.c.id == wallet_roles.c.evidence_id)
            .where(
                wallet_roles.c.launch_mint.in_(chunk),
                wallet_roles.c.role.in_([role.value for role in _CREATOR_ROLES]),
            )
        )
        if as_of is not None:
            query = query.where(wallet_roles.c.known_at <= as_of)
        rows = (await session.execute(query.order_by(wallet_roles.c.known_at))).all()
        withdrawn = await withdrawn_evidence(
            session, [row.evidence_id for row in rows], as_of=as_of
        )
        grouped: dict[str, list[Any]] = {}
        for row in rows:
            if row.evidence_id not in withdrawn:
                grouped.setdefault(row.launch_mint, []).append(row)
        for mint in chunk:
            items = grouped.get(mint, [])
            observations = [
                CreatorObservation(
                    address=item.address,
                    role=WalletRole(item.role),
                    evidence_type=EvidenceType(item.evidence_type),
                    signing_key=curve_point(item.address) is CurvePoint.ON_CURVE,
                )
                for item in items
            ]
            status, address = creator_status(observations)
            claimed = next(
                (item.address for item in items if item.role == WalletRole.CREATE_SIGNER_CLAIMED),
                None,
            )
            result[mint] = (status, address, claimed)
    return result


async def refresh_creators(session: AsyncSession, mints: Iterable[str], now: datetime) -> None:
    """Recompute each launch's creator status from its creator roles."""
    for mint, (status, address, claimed) in (await creators_at(session, mints)).items():
        await session.execute(
            update(launches)
            .where(launches.c.chain == CHAIN, launches.c.mint == mint)
            .values(
                creator_status=status,
                creator_address=address,
                creator_claimed=claimed,
                updated_at=now,
            )
        )


# --- incidents -----------------------------------------------------------------


@dataclass(frozen=True)
class IncidentSpec:
    source_key: str
    incident_type: IncidentType
    summary: str
    known_at: datetime
    mint: str | None = None
    pool_or_curve: str | None = None
    event_at: datetime | None = None
    event_slot: int | None = None
    status: IncidentStatus = IncidentStatus.UNDER_REVIEW
    rationale: str = "Opened for review"
    rule: str | None = None
    evidence_ids: Sequence[UUID] = ()
    wallets: Sequence[tuple[str, str, UUID | None]] = ()  # (address, role, evidence id)
    symptoms: Sequence[str] = ()
    actor: str = "system"
    is_fixture: bool = False

    def key(self) -> str:
        return digest(
            self.source_key,
            self.incident_type,
            self.mint,
            self.pool_or_curve,
            self.event_slot,
            self.event_at,
        )


def _quality_of(refs: Sequence[EvidenceRef]) -> str:
    qualities = [evidence_quality(ref.evidence_type, ref.finality) for ref in refs]
    for level in ("HIGH", "MEDIUM", "LOW"):
        if level in qualities:
            return level
    return "UNKNOWN"


async def open_incident(
    session: AsyncSession, spec: IncidentSpec, now: datetime
) -> tuple[UUID, bool]:
    aware(spec.known_at)
    if len(spec.wallets) > MAX_INCIDENT_WALLETS:
        raise ClassificationRefused(f"An incident names at most {MAX_INCIDENT_WALLETS} wallets")
    refs = await evidence_refs(session, spec.evidence_ids, as_of=spec.known_at)
    check_incident_status(
        spec.status, evidence=refs, symptoms=spec.symptoms, rationale=spec.rationale, rule=spec.rule
    )
    key = spec.key()
    incident_id = uuid4()
    created = await insert_ignore(
        session,
        incidents,
        {
            "id": incident_id,
            "incident_key": key,
            "chain": CHAIN,
            "mint": spec.mint,
            "pool_or_curve": spec.pool_or_curve,
            "event_at": spec.event_at,
            "event_slot": spec.event_slot,
            "incident_type": spec.incident_type,
            "status": spec.status,
            "evidence_quality": _quality_of(refs),
            "source_key": spec.source_key,
            "summary": bounded_text(spec.summary),
            "rules_version": RULES_VERSION,
            "known_at": spec.known_at,
            "updated_at": now,
            "is_fixture": spec.is_fixture,
        },
        ["incident_key"],
    )
    found = (
        await session.execute(select(incidents.c.id).where(incidents.c.incident_key == key))
    ).scalar_one()
    if not created:
        return found, False
    await session.execute(
        incident_history.insert().values(
            id=uuid4(),
            incident_id=found,
            from_status=None,
            to_status=spec.status,
            rationale=bounded_text(spec.rationale, 1000),
            rule=spec.rule,
            evidence_ids=[str(item) for item in spec.evidence_ids],
            changed_at=spec.known_at,
            actor=bounded_text(spec.actor, 80),
            rules_version=RULES_VERSION,
        )
    )
    for evidence_id in spec.evidence_ids:
        await insert_ignore(
            session,
            incident_evidence,
            {"incident_id": found, "evidence_id": evidence_id},
            ["incident_id", "evidence_id"],
        )
    participants: list[str] = []
    for address, role, participant_evidence in spec.wallets:
        canonical(address)
        await insert_ignore(
            session,
            incident_wallets,
            {
                "incident_id": found,
                "chain": CHAIN,
                "address": address,
                "role": role,
                "evidence_id": participant_evidence,
            },
            ["incident_id", "chain", "address", "role"],
        )
        if participant_evidence is not None:  # a participant is registered only by evidence
            participant_row = (
                await session.execute(
                    select(evidence.c.verification).where(evidence.c.id == participant_evidence)
                )
            ).one_or_none()
            if participant_row is None:
                raise ClassificationRefused("A participant's evidence must exist")
            await add_role(
                session,
                RoleSpec(
                    address=address,
                    role=WalletRole.INCIDENT_PARTICIPANT,
                    evidence_id=participant_evidence,
                    known_at=spec.known_at,
                    verification=Verification(participant_row.verification),
                    launch_mint=spec.mint,
                ),
            )
            participants.append(address)
    await refresh_wallets(session, participants, now)
    return found, True


async def classify_incident(
    session: AsyncSession,
    incident_id: UUID,
    status: IncidentStatus,
    *,
    rationale: str,
    rule: str | None,
    evidence_ids: Sequence[UUID],
    actor: str,
    at: datetime,
    symptoms: Sequence[str] = (),
) -> None:
    """A status change, checked against the incident's evidence; history is appended."""
    aware(at)
    row = (
        await session.execute(select(incidents).where(incidents.c.id == incident_id))
    ).one_or_none()
    if row is None:
        raise ClassificationRefused("Unknown incident")
    attached = (
        (
            await session.execute(
                select(incident_evidence.c.evidence_id).where(
                    incident_evidence.c.incident_id == incident_id
                )
            )
        )
        .scalars()
        .all()
    )
    all_ids = list(dict.fromkeys([*attached, *evidence_ids]))
    refs = await evidence_refs(session, all_ids, as_of=at)
    check_incident_status(status, evidence=refs, symptoms=symptoms, rationale=rationale, rule=rule)
    for evidence_id in evidence_ids:
        await insert_ignore(
            session,
            incident_evidence,
            {"incident_id": incident_id, "evidence_id": evidence_id},
            ["incident_id", "evidence_id"],
        )
    await session.execute(
        incident_history.insert().values(
            id=uuid4(),
            incident_id=incident_id,
            from_status=row.status,
            to_status=status,
            rationale=bounded_text(rationale, 1000),
            rule=rule,
            evidence_ids=[str(item) for item in all_ids],
            changed_at=at,
            actor=bounded_text(actor, 80),
            rules_version=RULES_VERSION,
        )
    )
    await session.execute(
        update(incidents)
        .where(incidents.c.id == incident_id)
        .values(status=status, evidence_quality=_quality_of(refs), updated_at=at)
    )
    if row.status == IncidentStatus.CONFIRMED_RUG and status is not IncidentStatus.CONFIRMED_RUG:
        await _retract_rug_levels(session, incident_id, status, actor=actor, at=at)


async def _retract_rug_levels(
    session: AsyncSession, incident_id: UUID, status: IncidentStatus, *, actor: str, at: datetime
) -> None:
    """A rug no longer confirmed takes the CONFIRMED_RUG levels resting on it with it
    (appended RETRACTION rows; nothing is overwritten)."""
    participants = (
        (
            await session.execute(
                select(incident_wallets.c.address)
                .where(incident_wallets.c.incident_id == incident_id)
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    for address in participants:
        standing = await current_reputation(session, address, as_of=at)
        if (
            standing is None
            or standing.level != RiskLevel.CONFIRMED_RUG
            or str(incident_id) not in (standing.incident_ids or [])
        ):
            continue
        await session.execute(
            reputation.insert().values(
                id=uuid4(),
                chain=CHAIN,
                address=address,
                kind=AssessmentKind.RETRACTION,
                level=RiskLevel.UNKNOWN,
                rationale=bounded_text(
                    f"Incident {incident_id} reclassified to {status}; the CONFIRMED_RUG "
                    "level resting on it is retracted",
                    1000,
                ),
                confidence=Decimal(0),
                assessed_at=at,
                known_at=at,
                valid_from=at,
                valid_until=None,
                rules_version=RULES_VERSION,
                scope={"reason": "INCIDENT_RECLASSIFIED"},
                evidence_ids=[],
                incident_ids=[str(incident_id)],
                supersedes_id=standing.id,
                actor=bounded_text(actor, 80),
                is_fixture=standing.is_fixture,
            )
        )


# --- reputation ----------------------------------------------------------------


@dataclass(frozen=True)
class ReputationSpec:
    address: str
    level: RiskLevel
    rationale: str
    confidence: Decimal
    evidence_ids: Sequence[UUID]
    scope: Mapping[str, Any]
    assessed_at: datetime
    actor: str
    kind: AssessmentKind = AssessmentKind.ASSESSMENT
    supersedes_id: UUID | None = None
    valid_until: datetime | None = None
    incident_ids: Sequence[UUID] = ()
    linked_edge_id: UUID | None = None
    is_fixture: bool = False


def service_role_in_force(moment: datetime | None) -> list[Any]:
    """Conditions for a service role in force (and known) at `moment`; None = now."""
    point = moment or datetime.now(UTC)
    return [
        service_roles.c.valid_from <= point,
        or_(service_roles.c.valid_until.is_(None), service_roles.c.valid_until > point),
        service_roles.c.known_at <= point,
        or_(service_roles.c.ended_at.is_(None), service_roles.c.ended_at > point),
    ]


async def service_addresses(
    session: AsyncSession,
    addresses: Iterable[str],
    *,
    as_of: datetime | None = None,
    include_fixture: bool = True,
) -> set[str]:
    """Addresses with a service role in force (`wi_service_roles`) or a service
    label (`wi_service_labels`), as known at `as_of` (None = now). A real
    analysis passes `include_fixture=False`: synthetic labels never steer it."""
    wanted = sorted(set(addresses))
    found: set[str] = set()
    for start in range(0, len(wanted), 500):
        chunk = wanted[start : start + 500]
        legacy = select(service_labels.c.address).where(
            service_labels.c.chain == CHAIN, service_labels.c.address.in_(chunk)
        )
        if as_of is not None:
            legacy = legacy.where(service_labels.c.known_at <= as_of)
        if not include_fixture:
            legacy = legacy.where(
                service_labels.c.source_key.in_(
                    select(sources.c.source_key).where(sources.c.is_fixture.is_(False))
                )
            )
        found.update((await session.execute(legacy)).scalars())
        roles = select(service_roles.c.address).where(
            service_roles.c.chain == CHAIN,
            service_roles.c.address.in_(chunk),
            *service_role_in_force(as_of),
        )
        if not include_fixture:
            roles = roles.where(service_roles.c.is_fixture.is_(False))
        found.update((await session.execute(roles)).scalars())
    return found


MAX_REPUTATION_ROWS: Final = 1000  # assessments per wallet read back (bounded)


async def incident_status_at(
    session: AsyncSession, incident_ids: Iterable[UUID], at: datetime
) -> dict[UUID, str]:
    """Each incident's status as it stood at `at` (from its history, not today's row)."""
    wanted = list(dict.fromkeys(incident_ids))
    if not wanted:
        return {}
    rows = (
        await session.execute(
            select(incident_history.c.incident_id, incident_history.c.to_status)
            .where(incident_history.c.incident_id.in_(wanted), incident_history.c.changed_at <= at)
            .order_by(incident_history.c.changed_at)
        )
    ).all()
    status: dict[UUID, str] = {}
    for row in rows:
        status[row.incident_id] = row.to_status
    return status


async def current_reputation(
    session: AsyncSession, address: str, *, as_of: datetime | None = None
) -> Any | None:
    """The latest assessment known at `as_of` that is still valid; None = UNKNOWN."""
    query = select(reputation).where(reputation.c.chain == CHAIN, reputation.c.address == address)
    if as_of is not None:
        query = query.where(reputation.c.known_at <= as_of)
    rows = (
        await session.execute(
            query.order_by(reputation.c.known_at.desc(), reputation.c.assessed_at.desc()).limit(
                MAX_REPUTATION_ROWS
            )
        )
    ).all()[::-1]
    superseded = {row.supersedes_id for row in rows if row.supersedes_id is not None}
    standing = [row for row in rows if row.id not in superseded]
    if not standing:
        return None
    latest = standing[-1]
    if latest.kind == AssessmentKind.RETRACTION:
        return None
    moment = as_of or datetime.now(UTC)
    until = _utc(latest.valid_until)
    if until is not None and until <= moment:
        return None
    return latest


async def record_reputation(
    session: AsyncSession, spec: ReputationSpec, *, now: datetime | None = None
) -> UUID:
    """Append one assessment. `known_at` is when it is recorded (`now`), never the
    caller's `assessed_at`: an assessment cannot be back-dated into the past."""
    canonical(spec.address)
    recorded = aware(now or datetime.now(UTC))
    aware(spec.assessed_at)
    if spec.valid_until is not None:
        aware(spec.valid_until)
    if spec.assessed_at > recorded:
        raise ClassificationRefused("An assessment cannot be made in the future")
    kind_of_address = await account_kind(session, spec.address)
    if spec.level is not RiskLevel.UNKNOWN and not can_hold_wallet_role(kind_of_address):
        raise ClassificationRefused(
            f"A {kind_of_address} is not a wallet; no risk level is given to it"
        )
    registered = (
        await session.execute(
            select(wallets.c.address).where(
                wallets.c.chain == CHAIN, wallets.c.address == spec.address
            )
        )
    ).scalar_one_or_none()
    if registered is None:
        raise ClassificationRefused(
            "Not in the wallet memory: an address is registered by evidence before it is assessed"
        )
    # History is linear: no assessment is slipped in before the last recorded one.
    last_recorded = (
        await session.execute(
            select(func.max(reputation.c.known_at)).where(
                reputation.c.chain == CHAIN, reputation.c.address == spec.address
            )
        )
    ).scalar()
    if last_recorded is not None and spec.assessed_at < _utc(last_recorded):  # type: ignore[operator]
        raise ClassificationRefused(
            "The assessment time precedes the wallet's last recorded assessment"
        )
    # Every input must hold at the assessment time (no look-ahead) *and* still
    # hold when it is recorded (nothing withdrawn meanwhile is used).
    await evidence_refs(session, spec.evidence_ids, as_of=spec.assessed_at)
    refs = await evidence_refs(session, spec.evidence_ids, as_of=recorded)
    standing = await current_reputation(session, spec.address, as_of=recorded)
    if spec.kind is AssessmentKind.ASSESSMENT and standing is not None:
        raise ClassificationRefused(
            "The wallet already has a standing assessment: correct or retract it"
        )
    if spec.kind is not AssessmentKind.ASSESSMENT and (
        standing is None or spec.supersedes_id != standing.id
    ):
        raise ClassificationRefused(
            "A correction or retraction supersedes the wallet's standing assessment"
        )
    linked_from: RiskLevel | None = None
    linked_ref: EvidenceRef | None = None
    via_service = False
    hops: int | None = None
    if spec.level is RiskLevel.LINKED_RISK:
        if spec.linked_edge_id is None:
            raise ClassificationRefused("LINKED_RISK needs the evidenced edge it rests on")
        edge = (
            await session.execute(select(edges).where(edges.c.id == spec.linked_edge_id))
        ).one_or_none()
        if edge is None or spec.address not in {edge.source_address, edge.target_address}:
            raise ClassificationRefused("The edge does not touch this wallet")
        if Relation(edge.relation) not in FUNDING_RELATIONS:
            raise ClassificationRefused("Only value-moving edges can link risk")
        if _utc(edge.known_at) > spec.assessed_at:  # type: ignore[operator]
            raise ClassificationRefused("The edge was known only after the assessment time")
        other = edge.target_address if edge.source_address == spec.address else edge.source_address
        via_service = bool(await service_addresses(session, [spec.address, other]))
        levels = set()
        for moment in (spec.assessed_at, recorded):
            other_level = await current_reputation(session, other, as_of=moment)
            levels.add(
                RiskLevel(other_level.level) if other_level is not None else RiskLevel.UNKNOWN
            )
        linked_from = levels.pop() if len(levels) == 1 else RiskLevel.UNKNOWN
        hops = 1
        await evidence_refs(session, [edge.evidence_id], as_of=spec.assessed_at)
        linked_ref = (await evidence_refs(session, [edge.evidence_id], as_of=recorded))[0]
        if edge.evidence_id not in spec.evidence_ids:
            refs.append(linked_ref)
    confirmed: list[str] = []
    if spec.level is RiskLevel.CONFIRMED_RUG:
        rows = (
            (
                await session.execute(
                    select(incidents.c.id)
                    .join(incident_wallets, incident_wallets.c.incident_id == incidents.c.id)
                    .where(
                        incidents.c.id.in_(list(spec.incident_ids)),
                        incident_wallets.c.address == spec.address,
                    )
                )
            )
            .scalars()
            .all()
        )
        then = await incident_status_at(session, rows, spec.assessed_at)
        still = await incident_status_at(session, rows, recorded)
        confirmed = [
            str(item)
            for item in rows
            if then.get(item) == IncidentStatus.CONFIRMED_RUG
            and still.get(item) == IncidentStatus.CONFIRMED_RUG
        ]
    check_reputation(
        ReputationInput(
            level=spec.level,
            rationale=spec.rationale,
            confidence=spec.confidence,
            evidence=refs,
            scope=spec.scope,
            confirmed_incident_ids=confirmed,
            linked_from_level=linked_from,
            linked_via_service=via_service,
            linked_hops=hops,
            linked_edge_evidence=linked_ref,
        )
    )
    if spec.kind is AssessmentKind.RETRACTION and spec.level is not RiskLevel.UNKNOWN:
        raise ClassificationRefused("A retraction leaves the wallet UNKNOWN")
    new_id = uuid4()
    await session.execute(
        reputation.insert().values(
            id=new_id,
            chain=CHAIN,
            address=spec.address,
            kind=spec.kind,
            level=spec.level,
            rationale=bounded_text(spec.rationale, 1000),
            confidence=spec.confidence,
            assessed_at=spec.assessed_at,
            known_at=recorded,
            valid_from=spec.assessed_at,
            valid_until=spec.valid_until,
            rules_version=RULES_VERSION,
            scope=bounded_content(spec.scope),
            evidence_ids=[str(item) for item in spec.evidence_ids],
            incident_ids=confirmed or [str(item) for item in spec.incident_ids],
            supersedes_id=spec.supersedes_id,
            actor=bounded_text(spec.actor, 80),
            is_fixture=spec.is_fixture,
        )
    )
    return new_id


# --- labels and edges ----------------------------------------------------------


async def add_service_label(
    session: AsyncSession,
    *,
    address: str,
    kind: ServiceKind,
    label: str,
    source_key: str,
    evidence_id: UUID,
    known_at: datetime,
    verification: Verification,
) -> bool:
    canonical(address)
    return await insert_ignore(
        session,
        service_labels,
        {
            "id": uuid4(),
            "chain": CHAIN,
            "address": address,
            "service_kind": kind,
            "label": bounded_text(label, 120),
            "source_key": source_key,
            "verification": verification,
            "evidence_id": evidence_id,
            "known_at": known_at,
        },
        ["chain", "address", "service_kind", "source_key"],
    )


async def add_external_label(
    session: AsyncSession,
    *,
    subject_kind: str,
    subject: str,
    label: str,
    detail: Mapping[str, Any],
    source_key: str,
    row_key: str,
    evidence_id: UUID,
    known_at: datetime,
) -> bool:
    """An external claim, stored as EXTERNAL_UNVERIFIED; never an incident verdict."""
    canonical(subject)
    return await insert_ignore(
        session,
        external_labels,
        {
            "id": uuid4(),
            "chain": CHAIN,
            "subject_kind": subject_kind,
            "subject": subject,
            "label": bounded_text(label, 60),
            "detail": bounded_content(detail),
            "source_key": source_key,
            "row_key": row_key,
            "verification": Verification.EXTERNAL_UNVERIFIED,
            "evidence_id": evidence_id,
            "known_at": known_at,
        },
        ["source_key", "row_key"],
    )


@dataclass(frozen=True)
class EdgeSpec:
    source_address: str
    target_address: str
    relation: Relation
    evidence_id: UUID
    source_key: str
    known_at: datetime
    asset: str | None = None
    amount_raw: int | None = None
    signature: str | None = None
    instruction_index: int | None = None
    inner_instruction_index: int | None = None
    slot: int | None = None
    occurred_at: datetime | None = None
    is_fixture: bool = False

    def key(self) -> str:
        return digest(
            self.source_key,
            self.source_address,
            self.target_address,
            self.relation,
            self.asset,
            self.signature,
            self.instruction_index,
            self.inner_instruction_index,
        )


async def add_edge(session: AsyncSession, spec: EdgeSpec) -> tuple[UUID, bool]:
    """Only an edge an evidence row proves: a transfer needs its own transaction."""
    aware(spec.known_at)
    canonical(spec.source_address)
    canonical(spec.target_address)
    if spec.source_address == spec.target_address:
        raise ClassificationRefused("An edge joins two different addresses")
    row = (
        await session.execute(select(evidence).where(evidence.c.id == spec.evidence_id))
    ).one_or_none()
    if row is None:
        raise ClassificationRefused("An edge needs existing evidence")
    if spec.relation in TRANSFER_RELATIONS:
        if row.evidence_type != EvidenceType.ONCHAIN_TRANSACTION:
            raise ClassificationRefused(
                f"{spec.relation} needs an on-chain transaction as evidence"
            )
        if not spec.signature or row.signature != spec.signature:
            raise ClassificationRefused("The edge's signature must be its evidence's transaction")
        if spec.relation is not Relation.FEE_PAYER and (
            spec.amount_raw is None or spec.amount_raw <= 0
        ):
            raise ClassificationRefused("A transfer edge needs a positive amount")
    if spec.relation is Relation.COMMON_CONTROL_SUSPECTED and row.evidence_type not in {
        EvidenceType.MANUAL_ASSESSMENT,
        EvidenceType.DERIVED_OBSERVATION,
    }:
        raise ClassificationRefused("Suspected common control is a documented assessment")
    key = spec.key()
    created = await insert_ignore(
        session,
        edges,
        {
            "id": uuid4(),
            "edge_key": key,
            "chain": CHAIN,
            "source_address": spec.source_address,
            "target_address": spec.target_address,
            "relation": spec.relation,
            "asset": spec.asset,
            "amount_raw": spec.amount_raw,
            "signature": spec.signature,
            "instruction_index": spec.instruction_index,
            "inner_instruction_index": spec.inner_instruction_index,
            "slot": spec.slot,
            "occurred_at": spec.occurred_at,
            "known_at": spec.known_at,
            "source_key": spec.source_key,
            "finality": row.finality,
            "evidence_quality": row.quality,
            "evidence_id": spec.evidence_id,
            "is_fixture": spec.is_fixture,
        },
        ["edge_key"],
    )
    found = (await session.execute(select(edges.c.id).where(edges.c.edge_key == key))).scalar_one()
    if spec.relation in FUNDING_RELATIONS:  # both ends enter the register, as observed roles
        for address, role in (
            (spec.source_address, WalletRole.FUNDER),
            (spec.target_address, WalletRole.FUNDED),
        ):
            await add_role(
                session,
                RoleSpec(
                    address=address,
                    role=role,
                    evidence_id=spec.evidence_id,
                    known_at=spec.known_at,
                    verification=Verification(row.verification),
                    observed_at=spec.occurred_at,
                ),
            )
        await refresh_wallets(session, [spec.source_address, spec.target_address], spec.known_at)
    return found, created


__all__ = [
    "EdgeSpec",
    "EvidenceSpec",
    "IncidentSpec",
    "LaunchSpec",
    "ReputationSpec",
    "RoleSpec",
    "SourceSpec",
    "add_edge",
    "add_evidence",
    "add_external_label",
    "add_launch_source",
    "add_outcome",
    "add_role",
    "add_service_label",
    "bounded_content",
    "bounded_text",
    "classify_incident",
    "current_reputation",
    "ensure_source",
    "evidence_refs",
    "insert_ignore",
    "mark_analyzed",
    "open_incident",
    "record_reputation",
    "refresh_creators",
    "refresh_wallets",
    "service_addresses",
    "service_role_in_force",
    "set_evidence_status",
    "upsert_launch",
]
