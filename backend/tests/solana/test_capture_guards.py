"""What the capture may claim and spend once its new parts are switched on: proofs over
time that was lost, credits taken at once, and what a restart remembers.

SYNTHETIC FIXTURES, no provider. By default all of these parts are off.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import time
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.efficiency import baseline, load, observation, scenarios
from src.solana.markets import measure
from src.solana.wallets import discovery as dc
from src.solana.wallets import operation as op
from src.solana.wallets import sql as t
from src.solana.wallets import watchpolicy
from src.solana.wallets import watchproof as wp
from src.solana.wallets.dayplan import PLANS, Pacing, step_of
from src.solana.wallets.trades import decode_notification
from tests.solana.test_efficiency import PRICES, link, traces
from tests.solana.test_market_intelligence import (
    TOKEN,
    FakeLedger,
    FakePort,
    QuietConnection,
    candidate,
    db,  # noqa: F401
    watcher,
)
from tests.solana.test_strategy_research import NOW
from tests.solana.test_wallet_discovery import NEWBIE, ev, notification
from tests.solana.test_wallet_operation import controller, operation_rig
from tests.solana.test_watch_proofs import (
    Beating,
    Extending,
    Loud,
    at,
    prepare,
    proof,
    rows_of,
    utc,
    watch,
)

LOST = 60  # seconds into the connection; a quiet market is given up at 150


class Losing(Beating):
    """Confirms, answers every 30 s, and sends one frame nobody can use at `LOST`."""

    def __init__(self, clock: list[float], frame: Any) -> None:
        super().__init__(clock, 8)
        self.frame = frame

    async def recv(self) -> str:
        if self.clock[0] == LOST - 1 and not self.inbox:
            await asyncio.sleep(0)
            self.clock[0], self.passed = LOST, 0
            self.beats -= 1
            return self.frame if isinstance(self.frame, str) else json.dumps(self.frame)
        return await super().recv()


def cut() -> dict[str, Any]:
    """A notification of the watched market whose log the node cut off."""
    found = notification(1, "cut", 600, [])
    found["params"]["result"]["value"]["logs"].append("Log truncated")
    return found


FRAMES: dict[str, Any] = {
    "log_cut": cut,
    "no_json": lambda: "{broken",
    "no_params": lambda: {"jsonrpc": "2.0", "method": "logsNotification", "params": None},
    "no_result": lambda: {"method": "logsNotification", "params": {"subscription": 1}},
    "no_kind": lambda: {"jsonrpc": "2.0"},
}


async def observed(db: Any, frame: Any, *, proofs: bool = True) -> Any:  # noqa: F811
    await prepare(db)
    await candidate(db, TOKEN)
    clock, connection = [0.0], None
    connection = Losing(clock, frame)
    run = watcher(db, FakePort([connection]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs = wp.ProofStore(db, tick=lambda: 0.0) if proofs else None
    run.request_id = 0  # its subscription is number 1
    await run.session()
    return run


@pytest.mark.parametrize("name", FRAMES)
async def test_a_message_that_was_lost_ends_what_is_proven(db, name: str) -> None:  # noqa: F811
    await observed(db, FRAMES[name]())
    async with db() as session:
        proofs = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
    assert proofs and any(p.final for p in proofs)
    assert max(p.until for p in proofs) <= at(LOST) - wp.ARRIVAL


async def test_what_was_certainly_not_ours_loses_nothing(db) -> None:  # noqa: F811
    frame = {"method": "logsNotification", "params": {"subscription": 77, "result": {}}}
    run = await observed(db, frame)
    assert run.status.errors["FOREIGN_SUBSCRIPTION"] == 1
    assert max(utc(r.confirmed_until) for r in await rows_of(db)) > at(LOST + 60)


@pytest.mark.parametrize("name", FRAMES)
async def test_without_proofs_the_recorded_watch_is_what_it_was(db, name: str) -> None:  # noqa: F811
    await observed(db, FRAMES[name](), proofs=False)
    async with db() as session:
        (row,) = (await session.execute(select(t.market_watches))).all()
    assert utc(row.ended_at) == at(150)  # to the last frame, whatever was in between


def test_a_trade_received_late_lies_before_what_is_proven() -> None:
    """Its block came 1.8 s before the frame nobody could decode."""
    blind = watch(confirmed_at=at(0), blind_at=at(99.8))
    until = wp.reached(blind, at(130))
    assert until is not None and until < at(98)
    assert not wp.covers([(at(0), until)], at(50), at(99))


def test_a_cut_log_is_told_apart_from_a_whole_one() -> None:
    whole = notification(1, "whole", 600, [ev("w", TOKEN, buy=True, sol=10**9, tokens=9)])
    assert decode_notification(whole["params"]["result"], NOW).incomplete is False
    assert decode_notification(cut()["params"]["result"], NOW).incomplete is True


def test_of_two_final_rows_the_less_counts() -> None:
    rows = [proof(0, 290, 300, final=True), proof(0, 200, 300, final=True)]
    for order in (rows, rows[::-1]):
        assert wp.known(order, at(400))[0].until == at(200)


# ------------------------------------------------------------------------------- clocks


@pytest.mark.parametrize("leap", [60, -60])
async def test_a_clock_that_leaps_proves_nothing_more(db, leap: int) -> None:  # noqa: F811
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Beating(clock, 8)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic = lambda: clock[0]
    run.clock = lambda: at(clock[0] + (leap if clock[0] >= LOST else 0))
    run.proofs = wp.ProofStore(db, tick=lambda: 0.0)
    await run.session()
    found = await rows_of(db)
    assert found and run.status.errors["CLOCK_LEAPT"] == 1
    assert max(utc(r.confirmed_until) for r in found) < at(LOST)
    async with db() as session:
        finals = await wp.finals(session, [TOKEN])
    assert all(p.until < at(LOST) for p in finals)
    # A market subscribed after the leap has a start nobody can trust either.
    run.watches[TOKEN], run.pending[9] = watch(), ("subscribe", TOKEN)
    run._on_answer({"id": 9, "result": 5})
    assert run.watches[TOKEN].lost_at == run.watches[TOKEN].confirmed_at
    run.clock_leapt, run.pending[9] = False, ("subscribe", TOKEN)
    run.watches[TOKEN] = watch()
    run._on_answer({"id": 9, "result": 5})
    assert run.watches[TOKEN].lost_at is None


async def test_a_clock_that_is_only_trimmed_goes_on_proving(db) -> None:  # noqa: F811
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Beating(clock, 8)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic = lambda: clock[0]
    run.clock = lambda: at(clock[0] - (0.6 if clock[0] >= LOST else 0))  # between two looks
    run.proofs = wp.ProofStore(db, tick=lambda: 0.0)
    await run.session()
    assert "CLOCK_LEAPT" not in run.status.errors
    assert max(utc(r.confirmed_until) for r in await rows_of(db)) > at(LOST + 60)


async def test_a_proof_counts_only_from_its_commit_on(db) -> None:  # noqa: F811
    await prepare(db)
    ticks = [0.0, 8.0, 8.0, 8.5]  # the first commit takes eight seconds, the second none
    store = wp.ProofStore(db, tick=lambda: ticks.pop(0))
    one = [watch(confirmed_at=at(0))]
    kw: dict[str, Any] = {"source_key": "s", "traded": False, "fixture": True}
    assert await store.note(one, last_frame_at=at(20), now=at(21), **kw) == 1
    assert await store.note(one, last_frame_at=at(50), now=at(51), **kw) == 1
    assert [utc(r.recorded_at) for r in await rows_of(db)] == [at(29), at(51)]
    async with db() as session:
        proofs = await wp.running(session, [TOKEN])
    assert wp.known(proofs, at(25)) == []
    assert wp.known(proofs, at(31))[0].until == at(17)


async def test_a_stamp_that_could_not_be_put_right_is_owed(db) -> None:  # noqa: F811
    """And nothing new is proven before: a reader would have it seconds before its commit."""
    await prepare(db)
    ticks = [0.0, 8.0, 8.0, 8.0, 8.5]
    store = wp.ProofStore(db, tick=lambda: ticks.pop(0))
    one = [watch(confirmed_at=at(0))]
    kw: dict[str, Any] = {"source_key": "s", "traded": False, "fixture": True}
    real = store._pay

    async def away() -> None:
        if store._owed:
            raise ConnectionError

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "_pay", away)
        with pytest.raises(ConnectionError):
            await store.note(one, last_frame_at=at(20), now=at(21), **kw)
        with pytest.raises(ConnectionError):
            await store.note(one, last_frame_at=at(50), now=at(51), **kw)
        assert len(await rows_of(db)) == 1
    assert store._pay == real
    assert await store.note(one, last_frame_at=at(50), now=at(52), **kw) == 1
    assert [utc(r.recorded_at) for r in await rows_of(db)] == [at(29), at(52)]


class Lossy:
    """The first write stands, or does not, and is reported as failed after ten seconds."""

    def __init__(self, real: Any, tick: list[float], stands: bool) -> None:
        self.real, self.tick, self.stands, self.left = real, tick, stands, 1

    @contextlib.asynccontextmanager
    async def begin(self) -> Any:
        broken, self.left = self.left, 0
        async with self.real.begin() as session:
            yield session
            if broken and not self.stands:
                await session.rollback()
        if broken:
            self.tick[0] += 10
            raise ConnectionError


@pytest.mark.parametrize("stands", [True, False])
async def test_a_write_reported_as_failed_is_no_evidence_before_it_was_seen(
    db,  # noqa: F811
    stands: bool,
) -> None:
    await prepare(db)
    tick = [0.0]
    store = wp.ProofStore(Lossy(db, tick, stands), tick=lambda: tick[0])  # type: ignore[arg-type]
    one = [watch(confirmed_at=at(0))]
    kw: dict[str, Any] = {"source_key": "s", "last_frame_at": at(50), "fixture": True}
    with pytest.raises(ConnectionError):
        await store.note(one, now=at(51), traded=False, **kw)
    assert len(await rows_of(db)) == stands
    tick[0] = 12.0
    assert await store.note(one, now=at(63), traded=False, **kw) == 1
    (row,) = await rows_of(db)
    assert utc(row.recorded_at) == at(63)  # never the stamp nobody could have read it at
    async with db() as session:
        assert wp.known(await wp.running(session, [TOKEN]), at(62)) == []
    assert len(store._doubted) == (not stands)  # its commit may still be under way
    tick[0] += wp.DOUBT_SECONDS
    await store.note(one, now=at(700), traded=False, **kw)
    assert store._doubted == []


async def test_a_row_in_doubt_was_not_readable_before_the_look_that_found_it(
    db,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The look itself may have to connect anew first: its time counts as well."""
    await prepare(db)
    tick = [0.0]
    store = wp.ProofStore(Lossy(db, tick, True), tick=lambda: tick[0])  # type: ignore[arg-type]
    one = [watch(confirmed_at=at(0))]
    kw: dict[str, Any] = {"source_key": "s", "last_frame_at": at(50), "fixture": True}
    with pytest.raises(ConnectionError):
        await store.note(one, now=at(51), traded=False, **kw)
    tick[0], real, looks = 12.0, AsyncSession.execute, []

    async def slow(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        if not looks:
            tick[0] += 6
        looks.append(True)
        return await real(session, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", slow)
    await store._pay()
    (row,) = await rows_of(db)
    assert utc(row.recorded_at) == at(69)


async def test_a_final_row_reported_as_failed_is_put_right(
    db,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Beating(clock, 4)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    store = run.proofs = wp.ProofStore(db, tick=lambda: clock[0])
    real, done = dc.record_watch, []

    async def broken(*args: Any, **kw: Any) -> bool:
        await real(*args, **kw)
        clock[0] += 20
        done.append(clock[0])
        raise ConnectionError

    monkeypatch.setattr(dc, "record_watch", broken)
    await run.session()
    assert run.status.errors["WATCH_NOT_RECORDED"] == 1
    await store._pay()
    async with db() as session:
        (final,) = await wp.finals(session, [TOKEN])
    (end,) = done
    assert at(end) <= final.recorded_at <= at(clock[0])


@pytest.mark.parametrize("slow", ["before", "commit"])
async def test_the_row_of_an_ended_watch_is_no_proof_before_it_was_written(
    db,  # noqa: F811
    slow: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await prepare(db)
    await candidate(db, TOKEN)
    clock, done = [0.0], []
    run = watcher(db, FakePort([Beating(clock, 4)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs = wp.ProofStore(db, tick=lambda: 0.0)
    name = {"before": "end_watch", "commit": "record_watch"}[slow]
    real = getattr(dc, name)

    async def late(*args: Any, **kw: Any) -> Any:
        if slow == "before":
            clock[0] += 20
        found = await real(*args, **kw)
        if slow == "commit":
            clock[0] += 20
        done.append(clock[0])
        return found

    monkeypatch.setattr(dc, name, late)
    await run.session()
    async with db() as session:
        finals = await wp.finals(session, [TOKEN])
    (end,) = done
    assert finals and wp.known(finals, at(end)) == []
    assert wp.known(finals, at(end) + 2 * wp.COMMIT) == finals


# ------------------------------------------------------------------- credits and plans


async def taken(gate: op.DiscoveryLedger, rig: Any, credits: int, most: int = 300) -> int:
    """What is granted at once when it is asked for again and again."""
    total = 0
    for _ in range(most):
        if await gate.extend_session(credits) is None:
            break
        total += credits
    return total


async def paced(tmp_path: Any, sessions: Any, ledger: Any, plan: Pacing) -> tuple[Any, Any, Any]:
    rig = await operation_rig(
        tmp_path, sessions, ledger, discovery_day_credits=900, discovery_month_credits=900 * 31
    )
    run = controller(rig)
    rig.clock.move(seconds=(step_of(PLANS["HOURLY"], rig.clock()) - rig.clock()).total_seconds())
    rig.clock.move(hours=1)
    return rig, run, op.DiscoveryLedger(run, plan)


async def test_extensions_keep_the_distance_of_an_even_day(
    tmp_path,
    wallet_sessions,
    ledger_db,
) -> None:
    rig, _, gate = await paced(tmp_path, wallet_sessions, ledger_db, PLANS["SPREAD"])
    assert await gate.reserve_session(dc.SESSION_RESERVED) is not None, gate.last_refusal
    began = gate._last_start
    rig.clock.move(hours=2)
    assert await taken(gate, rig, 11) == 11  # one, and the next one waits from it
    assert gate.binding == "PACED" and gate._last_start == began
    rig.clock.move(hours=1)
    assert await taken(gate, rig, 11) == 11
    to_midnight = 86_400 - (rig.clock() - step_of(PLANS["SPREAD"], rig.clock())).total_seconds()
    now = rig.clock()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    assert to_midnight > 0
    rig.clock.move(seconds=(midnight - now).total_seconds())
    assert await taken(gate, rig, 11) == 11  # the new day is not taken at once either


def test_the_simulated_day_keeps_it_too() -> None:
    """A market that turns loud after half an hour: without the distance between extensions
    its first connection took 1,559 of 2,000 credits within the hour."""
    offsets = (*map(float, range(0, 1_800, 20)), *(1_800 + n / 20 for n in range(20 * 1_700)))
    loud = [
        replace(x, messages=len(offsets), seconds=3_600.0, trades=offsets, usable=())
        for x in traces(20)
    ]
    setup = scenarios.Setup(pacing=PLANS["SPREAD"], extend_bytes=500_000)
    day = scenarios.simulate_day(scenarios.grouped(loud), setup, PRICES, 1)
    assert day.extensions > 10 and day.credits > 1_900
    assert max(day.by_hour) <= 3 * (dc.SESSION_RESERVED + dc.estimated_credits(500_000))


async def test_a_restart_begins_no_new_step(
    tmp_path,
    wallet_sessions,
    ledger_db,
) -> None:
    plan = Pacing("T", "T", carry=0)
    rig, run, gate = await paced(tmp_path, wallet_sessions, ledger_db, plan)
    granted = 0
    for _ in range(4):  # the discovery builds a new ledger after every fault
        gate = op.DiscoveryLedger(run, plan)
        while await gate.reserve_session(19) is not None:
            granted += 19
    assert granted == 38  # 900 / 24 is 37.5: one step's share, whoever asks
    rig.clock.move(hours=1)
    assert await op.DiscoveryLedger(run, plan).reserve_session(19) is not None

    spread = op.DiscoveryLedger(run, PLANS["SPREAD"])
    assert await spread.reserve_session(19) is None and spread.binding == "PACED"
    assert spread._last_start is not None  # also what an earlier one started is waited from


@pytest.mark.parametrize("traded", [True, False])
async def test_a_market_is_remembered_as_running_only_if_it_traded(db, traded: bool) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Loud(clock)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run._trading = lambda _: traded  # type: ignore[method-assign]
    run.running_at = at(0)
    assert await run.session() == "SESSION_BYTES"
    assert run.running_at == (at(clock[0]) if traded else None)


async def test_a_connection_that_ends_in_silence_leaves_no_running_market(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([QuietConnection(clock)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.running_at = (lambda: clock[0]), at(0)
    assert await run.session() == "IDLE" and run.running_at is None


async def test_an_extension_is_asked_for_early_and_only_for_a_market(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock, gate, asked_at = [0.0], Extending(1), list[int]()
    run = watcher(db, FakePort([Loud(clock)]), gate, asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), 500_000
    more = gate.extend_session

    async def noted(credits: int) -> Any | None:
        asked_at.append(run.byte_limit)
        return await more(credits)

    gate.extend_session = noted  # type: ignore[method-assign]
    assert await run.session() == "SESSION_BYTES"
    assert asked_at[0] == run.session_bytes - dc.EXTEND_MARGIN_BYTES
    run.watches.clear()
    asked = len(gate.asked)
    assert await run._more_credits() is None and len(gate.asked) == asked


async def test_no_policy_lifts_a_limit(db) -> None:  # noqa: F811
    run = watcher(db, FakePort([]), FakeLedger(allow=0), asyncio.Event())
    policy = watchpolicy.WatchPolicy("H", "H", hold_seconds=9_999, hold_trades=0)
    one = watch(confirmed_at=at(0), started_at=at(0), last_trade_at=at(9))
    assert watchpolicy.holds(policy, one, at(10))
    for limit in dc.LIMITS:
        assert run._by_policy(policy, one, limit, at(10)) == limit
    assert run._by_policy(policy, one, "QUIET", at(10)) is None


async def test_a_refused_gate_is_asked_again_when_its_plan_says(db) -> None:  # noqa: F811
    gate = FakeLedger(allow=0)
    gate.recheck_seconds = 7.0  # type: ignore[attr-defined]
    stop, waited = asyncio.Event(), list[float]()
    run = watcher(db, FakePort([]), gate, stop)

    async def wait(seconds: float) -> None:
        waited.append(seconds)
        gate.recheck_seconds = 10**9  # type: ignore[attr-defined]
        if len(waited) == 2:
            stop.set()

    run._wait = wait  # type: ignore[method-assign]
    await run.run()
    assert waited == [7.0, dc.BUDGET_RECHECK_SECONDS]


# ------------------------------------------------------------- what extended ones tell


def test_an_extended_connection_tells_no_price_of_a_byte() -> None:
    def seen(extended: bool) -> load.Observed:
        links, watched = [], []
        for n, (plain, trades) in enumerate([(3_000, 100), (1_000, 430), (2_000, 265)] * 5):
            more = extended and n >= 12
            links.append(link(n * 1_000, n * 1_000 + 900) | ({"extensions": 4} if more else {}))
            span = observation.Watched(f"m{n}", links[n]["start"], links[n]["end"], "X", trades)
            factor = 2 if more else 1
            watched.append(load.Watch(span, (plain + trades) * factor, None))
        return load.Observed(links[0]["start"], watched, {}, links)

    plain = load.byte_prices(replace_links(seen(True), 12), 2_000_000)
    assert plain is not None and load.byte_prices(seen(True), 2_000_000) == plain
    assert measure.full_bytes(link(0, 1)) and not measure.full_bytes(
        {**link(0, 1), "extensions": 1}
    )
    assert not measure.full_bytes(link(0, 1, "IDLE"))


def replace_links(found: load.Observed, count: int) -> load.Observed:
    return load.Observed(found.since, found.watches[:count], {}, found.connections[:count])


async def test_time_spent_on_what_was_owed_counts_for_the_next_proof(db) -> None:  # noqa: F811
    """The stamp is taken before the older rows are put right, the row is readable after."""
    await prepare(db)
    clock = [0.0]
    store = wp.ProofStore(db, tick=lambda: clock[0])
    store._owed = [(wp.watch_proofs, {"watch_key": "old"}, at(1), at(9))]
    real = store._pay

    async def slowly() -> None:
        clock[0] += 10 if store._owed else 0
        await real()

    store._pay = slowly  # type: ignore[method-assign]
    await store.note(
        [watch(confirmed_at=at(0))], source_key="s", last_frame_at=at(50), now=at(51),
        traded=False, fixture=True,
    )  # fmt: skip
    (row,) = await rows_of(db)
    assert utc(row.recorded_at) >= at(61)


class Queued(QuietConnection):
    """Frames by the second they arrive in. Who is busy finds them waiting."""

    def __init__(self, clock: list[float], frames: list[tuple[float, dict[str, Any]]]) -> None:
        super().__init__(clock)
        self.frames = frames

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        if not self.frames:
            self.clock[0] += 1
            raise TimeoutError
        arrives, _ = self.frames[0]
        if arrives > self.clock[0] + 1:
            self.clock[0] += 1
            raise TimeoutError
        if arrives > self.clock[0]:  # not there yet: this is a wait
            for _ in range(dc.ROUNDS):
                await asyncio.sleep(0)
            self.clock[0] = arrives
        return json.dumps(self.frames.pop(0)[1])


class Stalled(Queued):
    """Another task blocks the loop while this one waits: what arrives lies unread."""

    async def recv(self) -> str:
        if self.clock[0] == 20 and not self.inbox:
            await asyncio.sleep(0)
            self.clock[0] = 26.0
            return json.dumps(self.frames.pop(0)[1])
        return await super().recv()


async def test_a_wait_in_a_blocked_loop_shows_no_empty_queue(db) -> None:  # noqa: F811
    """Two frames arrived at second 21; only the first is read before the connection ends."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    large = {"jsonrpc": "2.0", "id": 9_999, "result": "x" * 60_000}
    frames = [*((float(n), BEAT) for n in range(2, 20, 2)), (21.0, large), (21.0, traded(1))]
    run = watcher(db, FakePort([Stalled(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, run.session_bytes = wp.ProofStore(db, tick=lambda: clock[0]), 50_000
    assert await run.session() == "SESSION_BYTES"
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
    assert found and max(p.until for p in found) <= at(21) - wp.ARRIVAL


@pytest.mark.parametrize(("busy", "rounds"), [(0.0, 2), (6.0, 2), (0.05, dc.ROUNDS + 2)])
async def test_a_frame_still_in_the_socket_is_no_empty_queue(
    db,  # noqa: F811
    busy: float,
    rounds: int,
) -> None:
    """The reader comes back from other work at 26. A frame of 20.5 and a trade of 21 were not
    looked at yet, and the loop is blocked once more before they are: the wait says nothing.
    Nor does it if half the frame is still at the sender, whatever was silent before the work."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    large = {"jsonrpc": "2.0", "id": 9_999, "result": "x" * 60_000}
    frames = [*((float(n), BEAT) for n in range(2, 20, 2)), (20.5, large), (21.0, traded(1))]

    class Socket(Queued):
        async def recv(self) -> str:
            if self.frames and self.frames[0][0] == 20.5 and not self.inbox:
                if self.clock[0] < 26:
                    self.clock[0] = 26.0  # other work, before this wait began
                    raise TimeoutError
                for _ in range(rounds):
                    await asyncio.sleep(0)
                self.clock[0] += busy
                return json.dumps(self.frames.pop(0)[1])
            return await super().recv()

    run = watcher(db, FakePort([Socket(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, run.session_bytes = wp.ProofStore(db, tick=lambda: clock[0]), 50_000
    assert await run.session() == "SESSION_BYTES"
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
    assert found and max(p.until for p in found) <= at(21)


@pytest.mark.parametrize("silence", [False, True])
async def test_after_a_stall_an_empty_socket_is_not_yet_the_end(db, silence: bool) -> None:  # noqa: F811
    """Nothing is read from 20 to 32. The buffers hold frames up to 24; the rest waits at the
    sender and follows a moment after the socket is empty, a trade of 25 as the last one."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    large = {"jsonrpc": "2.0", "id": 9_999, "result": "x" * 60_000}
    frames = [*((float(n), BEAT) for n in range(2, 21, 2)), (21.0, BEAT)]
    frames += [(32 + n / 10, BEAT) for n in range(1, 9)]  # each a tenth after an empty socket
    if silence:
        frames += [(float(n), BEAT) for n in range(36, 50, 2)]
    frames += [(50.0 if silence else 33.0, large), (50.1, traded(1))]
    run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, run.session_bytes = wp.ProofStore(db, tick=lambda: clock[0]), 50_000
    real, stalled = run._on_answer, list[bool]()

    def busy(message: Any) -> None:
        real(message)
        if clock[0] >= 20 and not stalled:
            stalled.append(True)
            clock[0] = 32.0

    run._on_answer = busy  # type: ignore[method-assign]
    assert await run.session() == "SESSION_BYTES" and stalled
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
    until = max(p.until for p in found)
    assert until > at(40) if silence else until <= at(21)


async def test_a_stall_before_the_first_read_is_no_empty_queue_either(db) -> None:  # noqa: F811
    """The store takes 12 s after the first subscription; what the sender held back follows at
    a frame each half second, a trade as the last one, after the connection has ended."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    large = {"jsonrpc": "2.0", "id": 9_999, "result": "x" * 60_000}
    frames = [*((12 + n / 2, BEAT) for n in range(1, 13)), (18.1, large), (18.2, traded(1))]
    run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, run.session_bytes = wp.ProofStore(db, tick=lambda: clock[0]), 50_000
    real = run._send_subscribe

    async def slow(connection: Any, watch: Any) -> None:
        await real(connection, watch)
        clock[0] += 12

    run._send_subscribe = slow  # type: ignore[method-assign]
    assert await run.session() == "SESSION_BYTES"
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
        assert not (await session.execute(select(t.trades))).all()
    assert all(p.until <= at(12) for p in found)


@pytest.mark.parametrize("slow", [0.2, 1.5, 2.5])
@pytest.mark.parametrize("leap", [-30, 40])
async def test_a_clock_that_leaps_during_the_first_subscription_proves_nothing(
    db,  # noqa: F811
    leap: int,
    slow: float,
) -> None:
    """Before the first frame, too: a proof from the time before would reach past now."""
    await prepare(db)
    await candidate(db, TOKEN)
    tick, off = [0.0], [100.0]
    run = watcher(
        db, FakePort([Queued(tick, [(float(n), BEAT) for n in range(4, 40)])]),
        FakeLedger(allow=1), asyncio.Event(),
    )  # fmt: skip
    run.monotonic, run.clock = (lambda: tick[0]), (lambda: at(tick[0] + off[0]))
    run.proofs = wp.ProofStore(db, tick=lambda: tick[0])
    real = run._send_subscribe

    async def leaping(connection: Any, watch: Any) -> None:
        await real(connection, watch)
        tick[0], off[0] = tick[0] + slow, off[0] + leap

    run._send_subscribe = leaping  # type: ignore[method-assign]
    await run.session()
    assert run.status.errors["CLOCK_LEAPT"] == 1
    async with db() as session:
        assert wp.known(await wp.running(session, [TOKEN]), at(10_000)) == []


@pytest.mark.parametrize("stall", [1.0, 1.4, 1.95])
async def test_a_short_stall_and_a_slow_trade_together_prove_no_silence(
    db,  # noqa: F811
    stall: float,
) -> None:
    """One frame fits the buffers, the rest waits at the sender: a large one, then a trade made
    1.5 s before the stall began, which is after the connection has ended."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock, end = [0.0], 20 + stall
    large = {"jsonrpc": "2.0", "id": 9_999, "result": "x" * 60_000}
    frames = [
        *((float(n), BEAT) for n in range(2, 21, 2)), (20.05, BEAT), (20.1, BEAT),
        (end + 0.05, large), (end + 0.06, traded(1)),
    ]  # fmt: skip
    run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, run.session_bytes = wp.ProofStore(db, tick=lambda: clock[0]), 50_000
    real, done = run._on_answer, list[bool]()

    def busy(message: Any) -> None:
        real(message)
        if clock[0] > 20 and not done:
            done.append(True)
            clock[0] = end

    run._on_answer = busy  # type: ignore[method-assign]
    assert await run.session() == "SESSION_BYTES" and done
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
        assert not (await session.execute(select(t.trades))).all()
    assert found and max(p.until for p in found) < at(18.5)


@pytest.mark.parametrize("trickle", [False, True])
@pytest.mark.parametrize("stall", [0.3, 0.5, 0.95])
async def test_pauses_that_follow_each_other_prove_no_silence_either(
    db,  # noqa: F811
    stall: float,
    trickle: bool,
) -> None:
    """A short pause fills the buffers. What the sender held back follows after a second one, or
    frame by frame with an empty socket each time. The trade behind it was made at 18.3."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock, end = [0.0], 20 + stall
    large = {"jsonrpc": "2.0", "id": 9_999, "result": "x" * 60_000}
    frames = [*((float(n), BEAT) for n in range(2, 21, 2)), (20.05, BEAT), (20.1, BEAT)]
    late = [end + n / 10 for n in range(1, 31)] if trickle else [end + 0.05]
    frames += [(x, BEAT) for x in late]
    frames += [(late[-1] + 0.01, large), (late[-1] + 0.02, traded(1))]
    run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, run.session_bytes = wp.ProofStore(db, tick=lambda: clock[0]), 50_000
    real, pauses = run._on_answer, [] if trickle else [0.9]

    def busy(message: Any) -> None:
        real(message)
        if 20 < clock[0] < end:
            clock[0] = end
        elif clock[0] > end and pauses:
            clock[0] += pauses.pop()

    run._on_answer = busy  # type: ignore[method-assign]
    assert await run.session() == "SESSION_BYTES"
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
        assert not (await session.execute(select(t.trades))).all()
    assert found and max(p.until for p in found) < at(18.3)


def unusable(kind: str) -> Any:
    found = traded(3)
    if kind == "JSON":
        return "no object"
    logs = found["params"]["result"]["value"]["logs"]
    if kind == "CUT":
        found["params"]["result"]["value"]["logs"] = [*logs, "Log truncated"]
    else:
        data = next(n for n, x in enumerate(logs) if x.startswith("Program data: "))
        head, payload = logs[data].rsplit(" ", 1)
        short = base64.b64encode(base64.b64decode(payload)[:40]).decode()
        logs[data] = f"{head} {short}"
    return found


@pytest.mark.parametrize("kind", ["JSON", "CUT", "EVENT"])
@pytest.mark.parametrize("pause", [0, 4, 12])
async def test_a_loss_is_dated_by_when_its_frame_can_have_come(db, pause: int, kind: str) -> None:  # noqa: F811
    """It arrived at 151.5 and was read after the pause: its trade lies before, not after."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    times = [
        (5.0, traded(1)), *((float(n), BEAT) for n in range(20, 151, 10)),
        (151.5, unusable(kind)), *((float(n), BEAT) for n in range(170, 200, 2)),
    ]  # fmt: skip
    run = watcher(db, FakePort([Queued(clock, times)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs = store = wp.ProofStore(db, tick=lambda: clock[0])
    run.request_id, paused, real = 0, [], store.note

    async def note(*args: Any, **kw: Any) -> int:
        if clock[0] >= 150 and not paused:
            paused.append(True)
            clock[0] += pause
        return await real(*args, **kw)

    store.note = note  # type: ignore[method-assign]
    await run.session()
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
    assert paused and run.status.errors["TRADE_DECODE_FAILED"] == (kind == "EVENT")
    assert at(140) <= max(p.until for p in found) <= at(151.5) - wp.ARRIVAL


@pytest.mark.parametrize(("near", "full"), [(0, False), (60, True)])
async def test_a_window_held_on_to_is_proven_when_it_ends(db, near: int, full: bool) -> None:  # noqa: F811
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    frames = [
        *((float(n), BEAT) for n in range(4, 130, 2)), (130.0, traded(1)),
        *((float(n), BEAT) for n in range(132, 420, 2)),
    ]  # fmt: skip
    run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, run.request_id = wp.ProofStore(db, tick=lambda: clock[0]), 0
    run.policy = watchpolicy.WatchPolicy("N", "N", near_seconds=near, spares=())
    await run.session()
    async with db() as session:
        proofs = sorted(await wp.finals(session, [TOKEN]), key=lambda p: p.start)
    first = proofs[0]
    assert ((first.until - first.start).total_seconds() >= 300) is full


def traded(number: int) -> dict[str, Any]:
    return notification(
        1, f"t{number}", 600 + number, [ev(NEWBIE, TOKEN, buy=True, sol=10**9, tokens=9)]
    )


BEAT: dict[str, Any] = {"jsonrpc": "2.0", "id": 9_999, "result": True}


@pytest.mark.parametrize("pause", [0, 12])
async def test_no_proof_passes_a_trade_that_waits_in_the_queue(db, pause: int) -> None:  # noqa: F811
    """The loop was busy for twelve seconds: the first frame read after that is no news."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    times = [
        (5.0, traded(1)), (50.0, BEAT), (100.0, BEAT), (150.0, BEAT), (151.5, BEAT),
        (152.5, traded(2)), (154.0, BEAT), (180.0, BEAT),
    ]  # fmt: skip
    run = watcher(db, FakePort([Queued(clock, times)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs = store = wp.ProofStore(db, tick=lambda: clock[0])
    run.request_id, paused, real, told = 0, [], store.note, []

    async def note(*args: Any, **kw: Any) -> int:
        if clock[0] >= 150 and pause and not paused:
            paused.append(True)
            clock[0] += pause
        written = await real(*args, **kw)
        if written:  # without a watch there is nothing it says
            told.append((kw["last_frame_at"], run.status.trades_new))
        return written

    store.note = note  # type: ignore[method-assign]
    await run.session()
    assert bool(paused) is bool(pause)
    async with db() as session:
        (final,) = await wp.finals(session, [TOKEN])
        stored = len((await session.execute(select(t.trades))).all())
    assert stored == 2 or final.until < at(152.5)  # lost, and then not claimed either
    assert told and all(last < at(152.5) or n == 2 for last, n in told)
    if not pause:
        assert (stored, final.until > at(150)) == (2, True)  # who keeps up loses no proof


async def test_a_clock_put_back_while_a_watch_ends_is_noticed(
    db, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:  # fmt: skip
    await prepare(db)
    await candidate(db, TOKEN)
    clock, back, real = [0.0], [0.0], dc.end_watch
    run = watcher(db, FakePort([Beating(clock, 4)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0] - back[0]))
    run.proofs = wp.ProofStore(db, tick=lambda: clock[0])

    async def end_watch(*args: Any, **kw: Any) -> Any:
        back[0] = 60.0
        return await real(*args, **kw)

    monkeypatch.setattr(dc, "end_watch", end_watch)
    await run.session()
    assert run.status.errors["CLOCK_LEAPT"] == 1
    async with db() as session:
        for final in await wp.finals(session, [TOKEN]):
            assert final.until <= final.recorded_at


@pytest.mark.parametrize("lines", [[], ["Program log: nothing"], "first"])
async def test_a_log_that_breaks_off_without_saying_so_is_a_loss(db, lines: Any) -> None:  # noqa: F811
    frame = traded(1)
    value = frame["params"]["result"]["value"]
    value["logs"] = value["logs"][:1] if lines == "first" else lines
    run = await observed(db, frame)
    assert run.status.trades_new == 0
    async with db() as session:
        (final,) = await wp.finals(session, [TOKEN])
    assert final.until < at(LOST)


@pytest.mark.parametrize("steps", [[(40, -30)], [(38, 2), (40, -32)]])
async def test_every_leap_of_the_clock_ends_what_lies_ahead_of_it(
    db,  # noqa: F811
    steps: list[tuple[int, int]],
) -> None:
    """The clock is 30 s ahead and is put right at second 40, once after another leap. The
    connection breaks at 44: nothing later may be called silent."""
    await prepare(db)
    await candidate(db, TOKEN)
    tick = [0.0]

    class Breaks(Queued):
        async def recv(self) -> str:
            if not self.frames and not self.inbox:
                raise RuntimeError("the connection breaks")
            return await super().recv()

    frames = [(float(n), BEAT) for n in range(2, 46, 2)]
    run = watcher(db, FakePort([Breaks(tick, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic = lambda: tick[0]
    run.clock = lambda: at(tick[0] + 30 + sum(x for s, x in steps if tick[0] >= s))
    run.proofs = wp.ProofStore(db, tick=lambda: tick[0])
    await run.session()
    assert run.status.errors["CLOCK_LEAPT"] == len(steps)
    async with db() as session:
        (final,) = await wp.finals(session, [TOKEN])
    assert final.until <= at(40) and final.until <= final.recorded_at


@pytest.mark.parametrize("ahead", [30, 120])
async def test_an_end_with_nothing_proven_takes_earlier_proofs_back(
    db,  # noqa: F811
    ahead: int,
) -> None:
    """The clock is ahead by less, and by more, than the watch is old, and is put right at
    second 40; the connection breaks at 44. What was proven by then lies in time to come."""
    await prepare(db)
    await candidate(db, TOKEN)
    tick = [0.0]

    class Breaks(Queued):
        async def recv(self) -> str:
            if not self.frames and not self.inbox:
                raise RuntimeError("the connection breaks")
            return await super().recv()

    frames = [(float(n), BEAT) for n in range(2, 46, 2)]
    run = watcher(db, FakePort([Breaks(tick, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic = lambda: tick[0]
    run.clock = lambda: at(tick[0] + (ahead if tick[0] < 40 else 0))
    run.proofs = wp.ProofStore(db, tick=lambda: tick[0])
    await run.session()
    async with db() as session:
        found = [*await wp.running(session, [TOKEN]), *await wp.finals(session, [TOKEN])]
    assert any(not p.final and p.until > at(44) for p in found)
    for order in (found, found[::-1]):
        assert all(p.until <= at(40) for p in wp.known(order, at(400)))


@pytest.mark.parametrize(("blocks", "counts"), [((), True), ((0.3,), False), ((0.1, 0.1), False)])
async def test_a_second_in_which_the_loop_was_blocked_is_not_silent(
    db,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    blocks: tuple[float, ...],
    counts: bool,
) -> None:
    """Another task holds the loop, for a time within the wait: its end comes on time."""
    monkeypatch.setattr(dc, "TICK_SECONDS", 0.6)
    monkeypatch.setattr(dc, "BLOCKED_SECONDS", 0.1 if blocks else 0.5)  # a slow machine is free

    class Silent:
        async def recv(self) -> str:
            await asyncio.Event().wait()
            return ""

    async def holds() -> None:
        for seconds in blocks:
            await asyncio.sleep(0.02)
            time.sleep(seconds)  # noqa: ASYNC251 - this is the fault

    run = watcher(db, FakePort([]), FakeLedger(allow=1), asyncio.Event())
    run.proofs = wp.ProofStore(db)
    other = asyncio.create_task(holds())
    assert await run._receive(Silent()) == (None, counts, False)
    await other
    await run._read_no_more()


@pytest.mark.parametrize(
    ("block", "there", "fresh"), [(0.0, False, True), (0.3, False, False), (0.0, True, False)]
)
async def test_a_frame_that_lay_here_before_it_was_read_is_no_news(
    db,  # noqa: F811
    block: float,
    there: bool,
    fresh: bool,
) -> None:
    """It came at once or after 20 ms; the loop may be held from just before that on. The time
    it lay there is missing for a trade that a large frame held up."""
    came = asyncio.Event()

    class Sends:
        async def recv(self) -> str:
            await came.wait()
            return "{}"

    async def sends() -> None:
        if not there:
            await asyncio.sleep(0.02)
        came.set()
        if block:
            time.sleep(block)  # noqa: ASYNC251 - this is the fault

    run = watcher(db, FakePort([]), FakeLedger(allow=1), asyncio.Event())
    run.proofs = wp.ProofStore(db)
    other = asyncio.create_task(sends())
    assert await run._receive(Sends()) == ("{}", not there, fresh)
    await other
    # And what is not new proves only up to when nothing was last there.
    tick, drained = 10.5, at(1_000)
    run.monotonic, run._drained = (lambda: tick), (drained, 10.0)
    run._arrived(at(1_000.5), 10.2, empty=True, frame=True, fresh=fresh)
    assert run.proven_at == (at(1_000.5) if fresh else drained)


@pytest.mark.parametrize("every", [0.5, 0.9, 2.0])
async def test_recording_proofs_takes_nothing_from_the_recorded_watch(db, every: float) -> None:  # noqa: F811
    """With a frame in every second nothing more is proven. The row of the watch, which the
    readers of today take their lengths and rates from, stays what it is without proofs."""
    told: list[tuple[Any, ...]] = []
    for proofs in (False, True):
        await prepare(db)
        await candidate(db, TOKEN)
        clock = [0.0]
        frames = [
            (4 + n * every, traded(n) if n % 50 == 9 else BEAT) for n in range(int(290 / every))
        ]
        run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
        run.monotonic, run.clock = (lambda c=clock: c[0]), (lambda c=clock: at(c[0]))
        run.proofs = wp.ProofStore(db, tick=lambda c=clock: c[0]) if proofs else None
        run.request_id = 0
        await run.session()
        async with db.begin() as session:
            (row,) = (await session.execute(select(t.market_watches))).all()
            (final,) = await wp.finals(session, [TOKEN])
            told.append((row.subscribed_at, row.ended_at, row.messages, row.trades))
            if not proofs:
                for table in (t.market_watches, t.trades, dc.discovery_markets):
                    await session.execute(delete(table))
    assert told[0] == told[1] and utc(told[1][1]) > at(280)
    assert (final.until > at(270)) is (every > 1)
    assert every > 1 or final.until < at(10)


async def test_a_clock_put_back_at_the_confirmation_proves_nothing(db) -> None:  # noqa: F811
    """Between the reading of the loop and that of the confirmation, and then the next step
    takes half a minute: nothing was read in the time the proof would claim."""
    await prepare(db)
    await candidate(db, TOKEN)
    clock, off = [0.0], [0.0]
    run = watcher(db, FakePort([Queued(clock, [])]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic = lambda: clock[0]
    run.clock = lambda: at(clock[0] + off[0])
    run.proofs = wp.ProofStore(db, tick=lambda: clock[0])
    run.watches[TOKEN] = watch = dc.Watch(TOKEN, "C", "STANDARD", "NEW", at(0))
    run.pending[9], run._pace = ("subscribe", TOKEN), (at(0), 0.0)
    run.proven_at = at(0)
    off[0] = -20.0
    run._on_answer({"id": 9, "result": 9})
    assert watch.confirmed_at == watch.lost_at == at(-20)
    clock[0] = 30.0
    run._check_clock(run.clock())
    assert watch.lost_at == at(-20) and run.status.errors["CLOCK_LEAPT"] == 1


@pytest.mark.parametrize(
    ("what", "every"), [*((x, 0.5) for x in (*FRAMES, "leap")), ("log_cut", 2.0), ("leap", 2.0)]
)
async def test_a_loss_takes_nothing_from_the_recorded_watch_either(
    db,  # noqa: F811
    what: str,
    every: float,
) -> None:
    """Lost at second 100, or the clock put forward there: nothing is proven past it, and the
    row is the one without proofs."""
    told: list[tuple[Any, ...]] = []
    for proofs in (False, True):
        await prepare(db)
        await candidate(db, TOKEN)
        clock = [0.0]
        frames = [
            (4 + n * every, traded(n) if n % 50 == 9 else BEAT) for n in range(int(290 / every))
        ]
        if what != "leap":
            frames = sorted([*frames, (100.0, FRAMES[what]())], key=lambda x: x[0])
        run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
        run.monotonic = lambda c=clock: c[0]
        run.clock = lambda c=clock: at(c[0] + (1.5 if what == "leap" and c[0] >= 100 else 0))
        run.proofs = wp.ProofStore(db, tick=lambda c=clock: c[0]) if proofs else None
        run.request_id = 0
        await run.session()
        async with db.begin() as session:
            (row,) = (await session.execute(select(t.market_watches))).all()
            (final,) = await wp.finals(session, [TOKEN])
            told.append((row.subscribed_at, row.ended_at, row.messages, row.trades))
            if not proofs:
                for table in (t.market_watches, t.trades, dc.discovery_markets):
                    await session.execute(delete(table))
    assert told[0] == told[1] and utc(told[1][1]) > at(280)
    assert final.until <= at(100) - wp.ARRIVAL


async def test_without_its_proof_a_watch_is_recorded_no_further_than_proven(
    db, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:  # fmt: skip
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    frames = [(4 + n * 0.5, BEAT) for n in range(500)]
    run = watcher(db, FakePort([Queued(clock, frames)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs = store = wp.ProofStore(db, tick=lambda: clock[0])

    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("the store is away")

    monkeypatch.setattr(store, "close", fails)
    await run.session()
    assert run.status.errors["PROOF_NOT_RECORDED"] == 1
    async with db() as session:
        assert all(p.until < at(10) for p in await wp.finals(session, [TOKEN]))


async def test_a_running_connection_is_told_with_all_its_credits(
    tmp_path: Any,
    wallet_sessions: Any,
    ledger_db: Any,
) -> None:
    """From its first reservation, not from its last extension; and a reservation a dead
    process left open is neither of the two."""
    rig = await operation_rig(
        tmp_path, wallet_sessions, ledger_db,
        discovery_day_credits=900, discovery_month_credits=900 * 31,
    )  # fmt: skip
    gate = op.DiscoveryLedger(controller(rig), smallest=11)
    assert await gate.reserve_session(41) is not None  # its process died
    died = rig.clock()
    rig.clock.move(minutes=10)
    gate = op.DiscoveryLedger(controller(rig), smallest=11)
    assert await gate.reserve_session(41) is not None
    began = rig.clock()
    rig.clock.move(minutes=20)
    assert await gate.extend_session(11) is not None
    rig.clock.move(minutes=10)
    now, second = rig.clock(), timedelta(seconds=1)
    earlier = (died + second, began - second)
    for spans in ([(began + second, now)], [earlier, (began + second, now)]):
        (own,) = await load._open_connections(rig.budget.sessions, now, spans)
        assert (own["start"], own["reserved"], own["extensions"]) == (began, 52, 1)
    seen = load.Observed(began, [], {}, [own], [], None, {})
    assert baseline.pauses(seen, began, now)["seconds"] == {}
    # Hours after the last reservation nobody knows whether it still runs.
    assert not await load._open_connections(rig.budget.sessions, now + timedelta(hours=3), spans)


def test_what_a_proof_leaves_out_covers_every_delay_together() -> None:
    slowest = 1.8  # seconds from the block to here, as far as it was recorded
    hidden = dc.BETWEEN_SECONDS + dc.SLICE_SECONDS + dc.BLOCKED_SECONDS + dc.PROMPT_SECONDS
    assert slowest + hidden <= wp.ARRIVAL.total_seconds() + 1e-9
