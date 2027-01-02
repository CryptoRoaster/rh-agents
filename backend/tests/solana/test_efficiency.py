"""Efficiency and timing: the plans, the policies, the time model, detection, simulation.

SYNTHETIC FIXTURES only, no provider. The tests with a database use the two stores of
`test_signal_store` (SQLite, or PostgreSQL when TEST_DATABASE_URL is set).
"""

from __future__ import annotations

import asyncio
import json
import random
import statistics
import threading
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select, update

from src.solana.efficiency import (
    baseline,
    cli,
    detect,
    holdout,
    load,
    observation,
    priority,
    protocols,
    reference,
    replay,
    report,
    scenarios,
    stages,
    study,
)
from src.solana.efficiency.knowledge import Checks
from src.solana.efficiency.observation import Course, Pause, Watched
from src.solana.hub import efficiency as hub
from src.solana.signals import rules, runner, sources, timing
from src.solana.signals.contracts import State
from src.solana.signals.marketport import Book
from src.solana.signals.timing import Available, Basis, Case, Class
from src.solana.signals.views import NotAvailable
from src.solana.wallets import dayplan, watchpolicy
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets.exits.evidence import Watch as exits_watch
from src.solana.wallets.research.history import utc
from tests.solana.signal_support import (
    MINT,
    SOL,
    consensus_market,
    deep_start,
    filler,
    reading,
    recorded,
    subject,
    wallet,
)
from tests.solana.test_intelligence_hub import BASE, client, real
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
from tests.solana.test_signal_store import WHEN, Pair, dump, fill, pair  # noqa: F401
from tests.solana.test_strategy_research import NOW
from tests.solana.test_wallet_analytics import _seed

DAY = datetime(2027, 1, 5, tzinfo=UTC)
LIMIT, COST = 2_000, 41


def at(seconds: float) -> datetime:
    return DAY + timedelta(seconds=seconds)


# ------------------------------------------------------------- how a day is released


def course(pacing: dayplan.Pacing, *, starts_at: int = 0, busy: int = 900) -> list[float]:
    """The starts of connections when every one is taken as soon as the plan allows."""
    clock, used, last, starts = float(starts_at), 0, None, list[float]()
    step, before = None, 0
    while clock < 86_400:
        now = at(clock)
        if step != dayplan.step_of(pacing, now):
            step, before = dayplan.step_of(pacing, now), used
        if dayplan.allowance(
            pacing, LIMIT, now, used=used, cost=COST, last_start=last, before=before
        ) >= (used + COST):
            used, last = used + COST, now
            starts.append(clock)
            clock += busy
        else:
            clock = (dayplan.next_release(pacing, now) - DAY).total_seconds()
    assert used <= LIMIT
    return starts


@pytest.mark.parametrize("key", list(dayplan.PLANS))
def test_no_plan_ever_releases_more_than_the_day(key: str) -> None:
    plan = dayplan.PLANS[key]
    for busy in (1, 60, 900, 4_000):
        for start in (0, 40_000, 86_000):
            course(plan, starts_at=start, busy=busy)
    draw = random.Random(1)
    for _ in range(500):
        used = draw.randrange(0, LIMIT + 1)
        released = dayplan.allowance(
            plan, LIMIT, at(draw.uniform(0, 86_399)), used=used, cost=COST,
            last_start=draw.choice([None, at(0)]), before=draw.randrange(0, used + 1),
        )  # fmt: skip
        assert released <= LIMIT


def test_the_first_plan_is_the_running_rule() -> None:
    for second in range(0, 86_400, 613):
        ours = dayplan.allowance(dayplan.PLANS["HOURLY"], LIMIT, at(second), used=0, cost=COST)
        assert ours == dc.paced_allowance(LIMIT, at(second))


def test_the_even_plan_has_no_long_pause_and_no_burst_after_waiting() -> None:
    even = course(dayplan.PLANS["SPREAD"])
    gaps = [b - a for a, b in zip(even, even[1:], strict=False)]
    assert len(even) == LIMIT // COST and max(gaps) < 2_000 and min(gaps) >= 900
    late = course(dayplan.PLANS["SPREAD"], starts_at=43_200)
    assert min(b - a for a, b in zip(late, late[1:], strict=False)) >= 880


def test_only_one_connection_is_saved_up() -> None:
    """Ten hours without a connection: the plan as it runs takes up all of them at once."""
    plain = course(dayplan.PLANS["HOURLY"], starts_at=36_000, busy=60)
    saved = course(dayplan.PLANS["CARRY"], starts_at=36_000, busy=60)
    in_the_first_hour = [sum(1 for x in own if x < 39_600) for own in (plain, saved)]
    share = -(-LIMIT // 24)
    assert in_the_first_hour == [11 * LIMIT // 24 // COST, (share + 41) // COST]
    assert in_the_first_hour[1] < in_the_first_hour[0]
    with pytest.raises(ValueError, match="BEFORE"):  # it cannot tell without, and says so
        dayplan.allowance(dayplan.PLANS["CARRY"], LIMIT, at(36_000), used=0, cost=COST)


def test_the_reserve_is_kept_until_its_hour() -> None:
    plan = dayplan.PLANS["RESERVE"]
    before = dayplan.allowance(plan, LIMIT, at(17 * 3_600), used=1_790, cost=COST)
    after = dayplan.allowance(plan, LIMIT, at(18 * 3_600 + 60), used=1_790, cost=COST)
    assert before < 1_790 + COST <= after


# ---------------------------------------------------------------- which market stays


def watch(**kw: Any) -> dc.Watch:
    found = dc.Watch(TOKEN, OTHER, "STANDARD", "FRESH", NOW)
    for key, value in kw.items():
        setattr(found, key, value)
    return found


def test_a_market_of_failed_transactions_makes_room_and_a_productive_one_stays() -> None:
    policy = watchpolicy.POLICIES["EFFICIENT"]
    now = NOW + timedelta(seconds=30)
    assert watchpolicy.ends_early(policy, watch(messages=149, trades=0), now) is None
    assert watchpolicy.ends_early(policy, watch(messages=200, trades=2), now) == "LOW_YIELD"
    assert watchpolicy.ends_early(policy, watch(messages=200, trades=40), now) is None
    busy = watch(messages=90, trades=30, last_trade_at=now)
    assert watchpolicy.goes_on(policy, busy, now, "FIRST_LOOK_DONE")
    assert not watchpolicy.goes_on(policy, busy, now, "QUIET")
    assert not watchpolicy.goes_on(policy, busy, now + timedelta(seconds=90), "FIRST_LOOK_DONE")


@pytest.mark.parametrize("policy", [None, watchpolicy.POLICIES["EFFICIENT"]])
async def test_the_watcher_changes_only_with_a_policy(db, policy) -> None:  # noqa: F811
    for mint in (TOKEN, OTHER):
        await candidate(db, mint)
    clock = [0.0]
    connection, gate = QuietConnection(clock), FakeLedger(allow=1)
    run = watcher(db, FakePort([connection]), gate, asyncio.Event())
    assert run.policy is None  # the running operation gives none
    run.policy, run.monotonic = policy, lambda: clock[0]
    assert await run.session() == "IDLE"
    assert (connection.sent.count("logsSubscribe") > 1) is (policy is not None)
    assert gate.allow == 0 and len(gate.settled) == 1  # one reservation either way


async def test_the_draw_by_chance_is_never_ended_by_what_it_shows(db) -> None:  # noqa: F811
    """It is the sample other choices are judged against."""
    policy = watchpolicy.WatchPolicy("T", "T", yield_messages=75, yield_share=0.1)
    run = watcher(db, FakePort([]), FakeLedger(allow=0), asyncio.Event())
    await candidate(db, TOKEN)
    run.policy, left = policy, dict[str, bool]()
    for reason in ("FRESH", "COMPARISON", "REWATCH"):
        run.watches = {TOKEN: dc.Watch(TOKEN, OTHER, "STANDARD", reason, NOW, NOW, 500, 1)}
        run.watches_before = {TOKEN: 0}
        await run._end_due(None, NOW + timedelta(seconds=30))
        left[reason] = TOKEN in run.watches
    assert left == {"FRESH": False, "COMPARISON": True, "REWATCH": False}
    flood = [scenarios.Trace(kind, 300.0, 900, (), (), ()) for kind in scenarios.CLASSES]
    for trace in flood:  # and in the simulation
        rule = watchpolicy.rules_for(policy, scenarios.REASON_OF[trace.kind])
        assert (scenarios.cut(trace, rule) == 300.0) is (trace.kind == "comparison")


async def test_a_limit_ends_a_watch_whatever_the_policy(db) -> None:  # noqa: F811
    run = watcher(db, FakePort([]), FakeLedger(allow=0), asyncio.Event())
    policy = watchpolicy.POLICIES["EFFICIENT"]
    run.held[TOKEN] = NOW + timedelta(hours=1)
    for end in ("GRADUATED", "STORM_CAP", "WATCH_TIME"):
        assert run._by_policy(policy, watch(), end, NOW) == end
        assert not run._kept(watch(), end, NOW)
    assert run._kept(watch(), "QUIET", NOW)  # a begun position stays
    assert not run._kept(watch(), "QUIET", NOW + timedelta(hours=2)) and not run.held
    assert run._by_policy(policy, watch(), "QUIET", NOW) == "QUIET"


# ------------------------------------------------------------ what was really observed


def test_overlaps_count_once_and_nothing_stands_for_unknown_trades() -> None:
    watches = [Watched("a", at(0), at(600), trades=3), Watched("b", at(300), at(900))]
    found = observation.coverage(watches, DAY, at(3_600), slots=4, connected=[(at(0), at(1_000))])
    assert found["covered_seconds"] == 900 and found["share"] == 0.25
    assert found["market_hours"] == round(1_200 / 3_600, 2)
    assert found["slot_use"] == 0.3 and found["trade_coverage_total"] == "UNKNOWN"
    assert found["at_least"]["600"] == 2 and found["at_least"]["900"] == 0
    assert observation.coverage([], DAY, DAY, slots=4)["share"] is None  # not zero


def test_a_gap_is_never_an_observed_silence() -> None:
    course = Course(
        "a", [Watched("a", at(100), at(400))], trades=[at(150)], breaks=[],
        pauses=[Pause(at(500), at(700), "BUDGET_PAUSE")], recorded_from=at(50),
    )  # fmt: skip
    assert course.state(at(120), at(200)) == observation.OBSERVED
    assert course.state(at(200), at(300)) == observation.QUIET
    assert course.state(at(350), at(450)) == observation.PARTIAL
    assert course.state(at(550), at(600)) == observation.BUDGET_PAUSE
    assert course.state(at(800), at(900)) == observation.NOT_OBSERVED
    assert course.state(at(0), at(40)) == observation.UNKNOWN
    assert course.provable(at(200)) and not course.provable(at(399))
    broken = replace_course(course, breaks=[at(180)])
    assert broken.state(at(120), at(200)) == observation.PARTIAL and not broken.provable(at(200))


def replace_course(course: Course, **kw: Any) -> Course:
    own = {k: getattr(course, k) for k in ("mint", "watches", "trades", "breaks", "pauses",
                                           "recorded_from")}  # fmt: skip
    return Course(**{**own, **kw})


def test_nothing_is_divided_by_nothing() -> None:
    assert baseline.per(82.0, 0)["reason"] == "NOTHING_TO_DIVIDE_BY"
    assert baseline.per(None, 5)["state"] == "NOT_DETERMINABLE"
    assert baseline.per(82.0, 4)["value"] == 20.5
    assert baseline.quantiles([])["p99"] is None
    assert baseline.quantiles([3.0, 1.0, 2.0])["p50"] == 2.0


# ----------------------------------------------------------------------- time model


def case(**kw: Any) -> Case:
    base: dict[str, Any] = {
        "signal_at": at(0), "valid_until": at(120),
        "evidence": timing.Available(at(2), Basis.PROVEN, "wi_trades"),
        "decided_at": at(3), "persisted_at": at(4),
    }  # fmt: skip
    return Case(**{**base, **kw})


@pytest.mark.parametrize(
    ("changes", "delay", "price", "expected"),
    [
        ({}, 30, True, Class.ON_TIME),
        ({"persisted_at": at(90)}, 30, True, Class.ON_TIME),  # exactly at the end
        ({"persisted_at": at(90.001)}, 30, True, Class.LATE),
        ({"persisted_at": at(119.9)}, 0, True, Class.ON_TIME),  # just before the end
        ({"persisted_at": at(120)}, 0, True, Class.ON_TIME),
        ({"persisted_at": at(120.1)}, 0, True, Class.EXPIRED_BEFORE_PERSISTENCE),
        ({"decided_at": at(121), "persisted_at": at(122)}, 0, True, Class.EXPIRED_BEFORE_DECISION),
        ({"persisted_at": at(119)}, 30, True, Class.LATE),  # stored in time, entered after
        ({}, 30, False, Class.UNEXECUTABLE),
        ({}, 30, None, Class.UNEXECUTABLE),  # an unknown price is none
        ({"persisted_at": None}, 30, True, Class.INSUFFICIENT),
        ({"decided_at": at(5), "persisted_at": at(4)}, 30, True, Class.CONTRADICTORY),
        ({"decided_at": at(-1)}, 30, True, Class.CONTRADICTORY),
        (
            {
                "evidence": timing.Available(at(900), Basis.PROVEN, "history"),
                "decided_at": at(901), "persisted_at": at(902),
            },
            30, True, Class.RECONSTRUCTED,
        ),
    ],
)  # fmt: skip
def test_the_boundaries_of_the_validity(changes, delay, price, expected) -> None:
    assert timing.classify(case(**changes), delay=delay, price_proven=price) is expected


def test_no_entry_before_evidence_decision_and_storage() -> None:
    assert case().earliest_executable_at == at(4)
    assert timing.entry_at(case(persisted_at=at(50)), 30) == at(80)
    assert timing.entry_at(case(persisted_at=None), 30) is None


def test_the_same_stamp_in_two_sources_is_not_yet_available() -> None:
    row = timing.available(recorded_at=at(10), bound=timedelta(0), source="mi")
    assert not row.before(at(10)) and row.before(at(10.001))
    assert timing.available(recorded_at=at(10), source="mi").at is None  # no bound: unknown
    run = timing.available(recorded_at=at(10), committed_by=at(40), source="mi")
    assert run.at == at(40) and run.basis is Basis.BOUNDED
    missing = timing.together([row, timing.available(recorded_at=None, source="x")])
    assert missing.at is None and missing.basis is Basis.UNKNOWN


def signal(**kw: Any) -> study.Signal:
    base: dict[str, Any] = {
        "key": "k", "strategy": "A", "mint": TOKEN, "signal_at": at(0), "received_at": at(1),
        "decided_at": at(2), "persisted_at": at(3), "checks": {"security": "PASS"},
        "supported": True,
    }  # fmt: skip
    return study.Signal(**{**base, **kw})


def test_a_market_evaluation_counts_from_the_end_of_its_run() -> None:
    early = signal(market_at=at(0.5), market_done=at(40))
    found = study.case_of(early)
    # The end of the run is only the latest: it neither moves the decision nor disproves it.
    assert found.evidence.at == at(40) and found.earliest_executable_at is None
    assert (found.decided_at, found.persisted_at) == (at(2), at(3))
    told = timing.classify(found, delay=30, price_proven=True)
    assert told is Class.ORDER_NOT_PROVEN
    open_run = study.case_of(signal(market_at=at(0.5)))
    assert open_run.evidence.at is None  # a run that never ended proves nothing
    assert timing.classify(open_run, delay=30, price_proven=True) is Class.INSUFFICIENT


def test_a_cause_stands_alone_only_when_nothing_else_holds_the_signal_back() -> None:
    found = study.causes(
        [
            signal(checks={"security": "UNKNOWN", "exit": "PASS"}),
            signal(key="b", checks={"security": "UNKNOWN", "venue": "REJECTED"}),
        ]
    )
    rows = {r["check"]: r for r in found["rows"]}
    assert (rows["security"]["affected"], rows["security"]["alone"]) == (2, 1)
    assert rows["venue"]["alone"] == 0
    # The refused one would not be saved by an answer.
    assert found["undecided_by_remedy"]["A"]["FASTER_READING"] == 1


def test_every_check_has_a_remedy() -> None:
    from src.solana.signals.gates import NAMES

    assert set(study.REMEDY) == set(NAMES) and set(study.REMEDY.values()) <= set(study.REMEDIES)


# ------------------------------------------------------------------------ protocols


def test_the_protocols_in_force_are_unchanged_and_the_new_ones_not_frozen() -> None:
    assert len(protocols.unchanged()) == 7 and all(protocols.unchanged().values())
    for name, plan in protocols.proposals().items():
        assert plan["state"] == "NOT_FROZEN" and plan["id"].startswith(name)
        assert plan["id"] not in protocols.IN_FORCE.values()
        assert plan["against"] and "TIME_60" not in plan["against"]


# ------------------------------------------------------------------ safety readings


def test_a_reading_is_asked_once_and_only_when_it_can_still_decide() -> None:
    now = NOW
    end = now + timedelta(seconds=60)
    only = priority.Want("a", frozenset({"security"}), expires_at=end)
    more = priority.Want("b", frozenset({"security", "creator"}), expires_at=end)
    late = priority.Want("c", frozenset({"security"}), expires_at=now + timedelta(seconds=1))
    refused = priority.Want("d", frozenset({"security"}), refused=True, expires_at=end)
    idle = priority.Want("e", last_trade_at=now)
    wants = [idle, more, late, refused, only, only]
    assert priority.choose(wants, {}, now, room=10) == ["a", "b", "e"]
    assert priority.choose(wants, {}, now, room=1) == ["a"]
    failed = replace(reading(0, "FAIL"), known_at=now - timedelta(days=2))
    assert "a" not in priority.choose(wants, {"a": [failed]}, now, room=10)
    passed = replace(reading(0), known_at=now - timedelta(seconds=60))
    assert "a" not in priority.choose(wants, {"a": [passed]}, now, room=10)


# -------------------------------------------------------------------- SOL in dollars


def test_a_dollar_price_needs_markets_traded_against_both() -> None:
    def quotes(mint: str, dollars: str, sol: str) -> list[reference.Quote]:
        return [
            reference.Quote(mint, at(n * 10), kind, Decimal(value))
            for n in range(6)
            for kind, value in ((True, dollars), (False, sol))
        ]

    now = at(60)
    alone = [q for q in quotes("a", "0.0002", "0.001") if q.dollar]
    assert reference.derive(alone, now)["reason"] == "NO_MARKET_TRADED_AGAINST_BOTH"
    assert reference.derive([], now)["reason"] == "NO_DOLLAR_QUOTE"
    one = quotes("a", "0.0002", "0.001")
    assert reference.derive(one, now)["reason"] == "TOO_FEW_FRESH_PAIRS"  # one market
    both = [*one, *quotes("b", "0.0004", "0.002")]
    assert Decimal(reference.derive(both, now)["price"]) == Decimal(200)
    assert reference.derive(both, now + timedelta(hours=1))["state"] == "NOT_DERIVABLE"
    apart = [*one, *quotes("b", "0.0008", "0.002")]
    assert reference.derive(apart, now)["reason"] == "PRICES_DISAGREE"


# ----------------------------------------------------------------------- simulation


def traces(count: int = 30, **kw: Any) -> list[scenarios.Trace]:
    return [
        scenarios.Trace(
            kind, 300.0, 60, (10.0, 200.0), (10.0, 200.0), (10.0,),
            (scenarios.Raised(20.0, "A", Checks(), Checks(), n % 2 == 0, True),),
            mint=f"{kind}{n}", **kw,
        )
        for kind in scenarios.CLASSES
        for n in range(count)
    ]  # fmt: skip


PRICES = scenarios.Prices(552.0, 3_363.0)


def test_every_scenario_keeps_the_day_and_repeats_itself() -> None:
    pool = scenarios.grouped(traces())
    named = scenarios.scenarios(
        scenarios.Choice(watchpolicy.POLICIES["EFFICIENT"]), disconnects=0.5
    )
    assert set(named) | {"S8"} == {f"S{n}" for n in range(14)}
    for _, setup in named.values():
        found = scenarios.run(pool, setup, PRICES, days=2)
        assert found["worst_case_credits"] <= scenarios.DAY_CREDITS
        assert found == scenarios.run(pool, setup, PRICES, days=2)
        assert setup.cost == dc.estimated_credits(setup.session_bytes)  # the whole maximum


def test_nothing_is_counted_that_nobody_recorded() -> None:
    policy = watchpolicy.WatchPolicy("T", "T", yield_messages=25, yield_share=0.9)
    trace = traces()[0]
    assert scenarios.cut(trace, None) == 300.0
    end = scenarios.cut(trace, policy)
    day = scenarios.Day()
    slot = scenarios._Slot(trace, end, age=end)
    scenarios._close(day, slot, scenarios.Setup())
    assert end < 200 and day.trades == 1  # the later trade is lost, not assumed
    longer = scenarios.Day()
    scenarios._close(longer, scenarios._Slot(trace, 900.0, age=900.0), scenarios.Setup())
    assert longer.trades == 2 and longer.assumed_seconds == 600


def test_a_busy_market_cut_off_goes_on_busy() -> None:
    storm = scenarios.Trace("fresh", 60.0, 600, (), (), (), censored=True)
    quiet = [scenarios.Trace("fresh", 900.0, 0, (), (), ()) for _ in range(30)]
    until = scenarios._life(random.Random(1), quiet, storm, None)
    assert until == dc.STORM_MESSAGES / 10  # its own flow, up to the storm limit


def test_a_target_needs_the_lower_end_after_the_known_optimism() -> None:
    share = {"mean": 0.70, "low": 0.62, "high": 0.8}
    keys = ("market_hours", "market_hours_with_trades", "credits", "markets", "usable_trades",
            "new_wallets", "signals")  # fmt: skip
    results = {"S9": {"time_share": share, **{k: share for k in keys}}}
    states = [x["state"] for x in scenarios.targets(results)]
    assert states == ["SIMULATED_REACHED", "SIMULATED_REACHED", "NOT_REACHED", "NOT_REACHED"]
    assert scenarios.targets(results, 1.3)[0]["state"] == "NOT_REACHED"
    assert scenarios.targets(results, 1.3)[0]["by_the_mean_only"] == ["S9"]


# ------------------------------------------------------------------------ detection


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


async def arrive(source: Any, now: datetime) -> list[str]:
    """One consensus market whose trades have just been received."""
    rows = consensus_market()
    await _seed(source, rows)
    async with source.begin() as session:
        await session.execute(update(t.trades).values(imported_at=now))
    return sorted({str(r["mint"]) for r in rows})


async def test_the_detector_finds_what_the_reference_finds_and_nothing_twice(
    pair: Pair,  # noqa: F811
) -> None:
    last = max(r["event_time"] for r in consensus_market())
    clock = Clock(last + timedelta(seconds=2))
    (mint,) = await arrive(pair.source, clock.now)
    pair.writes.clear()
    sink = detect.MemorySink()
    run = detect.Detector(detect.DatabaseFeed(pair.source), sink, clock.now, clock)
    assert await run.poll() == 1 and await run.step() > 0
    async with pair.source() as session:
        loaded = await sources.load(session, [mint], await sources.hints(session))
    full = detect.examine(mint, loaded, lambda _: False, clock.now)
    assert set(sink.found) == {c.key for c in full}
    assert await run.poll() == 0  # nothing new: the market is not read again
    for found in sink.found.values():
        assert found.seen_at <= found.detected_at <= (found.persisted_at or clock.now)
        assert found.decided_at is None or found.decided_at >= found.received_at
        assert found.state is not State.PAPER_OPEN
    # After a restart the overlap reads the market again and finds nothing new.
    again = detect.Detector(detect.DatabaseFeed(pair.source), sink, clock.now, clock)
    await again.resume()
    await again.poll()
    assert await again.step() == 0 and again.counts["duplicates"] == 0
    assert pair.writes == []  # the source is only read


class ListFeed:
    def __init__(self, mints: Sequence[str]) -> None:
        self.mints, self.fail, self.loads = list(mints), False, list[str]()

    async def changes(self, since: datetime) -> tuple[list[detect.Change], datetime]:
        return [detect.Change(m, frozenset({1})) for m in self.mints], NOW

    async def load(self, mint: str) -> sources.Loaded:
        self.loads.append(mint)
        if self.fail:
            raise ConnectionError("away")
        return sources.Loaded({}, {}, {}, None, {}, set())  # type: ignore[arg-type]


async def test_a_full_queue_holds_the_mark_and_loses_nothing() -> None:
    feed, start = ListFeed([f"m{n}" for n in range(7)]), NOW - timedelta(hours=1)
    run = detect.Detector(feed, detect.MemorySink(), start, Clock(NOW), limit=3)
    assert await run.poll() == 3
    assert run.mark == start and run.counts["polls_held"] == 1
    for _ in range(4):
        while run.queue:
            await run.step()
        await run.poll()
    assert sorted(set(feed.loads)) == sorted(feed.mints) and len(feed.loads) == 7
    assert run.mark == NOW


async def test_a_fault_costs_one_market_its_turn_and_is_tried_again() -> None:
    feed = ListFeed(["a"])
    clock = Clock(NOW)
    run = detect.Detector(feed, detect.MemorySink(), NOW, clock)
    feed.fail = True
    await run.poll()
    await run.step()
    assert run.failed and run.counts["failed:ConnectionError"] == 1
    feed.fail = False
    await run.poll()
    await run.step()
    assert feed.loads == ["a", "a"] and not run.failed
    feed.fail = True
    run.prints.clear()
    await run.poll()
    await run.step()
    clock.now += detect.GIVE_UP + timedelta(seconds=1)
    feed.mints = []
    await run.poll()
    assert run.counts["given_up"] == 1 and not run.queue


async def test_a_waiting_signal_ends_with_its_validity_and_is_not_decided_later(
    pair: Pair,  # noqa: F811
) -> None:
    last = max(r["event_time"] for r in consensus_market())
    clock = Clock(last + timedelta(seconds=2))
    await arrive(pair.source, clock.now)
    sink = detect.MemorySink()
    run = detect.Detector(detect.DatabaseFeed(pair.source), sink, clock.now, clock)
    await run.poll()
    await run.step()
    for key, found in sink.found.items():
        run.waiting[key] = found
    waiting = len(run.waiting)
    assert waiting and await run.expire() == 0
    clock.now += timedelta(hours=1)
    assert await run.expire() == waiting and not run.waiting
    assert all(d.state is State.EXPIRED for d in sink.found.values())


async def test_a_stopped_source_never_stops_the_loop() -> None:
    class Away(ListFeed):
        async def changes(self, since: datetime) -> tuple[list[detect.Change], datetime]:
            raise ConnectionError("away")

    run = detect.Detector(Away([]), detect.MemorySink(), NOW)
    stop = asyncio.Event()
    task = asyncio.create_task(run.run(stop, poll_seconds=0.01))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert run.counts["poll_failed:ConnectionError"] >= 1


LAST = max(r["event_time"] for r in consensus_market())
# A deep market in which three independent wallets buy: with a good reading B is a signal.
DEEP = recorded(
    [
        *deep_start(-7_300), *filler(-7_000, 0),
        *((wallet(n), "BUY", SOL, s) for n, s in ((1, 30.0), (2, 45.0), (3, 60.0))),
    ]
)  # fmt: skip
END = DEEP[-1]["event_time"]
GOOD = reading(20, creator_among_top=True)


class OneMarket:
    """A feed whose rows a test changes by hand; every poll brings news."""

    def __init__(self, readings: Sequence[Any], **kw: Any) -> None:
        self.kw, self.polls = kw, 0
        self.show(readings)

    def show(self, readings: Sequence[Any]) -> None:
        one = subject(DEEP, **self.kw)
        self.loaded = sources.Loaded(
            {MINT: one}, {}, {MINT: list(readings)}, Book("UNAVAILABLE"), {MINT: 0}, set()
        )

    async def changes(self, since: datetime) -> tuple[list[detect.Change], datetime]:
        self.polls += 1
        return [detect.Change(MINT, frozenset({self.polls}))], since + detect.OVERLAP

    async def load(self, mint: str) -> sources.Loaded:
        return self.loaded


async def look(run: detect.Detector) -> None:
    await run.poll()
    await run.step()


async def test_a_signal_read_or_stored_after_its_end_is_none() -> None:
    clock, sink = Clock(END + timedelta(minutes=14)), detect.MemorySink()
    await look(detect.Detector(OneMarket([GOOD]), sink, clock.now, clock))
    late = [d for d in sink.found.values() if clock.now > d.valid_until]
    assert late and all(d.state is not State.PAPER_SIGNAL for d in sink.found.values())
    assert any(detect.OVER in str(d.decisions[-1].reason) for d in late)

    class Slow(detect.MemorySink):
        async def put(self, detection: detect.Detection) -> bool:
            clock.now += timedelta(hours=1)
            return await super().put(detection)

    clock.now, slow = END + timedelta(seconds=2), Slow()
    run = detect.Detector(OneMarket([GOOD]), slow, clock.now, clock)
    await look(run)
    assert run.counts["expired_while_stored"] >= 1
    assert all(d.state is not State.PAPER_SIGNAL for d in slow.found.values())


async def test_a_waiting_signal_survives_a_restart() -> None:
    clock, sink, feed = Clock(END + timedelta(seconds=2)), detect.MemorySink(), OneMarket([])
    first = detect.Detector(feed, sink, clock.now, clock)
    await look(first)
    assert first.waiting
    again = detect.Detector(feed, sink, clock.now, clock)
    await again.resume()
    assert set(again.waiting) == set(first.waiting)
    feed.show([replace(GOOD, known_at=END + timedelta(seconds=10))])
    clock.now = END + timedelta(seconds=12)
    await look(again)
    assert any(d.state is State.PAPER_SIGNAL for d in sink.found.values())
    clock.now += timedelta(hours=1)
    await again.expire()
    assert not again.waiting and not await sink.open()


async def test_a_store_that_fails_between_two_writes_leaves_no_late_signal() -> None:
    clock = Clock(END + timedelta(seconds=2))

    class Breaks(detect.MemorySink):
        broken = True

        async def put(self, detection: detect.Detection) -> bool:
            clock.now += timedelta(hours=1)
            return await super().put(detection)

        async def update(self, detection: detect.Detection) -> bool:
            if self.broken:
                raise ConnectionError("away")
            return await super().update(detection)

    sink, feed = Breaks(), OneMarket([GOOD])
    run = detect.Detector(feed, sink, clock.now, clock)
    await look(run)
    open_ = [d for d in sink.found.values() if d.state is State.PAPER_SIGNAL]
    assert open_ and all(d.persisted_at is None for d in open_)  # never claimed as in time
    sink.broken = False
    await look(run)  # tried again
    assert all(d.state is not State.PAPER_SIGNAL for d in sink.found.values())

    # The same with a crash instead: the next process finds and ends it.
    clock.now, sink = END + timedelta(seconds=2), Breaks()
    await look(detect.Detector(feed, sink, clock.now, clock))
    assert any(d.state is State.PAPER_SIGNAL for d in sink.found.values())
    sink.broken = False
    after = detect.Detector(feed, sink, clock.now, clock)
    await after.resume()
    await after.expire()
    assert all(d.state is not State.PAPER_SIGNAL for d in sink.found.values())


async def test_a_reading_from_the_downtime_is_looked_at_after_a_restart() -> None:
    clock, sink, feed = Clock(END + timedelta(seconds=2)), detect.MemorySink(), OneMarket([])
    await look(detect.Detector(feed, sink, clock.now, clock))
    feed.show([replace(GOOD, known_at=END + timedelta(seconds=10))])
    clock.now = END + timedelta(seconds=12)
    again = detect.Detector(feed, sink, clock.now, clock)
    await again.resume()
    await again.step()  # without any poll that would report a change
    assert any(d.state is State.PAPER_SIGNAL for d in sink.found.values())


async def test_a_reading_with_an_older_stamp_is_still_news() -> None:
    clock, sink, feed = Clock(END + timedelta(seconds=2)), detect.MemorySink(), OneMarket([])
    run = detect.Detector(feed, sink, clock.now, clock)
    await look(run)
    before = {k: list(d.decisions) for k, d in sink.found.items()}
    feed.show([replace(GOOD, known_at=END - timedelta(seconds=0.5))])
    clock.now = END + timedelta(seconds=4)
    await look(run)
    changed = [d for k, d in sink.found.items() if len(d.decisions) > len(before[k])]
    assert changed
    for d in changed:
        assert d.decisions[: len(before[d.key])] == before[d.key]  # nothing is rewritten
        assert d.decided_at is not None and d.decided_at >= clock.now
    count = run.counts["decided_again"]
    await look(run)
    assert run.counts["decided_again"] == count  # the same answer is not stored again


async def test_the_proof_of_sight_is_the_read_not_the_place_in_the_queue() -> None:
    rows = DEEP
    known = {
        (r["signature"], int(r["event_index"])): r["event_time"] + timedelta(seconds=1)
        for r in rows
    }
    clock, sink = Clock(END - timedelta(seconds=5)), detect.MemorySink()
    run = detect.Detector(OneMarket([], known=known), sink, clock.now, clock)
    await run.poll()
    clock.now = END + timedelta(seconds=3)
    await look(run)
    assert sink.found and all(d.seen_at >= d.received_at for d in sink.found.values())


async def test_a_slow_poll_still_leaves_every_round_one_market() -> None:
    class Slow(OneMarket):
        async def changes(self, since: datetime) -> tuple[list[detect.Change], datetime]:
            await asyncio.sleep(0.03)
            return await super().changes(since)

    run, stop = detect.Detector(Slow([]), detect.MemorySink(), END), asyncio.Event()
    task = asyncio.create_task(run.run(stop, poll_seconds=0.02))
    await asyncio.sleep(0.5)
    stop.set()
    await asyncio.wait_for(task, 10)
    assert run.counts["markets"] >= 1


async def test_one_end_that_cannot_be_stored_keeps_no_other_waiting() -> None:
    class Bad(detect.MemorySink):
        bad = ""

        async def update(self, detection: detect.Detection) -> bool:
            if detection.key == self.bad:
                raise ValueError("refused")
            return await super().update(detection)

    clock, sink = Clock(END + timedelta(seconds=2)), Bad()
    run = detect.Detector(OneMarket([]), sink, clock.now, clock)
    await look(run)
    bad, *others = run.waiting
    assert others
    sink.bad = bad
    clock.now += timedelta(hours=1)
    await run.expire()
    assert set(run.waiting) == {bad} and run.counts["expire_failed:ValueError"] == 1


def test_triggers_group_by_the_hints_the_research_would_use_then() -> None:
    ended = detect.Known("SAME_FUNDER", ("a", "b"), at(0), at(100))
    current = detect.Known("SAME_FUNDER", ("c", "d"), at(0))
    later = detect.Known("SAME_FUNDER", ("e", "f"), at(500))
    own = detect.Known("CREATOR_SELF_TRADE", ("g", "h"), at(0))
    hinted = detect.research_groups([ended, current, later, own], at(200)).hinted
    assert hinted == {"c", "d"}
    assert detect.research_groups([ended], at(50)).hinted == {"a", "b"}


async def test_a_row_committed_late_is_news_though_count_and_newest_stay(
    pair: Pair,  # noqa: F811
) -> None:
    rows = consensus_market()[-3:]
    await _seed(pair.source, rows)
    first, second, third = (r["signature"] for r in rows)

    async def stamp(signature: str, seconds: float) -> None:
        async with pair.source.begin() as session:
            await session.execute(
                update(t.trades)
                .where(t.trades.c.signature == signature)
                .values(imported_at=LAST + timedelta(seconds=seconds), event_time=LAST)
            )

    await stamp(first, 0)
    await stamp(second, 60)
    await stamp(third, -90_000)  # not there yet
    clock = Clock(LAST + timedelta(seconds=61))
    run = detect.Detector(detect.DatabaseFeed(pair.source), detect.MemorySink(), LAST, clock)
    assert await run.poll() == 1
    run.queue.clear()
    await stamp(third, 59)
    run.mark = LAST + timedelta(seconds=121)  # moved on by another market
    clock.now = LAST + timedelta(seconds=122)
    assert await run.poll() == 1


# -------------------------------------------------------------- measurement, its edges


def seen_with(connections: list[dict[str, Any]], *watched: observation.Watched) -> load.Observed:
    return load.Observed(at(0), [load.Watch(w, 10, None) for w in watched], {}, connections)


def link(start: int, end: int, outcome: str = "SESSION_BYTES") -> dict[str, Any]:
    return {"start": at(start), "end": at(end), "outcome": outcome, "reserved": 41}


def test_a_window_that_opens_or_stays_without_a_connection_is_a_pause() -> None:
    one = baseline.pauses(seen_with([link(-600, -60), link(2_400, 3_600)]), at(0), at(3_600))
    assert one["seconds"] == {"BUDGET": 2_400} and one["longest_seconds"] == 2_400
    assert one["outcomes"] == {"SESSION_BYTES": 1}  # the one before it is not of this window
    none = baseline.pauses(seen_with([link(-600, -60)]), at(0), at(3_600))
    assert none["seconds"] == {"BUDGET": 3_600} and none["outcomes"] == {}


def test_a_ratio_takes_only_the_part_inside_the_window() -> None:
    watched = observation.Watched("a", at(-600), at(600), "QUIET", 1)
    found = baseline.efficiency(seen_with([link(-600, 600)], watched), [], at(0), at(3_600))
    assert found["credits"]["reserved"] == 0 and found["credits"]["in_window"] == 20.5
    assert found["credits_per"]["market_hour"]["value"] == 123.0  # 20.5 credits, 600 seconds


def test_an_attempt_that_failed_at_once_still_cost_its_reservation() -> None:
    failed = [link(10, 10, "DISCONNECTED"), link(20, 20, "DISCONNECTED")]
    found = baseline.efficiency(seen_with(failed), [], at(0), at(3_600))
    assert found["credits"]["in_window"] == found["credits"]["reserved"] == 82


def test_every_recorded_message_is_paid_for() -> None:
    rng = random.Random(3)
    late = scenarios.Trace("fresh", 200.0, 40, (10.0, 190.0), (), (), silent=150.0)
    short = scenarios.Trace("fresh", 4.0, 40, (1.0,), (), ())
    for trace in (late, short):
        plain = trades = 0
        for _ in range(300):
            slot = scenarios._Slot(trace, trace.seconds)
            while slot.age < slot.until:
                a, b = slot.sent(rng, scenarios.STEP)
                plain, trades, slot.age = plain + a, trades + b, slot.age + scenarios.STEP
        assert trades == 300 * len(trace.trades)
        assert plain / 300 == pytest.approx(trace.messages - len(trace.trades), rel=0.05)


def test_the_start_of_the_service_is_not_the_first_signal_of_the_window() -> None:
    one = study.Signal("k", "D", "m", at(10), at(11), at(40), at(40), {}, True)
    found = baseline.latencies([one], at(0), at(100), at(-5_000))["D"]
    assert (found["live"], found["in_time"], found["before_operation"]) == (1, 1, 0)
    assert baseline.latencies([one], at(0), at(100), at(30))["D"]["before_operation"] == 1
    assert baseline.latencies([one], at(0), at(100), None)["D"]["live"] == 0


def test_no_duration_speaks_for_a_signal_whose_end_nobody_knows() -> None:
    """One surely stored in time, one within bounds on both sides of the end, one too late,
    one whose end is only assumed, and one without any."""
    end = rules.VALID_SECONDS["D"]

    def stored(key: str, last: float | None, basis: Basis) -> study.Signal:
        by = Available(None if last is None else at(last), basis, "si_runs", at(20))
        return study.Signal(
            key, "D", "m", at(0), at(1), at(20), at(20), {}, True, stored_by=by
        )  # fmt: skip

    late = replace(
        stored("late", end + 90, Basis.BOUNDED), decided_at=at(end + 60), persisted_at=at(end + 60)
    )
    own = [
        stored("sure", 30, Basis.BOUNDED), stored("open", end + 40, Basis.BOUNDED), late,
        stored("assumed", 31, Basis.ESTIMATED), stored("unknown", None, Basis.UNKNOWN),
    ]  # fmt: skip
    found = baseline.latencies(own, at(0), at(100), at(-5_000))["D"]
    assert (found["live"], found["missing_moments"]) == (5, 2)
    assert (found["in_time"], found["in_time_open"]) == (1, 3)
    bound = found["event_to_stored"]
    assert (bound["n"], bound["min"], bound["max"]) == (3, 30, end + 90)
    least = found["event_to_stored_at_least"]  # the lower bound of the same three
    assert (least["n"], least["min"]) == (3, 20)
    table = stages.table(own, simulated=False, begun=at(-5_000))
    (row,) = table["rows"]
    assert (row["signals"], row["steps"]["T0-T6"]["n"]) == (5, 3)
    assert row["steps"]["T0-T6"]["unknown_share"] == 0.4
    assert stages.table(own, simulated=False, begun=at(50))["before_the_service"] == 5


def test_a_trade_and_another_message_have_their_own_price() -> None:
    links, watched = [], []
    for n, (plain, trades) in enumerate([(3_000, 100), (1_000, 430), (2_000, 265)] * 4):
        links.append(link(n * 1_000, n * 1_000 + 900))
        span = observation.Watched(f"m{n}", at(n * 1_000 + 1), at(n * 1_000 + 900), "X", trades)
        watched.append(load.Watch(span, plain + trades, None))
    whole = load.Observed(at(0), watched, {}, links)
    prices = load.byte_prices(whole, 2_000_000)
    assert prices is not None and 500 < prices.plain < 620 and 3_000 < prices.trade < 3_600
    few = load.Observed(at(0), watched[:3], {}, links[:3])
    assert load.byte_prices(few, 2_000_000) is None


def test_markets_with_many_trades_use_a_connection_up_sooner() -> None:
    def day(count: int) -> scenarios.Day:
        own = tuple(300.0 * n / count for n in range(count))
        pool = scenarios.grouped(
            [
                scenarios.Trace(kind, 300.0, 200, own, own, (), mint=f"{kind}{n}")
                for kind in scenarios.CLASSES for n in range(20)
            ]
        )  # fmt: skip
        return scenarios.simulate_day(pool, scenarios.Setup(), PRICES, 1)

    assert day(150).connected < 0.6 * day(5).connected


def test_a_signal_from_before_the_service_weighs_its_measured_share() -> None:
    watched = [observation.Watched("m", at(n * 1_000), at(n * 1_000 + 300)) for n in range(5)]
    own = [
        study.Signal(
            str(n), "D", "m", at(n * 1_000 + 10), at(n * 1_000 + 11), at(n * 1_000 + 20),
            at(n * 1_000 + (20 if n % 2 else 900)), {}, True,
        )
        for n in range(5)
    ]  # fmt: skip
    found = load.traces(seen_with([], *watched), own, {}, {s.key: s for s in own}, at(1_000))
    assert [x.signals[0].timely_now for _, x in found] == [0.5, 1.0, 0.0, 1.0, 0.0]


def test_a_signal_between_two_watches_counts_in_one_of_them() -> None:
    watched = [
        observation.Watched("m", at(0), at(100)), observation.Watched("m", at(101), at(300)),
    ]  # fmt: skip
    own = [
        study.Signal("late", "D", "m", at(99), at(101.5), at(500), at(120), {}, True),
        study.Signal("tail", "D", "m", at(99), at(100.5), at(500), at(120), {}, True),
    ]
    found = load.traces(seen_with([], *watched), own, {}, {s.key: s for s in own}, at(0))
    # Just after the end of one and in the next: the next received it.
    assert [len(x.signals) for _, x in found] == [1, 1]


def test_a_flooded_market_rests_as_long_as_after_a_storm() -> None:
    def rest(end: str) -> Any:
        return dc.after_watch(end, watches=1, new_traders=1, trades=0, now=NOW)

    assert rest("LOW_YIELD")[2] == rest("STORM_CAP")[2] and rest("LOW_YIELD")[1] == "LOW_YIELD"


# -------------------------------------------------------------------- replay, loaders


async def test_a_replay_knows_no_creator_and_no_watch_before_its_row(
    pair: Pair,  # noqa: F811
) -> None:
    now = LAST + timedelta(seconds=1)
    await arrive(pair.source, now)
    rec = await replay.record(pair.source, LAST - timedelta(days=1), now, fixture=True)
    (mint,) = rec.mints
    row = SimpleNamespace(
        mint=mint, launched_at=LAST - timedelta(hours=1), creator_address="late",
        launched_at_basis="X", first_known_at=now, updated_at=now + timedelta(hours=1),
    )  # fmt: skip
    row._mapping = dict(vars(row))
    watched = exits_watch(LAST - timedelta(seconds=60), LAST, "QUIET")
    rec = replace(
        rec, launches={mint: row}, written={("watch", mint, watched.start): now},
        batch=replace(rec.batch, watches={mint: [watched]}),
    )  # fmt: skip
    view = replay.View(rec, mint)
    early, whole = view.at(now).subjects[mint], view.at(None).subjects[mint]
    assert early.tape.creator is None and whole.tape.creator == "late"
    assert view._launch(now - timedelta(seconds=5)) is None
    # Nor its start: the record was changed after the moment, and a start is filled in later.
    assert early.launched_at != row.launched_at and whole.launched_at == row.launched_at
    sound = SimpleNamespace(**{**vars(row), "updated_at": now})
    sound._mapping = {k: v for k, v in vars(sound).items() if k != "_mapping"}
    kept = replay.launch_at(sound, now)
    assert (kept.launched_at, kept.creator_address) == (row.launched_at, "late")
    assert len(view.at(now).subjects[mint].evidence.watches) == 1
    view.stamps = [x - timedelta(seconds=1) for x in view.stamps]  # the trades came earlier
    assert not view.at(now - timedelta(seconds=0.5)).subjects[mint].evidence.watches


async def test_a_replay_sees_no_row_before_it_was_written(pair: Pair) -> None:  # noqa: F811
    rows = consensus_market()
    last = max(r["event_time"] for r in rows)
    await arrive(pair.source, last + timedelta(seconds=1))
    late = last + timedelta(hours=2)
    async with pair.source.begin() as session:
        one = (await session.execute(select(t.trades.c.signature).limit(1))).scalar_one()
        await session.execute(
            update(t.trades).where(t.trades.c.signature == one).values(imported_at=late)
        )
    rec = await replay.record(pair.source, last - timedelta(days=1), late, fixture=True)
    (mint,) = rec.mints
    view = replay.View(rec, mint)
    early = view.at(last + timedelta(minutes=5)).subjects[mint].tape.trades
    whole = view.at(None).subjects[mint].tape.trades
    assert len(whole) == len(early) + 1 and one not in {x.signature for x in early}
    model = replay.Model()
    found = replay.replay(rec, model, tick=DAY)
    assert {k: v.detected_at for k, v in found.found.items()} == {
        k: v.detected_at for k, v in replay.replay(rec, model, tick=DAY).found.items()
    }
    merged = replay.merge([replay.replay(p, model, tick=DAY) for p in replay.parts(rec, 3)])
    assert set(merged.found) == set(found.found)
    for f in found.found.values():
        assert f.candidate.available_at <= f.detected_at <= f.persisted_at


async def test_the_stored_signals_keep_their_moments_and_stay_as_they_are(
    pair: Pair,  # noqa: F811
) -> None:
    await fill(pair, 2)
    await runner.run(pair.store, pair.source, now=WHEN)
    before = await dump(pair)
    await real(pair)
    pair.writes.clear()
    found = await load.operated(pair.store, pair.source, NOW - timedelta(days=30), WHEN)
    assert len(found) == len(before["si_signals"])
    for one in found:
        assert one.persisted_at == WHEN and one.checks
        assert timing.classify(study.case_of(one), delay=30, price_proven=True) in (
            Class.RECONSTRUCTED, Class.EXPIRED_BEFORE_PERSISTENCE, Class.EXPIRED_BEFORE_DECISION,
            Class.INSUFFICIENT,
        )  # fmt: skip
    assert pair.writes == [] and (await dump(pair))["si_decisions"] == before["si_decisions"]


async def test_nothing_written_after_the_end_is_read(pair: Pair) -> None:  # noqa: F811
    """The rows of a market, its watches and its signals up to the end, and no later one."""
    await fill(pair, 2)
    await runner.run(pair.store, pair.source, now=WHEN)
    await real(pair)
    start = NOW - timedelta(days=30)
    tr = t.trades.c
    async with pair.source.begin() as session:  # the later half came an hour after
        slots = sorted((await session.execute(select(tr.slot))).scalars())
        first = utc(await session.scalar(select(tr.imported_at).limit(1)))
        late = first + timedelta(hours=1)
        await session.execute(
            update(t.trades).where(tr.slot > slots[len(slots) // 2]).values(imported_at=late)
        )
    counts = []
    for end in (late - timedelta(seconds=1), late):
        rec = await replay.record(pair.source, start, end)
        assert max(utc(at) for at in rec.imported.values()) <= end
        base = rec.batch.base
        counts.append([sum(map(len, own.values())) for own in (base.trades, base.wallets)])
    assert all(0 < a < b for a, b in zip(*counts, strict=True))
    early = await load.operated(pair.store, pair.source, start, WHEN - timedelta(microseconds=1))
    assert early == [] and await load.operated(pair.store, pair.source, start, WHEN)
    await add_watches(pair.source, NOW - timedelta(hours=2))
    whole = (await load.observed(pair.source, None, start, NOW)).watches
    edge = whole[-1].watched.end - timedelta(seconds=1)  # it is under way, its row not there
    seen = (await load.observed(pair.source, None, start, edge)).watches
    assert whole[-1].watched.start < edge and len(seen) == len(whole) - 1


def test_how_a_connection_ended_after_the_end_is_not_told() -> None:
    own = {"start": NOW, "end": NOW + timedelta(minutes=9), "outcome": "IDLE", "reserved": 41}
    edge = NOW + timedelta(minutes=5)
    assert load._by(own, own["end"]) == own
    assert load._by(own, edge) == {**own, "end": edge, "outcome": "RUNNING"}


async def add_watches(source: Any, start: datetime) -> None:
    rows = [
        {
            "watch_key": f"{n:064d}", "chain": "solana", "mint": TOKEN if n % 2 else OTHER,
            "subscribed_at": start + timedelta(seconds=600 * n),
            "ended_at": start + timedelta(seconds=600 * n + 300), "end_reason": "QUIET",
            "messages": 10, "trades": 0, "source_key": "stream:x", "is_fixture": False,
            "recorded_at": start + timedelta(seconds=600 * n + 300),
        }
        for n in range(4)
    ]  # fmt: skip
    names = set(t.market_watches.c.keys())
    async with source.begin() as session:
        await session.execute(
            insert(t.market_watches), [{k: v for k, v in r.items() if k in names} for r in rows]
        )


async def test_the_hub_shows_the_measured_and_names_the_missing_simulation(
    pair: Pair,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = WHEN
    await add_watches(pair.source, now - timedelta(hours=1))
    monkeypatch.delenv("SOLANA_EFFICIENCY_REPORT", raising=False)
    pair.writes.clear()

    async def get(hours: str) -> httpx.Response:
        async with client(pair, now=now) as http:
            return await http.get(f"{BASE}/efficiency", params={"hours": hours})

    body = (await get("1")).json()
    assert body["active"] is False
    seen = body["observation"]
    assert seen["available"] and seen["coverage"]["covered_seconds"] == 1_200
    assert seen["trade_share"] is None and seen["coverage"]["trade_coverage_total"] == "UNKNOWN"
    assert body["simulation"] == {"available": False, "reason": "NO_SIMULATION_REPORT"}
    broken = tmp_path / "report.json"
    broken.write_text("{}")
    monkeypatch.setenv("SOLANA_EFFICIENCY_REPORT", str(broken))
    assert (await get("6")).json()["simulation"]["reason"] == "SIMULATION_REPORT_UNREADABLE"
    assert (await get("720")).status_code == 200 and (await get("5")).status_code == 422
    assert pair.writes == []


async def test_an_empty_recording_is_a_report_that_says_so(
    pair: Pair,  # noqa: F811
    tmp_path: Path,
) -> None:
    """The hub reads the holdout from every report, also from one that could not simulate."""
    found = await report.everything(
        pair.source, pair.store, None, now=holdout.SEEN_UNTIL, hours=24, days=2, workers=1,
        say=lambda _: None,
    )  # fmt: skip
    assert found["simulation"]["state"] == "NOT_COMPUTABLE"
    assert found["holdout"]["state"] == "NOT_RUN" and found["states"]
    assert found["at"].startswith("2026-12-30T08:22:56")
    place = tmp_path / "report.json"
    place.write_text(json.dumps(found, default=str))
    environ = {hub.REPORT_ENV: str(place)}
    assert hub._method(environ)["holdout"]["explored"] is None
    for read, reason in (
        (hub._read, "SIMULATION_NOT_COMPUTABLE"), (hub._evidence, "REPORT_WITHOUT_RECORDING"),
    ):  # fmt: skip
        with pytest.raises(NotAvailable, match=reason):
            read(environ)


async def test_only_the_report_goes_through_every_registered_market(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_watches(pair.source, NOW - timedelta(hours=2))
    asked = []

    def chance(watches: Any, registered: Any) -> list[bool]:
        asked.append(threading.current_thread() is threading.main_thread())
        return [True] * len(watches)

    monkeypatch.setattr(load, "chance", chance)
    start = NOW - timedelta(days=1)
    plain = await load.observed(pair.source, None, start, NOW)
    assert asked == [] and plain.watches and not any(w.by_chance for w in plain.watches)
    whole = await load.observed(pair.source, None, start, NOW, drawn=True)
    assert asked == [False] and all(w.by_chance for w in whole.watches)  # beside the loop


async def test_the_command_only_verifies_or_reads(capsys: pytest.CaptureFixture[str]) -> None:
    assert await cli.run(["verify"], {}) == 0
    assert all(json.loads(capsys.readouterr().out)["unchanged"].values())
    for name in ("write", "activate", "freeze"):
        with pytest.raises(SystemExit):
            await cli.run([name], {})


@pytest.mark.parametrize("start", [-120, -1, 5])
async def test_a_relation_written_later_is_the_cause_of_the_difference(
    pair: Pair,  # noqa: F811
    start: int,
) -> None:
    """Its pass began before the signal or after it, and ended ten minutes later."""
    await arrive(pair.source, LAST + timedelta(seconds=1))
    span = LAST - timedelta(days=1), LAST + timedelta(hours=1)
    rec = await replay.record(pair.source, *span, fixture=True)
    plain = replay.replay(rec, replay.Model(), tick=LAST)
    signal = next(x.candidate for x in plain.found.values() if x.candidate.strategy == "D")
    hint = detect.Known(
        "SAME_FUNDER", tuple(sorted(wallet(n) for n in (1, 2, 3, 4))),
        signal.signal_at + timedelta(seconds=start), None,
        signal.signal_at + timedelta(minutes=10),
    )  # fmt: skip
    out = replay.replay(replace(rec, hints=[hint]), replay.Model(), tick=LAST)
    causes = {(d["kind"], d["strategy"], d["cause"]) for d in out.differences}
    assert ("ONLY_LIVE", "D", "GROUP_FOUND_LATER") in causes


@pytest.mark.parametrize(
    ("seconds", "silent", "messages", "trades", "ends"),
    [
        (250.0, 150.0, 150, 15, 50.0),  # all of it was sent in the first 100 seconds
        (250.0, 0.0, 150, 15, 125.0),
        (150.0, 150.0, 80, 0, 75 / 80),
        (250.0, 150.0, 150, 45, None),  # three in ten are trades
        (250.0, 150.0, 74, 0, None),  # too few to judge
    ],
)
def test_the_yield_rule_counts_the_messages_that_were_sent(
    seconds: float, silent: float, messages: int, trades: int, ends: float | None
) -> None:
    """One course of messages: what the simulator sends and pays for is what the rule sees."""
    policy = watchpolicy.WatchPolicy("T", "T", yield_messages=75, yield_share=0.10)
    span = max(1.0, seconds - silent)
    own = tuple((n + 1) * span / trades for n in range(trades))
    trace = scenarios.Trace("fresh", seconds, messages, own, own, (), silent=silent)
    found = scenarios.cut(trace, policy)
    assert found == pytest.approx(seconds if ends is None else ends, abs=1.5)
    # The rule itself, on what the same simulator sends.
    when = []
    for seed in range(200):
        rng, slot = random.Random(seed), scenarios._Slot(trace, seconds)
        watch = SimpleNamespace(messages=0, trades=0, started_at=NOW)
        while slot.age < seconds:
            plain, traded = slot.sent(rng, 1.0)
            slot.age += 1.0
            watch.messages, watch.trades = watch.messages + plain + traded, watch.trades + traded
            if watchpolicy.ends_early(policy, watch, NOW):  # type: ignore[arg-type]
                break
        when.append(slot.age)
    if ends is not None:
        assert statistics.median(when) == pytest.approx(ends, abs=4.0)
    elif trades:
        assert statistics.median(when) == seconds


def test_few_early_trades_do_not_hide_a_flood_and_a_trade_in_time_puts_it_off() -> None:
    policy = watchpolicy.WatchPolicy("T", "T", yield_messages=75, yield_share=0.10)
    # One message a second without a trade. Eight trades are enough for eighty messages.
    early = tuple(float(n) for n in range(1, 9))
    trace = scenarios.Trace("fresh", 300.0, 308, early, early, ())
    assert scenarios.cut(trace, policy) == pytest.approx(73.0)  # 73 and 8 are 81
    late = (*early, 72.0)
    trace = scenarios.Trace("fresh", 300.0, 309, late, late, ())
    assert scenarios.cut(trace, policy) == pytest.approx(82.0)  # 82 and 9 are 91


def test_a_market_that_fell_silent_is_not_ended_for_a_storm() -> None:
    policy = watchpolicy.WatchPolicy("T", "T", hold_seconds=900, hold_trades=1)
    trace = scenarios.Trace("fresh", 200.0, 1_100, (10.0,), (10.0,), (), silent=150.0)
    assert scenarios._held(trace, policy, 200.0) == 900.0
    loud = scenarios.Trace("fresh", 200.0, 1_100, (10.0,), (10.0,), ())
    assert scenarios._held(loud, policy, 200.0) == pytest.approx(200 * 1_200 / 1_100)


def test_a_watch_cut_off_goes_on_like_those_that_were_as_busy_until_then() -> None:
    """A market that was loud first and silent later was loud while the other one was seen."""
    cut_off = scenarios.Trace("fresh", 60.0, 60, (), (), (), censored=True)
    loud = scenarios.Trace("fresh", 300.0, 150, (), (), (), silent=150.0)  # one a second
    calm = scenarios.Trace("fresh", 800.0, 40, (), (), ())
    assert (loud.flow(60.0), loud.flow(300.0)) == (1.0, 0.5)
    early = scenarios.Trace("fresh", 300.0, 30, tuple(float(n) for n in range(1, 31)), (), ())
    assert (early.flow(30.0), early.flow(60.0)) == (1.0, 0.5)
    lives = {scenarios._life(random.Random(n), [loud, calm], cut_off, None) for n in range(20)}
    assert lives == {300.0}
    # Over its whole time it had too few messages to be alike; over the same minute it was.
    short = replace(loud, seconds=600.0, silent=450.0)
    assert scenarios._life(random.Random(1), [short], cut_off, None) == 600.0
