"""The offline decision process, one trade case per recorded launch.

Order, taken from the workflow (`TRADE_CASE_V2`) and the runtime cycle
(`src/runner/service.py`: intake → specialists → decide):

1. COMMANDER intake — the pure `eligibility` gates, at case opening.
2. Specialists, each on the same point-in-time view: ORBIT (discovery), ATLAS
   (on-chain), SIGNAL (sentiment), VECTOR (setup); PULSE and ANCHOR state what
   they could see, and whether the workflow reached them.
3. The real `TradeCaseEvaluator` over the resulting evidence envelopes.
4. FUSE — the real `synthesize`, from the same admissible-source builder the
   worker uses; advisory only.
5. COMMANDER — the real `decide` on a context built by the shared
   `assemble_context`, under the actual controls (OBSERVE). A second reading
   under PAPER controls is recorded and labelled hypothetical.
6. SENTINEL — `admit`, for every case, whatever the stages above concluded: no
   path reaches the end without it, and the kill switch outranks everything.
   Beside it the complete analytical risk request (`analytical_request`):
   every engine input, known or not, never executable.
7. Cross-agent consistency (`consistency`): no finding may cite evidence known
   after the instant (the replay stops if one does); conflicts and agreements
   between findings are recorded, never resolved into a verdict.
8. LEDGER — each decision appended to the hash-chained protocol.

Since v3 (`offline-pipeline-v3`): VECTOR may make an analytical setup on a
SOL-basis market history; PULSE watches a setup made at an *earlier* instant of
the same case on later states only; ANCHOR gives an analytical impact
assessment; FUSE's record carries provenance, freshness, coverage and the
classified contradictions; COMMANDER's record states the analytical path and
why nothing went further. None of it is filed as workflow evidence, so the
workflow, COMMANDER's decision and SENTINEL's admission see exactly what they
saw before: an analytical setup cannot unblock a case.

Since v5 every decision also carries `analysis` (`src.offline.analysis`): each
role's analytical judgement or abstention, kept apart from the operational
verdicts and never filed as workflow evidence. The replay can also follow an
event schedule (`src.offline.events`) instead of fixed offsets: per decision
only the specialists an event affected are recomputed, every other specialist
finding is carried from the case's previous decision (and marked so), except
PULSE, whose setup expiry depends on the clock alone; FUSE, COMMANDER,
SENTINEL and LEDGER always run.

The process ends there. There is no executor, order, signature, transaction or
simulated fill anywhere downstream; `execution` is recorded as NOT_FORWARDED and
`tests/offline/test_boundary.py` keeps it impossible to import one.
"""

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from src.agents.anchor import offline as anchor
from src.agents.atlas import offline as atlas
from src.agents.fuse.context import fuse_task_input
from src.agents.fuse.handler import synthesis_payload
from src.agents.fuse.models import EvidenceSynthesis
from src.agents.fuse.policy import FUSE_SYNTHESIS_V1
from src.agents.fuse.synthesis import synthesize
from src.agents.orbit import offline as orbit
from src.agents.pulse import offline as pulse
from src.agents.signal import offline as signal
from src.agents.vector import offline as vector
from src.core.models import AgentRole, RiskContext, RiskLimits, SafetyStatus, TradingMode
from src.ledger.decisions import DecisionLog
from src.markets.models import MarketIdentity
from src.offline import analysis as analytical
from src.offline import analytical_request, consistency
from src.offline.contract import Bundle, Launch
from src.offline.findings import AgentFinding
from src.offline.pointintime import CaseView, Index, KnowledgeMode, withheld
from src.orchestration.commander.context import assemble_context
from src.orchestration.commander.decision import decide
from src.orchestration.commander.intake import eligibility
from src.orchestration.commander.models import SystemControls, TaskState
from src.orchestration.commander.policy import COMMANDER_CONTROL_V1
from src.orchestration.workflow.engine import TradeCaseEvaluator
from src.orchestration.workflow.models import (
    DiscoveryPayload,
    EvidenceEnvelope,
    EvidencePayload,
    EvidenceProvenance,
    EvidenceStatus,
    EvidenceType,
    OnchainPayload,
    SentimentPayload,
    SpecialistTaskStatus,
    TradeCase,
    TradeCaseStatus,
)
from src.orchestration.workflow.policy import TRADE_CASE_V2
from src.risk.admission import AdmissionRequest, admit

PIPELINE_VERSION: Final = "offline-pipeline-v5"
CHAIN: Final = "solana"
WORKFLOW: Final = TRADE_CASE_V2
# The live intake policy, with Solana enabled for this replay only. Everything
# else (fixtures refused, the five-minute age bound, the lifetime) is the live
# policy unchanged. The live policy's own verdict is recorded beside it.
COMMANDER_OFFLINE_REPLAY_V1: Final = replace(
    COMMANDER_CONTROL_V1,
    version="commander-offline-replay-v1",
    enabled_chains=frozenset({CHAIN}),
)
# How long each kind of offline evidence may be read after it was observed.
DISCOVERY_VALIDITY: Final = timedelta(minutes=30)
ONCHAIN_VALIDITY: Final = atlas.SNAPSHOT_VALIDITY
SENTIMENT_VALIDITY: Final = timedelta(minutes=30)
OPERATIONAL_CODES: Final = frozenset({"OBSERVE_MODE", "MODE_NOT_EXECUTABLE"})
# Verdicts in which a role's evidence actually decided something (as opposed to
# "could not tell"). Counted per role in the summary: evidence coverage, not a
# quality or performance figure.
USABLE: Final = {
    "ORBIT": frozenset({"INTERESTING", "NOT_INTERESTING"}),
    "ATLAS": frozenset({"CLEAR", "BLOCKED"}),
    "SIGNAL": frozenset({"POSITIVE", "NEUTRAL", "NEGATIVE"}),
    "VECTOR": frozenset({"SETUP_PROPOSED", "ANALYTICAL_SETUP", "NO_SETUP"}),
    "PULSE": frozenset({"TRIGGERED"}),
    "ANCHOR": frozenset({"BOUNDED", "AT_LEAST", "NONE"}),
    "FUSE": frozenset({"COHERENT", "CAUTION", "BLOCKED"}),
}

Disposition = Literal[
    "HALTED_KILL_SWITCH",
    "REJECTED_INTAKE",
    "REJECTED",
    "BLOCKED_INSUFFICIENT_EVIDENCE",
    "DEFERRED",
]


SPECIALISTS: Final = ("ORBIT", "ATLAS", "SIGNAL", "VECTOR", "PULSE", "ANCHOR")


@dataclass(frozen=True)
class Trigger:
    """One decision of an event schedule: when, and which specialists to recompute."""

    offset: timedelta
    # None: every specialist (the case's first decision always is).
    roles: frozenset[str] | None = None
    events: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplayConfig:
    mode: KnowledgeMode = KnowledgeMode.STRICT
    # When the case opens, after first detection.
    open_after: timedelta = timedelta(seconds=60)
    # The instants each open case is evaluated at, after first detection.
    evaluations: tuple[timedelta, ...] = (timedelta(seconds=60), timedelta(seconds=360))
    kill_switch: bool = False
    # v5: the analytical layer (on by default; off only to isolate it in tests).
    analysis: bool = True
    # v5: an event schedule per launch id (`src.offline.events`); replaces the
    # fixed offsets for the launches it names. A launch it does not name gets
    # no decision after intake.
    schedule: Mapping[str, tuple[Trigger, ...]] | None = None
    schedule_digest: str | None = None

    def __post_init__(self) -> None:
        if not self.evaluations or any(item < self.open_after for item in self.evaluations):
            raise ValueError("Every evaluation must follow the case's opening")
        if list(self.evaluations) != sorted(set(self.evaluations)):
            raise ValueError("Evaluations must be distinct and ascending")
        for triggers in (self.schedule or {}).values():
            offsets = [item.offset for item in triggers]
            if not offsets or any(item < self.open_after for item in offsets):
                raise ValueError("Every scheduled decision must follow the case's opening")
            if offsets != sorted(set(offsets)):
                raise ValueError("Scheduled decisions must be distinct and ascending")
            if triggers[0].roles is not None:
                raise ValueError("A case's first scheduled decision recomputes every role")
            for item in triggers:
                if item.roles is not None and not item.roles <= set(SPECIALISTS):
                    raise ValueError("A trigger names an unknown role")
        if self.schedule is not None and self.schedule_digest is None:
            raise ValueError("A schedule needs its digest")

    def triggers(self, launch_id: str) -> tuple[Trigger, ...]:
        if self.schedule is None:
            return tuple(Trigger(offset) for offset in self.evaluations)
        return self.schedule.get(launch_id, ())

    def as_json(self) -> dict[str, Any]:
        return {
            "knowledge_mode": self.mode.value,
            "open_after_seconds": self.open_after.total_seconds(),
            "evaluation_offsets_seconds": [item.total_seconds() for item in self.evaluations],
            "kill_switch": self.kill_switch,
            "analysis": analytical.ANALYSIS_VERSION if self.analysis else None,
            "schedule": None
            if self.schedule is None
            else {
                "kind": "EVENTS",
                "digest": self.schedule_digest,
                "cases": len(self.schedule),
                "decisions": sum(len(items) for items in self.schedule.values()),
            },
            "trading_mode": "OBSERVE",
            "workflow": WORKFLOW.version,
            "intake_policy": COMMANDER_OFFLINE_REPLAY_V1.version,
            "pipeline": PIPELINE_VERSION,
        }


@dataclass
class ReplayResult:
    log: DecisionLog
    records: list[dict[str, Any]] = field(default_factory=list)

    @property
    def decisions_digest(self) -> str:
        return self.log.head


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _id(*parts: object) -> UUID:
    return uuid5(NAMESPACE_URL, "rh-offline:" + ":".join(str(part) for part in parts))


def _market(launch: Launch) -> MarketIdentity:
    base = launch.mint or launch.curve_account
    return MarketIdentity(
        provider="solana-observer",
        chain=CHAIN,
        network=launch.network,
        pair_id=f"{CHAIN}:{launch.network}:{launch.curve_account}",
        base_asset_id=f"{CHAIN}:{base}",
        quote_asset_id=f"{CHAIN}:SOL",
        venue=launch.curve_kind,
        is_fixture=launch.is_fixture,
    )


def _envelope(
    case: TradeCase,
    role: AgentRole,
    evidence_type: EvidenceType,
    payload: EvidencePayload,
    *,
    status: EvidenceStatus,
    observed_at: datetime,
    valid_until: datetime,
    at: datetime,
    reasons: tuple[str, ...],
    source: str,
) -> EvidenceEnvelope:
    body = {
        "case": str(case.id),
        "type": evidence_type.value,
        "status": status.value,
        "observed_at": observed_at.isoformat(),
        "payload": payload.model_dump(mode="json"),
        "reasons": reasons,
    }
    fingerprint = _digest(body)
    return EvidenceEnvelope(
        evidence_id=_id(case.id, evidence_type.value, at.isoformat()),
        trade_case_id=case.id,
        producer_role=role,
        evidence_type=evidence_type,
        provenance=EvidenceProvenance(
            source=source,
            reference_id=case.originating_discovery_reference,
            source_version=PIPELINE_VERSION,
        ),
        observed_at=observed_at,
        created_at=at,
        recorded_at=at,
        valid_until=max(valid_until, observed_at + timedelta(microseconds=1)),
        status=status,
        reason_codes=tuple(code for code in reasons if code.isupper())[:12],
        payload=payload,
        correlation_id=case.correlation_id,
        idempotency_key=f"offline:{case.id}:{evidence_type.value}:{at.isoformat()}",
        submission_fingerprint=fingerprint,
    )


def _code(value: str) -> str:
    cleaned = "".join(char if char.isalnum() else "_" for char in value.upper())
    return cleaned[:80] if cleaned[:1].isalpha() else f"X_{cleaned}"[:80]


def discovery_established(view: CaseView) -> bool:
    finality = view.latest("FINALITY_CHECK")
    return (
        view.latest("NEW_TOKEN_CLAIM") is not None
        and finality is not None
        and finality.status == "FINALIZED"
        and not view.launch.is_fixture
    )


def _evidence(
    case: TradeCase, view: CaseView, found: dict[str, AgentFinding]
) -> tuple[EvidenceEnvelope, ...]:
    at = view.decision_at
    items: list[EvidenceEnvelope] = []
    discovery = found["ORBIT"]
    score = view.latest("DISCOVERY_SCORE")
    if score is not None:
        items.append(
            _envelope(
                case,
                AgentRole.ORBIT,
                EvidenceType.DISCOVERY,
                DiscoveryPayload(discovery_reference=case.originating_discovery_reference),
                # The discovery itself is established once the creation claim is
                # known and its transaction final; ORBIT's classification travels
                # as a reason code whatever it is.
                status=EvidenceStatus.AVAILABLE
                if discovery_established(view)
                else EvidenceStatus.UNKNOWN,
                observed_at=score.known_at,
                valid_until=score.known_at + DISCOVERY_VALIDITY,
                at=at,
                reasons=tuple(_code(item) for item in (discovery.verdict, *discovery.reason_codes)),
                source=orbit.CAPABILITY,
            )
        )
    onchain = found["ATLAS"]
    reads = [ref.known_at for ref in onchain.evidence]
    if reads:
        detail = onchain.detail
        items.append(
            _envelope(
                case,
                AgentRole.ATLAS,
                EvidenceType.ONCHAIN,
                OnchainPayload(
                    holder_integrity=detail["holder_integrity"],
                    dev_wallet_integrity=detail["dev_wallet_integrity"],
                    contract_integrity=detail["contract_integrity"],
                ),
                status=EvidenceStatus.AVAILABLE,
                observed_at=max(reads),
                valid_until=min(reads) + ONCHAIN_VALIDITY,
                at=at,
                reasons=tuple(_code(item) for item in (*onchain.reason_codes, *onchain.data_gaps)),
                source=atlas.CAPABILITY,
            )
        )
    items.append(
        _envelope(
            case,
            AgentRole.SIGNAL,
            EvidenceType.SENTIMENT,
            SentimentPayload(assessment="UNKNOWN"),
            status=EvidenceStatus.UNAVAILABLE,
            observed_at=at,
            valid_until=at + SENTIMENT_VALIDITY,
            at=at,
            reasons=tuple(_code(item) for item in found["SIGNAL"].data_gaps),
            source=signal.CAPABILITY,
        )
    )
    # VECTOR found the history insufficient: like the live handler it files no
    # setup, so TRADE_SETUP stays missing and nothing downstream can trigger.
    return tuple(items)


def _tasks(found: dict[str, AgentFinding]) -> tuple[TaskState, ...]:
    status = {
        AgentRole.ORBIT: SpecialistTaskStatus.SUCCEEDED,
        AgentRole.ATLAS: SpecialistTaskStatus.SUCCEEDED,
        AgentRole.SIGNAL: SpecialistTaskStatus.FAILED,
        AgentRole.VECTOR: SpecialistTaskStatus.FAILED,
    }
    return tuple(
        TaskState(
            role=role,
            task_type=f"OFFLINE_{role.value}",
            status=value,
            attempt=1,
            required=WORKFLOW.requirement(
                {
                    AgentRole.ORBIT: EvidenceType.DISCOVERY,
                    AgentRole.ATLAS: EvidenceType.ONCHAIN,
                    AgentRole.SIGNAL: EvidenceType.SENTIMENT,
                    AgentRole.VECTOR: EvidenceType.TRADE_SETUP,
                }[role]
            ).required,
        )
        for role, value in sorted(status.items(), key=lambda item: item[0].value)
    )


def _sentinel_request(
    case: TradeCase, launch: Launch, view: CaseView, found: dict[str, AgentFinding]
) -> AdmissionRequest:
    detail = found["ATLAS"].detail
    top10 = detail.get("top10_share_excl_curve")
    token = {"PASS": SafetyStatus.PASS, "FAIL": SafetyStatus.FAIL}.get(
        detail["contract_integrity"], SafetyStatus.UNKNOWN
    )
    return AdmissionRequest(
        asset_id=case.market.base_asset_id,
        mode=TradingMode.OBSERVE,
        detected_at=launch.first_detected_at,
        decided_at=view.decision_at,
        market=None,  # no USD price, quote, slippage or fee was ever recorded
        intent=None,  # nothing in this system proposes a size (COMMANDER)
        token=token,
        # Holder counts were never measured (largest accounts only), so the
        # engine's holder domain is UNKNOWN; the measured share still travels.
        holders=SafetyStatus.UNKNOWN,
        holder_count=None,
        top_ten_fraction=None if top10 is None else Decimal(str(top10)),
        context=RiskContext(),
        correlation_id=case.correlation_id,
    )


def _finding_json(item: AgentFinding) -> dict[str, Any]:
    return item.model_dump(mode="json")


FUSE_ANNOTATION: Final = "fuse-offline-provenance-v2"


def _fuse_annotation(
    found: dict[str, AgentFinding], checked: dict[str, Any], at: datetime
) -> dict[str, Any]:
    """What FUSE's synthesis rests on, per role: provenance, freshness, coverage, conflicts."""
    provenance = {}
    for role, finding in sorted(found.items()):
        if role == "FUSE":
            continue
        newest = max((item.known_at for item in finding.evidence), default=None)
        provenance[role] = {
            "capability": finding.capability,
            "verdict": finding.verdict,
            "evidence_refs": len(finding.evidence),
            "sources": sorted({item.source for item in finding.evidence}),
            "bases": sorted({item.basis for item in finding.evidence}),
            "newest_evidence_age_seconds": None
            if newest is None
            else round((at - newest).total_seconds(), 3),
            "data_gaps": len(finding.data_gaps),
            "model": finding.model,
        }
    vector = found.get("VECTOR")
    return {
        "offline_annotation": FUSE_ANNOTATION,
        "provenance": provenance,
        "flow_coverage": None
        if vector is None
        else (vector.detail.get("flow_coverage") or {}).get("status"),
        "conflicts": checked["conflicts"],
        "conflict_causes": [item["cause"] for item in checked.get("conflict_analysis", [])],
        "conflict_origins": [item["origin"] for item in checked.get("conflict_analysis", [])],
        "curve_model": None
        if found.get("ANCHOR") is None
        else (
            (found["ANCHOR"].detail.get("analytical_assessment") or {}).get("model_check") or {}
        ).get("status"),
        "agreements": checked["agreements"],
        "note": "annotation only: the synthesis disposition above is the runtime code's",
    }


def _analytical_path(
    found: dict[str, AgentFinding],
    intake: dict[str, Any],
    admission: tuple[str, ...],
    decision: str,
) -> dict[str, Any]:
    """How far the analytical evidence went, and every reason it went no further."""
    vector, pulse_finding = found["VECTOR"], found["PULSE"]
    stops = ["ANALYTICAL_SETUP_NOT_FILED_USD_CONTRACT"]
    if intake.get("live_policy_refusal"):
        stops.append(f"LIVE_INTAKE_{intake['live_policy_refusal']}")
    stops.append(f"COMMANDER_{decision}")
    stops.extend(f"SENTINEL_{code}" for code in admission[:6])
    assessment = found["ANCHOR"].detail.get("analytical_assessment") or {}
    return {
        "curve_model": (assessment.get("model_check") or {}).get("status"),
        "curve_variant": assessment.get("curve_variant"),
        "entry_model_validated": assessment.get("model_validated_for_case"),
        "setup": vector.verdict,
        "trigger": pulse_finding.verdict,
        "trigger_reasons": list(pulse_finding.reason_codes),
        "anchor": found["ANCHOR"].verdict,
        "forwarded": False,
        "stopped_by": stops,
        "label": "analytical only: no TRADE_SETUP or TRIGGER evidence, no intent, no order",
    }


def _final(
    *,
    kill_switch: bool,
    workflow_status: TradeCaseStatus,
    workflow_blockers: tuple[str, ...],
    atlas_finding: AgentFinding,
    admission_reasons: tuple[str, ...],
) -> tuple[Disposition, str]:
    if kill_switch:
        return "HALTED_KILL_SWITCH", "KILL_SWITCH"
    hard = [code for code in atlas_finding.reason_codes if code.endswith("_PRESENT")]
    limits = [
        code
        for code in admission_reasons
        if code.endswith("_FAIL")
        or code in {"HOLDER_CONCENTRATION_LIMIT", "INSUFFICIENT_LIQUIDITY"}
    ]
    if hard or limits:
        return "REJECTED", (hard or limits)[0]
    if workflow_status == TradeCaseStatus.BLOCKED:
        return "BLOCKED_INSUFFICIENT_EVIDENCE", (workflow_blockers or ("SAFETY_EVIDENCE_BLOCKED",))[
            0
        ]
    return "DEFERRED", (workflow_blockers or (workflow_status.value,))[0]


def run(
    bundle: Bundle,
    config: ReplayConfig | None = None,
    *,
    on_progress: Callable[[int], None] | None = None,
) -> ReplayResult:
    config = config or ReplayConfig()
    index = Index(bundle)
    evaluator = TradeCaseEvaluator(WORKFLOW)
    log = DecisionLog()
    result = ReplayResult(log=log)
    labels = {run.run_id: run.label for run in bundle.runs}
    limits = RiskLimits(kill_switch=config.kill_switch)
    controls = SystemControls(
        kill_switch=config.kill_switch, account_paused=False, trading_mode="OBSERVE"
    )
    paper = SystemControls(
        kill_switch=config.kill_switch, account_paused=False, trading_mode="PAPER"
    )
    launches = sorted(bundle.launches, key=lambda item: (item.first_detected_at, item.launch_id))
    for number, launch in enumerate(launches):
        opened = launch.first_detected_at + config.open_after
        base: dict[str, Any] = {
            "launch_id": launch.launch_id,
            "run_label": labels.get(launch.run_id or "", None),
            "first_detected_at": launch.first_detected_at.isoformat(),
            "knowledge_mode": config.mode.value,
        }
        live = eligibility(
            chain=CHAIN,
            is_fixture=launch.is_fixture,
            observed_at=launch.first_detected_at,
            now=opened,
            policy=COMMANDER_CONTROL_V1,
        )
        refusal = eligibility(
            chain=CHAIN,
            is_fixture=launch.is_fixture,
            observed_at=launch.first_detected_at,
            now=opened,
            policy=COMMANDER_OFFLINE_REPLAY_V1,
        )
        intake: dict[str, Any] = {
            "opened_at": opened.isoformat(),
            "policy": COMMANDER_OFFLINE_REPLAY_V1.version,
            "refusal": None if refusal is None else refusal.value,
            "live_policy": COMMANDER_CONTROL_V1.version,
            "live_policy_refusal": None if live is None else live.value,
        }
        if refusal is not None:
            disposition: Disposition = (
                "HALTED_KILL_SWITCH" if config.kill_switch else "REJECTED_INTAKE"
            )
            reason = (
                "KILL_SWITCH" if config.kill_switch else refusal.value if refusal else "UNKNOWN"
            )
            record: dict[str, Any] = {
                **base,
                "case_id": str(_id(launch.launch_id, "case")),
                "decision_at": opened.isoformat(),
                "offset_seconds": config.open_after.total_seconds(),
                "stage_reached": "INTAKE",
                "intake": intake,
                "sentinel": admit(
                    AdmissionRequest(
                        asset_id=f"{CHAIN}:{launch.mint or launch.curve_account}",
                        mode=TradingMode.OBSERVE,
                        detected_at=launch.first_detected_at,
                        decided_at=opened,
                        correlation_id=_id(launch.launch_id, "correlation"),
                    ),
                    limits,
                    now=opened,
                ).model_dump(mode="json"),
                "disposition": disposition,
                "primary_reason": reason,
                "execution": "NOT_FORWARDED",
            }
            log.append(record)
            result.records.append(record)
            continue

        case = TradeCase(
            id=_id(launch.launch_id, "case"),
            workflow_version="trade-case-v2",
            market=_market(launch),
            chain=CHAIN,
            network=launch.network,
            status=TradeCaseStatus.DISCOVERED,
            opened_at=opened,
            updated_at=opened,
            expires_at=opened + COMMANDER_OFFLINE_REPLAY_V1.case_lifetime,
            originating_discovery_reference=UUID(launch.launch_id),
            revision=1,
            reason_code="CASE_OPENED",
            correlation_id=_id(launch.launch_id, "correlation"),
            open_idempotency_key=f"offline:{launch.launch_id}",
            open_fingerprint=_digest({"launch": launch.launch_id, "opened": opened.isoformat()}),
        )
        # VECTOR's newest analytical setup from an earlier instant of this case:
        # the only setup PULSE may watch.
        pending: dict[str, Any] | None = None
        earlier_phase: dict[str, Any] | None = None
        carried: dict[str, AgentFinding] = {}
        carried_at: dict[str, str] = {}
        carried_analysis: dict[str, dict[str, Any]] = {}
        for trigger in config.triggers(launch.launch_id):
            offset = trigger.offset
            at = launch.first_detected_at + offset
            view = index.view(launch, at, config.mode)
            fresh = set(SPECIALISTS) if trigger.roles is None else set(trigger.roles)
            if "VECTOR" in fresh:
                fresh |= {"PULSE", "ANCHOR"}
            # PULSE expires a setup by the clock alone (no event marks it), so it
            # is re-read at every decision; it is cheap and never carried.
            fresh.add("PULSE")
            fresh |= {role for role in SPECIALISTS if role not in carried}
            assess_now: dict[str, Callable[[CaseView], AgentFinding]] = {
                "ORBIT": orbit.assess,
                "ATLAS": atlas.assess,
                "SIGNAL": signal.assess,
                "VECTOR": vector.assess,
            }
            found = {
                role: make(view) if role in fresh else carried[role]
                for role, make in assess_now.items()
            }
            evidence = _evidence(case, view, found)
            evaluation = evaluator.evaluate(case, evidence, None, at)
            triggered = evaluation.status not in {
                TradeCaseStatus.DISCOVERED,
                TradeCaseStatus.EVIDENCE_PENDING,
                TradeCaseStatus.BLOCKED,
                TradeCaseStatus.READY_FOR_TRIGGER,
            }
            found["PULSE"] = (
                pulse.assess(view, setup=pending) if "PULSE" in fresh else carried["PULSE"]
            )
            analytical_trigger = found["PULSE"].verdict == "TRIGGERED"
            found["ANCHOR"] = (
                anchor.assess(view, triggered=triggered or analytical_trigger)
                if "ANCHOR" in fresh
                else carried["ANCHOR"]
            )
            if found["VECTOR"].detail.get("setup") is not None:
                pending = found["VECTOR"].detail["setup"]
            for role in SPECIALISTS:
                if role in fresh:
                    carried[role] = found[role]
                    carried_at[role] = at.isoformat()

            task_id = _id(case.id, "fuse", at.isoformat())
            fuse_input = fuse_task_input(
                trade_case=case,
                evidence=evidence,
                task_id=task_id,
                policy=FUSE_SYNTHESIS_V1,
                workflow=WORKFLOW,
                now=at,
            )
            synthesis = synthesize(fuse_input, at, FUSE_SYNTHESIS_V1)
            all_evidence = evidence
            if isinstance(synthesis, EvidenceSynthesis):
                payload, fingerprint = synthesis_payload(
                    fuse_input, synthesis, FUSE_SYNTHESIS_V1.version
                )
                all_evidence = (
                    *evidence,
                    _envelope(
                        case,
                        AgentRole.FUSE,
                        EvidenceType.SYNTHESIS,
                        payload,
                        status=EvidenceStatus.AVAILABLE,
                        observed_at=synthesis.observed_at,
                        valid_until=synthesis.valid_until,
                        at=at,
                        reasons=(synthesis.disposition.value,),
                        source=f"fuse:{FUSE_SYNTHESIS_V1.version}",
                    ),
                )
                found["FUSE"] = AgentFinding(
                    role="FUSE",
                    capability="fuse.synthesis-v1 (runtime code)",
                    verdict=synthesis.disposition.value,
                    reason_codes=tuple(item.code for item in synthesis.hard_blockers)[:12],
                    data_gaps=tuple(
                        f"{item.evidence_type.value}_{item.origin.value}"
                        for item in synthesis.unresolved_gaps
                    )[:12],
                    in_workflow_path=True,
                    detail={
                        "input_digest": synthesis.input_digest,
                        "synthesis_fingerprint": fingerprint,
                        "support": [item.code for item in synthesis.support_factors],
                        "caution": [item.code for item in synthesis.caution_factors],
                        "sources": [item.evidence_type.value for item in synthesis.sources],
                    },
                )
            else:
                found["FUSE"] = AgentFinding(
                    role="FUSE",
                    capability="fuse.synthesis-v1 (runtime code)",
                    verdict="NOT_SYNTHESIZED",
                    reason_codes=(synthesis.value,),
                    in_workflow_path=True,
                )

            tasks = _tasks(found)
            context = assemble_context(
                trade_case=case,
                evidence=all_evidence,
                binding=None,
                evaluator=evaluator,
                workflow=WORKFLOW,
                policy_version=COMMANDER_OFFLINE_REPLAY_V1.version,
                task_id=_id(case.id, "commander", at.isoformat()),
                tasks=tasks,
                controls=controls,
                now=at,
            )
            actual = decide(context, at, COMMANDER_OFFLINE_REPLAY_V1)
            hypothetical_context = assemble_context(
                trade_case=case,
                evidence=all_evidence,
                binding=None,
                evaluator=evaluator,
                workflow=WORKFLOW,
                policy_version=COMMANDER_OFFLINE_REPLAY_V1.version,
                task_id=_id(case.id, "commander", at.isoformat()),
                tasks=tasks,
                controls=paper,
                now=at,
            )
            hypothetical = decide(hypothetical_context, at, COMMANDER_OFFLINE_REPLAY_V1)
            admission = admit(_sentinel_request(case, launch, view, found), limits, now=at)
            checked = consistency.check(found, at, view)
            found["FUSE"] = found["FUSE"].model_copy(
                update={"detail": {**found["FUSE"].detail, **_fuse_annotation(found, checked, at)}}
            )
            request = analytical_request.build(view, found["ATLAS"], decided_at=at)
            analysed: dict[str, Any] | None = None
            if config.analysis:
                analysed = analytical.analyse(
                    view,
                    found,
                    checked,
                    admission=admission.reason_codes,
                    operational=actual.reason_code.value,
                    earlier=earlier_phase,
                    reuse={
                        role: carried_analysis[role]
                        for role in SPECIALISTS
                        if role not in fresh and role in carried_analysis
                    },
                )
                earlier_phase = analytical.next_phase(analysed, earlier_phase)
                for role in SPECIALISTS:
                    carried_analysis[role] = analysed["roles"][role]
            blockers = tuple(item.code for item in evaluation.blockers)
            disposition, reason = _final(
                kill_switch=config.kill_switch,
                workflow_status=evaluation.status,
                workflow_blockers=blockers,
                atlas_finding=found["ATLAS"],
                admission_reasons=admission.reason_codes,
            )
            record = {
                **base,
                "case_id": str(case.id),
                "decision_at": at.isoformat(),
                "offset_seconds": offset.total_seconds(),
                "stage_reached": "SENTINEL",
                "intake": intake,
                "agents": {role: _finding_json(item) for role, item in sorted(found.items())},
                "evidence": [
                    {
                        "type": item.evidence_type.value,
                        "role": item.producer_role.value,
                        "evidence_id": str(item.evidence_id),
                        "status": item.effective_status(at).value,
                        "acceptance": item.payload.acceptance().value,
                        "observed_at": item.observed_at.isoformat(),
                        "valid_until": item.valid_until.isoformat(),
                        "fingerprint": item.submission_fingerprint,
                    }
                    for item in all_evidence
                ],
                "workflow": {
                    "version": WORKFLOW.version,
                    "status": evaluation.status.value,
                    "reason_code": evaluation.reason_code,
                    "blockers": [
                        {
                            "code": item.code,
                            "role": None if item.role is None else item.role.value,
                            "evidence_type": None
                            if item.evidence_type is None
                            else item.evidence_type.value,
                        }
                        for item in evaluation.blockers
                    ],
                },
                "commander": {
                    "controls": controls.model_dump(mode="json"),
                    "disposition": actual.disposition.value,
                    "reason_code": actual.reason_code.value,
                    "context_digest": context.context_digest,
                    "hypothetical_paper_reading": {
                        "label": "HYPOTHETICAL: same evidence under PAPER controls; never acted on",
                        "disposition": hypothetical.disposition.value,
                        "reason_code": hypothetical.reason_code.value,
                    },
                    "analytical_path": _analytical_path(
                        found, intake, admission.reason_codes, actual.reason_code.value
                    ),
                },
                "sentinel": admission.model_dump(mode="json"),
                "risk_request": request,
                "consistency": checked,
                "withheld_later_observations": withheld(launch, at),
                "disposition": disposition,
                "primary_reason": reason,
                "operational_gates": sorted(
                    {actual.reason_code.value, *admission.reason_codes} & OPERATIONAL_CODES
                ),
                "execution": "NOT_FORWARDED",
            }
            if analysed is not None:
                record["analysis"] = analysed
            if config.schedule is not None:
                record["trigger"] = {
                    "events": list(trigger.events),
                    "recomputed": sorted(fresh),
                    "carried": {
                        role: carried_at[role] for role in SPECIALISTS if role not in fresh
                    },
                }
            log.append(record)
            result.records.append(record)
        if on_progress is not None:
            on_progress(number + 1)
    return result


def summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts only: dispositions, reasons, verdicts and gaps per role and offset."""
    by_offset: dict[str, Counter[str]] = {}
    reasons: Counter[str] = Counter()
    sentinel: Counter[str] = Counter()
    commander: Counter[str] = Counter()
    workflow: Counter[str] = Counter()
    fuse: Counter[str] = Counter()
    verdicts: dict[str, Counter[str]] = {}
    gaps: dict[str, Counter[str]] = {}
    intake: Counter[str] = Counter()
    live_intake: Counter[str] = Counter()
    runs: Counter[str] = Counter()
    conflicts: Counter[str] = Counter()
    agreements: Counter[str] = Counter()
    completeness: Counter[str] = Counter()
    missing: Counter[str] = Counter()
    depth: dict[str, Counter[str]] = {}
    setups: dict[str, Counter[str]] = {}
    triggers: Counter[str] = Counter()
    orbit_basis: Counter[str] = Counter()
    readings: Counter[str] = Counter()
    causes: Counter[str] = Counter()
    origins: Counter[str] = Counter()
    curve_models: Counter[str] = Counter()
    variants: Counter[str] = Counter()
    for record in records:
        offset = str(int(record["offset_seconds"]))
        by_offset.setdefault(offset, Counter())[record["disposition"]] += 1
        reasons[record["primary_reason"]] += 1
        runs[record.get("run_label") or "UNATTRIBUTED"] += 1
        intake[record["intake"]["refusal"] or "OPENED"] += 1
        live_intake[record["intake"]["live_policy_refusal"] or "OPENED"] += 1
        sentinel.update(record["sentinel"]["reason_codes"])
        if "commander" in record:
            commander[record["commander"]["reason_code"]] += 1
            workflow[record["workflow"]["status"]] += 1
            fuse[record["agents"]["FUSE"]["verdict"]] += 1
            for role, finding in record["agents"].items():
                verdicts.setdefault(role, Counter())[finding["verdict"]] += 1
                gaps.setdefault(role, Counter()).update(finding["data_gaps"])
            if "consistency" in record:
                conflicts.update(record["consistency"]["conflicts"])
                agreements.update(record["consistency"]["agreements"])
            if "risk_request" in record:
                completeness[str(record["risk_request"]["completeness"])] += 1
                missing.update(record["risk_request"]["missing"])
            for key, value in _depth_marks(record["agents"]).items():
                depth.setdefault(key, Counter())[value] += 1
            agents = record["agents"]
            setups.setdefault(offset, Counter())[agents["VECTOR"]["verdict"]] += 1
            triggers.update(agents["PULSE"]["reason_codes"] or ["NO_SETUP_TO_WATCH"])
            orbit_basis[str(agents["ORBIT"]["detail"].get("verdict_basis"))] += 1
            reading = (agents["ORBIT"]["detail"].get("flow_score") or {}).get("reading")
            readings[str(reading or "NONE")] += 1
            for item in record.get("consistency", {}).get("conflict_analysis", []):
                causes[item["cause"]] += 1
                origins[str(item.get("origin"))] += 1
            assessment = agents["ANCHOR"]["detail"].get("analytical_assessment") or {}
            curve_models[str((assessment.get("model_check") or {}).get("status"))] += 1
            variants[str(assessment.get("curve_variant"))] += 1
    return {
        "decisions": len(records),
        "cases": len({record["case_id"] for record in records}),
        "by_run": dict(sorted(runs.items())),
        "dispositions_by_offset": {
            key: dict(sorted(value.items()))
            for key, value in sorted(by_offset.items(), key=lambda kv: float(kv[0]))
        },
        "primary_reasons": dict(reasons.most_common()),
        "intake": dict(sorted(intake.items())),
        "live_policy_intake": dict(sorted(live_intake.items())),
        "workflow_status": dict(sorted(workflow.items())),
        "commander": dict(sorted(commander.items())),
        "fuse": dict(sorted(fuse.items())),
        "sentinel_reasons": dict(sentinel.most_common()),
        "agent_verdicts": {
            role: dict(sorted(value.items())) for role, value in sorted(verdicts.items())
        },
        "agent_gaps": {role: dict(value.most_common(12)) for role, value in sorted(gaps.items())},
        "agent_usable": {
            role: sum(count for verdict, count in value.items() if verdict in USABLE.get(role, ()))
            for role, value in sorted(verdicts.items())
        },
        "agent_evaluated": {role: sum(value.values()) for role, value in sorted(verdicts.items())},
        "executions_forwarded": sum(
            1 for record in records if record["execution"] != "NOT_FORWARDED"
        ),
        "consistency_conflicts": dict(conflicts.most_common()),
        "consistency_agreements": dict(agreements.most_common()),
        "risk_request_completeness": dict(sorted(completeness.items())),
        "risk_request_missing": dict(missing.most_common()),
        "evidence_depth": {
            key: dict(sorted(value.items())) for key, value in sorted(depth.items())
        },
        "vector_by_offset": {
            key: dict(sorted(value.items()))
            for key, value in sorted(setups.items(), key=lambda kv: float(kv[0]))
        },
        "pulse_reasons": dict(triggers.most_common()),
        "orbit_verdict_basis": dict(sorted(orbit_basis.items())),
        "flow_readings": dict(sorted(readings.items())),
        "conflict_causes": dict(causes.most_common()),
        "conflict_origins": dict(origins.most_common()),
        "curve_model": dict(sorted(curve_models.items())),
        "curve_variants": dict(sorted(variants.items())),
        "analysis": analytical.summary(records),
    }


def _depth_marks(agents: dict[str, Any]) -> dict[str, str]:
    """Which evidence each case had at its instant: counts, not quality."""
    vector = agents.get("VECTOR", {}).get("detail", {}).get("price_path", {})
    orbit = agents.get("ORBIT", {}).get("detail", {})
    atlas = agents.get("ATLAS", {}).get("detail", {})
    anchor = agents.get("ANCHOR", {}).get("detail", {}).get("analytical_size_check", {})
    holders = atlas.get("holder_series", {})
    links = atlas.get("creator_links", {})
    points = int(vector.get("points") or 0)
    return {
        "curve_points": str(min(points, 5)) + ("+" if points >= 5 else ""),
        "trade_flow": "CAPTURED"
        if (orbit.get("trade_flow") or {}).get("available")
        else "NOT_CAPTURED",
        "curve_net_flow": "DERIVED"
        if (orbit.get("curve_flow") or {}).get("net_quote_inflow_sol") is not None
        else "UNAVAILABLE",
        "holder_reads": str(min(int(holders.get("reads") or 0), 3)),
        "holder_at_detection": "MEASURED"
        if holders.get("at_detection_top10_share") is not None
        else "NOT_MEASURED",
        "size_check": "ANALYTICAL" if anchor.get("available") else "UNAVAILABLE",
        "creator_history_coverage": str(links.get("coverage") or "UNKNOWN"),
        "indirect_funders": "EVIDENCED" if links.get("indirect_funders") else "NONE_KNOWN",
        "flow_coverage": str(
            (agents.get("VECTOR", {}).get("detail", {}).get("flow_coverage") or {}).get("status")
            or "UNKNOWN"
        ),
        "market_states": _bucket(
            int(
                (agents.get("VECTOR", {}).get("detail", {}).get("market_history") or {}).get(
                    "states"
                )
                or 0
            )
        ),
    }


def _bucket(value: int) -> str:
    return str(value) if value < 5 else "5-9" if value < 10 else "10+"
