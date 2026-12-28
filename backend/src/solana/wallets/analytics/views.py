"""Read-only views of the persisted analytics for the cockpit and the agents' contract.

Nothing here computes a wallet's figures: the runner (`runner.py`) stores them,
these views read them (bounded queries, server-side paging, filtering and
sorting). Opening the dashboard never calls a provider.

The populations (registered, traders, active, analysed, evaluable, qualified,
validated) and the notions of "evaluable" are named apart here
and counted each (`DEFINITIONS`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.analytics import operate
from src.solana.wallets.analytics import ranking as rk
from src.solana.wallets.analytics import relations as rel
from src.solana.wallets.analytics import runner as rn
from src.solana.wallets.analytics.behaviour import PROFILE_RULES
from src.solana.wallets.persistence import schema_version

MAX_PAGE: Final = 100
MAX_COMPARE: Final = 5
SCATTER_POINTS: Final = 400
CONTRACT_VERSION: Final = "rh-wallet-intel-contract/1"
STALE_AFTER: Final = timedelta(hours=3)
SORTS: Final = {
    "ci_low": t.wallet_analytics.c.ci_low,
    "net_closed": t.wallet_analytics.c.net_closed,
    "net_realized": t.wallet_analytics.c.net_realized,
    "roi": t.wallet_analytics.c.roi,
    "hit_rate": t.wallet_analytics.c.hit_rate,
    "profit_factor": t.wallet_analytics.c.profit_factor,
    "max_drawdown": t.wallet_analytics.c.max_drawdown,
    "closed": t.wallet_analytics.c.positions_closed,
    "mints": t.wallet_analytics.c.closed_mints,
    "hold": t.wallet_analytics.c.hold_median,
    "entry_age": t.wallet_analytics.c.entry_age_median,
    "without_top1": t.wallet_analytics.c.net_without_top1,
    "repro_30": t.wallet_analytics.c.repro_30,
    "last_trade": t.wallet_analytics.c.last_trade_at,
    "trades": t.wallet_analytics.c.trades,
}
DEFINITIONS: Final = (
    {
        "key": "registered_wallets",
        "label": "Registriert",
        "rule": "jede jemals gesehene Adresse: Trader, Creator, Geldgeber und andere Beteiligte",
        "source": "wi_wallets",
    },
    {
        "key": "traders",
        "label": "Trader",
        "rule": "Adressen mit mindestens einem aufgezeichneten eigenen Trade",
        "source": "wi_trades",
    },
    {
        "key": "active_traders_24h",
        "label": "Aktiv (24 h)",
        "rule": "Trader mit einem Trade in den letzten 24 Stunden",
        "source": "wi_trades",
    },
    {
        "key": "analysed",
        "label": "Analysiert",
        "rule": "Trader mit gespeichertem Analyseergebnis",
        "source": "wi_wallet_analytics",
    },
    {
        "key": "evaluable",
        "label": "Auswertbar (beobachtet)",
        "rule": "mindestens eine geschlossene Position mit beobachtetem Einstand (FIFO)",
        "source": "performance.evaluable",
    },
    {
        "key": "fifo_sufficient",
        "label": "FIFO-belegt",
        "rule": "mindestens 10 geschlossene Positionen und mindestens 90 % der verkauften Token "
        "beobachteten Käufen zugeordnet",
        "source": "performance verdict OBSERVED_ONLY",
    },
    {
        "key": "lifecycle_sufficient",
        "label": "Analyse abgeschlossen und belegt",
        "rule": "alle Arbeitsschritte der Anreicherung abgeschlossen UND FIFO-belegt "
        "(Teilmenge von „FIFO-belegt“)",
        "source": "wi_wallet_lifecycle",
    },
    {
        "key": "qualified",
        "label": "Qualifiziert (Ranking)",
        "rule": "jedes Mindestkriterium der Rangliste erfüllt, einschließlich Bootstrap-Intervall "
        "und Mehrfachtest-Korrektur",
        "source": "wi_wallet_analytics.qualified",
    },
    {
        "key": "validated",
        "label": "Validiert (vorwärts)",
        "rule": "qualifiziert und in später beobachteten, unabhängigen Daten bestätigt",
        "source": "wi_validation_checks",
    },
)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _int(value: Any) -> int | None:
    return None if value is None else int(value)


def _sol(value: Any) -> str | None:
    if value is None:
        return None
    return str((Decimal(int(value)) / Decimal(1_000_000_000)).quantize(Decimal("0.000000001")))


async def _ready(session: AsyncSession) -> bool:
    version = await schema_version(await session.connection())
    return version is not None and version >= rn.SCHEMA


def _unavailable() -> dict[str, Any]:
    return {
        "available": False,
        "reason": f"WALLET_SCHEMA_BELOW_{rn.SCHEMA}: the analytics need wallet schema 10",
    }


async def _count(session: AsyncSession, query: Any) -> int:
    return int((await session.execute(query)).scalar() or 0)


async def _state(session: AsyncSession, key: str) -> Any:
    row = (
        await session.execute(
            select(t.analytics_state.c.value, t.analytics_state.c.updated_at).where(
                t.analytics_state.c.key == key
            )
        )
    ).first()
    return (row[0], row[1]) if row else (None, None)


async def overview(sessions: async_sessionmaker[AsyncSession], *, now: datetime) -> dict[str, Any]:
    wa = t.wallet_analytics
    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        figures = {
            "registered_wallets": await _count(
                session, select(func.count()).select_from(t.wallets)
            ),
            "traders": await _count(
                session,
                select(func.count())
                .select_from(t.wallet_activity)
                .where(t.wallet_activity.c.address_kind == "SIGNING_KEY"),
            ),
            "active_traders_24h": await _count(
                session,
                select(func.count())
                .select_from(t.wallet_activity)
                .where(
                    t.wallet_activity.c.address_kind == "SIGNING_KEY",
                    t.wallet_activity.c.last_trade_at >= now - timedelta(hours=24),
                ),
            ),
            "new_traders_today": await _count(
                session,
                select(func.count())
                .select_from(t.wallet_activity)
                .where(
                    t.wallet_activity.c.address_kind == "SIGNING_KEY",
                    t.wallet_activity.c.first_known_at >= day_start,
                ),
            ),
            "analysed": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.computed_at.is_not(None))
            ),
            "evaluable": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.positions_closed >= 1)
            ),
            "fifo_sufficient": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.fifo_sufficient.is_(True))
            ),
            "lifecycle_sufficient": await _count(
                session,
                select(func.count())
                .select_from(t.wallet_lifecycle)
                .where(t.wallet_lifecycle.c.lifecycle == "SUFFICIENT"),
            ),
            "preliminary": await _count(
                session,
                select(func.count())
                .select_from(wa)
                .where(wa.c.watch_state.in_(("PRELIMINARY", "WATCHLIST", "DEEP_ANALYSIS"))),
            ),
            "qualified": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.qualified.is_(True))
            ),
            "validated": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.watch_state == "VALIDATED")
            ),
            "positive_closed_net": await _count(
                session,
                select(func.count())
                .select_from(wa)
                .where(wa.c.net_closed > 0, wa.c.positions_closed >= 1),
            ),
            "positive_without_top1": await _count(
                session,
                select(func.count())
                .select_from(wa)
                .where(wa.c.net_without_top1 > 0, wa.c.positions_closed >= 5),
            ),
            "trades": await _count(session, select(func.count()).select_from(t.trades)),
            "stale": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.stale.is_(True))
            ),
            "failed": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.error.is_not(None))
            ),
        }

        async def grouped(column: Any) -> dict[str, int]:
            rows = (await session.execute(select(column, func.count()).group_by(column))).all()
            return {str(k): int(v) for k, v in rows}

        levels = {
            name: await grouped(getattr(wa.c, f"{name.lower()}_level"))
            for name in ("PERFORMANCE", "CONSISTENCY", "RISK", "REPRODUCIBILITY")
        }
        levels["DATA_QUALITY"] = await grouped(wa.c.quality_level)
        levels["NETWORK_RISK"] = await grouped(wa.c.network_level)
        levels["ACTIVITY"] = await grouped(wa.c.activity_level)
        watch = await grouped(wa.c.watch_state)
        days = [
            {"day": r.day.isoformat(), **r.figures}
            for r in (
                await session.execute(select(t.intel_days).order_by(t.intel_days.c.day).limit(400))
            ).all()
        ]
        # growth from the register itself (every day, also before the analytics existed)
        start = now - timedelta(days=60)
        traders_by_day = (
            await session.execute(
                select(func.date(t.wallet_activity.c.first_known_at), func.count())
                .where(
                    t.wallet_activity.c.address_kind == "SIGNING_KEY",
                    t.wallet_activity.c.first_known_at >= start,
                )
                .group_by(func.date(t.wallet_activity.c.first_known_at))
            )
        ).all()
        trades_by_day = (
            await session.execute(
                select(func.date(t.trades.c.known_at), func.count())
                .where(t.trades.c.known_at >= start)
                .group_by(func.date(t.trades.c.known_at))
            )
        ).all()
        scatter = (
            await session.execute(
                select(
                    wa.c.address,
                    wa.c.positions_closed,
                    wa.c.net_closed,
                    wa.c.roi,
                    wa.c.max_drawdown,
                    wa.c.hold_median,
                    wa.c.entry_age_median,
                    wa.c.watch_state,
                    wa.c.quality_level,
                )
                .where(wa.c.positions_closed >= 3)
                .order_by(wa.c.positions_closed.desc(), wa.c.address)
                .limit(SCATTER_POINTS)
            )
        ).all()
        aggregates, aggregates_at = await _state(session, "aggregates")
        relations, _ = await _state(session, "relations")
        cost, cost_at = await _state(session, "cost_model")
        discovery = {
            str(k): int(v)
            for k, v in (
                await session.execute(
                    select(t.discovery_markets.c.state, func.count()).group_by(
                        t.discovery_markets.c.state
                    )
                )
            ).all()
        }
        newest_market = (
            await session.execute(select(func.max(t.discovery_markets.c.first_seen_at)))
        ).scalar()
    operation = await operate.status_document(sessions, now=now)
    run = operation["last_check"]
    stale = run is None or now - datetime.fromisoformat(run["started_at"]) > STALE_AFTER
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "rules": rn.RULES,
        "components": rn.COMPONENTS,
        "figures": figures,
        "definitions": [{**d, "count": figures.get(d["key"])} for d in DEFINITIONS],
        "watch_states": watch,
        "levels": levels,
        "minimums": rk.MINIMUMS,
        "fdr_q": rk.FDR_Q,
        "views": rk.VIEWS,
        "last_run": run,
        "operation": operation,
        "stale": stale,
        "stale_rule": (
            f"Kein Analyselauf in den letzten {int(STALE_AFTER.total_seconds() // 3600)} Stunden"
        ),
        "series": {
            "days": days,
            "new_traders_by_day": {str(d): int(c) for d, c in traders_by_day},
            "trades_by_day": {str(d): int(c) for d, c in trades_by_day},
        },
        "scatter": [
            {
                "address": r.address,
                "closed": r.positions_closed,
                "net_closed_sol": _sol(r.net_closed),
                "roi": r.roi,
                "max_drawdown_sol": _sol(r.max_drawdown),
                "hold_median_seconds": r.hold_median,
                "entry_age_median_seconds": r.entry_age_median,
                "watch_state": r.watch_state,
                "quality_level": r.quality_level,
            }
            for r in scatter
        ],
        "aggregates": aggregates,
        "aggregates_at": _iso(aggregates_at),
        "relations": relations,
        "cost_model": cost,
        "cost_model_at": _iso(cost_at),
        "discovery": {"markets_by_state": discovery, "newest_market_at": _iso(newest_market)},
        "label": (
            "Beobachtet: aufgezeichnete Trades in den Märkten, die die Discovery seit dem "
            "21.12.2026 gesehen hat; keine Portfolio-Rendite, keine Handelsempfehlung"
        ),
    }


def _view_filter(view: str, now: datetime) -> Any:
    wa = t.wallet_analytics
    profiles = cast(wa.c.profiles, String)
    relations = cast(wa.c.relation_kinds, String)
    filters: dict[str, Any] = {
        "all": wa.c.computed_at.is_not(None),
        "qualified": wa.c.qualified.is_(True),
        "economic": and_(
            wa.c.net_closed > 0, wa.c.net_without_top1 > 0, wa.c.positions_closed >= 5
        ),
        "consistent": wa.c.consistency_level.in_(("STRONG", "MODERATE")),
        "reproducible": wa.c.reproducibility_level.in_(("STRONG", "MODERATE")),
        "post_check": and_(profiles.like('%"POST_CHECK_ENTRY"%'), wa.c.net_closed > 0),
        "early": and_(profiles.like('%"EARLY_LAUNCH"%'), wa.c.net_closed > 0),
        "active": wa.c.activity_level == "ACTIVE",
        "new": wa.c.first_known_at >= now - timedelta(hours=24),
        "risk": or_(wa.c.risk_level.in_(("HIGH", "ELEVATED")), wa.c.network_level == "HIGH"),
        "groups": relations.like('%"%'),
        "needs_analysis": wa.c.watch_state == "DEEP_ANALYSIS",
    }
    if view not in filters:
        raise ValueError(f"unknown view {view}")
    return filters[view]


def _row(r: Any, rank: int | None = None) -> dict[str, Any]:
    first, last = r.first_trade_at, r.last_trade_at
    days = (
        round((last - first).total_seconds() / 86400, 2)
        if first is not None and last is not None
        else None
    )
    return {
        "rank": rank,
        "address": r.address,
        "watch_state": r.watch_state,
        "watch_reason": r.watch_reason,
        "profiles": r.profiles or [],
        "positions_closed": r.positions_closed,
        "positions_open": r.positions_open,
        "closed_mints": r.closed_mints,
        "mints": r.mints,
        "trades": r.trades,
        "observed_days": days,
        "net_closed_sol": _sol(r.net_closed),
        "net_realized_sol": _sol(r.net_realized),
        "roi": r.roi,
        "hit_rate": r.hit_rate,
        "profit_factor": r.profit_factor,
        "max_drawdown_sol": _sol(r.max_drawdown),
        "hold_median_seconds": r.hold_median,
        "entry_age_median_seconds": r.entry_age_median,
        "net_without_top1_sol": _sol(r.net_without_top1),
        "ci_low_sol": _sol(r.ci_low),
        "ci_high_sol": _sol(r.ci_high),
        "p_value": r.p_value,
        "significant": r.significant,
        "repro_sol": {"15": _sol(r.repro_15), "30": _sol(r.repro_30), "60": _sol(r.repro_60)},
        "levels": {
            "PERFORMANCE": r.performance_level,
            "CONSISTENCY": r.consistency_level,
            "RISK": r.risk_level,
            "REPRODUCIBILITY": r.reproducibility_level,
            "DATA_QUALITY": r.quality_level,
            "NETWORK_RISK": r.network_level,
            "ACTIVITY": r.activity_level,
        },
        "relation_kinds": r.relation_kinds or [],
        "qualified": r.qualified,
        "last_trade_at": _iso(r.last_trade_at),
        "first_known_at": _iso(r.first_known_at),
        "computed_at": _iso(r.computed_at),
        "stale": r.stale,
        "error": r.error,
    }


_LIST_COLUMNS: Final = tuple(c for c in t.wallet_analytics.c if c.name != "detail")


async def ranking(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    view: str = "all",
    query: str = "",
    state: str = "ALL",
    profile: str = "ALL",
    min_closed: int = 0,
    sort: str = "ci_low",
    descending: bool = True,
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    if sort not in SORTS:
        raise ValueError(f"unknown sort {sort}")
    if state != "ALL" and state not in rk.WATCH_STATES:
        raise ValueError(f"unknown state {state}")
    limit = max(1, min(limit, MAX_PAGE))
    wa = t.wallet_analytics
    conditions = [_view_filter(view, now), wa.c.positions_closed >= max(0, min_closed)]
    if query:
        conditions.append(wa.c.address.like(f"{query}%"))
    if state != "ALL":
        conditions.append(wa.c.watch_state == state)
    if profile != "ALL":
        conditions.append(cast(wa.c.profiles, String).like(f'%"{profile}"%'))
    column = SORTS[sort]
    order = column.desc().nulls_last() if descending else column.asc().nulls_last()
    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        total = await _count(session, select(func.count()).select_from(wa).where(*conditions))
        rows = (
            await session.execute(
                select(*_LIST_COLUMNS)
                .where(*conditions)
                .order_by(order, wa.c.address)
                .offset(offset)
                .limit(limit)
            )
        ).all()
    return {
        "available": True,
        "view": view,
        "view_rule": rk.VIEWS.get(view),
        "sort": sort,
        "order": "desc" if descending else "asc",
        "total": total,
        "offset": offset,
        "limit": limit,
        "rows": [_row(r, offset + i + 1) for i, r in enumerate(rows)],
        "ordering_rule": (
            "qualified list: lower bound of the 90 % cluster-bootstrap interval of the closed "
            "positions' net (conservative)"
            if view == "qualified"
            else f"sorted by {sort}"
        ),
        "empty_reason": (
            "no wallet meets every minimum yet (ranking.MINIMUMS): the qualified list stays "
            "empty; see the preliminary views"
            if view == "qualified" and total == 0
            else None
        ),
    }


async def wallet(sessions: async_sessionmaker[AsyncSession], address: str) -> dict[str, Any] | None:
    wa = t.wallet_analytics
    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        row = (await session.execute(select(wa).where(wa.c.address == address))).first()
        if row is None:
            return None
        history = (
            await session.execute(
                select(t.watch_history)
                .where(t.watch_history.c.address == address)
                .order_by(t.watch_history.c.at.desc())
                .limit(50)
            )
        ).all()
        hints = (
            await session.execute(
                select(t.relation_hints)
                .join(
                    t.relation_members,
                    t.relation_members.c.hint_key == t.relation_hints.c.hint_key,
                )
                .where(t.relation_members.c.address == address)
                .order_by(t.relation_hints.c.current.desc(), t.relation_hints.c.strength.desc())
                .limit(50)
            )
        ).all()
        snapshots = (
            await session.execute(
                select(
                    t.rank_snapshot_members.c.snapshot_id,
                    t.rank_snapshot_members.c.group_name,
                    t.rank_snapshot_members.c.rank,
                    t.rank_snapshots.c.taken_at,
                    t.rank_snapshots.c.exploratory,
                )
                .join(
                    t.rank_snapshots,
                    t.rank_snapshots.c.snapshot_id == t.rank_snapshot_members.c.snapshot_id,
                )
                .where(t.rank_snapshot_members.c.address == address)
                .order_by(t.rank_snapshots.c.taken_at.desc())
                .limit(30)
            )
        ).all()
    detail = dict(row.detail or {})
    shown = dict(detail.get("behaviour") or {})
    # Rows computed before the texts were German keep their stored evidence.
    shown["profiles"] = [
        {**p, "rule": PROFILE_RULES.get(str(p.get("profile")), p.get("rule"))}
        for p in shown.get("profiles") or []
    ]
    if detail.get("behaviour"):
        detail["behaviour"] = shown
    dims = detail.get("dimensions") or {}
    missing = sorted(
        {m for d in dims.values() for m in (d.get("missing") or [])}
        | set((detail.get("quality") or {}).get("gaps") or [])
    )
    return {
        "available": True,
        "summary": _row(row),
        "detail": detail,
        "missing_information": missing,
        "history": [
            {
                "at": _iso(h.at),
                "from": h.from_state,
                "to": h.to_state,
                "reason": h.reason,
                "changes": h.changes,
                "figures": h.figures,
            }
            for h in history
        ],
        "relations": [
            {
                "hint_key": h.hint_key,
                "kind": h.kind,
                "category": h.category,
                "members": h.members,
                "strength": h.strength,
                "evidence": h.evidence,
                "counter": rel.COUNTER.get(h.kind, h.counter),
                "current": h.current,
                "first_seen_at": _iso(h.first_seen_at),
            }
            for h in hints
        ],
        "snapshots": [
            {
                "snapshot_id": str(s.snapshot_id),
                "group": s.group_name,
                "rank": s.rank,
                "taken_at": _iso(s.taken_at),
                "exploratory": s.exploratory,
            }
            for s in snapshots
        ],
        "label": "Beobachtete und hypothetische Werte sind gekennzeichnet; keine Handelsempfehlung",
    }


async def compare(
    sessions: async_sessionmaker[AsyncSession], addresses: Sequence[str]
) -> dict[str, Any]:
    picked = list(dict.fromkeys(addresses))[:MAX_COMPARE]
    wa = t.wallet_analytics
    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        rows = (await session.execute(select(*_LIST_COLUMNS).where(wa.c.address.in_(picked)))).all()
    found = {r.address: _row(r) for r in rows}
    return {
        "available": True,
        "rows": [found[a] for a in picked if a in found],
        "missing": [a for a in picked if a not in found],
    }


async def relation_graph(
    sessions: async_sessionmaker[AsyncSession], *, limit: int = 60
) -> dict[str, Any]:
    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        hints = (
            await session.execute(
                select(t.relation_hints)
                .where(t.relation_hints.c.current.is_(True))
                .order_by(t.relation_hints.c.strength.desc(), t.relation_hints.c.hint_key)
                .limit(max(1, min(limit, 200)))
            )
        ).all()
        members = sorted({m for h in hints for m in (h.members or [])})
        states = {
            r.address: (r.watch_state, r.net_closed)
            for r in (
                await session.execute(
                    select(
                        t.wallet_analytics.c.address,
                        t.wallet_analytics.c.watch_state,
                        t.wallet_analytics.c.net_closed,
                    ).where(t.wallet_analytics.c.address.in_(members))
                )
            ).all()
        }
    edges = []
    for h in hints:
        ms = list(h.members or [])
        if len(ms) == 1:
            continue
        for i, a in enumerate(ms):
            for b in ms[i + 1 :]:
                edges.append({"source": a, "target": b, "kind": h.kind, "category": h.category})
    return {
        "available": True,
        "nodes": [
            {
                "address": m,
                "watch_state": (states.get(m) or (None, None))[0],
                "net_closed_sol": _sol((states.get(m) or (None, None))[1]),
            }
            for m in members
        ],
        "edges": edges[:1000],
        "hints": [
            {
                "hint_key": h.hint_key,
                "kind": h.kind,
                "category": h.category,
                "members": h.members,
                "strength": h.strength,
                "evidence": h.evidence,
                "counter": rel.COUNTER.get(h.kind, h.counter),
            }
            for h in hints
        ],
        "label": (
            "Hinweise mit Quellen und Gegenargumenten; keine Aussage über Kontrolle oder Identität"
        ),
    }


async def validation(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    from src.solana.wallets.analytics import validation as vd

    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        snaps = (
            await session.execute(
                select(t.rank_snapshots).order_by(t.rank_snapshots.c.taken_at.desc()).limit(30)
            )
        ).all()
        results = (
            await session.execute(
                select(t.validation_results).where(
                    t.validation_results.c.snapshot_id.in_([s.snapshot_id for s in snaps])
                )
            )
        ).all()
        validated, _ = await _state(session, "validated")
    by_snapshot: dict[str, dict[int, Any]] = {}
    for r in results:
        by_snapshot.setdefault(str(r.snapshot_id), {})[r.horizon_hours] = r
    out = []
    for s in snaps:
        taken = s.taken_at if s.taken_at.tzinfo else s.taken_at.replace(tzinfo=UTC)
        horizons = []
        for h in vd.HORIZONS_HOURS:
            found = by_snapshot.get(str(s.snapshot_id), {}).get(h)
            horizons.append(
                {
                    "horizon_hours": h,
                    "due_at": (taken + timedelta(hours=h) + vd.SETTLE).isoformat(),
                    "status": found.status if found else "VALIDATION_PENDING",
                    "by_group": found.by_group if found else None,
                    "comparison": found.comparison if found else None,
                    "evaluated_at": _iso(found.evaluated_at) if found else None,
                }
            )
        out.append(
            {
                "snapshot_id": str(s.snapshot_id),
                "taken_at": taken.isoformat(),
                "data_cutoff": _iso(s.data_cutoff),
                "exploratory": s.exploratory,
                "counts": s.counts,
                "coverage": s.coverage,
                "params_digest": s.params_digest,
                "rules_version": s.rules_version,
                "horizons": horizons,
            }
        )
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "snapshots": out,
        "validated": (validated or {}).get("addresses", []),
        "validated_rule": rn.VALIDATED_RULE,
        "rules": {
            "horizons_hours": list(vd.HORIZONS_HOURS),
            "market_sources": list(vd.MARKET_SOURCES),
            "independence": (
                "Es zählen nur Positionen, die nach dem Snapshot eröffnet wurden, und nur "
                "marktweite Stream-Aufzeichnungen (Anreicherungsdaten bevorzugen die "
                "ausgewählten Wallets und bleiben außen vor)."
            ),
            "exploratory_note": (
                "Historische Werte (Rangliste, Kennzahlen) sind explorativ; nur die Prüfung "
                "nach einem Snapshot ist eine Validierung."
            ),
        },
    }


CONSUMERS: Final = {
    "ORBIT": "market participation and activity of validated wallets (activity, profiles)",
    "ATLAS": "creator relations, funding and risks (relation hints, NETWORK_RISK)",
    "SIGNAL": "organic versus coordinated activity (SAME_SLOT_* hints, group membership)",
    "VECTOR": "market structure and behaviour of successful participants (behaviour features)",
    "PULSE": "timing of possible signals (entry age, delays of the replication)",
    "ANCHOR": "economic and liquidity plausibility (realized figures, entry/exit liquidity)",
    "FUSE": "joining independent evidence (dimensions kept separate, never a total)",
    "COMMANDER": "later strategic use (only VALIDATED wallets; not enabled)",
    "SENTINEL": "unchanged: no field of this contract grants or approves anything",
    "LEDGER": "traceability and cost (rules versions, snapshot ids, data cutoff)",
}


async def contract(sessions: async_sessionmaker[AsyncSession], *, now: datetime) -> dict[str, Any]:
    wa = t.wallet_analytics
    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        rows = (
            await session.execute(
                select(*_LIST_COLUMNS)
                .where(wa.c.watch_state == "VALIDATED")
                .order_by(wa.c.ci_low.desc().nulls_last(), wa.c.address)
                .limit(100)
            )
        ).all()
        candidates = await _count(
            session,
            select(func.count())
            .select_from(wa)
            .where(wa.c.watch_state.in_(("QUALIFIED", "VALIDATION_PENDING"))),
        )
    signals = [
        {
            "address": r.address,
            "state": r.watch_state,
            "profiles": r.profiles or [],
            "dimensions": _row(r)["levels"],
            "closed_positions": r.positions_closed,
            "net_closed_sol": _sol(r.net_closed),
            "ci_low_sol": _sol(r.ci_low),
            "last_trade_at": _iso(r.last_trade_at),
            "as_of": _iso(r.computed_at),
        }
        for r in rows
    ]
    return {
        "available": True,
        "contract": CONTRACT_VERSION,
        "generated_at": now.isoformat(),
        "rules": rn.RULES,
        "mode": "READ_ONLY",
        "activation": "NOT_ACTIVE: no agent consumes this contract yet",
        "status": "OK" if signals else "NO_VALIDATED_WALLETS",
        "signals": signals,
        "candidates_awaiting_validation": candidates,
        "consumers": CONSUMERS,
        "guarantees": [
            "only wallets in state VALIDATED are listed (forward validation passed)",
            "no field is a trade signal, an order, an approval or a release",
            "every dimension is separate; there is no total score",
            "trade_release stays NOT_GRANTED; SENTINEL is unchanged",
        ],
        "schema": {
            "address": "base58 signing key",
            "state": "watch state (VALIDATED only)",
            "profiles": "evidenced behaviour profiles",
            "dimensions": "PERFORMANCE, CONSISTENCY, RISK, REPRODUCIBILITY, DATA_QUALITY, "
            "NETWORK_RISK, ACTIVITY levels",
            "closed_positions": "int",
            "net_closed_sol": "decimal string, observed",
            "ci_low_sol": "decimal string, 90 % cluster-bootstrap lower bound",
            "last_trade_at": "ISO-8601",
            "as_of": "ISO-8601 of the computation",
        },
    }


async def costs(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with sessions() as session:
        if not await _ready(session):
            return _unavailable()
        model, at = await _state(session, "cost_model")
    return {"available": True, "cost_model": model, "computed_at": _iso(at)}


__all__ = [
    "CONSUMERS",
    "CONTRACT_VERSION",
    "DEFINITIONS",
    "SORTS",
    "compare",
    "contract",
    "costs",
    "overview",
    "ranking",
    "relation_graph",
    "validation",
    "wallet",
]
