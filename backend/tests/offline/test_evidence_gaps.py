"""Agent evidence gaps: price basis, flow coverage, setups, triggers, impact, conflicts.

SYNTHETIC bundles only (tests/offline/builder.py): every number is made up to
exercise one rule. A constant-product curve is simulated so that trades and
curve reads carry consistent reserves, as the real ones do.
"""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from src.agents.anchor import offline as anchor
from src.agents.atlas import offline as atlas
from src.agents.orbit import offline as orbit
from src.agents.pulse import offline as pulse
from src.agents.signal import offline as signal
from src.agents.vector import offline as vector
from src.offline import consistency, flowscore, market
from src.offline.pipeline import USABLE, ReplayConfig, run, summary
from src.offline.pointintime import Index, KnowledgeMode
from tests.offline import builder as b

VQ0, VT0 = Decimal(30_000_000_000), Decimal(1_073_000_000_000_000)


class Curve:
    """A constant-product curve that emits trades and reads with its real reserves."""

    def __init__(self) -> None:
        self.vq, self.vt = VQ0, VT0
        self.real = Decimal(0)
        self.slot = 100
        self.items: list[dict[str, Any]] = []
        self.count = 0

    def trade(
        self, seconds: float, side: str, trader: str, lamports: int, *, known: float | None = None
    ):
        self.slot += 1
        self.count += 1
        k = self.vq * self.vt
        if side == "BUY":
            new_q = self.vq + lamports
            new_t = (k / new_q).to_integral_value()
            base = self.vt - new_t
            self.real += lamports
        else:
            new_q = self.vq - lamports
            new_t = (k / new_q).to_integral_value()
            base = new_t - self.vt
            self.real -= lamports
        self.vq, self.vt = new_q, new_t
        item = b.observation(
            "TRADE",
            known if known is not None else seconds + 1,
            status="confirmed",
            signature=f"sig{self.count}",
            event_index=0,
            slot=self.slot,
            side=side,
            trader=trader,
            base_raw=str(base),
            quote_raw=str(lamports),
            virtual_quote_reserves=str(self.vq),
            virtual_token_reserves=str(self.vt),
            payload_sha256=f"{self.count:064d}",
        )
        item["event_time"] = b.at(seconds)
        self.items.append(item)
        return self

    def read(self, seconds: float):
        self.slot += 1
        item = b.curve(seconds, quote=str(self.real))
        item["facts"].update(
            virtual_quote_reserves=str(self.vq),
            virtual_token_reserves=str(self.vt),
            real_token_reserves=str(self.vt - Decimal(280_000_000_000_000)),
            slot=self.slot,
        )
        self.items.append(item)
        return self


def window(known: float, start: float, end: float, status: str = "COVERED") -> dict[str, Any]:
    kind = "TRADE_COVERAGE" if status == "COVERED" else "TRADE_COVERAGE_GAP"
    facts: dict[str, Any] = {"start": b.at(start), "end": b.at(end)}
    if status == "COVERED":
        facts["window_start"] = b.at(start)
    return b.observation(kind, known, status=status, basis="DERIVED", **facts)


def view(items: list[dict[str, Any]], seconds: float, *, label: str = "g"):
    launch = b.launch(label, observations=[b.claim(), b.mint(), b.finality(), *items])
    bundle = b.bundle([launch])
    return Index(bundle).view(
        bundle.launches[0], b.T0 + timedelta(seconds=seconds), KnowledgeMode.STRICT
    )


def rising() -> Curve:
    """Five buyers over three minutes, reads in between, every window covered."""
    curve = Curve().read(5)
    for second, trader in ((20, "B1"), (40, "B2"), (70, "B3"), (100, "B4"), (130, "B5")):
        curve.trade(second, "BUY", trader, 2_000_000_000)
        curve.read(second + 5)
    curve.trade(160, "BUY", "B6", 1_000_000_000).read(170)
    return curve


def covered(curve: Curve, until: float = 175) -> list[dict[str, Any]]:
    return [*curve.items, window(until, -60, until)]


# ---------------------------------------------------------------- price basis


def test_trades_and_curve_reads_share_one_price_basis():
    curve = Curve().trade(10, "BUY", "B1", 1_000_000_000).read(20)
    states = market.points(view(curve.items, 60))
    # The read shows the very state the trade left: one state, not two prices.
    assert len(states) == 1
    assert states[0].source == "TRADE"
    assert states[0].seen_known_at == b.T0 + timedelta(seconds=20)


def test_prices_are_normalised_to_sol_per_token_only_with_measured_decimals():
    curve = Curve().trade(10, "BUY", "B1", 1_000_000_000).read(20)
    history = market.history(view(curve.items, 60))
    assert history["normalized_unit"] == "SOL_PER_TOKEN"
    assert history["decimals"] == 6
    raw = curve.vq / curve.vt
    assert Decimal(history["last_price"]) == raw * Decimal(10) ** 6 / Decimal(10) ** 9
    assert "NOT_AVAILABLE" in history["usd"]

    launch = b.launch("nodec", observations=[b.claim(), b.finality(), *curve.items])
    bundle = b.bundle([launch])
    bare = Index(bundle).view(
        bundle.launches[0], b.T0 + timedelta(seconds=60), KnowledgeMode.STRICT
    )
    kept = market.history(bare)
    assert kept["normalized_unit"] is None
    assert kept["price_unit"] == "LAMPORTS_PER_RAW_TOKEN"
    assert "DECIMALS_UNKNOWN_RAW_BASIS_KEPT" in kept["gaps"]


def test_vector_no_longer_reports_a_basis_mismatch_and_records_the_live_gate():
    finding = vector.assess(view(covered(rising()), 180))
    assert "MARKET_HISTORY_PRICE_BASIS_MISMATCH" not in finding.data_gaps
    gate = finding.detail["live_gate"]
    assert gate["required_basis"] == "USD_PER_BASE_UNIT"
    assert gate["status"] == "NOT_APPLIED"


# --------------------------------------------------------------- flow coverage


def test_missing_trades_are_never_counted_as_zero():
    curve = Curve().read(5).read(65)
    cover = market.coverage(view(curve.items, 120))
    assert cover["status"] == "NOT_CAPTURED"
    scored = flowscore.assess(view(curve.items, 120), creator="CreatorA")
    assert scored["reading"] is None
    assert all(
        c["status"] == "UNSCORED" for n, c in scored["components"].items() if n != "price_move"
    )


def test_coverage_classes_complete_quiet_and_partial():
    curve = rising()
    assert market.coverage(view(covered(curve), 180))["status"] == "COMPLETE"
    quiet = [*curve.items, window(175, -60, 175), window(300, 175, 300, "CURVE_UNCHANGED_NOT_READ")]
    net = market.coverage(view(quiet, 310))
    assert net["status"] == "NET_FLOW_ONLY"
    assert "lower bounds" in net["counts_are"]
    sampled = [*curve.items, window(175, -60, 175, "SAMPLED")]
    part = market.coverage(view(sampled, 180))
    assert part["status"] == "PARTIAL"
    assert part["seconds_by_class"]["SAMPLED"] == 235.0


def test_a_window_known_after_the_instant_is_not_coverage():
    curve = rising()
    assert market.coverage(view(covered(curve, 175), 170))["status"] == "COVERAGE_UNKNOWN"


# ------------------------------------------------------------------ ORBIT flow


def test_flow_thresholds_are_pinned():
    assert flowscore.RULES_VERSION == "orbit-flow-rules-v1"
    assert (flowscore.BUY_SHARE_POSITIVE, flowscore.BUY_SHARE_NEGATIVE) == (
        Decimal("0.60"),
        Decimal("0.40"),
    )
    assert flowscore.BROAD_BUYERS == 5
    assert flowscore.CONCENTRATED_TOP_BUYER == Decimal("0.50")
    assert flowscore.PRICE_MOVE == Decimal("0.10")


def test_a_complete_supportive_flow_makes_an_unscored_candidate_interesting():
    finding = orbit.assess(view([*covered(rising()), b.score()], 180))
    scored = finding.detail["flow_score"]
    assert scored["reading_kind"] == "TOTAL"
    assert scored["reading"] == "SUPPORTIVE"
    assert finding.verdict == "INTERESTING"
    assert finding.detail["verdict_basis"] == "TRADE_FLOW"


def test_partial_flow_never_argues_for_a_candidate():
    curve = rising()
    sampled = [*curve.items, window(175, -60, 175, "SAMPLED"), b.score()]
    finding = orbit.assess(view(sampled, 180))
    scored = finding.detail["flow_score"]
    assert scored["reading_kind"] == "PARTIAL"
    assert scored["total"] is None
    assert scored["components"]["buy_pressure"]["status"] == "UNSCORED"
    # Five buyers is a lower bound that holds on partial data.
    assert scored["components"]["participation"]["band"] == "BROAD"
    assert finding.verdict == "INSUFFICIENT_DATA"


def test_partial_flow_may_argue_against_a_candidate():
    curve = Curve().read(5)
    curve.trade(20, "BUY", "B1", 3_000_000_000).trade(40, "SELL", "CreatorA", 2_500_000_000)
    curve.read(50).trade(60, "SELL", "B1", 400_000_000).read(70)
    items = [*curve.items, window(75, -60, 75, "SAMPLED"), b.score()]
    finding = orbit.assess(view(items, 120))
    assert finding.detail["flow_score"]["reading"] == "ADVERSE"
    assert finding.verdict == "NOT_INTERESTING"


def test_no_organic_activity_on_net_complete_coverage():
    curve = Curve().read(5).read(65).read(125)
    items = [*curve.items, window(130, -60, 130, "CURVE_UNCHANGED_NOT_READ"), b.score()]
    finding = orbit.assess(view(items, 140))
    assert finding.detail["flow_score"]["reading"] == "NO_ORGANIC_ACTIVITY"
    assert finding.verdict == "NOT_INTERESTING"


def test_the_observer_priority_still_decides_when_it_exists():
    curve = Curve().read(5)
    curve.trade(20, "BUY", "B1", 3_000_000_000).trade(40, "SELL", "CreatorA", 2_500_000_000)
    curve.read(50).trade(60, "SELL", "B1", 400_000_000).read(70)
    items = [*curve.items, window(75, -60, 75), b.score(priority="HIGH")]
    finding = orbit.assess(view(items, 120))
    assert finding.verdict == "INTERESTING"
    assert finding.detail["verdict_basis"] == "OBSERVER_SCORE"
    assert "OBSERVER_PRIORITY_VS_FLOW_ADVERSE" in finding.reason_codes


def test_signal_reads_onchain_flow_but_sentiment_stays_unknown():
    finding = signal.assess(view(covered(rising()), 180))
    assert finding.verdict == "UNKNOWN"
    assert "ONCHAIN_FLOW_SUPPORTIVE" in finding.reason_codes
    assert "SOCIAL_DATA_NOT_COLLECTED" in finding.data_gaps


# ------------------------------------------------------------- VECTOR / PULSE


def test_vector_makes_an_analytical_setup_on_a_sufficient_rising_history():
    finding = vector.assess(view(covered(rising()), 180))
    assert finding.verdict == "ANALYTICAL_SETUP", finding.reason_codes
    setup = finding.detail["setup"]
    assert setup["kind"] == "BREAKOUT_LONG"
    assert setup["filed_as_trade_setup"] is False
    assert setup["size"] is None
    assert finding.detail["setup_proposed"] is False
    assert finding.verdict in USABLE["VECTOR"]


@pytest.mark.parametrize(
    ("items", "seconds", "gap"),
    [
        (
            lambda c: [*c.items, window(175, -60, 175, "SAMPLED")],
            180,
            "MARKET_PATH_COVERAGE_PARTIAL",
        ),
        (lambda c: c.items, 180, "MARKET_PATH_COVERAGE_COVERAGE_UNKNOWN"),
        (lambda c: covered(c), 420, "MARKET_HISTORY_STALE"),
        (lambda c: covered(c), 420, "MARKET_PATH_HORIZON_LAG"),
    ],
)
def test_vector_refuses_an_insufficient_history(items, seconds, gap):
    finding = vector.assess(view(items(rising()), seconds))
    assert finding.verdict == "INSUFFICIENT_MARKET_HISTORY"
    assert gap in finding.data_gaps
    assert finding.detail["setup"] is None


def test_vector_names_every_failed_setup_rule():
    curve = Curve().read(5)
    for second in (20, 40, 60, 80, 100):
        curve.trade(second, "BUY", "B1", 50_000_000).read(second + 5)
    curve.trade(150, "SELL", "B1", 200_000_000).read(160)
    finding = vector.assess(view(covered(curve, 165), 170))
    assert finding.verdict == "NO_SETUP"
    assert {"SETUP_RISE_BELOW_MIN", "SETUP_FEW_BUYERS"} <= set(finding.reason_codes)


def _setup(seconds: float = 180) -> dict[str, Any]:
    setup = vector.assess(view(covered(rising()), seconds)).detail["setup"]
    assert setup is not None
    return setup


def test_pulse_triggers_only_on_a_later_state_above_the_level():
    curve = rising()
    setup = _setup()
    curve.trade(200, "BUY", "B7", 3_000_000_000).read(205)
    finding = pulse.assess(view(covered(curve, 210), 220), setup=setup)
    assert finding.verdict == "TRIGGERED"
    assert finding.detail["watch"]["crossed_at"] == b.at(200)
    assert "ANALYTICAL" in finding.detail["watch"]["label"]


def test_pulse_does_not_trigger_on_what_the_setup_already_saw():
    curve = rising()
    setup = _setup()
    curve.read(200)  # same state, confirmed later: not a new high
    finding = pulse.assess(view(covered(curve, 205), 210), setup=setup)
    assert finding.verdict == "NOT_TRIGGERED"
    assert finding.reason_codes == ("TRIGGER_CONDITION_NOT_MET",)


def test_pulse_ignores_a_state_known_only_after_its_instant():
    curve = rising()
    setup = _setup()
    curve.trade(200, "BUY", "B7", 3_000_000_000, known=260)
    finding = pulse.assess(view(covered(curve), 230), setup=setup)
    assert finding.verdict == "NOT_TRIGGERED"


def test_pulse_invalidation_expiry_and_staleness():
    setup = _setup()
    falling = rising()
    falling.trade(200, "SELL", "B1", 9_000_000_000).read(205)
    assert pulse.assess(view(covered(falling, 210), 220), setup=setup).reason_codes == (
        "SETUP_INVALIDATED",
    )
    quiet = rising().read(300).read(470)
    assert pulse.assess(view(covered(quiet, 175), 490), setup=setup).reason_codes == (
        "SETUP_EXPIRED",
    )
    late = rising()
    late.trade(200, "BUY", "B7", 3_000_000_000)
    assert pulse.assess(view(covered(late, 175), 330), setup=setup).reason_codes == (
        "TRIGGER_OBSERVATION_STALE",
    )


def test_pulse_refuses_a_setup_from_its_own_instant():
    setup = _setup()
    with pytest.raises(ValueError, match="before the instant"):
        pulse.assess(view(covered(rising()), 180), setup=setup)


# ---------------------------------------------------------------------- ATLAS


def test_atlas_reads_holders_as_a_series_without_changing_its_verdict():
    items = [
        b.curve(),
        b.holders(20, top10="0.20"),
        b.holders(80, top10="0.35", creator_among_top=True),
        b.holders(200, top10="0.33"),
    ]
    finding = atlas.assess(view(items, 210))
    timeline = finding.detail["holder_timeline"]
    assert timeline["reads"] == 3
    assert timeline["largest_step_rise"] == "0.15"
    assert timeline["creator_ever_among_top"] is True
    assert "HOLDER_CONCENTRATION_STEP_RISE_WATCH" in finding.reason_codes
    assert finding.verdict == "CLEAR"
    assert "not a SENTINEL approval" in finding.detail["clear_means"]


def test_atlas_never_infers_common_control_from_funding():
    def edge(target: str) -> dict[str, Any]:
        return {
            "source": "Funder",
            "target": target,
            "relation": "FUNDING_PROVEN",
            "amount_raw": "1",
            "occurred_at": b.at(-600),
            "known_at": b.at(-500),
            "finality": "finalized",
            "evidence_quality": "HIGH",
            "is_fixture": False,
        }

    def role(address: str) -> dict[str, Any]:
        return {
            "address": address,
            "role": "CURVE_CREATOR",
            "launch_mint": None,
            "observed_at": b.at(-400),
            "known_at": b.at(-400),
            "verification": None,
        }

    wallet = {
        "available": True,
        "schema_version": 4,
        "funding_edges": [edge("CreatorA"), edge("CreatorB")],
        "creator_roles": [role("CreatorA"), role("CreatorB")],
        "checkpoints": [],
    }
    launch = b.launch("f", observations=[b.claim(), b.curve(), b.mint(), b.finality()])
    bundle = b.bundle([launch], wallet=wallet)
    seen = Index(bundle).view(
        bundle.launches[0], b.T0 + timedelta(seconds=60), KnowledgeMode.STRICT
    )
    related = atlas.assess(seen).detail["relations"]
    assert related["common_control"] == "NOT_ESTABLISHED"
    assert all(item["status"] == "HYPOTHESIS" for item in related["hypotheses"])


# --------------------------------------------------------------------- ANCHOR


def test_anchor_checks_the_curve_model_against_the_trades_and_stays_unexecutable():
    finding = anchor.assess(view(covered(rising()), 180), triggered=False)
    analytical = finding.detail["analytical_assessment"]
    assert finding.verdict == "QUOTE_UNKNOWN"
    assert analytical["executable"] is False
    assert analytical["model_check"]["status"] == "CONSISTENT"
    assert "CURVE_MODEL_CONSISTENT_WITH_OBSERVED_TRADES" in finding.reason_codes
    assert "FEES" in analytical["unknown"]
    assert finding.detail["position_size"] is None
    row = analytical["reference_sizes"][0]
    assert Decimal(row["impact_vs_marginal"]) > 0
    assert Decimal(row["round_trip_loss_gross_of_fees"]) >= 0


def test_anchor_reports_trades_the_model_does_not_explain():
    curve = rising()
    odd = curve.items[1]
    assert odd["kind"] == "TRADE"
    odd["facts"]["virtual_quote_reserves"] = str(
        Decimal(odd["facts"]["virtual_quote_reserves"]) + 5_000_000_000
    )
    finding = anchor.assess(view(covered(curve), 180), triggered=False)
    assert finding.detail["analytical_assessment"]["model_check"]["status"] == "INCONSISTENT"
    assert "CURVE_MODEL_NOT_VALIDATED_FOR_CASE" in finding.data_gaps


def test_anchor_caps_a_buy_at_the_real_token_reserves():
    curve = Curve().read(5)
    curve.items[-1]["facts"]["real_token_reserves"] = "1000"
    finding = anchor.assess(view(curve.items, 30), triggered=False)
    assert finding.detail["analytical_assessment"]["reference_sizes"][0][
        "limited_by_real_token_reserves"
    ]
    assert "REFERENCE_SIZE_EXCEEDS_REAL_TOKEN_RESERVES" in finding.reason_codes


# ------------------------------------------------------------ FUSE conflicts


def _conflict(items: list[dict[str, Any]], seconds: float) -> dict[str, Any]:
    seen = view(items, seconds)
    found = {"ORBIT": orbit.assess(seen), "VECTOR": vector.assess(seen)}
    return consistency.check(found, seen.decision_at, seen)


def test_a_conflict_from_different_windows_is_classified_as_window_mismatch():
    # Net buying overall (the creation buy before the first read), but the
    # curve's own reads, inside the trade horizon, saw only selling.
    curve = Curve().trade(1, "BUY", "B1", 5_000_000_000).read(10)
    curve.trade(20, "SELL", "B2", 1_000_000_000).read(30)
    checked = _conflict([*curve.items, window(35, -60, 35)], 60)
    assert checked["conflicts"] == ["TRADE_FLOW_VS_CURVE_RESERVES"]
    (analysis,) = checked["conflict_analysis"]
    assert analysis["cause"] == "WINDOW_MISMATCH"
    assert "NOT_A_CAUSE" in analysis["reconciliation"]["price_normalization"]


def test_a_conflict_on_sampled_data_is_partial_coverage():
    curve = Curve().trade(1, "BUY", "B1", 5_000_000_000).read(10)
    curve.trade(20, "SELL", "B2", 1_000_000_000).read(30)
    checked = _conflict([*curve.items, window(35, -60, 35, "SAMPLED")], 60)
    assert [a["cause"] for a in checked["conflict_analysis"]] == ["PARTIAL_COVERAGE"]


def test_a_conflict_on_aligned_complete_data_is_genuine():
    curve = Curve().trade(1, "BUY", "B1", 5_000_000_000).read(10)
    first_real = curve.real
    curve.trade(20, "BUY", "B2", 1_000_000_000)
    curve.read(30)
    # A read whose reserves fell although the only trade between the reads bought.
    curve.items[-1]["facts"]["real_quote_reserves"] = str(first_real - 1_000_000_000)
    checked = _conflict([*curve.items, window(35, -60, 35)], 60)
    assert [a["cause"] for a in checked["conflict_analysis"]] == ["GENUINE_CONTRADICTION"]


# ------------------------------------------------------------------- pipeline


def test_analytical_evidence_never_changes_the_workflow_or_sentinel():
    curve = rising()
    curve.trade(200, "BUY", "B7", 3_000_000_000).read(205)
    rich = b.launch(
        "rich",
        observations=[
            b.claim(),
            b.mint(),
            b.finality(),
            b.score(),
            *curve.items,
            window(175, -60, 175),
            window(210, 175, 210),
        ],
    )
    plain = b.launch("rich", observations=[b.claim(), b.mint(), b.finality(), b.score(), b.curve()])
    config = ReplayConfig(
        evaluations=(timedelta(seconds=180), timedelta(seconds=220)),
        open_after=timedelta(seconds=60),
    )
    with_setup = run(b.bundle([rich]), config).records
    without = run(b.bundle([plain]), config).records
    agents = [r["agents"] for r in with_setup]
    assert agents[0]["VECTOR"]["verdict"] == "ANALYTICAL_SETUP"
    assert agents[1]["PULSE"]["verdict"] == "TRIGGERED"
    assert agents[1]["ANCHOR"]["in_workflow_path"] is True
    for left, right in zip(with_setup, without, strict=True):
        assert left["workflow"]["status"] == right["workflow"]["status"]
        assert left["commander"]["disposition"] == right["commander"]["disposition"]
        assert left["sentinel"]["outcome"] == right["sentinel"]["outcome"]
        assert left["sentinel"]["reason_codes"] == right["sentinel"]["reason_codes"]
        assert left["disposition"] == right["disposition"]
        assert left["execution"] == "NOT_FORWARDED"
        assert left["risk_request"]["trade_intent"] is None
    path = with_setup[1]["commander"]["analytical_path"]
    assert path["forwarded"] is False
    assert "ANALYTICAL_SETUP_NOT_FILED_USD_CONTRACT" in path["stopped_by"]
    fuse = agents[1]["FUSE"]["detail"]
    assert fuse["offline_annotation"] == "fuse-offline-provenance-v1"
    assert set(fuse["provenance"]) == {"ANCHOR", "ATLAS", "ORBIT", "PULSE", "SIGNAL", "VECTOR"}
    counted = summary(with_setup)
    assert counted["vector_by_offset"]["180"] == {"ANALYTICAL_SETUP": 1}
    assert counted["pulse_reasons"]["TRIGGER_PRICE_GTE_ANALYTICAL"] == 1


def test_the_replay_stays_deterministic():
    curve = rising()
    launch = b.launch(
        "det", observations=[b.claim(), b.mint(), b.finality(), b.score(), *covered(curve)]
    )
    config = ReplayConfig(evaluations=(timedelta(seconds=120), timedelta(seconds=180)))
    first = run(b.bundle([launch]), config)
    second = run(b.bundle([launch]), config)
    assert first.decisions_digest == second.decisions_digest
