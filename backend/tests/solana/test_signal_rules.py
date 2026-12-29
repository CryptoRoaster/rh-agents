"""Signal Intelligence, the rules: strategies, checks, score, execution, statistics.

Every market is a SYNTHETIC FIXTURE. The numbers in the names are those of the
order's list of required tests.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from datetime import timedelta

import pytest

from src.solana.signals import (
    agents,
    decide,
    execution,
    expectancy,
    gates,
    lifecycle,
    measure,
    portfolio,
    profiles,
    rejections,
    rules,
    scoring,
)
from src.solana.signals.contracts import LookAhead, State, Status, plain
from src.solana.signals.marketport import Book
from src.solana.wallets.exits.evidence import Watch
from src.solana.wallets.research import costs, stats
from src.solana.wallets.research import rules as research
from tests.solana.signal_support import (
    CREATOR,
    ESTABLISHED,
    LATER,
    MINT,
    NOTHING,
    SOL,
    T0,
    Hint,
    accumulation_market,
    after,
    at,
    consensus_market,
    found,
    judged,
    lead_trigger,
    reading,
    status,
    subject,
    track_record,
    wallet,
    winners,
)
from tests.solana.test_strategy_research import growing, recorded

SIZE = rules.PRIMARY["size"]


def d_case(readings=(), market=ESTABLISHED, **kw):
    kw.setdefault("prior", winners(1, 2, 3, 4))
    s = subject(consensus_market(), **kw)
    trigger = measure.confirmed_consensus(s)[0]
    return s, *judged(s, trigger, readings, market)


# --- strategy A --------------------------------------------------------------------------


def test_01_a_wallet_with_a_record_known_before_the_signal_counts():
    s = subject(consensus_market(), prior=winners(4))
    c, decisions = judged(s, lead_trigger(s, wallet(4)), [reading(20)])
    assert c.wallets[0].record == "POSITIVE" and c.wallets[0].prior_closed == 4
    assert decisions[-1].state is State.PAPER_SIGNAL
    assert not [k for k in decisions[-1].components if k["key"] == "consensus" and k["applies"]]


def test_02_a_record_imported_after_the_signal_proves_nothing():
    late = [{**r, "known_at": at(9_000)} for r in winners(4)]
    s = subject(consensus_market(), prior=late)
    c, decisions = judged(s, lead_trigger(s, wallet(4)), [reading(20)])
    assert c.wallets[0].record == "IMPORTED_LATER"
    assert status(decisions[-1], "history") == Status.INCOMPLETE
    assert decisions[-1].state is State.EXPIRED  # never a signal
    wallets = next(k for k in decisions[-1].components if k["key"] == "wallets")
    assert wallets["points"] == 0 and len(wallets["missing"]) == 3


def test_a_losing_record_refuses_the_signal():
    s = subject(consensus_market(), prior=track_record(wallet(4), wins=4, factor=0.5))
    _, decisions = judged(s, lead_trigger(s, wallet(4)), [reading(20)])
    assert decisions[-1].state is State.REJECTED and decisions[-1].reason == "history:REJECTED"


# --- strategies B and C ------------------------------------------------------------------


def crowd(count: int, *, together: bool) -> list:
    """`count` buyers within a minute; `together` puts them into two slots."""
    rows = recorded(growing(second=0, buyers=count, gap=3))
    if together:
        rows = [{**r, "slot": 1 if i < count // 2 else 2} for i, r in enumerate(rows)]
    return rows


def test_03_independent_wallets_are_separate_voices():
    s = subject(crowd(5, together=False), creator=None)
    heard, why = measure.voices(s, 4, 60, s.groups_at(at(60)))
    assert len(heard) == 5 and why == ()


def test_04_and_16_sixteen_dependent_wallets_are_one_voice():
    rows = crowd(16, together=False)
    names = tuple(sorted({r["wallet"] for r in rows}))
    assert len(names) == 16
    s = subject(rows, creator=None, hints=[Hint("SAME_SLOT_BUYS", names, at(-60))])
    last = len(rows) - 1
    heard, why = measure.voices(s, last, 60, s.groups_at(at(60)))
    assert len(heard) == 1 and "RELATION_HINT" in why
    everything = s.groups_at(LATER)
    assert measure.consensus(s, 3, 60, everything) == []
    assert measure.consensus(s, 3, 60, everything, naive=True) != []  # how it would mislead
    assert measure.consensus(s, 2, 60, everything, frozenset(names)) == []  # without the group
    assert measure.confirmed_consensus(s) == []


def test_the_same_slot_is_one_voice_and_a_hint_counts_only_once_it_was_found():
    s = subject(crowd(16, together=True), creator=None)
    assert len(measure.voices(s, 15, 60, s.groups_at(at(60)))[0]) == 2
    names = tuple(sorted(wallet(n) for n in range(5)))
    late = subject(
        crowd(5, together=False), creator=None, hints=[Hint("SAME_SLOT_BUYS", names, at(500))]
    )
    assert len(measure.voices(late, 4, 60, late.groups_at(at(60)))[0]) == 5
    assert len(measure.voices(late, 4, 60, late.groups_at(at(501)))[0]) == 1


def test_05_a_market_pattern_is_judged_without_looking_at_who_trades():
    s = subject(consensus_market(), prior=winners(1, 2, 3, 4))
    trigger = measure.Trigger("C", 32, {}, (), {})
    c, decisions = judged(s, trigger, [reading(20)])
    bare = subject(consensus_market())
    other, same = judged(bare, trigger, [reading(20)])
    assert c.wallets == [] and c.groups == ()
    assert plain(decisions) == plain(same) and other.key == c.key
    skipped = {k["key"] for k in decisions[-1].components if not k["applies"]}
    assert skipped == {"wallets", "consensus"} and decisions[-1].score_possible == 65
    signal = next(a for a in decisions[-1].agents if a["agent"] == "SIGNAL")
    assert signal["verdict"] == "NOT_INVOLVED"


# --- strategy D --------------------------------------------------------------------------


def test_a_fully_confirmed_consensus_is_a_hypothetical_signal():
    _, c, decisions = d_case([reading(20)])
    assert [d.state for d in decisions] == [State.PAPER_SIGNAL]
    assert all(g["status"] == "PASS" for g in decisions[0].gates)
    assert c.features["volume_ratio"] > rules.D["min_volume_ratio"]


def test_06_a_consensus_without_market_confirmation_is_refused():
    # They buy, but no more than the market saw before anyway.
    weak = consensus_market(amount=SOL // 7, buyers=(1, 2, 3))
    s = subject(weak, prior=winners(1, 2, 3, 4))
    c, decisions = judged(s, measure.confirmed_consensus(s)[0], [reading(20)])
    assert len(c.groups) >= 3 and c.features["volume_ratio"] < rules.D["min_volume_ratio"]
    assert decisions[-1].state is State.REJECTED
    assert [g["key"] for g in decisions[-1].gates if g["status"] != "PASS"] == ["volume"]


@pytest.mark.parametrize("market", [NOTHING, replace(ESTABLISHED, current={})])
def test_unproven_liquidity_in_usd_keeps_a_consensus_from_qualifying(market):
    _, _, decisions = d_case([reading(20)], market)
    assert status(decisions[-1], "liquidity_usd") == Status.UNKNOWN
    assert decisions[-1].state is State.EXPIRED


def test_07_without_a_security_reading_a_consensus_waits_and_then_expires():
    s, c, decisions = d_case([])
    assert [d.state for d in decisions] == [State.WAITING_FOR_EVIDENCE, State.EXPIRED]
    assert status(decisions[0], "security") == Status.UNKNOWN
    # One that arrives in time completes it, at the moment it arrived and not before.
    arrived = reading((c.signal_at - T0).total_seconds() + 120)
    decided = judged(s, measure.confirmed_consensus(s)[0], [arrived])[1]
    assert [d.state for d in decided] == [State.WAITING_FOR_EVIDENCE, State.PAPER_SIGNAL]
    assert decided[-1].decided_at == arrived.known_at
    too_late = reading((c.signal_at - T0).total_seconds() + 5_000)
    refused = judged(s, measure.confirmed_consensus(s)[0], [too_late])[1]
    assert refused[-1].state is State.EXPIRED
    assert decide.security_of([too_late], c.available_at, LATER).reasons == ("ONLY_LATER_EVIDENCE",)


def test_an_expired_reading_is_stale_and_a_failed_one_stays_failed():
    old = reading(-rules.SECURITY_MAX_AGE - 200)
    _, _, decisions = d_case([old])
    assert status(decisions[0], "security") == Status.STALE
    failed = reading(-rules.SECURITY_MAX_AGE - 200, "FAIL")
    _, _, decisions = d_case([failed])
    assert decisions[-1].state is State.REJECTED
    assert decisions[-1].reason == "security:REJECTED"


def test_a_young_market_is_refused_and_first_seen_is_only_a_lower_bound():
    _, _, decisions = d_case([reading(20)], age=timedelta(hours=1))
    assert status(decisions[-1], "age") == Status.REJECTED
    s = subject(consensus_market(), prior=winners(1, 2, 3, 4))
    s.launched_at = None
    decided = judged(s, measure.confirmed_consensus(s)[0], [reading(20)])[1]
    assert status(decided[-1], "age") == Status.UNKNOWN


def test_an_unobserved_interval_is_unknown_and_an_observed_silent_one_is_inactive():
    s = subject(consensus_market(), watched=None, hours=3)
    tally = s.tally(at(200), rules.HOUR, 24, LATER)
    assert tally.active < 20 and tally.unknown > 0 and tally.at_least(20) is None
    s.evidence.watches = [Watch(at(-90_000), at(400), "ENDED")]
    observed = s.tally(at(200), rules.HOUR, 24, LATER)
    assert observed.unknown == 0 and observed.at_least(20) is False


def test_a_creator_sale_and_a_dominant_buyer_exclude():
    steps = [(CREATOR, "BUY", SOL, 5.0), (CREATOR, "SELL", 1_000_000_000, 15.0)]
    rows = recorded(sorted([*growing(second=20, buyers=6, gap=20), *steps], key=lambda x: x[3]))
    s = subject(rows)
    c, decisions = judged(s, measure.confirmed_consensus(s)[0], [reading(1)])
    assert status(decisions[-1], "creator") == Status.REJECTED
    s = subject(recorded([(wallet(1), "BUY", 20 * SOL, 1.0), *growing(5, 4, 10, first=2)]))
    c = found(s, measure.confirmed_consensus(s)[0], [reading(0)])
    assert c.features["top_buyer_share"] > rules.MAX_BUYER_SHARE
    assert next(g for g in gates.check(c) if g["key"] == "manipulation")["status"] == "REJECTED"


# --- strategy E --------------------------------------------------------------------------


def e_case(steps=()):
    s = subject(accumulation_market(steps), prior=winners(1, 2, 3))
    trigger = measure.accumulation(s)[0]
    return s, *judged(s, trigger, [reading(2_300)])


def climb(second: float, total: int, buys: int = 6) -> list:
    return [(wallet(6 + n), "BUY", total // buys, second + 4 * n) for n in range(buys)]


def test_08_09_10_an_accumulation_is_decided_alike_whatever_followed():
    trigger = 2_400.0
    held = 60_000_000_000_000
    cases = {
        "breakout": climb(trigger + 40, 6 * SOL),
        "nothing": [],
        "sell-off": [(wallet(17), "SELL", held, trigger + 45)],
    }
    results = {name: e_case(steps) for name, steps in cases.items()}
    first = plain(results["breakout"][2])
    assert results["breakout"][2][-1].state is State.PAPER_SIGNAL
    nets = {}
    for name, (s, c, decisions) in results.items():
        assert plain(decisions) == first  # the later course is in none of them
        nets[name] = execution.primary(after(s, c)).net
    assert nets["breakout"] > nets["nothing"] > nets["sell-off"]
    assert nets["nothing"] < 0  # an accumulation nothing followed costs its fees


@pytest.mark.parametrize(
    "change",
    [
        {"range": 0.4}, {"change": 0.3}, {"net": SOL}, {"net_second": -1}, {"buyers_second": 1},
        {"liquidity_change": -0.1}, {"top_buyer_share": 0.9}, {"proven": False},
    ],
)  # fmt: skip
def test_every_condition_of_an_accumulation_is_needed(change):
    s = subject(accumulation_market())
    trigger = measure.accumulation(s)[0]
    facts = dict(trigger.facts)
    assert measure.accumulates(facts, trigger.voices)
    assert not measure.accumulates({**facts, **change}, trigger.voices)


# --- score, unknown data, agents ---------------------------------------------------------


def good_history(strategy: str = "D", net: int = 20_000_000, count: int = 80) -> scoring.Record:
    record = scoring.Record()
    for n in range(count):
        start = T0 - timedelta(days=30) + timedelta(hours=8 * n)
        record.add(
            strategy,
            scoring.Closed(
                start + timedelta(minutes=3), f"Mint{n}", "ESTABLISHED",
                net if n % 5 else -net // 2, start, start + timedelta(minutes=1),
            ),
        )  # fmt: skip
    return record


def test_11_a_high_score_never_overrides_a_failed_check():
    s = subject(consensus_market(), prior=winners(1, 2, 3, 4))
    trigger = measure.confirmed_consensus(s)[0]
    _, clean = judged(s, trigger, [reading(20)], record=good_history())
    _, broken = judged(s, trigger, [reading(20, "FAIL")], record=good_history())
    assert broken[-1].score == clean[-1].score >= 75
    assert broken[-1].state is State.REJECTED
    fuse = next(a for a in broken[-1].agents if a["agent"] == "FUSE")
    assert "Widerspruch" in fuse["reason"]
    sentinel = next(a for a in broken[-1].agents if a["agent"] == "SENTINEL")
    assert sentinel["influence"] == "BLOCKS" and "NOT_GRANTED" in sentinel["reason"]


def test_12_unknown_data_earns_no_points_and_passes_no_check():
    s = subject(consensus_market(), watched=None, creator=None)
    trigger = measure.confirmed_consensus(s)[0]
    c = found(s, trigger, [], NOTHING)
    blind = replace(
        c,
        wallets=[],
        features={},
        market=replace(c.market, liquidity_lamports=None, steps=None, hours=None, age_seconds=None),
        execution=replace(c.execution, state=None, impact=None, round_trip_cost=None),
    )
    empty = scoring.Record().before("D", "OLDER", c.available_at)
    scored = scoring.score(blind, empty, c.available_at)
    assert scored["score"] == 0 and scored["possible"] == 100
    assert scored["missing_points"] == 100 and all(k["missing"] for k in scored["components"])
    assert not [g for g in gates.check(blind) if g["status"] == "PASS" and g["key"] not in
                ("venue", "data")]  # fmt: skip


def test_the_weights_are_one_hundred_and_missing_parts_lower_no_maximum():
    assert sum(rules.WEIGHTS.values()) == 100
    _, _, decisions = d_case([reading(20)])
    assert decisions[0].score_possible == 100
    history = next(k for k in decisions[0].components if k["key"] == "history")
    assert history["points"] == 0 and history["of"] == 15 and history["missing"]
    for part in decisions[0].components:
        assert part["points"] <= part["of"]
        assert part["points"] == pytest.approx(sum(p["points"] for p in part["parts"]), abs=0.05)


def test_all_ten_agents_answer_deterministically_and_none_releases_a_trade():
    _, _, one = d_case([reading(20)])
    _, _, two = d_case([reading(20)])
    assert plain(one) == plain(two)
    assert [a["agent"] for a in one[0].agents] == list(agents.TASKS) and len(agents.TASKS) == 10
    assert {a["verdict"] for a in one[0].agents} <= set(agents.VERDICTS)
    assert (
        "Keine Social-Daten" in next(a for a in one[0].agents if a["agent"] == "SIGNAL")["reason"]
    )


def test_an_ablation_sees_a_component_that_repeats_another_one():
    rows = []
    for n in range(40):
        value = float(n % 10)
        points = {"market": value, "consensus": value, "wallets": float((n * 7) % 11)}
        rows.append((points, int(value * 1_000)))
    result = scoring.ablation(rows)
    double = [o["pair"] for o in result["overlap"] if o["double"]]
    assert double == [["market", "consensus"]]
    assert result["components"]["history"]["alone"] is None  # never varied: says nothing
    assert scoring.ablation(rows[:5])["score"] is None


# --- causality ---------------------------------------------------------------------------


def test_13_nothing_that_came_later_changes_a_decision():
    whole = consensus_market(after=[*climb(400, 9 * SOL), (wallet(1), "SELL", 10**12, 900.0)])
    prior = winners(1, 2, 3, 4)
    readings = [reading(20), reading(5_000, "FAIL")]
    full = subject(
        whole, prior=prior, hints=[Hint("SAME_SLOT_BUYS", (wallet(1), wallet(2)), at(999))]
    )
    trigger = measure.confirmed_consensus(full)[0]
    cut = subject(whole[: trigger.index + 1], prior=prior)
    assert measure.confirmed_consensus(cut)[0].index == trigger.index
    a, one = judged(full, trigger, readings)
    b, two = judged(cut, measure.confirmed_consensus(cut)[0], readings[:1])
    assert plain(a) == plain(b) and plain(one) == plain(two)


def test_the_guard_refuses_evidence_from_after_the_decision():
    _, c, _ = d_case([reading(20)])
    c.known_by(c.available_at)
    with pytest.raises(LookAhead):
        c.known_by(c.available_at - timedelta(seconds=1))
    later = replace(c.security.provenance, available_at=c.available_at + timedelta(seconds=1))
    with pytest.raises(LookAhead):
        replace(c, security=replace(c.security, provenance=later)).known_by(c.available_at)
    with pytest.raises(LookAhead):
        scoring.score(c, good_history(count=100).before("D", "OLDER", LATER), c.available_at)


def test_a_history_holds_only_what_had_closed_before_the_hour():
    record = good_history(count=20)
    closed = sorted(r.known_at for r in record.rows["D"])
    evidence = record.before("D", "ESTABLISHED", closed[11] + timedelta(seconds=1))
    assert evidence.cases <= 12 and evidence.provenance.available_at <= closed[11]


# --- execution ---------------------------------------------------------------------------


def priced(steps, *, watched=600.0, **kw):
    s = subject(recorded(steps), watched=watched, **kw)
    base = at(0)
    index = s.tape.index_at(base)
    return s, execution.outcome(
        s.evidence, base=base, price=s.view.price[index], groups=kw.get("groups", {}), now=LATER
    )


def test_17_every_cost_is_counted_once():
    _, c, _ = d_case([reading(20)])
    s = subject(consensus_market(after=climb(120, 3 * SOL)))
    result = execution.outcome(s.evidence, base=c.available_at, price=None, groups={}, now=LATER)
    for cost in rules.COSTS:
        parts = execution.primary(result, cost).parts
        assert parts is not None
        spent = sum(v for k, v in parts.items() if k not in ("gross", "net"))
        assert parts["net"] == parts["gross"] - spent
        assert (spent == 0) == (cost == "none")
    nets = [execution.primary(result, cost).net for cost in rules.COSTS]
    assert nets == sorted(nets, reverse=True) and len(set(nets)) == 4
    standard = execution.primary(result).parts
    assert standard["tip"] == standard["rent"] == 0  # stated as extra only in the adverse case


def test_18_an_entry_and_an_exit_are_filled_at_the_market_of_that_moment():
    s, result = priced([*growing(-60, 6, 10), *growing(20, 12, 10, first=6)])
    entry = result["entries"]["30"]
    seen = [t for t in s.tape.trades if t.at <= at(30)][-1]
    assert entry["state"][:2] == [seen.vq, seen.vt]
    settled = execution.settle(result, delay=30, size=SIZE, cost="none", leave="PROFIT")
    limit = entry["state"][0] / entry["state"][1] * (1 + rules.TAKE_PROFIT)
    hit = next(t for t in s.tape.trades if t.at > at(30) and t.vq / t.vt >= limit)
    # Reached there, sold one delay later at whatever the market was then.
    assert settled.exit_at == hit.at + timedelta(seconds=30)
    assert settled.trigger == "PROFIT"


def test_a_stop_is_never_filled_at_its_own_level():
    drop = [(wallet(0), "SELL", 200_000_000_000_000, 40.0), (wallet(1), "SELL", 10**13, 65.0)]
    _, result = priced([(wallet(0), "BUY", 20 * SOL, -20.0), (wallet(1), "BUY", SOL, -10.0), *drop])
    settled = execution.settle(result, delay=30, size=SIZE, cost="none", leave="STOP")
    assert settled.status == "PROVEN" and settled.net / SIZE < -rules.STOP_LOSS - 0.1


def test_19_and_21_a_missing_exit_stays_open_and_is_no_sale_at_the_end():
    _, result = priced(growing(-60, 10, 10), watched=30.0)
    settled = execution.primary(result)
    assert settled.status == execution.UNRESOLVED and settled.net is None and settled.reason
    assert execution.primary(result, "adverse").net is None
    long = execution.settle(result, delay=5, size=SIZE, cost="standard", leave="T86400")
    assert long.status == execution.UNRESOLVED and long.net is None


def test_20_a_gap_is_never_bridged():
    rows = recorded(growing(-60, 20, 10))
    gap = rows[:9] + rows[11:]
    s = subject(gap)
    result = execution.outcome(s.evidence, base=at(0), price=None, groups={}, now=LATER)
    inside = execution.outcome(s.evidence, base=at(5), price=None, groups={}, now=LATER)
    assert result["entries"]["30"]["status"] == execution.UNRESOLVED
    assert "state" not in inside["entries"]["15"]
    covered = result["horizons"]["60"]
    assert covered["coverage"] < 1 and "best" not in covered


def test_what_has_not_happened_yet_is_pending_and_a_proven_value_is_kept():
    s = subject(recorded(growing(-60, 20, 10)))
    early = execution.outcome(s.evidence, base=at(0), price=None, groups={}, now=at(155))
    assert early["entries"]["30"]["status"] == execution.PROVEN
    assert execution.primary(early).status == execution.PENDING
    late = execution.outcome(s.evidence, base=at(0), price=None, groups={}, now=LATER)
    merged = execution.complete(early, late)
    assert merged["entries"]["30"] == early["entries"]["30"]
    assert execution.primary(merged).status == execution.PROVEN
    changed = json.loads(json.dumps(late))
    changed["entries"]["30"]["state"][0] += 1
    assert execution.complete(merged, changed)["entries"]["30"] == early["entries"]["30"]


def test_a_followed_wallet_that_left_before_the_entry_triggers_at_once():
    steps = [*growing(-60, 8, 10), (wallet(1), "SELL", 10**12, 12.0), *growing(40, 8, 10, first=9)]
    s = subject(recorded(steps))
    groups = {wallet(1): "one", wallet(2): "two"}
    result = execution.outcome(s.evidence, base=at(0), price=None, groups=groups, now=LATER)
    left = result["exits"]["30"]["WALLET"]
    assert left["trigger"] == "WALLET" and left["trigger_at"] == at(30).isoformat()
    assert result["exits"]["30"]["REVERSAL"]["trigger"] == "MAX_HOLD"


def test_one_sol_is_priced_only_where_the_market_can_carry_it():
    _, thin = priced(growing(-60, 20, 10))
    assert execution.settle(thin, delay=30, size=SOL, cost="standard", leave="T60").reason == (
        "SIZE_NOT_REALISTIC"
    )
    _, deep = priced([(wallet(17), "BUY", 72 * SOL, -900.0), *growing(-60, 4, 10)], watched=2_000)
    found_ = execution.settle(deep, delay=30, size=SOL, cost="standard", leave="T60")
    assert (found_.status, found_.reason) == (execution.NO_ENTRY, "SIZE_NOT_REALISTIC")
    rich = costs.unpack(deep["entries"]["30"]["state"])
    state = [rich.vq * 2, rich.vt, 200 * SOL, rich.rt, rich.fee_bps, rich.creator_fee_bps]
    entry = {**deep["entries"]["30"], "state": state}
    leaving = {**deep["exits"]["30"]["T60"], "state": state}
    assert execution.price_case(entry, leaving, SOL, "standard").status == execution.PROVEN


# --- expected value, statistics, books ---------------------------------------------------


def case(n: int, factor: float | None, *, strategy="B", mint=None, group=None, minute=None, **kw):
    """One closed position whose exit price is `factor` times its entry price."""
    start = T0 + timedelta(minutes=n * 20 if minute is None else minute)
    vq, vt = 80 * SOL, 400_000_000_000_000
    entry_at = start + timedelta(seconds=30)
    leaving = {"status": "UNRESOLVED", "at": (entry_at + timedelta(seconds=60)).isoformat(),
               "reason": "NOT_OBSERVED"}  # fmt: skip
    if factor is not None:
        leaving = {
            "status": "PROVEN",
            "at": (entry_at + timedelta(seconds=60)).isoformat(),
            "state": [int(vq * factor), vt, 50 * SOL, 200_000_000_000_000, 95, 30],
        }
    entry = {"status": "PROVEN", "at": entry_at.isoformat(),
             "state": [vq, vt, 50 * SOL, 200_000_000_000_000, 95, 30]}  # fmt: skip
    outcome = {"entries": {"30": entry}, "exits": {"30": {"T60": leaving}}, "horizons": {}}
    values = {
        "key": f"case-{strategy}-{n}", "strategy": strategy, "mint": mint or f"Mint{n}",
        "signal_at": start, "base_at": start, "episode": decide.episode(start),
        "group": group or f"group{n}", "market_class": "NEW", "phase": "UNKNOWN",
        "security": "PASS", "state": "PAPER_CLOSED", "supported": True, "outcome": outcome,
    }  # fmt: skip
    return expectancy.Case(**{**values, **kw})


def test_22_the_expected_value_is_the_mean_of_every_case_and_open_ones_are_bounded():
    cases = [case(n, 1.5 if n % 3 == 0 else 0.8) for n in range(30)]
    facts = expectancy.evaluate(expectancy.sample(cases), seed="t")
    nets = [execution.primary(c.outcome).net for c in cases]
    assert facts["expected"] == round(sum(nets) / 30)
    assert facts["figures"]["hit_rate"] == round(10 / 30, 4)
    wins, losses = [n for n in nets if n > 0], [n for n in nets if n < 0]
    assert facts["average_win"] == round(sum(wins) / 10)
    assert facts["average_loss"] == round(sum(losses) / 20)
    assert facts["figures"]["profit_factor"] == round(sum(wins) / -sum(losses), 4)
    lost = [*cases, *(case(100 + n, None) for n in range(10))]
    with_open = expectancy.evaluate(expectancy.sample(lost), seed="t")
    assert with_open["expected"] == facts["expected"]  # not zero, not dropped silently:
    assert with_open["unresolved"] == 10 and with_open["unresolved_share"] == 0.25
    total = sum(nets) + 10 * costs.total_loss(SIZE, "standard")
    assert with_open["conservative"] == round(total / 40)


def test_a_result_that_is_positive_only_without_its_open_exits_does_not_qualify():
    good = [case(n, 1.4 + 0.01 * (n % 7), minute=n * 400) for n in range(200)]
    facts = expectancy.evaluate(expectancy.sample(good), seed="t")
    assert expectancy.enough(facts) and expectancy.positive(facts)
    assert expectancy.stage(facts) == "CANDIDATE"  # development alone never validates
    many = [*good, *(case(900 + n, None, minute=n * 400 + 200) for n in range(100))]
    hidden = expectancy.evaluate(expectancy.sample(many), seed="t")
    assert hidden["expected"] == facts["expected"] and not expectancy.positive(hidden)
    assert expectancy.stage(facts, facts, frozen=True) == "VALIDATED"
    assert expectancy.stage(facts, hidden, frozen=True) == "FAILED"
    assert expectancy.stage(facts, hidden, frozen=True, before="VALIDATED") == "DEGRADED"
    few = expectancy.evaluate(expectancy.sample(good[:5]), seed="t")
    assert expectancy.stage(few) == "INSUFFICIENT_DATA"
    assert expectancy.stage(facts, few, frozen=True) == "FORWARD_TESTING"
    one = [case(n, 0.93 if n else 60.0, minute=n * 400) for n in range(200)]
    assert not expectancy.positive(expectancy.evaluate(expectancy.sample(one), seed="t"))


def test_15_repeated_signals_of_one_opportunity_count_once():
    same = [case(n, 1.2, mint="Same", minute=n) for n in range(3)]
    later = case(9, 1.2, mint="Same", minute=60)
    sample = expectancy.sample([*same, later])
    assert len(sample.positions) == 2 and sample.repeated == 2
    assert sample.positions[0].key == "case-B-0"  # the first, not the best


def test_23_the_drawdown_follows_the_order_of_the_exits():
    assert stats.drawdown([5, -3, -4, 10, -2]) == 7
    book = portfolio.run("B", [case(n, f) for n, f in enumerate([1.5, 0.7, 0.7, 1.9])])
    nets = [e["net"] for e in book.curve]
    steps = [b - a for a, b in zip([0, *nets], nets, strict=False)]
    assert book.drawdown == stats.drawdown(steps) == -(steps[1] + steps[2])


def test_24_parallel_positions_share_one_capital_and_wait_for_proven_exits():
    together = [case(n, 1.1, minute=0) for n in range(14)]
    book = portfolio.summary(portfolio.run("B", together))
    assert book["entries"] == book["most_open"] == rules.MAX_OPEN == 10
    assert book["most_bound"] == rules.CAPITAL
    assert sum(book["refused"].values()) == 4
    stuck = [case(n, None, minute=0) for n in range(10)]
    after_ = [case(50 + n, 1.5, minute=500 + 20 * n) for n in range(5)]
    book = portfolio.summary(portfolio.run("B", [*stuck, *after_]))
    assert book["entries"] == 10 and book["closed"] == 0 and book["realised"] is None
    assert book["unresolved_capital"] == rules.CAPITAL and book["free"] == 0
    assert book["worst_case"] == -rules.CAPITAL


def test_the_combined_book_is_a_simulation_and_not_the_sum():
    cases = {
        "B": [case(n, 1.2, mint=f"M{n}", minute=0) for n in range(8)],
        "D": [case(n, 1.2, strategy="D", mint=f"M{n}", minute=0) for n in range(8)],
    }
    books = portfolio.books(cases)
    assert books["B"]["entries"] == books["D"]["entries"] == 8
    assert books["ALL"]["entries"] == 8 and books["ALL"]["by_strategy"] == {"D": 8}
    assert books["ALL"]["realised"] == books["D"]["realised"]
    group = [case(n, 1.2, group="bots", minute=0) for n in range(6)]
    assert portfolio.summary(portfolio.run("B", group))["refused"] == {"GROUP_LIMIT": 3}


def test_25_many_looks_are_corrected_and_clusters_widen_the_uncertainty():
    noise = {f"t{n}": 0.04 + 0.01 * n for n in range(40)}
    assert stats.benjamini_hochberg(noise, rules.FDR_Q) == set()
    assert stats.benjamini_hochberg({**noise, "real": 0.0001}, rules.FDR_Q) == {"real"}
    cases = [case(n, 1.3 if n % 20 < 10 else 0.8, mint=f"Mint{n % 20}") for n in range(200)]
    clustered = expectancy.evaluate(expectancy.sample(cases), seed="t")["intervals"]["token"]
    alone = [replace(c, mint=f"Own{i}") for i, c in enumerate(cases)]
    single = expectancy.evaluate(expectancy.sample(alone), seed="t")["intervals"]["token"]
    assert clustered["clusters"] == 20 and single["clusters"] == 200
    assert clustered["high"] - clustered["low"] > 2 * (single["high"] - single["low"])
    rows = expectancy.grid(cases, seed="t")
    assert [r["name"] for r in rows if r["primary"]] == [
        "delay:30", "size:100000000", "cost:standard", "exit:T60",
    ]  # fmt: skip
    assert all(r["tests"] == rows[0]["tests"] > 5 for r in rows)


def test_the_needed_sample_follows_from_the_spread_and_never_falls_below_the_minimum():
    calm = expectancy.sample([case(n, 1.1 + 0.001 * n) for n in range(20)])
    wild = expectancy.sample([case(n, 3.0 if n % 2 else 0.2) for n in range(20)])
    assert expectancy.needed(calm.positions) == rules.MINIMUMS["positions"]
    assert expectancy.needed(wild.positions) > 1_000
    assert expectancy.needed(calm.positions[:5]) is None


def test_comparisons_use_only_market_classes_both_sides_traded():
    left = [case(n, 1.3) for n in range(8)]
    right = [case(n + 20, 0.9, strategy="C") for n in range(8)]
    other = [case(n + 40, 9.0, strategy="C", market_class="OLDER") for n in range(8)]
    result = expectancy.compare(left, [*right, *other], seed="t")
    assert result["positions"] == [8, 8] and result["classes"] == ["NEW"] and result["low"] > 0


def own(n: int, net: int, *, phase="UPTREND", kind="NEW", hold=60, age=600, liquidity=3 * SOL):
    start = T0 + timedelta(hours=n)
    return {
        "mint": f"Mint{n}", "number": 0, "opened_at": start, "net": net, "phase": phase,
        "closed_at": start + timedelta(seconds=hold), "market_class": kind,
        "age_seconds": age, "liquidity": liquidity,
    }  # fmt: skip


def test_a_wallet_profile_says_unknown_until_there_are_enough_cases():
    few = profiles.profile([own(n, 5) for n in range(9)])
    assert few["phase"]["value"] == few["age"]["value"] == few["liquidity"]["value"] == "UNKNOWN"
    assert few["hold"] is None and few["entry_age"] is None and few["stability"] == "UNKNOWN"
    assert few["by_class"][0]["status"] == "UNKNOWN" and few["by_class"][0]["mean"] is None
    rows = [own(n, 5 if n < 12 else -9, phase="UPTREND" if n % 4 else "UNKNOWN") for n in range(24)]
    many = profiles.profile(rows)
    assert many["phase"] == {"value": "UPTREND", "share": 1.0, "known": 18, "of": 24}
    assert (many["age"]["value"], many["liquidity"]["value"]) == ("UNDER_1H", "UNDER_5_SOL")
    assert many["hold"] == 60 and many["hour"]["value"] == "NO_PREFERENCE"
    assert many["stability"] == "CHANGING" and many["net"] == 12 * 5 - 12 * 9
    mixed = profiles.profile([own(n, 1, kind="NEW" if n % 2 else "OLDER") for n in range(12)])
    assert {r["status"] for r in mixed["by_class"]} == {"UNKNOWN"}  # six each: no verdict on either


def test_a_wallets_own_positions_carry_the_market_at_their_entry():
    s = subject(recorded([*growing(0, 6, 10), (wallet(1), "SELL", 10**12, 70.0)]))
    whole = s.histories[wallet(1)].positions[MINT][0]
    assert whole.status == "OPEN" and profiles.own_positions(s, Book("UNAVAILABLE"), True) == []
    held = sum(e.tokens for e in whole.events if e.side == "BUY")
    s = subject(recorded([*growing(0, 6, 10), (wallet(1), "SELL", held, 70.0)]))
    found_ = profiles.own_positions(s, Book("UNAVAILABLE"), True)
    assert [r["address"] for r in found_] == [wallet(1)] and found_[0]["opened_at"] == at(10)
    assert found_[0]["liquidity"] == s.tape.trades[1].rq


# --- refusals ----------------------------------------------------------------------------


def test_37_a_refusal_is_classified_without_ever_being_reversed():
    _, _, refused = d_case([reading(20, "FAIL")])
    checks = plain(refused[-1].gates)
    rich, poor, unclear = (case(1, f).outcome for f in (5.0, 0.5, None))
    assert rejections.classify(checks, rich) == "REQUIRED"  # it rose: still required
    volume = [{**g, "status": "REJECTED" if g["key"] == "volume" else "PASS"} for g in checks]
    assert rejections.classify(volume, rich) == "MISSED"
    assert rejections.classify(volume, poor) == "LOSS_AVOIDED"
    assert rejections.classify(volume, unclear) == "UNDECIDABLE"
    unsafe = [{**g, "status": "UNKNOWN"} if g["key"] == "security" else g for g in volume]
    assert rejections.classify(unsafe, rich) == "UNDECIDABLE"  # nobody could have taken it safely
    assert rejections.classify(volume, None) == "NO_DATA"
    rows = {r["key"]: r for r in rejections.filters([(volume, rich), (volume, poor)])}
    assert rows["volume"]["losses_avoided"] == rows["volume"]["gains_excluded"] == 1
    assert rows["volume"]["alone"] == 2


# --- lifecycle, frozen rules, release ----------------------------------------------------


def test_the_states_follow_the_evidence_and_are_only_ever_added():
    s, c, decisions = d_case([reading(20)])
    stored = [
        {"state": str(d.state), "decided_at": d.decided_at, "reason": d.reason} for d in decisions
    ]
    outcome = after(s, c)
    steps = lifecycle.steps(c.available_at, stored, outcome)
    names = [str(x[0]) for x in steps]
    assert names == ["OBSERVED", "UNDER_REVIEW", "PAPER_SIGNAL", "PAPER_OPEN", "PAPER_CLOSED"]
    assert [x[1] for x in steps] == sorted(x[1] for x in steps)
    assert lifecycle.missing(names[:3], steps) == steps[3:]
    assert lifecycle.missing(names, steps) == []
    assert [str(x[0]) for x in lifecycle.missing([*names[:4], "UNRESOLVED"], steps)] == [
        "PAPER_CLOSED"
    ]
    broken = lifecycle.steps(c.available_at, stored, outcome, (at(100), "CREATOR_SOLD"))
    assert broken[-1][0] is State.INVALIDATED
    assert {x for own in lifecycle.COLUMNS.values() for x in own} == set(State)


def test_a_creator_sale_before_the_entry_invalidates_the_signal():
    s = subject(consensus_market(after=[]), prior=winners(1, 2, 3, 4))
    c = found(s, measure.confirmed_consensus(s)[0], [reading(20)])
    fail = reading((c.available_at - T0).total_seconds() + 10, "FAIL")
    until = c.available_at + timedelta(seconds=30)
    assert decide.invalidated(c, [fail], s, c.available_at, until)[1] == "SECURITY_FAILED"
    assert decide.invalidated(c, [reading(20)], s, c.available_at, until) is None


def test_26_the_frozen_research_rules_are_the_ones_that_were_frozen():
    assert research.PROTOCOL == "wi-research-1:42f38abfb434"
    from src.solana.wallets.exits import rules as exits

    assert exits.PROTOCOL == "wi-exit-1:a643a096daed"
    assert rules.PRIMARY == {k: research.PRIMARY[k] for k in ("delay", "size", "cost", "exit")}
    assert (rules.PRIMARY["delay"], rules.PRIMARY["size"]) == (30, SOL // 10)


def test_a_changed_threshold_is_another_version(monkeypatch):
    before, hypothesis = rules.digest_of(rules.document()), rules.hypothesis("D")["id"]
    monkeypatch.setitem(rules.D, "min_groups", 2)
    assert rules.digest_of(rules.document()) != before
    assert rules.hypothesis("D")["id"] != hypothesis
    assert rules.hypothesis("E")["id"].startswith("si-e1:")


def test_32_nothing_here_can_release_or_send_a_trade():
    from pathlib import Path

    folder = Path(rules.__file__).parent
    text = "\n".join(p.read_text() for p in sorted(folder.glob("*.py")))
    for word in ("httpx", "websockets", "aiohttp", "urllib", "TradeIntent", "solders", "sign_"):
        assert word not in text
    imports = Counter(
        line for line in text.splitlines() if "import" in line and "execution" in line
    )
    assert not [line for line in imports if "src.execution" in line or "src.risk" in line]
    assert '"trade_release": "NOT_GRANTED"' in text and "GRANTED" not in text.replace(
        "NOT_GRANTED", ""
    )
    assert MINT
