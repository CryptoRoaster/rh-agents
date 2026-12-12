"""Issue #114: the SELL block stays as it is; the diagnosis and the escalation are new.

The engine and the admission fallback still refuse a SELL on each of
HOLDERS_UNKNOWN, HOLDER_METRICS_UNKNOWN and TOKEN_UNKNOWN; the diagnosis only
classifies, and escalation never overrides.
"""

from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from src.core.models import RiskLimits, RiskOutcome, SafetyStatus, Side, TradingMode
from src.risk import exitblock
from src.risk.admission import ISSUE_114_REASONS, AdmissionRequest, admit
from src.risk.engine import evaluate


def _holding(intent, context):
    sell = intent.model_copy(update={"side": Side.SELL})
    return sell, context.model_copy(update={"position_quantity": intent.quantity})


@pytest.mark.parametrize("code", sorted(exitblock.ISSUE_114))
def test_the_engine_still_refuses_a_sale_on_each_issue_114_reason(
    intent, market, context, now, code
):
    sell, context = _holding(intent, context)
    holders, token = market.holders, market.token
    if code == "HOLDERS_UNKNOWN":
        market = market.model_copy(
            update={
                "holders": holders.model_copy(update={"concentration_check": SafetyStatus.UNKNOWN})
            }
        )
    elif code == "HOLDER_METRICS_UNKNOWN":
        market = market.model_copy(
            update={"holders": holders.model_copy(update={"holder_count": None})}
        )
    else:
        market = market.model_copy(
            update={"token": token.model_copy(update={"tradable": SafetyStatus.UNKNOWN})}
        )
    decision = evaluate(sell, market, context, RiskLimits(), now=now)
    assert decision.outcome == RiskOutcome.REJECT
    assert code in decision.reason_codes
    assert exitblock.classify(decision.reason_codes)["issue_114_reasons"] == [code]


def test_the_admission_fallback_still_refuses_a_sale_with_unknown_holders(now):
    admission = admit(
        AdmissionRequest(
            asset_id="asset",
            side=Side.SELL,
            mode=TradingMode.PAPER,
            detected_at=now - timedelta(seconds=10),
            decided_at=now,
            correlation_id=uuid4(),
        ),
        RiskLimits(),
        now=now,
    )
    assert admission.outcome == RiskOutcome.REJECT
    assert set(admission.issue_114_reasons) == set(ISSUE_114_REASONS)


def test_the_kill_switch_still_pauses_a_sale_first(intent, market, context, now):
    sell, context = _holding(intent, context)
    decision = evaluate(sell, market, context, RiskLimits(kill_switch=True), now=now)
    assert decision.outcome == RiskOutcome.PAUSE_SYSTEM


def test_the_labels_agree_with_the_admission_labels():
    assert set(exitblock.ISSUE_114) == set(ISSUE_114_REASONS)


def test_reasons_are_classified_entry_quality_or_sale_feasibility():
    holders_only = exitblock.classify(["HOLDERS_UNKNOWN", "HOLDER_METRICS_UNKNOWN"])
    assert holders_only["entry_quality_only"] and holders_only["only_issue_114"]
    token = exitblock.classify(["TOKEN_UNKNOWN"])
    assert token["reasons"][0]["class"] == "SALE_FEASIBILITY_DATA"
    assert not token["entry_quality_only"]
    mixed = exitblock.classify(["HOLDERS_UNKNOWN", "LIQUIDITY_UNKNOWN"])
    assert not mixed["only_issue_114"]
    assert mixed["reasons"][1]["class"] == "OTHER"
    assert all(item["resolved_by"] for item in holders_only["reasons"])
    assert mixed["policy"] == exitblock.POLICY_STATE


def _runs(now, blocked: list[bool], reasons=("HOLDERS_UNKNOWN",), spacing=60):
    return [
        exitblock.RunOutcome(
            run_at=now - timedelta(seconds=spacing * (len(blocked) - i)),
            blocked=flag,
            reasons=reasons if flag else (),
        )
        for i, flag in enumerate(blocked)
    ]


@pytest.mark.parametrize(
    "history,level",
    [
        ([False, False], "NONE"),
        ([True], "BLOCKED"),
        ([False, True, True, True], "WATCH"),
        ([True] * exitblock.CRITICAL_RUNS, "CRITICAL"),
    ],
)
def test_escalation_counts_consecutive_blocked_runs(now, history, level):
    result = exitblock.escalation(_runs(now, history, spacing=10), now=now)
    assert result["level"] == level
    assert result["automatic_override"] is False


def test_a_long_block_is_critical_and_names_the_operator_decision(now):
    result = exitblock.escalation(_runs(now, [True, True], spacing=400), now=now)
    assert result["level"] == "CRITICAL"
    assert result["operator_decision_required"] is True
    assert result["blocked_seconds"] >= exitblock.CRITICAL_AGE.total_seconds()


def test_a_successful_run_resets_the_streak(now):
    result = exitblock.escalation(_runs(now, [True] * 12 + [False]), now=now)
    assert result["level"] == "NONE"


def test_the_alternatives_are_listed_with_their_risks():
    ids = [item["id"] for item in exitblock.ALTERNATIVES]
    assert ids == ["A_KEEP", "B_SPLIT", "C_ESCALATE_THEN_DECIDE"]
    assert all(item["risk"] for item in exitblock.ALTERNATIVES)


def test_the_diagnosis_cannot_approve_anything():
    text = Path(exitblock.__file__).read_text()
    for forbidden in ("evaluate(", "RiskOutcome.APPROVE", "TradeIntent("):
        assert forbidden not in text
