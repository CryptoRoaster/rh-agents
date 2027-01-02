"""The comparison itself: same cases on both sides, nothing counted twice, nothing from later.

SYNTHETIC FIXTURES only.
"""

from __future__ import annotations

import csv
import json
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.solana.efficiency import (
    baseline,
    cli,
    cohorts,
    detect,
    feasible,
    holdout,
    load,
    lookahead,
    observation,
    obstacles,
    protocols,
    register,
    replay,
    report,
    scenarios,
    sensitivity,
    stress,
    study,
)
from src.solana.efficiency.knowledge import Checks
from src.solana.efficiency.scenarios import APPROVED_REQUESTS, Raised, Setup, Trace
from src.solana.signals import rules, storing, timing
from src.solana.signals.timing import Available, Basis
from src.solana.wallets import dayplan
from src.solana.wallets.watchpolicy import WatchPolicy
from tests.solana.signal_support import FILLER, consensus_market, subject, winners
from tests.solana.test_causal_time import at, signal
from tests.solana.test_market_intelligence import OTHER, TOKEN
from tests.solana.test_strategy_research import wallet
from tests.solana.test_wallet_analytics import SOL

NOW = at(7_200)


def running(key: str, stored: float = 600, **kw: Any) -> study.Signal:
    """As the operation stored it: late, and with the end of its run known."""
    base = {
        "decided_at": at(stored), "persisted_at": at(stored),
        "stored_by": Available(at(stored + 1), Basis.BOUNDED, "si_runs", at(stored)),
        "imported_at": at(1), "wallets": (f"w{key}",), "episode": "e",
    }  # fmt: skip
    return signal(key=key, **{**base, **kw})


def fast(key: str, seen: float = 3, **kw: Any) -> study.Signal:
    base = {
        "seen_at": at(seen), "decided_at": at(seen + 0.1), "persisted_at": at(seen + 0.2),
        "imported_at": at(1), "wallets": (f"w{key}",), "episode": "e",
    }  # fmt: skip
    return signal(key=key, **{**base, **kw})


def compared(stored: list[study.Signal], found: list[study.Signal], **kw: Any) -> dict[str, Any]:
    live = kw.pop("live", {TOKEN: 1, OTHER: 1})
    return cohorts.compare(stored, found, lambda _: None, NOW, live=live, **kw)


# ------------------------------------------------------------------------------ the groups


def test_every_signal_is_in_the_groups_it_belongs_to_and_the_sums_close() -> None:
    both, only, new = "b", "o", "n"
    told = compared([running(both), running(only)], [fast(both), fast(new)])
    of = {k: v["signals"] for k, v in told["groups"].items()}
    assert (of["G0"], of["G1"], of["G2"], of["G3"], of["G4"], of["G5"]) == (3, 2, 2, 1, 1, 1)
    assert of["G1"] == of["G3"] + of["G4"] and of["G2"] == of["G3"] + of["G5"]
    assert of["G0"] == of["G3"] + of["G4"] + of["G5"] and told["keys_unique"]
    assert of["G6"] == 1  # every check answered on both sides
    assert of["G7"] == 0  # and no price for either


def test_the_bridge_from_one_count_to_the_other_leaves_no_rest() -> None:
    stored = [
        running("b"), running("gone"), running("far", mint="else"),
        running("late", received_at=at(3_600)),
    ]  # fmt: skip
    told = compared(stored, [fast("b"), fast("n")])
    steps = told["bridge"]["steps"]
    place = next(i for i, x in enumerate(steps) if x["step"] == "in beiden")
    assert sum(x["signals"] for x in steps[:place]) == steps[place]["signals"] == 1
    assert steps[place]["signals"] + steps[place + 1]["signals"] == steps[-1]["signals"] == 2
    assert told["not_comparable"] == 2  # no live market, and a trade read in much later


def test_speed_is_compared_only_with_the_same_case() -> None:
    told = compared([running("b", 600), running("o", 5)], [fast("b"), fast("n", 1)])
    (row,) = told["latency"]
    assert row["cases"] == 1 and row["surely_not_later"] == 1 and row["surely_later"] == 0
    # The running one was stored somewhere between the beginning and the end of its run.
    assert row["median_gain"] == pytest.approx([600 - 3.2, 601 - 3.2])
    assert (row["in_time_running"], row["in_time_fast"]) == (0, 1)


def test_signals_sharing_a_wallet_or_a_market_are_one_case() -> None:
    a, b = signal(key="a", wallets=("x",)), signal(key="b", mint=OTHER, wallets=("y",))
    assert cohorts.independent([a, b]) == 2
    chain = signal(key="c", mint="third", wallets=("x", "y"))
    assert cohorts.independent([a, b, chain]) == 1  # also through a third one
    assert cohorts.independent([a, replace(a, key="d", wallets=("z",))]) == 1


def test_a_later_decision_never_stands_for_the_first() -> None:
    def made(seq: int, state: str, moment: float, until: float) -> study.Decision:
        known = Available(at(until), Basis.BOUNDED, "si_runs", at(moment))
        return study.Decision(seq, state, at(moment), at(moment), {"a": state}, known)

    waited, late = made(1, "WAITING_FOR_EVIDENCE", 3, 4), made(2, "PAPER_SIGNAL", 118, 125)
    rows = study.decided(
        [signal(key="a", decisions=(waited, late)), signal(key="b", decisions=(waited,)),
         signal(key="c", decisions=(made(1, "PAPER_SIGNAL", 3, 4),)), signal(key="d")]
    )["rows"]  # fmt: skip
    (row,) = rows
    assert (row["signals"], row["without_a_decision"], row["later_decisions"]) == (4, 1, 1)
    assert (row["first_qualified"], row["ever_qualified"], row["qualified_only_later"]) == (1, 2, 1)
    # Stamped at 118 of 120, but stored by 125 at the latest: that is no proof of in time.
    assert row["qualified_in_time"] == 1 and row["checks_changed_later"] == 1


# --------------------------------------------------------------------------- the obstacles


def test_each_obstacle_is_told_and_each_signal_counted_once() -> None:
    none = study.Priced("NO_ENTRY", reason="NOT_OBSERVED")
    good = study.Priced("PROVEN")
    s = fast("s", checks={"security": "UNKNOWN", "liquidity_usd": "UNKNOWN", "age": "PASS"})
    assert obstacles.of(s, none, 30) == {"SAFETY", "DOLLAR", "ENTRY_PRICE"}
    assert obstacles.of(fast("t"), good, 30) == frozenset()
    found = {
        "s": ("A", obstacles.of(s, none, 30)),
        "p": ("A", frozenset({"ENTRY_PRICE"})),
        "r": ("B", frozenset({"SAFETY", "REFUSED"})),
        "x": ("B", frozenset({"REFUSED"})),
        "q": ("B", frozenset()),
    }
    told = obstacles.table(found)
    rows = {r["obstacle"]: r for r in told["rows"]}
    assert told["signals"] == 5 == sum(told["obstacles_per_signal"].values())
    assert (rows["ENTRY_PRICE"]["affected"], rows["ENTRY_PRICE"]["alone"]) == (2, 1)
    # Removing one helps only where nothing else is missing.
    assert rows["ENTRY_PRICE"]["if_removed"] == {"fully_checkable": 1, "without_a_refusal": 1}
    assert rows["SAFETY"]["if_removed"] == {"fully_checkable": 1, "without_a_refusal": 0}
    assert rows["DOLLAR"]["if_removed"]["fully_checkable"] == 0
    assert "if_removed" not in rows["REFUSED"]  # nobody removes a refusal
    assert told["if_improved"]["EVERYTHING"] == {"fully_checkable": 3, "without_a_refusal": 2}
    assert told["if_improved"]["WITHOUT_A_NEW_SOURCE"]["fully_checkable"] == 2


def test_late_by_its_receipt_is_not_late_by_the_processing() -> None:
    priced = study.Priced("PROVEN")
    assert obstacles.of(running("a", 600), priced, 30) == {"PROCESSING"}
    gone = fast("b", 200, received_at=at(119), imported_at=at(119))
    assert obstacles.of(gone, priced, 30) == {"VALIDITY"}  # no speed would have helped
    groups = fast("c", checks={"groups": "REJECTED", "venue": "REJECTED"})
    assert obstacles.of(groups, priced, 30) == {"GROUPS", "VENUE"}


def test_an_older_trade_that_came_later_does_not_make_the_signal_late() -> None:
    """The receipt of a stored signal is that of the last trade a check read: here one of the
    minutes before, imported long after. The signal's own trade was here in time."""
    priced, late = study.Priced("PROVEN"), {"data": "INCOMPLETE"}
    own = replace(running("a", 900), received_at=at(800), imported_at=at(3), checks=late)
    assert obstacles.of(own, priced, 30) == {"CONTEXT"}
    assert obstacles.of(own, priced, 30, at(5)) == {"BEFORE_SERVICE", "CONTEXT"}
    gone = replace(own, imported_at=at(800))
    assert obstacles.of(gone, priced, 30) == {"VALIDITY"}
    assert obstacles.OBSTACLES["CONTEXT"][1] == obstacles.FASTER
    told = cohorts.bridge([own, replace(gone, key="b")], {}, [], {own.mint: 1}, [])
    steps = {r["step"]: r["signals"] for r in told["steps"]}
    assert steps["Trade live empfangen, ein älterer des Zeitfensters erst später"] == -1
    assert steps["Trade erst nachträglich eingelesen, keine Erkennung möglich"] == -1


def test_every_check_and_every_reason_has_its_obstacle() -> None:
    assert set(obstacles._OPEN) == set(study.REMEDY)
    assert set(obstacles._OPEN.values()) <= set(obstacles.OBSTACLES)
    assert {way for _, way in obstacles.OBSTACLES.values()} == set(obstacles.WAYS)
    for reason in ("MARKET_MIGRATED", "FEE_TIER_UNKNOWN", "SIZE_NOT_REALISTIC", "NOT_OBSERVED"):
        for status in ("NO_ENTRY", "UNRESOLVED"):
            assert obstacles.of(fast("k"), study.Priced(status, reason=reason), 30)


# ---------------------------------------------------------------------------- the register


def result(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "most_requests": 48, "worst_case_credits": 1_968, "connections": {"high": 48},
        "extensions": {"high": 0}, "time_share": {"mean": 0.4}, "whole_watch_share": 0.1,
        "credits": {"mean": 1_968}, "requests": {"mean": 48}, "checks": "VERIFIED",
        "per_1000_credits": {"usable_trades": 900.0, "checkable": 1.0, "checkable_possible": 1.0},
    }  # fmt: skip
    return {**base, **kw}


def test_an_identifier_changes_with_every_parameter_and_only_then() -> None:
    policy = WatchPolicy("K", "k", yield_messages=75)
    one = register.entry("S13", "x", Setup(policy=policy))["id"]
    assert one == register.entry("S13", "x", Setup(policy=policy))["id"]
    assert one != register.entry("S13", "x", Setup(policy=replace(policy, yield_messages=76)))["id"]
    assert one.startswith("v3/S13:")


def test_credits_kept_are_not_requests_kept() -> None:
    within = register.limits(result(), Setup(), 4, 2_000)
    assert within["approval"] == "NONE" and within["rows"]["requests"]["state"] == "WITHIN"
    more = register.limits(result(most_requests=181, worst_case_credits=1_991), Setup(), 4, 2_000)
    assert more["rows"]["credits"]["state"] == "WITHIN"
    assert more["rows"]["requests"] == {"used": 181, "limit": 49, "state": "EXCEEDED"}
    assert more["approval"] == "HIGHER_REQUEST_LIMIT" and APPROVED_REQUESTS == 49
    hard = register.limits(
        result(), Setup(policy=WatchPolicy("H", "h", frame_bytes=32_768)), 4, 2_000
    )
    assert within["rows"]["bytes"]["state"] == "NOT_PROVEN"
    assert hard["rows"]["bytes"]["state"] == "BOUNDED_ON_THIS_SIDE"  # never WITHIN


def test_nobody_is_ranked_and_only_the_beaten_are_named() -> None:
    worse = result(time_share={"mean": 0.3})
    other = result(time_share={"mean": 0.9}, credits={"mean": 2_000})
    told = register.pareto({"a": result(), "b": worse, "c": other, "d": result()})
    assert told["front"] == ["a", "c", "d"] and told["rows"]["b"]["beaten_by"] == ["a", "d"]


def test_what_is_open_is_not_beaten_by_what_is_certain() -> None:
    def open_(most: float) -> dict[str, Any]:
        per = {"usable_trades": 900.0, "checkable": None, "checkable_possible": most}
        return result(time_share={"mean": 0.3}, checks="NOT_VERIFIED", per_1000_credits=per)

    told = register.pareto({"a": result(), "b": open_(95.0), "c": open_(1.0)})["rows"]
    assert (told["b"]["primary"], told["b"]["primary_most"]) == (0.0, 95.0)
    assert told["b"]["beaten_by"] == [] and told["c"]["beaten_by"] == ["a"]
    both = {**result(), "market_hours_with_trades": {"mean": 1.0}, "without_price_share": 0.0,
            "safety": {"mean": 0.0}, "safety_possible": {"mean": 85.9},
            "signals": {"mean": 1.0}, "timely": {"mean": 1.0}}  # fmt: skip
    both["per_1000_credits"] |= dict.fromkeys(
        ("positions", "long_watches_300_with_trades", "new_wallets"), 1.0
    )
    assert register.secondary(both)["safety_in_time"] == [0.0, 85.9]


@pytest.mark.parametrize(
    ("cases", "checks", "state"),
    [
        ({"running": 0, "fast": 3}, "VERIFIED", "NOT_COMPARABLE"),
        ({"running": 30, "fast": 30}, "NOT_VERIFIED", "NOT_COMPARABLE"),
        ({"running": 30, "fast": 30}, "VERIFIED", "COMPARABLE"),
    ],
)
def test_the_primary_figure_stays_and_says_when_it_decides_nothing(
    cases: dict[str, int], checks: str, state: str
) -> None:
    told = register.primary({"S0": result(checks=checks)}, cases)
    assert told["state"] == state and told["name"] == register.PRIMARY_NAME


# ------------------------------------------------------------------ the look not yet taken


def test_the_independent_look_waits_for_days_for_cases_and_for_its_own_recording() -> None:
    begun, enough = holdout.LOOKED_UNTIL, {"running": 30, "fast": 30}
    late = begun + timedelta(days=14)

    def told(first: Any = begun, last: datetime = late, **kw: Any) -> dict[str, Any]:
        own = {"cases": enough, "chosen": None, "outages": (), "recorded": True, **kw}
        return holdout.state(first, last, own.pop("cases"), own.pop("chosen"), **own)

    assert told()["state"] == "READY"
    assert told(cases={**enough, "running": 29})["reason"] == "TOO_FEW_CASES"
    assert told(cases={"fast": 30})["reason"] == "TOO_FEW_CASES"  # the plan says each side
    assert told(cases={})["reason"] == "TOO_FEW_CASES"
    assert told(taken=True)["reason"] == "LOOK_ALREADY_TAKEN"  # one, and no second
    assert told(last=late - timedelta(hours=1))["reason"] == "UNSEEN_DATA_TOO_SHORT"
    assert told(first=None)["state"] == "NOT_RUN"
    # The recording of the running rule cannot tell what the other one would have known.
    other = told(recorded=False)
    assert (other["state"], other["reason"]) == ("NOT_RUN", "RULE_NEEDS_ITS_OWN_RECORDING")
    assert other["needs_its_own_recording"] is True
    assert told(outages=None)["reason"] == "OUTAGES_UNKNOWN"
    # What a report chooses by itself on the new data is another rule and no part of the plan.
    other = told(chosen="v3/S13@49:000000000000")
    assert other["state"] == "READY" and other["chosen_is_the_plan"] is False
    before = told(first=begun - timedelta(days=90), last=begun)
    assert (before["state"], before["unseen_days"]) == ("NOT_RUN", 0.0)


def test_what_was_looked_at_before_the_limit_was_drawn_is_not_unseen() -> None:
    seen = holdout.state(holdout.SEEN_UNTIL, holdout.LOOKED_UNTIL, {})
    assert holdout.LOOKED_UNTIL > holdout.SEEN_UNTIL and seen["unseen_days"] == 0.0
    assert datetime.fromisoformat(seen["earliest"]) == holdout.LOOKED_UNTIL + timedelta(days=14)


def test_a_day_with_a_long_outage_does_not_count() -> None:
    begun = datetime(2027, 1, 1, tzinfo=UTC)
    end, hour = begun + timedelta(days=3), timedelta(hours=1)
    noon = begun + timedelta(hours=36)
    for length, days in ((2.0, 3.0), (2.1, 2.0)):
        assert holdout.counted(begun, end, [(noon, noon + length * hour)]) == days
    # Two short ones of one day belong together, one over midnight to both days.
    two = [(noon, noon + hour), (noon + 3 * hour, noon + 5 * hour)]
    assert holdout.counted(begun, end, two) == 2.0
    over = [(begun + 22 * hour, begun + 26 * hour)]
    assert holdout.counted(begun, end, over) == 3.0
    assert holdout.counted(begun + 12 * hour, end, [(noon, noon + 3 * hour)]) == 1.5


async def test_no_report_reaches_into_the_unseen_part() -> None:
    def never() -> Any:
        raise AssertionError("nothing may be read")

    later = holdout.SEEN_UNTIL + timedelta(microseconds=1)
    with pytest.raises(ValueError, match="UNSEEN_DATA"):
        await report.everything(never, never, None, now=later)  # type: ignore[arg-type]


async def test_the_command_always_asks_for_the_part_already_seen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: dict[str, Any] = {}

    async def everything(*_: Any, **kw: Any) -> dict[str, Any]:
        asked.update(kw)
        return {"simulation": {}}

    monkeypatch.setattr(report, "everything", everything)
    url = "postgresql+asyncpg://nobody@127.0.0.1:1/{}"
    environ = {
        "SOLANA_WALLET_DATABASE_URL": url.format("solana_wallet_x"),
        "SOLANA_SIGNAL_DATABASE_URL": url.format("solana_signal_x"),
    }
    assert await cli.run(["report", "--out", str(tmp_path / "r.json")], environ) == 0
    assert asked["now"] == holdout.SEEN_UNTIL


def test_a_row_written_after_the_limit_is_not_in_the_recording() -> None:
    def row(name: str, moment: float) -> dict[str, Any]:
        return {"signature": name, "event_index": 0, "known_at": at(moment), "mint": "m"}

    rows = [row("a", 1), row("b", 2), row("c", 3)]
    reading = [SimpleNamespace(known_at=at(x)) for x in (1, 2)]
    watches = [SimpleNamespace(start=at(0), end=at(x)) for x in (4,)]
    base = SimpleNamespace(
        trades={"m": list(rows)}, wallets={"w": list(rows)}, security={"m": reading},
        watches={"m": [(at(0), at(4))]},
        markets={k: SimpleNamespace(first_seen_at=at(x)) for k, x in (("m", 1), ("n", 11))},
    )  # fmt: skip
    pools = {k: SimpleNamespace(updated_at=at(x)) for k, x in (("m", 10), ("n", 11))}
    launches = {
        k: SimpleNamespace(first_known_at=at(a), updated_at=at(b), creator_address="c")
        for k, a, b in (("m", 1, 10), ("touched", 1, 11), ("later", 11, 11))
    }
    batch = SimpleNamespace(
        pools=pools,
        base=base, watches={"m": watches}, intervals={"m": list(watches)},
        states={"m": [SimpleNamespace(known_at=at(x)) for x in (1, 9)]},
    )  # fmt: skip
    rec = replay.Recording(
        batch, launches, (),  # type: ignore[arg-type]
        {("a", 0): at(5), ("b", 0): at(11), ("c", 0): at(10)},
        {("m", at(1)): at(5), ("m", at(2)): at(11)}, {"m": [at(5)]}, set(),
        {("watch", "m", at(0)): at(11), ("interval", "m", at(0)): at(10)},
    )  # fmt: skip
    replay.bound(rec, at(10))
    assert (
        [r["signature"] for r in base.trades["m"]]
        == ["a", "c"]
        == [r["signature"] for r in base.wallets["w"]]
    )
    assert base.security["m"] == reading[:1]
    assert base.watches["m"] == [] == batch.watches["m"]  # over by then, but written later
    assert len(batch.intervals["m"]) == 1 and len(batch.states["m"]) == 2
    assert set(rec.imported) == {("a", 0), ("c", 0)}
    assert set(base.markets) == {"m"} == set(batch.pools)
    # A record changed later stays, without the creator nobody can prove for then.
    assert {k: v.creator_address for k, v in rec.launches.items()} == {"m": "c", "touched": None}


def test_a_signal_without_one_check_is_neither_complete_nor_qualified() -> None:
    bare = replace(running("bare", 5), checks={})
    assert not bare.open and not bare.answered
    rows = baseline.candidates([bare], at(0), at(600), 100.0)["rows"]
    assert [rows[k]["signals"] for k in ("all", "complete", "qualified")] == [1, 0, 0]
    assert rows["decided_in_time"]["signals"] == 0
    lacks = feasible.strategies([bare], 1.0, None, {})["rows"]
    assert next(r for r in lacks if r["strategy"] == "A")["complete"] == 0
    assert "UNCHECKED" in obstacles.of(bare, study.Priced("PROVEN"), 30)


def test_a_position_learned_of_later_is_named_as_later_evidence() -> None:
    """A round trip elsewhere, closed a second before the signal and received before the
    moment the decision states: it can be read from its row on, not from its receipt."""
    own = wallet(1)

    def row(signature: str, mint: str, side: str, event: float, known: float) -> dict[str, Any]:
        return {
            "signature": signature, "event_index": 0, "slot": int(1_000 + event), "mint": mint,
            "side": side, "event_time": at(event), "known_at": at(known), "wallet": own,
            "quote_mint": None, "quote_amount": 10**9, "token_amount": 10**9, "fee": 0,
            "creator_fee": 0, "virtual_quote_reserves": 30 * 10**9, "real_quote_reserves": 10**9,
            "virtual_token_reserves": 10**15, "real_token_reserves": 10**14,
            "curve_kind": "STANDARD",
        }  # fmt: skip

    before = [row("b", "other", "BUY", -60, -59), row("s", "other", "SELL", -1, 0.5)]
    raised = row("t", "m1", "BUY", 0, 1)
    s = running("t", 3_600, mint="m1", wallets=(own,), decided_at=at(1), imported_at=at(2.4))

    def told(written: float | None, begun: float = 3_600) -> str | None:
        base = SimpleNamespace(
            trades={"m1": [raised]}, wallets={own: [*before, raised]}, security={}, markets={}
        )
        stamps = {("b", 0): at(-58), ("s", 0): at(written or 0), ("t", 0): at(2.4)}
        if written is None:
            del stamps["s", 0]
        batch: Any = SimpleNamespace(base=base, pools={}, watches={}, intervals={}, states={})
        rec = replay.Recording(batch, {}, (), stamps, {}, {"m1": [at(2.4)]})
        found = lookahead.histories(replay.View(rec, "m1"), s, at(begun))
        assert s.decided_at is not None
        return None if found is None else lookahead.kind(found, s.decided_at)

    assert (told(-40), told(0.9)) == ("IN_TIME", "POSSIBLE")
    assert (told(2.4), told(3_000)) == ("CONFIRMED", "CONFIRMED")
    assert told(None) == "NO_PROOF"
    assert told(3_000, 2_000) is None  # the run had no such row


@pytest.mark.parametrize(
    ("written", "kind", "there"),
    [(-5, "IN_TIME", True), (-0.5, "POSSIBLE", False), (1.4, "CONFIRMED", False),
     (3.4, "CONFIRMED", False)],
)  # fmt: skip
def test_what_was_not_provably_there_is_left_out_when_judged_again(
    written: float, kind: str, there: bool
) -> None:
    """Also a record written with the trade itself, in one batch and with one stamp."""
    rows, prior = (
        [{**r, "known_at": r["event_time"]} for r in found]
        for found in (consensus_market(), winners(1, 2, 3, 4))
    )
    mint = str(rows[0]["mint"])
    wallets: dict[str, list[dict[str, Any]]] = {}
    for r in [*rows, *prior]:
        wallets.setdefault(str(r["wallet"]), []).append(r)
    base = SimpleNamespace(trades={mint: rows}, wallets=wallets, security={}, markets={})
    batch: Any = SimpleNamespace(base=base, pools={}, watches={}, intervals={}, states={})
    whole = replay.Recording(batch, {}, (), {}, {}, {mint: [rows[-1]["known_at"]]})
    last = rows[-1]["known_at"] + timedelta(days=9)
    first = next(
        c for c in detect.examine(mint, replay.View(whole, mint).at(None), lambda _: False, last)
        if c.strategy == "A"
    )  # fmt: skip
    got = first.available_at
    stamps = {
        (str(r["signature"]), int(r["event_index"])): r["known_at"]
        + timedelta(seconds=1.4 if r["known_at"] == got else 0)
        for r in rows
    } | {
        (str(r["signature"]), int(r["event_index"])): got + timedelta(seconds=written)
        for r in prior
    }
    begun = got + timedelta(seconds=600)
    s = running(
        first.key, mint=mint, strategy="A", signal_at=first.signal_at, decided_at=got,
        persisted_at=begun, imported_at=got + timedelta(seconds=1.4),
        wallets=tuple(w.address for w in first.wallets),
    )  # fmt: skip
    (one,) = lookahead.examine((replace(whole, imported=stamps), [s]))
    assert one.sources["history"][0] == kind
    assert one.stated is not None and one.judged is not None
    assert (one.stated.there, one.judged.there) == (there, True)


def test_the_register_names_the_range_that_was_tried() -> None:
    (row,) = [r for r in register.table({})["rows"] if r["number"] == "S13"]
    assert row["subject_now_in"].endswith(f"{min(sensitivity.LAGS)} bis {max(sensitivity.LAGS)} s")


def test_todays_plan_written_down_is_todays_plan() -> None:
    hourly = scenarios.Setup(pacing=dayplan.PLANS["HOURLY"])
    assert hourly.changed == scenarios.Setup().changed == frozenset()
    others = [x for x in dayplan.PLANS.values() if x != dayplan.PLANS["HOURLY"]]
    assert others and all(scenarios.Setup(pacing=x).changed for x in others)
    assert scenarios.Setup(pacing=dayplan.PLANS["HOURLY"], slots=9).changed


def test_a_trigger_missing_at_both_moments_is_told_apart() -> None:
    gone, there = lookahead.Again(False), lookahead.Again(True, "REJECTED", {})
    own = [
        lookahead.Checked(str(n), "A", "ADMISSIBLE", "REJECTED", {}, gone, judged)
        for n, judged in enumerate((gone, there))
    ]
    told = {r["moment"]: r for r in lookahead.summary(own)["again"]}
    assert (told["STATED"]["trigger_gone"], told["STATED"]["trigger_gone_at_both"]) == (2, 1)


def test_what_a_message_costs_is_told_by_the_earlier_half_alone() -> None:
    def watched(start: float, end: float) -> load.Watch:
        return load.Watch(observation.Watched("m", at(start), at(end), "IDLE"), 1, None)

    links = [
        {"start": at(a), "end": at(b), "outcome": "DISCONNECTED", "reserved": 41}
        for a, b in ((0, 5), (5, 15))
    ]
    whole = load.Observed(at(0), [watched(0, 5), watched(5, 15)], {}, links, [watched(1, 9)])
    half = whole.until(at(10))
    assert (len(half.watches), len(half.connections), half.running) == (1, 1, [])
    assert report.disconnects(half) == 1 / (5 / 3_600)


def test_the_plan_is_fixed_by_its_digest() -> None:
    assert holdout.DIGEST == "7cec7514b829"
    assert holdout.PLAN["looks"] == 1 and "EXPLORATORY" in str(holdout.PLAN)


def test_every_risk_of_the_next_protocols_has_a_rule_and_a_place_in_the_code() -> None:
    import importlib

    for found in protocols.proposals().values():
        assert found["state"] == "NOT_FROZEN" and found["frozen_at"] is None
        assert set(found["guards"]) == {
            "BACKDATED_DECISION", "LATER_EVIDENCE", "RETROACTIVE_SAFETY", "IMPROVED_ENTRY",
            "MIXED_RESEARCH",
        }  # fmt: skip
        for guard in found["guards"].values():
            assert all(rule in found["causal"] for rule in guard["by"].split(", "))
            for place in guard["asked_in"].split(", "):
                module, name = place.split(".")
                home = "signals" if module == "timing" else "efficiency"
                assert hasattr(importlib.import_module(f"src.solana.{home}.{module}"), name)
    assert set(protocols.USABLE) == set(protocols.IN_FORCE) and all(protocols.unchanged().values())


# ----------------------------------------------------------------------- worse conditions


def trace(number: int, trades: int) -> Trace:
    own = tuple(float(10 * x) for x in range(trades))
    raised = Raised(20.0, "A", Checks(), Checks(), True, True, sound_fast=True, chain_fast=300.0)
    return Trace("FRESH", 300.0, 60, own, own, own[:1], (raised,) if own else (), mint=f"m{number}")


def test_worse_conditions_take_away_and_never_invent() -> None:
    pool = {"FRESH": [trace(1, 5), trace(2, 0), trace(3, 4), trace(4, 3)]}
    half = stress.half_the_trades(pool)["FRESH"]
    for old, new in zip(pool["FRESH"], half, strict=True):
        assert set(new.trades) <= set(old.trades) and set(new.usable) <= set(old.usable)
        assert len(new.trades) == (len(old.trades) + 1) // 2
    fewer = stress.fewer_markets(pool)["FRESH"]
    assert len(fewer) == 3 and all(x in pool["FRESH"] for x in fewer)
    quiet = stress.longer_quiet(pool)["FRESH"]
    assert [x.seconds - y.seconds for x, y in zip(quiet, pool["FRESH"], strict=True)] == [120.0] * 4
    for x in stress.without_proofs(pool)["FRESH"]:
        assert all(s.sound_fast is False and s.chain_fast == 0 for s in x.signals)


def test_a_market_that_is_not_on_offer_is_gone_with_every_watch() -> None:
    """Half of the markets, not of the watches: otherwise one could stay whose earlier watches
    are gone, with the answers of the checks that rest on them."""
    first = [trace(n, 0 if n == 5 else 3) for n in range(6)]
    again = [replace(x, kind="REWATCH") for x in (*first[1:], first[0], trace(9, 0))]
    fewer = stress.fewer_markets({"FRESH": first, "REWATCH": again})
    kept = {k: {x.mint for x in own} for k, own in fewer.items()}
    assert kept == {"FRESH": {"m0", "m2", "m4", "m5"}, "REWATCH": {"m0", "m2", "m4", "m5", "m9"}}


# ------------------------------------------------------------------------- the look ahead


@pytest.mark.parametrize(
    ("written", "until", "kind"),
    [(2, 2, "IN_TIME"), (4, 8, "CONFIRMED"), (2, 8, "POSSIBLE"), (None, 8, "NO_PROOF")],
)
def test_a_proof_counts_by_what_is_known_of_its_writing(
    written: float | None, until: float, kind: str
) -> None:
    moment: datetime = at(3)
    begun = None if written is None else at(written)
    basis = Basis.UNKNOWN if written is None else Basis.BOUNDED
    known = Available(None if written is None else at(until), basis, "row", begun)
    assert lookahead.kind(known, moment) == kind


# ------------------------------------------- what an independent review found, once each


def assumed(until: float = 34) -> Available:
    """The end of the run is not kept and no later run is known, so it is assumed."""
    found = storing.bounded(at(4), None, None, timedelta(seconds=until - 4))
    assert found is not None and found.basis is Basis.ESTIMATED
    return found


def test_an_assumed_end_of_storing_is_a_yes_nowhere() -> None:
    good = study.Decision(1, "PAPER_SIGNAL", at(3), at(4), {"security": "PASS"}, assumed())
    s = signal(imported_at=at(1), stored_by=assumed(), decisions=(good,))
    case, priced = study.case_of(s), study.Priced("PROVEN")
    assert timing.classify(case, delay=30, price_proven=True) is timing.Class.ASSUMED
    assert timing.reach(case, delay=30, price_proven=True, safety="PASS").answer == "UNKNOWN"
    told = study.steps(s, case, priced, 30)
    assert [told[k] for k in ("stored_in_time", "causal", "entry_in_validity")] == [None] * 3
    assert told["recognised_in_time"] is None and not study.in_time(s)
    assert study.tally([told])["executable"] == {"yes": 0, "no": 0, "unknown": 1}
    (row,) = study.decided([s])["rows"]
    assert (row["qualified_in_time"], row["qualified_time_open"]) == (0, 1)
    assert obstacles.of(s, priced, 30) == {"STORING_OPEN"}  # not shown to be too late
    # Even an assumption cannot save one whose own stamp lies after the end.
    late = replace(case, persisted_at=at(121), judged_from=at(121))
    assert timing.stored_in_time(late) is False


def test_a_share_of_others_is_no_case_of_its_own() -> None:
    whole = Checks()
    raised = [
        Raised(10, "A", whole, whole, 1.0, True, sound_now=1.0, rated=False),
        Raised(10, "A", whole, whole, 1.0, True, sound_now=1.0),
    ]
    found = report.complete({"fresh": [replace(trace(1, 3), signals=tuple(raised))]})
    assert found["running"] == 1


def test_nothing_makes_a_case_checkable_that_came_too_late() -> None:
    late = fast("b", 200, received_at=at(119), imported_at=at(119), checks={"security": "UNKNOWN"})
    own = obstacles.of(late, study.Priced("PROVEN"), 30)
    assert own == {"VALIDITY", "SAFETY"}
    told = obstacles.table({"b": ("A", own)})
    assert all(v["fully_checkable"] == 0 for v in told["if_improved"].values())
    assert all("if_removed" not in r for r in told["rows"] if r["obstacle"] == "VALIDITY")
    # And a check that has no answer is never taken for a refusal.
    for key, name in obstacles._OPEN.items():
        assert obstacles.OBSTACLES[name][1] != obstacles.MERITS, key


def test_a_price_still_to_come_is_open_and_an_open_order_too() -> None:
    s = running("a", 5)
    exit_ = study.Priced("PROVEN", exit_open=True)
    assert obstacles.of(s, exit_, 30) == {"PRICE_OPEN"}
    told = study.steps(s, study.case_of(s), exit_, 30)
    assert (told["entry_price"], told["exit_price"]) == (True, None)
    assert told["position"] is not True
    for priced in (study.Priced("PENDING"), study.Priced("PROVEN", order_open=True)):
        assert obstacles.of(s, priced, 30) == {"PRICE_OPEN"}
        assert study.steps(s, study.case_of(s), priced, 30)["entry_price"] is None
    told = study.compare({"OPERATED": [s], "FAST": []}, lambda _: None, NOW)
    assert told["reach"]["OPERATED"]["A"]["NO"] == 1  # there is no evidence at all


def test_money_is_compared_only_where_both_could_enter() -> None:
    market = subject(consensus_market())
    end = market.tape.trades[-1].at
    now = end + timedelta(days=1)

    def made(stored: float, **kw: Any) -> study.Signal:
        def then(seconds: float) -> datetime:
            return end + timedelta(seconds=seconds)

        base = {
            "signal_at": end, "received_at": then(1), "imported_at": then(1), "wallets": ("w",),
            "episode": "e", "decided_at": then(1), "persisted_at": then(stored),
        }  # fmt: skip
        if "seen_at" not in kw:
            kw["stored_by"] = Available(then(stored + 1), Basis.BOUNDED, "r", then(stored))
        else:
            kw |= {"seen_at": then(3), "decided_at": then(3.1)}
        return signal(**{**base, **kw})

    quick = made(3.2, seen_at=None)
    for stored, cases in ((300, 0), (5, 1)):
        told = cohorts.compare(
            [made(stored)], [quick], lambda _: market.evidence, now, live={TOKEN: 1}
        )
        (row,) = told["returns"]
        assert told["groups"]["G7"]["signals"] == 1  # both have a price ...
        assert row["cases"] == row["running"]["positions"] == cases  # ... one is hindsight
        assert row["priced_in_hindsight"]["cases"] == 1
        assert row["only_fast_priced"]["positions"] == 0  # the running side has a price too
        assert (row["paired_mean"] is None) is (cases == 0)


@pytest.mark.parametrize("end", ["entry", "exit"])
def test_a_trade_in_the_second_of_a_price_leaves_the_pair_out(end: str) -> None:
    """Of the entry as of the exit, and of the comparison in hindsight, too."""
    market = subject(consensus_market(after=[(FILLER, "BUY", SOL // 10, 247.0)]))
    first = market.tape.trades[-5].at  # the others come 60, 120, 180 and 217 seconds later
    now = first + timedelta(days=1)

    def made(stored: float, **kw: Any) -> study.Signal:
        def then(seconds: float) -> datetime:
            return first + timedelta(seconds=seconds)

        return signal(
            strategy="D", signal_at=first, received_at=then(0.5), imported_at=then(0.5),
            wallets=("w",), episode="e", decided_at=then(0.6), persisted_at=then(stored), **kw,
        )  # fmt: skip

    def at_(stored: float) -> study.Priced:
        return study.price(
            market.evidence, made(stored), first + timedelta(seconds=stored), 30, now
        )

    def open_(priced: study.Priced) -> tuple[bool, bool]:
        return priced.order_open, priced.exit_open

    found = {open_(at_(n + 0.2)): n + 0.2 for n in range(1, 190) if at_(n + 0.2).position}
    clear = found[False, False]
    (hit,) = [v for k, v in found.items() if k[0 if end == "entry" else 1] and not all(k)][:1]
    sides = [
        made(x, stored_by=Available(first + timedelta(seconds=x + 0.1), Basis.BOUNDED, "r",
                                    first + timedelta(seconds=x)))
        for x in (clear, hit)
    ]  # fmt: skip
    quick = made(clear, seen_at=first + timedelta(seconds=0.5))
    for side, cases in zip(sides, (1, 0), strict=True):
        told = cohorts.compare([side], [quick], lambda _: market.evidence, now, live={TOKEN: 1})
        assert told["groups"]["G7"]["signals"] == cases
        assert sum(r["priced_in_hindsight"]["cases"] for r in told["returns"]) == cases
        whole = study.compare({"OPERATED": [side], "FAST": []}, lambda _: market.evidence, now)
        full = [x for x in whole["full_samples"] if (x["basis"], x["delay"]) == ("OPERATED", 30)]
        assert sum(x["signals"] for x in full) == cases
        # Who entered is counted all the same: an open exit is not silently gone.
        assert sum(x["exit_order_open"] for x in full) == int(end == "exit" and not cases)
        look = sensitivity.Look("x", "D", 0, True)
        (own,) = sensitivity.summary(
            [look, replace(look, waited=True)], [], {"x": replace(side, key="x")},
            lambda _: market.evidence, now,
        )["rows"]  # fmt: skip
        assert (own["entry_in_validity"], own["enterable"]) == (1, cases)


def test_the_gain_is_a_span_where_the_storing_is_one() -> None:
    wide = running("x", 3, stored_by=Available(at(40), Basis.BOUNDED, "r", at(3)))
    (row,) = cohorts.paired(["x"], {"x": wide}, {"x": fast("x", 20)})
    assert row["median_gain"] == pytest.approx([3 - 20.2, 40 - 20.2])
    assert row["surely_not_later"] == row["surely_later"] == 0  # nobody can say


def test_moments_that_contradict_are_called_so() -> None:
    run = Available(at(6), Basis.BOUNDED, "r", at(5))
    early = study.case_of(signal(received_at=at(-2), persisted_at=at(5), stored_by=run))
    after = study.case_of(
        signal(imported_at=at(1), decided_at=at(50), persisted_at=at(5), stored_by=run)
    )
    for case, why in ((early, "KNOWN_BEFORE_IT_HAPPENED"), (after, "STORED_BEFORE_DECIDED")):
        found = timing.causality(case)
        assert (found.state, found.why) == (timing.Order.CONTRADICTORY, why)
        assert timing.reach(case, delay=30, price_proven=True, safety="PASS").answer == "UNKNOWN"


def test_a_trigger_that_is_gone_is_an_effect() -> None:
    def seen(found: lookahead.Again) -> dict[str, Any]:
        sources = {"safety": ("CONFIRMED", True)}
        return lookahead.summary(
            [lookahead.Checked("k", "A", "ADMISSIBLE", "REJECTED", sources, found, None)]
        )

    gone, same = seen(lookahead.Again(False)), seen(lookahead.Again(True, "REJECTED", {}))
    assert (gone["without_effect_on_the_verdict"], gone["trigger_gone_without_it"]) == (0, 1)
    assert (same["without_effect_on_the_verdict"], same["trigger_gone_without_it"]) == (1, 0)


def test_a_worse_recording_leaves_its_checks_open() -> None:
    known = {"now": Checks(), "fast": Checks(), "timely_now": 1.0, "timely_fast": True}
    own = tuple(float(10 * x) for x in range(12))
    pool = {
        kind: [
            Trace(kind, 300, 60, own, own, (), (Raised(100, "A", sound_now=1.0, **known),),
                  mint=f"{kind}{n}")
            for n in range(20)
        ]
        for kind in scenarios.CLASSES
    }  # fmt: skip
    prices = scenarios.Prices(552.0, 3363.0)
    named = {k: (k, Setup()) for k in stress.TESTED}
    jobs = {key: job for key, *job in stress.jobs(named, pool, prices, 1)}
    for case, open_ in [(k, k != "without_proofs") for k in stress.CASES]:
        own_pool, setup, price, days = jobs[f"S0~{case}"]
        found = scenarios.run(own_pool, setup, price, days=days)
        assert found["checks"] == ("NOT_VERIFIED" if open_ else "VERIFIED"), case
        assert found["checkable"]["mean"] == 0
        assert (found["checkable_possible"]["mean"] > 0) is open_
        assert register.parameters(setup) == register.parameters(Setup())  # the rule is the same


def test_a_stored_signal_is_no_find_of_the_fast_way_alone() -> None:
    told = compared([running("b", received_at=at(700), stored=800)], [fast("b")])
    of = {k: v["signals"] for k, v in told["groups"].items()}
    assert (of["G0"], of["G3"], of["G5"]) == (0, 0, 0)
    assert (told["not_comparable"], told["not_comparable_but_found_fast"]) == (1, 1)
    assert told["bridge"]["steps"][-1]["signals"] == 1  # the bridge still counts it


def test_a_row_touched_later_and_a_source_not_recorded_prove_nothing() -> None:
    launch = SimpleNamespace(creator_address="c", updated_at=at(5_000))
    rec: Any = SimpleNamespace(
        batch=SimpleNamespace(watches={}), written={}, hints=[], launches={TOKEN: launch}
    )
    s = signal(imported_at=at(1), checks={"creator": "PASS"})
    assert lookahead.kind(lookahead.used(s, rec)["creator"], at(3)) == "NO_PROOF"
    launch.updated_at = at(1)
    assert lookahead.kind(lookahead.used(s, rec)["creator"], at(3)) == "IN_TIME"
    blind = lookahead.Again(True, "REJECTED", {"liquidity_usd": "UNKNOWN", "age": "PASS"})
    assert lookahead.differs({"liquidity_usd": "PASS", "age": "PASS"}, blind) == frozenset()
    assert lookahead.differs({"liquidity_usd": "PASS", "age": "REJECTED"}, blind) == {"age"}


def test_the_month_counts_what_the_others_may_spend() -> None:
    own = register.limits(result(), Setup(), 4, 2_000)["rows"]["month"]
    assert own["limit"] == 600_000 - 31 * 17_000
    more = register.limits(result(worst_case_credits=2_400), Setup(), 4, 2_400)["rows"]["month"]
    assert (own["state"], more["state"]) == ("WITHIN", "EXCEEDED")


def test_the_plan_names_one_rule_that_can_be_run_whatever_the_recording_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = holdout.PLAN["rule_parameters"]
    assert register.identify(holdout.NUMBER, own) == holdout.PLAN["rule"]
    assert own["requests"] == APPROVED_REQUESTS and "disconnects" not in own
    # How often connections broke is measured anew each time and is no rule.
    calm, rough = (register.entry("S", "", Setup(disconnects=x))["id"] for x in (0.1, 0.5))
    assert calm == rough
    # Rules today's code has no parameter for, with a name that fits them.
    for changed in (
        {k: v for k, v in own.items() if k != "slots"} | {"no_such_parameter": 1},
        {**own, "policy": {**own["policy"], "no_such_parameter": 1}},
        {**own, "pacing": {k: v for k, v in own["pacing"].items() if k != "step"}},
    ):
        with monkeypatch.context() as m:
            m.setitem(holdout.PLAN, "rule_parameters", changed)
            m.setitem(holdout.PLAN, "rule", register.identify(holdout.NUMBER, changed))
            assert not holdout.reproducible()
    # What a pacing does is part of the rule, not only its name.
    paced = {**own, "pacing": {**own["pacing"], "step": 60}}
    assert register.identify(holdout.NUMBER, paced) != holdout.PLAN["rule"]
    monkeypatch.setitem(holdout.PLAN, "rule", "v3/S13@49:ffffffffffff")
    enough = {"running": 30, "fast": 30}
    begun = holdout.SEEN_UNTIL + timedelta(hours=1)
    told = holdout.state(begun, begun + timedelta(days=15), enough)
    assert (told["state"], told["reason"]) == ("NOT_RUN", "RULE_NOT_REPRODUCIBLE")


def test_a_verdict_that_lacks_only_an_unreplayed_source_is_not_compared() -> None:
    stored = {"liquidity_usd": "PASS", "age": "PASS"}
    blind = lookahead.Again(True, "WAITING_FOR_EVIDENCE", {**stored, "liquidity_usd": "UNKNOWN"})
    assert not lookahead.comparable(stored, blind)
    assert lookahead.comparable({**stored, "liquidity_usd": "UNKNOWN"}, blind)
    one = lookahead.Checked(
        "k", "E", "ADMISSIBLE", "PAPER_SIGNAL", {"safety": ("CONFIRMED", True)}, blind, None,
        same_stated=False,
    )  # fmt: skip
    told = lookahead.summary([one])
    (row,) = [r for r in told["again"] if r["moment"] == "STATED"]
    assert (row["verdict_changed"], row["no_longer_qualified"]) == (0, 0)
    assert row["verdict_not_comparable"] == told["effect_not_comparable"] == 1
    assert told["without_effect_on_the_verdict"] == 0  # nor is it called harmless


def test_an_assumed_end_leaves_no_proven_rest() -> None:
    def told(basis: Basis, by: int) -> dict[str, Any]:
        s = signal(imported_at=at(21), persisted_at=at(24),
                   stored_by=Available(at(by), basis, "r", at(24)))  # fmt: skip
        return timing.timeline(
            study.case_of(s), received_at=at(21), detected_at=at(23), delay=30, safety="PASS"
        )

    sure, guess = told(Basis.BOUNDED, 25), told(Basis.ESTIMATED, 25)
    assert sure["left_when_stored"] > 0 and sure["earliest_entry_at"] == at(55)
    assert sure["slowest"]["text"] == timing.STAGES["RECEIPT"]
    for name in ("left_when_stored", "earliest_entry_at", "slowest"):
        assert guess[name] is None
    # That it came too late is certain by its stamp alone.
    s = signal(imported_at=at(1), persisted_at=at(90_000),
               stored_by=Available(at(90_001), Basis.ESTIMATED, "r", at(90_000)))  # fmt: skip
    late = timing.timeline(
        study.case_of(s), received_at=at(1), detected_at=at(89_999), delay=30, safety="PASS"
    )
    assert late["left_when_stored"] < 0


def test_a_wide_bound_is_no_duration() -> None:
    wide = Available(at(5_000), Basis.BOUNDED, "r", at(4))
    s = signal(imported_at=at(1), persisted_at=at(4), stored_by=wide)
    told = timing.timeline(
        study.case_of(s), received_at=at(1), detected_at=at(4), delay=30, safety="PASS"
    )
    assert told["left_when_stored"] is None  # there may have been some, or none
    assert told["slowest"] is None  # the storing may have taken longer than the 3 s before it
    known = timing.timeline(
        study.case_of(signal(imported_at=at(1), persisted_at=at(4),
                             stored_by=Available(at(104), Basis.BOUNDED, "r", at(4)))),
        received_at=at(1), detected_at=at(3), delay=30, safety="PASS",
    )  # fmt: skip
    assert known["slowest"] is None
    long = timing.timeline(
        study.case_of(signal(imported_at=at(900), persisted_at=at(904),
                             stored_by=Available(at(1_004), Basis.BOUNDED, "r", at(904)))),
        received_at=at(900), detected_at=at(903), delay=30, safety="PASS",
    )  # fmt: skip
    assert long["slowest"]["seconds"] == 900.0  # longer than the storing can have taken
    assert "STORING_OPEN" in obstacles.of(s, study.Priced("PROVEN"), 30)


@pytest.mark.parametrize(
    ("begun", "ended", "slowest"),
    [(26, 52, None), (50, 109, None), (50, 80, ("DETECTION", 49.0)), (50, 100, None)],
)
def test_the_storing_is_never_called_the_longest(
    begun: int, ended: int, slowest: tuple[str, float] | None
) -> None:
    """Somewhere between the start and the end of its run: it may have taken a second."""
    s = signal(imported_at=at(1), persisted_at=at(begun),
               stored_by=Available(at(ended), Basis.BOUNDED, "r", at(begun)))  # fmt: skip
    told = timing.timeline(
        study.case_of(s), received_at=at(1), detected_at=at(begun), delay=30, safety="PASS"
    )["slowest"]
    assert told == (slowest and {"text": timing.STAGES[slowest[0]], "seconds": slowest[1]})


def test_a_venue_nobody_could_name_is_not_an_unfit_one() -> None:
    known = fast("b", supported=False, checks={"venue": "REJECTED"})
    unknown = fast("b", supported=False, checks={"venue": "UNKNOWN"})
    none = study.Priced("NOT_SUPPORTED")
    assert "VENUE" in obstacles.of(known, none, 30)
    assert obstacles.of(unknown, none, 30) == {"MARKET_KIND", "ENTRY_PRICE"}
    # The check itself says REJECTED for both: the kind of the market tells them apart.
    nameless = replace(known, kind="UNKNOWN")
    assert obstacles.of(nameless, none, 30) == {"MARKET_KIND", "ENTRY_PRICE"}
    assert "VENUE" in obstacles.of(replace(known, kind="MAYHEM"), none, 30)


def test_a_later_evaluation_of_the_market_makes_no_history_of_a_signal() -> None:
    run = Available(at(705), Basis.BOUNDED, "r", at(700))
    s = signal(strategy="E", imported_at=at(1), decided_at=at(1), persisted_at=at(700),
               market_at=at(650), market_done=at(690), stored_by=run)  # fmt: skip
    case = study.case_of(s)
    assert timing.classify(case, delay=30, price_proven=True) is timing.Class.ON_TIME
    old = study.case_of(signal(imported_at=at(3_600), persisted_at=at(3_700)))
    assert timing.classify(old, delay=30, price_proven=True) is timing.Class.RECONSTRUCTED


# ------------------------------------------------------------------ the document and its data

DOCS = Path(__file__).resolve().parents[3] / "docs"


def _table(text: str, head: str) -> dict[str, list[str]]:
    """The rows of the table that begins with `head`, by their first cell."""
    lines = text[text.index(head) :].splitlines()
    rows = [x for x in lines[: lines.index("")] if x.startswith("|")][2:]
    cells = [[c.strip().replace("*", "") for c in x.strip("|").split("|")] for x in rows]
    return {c[0]: c[1:] for c in cells}


def test_the_silence_at_the_end_is_said_to_be_assumed() -> None:
    """What the page says of the messages is what the simulation does with them."""
    rng = random.Random(1)
    silent = Trace("fresh", 210.0, 600, (), (), (), silent=150.0)
    slot = scenarios._Slot(silent, 210.0)
    sent = [slot.sent(rng, 30.0)[0]]
    for _ in range(6):
        slot.age += 30.0
        sent.append(slot.sent(rng, 30.0)[0])
    assert min(sent[:2]) > 200 and not any(sent[2:])
    (said,) = [x for x in report.limits(1.0) if "Nachrichten ohne Trade" in x]
    assert "gleichmäßig verteilt" in said and "ist angenommen" in said and "150 Sekunden" in said
    assert len(report.limits(1.06)) == len(report.limits(1.0)) + 1  # it lies above only then


def test_the_document_says_what_its_data_says() -> None:
    text = (DOCS / "intelligence-efficiency.md").read_text()
    data = json.loads((DOCS / "data" / "intelligence-efficiency.json").read_text())
    own = {**data["simulation"]["results"], **data["simulation"]["approved"]}
    shown = _table(text, "| | Rules | Credits |")
    assert {"S0", "S7", "S13", "S13@49", "PLAN@49"} <= set(shown)
    for key, cells in shown.items():
        if key not in own:
            continue  # a variant; its row is in the table of the scenarios
        row = own[key]
        span = [str(int(row[k]["mean"] + 0.5)) for k in ("decided", "decided_possible")]
        assert cells[1:6] == [
            f"{row['credits']['mean']:,.0f}", str(row["most_requests"]),
            f"{100 * row['time_share']['mean']:.0f} %", f"{row['usable_trades']['mean']:,.0f}",
            " to ".join(dict.fromkeys(span)),
        ], key  # fmt: skip
    steps = data["detection"]
    assert (
        f"one market takes {steps['compute_ms_mean']} ms on average and "
        f"{steps['compute_ms_max']} ms at most"
    ) in text
    # From the sums themselves: a rounded mean is not rounded again.
    later_known = _table(text, "| | Cases | Running | Fast |")
    for row in data["cohorts"]["returns"]:
        cells, own_ = later_known[row["strategy"]], row["priced_in_hindsight"]
        for side, cell in zip(("running", "fast"), cells[1:], strict=True):
            mean_ = own_[side]["net_lamports"] / own_[side]["positions"] / rules.PRIMARY["size"]
            assert cell.removeprefix("+") == f"{100 * mean_:.1f} %", (row["strategy"], side)
    # An entry in time is no case yet: the 22 have both prices as well. Open exits are told.
    both = data["cohorts"]["groups"]["G3"]["steps"]["steps"]["entry_in_validity"]["yes"]
    assert f"within the validity on both sides in {both} cases" in text
    cases = sum(r["cases"] for r in data["cohorts"]["returns"])
    assert f"In {cases} cases, all of D, both sides could have" in text and cases < both
    alone = {
        f"{r['strategy']} {'running' if r['basis'] == 'OPERATED' else 'fast'}": r
        for r in data["timing"]["full_samples"]
        if r["basis"] != "BLOCK" and r["delay"] == 30 and r["positions"]
    }
    exits = _table(text, "| Entry in time at a proven price |")
    assert exits == {
        key: [
            str(r["signals"] + r["exit_order_open"]), str(r["exit_order_open"]),
            str(r["unresolved"]),
            f"{100 * r['mean']:.1f} %", f"{100 * r['mean_unresolved_lost']:.1f} %",
        ]
        for key, r in alone.items()
    }  # fmt: skip
    groups = _table(text, "| | Group | Signals |")
    # The stored report says of itself what the code says now.
    assert {k: g["name"] for k, g in data["cohorts"]["groups"].items()} == {
        k: name for k, (name, _) in cohorts.GROUPS.items()
    }
    assert data["simulation"]["limits"] == report.limits(data["simulation"]["optimism"])
    assert f"Left out of all groups: {data['cohorts']['not_comparable']} stored signals" in text
    assert {k: v[1] for k, v in groups.items()} == {
        k: f"{g['signals']:,}" for k, g in data["cohorts"]["groups"].items()
    }
    found = data["lookahead"]
    later = _table(text, "| Strongest finding |")
    assert [v[0] for v in later.values()] == [
        str(found["strongest"][k]) for k in ("CONFIRMED", "POSSIBLE", "NO_PROOF", "IN_TIME")
    ]
    assert f"{found['signals']:,} stored signals of markets with live trades" in text
    order = found["order"]
    assert (
        f"is admissible for {order['ADMISSIBLE']:,}, not proven for {order['NOT_PROVEN']} (D) and "
        f"without an answer for {order['MISSING']}."
    ) in text
    received = sum(x["trades"] for x in data["baseline"]["168"]["ends"].values())
    assert f"{received:,} received trades" in text
    for side, place in (("OPERATED", 1), ("FAST", 2)):
        counted = {r["obstacle"]: r["affected"] for r in data["obstacles"][side]["rows"]}
        stands = _table(text, "| Obstacle | Way out |")
        for name, obstacle in (("Safety reading missing", "SAFETY"), ("Creator unknown", "CREATOR"),
                               ("Refused on its merits", "REFUSED")):  # fmt: skip
            assert stands[name][place] == f"{counted[obstacle]:,}"
    for row in data["cohorts"]["latency"]:
        if row["cases"]:
            cells = _table(text, "| Whole time | Running, at most |")[row["strategy"]]
            assert cells[2] == f"{row['in_time_running']} to {row['in_time_fast']}"
    since = {r["strategy"]: r for r in data["cohorts"]["latency_since_service"]["rows"]}
    shown = _table(text, "| Since the service runs |")
    assert set(shown) == {k for k, r in since.items() if r["cases"]}
    for key, (cases, _, _, in_time) in shown.items():
        row = since[key]
        assert cases == str(row["cases"])
        assert in_time == f"{row['in_time_running']} to {row['in_time_fast']}"
    worse = _table(text, "| Time coverage | S0 |")
    for name, case in (("twice the bytes without trades", "plain_x2"),
                       ("longer silence before a market ends", "longer_quiet"),
                       ("fewer markets", "fewer_markets")):  # fmt: skip
        got = [data["simulation"]["stress"]["rows"][f"{k}~{case}"] for k in ("S0", "S13")]
        assert worse[name] == [f"{100 * r['time_share']:.0f} %" for r in got]
    # Which rows stand side by side is said as the data has it.
    front = data["simulation"]["pareto"]["front"]
    within = [k for k in front if k.endswith("@49")]
    assert f"S1, S3 to S7, S12 and {len(within)} cases within 49 requests" in text
    assert {k for k in front if k not in within} == {"S1", "S3", "S4", "S5", "S6", "S7", "S12"}
    releases = [k for k in within if k.startswith("pacing_best:")]
    assert f"under the chosen rule are {len(releases)} of the {len(within)} cases" in text
    assert not [k for k in front if k.split(":")[0] in ("size", "size_refill", "pacing", "slots")]
    with (DOCS / "data" / "intelligence-efficiency-scenarios.csv").open() as file:
        every = list(csv.DictReader(file))
    long = {r["key"].removesuffix("@49") for r in every if r["days"] == "40"}
    # All that can be compared: not the two on the earlier half, and no worse conditions.
    later = [r for r in every if r["group"] != "stress" and not r["key"].endswith(":tuning")]
    assert f"of all {len(later)}\nrows on the later half, with those left out" in text
    picks = {f"S13:{k}" for k in ("Y75_5_S3", "Y150_5_S3", "Y150_10_S3")}
    scenes = {f"S{n}" for n in range(14)} - {"S8"}
    assert long == {"PLAN", "S0:tuning", "S13:tuning", *picks, *scenes}
    # Reached on the worst day is one thing, in the mean another: both are said.
    (most,) = [x for x in data["simulation"]["targets"] if x["share"] == 0.6]
    assert most["by_the_mean_only"] == ["S4"] and "S4" not in most["by"]
    mean = own["S4"]["time_share"]["mean"] / data["simulation"]["optimism"]
    assert (
        "second\nworst of the 40 days" in text
        and f"S4 reaches 60 % too ({100 * mean:.1f} %)" in text
    )
    # The data ends where the plan of the holdout begins.
    assert data["at"] == holdout.SEEN_UNTIL.isoformat()
    assert data["holdout"]["digest"] == holdout.DIGEST
