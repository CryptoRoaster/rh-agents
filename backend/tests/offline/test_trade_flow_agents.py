"""RH-TRADE-FLOW-RECOVERY-01: does captured trade flow reach the agents?

SYNTHETIC bundles only (tests/offline/builder.py, the constant-product curve of
test_evidence_gaps). PILOT03's followed launches mostly held one trade, the
creator's first buy, on partial coverage. These tests pin that market trades
reach ORBIT, SIGNAL, VECTOR, PULSE, ANCHOR and FUSE, that partial coverage
stays partial everywhere (no requirement is relaxed), that a creator-only
sample on partial coverage is no claim that nobody else traded, and that
SENTINEL, the workflow and the execution field do not move.
"""

from datetime import timedelta
from typing import Any

import pytest

from src.offline import analysis, market
from src.offline.pipeline import ReplayConfig, run
from tests.offline import builder as b
from tests.offline.test_evidence_gaps import Curve, view, window

CREATOR = "CreatorA"  # the claim's creator (builder.claim)
ROLES = ("ORBIT", "SIGNAL", "VECTOR", "PULSE", "ANCHOR", "FUSE")


def creator_only() -> Curve:
    return Curve().trade(2, "BUY", CREATOR, 1_000_000_000).read(10)


def market_flow(*, mayhem: bool | None = None) -> Curve:
    """Creator's first buy, then market buys and sells; `mayhem` marks our curve
    reads' variant (None: not read, as before v2 reads carried it)."""
    curve = Curve().trade(2, "BUY", CREATOR, 1_000_000_000).read(10)
    for second, side, trader in (
        (20, "BUY", "B1"),
        (40, "BUY", "B2"),
        (55, "SELL", "B1"),
        (70, "BUY", "B3"),
        (100, "BUY", "B4"),
        (130, "BUY", "B5"),
        (150, "SELL", "B2"),
    ):
        curve.trade(second, side, trader, 1_500_000_000 if side == "BUY" else 500_000_000)
        curve.read(second + 5)
    if mayhem is not None:
        for item in curve.items:
            if item["kind"] == "CURVE_READ":
                item["facts"]["is_mayhem_mode"] = mayhem
    return curve


def test_a_creator_only_sample_on_partial_coverage_claims_nothing_about_others():
    partial = analysis.signal(view([*creator_only().items, window(60, -60, 60, "SAMPLED")], 120))
    assert partial["status"] == "ABSTAINED"
    assert partial["judgement"] == "CREATOR_ONLY_SEEN_COVERAGE_PARTIAL"
    complete = analysis.signal(view([*creator_only().items, window(60, -60, 60)], 120))
    assert (complete["status"], complete["judgement"]) == ("ASSESSED", "CREATOR_ONLY_ACTIVITY")
    assert complete["basis"] == "TOTAL"
    # ORBIT already required complete coverage for the same reading.
    orbit = analysis.orbit(view([*creator_only().items, window(60, -60, 60, "SAMPLED")], 120))
    assert orbit["judgement"] != "CREATOR_ONLY_ACTIVITY"


def test_market_trades_are_read_as_market_activity_on_either_coverage():
    for status in ("COVERED", "SAMPLED"):
        found = analysis.signal(view([*market_flow().items, window(170, -60, 170, status)], 200))
        assert found["status"] == "ASSESSED"
        assert found["judgement"] not in {"CREATOR_ONLY_ACTIVITY", "TRADE_FLOW_NOT_CAPTURED"}
        assert found["basis"] == ("TOTAL" if status == "COVERED" else "LOWER_BOUND")
        assert found["facts"]["non_creator_trades"] == 7


def _records(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    launch = b.launch("tf", observations=[b.claim(), b.mint(), b.finality(), b.score(), *items])
    config = ReplayConfig(
        evaluations=(timedelta(seconds=180), timedelta(seconds=200)),
        open_after=timedelta(seconds=60),
    )
    return run(b.bundle([launch]), config).records


@pytest.mark.parametrize("mayhem", [False, True])
def test_market_trade_flow_reaches_every_flow_role_and_never_the_execution(mayhem):
    # ORBIT counts flow as complete only when recorded coverage reaches the
    # instant itself: one contiguous run of windows ending at each decision.
    flow = market_flow(mayhem=mayhem).items
    complete = _records([*flow, window(180, -60, 180), window(200, -60, 200)])
    nothing = _records([b.curve(16)])
    for record in complete:
        agents, roles = record["agents"], record["analysis"]["roles"]
        assert set(ROLES) <= set(agents)
        assert not {"TRADE_FLOW_NOT_CAPTURED", "TRADE_FLOW_INCOMPLETE"} & set(
            agents["ORBIT"]["data_gaps"]
        )
        assert roles["ORBIT"]["status"] == "ASSESSED"
        assert agents["SIGNAL"]["detail"]["trades_observed"] == 8
        assert "ONCHAIN_TRADE_FLOW_NOT_OBSERVED" not in agents["SIGNAL"]["data_gaps"]
        assert roles["SIGNAL"]["judgement"] not in {
            "CREATOR_ONLY_ACTIVITY",
            "TRADE_FLOW_NOT_CAPTURED",
        }
        vector_gaps = set(agents["VECTOR"]["data_gaps"])
        assert (
            not {"MARKET_PATH_COVERAGE_NOT_CAPTURED", "MARKET_PATH_COVERAGE_PARTIAL"} & vector_gaps
        )
        assert "NO_TRADES_OBSERVED" not in vector_gaps
        assert "NO_MARKET_OBSERVATION" not in agents["PULSE"]["data_gaps"]
        assert roles["ANCHOR"]["status"] == "ASSESSED"
        provenance = agents["FUSE"]["detail"]["provenance"]
        assert {"ORBIT", "SIGNAL", "VECTOR", "PULSE", "ANCHOR"} <= set(provenance)
        # Analytical only: SENTINEL, the workflow and the execution never move.
        assert record["execution"] == "NOT_FORWARDED"
        assert record["risk_request"]["trade_intent"] is None
    for with_flow, without in zip(complete, nothing, strict=True):
        assert with_flow["sentinel"]["outcome"] == without["sentinel"]["outcome"]
        assert with_flow["sentinel"]["reason_codes"] == without["sentinel"]["reason_codes"]
        assert with_flow["workflow"]["status"] == without["workflow"]["status"]
        assert with_flow["disposition"] == without["disposition"]


def test_partial_trade_flow_stays_partial_for_every_role():
    partial = _records([*market_flow().items, window(170, -60, 170, "UNSUPPORTED_VERSION")])
    for record in partial:
        agents = record["agents"]
        assert "TRADE_FLOW_INCOMPLETE" in agents["ORBIT"]["data_gaps"]
        assert "ONCHAIN_TRADE_FLOW_INCOMPLETE" in agents["SIGNAL"]["data_gaps"]
        assert "MARKET_PATH_COVERAGE_PARTIAL" in agents["VECTOR"]["data_gaps"]
        assert agents["VECTOR"]["verdict"] != "ANALYTICAL_SETUP"  # VECTOR needs COMPLETE / NET
        assert record["execution"] == "NOT_FORWARDED"
    cover = market.coverage(
        view([*market_flow().items, window(170, -60, 170, "UNSUPPORTED_VERSION")], 200)
    )
    assert cover["status"] == market.FLOW_PARTIAL
    assert "lower bounds" in cover["counts_are"]
