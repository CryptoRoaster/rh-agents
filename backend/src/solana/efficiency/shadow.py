"""A shadow run of the fast detection: isolated, bounded, and started by nobody.

It reads the wallet memory in read-only transactions and writes to a store of its own. No
module of the operation imports this one, no command and no service starts it, and without
its own database variable it refuses. It opens no provider connection and no budget.

What it must be able to show afterwards:

    nothing lost    every row of the source is either gone through, given up by name, or
                    missing from the run's own list, which `evaluate` finds by comparing
    nothing twice   a signal and each of its decisions are stored once, over any restart
    when            the read that returned the rows, the decision, the confirmed commit
    who             one writer at a time, by a lease that every write renews
    why it ended    its time, a stop, or a named guard: only this process ends then
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import resource
import sys
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable, Collection, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Final
from uuid import uuid4

from sqlalchemy import ColumnElement, and_, func, insert, inspect, or_, select, text, update
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from sqlalchemy.schema import CreateSchema

from src.solana.efficiency import detect, room
from src.solana.efficiency import shadowsql as q
from src.solana.efficiency.baseline import quantiles
from src.solana.signals import rules, timing
from src.solana.signals import sql as operation
from src.solana.signals.contracts import SignalDecision, State
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

Sessions = async_sessionmaker[AsyncSession]
URL_ENV: Final = "SOLANA_SHADOW_DATABASE_URL"
LABEL: Final = "SHADOW"
WINDOWS: Final = (1, 6, 24, 48, 72, 168)  # hours a run can be judged over
LEASE: Final = timedelta(seconds=60)
BEAT_SECONDS: Final = 5.0
SAMPLES: Final = 20_000
GIVE_UP: Final = timedelta(minutes=4)  # before the guard for the oldest row ends the run
READ_LIMIT_SECONDS: Final = 30  # one statement at the source
EVALUATE_SECONDS: Final = 120  # one statement of an evaluation, which goes through days
END_SECONDS: Final = 10.0  # what is asked to end has so long, then it is cancelled
OVERDUE: Final = timedelta(seconds=60)
START_LIMIT_SECONDS: Final = 60.0  # what was open is read then
BEAT_LIMIT_SECONDS: Final = 15.0  # one beat; well below the lease
AWAY: Final = "ENDED_WHILE_NOBODY_LOOKED"
UNDECIDED: Final = "NEVER_DECIDED"  # the run held it all along and could not say anything
CLIENT_LIMIT_SECONDS: Final = READ_LIMIT_SECONDS + 5.0  # one read, should the source say nothing
# What is further back can hold no signal that is still valid: it is skipped, and said so.
CLOCK_BEHIND: Final = "clock_behind_lease_at"  # the first start that was refused for it
LOOK_BACK: Final = timedelta(seconds=max(rules.VALID_SECONDS.values())) + detect.OVERLAP
GAP: Final = timedelta(seconds=30)  # without a look at the source for longer: not watched
GAPS_KEPT: Final = 500  # by their times; more than these are only counted
COVERED: Final = 0.99  # the least share of a window that was watched, for a result
RECENT: Final = timedelta(minutes=10)  # what a guard on work and on failing reads looks at
FAILING: Final = (20, 0.25)  # reads that failed within it, and their share of all
SLOW: Final = (20, 60.0)  # reads for a 95th part; or seconds spent in those over the limit
MARKETS: Final = 3  # fewer that cannot be read are their own fault, not that of the source
LEAP_SECONDS: Final = 1.0  # from one look at the clock to the next: it was set
SET_BACK_SECONDS: Final = 30.0  # more than that, and no moment of the run could be trusted
DECIDED: Final = (str(State.REJECTED), str(State.PAPER_SIGNAL))
SIZED: Final = timedelta(minutes=5)  # asking for it goes through every file of the store
SETTLED: Final = timedelta(minutes=30)  # until the operation has stored what it found


class ShadowRefused(RuntimeError):
    """Not clearly an isolated shadow store, or not this run's to write."""


class LeaseLost(ShadowRefused):
    pass


# ------------------------------------------------------------------------------ the store


def database_url(environ: Mapping[str, str]) -> str:
    """Its own variable and its own name: no other store can be meant by accident."""
    value = environ.get(URL_ENV, "").strip()
    if not value:
        raise ShadowRefused(f"{URL_ENV} is not set")
    try:
        url = make_url(value)
    except ArgumentError as error:
        raise ShadowRefused(f"{URL_ENV} is not a database URL") from error
    name = url.database or ""
    if url.drivername != "postgresql+asyncpg" or "solana" not in name or "shadow" not in name:
        raise ShadowRefused(f"{URL_ENV} must be postgresql+asyncpg with 'shadow' in its name")
    if value in {v.strip() for k, v in environ.items() if k != URL_ENV}:
        raise ShadowRefused(f"{URL_ENV} names the database of another store")
    return value


# One table of each store that is not this one.
OTHERS: Final = (
    "solana_wallet_intel.wi_trades", "solana_signal_intel.si_signals",
    "solana_market_intel.mi_runs", "solana_provider_budget.pb_counters",
    "solana_discovery.solana_launches", "public.alembic_version",
)  # fmt: skip


async def assert_isolated(connection: AsyncConnection) -> None:
    if connection.dialect.name != "postgresql":
        return  # the light suite's SQLite is private by construction
    name = (await connection.execute(text("SELECT current_database()"))).scalar_one()
    if "solana" not in name or "shadow" not in name:
        raise ShadowRefused(f"Database {name!r} is not a shadow database")
    for table in OTHERS:
        found = await connection.execute(text("SELECT to_regclass(:t)"), {"t": table})
        if found.scalar_one() is not None:
            raise ShadowRefused(f"Database {name!r} holds {table}")


async def create(
    connection: AsyncConnection, *, now: datetime,
    check: Callable[[AsyncConnection], Any] = assert_isolated,
) -> None:  # fmt: skip
    """The empty store. Only in a database that holds none of the others."""
    await check(connection)

    def make(sync: Connection) -> bool:
        target = (sync.get_execution_options().get("schema_translate_map") or {}).get(
            q.SCHEMA, q.SCHEMA
        )
        if inspect(sync).has_table(q.schema_versions.name, schema=target):
            return False
        if sync.dialect.name == "postgresql" and target is not None:
            sync.execute(CreateSchema(target, if_not_exists=True))
        q.metadata.create_all(sync, tables=list(q.TABLES))
        return True

    if await connection.run_sync(make):
        await connection.execute(
            insert(q.schema_versions).values(version=q.VERSION, applied_at=now)
        )
        await connection.execute(insert(q.lease).values(singleton=1, run_id=None, until=now))
    await assert_version(connection)


async def assert_version(connection: AsyncConnection) -> None:
    """A store of another version is neither read nor written as if it were this one."""
    found = list((await connection.execute(select(q.schema_versions.c.version))).scalars())
    if found != [q.VERSION]:
        raise ShadowRefused(f"SCHEMA_VERSION:{found}")


async def _hold(session: AsyncSession, run_id: str, now: datetime) -> None:
    """Renewed in the transaction of the write it protects."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text(f"SET LOCAL statement_timeout = '{READ_LIMIT_SECONDS}s'"))
    found = await session.execute(
        update(q.lease)
        .where(q.lease.c.singleton == 1, q.lease.c.run_id == run_id)
        .values(until=now + LEASE)
    )
    if found.rowcount != 1:  # type: ignore[attr-defined]
        raise LeaseLost("LEASE_LOST")


# --------------------------------------------------------------------------- what is seen


class Moments:
    """The two times of a run. `now` is the clock on the wall, but it never goes back: if
    that is set back, the run's moments go on and are late by as much, never early. `lasting`
    only counts what the run lived through: neither a clock that is set nor a machine that
    sleeps makes anything wait longer."""

    def __init__(self, wall: Callable[[], datetime], tick: Callable[[], float]) -> None:
        self.wall, self.tick = wall, tick
        self.first = self.last = self._wall = wall()
        self.began = self._tick = tick()
        self.back = 0.0  # seconds the clock on the wall is behind this one
        self.most = 0.0  # the most it ever was

    def now(self) -> datetime:
        wall, tick = self.wall(), self.tick()
        leap = (wall - self._wall).total_seconds() - (tick - self._tick)
        self._wall, self._tick = wall, tick
        if leap < -LEAP_SECONDS or (self.back and leap > LEAP_SECONDS):
            self.back = max(0.0, self.back - leap)
            self.most = max(self.most, self.back)
        self.last = max(self.last, wall + timedelta(seconds=self.back))
        return self.last

    def lasting(self) -> datetime:
        return self.first + timedelta(seconds=self.tick() - self.began)


@dataclass
class Meter:
    """Times of one step in milliseconds. Bounded; what was dropped is counted."""

    values: list[float] = field(default_factory=list)
    count: int = 0
    failed: int = 0

    def add(self, seconds: float, *, failed: bool = False) -> None:
        self.count += 1
        self.failed += failed
        self.values.append(1_000 * seconds)
        if len(self.values) > SAMPLES:
            del self.values[: SAMPLES // 2]

    def told(self) -> dict[str, Any]:
        return {**quantiles(self.values), "count": self.count, "failed": self.failed}


Event = tuple[str, str]  # market, the row's own key


@dataclass
class Tracker:
    """Which rows of the source were gone through. What is pending holds the safe mark."""

    # Its stamp, when it was first seen, and the same by what the run lived through.
    pending: dict[Event, tuple[datetime, datetime, datetime]] = field(default_factory=dict)
    handled: dict[Event, tuple[datetime, datetime, datetime, str]] = field(default_factory=dict)
    known: dict[Event, datetime] = field(default_factory=dict)  # stamps still in the overlap
    counts: Counter[str] = field(default_factory=Counter)

    def told(
        self, rows: Sequence[tuple[str, datetime, tuple[str, str]]], now: datetime,
        lasting: datetime | None = None,
    ) -> None:  # fmt: skip
        for mint, stamp, key in rows:
            event = (mint, "|".join(key))
            if event not in self.known:
                self.known[event] = stamp
                self.pending[event] = (stamp, now, lasting or now)
                self.counts["events"] += 1

    def done(self, mint: str, now: datetime) -> None:
        for event in [e for e in self.pending if e[0] == mint]:
            stamp, seen, _ = self.pending.pop(event)
            self.handled[event] = (stamp, seen, now, "HANDLED")
            self.counts["handled"] += 1

    def give_up(self, mint: str, tried: datetime, now: datetime) -> None:
        """The detector could never read this market and lets go of what it had by its last
        try. Only its word counts: a row that merely waits stays pending, and the guard for
        the oldest one sees it."""
        mine = [e for e, (*_, since) in self.pending.items() if e[0] == mint and since <= tried]
        for event in mine:
            stamp, seen, _ = self.pending.pop(event)
            self.handled[event] = (stamp, seen, now, "GIVEN_UP")
            self.counts["given_up"] += 1

    def safe(self, mark: datetime) -> datetime:
        """Up to here a restart need not look again."""
        return min([mark, *(stamp for stamp, *_ in self.pending.values())])

    def forget(self, before: datetime) -> None:
        self.known = {e: s for e, s in self.known.items() if s >= before or e in self.pending}


def read_only(source: Sessions, seconds: float = READ_LIMIT_SECONDS) -> Sessions:
    """Its transactions can write nothing and no statement lasts for ever, whatever the
    engine that was handed in allows. One that cannot be held to it is not read at all."""

    @asynccontextmanager
    async def opened() -> AsyncIterator[AsyncSession]:
        async with source() as session:
            if session.get_bind().dialect.name == "postgresql":
                await session.execute(text("SET TRANSACTION READ ONLY"))
                # Without a transaction, as in autocommit, that sets nothing and says nothing.
                if await session.scalar(text("SHOW transaction_read_only")) != "on":
                    raise ShadowRefused("NOT_READ_ONLY")
                await session.execute(
                    text(f"SET LOCAL statement_timeout = '{int(1_000 * seconds)}ms'")
                )
            yield session

    return opened  # type: ignore[return-value]


class Feed(detect.DatabaseFeed):
    """The same reads, timed, with every row they returned noted."""

    def __init__(
        self, source: Sessions, tracker: Tracker, clock: Callable[[], datetime],
        lasting: Callable[[], datetime] | None = None,
    ) -> None:  # fmt: skip
        super().__init__(read_only(source))
        self.tracker, self.clock, self.lasting = tracker, clock, lasting or clock
        self.polls, self.loads = Meter(), Meter()
        self.limit = CLIENT_LIMIT_SECONDS
        # When each read ended, whether it failed, its seconds, its kind and its market.
        self.recent: deque[tuple[float, bool, float, str, str | None]] = deque()

    async def _timed[T](
        self, meter: Meter, work: Coroutine[Any, Any, T], mint: str | None = None
    ) -> T:
        """One that fails costs the source as much as one that answers: it is measured, too.
        One that never returns ends here, whatever the source says."""
        began, failed = time.monotonic(), True
        try:
            found = await within(work, self.limit)
            failed = False
            return found
        finally:
            ended = time.monotonic()
            meter.add(ended - began, failed=failed)
            kind = "poll" if meter is self.polls else "load"
            self.recent.append((ended, failed, ended - began, kind, mint))

    def failing(self) -> tuple[int, float, float]:
        """Of the reads of the last minutes: how many failed, their share, and the seconds
        from the first of them to the last. A market that cannot be read is given up by name:
        while they are few, their reads say nothing about the source."""
        while self.recent and time.monotonic() - self.recent[0][0] > RECENT.total_seconds():
            self.recent.popleft()
        few = len(self._broken()) < MARKETS
        own = [
            (ended, failed) for ended, failed, _, kind, _ in self.recent
            if not (few and failed and kind == "load")
        ]  # fmt: skip
        bad = [ended for ended, failed in own if failed]
        if not bad:
            return 0, 0.0, 0.0
        return len(bad), len(bad) / len(own), bad[-1] - bad[0]

    def _broken(self) -> set[str | None]:
        return {mint for _, failed, _, kind, mint in self.recent if failed and kind == "load"}

    def slow(self, limit_ms: float) -> bool:
        """The source is slow now, not once and not over the whole run: of the reads of the
        last minutes the 95th part, or much time spent in single ones over the limit. Markets
        that cannot be read are no slow source while they are few: each is given up by name."""
        self.failing()  # lets go of what is older
        broken = self._broken()
        for kind in ("poll", "load"):
            own = [
                1_000 * seconds for _, failed, seconds, k, _ in self.recent
                if k == kind and not (failed and k == "load" and len(broken) < MARKETS)
            ]  # fmt: skip
            over = [x for x in own if x > limit_ms]
            if sum(over) > 1_000 * SLOW[1]:
                return True
            if len(own) >= SLOW[0] and (quantiles(own)["p95"] or 0.0) > limit_ms:
                return True
        return False

    async def rows(self, since: datetime) -> list[tuple[str, datetime, tuple[str, str]]]:
        found = await self._timed(self.polls, super().rows(since))
        self.tracker.told(found, self.clock(), self.lasting())
        self.tracker.forget(since)
        return found

    async def load(self, mint: str) -> Any:
        return await self._timed(self.loads, super().load(mint), mint)


class Sink:
    """Stores a detection once, and each of its decisions once. Nothing is overwritten but
    the state, and the open moment of each storing once it is confirmed."""

    def __init__(self, store: Sessions, run_id: str, clock: Callable[[], datetime]) -> None:
        self.store, self.run_id, self.clock = store, run_id, clock
        self.stores = Meter()

    async def put(self, detection: detect.Detection) -> bool:
        began, now, c = time.monotonic(), self.clock(), detection.candidate
        async with self.store.begin() as session:
            await _hold(session, self.run_id, now)
            there = await session.scalar(select(q.signals.c.key).where(q.signals.c.key == c.key))
            if there is None:
                await session.execute(
                    insert(q.signals).values(
                        key=c.key, run_id=self.run_id, strategy=c.strategy, mint=c.mint,
                        episode=c.episode, signal_at=c.signal_at,
                        received_at=detection.received_at, seen_at=detection.seen_at,
                        started_at=detection.started_at, detected_at=detection.detected_at,
                        valid_until=detection.valid_until, stored_at=now,
                        state=str(detection.state), candidate=_plain(c),
                    )
                )  # fmt: skip
            await self._append(session, detection, now)
        self.stores.add(time.monotonic() - began)
        await self._confirmed([c.key])
        return there is None

    async def _confirmed(self, keys: Sequence[str]) -> None:
        """Read after the commit: the latest that everything of these signals was stored. Its
        own transaction, so a process that ends in between leaves the moment open instead of
        making one up; the next one to look then says when it saw it, which is later."""
        now = self.clock()
        async with self.store.begin() as session:
            await _hold(session, self.run_id, now)
            for table in (q.signals, q.decisions):
                await session.execute(
                    update(table)
                    .where(table.c.key.in_(keys), table.c.confirmed_at.is_(None))
                    .values(confirmed_at=now)
                )

    async def update(self, detection: detect.Detection) -> bool:
        began, now = time.monotonic(), self.clock()
        async with self.store.begin() as session:
            await _hold(session, self.run_id, now)
            taken = await self._append(session, detection, now)
        self.stores.add(time.monotonic() - began)
        await self._confirmed([detection.key])
        return taken

    async def away(self) -> bool:
        """Asked by writing: one that can only be read takes nothing either."""
        try:
            async with self.store.begin() as session:
                await _hold(session, self.run_id, self.clock())
        except LeaseLost:
            return False  # it answers; that it is no longer this run's ends the run
        except Exception:  # noqa: BLE001 - whatever it is, nothing can be stored
            return True
        return False

    async def end_overdue(self, held: Sequence[str], watched: Collection[str] = ()) -> int:
        """Ends what was left open and is over by now, from what is stored: its trigger may
        never be found again. `held`: those the detector still has, which end there.
        `watched`: those it had until they were over, and never decided on."""
        now, g, d = self.clock(), q.signals.c, q.decisions.c
        async with self.store.begin() as session:
            await _hold(session, self.run_id, now)
            rows = (
                await session.execute(
                    select(g.key, g.state, g.run_id).where(_open(), g.valid_until < now - OVERDUE)
                )
            ).all()
            rows = [r for r in rows if r.key not in set(held)]
            for r in rows:
                if r.state == str(State.EXPIRED):
                    continue  # it only was not confirmed
                last = (
                    await session.execute(
                        select(d.seq, d.reason, d.gates)
                        .where(d.key == r.key).order_by(d.seq.desc()).limit(1)
                    )
                ).first()  # fmt: skip
                looked = r.run_id == self.run_id or r.key in watched
                why = AWAY if not looked else UNDECIDED if last is None else "VALIDITY_ENDED"
                await session.execute(
                    insert(q.decisions).values(
                        key=r.key, seq=1 if last is None else last.seq + 1, run_id=self.run_id,
                        state=str(State.EXPIRED), decided_at=now, stored_at=now,
                        reason=f"{why};{'' if last is None else last.reason}"[:400],
                        gates=[] if last is None else last.gates,
                    )
                )  # fmt: skip
                await session.execute(
                    update(q.signals).where(g.key == r.key).values(state=str(State.EXPIRED))
                )
        if rows:
            await self._confirmed([r.key for r in rows])
        return len(rows)

    async def _append(
        self, session: AsyncSession, detection: detect.Detection, now: datetime
    ) -> bool:
        """What is stored stays, in its order. After a restart the same signal is judged anew,
        also with readings that came between two looks and were never decided on by
        themselves: only what follows the decision stored last is a further one. False: what
        is stored takes no further one."""
        d = q.decisions.c
        rows = (
            await session.execute(
                select(d.seq, d.state, d.reason, d.confirmed_at, d.gates)
                .where(d.key == detection.key)
                .order_by(d.seq)
            )
        ).all()
        own = [(str(x.state), x.reason) for x in detection.decisions]
        old = [(str(x.state), x.reason) for x in rows]
        fresh: Sequence[SignalDecision] = ()
        # Over is over: it is ended once, whoever noticed. And decided is decided: a store that
        # failed right after makes the market be read again, and what is known by then says
        # nothing about this decision.
        if old and old[-1][0] in (str(State.EXPIRED), str(State.REJECTED)):
            return False
        ends = bool(own) and own[-1][0] == str(State.EXPIRED)
        if old and old[-1][0] == str(State.PAPER_SIGNAL):
            seen = rows[-1].confirmed_at
            if not ends or (seen is not None and utc(seen) <= utc(detection.valid_until)):
                return False  # only its end may follow, and none if it was there in time
        if not old:
            fresh = detection.decisions
        else:
            same = [
                place for place, one in enumerate(detection.decisions)
                if own[place] == old[-1] and _plain(one.gates) == rows[-1].gates
            ]  # fmt: skip
            fresh = detection.decisions[same[-1] + 1 if same else -1 :]
        for place, one in enumerate(fresh, len(old) + 1):
            await session.execute(
                insert(q.decisions).values(
                    key=detection.key, seq=place, run_id=self.run_id, state=str(one.state),
                    reason=one.reason, stored_at=now, gates=_plain(one.gates),
                    # When it was made here, not from when it would hold.
                    decided_at=detection.decided_at or detection.detected_at,
                )
            )  # fmt: skip
        await session.execute(
            update(q.signals)
            .where(q.signals.c.key == detection.key)
            .values(state=str(detection.state))
        )
        return True

    async def known(self) -> Sequence[str]:
        """Those that are over. An open one is found again with its market and goes on."""
        async with self.store() as session:
            rows = await session.execute(select(q.signals.c.key).where(~_open()))
            return [str(k) for k in rows.scalars()]

    async def open(self) -> Sequence[detect.Detection]:
        return []  # by `unfinished`: a stored signal is judged from the source, not from here

    async def unfinished(self) -> list[str]:
        async with self.store() as session:
            rows = await session.execute(select(q.signals.c.mint).where(_open()))
            return sorted({str(x) for x in rows.scalars()})


def _open() -> ColumnElement[bool]:
    """Not decided for good, or decided so and never seen to be stored, or a paper signal that
    was seen so only after its end. For a rejection it does not matter when it was stored."""
    g, d = q.signals.c, q.decisions.c
    unseen = select(d.key).where(d.key == g.key, d.confirmed_at.is_(None)).exists()
    late = select(d.key).where(
        d.key == g.key, d.state == str(State.PAPER_SIGNAL), d.confirmed_at > g.valid_until
    ).exists()  # fmt: skip
    return or_(
        g.state.not_in([str(x) for x in detect.CLOSED]),
        and_(g.state == str(State.PAPER_SIGNAL), late),
        and_(g.state != str(State.REJECTED), or_(g.confirmed_at.is_(None), unseen)),
    )


def _plain(value: Any) -> Any:
    """For a JSON column: moments as text, other objects by their fields."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in value]
    if hasattr(value, "__dataclass_fields__"):
        return {k: _plain(getattr(value, k)) for k in value.__dataclass_fields__}
    return value if isinstance(value, (str, int, float, bool)) or value is None else str(value)


# -------------------------------------------------------------------------------- the run


@dataclass(frozen=True)
class Guards:
    """What ends the run, and only the run. None of them touches another process."""

    more_memory_mb: float = 400.0  # above what the process had when it began
    store_mb: float = 1_000.0  # MB of 10^6 bytes; what the run may still grow by is kept free
    read_ms: float = 2_000.0  # the 95th part of the source's reads of the last minutes
    faults: int = 50  # in a row, and for at least as long as a row may wait
    # The oldest row not gone through, or the last look at the source: a source that is away
    # for a moment, as when it is restarted, ends nothing.
    waiting_seconds: float = 300.0
    processor_share: float = 0.5  # of one core, over the last minutes

    def growth(self, store_mb: float) -> int:
        """Bytes the run may still need: its store up to the guard, and what goes beside it."""
        return int(max(0.0, self.store_mb - store_mb) * 1e6) + room.BESIDE_BYTES


@dataclass
class Usage:
    memory_mb: float
    processor_seconds: float


def usage() -> Usage:
    own = resource.getrusage(resource.RUSAGE_SELF)
    unit = 1_048_576 if sys.platform == "darwin" else 1_024
    return Usage(own.ru_maxrss / unit, own.ru_utime + own.ru_stime)


@dataclass
class Run:
    store: Sessions
    source: Sessions
    code_sha: str
    hours: float
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    guards: Guards = field(default_factory=Guards)
    tick: Callable[[], float] = time.monotonic  # stands still while the machine sleeps
    measure: Callable[[], Usage] = usage
    # Without a word about the places there is no room: a run has to be told where to look.
    room: Callable[[], room.Room] = room.Room
    check: Callable[[AsyncConnection], Any] = assert_isolated
    limit: int = detect.QUEUE_LIMIT
    end_seconds: float = END_SECONDS
    beat_limit: float = BEAT_LIMIT_SECONDS
    start_limit: float = START_LIMIT_SECONDS
    run_id: str = field(default_factory=lambda: str(uuid4()))
    tracker: Tracker = field(default_factory=Tracker)
    depth: Meter = field(default_factory=Meter)
    detector: detect.Detector | None = None
    began: datetime | None = None
    first: Usage | None = None
    # Before this run nobody looked; from None: since when is not known.
    skipped: tuple[datetime | None, datetime] | None = None
    looked: datetime | None = None  # the last look, as the last beat saw it
    sized: tuple[datetime, float] | None = None  # the size of the store in MB, and when asked
    gaps: list[tuple[datetime, datetime]] = field(default_factory=list)
    gaps_more: int = 0
    work: deque[tuple[datetime, float]] = field(default_factory=deque)  # processor seconds

    def __post_init__(self) -> None:
        self.moments = Moments(self.clock, self.tick)
        self.clock = self.moments.now
        self.tried = self.moments.first  # when this start began, as `lasting` counts

    async def start(self) -> detect.Detector:
        """Takes the lease, registers the run and goes on where the last one was safe."""
        try:
            return await self._start()
        except ShadowRefused as error:
            if str(error) == "CLOCK_BEHIND_LEASE":
                with contextlib.suppress(Exception):  # it is refused either way
                    await self._clock_behind()
            raise

    async def _clock_behind(self) -> None:
        """For the next start: the last run knows nothing of a clock that was set back after
        it. A run that lives after all writes its own status over this. The lease is taken
        hold of first, as every write of a run does: one that is just ending is waited for, and
        its last word is read here and not written over."""
        now, r = self.clock(), q.runs.c
        async with self.store.begin() as session:
            lease = select(q.lease.c.until, q.lease.c.run_id).with_for_update()
            held = (await session.execute(lease)).one()
            last = (
                await session.execute(
                    select(r.run_id, r.status).order_by(r.started_at.desc()).limit(1)
                )
            ).first()
            # A lease is counted by the moments of its run. Those lie ahead by what that run saw
            # the clock set back and has said itself: that much is nothing nobody knows of.
            seen = 0.0 if last is None else float(last.status.get("clock_set_back_seconds") or 0)
            said = timedelta(seconds=seen + 0.1) + (timedelta(0) if held.run_id is None else LEASE)
            if utc(held.until) - said <= now:
                return
            if last is not None and CLOCK_BEHIND not in last.status:
                await session.execute(
                    update(q.runs)
                    .where(r.run_id == last.run_id)
                    .values(status={**last.status, CLOCK_BEHIND: now.isoformat()})
                )

    async def _start(self) -> detect.Detector:
        now, r, self.tried = self.clock(), q.runs.c, self.moments.lasting()
        self.skipped = None
        if not 0 < self.hours <= WINDOWS[-1]:
            raise ShadowRefused("RUN_LENGTH")
        # Before anything is written, by this run or for it.
        if (short := self.room().short(self.guards.growth(0.0))) is not None:
            raise ShadowRefused(short)
        async with self.store.begin() as session:
            await self.check(await session.connection())
            await assert_version(await session.connection())
            taken = await session.execute(
                update(q.lease)
                .where(q.lease.c.singleton == 1, q.lease.c.until <= now)
                .values(run_id=self.run_id, until=now + LEASE)
            )
            if taken.rowcount != 1:  # type: ignore[attr-defined]
                held = (await session.execute(select(q.lease.c.until, q.lease.c.run_id))).one()
                # Nobody holds it for longer than that, and one that was given back is held by
                # nobody: the clock went back since. Told by the time it is now: the other run
                # may have ended while this one was starting. One that lives may have been set
                # back by as much as it bears: up to that the two cannot be told apart.
                most = LEASE + timedelta(seconds=SET_BACK_SECONDS)
                most = timedelta(0) if held.run_id is None else most
                ahead = utc(held.until) > self.clock() + most
                raise ShadowRefused("CLOCK_BEHIND_LEASE" if ahead else "ANOTHER_RUN_WRITES")
            before = (
                await session.execute(
                    select(r.safe_mark, r.status).order_by(r.started_at.desc()).limit(1)
                )
            ).first()
            await session.execute(
                update(q.runs)
                .where(r.state == "RUNNING")
                .values(state="BROKEN_OFF", reason="NO_END")
            )
            # One that lies ahead is of a clock that was set back since. What its run noticed
            # of that is taken off: between the two clocks lies time nobody looked at.
            back = timedelta(
                seconds=0 if before is None
                else float(before.status.get("clock_set_back_seconds") or 0)
            )  # fmt: skip
            mark = now if before is None else min(now, utc(before.safe_mark) - back)
            if before is not None and CLOCK_BEHIND in before.status:
                # Set back after that run ended, to when nobody knows: a row written since may
                # carry any stamp. So no time before what is read again counts as looked at.
                mark = now - LOOK_BACK
                self.skipped = None, mark
            elif before is not None and mark < now - LOOK_BACK:
                # To catch up with days would end this run before it is at the present. The
                # mark also stands still while nothing is written: only what came after the
                # last look was left out. A row may be committed after its stamp, so neither
                # the mark nor the look speaks for the time just before it.
                looked, until = before.status.get("looked_until"), now - LOOK_BACK
                left = mark if looked is None else max(
                    mark, datetime.fromisoformat(looked) - back
                )  # fmt: skip
                left -= detect.OVERLAP
                self.skipped, mark = (left, until) if left < until else None, until
            await session.execute(
                insert(q.runs).values(
                    run_id=self.run_id, label=LABEL, started_at=now,
                    ends_at=now + timedelta(hours=self.hours), state="RUNNING",
                    code_sha=self.code_sha, rules_version=rules.VERSION, from_mark=mark,
                    safe_mark=mark, heartbeat_at=now,
                    # With the mark it explains: a start that breaks off leaves both.
                    status={"skipped": None if self.skipped is None
                            else [None if x is None else x.isoformat() for x in self.skipped]},
                )
            )  # fmt: skip
        self.began, self.first = now, self.measure()
        self.looked = now
        self.work.append((self.moments.lasting(), self.first.processor_seconds))
        self.feed = Feed(self.source, self.tracker, self.clock, self.moments.lasting)
        self.sink = Sink(self.store, self.run_id, self.clock)
        self.detector = detect.Detector(
            self.feed, self.sink, mark, self.clock, self.limit,
            done=lambda mint: self.tracker.done(mint, self.clock()),
            gave_up=lambda mint, tried: self.tracker.give_up(mint, tried, self.clock()),
            give_up=GIVE_UP, lasting=self.moments.lasting,
        )  # fmt: skip
        await self.sink.end_overdue(())
        await self.detector.resume()
        for place, mint in enumerate(await self.sink.unfinished()):
            item = detect._Item(detect.Change(mint, frozenset()), now, place - 1_000_000)
            self.detector.queue.setdefault(mint, item)
        return self.detector

    def status(self) -> dict[str, Any]:
        run, used = self.detector, self.measure()
        assert run is not None and self.first is not None and self.began is not None
        self._looked()  # with the last look always the gap before it
        now = self.moments.lasting()
        lived = max(1e-9, (now - self.tried).total_seconds())
        since, spent = self.work[0]
        bad, share, lasted = self.feed.failing()
        waits = [run.waits_since(e[0], seen) for e, (*_, seen) in self.tracker.pending.items()]
        oldest = min((since for since in waits if since is not None), default=None)
        return {
            **run.status(), "label": LABEL, "events": dict(self.tracker.counts),
            "pending": len(self.tracker.pending),
            # Everything stamped well before it was taken up.
            "looked_until": None if run.polled_at is None else min(
                [run.polled_at, *(stamp for stamp, *_ in self.tracker.pending.values())]
            ).isoformat(),
            "waiting_seconds": 0.0 if oldest is None else (now - oldest).total_seconds(),
            # Also when nothing waits: a look that hangs reports no row that could.
            "last_look": None if run.polled_at is None else run.polled_at.isoformat(),
            "since_last_look": (now - (run.polled_for or self.tried)).total_seconds(),
            "source_slow": self.feed.slow(self.guards.read_ms),
            "clock_set_back_seconds": round(self.moments.most, 1),
            "failing_reads": {
                "count": bad, "share": round(share, 4), "seconds": round(lasted, 1),
            },
            "skipped": None if self.skipped is None
            else [None if x is None else x.isoformat() for x in self.skipped],
            "gaps": {
                "times": [[a.isoformat(), b.isoformat()] for a, b in self.gaps],
                "more": self.gaps_more,
                "seconds": round(sum((b - a).total_seconds() for a, b in self.gaps), 1),
            },
            "queue_depth": {k: None if v is None else v / 1_000 if k != "n" else v
                            for k, v in quantiles(self.depth.values).items()},
            "milliseconds": {"poll": self.feed.polls.told(), "load": self.feed.loads.told(),
                             "store": self.sink.stores.told(),
                             "market": quantiles([1_000 * x for x in run.seconds])},
            "resources": {
                "memory_mb": round(used.memory_mb, 1),
                "more_memory_mb": round(used.memory_mb - self.first.memory_mb, 1),
                "processor_share": round(
                    (used.processor_seconds - spent) / max(1e-9, (now - since).total_seconds()), 4
                ),
                "processor_share_whole": round(
                    (used.processor_seconds - self.first.processor_seconds) / lived, 4
                ),
                "room": self.room().told(),
            },
        }  # fmt: skip

    def broken(self, told: Mapping[str, Any], store_mb: float) -> str | None:
        g, res = self.guards, told["resources"]
        failing = told["failing_reads"]
        detector, long = self.detector, timedelta(seconds=g.waiting_seconds)
        going_on = {} if detector is None else {
            part: count for part, count in detector.streak.items()
            if part in detector.failing
            and detector.failing[part][1] - detector.failing[part][0] >= long
            # A market that cannot be read is given up by name, however often it trades.
            and (part != "step" or len(detector.faulty) >= MARKETS)
        }  # fmt: skip
        checks = (
            ("MEMORY", res["more_memory_mb"] > g.more_memory_mb),
            ("STORE_SIZE", store_mb > g.store_mb),
            ("CLOCK_SET_BACK", told["clock_set_back_seconds"] > SET_BACK_SECONDS),
            ("SOURCE_SLOW", told["source_slow"]),
            # Early in a run a short outage is a large share of all reads: it has to last.
            ("READS_FAIL", failing["count"] >= FAILING[0] and failing["share"] >= FAILING[1]
             and failing["seconds"] >= g.waiting_seconds),
            ("FAULTS", max(going_on.values(), default=0) >= g.faults),
            ("BACKLOG", told["waiting_seconds"] > g.waiting_seconds),
            ("NOT_LOOKING", told["since_last_look"] > g.waiting_seconds),
            # Over the first minute the start itself would count.
            ("PROCESSOR", self.began is not None
             and (self.moments.lasting() - self.tried).total_seconds() > 60
             and res["processor_share"] > g.processor_share),
        )  # fmt: skip
        short = self.room().short(g.growth(store_mb))
        names = [*([] if short is None else [short]), *(name for name, bad in checks if bad)]
        return f"GUARD:{names[0]}" if names else None

    def guarded(self) -> str | None:
        """The guards without the store: one that does not answer switches none of them off."""
        return self.broken(self.status(), 0.0 if self.sized is None else self.sized[1])

    async def beat(self) -> str | None:
        """Writes the events gone through with the mark that rests on them, in one
        transaction; then says whether a guard ends the run."""
        run, now = self.detector, self.clock()
        assert run is not None
        self.depth.add(len(run.queue))
        self._watched()  # before the store is asked: whether it answers is another matter
        await self.sink.end_overdue(list(run.waiting), run.undecided)
        # Both now, before anything is awaited: the detector goes on meanwhile, and what it
        # goes through then is neither in this batch nor below this mark.
        batch, safe = dict(self.tracker.handled), self.tracker.safe(run.mark)
        told = self.status()
        async with self.store.begin() as session:
            await _hold(session, self.run_id, now)
            await self._events(session, batch)
            await session.execute(
                update(q.runs)
                .where(q.runs.c.run_id == self.run_id)
                .values(heartbeat_at=now, safe_mark=safe, status=_plain(told))
            )
            lived = self.moments.lasting()
            if self.sized is None or lived - self.sized[0] >= SIZED:
                self.sized = lived, await _size(session)
        for event in batch:  # only now are they written down
            self.tracker.handled.pop(event, None)
        return self.broken(told, self.sized[1])

    async def _events(
        self, session: AsyncSession,
        batch: Mapping[Event, tuple[datetime, datetime, datetime, str]],
    ) -> None:  # fmt: skip
        e = q.events.c
        for mint in sorted({m for m, _ in batch}):
            own = {ev: v for (m, ev), v in batch.items() if m == mint}
            there = set(
                (
                    await session.execute(
                        select(e.event).where(e.mint == mint, e.event.in_(sorted(own)))
                    )
                ).scalars()
            )
            self.tracker.counts["repeated"] += len(there)
            rows = [
                {"mint": mint, "event": ev, "run_id": self.run_id, "stamp": stamp,
                 "first_seen_at": seen, "handled_at": at if state == "HANDLED" else None,
                 "state": state}
                for ev, (stamp, seen, at, state) in own.items() if ev not in there
            ]  # fmt: skip
            if rows:
                await session.execute(insert(q.events), rows)

    def _looked(self) -> None:
        """Notes when nobody looked: the machine slept, its clock jumped, or the source was
        away. Time on the clock is no time in which the run did anything."""
        assert self.detector is not None and self.looked is not None
        seen = self.detector.polled_at
        if seen is not None and seen != self.looked:
            if seen - self.looked > GAP:
                if len(self.gaps) < GAPS_KEPT:
                    self.gaps.append((self.looked, seen))
                else:
                    self.gaps_more += 1
            self.looked = seen

    def _watched(self) -> None:
        self._looked()
        lived = self.moments.lasting()
        self.work.append((lived, self.measure().processor_seconds))
        while len(self.work) > 2 and lived - self.work[1][0] >= RECENT:
            self.work.popleft()

    async def finish(self, state: str, reason: str | None) -> None:
        """What this status says was looked at is written down with it: the last beats may
        have failed. Only by the one that holds the lease: another one has ended this run."""
        async with self.store.begin() as session:
            now = self.clock()
            await _hold(session, self.run_id, now)
            await self._events(session, self.tracker.handled)
            await session.execute(
                update(q.runs)
                .where(q.runs.c.run_id == self.run_id)
                .values(state=state, reason=reason, finished_at=now, status=_plain(self.status()))
            )
            await session.execute(
                update(q.lease)
                .where(q.lease.c.run_id == self.run_id)
                .values(run_id=None, until=now)
            )

    async def go(self, stop: asyncio.Event, *, beat_seconds: float = BEAT_SECONDS) -> str:
        """Until its time is over, it is stopped, or a guard ends it."""
        detector = await within(self.start(), self.start_limit)
        assert self.began is not None
        end, halt = self.began + timedelta(hours=self.hours), asyncio.Event()
        work = asyncio.create_task(detector.run(halt))
        # Until one of the ends below is reached, it is none of them.
        state: str
        reason: str | None
        state, reason, good = "FAILED", "INTERRUPTED", time.monotonic()
        try:
            while self.clock() < end:
                if stop.is_set():
                    state, reason = "STOPPED", "ASKED"
                    break
                if work.done():
                    state, reason = "FAILED", "DETECTOR_ENDED"
                    fault = None if work.cancelled() else work.exception()
                    if fault is not None:
                        detector.counts[f"ended:{type(fault).__name__}"] += 1
                    break
                try:
                    broken = await within(self.beat(), self.beat_limit)
                    good = time.monotonic()
                except LeaseLost:
                    state, reason = "FAILED", "LEASE_LOST"
                    break
                except Exception as error:  # noqa: BLE001 - its events stay; tried again
                    detector.counts[f"beat_failed:{type(error).__name__}"] += 1
                    away = time.monotonic() - good > self.guards.waiting_seconds
                    broken = "GUARD:STORE_AWAY" if away else self.guarded()
                if broken is not None:
                    state, reason = "ENDED_BY_GUARD", broken
                    break
                try:
                    await asyncio.wait_for(stop.wait(), beat_seconds)
                except TimeoutError:
                    continue
            else:
                state, reason = "FINISHED", None
        finally:
            halt.set()
            # A read that never returns must not keep the process, nor its lease, alive.
            await asyncio.wait({work}, timeout=self.end_seconds)
            if not work.done():
                detector.counts["cancelled"] += 1
                work.cancel()
                await asyncio.wait({work}, timeout=self.end_seconds)
            stored = reason == "LEASE_LOST"
            if not stored:
                # A store that hangs keeps nobody either: the next run finds this one without
                # an end, and goes on where its last beat was.
                finish = partial(self.finish, state, reason)
                for part in (self.beat, finish):
                    try:
                        await within(part(), self.beat_limit)
                        stored = True
                    except LeaseLost:
                        state, reason, stored = "FAILED", "LEASE_LOST", True
                        break
                    except Exception as error:  # noqa: BLE001 - named in what is returned
                        detector.counts[f"end_failed:{type(error).__name__}"] += 1
                        stored = False
        told = state if reason is None else f"{state}:{reason}"
        return told if stored else f"{told}:END_NOT_STORED"


async def within[T](work: Coroutine[Any, Any, T], seconds: float) -> T:
    """Its result, or TimeoutError after so long, even if it does not let itself be cancelled:
    a connection that hangs may hang in its own end, too."""
    task = asyncio.create_task(work)
    try:
        await asyncio.wait({task}, timeout=seconds)
    except asyncio.CancelledError:  # nobody waits for it any more: it does not go on alone
        task.cancel()
        raise
    if not task.done():
        task.cancel()
        raise TimeoutError
    return task.result()


async def _size(session: AsyncSession) -> float:
    if session.get_bind().dialect.name != "postgresql":
        return 0.0
    found = await session.scalar(text("SELECT pg_database_size(current_database())"))
    return float(found or 0) / 1e6


# ---------------------------------------------------------------------- what it showed


def _percent(values: Sequence[float]) -> dict[str, Any]:
    return {k: v for k, v in quantiles(values).items() if k in ("n", "p50", "p95", "p99", "max")}


def watched(status: Mapping[str, Any], begun: datetime, until: datetime) -> dict[str, Any]:
    """How much of a window somebody looked at the source. What was not noted is unknown."""
    gaps, last = status.get("gaps"), status.get("last_look")
    if gaps is None or last is None:
        return {"share": None, "missing_seconds": None, "gaps": None}
    spans = [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in gaps["times"]]
    spans.append((datetime.fromisoformat(last), until))  # after the last look: nobody
    missing = sum(max(0.0, (min(b, until) - max(a, begun)).total_seconds()) for a, b in spans)
    # They are kept in their order: those without times came after the last one that has them.
    more = gaps["more"] if not gaps["times"] or spans[-2][1] < until else 0
    whole = (until - begun).total_seconds()
    return {
        "share": None if more else round(max(0.0, 1 - missing / whole), 6),
        "missing_seconds": round(missing, 1),
        "gaps": sum(1 for a, b in spans[:-1] if a < until and b > begun) + more,
    }  # fmt: skip


async def evaluate(
    store: Sessions, source: Sessions, reference: Sessions | None, run_id: str, hours: int,
    *, now: datetime | None = None,
) -> dict[str, Any]:  # fmt: skip
    """The first `hours` of a run. Reads only. Too short a run has no result for them, nor
    has one that did not look for a part of them. What a later run wrote is no part of it."""
    if hours not in WINDOWS:
        raise ValueError(f"WINDOW:{hours}")
    r, g, e, d = q.runs.c, q.signals.c, q.events.c, q.decisions.c
    tr, ms = t.trades.c, t.market_security.c
    store = read_only(store, EVALUATE_SECONDS)
    source = read_only(source, EVALUATE_SECONDS)
    reference = None if reference is None else read_only(reference, EVALUATE_SECONDS)
    async with store() as session:
        run = (await session.execute(select(q.runs).where(r.run_id == run_id))).one()
        begun = utc(run.started_at)
        until = begun + timedelta(hours=hours)
        last = utc(run.finished_at or run.heartbeat_at)
        # Once the clock was set back after this run, a row stamped inside it may have been
        # written later: what this run did not note is open then, and never lost.
        later = (
            await session.execute(
                select(r.run_id, r.started_at, r.status).where(r.started_at >= run.started_at)
            )
        ).all()
        behind = any(CLOCK_BEHIND in x.status for x in later)
        # A later run that saw the clock set back says by how much: no stamp written since lies
        # further back than that before its start.
        reach = min((
            utc(x.started_at) - timedelta(seconds=float(x.status["clock_set_back_seconds"]))
            for x in later if x.run_id != run_id and x.status.get("clock_set_back_seconds")
        ), default=None)  # fmt: skip
        out: dict[str, Any] = {
            "run_id": run_id, "label": run.label, "hours": hours, "from": begun.isoformat(),
            "until": until.isoformat(), "code_sha": run.code_sha,
            "rules_version": run.rules_version, "run_state": run.state, "run_reason": run.reason,
        }  # fmt: skip
        if last < until:
            return {**out, "state": "NOT_RUN", "reason": "RUN_SHORTER_THAN_WINDOW"}
        out["watched"] = watched(run.status, begun, until)
        # By so much the run's moments may be late against the clock of the source.
        out["clock_set_back_seconds"] = run.status.get("clock_set_back_seconds")
        if (out["watched"]["share"] or 0.0) < COVERED:
            return {**out, "state": "NOT_RUN", "reason": "WINDOW_NOT_WATCHED"}
        noted = (
            await session.execute(
                select(e.mint, e.event, e.stamp, e.first_seen_at, e.handled_at, e.state).where(
                    e.stamp >= begun, e.stamp < until, e.run_id == run_id
                )
            )
        ).all()
        # A trade received just before the end is written after it. That of a signal counts as
        # gone through all the same: signals are counted by the receipt.
        after = (
            await session.execute(
                select(e.mint, e.event, e.handled_at, e.state).where(
                    e.stamp >= until,
                    e.run_id == run_id,
                    e.mint.in_(
                        select(g.mint).where(
                            g.run_id == run_id, g.received_at >= begun, g.received_at < until
                        )
                    ),
                )
            )
        ).all()
        found = (
            await session.execute(
                select(q.signals).where(
                    g.received_at >= begun, g.received_at < until, g.run_id == run_id
                )
            )
        ).all()
        own_rows = (
            await session.execute(
                select(
                    g.key, g.signal_at, g.received_at,
                    g.candidate["available_at"].as_string().label("at"),
                ).where(g.run_id == run_id)
            )
        ).all()  # fmt: skip
        dated = {str(x.key): str(x.at) for x in own_rows}
        imported = {
            str(x.key) for x in own_rows if utc(x.received_at) - utc(x.signal_at) >= detect.RECENT
        }
        judged: dict[str, Any] = {}  # by signal: its last decision that was no end
        ended: dict[str, str] = {}  # and where this run left it
        unseen: set[str] = set()
        for x in await session.execute(
            select(d.key, d.state, d.confirmed_at)
            .where(d.key.in_(select(g.key).where(g.run_id == run_id)), d.run_id == run_id)
            .order_by(d.key, d.seq)
        ):  # fmt: skip
            if x.confirmed_at is None or utc(x.confirmed_at) > last:
                unseen.add(str(x.key))  # seen to be stored by a later run only, if at all
            ended[str(x.key)] = str(x.state)
            if x.state != str(State.EXPIRED):
                judged[str(x.key)] = x
    # A row may be committed after its stamp and still be found by the overlap of a later
    # look. So what is stamped so shortly before the last look is not lost but open, and no
    # later run changes that. The source stamps by the clock on the wall: one that was set back
    # lies behind the moments of the run.
    looked = run.status.get("looked_until")
    back = timedelta(seconds=float(run.status.get("clock_set_back_seconds") or 0))
    judged_until = begun if looked is None else min(
        until, datetime.fromisoformat(looked) - back - detect.OVERLAP
    )  # fmt: skip
    if behind:
        judged_until = begun
    elif reach is not None and reach < judged_until:
        behind, judged_until = True, max(begun, reach)
    names = {(x.mint, x.event) for x in noted}
    # A look goes through the whole market, so also through what was imported long after it
    # happened. No signal of that could be in time, and its latency says nothing.
    history = {str(x.key) for x in found if utc(x.received_at) - utc(x.signal_at) >= detect.RECENT}
    found = [x for x in found if str(x.key) not in history]
    # Nothing is read before it was there. What was, by these moments, has its own of a clock
    # that was ahead and was set back before this run: they say nothing about it.
    alien = {str(x.key) for x in found if utc(x.seen_at) < utc(x.received_at)}
    found = [x for x in found if str(x.key) not in alien]
    dated_right = [x for x in noted if utc(x.first_seen_at) >= utc(x.stamp)]
    # Nor does that of a signal that was none yet when its trade was gone through: older trades
    # or the history of a wallet came later and made it one. It was not found slowly.
    gone: dict[tuple[str, str], datetime] = {}
    for x in (*noted, *after):
        if x.state == "HANDLED":
            row = str(x.mint), str(x.event).split("|")[0]
            gone[row] = max(utc(x.handled_at), gone.get(row, utc(x.handled_at)))
    arisen = {
        str(x.key) for x in found
        if (at := gone.get((str(x.mint), str(x.candidate["trigger"])))) is not None
        and at < utc(x.started_at)
    }  # fmt: skip
    found = [x for x in found if str(x.key) not in arisen]
    # What only a later run saw to be stored, this one did not.
    stored_at = {
        str(x.key): None if x.confirmed_at is None or utc(x.confirmed_at) > last
        else utc(x.confirmed_at)
        for x in found
    }  # fmt: skip
    async with source() as session:
        rows = await session.execute(
            select(tr.mint, tr.signature, tr.event_index, tr.imported_at, tr.event_time).where(
                tr.imported_at >= begun, tr.imported_at < until
            )
        )
        there, older, open_ = set[tuple[str, str]](), 0, 0
        for x in rows:
            event = (str(x.mint), f"{x.signature}|{x.event_index}")
            # Imported history: no signal of it could still be valid, so it is not asked for.
            if utc(x.event_time) <= utc(x.imported_at) - detect.RECENT:
                older += 1
            elif utc(x.imported_at) > judged_until and event not in names:
                open_ += 1
            else:
                there.add(event)
        for x in await session.execute(
            select(ms.mint, ms.evidence_key, ms.recorded_at).where(
                ms.recorded_at >= begun, ms.recorded_at < until
            )
        ):
            event = (str(x.mint), f"{detect.READING}|{x.evidence_key}")
            if utc(x.recorded_at) > judged_until and event not in names:
                open_ += 1
            else:
                there.add(event)
    lost = there - names
    # A decision to wait decides nothing: only a refusal or a signal does.
    own_judged = [
        (x, judged[str(x.key)]) for x in found
        if str(x.key) in judged and judged[str(x.key)].state in DECIDED
        and judged[str(x.key)].confirmed_at is not None
        and utc(judged[str(x.key)].confirmed_at) <= last
    ]  # fmt: skip
    given_up = sum(1 for x in noted if x.state == "GIVEN_UP")
    papers = [(x, y) for x, y in own_judged if y.state == str(State.PAPER_SIGNAL)]
    out |= {
        "state": "MEASURED",
        "events": {
            "in_the_source": len(there),
            "imported_history": older, "noted": len(names),
            "of_another_clock": len(noted) - len(dated_right),
            "handled": sum(1 for x in noted if x.state == "HANDLED"),
            "given_up": given_up,
            "lost": len(lost), "open_at_the_end": open_,
            "judged_until": judged_until.isoformat(), "clock_set_back_later": behind,
            # Given up is named, but was not gone through; and nothing shows nothing.
            "complete": False if lost or given_up else None if open_ or not there else True,
        },
        "seconds": {
            "stamp_to_read": _percent(
                [(utc(x.first_seen_at) - utc(x.stamp)).total_seconds() for x in dated_right]
            ),
            "read_to_handled": _percent(
                [(utc(x.handled_at) - utc(x.first_seen_at)).total_seconds()
                 for x in noted if x.handled_at is not None]
            ),
            "receipt_to_read": _percent(
                [(utc(x.seen_at) - utc(x.received_at)).total_seconds() for x in found]
            ),
            "read_to_detected": _percent(
                [(utc(x.detected_at) - utc(x.seen_at)).total_seconds() for x in found]
            ),
            "detected_to_confirmed": _percent(
                [(at - utc(x.detected_at)).total_seconds()
                 for x in found if (at := stored_at[str(x.key)]) is not None]
            ),
            "receipt_to_confirmed": _percent(
                [(at - utc(x.received_at)).total_seconds()
                 for x in found if (at := stored_at[str(x.key)]) is not None]
            ),
            # Up to the one that decided, not to the first one that said to wait.
            "receipt_to_last_decision": _percent(
                [(utc(y.confirmed_at) - utc(x.received_at)).total_seconds()
                 for x, y in own_judged]
            ),
        },
        "evidence_basis": str(timing.Basis.PROVEN),
        "signals": {
            "found": len(found), "imported_history": len(history), "arisen_later": len(arisen),
            "of_another_clock": len(alien),
            "found_in_time": sum(1 for x in found if _timely(x, stored_at[str(x.key)])),
            "decided": len(own_judged),
            "decided_in_time": sum(1 for x, y in own_judged if _timely(x, y.confirmed_at)),
            "never_decided": len(found) - len(own_judged),
            "paper_signals": len(papers),
            "paper_signals_in_time": sum(1 for x, y in papers if _timely(x, y.confirmed_at)),
            "unconfirmed": sum(
                1 for x in found if stored_at[str(x.key)] is None or str(x.key) in unseen
            ),
            "by_strategy": dict(Counter(str(x.strategy) for x in found)),
            "by_state": dict(Counter(ended.get(str(x.key), "NOT_DECIDED") for x in found)),
        },
        "status": run.status,
    }  # fmt: skip
    if reference is not None:
        o = operation.signals.c
        async with reference() as session:
            stored = (
                await session.execute(
                    select(
                        o.key, o.mint, o.trigger, o.signal_at, o.available_at, o.recorded_at
                    ).where(
                        o.available_at >= begun, o.available_at < until, o.is_fixture.is_(False),
                    )
                )
            ).all()  # fmt: skip
            partners = set[str]()
            for start in range(0, len(dated), 5_000):
                part = sorted(dated)[start : start + 5_000]
                asked = select(o.key).where(o.key.in_(part), o.is_fixture.is_(False))
                partners |= {str(k) for k in (await session.execute(asked)).scalars()}
        # One both sides know is the same signal whatever moment either gives it: the one of
        # the operation moves when an older trade of the market is imported later.
        stored = [x for x in stored if str(x.key) not in dated]
        # So is one that an earlier run stored: no run stores it again, and this one did not
        # miss it. What only a later run found, this one did.
        before = set[str]()
        async with store() as session:
            for start in range(0, len(stored), 5_000):
                part = [str(x.key) for x in stored[start : start + 5_000]]
                asked = select(g.key).where(g.key.in_(part), g.stored_at < begun)
                before |= {str(k) for k in (await session.execute(asked)).scalars()}
        stored = [x for x in stored if str(x.key) not in before]
        # Imported history is no difference, and what came after the last look is open. By the
        # receipt of its own trade, as for those of this run: an older trade that was imported
        # later moves `available_at`, and makes no history of a signal that came live.
        receipt: dict[tuple[str, str], datetime] = {}
        async with source() as session:
            for start in range(0, len(stored), 500):
                triggers = {str(x.trigger) for x in stored[start : start + 500]}
                for y in await session.execute(
                    select(tr.mint, tr.signature, func.min(tr.known_at).label("at"))
                    .where(tr.signature.in_(triggers))
                    .group_by(tr.mint, tr.signature)
                ):
                    receipt[str(y.mint), str(y.signature)] = utc(y.at)
        old = {
            str(x.key) for x in stored
            if receipt.get((str(x.mint), str(x.trigger)), utc(x.available_at)) - utc(x.signal_at)
            >= detect.RECENT
        }  # fmt: skip
        late = {str(x.key) for x in stored if utc(x.available_at) > judged_until} - old
        # Stored long after all its trades were here: the history of a wallet was read later and
        # made it a signal, as in `arisen`, or the operation stood still. Which of the two is
        # not recorded, so it is named, and nobody is said to have missed it.
        slow = {str(x.key) for x in stored if utc(x.recorded_at) > utc(x.available_at) + SETTLED}
        slow -= old | late
        # By the last trade the run used, not by its trigger, as the operation dates its own.
        inside = {k for k, at in dated.items() if begun <= datetime.fromisoformat(at) < until}
        own = inside - imported
        keys = {str(x.key) for x in stored} - old - late - slow
        out["reference"] = {
            "signals": len(keys) + len(own & partners), "in_both": len(own & partners),
            "only_reference": len(keys), "only_shadow": len(own - partners),
            "imported_history": len(old) + len(inside & imported),
            "after_the_last_look": len(late), "stored_much_later": len(slow),
            "found_by_an_earlier_run": len(before),
            # Before that the operation may still store what it has found by now.
            "settled": None if now is None else now >= until + SETTLED,
        }  # fmt: skip
    return out


def _timely(signal: Any, stored_at: datetime | None) -> bool:
    return stored_at is not None and utc(stored_at) <= utc(signal.valid_until)


async def totals(store: Sessions) -> dict[str, int]:
    async with store() as session:
        return {
            table.name: int(await session.scalar(select(func.count()).select_from(table)) or 0)
            for table in (q.runs, q.signals, q.decisions, q.events)
        }


def configured() -> bool:
    return bool(os.environ.get(URL_ENV, "").strip())


__all__ = [
    "BEAT_SECONDS", "LABEL", "LEASE", "URL_ENV", "WINDOWS", "Feed", "Guards", "LeaseLost", "Meter",
    "Run", "ShadowRefused", "Sink", "Tracker", "Usage", "assert_isolated", "configured", "create",
    "database_url", "evaluate", "read_only", "totals", "usage",
]  # fmt: skip
