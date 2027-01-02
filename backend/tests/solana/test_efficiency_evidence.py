"""Windows, stages, delayed knowledge, safety orders, feasibility, export and the pages.

The counter-proofs are here too: each plants the fault a check is there to catch.
"""

from __future__ import annotations

import csv
import json
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.solana.efficiency import (
    baseline,
    export,
    feasible,
    holdout,
    load,
    observation,
    priority,
    protocols,
    report,
    safety,
    scenarios,
    sensitivity,
    stages,
    study,
    windows,
)
from src.solana.efficiency.knowledge import Checks
from src.solana.hub import efficiency as hub
from src.solana.signals import gates, measure, rules, timing
from src.solana.wallets import dayplan, watchpolicy, watchproof
from src.solana.wallets import discovery as dc
from src.solana.wallets.research.tape import Security
from src.solana.wallets.watchproof import Proof
from tests.solana.signal_support import consensus_market, reading, subject
from tests.solana.signal_support import found as candidate
from tests.solana.test_efficiency import PRICES, at, link, seen_with, traces

DAY = datetime(2027, 1, 5, tzinfo=UTC)


def proof(start: float, until: float, written: float | None = None, **kw: Any) -> Proof:
    fields = {"key": f"k{start}", "mint": "m", "final": True, "blind": False, **kw}
    return Proof(
        start=at(start), until=at(until),
        recorded_at=at(until if written is None else written), **fields,
    )  # fmt: skip


def chain(*seconds: float, late: float = 1.0, holes: tuple[float, ...] = ()) -> list[windows.Link]:
    return [windows.Link(at(s), at(s + late), s not in holes) for s in seconds]


def market(**kw: Any) -> windows.Market:
    return windows.Market("m", recorded_from=at(-10_000), **kw)


# --------------------------------------------------------------------------- windows


@pytest.mark.parametrize(
    ("until", "full"), [(299, False), (299.9, False), (300, True), (301, True)]
)
def test_a_window_is_full_at_its_length_and_not_before(until: float, full: bool) -> None:
    m = market(proofs=[proof(0, until)])
    assert windows.per_market([m], at(0), at(1_000))["300"] == int(full)
    found = m.state(at(until), 300, at(until + 5))
    assert found["watch"] is full and (found["state"] == windows.KNOWN) is full


def test_a_full_window_elsewhere_says_nothing_about_the_signal() -> None:
    m = market(proofs=[proof(0, 400), proof(900, 1_000)])
    found = windows.per_signal(
        [windows.Trigger("s", "A", "m", at(1_000), at(1_010))], {"m": m}
    )["strategies"]["A"]["lengths"]["300"]  # fmt: skip
    assert found["ever_in_the_market"] == 1 and found["before_the_signal"] == 0


def test_a_window_written_after_the_decision_was_proven_later() -> None:
    m = market(proofs=[proof(0, 600, written=700)])
    assert m.state(at(500), 300, at(505))["state"] == windows.LATER
    # Neither the same stamp nor the longest a commit may take is "known before".
    assert m.state(at(500), 300, at(700))["state"] == windows.LATER
    assert m.state(at(500), 300, at(701))["state"] == windows.LATER
    assert m.state(at(500), 300, at(701.1))["state"] == windows.KNOWN
    assert windows.provable(m, at(200), at(500), at(701.1))  # as a reader would find it
    assert not windows.provable(m, at(200), at(500), at(701))
    assert m.state(at(500), 300, None)["state"] == windows.LATER  # never decided


def test_the_smallest_gap_is_a_gap_and_its_cause_is_named() -> None:
    two = [proof(0, 200), proof(201, 400)]
    assert market(proofs=two).state(at(400), 300, at(500))["state"] == windows.ROTATED
    broken = market(proofs=two, breaks=[(at(200), at(201))])
    assert broken.state(at(400), 300, at(500))["state"] == windows.BROKEN
    paused = market(proofs=two, pauses=[(at(200), at(201))])
    assert paused.state(at(400), 300, at(500))["state"] == windows.PAUSED
    assert market(proofs=[proof(200, 400)]).state(at(400), 300, None)["state"] == windows.SHORT
    assert market().state(at(400), 300, None)["state"] == windows.MISSING
    assert windows.Market("m").state(at(400), 300, None)["state"] == windows.UNKNOWN


def test_a_missing_trade_breaks_a_watch_that_looks_whole() -> None:
    whole = market(proofs=[proof(0, 400)], links=chain(50, 100, 200, 350))
    assert whole.state(at(400), 300, at(500))["watch"]
    broken = market(proofs=[proof(0, 400)], links=chain(50, 100, 200, 350, holes=(350,)))
    found = broken.state(at(400), 300, at(500))
    assert not found["watch"] and not found["chain"] and found["state"] == windows.BROKEN


def test_the_reserve_chain_reaches_over_the_start_or_proves_nothing() -> None:
    m = market(links=chain(10, 150, 390))
    assert m.chain(at(100), at(400)) == at(391)
    assert m.chain(at(5), at(400)) is None  # nothing before the start is recorded
    born = [windows.Link(at(10), at(11), True, first=True), *chain(150, 390)]
    assert market(links=born).chain(at(5), at(400)) == at(391)
    late = [*chain(10, 150), windows.Link(at(390), at(600), True)]
    assert market(links=late).chain(at(100), at(400)) == at(600)


def test_a_later_trade_of_the_same_second_does_not_delay_the_proof() -> None:
    links = [*chain(10, 390), windows.Link(at(390), at(500), True)]
    m = market(links=links)
    assert m.chain(at(100), at(390), by=at(395)) == at(391)
    assert m.chain(at(100), at(390)) == at(500)


def test_a_blind_or_running_watch_proves_only_what_was_stored() -> None:
    running = market(proofs=[proof(0, 330, final=False)])
    assert windows.provable(running, at(20), at(320), at(332))
    assert not windows.provable(running, at(20), at(320), at(330))  # not committed yet
    assert not windows.provable(running, at(40), at(340), at(900))  # no time is added
    blind = market(proofs=[proof(0, 200, blind=True)])  # a frame could not be read then
    assert not windows.provable(blind, at(20), at(320), at(900))


# ------------------------------------------------------------------- signals, their moments


def signal(key: str = "s", strategy: str = "A", received: float = 1.0, **kw: Any) -> study.Signal:
    base: dict[str, Any] = {
        "key": key, "strategy": strategy, "mint": key, "signal_at": at(0),
        "received_at": at(received),
        "imported_at": at(received + 0.5), "detected_at": at(received + 1),
        "decided_at": at(received + 1), "persisted_at": at(received + 1.5),
        "checks": {"security": "UNKNOWN"}, "supported": True,
    }  # fmt: skip
    return study.Signal(**{**base, **kw})


def test_the_stages_keep_strategies_and_evidence_apart_and_name_the_unknown() -> None:
    own = [
        signal("a"),
        signal("b", received=1_000.0),
        signal("c", "D"),
        signal("d", received=-50.0),
    ]
    found = stages.table(own, simulated=False, begun=at(0))
    assert found["state"] == "MEASURED" and found["before_the_service"] == 1
    rows = {(r["strategy"], r["class"]): r for r in found["rows"]}
    assert set(rows) == {("A", "LIVE"), ("A", "RECONSTRUCTED"), ("D", "LIVE")}
    live = rows["A", "LIVE"]
    assert live["steps"]["T0-T6"]["p50"] == 2.5 and live["within"]["5"] == 1.0
    assert live["steps"]["T0-T8"]["n"] == 0 and live["steps"]["T0-T8"]["unknown_share"] == 1.0
    assert live["steps"]["T4-T5"]["unknown_share"] == 1.0  # one transaction, no own stamp
    assert rows["A", "RECONSTRUCTED"]["within"]["validity"] == 0.0
    assert stages.table(own, simulated=True)["state"] == "SIMULATED"


def test_the_readable_moment_is_named_as_assumed_on_both_sides() -> None:
    for simulated in (True, False):
        told = stages.table([signal(imported_at=at(2))], simulated=simulated)
        assert told["unknown"]["T3"].startswith("angenommen")
    found = stages.moments(signal(imported_at=at(2)), False)
    assert found["T3"] == at(2) + stages.COMMIT


def way(event: float, received: float, found: float, stored: float, **kw: Any) -> dict[str, Any]:
    """As the running service writes it: a run begins at `found` and has stored by `stored`."""
    case = timing.stored_case(
        signal_at=at(event), valid_until=at(event + 120), received_at=at(received),
        decided_at=at(received), stamped_at=at(found),
        stored_by=timing.Available(at(stored), timing.Basis.BOUNDED, "si_runs", at(found)),
    )  # fmt: skip
    return timing.timeline(
        case, received_at=at(received), detected_at=at(found), delay=30,
        safety=kw.get("safety", "PASS"),
    )  # fmt: skip


@pytest.mark.parametrize(
    ("moments", "safety_", "labels", "reachable"),
    [
        ((0, 1, 5, 6), "PASS", ["IN_TIME"], "UNKNOWN"),
        ((0, 1, 5, 6), "UNKNOWN", ["IN_TIME", "NO_PROOF"], "NO"),
        ((0, 1, 5, 6), "REJECTED", ["IN_TIME", "SAFETY_REFUSED"], "NO"),  # read, and refused
        ((0, 1, 95, 96), "PASS", ["NOT_EXECUTABLE"], "NO"),  # an entry after 120 s
        ((0, 1, 121, 130), "PASS", ["TOO_LATE"], "NO"),
        # A run stores somewhere between its two ends: in time or not, nobody can say.
        ((0, 1, 5, 100), "PASS", ["UNCERTAIN"], "UNKNOWN"),
        ((0, 1, 5, 130), "PASS", ["UNCERTAIN"], "UNKNOWN"),
        ((0, 1, 300, 301), "PASS", ["TOO_LATE"], "NO"),
        ((0, 1_000, 1_010, 1_011), "PASS", ["IN_HINDSIGHT"], "NO"),
    ],
)
def test_a_reader_sees_when_and_whether_an_entry_was_possible(
    moments: tuple[float, ...], safety_: str, labels: list[str], reachable: str
) -> None:
    found = way(*moments, safety=safety_)
    assert [x["key"] for x in found["labels"]] == labels
    if "IN_TIME" in labels:  # nobody looked for a price: it is not said to be missing
        assert found["class_text"] == timing.PRICE_UNCHECKED
    assert found["reachable"] == reachable and found["visible_at"] is None
    assert found["reasons"]  # an unknown price is a reason, too
    assert found["earliest_entry_at"] == found["stored_by"] + timedelta(seconds=30)


def test_the_slowest_part_and_the_validity_left_are_said() -> None:
    found = way(0, 2, 200, 201)
    assert found["slowest"] == {"text": timing.STAGES["DETECTION"], "seconds": 198.0}
    # The page shows one of them alone: each says by itself where it begins and ends.
    assert all("bis zum" in x and "von dort" not in x for x in timing.STAGES.values())
    assert found["left_when_stored"] == -80.0  # at least so long over, by its earliest moment
    assert way(0, 1, 5, 6)["left_when_stored"] == 114.0


@pytest.mark.parametrize(
    ("price", "safe", "answer", "why"),
    [
        (True, "PASS", "YES", set()),
        (True, "UNKNOWN", "NO", {"NO_SAFETY_PROOF"}),
        (False, "PASS", "NO", {"NO_PRICE"}),
        (None, "PASS", "UNKNOWN", set()),
    ],
)
def test_reachable_needs_time_price_and_safety(
    price: bool | None, safe: str, answer: str, why: set[str]
) -> None:
    evidence = timing.Available(at(2), timing.Basis.PROVEN, "t")
    case = timing.Case(at(0), at(120), evidence, at(3), at(4))
    found = timing.reach(case, delay=30, price_proven=price, safety=safe)
    assert found.answer == answer and why <= set(found.reasons)
    late = timing.reach(replace(case, persisted_at=at(110)), delay=30, price_proven=True,
                        safety="PASS")  # fmt: skip
    assert late.answer == "NO" and late.reasons


# ------------------------------------------------------------------- delayed knowledge


def looks(found: dict[int, str]) -> list[sensitivity.Look]:
    return [
        sensitivity.Look("k", "A", lag, True, checks={"security": status})
        for lag, status in found.items()
    ]


def test_the_planted_reading_must_vanish_exactly_with_its_lead() -> None:
    right = {n: "PASS" if n <= sensitivity.PLANTED else "UNKNOWN" for n in sensitivity.LAGS}
    assert sensitivity.controlled(looks(right))["detected"] is True
    # a look into the future: the reading still counts though it came later
    assert sensitivity.controlled(looks({**right, 30: "PASS"}))["detected"] is False
    # a blind method: it never counts
    assert sensitivity.controlled(looks(dict.fromkeys(right, "UNKNOWN")))["detected"] is False
    assert sensitivity.controlled([])["detected"] is False


# ---------------------------------------------------------------------- safety readings


def observed(*mints: tuple[str, float, float]) -> load.Observed:
    made = []
    for mint, start, end in mints:
        watched = observation.Watched(mint, at(start), at(end), "QUIET", 5)
        own = load.Watch(watched, 10, None)
        own.trades = [
            (at(s), f"w{int(s) % 7}", rules_kind()) for s in range(int(start), int(end), 20)
        ]
        made.append(own)
    return load.Observed(at(-100_000), made, {}, [])


def rules_kind() -> str:
    from src.solana.signals.rules import SUPPORTED_KINDS

    return sorted(SUPPORTED_KINDS)[0]


def test_no_order_spends_more_than_the_day_or_reads_a_valid_market_again() -> None:
    many = observed(*((f"m{n}", n * 60.0, n * 60.0 + 200) for n in range(400)))
    for name in safety.ORDERS:
        run = safety.order(name, many, [])
        assert max(run.used.values(), default=0) * safety.EACH <= safety.DAY_CREDITS
        for own in run.read.values():
            assert all(b - a > safety.HOLDS for a, b in zip(own, own[1:], strict=False))


REFUSED = {"security": "UNKNOWN", "concentration": "REJECTED"}


def test_a_waiting_signal_is_read_first_and_nothing_is_counted_as_passed() -> None:
    seen = observed(*((f"m{n}", n * 2.0, 4_000.0) for n in range(60)), ("s", 0, 4_000))
    own = [
        signal("s", signal_at=at(3_000), received_at=at(3_001), detected_at=at(3_002)),
        signal("no", signal_at=at(3_000), received_at=at(3_001), detected_at=at(3_002),
               checks=REFUSED),
    ]  # fmt: skip
    found = safety.compare(seen, own)
    rows = {r["order"]: r for r in found["rows"]}
    assert rows["ON_DEMAND"]["in_time"] == 1 and rows["ON_DEMAND"]["readings"] == 1
    assert {r["signals"] for r in rows.values()} == {1}  # a refused one no reading can save
    assert found["result_of_the_reading"] == "UNKNOWN"
    assert rows["NEWEST"]["credits"] == rows["NEWEST"]["readings"] * safety.EACH


@pytest.mark.parametrize(
    ("known", "key"),
    [
        (0.0, "before_and_valid"), (1.0, "before_and_valid"), (1.5, "after_but_in_validity"),
        (120.0, "after_but_in_validity"), (121.0, "too_late"), (-899.0, "before_and_valid"),
        (-900.0, "expired"), (None, "never"),
    ],
)  # fmt: skip
def test_a_reading_counts_only_while_it_holds(known: float | None, key: str) -> None:
    readings = {} if known is None else {"s": [Security(at(known), "PASS", (), {}, "x")]}
    assert safety.operated([signal()], readings)["by_signal"] == {key: 1}


def test_a_reading_cannot_help_a_signal_refused_on_its_merits() -> None:
    want = priority.Want("m", frozenset({"security"}), True, at(100))
    placed = priority.rank(want, at(0))
    assert placed is None


# ------------------------------------------------------------------- budget: what binds


def ledger(
    day: int = 0, changed: datetime = DAY, **kw: tuple[int, int]
) -> dict[tuple[str, str], tuple[int | None, int, datetime]]:
    """The ledger's counters as read at the end; `day`: what it counts for the discovery."""
    names = {"DAY": "2027-01-05", "MONTH": "2027-01", "BILLING": "2026-12-06:2027-01-06"}
    return {
        ("CONSUMER_DAY", "2027-01-05:DISCOVERY"): (2_000, day, changed),
        **{(k, names[k]): (*v, changed) for k, v in kw.items()},
    }


@pytest.mark.parametrize(
    ("taken", "hour", "counters", "expected"),
    [
        (2, 0.5, ledger(82), "PACED"),
        (48, 23.5, ledger(1_968), "REST_BELOW_ONE_CONNECTION"),
        (2, 0.5, ledger(82, DAY=(20_000, 19_990)), "LEDGER_DAY"),
        (2, 0.5, ledger(82, MONTH=(600_000, 599_970)), "MONTH"),
        (2, 0.5, ledger(82, BILLING=(600_000, 600_000)), "BILLING"),
        (2, 0.5, {}, "UNKNOWN"),  # the ledger was not read
        (2, 0.5, ledger(41), "UNKNOWN"),  # it contradicts its own reservations
    ],
)
def test_the_limit_of_a_pause_is_named_or_unknown(
    taken: int, hour: float, counters: Any, expected: str
) -> None:
    seen = seen_with([link(n, n + 1) for n in range(taken)])
    seen.counters = counters
    assert baseline.limit_of(seen, at(hour * 3_600)) == expected
    assert expected in baseline.LIMITS


def test_a_counter_that_grew_later_names_no_limit() -> None:
    """Full now is not full then: how much was left at the pause nobody wrote down."""
    for hours, expected in ((1, "LEDGER_DAY"), (3, "UNKNOWN")):
        seen = seen_with([link(n, n + 1) for n in range(2)])
        seen.counters = ledger(82, at(hours * 3_600), DAY=(20_000, 19_990))
        assert baseline.limit_of(seen, at(2 * 3_600)) == expected


def test_candidates_are_counted_once_and_per_market() -> None:
    own = [signal("a"), signal("b"), signal("b2", mint="b")]
    found = baseline.candidates([*own, *own], at(-10), at(10_000), 500)
    row = found["rows"]["all"]
    assert (row["signals"], row["markets"]) == (3, 2) and row["per_1000"] == 6.0
    assert found["rows"]["qualified"]["signals"] == 0
    nothing = baseline.candidates(own, at(-10), at(10_000), 0)
    assert nothing["rows"]["all"]["per_1000"] is None


# ------------------------------------------------------------------- feasibility, pools


@pytest.mark.parametrize("strategy", sorted(feasible.NEEDS))
def test_what_a_strategy_needs_is_what_its_own_checks_ask_for(strategy: str) -> None:
    s = subject(consensus_market())
    made = measure.confirmed_consensus(s)[0]
    c = replace(candidate(s, made, [reading(1)]), strategy=strategy)
    asked = {g["key"] for g in gates.own(c)}
    needs = set(feasible.NEEDS[strategy]["sources"])
    assert ("Wallet-Historie" in needs) == bool(asked & {"history", "positive"})
    assert ("SOL/USD" in needs) == ("liquidity_usd" in asked)
    if strategy in rules.WALLET_FREE:
        assert not any("Wallet" in x for x in needs)


def test_a_signal_still_waiting_when_the_last_watch_ends_is_read_all_the_same() -> None:
    """Whether another market is watched afterwards makes no difference to these three."""
    own = [
        signal(m, signal_at=at(3_000), received_at=at(3_001), detected_at=at(3_002)) for m in "abc"
    ]
    for more in ([], [("z", 3_010, 3_400)]):
        seen = observed(*((m, 0, 3_003) for m in "abc"), *more)
        rows = {r["order"]: r for r in safety.compare(seen, own)["rows"]}
        assert (rows["ON_DEMAND"]["readings"], rows["ON_DEMAND"]["in_time"]) == (3, 3)


def test_what_a_strategy_lacks_is_said_and_none_is_made_up() -> None:
    own = [signal("a", checks={"security": "UNKNOWN", "limits": "UNKNOWN"}),
           signal("b", checks={"security": "PASS", "concentration": "REJECTED"})]  # fmt: skip
    found = feasible.strategies(own, 1.0, 99.0, {"state": "NOT_DERIVABLE"})
    rows = {r["strategy"]: r for r in found["rows"]}
    assert rows["A"]["unknown_share"]["security"] == 0.5 and rows["A"]["complete"] == 1
    assert rows["E"]["state"] == "NOT_DETERMINABLE" and rows["E"]["credits_of_one_window"] == 2_376
    assert found["dollar_reference"] == "NOT_DERIVABLE"


def test_more_pools_cost_more_and_never_leave_the_budget() -> None:
    found = feasible.pools(90_000.0, 4, 2_000)
    costs = [r["credits_for_24_hours"] for r in found["rows"]]
    assert costs == sorted(costs) and all(r["credits"] <= 1_000 for r in found["rows"])
    assert found["state"] == "ESTIMATED" and found["wallets_visible"] is False
    assert feasible.pools(None, 0, 2_000)["state"] == "NOT_COMPUTABLE"


# ------------------------------------------------------------------- policies and plans


class Slot:
    def __init__(self, age: float, trades: int, now: datetime, **kw: Any) -> None:
        self.started_at = now - timedelta(seconds=age)
        self.confirmed_at = kw.get("confirmed_at", self.started_at)
        self.last_trade_at = now if trades else None
        self.messages, self.trades = kw.get("messages", trades), trades


def test_a_nearly_full_window_is_not_cut_off_and_a_silent_market_is() -> None:
    policy = watchpolicy.WatchPolicy("P", "P", near_seconds=60)
    now = at(0)
    for age, held in (
        (239, False),
        (240, True),
        (299, True),
        (304, True),
        (305, False),
        (560, True),
    ):
        assert watchpolicy.holds(policy, Slot(age, 3, now), now) is held, age
        assert not watchpolicy.holds(policy, Slot(age, 0, now), now)
    late = Slot(290, 3, now, confirmed_at=now - timedelta(seconds=200))
    assert not watchpolicy.holds(policy, late, now)  # counted from the confirmation
    flat = watchpolicy.WatchPolicy("H", "H", hold_seconds=300, hold_trades=3)
    assert watchpolicy.holds(flat, Slot(100, 3, now), now)
    assert not watchpolicy.holds(flat, Slot(100, 2, now), now)
    assert not watchpolicy.holds(watchpolicy.WatchPolicy("N", "N"), Slot(290, 9, now), now)


def test_fewer_slots_only_with_little_left_and_never_more_than_allowed() -> None:
    policy = watchpolicy.WatchPolicy("P", "P", slots_low=2, low_share=0.3)
    assert [watchpolicy.slots_now(policy, 4, x) for x in (1.0, 0.3, 0.29)] == [4, 4, 2]
    assert watchpolicy.slots_now(policy, 1, 0.0) == 1
    assert watchpolicy.slots_now(None, 4, 0.0) == 4


def allowed(key: str, hour: float, used: int = 0, **kw: Any) -> int:
    return dayplan.allowance(
        dayplan.PLANS[key], 2_000, DAY + timedelta(hours=hour), used=used, cost=41, before=used,
        **kw,
    )  # fmt: skip


def test_a_purpose_opens_its_own_share_and_the_reserve_only_late() -> None:
    plain = allowed("ADAPTIVE", 17.9)
    running = allowed("ADAPTIVE", 17.9, wanted=frozenset({dayplan.EXTEND}))
    assert plain < 1_000 and plain < running < 1_500
    assert allowed("ADAPTIVE", 23.99) == 2_000
    draw = random.Random(3)
    purposes = [dayplan.EXTEND, dayplan.NEW, dayplan.COMPARE, dayplan.RUNNING]
    for key in dayplan.PLANS:
        for _ in range(300):
            wanted = frozenset(draw.sample(purposes, draw.randrange(5)))
            assert (
                allowed(key, draw.uniform(0, 23.99), draw.randrange(2_001), wanted=wanted) <= 2_000
            )


def test_a_running_market_borrows_two_connections_and_not_more() -> None:
    wanted = frozenset({dayplan.RUNNING})
    assert allowed("CONTINUITY", 6, wanted=wanted) - allowed("CONTINUITY", 6) == 82
    assert allowed("CONTINUITY", 23.99, wanted=wanted) == 2_000
    assert dayplan.purposes("FRESH", False) == {dayplan.NEW}
    assert dayplan.RUNNING in dayplan.purposes("COMPARISON", True)


@pytest.mark.parametrize("key", list(dayplan.PLANS))
def test_a_new_utc_day_starts_from_nothing_and_never_from_yesterday(key: str) -> None:
    before = DAY + timedelta(days=1, seconds=-1)
    after = DAY + timedelta(days=1)
    plan = dayplan.PLANS[key]
    last = dayplan.allowance(
        plan, 2_000, before, used=1_968, cost=41, last_start=before, before=1_968
    )
    first = dayplan.allowance(plan, 2_000, after, used=0, cost=41, last_start=before, before=0)
    assert last <= 2_000 and first <= 300
    assert before < dayplan.next_release(plan, before) <= after + timedelta(hours=1)
    # The same moment in another zone is the same release: only UTC counts.
    from zoneinfo import ZoneInfo

    berlin = after.astimezone(ZoneInfo("Europe/Berlin")).astimezone(UTC)
    assert dayplan.allowance(plan, 2_000, berlin, used=0, cost=41, before=0) == dayplan.allowance(
        plan, 2_000, after, used=0, cost=41, before=0
    )


# ---------------------------------------------------------------- simulation and report


@pytest.fixture(scope="module")
def simulated() -> dict[str, Any]:
    own = [(at(n * 60), x) for n, x in enumerate(sorted(traces(60), key=lambda x: x.mint[-1]))]
    return report.simulation(own, PRICES, days=2, workers=1)


def test_parameters_come_from_the_earlier_half_only(simulated: dict[str, Any]) -> None:
    assert simulated["tuning"]["until"] == simulated["evaluation"]["from"]
    assert simulated["chosen"]["active"] is False and simulated["validation"] is None


def test_the_table_has_every_scenario_with_its_class(simulated: dict[str, Any]) -> None:
    text = export.table(simulated)
    rows = list(csv.DictReader(StringIO(text)))
    main = {r["key"]: r for r in rows if r["group"] == "results"}
    assert {"S0", "S1", "S13"} <= set(main) and all(r["class"] == "SIMULATED" for r in rows)
    assert all(float(r["credits_high"] or r["credits_mean"]) <= 2_000 for r in rows)
    under_stress = [r for r in rows if r["group"] == "stress"]
    assert {r["key"] for r in under_stress} == set(simulated["stress"]["rows"]) != set()
    for r in rows:  # whoever needs more than is approved says so, in every group
        if float(r["most_requests"]) > scenarios.APPROVED_REQUESTS:
            assert r["approval"] == "HIGHER_REQUEST_LIMIT"
        else:
            assert r["approval"]
    assert export.table({}) == ""


def test_the_frozen_rule_is_simulated_beside_the_one_a_report_would_choose(
    simulated: dict[str, Any],
) -> None:
    row = simulated["register"]["approved"][holdout.ROW]
    assert row["id"].split(":")[1] == holdout.PLAN["rule"].split(":")[1]
    chosen = {**simulated["approved"][holdout.ROW], "per_1000_credits": {"usable_trades": -1.0}}
    told = report.explored(
        {**simulated, "approved": {**simulated["approved"], holdout.NUMBER: chosen}}
    )
    own = simulated["approved"][holdout.ROW]["per_1000_credits"]["usable_trades"]
    assert told is not None and told["usable_trades_per_1000"] == own != -1.0
    assert report.explored({**simulated, "approved": {}}) is None


def test_a_better_simulation_never_stands_as_a_measurement(simulated: dict[str, Any]) -> None:
    for group in ("results", "variants", "sensitivity"):
        for found in simulated[group].values():
            assert found["state"] == "SIMULATED"


def test_a_page_without_the_whole_report_shows_none_of_it(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    env = {"SOLANA_EFFICIENCY_REPORT": str(path)}
    for text in ("{}", "[]", "x", '{"baseline": {}}'):
        path.write_text(text)
        with pytest.raises(hub.NotAvailable, match="UNREADABLE"):
            hub._evidence(env)
    with pytest.raises(hub.NotAvailable, match="NO_SIMULATION_REPORT"):
        hub._evidence({})


def test_the_draw_by_chance_is_told_by_its_key_and_by_nothing_else() -> None:
    names = [f"mint{n}" for n in range(2_000)]
    by_key = sorted(names, key=dc.market_key)
    known = [(n, at(0)) for n in names]
    watches = [(by_key[0], at(5)), (by_key[9], at(6)), (by_key[10], at(7)), (by_key[900], at(8))]
    assert load.chance(watches, known) == [True, True, False, False]
    # A market registered later does not count yet, and without any market nothing is told.
    assert load.chance([(by_key[0], at(-1))], known) == [False]
    # Its age decides nothing: a fresh market drawn by chance is spared like an old one.
    w = [observation.Watched(m, a, a + timedelta(seconds=60), "QUIET", 0) for m, a in watches]
    seen = seen_with([], *w)
    for watch, drawn, earlier in zip(
        seen.watches, (True, True, False, False), (False, True, True, False), strict=True
    ):
        watch.by_chance, watch.earlier, watch.first_seen_at = drawn, earlier, at(0)
    kinds = [trace.kind for _, trace in load.traces(seen, [], {}, {})]
    assert kinds == ["comparison", "comparison", "rewatch", "fresh"]


def test_holding_a_market_never_pays_itself_in_the_choice() -> None:
    policy = watchpolicy.WatchPolicy("H", "H", hold_seconds=900)
    trace = scenarios.Trace("fresh", 200.0, 60, (10.0, 20.0, 150.0), (), ())
    day = scenarios.Day()
    slot = scenarios._Slot(trace, scenarios._held(trace, policy, 200.0), age=900.0)
    assert slot.until == 900.0
    scenarios._close(day, slot, scenarios.Setup(policy))
    assert day.long_active[300] == 1 and day.recorded[300] == 0  # shown, never chosen by
    assert day.assumed_seconds == 700.0


def test_a_held_market_still_ends_by_the_yield_rule() -> None:
    policy = watchpolicy.WatchPolicy(
        "H", "H", hold_seconds=900, yield_messages=75, yield_share=0.1)  # fmt: skip
    trace = scenarios.Trace("fresh", 300.0, 60, (10.0, 20.0), (), ())
    assert scenarios._held(trace, policy, 300.0) == 375.0  # its 75th message
    busy = scenarios.Trace("fresh", 300.0, 20, tuple(float(n) for n in range(1, 11)), (), ())
    assert scenarios._held(busy, policy, 300.0) == 900.0


def test_a_proof_from_later_is_none_at_the_decision() -> None:
    raised = scenarios.Raised(400.0, "A", Checks(), Checks(), 1.0, True, chain=300.0)
    trace = scenarios.Trace("fresh", 500.0, 10, (1.0,), (), (), signals=(raised,))
    for setup, known in ((scenarios.Setup(), 0), (scenarios.Setup(fast=True), 0),
                         (scenarios.Setup(proofs=True), 1)):  # fmt: skip
        day = scenarios.Day()
        scenarios._close(day, scenarios._Slot(trace, 500.0, age=500.0), setup)
        assert day.before[300] == 1 and day.provable[300] == known


@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("fast", [False, True])
def test_other_watches_have_no_chain_from_before_their_own(fast: bool, first: bool) -> None:
    """Watched twice, the trades unbroken over the pause. The rule that ran had both watches;
    another one has the second alone, which is ten seconds old. A market whose first trade
    of all came within the watch lacks nothing."""
    start = 0.0 if first else 110.0
    times = [x + start for x in ((1, 30, 60, 95, 115, 120) if first else (-109, -50, 5, 10))]
    links = [windows.Link(at(x), at(x + 0.1), chained=n > 0, first=first and n == 0)
             for n, x in enumerate(times)]  # fmt: skip
    watches = [observation.Watched("m", at(start), at(start + 190), "QUIET", 5)]
    if not first:
        watches.insert(0, observation.Watched("m", at(0), at(100), "QUIET", 5))
    own = study.Signal(
        "k", "A", "m", at(120), at(120.5), at(122), at(122.5), {}, True,
        stored_by=timing.Available(at(123), timing.Basis.BOUNDED, "si_runs", at(122.5)),
    )  # fmt: skip
    found: Any = SimpleNamespace(
        detected_at=at(122), persisted_at=at(123), valid_until=at(240), checks={}, notes={}
    )
    drawn = load.traces(
        seen_with([], *watches), [own], {"k": found}, {"k": own}, at(0),
        {"m": windows.Market("m", links)},
    )  # fmt: skip
    (trace,) = [x for _, x in drawn if x.signals]
    for slots in (dc.WATCH_SLOTS, 2):
        day = scenarios.Day()
        setup = scenarios.Setup(slots=slots, fast=fast)
        scenarios._close(day, scenarios._Slot(trace, trace.seconds, age=trace.seconds), setup)
        whole = slots == dc.WATCH_SLOTS or first
        assert (day.before[60], day.provable[60]) == (int(whole), int(whole))


def test_a_bound_is_rounded_to_its_side() -> None:
    values = [60.04, 0.1 + 0.2]
    assert baseline.quantiles(values)["max"] == 60.0
    assert baseline.quantiles(values, "AT_MOST")["max"] == 60.1
    assert baseline.quantiles([60.06, *values], "AT_LEAST")["max"] == 60.0
    for side in ("NEAREST", "AT_MOST", "AT_LEAST"):
        assert baseline.quantiles(values, side)["min"] == 0.3
    own = study.Signal(
        "k", "A", "m", at(0), at(1.5), at(2), at(12.26), {}, True,
        stored_by=timing.Available(at(40.01), timing.Basis.BOUNDED, "si_runs", at(12.26)),
    )  # fmt: skip
    told = baseline.latencies([own], at(-10), at(100), at(-10))["A"]
    assert told["event_to_stored"]["p50"] == 40.1
    assert told["event_to_stored_at_least"]["p50"] == 12.2
    (row,) = stages.table([own], simulated=False)["rows"]
    assert row["steps"]["T0-T6"]["p50"] == 40.1


@pytest.mark.parametrize("fast", [False, True])
def test_a_simulated_window_has_no_missing_trade(fast: bool) -> None:
    """Watched from 0 to 300, and the trade before the one at 90 is missing. What came before
    the first trade seen is no gap, as in the recording."""
    links = [windows.Link(at(x), at(x + 0.1), chained=x in (50, 120)) for x in (10, 50, 90, 120)]
    whole = watchproof.Proof("p", "m", at(0), at(300), at(301), final=True)
    market = windows.Market("m", links, [whole], recorded_from=at(-999))
    own = study.Signal(
        "k", "A", "m", at(120), at(120.5), at(122), at(122.5), {}, True,
        stored_by=timing.Available(at(123), timing.Basis.BOUNDED, "si_runs", at(122.5)),
    )  # fmt: skip
    found: Any = SimpleNamespace(
        detected_at=at(122), persisted_at=at(123), valid_until=at(240), checks={}, notes={}
    )
    drawn = load.traces(
        seen_with([], observation.Watched("m", at(0), at(300), "QUIET", 4)),
        [own], {"k": found}, {"k": own}, at(0), {"m": market},
    )  # fmt: skip
    (trace,) = [x for _, x in drawn]
    day = scenarios.Day()
    setup = scenarios.Setup(fast=fast, proofs=True)
    scenarios._close(day, scenarios._Slot(trace, 300.0, age=300.0), setup)
    for length in (30, 60, 120):
        recorded = market.watch(at(120 - length), at(120)) is not None
        assert day.before[length] == day.provable[length] == int(recorded) == int(length == 30)


def test_a_wait_after_the_end_of_a_connection_is_assumed() -> None:
    """Last frame at second 160, over for silence at 280. That the market would have been
    given up at 310 is assumed: nobody looked by then."""
    watch = observation.Watched("m", at(0), at(160), "CONNECTION_ENDED:IDLE", 1)
    seen = seen_with([link(0, 160 + dc.IDLE_SECONDS, "IDLE")], watch)
    seen.watches[0].trades = [(at(5), "w", "x")]
    ((_, trace),) = load.traces(seen, [], {}, {})
    day = scenarios.Day()
    scenarios._close(day, scenarios._Slot(trace, 310.0, age=310.0), scenarios.Setup())
    assert trace.seconds == 310 and day.long_active[300] == 1
    assert day.recorded[300] == 0 and day.assumed_seconds == 30


@pytest.mark.parametrize(("offset", "full"), [(300.5, 0), (301.5, 1)])
def test_a_simulated_window_ends_at_the_block_of_its_signal(offset: float, full: int) -> None:
    """Received a second later: a window over that second would begin before the watch."""
    raised = scenarios.Raised(offset, "A", Checks(), Checks(), 1.0, True, lag=1.0)
    trace = scenarios.Trace("fresh", 500.0, 10, (1.0,), (), (), signals=(raised,))
    day = scenarios.Day()
    slot = scenarios._Slot(trace, 500.0, age=500.0)
    scenarios._close(day, slot, scenarios.Setup(proofs=True, fast=True))
    assert day.before[300] == full and day.provable[300] == full


def test_without_the_ledger_no_pause_is_made_up() -> None:
    w = observation.Watched("m", at(0), at(60), "QUIET", 1)
    nothing = seen_with([], w)
    assert baseline.stretches(nothing, at(0), at(86_400)) == []
    assert baseline.limits(nothing, at(0), at(86_400))["state"] == "NOT_DETERMINABLE"
    m = windows.Market("m", [], [], recorded_from=at(-9_000), dark=[(at(0), at(9_000))])
    assert m.state(at(5_000), 300, None)["state"] == windows.UNKNOWN


def test_a_long_gap_after_a_break_is_only_a_pause_if_credits_were_short() -> None:
    noon = 12 * 3_600  # by then the running rule has released half of the day
    lone = [link(noon, noon + 600, "DISCONNECTED:OSError"), link(noon + 9_000, noon + 9_600)]
    found = baseline.pauses(seen_with(lone), at(noon), at(noon + 9_600))
    assert found["seconds"] == {"UNKNOWN": 8_400}
    spent = [link(n, n + 1) for n in range(26)]  # nothing is left of what was released
    found = baseline.pauses(seen_with([*spent, *lone]), at(noon), at(noon + 9_600))
    assert found["seconds"]["BUDGET"] > 0


def test_a_whole_report_is_passed_on_with_the_class_of_each_part(tmp_path: Path) -> None:
    lengths = {n: {"before_the_signal": 0} for n in (*hub.LENGTHS, "7")}
    part = {"strategies": {"A": {"signals": 2, "lengths": lengths}}}
    step = {"p50": 1.0, "unknown_share": 0.0, "p95": 2.0}
    row = {"strategy": "A", "class": "LIVE", "signals": 2, "within": {}, "steps": {"T0-T6": step}}
    stages = {"names": {}, "unknown": [], "rows": [row], "before_the_service": 5}
    day = dict.fromkeys(
        ("from", "until", "pauses", "limits", "markets", "parallel", "candidates", "per_credit")
    )
    whole = {
        "at": "2026-12-30T10:00:00+00:00",
        "baseline": {"24": {**day, "state": "MEASURED", "efficiency": {"credits": 1968}}},
        "windows": {
            "markets": {}, "markets_seen": 3,
            "operated": {"state": "MEASURED", "states": {}, **part},
            "fast": {"state": "REPLAYED", **part},
            "fast_with_running_proofs": {"state": "SIMULATED", **part},
        },
        "stages": {"state": "MEASURED", **stages},
        "detection": {"stages": {"state": "SIMULATED", **stages, "before_the_service": 6}},
        "timing": {"reasons": {}, "reach": [], "operated_signals": {"all": 3, "compared": 2}},
        "security": {"operated": {}, "orders": {"rows": []}},
        "dollar_reference": {"state": "NOT_DERIVABLE"},
        "secret": "must not leave",
    }  # fmt: skip
    path = tmp_path / "r.json"
    path.write_text(json.dumps(whole))
    found = hub._evidence({"SOLANA_EFFICIENCY_REPORT": str(path)})
    assert [found["windows"][k]["state"] for k in
            ("operated", "fast", "fast_with_running_proofs")] == [
        "MEASURED", "REPLAYED", "SIMULATED"]  # fmt: skip
    assert (found["stages"]["operated"]["state"], found["stages"]["fast"]["state"]) == (
        "MEASURED", "SIMULATED")  # fmt: skip
    assert [found["stages"][k]["before_the_service"] for k in ("operated", "fast")] == [5, 6]
    assert found["day"]["credits"] == 1968 and found["day"]["state"] == "MEASURED"
    assert "7" not in found["windows"]["fast"]["strategies"]["A"]["lengths"]
    assert "must not leave" not in json.dumps(found)  # only the named parts


def test_the_protocols_in_force_know_nothing_of_the_new_rules() -> None:
    for plan in protocols.proposals().values():
        assert plan["causal"]["delays"] == list(study.DELAYS)
        assert plan["frozen_at"] is None and "watch_proofs" in plan["causal"]
    body = protocols.proposal("si-rules-2")
    assert body["digest"] not in "".join(protocols.IN_FORCE.values())
    assert all(protocols.unchanged().values())
    assert dc.SESSION_BYTES == 2_000_000 and dc.WATCH_SLOTS == 4
    assert json.dumps(body)  # a document, no live object
