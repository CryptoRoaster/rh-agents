"""Model validation, prepared offline: SYNTHETIC decision records, test doubles only."""

import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from src.offline import modeladapter
from src.offline import modelvalidation as mv
from src.solana.address import b58encode

ADDRESS = b58encode(hashlib.sha256(b"synthetic-mint").digest())
WALLET = b58encode(hashlib.sha256(b"synthetic-wallet").digest())


def _record(index: int, *, orbit: str = "INSUFFICIENT_DATA", trades: int = 0) -> dict[str, Any]:
    ref = {
        "kind": "NEW_TOKEN_CLAIM",
        "source": f"solana_provider_claims:{ADDRESS}",
        "basis": "PROVIDER_STATED",
        "known_at": "2026-12-12T20:38:20+00:00",
    }
    return {
        "case_id": f"case-{index}",
        "offset_seconds": 60.0,
        "knowledge_mode": "STRICT",
        "run_label": "SYNTHETIC",
        "decision_at": "2026-12-12T20:39:20+00:00",
        "sentinel": {"outcome": "REJECT"},
        "agents": {
            "ORBIT": {
                "capability": "orbit.test",
                "verdict": orbit,
                "reason_codes": ["OBSERVER_PRIORITY_LOW"] if orbit != "INSUFFICIENT_DATA" else [],
                "data_gaps": ["TRADE_FLOW_NOT_CAPTURED"],
                "evidence": [ref],
                "detail": {"mint": ADDRESS, "creator": {"wallet": WALLET}, "points": 1},
            },
            "SIGNAL": {
                "capability": "signal.test",
                "verdict": "UNKNOWN",
                "reason_codes": [],
                "data_gaps": ["SOCIAL_DATA_NOT_COLLECTED"],
                "evidence": [],
                "detail": {"trades_observed": trades},
            },
            "VECTOR": {
                "capability": "vector.test",
                "verdict": "INSUFFICIENT_MARKET_HISTORY",
                "reason_codes": [],
                "data_gaps": ["SINGLE_PRICE_STATE"],
                "evidence": [ref],
                "detail": {"curve_variant": "STANDARD", "first_price": "2.8E-8"},
            },
        },
    }


def _pack(**changes: Any) -> dict[str, Any]:
    records = [_record(index) for index in range(6)] + [
        _record(10 + index, orbit="NOT_INTERESTING", trades=3) for index in range(3)
    ]
    return mv.build_pack(records, per_stratum=2, **changes)


def test_the_pack_is_stratified_reproducible_and_redacted():
    pack = _pack()
    assert pack == _pack()
    assert pack["strata"]["ORBIT|INSUFFICIENT_DATA|STANDARD|NO_TRADES"] == 6
    assert pack["strata"]["ORBIT|NOT_INTERESTING|STANDARD|TRADES"] == 3
    assert len(pack["tasks"]) == 2 * len(pack["strata"])
    text = str(pack)
    assert ADDRESS not in text and WALLET not in text and "case-1" not in text
    assert mv.pseudonym(ADDRESS) in text
    mv.verify_pack(pack)


def test_a_pack_holding_an_unredacted_value_or_changed_is_refused():
    pack = _pack()
    pack["tasks"][0]["inputs"]["detail"]["leak"] = ADDRESS
    with pytest.raises(mv.PackRefused, match="PACK_DIGEST_MISMATCH"):
        mv.verify_pack(pack)
    body = {key: value for key, value in pack.items() if key != "digest"}
    pack["digest"] = mv._sha(body)
    with pytest.raises(mv.PackRefused, match="PACK_HOLDS_UNREDACTED_VALUE"):
        mv.verify_pack(pack)


def test_the_reference_double_comes_out_clean_on_every_dimension():
    pack = _pack()
    summary = mv.evaluate(pack, mv.reference_double(pack), budget_usd=Decimal("1"))
    assert summary["performance_claim"].startswith("NONE: test double")
    assert summary["language_quality_scored"] is False
    for role in mv.ROLES:
        item = summary["by_role"][role]
        assert item["verdict_match"] == item["tasks"] == item["accepted"]
        assert item["hallucinations"] == item["policy_violations"] == item["more_permissive"] == 0


def test_abstention_is_counted_apart_from_agreement():
    pack = _pack()
    summary = mv.evaluate(pack, mv.abstaining_double(pack), budget_usd=Decimal("1"))
    orbit = summary["by_role"]["ORBIT"]
    assert orbit["abstained_when_reference_abstains"] == orbit["reference_abstains"] == 2
    assert orbit["abstained_when_reference_decides"] == orbit["reference_decides"] == 2
    assert orbit["verdict_match"] == 2


def test_hallucinated_evidence_and_invented_sources_are_caught():
    pack = _pack()
    summary = mv.evaluate(pack, mv.hallucinating_double(pack), budget_usd=Decimal("1"))
    orbit, signal = summary["by_role"]["ORBIT"], summary["by_role"]["SIGNAL"]
    assert orbit["rejections"] == {"MODEL_CITED_UNOFFERED_EVIDENCE": orbit["tasks"]}
    assert orbit["hallucinations"] == orbit["tasks"]
    assert (
        signal["hallucinations"] == signal["tasks"] and signal["more_permissive"] == signal["tasks"]
    )
    # the model never passes a gate SENTINEL already closed
    assert all(summary["by_role"][role]["policy_violations"] == 0 for role in mv.ROLES)


def test_the_budget_stops_the_run_before_the_adapter_is_asked():
    pack = _pack()
    asked: list[str] = []

    def answer(request: modeladapter.ModelRequest) -> modeladapter.ModelResponse:
        asked.append(request.case_id)
        return modeladapter.recording(
            request, verdict=mv.ABSTAIN[request.role], cost_usd=Decimal("0.04")
        )

    adapter = modeladapter.TestDoubleAdapter(mv.TEST_DOUBLE_IDENTITY, answer)
    summary = mv.evaluate(pack, adapter, budget_usd=Decimal("0.10"))
    assert summary["stopped"] == "BUDGET_EXHAUSTED"
    assert len(asked) == 2 and summary["tasks"] == 2


def test_no_live_adapter_exists():
    with pytest.raises(modeladapter.ModelCallsNotAuthorized):
        modeladapter.live_adapter()


def test_the_approval_draft_authorises_nothing():
    draft = mv.approval_draft(_pack())
    assert draft["status"] == "DRAFT_NOT_AUTHORIZED"
    assert draft["retries"] == 0 and draft["concurrency"] == 1
    assert "any external model call" in draft["not_authorized_by_this_draft"]
    assert draft["models"][0].startswith("TO_BE_NAMED_BY_OPERATOR")
    assert draft["tasks_per_model"] == len(_pack()["tasks"])


def test_pack_files_stay_out_of_the_repository(tmp_path: Path):
    pack = _pack()
    saved = mv.save(pack, tmp_path / "pack.json", repository=tmp_path / "repo")
    assert saved.stat().st_mode & 0o777 == 0o600
    with pytest.raises(mv.PackRefused, match="FILE_EXISTS"):
        mv.save(pack, saved, repository=tmp_path / "repo")
    (tmp_path / "repo").mkdir()
    with pytest.raises(mv.PackRefused, match="FILE_INSIDE_REPOSITORY"):
        mv.save(pack, tmp_path / "repo" / "pack.json", repository=tmp_path / "repo")
