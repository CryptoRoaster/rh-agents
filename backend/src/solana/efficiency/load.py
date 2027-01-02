"""Reads the recorded operation for the measurement and the simulation. Never writes."""

from __future__ import annotations

import asyncio
from bisect import bisect_left, bisect_right, insort
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.efficiency import knowledge, observation, replay, scenarios, study, windows
from src.solana.hub.flow import LIVE, discovery
from src.solana.markets import measure
from src.solana.markets import sql as m
from src.solana.signals import rules, storing, timing
from src.solana.signals import sql as s
from src.solana.signals.rules import SUPPORTED_KINDS
from src.solana.signals.timing import Available
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets import watchproof
from src.solana.wallets.exits.evidence import Evidence
from src.solana.wallets.research.history import utc

Sessions = async_sessionmaker[AsyncSession]
SETTLE: Final = timedelta(seconds=3)
CHANCE: Final = 0.005  # of all keys: recorded draws end at 0.0049, the next one is at 0.0055
CHUNK: Final = 500
READ: Final = timedelta(seconds=replay.Model.commit)  # as the replay has it
MIN_FULL: Final = 10  # full connections the two byte prices need
BEFORE: Final = timedelta(hours=6)  # connections from before a window, to know what led in


@dataclass
class Watch:
    watched: observation.Watched
    messages: int
    first_seen_at: datetime | None
    trades: list[tuple[datetime, str, str]] = field(default_factory=list)  # receipt, wallet, kind
    launched_at: datetime | None = None  # by a launch record, else unknown
    earlier: bool = False  # this market had been watched before
    by_chance: bool = False  # the draw no result decides: see `chance`


@dataclass
class Observed:
    since: datetime | None  # the first watch ever recorded: before it nothing is known
    watches: list[Watch]
    first_known: Mapping[str, datetime]
    connections: list[dict[str, Any]]  # from the ledger; empty without it
    # A watch is recorded when it ends. One that is running counts from the last change of
    # its market, which can only be too late; its messages are not known yet.
    running: list[Watch] = field(default_factory=list)
    registered: int | None = None  # markets the discovery knew at the end; None: not asked
    # By kind and key: the limit, what was reserved, and when that last changed.
    counters: Mapping[tuple[str, str], tuple[int | None, int, datetime]] = field(
        default_factory=dict
    )

    @property
    def at_work(self) -> list[dict[str, Any]]:
        """The connections since anything was watched. The ledger reaches further back, and
        what an earlier one cost bought nothing that is recorded here."""
        return [c for c in self.connections if self.since is not None and c["end"] > self.since]

    @property
    def spans(self) -> list[observation.Watched]:
        return [w.watched for w in (*self.watches, *self.running)]

    def until(self, end: datetime) -> Observed:
        """The same as far as it was over by `end`."""
        return replace(
            self, watches=[w for w in self.watches if w.watched.end <= end], running=[],
            connections=[c for c in self.connections if c["end"] <= end],
        )  # fmt: skip


async def observed(
    source: Sessions, budget: Sessions | None, start: datetime, end: datetime, *,
    drawn: bool = False,
) -> Observed:  # fmt: skip
    """Only rows written by `end`. `drawn`: also which watches were the draw by chance. That
    goes through every registered market, so it is asked for where it is used."""
    w, tr, dm, wa = t.market_watches.c, t.trades.c, t.discovery_markets.c, t.wallet_activity.c
    async with source() as session:
        first = await session.scalar(
            select(func.min(w.subscribed_at)).where(w.source_key.like(LIVE))
        )
        rows = (
            await session.execute(
                select(
                    w.mint, w.subscribed_at, w.ended_at, w.end_reason, w.messages, w.trades,
                    dm.first_seen_at, dm.source, t.launches.c.launched_at,
                )
                .join(t.discovery_markets, dm.mint == w.mint, isouter=True)
                # As in the replay: a record that was not there yet, or was changed later,
                # tells no launch.
                .join(
                    t.launches,
                    and_(
                        t.launches.c.mint == w.mint, t.launches.c.first_known_at <= end,
                        t.launches.c.updated_at <= end,
                    ),
                    isouter=True,
                )
                .where(
                    w.recorded_at >= start, w.recorded_at <= end, w.subscribed_at < end,
                    w.source_key.like(LIVE),
                    w.is_fixture.is_(False),
                )
                .order_by(w.subscribed_at, w.mint)
            )
        ).all()  # fmt: skip
        before = set(
            (
                await session.execute(
                    select(w.mint)
                    .where(w.recorded_at < start, w.source_key.like(LIVE), w.is_fixture.is_(False))
                    .distinct()
                )
            ).scalars()
        )
        known_markets = [] if not drawn else [
            (r.mint, utc(r.first_seen_at))
            for r in await session.execute(
                select(dm.mint, dm.first_seen_at)
                .where(dm.first_seen_at < end, dm.is_fixture.is_(False))
                .order_by(dm.first_seen_at)
            )
        ]  # fmt: skip
        watches = [
            Watch(
                observation.Watched(
                    r.mint, utc(r.subscribed_at), utc(r.ended_at), r.end_reason, int(r.trades)
                ),
                int(r.messages),
                None if r.first_seen_at is None else utc(r.first_seen_at),
                launched_at=_launched(r),
            )
            for r in rows
        ]
        for watch in watches:
            watch.earlier = watch.watched.mint in before
            before.add(watch.watched.mint)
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
                tr.imported_at >= start, tr.imported_at <= end,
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
    if drawn:
        starts = [(w.watched.mint, w.watched.start) for w in watches]
        for watch, own in zip(
            watches, await asyncio.to_thread(chance, starts, known_markets), strict=True
        ):
            watch.by_chance = own
    for watch in running:
        watch.watched = replace(watch.watched, trades=len(watch.trades))
    found = [] if budget is None else await measure.connections(budget, start - BEFORE)
    if budget is not None and running:
        spans = [(w.watched.start, w.watched.end) for w in (*watches, *running)]
        found += await _open_connections(budget, end, spans)
    return Observed(
        None if first is None else utc(first), watches, known,
        [_by(c, end) for c in found if c["start"] < end], running,
        len(known_markets) if drawn else None,
        {} if budget is None else await _counters(budget),
    )  # fmt: skip


def _by(connection: dict[str, Any], end: datetime) -> dict[str, Any]:
    """As it stood at `end`: how one that went on then came to its end is no part of it."""
    if connection["end"] <= end:
        return connection
    return {**connection, "end": end, "outcome": "RUNNING"}


def chance(
    watches: Sequence[tuple[str, datetime]], registered: Sequence[tuple[str, datetime]]
) -> list[bool]:
    """Which watches were the draw by chance. Why a market was picked is not recorded, but
    that draw always takes the smallest `market_key` of all markets, and the key is a hash:
    a market picked for another reason lies in the lowest `CHANCE` only by accident, in one
    of two hundred. `watches` in order of start, `registered` in order of first sight."""
    keys: list[str] = []
    out, place = [], 0
    for mint, at in watches:
        while place < len(registered) and registered[place][1] <= at:
            insort(keys, dc.market_key(registered[place][0]))
            place += 1
        out.append(bool(keys) and bisect_left(keys, dc.market_key(mint)) < CHANCE * len(keys))
    return out


def _launched(row: Any) -> datetime | None:
    """As `sources._subject` has it: the launch feed saw it start, or a launch record."""
    if row.first_seen_at is not None and str(row.source).endswith("NEW_TOKEN"):
        return utc(row.first_seen_at)
    return None if row.launched_at is None else utc(row.launched_at)


async def _counters(budget: Sessions) -> dict[tuple[str, str], tuple[int | None, int, datetime]]:
    """Every spend row as it stands now: (limit, reserved, last change). They only grow: what
    is left now was left at every moment before. What is spent now was so since that change."""
    from src.solana.providerbudget.sql import counters

    c = counters.c
    async with budget() as session:
        rows = await session.execute(
            select(c.kind, c.key, c.reserved_limit, c.reserved_used, c.updated_at)
        )
        return {
            (r.kind, r.key): (r.reserved_limit, int(r.reserved_used), utc(r.updated_at))
            for r in rows
        }


async def _open_connections(
    budget: Sessions, end: datetime, spans: Sequence[tuple[datetime, datetime]] = ()
) -> list[dict[str, Any]]:
    """The connection that is not settled yet; asked only while a market is watched. More
    credits are reserved for one that is open and watches, a new one begins while nothing is
    watched: so `spans`, when a market was, tell an extension from a connection."""
    from src.solana.providerbudget.sql import reservations

    rv = reservations.c
    async with budget() as session:
        rows = await session.execute(
            select(rv.created_at, rv.reserved)
            .where(
                rv.consumer == "DISCOVERY", rv.method == "websocket", rv.settled_at.is_(None),
                rv.created_at >= end - measure.LONGEST, rv.created_at < end,
            )
            .order_by(rv.created_at)
        )  # fmt: skip
        found: dict[str, Any] | None = None
        newest = None
        for r in rows:
            at, newest = utc(r.created_at), utc(r.created_at)
            if not any(a < at < b for a, b in spans):
                # An older one that is still open was left behind by a process that died.
                found = {"start": at, "end": end, "outcome": "RUNNING", "reserved": int(r.reserved)}
            elif found is not None:
                found["reserved"] += int(r.reserved)
                found["extensions"] = found.get("extensions", 0) + 1
        recent = newest is not None and newest >= end - timedelta(hours=2)
        return [found] if found is not None and recent else []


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
        if not measure.full_bytes(c):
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


def windowed(
    seen: Observed, rec: replay.Recording, proof: Callable[[str], Evidence | None],
    pauses: Sequence[tuple[datetime, datetime]], breaks: Sequence[tuple[datetime, datetime]],
    dark: Sequence[tuple[datetime, datetime]] = (),
) -> dict[str, windows.Market]:  # fmt: skip
    """Every market with its chain of trades and its recorded watches."""
    out: dict[str, windows.Market] = {}
    for mint in rec.mints:
        found = proof(mint)
        if found is None:
            continue
        tape, links = found.tape, []
        before = {b: a for a, b in tape._next.items()}
        for index, trade in enumerate(tape.trades):
            key = trade.signature, trade.event_index
            links.append(
                windows.Link(
                    trade.at, rec.imported.get(key, trade.at), before.get(index) == index - 1 >= 0,
                    first=index == 0 and tape._starts_initial,
                )
            )  # fmt: skip
        out[mint] = windows.Market(mint, links, [], pauses, breaks, seen.since, dark)
    for watch in seen.watches:
        w = watch.watched
        market = out.setdefault(
            w.mint, windows.Market(w.mint, [], [], pauses, breaks, seen.since, dark)
        )
        written = rec.written.get(("watch", w.mint, w.start), w.end)
        name = watchproof.watch_key(w.mint, "", w.start)
        market.proofs = [
            *market.proofs, watchproof.Proof(name, w.mint, w.start, w.end, written, final=True),
        ]  # fmt: skip
    return out


def with_running(
    seen: Observed, markets: Mapping[str, windows.Market]
) -> dict[str, windows.Market]:
    """The same markets as if every watch had recorded its running proofs: one at each
    received trade, up to `ARRIVAL` before it and there after a flush. An assumption with an
    error to both sides: other frames prove as well, and on a connection with a frame in
    every second a trade proves nothing. When those came was not recorded. SIMULATED."""
    late = timedelta(seconds=dc.FLUSH_SECONDS)
    more: dict[str, list[watchproof.Proof]] = defaultdict(list)
    for watch in seen.watches:
        w = watch.watched
        key = watchproof.watch_key(w.mint, "", w.start)
        for at, _, _ in watch.trades:
            until = at - watchproof.ARRIVAL
            if w.start < until and at <= w.end:
                more[w.mint].append(watchproof.Proof(key, w.mint, w.start, until, at + late))
    return {
        mint: replace(market, proofs=[*market.proofs, *more.get(mint, [])])
        for mint, market in markets.items()
    }


def traces(
    seen: Observed, signals: Sequence[study.Signal], fast: Mapping[str, replay.Found],
    operated: Mapping[str, study.Signal], begun: datetime | None = None,
    markets: Mapping[str, windows.Market] | None = None,
) -> list[tuple[datetime, scenarios.Trace]]:  # fmt: skip
    """Every recorded watch as the simulation draws it, with its start. `signals` are the
    ones the replay found: each belongs to the watch that received its trade. One received
    before `begun`, the start of the running signal service, had no chance to be in time:
    it weighs as much as the share of its strategy that was in time afterwards."""
    of_mint: dict[str, list[study.Signal]] = defaultdict(list)
    for signal in signals:
        of_mint[signal.mint].append(signal)
    tally: dict[str, list[bool]] = defaultdict(list)
    entries: dict[str, list[bool]] = defaultdict(list)
    whole: dict[str, list[bool]] = defaultdict(list)
    wait = timedelta(seconds=study.PRIMARY)

    def in_time(key: str, more: timedelta = timedelta(0)) -> bool:
        """Surely stored that long before its end: by the end of its run, not its stamp."""
        now = operated.get(key)
        return now is not None and timing.stored_in_time(study.case_of(now), more) is True

    def sound(key: str) -> bool:
        now = operated.get(key)
        return now is not None and timing.shown_causal(study.case_of(now)) is True

    def chain(
        signal: study.Signal, by: datetime | None = None, commit: timedelta = watchproof.COMMIT,
        since: datetime | None = None,
    ) -> float:  # fmt: skip
        """The longest stretch before it that its trades prove; with `by` only from rows
        that could be read strictly before that moment, with `since` only from later trades."""
        own, longest = (markets or {}).get(signal.mint), 0
        if own is not None and since is not None:
            own = own.since(since)
        for n in windows.LENGTHS if own is not None else ():
            assert own is not None
            at = own.chain(signal.signal_at - timedelta(seconds=n), signal.signal_at, by, commit)
            if at is not None and (by is None or at + commit < by):
                longest = max(longest, n)
        return float(longest)

    def rated(signal: study.Signal) -> bool:
        return begun is not None and signal.received_at >= begun

    for signal in signals:
        if rated(signal):
            tally[signal.strategy].append(in_time(signal.key))
            entries[signal.strategy].append(in_time(signal.key, wait))
            whole[signal.strategy].append(in_time(signal.key) and sound(signal.key))
    shares = {k: sum(v) / len(v) for k, v in tally.items()}
    entered = {k: sum(v) / len(v) for k, v in entries.items()}
    sounds = {k: sum(v) / len(v) for k, v in whole.items()}
    idle = [(c["start"], c["end"]) for c in seen.connections if c["outcome"] == "IDLE"]
    # A trade may arrive just after one watch and at the beginning of the next. It is one
    # signal, and the later watch received it.
    holder: dict[str, datetime] = {}
    for watch in seen.watches:
        w = watch.watched
        for signal in of_mint.get(w.mint, []):
            if w.start <= signal.received_at <= w.end + SETTLE:
                holder[signal.key] = max(w.start, holder.get(signal.key, w.start))
    out = []
    for watch in seen.watches:
        w = watch.watched
        long, silent, assumed = max(1.0, (w.end - w.start).total_seconds()), 0.0, 0.0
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
            assumed = float(dc.QUIET_SECONDS - dc.IDLE_SECONDS)  # the connection was over by then
            long += dc.IDLE_SECONDS + assumed
            cut_off = False
        kind = "comparison" if watch.by_chance else "rewatch" if watch.earlier else "fresh"
        raised = []
        for signal in of_mint.get(w.mint, []):
            if holder.get(signal.key) == w.start:
                own, now = fast.get(signal.key), operated.get(signal.key)
                decided = None if now is None else now.persisted_at  # it had read before
                raised.append(
                    scenarios.Raised(
                        (signal.received_at - w.start).total_seconds(),
                        signal.strategy,
                        None if now is None else knowledge.of(now.checks, now.notes),
                        None if own is None else knowledge.of(own.checks, own.notes),
                        float(in_time(signal.key)) if rated(signal)
                        else shares.get(signal.strategy, 0.0),
                        own is not None and own.persisted_at <= own.valid_until,
                        chain(signal),
                        float(in_time(signal.key, wait)) if rated(signal)
                        else entered.get(signal.strategy, 0.0),
                        own is not None and own.persisted_at + wait <= own.valid_until,
                        chain(signal, decided) if decided is not None else 0.0,
                        chain(signal, own.detected_at, READ) if own is not None else 0.0,
                        float(in_time(signal.key) and sound(signal.key)) if rated(signal)
                        else sounds.get(signal.strategy, 0.0),
                        own_chain=chain(signal, since=w.start),
                        own_now=chain(signal, decided, since=w.start)
                        if decided is not None else 0.0,
                        own_fast=chain(signal, own.detected_at, READ, w.start)
                        if own is not None else 0.0,
                        unbroken=markets[w.mint].unbroken(w.start, signal.signal_at)
                        if markets is not None and w.mint in markets else None,
                        rated=rated(signal),
                        lag=(signal.received_at - signal.signal_at).total_seconds(),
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
                    silent=silent, assumed=assumed,
                    mint=w.mint,
                ),
            )
        )  # fmt: skip
    return out


async def operated(
    store: Sessions, source: Sessions, start: datetime, end: datetime
) -> list[study.Signal]:
    """The signals the running operation stored, with every decision in its order. The
    signal carries the original one; none is moved, merged or taken for another. Only rows
    written by `end`."""
    g, d = s.signals.c, s.decisions.c
    chosen = (
        g.recorded_at >= start, g.recorded_at <= end, g.signal_at < end,
        g.is_fixture.is_(False),
        g.rules_version == rules.VERSION,
    )  # fmt: skip
    async with store() as session:
        rows = (
            await session.execute(
                select(
                    # Only the parts that are used: a month of whole documents is large.
                    g.key, g.strategy, g.mint, g.signal_at, g.available_at, g.episode,
                    g.document["trigger"].as_string().label("trigger"),
                    g.document["wallets"].label("wallets"),
                    g.document[("market", "market_intelligence")].label("reading"),
                    g.document[("market", "market_kind")].as_string().label("kind"),
                    g.document[("market", "market_class")].as_string().label("market_class"),
                    g.recorded_at.label("written_at"),
                )
                .where(*chosen)
                .order_by(g.signal_at, g.key)
            )
        ).all()  # fmt: skip
        judged: dict[str, list[Any]] = defaultdict(list)
        for row in await session.execute(
            select(
                d.key, d.seq, d.state, d.decided_at, d.recorded_at,
                d.document["gates"].label("gates"),
            )
            .join(s.signals, g.key == d.key)
            .where(*chosen, d.recorded_at <= end)
            .order_by(d.key, d.seq)
        ):  # fmt: skip
            judged[row.key].append(row)
        stamps = {utc(x.recorded_at) for own in judged.values() for x in own}
        stored = await storing.ends(session, stamps, end)
    rows = [row for row in rows if judged[row.key]]
    runs: list[tuple[datetime, datetime]] = []
    async with source() as session:
        r = m.runs.c
        if await _has_markets(session):
            runs = [
                (utc(x.started_at), utc(x.finished_at))
                for x in await session.execute(
                    select(r.started_at, r.finished_at)
                    .where(r.finished_at <= end, r.started_at >= start - timedelta(hours=1))
                    .order_by(r.started_at)
                )
            ]
        written = await _written(session, rows)
    return await asyncio.to_thread(_operated, rows, judged, runs, stored, written)


@dataclass(frozen=True)
class _Written:
    """The stamps of the rows a decision used, from the store they lie in."""

    trades: Mapping[tuple[str, str], datetime]  # (market, signature)
    safety: Mapping[tuple[str, datetime], datetime]  # (market, receipt of the reading)


async def _written(session: AsyncSession, rows: Sequence[Any]) -> _Written:
    tr, ms = t.trades.c, t.market_security.c
    signatures = sorted({str(r.trigger) for r in rows})
    mints = sorted({str(r.mint) for r in rows})
    trades: dict[tuple[str, str], datetime] = {}
    safety: dict[tuple[str, datetime], datetime] = {}
    for n in range(0, len(signatures), CHUNK):
        for x in await session.execute(
            select(tr.mint, tr.signature, func.min(tr.imported_at).label("at"))
            .where(tr.signature.in_(signatures[n : n + CHUNK]))
            .group_by(tr.mint, tr.signature)
        ):
            trades[x.mint, x.signature] = utc(x.at)
    for n in range(0, len(mints), CHUNK):
        for x in await session.execute(
            select(ms.mint, ms.known_at, ms.recorded_at).where(ms.mint.in_(mints[n : n + CHUNK]))
        ):
            safety[x.mint, utc(x.known_at)] = utc(x.recorded_at)
    return _Written(trades, safety)


def _moment(value: Any) -> datetime | None:
    if value is None:
        return None
    return utc(value if isinstance(value, datetime) else datetime.fromisoformat(str(value)))


def _operated(
    rows: Sequence[Any], judged: Mapping[str, Sequence[Any]],
    runs: Sequence[tuple[datetime, datetime]], stored: Mapping[datetime, Available],
    written: _Written,
) -> list[study.Signal]:  # fmt: skip
    begins = [a for a, _ in runs]
    out = []
    for row in rows:
        reading = dict(row.reading or {})
        evaluated = done = None
        if reading.get("status") in ("AVAILABLE", "STALE") and reading.get("recorded_at"):
            evaluated = _moment(reading["recorded_at"])
            assert evaluated is not None
            place = bisect_right(begins, evaluated) - 1
            if place >= 0 and runs[place][0] == evaluated:
                done = runs[place][1]
        own = tuple(
            study.Decision(
                int(x.seq), str(x.state), utc(x.decided_at), utc(x.recorded_at),
                {str(c["key"]): str(c["status"]) for c in x.gates},
                stored[utc(x.recorded_at)],
            )
            for x in judged[row.key]
        )  # fmt: skip
        first = own[0]
        gates: dict[str, dict[str, Any]] = {str(c["key"]): c for c in judged[row.key][0].gates}
        read_at = _moment(gates.get("security", {}).get("at"))
        wallets = [dict(w) for w in row.wallets or []]
        out.append(
            study.Signal(
                row.key, row.strategy, row.mint, utc(row.signal_at), utc(row.available_at),
                first.decided_at, first.persisted_at, first.checks,
                row.kind in SUPPORTED_KINDS,
                evaluated, done,
                imported_at=written.trades.get((row.mint, str(row.trigger))),
                detected_at=utc(row.written_at), market_class=row.market_class,
                stored_by=first.stored_by,
                # Of a reading whose row is gone only its receipt is left: the earliest.
                safety_at=None if read_at is None
                else written.safety.get((row.mint, read_at), read_at),
                decisions=own, wallets=tuple(sorted(str(w["address"]) for w in wallets)),
                groups=len({w["group"] for w in wallets}), episode=str(row.episode),
                trigger=str(row.trigger), notes=notes(gates.values()), kind=row.kind,
            )
        )  # fmt: skip
    return out


def notes(gates: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    return {str(g["key"]): str(g["reason"]) for g in gates if g.get("reason")}


async def _has_markets(session: AsyncSession) -> bool:
    from src.solana.signals import marketport

    return await marketport.version(session) is not None


def replayed(
    found: Mapping[str, replay.Found], model: replay.Model | None = None
) -> list[study.Signal]:
    """The signals of the replay. Everything they were judged from could be read when the
    detector looked, one computation before it was done: simulated moments, marked so."""
    took = timedelta(seconds=(model or replay.Model()).compute)
    return [
        study.Signal(
            key, f.candidate.strategy, f.candidate.mint, f.candidate.signal_at,
            f.candidate.available_at, f.detected_at, f.persisted_at, f.checks,
            f.candidate.market.market_kind in SUPPORTED_KINDS,
            imported_at=f.imported_at, detected_at=f.detected_at,
            market_class=f.candidate.market.market_class,
            seen_at=f.detected_at - took,
            wallets=tuple(sorted(w.address for w in f.candidate.wallets)),
            groups=len(f.candidate.groups), episode=f.candidate.episode,
            trigger=f.candidate.trigger, notes=f.notes, kind=f.candidate.market.market_kind,
        )
        for key, f in sorted(found.items())
    ]  # fmt: skip


__all__ = [
    "Observed", "Watch", "began", "byte_prices", "observed", "operated", "replayed", "traces",
    "windowed", "with_running",
]  # fmt: skip
