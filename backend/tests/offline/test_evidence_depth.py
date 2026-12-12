"""Evidence depth in the offline replay: point-in-time, no look-ahead, no forced positives.

SYNTHETIC bundles only (tests/offline/builder.py). Real-data figures come from
the protected replay runs, never from here.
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
from src.offline import analytical_request, consistency, evidence
from src.offline.findings import AgentFinding, EvidenceRef
from src.offline.pipeline import ReplayConfig, run, summary
from src.offline.pointintime import Index, KnowledgeMode
from tests.offline import builder as b


def curve_at(seconds: float, vq: str, vt: str, real: str, slot: int) -> dict[str, Any]:
    item = b.curve(seconds, quote=real)
    item["facts"].update(virtual_quote_reserves=vq, virtual_token_reserves=vt, slot=slot)
    return item


def trade(seconds: float, sig: str, side: str, trader: str, quote: str, **extra: Any):
    item = b.observation(
        "TRADE",
        seconds,
        status="confirmed",
        basis=extra.pop("basis", "MEASURED"),
        signature=sig,
        event_index=0,
        slot=int(seconds * 10),
        side=side,
        trader=trader,
        base_raw="1000",
        quote_raw=quote,
        payload_sha256=extra.pop("digest", "a" * 64),
    )
    return item


def coverage(seconds: float, start: float, end: float | None) -> dict[str, Any]:
    return b.observation(
        "TRADE_COVERAGE",
        seconds,
        status="COVERED",
        start=b.at(start),
        end=None if end is None else b.at(end),
    )


def view_of(launch: dict[str, Any], seconds: float, *, wallet=None, mode=KnowledgeMode.STRICT):
    bundle = b.bundle([launch], wallet=wallet)
    return Index(bundle).view(bundle.launches[0], b.T0 + timedelta(seconds=seconds), mode)


PATH = [
    curve_at(16, "30000000000", "1073000000000000", "1000000000", 1),
    curve_at(76, "33000000000", "975000000000000", "4000000000", 2),
    curve_at(136, "40000000000", "805000000000000", "11000000000", 3),
    curve_at(400, "20000000000", "1600000000000000", "100", 4),  # known only later
]


def test_the_price_path_uses_only_reads_known_by_the_instant():
    launch = b.launch("p", observations=[b.claim(), *PATH, b.mint(), b.finality(), b.score()])
    early = evidence.curve_path(view_of(launch, 140))
    assert early["points"] == 3
    assert Decimal(early["price_change"]) > 0
    assert early["acceleration"] == "ACCELERATING"
    assert early["net_quote_inflow_sol"] == "10"
    assert "DERIVED_FROM_RESERVES" in early["net_inflow_basis"]
    # The later collapse exists in the bundle but cannot reach the earlier instant.
    late = evidence.curve_path(view_of(launch, 500))
    assert late["points"] == 4 and Decimal(late["max_drawdown"]) < Decimal("-0.5")
    assert early == evidence.curve_path(view_of(launch, 140))


def test_one_read_is_a_point_not_a_path():
    launch = b.launch("one", observations=[b.claim(), PATH[0], b.mint(), b.finality()])
    result = evidence.curve_path(view_of(launch, 60))
    assert result["points"] == 1 and result["gaps"] == ["PRICE_PATH_SINGLE_POINT"]
    assert "price_change" not in result


def test_trade_flow_is_absent_when_not_captured_and_never_neutral():
    launch = b.launch("none")
    flow = evidence.trade_flow(view_of(launch, 60), creator="CreatorA")
    assert flow == {
        "rules": evidence.RULES_VERSION,
        "available": False,
        "gaps": ["TRADE_FLOW_NOT_CAPTURED"],
    }


def test_trade_flow_dedupes_prefers_confirmation_and_requires_recorded_coverage():
    trades = [
        trade(10, "s1", "BUY", "Whale", "8000000", basis="PROVIDER_STATED", digest="b" * 64),
        trade(12, "s1", "BUY", "Whale", "8000000"),
        trade(14, "s2", "BUY", "Small", "1000000"),
        trade(20, "s3", "SELL", "CreatorA", "2000000"),
        trade(300, "s4", "SELL", "Other", "9000000"),  # known later
    ]
    launch = b.launch("t", observations=[b.claim(), b.curve(), b.mint(), *trades])
    flow = evidence.trade_flow(view_of(launch, 60), creator="CreatorA")
    assert flow["trades"] == 3 and flow["buys"] == 2 and flow["sells"] == 1
    assert flow["inputs_by_basis"] == {"MEASURED": 3}
    assert flow["creator_sells"] == 1
    assert flow["complete"] is False
    assert "COVERAGE_NOT_RECORDED_FOR_CASE" in flow["incomplete_reasons"]
    covered = b.launch(
        "c", observations=[b.claim(), b.curve(), coverage(1, -1, None), *trades[1:3]]
    )
    assert evidence.trade_flow(view_of(covered, 60), creator=None)["complete"] is True


def test_a_coverage_gap_makes_the_flow_incomplete():
    gap = b.observation(
        "TRADE_COVERAGE_GAP", 30, status="DISCONNECTED", start=b.at(20), end=b.at(25)
    )
    launch = b.launch(
        "g", observations=[b.claim(), coverage(1, -1, None), gap, trade(10, "s", "BUY", "A", "1")]
    )
    flow = evidence.trade_flow(view_of(launch, 60), creator=None)
    assert flow["complete"] is False and "GAP_DISCONNECTED" in flow["incomplete_reasons"]


def test_holder_series_at_detection_change_and_late_first_read():
    early = b.holders(20, top10="0.20")
    later = b.holders(200, top10="0.33")
    launch = b.launch("h", observations=[b.claim(), b.curve(), early, later])
    series = evidence.holder_series(view_of(launch, 250))
    assert series["at_detection_top10_share"] == "0.20"
    assert series["top10_direction"] == "RISING" and series["top10_change"] == "0.13"
    late = b.launch("l", observations=[b.claim(), b.curve(), b.holders(310)])
    late_series = evidence.holder_series(view_of(late, 400))
    assert late_series["at_detection_top10_share"] is None
    assert "FIRST_READ_LATE" in late_series["gaps"]


def test_the_size_check_is_an_analytical_model_never_a_quote():
    launch = b.launch("s")
    check = evidence.size_check(view_of(launch, 60))
    assert check["model"] == "CONSTANT_PRODUCT_ON_VIRTUAL_RESERVES"
    assert "not a quote" in check["label"]
    impacts = [Decimal(row["price_impact"]) for row in check["reference_sizes"]]
    assert impacts == sorted(impacts) and all(item > 0 for item in impacts)
    assert {"FEES", "SLIPPAGE_BEYOND_CURVE"} <= set(check["unknown"])


WALLET = {
    "available": True,
    "schema_version": 3,
    "funding_edges": [
        {
            "source": "FunderF",
            "target": "CreatorA",
            "relation": "SOL_TRANSFER",
            "amount_raw": "1",
            "occurred_at": b.at(-500),
            "known_at": b.at(-400),
            "finality": "finalized",
            "evidence_quality": "HIGH",
            "is_fixture": False,
        },
        {
            "source": "RootR",
            "target": "FunderF",
            "relation": "FUNDING_PROVEN",
            "amount_raw": "1",
            "occurred_at": b.at(-900),
            "known_at": b.at(900),  # learned only after the decision
            "finality": "finalized",
            "evidence_quality": "HIGH",
            "is_fixture": False,
        },
    ],
    "creator_roles": [],
    "checkpoints": [
        {
            "address": "CreatorA",
            "coverage": "HISTORY_PARTIAL",
            "known_at": b.at(-10),
            "reached_start": False,
            "is_fixture": False,
        }
    ],
}


def test_indirect_funders_respect_the_knowledge_mode_and_coverage_is_stated():
    launch = b.launch("w")
    strict = evidence.creator_links(view_of(launch, 60, wallet=WALLET))
    assert [item["funder"] for item in strict["direct_funders"]] == ["FunderF"]
    assert strict["indirect_funders"] == []  # known only at +900 s
    assert strict["coverage"] == "PARTIAL" and strict["complete_history_claimed"] is False
    rebuilt = evidence.creator_links(
        view_of(launch, 60, wallet=WALLET, mode=KnowledgeMode.ONCHAIN_RECONSTRUCTED)
    )
    assert rebuilt["indirect_funders"] == [
        {"funder": "RootR", "via": "FunderF", "status": "EVIDENCED"}
    ]


# -- the agents: richer evidence, unchanged verdict rules -----------------------------------


def test_new_evidence_never_turns_a_verdict_positive():
    plain = b.launch("v", observations=[b.claim(), b.curve(), b.mint(), b.finality(), b.score()])
    rich = b.launch(
        "v",
        observations=[
            b.claim(),
            *PATH[:3],
            b.mint(),
            b.finality(),
            b.score(),
            coverage(1, -1, None),
            trade(10, "s1", "BUY", "A", "9000000"),
            b.holders(20),
        ],
    )
    for role, assess in (
        ("ORBIT", orbit.assess),
        ("SIGNAL", signal.assess),
        ("VECTOR", vector.assess),
    ):
        assert assess(view_of(plain, 140)).verdict == assess(view_of(rich, 140)).verdict, role
    assert vector.assess(view_of(rich, 140)).detail["setup_proposed"] is False
    assert pulse.assess(view_of(rich, 140), setup_available=False).verdict == "NOT_TRIGGERED"
    assert anchor.assess(view_of(rich, 140), triggered=False).verdict == "QUOTE_UNKNOWN"
    assert signal.assess(view_of(rich, 140)).verdict == "UNKNOWN"


def test_orbit_reports_trade_flow_and_curve_flow_as_reasons():
    launch = b.launch(
        "o",
        observations=[
            b.claim(),
            *PATH[:3],
            b.finality(),
            b.score(priority="HIGH"),
            coverage(1, -1, None),
            trade(10, "s1", "SELL", "CreatorA", "9000000"),
        ],
    )
    finding = orbit.assess(view_of(launch, 140))
    assert finding.verdict == "INTERESTING"  # the score rule, unchanged
    assert {"TRADE_FLOW_NET_SELLING", "TRADE_FLOW_CREATOR_SOLD", "CURVE_NET_INFLOW"} <= set(
        finding.reason_codes
    )
    checked = consistency.check({"ORBIT": finding}, view_of(launch, 140).decision_at)
    assert checked["conflicts"] == ["TRADE_FLOW_VS_CURVE_RESERVES"]


def test_atlas_adds_watch_codes_without_changing_domain_verdicts():
    rising = b.launch(
        "a",
        observations=[
            b.claim(),
            b.curve(),
            b.mint(),
            b.finality(),
            b.holders(20, top10="0.10"),
            b.holders(200, top10="0.25"),
        ],
    )
    finding = atlas.assess(view_of(rising, 250))
    assert "HOLDER_CONCENTRATION_RISING_WATCH" in finding.reason_codes
    assert finding.detail["holder_integrity"] == "PASS"
    assert finding.detail["holder_series"]["top10_direction"] == "RISING"


def test_the_rug_v2_and_holder_rules_match_the_solana_side():
    from src.solana.evidence import holders, rugdepth

    assert evidence.DETECTION_READ_WITHIN == holders.DETECTION_READ_WITHIN
    assert evidence.TREND_THRESHOLD == holders.TREND_THRESHOLD
    assert atlas.TOP10_RISE_WATCH == rugdepth.THRESHOLDS["top10_rise_watch"]
    assert Decimal(atlas.CREATOR_SELL_REVIEW) == rugdepth.THRESHOLDS["creator_sell_review"]


# -- look-ahead and the record -------------------------------------------------------------


def test_a_finding_citing_later_evidence_stops_the_replay():
    view = view_of(b.launch("x"), 60)
    forged = AgentFinding(
        role="ORBIT",
        capability="test",
        verdict="INSUFFICIENT_DATA",
        evidence=(
            EvidenceRef(
                kind="HOLDER_READ",
                source="synthetic",
                basis="MEASURED",
                known_at=view.decision_at + timedelta(seconds=1),
            ),
        ),
        in_workflow_path=True,
    )
    with pytest.raises(consistency.LookAheadError):
        consistency.check({"ORBIT": forged}, view.decision_at)


def test_later_observations_cannot_change_an_earlier_decision():
    base = [b.claim(), *PATH[:2], b.mint(), b.finality(), b.score()]
    later = [
        PATH[3],
        b.holders(500, top10="0.90"),
        trade(600, "late", "SELL", "CreatorA", "1"),
        coverage(601, -1, None),
    ]
    config = ReplayConfig(evaluations=(timedelta(seconds=60), timedelta(seconds=120)))
    one = run(b.bundle([b.launch("k", observations=base)]), config).records
    two = run(b.bundle([b.launch("k", observations=base + later)]), config).records
    for first, second in zip(one, two, strict=True):
        for key in ("agents", "sentinel", "risk_request", "consistency", "disposition"):
            assert first[key] == second[key], key


def test_every_record_carries_a_complete_never_executable_risk_request():
    result = run(
        b.bundle(
            [
                b.launch(
                    "r",
                    observations=[
                        b.claim(),
                        *PATH[:3],
                        b.mint(),
                        b.finality(),
                        b.score(),
                        b.holders(30),
                    ],
                )
            ]
        )
    )
    records = [record for record in result.records if "risk_request" in record]
    assert records
    for record in records:
        request = record["risk_request"]
        assert request["executable"] is False
        assert request["trade_intent"] is None and request["order"] is None
        assert set(request["fields"]) == set(analytical_request.FIELDS)
        assert request["missing_reason_codes"] == [
            analytical_request.FIELDS[name] for name in request["missing"]
        ]
        assert 0 <= request["completeness"] < 1
        assert record["sentinel"]["outcome"] != "APPROVE"
        assert record["execution"] == "NOT_FORWARDED"
        assert record["consistency"]["lookahead_violations"] == 0
    counts = summary(result.records)
    assert counts["executions_forwarded"] == 0
    assert set(counts["evidence_depth"]) >= {"curve_points", "trade_flow", "size_check"}


def test_additional_offsets_are_point_in_time_and_ascending():
    config = ReplayConfig(
        evaluations=tuple(timedelta(seconds=s) for s in (60, 120, 240, 360, 600, 900))
    )
    result = run(
        b.bundle(
            [b.launch("o", observations=[b.claim(), *PATH, b.mint(), b.finality(), b.score()])]
        ),
        config,
    )
    points = [
        record["agents"]["VECTOR"]["detail"]["price_path"]["points"]
        for record in result.records
        if "agents" in record
    ]
    assert points == sorted(points) and points[0] < points[-1]
