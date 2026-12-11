"""The offline decision process end to end, on SYNTHETIC bundles (tests/offline/builder.py)."""

import copy
from datetime import timedelta
from typing import Any

import pytest

from src.offline import pipeline
from src.offline.contract import BundleRefused, parse
from src.offline.pipeline import ReplayConfig, run, summary
from src.offline.pointintime import KnowledgeMode
from tests.offline import builder as b


def _only(records: list[dict[str, Any]], offset: float) -> dict[str, Any]:
    found = [item for item in records if item["offset_seconds"] == offset]
    assert len(found) == 1
    return found[0]


def test_every_role_contributes_and_nothing_is_ever_forwarded() -> None:
    result = run(b.bundle([b.launch("a")]))
    assert len(result.records) == 2  # +60 s and +360 s
    for record in result.records:
        assert record["execution"] == "NOT_FORWARDED"
        assert set(record["agents"]) == {
            "ORBIT",
            "ATLAS",
            "SIGNAL",
            "VECTOR",
            "PULSE",
            "ANCHOR",
            "FUSE",
        }
        assert record["commander"]["reason_code"] == "OBSERVE_MODE"  # actual controls
        assert record["sentinel"]["outcome"] == "REJECT"
        assert "MODE_NOT_EXECUTABLE" in record["sentinel"]["reason_codes"]
        assert record["disposition"] != "APPROVED"
        assert record["commander"]["hypothetical_paper_reading"]["label"].startswith("HYPOTHETICAL")
    assert summary(result.records)["executions_forwarded"] == 0


def test_missing_holder_evidence_blocks_and_names_its_reason() -> None:
    record = _only(run(b.bundle([b.launch("a")])).records, 60)
    assert record["agents"]["ATLAS"]["verdict"] == "INSUFFICIENT_DATA"
    assert "HOLDERS_NOT_READ_YET" in record["agents"]["ATLAS"]["data_gaps"]
    assert record["workflow"]["status"] == "BLOCKED"
    assert record["disposition"] == "BLOCKED_INSUFFICIENT_EVIDENCE"
    assert (
        record["commander"]["hypothetical_paper_reading"]["reason_code"]
        == "SAFETY_EVIDENCE_BLOCKED"
    )


def test_a_holder_read_known_by_the_instant_clears_atlas_and_the_case_waits_for_a_setup() -> None:
    launch = b.launch(
        "a", observations=[b.claim(), b.curve(), b.mint(), b.finality(), b.score(), b.holders(310)]
    )
    records = run(b.bundle([launch])).records
    early, late = _only(records, 60), _only(records, 360)
    assert (
        early["agents"]["ATLAS"]["verdict"] == "INSUFFICIENT_DATA"
    )  # read at 310 s: not yet known
    assert late["agents"]["ATLAS"]["verdict"] == "CLEAR"
    assert late["workflow"]["status"] == "EVIDENCE_PENDING"
    assert late["disposition"] == "DEFERRED"
    assert late["primary_reason"] == "VECTOR_TRADE_SETUP_EVIDENCE_MISSING"
    assert late["agents"]["VECTOR"]["detail"]["setup_proposed"] is False
    assert late["agents"]["PULSE"]["in_workflow_path"] is False
    assert late["agents"]["ANCHOR"]["in_workflow_path"] is False


@pytest.mark.parametrize(
    ("mint", "code"),
    [
        (b.mint(mint_authority="Auth"), "MINT_AUTHORITY_PRESENT"),
        (b.mint(freeze_authority="Auth"), "FREEZE_AUTHORITY_PRESENT"),
        (b.mint(restrictive=("TransferHook",)), "RESTRICTIVE_EXTENSION_PRESENT"),
    ],
)
def test_a_live_authority_is_a_hard_rejection_whatever_else_looks_good(
    mint: dict[str, Any], code: str
) -> None:
    # Contradictory evidence: the observer ranks the launch high, ATLAS measures a violation.
    launch = b.launch(
        "a",
        observations=[
            b.claim(),
            b.curve(),
            mint,
            b.finality(),
            b.score(priority="HIGH", coverage="0.9"),
            b.holders(310),
        ],
    )
    for record in run(b.bundle([launch])).records:
        assert record["agents"]["ORBIT"]["verdict"] == "INTERESTING"
        assert record["agents"]["ATLAS"]["verdict"] == "BLOCKED"
        assert code in record["agents"]["ATLAS"]["reason_codes"]
        assert record["disposition"] == "REJECTED"
        assert record["primary_reason"] == code
        assert record["agents"]["FUSE"]["verdict"] == "BLOCKED"
        assert "TOKEN_FAIL" in record["sentinel"]["reason_codes"]


def test_an_unrecognised_extension_is_unknown_not_safe() -> None:
    launch = b.launch(
        "a",
        observations=[b.claim(), b.curve(), b.mint(unknown=("Mystery",)), b.finality(), b.score()],
    )
    record = _only(run(b.bundle([launch])).records, 60)
    assert record["agents"]["ATLAS"]["detail"]["contract_integrity"] == "UNKNOWN"
    assert "UNRECOGNISED_TOKEN_EXTENSION" in record["agents"]["ATLAS"]["data_gaps"]


def test_a_stale_mint_read_is_not_used() -> None:
    launch = b.launch("a", observations=[b.claim(), b.curve(), b.mint(1), b.finality(), b.score()])
    config = ReplayConfig(evaluations=(timedelta(seconds=60), timedelta(seconds=900)))
    late = _only(run(b.bundle([launch]), config).records, 900)
    assert late["agents"]["ATLAS"]["detail"]["contract_integrity"] == "UNKNOWN"
    assert "MINT_READ_STALE" in late["agents"]["ATLAS"]["data_gaps"]


def test_the_kill_switch_halts_every_case_through_commander_and_sentinel() -> None:
    launch = b.launch(
        "a", observations=[b.claim(), b.curve(), b.mint(), b.finality(), b.score(), b.holders(310)]
    )
    for record in run(b.bundle([launch]), ReplayConfig(kill_switch=True)).records:
        assert record["disposition"] == "HALTED_KILL_SWITCH"
        assert record["commander"]["reason_code"] == "SYSTEM_PAUSED"
        assert record["commander"]["hypothetical_paper_reading"]["reason_code"] == "SYSTEM_PAUSED"
        assert record["sentinel"]["outcome"] == "PAUSE_SYSTEM"
        assert record["sentinel"]["reason_codes"][0] == "KILL_SWITCH"


def test_intake_refuses_fixtures_and_late_candidates_with_the_live_gates() -> None:
    fixture = run(b.bundle([b.launch("f", is_fixture=True)])).records
    assert [item["primary_reason"] for item in fixture] == ["FIXTURE_MARKET"]
    assert fixture[0]["stage_reached"] == "INTAKE" and fixture[0]["sentinel"]["outcome"] == "REJECT"
    late = ReplayConfig(open_after=timedelta(minutes=6), evaluations=(timedelta(minutes=6),))
    assert [item["primary_reason"] for item in run(b.bundle([b.launch("a")]), late).records] == [
        "CANDIDATE_TOO_OLD"
    ]
    # The live intake policy does not enable Solana at all; the replay records that too.
    assert (
        run(b.bundle([b.launch("a")])).records[0]["intake"]["live_policy_refusal"]
        == "CHAIN_NOT_ENABLED"
    )


def test_missing_discovery_and_finality_are_gaps_not_guesses() -> None:
    launch = b.launch("a", observations=[b.claim(), b.curve()])
    record = _only(run(b.bundle([launch])).records, 60)
    assert record["agents"]["ORBIT"]["verdict"] == "INSUFFICIENT_DATA"
    assert {"DISCOVERY_SCORE_NOT_YET_KNOWN", "CREATION_FINALITY_NOT_CHECKED"} <= set(
        record["agents"]["ORBIT"]["data_gaps"]
    )
    assert "MINT_NOT_READ_YET" in record["agents"]["ATLAS"]["data_gaps"]
    assert record["agents"]["SIGNAL"]["verdict"] == "UNKNOWN"
    assert "SOCIAL_DATA_NOT_COLLECTED" in record["agents"]["SIGNAL"]["data_gaps"]


def test_the_same_bundle_gives_the_same_protocol() -> None:
    bundle = b.bundle([b.launch("a"), b.launch("b", detected=30)])
    assert run(bundle).decisions_digest == run(bundle).decisions_digest
    assert (
        run(bundle, ReplayConfig(kill_switch=True)).decisions_digest != run(bundle).decisions_digest
    )


def test_later_outcomes_cannot_change_a_decision() -> None:
    launch = b.launch("a")
    calm = b.bundle([launch], outcomes=[b.outcome(launch["launch_id"], 300, change="0.01")])
    crash = b.bundle([launch], outcomes=[b.outcome(launch["launch_id"], 300, change="-0.99")])
    assert run(calm).decisions_digest == run(crash).decisions_digest


def test_observations_known_after_the_instant_cannot_change_it() -> None:
    launch = b.launch(
        "a", observations=[b.claim(), b.curve(), b.mint(), b.finality(), b.score(), b.holders(310)]
    )
    truncated = copy.deepcopy(launch)
    truncated["observations"] = [
        item for item in launch["observations"] if item["known_at"] <= b.at(60)
    ]
    config = ReplayConfig(evaluations=(timedelta(seconds=60),))
    full = run(b.bundle([launch]), config).records[0]
    cut = run(b.bundle([truncated]), config).records[0]
    for key in ("agents", "evidence", "workflow", "commander", "sentinel", "disposition"):
        assert full[key] == cut[key]
    assert full["withheld_later_observations"] == {"HOLDER_READ": 1}
    assert cut["withheld_later_observations"] == {}


def test_funding_known_later_is_visible_only_when_reconstructing_the_chain() -> None:
    edge = {
        "source": "Funder",
        "target": "CreatorA",
        "relation": "FUNDING_PROVEN",
        "amount_raw": "1",
        "occurred_at": b.at(-86400),
        "known_at": b.at(86400),
        "finality": "FINALIZED",
        "evidence_quality": "HIGH",
        "is_fixture": False,
    }
    wallet = {
        "available": True,
        "schema_version": 4,
        "funding_edges": [edge],
        "creator_roles": [],
        "checkpoints": [],
    }
    bundle = b.bundle([b.launch("a")], wallet=wallet)
    strict = run(bundle).records[0]["agents"]["ATLAS"]["detail"]
    rebuilt = run(bundle, ReplayConfig(mode=KnowledgeMode.ONCHAIN_RECONSTRUCTED)).records[0][
        "agents"
    ]["ATLAS"]["detail"]
    assert strict["funding_edges_admitted"] == 0
    assert rebuilt["funding_edges_admitted"] == 1
    assert rebuilt["knowledge_mode"] == "ONCHAIN_RECONSTRUCTED"


def test_a_creators_earlier_launches_count_only_once_known() -> None:
    launches = [
        b.launch(name, detected=offset) for name, offset in (("a", 0), ("b", 100), ("c", 200))
    ]
    records = run(b.bundle(launches)).records
    third = [
        item
        for item in records
        if item["launch_id"] == launches[2]["launch_id"] and item["offset_seconds"] == 60
    ][0]
    assert third["agents"]["ATLAS"]["detail"]["prior_creator_launches"] == 2
    assert "SERIAL_CREATOR_WATCH" in third["agents"]["ATLAS"]["reason_codes"]
    first = [
        item
        for item in records
        if item["launch_id"] == launches[0]["launch_id"] and item["offset_seconds"] == 60
    ][0]
    assert first["agents"]["ATLAS"]["detail"]["prior_creator_launches"] == 0


def test_a_tampered_or_truncated_bundle_is_refused_whole() -> None:
    raw = b.raw([b.launch("a")])
    raw["launches"][0]["observations"].pop()
    with pytest.raises(BundleRefused, match="digest"):
        parse(raw)
    wrong = b.raw([b.launch("a")])
    wrong["format"] = "rh-solana-evidence-v0"
    with pytest.raises(BundleRefused, match="format"):
        parse(wrong)


def test_the_configuration_refuses_decisions_before_the_case_opens() -> None:
    with pytest.raises(ValueError):
        ReplayConfig(evaluations=(timedelta(seconds=30),))
    with pytest.raises(ValueError):
        ReplayConfig(evaluations=(timedelta(seconds=360), timedelta(seconds=60)))


def test_an_empty_bundle_is_an_empty_protocol() -> None:
    result = run(b.bundle([]))
    assert result.records == [] and result.log.entries == []
    assert summary(result.records)["decisions"] == 0


def test_the_offline_intake_policy_differs_from_live_only_in_the_chain() -> None:
    live, offline = pipeline.COMMANDER_CONTROL_V1, pipeline.COMMANDER_OFFLINE_REPLAY_V1
    assert offline.enabled_chains == frozenset({"solana"})
    assert (offline.max_candidate_age, offline.allow_fixtures, offline.case_lifetime) == (
        live.max_candidate_age,
        live.allow_fixtures,
        live.case_lifetime,
    )
    assert "solana" not in live.enabled_chains
