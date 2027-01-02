"""The shadow run against its own clock, its own guards and its own end.

Each of these failed, or had no test, when the run was reviewed a last time.
SYNTHETIC FIXTURES only, in databases made for the test.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.discovery import sql as discovery_sql
from src.solana.efficiency import detect, room, shadow
from src.solana.efficiency import shadowsql as q
from src.solana.markets import sql as market_sql
from src.solana.providerbudget import sql as budget_sql
from src.solana.signals import sql as signal_sql
from src.solana.signals.contracts import State
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc
from tests.solana.signal_support import (
    SOL,
    consensus_market,
    deep_start,
    filler,
    recorded,
    wallet,
    winners,
)
from tests.solana.test_shadow_run import (  # noqa: F401
    LAST,
    Kill,
    Rig,
    closed,
    reading,
    rig,
    rows,
    watch,
    work,
)
from tests.solana.test_wallet_analytics import _seed

NOW = datetime(2027, 1, 5, tzinfo=UTC)


class Steady:
    """What the run lives through, apart from the clock on the wall."""

    def __init__(self) -> None:
        self.seconds = 0.0

    def __call__(self) -> float:
        return self.seconds


def lives(rig: Rig, steady: Steady, seconds: float) -> None:  # noqa: F811
    rig.now += timedelta(seconds=seconds)
    steady.seconds += seconds


def as_paper(monkeypatch: pytest.MonkeyPatch, state: State = State.PAPER_SIGNAL) -> None:
    real = detect.judge

    def judge(candidate: Any, loaded: Any, now: datetime) -> Any:
        found = real(candidate, loaded, now)
        return [*found[:-1], replace(found[-1], state=state, reason="ALL")]

    monkeypatch.setattr(detect, "judge", judge)


# ------------------------------------------------------------------------- the two times


def test_the_moments_of_a_run_never_go_back_and_its_waiting_counts_no_sleep() -> None:
    wall, tick = [NOW], [0.0]
    moments = shadow.Moments(lambda: wall[0], lambda: tick[0])

    def passes(real: float, shown: float) -> datetime:
        tick[0] += real
        wall[0] += timedelta(seconds=shown)
        return moments.now()

    assert passes(10, 10) == NOW + timedelta(seconds=10) and moments.back == 0
    assert passes(5, 5.4) == NOW + timedelta(seconds=15.4)  # trimmed, not set
    before = moments.now()
    assert passes(25, -15) == before + timedelta(seconds=25)  # set back by forty
    assert moments.back == pytest.approx(40)
    assert passes(10, 10) == before + timedelta(seconds=35)
    assert passes(0, 40) == before + timedelta(seconds=35) and moments.back == 0  # and forth
    assert moments.most == pytest.approx(40)
    slept = moments.lasting()
    assert passes(0, 3_600) == before + timedelta(seconds=35 + 3_600)
    assert moments.lasting() == slept == NOW + timedelta(seconds=50)


def test_a_clock_that_is_trimmed_for_days_is_followed() -> None:
    wall, tick = [NOW], [0.0]
    moments = shadow.Moments(lambda: wall[0], lambda: tick[0])
    for _ in range(20_000):  # half a second for each half a second and a hundredth
        tick[0] += 0.51
        wall[0] += timedelta(seconds=0.5)
        moments.now()
    assert moments.now() == wall[0] and moments.most == 0


async def test_a_machine_that_slept_ends_nothing_whoever_wakes_first(rig: Rig) -> None:  # noqa: F811
    steady = Steady()
    run = rig.run(tick=steady, hours=168.0)
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None
    await run.detector.poll()  # and its rows still wait for their turn
    rig.now += timedelta(hours=6)
    assert await run.beat() is None  # the beat comes before the first look
    assert await work(run) is None and not run.tracker.pending
    lives(rig, steady, 5)
    assert await work(run) is None
    assert len(run.gaps) == 1 and run.status()["gaps"]["seconds"] > 21_000
    lives(rig, steady, 301)  # the same again, lived through without a look
    assert await run.beat() == "GUARD:NOT_LOOKING"


async def test_what_arrives_after_the_clock_was_set_back_is_found(rig: Rig) -> None:  # noqa: F811
    steady = Steady()
    run = rig.run(tick=steady)
    await run.start()
    lives(rig, steady, 60)
    assert await work(run) is None
    rig.now -= timedelta(seconds=25)
    lives(rig, steady, 1)
    key = await reading(rig, rig.now)
    assert await work(run) is None
    assert f"{detect.READING}|{key}" in {e.event for e in await rows(rig, q.events)}
    assert run.status()["clock_set_back_seconds"] == pytest.approx(25, abs=0.1)


async def test_a_clock_set_far_back_ends_the_run_and_the_next_one_looks_from_now(
    rig: Rig,  # noqa: F811
) -> None:
    steady = Steady()
    run = rig.run(tick=steady)
    await run.start()
    lives(rig, steady, 3_000)
    await work(run)
    rig.now -= timedelta(minutes=40)
    lives(rig, steady, 1)
    assert await work(run) == "GUARD:CLOCK_SET_BACK"
    await run.finish("ENDED_BY_GUARD", "GUARD:CLOCK_SET_BACK")
    async with rig.store.begin() as session:  # its last moment lies ahead of this clock
        await session.execute(update(q.lease).values(until=rig.now - timedelta(seconds=1)))
    second = rig.run(tick=steady)
    detector = await second.start()
    assert detector.mark <= rig.now
    key = await reading(rig, rig.now)
    await work(second)
    assert f"{detect.READING}|{key}" in {e.event for e in await rows(rig, q.events)}


async def test_what_came_between_the_two_clocks_is_read(rig: Rig) -> None:  # noqa: F811
    """Between a clock set back and the next start nobody looked: its rows lie before the last
    mark, which is of the clock that ran ahead."""
    steady = Steady()
    run = rig.run(tick=steady)
    await run.start()
    lives(rig, steady, 3_000)
    await reading(rig, rig.now)  # the mark moves up to what was read
    await work(run)
    rig.now -= timedelta(minutes=10)
    lives(rig, steady, 1)
    assert await work(run) == "GUARD:CLOCK_SET_BACK"
    await run.finish("ENDED_BY_GUARD", "GUARD:CLOCK_SET_BACK")
    lives(rig, steady, 120)
    key = await reading(rig, rig.now)
    lives(rig, steady, 540)  # the old clock's lease is over by now
    second = rig.run(tick=steady)
    await second.start()
    await work(second)
    assert f"{detect.READING}|{key}" in {e.event for e in await rows(rig, q.events)}


async def test_nothing_is_confirmed_before_it_was_stored(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_paper(monkeypatch)
    steady = Steady()
    run = rig.run(tick=steady)
    await run.start()
    await rig.arrive(rig.now)
    confirmed = run.sink._confirmed
    first = True

    async def back(keys: Any) -> None:  # the clock is set back by 25 s between the two
        nonlocal first
        if first:
            first = False
            (found,) = await rows(rig, q.signals)  # the commit takes until after its end
            left = (utc(found.valid_until) - rig.now).total_seconds()
            lives(rig, steady, left + 10)
            rig.now -= timedelta(seconds=25)
        await confirmed(keys)

    run.sink._confirmed = back  # type: ignore[method-assign]
    await work(run)
    (found,) = await rows(rig, q.signals)
    assert utc(found.confirmed_at) > utc(found.valid_until) > rig.now > utc(found.stored_at)
    assert not shadow._timely(found, found.confirmed_at) and found.state == str(State.EXPIRED)


# --------------------------------------------------------------------------- the guards


def reads(run: shadow.Run, *seconds: float, kind: str = "poll") -> None:
    now = time.monotonic()
    run.feed.recent.extend((now, False, x, kind, None) for x in seconds)


@pytest.mark.parametrize("kind", ["poll", "load"])
async def test_one_slow_read_ends_nothing_and_a_slow_source_does_soon(
    rig: Rig,  # noqa: F811
    kind: str,
) -> None:
    run = rig.run()
    await run.start()
    reads(run, 2.1, kind=kind)
    assert await work(run) is None  # the first read, from a cold cache
    meter = run.feed.polls if kind == "poll" else run.feed.loads
    for _ in range(20_000):  # hours without a fault
        meter.add(0.001)
    reads(run, *[2.5] * 19, kind=kind)
    assert await work(run) == "GUARD:SOURCE_SLOW"
    run.feed.recent.clear()
    reads(run, *[0.01] * 500, 29.0, 29.0, kind=kind)
    assert await work(run) is None
    reads(run, 29.0, kind=kind)  # a minute and a half at the source for three answers
    assert await work(run) == "GUARD:SOURCE_SLOW"


async def test_a_slow_source_rests_as_long_as_it_worked(rig: Rig) -> None:  # noqa: F811
    run, asked = rig.run(), 0
    detector = await run.start()

    async def slow(_: datetime) -> Any:
        nonlocal asked
        asked += 1
        await asyncio.sleep(0.2)
        return []

    run.feed.rows = slow  # type: ignore[method-assign]
    halt = asyncio.Event()
    task = asyncio.create_task(detector.run(halt, poll_seconds=0.01))
    await asyncio.sleep(1.1)
    halt.set()
    await task
    assert 2 <= asked <= 3  # one after the other it would be five


async def test_a_single_market_that_cannot_be_read_ends_no_run(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()

    async def bad(_: str) -> Any:
        raise KeyError("unreadable")

    run.feed.load = bad  # type: ignore[method-assign]
    for n in range(260):  # 21 minutes, a new row in each of them
        if n % 12 == 0:
            await reading(rig, rig.now)
        assert await work(run) is None, n
        rig.now += timedelta(seconds=5)
    assert run.detector is not None and run.detector.streak["step"] >= run.guards.faults
    assert run.detector.counts["given_up"] >= 2
    run.detector.faulty |= {"another", "a third"}  # then it is not the market
    assert await run.beat() == "GUARD:FAULTS"
    run.detector._sound("step")
    assert await run.beat() is None and not run.detector.faulty


async def test_a_store_beyond_its_size_ends_the_run(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    assert run.broken(run.status(), 999.0) is None
    assert run.broken(run.status(), 1_001.0) == "GUARD:STORE_SIZE"


async def test_the_size_of_the_store_is_asked_for_every_few_minutes(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked, size = 0, 1.0

    async def told(_: Any) -> float:
        nonlocal asked
        asked += 1
        return size

    monkeypatch.setattr(shadow, "_size", told)
    run = rig.run()
    await run.start()
    assert await work(run) is None and asked == 1
    size = 1_001.0
    for _ in range(14):
        rig.now += timedelta(seconds=20)
        assert await work(run) is None
    assert asked == 1  # within five minutes the last answer stands
    rig.now += timedelta(seconds=20)
    assert await work(run) == "GUARD:STORE_SIZE" and asked == 2


async def test_a_run_that_lost_its_lease_ends_at_once_and_writes_no_end(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    real, beats = run.beat, 0

    async def beat() -> str | None:
        nonlocal beats
        beats += 1
        if beats == 2:
            async with rig.store.begin() as session:
                await session.execute(update(q.lease).values(run_id="another"))
        return await real()

    run.beat = beat  # type: ignore[method-assign]
    told = await asyncio.wait_for(run.go(asyncio.Event(), beat_seconds=0.01), 20)
    assert told == "FAILED:LEASE_LOST" and beats == 2
    (row,) = await rows(rig, q.runs)
    assert row.state == "RUNNING"  # the one that holds it says what became of this one


# ----------------------------------------------------------------- what is written, and when


async def test_a_beat_that_fails_keeps_its_events_for_the_next(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    real = shadow._size

    async def broken(_: Any) -> float:  # after the events, before the commit
        raise ConnectionError("gone")

    monkeypatch.setattr(shadow, "_size", broken)
    with pytest.raises(ConnectionError):
        await work(run)
    assert await rows(rig, q.events) == [] and run.tracker.handled
    monkeypatch.setattr(shadow, "_size", real)
    await work(run)
    assert await rows(rig, q.events) and not run.tracker.handled


async def test_a_store_that_is_away_is_no_gap_at_the_source(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    await work(run)
    good = run.sink.end_overdue

    async def away(*_: Any) -> int:
        raise ConnectionError("store")

    run.sink.end_overdue = away  # type: ignore[method-assign]
    assert run.detector is not None
    for _ in range(4):
        rig.now += timedelta(seconds=20)
        await run.detector.poll()
        with pytest.raises(ConnectionError):
            await run.beat()
    run.sink.end_overdue = good  # type: ignore[method-assign]
    assert await work(run) is None and run.gaps == []


async def test_the_end_writes_what_it_says_was_looked_at(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None
    await run.detector.poll()
    while run.detector.queue:
        await run.detector.step()
    await run.finish("STOPPED", "ASKED")  # every beat since then has failed
    assert {e.state for e in await rows(rig, q.events)} == {"HANDLED"}


async def test_the_moment_of_sight_is_the_end_of_the_read(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    good, done = run.feed.load, list[datetime]()

    async def slow(mint: str) -> Any:
        found = await good(mint)
        rig.now += timedelta(seconds=7)
        done.append(rig.now)
        return found

    run.feed.load = slow  # type: ignore[method-assign]
    await work(run)
    (found,) = await rows(rig, q.signals)
    assert utc(found.seen_at) >= done[0] > utc(found.started_at) + timedelta(seconds=6)


async def test_a_stamp_from_a_clock_ahead_hides_nothing_that_comes(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    await reading(rig, rig.now + timedelta(hours=1))
    await work(run)
    assert run.detector is not None and run.detector.mark <= rig.now
    rig.now += timedelta(seconds=10)
    key = await reading(rig, rig.now)
    await work(run)
    assert f"{detect.READING}|{key}" in {e.event for e in await rows(rig, q.events)}


async def test_what_the_detector_still_holds_is_ended_by_it(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    assert run.detector is not None
    held = list(run.detector.waiting)
    assert held
    rig.now += timedelta(hours=1)
    assert await run.sink.end_overdue(held) == 0
    assert await run.sink.end_overdue(()) == len(held)


async def test_an_end_noticed_while_storing_is_stamped_when_it_was_noticed(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_paper(monkeypatch)
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    confirmed, first = run.sink._confirmed, [True]

    async def slow(keys: Any) -> None:
        if first.pop() if first else False:
            rig.now += timedelta(minutes=20)  # so long the commit took
        await confirmed(keys)

    run.sink._confirmed = slow  # type: ignore[method-assign]
    await work(run)
    (found,) = await rows(rig, q.signals)
    last = max(await rows(rig, q.decisions), key=lambda d: d.seq)
    assert last.state == str(State.EXPIRED) and str(last.reason).startswith(detect.OVER)
    assert utc(found.valid_until) < utc(last.decided_at) <= utc(last.stored_at)


async def test_a_decision_stored_too_late_is_none_in_time(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_paper(monkeypatch)
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    (found,) = await rows(rig, q.signals)
    late = utc(found.valid_until) + timedelta(seconds=1)
    async with rig.store.begin() as session:
        await session.execute(update(q.decisions).values(confirmed_at=late))
    signals = (await closed(rig, run))["signals"]
    assert (signals["found_in_time"], signals["decided"], signals["paper_signals"]) == (1, 1, 1)
    assert (signals["decided_in_time"], signals["paper_signals_in_time"]) == (0, 0)


# ------------------------------------------------------------------------ what goes on


async def test_who_waits_no_longer_leaves_nothing_running() -> None:
    begun, ended = asyncio.Event(), asyncio.Event()

    async def read() -> None:
        begun.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    task = asyncio.create_task(shadow.within(read(), 60))
    await begun.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(ended.wait(), 1)


async def test_an_evaluation_opens_every_store_for_reading_alone(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = rig.run()
    await run.start()
    await work(run)
    await closed(rig, run)
    opened: list[tuple[Any, float]] = []
    real: Callable[..., Any] = shadow.read_only

    def spy(source: Any, seconds: float = shadow.READ_LIMIT_SECONDS) -> Any:
        opened.append((source, seconds))
        return real(source, seconds)

    monkeypatch.setattr(shadow, "read_only", spy)
    await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert [s for s, _ in opened] == [rig.store, rig.source]
    assert all(seconds == shadow.EVALUATE_SECONDS for _, seconds in opened)
    async with real(rig.source, 120)() as session:
        if session.get_bind().dialect.name == "postgresql":
            assert (await session.scalar(select(func.current_setting("statement_timeout")))) in (
                "2min", "120s",
            )  # fmt: skip
            with pytest.raises(Exception, match="read-only"):
                await session.execute(insert(t.trades).values(consensus_market()[0]))


# --------------------------------------------------------------- what the sixth review found


def reference(tmp_path: Any, **values: Any) -> Any:
    """The store of the operation with one signal."""
    o = shadow.operation.signals
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'operation.db'}",
        execution_options={"schema_translate_map": {o.schema: None}},
    )

    async def made() -> Any:
        async with engine.begin() as connection:
            await connection.run_sync(lambda c: o.create(c))
            await connection.execute(
                insert(o).values(
                    variant="x", rules_version="x", venue="x", episode="x",
                    document={}, is_fixture=False, **{"trigger": "x", **values},
                )
            )  # fmt: skip
        return async_sessionmaker(engine)

    return made()


async def test_what_an_earlier_run_found_is_not_missed_by_this_one(
    rig: Rig,  # noqa: F811
    tmp_path: Any,
) -> None:
    first = rig.run()
    await first.start()
    await rig.arrive(rig.now)
    await work(first)
    (own,) = await rows(rig, q.signals)
    await first.finish("STOPPED", "ASKED")
    rig.now += timedelta(seconds=5)
    second = rig.run()
    await second.start()
    await work(second)
    assert second.began is not None
    at = second.began + timedelta(seconds=30)  # an older trade moved it into this run
    stored = await reference(
        tmp_path, key=own.key, strategy=own.strategy, mint=own.mint, signal_at=own.signal_at,
        available_at=at, recorded_at=at,
    )  # fmt: skip
    await closed(rig, second)
    told = (await shadow.evaluate(rig.store, rig.source, stored, second.run_id, 1))["reference"]
    assert (told["only_reference"], told["signals"], told["found_by_an_earlier_run"]) == (0, 0, 1)
    # What only a later run found, the earlier one did miss.
    async with rig.store.begin() as session:
        await session.execute(
            update(q.signals).values(stored_at=at + timedelta(hours=3), run_id=first.run_id)
        )
    told = (await shadow.evaluate(rig.store, rig.source, stored, second.run_id, 1))["reference"]
    assert (told["only_reference"], told["found_by_an_earlier_run"]) == (1, 0)


@pytest.mark.parametrize(("minutes", "missed"), [(29, True), (31, False), (20 * 60, False)])
async def test_a_signal_that_was_none_while_the_run_lived_was_not_missed(
    rig: Rig,  # noqa: F811
    tmp_path: Any,
    minutes: int,
    missed: bool,
) -> None:
    """The history of a wallet, read long after, made one of an old trade. The operation dates
    it by its trades, which were all there, but stored it only then."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    (own,) = await rows(rig, q.signals)
    at = utc(own.received_at)
    stored = await reference(
        tmp_path, key="arisen", strategy="A", mint=own.mint, signal_at=own.signal_at,
        available_at=at, recorded_at=at + timedelta(minutes=minutes),
    )  # fmt: skip
    await closed(rig, run)
    told = (await shadow.evaluate(rig.store, rig.source, stored, run.run_id, 1))["reference"]
    assert (told["only_reference"], told["stored_much_later"]) == (int(missed), int(not missed))


@pytest.mark.parametrize("whose", ["own", "earlier"])
@pytest.mark.parametrize("decided", [False, True])
async def test_an_end_says_who_looked(rig: Rig, whose: str, decided: bool) -> None:  # noqa: F811
    """A signal the run held to its end, and one that was over before anybody came back."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    assert run.detector is not None and run.detector.waiting
    (signal,) = await rows(rig, q.signals)
    if not decided:  # its market could not be read since it was stored
        async with rig.store.begin() as session:
            await session.execute(delete(q.decisions))
        for held in run.detector.waiting.values():
            held.decisions.clear()
    if whose == "earlier":
        await run.finish("STOPPED", "ASKED")
    rig.now = utc(signal.valid_until) + timedelta(minutes=5)
    if whose == "earlier":
        await rig.run().start()
    else:
        await run.detector.expire()
        await run.beat()
    last = (await rows(rig, q.decisions))[-1]
    assert last.state == "EXPIRED"
    why = shadow.AWAY if whose == "earlier" else "VALIDITY_ENDED" if decided else shadow.UNDECIDED
    assert str(last.reason).split(";")[0] == why


@pytest.mark.parametrize("behind", [1.0, -1.0])
async def test_a_signal_of_a_clock_ahead_is_decided_when_its_moment_has_come(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    behind: float,
) -> None:
    real = detect.judge

    def judge(candidate: Any, loaded: Any, now: datetime) -> Any:
        found = real(candidate, loaded, now)
        return [*found[:-1], *(replace(x, state=State.PAPER_SIGNAL) for x in found[-1:])]

    monkeypatch.setattr(detect, "judge", judge)
    event = LAST - timedelta(seconds=120)
    rig.now = event - timedelta(seconds=behind)
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    async with rig.source.begin() as session:
        await session.execute(delete(t.trades).where(t.trades.c.event_time > event))
    await work(run)
    assert run.detector is not None
    assert bool(await rows(rig, q.decisions)) == (behind < 0)
    for _ in range(4):  # no further row comes
        rig.now += timedelta(seconds=1)
        await run.detector.expire()
        await work(run)
    (one,) = await rows(rig, q.decisions)
    assert one.state == str(State.PAPER_SIGNAL) and not run.detector.asked
    (found,) = await rows(rig, q.signals)
    assert utc(one.confirmed_at) <= utc(found.valid_until)


async def test_one_that_cannot_be_decided_has_one_turn_of_its_own(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(detect, "judge", lambda *_: [])
    event = LAST - timedelta(seconds=120)
    rig.now = event - timedelta(seconds=1)
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    async with rig.source.begin() as session:
        await session.execute(delete(t.trades).where(t.trades.c.event_time > event))
    await work(run)
    assert run.detector is not None
    before = run.detector.counts["markets"]
    for _ in range(5):
        rig.now += timedelta(seconds=1)
        await run.detector.expire()
        await work(run)
    assert run.detector.counts["markets"] == before + 1


async def test_a_signal_proven_in_time_is_not_ended_by_a_later_look(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_paper(monkeypatch)
    run = rig.run()
    await run.start()
    await watch(rig, run, LAST + timedelta(seconds=470))  # ten seconds before its end
    await rig.arrive(rig.now)
    good, broken = run.sink.update, True

    async def blips(detection: Any) -> bool:
        if broken:
            raise ConnectionError("away")
        return await good(detection)

    run.sink.update = blips  # type: ignore[method-assign]
    await work(run)  # stored and confirmed, but the second write fails
    (found,) = await rows(rig, q.signals)
    assert found.confirmed_at is not None and utc(found.confirmed_at) <= utc(found.valid_until)
    rig.now, broken = utc(found.valid_until) + timedelta(seconds=5), False
    await work(run)
    (found,), (one,) = await rows(rig, q.signals), await rows(rig, q.decisions)
    assert found.state == one.state == str(State.PAPER_SIGNAL)
    told = (await closed(rig, run))["signals"]
    assert told["paper_signals_in_time"] == 1
    assert told["by_state"] == {str(State.PAPER_SIGNAL): 1}


async def test_an_end_between_two_looks_at_the_clock_ends_no_signal_in_time(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_paper(monkeypatch)
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    put = run.sink.put

    async def then_over(detection: Any) -> bool:
        found = await put(detection)
        rig.now = detection.valid_until + timedelta(seconds=1)
        return found

    run.sink.put = then_over  # type: ignore[method-assign]
    await work(run)
    (one,) = await rows(rig, q.decisions)
    assert one.state == str(State.PAPER_SIGNAL)
    assert run.detector is not None and not run.detector.counts["expired_while_stored"]


@pytest.mark.parametrize("readable", [False, True])
@pytest.mark.parametrize("seconds", [200, 290])
async def test_a_store_that_is_away_gives_up_no_market_that_was_read(
    rig: Rig,  # noqa: F811
    seconds: int,
    readable: bool,
) -> None:
    """Also one that still answers a question but takes nothing."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None
    good = run.sink.store

    class Away:
        def begin(self) -> Any:
            raise ConnectionError("store")

        def __call__(self) -> Any:
            if readable:
                return good()
            raise ConnectionError("store")

    run.sink.store = Away()  # type: ignore[assignment]
    for _ in range(seconds // 5):
        await run.detector.poll()
        while run.detector.queue:
            await run.detector.step()
        rig.now += timedelta(seconds=5)
    assert not await rows(rig, q.signals) and not run.feed.loads.failed
    run.sink.store = good
    for _ in range(12):
        assert await work(run) is None
        rig.now += timedelta(seconds=5)
    assert await rows(rig, q.signals) and not run.detector.counts["given_up"]
    assert {e.state for e in await rows(rig, q.events)} == {"HANDLED"}


async def test_a_market_the_store_refuses_is_given_up_while_the_store_is_there(
    rig: Rig,  # noqa: F811
) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None

    async def refuses(_: Any) -> bool:
        raise ValueError("refused")

    run.sink.put = refuses  # type: ignore[method-assign]
    for _ in range(60):
        await run.detector.poll()
        while run.detector.queue:
            await run.detector.step()
        rig.now += timedelta(seconds=5)
    assert run.detector.counts["given_up"] == 1


async def test_a_store_away_ends_the_run_by_time_and_not_by_the_number_of_beats(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = rig.run(guards=shadow.Guards(faults=3, waiting_seconds=0.4), end_seconds=0.1)
    beats = 0

    async def away() -> Any:
        nonlocal beats
        beats += 1
        raise ConnectionError("store")

    monkeypatch.setattr(run, "beat", away)
    monkeypatch.setattr(run, "guarded", lambda: None)
    began = time.monotonic()
    ended = await asyncio.wait_for(run.go(asyncio.Event(), beat_seconds=0.01), 5)
    assert ended.startswith("ENDED_BY_GUARD:GUARD:STORE_AWAY")
    assert beats > 3 and time.monotonic() - began >= 0.4


async def test_a_source_that_cannot_be_held_to_reading_is_not_read(rig: Rig) -> None:  # noqa: F811
    async with rig.source() as session:
        bind = session.get_bind()
        if bind.dialect.name != "postgresql":
            pytest.skip("only PostgreSQL has a transaction that is read only")
    engine = create_async_engine(
        bind.engine.url.render_as_string(hide_password=False), isolation_level="AUTOCOMMIT"
    )
    with pytest.raises(shadow.ShadowRefused, match="NOT_READ_ONLY"):
        async with shadow.read_only(async_sessionmaker(engine))() as session:
            pytest.fail("it was opened")
    await engine.dispose()
    async with shadow.read_only(rig.source)() as session:
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"


# ------------------------------------------------------------ what is decided, and what was late


@pytest.mark.parametrize("first", [State.PAPER_SIGNAL, State.REJECTED])
async def test_what_is_decided_stays_so_though_the_store_failed_right_after(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    first: State,
) -> None:
    """The decision is stored and the next word to the store fails: the market is read again,
    and by then a row that came late says something else."""
    real, state = detect.judge, [first]

    def judge(candidate: Any, loaded: Any, now: datetime) -> Any:
        found = real(candidate, loaded, now)
        return [*found[:-1], replace(found[-1], state=state[0], reason=str(state[0]))]

    monkeypatch.setattr(detect, "judge", judge)
    run = rig.run()
    detector = await run.start()
    await rig.arrive(rig.now)
    confirmed, tries = run.sink._confirmed, [0]

    async def blip(keys: Any) -> None:
        tries[0] += 1
        # A rejection fails where its storing is seen, a signal where it is confirmed again.
        if tries[0] == (1 if first is State.REJECTED else 2):
            raise ConnectionError("once")
        await confirmed(keys)

    run.sink._confirmed = blip  # type: ignore[method-assign]
    await detector.poll()
    await detector.step()
    assert detector.failed
    state[0] = State.WAITING_FOR_EVIDENCE if first is State.REJECTED else State.REJECTED
    rig.now += timedelta(seconds=2)
    await work(run)
    await watch(rig, run, rig.now + timedelta(minutes=20))
    (signal,) = await rows(rig, q.signals)
    assert [d.state for d in await rows(rig, q.decisions)] == [str(first)] == [signal.state]
    told = (await closed(rig, run))["signals"]
    assert (told["decided"], told["decided_in_time"], told["never_decided"]) == (1, 1, 0)


async def test_a_look_during_a_beat_is_written_with_the_gap_before_it(
    rig: Rig,  # noqa: F811
) -> None:
    run = rig.run()
    await run.start()
    detector, real = run.detector, run.sink.end_overdue
    assert detector is not None
    await detector.poll()
    assert await run.beat() is None
    rig.now += timedelta(minutes=70)

    async def slow(*args: Any) -> int:
        await detector.poll()  # the detector goes on while the beat waits for the store
        return await real(*args)

    run.sink.end_overdue = slow  # type: ignore[method-assign]
    await run.beat()  # and then the process is killed
    told = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert (told["state"], told["watched"]["gaps"]) == ("NOT_RUN", 1)


async def test_an_end_writes_the_gap_before_its_last_look(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    assert run.detector is not None
    await run.detector.poll()
    rig.now += timedelta(minutes=30)
    await run.detector.poll()
    await run.finish("STOPPED", "ASKED")
    (row,) = await rows(rig, q.runs)
    assert len(row.status["gaps"]["times"]) == 1


async def test_a_relation_the_source_dropped_hides_no_signal(rig: Rig) -> None:  # noqa: F811
    """Dropped between two looks of the same minute, and no later trade asks again."""
    steps = [*deep_start(-7_300), *filler(-7_000, 0),
             *((wallet(n), "BUY", SOL, 20.0 + 10 * n) for n in (1, 2, 3))]  # fmt: skip
    trades = [{**r, "imported_at": r["event_time"]} for r in recorded(steps)]
    rig.now = trades[-1]["event_time"] - timedelta(seconds=40)
    run = rig.run()
    await run.start()
    hints = t.relation_hints
    async with rig.source.begin() as session:
        await session.execute(
            insert(hints).values(
                hint_key="h", kind="SAME_SLOT_BUYS", category="STATISTICAL",
                members=sorted([wallet(1), wallet(2)]), member_count=2, strength=3, evidence={},
                counter="", first_seen_at=rig.now - timedelta(hours=5),
                last_seen_at=rig.now - timedelta(hours=1), current=True, rules_version="x",
                is_fixture=True,
            )
        )  # fmt: skip
    await _seed(rig.source, trades)
    stamp = update(t.trades).values(imported_at=rig.now)
    async with rig.source.begin() as session:
        await session.execute(stamp.where(t.trades.c.event_time <= rig.now))
        late = t.trades.c.event_time > rig.now
        held = [dict(x._mapping) for x in await session.execute(select(t.trades).where(late))]
        await session.execute(delete(t.trades).where(late))
    await work(run)
    async with rig.source.begin() as session:
        await session.execute(update(hints).values(current=False))
    await watch(rig, run, trades[-1]["event_time"] + timedelta(seconds=1))
    async with rig.source.begin() as session:
        now = {"imported_at": rig.now, "known_at": rig.now}
        await session.execute(insert(t.trades), [{**x, **now} for x in held])
    await work(run)
    assert "B" in {x.strategy for x in await rows(rig, q.signals)}


async def test_a_signal_its_trade_only_became_later_was_not_found_slowly(
    rig: Rig,  # noqa: F811
) -> None:
    run = rig.run()
    await run.start()
    await _seed(rig.source, [*consensus_market(), *winners(1, 2, 3, 4)])
    mint, trades = consensus_market()[0]["mint"], t.trades.c
    async with rig.source.begin() as session:
        await session.execute(update(t.trades).values(imported_at=rig.now))
        fresh = trades.event_time > LAST - timedelta(minutes=5)
        await session.execute(update(t.trades).where(fresh).values(known_at=rig.now))
        others = await session.execute(select(t.trades).where(trades.mint != mint))
        history = [dict(x._mapping) for x in others]
        await session.execute(delete(t.trades).where(trades.mint != mint))
    await work(run)
    found = {x.key for x in await rows(rig, q.signals)}
    await watch(rig, run, rig.now + timedelta(minutes=10))
    async with rig.source.begin() as session:  # what these wallets did days ago comes now
        late = {"imported_at": rig.now, "known_at": rig.now}
        await session.execute(insert(t.trades), [{**x, **late} for x in history])
    await reading(rig, rig.now)
    await work(run)
    later = {x.key for x in await rows(rig, q.signals)} - found
    told = await closed(rig, run)
    assert found and later
    assert told["signals"]["arisen_later"] == len(later)
    assert told["signals"]["found"] == len(found) == told["signals"]["found_in_time"]
    assert told["seconds"]["receipt_to_read"]["max"] == 0.0  # not ten minutes


@pytest.mark.parametrize("seconds", [30, 330])
async def test_a_row_of_a_clock_that_was_ahead_has_no_latency(
    rig: Rig,  # noqa: F811
    seconds: int,
) -> None:
    """Written while nobody ran, by a clock set back before the next run. That run reads it
    before its stamp: nobody knows when it came, and nothing is in time."""
    first = rig.run()
    await first.start()
    await work(first)
    await first.finish("STOPPED", "ASKED")
    end = rig.now
    rig.now += timedelta(minutes=8)
    shift = rig.now - LAST - timedelta(seconds=5)
    await _seed(
        rig.source, [{**r, "event_time": r["event_time"] + shift} for r in consensus_market()]
    )
    async with rig.source.begin() as session:
        await session.execute(update(t.trades).values(imported_at=rig.now, known_at=rig.now))
    rig.now += timedelta(minutes=1, seconds=30) - timedelta(minutes=11)
    with pytest.raises(shadow.ShadowRefused, match="CLOCK_BEHIND_LEASE"):
        await rig.run().start()
    rig.now = end + timedelta(seconds=seconds)
    second = rig.run()
    await second.start()
    await work(second)
    told = await closed(rig, second)
    assert told["signals"]["of_another_clock"] == 1
    assert told["signals"]["found"] == told["signals"]["found_in_time"] == 0
    assert told["events"]["of_another_clock"] == told["events"]["noted"] > 0
    assert told["events"]["lost"] == 0
    assert all(x["p50"] is None or x["p50"] >= 0 for x in told["seconds"].values())


@pytest.mark.parametrize("written", [0.2, 1.0])
async def test_a_trade_written_after_the_end_of_the_window_was_gone_through(
    rig: Rig,  # noqa: F811
    written: float,
) -> None:
    """Received half a second before the end, and made a signal ten minutes later: whether its
    row came before or after the end says nothing about that."""
    got = LAST + timedelta(seconds=1)
    rig.now = got + timedelta(seconds=0.5) - timedelta(hours=1)
    async with rig.store.begin() as session:
        await session.execute(update(q.lease).values(until=rig.now - timedelta(hours=1)))
    run = rig.run(hours=3.0)
    await run.start()
    await watch(rig, run, got - timedelta(seconds=0.1))
    await _seed(rig.source, [*consensus_market(), *winners(1, 2, 3, 4)])
    mint, trades = consensus_market()[0]["mint"], t.trades.c
    async with rig.source.begin() as session:
        stamp = got + timedelta(seconds=written)
        await session.execute(update(t.trades).values(imported_at=stamp))
        fresh = trades.event_time > LAST - timedelta(minutes=5)
        await session.execute(update(t.trades).where(fresh).values(known_at=got))
        others = await session.execute(select(t.trades).where(trades.mint != mint))
        history = [dict(x._mapping) for x in others]
        await session.execute(delete(t.trades).where(trades.mint != mint))
    rig.now = got + timedelta(seconds=2)
    await work(run)
    found = {x.key for x in await rows(rig, q.signals)}
    await watch(rig, run, rig.now + timedelta(minutes=10))
    async with rig.source.begin() as session:
        late = {"imported_at": rig.now, "known_at": rig.now}
        await session.execute(insert(t.trades), [{**x, **late} for x in history])
    await reading(rig, rig.now)
    await work(run)
    later = {x.key for x in await rows(rig, q.signals)} - found
    await watch(rig, run, rig.now + timedelta(minutes=10))
    told = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert found and later
    assert told["signals"]["found"] == len(found)
    assert told["signals"]["arisen_later"] == len(later)
    assert told["seconds"]["receipt_to_read"]["max"] < 5


async def test_one_market_that_runs_into_the_limit_is_no_slow_source(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def at_once(part: Any, _: float) -> Any:
        return await part

    async def limit(_: Any, __: str) -> Any:
        rig.now += timedelta(seconds=30)
        raise TimeoutError("canceling statement due to statement timeout")

    monkeypatch.setattr(shadow, "time", SimpleNamespace(monotonic=rig.tick))
    monkeypatch.setattr(shadow, "within", at_once)
    run = rig.run()
    detector = await run.start()
    await rig.arrive(rig.now)
    monkeypatch.setattr(detect.DatabaseFeed, "load", limit)
    for _ in range(60):
        assert await work(run) is None
        rig.now += timedelta(seconds=5)
    assert detector.counts["given_up"] == 1 and run.feed.loads.failed >= 3
    now = rig.tick()
    run.feed.recent.extend((now, True, 30.0, "load", mint) for mint in ("one", "two", "three"))
    assert await run.beat() == "GUARD:SOURCE_SLOW"  # then it is the source


async def test_what_is_open_is_asked_for_once_and_a_detector_that_ends_names_why(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = rig.run()
    known, asked = shadow.Sink.known, [0]

    async def once(sink: Any) -> Any:
        asked[0] += 1
        if asked[0] == 2:
            raise ConnectionError("away for a moment")
        return await known(sink)

    monkeypatch.setattr(shadow.Sink, "known", once)
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)
    assert await run.go(stop, beat_seconds=0.02) == "STOPPED:ASKED" and asked == [1]
    monkeypatch.setattr(shadow.Sink, "known", known)

    async def broken(*_: Any, **__: Any) -> None:
        raise ZeroDivisionError

    rig.now += timedelta(seconds=5)
    other = rig.run()
    detector = await other.start()
    detector.run = broken  # type: ignore[method-assign]

    async def started() -> Any:
        return detector

    other.start = started  # type: ignore[method-assign]
    assert await other.go(asyncio.Event(), beat_seconds=0.02) == "FAILED:DETECTOR_ENDED"
    assert detector.counts["ended:ZeroDivisionError"] == 1


async def test_a_paper_signal_confirmed_too_late_is_ended_after_a_crash(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Killed after it was seen to be stored, too late, and before its end was written."""
    as_paper(monkeypatch)
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    confirmed = run.sink._confirmed

    async def slow(keys: Any) -> None:
        rig.now += timedelta(minutes=20)
        await confirmed(keys)

    async def dies(_: Any) -> bool:
        raise Kill

    run.sink._confirmed = slow  # type: ignore[method-assign]
    run.sink.update = dies  # type: ignore[method-assign]
    assert run.detector is not None
    await run.detector.poll()
    with pytest.raises(Kill):
        await run.detector.step()
    (found,) = await rows(rig, q.signals)
    assert found.state == str(State.PAPER_SIGNAL) and found.confirmed_at is not None
    assert utc(found.confirmed_at) > utc(found.valid_until)
    rig.now += timedelta(minutes=2)
    again = rig.run()
    await again.start()
    assert again.detector is not None
    for _ in range(3):
        await again.detector.expire()
        await work(again)
        rig.now += timedelta(seconds=60)
    (found,) = await rows(rig, q.signals)
    states = [d.state for d in sorted(await rows(rig, q.decisions), key=lambda d: d.seq)]
    assert found.state == str(State.EXPIRED)
    assert states == [str(State.PAPER_SIGNAL), str(State.EXPIRED)]


async def test_a_busy_market_with_an_open_signal_leaves_the_others_their_turn() -> None:
    loads: list[str] = []

    class Busy:
        number = 0

        async def changes(self, _: datetime) -> tuple[list[detect.Change], datetime]:
            self.number += 1  # A has news at every look, B and C had it once
            news = [detect.Change("A", frozenset(range(self.number)))]
            return [*news, *(detect.Change(m, frozenset({1})) for m in "BC")], NOW

        async def load(self, mint: str) -> Any:
            loads.append(mint)
            return detect.sources.Loaded({}, {}, {}, None, {}, set())  # type: ignore[arg-type]

    one = detect.Detector(Busy(), detect.MemorySink(), NOW, lambda: NOW)
    candidate = SimpleNamespace(mint="A", strategy="D", signal_at=NOW, available_at=NOW)
    one.waiting["k"] = SimpleNamespace(candidate=candidate)  # type: ignore[assignment]

    async def nothing(*_: Any) -> None:
        return None

    one._again = nothing  # type: ignore[method-assign]
    for _ in range(6):
        await one.poll()
        await one.step()
    assert loads == ["A", "A", "B", "A", "C", "A"]  # first, and never twice past another


@pytest.mark.parametrize("side", ["shadow", "operation"])
@pytest.mark.parametrize("minutes", [10, 20])
async def test_a_miss_counts_the_same_on_both_sides(
    rig: Rig,  # noqa: F811
    tmp_path: Any,
    minutes: int,
    side: str,
) -> None:
    """The signal's own trade came live, an older one it reads was imported later. Whoever
    alone has it, it is a difference and no imported history."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    (own,) = await rows(rig, q.signals)
    at = utc(own.signal_at) + timedelta(minutes=minutes)
    async with rig.store.begin() as session:
        if side == "shadow":
            moved = {**own.candidate, "available_at": at.isoformat()}
            await session.execute(update(q.signals).values(candidate=moved))
        else:
            await session.execute(delete(q.signals))
            await session.execute(delete(q.decisions))
    found = await reference(
        tmp_path, key=own.key if side == "operation" else "another", strategy="D", mint=own.mint,
        trigger=own.candidate["trigger"], signal_at=own.signal_at, recorded_at=at,
        available_at=at if side == "operation" else at - timedelta(days=9),
    )  # fmt: skip
    await closed(rig, run)
    told = (await shadow.evaluate(rig.store, rig.source, found, run.run_id, 1))["reference"]
    assert told["imported_history"] == 0
    assert (told["only_reference"], told["only_shadow"]) == (
        (1, 0) if side == "operation" else (0, 1)
    )


@pytest.mark.parametrize("markets", [2, shadow.MARKETS])
async def test_few_unreadable_markets_are_no_failing_source(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    markets: int,
) -> None:
    """They go on trading and are read in vain again and again, beside slow looks."""
    for module in (shadow, detect):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=rig.tick))
    run = rig.run()
    detector = await run.start()
    looks = 0

    async def changed(self: Any, since: datetime) -> list[tuple[str, datetime, tuple[str, str]]]:
        nonlocal looks
        looks += 1
        rig.now += timedelta(seconds=1.9)
        return [(f"m{n}", rig.now, (f"s{looks}", "0")) for n in range(markets)]

    async def unreadable(self: Any, mint: str) -> None:
        raise ValueError("unreadable")

    monkeypatch.setattr(detect.DatabaseFeed, "rows", changed)
    monkeypatch.setattr(detect.DatabaseFeed, "load", unreadable)
    began = beaten = rig.now
    told = None
    while told is None and rig.now - began < timedelta(minutes=12):
        at = rig.now
        await detector.poll()
        while detector.queue:
            await detector.step()
        rig.now += (rig.now - at) + timedelta(seconds=0.1)
        if rig.now - beaten > timedelta(seconds=5):
            beaten, told = rig.now, await run.beat()
    assert detector.counts["given_up"] or told
    assert told is None if markets < shadow.MARKETS else str(told).startswith("GUARD:")


async def test_a_try_that_hung_for_minutes_is_not_the_last(rig: Rig) -> None:  # noqa: F811
    """The store hangs for longer than a market is tried, fails, and answers again."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None
    good, first = run.sink.store, [True]

    class Hangs:
        def begin(self) -> Any:
            if first:
                first.clear()
                rig.now += detect.GIVE_UP + timedelta(seconds=10)
                raise ConnectionError("closed by the server")
            return good.begin()

        def __call__(self) -> Any:
            return good()

    run.sink.store = Hangs()  # type: ignore[assignment]
    for _ in range(3):
        await work(run)
        rig.now += timedelta(seconds=2)
    assert not first and not run.detector.counts["given_up"]
    assert await rows(rig, q.signals)


@pytest.mark.parametrize("back", [40, 100, 200])
async def test_a_lease_given_back_is_held_by_nobody(rig: Rig, back: int) -> None:  # noqa: F811
    """The run ended properly, by a clock that was set back since."""
    run = rig.run()
    await run.start()
    await run.finish("STOPPED", "ASKED")
    rig.now -= timedelta(seconds=back)
    async with rig.store.begin() as session:
        ahead = rig.now + timedelta(seconds=back)
        await session.execute(update(q.lease).values(run_id=None, until=ahead))
    with pytest.raises(shadow.ShadowRefused, match="CLOCK_BEHIND_LEASE"):
        await rig.run().start()


def test_a_share_that_hangs_is_unknown_and_holds_nobody_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = {name: tmp_path for name in room.REQUIRED}
    for name in room.CLUSTERS:
        paths[name] = tmp_path / name
        paths[name].mkdir()
        (paths[name] / "PG_VERSION").write_text("17")
    paths["backup"] = tmp_path / "share"
    paths["backup"].mkdir()
    (paths["backup"] / room.SETTINGS).write_text('{"reserve_bytes": 7e13}')
    fine = room.look(paths)
    assert all(p.problem is None for p in fine.places) and fine.reserve.at_least == 7 * 10**13
    assert [p.name for p in fine.places] == list(paths)
    back, real = threading.Event(), room.measure
    asked: list[str] = []

    def hangs(name: str, path: Path) -> room.Place:
        if name == "backup":
            asked.append(name)
            back.wait(30)
        return real(name, path)

    monkeypatch.setattr(room, "measure", hangs)
    began = time.monotonic()
    for _ in range(3):
        found = room.look(paths, 0.2)
        assert found.short(0) == "ROOM_UNKNOWN:backup"
    assert time.monotonic() - began < 2 and asked == ["backup"]  # no thread for each look
    told = {p.name: p.problem for p in found.places}
    assert told.pop("backup") == "NO_ANSWER" and set(told.values()) == {None}
    back.set()
    room._asking["backup", paths["backup"]].join(5)
    assert room.look(paths).reserve.at_least == 7 * 10**13  # there again, and known again


class Away:
    """A store that does not answer."""

    def begin(self) -> Any:
        raise ConnectionError("away")

    def __call__(self) -> Any:
        raise ConnectionError("away")


async def test_an_outage_ends_with_what_could_not_be_ended(rig: Rig) -> None:  # noqa: F811
    """The signal whose end failed is judged to its end by a turn of its market instead. What
    failed is over then, and one short fault later on is the first one again."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    found = run.detector
    assert found is not None and run.sink is not None
    key = next(iter(found.waiting))
    for other in [k for k in found.waiting if k != key]:
        del found.waiting[other]
    kept = found.waiting[key]
    await watch(rig, run, kept.valid_until - timedelta(seconds=2))
    good, run.sink.store = run.sink.store, Away()  # type: ignore[assignment]
    await reading(rig, rig.now)
    for turn in range(300):
        await found.expire()
        await found.poll()
        if turn > 60 and found.queue:
            run.sink.store = good  # back in the middle of a turn
        while found.queue:
            await found.step()
        rig.now += timedelta(milliseconds=500)
        if run.sink.store is good:
            break
    assert not found.waiting and found.streak["end"] >= run.guards.faults
    await watch(rig, run, rig.now + timedelta(minutes=30))
    assert found.streak["end"] == 0 and "end" not in found.failing
    found.waiting[key] = kept
    run.sink.store = Away()  # type: ignore[assignment]
    await found.expire()
    assert found.streak["end"] == 1 and run.guarded() is None


async def test_a_row_of_during_the_last_look_is_open_and_not_lost(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Committed just after the query, within the time a row may take, and the answer took 30 s."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    assert run.began is not None and run.detector is not None
    await watch(rig, run, run.began + timedelta(hours=1, seconds=-5))
    real = detect.DatabaseFeed.rows

    async def slow(self: Any, since: datetime) -> Any:
        found = await real(self, since)
        await reading(rig, rig.now - timedelta(seconds=96))
        rig.now += timedelta(seconds=30)
        return found

    monkeypatch.setattr(detect.DatabaseFeed, "rows", slow)
    await run.detector.poll()
    await run.beat()
    await run.finish("FINISHED", None)
    told = (await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1))["events"]
    assert (told["lost"], told["open_at_the_end"], told["complete"]) == (0, 1, None)


@pytest.mark.parametrize("waits", [1, 40])
@pytest.mark.parametrize("later", [10, 52, 300])
async def test_a_clock_set_back_while_no_run_lived_leaves_a_named_time(
    rig: Rig,  # noqa: F811
    later: int,
    waits: int,
) -> None:
    """Also when the first start comes long after it: what was written until then carries
    stamps from before that refusal."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)  # killed here: it cannot know what the clock does next
    rig.now -= timedelta(hours=1)
    unseen = [await reading(rig, rig.now + timedelta(seconds=5))]
    rig.now += timedelta(minutes=waits)
    for _ in range(2):  # asked again each minute; the first refusal counts
        with pytest.raises(shadow.ShadowRefused, match="CLOCK_BEHIND_LEASE"):
            await rig.run().start()
        rig.now += timedelta(minutes=5)
    unseen.append(await reading(rig, rig.now))
    rig.now += timedelta(minutes=50 + later)
    second = rig.run()
    await second.start()
    await work(second)
    own = next(r for r in await rows(rig, q.runs) if r.run_id == second.run_id)
    left, until = own.status["skipped"][0], datetime.fromisoformat(own.status["skipped"][1])
    assert left is None  # since when is not known, and no moment is made up for it
    noted = " ".join(str(x.event) for x in await rows(rig, q.events))
    for key in unseen:
        stamp = datetime.fromtimestamp(float(key.removeprefix("reading-")), UTC)
        assert key in noted or stamp < until
    assert utc(own.from_mark) == until and len(await rows(rig, q.runs)) == 2


async def test_a_row_committed_after_the_last_look_lies_in_the_time_left_out(rig: Rig) -> None:  # noqa: F811
    """A newer row was there before it and moved the mark past its stamp."""
    first = rig.run()
    await first.start()
    rig.now += timedelta(minutes=5)
    stamp = rig.now
    rig.now += timedelta(milliseconds=500)
    await reading(rig, rig.now)
    await work(first)
    await first.finish("STOPPED", "ASKED")
    late = await reading(rig, stamp)
    rig.now += timedelta(minutes=30)
    second = rig.run()
    await second.start()
    await work(second)
    assert not [x for x in await rows(rig, q.events) if late in str(x.event)]
    own = next(r for r in await rows(rig, q.runs) if r.run_id == second.run_id)
    left, until = (datetime.fromisoformat(x) for x in own.status["skipped"])
    assert left <= stamp < until


@pytest.mark.parametrize(("back", "ended"), [(0, None), (25, None), (600, "CLOCK_SET_BACK")])
async def test_what_came_after_the_last_look_is_open_by_the_clock_of_the_source(
    rig: Rig,  # noqa: F811
    back: int,
    ended: str | None,
) -> None:
    """The clock was set back in the run. A row written after its end is stamped by that one."""
    steady = Steady()
    run = rig.run(tick=steady, hours=1.0 if ended is None else 6.0)
    await run.start()
    await rig.arrive(rig.now)
    await work(run)

    async def on(seconds: int) -> str | None:
        for _ in range(0, seconds, 20):
            lives(rig, steady, 20)
            assert run.detector is not None
            await run.detector.expire()
            if (said := await work(run)) is not None:
                return said
        return None

    assert await on(1_800 if ended is None else 3_800) is None
    rig.now -= timedelta(seconds=back)
    assert await on(1_800) == (None if ended is None else f"GUARD:{ended}")
    await run.finish("FINISHED" if ended is None else "ENDED_BY_GUARD", ended)
    await reading(rig, rig.now - timedelta(seconds=100) if ended is None else rig.now)
    told = (await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1))["events"]
    assert (told["lost"], told["open_at_the_end"], told["complete"]) == (0, 1, None)


@pytest.mark.parametrize(
    ("name", "held", "refused"),
    [
        ("rh_agents_solana_shadow", None, None),
        ("other_shadow", None, "is not a shadow database"),
        ("rh_agents_solana", None, "is not a shadow database"),
        *[("rh_agents_solana_shadow", table, table) for table in shadow.OTHERS],
    ],
)
async def test_only_a_database_of_its_own_is_taken(
    name: str, held: str | None, refused: str | None
) -> None:
    class Connection:
        dialect = SimpleNamespace(name="postgresql")

        async def execute(self, asked: Any, given: dict[str, str] | None = None) -> Any:
            found = name if given is None else (held if given["t"] == held else None)
            return SimpleNamespace(scalar_one=lambda: found)

    if refused is None:
        await shadow.assert_isolated(Connection())  # type: ignore[arg-type]
        return
    with pytest.raises(shadow.ShadowRefused, match=refused):
        await shadow.assert_isolated(Connection())  # type: ignore[arg-type]


def test_the_tables_that_tell_another_store_are_its_tables() -> None:
    stores = (t, signal_sql, market_sql, budget_sql, discovery_sql)
    real = {f"{x.schema}.{x.name}" for store in stores for x in store.metadata.tables.values()}
    assert set(shadow.OTHERS) - real == {"public.alembic_version"}


async def test_what_was_written_after_a_run_under_a_clock_set_back_is_not_lost(rig: Rig) -> None:  # noqa: F811
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await watch(rig, run, rig.now + timedelta(hours=1, minutes=1))
    await run.finish("FINISHED", None)

    async def events() -> Any:
        found = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
        return found["events"]

    told = await events()
    assert (told["lost"], told["complete"], told["clock_set_back_later"]) == (0, True, False)
    rig.now -= timedelta(minutes=50)
    with pytest.raises(shadow.ShadowRefused, match="CLOCK_BEHIND_LEASE"):
        await rig.run().start()
    for _ in range(3):
        rig.now += timedelta(seconds=5)
        await reading(rig, rig.now)
    told = await events()
    assert (told["lost"], told["open_at_the_end"], told["complete"]) == (0, 3, None)
    assert told["clock_set_back_later"] is True
    # A run that begins after that is judged as ever.
    rig.now += timedelta(minutes=55)
    second = rig.run()
    await second.start()
    assert second.began is not None
    await watch(rig, second, rig.now + timedelta(minutes=65))
    await second.finish("FINISHED", None)
    await reading(rig, second.began + timedelta(minutes=5))  # nobody can have seen it
    told = (await shadow.evaluate(rig.store, rig.source, None, second.run_id, 1))["events"]
    assert (told["lost"], told["complete"], told["clock_set_back_later"]) == (1, False, False)


@pytest.mark.parametrize(
    ("back", "ended", "open_"),
    [(0, None, 0), (25, None, 1), (1200, "GUARD:CLOCK_SET_BACK", 1)],
)
async def test_a_clock_set_back_in_a_later_run_takes_nothing_from_an_earlier_one(
    rig: Rig,  # noqa: F811
    back: int,
    ended: str | None,
    open_: int,
) -> None:
    steady = Steady()
    run = rig.run(tick=steady)
    await run.start()
    assert run.began is not None
    await rig.arrive(rig.now)
    await work(run)
    end = run.began + timedelta(hours=1)

    async def until(one: Any, moment: datetime) -> str | None:
        while rig.now < moment:
            lives(rig, steady, min(20.0, (moment - rig.now).total_seconds()))
            if (said := await work(one)) is not None:
                return str(said)
        return None

    assert await until(run, end) is None
    await run.finish("FINISHED", None)

    async def events() -> Any:
        found = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
        return found["events"]

    told = await events()
    assert (told["lost"], told["clock_set_back_later"]) == (0, False)
    later = rig.run(tick=steady, hours=6.0)
    await later.start()
    assert await until(later, rig.now + timedelta(seconds=10)) is None
    rig.now -= timedelta(seconds=back)
    assert await until(later, rig.now + timedelta(seconds=5)) == ended
    await reading(rig, rig.now)  # its stamp lies in the hour of the first run, if set back
    assert (rig.now < end) is (back > 0)
    # Long before both: lost, whatever the clock did later.
    await reading(rig, run.began + timedelta(minutes=5))
    told = await events()
    assert (told["lost"], told["open_at_the_end"]) == (1, open_)
    # What a small one reaches is open anyhow: the last look of a run does not speak for it.
    assert told["clock_set_back_later"] is (ended is not None) and told["complete"] is False


@pytest.mark.parametrize(("ahead", "why"), [(89, "ANOTHER_RUN_WRITES"), (95, "CLOCK_BEHIND_LEASE")])
async def test_a_lease_further_ahead_than_a_living_run_has_it_is_a_clock_set_back(
    rig: Rig,  # noqa: F811
    ahead: int,
    why: str,
) -> None:
    run = rig.run()
    await run.start()
    await work(run)  # killed here
    (held,) = await rows(rig, q.lease)
    rig.now = utc(held.until) - timedelta(seconds=ahead)
    with pytest.raises(shadow.ShadowRefused, match=why):
        await rig.run().start()
    (first,) = await rows(rig, q.runs)
    assert (shadow.CLOCK_BEHIND in first.status) is (why == "CLOCK_BEHIND_LEASE")


@pytest.mark.parametrize("more", [0, 400])
@pytest.mark.parametrize("ends", [True, False])
@pytest.mark.parametrize("back", [3, 600])
async def test_a_clock_set_back_that_a_run_told_itself_is_no_unknown_one(
    rig: Rig,  # noqa: F811
    back: int,
    ends: bool,
    more: int,
) -> None:
    """Its lease lies ahead by that much, so a start right after it is refused. Only what the
    clock was set back further, after the run, is known by nobody."""
    steady = Steady()
    run = rig.run(tick=steady, hours=6.0)
    await run.start()
    assert run.began is not None
    for _ in range(185):
        lives(rig, steady, 20)
        assert await work(run) is None
    await reading(rig, rig.now)
    assert await work(run) is None
    await reading(rig, run.began + timedelta(minutes=5))  # nobody can have seen it
    rig.now -= timedelta(seconds=back)
    for _ in range(2):
        lives(rig, steady, 1)
        told = await work(run)
    assert told == (None if back == 3 else "GUARD:CLOCK_SET_BACK")
    if ends:
        await run.finish("STOPPED", "ASKED")

    async def events() -> Any:
        found = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
        return found["events"]

    assert (await events())["lost"] == 1
    lives(rig, steady, 1)
    rig.now -= timedelta(seconds=more)
    with pytest.raises(shadow.ShadowRefused):
        await rig.run(tick=steady).start()
    (own,) = await rows(rig, q.runs)
    assert (shadow.CLOCK_BEHIND in own.status) is (more > 0)
    told = await events()
    assert (told["lost"], told["open_at_the_end"]) == ((1, 0) if not more else (0, 1))
    assert told["complete"] is (None if more else False)


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs row locks")
async def test_a_refused_start_writes_nothing_over_the_end_of_a_run(rig: Rig) -> None:  # noqa: F811
    """The run notices the clock that was set back and ends, while a start that was refused for
    the same clock looks at it. What it said at its end stays."""
    steady = Steady()
    run = rig.run(tick=steady, hours=6.0)
    await run.start()
    assert run.began is not None
    for _ in range(185):
        lives(rig, steady, 20)
        assert await work(run) is None
    await reading(rig, rig.now)
    assert await work(run) is None
    await reading(rig, run.began + timedelta(minutes=5))  # nobody can have seen it
    rig.now -= timedelta(seconds=600)
    lives(rig, steady, 1)
    ending: list[asyncio.Task[None]] = []

    async def end() -> None:
        assert await work(run) == "GUARD:CLOCK_SET_BACK"
        await run.finish("ENDED_BY_GUARD", "GUARD:CLOCK_SET_BACK")

    class Late:
        """The session of the refused start: after its first answer the other run ends."""

        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def execute(self, *args: Any) -> Any:
            found = await self.inner.execute(*args)
            if not ending:
                ending.append(asyncio.create_task(end()))
                await asyncio.sleep(0.5)
            return found

    class Store:
        @contextlib.asynccontextmanager
        async def begin(self) -> Any:
            async with rig.store.begin() as session:
                yield Late(session)

    refused = rig.run(tick=steady)
    refused.store = Store()  # type: ignore[assignment]
    await refused._clock_behind()
    await ending[0]
    (own,) = await rows(rig, q.runs)
    assert own.state == "ENDED_BY_GUARD" and own.status["clock_set_back_seconds"] == 600.0
    found = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    told = found["events"]
    assert (told["lost"], told["open_at_the_end"], told["complete"]) == (1, 0, False)


async def test_a_start_that_is_tried_again_later_is_not_ended_for_the_time_between(
    rig: Rig,  # noqa: F811
) -> None:
    first = rig.run()
    await first.start()
    again = rig.run()
    with pytest.raises(shadow.ShadowRefused, match="ANOTHER_RUN_WRITES"):
        await again.start()
    await first.finish("STOPPED", "ASKED")
    rig.now += timedelta(minutes=6)
    await again.start()
    assert await again.beat() is None
