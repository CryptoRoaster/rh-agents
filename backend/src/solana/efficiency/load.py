"""Reads the recorded operation for the measurement and the simulation. Never writes."""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.efficiency import observation, replay, scenarios, study
from src.solana.hub.flow import LIVE, discovery
from src.solana.markets import measure
from src.solana.markets import sql as m
from src.solana.signals import rules
from src.solana.signals import sql as s
from src.solana.signals.rules import SUPPORTED_KINDS
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

Sessions = async_sessionmaker[AsyncSession]
SETTLE: Final = timedelta(seconds=3)
FRESH: Final = timedelta(seconds=21_600)  # the discovery's own limit for a fresh launch
CHUNK: Final = 500
MIN_FULL: Final = 10  # full connections the two byte prices need
BEFORE: Final = timedelta(hours=6)  # connections from before a window, to know what led in


@dataclass
class Watch:
    watched: observation.Watched
    messages: int
    first_seen_at: datetime | None
    trades: list[tuple[datetime, str, str]] = field(default_factory=list)  # receipt, wallet, kind


@dataclass
class Observed:
    since: datetime | None  # the first watch ever recorded: before it nothing is known
    watches: list[Watch]
    first_known: Mapping[str, datetime]
    connections: list[dict[str, Any]]  # from the ledger; empty without it
    # A watch is recorded when it ends. One that is running counts from the last change of
    # its market, which can only be too late; its messages are not known yet.
    running: list[Watch] = field(default_factory=list)

    @property
    def spans(self) -> list[observation.Watched]:
        return [w.watched for w in (*self.watches, *self.running)]


async def observed(
    source: Sessions, budget: Sessions | None, start: datetime, end: datetime
) -> Observed:
    w, tr, dm, wa = t.market_watches.c, t.trades.c, t.discovery_markets.c, t.wallet_activity.c
    async with source() as session:
        first = await session.scalar(
            select(func.min(w.subscribed_at)).where(w.source_key.like(LIVE))
        )
        rows = (
            await session.execute(
                select(
                    w.mint, w.subscribed_at, w.ended_at, w.end_reason, w.messages, w.trades,
                    dm.first_seen_at,
                )
                .join(t.discovery_markets, dm.mint == w.mint, isouter=True)
                .where(
                    w.recorded_at >= start, w.subscribed_at < end, w.source_key.like(LIVE),
                    w.is_fixture.is_(False),
                )
                .order_by(w.subscribed_at, w.mint)
            )
        ).all()  # fmt: skip
        watches = [
            Watch(
                observation.Watched(
                    r.mint, utc(r.subscribed_at), utc(r.ended_at), r.end_reason, int(r.trades)
                ),
                int(r.messages),
                None if r.first_seen_at is None else utc(r.first_seen_at),
            )
            for r in rows
        ]
        running = []
        state = await discovery(source, end)
        if state["fresh"] and state.get("state") == "WATCHING":
            for r in await session.execute(
                select(dm.mint, dm.updated_at, dm.first_seen_at).where(
                    dm.state == "WATCHING", dm.updated_at >= start, dm.updated_at < end
                )
            ):
                span = observation.Watched(r.mint, utc(r.updated_at), end, "RUNNING")
                running.append(Watch(span, 0, utc(r.first_seen_at)))
        of_mint: dict[str, list[Watch]] = defaultdict(list)
        for watch in (*watches, *running):
            of_mint[watch.watched.mint].append(watch)
        wallets: set[str] = set()
        for r in await session.execute(
            select(tr.mint, tr.wallet, tr.known_at, tr.curve_kind).where(
                tr.imported_at >= start, tr.imported_at < end + timedelta(minutes=1),
                tr.source_key.like(LIVE), tr.is_fixture.is_(False),
            )
        ):  # fmt: skip
            at = utc(r.known_at)
            for watch in of_mint.get(r.mint, []):
                if watch.watched.start <= at <= watch.watched.end + SETTLE:
                    watch.trades.append((at, r.wallet, r.curve_kind))
                    wallets.add(r.wallet)
                    break
        known: dict[str, datetime] = {}
        names = sorted(wallets)
        for n in range(0, len(names), CHUNK):
            for r in await session.execute(
                select(wa.address, wa.first_known_at).where(
                    wa.address.in_(names[n : n + CHUNK]), wa.first_known_at.is_not(None)
                )
            ):
                known[r.address] = utc(r.first_known_at)
    for watch in running:
        watch.watched = replace(watch.watched, trades=len(watch.trades))
    found = [] if budget is None else await measure.connections(budget, start - BEFORE)
    if budget is not None and running:
        found += await _open_connections(budget, end)
    return Observed(
        None if first is None else utc(first), watches, known,
        [c for c in found if c["start"] < end], running,
    )  # fmt: skip


async def _open_connections(budget: Sessions, end: datetime) -> list[dict[str, Any]]:
    """The connection that is not settled yet; asked only while a market is watched."""
    from src.solana.providerbudget.sql import reservations

    rv = reservations.c
    async with budget() as session:
        rows = await session.execute(
            select(rv.created_at, rv.reserved)
            .where(
                rv.consumer == "DISCOVERY", rv.method == "websocket", rv.settled_at.is_(None),
                rv.created_at >= end - timedelta(hours=2), rv.created_at < end,
            )
            .order_by(rv.created_at.desc())
            .limit(1)
        )  # fmt: skip
        return [
            {
                "start": utc(r.created_at), "end": end, "outcome": "RUNNING",
                "reserved": int(r.reserved),
            }
            for r in rows
        ]  # fmt: skip


async def began(store: Sessions) -> datetime | None:
    """The first decision ever stored: what was received before it could not be in time."""
    async with store() as session:
        first = await session.scalar(
            select(func.min(s.decisions.c.recorded_at))
            .join(s.signals, s.signals.c.key == s.decisions.c.key)
            .where(s.signals.c.is_fixture.is_(False))
        )
    return None if first is None else utc(first)


def byte_prices(seen: Observed, session_bytes: int) -> scenarios.Prices | None:
    """Least squares over the connections that ended because their bytes were used up. None
    if they are too few or too alike to tell the two prices apart."""
    rows = []
    for c in seen.connections:
        if c["outcome"] != "SESSION_BYTES":
            continue
        own = [w for w in seen.watches if c["start"] <= w.watched.start <= c["end"]]
        messages, trades = sum(w.messages for w in own), sum(w.watched.trades for w in own)
        if messages:
            rows.append((max(0, messages - trades), trades))
    a, b, c_ = (sum(x[i] * x[j] for x in rows) for i, j in ((0, 0), (0, 1), (1, 1)))
    d, e = (session_bytes * sum(x[i] for x in rows) for i in (0, 1))
    apart = a * c_ - b * b
    if len(rows) < MIN_FULL or apart <= 1e-6 * a * c_:
        return None
    plain, trade = (d * c_ - b * e) / apart, (a * e - b * d) / apart
    return scenarios.Prices(plain, trade) if plain > 0 and trade > 0 else None


def traces(
    seen: Observed, signals: Sequence[study.Signal], fast: Mapping[str, replay.Found],
    operated: Mapping[str, study.Signal], begun: datetime | None = None,
) -> list[tuple[datetime, scenarios.Trace]]:  # fmt: skip
    """Every recorded watch as the simulation draws it, with its start. `signals` are the
    ones the replay found: each belongs to the watch that received its trade. One received
    before `begun`, the start of the running signal service, had no chance to be in time:
    it weighs as much as the share of its strategy that was in time afterwards."""
    of_mint: dict[str, list[study.Signal]] = defaultdict(list)
    for signal in signals:
        of_mint[signal.mint].append(signal)
    tally: dict[str, list[bool]] = defaultdict(list)

    def in_time(key: str) -> bool:
        now = operated.get(key)
        return (
            now is not None
            and now.persisted_at is not None
            and (now.persisted_at <= now.valid_until)
        )

    def rated(signal: study.Signal) -> bool:
        return begun is not None and signal.received_at >= begun

    for signal in signals:
        if rated(signal):
            tally[signal.strategy].append(in_time(signal.key))
    shares = {k: sum(v) / len(v) for k, v in tally.items()}
    before: set[str] = set()
    idle = [(c["start"], c["end"]) for c in seen.connections if c["outcome"] == "IDLE"]
    out = []
    for watch in seen.watches:
        w = watch.watched
        long, silent = max(1.0, (w.end - w.start).total_seconds()), 0.0
        cut_off = w.reason.startswith(("CONNECTION_ENDED", "RUN_ENDED"))
        if w.reason == "QUIET":
            # It ended because no trade came for this long. When its messages came is not
            # recorded; that they stopped with the trades is an assumption, checked by the
            # share of connections that end in silence.
            silent = float(dc.QUIET_SECONDS)
        # A watch is recorded up to the last frame. When its connection ended for silence,
        # the market sent nothing until then either, and would have been given up soon.
        closed = next((b for a, b in idle if cut_off and a <= w.start <= b), None)
        if closed is not None:
            silent = float(dc.QUIET_SECONDS)
            long += dc.IDLE_SECONDS + (dc.QUIET_SECONDS - dc.IDLE_SECONDS)
            cut_off = False
        fresh = watch.first_seen_at is not None and w.start - watch.first_seen_at <= FRESH
        kind = "rewatch" if w.mint in before else "fresh" if fresh else "comparison"
        before.add(w.mint)
        raised = []
        for signal in of_mint.get(w.mint, []):
            if w.start <= signal.received_at <= w.end + SETTLE:
                own = fast.get(signal.key)
                raised.append(
                    scenarios.Raised(
                        (signal.received_at - w.start).total_seconds(),
                        signal.strategy,
                        signal.open, bool(signal.refused),
                        float(in_time(signal.key)) if rated(signal)
                        else shares.get(signal.strategy, 0.0),
                        own is not None and own.persisted_at <= own.valid_until,
                    )
                )  # fmt: skip

        def offset(at: datetime, start: datetime = w.start) -> float:
            return max(0.0, (at - start).total_seconds())

        own_trades = sorted(watch.trades)
        new = [offset(at) for at, wallet, _ in own_trades if seen.first_known.get(wallet) == at]
        out.append(
            (
                w.start,
                scenarios.Trace(
                    kind, long, watch.messages,
                    tuple(offset(at) for at, _, _ in own_trades),
                    tuple(offset(at) for at, _, k in own_trades if k in SUPPORTED_KINDS),
                    tuple(new), tuple(sorted(raised, key=lambda r: r.offset)),
                    censored=cut_off,
                    first_look=w.reason == "FIRST_LOOK_DONE",
                    silent=silent,
                    mint=w.mint,
                ),
            )
        )  # fmt: skip
    return out


async def operated(
    store: Sessions, source: Sessions, start: datetime, end: datetime
) -> list[study.Signal]:
    """The signals the running operation stored, with their first decision."""
    g, d = s.signals.c, s.decisions.c
    first = select(d.key, func.min(d.seq).label("seq")).group_by(d.key).subquery()
    async with store() as session:
        rows = (
            await session.execute(
                select(
                    # Only the parts that are used: a month of whole documents is large.
                    g.key, g.strategy, g.mint, g.signal_at, g.available_at,
                    g.document[("market", "market_intelligence")].label("reading"),
                    g.document[("market", "market_kind")].as_string().label("kind"),
                    d.decided_at, d.recorded_at, d.document["gates"].label("gates"),
                )
                .join(first, first.c.key == g.key)
                .join(s.decisions, (d.key == g.key) & (d.seq == first.c.seq))
                .where(
                    g.recorded_at >= start, g.signal_at < end, g.is_fixture.is_(False),
                    g.rules_version == rules.VERSION,
                )
                .order_by(g.signal_at, g.key)
            )
        ).all()  # fmt: skip
    runs: list[tuple[datetime, datetime]] = []
    async with source() as session:
        r = m.runs.c
        if await _has_markets(session):
            runs = [
                (utc(x.started_at), utc(x.finished_at))
                for x in await session.execute(
                    select(r.started_at, r.finished_at)
                    .where(r.finished_at.is_not(None), r.started_at >= start - timedelta(hours=1))
                    .order_by(r.started_at)
                )
            ]
    return await asyncio.to_thread(_operated, rows, runs)


def _operated(rows: Sequence[Any], runs: Sequence[tuple[datetime, datetime]]) -> list[study.Signal]:
    begins = [a for a, _ in runs]
    out = []
    for row in rows:
        reading = dict(row.reading or {})
        written = done = None
        if reading.get("status") in ("AVAILABLE", "STALE") and reading.get("recorded_at"):
            written = utc(datetime.fromisoformat(str(reading["recorded_at"])))
            place = bisect_right(begins, written) - 1
            if place >= 0 and runs[place][0] == written:
                done = runs[place][1]
        out.append(
            study.Signal(
                row.key, row.strategy, row.mint, utc(row.signal_at), utc(row.available_at),
                utc(row.decided_at), utc(row.recorded_at),
                {str(x["key"]): str(x["status"]) for x in row.gates},
                row.kind in SUPPORTED_KINDS,
                written, done,
            )
        )  # fmt: skip
    return out


async def _has_markets(session: AsyncSession) -> bool:
    from src.solana.signals import marketport

    return await marketport.version(session) is not None


def replayed(found: Mapping[str, replay.Found]) -> list[study.Signal]:
    return [
        study.Signal(
            key, f.candidate.strategy, f.candidate.mint, f.candidate.signal_at,
            f.candidate.available_at, f.detected_at, f.persisted_at, f.checks,
            f.candidate.market.market_kind in SUPPORTED_KINDS,
        )
        for key, f in sorted(found.items())
    ]  # fmt: skip


__all__ = [
    "Observed", "Watch", "began", "byte_prices", "observed", "operated", "replayed", "traces",
]  # fmt: skip
