"""Historical strategy hypotheses (`strategy-hypotheses-v1`).

SYNTHETIC bundles only: every number is made up to exercise one rule. The
real-data results live in the protected study directory, never in the repository.
"""

import json
import random
import stat
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from src.offline import protected, strategy
from src.offline.contract import Bundle, Outcome
from src.offline.pointintime import Index
from tests.offline import builder as b

VQ0 = Decimal(30_000_000_000)
VT0 = Decimal(1_073_000_000_000_000)
SOL = 1_000_000_000
CREATOR_BUY = 50_000_000  # 0.05 SOL, the claim's sol_amount


def reserves(real: int) -> tuple[Decimal, Decimal]:
    """A STANDARD curve's virtual reserves with `real` lamports in it."""
    vq = VQ0 + real
    return vq, (VQ0 * VT0 / vq).to_integral_value()


def price(real: int) -> Decimal:
    vq, vt = reserves(real)
    return vq / vt


def read(seconds: float, real: int, *, mayhem: bool = False) -> dict[str, Any]:
    item = b.curve(seconds, quote=str(real))
    vq, vt = reserves(real)
    item["facts"].update(
        virtual_quote_reserves=str(vq),
        virtual_token_reserves=str(vt),
        is_mayhem_mode=mayhem,
        slot=int(seconds * 10) + 1,
    )
    return item


def claim(sol_amount: str | None = "0.05") -> dict[str, Any]:
    item = b.claim()
    if sol_amount is not None:
        item["facts"]["sol_amount"] = sol_amount
    return item


def case(
    label: str,
    detected: float,
    *,
    inflow: int,
    end_real: int | None,
    mayhem: bool = False,
    comparable: bool = True,
    extra: tuple[dict[str, Any], ...] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A launch with one read at detection and comparable windows ending at `end_real`."""
    items = [claim(), b.mint(), read(5, CREATOR_BUY + inflow, mayhem=mayhem), *extra]
    launch = b.launch(label, detected=detected, observations=items)
    outcomes = []
    for window in strategy.WINDOWS:
        item = b.outcome(
            launch["launch_id"],
            window,
            detected=detected,
            change="0",
            quality={"comparable": comparable, "price_evidence": "SUFFICIENT"},
        )
        assert item["measurement"] is not None
        if end_real is not None:
            item["measurement"].update(
                end_price=str(price(end_real)), liquidity_end_quote_raw=end_real
            )
        outcomes.append(item)
    return launch, outcomes


Cases = list[tuple[dict[str, Any], list[dict[str, Any]]]]


def assemble(cases: Cases) -> Bundle:
    return b.bundle([c[0] for c in cases], outcomes=[o for c in cases for o in c[1]])


def development_cases(extra: Cases | None = None) -> Cases:
    """25 launches with 20 SOL early inflow that fall, 25 without inflow that rise."""
    high = [case(f"high{i}", i * 10, inflow=20 * SOL, end_real=CREATOR_BUY) for i in range(25)]
    low = [case(f"low{i}", 300 + i * 10, inflow=0, end_real=10 * SOL) for i in range(25)]
    return high + low + (extra or [])


def development(extra: Cases | None = None) -> Bundle:
    return assemble(development_cases(extra))


def holdout_cases(rise: bool) -> Cases:
    end = 40 * SOL if rise else CREATOR_BUY
    return [case(f"hold{i}", 5000 + i * 10, inflow=20 * SOL, end_real=end) for i in range(20)]


def holdout(rise: bool) -> Bundle:
    return assemble(holdout_cases(rise))


def raw_of(cases: Cases) -> dict[str, Any]:
    return b.raw([c[0] for c in cases], outcomes=[o for c in cases for o in c[1]])


def unit_of(bundle: Bundle, label_index: int, offset: int, window: int) -> strategy.Unit:
    found = strategy.units([bundle])
    launch_id = bundle.launches[label_index].launch_id
    return next(
        u
        for u in found
        if u.case.launch_id == launch_id and u.case.offset == offset and u.window == window
    )


# ------------------------------------------------------------------ look-ahead


def test_the_end_read_margin_is_the_solana_rule():
    from src.solana.outcomes import SNAPSHOT_EARLY

    assert strategy.END_READ_EARLY == SNAPSHOT_EARLY


def test_an_observation_known_after_the_instant_cannot_change_a_signal():
    later = (
        read(200, 40 * SOL),
        b.holders(150, top10="0.9"),
        b.observation("TRADE", 180, status="confirmed", side="SELL", trader="CreatorA"),
    )
    plain = assemble([case("x", 0, inflow=0, end_real=0)])
    with_later = assemble([case("x", 0, inflow=0, end_real=0, extra=later)])
    for offset in (60, 120):
        before = strategy.read_case(Index(plain), plain.launches[0], offset)
        after = strategy.read_case(Index(with_later), with_later.launches[0], offset)
        assert (before.signals, before.phase, before.state) == (
            after.signals,
            after.phase,
            after.state,
        )
    late = strategy.read_case(Index(with_later), with_later.launches[0], 300)
    assert late.signals["top10"] == "CONCENTRATED" and late.state == reserves(40 * SOL)


def test_outcomes_never_reach_a_signal():
    one = assemble([case("x", 0, inflow=2 * SOL, end_real=0)])
    other = assemble([case("x", 0, inflow=2 * SOL, end_real=90 * SOL)])
    assert [u.case for u in strategy.units([one])] == [u.case for u in strategy.units([other])]


def test_windows_due_before_or_at_the_instant_are_excluded():
    bundle = assemble([case("x", 0, inflow=0, end_real=10 * SOL)])
    assert unit_of(bundle, 0, 300, 300).excluded == "ELAPSED_BEFORE_DECISION"
    assert unit_of(bundle, 0, 120, 300).excluded is None
    # An end read may precede its due time by END_READ_EARLY: that margin is excluded too.
    decided = strategy.read_case(Index(bundle), bundle.launches[0], 120)
    raw = b.outcome(bundle.launches[0].launch_id, 300, change="0", quality={"comparable": True})
    raw["due_at"] = (decided.decision_at + timedelta(seconds=10)).isoformat()
    assert strategy.forward(decided, 300, Outcome.model_validate(raw)).excluded == (
        "ELAPSED_BEFORE_DECISION"
    )


# ------------------------------------------------------------------ UNKNOWN


def test_missing_evidence_is_unknown_never_false():
    launch = b.launch("bare", observations=[claim(None), b.mint()])
    bundle = b.bundle([launch])
    bare = strategy.read_case(Index(bundle), bundle.launches[0], 120)
    assert bare.phase == "NO_STATE" and bare.state is None
    assert {v for k, v in bare.signals.items() if k != "flow_coverage"} == {strategy.UNKNOWN}
    assert bare.signals["flow_coverage"] == "NOT_CAPTURED"
    read_only = assemble([case("r", 0, inflow=0, end_real=0)])
    seen = strategy.read_case(Index(read_only), read_only.launches[0], 120)
    assert seen.signals["early_inflow"] == "LOW"
    # No trade recorded is no trade evidence: the creator did not "not sell".
    for name in ("buyers", "buy_share", "net_flow", "activity", "creator", "top10"):
        assert seen.signals[name] == strategy.UNKNOWN, name
    assert seen.phase == "SINGLE_STATE" and seen.signals["price_move"] == strategy.UNKNOWN


def test_non_comparable_and_unassessed_windows_are_excluded():
    bundle = assemble([case("n", 0, inflow=0, end_real=0, comparable=False)])
    assert unit_of(bundle, 0, 120, 900).excluded == "NOT_COMPARABLE"
    raw = json.loads(json.dumps(b.raw([b.launch("u", observations=[claim(), read(5, 0)])])))
    raw["outcomes"] = [b.outcome(raw["launches"][0]["launch_id"], 900, quality=None)]
    from src.offline.contract import content_digest, parse

    raw["content_sha256"] = content_digest(raw)
    assert unit_of(parse(raw), 0, 120, 900).excluded == "UNASSESSED"


# ------------------------------------------------------------------ statistics


def test_wilson_interval_sanity():
    assert strategy.wilson(0, 0) is None
    low, high = strategy.wilson(5, 10) or (0, 0)
    assert low == pytest.approx(0.2366, abs=1e-4) and high == pytest.approx(0.7634, abs=1e-4)
    assert (strategy.wilson(0, 10) or (1, 1))[0] == 0.0
    assert (strategy.wilson(10, 10) or (0, 0))[1] == pytest.approx(1.0)
    for hits, n in ((1, 20), (7, 30), (19, 20)):
        lo, hi = strategy.wilson(hits, n) or (2, -1)
        assert lo <= hits / n <= hi


def test_development_ranking_names_informative_and_misleading_hypotheses():
    result = strategy.study([development()], holdout(rise=False))
    down = result["ranking_single"]["top"]["DOWN"][0]
    assert down["key"] == "120s|900s|DOWN|early_inflow=HIGH"
    assert down["development"]["status"] == "INFORMATIVE"
    assert down["development"]["lift"] == "2.0000" and down["development"]["n"] == 25
    misleading = {row["key"]: row for row in result["ranking_single"]["misleading"]["UP"]}
    high_up = misleading["120s|900s|UP|early_inflow=HIGH"]["development"]
    assert high_up["status"] == "MISLEADING" and high_up["contradicts_expectation"] is True
    eligible = [u for u in strategy.units([holdout(False)]) if u.excluded is None]
    small = strategy.measure(eligible[:10], (), "DOWN")
    assert small["status"] == "INSUFFICIENT_SAMPLE"


def test_the_holdout_never_ranks_or_selects():
    dev = development()
    falls = strategy.study([dev], holdout(rise=False))
    rises = strategy.study([dev], holdout(rise=True))
    for name in ("ranking_single", "ranking_pairs"):
        for part in ("top", "misleading"):
            for target in strategy.TARGETS:
                keys = [row["key"] for row in falls[name][part][target]]
                assert keys == [row["key"] for row in rises[name][part][target]]
                assert [r["development"] for r in falls[name][part][target]] == [
                    r["development"] for r in rises[name][part][target]
                ]
    first = falls["ranking_single"]["top"]["DOWN"][0]["holdout"]
    again = rises["ranking_single"]["top"]["DOWN"][0]["holdout"]
    assert first["hit_rate"] == "1.0000" and again["hit_rate"] == "0.0000"
    assert falls["development"] == rises["development"]


def test_a_launch_in_both_sets_is_refused():
    with pytest.raises(strategy.StudyRefused):
        strategy.study([development()], development())


# ------------------------------------------------------------------ mayhem, economics


def test_mayhem_launches_stay_apart_and_are_never_valued():
    mayhem = [
        case(f"m{i}", 2000 + i * 10, inflow=20 * SOL, end_real=10 * SOL, mayhem=True)
        for i in range(5)
    ]
    result = strategy.study([development(mayhem)], holdout(rise=False))
    dev = result["development"]
    assert dev["variants"] == {"MAYHEM_MODE": 5, "STANDARD": 50}
    assert dev["units_by_exclusion"]["MAYHEM_MODE"]["ELIGIBLE"] > 0
    assert dev["hypotheses"]["120s|900s|DOWN|early_inflow=HIGH"]["base_n"] == 50
    assert "MAYHEM_MODE|120s|900s" in dev["phases"]
    assert set(dev["phases"]["MAYHEM_MODE|120s|900s"]) == {"ADJUSTED_PATH"}
    assert dev["economics"]["cells"]["120s|900s|ALL"]["by_assumed_fee"]["fee_0_per_side"]["n"] == 50
    unit = unit_of(development(mayhem), 50, 120, 900)
    assert unit.case.variant == "MAYHEM_MODE" and unit.excluded is None
    assert strategy.exit_state(unit) == "NOT_A_TRADING_PATH"


def test_economics_are_labelled_a_fee_grid_and_absent_for_non_comparable():
    extra = [
        case(f"nc{i}", 3000 + i * 10, inflow=0, end_real=0, comparable=False) for i in range(5)
    ]
    economics = strategy.study([development(extra)], holdout(rise=False))["development"][
        "economics"
    ]
    assert economics["label"] == "HYPOTHETICAL_NOT_EXECUTABLE"
    assert economics["profitability_claim"] == "NONE"
    assert economics["fees"]["basis"] == "ASSUMPTION"
    assert len(economics["fees"]["levels_per_side"]) == 3
    assert any(item.startswith("EXECUTABLE_QUOTES") for item in economics["missing"])
    cell = economics["cells"]["120s|900s|ALL"]
    assert set(cell["by_assumed_fee"]) == {
        "fee_0_per_side",
        "fee_0.01_per_side",
        "fee_0.02_per_side",
    }
    assert {row["n"] for row in cell["by_assumed_fee"].values()} == {50}


def test_round_trip_charges_impact_and_fees_on_the_curve():
    flat = unit_of(assemble([case("f", 0, inflow=SOL, end_real=CREATOR_BUY + SOL)]), 0, 120, 900)
    assert strategy.exit_state(flat) is None
    assert abs(strategy.round_trip(flat, Decimal(0))) < Decimal("1e-20")
    assert strategy.round_trip(flat, Decimal("0.01")) == pytest.approx(Decimal("-0.0199"))
    up = unit_of(assemble([case("u", 0, inflow=SOL, end_real=10 * SOL)]), 0, 120, 900)
    assert up.change is not None and 0 < strategy.round_trip(up, Decimal(0)) < up.change
    fees = [strategy.round_trip(up, fee) for fee in strategy.FEE_LEVELS]
    assert fees == sorted(fees, reverse=True)
    missing = unit_of(assemble([case("m", 0, inflow=SOL, end_real=None)]), 0, 120, 900)
    assert missing.excluded == "NO_END_PRICE"
    off = strategy.Unit(flat.case, 900, None, flat.change, flat.end_price, Decimal(5 * SOL))
    assert strategy.exit_state(off) == "EXIT_STATE_OFF_THE_CONSTANT_PRODUCT"
    blind = strategy.Unit(flat.case, 900, None, flat.change, flat.end_price, None)
    assert strategy.exit_state(blind) == "EXIT_STATE_UNVERIFIED"


# ------------------------------------------------------------------ determinism, CLI


def test_the_study_is_deterministic_whatever_the_launch_order():
    dev = development()
    cases = development_cases()
    random.Random(7).shuffle(cases)
    first = strategy.study([dev], holdout(rise=False))
    again = strategy.study([dev], holdout(rise=False))
    reordered = strategy.study([assemble(cases)], holdout(rise=False))
    assert protected.digest(first) == protected.digest(again)
    reordered["inputs"] = first["inputs"]  # the content digest differs, nothing else
    assert protected.digest(first) == protected.digest(reordered)


def test_the_cli_writes_aggregates_owner_only(tmp_path: Path):
    dev, hold = tmp_path / "dev.json", tmp_path / "hold.json"
    dev.write_text(json.dumps(raw_of(development_cases())))
    hold.write_text(json.dumps(raw_of(holdout_cases(rise=False))))
    code = strategy.main(["--dev", str(dev), "--holdout", str(hold), "--out", str(tmp_path / "o")])
    assert code == 0
    (path,) = (tmp_path / "o" / "studies").glob("strategy-*.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    bundle = development()
    for launch in bundle.launches[:5]:
        for value in (launch.launch_id, launch.mint, launch.name, launch.curve_account):
            assert value is not None and value not in text
    assert "CreatorA" not in text and "sig-" not in text
    content = json.loads(text)
    assert content["profitability_claim"] == "NONE" and content["label"] == strategy.LABEL
    refused = strategy.main(["--dev", str(dev), "--holdout", str(dev), "--out", str(tmp_path)])
    assert refused == 2
