"""How long each step takes from the event on the chain to the decision.

Measured from the stored moments of what was really received and decided in the
span; nothing is assumed. A signal found while importing old history says nothing
about the speed of the live path and is kept in a row of its own.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select

from src.solana.hub import flow
from src.solana.hub.parts import (
    SUPPLEMENT_SECONDS,
    Sessions,
    given,
    iso,
    part,
    ready,
    spread,
    together,
)
from src.solana.signals import rules
from src.solana.signals import sql as s
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

MAX_TRADES: Final = 5_000
MAX_SIGNALS: Final = 2_000
RECEIVED: Final = 120  # seconds after the event: received as it happened, not imported
MODES: Final = {
    "LIVE": "live entschieden",
    "LATE": "live empfangen, verspätet entschieden (RECONSTRUCTED)",
    "HISTORY": "aus importierter Historie (RECONSTRUCTED)",
}


async def _received(source: Sessions, start: datetime, now: datetime) -> dict[str, Any]:
    tr = t.trades.c
    async with source() as session:
        rows = (
            await session.execute(
                select(tr.event_time, tr.known_at, tr.imported_at)
                .where(
                    tr.imported_at >= start, tr.imported_at < now, tr.source_key.like(flow.LIVE),
                    tr.is_fixture.is_(False),
                )
                .order_by(tr.imported_at.desc())
                .limit(MAX_TRADES)
            )
        ).all()  # fmt: skip
        rr = t.research_runs.c
        runs = [
            utc(x)
            for x in (
                await session.execute(
                    select(rr.started_at).where(rr.started_at >= start).order_by(rr.started_at)
                )
            ).scalars()
        ]
    return {
        "trades": len(rows), "truncated": len(rows) == MAX_TRADES,
        "receipt": spread([(utc(r.known_at) - utc(r.event_time)).total_seconds() for r in rows]),
        "storage": spread([(utc(r.imported_at) - utc(r.event_time)).total_seconds() for r in rows]),
        "research_every": spread(
            [(b - a).total_seconds() for a, b in zip(runs, runs[1:], strict=False)]
        ),
    }  # fmt: skip


async def _researched(source: Sessions | None, keys: list[str]) -> dict[str, Any]:
    rs = t.research_signals.c
    at: dict[str, datetime] = {}
    async with given(source)() as session:
        for n in range(0, len(keys), 500):
            for r in await session.execute(
                select(rs.signal_key, rs.recorded_at).where(rs.signal_key.in_(keys[n : n + 500]))
            ):
                at[r.signal_key] = utc(r.recorded_at)
    return {"at": at}


async def _decided(
    store: Sessions, source: Sessions | None, start: datetime, now: datetime
) -> dict[str, Any]:
    g, c, d = s.signals.c, s.current.c, s.decisions.c
    async with store() as session:
        rows = (
            await session.execute(
                select(
                    g.key, g.strategy, g.signal_at, g.available_at, g.recorded_at, g.source_key,
                    c.mode,
                )
                .join(s.current, c.key == g.key)
                .where(
                    g.recorded_at >= start, g.recorded_at < now, g.is_fixture.is_(False),
                    g.rules_version == rules.VERSION,
                )
                .order_by(g.recorded_at.desc())
                .limit(MAX_SIGNALS)
            )
        ).all()  # fmt: skip
        decided: dict[str, datetime] = {}
        for n in range(0, len(rows), 500):
            for key, at in await session.execute(
                select(d.key, func.min(d.recorded_at))
                .where(d.key.in_([r.key for r in rows[n : n + 500]]))
                .group_by(d.key)
            ):
                decided[key] = utc(at)
    # When the research found it: a step more, without which the others still stand.
    keys = [r.source_key for r in rows if r.source_key]
    research = await part(_researched(source, keys), seconds=SUPPLEMENT_SECONDS)
    found: dict[str, datetime] = research.get("at", {})
    steps: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        event, known, stored = utc(r.signal_at), utc(r.available_at), utc(r.recorded_at)
        mode = "LIVE" if r.mode == "LIVE" else "LATE"
        if mode == "LATE" and (known - event).total_seconds() > RECEIVED:
            mode = "HISTORY"
        own = steps[(r.strategy, mode)]
        own["known"].append((known - event).total_seconds())
        at = found.get(r.source_key or "")
        if at is not None:
            own["research"].append((at - known).total_seconds())
            own["taken_over"].append((stored - at).total_seconds())
        elif not r.source_key:
            own["detected"].append((stored - known).total_seconds())
        if r.key in decided:
            own["decision"].append((decided[r.key] - stored).total_seconds())
        own["total"].append((stored - event).total_seconds())
    names = ("known", "research", "taken_over", "detected", "decision", "total")
    return {
        "signals": len(rows), "truncated": len(rows) == MAX_SIGNALS, "modes": MODES,
        "research_missing": research.get("reason") if keys else None,
        "rows": [
            {
                "strategy": strategy, "mode": mode, "signals": len(own["total"]),
                "steps": {x: spread(own[x]) for x in names},
            }
            for (strategy, mode), own in sorted(steps.items())
        ],
    }  # fmt: skip


async def latency(
    source: Sessions | None, store: Sessions | None, *, hours: int, now: datetime
) -> dict[str, Any]:
    start = now - timedelta(hours=hours)

    async def received() -> dict[str, Any]:
        return await _received(given(source), start, now)

    async def decided() -> dict[str, Any]:
        return await _decided(await ready(store), source, start, now)

    return {
        "hours": hours, "from": iso(start), "until": iso(now),
        **await together(capture=received(), signals=decided()),
        # Not measured: it happens in the reader's browser.
        "display": {"state": "NOT_MEASURED", "every_seconds": 30,
                    "text": "Die Seite fragt alle 30 Sekunden neu; die Schnittstelle hält "
                            "Antworten höchstens 60 Sekunden."},
        "live_seconds": rules.LIVE_SECONDS,
    }  # fmt: skip
