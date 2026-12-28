"""Read-only views of the wallet memory for the API and the cockpit.

Lists are paginated (limit ≤ 200, offset ≤ 100 000) and ordered on indexed
columns; detail sections are capped. Nothing here writes. `as_of` hides what
was not known at that time (rows with `known_at` later, launch modes and
qualities whose evidence came later, outcomes measured later), so a backtest
that asks "what did we know then" gets exactly that.

Risk levels: a wallet without a valid assessment is UNKNOWN — and UNKNOWN is
shown as UNKNOWN, never as clean.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import tradeviews
from src.solana.wallets.address import AddressKind, canonical
from src.solana.wallets.history import Coverage
from src.solana.wallets.rules import (
    CHAIN,
    FUNDING_RELATIONS,
    RULES_VERSION,
    AssessmentKind,
    CreatorStatus,
    RiskLevel,
    WalletRole,
)
from src.solana.wallets.services import service_roles_of
from src.solana.wallets.sql import (
    analysis_checkpoints,
    analysis_queue,
    analysis_runs,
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
    provider_calls,
    reputation,
    service_labels,
    sources,
    tx_cache,
    wallet_roles,
    wallet_signatures,
    wallets,
)
from src.solana.wallets.store import (
    creators_at,
    current_reputation,
    incident_status_at,
    service_addresses,
    summarise_roles,
    withdrawn_evidence,
)

MAX_LIMIT: Final = 200
DETAIL_CAP: Final = 100
CREATOR_STATUSES_VERIFIED: Final = ("VERIFIED_ONCHAIN_ACCOUNT", "VERIFIED_ONCHAIN_EVENT")
MISSING_ALWAYS: Final = (
    "FUNDING_EDGES: no transfer history was read (no getSignaturesForAddress / getTransaction)",
    "TRADE_HISTORY: the creator register holds no trades; observed trades are kept "
    "apart in the trade recordings (wi_trades)",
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


# Coverages of a history that was read: completely, or in part.
READ_COVERAGE: Final = frozenset(
    {
        Coverage.HISTORY_COMPLETE.value,
        Coverage.HISTORY_PARTIAL.value,
        Coverage.HISTORY_TRUNCATED.value,
    }
)
PARTIAL_COVERAGE: Final = frozenset(
    {Coverage.HISTORY_PARTIAL.value, Coverage.HISTORY_TRUNCATED.value}
)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def run_summary(summary: Any) -> Any:
    """A run's stored summary as shown, never rewritten in the store.

    Version 3 is shown as stored: analysed = histories read completely (an
    empty one included), partially analysed apart. Version 2 (LIVE02) counted
    partial histories inside "analysed" and kept the complete ones as
    `analysed_complete`: shown with analysed = that number. Version 1 (LIVE01)
    counted every wallet the run reached as "analysed": shown as attempted,
    with analysed and partially analysed re-derived from its coverage. Both
    older ones are marked (`recounted_from`)."""
    if not isinstance(summary, Mapping) or not summary or summary.get("summary_version") == 3:
        return summary  # an empty one: the run is running, or was closed by close-run
    shown = dict(summary)
    if summary.get("summary_version") == 2:
        shown["analysed"] = _int(summary.get("analysed_complete"))
        shown["recounted_from"] = 2
        shown["legacy_note"] = (
            "Recorded as summary version 2: its 'analysed' counted partial histories "
            "too. Shown with 'analysed' = histories read completely (its "
            "analysed_complete); partially analysed apart."
        )
        return shown
    coverage = summary.get("coverage")
    counts = coverage if isinstance(coverage, Mapping) else {}
    complete = _int(counts.get(Coverage.HISTORY_COMPLETE.value)) or 0
    partial = sum(_int(counts.get(key)) or 0 for key in sorted(PARTIAL_COVERAGE))
    if "analysed" in summary:
        shown["attempted"] = summary["analysed"]
    shown["analysed"] = complete
    shown["partially_analysed"] = partial
    shown["summary_version"] = 1
    shown["recounted_from"] = 1
    shown["legacy_note"] = (
        "Recorded before summary version 2: its 'analysed' counted every wallet the run "
        "reached; shown as 'attempted', and analysed / partially analysed re-derived "
        "from the coverage."
    )
    return shown


class WalletViews:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def trade_summary(self) -> dict[str, Any]:
        """Observed curve trades (schema v4): import state, coverage, quality."""
        return await tradeviews.trade_summary(self.sessions)

    async def enrichment_status(self) -> dict[str, Any]:
        """The continuous trade history enrichment (schema v5): state, queue, credits."""
        return await tradeviews.enrichment_status(self.sessions)

    async def enrichment_measurement(self) -> dict[str, Any]:
        from src.solana.wallets import tradeviews

        return await tradeviews.measurement(self.sessions)

    async def intelligence(self, method: str, **query: Any) -> Any:
        """The persisted wallet intelligence analytics (schema v10, read only)."""
        from src.solana.wallets.analytics import views as analytics_views

        return await getattr(analytics_views, method)(self.sessions, **query)

    async def research(self, method: str, *args: Any, **query: Any) -> Any:
        """The strategy research (schema v11, read only; starts no run)."""
        from src.solana.wallets.research import views as research_views

        return await getattr(research_views, method)(self.sessions, *args, **query)

    async def exits(self, method: str, *args: Any, **query: Any) -> Any:
        """The exit comparison (schema v12, read only; computes no exit)."""
        from src.solana.wallets.exits import views as exit_views

        return await getattr(exit_views, method)(self.sessions, *args, **query)

    async def quality(self, method: str, **query: Any) -> Any:
        """Data quality and costs (schema v12, read only)."""
        from src.solana.wallets.quality import views as quality_views

        return await getattr(quality_views, method)(self.sessions, **query)

    async def operation(self) -> dict[str, Any]:
        from src.solana.wallets import operationviews

        return await operationviews.operation_status(self.sessions)

    async def trader_wallets(self, **query: Any) -> dict[str, Any]:
        from src.solana.wallets import tradeviews

        return await tradeviews.trader_wallets(self.sessions, **query)

    async def wallet_trades(self, address: str, *, limit: int) -> dict[str, Any]:
        """One wallet's observed trades and its FIFO performance with its gaps."""
        return await tradeviews.wallet_trades(self.sessions, address, limit=limit)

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
            # The history coverage of each listed wallet, so the list can keep
            # complete, partial and unknown apart without opening every detail.
            checkpoints = {
                point.address: point
                for point in (
                    await session.execute(
                        select(
                            analysis_checkpoints.c.address,
                            analysis_checkpoints.c.coverage,
                            analysis_checkpoints.c.is_fixture,
                        ).where(
                            analysis_checkpoints.c.chain == CHAIN,
                            analysis_checkpoints.c.address.in_([row.address for row in page]),
                        )
                    )
                ).all()
            }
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
                    # None: no funding analysis has run for this wallet yet.
                    "history_coverage": None
                    if row.address not in checkpoints
                    else checkpoints[row.address].coverage,
                    "history_coverage_fixture": None
                    if row.address not in checkpoints
                    else checkpoints[row.address].is_fixture,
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
            service_role_rows = await service_roles_of(session, address, as_of=as_of)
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
            "service_roles": service_role_rows,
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

    # -- wallet analysis (RH_SOLANA_WALLET_GRAPH_01) -------------------------------

    async def analysis_summary(self) -> dict[str, Any]:
        """Analysis progress, coverage, queue, cache and provider spend. Bounded aggregates."""
        async with self.sessions() as session:
            eligible = wallets.c.address_kind == AddressKind.SIGNING_KEY.value
            eligible_count = await self._scalar(
                session,
                select(func.count())
                .select_from(wallets)
                .where(eligible, wallets.c.creator_launches > 0),
            )
            coverage: dict[str, int] = {}
            fixture_coverage: dict[str, int] = {}
            for key, is_fixture, value in (
                await session.execute(
                    select(
                        analysis_checkpoints.c.coverage,
                        analysis_checkpoints.c.is_fixture,
                        func.count(),
                    ).group_by(analysis_checkpoints.c.coverage, analysis_checkpoints.c.is_fixture)
                )
            ).all():
                (fixture_coverage if is_fixture else coverage)[str(key)] = int(value)
            # Eligible creators (the selection's population), real memory only.
            creator: dict[str, int] = {}
            creator_attempted = creator_empty = 0
            for key, value, tried, empty in (
                await session.execute(
                    select(
                        analysis_checkpoints.c.coverage,
                        func.count(),
                        func.count().filter(analysis_checkpoints.c.requests > 0),
                        func.count().filter(
                            analysis_checkpoints.c.coverage == Coverage.HISTORY_COMPLETE.value,
                            analysis_checkpoints.c.signatures_seen == 0,
                        ),
                    )
                    .join(wallets, wallets.c.address == analysis_checkpoints.c.address)
                    .where(
                        eligible,
                        wallets.c.creator_launches > 0,
                        analysis_checkpoints.c.is_fixture.is_(False),
                    )
                    .group_by(analysis_checkpoints.c.coverage)
                )
            ).all():
                creator[str(key)] = int(value)
                creator_attempted += int(tried)
                creator_empty += int(empty)
            funders_followed = await self._scalar(
                session,
                select(func.count())
                .select_from(analysis_checkpoints)
                .where(
                    analysis_checkpoints.c.hop > 0,
                    analysis_checkpoints.c.is_fixture.is_(False),
                ),
            )
            attempted_by: dict[bool, int] = {}
            empty_by: dict[bool, int] = {}
            for is_fixture, attempted_count, empty_count in (
                await session.execute(
                    select(
                        analysis_checkpoints.c.is_fixture,
                        func.count().filter(analysis_checkpoints.c.requests > 0),
                        func.count().filter(
                            analysis_checkpoints.c.coverage == Coverage.HISTORY_COMPLETE.value,
                            analysis_checkpoints.c.signatures_seen == 0,
                        ),
                    ).group_by(analysis_checkpoints.c.is_fixture)
                )
            ).all():
                attempted_by[bool(is_fixture)] = int(attempted_count)
                empty_by[bool(is_fixture)] = int(empty_count)
            attempted = attempted_by.get(False, 0)
            empty_histories = empty_by.get(False, 0)
            queue = {
                str(key): int(value)
                for key, value in (
                    await session.execute(
                        select(analysis_queue.c.state, func.count()).group_by(
                            analysis_queue.c.state
                        )
                    )
                ).all()
            }
            # A wallet selected again by a later manifest (after a stop) is one
            # wallet: selected and stopped count addresses, not queue rows, over
            # every batch that was not superseded.
            selected = await self._scalar(
                session,
                select(func.count(func.distinct(analysis_queue.c.address))).where(
                    analysis_queue.c.state != "SUPERSEDED"
                ),
            )
            # Stopped: wallets whose latest selection (not superseded) stopped;
            # one selected again and analysed later is no longer stopped.
            latest = (
                select(
                    analysis_queue.c.address,
                    func.max(analysis_queue.c.enqueued_at).label("enqueued_at"),
                )
                .where(analysis_queue.c.state != "SUPERSEDED")
                .group_by(analysis_queue.c.address)
                .subquery()
            )
            stopped_wallets = await self._scalar(
                session,
                select(func.count(func.distinct(analysis_queue.c.address))).where(
                    analysis_queue.c.state == "STOPPED",
                    analysis_queue.c.address == latest.c.address,
                    analysis_queue.c.enqueued_at == latest.c.enqueued_at,
                ),
            )
            work = {
                ("fixture" if row.is_fixture else "real"): {
                    "transactions_fetched": int(row.fetched or 0),
                    "cache_hits": int(row.hits or 0),
                }
                for row in (
                    await session.execute(
                        select(
                            analysis_checkpoints.c.is_fixture,
                            func.sum(analysis_checkpoints.c.transactions_fetched).label("fetched"),
                            func.sum(analysis_checkpoints.c.cache_hits).label("hits"),
                        ).group_by(analysis_checkpoints.c.is_fixture)
                    )
                ).all()
            }
            spend = {
                ("fixture" if row.is_fixture else "real"): {
                    "requests": int(row.requests),
                    "expected_credits": int(row.expected or 0),
                    "reserved_credits": int(row.reserved or 0),
                }
                for row in (
                    await session.execute(
                        select(
                            provider_calls.c.is_fixture,
                            func.count().label("requests"),
                            func.sum(provider_calls.c.expected).label("expected"),
                            func.sum(provider_calls.c.reserved).label("reserved"),
                        ).group_by(provider_calls.c.is_fixture)
                    )
                ).all()
            }
            funding = (
                select(func.count())
                .select_from(edges)
                .where(edges.c.relation.in_(sorted(FUNDING_RELATION_NAMES)))
            )
            real_edges = await self._scalar(session, funding.where(edges.c.is_fixture.is_(False)))
            fixture_edges = await self._scalar(session, funding.where(edges.c.is_fixture.is_(True)))
            funders = await self._scalar(
                session,
                select(func.count(func.distinct(edges.c.source_address))).where(
                    edges.c.relation.in_(sorted(FUNDING_RELATION_NAMES)),
                    edges.c.is_fixture.is_(False),
                ),
            )
            shared_rows = (
                await session.execute(
                    select(edges.c.source_address)
                    .where(
                        edges.c.relation.in_(sorted(FUNDING_RELATION_NAMES)),
                        edges.c.is_fixture.is_(False),
                    )
                    .group_by(edges.c.source_address)
                    .having(func.count(func.distinct(edges.c.target_address)) >= 2)
                    .order_by(edges.c.source_address)
                    .limit(MAX_LIMIT + 1)
                )
            ).scalars()
            shared_candidates = list(shared_rows)
            shared_services = await service_addresses(session, shared_candidates)
            pending_transactions = await self._scalar(
                session,
                select(
                    func.coalesce(func.sum(analysis_checkpoints.c.pending_transactions), 0)
                ).where(analysis_checkpoints.c.is_fixture.is_(False)),
            )
            known_gaps = await self._scalar(
                session,
                select(func.count())
                .select_from(analysis_checkpoints)
                .where(
                    analysis_checkpoints.c.coverage == Coverage.HISTORY_PARTIAL.value,
                    analysis_checkpoints.c.is_fixture.is_(False),
                ),
            )
            repeat_creators = await self._scalar(
                session,
                select(func.count())
                .select_from(wallets)
                .where(eligible, wallets.c.creator_launches >= 2),
            )
            service_count = await self._scalar(
                session, select(func.count(func.distinct(service_labels.c.address)))
            )
            runs = (
                await session.execute(
                    select(analysis_runs).order_by(analysis_runs.c.started_at.desc()).limit(5)
                )
            ).all()
            cached = await self._scalar(
                session,
                select(func.count()).select_from(tx_cache).where(tx_cache.c.is_fixture.is_(False)),
            )
            cached_fixture = await self._scalar(
                session,
                select(func.count()).select_from(tx_cache).where(tx_cache.c.is_fixture.is_(True)),
            )
        # Analysed: a history read completely (an empty one included). Partially
        # analysed: read in part. Disjoint; both differ from attempted.
        complete = coverage.get(Coverage.HISTORY_COMPLETE.value, 0)
        partial = sum(coverage.get(key, 0) for key in sorted(PARTIAL_COVERAGE))
        creator_complete = creator.get(Coverage.HISTORY_COMPLETE.value, 0)
        creator_partial = sum(creator.get(key, 0) for key in sorted(PARTIAL_COVERAGE))
        never_read = max(0, eligible_count - creator_complete - creator_partial)
        return {
            "eligible_creators": eligible_count,
            # Every real address with an analysis (creators and followed funders).
            "analysed": complete,
            "partially_analysed": partial,
            # Eligible creators only.
            "analysed_eligible": creator_complete,
            "partially_analysed_eligible": creator_partial,
            "not_analysed": never_read,
            "progress": {
                "scope": "ELIGIBLE_CREATORS",
                "eligible": eligible_count,
                "selected": selected,
                "attempted": creator_attempted,
                "analysed": creator_complete,
                "analysed_empty_history": creator_empty,
                "partially_analysed": creator_partial,
                "stopped": stopped_wallets,
                "pending": never_read,
                "unavailable": creator.get(Coverage.HISTORY_UNAVAILABLE.value, 0),
                "budget_exhausted": creator.get(Coverage.ANALYSIS_BUDGET_EXHAUSTED.value, 0),
                "note": "Eligible creators over all runs. Attempted: a request was made. "
                "Analysed: the history was read completely (an empty history read "
                "completely is a result, counted apart too). Partially analysed: read in "
                "part, open work remains. Pending: no history read yet. Stopped: the latest "
                "selection of the wallet ended stopped; it is also partially analysed or "
                "pending. Followed funders are counted under 'addresses'.",
            },
            "addresses": {
                "scope": "EVERY_ANALYSED_ADDRESS",
                "attempted": attempted,
                "analysed": complete,
                "analysed_empty_history": empty_histories,
                "partially_analysed": partial,
                "funders_followed": funders_followed,
            },
            "coverage": dict(sorted(coverage.items())),
            "queue": dict(sorted(queue.items())),
            "transactions_cached": cached,
            "transactions_fetched": work.get("real", {}).get("transactions_fetched", 0),
            "cache_hits": work.get("real", {}).get("cache_hits", 0),
            "fixture": {
                "analysed": fixture_coverage.get(Coverage.HISTORY_COMPLETE.value, 0),
                "partially_analysed": sum(
                    fixture_coverage.get(key, 0) for key in sorted(PARTIAL_COVERAGE)
                ),
                "attempted": attempted_by.get(True, 0),
                "analysed_empty_history": empty_by.get(True, 0),
                "coverage": dict(sorted(fixture_coverage.items())),
                "transactions_cached": cached_fixture,
                **work.get("fixture", {"transactions_fetched": 0, "cache_hits": 0}),
                "note": "SYNTHETIC fixture analyses; never counted as real coverage.",
            },
            "provider_spend": spend,
            "billed_credits": "UNKNOWN",
            "billed_note": "Only a provider billing record confirms billed credits; none is "
            "held by the wallet memory. Reserved credits are a cap, not a bill.",
            "funding_edges": {"real": real_edges, "fixture": fixture_edges},
            "known_funders": funders,
            "outgoing_transfers": real_edges,  # every real value edge is someone's outgoing one
            "shared_funding_sources": {
                "count": len([item for item in shared_candidates if item not in shared_services]),
                "services_excluded": len(shared_services),
                "truncated": len(shared_candidates) > MAX_LIMIT,
                "note": "A shared funder is a relation, not proof of common control.",
            },
            "open_work": {
                "queued": queue.get("QUEUED", 0),
                "pending_transactions": int(pending_transactions),
                "partial_histories": known_gaps,
            },
            "repeat_creators": repeat_creators,
            "service_wallets": service_count,
            "runs": [
                {
                    "run_id": str(row.run_id),
                    "profile": row.profile,
                    "status": row.status,
                    "stop_reason": row.stop_reason,
                    "started_at": _iso(row.started_at),
                    "finished_at": _iso(row.finished_at),
                    "summary": run_summary(row.summary),
                    "is_fixture": row.is_fixture,
                }
                for row in runs
            ],
            "note": "A wallet not analysed has no funding evidence in the memory: that is "
            "missing evidence, not evidence of no funding.",
        }

    async def analysis_queue(self, *, limit: int, offset: int) -> dict[str, Any]:
        limit, offset = _page(limit, offset)
        async with self.sessions() as session:
            total = await self._scalar(session, select(func.count()).select_from(analysis_queue))
            rows = (
                await session.execute(
                    select(analysis_queue)
                    .order_by(
                        analysis_queue.c.enqueued_at.desc(),
                        analysis_queue.c.priority.desc(),
                        analysis_queue.c.address,
                    )
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    "batch_id": str(row.batch_id),
                    "address": row.address,
                    "priority": row.priority,
                    "reasons": row.reasons,
                    "comparison_sample": row.comparison_sample,
                    "state": row.state,
                    "note": row.note,
                    "enqueued_at": _iso(row.enqueued_at),
                }
                for row in rows
            ],
        }

    async def funding(self, address: str, *, as_of: datetime | None = None) -> dict[str, Any]:
        """A wallet's evidenced funding: incoming and outgoing edges in time order,
        coverage, transaction proofs and why anything is unknown. Bounded."""
        canonical(address)
        relations = sorted(FUNDING_RELATION_NAMES)
        async with self.sessions() as session:
            checkpoint = (
                await session.execute(
                    select(analysis_checkpoints).where(
                        analysis_checkpoints.c.chain == CHAIN,
                        analysis_checkpoints.c.address == address,
                    )
                )
            ).one_or_none()
            analysed_then = None if checkpoint is None else _utc(checkpoint.analysed_at)
            checkpoint_later = (
                as_of is not None and analysed_then is not None and analysed_then > as_of
            )
            if checkpoint_later:
                checkpoint = None  # the latest checkpoint was not known then
            sides: dict[str, list[Any]] = {}
            for name, column in (
                ("incoming", edges.c.target_address),
                ("outgoing", edges.c.source_address),
            ):
                side_query = select(edges).where(
                    edges.c.chain == CHAIN, column == address, edges.c.relation.in_(relations)
                )
                if as_of is not None:  # what was known then
                    side_query = side_query.where(edges.c.known_at <= as_of)
                sides[name] = list(
                    (
                        await session.execute(
                            # The same order as the timeline below (chain order,
                            # unknowns last), so the cap never cuts the earliest.
                            side_query.order_by(
                                edges.c.slot.asc().nulls_last(),
                                edges.c.occurred_at.asc().nulls_last(),
                                edges.c.id,
                            ).limit(DETAIL_CAP + 1)
                        )
                    ).all()
                )
            evidence_ids = {row.evidence_id for rows in sides.values() for row in rows}
            withdrawn = await withdrawn_evidence(session, evidence_ids, as_of=as_of)
            counterparties = sorted(
                {
                    row.source_address if name == "incoming" else row.target_address
                    for name, rows in sides.items()
                    for row in rows
                }
            )[:MAX_LIMIT]
            services = await service_addresses(session, counterparties, as_of=as_of)
            risky: dict[str, str] = {}
            for other in counterparties[:50]:
                level = await current_reputation(session, other, as_of=as_of)
                if level is not None and level.level != RiskLevel.UNKNOWN:
                    risky[other] = str(level.level)
            proofs = (
                await session.execute(
                    select(evidence)
                    .where(evidence.c.id.in_(sorted(evidence_ids, key=str)[:DETAIL_CAP] or [None]))
                    .order_by(evidence.c.slot)
                )
            ).all()
            first = None
            order_unknown = False
            failed_before = 0
            if checkpoint is not None and checkpoint.coverage == Coverage.HISTORY_COMPLETE.value:
                # The earliest slot's successful transactions. Within one slot
                # only the node's listing order tells which came first: the
                # oldest listed signature decides; otherwise it stays unknown.
                earliest = (
                    await session.execute(
                        select(wallet_signatures.c.signature, wallet_signatures.c.slot)
                        .where(
                            wallet_signatures.c.chain == CHAIN,
                            wallet_signatures.c.address == address,
                            wallet_signatures.c.failed.is_(False),
                        )
                        .order_by(wallet_signatures.c.slot, wallet_signatures.c.signature)
                        .limit(DETAIL_CAP)
                    )
                ).all()
                same_slot = [row.signature for row in earliest if row.slot == earliest[0].slot]
                if len(same_slot) == 1:
                    first = same_slot[0]
                elif checkpoint.oldest_signature in same_slot:
                    first = checkpoint.oldest_signature
                elif same_slot:
                    order_unknown = True
                if earliest:
                    # A failed transaction listed at or before it: the wallet
                    # (as fee payer, say) may have held SOL earlier, so this
                    # deposit need not be its first funding.
                    failed_before = (
                        await session.execute(
                            select(func.count())
                            .select_from(wallet_signatures)
                            .where(
                                wallet_signatures.c.chain == CHAIN,
                                wallet_signatures.c.address == address,
                                wallet_signatures.c.failed.is_(True),
                                wallet_signatures.c.slot <= earliest[0].slot,
                            )
                        )
                    ).scalar_one()

        def edge(row: Any, side: str) -> dict[str, Any]:
            other = row.source_address if side == "incoming" else row.target_address
            return {
                "direction": side,
                "source": row.source_address,
                "target": row.target_address,
                "counterparty": other,
                "relation": row.relation,
                "asset": row.asset,
                "amount_raw": None if row.amount_raw is None else str(int(row.amount_raw)),
                "signature": row.signature,
                "instruction": [row.instruction_index, row.inner_instruction_index],
                "slot": row.slot,
                "occurred_at": _iso(row.occurred_at),
                "known_at": _iso(row.known_at),
                "finality": row.finality,
                "evidence_quality": row.evidence_quality,
                "counterparty_service": other in services,
                "counterparty_risk": risky.get(other),
                "is_fixture": row.is_fixture,
            }

        kept = {
            name: [row for row in rows[:DETAIL_CAP] if row.evidence_id not in withdrawn]
            for name, rows in sides.items()
        }
        withdrawn_count = sum(
            1
            for rows in sides.values()
            for row in rows[:DETAIL_CAP]
            if row.evidence_id in withdrawn
        )
        incoming = [edge(row, "incoming") for row in kept["incoming"]]
        outgoing = [edge(row, "outgoing") for row in kept["outgoing"]]
        timeline = sorted(
            incoming + outgoing,
            # Chain order first (the slot); an unknown slot or time sorts last,
            # never first, so nothing later passes for the earliest.
            key=lambda item: (
                item["slot"] is None,
                item["slot"] or 0,
                item["occurred_at"] is None,
                item["occurred_at"] or "",
                item["signature"] or "",
            ),
        )
        original: dict[str, Any] = {"status": "UNKNOWN", "funder": None, "signature": None}
        if first is not None and failed_before:
            first = None
        if first is not None:
            proven = [
                item
                for item in incoming
                if item["signature"] == first and item["relation"] == "FUNDING_PROVEN"
            ]
            pulled = any(
                row.signature == first
                for rows in sides.values()
                for row in rows[:DETAIL_CAP]
                if row.evidence_id in withdrawn
            )
            original = (
                {
                    "status": "EARLIEST_LISTED_FUNDING",
                    "funder": proven[0]["source"],
                    "signature": first,
                }
                if proven
                else {
                    "status": "FIRST_TRANSACTION_EVIDENCE_WITHDRAWN",
                    "funder": None,
                    "signature": first,
                }
                if pulled
                else {"status": "NOT_IN_FIRST_TRANSACTION", "funder": None, "signature": first}
            )
        reasons: list[str] = []
        if checkpoint_later:
            reasons.append(
                "CHECKPOINT_AFTER_AS_OF: the stored analysis state is from "
                f"{_iso(analysed_then)}, after as_of; the coverage at as_of was not kept"
            )
        elif checkpoint is None:
            reasons.append("NOT_ANALYSED: no history of this wallet was read")
        else:
            state = checkpoint.coverage
            if state == Coverage.HISTORY_TRUNCATED.value:
                reasons.append("HISTORY_TRUNCATED: older history exists that was not read")
            elif state == Coverage.HISTORY_PARTIAL.value:
                reasons.append(
                    f"HISTORY_PARTIAL: {len(checkpoint.gaps or [])} known gap(s), "
                    f"{checkpoint.pending_transactions} transaction(s) not decoded "
                    "(pending or undecodable)"
                )
            elif state == Coverage.HISTORY_UNAVAILABLE.value:
                reasons.append(f"HISTORY_UNAVAILABLE: {checkpoint.error or 'not readable'}")
            elif state == Coverage.ANALYSIS_BUDGET_EXHAUSTED.value:
                reasons.append(f"ANALYSIS_BUDGET_EXHAUSTED: {checkpoint.stop_reason}")
            if checkpoint.error and state != Coverage.HISTORY_UNAVAILABLE.value:
                reasons.append(
                    f"LAST_READ_FAILED: {checkpoint.error}; coverage as read at "
                    f"{_iso(checkpoint.analysed_at)}"
                )
        if order_unknown:
            reasons.append(
                "FIRST_TRANSACTION_ORDER_UNKNOWN: several successful transactions share the "
                "earliest slot and the listing does not say which came first"
            )
        elif failed_before:
            reasons.append(
                "FAILED_TRANSACTION_BEFORE_FIRST_FUNDING: a failed transaction is listed at or "
                "before the earliest successful one; the wallet may have held SOL earlier"
            )
        elif original["status"] == "UNKNOWN":
            reasons.append("FIRST_FUNDING_UNKNOWN: only a complete history can name it")
        elif original["status"] == "FIRST_TRANSACTION_EVIDENCE_WITHDRAWN":
            reasons.append(
                "FIRST_TRANSACTION_EVIDENCE_WITHDRAWN: its evidence was contradicted or retracted"
            )
        if not incoming and not outgoing:
            reasons.append(
                "NO_FUNDING_EDGE_IN_MEMORY: missing evidence, not evidence of no funding"
            )
        return {
            "address": address,
            "as_of": _iso(as_of),
            "checkpoint": None
            if checkpoint is None
            else {
                "profile": checkpoint.profile,
                "hop": checkpoint.hop,
                "analysed_at": _iso(checkpoint.analysed_at),
                "coverage": checkpoint.coverage,
                "reached_start": checkpoint.reached_start,
                "signatures_seen": checkpoint.signatures_seen,
                "pending_transactions": checkpoint.pending_transactions,
                "transactions_fetched": checkpoint.transactions_fetched,
                "cache_hits": checkpoint.cache_hits,
                "gaps": len(checkpoint.gaps or []),
                "requests": checkpoint.requests,
                "credits_reserved": int(checkpoint.credits_reserved),
                "credits_expected": int(checkpoint.credits_expected),
                "is_fixture": checkpoint.is_fixture,
            },
            # The earliest listed transaction's deposit into the empty wallet:
            # the strongest statement an RPC history supports.
            "first_listed_funding": {
                **original,
                "kind": "DEPOSIT_AT_ZERO_BALANCE"
                if original["status"] == "EARLIEST_LISTED_FUNDING"
                else None,
            },
            # The wallet's original funding is never claimed from RPC data: the
            # provider's archive completeness is not verified, and an account
            # emptied to zero shows a zero balance before its next deposit.
            "original_funding": {
                "status": "NOT_VERIFIED",
                "reason": "PROVIDER_ARCHIVE_COMPLETENESS_NOT_VERIFIED: an exhausted signature "
                "listing is not proof of a wallet's whole life; a zero balance can follow "
                "a full withdrawal",
            },
            "earliest_observed_inflow": next(
                (
                    {
                        "source": item["source"],
                        "relation": item["relation"],
                        "signature": item["signature"],
                        "slot": item["slot"],
                        "occurred_at": item["occurred_at"],
                        "basis": "EARLIEST_IN_MEMORY: of the transactions read, not of the "
                        "wallet's life",
                    }
                    for item in timeline
                    if item["direction"] == "incoming"
                    and item["relation"] in ("FUNDING_PROVEN", "SOL_TRANSFER", "TOKEN_TRANSFER")
                ),
                None,
            ),
            "zero_balance_deposits": sum(
                1 for item in incoming if item["relation"] == "FUNDING_PROVEN"
            ),
            "incoming": incoming,
            "outgoing": outgoing,
            "timeline": timeline,
            "truncated": any(len(rows) > DETAIL_CAP for rows in sides.values()),
            "withdrawn_edges": withdrawn_count,
            "proofs": [
                {
                    "signature": row.signature,
                    "slot": row.slot,
                    "finality": row.finality,
                    "quality": row.quality,
                    "verification": row.verification,
                    "is_fixture": row.is_fixture,
                }
                for row in proofs
            ],
            "unknown_reasons": reasons,
            "note": "A connection to a flagged wallet is a relation, not proof of fraud. "
            "A shared funder is not proof of common control.",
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
