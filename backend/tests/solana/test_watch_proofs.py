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

from src.solana.efficiency import scenarios
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets import watchpolicy
from src.solana.wallets import watchproof as wp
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
    # Ten minutes may have passed: only the last frame counts.
    assert wp.reached(watch(confirmed_at=at(10)), at(70)) == at(70)


def test_a_trade_that_could_not_be_decoded_ends_the_proof_for_good() -> None:
    blind = watch(confirmed_at=at(0), blind_at=at(120))
    assert wp.reached(blind, at(400)) == at(120)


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
    assert await note(12, 13, traded=True) == 1
    assert await note(40, 41) == 1
    assert [utc(r.confirmed_until) for r in await rows_of(db)] == [at(5), at(12), at(40)]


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
        self.beats = beats

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        self.clock[0] += 30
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
    assert proven == [(at(0), at(200)), (at(230), at(400))]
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
    assert tried == ["SESSION_BYTES", "EXTENDED", "EXTENDED"]
    assert run.status.errors["EXTENSION_NOT_SETTLED"] == 1


async def test_a_refused_request_forgets_no_running_market(db) -> None:  # noqa: F811
    await candidate(db, TOKEN)
    gate = FakeLedger(allow=0)
    gate.wanted = ()  # type: ignore[attr-defined]
    run = watcher(db, FakePort([]), gate, asyncio.Event())
    run.running, told = True, []
    for _ in range(2):
        assert await run.session() == "BUDGET"
        told.append(gate.wanted)  # type: ignore[attr-defined]
    assert told[0] == told[1] and "RUNNING" in told[0] and run.running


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
