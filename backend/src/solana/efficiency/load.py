"""Reads the recorded operation for the measurement and the simulation. Never writes."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.efficiency import observation, replay, scenarios, study
from src.solana.hub.flow import LIVE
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

    @property
    def spans(self) -> list[observation.Watched]:
        return [w.watched for w in self.watches]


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
        of_mint: dict[str, list[Watch]] = defaultdict(list)
        for watch in watches:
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
    found = [] if budget is None else await measure.connections(budget, start)
    return Observed(
        None if first is None else utc(first), watches, known,
        [c for c in found if c["start"] < end],
    )  # fmt: skip


def bytes_per_message(seen: Observed, session_bytes: int) -> float | None:
    """From the connections that ended because their bytes were used up."""
    full = [(c["start"], c["end"]) for c in seen.connections if c["outcome"] == "SESSION_BYTES"]
    inside = [sum(w.messages for w in seen.watches if a <= w.watched.start <= b) for a, b in full]
    used = [n for n in inside if n]
    return session_bytes * len(used) / sum(used) if used else None


def traces(
    seen: Observed, signals: Sequence[study.Signal], fast: Mapping[str, replay.Found],
    operated: Mapping[str, study.Signal],
) -> list[tuple[datetime, scenarios.Trace]]:  # fmt: skip
    """Every recorded watch as the simulation draws it, with its start. `signals` are the
    ones the replay found: each belongs to the watch that received its trade."""
    of_mint: dict[str, list[study.Signal]] = defaultdict(list)
    for signal in signals:
        of_mint[signal.mint].append(signal)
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
                own, now = fast.get(signal.key), operated.get(signal.key)
                raised.append(
                    scenarios.Raised(
                        (signal.received_at - w.start).total_seconds(),
                        signal.strategy,
                        signal.open, bool(signal.refused),
                        now is not None and now.persisted_at is not None
                        and now.persisted_at <= now.valid_until,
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
                    g.key, g.strategy, g.mint, g.signal_at, g.available_at, g.document,
                    d.decided_at, d.recorded_at, d.document.label("decision"),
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
    begins = [a for a, _ in runs]
    out = []
    for row in rows:
        reading = dict(row.document["market"].get("market_intelligence") or {})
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
                {str(x["key"]): str(x["status"]) for x in row.decision["gates"]},
                str(row.document["market"]["market_kind"]) in SUPPORTED_KINDS,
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
    "Observed", "Watch", "bytes_per_message", "observed", "operated", "replayed", "traces",
]  # fmt: skip
