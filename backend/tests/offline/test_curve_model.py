"""Curve model v2 and the agents built on it (pipeline v4).

SYNTHETIC bundles only: every number is made up to exercise one rule. The
real-data development and held-out results live in the protected evaluation
directory (`src.offline.curvevalidation`), never in the repository.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from src.agents.anchor import offline as anchor
from src.agents.atlas import offline as atlas
from src.agents.orbit import offline as orbit
from src.agents.pulse import offline as pulse
from src.agents.vector import offline as vector
from src.offline import consistency, curvevalidation, flowscore, market
from src.offline.pointintime import KnowledgeMode
from src.solana.quality import INITIAL_VIRTUAL_TOKEN_RESERVES
from tests.offline import builder as b
from tests.offline.test_evidence_depth import WALLET, view_of
from tests.offline.test_evidence_gaps import Curve, covered, rising, view, window


def mayhem(items: list[dict[str, Any]], flag: bool = True) -> list[dict[str, Any]]:
    for item in items:
        if item["kind"] == "CURVE_READ":
            item["facts"]["is_mayhem_mode"] = flag
            item["facts"]["initial_virtual_quote_reserves"] = "30000000000"
    return items


def adjusted_curve(adjust: int = 3_000_000_000) -> Curve:
    """Trades on the constant product whose curve then moves its quote reserves."""
    curve = Curve().read(5)
    for second, trader in ((20, "B1"), (40, "B2"), (70, "B3")):
        curve.trade(second, "BUY", trader, 1_000_000_000)
        curve.vq += adjust
        curve.items[-1]["facts"]["virtual_quote_reserves"] = str(curve.vq)
        curve.read(second + 5)
    return curve


# ------------------------------------------------------------------ the model


def test_a_standard_curve_is_consistent_on_its_observed_pre_states():
    seen = view(mayhem(covered(rising()), False), 180)
    check = market.curve_model_check(seen)
    assert check["status"] == market.MODEL_CONSISTENT
    assert check["curve_variant"] == market.VARIANT_STANDARD
    assert check["by_result"] == {market.TRADE_CONSISTENT: 6}
    assert check["pre_state_observed"] == 6


def test_a_mayhem_curve_executes_on_the_model_and_then_moves_its_reserves():
    seen = view(mayhem(adjusted_curve().items), 90)
    check = market.curve_model_check(seen)
    assert check["status"] == market.MODEL_ADJUSTED
    assert check["by_result"] == {market.TRADE_ADJUSTED: 3}
    adjustment = check["reserve_adjustment"]
    assert adjustment["trades"] == 3
    assert adjustment["quote_adjustment_per_quote_moved_min"] == "3.000"
    assert "NOT_MODELLED" in adjustment["mechanism"]
    assert check["fees"].startswith("outside the reserves")


@pytest.mark.parametrize("flag", [False, None])
def test_the_same_adjustment_off_a_mayhem_curve_is_inconsistent(flag):
    items = adjusted_curve().items
    if flag is not None:
        mayhem(items, flag)
    check = market.curve_model_check(view(items, 90))
    assert check["status"] == market.MODEL_INCONSISTENT
    assert check["by_result"] == {market.TRADE_UNEXPLAINED: 3}


def test_an_execution_off_the_model_is_inconsistent_whatever_the_variant():
    curve = Curve().read(5).trade(20, "BUY", "B1", 1_000_000_000)
    trade = curve.items[-1]["facts"]
    trade["base_raw"] = str(Decimal(trade["base_raw"]) * 2)  # twice the tokens out
    trade["virtual_token_reserves"] = str(
        Decimal(trade["virtual_token_reserves"]) - Decimal(trade["base_raw"]) / 2
    )
    check = market.curve_model_check(view(mayhem(curve.items), 30))
    assert check["status"] == market.MODEL_INCONSISTENT
    assert check["by_result"] == {market.TRADE_INCONSISTENT: 1}


def test_without_an_observed_pre_state_only_the_own_fields_are_checked():
    curve = Curve().trade(20, "BUY", "B1", 1_000_000_000)
    clean = market.curve_model_check(view(curve.items, 30))
    assert clean["by_result"] == {market.TRADE_OWN_FIELDS: 1}
    assert clean["status"] == market.MODEL_CONSISTENT
    curve.items[-1]["facts"]["virtual_quote_reserves"] = str(curve.vq + 4_000_000_000)
    broken = market.curve_model_check(view(curve.items, 30))
    assert broken["by_result"] == {market.TRADE_UNVERIFIED: 1}
    assert broken["status"] == market.MODEL_PARTIAL


def test_a_small_adjustment_that_the_own_fields_miss_is_seen_on_the_pre_state():
    curve = Curve().read(5).trade(20, "BUY", "B1", 1_000)
    curve.items[-1]["facts"]["virtual_quote_reserves"] = str(curve.vq + 500_000)
    rows = market.trade_checks(view(mayhem(curve.items), 30))
    assert Decimal(rows[0]["own_fields_relative_k_change"]) <= market.TOLERANCE
    assert rows[0]["result"] == market.TRADE_ADJUSTED


def test_the_model_check_reads_only_what_was_known_by_the_instant():
    curve = adjusted_curve()
    late = curve.items[-2]  # the third trade, adjusted
    late["known_at"] = b.at(500)
    check = market.curve_model_check(view(mayhem(curve.items), 90))
    assert check["trades"] == 2


# ------------------------------------------------------------------ the agents


def test_anchor_keeps_the_entry_and_drops_the_round_trip_on_an_adjusting_curve():
    finding = anchor.assess(view(mayhem(adjusted_curve().items), 90), triggered=False)
    analytical = finding.detail["analytical_assessment"]
    assert analytical["model_validated_for_case"] is True
    assert analytical["round_trip_model"] == "NOT_MODELLED_RESERVE_ADJUSTMENT"
    assert "CURVE_EXECUTION_CONSISTENT_RESERVES_ADJUSTED" in finding.reason_codes
    assert "ROUND_TRIP_NOT_MODELLED_RESERVE_ADJUSTMENT" in finding.data_gaps
    row = analytical["reference_sizes"][0]
    assert row["tokens_out_raw"] != "0" and row["round_trip_sol_back"] is None
    assert finding.verdict == "QUOTE_UNKNOWN" and analytical["executable"] is False


def test_anchor_size_for_an_impact_is_the_impact_times_the_virtual_quote():
    finding = anchor.assess(view(mayhem(covered(rising()), False), 180), triggered=False)
    analytical = finding.detail["analytical_assessment"]
    quote = Decimal(analytical["virtual_quote_reserves_lamports"])
    token = Decimal(analytical["virtual_token_reserves_raw"])
    for row in analytical["size_for_impact"]:
        level = Decimal(row["impact"])
        buy = Decimal(row["buy_sol"]) * market.LAMPORTS_PER_SOL
        out = token - quote * token / (quote + buy)
        assert abs((buy / out) / (quote / token) - 1 - level) < Decimal("0.000001")
    sale = analytical["size_for_impact"][-1]
    assert sale["sale_limited_by_real_quote_reserves"] is False
    assert "not executable" in analytical["size_for_impact_label"]


def test_orbit_does_not_score_a_price_move_the_flow_does_not_explain():
    seen = view(mayhem([*adjusted_curve().items, window(90, -60, 90)]), 90)
    scored = flowscore.assess(seen, creator=None)
    assert scored["components"]["price_move"] == {
        "status": "UNSCORED",
        "band": None,
        "reason": "PRICE_MOVE_NOT_FLOW_EXPLAINED_RESERVE_ADJUSTMENT",
    }
    assert scored["curve_variant"] == market.VARIANT_MAYHEM
    standard = flowscore.assess(view(mayhem(covered(rising()), False), 180), creator=None)
    assert standard["components"]["price_move"]["band"] == "UP"
    assert standard["flow_price"] == "CONSISTENT"


def test_vector_names_a_reserve_adjusted_path_as_no_breakout():
    items = mayhem(covered(rising()))
    finding = vector.assess(view(items, 175))
    assert finding.verdict == "NO_SETUP"
    assert "SETUP_PRICE_PATH_RESERVE_ADJUSTED" in finding.reason_codes
    standard = vector.assess(view(mayhem(covered(rising()), False), 175))
    assert standard.verdict == "ANALYTICAL_SETUP"


def _setup(seconds: float) -> dict[str, Any]:
    finding = vector.assess(view(mayhem(covered(rising()), False), seconds))
    assert finding.verdict == "ANALYTICAL_SETUP"
    return finding.detail["setup"]


def test_pulse_invalidates_a_setup_when_the_creator_sells_after_it():
    setup = _setup(175)
    curve = rising()
    curve.trade(200, "SELL", "CreatorA", 500_000_000).read(205)
    seen = view(mayhem([*curve.items, window(210, -60, 210)], False), 210)
    finding = pulse.assess(seen, setup=setup)
    assert finding.reason_codes == ("SETUP_INVALIDATED_CREATOR_SOLD",)
    assert finding.detail["watch"]["creator_sold_at"] == b.at(200)


def test_pulse_ignores_a_creator_sale_known_only_after_the_instant():
    setup = _setup(175)
    curve = rising()
    curve.trade(200, "SELL", "CreatorA", 500_000_000, known=400).read(205)
    seen = view(mayhem([*curve.items, window(210, -60, 210)], False), 210)
    assert "SETUP_INVALIDATED_CREATOR_SOLD" not in pulse.assess(seen, setup=setup).reason_codes


def test_atlas_reads_the_creators_trades_and_a_funder_that_traded():
    curve = Curve().read(5)
    curve.trade(10, "BUY", "CreatorA", 9_000_000_000)
    curve.trade(20, "BUY", "FunderF", 1_000_000_000)
    curve.trade(30, "SELL", "CreatorA", 1_000_000_000).read(35)
    launch = b.launch("t", observations=[b.claim(), b.mint(), b.finality(), *curve.items])
    finding = atlas.assess(view_of(launch, 60, wallet=WALLET))
    trading = finding.detail["creator_trading"]
    assert trading["creator_trades"] == 2
    assert Decimal(trading["creator_bought_share_of_supply"]) >= Decimal("0.20")
    assert trading["first_creator_sell_after_detection_seconds"] == 30.0
    assert trading["funders_that_traded"] == 1
    assert trading["common_control"] == "NOT_ESTABLISHED"
    assert "CREATOR_MEASURED_BUY_SHARE_WATCH" in finding.reason_codes
    assert "CREATOR_FUNDER_TRADED_WATCH" in finding.reason_codes
    strict = atlas.assess(view_of(launch, 60, wallet=WALLET, mode=KnowledgeMode.STRICT))
    assert strict.verdict == finding.verdict  # cautions never change a domain


# ------------------------------------------------------------------ FUSE causes


def _price_conflict(items: list[dict[str, Any]], seconds: float) -> dict[str, Any]:
    seen = view(items, seconds)
    found = {"ORBIT": orbit.assess(seen), "VECTOR": vector.assess(seen)}
    return consistency.check(found, seen.decision_at, seen)


def _accelerating_after_outflow() -> Curve:
    curve = Curve().trade(1, "BUY", "B1", 6_000_000_000).read(5)
    curve.trade(10, "SELL", "B1", 3_000_000_000).read(15)
    curve.trade(20, "BUY", "B2", 100_000_000).read(80)
    curve.trade(85, "BUY", "B3", 400_000_000).read(90)
    return curve


def test_an_accelerating_last_step_against_a_whole_path_outflow_is_a_window_mismatch():
    checked = _price_conflict(mayhem(_accelerating_after_outflow().items, False), 95)
    assert "PRICE_ACCELERATING_WITH_OUTFLOW" in checked["conflicts"]
    (analysis,) = [
        item
        for item in checked["conflict_analysis"]
        if item["conflict"] == "PRICE_ACCELERATING_WITH_OUTFLOW"
    ]
    assert analysis["cause"] == "WINDOW_MISMATCH" and analysis["origin"] == "MEASUREMENT"


def _rise_with_outflow(flag: bool) -> list[dict[str, Any]]:
    items = _accelerating_after_outflow().items
    last = items[-1]["facts"]
    last["real_quote_reserves"] = str(Decimal(items[-3]["facts"]["real_quote_reserves"]) - 1)
    return mayhem(items, flag)


@pytest.mark.parametrize(
    ("flag", "cause", "origin"),
    [
        (True, "MODEL_VARIANT_RESERVE_ADJUSTMENT", "MODEL"),
        (False, "DATA_INCONSISTENT", "DATA"),
    ],
)
def test_a_price_rise_with_real_outflow_on_one_step_is_model_or_data(flag, cause, origin):
    step = consistency.price_step(view(_rise_with_outflow(flag), 95))
    assert step["cause"] == cause
    assert consistency.ORIGIN[cause] == origin


def test_every_cause_has_an_origin():
    assert set(consistency.CAUSE.values()) <= set(consistency.ORIGIN)


# ------------------------------------------------------------------ validation


def test_the_initial_virtual_token_reserves_are_pinned_to_the_observer():
    assert curvevalidation.INITIAL_VIRTUAL_TOKEN == INITIAL_VIRTUAL_TOKEN_RESERVES


def _validation_bundle():
    standard = b.launch("s", observations=mayhem([b.curve(10), b.curve(20)], False))
    odd = mayhem([b.curve(10), b.curve(20)], True)
    odd[1]["facts"]["virtual_quote_reserves"] = "31000000000"
    moved = b.launch("m", observations=odd)
    done = b.launch("d", observations=mayhem([b.curve(10)], False))
    done["observations"][0]["facts"]["complete"] = True
    traded = b.launch(
        "x", observations=mayhem([*Curve().read(5).trade(20, "BUY", "B", 10**9).items], False)
    )
    return b.bundle([standard, moved, done, traded])


def test_validation_keeps_development_and_held_out_data_apart():
    result = curvevalidation.validate(_validation_bundle())
    assert result["development"]["trades"] == 1
    same = result["holdout_same_run"]
    assert same["launches_excluded_as_traded"] == 1
    assert same["by_variant"]["STANDARD"]["KEEPS_INITIAL_PRODUCT"] == 2
    assert same["by_variant"]["STANDARD"]["COMPLETE_EXCLUDED"] == 1
    assert same["by_variant"]["MAYHEM_MODE"]["LEAVES_INITIAL_PRODUCT"] == 1
    assert same["by_variant"]["MAYHEM_MODE"]["launches_with_a_read_leaving"] == 1
    assert (
        curvevalidation.validate(_validation_bundle())["content_sha256"] == result["content_sha256"]
    )


def test_validation_is_written_owner_only_outside_the_repository(tmp_path: Path):
    result = curvevalidation.validate(_validation_bundle())
    path = curvevalidation.save(tmp_path / "evaluations", result)
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["content_sha256"] == result["content_sha256"]
    assert curvevalidation.save(tmp_path / "evaluations", result) == path
    with pytest.raises(Exception, match="repository"):
        curvevalidation.save(Path(__file__).parent / "out", result)
