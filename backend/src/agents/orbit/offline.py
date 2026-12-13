"""ORBIT offline: a traceable candidate assessment from recorded discovery evidence.

Live, ORBIT asks a reasoning model to classify a candidate. Offline there is no
model, so this capability does not imitate one: it reads the observer's own
deterministic discovery score (`solana_launch_scores`, recorded with its rules
version at `scored_at`) and the provider's creation claim, both as known at the
decision instant, and maps them to ORBIT's classification vocabulary by fixed
rules (`RULES`). Every reason names its source. A candidate without a score
known by the instant is INSUFFICIENT_DATA, never "not interesting".

Since v2 the assessment also carries the candidate's trade flow as known at
the instant (`src.offline.evidence`): confirmed or stream-stated trades when
captured, otherwise the DERIVED net SOL flow into the curve between our own
reads. Flow is context with reason codes; it never changes the verdict rules,
so missing trades cannot make a candidate look better or worse.

Since v3 ORBIT scores that flow (`src.offline.flowscore`, rules
`orbit-flow-rules-v1`): seven components, each scored only when the trade
coverage at the instant supports it, a total only on complete coverage, and a
partial reading otherwise. The observer's priority still decides when it
exists. Without one, the flow reading may: SUPPORTIVE on a complete total
makes the candidate INTERESTING; ADVERSE, MIXED or NO_ORGANIC_ACTIVITY make it
NOT_INTERESTING; no reading leaves it INSUFFICIENT_DATA. Partial evidence can
only ever argue against a candidate, never for it. `verdict_basis` says which
rule decided.

Since v4 (`orbit-flow-rules-v2`) the price move is not scored on a curve that
moves its reserves beyond its trades, and a flow/price divergence on scored
components is named (`FLOW_PRICE_DIVERGENT`) as a question for FUSE, never a
verdict input.
"""

from decimal import Decimal, InvalidOperation
from typing import Any, Final

from src.offline import evidence as depth
from src.offline import flowscore
from src.offline.findings import AgentFinding, EvidenceRef, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "orbit.solana-candidate-offline-v4"
RULES: Final = {
    "INTERESTING": "observer priority HIGH or MEDIUM",
    "NOT_INTERESTING": "observer priority LOW",
    "INSUFFICIENT_DATA": "no score known by the instant, UNSCORED, or no creation claim",
    "strength": "coverage < 0.50 WEAK, < 0.75 MODERATE, otherwise STRONG",
    "flow": "without an observer priority: flow SUPPORTIVE (complete total) INTERESTING; "
    "ADVERSE, MIXED or NO_ORGANIC_ACTIVITY NOT_INTERESTING; no reading INSUFFICIENT_DATA",
    "flow_strength": "TOTAL reading MODERATE (one source, minutes of data), PARTIAL WEAK",
}
FLOW_VERDICT: Final = {
    "SUPPORTIVE": "INTERESTING",
    "ADVERSE": "NOT_INTERESTING",
    "MIXED": "NOT_INTERESTING",
    "NO_ORGANIC_ACTIVITY": "NOT_INTERESTING",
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


def _flow_strength(scored: dict[str, Any]) -> str:
    return "MODERATE" if scored.get("reading_kind") == "TOTAL" else "WEAK"


def _flow_refs(view: CaseView) -> tuple[EvidenceRef, ...]:
    """The newest trade and coverage observations the flow reading rests on."""
    items = [*view.all("TRADE")[-4:], *view.all("TRADE_COVERAGE")[-2:]]
    items += list(view.all("TRADE_COVERAGE_GAP")[-2:])
    return tuple(ref(item) for item in sorted(items, key=lambda item: item.known_at))


def _flow(
    view: CaseView,
) -> tuple[list[str], list[str], dict[str, object], dict[str, Any]]:
    """Trade-flow reasons, gaps and detail at the instant."""
    creator = None if view.creator is None else view.creator.address
    flow = depth.trade_flow(view, creator=creator)
    path = depth.curve_path(view)
    reasons: list[str] = []
    gaps: list[str] = list(flow.get("gaps", []))
    if flow.get("available"):
        buys = _decimal(flow["buy_quote_raw"]) or Decimal(0)
        sells = _decimal(flow["sell_quote_raw"]) or Decimal(0)
        if buys or sells:
            reasons.append("TRADE_FLOW_NET_BUYING" if buys >= sells else "TRADE_FLOW_NET_SELLING")
        if not flow["complete"]:
            gaps.append("TRADE_FLOW_INCOMPLETE")
        if flow.get("creator_sells"):
            reasons.append("TRADE_FLOW_CREATOR_SOLD")
    inflow = path.get("net_quote_inflow_sol")
    if inflow is not None:
        value = _decimal(inflow) or Decimal(0)
        reasons.append(
            "CURVE_NET_INFLOW" if value > 0 else "CURVE_NET_OUTFLOW" if value < 0 else "CURVE_FLAT"
        )
    else:
        gaps.append("CURVE_FLOW_NEEDS_TWO_READS")
    scored = flowscore.assess(view, creator=creator)
    if scored["reading"] is not None:
        reasons.append(f"FLOW_READING_{scored['reading']}")
    for name, component in scored["components"].items():
        if component["status"] == "SCORED":
            reasons.append(f"FLOW_{name.upper()}_{component['band']}")
    if scored.get("flow_price") == "DIVERGENT":
        reasons.append("FLOW_PRICE_DIVERGENT")
    if flow.get("available") and scored["reading_kind"] != "TOTAL":
        gaps.append(f"FLOW_TOTAL_NOT_SCORED_{scored['coverage']}")
    return (
        reasons,
        gaps,
        {
            "trade_flow": flow,
            "flow_score": scored,
            "curve_flow": {
                "net_quote_inflow_sol": inflow,
                "basis": path.get("net_inflow_basis"),
                "points": path.get("points"),
            },
        },
        scored,
    )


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
    flow_reasons, flow_gaps, flow_detail, flow_score = _flow(view)
    reading = flow_score.get("reading")
    flow_admissible = (
        claim is not None
        and not view.launch.is_fixture
        and (finality is None or finality.status == "FINALIZED")
    )
    flow_verdict = FLOW_VERDICT.get(str(reading)) if flow_admissible and reading else None
    if reading == "SUPPORTIVE" and flow_score.get("reading_kind") != "TOTAL":
        flow_verdict = None  # partial evidence never argues for a candidate
    if score is None:
        gaps.append("DISCOVERY_SCORE_NOT_YET_KNOWN")
        return AgentFinding(
            role="ORBIT",
            capability=CAPABILITY,
            verdict=flow_verdict or "INSUFFICIENT_DATA",
            reason_codes=tuple(flow_reasons),
            data_gaps=tuple(gaps + flow_gaps),
            evidence=tuple(evidence) + _flow_refs(view),
            in_workflow_path=True,
            model="NOT_RUN_OFFLINE",
            detail={
                **flow_detail,
                "verdict_basis": "TRADE_FLOW" if flow_verdict else "NONE",
                "strength": _flow_strength(flow_score) if flow_verdict else None,
            },
        )
    priority = str(score.facts.get("priority") or "UNSCORED")
    coverage = _decimal(score.facts.get("coverage"))
    reasons.append(f"OBSERVER_PRIORITY_{priority}")
    reasons.extend(flow_reasons)
    for dimension, reason in sorted((score.facts.get("unknown_reasons") or {}).items()):
        gaps.append(f"SCORE_{dimension}_{reason}")
    basis = "OBSERVER_SCORE"
    if priority in {"HIGH", "MEDIUM"} and claim is not None and not view.launch.is_fixture:
        verdict = "INTERESTING"
        if reading == "ADVERSE":
            reasons.append("OBSERVER_PRIORITY_VS_FLOW_ADVERSE")
    elif priority == "LOW" and claim is not None and not view.launch.is_fixture:
        verdict = "NOT_INTERESTING"
    elif flow_verdict is not None:
        verdict, basis = flow_verdict, "TRADE_FLOW"
    else:
        verdict, basis = "INSUFFICIENT_DATA", "NONE"
    return AgentFinding(
        role="ORBIT",
        capability=CAPABILITY,
        verdict=verdict,
        reason_codes=tuple(reasons),
        data_gaps=tuple((flow_gaps + gaps)[:24]),
        evidence=(tuple(evidence) + _flow_refs(view))[:32],
        in_workflow_path=True,
        model="NOT_RUN_OFFLINE",
        detail={
            "verdict_basis": basis,
            "strength": None
            if verdict == "INSUFFICIENT_DATA"
            else _strength(coverage)
            if basis == "OBSERVER_SCORE"
            else _flow_strength(flow_score),
            "score_rules": score.source,
            "score_total": score.facts.get("total"),
            "score_coverage": None if coverage is None else str(coverage),
            "score_age_seconds": round(view.age(score).total_seconds(), 3),
            **flow_detail,
        },
    )
