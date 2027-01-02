"""The causal time model: what a stored decision could have known, and what is only bounded.

SYNTHETIC FIXTURES only. The first test is the case that was wrong: the comparison moved a
stored decision to the moment its evidence was assumed to be there and called it reachable.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from src.solana.efficiency import knowledge, protocols, scenarios, study, windows
from src.solana.signals import measure, storing, timing
from src.solana.signals.contracts import SignalCandidate, SignalDecision, State
from src.solana.signals.gates import NAMES
from src.solana.signals.timing import Available, Basis, Case, Order, Reach
from src.solana.wallets import watchpolicy
from src.solana.wallets.watchproof import Proof
from tests.solana.signal_support import (
    T0,
    Hint,
    consensus_market,
    judged,
    lead_trigger,
    reading,
    subject,
    wallet,
    winners,
)
from tests.solana.test_market_intelligence import TOKEN

ZERO = datetime(2027, 1, 5, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return ZERO + timedelta(seconds=seconds)


def signal(**kw: Any) -> study.Signal:
    base: dict[str, Any] = {
        "key": "k", "strategy": "A", "mint": TOKEN, "signal_at": at(0), "received_at": at(1),
        "decided_at": at(3), "persisted_at": at(4), "checks": {"security": "PASS"},
        "supported": True,
    }  # fmt: skip
    return study.Signal(**{**base, **kw})


def test_a_stored_decision_is_never_moved_to_its_evidence() -> None:
    """Signal 0, receipt 1, evaluation begun 1 and there by 8, decided 3, stored 4."""
    case = study.case_of(signal(market_at=at(1), market_done=at(8)))
    assert (case.decided_at, case.persisted_at) == (at(3), at(4))
    assert case.evidence.at == at(8)
    assert case.valid_until == at(120)
    found = timing.reach(case, delay=30, price_proven=True, safety="PASS")
    assert found.answer == "UNKNOWN"  # 8 is only the latest it can have been
    assert found.class_ is not timing.Class.ON_TIME
    assert found.reasons and found.entry_at is None


# ---------------------------------------------------------------- the mandatory cases


def ended(second: float, stamp: float = 4) -> Available:
    return Available(at(second), Basis.BOUNDED, "si_runs", at(stamp))


def direct(evidence: Available, decided: float = 3, stored: float = 4, end: float = 120) -> Case:
    return Case(at(0), at(end), evidence, at(decided), at(stored))


def order(case: Case) -> Order:
    return timing.causality(case).state


def told(case: Case, price: bool | None = True, safety: str = "PASS", delay: int = 30) -> Reach:
    return timing.reach(case, delay=delay, price_proven=price, safety=safety)


def test_equal_stamps_prove_no_order() -> None:
    same = Available(at(3), Basis.PROVEN, "row", at(3))
    assert order(direct(same)) is Order.NOT_PROVEN  # evidence and decision
    sooner = Available(at(2), Basis.PROVEN, "row", at(2))
    assert order(direct(sooner, decided=3, stored=3)) is Order.NOT_PROVEN  # decision and storing
    assert order(direct(sooner)) is Order.ADMISSIBLE
    for source in ("safety_at", "market_at"):  # a safety or a market row with the same stamp
        found = study.case_of(signal(**{source: at(4)}, stored_by=ended(5)))
        assert order(found) in (Order.NOT_PROVEN, Order.MISSING)
        assert found.earliest_executable_at is None


def test_an_estimated_availability_is_never_a_yes() -> None:
    guess = timing.available(recorded_at=at(1), bound=timedelta(seconds=1), source="row")
    assert guess.basis is Basis.ESTIMATED
    found = told(direct(guess))
    assert found.answer == "UNKNOWN" and found.reasons == ("ESTIMATE_ONLY",)
    assert found.basis is Basis.ESTIMATED


def test_an_unknown_commit_leaves_everything_open() -> None:
    nothing = timing.available(recorded_at=at(1), source="row")  # neither a read nor a bound
    assert nothing.at is None and nothing.basis is Basis.UNKNOWN
    found = told(direct(nothing))
    assert (found.answer, found.reasons, found.entry_at) == ("UNKNOWN", ("MOMENT_MISSING",), None)
    open_end = study.case_of(signal(stored_by=Available(None, Basis.UNKNOWN, "si_runs", at(4))))
    assert timing.stored_in_time(open_end) is None and order(open_end) is Order.MISSING


def test_proven_visible_before_and_proven_visible_after() -> None:
    before = timing.available(recorded_at=at(1), seen_at=at(2), source="row")
    assert before.basis is Basis.PROVEN and order(direct(before)) is Order.ADMISSIBLE
    assert told(direct(before)).answer == "YES" and told(direct(before)).entry_at == at(34)
    # A read finds a row at the latest: only the row's own stamp shows that it came later.
    read_late = timing.available(recorded_at=at(1), seen_at=at(8), source="row")
    assert order(direct(read_late)) is Order.NOT_PROVEN
    after = timing.available(recorded_at=at(7), seen_at=at(8), source="row")
    found = told(direct(after))
    assert order(direct(after)) is Order.INADMISSIBLE
    assert found.class_ is timing.Class.DECIDED_TOO_SOON and found.answer == "NO"
    assert found.reasons == ("EVIDENCE_AFTER_DECISION",) and found.entry_at is None


def test_a_decision_before_its_evidence_was_complete_is_not_repaired() -> None:
    late = signal(safety_at=at(9), stored_by=ended(6))
    case = study.case_of(late)
    assert order(case) is Order.INADMISSIBLE and case.decided_at == at(3)
    whole = timing.together([Available(at(1), Basis.PROVEN, "a", at(1)), case.evidence])
    assert whole.at == case.evidence.at and whole.basis is Basis.ESTIMATED  # the weakest part


def test_a_decision_stored_before_it_was_made_contradicts_itself() -> None:
    sooner = Available(at(1), Basis.PROVEN, "row", at(1))
    case = direct(sooner, decided=5, stored=4)
    assert order(case) is Order.CONTRADICTORY and case.earliest_executable_at is None
    assert told(case).reasons == ("MOMENTS_CONTRADICT",)


def test_safety_that_came_late_does_not_make_the_earlier_decision_safe() -> None:
    late = signal(safety_at=at(50), stored_by=ended(6))
    assert timing.causality(study.case_of(late)).why == "EVIDENCE_AFTER_DECISION"
    assert told(study.case_of(late)).answer == "NO"
    unknown = signal(checks={"security": "UNKNOWN"}, persisted_at=at(5), stored_by=ended(6, 5))
    found = told(study.case_of(unknown), safety="UNKNOWN")
    assert found.answer == "NO" and found.reasons == ("NO_SAFETY_PROOF",)


def consensus(hints: Sequence[Hint]) -> int:
    s = subject(consensus_market(), hints=hints, prior=winners(1, 2, 3, 4))
    return len(measure.confirmed_consensus(s))


def test_a_relation_imported_later_joins_nobody_before() -> None:
    names = tuple(sorted(wallet(n) for n in (1, 2, 3, 4)))
    begin = T0 + timedelta(seconds=30)
    known = consensus([Hint("SAME_SLOT_BUYS", names, begin - timedelta(hours=1))])
    later = consensus([Hint("SAME_SLOT_BUYS", names, begin + timedelta(hours=1))])
    assert known == 0 and later == consensus([]) > 0


def market(*proofs: Proof) -> windows.Market:
    return windows.Market("m", proofs=list(proofs), recorded_from=at(-9_000))


def test_a_watch_stored_after_its_end_and_a_running_proof() -> None:
    whole = Proof("w", "m", at(0), at(900), at(901), final=True)
    assert market(whole).state(at(400), 300, at(405))["state"] == windows.LATER
    running = Proof("w", "m", at(0), at(400), at(402), final=False)
    both = market(running, whole)
    assert both.state(at(400), 300, at(405))["state"] == windows.KNOWN
    assert both.state(at(400), 300, at(402))["state"] == windows.LATER  # not yet readable


def test_just_before_exactly_at_and_after_the_end() -> None:
    early = Available(at(1), Basis.PROVEN, "row", at(1))
    just = direct(early, decided=119, stored=119.9)
    assert told(just, delay=0).answer == "YES"
    exact = direct(early, decided=119, stored=120)
    assert timing.stored_in_time(exact) is True and told(exact, delay=0).answer == "YES"
    after = direct(early, decided=119, stored=120.001)
    assert timing.stored_in_time(after) is False
    assert told(after, delay=0).class_ is timing.Class.EXPIRED_BEFORE_PERSISTENCE
    inside = direct(early, decided=60, stored=90)
    assert told(inside).entry_at == at(120) and told(inside).answer == "YES"
    beyond = direct(early, decided=60, stored=91)  # stored in time, entered after the end
    assert timing.stored_in_time(beyond) is True and told(beyond).answer == "NO"
    assert told(beyond).reasons == ("ENTRY_AFTER_VALIDITY",)
    # A run that began before the end and was over after it leaves the question open.
    astride = study.case_of(signal(persisted_at=at(110), stored_by=ended(130, 110)))
    assert timing.stored_in_time(astride) is None
    assert told(astride, delay=0).reasons == ("END_WITHIN_BOUNDS",)


def test_a_price_and_a_safety_proof_do_not_replace_each_other() -> None:
    early = Available(at(1), Basis.PROVEN, "row", at(1))
    no_price = told(direct(early), price=False)
    assert no_price.answer == "NO" and no_price.reasons == ("NO_PRICE",)
    no_safety = told(direct(early), safety="UNKNOWN")
    assert no_safety.answer == "NO" and no_safety.reasons == ("NO_SAFETY_PROOF",)
    open_order = timing.reach(
        direct(early), delay=30, price_proven=True, safety="PASS", price_order_open=True
    )
    assert open_order.answer == "UNKNOWN" and open_order.reasons == ("PRICE_ORDER_OPEN",)


# ------------------------------------------- one signal that passes everything, and one planted


def qualified(safety: float = 20) -> tuple[SignalCandidate, list[SignalDecision]]:
    s = subject(consensus_market(), prior=winners(4))
    return judged(s, lead_trigger(s, wallet(4)), [reading(safety)])


def stored(
    c: SignalCandidate, d: SignalDecision, *, safety: timedelta, last: timedelta
) -> study.Signal:
    """That decision as the service would have written it, five seconds after the receipt."""
    begun = c.available_at + timedelta(seconds=5)
    return study.Signal(
        c.key, c.strategy, c.mint, c.signal_at, c.available_at, d.decided_at, begun,
        {str(g["key"]): str(g["status"]) for g in d.gates}, True,
        imported_at=c.available_at, detected_at=begun, safety_at=c.available_at + safety,
        stored_by=Available(begun + last, Basis.BOUNDED, "si_runs", begun),
    )  # fmt: skip


PRICED = study.Priced("PROVEN")


def test_a_fully_qualified_synthetic_signal_passes_every_step() -> None:
    c, decisions = qualified()
    assert decisions[-1].state is State.PAPER_SIGNAL
    s = stored(c, decisions[-1], safety=timedelta(seconds=-60), last=timedelta(seconds=1))
    case = study.case_of(s)
    found = study.steps(s, case, PRICED, study.PRIMARY)
    assert set(found.values()) == {True} and set(found) == set(study.STEPS)
    assert told(case).answer == "YES" and told(case).basis is Basis.BOUNDED
    assert study.tally([found])["executable"] == {"yes": 1, "no": 0, "unknown": 0}


def test_the_same_signal_with_a_planted_look_ahead_is_caught() -> None:
    """Every check says PASS and the price is there: only the time of the evidence is wrong."""
    c, decisions = qualified()
    ahead = stored(c, decisions[-1], safety=timedelta(seconds=30), last=timedelta(seconds=1))
    found = study.steps(ahead, study.case_of(ahead), PRICED, study.PRIMARY)
    assert found["qualified"] is True and found["fully_checked"] is True
    assert found["causal"] is False and found["position"] is False
    assert told(study.case_of(ahead)).answer == "NO"
    assert study.tally([found])["executable"]["yes"] == 0
    # Within the bounds of the run it is not proven either way, and still no yes.
    maybe = stored(c, decisions[-1], safety=timedelta(seconds=5), last=timedelta(seconds=9))
    found = study.steps(maybe, study.case_of(maybe), PRICED, study.PRIMARY)
    assert found["causal"] is None and found["position"] is None
    assert study.tally([found])["executable"] == {"yes": 0, "no": 0, "unknown": 1}


def test_a_second_decision_after_new_evidence_is_one_of_its_own() -> None:
    s = subject(consensus_market(), prior=winners(4))
    trigger = lead_trigger(s, wallet(4))
    moment = s.tape.trades[trigger.index].at
    late = (moment - T0).total_seconds() + 60
    _, decisions = judged(s, trigger, [reading(late)])
    assert [d.state for d in decisions] == [State.WAITING_FOR_EVIDENCE, State.PAPER_SIGNAL]
    assert decisions[1].decided_at == moment + timedelta(seconds=60) > decisions[0].decided_at
    # The first keeps its open verdict: what came later never reaches back into it.
    assert any(g["key"] == "security" and g["status"] == "UNKNOWN" for g in decisions[0].gates)


def test_a_hypothetical_decision_leaves_the_stored_one_as_it_was() -> None:
    s = signal(market_at=at(1), market_done=at(8), stored_by=ended(5))
    before = (s, study.case_of(s))
    late = timedelta(seconds=10)
    again = replace(s, decided_at=at(3) + late, persisted_at=at(4) + late, seen_at=at(9),
                    stored_by=None)  # fmt: skip
    simulated = study.case_of(again)
    assert simulated.basis is Basis.SIMULATED and told(simulated).basis is Basis.SIMULATED
    assert (s, study.case_of(s)) == before and order(study.case_of(s)) is Order.NOT_PROVEN


def test_whole_seconds_and_microseconds_are_not_compared_as_equals() -> None:
    """A block time is a whole second cut off: a receipt within it comes after it."""
    block = signal(signal_at=at(0), received_at=at(0.4), imported_at=at(0.9), decided_at=at(0.4),
                   persisted_at=at(4), stored_by=ended(5))  # fmt: skip
    case = study.case_of(block)
    assert order(case) is Order.ADMISSIBLE and case.evidence.not_before == at(0.9)
    # Trades in the second of the entry leave the price open, whatever their fraction.
    s = subject(consensus_market())
    second = s.tape.trades[-1].at
    assert study.same_second(s.evidence, second + timedelta(milliseconds=700))
    assert not study.same_second(s.evidence, second + timedelta(seconds=1))


def test_contradicting_stamps_are_named_and_never_resolved() -> None:
    backwards = timing.available(recorded_at=at(5), seen_at=at(2), source="row")
    assert backwards.basis is Basis.CONTRADICTORY and backwards.at is None
    assert told(direct(backwards)).reasons == ("MOMENTS_CONTRADICT",)
    run = signal(stored_by=storing.bounded(at(4), at(2), None, None))
    assert order(study.case_of(run)) is Order.CONTRADICTORY
    early = Available(at(-5), Basis.PROVEN, "row", at(-5))  # known before it happened
    assert order(direct(early)) is Order.CONTRADICTORY


def test_the_end_of_a_run_is_bounded_by_the_next_one_or_assumed() -> None:
    longest = timedelta(seconds=30)
    assert storing.bounded(at(4), at(5), at(6), longest) == Available(
        at(5), Basis.BOUNDED, "si_runs", at(4)
    )
    assert storing.bounded(at(4), None, at(20), longest).at == at(20)
    # A later run proves it however late it came: that is wide, and no assumption.
    far = storing.bounded(at(4), None, at(400), longest)
    assert far.at == at(400) and far.basis is Basis.BOUNDED
    alone = storing.bounded(at(4), None, None, longest)
    assert alone.at == at(34) and alone.basis is Basis.ESTIMATED
    assert storing.bounded(at(4), None, None, None).basis is Basis.UNKNOWN


def test_the_running_validations_are_unchanged() -> None:
    assert protocols.current() == {
        "wi-research-1": "42f38abfb434", "wi-exit-1": "a643a096daed",
        "mi-rules-1": "b2004e627baf", "si-rules-1": "477d4c353b3a",
        "si-operation-1": "6af9872e2ea9", "si-d1": "3ae61e0ffd5f", "si-e1": "30a48d7c4b04",
    }  # fmt: skip


def test_every_composite_is_as_good_as_its_worst_part() -> None:
    for worst in Basis:
        parts = [Available(at(1), b, "x", at(0)) for b in (Basis.PROVEN, worst)]
        assert timing.together(parts).basis is worst


# ------------------------------------------------------------- what a scenario would have known


def test_a_check_is_answered_only_by_what_the_scenario_would_have_seen() -> None:
    passed = knowledge.of({k: "PASS" for k in knowledge.RESTS_ON if k != knowledge.ONE_GROUP})
    same = knowledge.judge(passed, frozenset())
    assert same.complete is True and same.qualified is True
    other = scenarios.Setup(watchpolicy.POLICIES["EFFICIENT"]).changed
    assert scenarios.Setup(fast=True, disconnects=0.4).changed == frozenset()
    assert scenarios.Setup(security_first=True).changed == {knowledge.READING}
    moved = knowledge.judge(passed, other)
    assert moved.complete is None and moved.qualified is None and moved.safety is None
    # What the watch itself refused stays refused; an unanswered reading is no refusal.
    refused = knowledge.of({"exit": "REJECTED", "security": "UNKNOWN"})
    assert knowledge.judge(refused, other).decided is True
    assert knowledge.judge(refused, other).qualified is False
    group = knowledge.of({"manipulation": "REJECTED"}, {"manipulation": "ONE_GROUP"})
    assert knowledge.judge(group, frozenset()).decided is True
    assert knowledge.judge(group, other).decided is None  # other relations would be known
    assert knowledge.judge(None, frozenset()).complete is None  # no decision is no pass


def test_a_window_that_begins_before_the_watch_rests_on_more_than_the_watch() -> None:
    """Five minutes are read, and the watch had run for less: what lies before it came from an
    earlier watch or the history of a wallet, which other rules would not have had."""
    buyer = knowledge.of({"manipulation": "REJECTED"}, {"manipulation": "DOMINANT_BUYER"})
    other = scenarios.Setup(watchpolicy.POLICIES["EFFICIENT"]).changed
    early, whole = knowledge.reaching(200.0, "A"), knowledge.reaching(300.0, "A")
    # The decision waits for the trade before its window, whenever that came.
    assert early == {"activity", "manipulation", "data"} and whole == {"data"}
    assert knowledge.reaching(300.0, "D") == {"manipulation", "data"}  # its window is longer
    late = knowledge.of({"data": "INCOMPLETE"})
    assert knowledge.judge(late, other, whole).complete is None
    assert knowledge.judge(late, frozenset(), whole).complete is False  # as it was recorded
    assert knowledge.judge(buyer, other, early).decided is None
    assert knowledge.judge(buyer, other, whole).decided is True
    assert knowledge.judge(buyer, frozenset(), early).decided is True  # as it was recorded
    quiet = knowledge.of({"activity": "INCOMPLETE"})
    assert knowledge.judge(quiet, other, early).complete is None
    assert knowledge.judge(quiet, other, whole).complete is False


@pytest.mark.parametrize(
    ("offset", "lag", "check", "most"),
    [
        (400.0, 3.0, "activity", 0.0), (301.0, 3.0, "activity", 0.5),
        (301.0, 3.0, "manipulation", 0.5), (301.0, 0.0, "manipulation", 0.0),
        (400.0, 3.0, "data", 0.5), (400.0, 3.0, "venue", 0.0),
    ],
)  # fmt: skip
def test_a_window_is_counted_back_from_the_block_and_not_from_the_receipt(
    offset: float, lag: float, check: str, most: float
) -> None:
    open_ = knowledge.of({check: "INCOMPLETE"})
    raised = scenarios.Raised(
        offset, "A", open_, open_, 0.5, False, sound_now=0.5, rated=False, lag=lag
    )
    trace = scenarios.Trace("fresh", 900, 60, (1.0,), (1.0,), (), (raised,))
    setup = scenarios.Setup(watchpolicy.POLICIES["REFILL"])
    day, slot = scenarios.Day(), scenarios._Slot(trace, 900.0, 900.0)
    scenarios._close(day, slot, setup)
    assert (day.checkable["A"], day.checkable_open["A"]) == (0.0, most)


def test_the_checks_and_their_sources_are_complete() -> None:
    assert set(knowledge.RESTS_ON) - {knowledge.ONE_GROUP} == set(NAMES)
    assert {x for on in knowledge.RESTS_ON.values() for x in on} <= set(knowledge.SOURCES)
