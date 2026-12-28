"""The data quality, cost and system views of the cockpit (read only, schema v12)."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.exits import rules as exit_rules
from src.solana.wallets.exits import runner as exits
from src.solana.wallets.exits.evidence import GAPS
from src.solana.wallets.observe import operate as observe
from src.solana.wallets.observe import policy, security
from src.solana.wallets.quality import coverage, plan
from src.solana.wallets.research import runner
from src.solana.wallets.research.history import utc

PERIODS: Final = {"24h": 1, "7d": 7, "14d": 14, "30d": 30}
MONITOR_STALE: Final = timedelta(minutes=5)
MESSAGES: Final = 10
LIVE: Final = "stream:%"


async def _ready(session: AsyncSession) -> dict[str, Any] | None:
    if await exits.available(session):
        return None
    return {
        "available": False,
        "reason": f"WALLET_SCHEMA_BELOW_{exits.SCHEMA}: this view needs wallet schema "
        f"{exits.SCHEMA}",
    }


async def _seen(session: AsyncSession, table: Any, start: datetime, end: datetime,
                *conditions: Any) -> list[coverage.Seen]:  # fmt: skip
    rows = await session.execute(
        select(table.c.mint, table.c.subscribed_at, table.c.ended_at, table.c.end_reason).where(
            table.c.subscribed_at >= start,
            table.c.subscribed_at < end,
            table.c.is_fixture.is_(False),
            *conditions,
        )
    )
    return [
        coverage.Seen(r.mint, utc(r.subscribed_at), utc(r.ended_at), r.end_reason)
        for r in rows.all()
    ]


async def _figures(session: AsyncSession, start: datetime, end: datetime) -> dict[str, Any]:
    """The success criteria of one stretch of time, from the live capture only."""
    mw, sw, ms, tr, dd = (
        t.market_watches,
        t.state_watches,
        t.market_security,
        t.trades,
        t.discovery_days,
    )
    log_watches = await _seen(session, mw, start, end, mw.c.source_key.like(LIVE))
    state_watches = await _seen(session, sw, start, end)
    spans = {
        r.mint: (utc(r.first), utc(r.last))
        for r in (
            await session.execute(
                select(
                    tr.c.mint,
                    func.min(tr.c.event_time).label("first"),
                    func.max(tr.c.event_time).label("last"),
                )
                .where(tr.c.source_key.like(LIVE), tr.c.event_time >= start, tr.c.event_time < end)
                .group_by(tr.c.mint)
            )
        ).all()
    }
    readings = (
        await session.execute(
            select(
                ms.c.mint,
                ms.c.verdict,
                ms.c.source_key,
                func.count().label("n"),
            )
            .where(ms.c.known_at >= start, ms.c.known_at < end, ms.c.is_fixture.is_(False))
            .group_by(ms.c.mint, ms.c.verdict, ms.c.source_key)
        )
    ).all()
    verdicts = Counter[str]()
    for row in readings:
        verdicts[row.verdict] += int(row.n)
    captured = (
        await session.execute(
            select(
                func.sum(dd.c.trades_new),
                func.sum(dd.c.traders_new),
                func.sum(dd.c.outage_seconds),
                func.sum(dd.c.connected_seconds),
                func.sum(dd.c.reconnects),
            ).where(
                dd.c.day >= start.date(),
                dd.c.day <= (end - timedelta(microseconds=1)).date(),
                dd.c.source == "HELIUS_LOGS",
                dd.c.is_fixture.is_(False),
            )
        )
    ).one()
    counts = [int(v or 0) for v in captured]
    signals = await _funnel(session, start, end)
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "hours": round((end - start).total_seconds() / 3_600, 1),
        "durations": coverage.durations(log_watches, state_watches, spans),
        "security": {
            "markets": len({r.mint for r in readings}),
            "markets_live": len(
                {r.mint for r in readings if not r.source_key.startswith("pilot:")}
            ),
            "readings": sum(verdicts.values()),
            "verdicts": dict(verdicts),
        },
        "capture": {
            "trades": counts[0],
            "wallets": counts[1],
            "outage_seconds": counts[2],
            "connected_seconds": counts[3],
            "reconnects": counts[4],
            "basis": "whole UTC days",
        },
        "funnel": signals,
    }


async def _funnel(session: AsyncSession, start: datetime, end: datetime) -> dict[str, Any]:
    eo = t.exit_outcomes
    rows = (
        await session.execute(
            select(eo.c.variant, eo.c.stage, eo.c.evidence["reach"].label("reach")).where(
                eo.c.protocol == exit_rules.PROTOCOL,
                eo.c.signal_at >= start,
                eo.c.signal_at < end,
                eo.c.is_fixture.is_(False),
            )
        )
    ).all()
    by_variant: dict[str, list[tuple[str, str, Mapping[str, Any], int]]] = defaultdict(list)
    for row in rows:
        by_variant[row.variant].append((row.variant, row.stage, row.reach or {}, 1))
    return {
        variant: coverage.funnel(by_variant.get(variant, [])) for variant in exit_rules.VARIANTS
    }


async def quality(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, period: str = "7d"
) -> dict[str, Any]:
    if period not in PERIODS:
        raise ValueError(f"unknown period: {period}")
    async with sessions() as session:
        missing = await _ready(session)
        if missing is not None:
            return missing
        epochs = await observe.epochs(session)
        starts = [datetime.fromisoformat(e["since"]) for e in epochs if e["enabled"]]
        changed = min(starts) if starts else None
        begin = now - timedelta(days=PERIODS[period])
        first_live = await session.scalar(
            select(func.min(t.market_watches.c.subscribed_at)).where(
                t.market_watches.c.source_key.like(LIVE)
            )
        )
        comparison = None
        if changed is not None and first_live is not None:
            # Never pooled: the way of capturing changed at that moment.
            comparison = {
                "before": await _figures(session, max(utc(first_live), changed
                                                      - timedelta(days=PERIODS[period])), changed),
                "after": await _figures(session, max(changed, begin), now),
            }  # fmt: skip
        pools = (
            await session.execute(
                select(t.market_pools.c.status, func.count()).group_by(t.market_pools.c.status)
            )
        ).all()
        activation = await observe.activation(sessions)
        return {
            "available": True,
            "period": period,
            "periods": list(PERIODS),
            "current": await _figures(session, begin, now),
            "epochs": epochs,
            "comparison": comparison,
            "activation": {
                part: {
                    "enabled": observe.day_limit(activation, part) > 0,
                    "day_credits": observe.LIMITS[part],
                }
                for part in observe.PARTS
            },
            "pools": {str(k): int(v) for k, v in pools},
            "gap_names": GAPS,
            "horizons": coverage.HORIZONS,
            "live_since": None if first_live is None else utc(first_live).isoformat(),
            "exits_frozen": await runner.protocol_row(session, exit_rules.PROTOCOL) is not None,
        }


# --------------------------------------------------------------------------- costs


async def costs(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, days: int = 3
) -> dict[str, Any]:
    """Areas, scenarios and the calibration, from what the controller stored."""
    async with sessions() as session:
        missing = await _ready(session)
        if missing is not None:
            return missing
        st = t.analytics_state
        row = (
            await session.execute(
                select(st.c.value, st.c.updated_at).where(st.c.key == "cost_model")
            )
        ).first()
        model = {} if row is None else dict(row.value)
        ledger = list(model.get("by_consumer") or [])
        chosen = [(now - timedelta(days=d)).date() for d in range(1, days + 1)]
        whole_days = [d for d in chosen if any(r["day"] == d.isoformat() for r in ledger)]
        whole = [d.isoformat() for d in whole_days]
        # The results of exactly the days whose credits are counted.
        start = datetime.combine(min(whole_days or chosen), datetime.min.time(), tzinfo=now.tzinfo)
        end = datetime.combine(now.date(), datetime.min.time(), tzinfo=now.tzinfo)
        stored = await runner.get_state(session, "observe_days") or {}
        observed = _mean([dict(stored[d]) for d in whole if d in stored])
        local = 0.0
        for table in (t.analytics_runs, t.research_runs):
            local += float(
                await session.scalar(
                    select(func.sum(table.c.seconds)).where(
                        table.c.started_at >= now - timedelta(hours=24)
                    )
                )
                or 0
            )
        estimated = await session.scalar(
            select(func.sum(t.discovery_days.c.credits_estimated)).where(
                t.discovery_days.c.day.in_(whole_days)
            )
        )
        figures = await _figures(session, start, end)
        sufficient = await session.scalar(
            select(func.sum(t.operation_days.c.wallets_sufficient)).where(
                t.operation_days.c.kind == "LIFECYCLE",
                t.operation_days.c.day.in_(whole_days),
            )
        )
        od = t.operation_days
        saved = (
            await session.execute(
                select(
                    func.sum(od.c.transactions_known),
                    func.sum(od.c.cache_hits),
                    func.sum(od.c.listings_skipped),
                    func.sum(od.c.requests),
                ).where(od.c.kind == "ENRICHMENT", od.c.day >= (now - timedelta(days=7)).date())
            )
        ).one()
    activation = await observe.activation(sessions)
    rows = plan.areas(
        ledger,
        whole,
        observed=observed,
        local_seconds=local,
        enabled={p: observe.day_limit(activation, p) > 0 for p in observe.PARTS},
        discovery_bytes=int(float(estimated or 0) * plan.BYTES_PER_CREDIT / len(whole))
        if whole
        else None,
    )
    total = sum(int(r["reserved"]) for r in ledger if r["day"] in whole)
    steps = [
        {s["key"]: s["count"] for s in figures["funnel"][v]["steps"]} for v in ("A2", "B3_60", "C")
    ]
    return {
        "available": True,
        "days": whole,
        "areas": rows,
        "scenarios": plan.scenarios(rows, model.get("projections")),
        "limits": plan.LIMITS,
        "reserved": total,
        "per_result": plan.per_result(
            total if whole else None,
            {
                "new_wallet": figures["capture"]["wallets"],
                "new_trade": figures["capture"]["trades"],
                "evaluable_wallet": int(sufficient or 0),
                "observed_position": sum(s["entry"] for s in steps),
                "evaluable_signal": sum(s["exit"] for s in steps),
                "complete_signal": sum(s["complete"] for s in steps),
            },
        ),
        "today": plan.per_day(ledger, None, [now.date().isoformat()]),
        "avoided": {
            "days": 7,
            "known": int(saved[0] or 0),
            "cached": int(saved[1] or 0),
            "listings": int(saved[2] or 0),
            "requests": int(saved[3] or 0),
        },
        # None where no subscription of these days was recorded: not known, not none.
        "distinct_markets": figures["durations"]["markets"] or None,
        "calibration": {
            "readings": model.get("readings"),
            "in_force": model.get("in_force"),
            "proposal": model.get("proposal"),
            "guard": model.get("worst_case_guard"),
            "projections": model.get("projections"),
            "evidence": model.get("evidence"),
            "decision": model.get("decision"),
        },
        "computed_at": None if row is None else utc(row.updated_at).isoformat(),
        "policy": policy.POLICY,
    }


def _mean(days: Sequence[Mapping[str, int]]) -> dict[str, int]:
    names = {name for day in days for name in day}
    return {name: round(sum(int(d.get(name, 0)) for d in days) / len(days)) for name in names}


# --------------------------------------------------------------------------- system


def system(directory: Path, *, now: datetime) -> dict[str, Any]:
    """What the independent monitor saw last. A silent monitor is itself a fault."""
    try:
        document = json.loads((directory / "state.json").read_text(encoding="utf-8"))
        at = datetime.fromisoformat(document["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {
            "available": False,
            "reason": "MONITOR_NOT_RUNNING: no pass of the wallet monitor is recorded",
        }
    try:
        lines = (directory / "outbox.jsonl").read_text(encoding="utf-8").splitlines()
        messages = [json.loads(line) for line in lines[-MESSAGES:]][::-1]
    except (OSError, ValueError):
        messages = []
    incidents = dict(document.get("incidents") or {})
    return {
        "available": True,
        "at": at.isoformat(),
        "stale": now - at > MONITOR_STALE,
        "overall": document["overall"],
        "parts": document["parts"],
        "incident": incidents.get("incident"),
        "last_incident": incidents.get("last_incident"),
        "history": list(incidents.get("history") or [])[::-1],
        "facts": document.get("facts") or {},
        "transport": document.get("transport"),
        "transport_reason": document.get("transport_reason"),
        "maintenance_until": document.get("maintenance_until"),
        "messages": messages,
    }


SECURITY_STATES: Final = (
    security.VERIFIED,
    security.REJECTED,
    security.INCOMPLETE,
    security.STALE,
    security.UNKNOWN,
)

__all__ = ["costs", "quality", "system"]
