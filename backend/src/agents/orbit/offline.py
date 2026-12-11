"""ORBIT offline: a traceable candidate assessment from recorded discovery evidence.

Live, ORBIT asks a reasoning model to classify a candidate. Offline there is no
model, so this capability does not imitate one: it reads the observer's own
deterministic discovery score (`solana_launch_scores`, recorded with its rules
version at `scored_at`) and the provider's creation claim, both as known at the
decision instant, and maps them to ORBIT's classification vocabulary by fixed
rules (`RULES`). Every reason names its source. A candidate without a score
known by the instant is INSUFFICIENT_DATA, never "not interesting".
"""

from decimal import Decimal, InvalidOperation
from typing import Final

from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "orbit.solana-candidate-offline-v1"
RULES: Final = {
    "INTERESTING": "observer priority HIGH or MEDIUM",
    "NOT_INTERESTING": "observer priority LOW",
    "INSUFFICIENT_DATA": "no score known by the instant, UNSCORED, or no creation claim",
    "strength": "coverage < 0.50 WEAK, < 0.75 MODERATE, otherwise STRONG",
}


def _decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value)) if value is not None else None
    except InvalidOperation:
        return None


def _strength(coverage: Decimal | None) -> str:
    if coverage is None or coverage < Decimal("0.50"):
        return "WEAK"
    return "MODERATE" if coverage < Decimal("0.75") else "STRONG"


def assess(view: CaseView) -> AgentFinding:
    claim = view.latest("NEW_TOKEN_CLAIM")
    score = view.latest("DISCOVERY_SCORE")
    finality = view.latest("FINALITY_CHECK")
    reasons: list[str] = []
    gaps: list[str] = []
    evidence = [ref(item) for item in (claim, score, finality) if item is not None]
    if view.launch.is_fixture:
        gaps.append("FIXTURE_LAUNCH")
    if claim is None:
        gaps.append("CREATION_CLAIM_NOT_KNOWN")
    if finality is None:
        gaps.append("CREATION_FINALITY_NOT_CHECKED")
    elif finality.status != "FINALIZED":
        gaps.append(f"CREATION_FINALITY_{finality.status}")
    if score is None:
        gaps.append("DISCOVERY_SCORE_NOT_YET_KNOWN")
        return AgentFinding(
            role="ORBIT",
            capability=CAPABILITY,
            verdict="INSUFFICIENT_DATA",
            data_gaps=tuple(gaps),
            evidence=tuple(evidence),
            in_workflow_path=True,
            model="NOT_RUN_OFFLINE",
        )
    priority = str(score.facts.get("priority") or "UNSCORED")
    coverage = _decimal(score.facts.get("coverage"))
    reasons.append(f"OBSERVER_PRIORITY_{priority}")
    for dimension, reason in sorted((score.facts.get("unknown_reasons") or {}).items()):
        gaps.append(f"SCORE_{dimension}_{reason}")
    if priority in {"HIGH", "MEDIUM"} and claim is not None and not view.launch.is_fixture:
        verdict = "INTERESTING"
    elif priority == "LOW" and claim is not None and not view.launch.is_fixture:
        verdict = "NOT_INTERESTING"
    else:
        verdict = "INSUFFICIENT_DATA"
    return AgentFinding(
        role="ORBIT",
        capability=CAPABILITY,
        verdict=verdict,
        reason_codes=tuple(reasons),
        data_gaps=tuple(gaps[:24]),
        evidence=tuple(evidence),
        in_workflow_path=True,
        model="NOT_RUN_OFFLINE",
        detail={
            "strength": _strength(coverage) if verdict != "INSUFFICIENT_DATA" else None,
            "score_rules": score.source,
            "score_total": score.facts.get("total"),
            "score_coverage": None if coverage is None else str(coverage),
            "score_age_seconds": round(view.age(score).total_seconds(), 3),
        },
    )
