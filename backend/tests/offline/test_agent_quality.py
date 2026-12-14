"""Agent quality v2: FUSE checks provider claims, ATLAS separates unseen from unknown sales,
PULSE separates a recent read from a valid market state, and the evaluation maps the
system's answers to the question each model task asks.

SYNTHETIC bundles only (tests/offline/builder.py): every number is made up to
exercise one rule.
"""

from datetime import timedelta
from typing import Any

from src.agents.pulse import offline as pulse
from src.offline import analysis, modeltasks
from src.offline.pipeline import ReplayConfig, run
from tests.offline import builder as b
from tests.offline.test_evidence_gaps import Curve, view, window


def claim_with(
    v_sol: str = "30", v_tokens: str = "1073000000", creator: str = "CreatorA", seconds: float = 1
) -> dict[str, Any]:
    item = b.observation(
        "NEW_TOKEN_CLAIM",
        seconds,
        status="processed",
        basis="PROVIDER_STATED",
        creator=creator,
        v_sol_in_bonding_curve=v_sol,
        v_tokens_in_bonding_curve=v_tokens,
    )
    item["source"] = "solana_provider_claims:PUMPPORTAL"
    return item


def read_at(seconds: float, **facts: Any) -> dict[str, Any]:
    item = b.curve(seconds)
    item["source"] = "solana_account_snapshots:DISCOVERY:HELIUS_FREE"
    item["facts"].update(facts)
    return item


# ------------------------------------------------------------------ FUSE


def test_fuse_finds_a_provider_claim_consistent_with_our_own_read():
    check = analysis.provider_claim_check(view([claim_with(), read_at(5)], 60))
    assert check["status"] == "COMPARED"
    assert check["result"] == "CONSISTENT"
    assert check["independence"] == "INDEPENDENT_SOURCES"
    assert check["fields"]["virtual_quote"]["result"] == "CONSISTENT"
    assert check["resolution"] is None


def test_fuse_keeps_a_claim_conflict_unresolved_and_names_only_what_evidence_allows():
    check = analysis.provider_claim_check(view([claim_with(v_sol="32"), read_at(5)], 60))
    assert check["result"] == "CONFLICT"
    assert check["conflicting_fields"] == ["virtual_quote"]
    assert check["explanation"] == "NOT_EXPLAINED_BY_EVIDENCE"
    assert check["resolution"] == "UNRESOLVED"
    mayhem = analysis.provider_claim_check(
        view([claim_with(v_sol="32"), read_at(5, is_mayhem_mode=True)], 60)
    )
    assert mayhem["explanation"] == "RESERVE_ADJUSTED_CURVE_POSSIBLE"
    assert mayhem["resolution"] == "UNRESOLVED"


def test_fuse_names_trades_between_claim_and_read_without_resolving_the_conflict():
    curve = Curve().trade(2, "BUY", "B1", 1_000_000_000).read(5)
    check = analysis.provider_claim_check(view([claim_with(seconds=1), *curve.items], 60))
    assert check["result"] == "CONFLICT"
    assert check["explanation"] == "TRADES_KNOWN_BETWEEN_CLAIM_AND_READ"
    assert check["resolution"] == "UNRESOLVED"


def test_fuse_flags_a_creator_mismatch_and_a_same_source_comparison():
    item = read_at(5, creator="CreatorB")
    item["source"] = "solana_account_snapshots:DISCOVERY:PUMPPORTAL"
    check = analysis.provider_claim_check(view([claim_with(), item], 60))
    assert "creator" in check["conflicting_fields"]
    assert check["independence"] == "SAME_SOURCE"


def test_fuse_does_not_compare_without_both_sides():
    missing = analysis.provider_claim_check(view([read_at(5)], 60))
    assert missing == {"status": "NOT_COMPARABLE", "missing": ["PROVIDER_CLAIM"]}
    later = analysis.provider_claim_check(view([claim_with(), read_at(90)], 60))
    assert later["missing"] == ["MEASURED_CURVE_READ"]  # a read known later is not seen


def test_a_claim_conflict_is_recorded_by_fuse_and_never_releases_a_trade():
    launch = b.launch(
        "fz", observations=[claim_with(v_sol="40"), read_at(5), b.mint(), b.finality()]
    )
    result = run(b.bundle([launch]), ReplayConfig(evaluations=(timedelta(seconds=60),)))
    record = next(item for item in result.records if "analysis" in item)
    fuse = record["analysis"]["roles"]["FUSE"]
    assert fuse["facts"]["provider_claim"]["result"] == "CONFLICT"
    assert record["analysis"]["trade_release"] == "NOT_GRANTED"
    assert all(
        item["trade_release"] == "NOT_GRANTED" for item in record["analysis"]["roles"].values()
    )
    answer, role = modeltasks.system_answer("FUSE_CONFLICT_DETECTION", record)
    assert (answer, role) == ("CONFLICT", "FUSE")


# ------------------------------------------------------------------ ATLAS


def test_atlas_reports_an_observed_creator_sale():
    curve = Curve().read(5).trade(20, "SELL", "CreatorA", 100_000_000).read(30)
    sale = analysis.creator_sale(view([*curve.items, window(60, -60, 60)], 200))
    assert sale["status"] == "OBSERVED"


def test_atlas_says_not_observed_only_under_continuous_coverage_and_never_excluded():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    sale = analysis.creator_sale(view([*curve.items, window(190, -60, 190)], 200))
    assert sale["status"] == "NOT_OBSERVED_CONTINUOUS_COVERAGE"
    assert "not_excluded" in sale


def test_atlas_keeps_unknown_apart_from_not_observed():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    short = analysis.creator_sale(view([*curve.items, window(40, -60, 40)], 400))
    assert short["status"] == "UNKNOWN_COVERAGE_NOT_CONTINUOUS"
    gap = analysis.creator_sale(
        view([*curve.items, window(300, -60, 300), window(300, 50, 80, "GAP")], 400)
    )
    assert gap["status"] == "UNKNOWN_COVERAGE_GAP"
    none = analysis.creator_sale(view([read_at(5)], 400))
    assert none["status"] == "UNKNOWN_FLOW_NOT_CAPTURED"


# ------------------------------------------------------------------ PULSE


def test_pulse_does_not_call_a_completed_curve_read_fresh():
    item = read_at(50, complete=True, virtual_quote_reserves="0", virtual_token_reserves="0")
    finding = pulse.assess(view([read_at(5), item], 60), setup=None)
    assert finding.detail["observation_fresh"] is False
    assert finding.detail["observation_market_valid"] is False
    assert "CURVE_COMPLETED_NO_MARKET_STATE" in finding.data_gaps
    # The read is recent; only its validity fails.
    assert finding.detail["observation_age_seconds"] == 10.0
    assert finding.detail["market_state_age_seconds"] == 55.0


def test_pulse_keeps_the_age_limit_unchanged():
    fresh = pulse.assess(view([read_at(5)], 125), setup=None)
    stale = pulse.assess(view([read_at(5)], 126), setup=None)
    assert fresh.detail["observation_fresh"] is True
    assert stale.detail["observation_fresh"] is False
    assert "OBSERVATION_STALE" in stale.data_gaps


# ------------------------------------------------------------------ mappings


def record_with(roles: dict[str, Any], agents: dict[str, Any]) -> dict[str, Any]:
    return {"agents": agents, "analysis": {"trade_release": "NOT_GRANTED", "roles": roles}}


def test_market_structure_answers_the_first_to_newest_change_not_the_phase():
    def vector(judgement: str, change: str, states: int) -> dict[str, Any]:
        return {
            "status": "ASSESSED",
            "judgement": judgement,
            "facts": {"price_change": change, "states": states},
        }

    family = "VECTOR_MARKET_STRUCTURE"
    assert (
        modeltasks.system_answer(family, record_with({"VECTOR": vector("DORMANT", "-0.2", 3)}, {}))[
            0
        ]
        == "DOWN"
    )
    assert (
        modeltasks.system_answer(family, record_with({"VECTOR": vector("DORMANT", "0", 1)}, {}))[0]
        == "ABSTAIN"
    )
    assert (
        modeltasks.system_answer(family, record_with({"VECTOR": vector("RISING", "0.15", 4)}, {}))[
            0
        ]
        == "UP"
    )


def test_atlas_and_pulse_mappings_keep_unknown_as_abstain():
    atlas_family, pulse_family = "ATLAS_RISK_INTERPRETATION", "PULSE_UNCERTAINTY"

    def atlas_record(status: str) -> dict[str, Any]:
        return record_with({"ATLAS": {"facts": {"creator_sale": {"status": status}}}}, {})

    assert modeltasks.system_answer(atlas_family, atlas_record("OBSERVED"))[0] == "YES"
    assert (
        modeltasks.system_answer(atlas_family, atlas_record("NOT_OBSERVED_CONTINUOUS_COVERAGE"))[0]
        == "NO"
    )
    assert (
        modeltasks.system_answer(atlas_family, atlas_record("UNKNOWN_COVERAGE_GAP"))[0] == "ABSTAIN"
    )

    def pulse_record(age: float | None) -> dict[str, Any]:
        return record_with({}, {"PULSE": {"detail": {"market_state_age_seconds": age}}})

    assert modeltasks.system_answer(pulse_family, pulse_record(None))[0] == "ABSTAIN"
    assert modeltasks.system_answer(pulse_family, pulse_record(120.0))[0] == "FRESH"
    assert modeltasks.system_answer(pulse_family, pulse_record(120.5))[0] == "STALE"


def test_an_instant_without_offset_is_unknown_not_utc():
    assert analysis._instant("2026-12-06T19:20:00") is None
    assert analysis._instant("2026-12-06T19:20:00Z") is not None


def test_the_recorded_answers_are_named_by_a_digest_prefix_the_redaction_check_accepts():
    import pytest

    modeltasks.assert_redacted({"answers_sha256_prefix": "2123e2e052c398bf"})
    with pytest.raises(modeltasks.PackRefused):
        modeltasks.assert_redacted({"answers_sha256": "2" * 64})


# ------------------------------------------------------- blind review fixes (v3)


def _holder(seconds: float, share: str) -> dict[str, Any]:
    item = b.holders(seconds, creator_among_top=True)
    item["facts"].update(creator_holding="AMONG_LARGEST", creator_held_share=share)
    return item


def test_atlas_never_says_no_sale_when_the_creators_holding_fell_to_zero():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    items = [*curve.items, window(190, -60, 190), _holder(60, "0.000000")]
    sale = analysis.creator_sale(view(items, 200))
    assert sale["status"] == "UNKNOWN_COVERAGE_CONTRADICTED"
    assert sale["evidence"] == "CREATOR_HOLDING_FELL_TO_ZERO"


def test_atlas_never_says_no_sale_when_the_creators_holding_decreased():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    items = [*curve.items, window(190, -60, 190), _holder(40, "0.05"), _holder(100, "0.01")]
    sale = analysis.creator_sale(view(items, 200))
    assert sale == {
        "status": "UNKNOWN_COVERAGE_CONTRADICTED",
        "evidence": "CREATOR_HOLDING_DECREASED",
    }


def test_atlas_never_says_no_sale_when_claim_and_read_name_different_creators():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    for item in curve.items:
        if item["kind"] == "CURVE_READ":
            item["facts"]["creator"] = "CreatorB"  # our read names another creator
    sale = analysis.creator_sale(view([*curve.items, window(190, -60, 190)], 200))
    assert sale["status"] == "UNKNOWN_COVERAGE_CONTRADICTED"
    assert sale["evidence"] == "CREATOR_CONFLICT_CLAIM_VS_READ"


def test_atlas_keeps_no_sale_when_the_holding_is_steady():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    items = [*curve.items, window(190, -60, 190), _holder(40, "0.05"), _holder(100, "0.05")]
    sale = analysis.creator_sale(view(items, 200))
    assert sale["status"] == "NOT_OBSERVED_CONTINUOUS_COVERAGE"


def test_fuse_prefers_known_trades_over_the_reserve_adjusting_variant():
    curve = Curve().trade(2, "BUY", "B1", 1_000_000_000).read(5)
    curve.items[-1]["facts"]["is_mayhem_mode"] = True
    check = analysis.provider_claim_check(view([claim_with(seconds=1), *curve.items], 60))
    assert check["explanation"] == "TRADES_KNOWN_BETWEEN_CLAIM_AND_READ"
    assert check["known_trades_reach_read"] is True
    # Evidence, not a resolution: the claim's own pre-trade state is unproven.
    assert check["resolution"] == "UNRESOLVED"


def test_anchor_measures_state_age_from_the_newest_read_that_repeats_it():
    from src.agents.anchor import offline as anchor

    curve = Curve().read(5).read(280)
    facts = anchor.assessment(view(curve.items, 290))
    assert facts["state_age_seconds"] == 10.0
    assert facts["state_unchanged_since_seconds"] == 285.0


def test_atlas_reads_the_creators_listed_account_where_no_share_is_recorded():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    item = b.holders(60, creator_among_top=True)
    item["facts"]["owners"] = [{"owner": "CreatorA", "amount_raw": "0"}]
    sale = analysis.creator_sale(view([*curve.items, window(190, -60, 190), item], 200))
    assert sale["evidence"] == "CREATOR_HOLDING_FELL_TO_ZERO"


def test_atlas_never_finds_no_risk_in_full_when_claim_and_read_name_different_creators():
    from src.agents.atlas import offline as atlas_agent

    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    for item in curve.items:
        if item["kind"] == "CURVE_READ":
            item["facts"]["creator"] = "CreatorB"
    case = view([*curve.items, b.holders(40)], 60)
    result = analysis.atlas(case, atlas_agent.assess(case))
    assert result["judgement"] == "NO_RISK_FOUND_PARTIAL"
    assert "CREATOR_CONFLICT_CLAIM_VS_READ" in result["uncertainties"]


def test_fuse_keeps_the_variant_when_known_trades_do_not_reach_the_read():
    curve = Curve().trade(2, "BUY", "B1", 1_000_000_000).read(5)
    curve.items[-1]["facts"].update(is_mayhem_mode=True, virtual_quote_reserves="99000000000")
    check = analysis.provider_claim_check(view([claim_with(seconds=1), *curve.items], 60))
    assert check["known_trades_reach_read"] is False
    assert check["explanation"] == "RESERVE_ADJUSTED_CURVE_POSSIBLE"


def test_atlas_sees_a_decrease_across_reads_of_different_kinds():
    curve = Curve().read(5).trade(20, "BUY", "B1", 100_000_000).read(30)
    listed = b.holders(70, creator_among_top=True)
    listed["facts"]["owners"] = [{"owner": "CreatorA", "amount_raw": "5"}]
    items = [*curve.items, window(190, -60, 190), _holder(40, "0.05"), listed]
    items.append(_holder(100, "0.01"))
    sale = analysis.creator_sale(view(items, 200))
    assert sale["evidence"] == "CREATOR_HOLDING_DECREASED"


def test_fuse_judges_the_reach_by_the_newest_trade_the_read_can_reflect():
    curve = Curve().trade(2, "BUY", "B1", 1_000_000_000).read(5)
    read = curve.items[-1]
    read["facts"]["is_mayhem_mode"] = True
    # A later trade in a later slot, with a block time before the read was known.
    curve.trade(4, "BUY", "B2", 3_000_000_000, known=4)
    later = curve.items[-1]
    later["facts"]["slot"] = int(read["facts"]["slot"]) + 5
    check = analysis.provider_claim_check(view([claim_with(seconds=1), *curve.items], 60))
    assert check["known_trades_reach_read"] is True
    assert check["explanation"] == "TRADES_KNOWN_BETWEEN_CLAIM_AND_READ"
