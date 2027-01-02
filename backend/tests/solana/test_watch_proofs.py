"""Running watch proofs and extended connections. SYNTHETIC FIXTURES, no provider."""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from src.solana.efficiency import scenarios, windows
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets import watchpolicy
from src.solana.wallets import watchproof as wp
from src.solana.wallets.watchpolicy import WatchPolicy
from tests.solana.fixture_builder import key
from tests.solana.test_market_intelligence import (
    OTHER,
    TOKEN,
    FakeLedger,
    FakePort,
    QuietConnection,
    candidate,
    db,  # noqa: F401
    watcher,
)
from tests.solana.test_strategy_research import NOW
from tests.solana.test_wallet_discovery import T0


def at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


def proof(start: float, until: float, written: float, **kw: Any) -> wp.Proof:
    return wp.Proof(kw.pop("key", "k"), TOKEN, at(start), at(until), at(written), **kw)


def watch(**kw: Any) -> dc.Watch:
    found = dc.Watch(TOKEN, OTHER, "STANDARD", "FRESH", NOW)
    for name, value in kw.items():
        setattr(found, name, value)
    return found


# ------------------------------------------------------------------------------ rules


def test_nothing_is_proven_before_the_subscription_or_by_the_clock() -> None:
    assert wp.reached(watch(), at(400)) is None  # never confirmed
    assert wp.reached(watch(confirmed_at=at(10)), None) is None  # nothing received
    assert wp.reached(watch(confirmed_at=at(10)), at(10)) is None  # nothing since
    # Ten minutes may have passed: only the last frame counts, and not its last moments: a
    # trade of this market may still have been on its way when it came.
    assert wp.reached(watch(confirmed_at=at(10)), at(70)) == at(67)
    assert wp.reached(watch(confirmed_at=at(10)), at(13)) is None
    assert wp.reached(watch(confirmed_at=at(0), blind_at=at(69)), at(70)) == at(66)


def test_a_trade_that_could_not_be_decoded_ends_the_proof_for_good() -> None:
    blind = watch(confirmed_at=at(0), blind_at=at(120))
    assert wp.reached(blind, at(400)) == at(117)  # it happened before it was received


@pytest.mark.parametrize(("until", "whole"), [(299.999, False), (300, True), (301, True)])
def test_a_running_watch_proves_its_window_exactly_from_its_length(until, whole) -> None:
    rows = [proof(0, 150, 151), proof(0, until, until + 1)]
    seen = wp.known(rows, at(until + 5))
    assert wp.covers(wp.spans(seen), at(0), at(300)) is whole


def test_a_short_gap_between_two_watches_stays_a_gap() -> None:
    rows = [proof(0, 200, 201), proof(200.5, 400, 401, key="next")]
    proven = wp.spans(wp.known(rows, at(500)))
    assert len(proven) == 2 and not wp.covers(proven, at(50), at(350))
    joined = wp.spans([proof(0, 200, 201), proof(199, 400, 401, key="next")])
    assert joined == [(at(0), at(400))]  # an overlap counts once


def test_a_proof_counts_only_after_it_could_be_read() -> None:
    rows = [proof(0, 100, 101), proof(0, 300, 310), proof(0, 280, 900, final=True)]
    assert wp.known(rows, at(101)) == []  # stamped at that very moment
    assert wp.known(rows, at(105))[0].until == at(100)
    assert wp.known(rows, at(311))[0].until == at(100)  # not committed yet, as assumed
    assert wp.known(rows, at(312))[0].until == at(300)
    # The final row came later and says less: from then on the less counts.
    assert wp.known(rows, at(950))[0].until == at(280)
    # Asking for the earlier moment again gives the earlier answer.
    assert wp.known(rows, at(312))[0].until == at(300)


def test_the_order_of_the_rows_does_not_matter() -> None:
    rows = [proof(0, n * 15, n * 15 + 1) for n in range(1, 20)] + [proof(0, 290, 300, final=True)]
    for moment in (at(100), at(290), at(400)):
        assert wp.known(rows, moment) == wp.known(rows[::-1], moment)


# ------------------------------------------------------------------------------ store


async def prepare(sessions: Any) -> None:
    async with sessions.kw["bind"].begin() as connection:
        await connection.run_sync(wp.metadata.create_all)


async def rows_of(sessions: Any) -> Sequence[Any]:
    p = wp.watch_proofs.c
    async with sessions() as session:
        return (await session.execute(select(wp.watch_proofs).order_by(p.confirmed_until))).all()


def utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def test_a_row_is_added_only_for_new_frames(db) -> None:  # noqa: F811
    await prepare(db)
    store = wp.ProofStore(db)
    one = watch(confirmed_at=at(0))

    async def note(frame: float, now: float, traded: bool = False) -> int:
        return await store.note([one], source_key="s", last_frame_at=at(frame), now=at(now),
                                traded=traded, fixture=True)  # fmt: skip

    assert await note(5, 6) == 1
    assert await note(5, 60) == 0  # a minute passed and nothing came
    assert await note(12, 13) == 0  # not yet due
    assert await note(12, 13, traded=True) == 0  # a trade, but of another market
    one.trades = 1
    assert await note(12, 13, traded=True) == 1
    assert await note(40, 41) == 1
    assert [utc(r.confirmed_until) for r in await rows_of(db)] == [at(2), at(9), at(37)]


async def test_a_failed_write_is_tried_again(db) -> None:  # noqa: F811
    store = wp.ProofStore(db)  # its table is not there
    one = [watch(confirmed_at=at(0))]
    kw: dict[str, Any] = {
        "source_key": "s", "last_frame_at": at(5), "traded": False, "fixture": True,
    }  # fmt: skip
    with pytest.raises(Exception, match="wi_watch_proofs"):
        await store.note(one, now=at(6), **kw)
    await prepare(db)
    assert await store.note(one, now=at(7), **kw) == 1


class Beating(QuietConnection):
    """Answers something of no market every 30 seconds: the socket lives, no trade comes."""

    def __init__(self, clock: list[float], beats: int) -> None:
        super().__init__(clock)
        self.beats, self.passed = beats, 0

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        # No wait for a frame is longer than a tick: the reader looks up in between.
        self.clock[0] += dc.TICK_SECONDS
        self.passed = (self.passed + 1) % 30
        if self.passed:
            raise TimeoutError
        if self.beats:
            self.beats -= 1
            return json.dumps({"jsonrpc": "2.0", "id": 9_999, "result": True})
        raise TimeoutError


async def test_a_running_watch_is_proven_before_it_ends_and_its_final_row_agrees(
    db,  # noqa: F811
) -> None:
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Beating(clock, 4)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs = wp.ProofStore(db)
    await run.session()
    found = await rows_of(db)
    assert len(found) >= 3 and all(r.confirmed_until <= r.recorded_at for r in found)
    async with db() as session:
        final = (await session.execute(select(t.market_watches))).one()
        proofs = await wp.running(session, [TOKEN])
        ends = await wp.finals(session, [TOKEN])
    assert {p.key for p in proofs} == {final.watch_key} == {p.key for p in ends}
    assert max(p.until for p in proofs) <= ends[0].until  # never more than the end proves
    before = wp.known([*proofs, *ends], ends[0].recorded_at)
    assert before and not before[0].final  # known while it ran


async def test_by_default_nothing_is_written_and_no_table_is_needed(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Beating(clock, 4)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic = lambda: clock[0]
    assert run.proofs is None and run.extend_bytes == 0
    assert await run.session() == "IDLE"
    assert run.status.errors["PROOF_NOT_RECORDED"] == 0
    assert "wi_watch_proofs" not in {x.name for x in t.metadata.tables.values()}


async def test_a_store_without_the_table_never_stops_the_capture(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Beating(clock, 4)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs = wp.ProofStore(db)
    assert await run.session() == "IDLE"
    assert run.status.errors["PROOF_NOT_RECORDED"] > 0
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(t.market_watches)) == 1


async def test_after_a_crash_the_last_proof_stands_and_the_next_watch_is_its_own(
    db,  # noqa: F811
) -> None:
    await prepare(db)
    store = wp.ProofStore(db)
    kw: dict[str, Any] = {"source_key": "s", "traded": True, "fixture": True}
    await store.note([watch(confirmed_at=at(0))], last_frame_at=at(200), now=at(201), **kw)
    # The process dies: no final row. Another one starts and subscribes again.
    again = wp.ProofStore(db)
    await again.note([watch(confirmed_at=at(230))], last_frame_at=at(400), now=at(401), **kw)
    async with db() as session:
        proofs = await wp.running(session, [TOKEN])
    proven = wp.spans(wp.known(proofs, at(1_000)))
    assert proven == [(at(0), at(197)), (at(230), at(397))]
    assert not wp.covers(proven, at(50), at(350))


# ----------------------------------------------------------------- a longer connection


class Extending(FakeLedger):
    def __init__(self, further: int) -> None:
        super().__init__(allow=1)
        self.further, self.asked = further, list[int]()

    async def extend_session(self, credits: int) -> Any | None:
        self.asked.append(credits)
        if not self.further:
            return None
        self.further -= 1
        return f"more-{self.further}"


class Loud(QuietConnection):
    """Confirms, then sends 100 KB a second."""

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        self.clock[0] += 1
        return json.dumps({"jsonrpc": "2.0", "id": 9_999, "result": "x" * 100_000})


@pytest.mark.parametrize("further", [0, 2])
async def test_a_connection_goes_on_only_with_credits_reserved_before(
    db,  # noqa: F811
    further: int,
) -> None:
    await candidate(db, TOKEN)
    clock, gate = [0.0], Extending(further)
    run = watcher(db, FakePort([Loud(clock)]), gate, asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), 500_000
    assert await run.session() == "SESSION_BYTES"
    assert gate.asked == [dc.estimated_credits(500_000)] * (further + 1)
    assert len(gate.settled) == 1 + further  # every reservation is settled once
    assert sum(received for received, _ in gate.settled) == gate.settled[0][0]
    # Never more than reserved, but for the one frame that was already on its way.
    assert gate.settled[0][0] <= run.session_bytes + further * 500_000 + 101_000


async def test_a_fault_with_one_reservation_leaves_no_other_open(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock, gate = [0.0], Extending(2)
    settle, tried = gate.settle_session, list[str]()

    async def failing(reservation: Any, **kw: Any) -> None:
        tried.append(kw["outcome"])
        if len(tried) < 3:  # the first one, with its row in the store, and one extension
            raise OSError("away")
        await settle(reservation, **kw)

    gate.settle_session = failing  # type: ignore[method-assign]
    run = watcher(db, FakePort([Loud(clock)]), gate, asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), 500_000
    with pytest.raises(OSError, match="away"):  # the fault is still told
        await run.session()
    assert tried == ["SESSION_BYTES:EXTENDED", "EXTENDED", "EXTENDED"]
    assert run.status.errors["EXTENSION_NOT_SETTLED"] == 1


async def test_a_refused_request_forgets_no_running_market_for_a_while(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    gate, clock = FakeLedger(allow=0), [0.0]
    gate.wanted = ()  # type: ignore[attr-defined]
    run = watcher(db, FakePort([]), gate, asyncio.Event())
    run.clock, run.running_at, told = (lambda: at(clock[0])), at(0), []
    for moment in (1, dc.TRADING_SECONDS, dc.TRADING_SECONDS + 1, 7_200):
        clock[0] = moment
        assert await run.session() == "BUDGET"
        told.append("RUNNING" in gate.wanted)  # type: ignore[attr-defined]
    assert told == [True, True, False, False]  # nobody has watched it since


async def test_a_proof_is_stamped_after_the_trades_it_speaks_of(db) -> None:  # noqa: F811
    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Beating(clock, 4)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.clock = (lambda: clock[0]), (lambda: at(clock[0]))
    run.proofs, flush, written = wp.ProofStore(db), run._flush, [0.0]

    async def slow() -> None:
        await flush()
        clock[0] += 5  # the store takes its time
        written.append(clock[0])

    run._flush = slow  # type: ignore[method-assign]
    await run.session()
    found = await rows_of(db)
    stamps = {(dc.utc(r.recorded_at) if hasattr(dc, "utc") else r.recorded_at) for r in found}
    ends = {at(x).replace(tzinfo=None) for x in written}
    assert found and {x.replace(tzinfo=None) for x in stamps} <= ends


async def test_a_ledger_that_knows_no_extension_ends_as_before(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Loud(clock)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), 500_000
    assert await run.session() == "SESSION_BYTES"


# ------------------------------------------------- silence, here and in the simulation


class Silent(QuietConnection):
    """Confirms every subscription and never sends a trade; ticks as fast as the reader."""

    def __init__(self, clock: list[float], stop: asyncio.Event, until: float, **kw: bool) -> None:
        super().__init__(clock)
        self.stop, self.until, self.dead = stop, until, kw.get("dead", False)

    async def send(self, text: str) -> None:
        if self.dead and self.clock[0] > 0:
            return  # the other end is gone, and nothing says so
        await super().send(text)

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        self.clock[0] += dc.TICK_SECONDS
        if self.clock[0] >= self.until:
            self.stop.set()
        raise TimeoutError


async def test_repeated_silence_costs_the_same_here_and_in_the_simulation(db) -> None:  # noqa: F811
    for n in range(48):
        await candidate(db, key(f"silent{n}"))
    policy, until = watchpolicy.POLICIES["REFILL"], 1_000.0
    clock, stop = [0.0], asyncio.Event()
    connection = Silent(clock, stop, until)
    run = watcher(db, FakePort([connection]), FakeLedger(allow=1), stop)
    run.monotonic, run.policy, run.slots = (lambda: clock[0]), policy, dc.WATCH_SLOTS
    run.clock = lambda: T0 + timedelta(seconds=clock[0])
    assert await run.session() == "STOPPED"  # answers keep it alive, however often it is silent
    rounds = connection.sent.count("logsSubscribe") / dc.WATCH_SLOTS

    quiet = [scenarios.Trace("fresh", 5_000.0, 0, (), (), ())]
    day = scenarios.Day()
    pool = dict.fromkeys(scenarios.CLASSES, quiet)
    scenarios._connection(
        random.Random(1), pool, scenarios.Setup(policy), scenarios.Prices(552.0, 3_363.0),
        day, until, 0,
    )  # fmt: skip
    # The reader waits one tick more than the rule: at most that much per round.
    assert abs(day.watches / dc.WATCH_SLOTS - rounds) <= 1
    assert rounds == until // (policy.refill_after + dc.TICK_SECONDS) + 1
    assert day.outcomes == {"DAY_ENDED": 1} and day.trades == 0


async def test_a_dead_connection_is_given_up_after_its_refills(db) -> None:  # noqa: F811
    for n in range(24):
        await candidate(db, key(f"dead{n}"))
    clock, stop = [0.0], asyncio.Event()
    gate = FakeLedger(allow=1)
    run = watcher(db, FakePort([Silent(clock, stop, 9_000.0, dead=True)]), gate, stop)
    run.monotonic, run.policy = (lambda: clock[0]), watchpolicy.POLICIES["REFILL"]
    run.clock = lambda: T0 + timedelta(seconds=clock[0])
    assert await run.session() == "IDLE" and not stop.is_set()
    rule = watchpolicy.POLICIES["REFILL"]
    assert clock[0] <= (rule.max_refills + 1) * (rule.refill_after + 2 * dc.TICK_SECONDS)
    assert len(gate.settled) == 1  # one reservation, no new one for the refills


async def test_a_refused_subscription_proves_nothing(db) -> None:  # noqa: F811
    class Refusing(QuietConnection):
        async def send(self, text: str) -> None:
            message = json.loads(text)
            self.sent.append(message["method"])
            self.inbox.append(json.dumps({"id": message["id"], "error": {"code": -32_005}}))

    await prepare(db)
    await candidate(db, TOKEN)
    clock = [0.0]
    run = watcher(db, FakePort([Refusing(clock)]), FakeLedger(allow=1), asyncio.Event())
    run.monotonic, run.proofs = (lambda: clock[0]), wp.ProofStore(db)
    await run.session()
    async with db() as session:
        assert await wp.running(session, [TOKEN]) == []
        assert await wp.finals(session, [TOKEN]) == []


# ------------------------------------------ what the review of 1 January 2027 found


def test_the_last_moments_before_a_trigger_are_proven_by_the_trades_alone() -> None:
    def link(moment: float, written: float, chained: bool) -> windows.Link:
        return windows.Link(at(moment), at(written), chained)

    running = [proof(0, 397, 402)]
    for chained, known in ((True, at(403)), (False, None)):
        market = windows.Market(
            TOKEN, [link(390, 392, True), link(399, 401, True), link(400, 403, chained)], running
        )
        assert market.watch(at(100), at(400)) == known
    late = windows.Market(TOKEN, [link(390, 392, True), link(400, 403, True)], [
        proof(0, 397, 402, final=True),
    ])  # fmt: skip
    assert late.watch(at(100), at(400)) is None  # the watch had ended: nobody saw the rest


class Large(Loud):
    size = 1_000_000

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        self.clock[0] += 1
        return json.dumps({"id": 9_999, "result": "x" * self.size})


async def test_frames_larger_than_an_extension_never_outrun_what_is_reserved(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock, gate = [0.0], Extending(30)
    run = watcher(db, FakePort([Large(clock)]), gate, asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), 500_000
    assert await run.session() == "SESSION_BYTES"
    reserved = run.session_bytes + 30 * 500_000
    assert reserved - 1_000_000 <= gate.settled[0][0] <= reserved + Large.size + 1_000


async def test_being_cancelled_in_one_settlement_leaves_no_other_open(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock, gate, done = [0.0], Extending(3), list[str]()

    async def settle(reservation: Any, **kw: Any) -> None:
        done.append(kw["outcome"])
        if done.count("EXTENDED") == 1:
            raise asyncio.CancelledError

    gate.settle_session = settle  # type: ignore[method-assign]
    run = watcher(db, FakePort([Loud(clock)]), gate, asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), 500_000
    with pytest.raises(asyncio.CancelledError):
        await run.session()
    assert done == ["SESSION_BYTES:EXTENDED", *["EXTENDED"] * 3]


async def test_a_ledger_that_fails_to_extend_ends_the_connection_as_usual(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    clock, gate = [0.0], Extending(3)

    async def away(_: int) -> Any:
        raise OSError("away")

    gate.extend_session = away  # type: ignore[method-assign]
    run = watcher(db, FakePort([Loud(clock)]), gate, asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), 500_000
    assert await run.session() == "SESSION_BYTES"  # and no fault of the connection
    assert run.status.errors["EXTENSION_NOT_RESERVED"] == 1 and len(gate.settled) == 1


@pytest.mark.parametrize(
    ("margin", "extend", "told"),
    [
        (0, 0, "SESSION_BYTES"),
        (500_000, 0, "SESSION_BYTES:KEPT"),
        (0, 500_000, "SESSION_BYTES:KEPT"),
        (0, 500_001, "SESSION_BYTES:EXTENDED"),
    ],
)
async def test_a_connection_that_was_no_full_one_is_settled_as_such(
    db,  # noqa: F811
    margin: int,
    extend: int,
    told: str,
) -> None:
    await candidate(db, TOKEN)
    clock, gate = [0.0], Extending(1 if told.endswith("EXTENDED") else 0)
    settle, names = gate.settle_session, list[str]()

    async def noted(reservation: Any, **kw: Any) -> None:
        names.append(kw["outcome"])
        await settle(reservation, **kw)

    gate.settle_session = noted  # type: ignore[method-assign]
    run = watcher(db, FakePort([Loud(clock)]), gate, asyncio.Event())
    run.monotonic, run.extend_bytes = (lambda: clock[0]), extend
    run.policy = WatchPolicy("M", "M", margin_bytes=margin) if margin else None
    assert await run.session() == "SESSION_BYTES"
    assert names[0] == told and names[1:] == ["EXTENDED"] * told.endswith("EXTENDED")


@pytest.mark.parametrize(("margin", "extend", "size"), [(2_000_000, 0, 2_000_000), (0, 1, 16_000)])
async def test_a_connection_that_could_read_nothing_is_never_paid_for(
    db,  # noqa: F811
    margin: int,
    extend: int,
    size: int,
) -> None:
    await candidate(db, TOKEN)
    gate = FakeLedger(allow=5)
    run = watcher(db, FakePort([]), gate, asyncio.Event())
    run.policy = WatchPolicy("M", "M", margin_bytes=margin)
    run.extend_bytes, run.session_bytes = extend, size
    assert await run.session() == "MARGIN_NEEDS_MORE_BYTES"
    assert gate.allow == 5 and not gate.settled


async def test_what_is_no_message_counts_while_it_arrives(db) -> None:  # noqa: F811
    """Pings reach the socket and never the reader."""

    class Pinged(QuietConnection):
        taken_bytes = 0

        async def recv(self) -> str:
            await asyncio.sleep(0)
            if self.inbox:
                return self.inbox.pop(0)
            self.clock[0] += 1
            self.taken_bytes += 500_000
            raise TimeoutError

    await candidate(db, TOKEN)
    clock, gate = [0.0], FakeLedger(allow=1)
    connection = Pinged(clock)

    class Limited(FakePort):
        def limited(self, _: int) -> Any:
            return self

    run = watcher(db, Limited([connection]), gate, asyncio.Event())
    run.monotonic = lambda: clock[0]
    run.policy = WatchPolicy("F", "F", frame_bytes=32_768)
    assert await run.session() == "SESSION_BYTES"
    assert gate.settled[0][0] <= run.session_bytes and clock[0] < dc.IDLE_SECONDS


@pytest.mark.parametrize("reason", ["FRESH", "COMPARISON"])
async def test_a_held_position_keeps_its_market_whatever_it_was_picked_for(
    db,  # noqa: F811
    reason: str,
) -> None:
    run = watcher(db, FakePort([]), FakeLedger(allow=0), asyncio.Event())
    run.policy = watchpolicy.POLICIES["EFFICIENT"]
    ended = list[str]()

    async def end(_: Any, one: dc.Watch, why: str, __: datetime) -> None:
        ended.append(why)
        run.watches.pop(one.mint)

    run._end = end  # type: ignore[method-assign]
    run.watches[TOKEN] = watch(reason=reason, started_at=at(0))
    run.held[TOKEN] = at(1_000)
    await run._end_due(None, at(900))
    assert ended == [] and TOKEN in run.watches
    await run._end_due(None, at(1_001))
    assert ended == ["QUIET"]


async def test_a_refill_gives_up_every_slot_but_the_one_of_a_position(db) -> None:  # noqa: F811
    """A silent socket observes nothing, whatever a market was promised: so the simulation
    has it, and so the rule of the holdout was written down. Only a position stays."""
    for n in range(8):
        await candidate(db, key(f"refill{n}"))
    clock, stop = [0.0], asyncio.Event()
    run = watcher(db, FakePort([Silent(clock, stop, 100.0)]), FakeLedger(allow=1), stop)
    run.monotonic, run.slots = (lambda: clock[0]), 4
    run.clock = lambda: T0 + timedelta(seconds=clock[0])
    rule = watchpolicy.POLICIES["REFILL"]
    run.policy = WatchPolicy(
        "R", "R", refill_after=rule.refill_after, max_refills=3, hold_seconds=600, hold_trades=0
    )
    begin, ended, end = run._start_watches, list[tuple[str, str, str]](), run._end

    async def started(connection: Any, now: datetime) -> None:
        await begin(connection, now)
        if not run.held:
            run.held[next(iter(run.watches))] = T0 + timedelta(hours=1)

    async def noted(connection: Any, one: dc.Watch, why: str, now: datetime) -> None:
        ended.append((one.mint, one.reason, why))
        await end(connection, one, why, now)

    run._start_watches, run._end = started, noted  # type: ignore[method-assign]
    assert await run.session() == "STOPPED"
    quiet = [(mint, reason) for mint, reason, why in ended if why == "QUIET"]
    (position,) = run.held
    assert len(quiet) == 3 and position not in {mint for mint, _ in quiet}
    assert "COMPARISON" in {reason for _, reason in quiet}
