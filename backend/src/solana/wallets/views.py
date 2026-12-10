"""Read-only views of the wallet memory for the API and the cockpit.

Lists are paginated (limit ≤ 200, offset ≤ 100 000) and ordered on indexed
columns; detail sections are capped. Nothing here writes. `as_of` hides what
was not known at that time (rows with `known_at` later, launch modes and
qualities whose evidence came later, outcomes measured later), so a backtest
that asks "what did we know then" gets exactly that.

Risk levels: a wallet without a valid assessment is UNKNOWN — and UNKNOWN is
shown as UNKNOWN, never as clean.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.rules import (
    CHAIN,
    FUNDING_RELATIONS,
    RULES_VERSION,
    AssessmentKind,
    CreatorStatus,
    RiskLevel,
    WalletRole,
)
from src.solana.wallets.sql import (
    edges,
    evidence,
    evidence_status,
    external_labels,
    import_runs,
    incident_history,
    incident_wallets,
    incidents,
    launch_outcomes,
    launches,
    reputation,
    service_labels,
    sources,
    wallet_roles,
    wallets,
)
from src.solana.wallets.store import (
    creators_at,
    current_reputation,
    incident_status_at,
    summarise_roles,
    withdrawn_evidence,
)

MAX_LIMIT: Final = 200
DETAIL_CAP: Final = 100
CREATOR_STATUSES_VERIFIED: Final = ("VERIFIED_ONCHAIN_ACCOUNT", "VERIFIED_ONCHAIN_EVENT")
MISSING_ALWAYS: Final = (
    "FUNDING_EDGES: no transfer history was read (no getSignaturesForAddress / getTransaction)",
    "TRADE_HISTORY: only LIVE01's short trade sample; LIVE02 recorded no trades",
    "HOLDER_OWNERS: holder reads are aggregates; owner addresses were not stored",
    "PUMPSWAP: post-migration pools are not observed",
)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    found = _utc(value)
    return None if found is None else found.isoformat()


def _page(limit: int, offset: int) -> tuple[int, int]:
    if not 1 <= limit <= MAX_LIMIT or not 0 <= offset <= 100_000:
        raise ValueError("limit 1..200, offset 0..100000")
    return limit, offset


SIGHTING_CAP: Final = 5000  # role rows read to rebuild an as-of summary (bounded)
CREATOR_ROLE_NAMES: Final = [
    WalletRole.CURVE_CREATOR.value,
    WalletRole.EVENT_CREATOR.value,
    WalletRole.CREATE_SIGNER_CLAIMED.value,
]
ONCHAIN_CREATOR_ROLE_NAMES: Final = {WalletRole.CURVE_CREATOR.value, WalletRole.EVENT_CREATOR.value}
FUNDING_RELATION_NAMES: Final = {item.value for item in FUNDING_RELATIONS}


def _risk_level(row: Any | None, moment: datetime) -> str:
    if row is None or row.kind == AssessmentKind.RETRACTION:
        return RiskLevel.UNKNOWN
    until = _utc(row.valid_until)
    if until is not None and until <= moment:
        return RiskLevel.UNKNOWN
    return str(row.level)


class WalletViews:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def _group(self, session: AsyncSession, column: Any) -> dict[Any, int]:
        rows = (await session.execute(select(column, func.count()).group_by(column))).all()
        return {row[0]: int(row[1]) for row in rows}

    async def _scalar(self, session: AsyncSession, query: Any) -> int:
        return int((await session.execute(query)).scalar() or 0)

    async def _latest_reputation(
        self, session: AsyncSession, addresses: Sequence[str], as_of: datetime | None
    ) -> dict[str, Any]:
        latest: dict[str, Any] = {}
        wanted = list(dict.fromkeys(addresses))
        for start in range(0, len(wanted), 500):  # bounded parameter lists
            query = select(reputation).where(
                reputation.c.chain == CHAIN,
                reputation.c.address.in_(wanted[start : start + 500]),
            )
            if as_of is not None:
                query = query.where(reputation.c.known_at <= as_of)
            rows = (
                await session.execute(
                    query.order_by(reputation.c.known_at, reputation.c.assessed_at)
                )
            ).all()
            superseded = {row.supersedes_id for row in rows if row.supersedes_id is not None}
            for row in rows:
                if row.id not in superseded:
                    latest[row.address] = row
        return latest

    async def summary(self, *, now: datetime) -> dict[str, Any]:
        async with self.sessions() as session:
            count = func.count()
            wallet_kinds = await self._group(session, wallets.c.address_kind)
            role_rows = (
                await session.execute(
                    select(
                        wallet_roles.c.role, func.count(func.distinct(wallet_roles.c.address))
                    ).group_by(wallet_roles.c.role)
                )
            ).all()
            launch_total = await self._scalar(session, select(count).select_from(launches))
            by_mode = await self._group(session, launches.c.launch_mode)
            by_creator_status = await self._group(session, launches.c.creator_status)
            verified_creators = await self._scalar(
                session,
                select(func.count(func.distinct(launches.c.creator_address))).where(
                    launches.c.creator_status.in_(CREATOR_STATUSES_VERIFIED)
                ),
            )
            pda_creator_fields = await self._scalar(
                session,
                select(func.count(func.distinct(launches.c.creator_address))).where(
                    launches.c.creator_status == "CREATOR_FIELD_IS_PDA"
                ),
            )
            claimed_creators = await self._scalar(
                session, select(func.count(func.distinct(launches.c.creator_claimed)))
            )
            claimed_only = await self._scalar(
                session,
                select(func.count())
                .select_from(wallets)
                .where(wallets.c.claimed_launches > 0, wallets.c.creator_launches == 0),
            )
            repeat_verified = await self._scalar(
                session,
                select(func.count())
                .select_from(wallets)
                .where(wallets.c.creator_launches >= 2, wallets.c.address_kind == "SIGNING_KEY"),
            )
            repeat_claimed = await self._scalar(
                session,
                select(func.count()).select_from(wallets).where(wallets.c.claimed_launches >= 2),
            )
            claim_mismatch = await self._scalar(
                session,
                select(func.count())
                .select_from(launches)
                .where(
                    launches.c.creator_claimed.is_not(None),
                    launches.c.creator_address.is_not(None),
                    launches.c.creator_claimed != launches.c.creator_address,
                ),
            )
            mismatch_rows = (
                await session.execute(
                    select(launches.c.creator_status, func.count())
                    .where(
                        launches.c.creator_claimed.is_not(None),
                        or_(
                            launches.c.creator_address.is_(None),
                            launches.c.creator_claimed != launches.c.creator_address,
                        ),
                    )
                    .group_by(launches.c.creator_status)
                )
            ).all()
            evidence_by_type = await self._group(session, evidence.c.evidence_type)
            evidence_by_quality = await self._group(session, evidence.c.quality)
            incidents_by_status = await self._group(session, incidents.c.status)
            incidents_by_type = await self._group(session, incidents.c.incident_type)
            labels_by_label = await self._group(session, external_labels.c.label)
            services = await self._scalar(
                session, select(func.count(func.distinct(service_labels.c.address)))
            )
            edge_rows = {
                row[0]: int(row[1])
                for row in (
                    await session.execute(
                        select(edges.c.is_fixture, func.count())
                        .where(edges.c.relation.in_([item.value for item in FUNDING_RELATIONS]))
                        .group_by(edges.c.is_fixture)
                    )
                ).all()
            }
            assessed = (
                (await session.execute(select(reputation.c.address).distinct())).scalars().all()
            )
            latest = await self._latest_reputation(session, list(assessed), None)
            wallet_total = sum(wallet_kinds.values())
            levels: dict[str, int] = {level.value: 0 for level in RiskLevel}
            for row in latest.values():
                levels[_risk_level(row, now)] += 1
            levels[RiskLevel.UNKNOWN] += wallet_total - len(latest)
            outcome_total = await self._scalar(session, select(count).select_from(launch_outcomes))
            outcome_comparable = await self._scalar(
                session,
                select(count)
                .select_from(launch_outcomes)
                .where(launch_outcomes.c.comparable.is_(True)),
            )
            authority_read = await self._scalar(
                session,
                select(count).select_from(launches).where(launches.c.authority_status == "READ"),
            )
            holders = await self._scalar(
                session,
                select(count).select_from(launches).where(launches.c.holder_evidence.is_not(None)),
            )
            source_rows = (
                await session.execute(select(sources).order_by(sources.c.first_imported_at))
            ).all()
            run_count = await self._scalar(session, select(count).select_from(import_runs))
        funding_real = int(edge_rows.get(False, 0))
        missing = list(MISSING_ALWAYS)
        if funding_real == 0:
            missing.insert(0, "NO_FUNDING_EVIDENCE: the memory holds no evidenced funding edge")
        return {
            "available": True,
            "rules_version": RULES_VERSION,
            "wallets": {"total": wallet_total, "by_kind": wallet_kinds},
            "roles": {row[0]: int(row[1]) for row in role_rows},
            "creators": {
                "verified_onchain": verified_creators,
                "creator_field_is_pda": pda_creator_fields,
                "claimed_by_provider": claimed_creators,
                "provider_claim_only": claimed_only,
                "repeat_verified": repeat_verified,
                "repeat_claimed": repeat_claimed,
                "launches_claim_differs_from_onchain": claim_mismatch,
                "claim_differs_by_creator_status": {row[0]: int(row[1]) for row in mismatch_rows},
                "note": "A provider-claimed signer is not a verified creator; an on-chain creator "
                "field that is a PDA cannot sign, so no wallet is established by it.",
            },
            "launches": {
                "total": launch_total,
                "by_mode": by_mode,
                "by_creator_status": by_creator_status,
                "authority_read": authority_read,
                "holder_aggregates": holders,
            },
            "outcomes": {"windows": outcome_total, "comparable": outcome_comparable},
            "evidence": {"by_type": evidence_by_type, "by_quality": evidence_by_quality},
            "incidents": {"by_status": incidents_by_status, "by_type": incidents_by_type},
            "external_labels": {
                "by_label": labels_by_label,
                "verification": "EXTERNAL_UNVERIFIED",
                "note": "External claims; never converted into incidents or risk levels.",
            },
            "risk_levels": levels,
            "risk_note": "UNKNOWN is not risk-free. CLEAN_HISTORY means nothing was found in the "
            "stated scope only. No level approves a trade.",
            "service_wallets": services,
            "funding_edges": {"real": funding_real, "fixture": int(edge_rows.get(True, 0))},
            "missing_evidence": missing,
            "sources": [
                {
                    "source_key": row.source_key,
                    "kind": row.kind,
                    "label": row.label,
                    "license": row.license,
                    "first_imported_at": _iso(row.first_imported_at),
                    "is_fixture": row.is_fixture,
                }
                for row in source_rows[:50]
            ],
            "import_runs": run_count,
        }

    async def wallet_list(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        role: str | None = None,
        kind: str | None = None,
        creators_only: bool = False,
    ) -> dict[str, Any]:
        limit, offset = _page(limit, offset)
        query = select(wallets).where(wallets.c.chain == CHAIN)
        if kind is not None:
            query = query.where(wallets.c.address_kind == kind)
        if role is not None:
            query = query.where(
                select(wallet_roles.c.id)
                .where(
                    wallet_roles.c.chain == wallets.c.chain,
                    wallet_roles.c.address == wallets.c.address,
                    wallet_roles.c.role == role,
                )
                .exists()
            )
        if creators_only:
            query = query.where(or_(wallets.c.creator_launches > 0, wallets.c.claimed_launches > 0))
            order = (
                wallets.c.creator_launches.desc(),
                wallets.c.claimed_launches.desc(),
                wallets.c.address,
            )
        else:
            order = (wallets.c.last_known_at.desc(), wallets.c.address)  # type: ignore[assignment]
        async with self.sessions() as session:
            rows = (
                await session.execute(query.order_by(*order).limit(limit + 1).offset(offset))
            ).all()
            page = rows[:limit]
            latest = await self._latest_reputation(session, [row.address for row in page], None)
        moment = datetime.now(UTC)
        return {
            "items": [
                {
                    "address": row.address,
                    "address_kind": row.address_kind,
                    "roles": row.roles,
                    "creator_launches": row.creator_launches,
                    "claimed_launches": row.claimed_launches,
                    "verification": row.verification,
                    "first_seen_at": _iso(row.first_seen_at),
                    "last_seen_at": _iso(row.last_seen_at),
                    "last_verified_slot": row.last_verified_slot,
                    "last_analyzed_at": _iso(row.last_analyzed_at),
                    "risk_level": _risk_level(latest.get(row.address), moment),
                    "is_fixture": row.is_fixture,
                }
                for row in page
            ],
            "limit": limit,
            "offset": offset,
            "has_more": len(rows) > limit,
        }

    async def wallet(self, address: str, *, as_of: datetime | None = None) -> dict[str, Any] | None:
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(wallets).where(wallets.c.chain == CHAIN, wallets.c.address == address)
                )
            ).one_or_none()
            if row is None:
                return None
            if as_of is not None and _utc(row.first_known_at) > as_of:  # type: ignore[operator]
                return None
            role_query = select(wallet_roles).where(
                wallet_roles.c.chain == CHAIN, wallet_roles.c.address == address
            )
            if as_of is not None:
                role_query = role_query.where(wallet_roles.c.known_at <= as_of)
            roles = (
                await session.execute(
                    role_query.order_by(wallet_roles.c.known_at).limit(DETAIL_CAP + 1)
                )
            ).all()
            sighting_truncated = False
            sighting = dict(
                verification=row.verification,
                first_seen_at=row.first_seen_at,
                last_seen_at=row.last_seen_at,
                last_verified_slot=row.last_verified_slot,
            )
            if as_of is not None:  # what was known then, not today's summary
                seen = (
                    await session.execute(
                        select(
                            wallet_roles.c.verification,
                            wallet_roles.c.observed_at,
                            wallet_roles.c.evidence_id,
                            evidence.c.slot,
                        )
                        .join(evidence, evidence.c.id == wallet_roles.c.evidence_id)
                        .where(
                            wallet_roles.c.chain == CHAIN,
                            wallet_roles.c.address == address,
                            wallet_roles.c.known_at <= as_of,
                        )
                        .order_by(wallet_roles.c.known_at)
                        .limit(SIGHTING_CAP + 1)
                    )
                ).all()
                sighting_truncated = len(seen) > SIGHTING_CAP
                seen = seen[:SIGHTING_CAP]
                sighting = summarise_roles(
                    seen,
                    await withdrawn_evidence(
                        session, [item.evidence_id for item in seen], as_of=as_of
                    ),
                )
            creator_role_query = select(wallet_roles.c.launch_mint, wallet_roles.c.role).where(
                wallet_roles.c.chain == CHAIN,
                wallet_roles.c.address == address,
                wallet_roles.c.launch_mint.is_not(None),
                wallet_roles.c.role.in_(CREATOR_ROLE_NAMES),
            )
            if as_of is not None:
                creator_role_query = creator_role_query.where(wallet_roles.c.known_at <= as_of)
            launch_query = select(launches).where(
                launches.c.chain == CHAIN,
                launches.c.mint.in_(
                    creator_role_query.with_only_columns(wallet_roles.c.launch_mint)
                ),
            )
            if as_of is not None:
                launch_query = launch_query.where(launches.c.first_known_at <= as_of)
            created = (
                await session.execute(
                    launch_query.order_by(launches.c.launched_at.desc()).limit(DETAIL_CAP + 1)
                )
            ).all()
            launch_ids = [item.id for item in created[:DETAIL_CAP]]
            shown_mints = [item.mint for item in created[:DETAIL_CAP]]
            own_roles: dict[str, set[str]] = {}
            if shown_mints:
                for item in (
                    await session.execute(
                        creator_role_query.where(wallet_roles.c.launch_mint.in_(shown_mints))
                    )
                ).all():
                    own_roles.setdefault(item.launch_mint, set()).add(item.role)
            creators = (
                await creators_at(session, shown_mints, as_of=as_of)
                if as_of is not None
                else {
                    item.mint: (
                        CreatorStatus(item.creator_status),
                        item.creator_address,
                        item.creator_claimed,
                    )
                    for item in created[:DETAIL_CAP]
                }
            )
            outcome_rows: list[Any] = []
            if launch_ids:
                outcome_query = select(launch_outcomes).where(
                    launch_outcomes.c.launch_id.in_(launch_ids)
                )
                if as_of is not None:
                    outcome_query = outcome_query.where(
                        launch_outcomes.c.measured_at.is_not(None),
                        launch_outcomes.c.measured_at <= as_of,
                    )
                outcome_rows = list((await session.execute(outcome_query)).all())
            evidence_query = select(evidence).where(
                evidence.c.chain == CHAIN, evidence.c.subject == address
            )
            if as_of is not None:
                evidence_query = evidence_query.where(evidence.c.known_at <= as_of)
            evidence_rows = (
                await session.execute(
                    evidence_query.order_by(evidence.c.known_at).limit(DETAIL_CAP + 1)
                )
            ).all()
            ids = [item.id for item in evidence_rows[:DETAIL_CAP]]
            status_rows: list[Any] = []
            if ids:
                status_query = select(evidence_status).where(evidence_status.c.evidence_id.in_(ids))
                if as_of is not None:
                    status_query = status_query.where(evidence_status.c.changed_at <= as_of)
                status_rows = list(
                    (
                        await session.execute(status_query.order_by(evidence_status.c.changed_at))
                    ).all()
                )
            rep_query = select(reputation).where(
                reputation.c.chain == CHAIN, reputation.c.address == address
            )
            if as_of is not None:
                rep_query = rep_query.where(reputation.c.known_at <= as_of)
            history = (
                await session.execute(
                    rep_query.order_by(
                        reputation.c.known_at.desc(), reputation.c.assessed_at.desc()
                    ).limit(DETAIL_CAP + 1)
                )
            ).all()[::-1]
            current = await current_reputation(session, address, as_of=as_of)
            incident_query = (
                select(incidents, incident_wallets.c.role)
                .join(incident_wallets, incident_wallets.c.incident_id == incidents.c.id)
                .where(incident_wallets.c.chain == CHAIN, incident_wallets.c.address == address)
            )
            if as_of is not None:
                incident_query = incident_query.where(incidents.c.known_at <= as_of)
            incident_rows = (
                await session.execute(
                    incident_query.order_by(incidents.c.known_at, incidents.c.id).limit(
                        DETAIL_CAP + 1
                    )
                )
            ).all()
            incident_then = (
                await incident_status_at(
                    session, [item.id for item in incident_rows[:DETAIL_CAP]], as_of
                )
                if as_of is not None
                else {}
            )
            service_query = select(service_labels).where(
                service_labels.c.chain == CHAIN, service_labels.c.address == address
            )
            label_query = select(external_labels).where(
                external_labels.c.chain == CHAIN, external_labels.c.subject == address
            )
            if as_of is not None:
                service_query = service_query.where(service_labels.c.known_at <= as_of)
                label_query = label_query.where(external_labels.c.known_at <= as_of)
            service_rows = (await session.execute(service_query.limit(DETAIL_CAP))).all()
            label_rows = (await session.execute(label_query.limit(DETAIL_CAP))).all()
            edge_query = select(edges).where(
                edges.c.chain == CHAIN,
                or_(edges.c.source_address == address, edges.c.target_address == address),
            )
            if as_of is not None:
                edge_query = edge_query.where(edges.c.known_at <= as_of)
            edge_rows = (
                await session.execute(edge_query.order_by(edges.c.occurred_at).limit(51))
            ).all()
            edge_withdrawn = await withdrawn_evidence(
                session, [item.evidence_id for item in edge_rows[:50]], as_of=as_of
            )
        statuses: dict[Any, list[dict[str, Any]]] = {}
        for item in status_rows:
            statuses.setdefault(item.evidence_id, []).append(
                {
                    "status": item.status,
                    "reason": item.reason,
                    "changed_at": _iso(item.changed_at),
                    "actor": item.actor,
                }
            )
        outcomes_by_launch: dict[Any, list[dict[str, Any]]] = {}
        for item in outcome_rows:
            outcomes_by_launch.setdefault(item.launch_id, []).append(
                {
                    "window_seconds": item.window_seconds,
                    "stored_status": item.stored_status,
                    "comparable": item.comparable,
                    "price_change": item.price_change,
                    "measured_at": _iso(item.measured_at),
                    "reasons": item.reasons,
                }
            )
        modes: dict[str, int] = {}
        launch_items = []
        for item in created[:DETAIL_CAP]:
            mode = item.launch_mode
            mode_at = _utc(item.mode_evidence_at)
            if as_of is not None and (mode_at is None or mode_at > as_of):
                mode = "UNKNOWN"
            modes[mode] = modes.get(mode, 0) + 1
            hide_quality = as_of is not None and (
                item.quality_evidence_at is None or _utc(item.quality_evidence_at) > as_of  # type: ignore[operator]
            )
            hide_authority = as_of is not None and (
                item.authority_evidence_at is None or _utc(item.authority_evidence_at) > as_of  # type: ignore[operator]
            )
            status_then, creator_then, claimed_then = creators[item.mint]
            mine = own_roles.get(item.mint, set())
            if creator_then == address:
                relation = "ONCHAIN_CREATOR"
            elif mine & ONCHAIN_CREATOR_ROLE_NAMES:
                relation = "ONCHAIN_CREATOR_FIELD_DISPUTED"  # its reads disagree (CONFLICTING)
            else:
                relation = "PROVIDER_CLAIMED_SIGNER"
            launch_items.append(
                {
                    "mint": item.mint,
                    "curve_account": item.curve_account,
                    "launch_signature": item.launch_signature,
                    "launch_slot": item.launch_slot,
                    "launched_at": _iso(item.launched_at),
                    "launched_at_basis": item.launched_at_basis,
                    "program_id": item.program_id,
                    "launch_mode": mode,
                    "price_quality": "UNKNOWN" if hide_quality else item.price_quality,
                    "liquidity_quality": "UNKNOWN" if hide_quality else item.liquidity_quality,
                    "creator_status": status_then,
                    "relation": relation,
                    "creator_claimed": claimed_then,
                    "creator_onchain": creator_then,
                    "authority_status": "NOT_READ" if hide_authority else item.authority_status,
                    "mint_authority": None if hide_authority else item.mint_authority,
                    "freeze_authority": None if hide_authority else item.freeze_authority,
                    "outcomes": sorted(
                        outcomes_by_launch.get(item.id, []),
                        key=lambda value: value["window_seconds"],
                    ),
                    "is_fixture": item.is_fixture,
                }
            )
        real_edges = [
            item
            for item in edge_rows[:50]
            if not item.is_fixture
            and item.relation in FUNDING_RELATION_NAMES
            and item.evidence_id not in edge_withdrawn
        ]
        return {
            "address": address,
            "as_of": _iso(as_of),
            "address_kind": row.address_kind,
            "verification": sighting["verification"],
            "first_seen_at": _iso(sighting["first_seen_at"]),
            "last_seen_at": _iso(sighting["last_seen_at"]),
            "first_known_at": _iso(row.first_known_at),
            "last_verified_slot": sighting["last_verified_slot"],
            "sighting_truncated": sighting_truncated,
            "last_analyzed_at": _iso(row.last_analyzed_at),
            "analysis_note": "Never analysed on chain: offline memory only."
            if row.last_analyzed_at is None
            else None,
            "roles": [
                {
                    "role": item.role,
                    "launch_mint": item.launch_mint,
                    "verification": item.verification,
                    "observed_at": _iso(item.observed_at),
                    "known_at": _iso(item.known_at),
                    "evidence_id": str(item.evidence_id),
                }
                for item in roles[:DETAIL_CAP]
            ],
            "roles_truncated": len(roles) > DETAIL_CAP,
            "launches": launch_items,
            "launches_truncated": len(created) > DETAIL_CAP,
            "launch_modes": modes,
            "evidence": [
                {
                    "id": str(item.id),
                    "type": item.evidence_type,
                    "provider": item.provider,
                    "launch_mint": item.launch_mint,
                    "observed_at": _iso(item.observed_at),
                    "known_at": _iso(item.known_at),
                    "slot": item.slot,
                    "signature": item.signature,
                    "finality": item.finality,
                    "verification": item.verification,
                    "quality": item.quality,
                    "content": item.content,
                    "status_history": statuses.get(item.id, []),
                    "is_fixture": item.is_fixture,
                }
                for item in evidence_rows[:DETAIL_CAP]
            ],
            "evidence_truncated": len(evidence_rows) > DETAIL_CAP,
            "reputation": {
                "current": str(current.level) if current is not None else RiskLevel.UNKNOWN,
                "note": "UNKNOWN is not risk-free; no level approves a trade.",
                "history": [
                    {
                        "id": str(item.id),
                        "kind": item.kind,
                        "level": item.level,
                        "rationale": item.rationale,
                        "confidence": str(item.confidence),
                        "assessed_at": _iso(item.assessed_at),
                        "valid_until": _iso(item.valid_until),
                        "rules_version": item.rules_version,
                        "scope": item.scope,
                        "evidence_ids": item.evidence_ids,
                        "incident_ids": item.incident_ids,
                        "supersedes_id": None
                        if item.supersedes_id is None
                        else str(item.supersedes_id),
                        "actor": item.actor,
                    }
                    for item in history[-DETAIL_CAP:]
                ],
                "history_truncated": len(history) > DETAIL_CAP,
            },
            "incidents": [
                {
                    "id": str(item.id),
                    "incident_type": item.incident_type,
                    "status": incident_then.get(item.id, "NOT_YET_OPEN")
                    if as_of is not None
                    else item.status,
                    "role": item.role,
                    "mint": item.mint,
                    "evidence_quality": item.evidence_quality,
                    "summary": item.summary,
                    "is_fixture": item.is_fixture,
                }
                for item in incident_rows[:DETAIL_CAP]
            ],
            "incidents_truncated": len(incident_rows) > DETAIL_CAP,
            "service_labels": [
                {
                    "service_kind": item.service_kind,
                    "label": item.label,
                    "verification": item.verification,
                }
                for item in service_rows
            ],
            "external_labels": [
                {
                    "label": item.label,
                    "source_key": item.source_key,
                    "verification": item.verification,
                }
                for item in label_rows
            ],
            "connections": {
                "edges": [
                    {
                        "id": str(item.id),
                        "source": item.source_address,
                        "target": item.target_address,
                        "relation": item.relation,
                        "asset": item.asset,
                        "amount_raw": None
                        if item.amount_raw is None
                        else str(int(item.amount_raw)),
                        "signature": item.signature,
                        "slot": item.slot,
                        "occurred_at": _iso(item.occurred_at),
                        "finality": item.finality,
                        "evidence_quality": item.evidence_quality,
                        "is_fixture": item.is_fixture,
                    }
                    for item in edge_rows[:50]
                ],
                "truncated": len(edge_rows) > 50,
                "funding_evidence": "PRESENT" if real_edges else "NONE",
                "note": None
                if real_edges
                else "No funding evidence in the memory: transfers were never read. "
                "This is missing evidence, not evidence of no funding.",
            },
        }

    async def incident_list(
        self, *, limit: int = 50, offset: int = 0, status: str | None = None
    ) -> dict[str, Any]:
        limit, offset = _page(limit, offset)
        query = select(incidents)
        if status is not None:
            query = query.where(incidents.c.status == status)
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    query.order_by(incidents.c.known_at.desc(), incidents.c.id)
                    .limit(limit + 1)
                    .offset(offset)
                )
            ).all()
            ids = [row.id for row in rows[:limit]]
            history_rows: list[Any] = []
            if ids:
                history_rows = list(
                    (
                        await session.execute(
                            select(incident_history)
                            .where(incident_history.c.incident_id.in_(ids))
                            .order_by(incident_history.c.changed_at)
                        )
                    ).all()
                )
        history: dict[Any, list[dict[str, Any]]] = {}
        for item in history_rows:
            history.setdefault(item.incident_id, []).append(
                {
                    "from": item.from_status,
                    "to": item.to_status,
                    "rationale": item.rationale,
                    "rule": item.rule,
                    "changed_at": _iso(item.changed_at),
                    "actor": item.actor,
                }
            )
        return {
            "items": [
                {
                    "id": str(row.id),
                    "chain": row.chain,
                    "mint": row.mint,
                    "pool_or_curve": row.pool_or_curve,
                    "event_at": _iso(row.event_at),
                    "event_slot": row.event_slot,
                    "incident_type": row.incident_type,
                    "status": row.status,
                    "evidence_quality": row.evidence_quality,
                    "source_key": row.source_key,
                    "summary": row.summary,
                    "rules_version": row.rules_version,
                    "history": history.get(row.id, []),
                    "is_fixture": row.is_fixture,
                }
                for row in rows[:limit]
            ],
            "limit": limit,
            "offset": offset,
            "has_more": len(rows) > limit,
        }


__all__ = ["DETAIL_CAP", "MAX_LIMIT", "WalletViews"]
