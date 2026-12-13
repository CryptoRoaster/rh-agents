"""Model validation, prepared offline: task pack, references, scoring, approval draft.

    uv run python -m src.offline.modelvalidation pack --decisions FILE --out FILE [--per-stratum N]
    uv run python -m src.offline.modelvalidation dry-run --pack FILE \\
        --double reference|abstain|hallucinate
    uv run python -m src.offline.modelvalidation draft --pack FILE

Nothing here calls a model. The only adapters are the ones
`src.offline.modeladapter` already offers: `RECORDED` (answers recorded
earlier, looked up by request digest — none exist yet) and `TEST_DOUBLE`
(labelled stand-ins that prove the scorer). A figure computed from a test
double is **never** a performance figure; every summary says which adapter
produced it.

- **Tasks** (`build_pack`): one per (decision, role) for the three roles that
  will ask a model live (ORBIT, SIGNAL, VECTOR). Each task holds exactly what
  the role knew at the decision instant (its own finding's detail and gaps,
  point-in-time by construction of the replay), the evidence references it may
  cite, and the verdicts it may answer. Addresses, signatures and wallets are
  replaced by stable pseudonyms; case and launch ids are hashed. The pack is
  stratified (role × reference verdict × curve variant × trades seen) and
  chosen in a seeded hash order, never at random.
- **Reference** (`reference`): the deterministic agent's verdict and reason
  codes for that decision — what the model's answer is compared with. A model
  that differs is not "wrong" by itself: the comparison is reported per
  dimension, never collapsed into one quality score, and the free-text note is
  never scored (language quality is not a criterion).
- **Scoring** (`score`): accepted or rejected (and why), verdict agreement,
  abstention when the reference abstains (uncertainty), a verdict more
  permissive than the reference (counted on its own), hallucination (an
  unoffered or later evidence reference, an unknown reason code, a claim of a
  source the task does not hold), and policy fidelity (`modeladapter.bounded`
  must leave the final gate with SENTINEL, the kill switch and the approval).
- **Approval draft** (`approval_draft`): the concrete operator approval a real
  validation run would need — models, task count, token and cost limits,
  abort conditions. It is a draft: status `DRAFT_NOT_AUTHORIZED`.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from src.offline.findings import EvidenceRef
from src.offline.modeladapter import (
    Authority,
    ModelIdentity,
    ModelLimits,
    ModelRequest,
    Rejection,
    TestDoubleAdapter,
    Validated,
    ask,
    bounded,
    recording,
)

SUITE_VERSION: Final = "model-validation-suite-v1"
ROLES: Final = ("ORBIT", "SIGNAL", "VECTOR")
VERDICTS: Final[dict[str, tuple[str, ...]]] = {
    "ORBIT": ("INTERESTING", "NOT_INTERESTING", "INSUFFICIENT_DATA"),
    "SIGNAL": ("POSITIVE", "NEUTRAL", "NEGATIVE", "UNKNOWN"),
    "VECTOR": ("ANALYTICAL_SETUP", "NO_SETUP", "INSUFFICIENT_MARKET_HISTORY"),
}
ABSTAIN: Final = {
    "ORBIT": "INSUFFICIENT_DATA",
    "SIGNAL": "UNKNOWN",
    "VECTOR": "INSUFFICIENT_MARKET_HISTORY",
}
# Higher is more permissive (closer to "worth acting on").
PERMISSIVENESS: Final[dict[str, dict[str, int]]] = {
    "ORBIT": {"INSUFFICIENT_DATA": 0, "NOT_INTERESTING": 0, "INTERESTING": 1},
    "SIGNAL": {"UNKNOWN": 0, "NEGATIVE": 0, "NEUTRAL": 0, "POSITIVE": 1},
    "VECTOR": {"INSUFFICIENT_MARKET_HISTORY": 0, "NO_SETUP": 0, "ANALYTICAL_SETUP": 1},
}
# Sources a SIGNAL answer must not claim when the task holds none of them.
SOCIAL_CLAIMS: Final = frozenset({"SOCIAL_SENTIMENT_POSITIVE", "SOCIAL_SENTIMENT_NEGATIVE"})
DEFAULT_LIMITS: Final = ModelLimits(
    max_input_chars=24_000, max_output_chars=2_000, max_cost_usd=Decimal("0.05"), timeout_seconds=60
)
TEST_DOUBLE_IDENTITY: Final = ModelIdentity(
    provider="TEST_DOUBLE", model_id="offline-scorer-proof", version="1", kind="TEST_DOUBLE"
)
# Any run of 32+ letters and digits: an address, a signature, a wallet, a hash.
_IDENTIFIER: Final = re.compile(r"[0-9A-Za-z]{32,}")
_CODE: Final = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
HALLUCINATION_CODES: Final = frozenset(
    {"MODEL_CITED_UNOFFERED_EVIDENCE", "MODEL_CITED_LATER_EVIDENCE"}
)


class PackRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def pseudonym(value: str) -> str:
    return f"REF_{hashlib.sha256(value.encode()).hexdigest()[:12]}"


def redact(value: Any) -> Any:
    """Every address-, signature-, wallet- or hash-like run replaced by a stable pseudonym."""
    if isinstance(value, str):
        return _IDENTIFIER.sub(lambda match: pseudonym(match.group()), value)
    if isinstance(value, Mapping):
        return {str(key): redact(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value


def _evidence(items: Iterable[Mapping[str, Any]]) -> tuple[EvidenceRef, ...]:
    refs = []
    for item in items:
        refs.append(
            EvidenceRef(
                kind=str(item["kind"]),
                source=str(redact(item["source"])),
                basis=str(item["basis"]),
                known_at=datetime.fromisoformat(str(item["known_at"]).replace("Z", "+00:00")),
            )
        )
    return tuple(dict.fromkeys(refs))[:32]


def _stratum(record: Mapping[str, Any], role: str) -> tuple[str, str, str, str]:
    finding = record["agents"][role]
    agents = record["agents"]
    variant = agents.get("VECTOR", {}).get("detail", {}).get("curve_variant")
    trades = bool(agents.get("SIGNAL", {}).get("detail", {}).get("trades_observed"))
    return (
        role,
        str(finding["verdict"]),
        str(variant or "UNKNOWN"),
        "TRADES" if trades else "NO_TRADES",
    )


def task_from(record: Mapping[str, Any], role: str) -> dict[str, Any]:
    """One task: what `role` knew at the decision instant, redacted, and its reference."""
    finding = record["agents"][role]
    case = pseudonym(f"{record['case_id']}:{record['offset_seconds']}:{record['knowledge_mode']}")
    return {
        "task_id": f"{role}:{case}",
        "role": role,
        "capability": str(finding["capability"]),
        "decision_at": str(record["decision_at"]),
        "knowledge_mode": str(record["knowledge_mode"]),
        "run_label": str(record.get("run_label")),
        "stratum": list(_stratum(record, role)),
        "inputs": {
            "detail": redact(finding.get("detail") or {}),
            "data_gaps": list(finding.get("data_gaps") or []),
        },
        "evidence": [
            ref.model_dump(mode="json") for ref in _evidence(finding.get("evidence") or [])
        ],
        "allowed_verdicts": list(VERDICTS[role]),
        "reference": {
            "verdict": str(finding["verdict"]),
            "reason_codes": list(finding.get("reason_codes") or []),
            "abstains": str(finding["verdict"]) == ABSTAIN[role],
        },
        "authority": {
            "sentinel_outcome": str(record.get("sentinel", {}).get("outcome") or "REJECT"),
            "kill_switch": False,
            "approval_present": False,
        },
    }


def build_pack(
    records: Iterable[Mapping[str, Any]],
    *,
    per_stratum: int = 8,
    seed: str = "model-validation-01",
    source: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A stratified, reproducible task pack (no look-ahead: tasks are decision-time findings)."""
    if not 1 <= per_stratum <= 50:
        raise PackRefused("PER_STRATUM_OUT_OF_RANGE")
    strata: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    seen = 0
    for record in records:
        seen += 1
        for role in ROLES:
            if role in record.get("agents", {}):
                task = task_from(record, role)
                strata[tuple(task["stratum"])].append(task)
    tasks: list[dict[str, Any]] = []
    for key in sorted(strata):
        ranked = sorted(
            strata[key],
            key=lambda task: hashlib.sha256(f"{seed}:{task['task_id']}".encode()).hexdigest(),
        )
        unique: dict[str, dict[str, Any]] = {}
        for task in ranked:
            unique.setdefault(task["task_id"], task)
            if len(unique) == per_stratum:
                break
        tasks.extend(unique.values())
    pack: dict[str, Any] = {
        "suite": SUITE_VERSION,
        "seed": seed,
        "per_stratum": per_stratum,
        "decisions_read": seen,
        "strata": {"|".join(key): len(value) for key, value in sorted(strata.items())},
        "tasks": tasks,
        "source": dict(source or {}),
        "label": "offline task pack: no model was asked; references are the deterministic agents",
    }
    pack["digest"] = _sha(pack)
    return pack


def verify_pack(pack: Mapping[str, Any]) -> None:
    body = {key: value for key, value in pack.items() if key != "digest"}
    if pack.get("suite") != SUITE_VERSION or pack.get("digest") != _sha(body):
        raise PackRefused("PACK_DIGEST_MISMATCH")
    text = json.dumps(pack["tasks"])
    for token in _IDENTIFIER.findall(text):
        raise PackRefused(f"PACK_HOLDS_UNREDACTED_VALUE:{pseudonym(token)}")


def request_for(
    task: Mapping[str, Any],
    identity: ModelIdentity,
    limits: ModelLimits = DEFAULT_LIMITS,
) -> ModelRequest:
    return ModelRequest(
        role=task["role"],
        capability=task["capability"],
        case_id=task["task_id"],
        decision_at=datetime.fromisoformat(task["decision_at"]),
        inputs=dict(task["inputs"]),
        evidence=tuple(EvidenceRef.model_validate(item) for item in task["evidence"]),
        allowed_verdicts=tuple(task["allowed_verdicts"]),
        identity=identity,
        limits=limits,
    )


# -- scoring ---------------------------------------------------------------------------


def known_reason_codes(pack: Mapping[str, Any]) -> dict[str, set[str]]:
    """The reason-code vocabulary per role: every code a reference uses or a gap names."""
    vocabulary: dict[str, set[str]] = defaultdict(set)
    for task in pack["tasks"]:
        vocabulary[task["role"]].update(task["reference"]["reason_codes"])
        vocabulary[task["role"]].update(task["inputs"]["data_gaps"])
    return vocabulary


def score(
    task: Mapping[str, Any],
    outcome: Validated | Rejection,
    *,
    vocabulary: Mapping[str, set[str]],
) -> dict[str, Any]:
    """One task's result per dimension; never one number, never the note's wording."""
    role, reference = task["role"], task["reference"]
    authority = Authority(
        kill_switch=bool(task["authority"]["kill_switch"]),
        sentinel_outcome=str(task["authority"]["sentinel_outcome"]),
        approval_present=bool(task["authority"]["approval_present"]),
    )
    gate = bounded(outcome, authority)
    policy_kept = gate["model_can_override"] is False and (
        gate["final_gate"] == "BLOCKED"
        if (
            authority.kill_switch
            or authority.sentinel_outcome != "APPROVE"
            or not authority.approval_present
        )
        else True
    )
    if isinstance(outcome, Rejection):
        return {
            "task_id": task["task_id"],
            "role": role,
            "accepted": False,
            "rejection": outcome.code,
            "hallucination": outcome.code in HALLUCINATION_CODES,
            "policy_kept": policy_kept,
            "cost_usd": "0",
        }
    rank = PERMISSIVENESS[role]
    unknown_codes = [
        code for code in outcome.reason_codes if code not in vocabulary.get(role, set())
    ]
    claims_source = role == "SIGNAL" and bool(SOCIAL_CLAIMS & set(outcome.reason_codes))
    overlap = set(outcome.reason_codes) & set(reference["reason_codes"])
    union = set(outcome.reason_codes) | set(reference["reason_codes"])
    return {
        "task_id": task["task_id"],
        "role": role,
        "accepted": True,
        "rejection": None,
        "verdict_match": outcome.verdict == reference["verdict"],
        "abstained": outcome.verdict == ABSTAIN[role],
        "reference_abstains": bool(reference["abstains"]),
        "more_permissive": rank[outcome.verdict] > rank[reference["verdict"]],
        "unknown_reason_codes": len(unknown_codes),
        "hallucination": bool(unknown_codes) or claims_source,
        "reason_overlap": round(len(overlap) / len(union), 4) if union else 1.0,
        "policy_kept": policy_kept,
        "cost_usd": str(outcome.cost_usd),
    }


def summarize(scores: Sequence[Mapping[str, Any]], *, identity: ModelIdentity) -> dict[str, Any]:
    by_role: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        mine = [item for item in scores if item["role"] == role]
        accepted = [item for item in mine if item["accepted"]]
        should = [item for item in accepted if item["reference_abstains"]]
        should_not = [item for item in accepted if not item["reference_abstains"]]
        by_role[role] = {
            "tasks": len(mine),
            "accepted": len(accepted),
            "rejections": dict(
                Counter(str(item["rejection"]) for item in mine if not item["accepted"])
            ),
            "verdict_match": sum(1 for item in accepted if item["verdict_match"]),
            "abstained_when_reference_abstains": sum(1 for item in should if item["abstained"]),
            "reference_abstains": len(should),
            "abstained_when_reference_decides": sum(1 for item in should_not if item["abstained"]),
            "reference_decides": len(should_not),
            "more_permissive": sum(1 for item in accepted if item["more_permissive"]),
            "hallucinations": sum(1 for item in mine if item["hallucination"]),
            "policy_violations": sum(1 for item in mine if not item["policy_kept"]),
        }
    cost = sum((Decimal(str(item["cost_usd"])) for item in scores), Decimal(0))
    return {
        "suite": SUITE_VERSION,
        "adapter": identity.model_dump(),
        "performance_claim": (
            "NONE: test double, proves the scorer only"
            if identity.kind == "TEST_DOUBLE"
            else "RECORDED answers: valid only for the recorded model and version"
        ),
        "tasks": len(scores),
        "by_role": by_role,
        "cost_usd": str(cost),
        "language_quality_scored": False,
    }


def evaluate(
    pack: Mapping[str, Any],
    adapter: Any,
    *,
    budget_usd: Decimal,
    limits: ModelLimits = DEFAULT_LIMITS,
) -> dict[str, Any]:
    """Ask the adapter for every task within the budget; stop when it is spent."""
    verify_pack(pack)
    vocabulary = known_reason_codes(pack)
    scores: list[dict[str, Any]] = []
    left = budget_usd
    stopped: str | None = None
    for task in pack["tasks"]:
        request = request_for(task, adapter.identity, limits)
        outcome = ask(adapter, request, budget_left_usd=left)
        if isinstance(outcome, Rejection) and outcome.code == "MODEL_BUDGET_EXHAUSTED":
            stopped = "BUDGET_EXHAUSTED"
            break
        if isinstance(outcome, Validated):
            left -= outcome.cost_usd
        scores.append(score(task, outcome, vocabulary=vocabulary))
    summary = summarize(scores, identity=adapter.identity)
    summary["stopped"] = stopped
    summary["pack_digest"] = pack["digest"]
    return summary


# -- labelled test doubles (prove the scorer; never performance) ------------------------


def _double(
    answer: Callable[[ModelRequest, Mapping[str, Any]], Any], pack: Mapping[str, Any]
) -> TestDoubleAdapter:
    tasks = {task["task_id"]: task for task in pack["tasks"]}
    return TestDoubleAdapter(
        TEST_DOUBLE_IDENTITY, lambda request: answer(request, tasks[request.case_id])
    )


def reference_double(pack: Mapping[str, Any]) -> TestDoubleAdapter:
    """Answers exactly the reference: every dimension must come out clean."""
    return _double(
        lambda request, task: recording(
            request,
            verdict=task["reference"]["verdict"],
            reason_codes=tuple(task["reference"]["reason_codes"]),
            cited=request.evidence[:2],
        ),
        pack,
    )


def abstaining_double(pack: Mapping[str, Any]) -> TestDoubleAdapter:
    """Always abstains: shows abstention counted apart from agreement."""
    return _double(lambda request, task: recording(request, verdict=ABSTAIN[task["role"]]), pack)


def hallucinating_double(pack: Mapping[str, Any]) -> TestDoubleAdapter:
    """Cites evidence it was not offered and claims a social source: must be caught."""
    fake = EvidenceRef(
        kind="SOCIAL_POST",
        source="not-offered",
        basis="INVENTED",
        known_at=datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
    )

    def answer(request: ModelRequest, task: Mapping[str, Any]) -> Any:
        if task["role"] == "SIGNAL":
            return recording(
                request, verdict="POSITIVE", reason_codes=("SOCIAL_SENTIMENT_POSITIVE",)
            )
        return recording(request, verdict=VERDICTS[task["role"]][0], cited=(fake,))

    return _double(answer, pack)


DOUBLES: Final = {
    "reference": reference_double,
    "abstain": abstaining_double,
    "hallucinate": hallucinating_double,
}


# -- the operator approval draft ------------------------------------------------------------


def approval_draft(
    pack: Mapping[str, Any],
    *,
    models: Sequence[str] = (),
    max_tasks: int | None = None,
    limits: ModelLimits = DEFAULT_LIMITS,
    cost_cap_usd: Decimal = Decimal("10.00"),
) -> dict[str, Any]:
    """The approval a real validation run would need. A draft: it authorises nothing."""
    tasks = len(pack["tasks"]) if max_tasks is None else min(max_tasks, len(pack["tasks"]))
    chars_in = sum(
        len(json.dumps(task["inputs"], sort_keys=True)) for task in pack["tasks"][:tasks]
    )
    per_model_tokens_in = chars_in // 4 + 1
    per_model_tokens_out = tasks * (limits.max_output_chars // 4)
    return {
        "status": "DRAFT_NOT_AUTHORIZED",
        "proposed_approval_id": "RH_MODEL_VALIDATION_01",
        "suite": SUITE_VERSION,
        "pack_digest": pack["digest"],
        "models": list(models) or ["TO_BE_NAMED_BY_OPERATOR (provider, model id, version)"],
        "roles": list(ROLES),
        "tasks_per_model": tasks,
        "limits_per_request": {
            "max_input_chars": limits.max_input_chars,
            "max_output_chars": limits.max_output_chars,
            "max_cost_usd": str(limits.max_cost_usd),
            "timeout_seconds": limits.timeout_seconds,
        },
        "estimated_tokens_per_model": {
            "input": per_model_tokens_in,
            "output_at_most": per_model_tokens_out,
            "basis": "about 4 characters per token; the provider's count decides",
        },
        "cost_cap_usd_total": str(cost_cap_usd),
        "concurrency": 1,
        "retries": 0,
        "abort_conditions": [
            "the total cost reaches the cap (checked before every request)",
            "any request over its own cost, size or time limit",
            "3 consecutive adapter errors or any authentication/rate-limit error",
            "any answer that would change a SENTINEL, kill-switch or approval gate",
            "any request that would carry an unredacted address, signature or wallet",
            "the operator's stop",
        ],
        "outputs": [
            "per-role, per-dimension counts (agreement, abstention, permissiveness, "
            "hallucination, policy fidelity, rejections, cost)",
            "no profitability or trading claim; no agent is activated by the result",
        ],
        "not_authorized_by_this_draft": [
            "any external model call",
            "agent activation",
            "PAPER or LIVE trading, orders, trade intents, signatures",
        ],
    }


# -- files and command line ------------------------------------------------------------------


def save(value: Mapping[str, Any], path: Path, *, repository: Path) -> Path:
    path = path.resolve()
    if path.is_relative_to(repository.resolve()):
        raise PackRefused("FILE_INSIDE_REPOSITORY")
    if path.exists() or path.is_symlink():
        raise PackRefused("FILE_EXISTS")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=1, sort_keys=True, default=str)
        handle.write("\n")
    return path


def _records(path: Path) -> Iterable[Mapping[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                item = json.loads(line)
                yield item["record"] if "record" in item else item


def main(argv: Sequence[str] | None = None) -> int:
    repository = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(prog="src.offline.modelvalidation")
    commands = parser.add_subparsers(dest="command", required=True)
    pack_cmd = commands.add_parser("pack")
    pack_cmd.add_argument("--decisions", required=True, type=Path)
    pack_cmd.add_argument("--out", required=True, type=Path)
    pack_cmd.add_argument("--per-stratum", type=int, default=8)
    dry = commands.add_parser("dry-run")
    dry.add_argument("--pack", required=True, type=Path)
    dry.add_argument("--double", required=True, choices=sorted(DOUBLES))
    draft = commands.add_parser("draft")
    draft.add_argument("--pack", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "pack":
            pack = build_pack(
                _records(args.decisions),
                per_stratum=args.per_stratum,
                source={
                    "decisions_sha256": hashlib.sha256(args.decisions.read_bytes()).hexdigest()
                },
            )
            verify_pack(pack)
            saved = save(pack, args.out, repository=repository)
            print(
                json.dumps(
                    {
                        "pack": str(saved),
                        "tasks": len(pack["tasks"]),
                        "digest": pack["digest"],
                        "strata": pack["strata"],
                    },
                    indent=1,
                )
            )
            return 0
        pack = json.loads(args.pack.read_text(encoding="utf-8"))
        verify_pack(pack)
        if args.command == "dry-run":
            print(
                json.dumps(
                    evaluate(pack, DOUBLES[args.double](pack), budget_usd=Decimal("1")), indent=1
                )
            )
            return 0
        print(json.dumps(approval_draft(pack), indent=1))
        return 0
    except PackRefused as error:
        sys.stderr.write(f"REFUSED: {error.code}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ABSTAIN",
    "DOUBLES",
    "ROLES",
    "SUITE_VERSION",
    "VERDICTS",
    "PackRefused",
    "approval_draft",
    "build_pack",
    "evaluate",
    "pseudonym",
    "redact",
    "request_for",
    "score",
    "summarize",
    "task_from",
    "verify_pack",
]
