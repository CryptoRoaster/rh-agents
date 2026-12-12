"""Issue #114: why a SELL was blocked, how long, and who has to decide. Diagnosis only.

SENTINEL refuses a SELL when the holder domain is unestablished
(`HOLDERS_UNKNOWN`), when holder metrics were not measured
(`HOLDER_METRICS_UNKNOWN`) or when the token's tradability is unknown
(`TOKEN_UNKNOWN`). The position then stays open (`EXIT_BLOCKED`) and is judged
again on every run. This module changes none of that: `src.risk.engine`
decides, unchanged, and nothing here can approve, override or relax a refusal.

What it adds is the distinction the open decision needs:

- `HOLDERS_UNKNOWN`, `HOLDER_METRICS_UNKNOWN` — **entry-quality data**: they say
  how good the market was to *enter*. For a sale the engine already ignores a
  *measured* concentration FAIL; only the unestablished domain still vetoes.
- `TOKEN_UNKNOWN` — **sale-feasibility data**: whether the token can be
  transferred and sold at all. Without it a sale may be impossible or unsafe.

and an escalation for positions that stay blocked: after `WATCH_RUNS`
consecutive blocked runs a WATCH, after `CRITICAL_RUNS` or `CRITICAL_AGE` a
CRITICAL that names the operator decision. Escalation never sells, never
overrides and never clears the block: `automatic_override` is always False.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final

POLICY_STATE: Final = "BLOCKING_UNCHANGED_PENDING_OPERATOR_DECISION"
WATCH_RUNS: Final = 3
CRITICAL_RUNS: Final = 10
CRITICAL_AGE: Final = timedelta(minutes=10)


class BlockClass(StrEnum):
    ENTRY_QUALITY_DATA = "ENTRY_QUALITY_DATA"
    SALE_FEASIBILITY_DATA = "SALE_FEASIBILITY_DATA"
    OTHER = "OTHER"


ISSUE_114: Final[dict[str, BlockClass]] = {
    "HOLDERS_UNKNOWN": BlockClass.ENTRY_QUALITY_DATA,
    "HOLDER_METRICS_UNKNOWN": BlockClass.ENTRY_QUALITY_DATA,
    "TOKEN_UNKNOWN": BlockClass.SALE_FEASIBILITY_DATA,
}
# What evidence would resolve each reason; the diagnosis path, not a fix.
RESOLVED_BY: Final[dict[str, str]] = {
    "HOLDERS_UNKNOWN": "a fresh holder-concentration check of the market snapshot",
    "HOLDER_METRICS_UNKNOWN": "a measured holder count and top-ten fraction",
    "TOKEN_UNKNOWN": "established tradability (contract check; later executor min-out "
    "and a simulated transfer, not available in Phase 0)",
}


def classify(reasons: Iterable[str]) -> dict[str, Any]:
    """Each refusal reason with its class; Issue #114 reasons named."""
    codes = list(dict.fromkeys(reasons))
    issue = [code for code in codes if code in ISSUE_114]
    return {
        "reasons": [
            {
                "code": code,
                "class": ISSUE_114.get(code, BlockClass.OTHER).value,
                "issue_114": code in ISSUE_114,
                "resolved_by": RESOLVED_BY.get(code),
            }
            for code in codes
        ],
        "issue_114_reasons": issue,
        "only_issue_114": bool(issue) and len(issue) == len(codes),
        "entry_quality_only": bool(issue)
        and all(ISSUE_114[code] == BlockClass.ENTRY_QUALITY_DATA for code in issue)
        and len(issue) == len(codes),
        "policy": POLICY_STATE,
    }


@dataclass(frozen=True)
class RunOutcome:
    """One run's result for one position: blocked (with reasons) or not."""

    run_at: datetime
    blocked: bool
    reasons: tuple[str, ...] = ()


def escalation(history: Sequence[RunOutcome], *, now: datetime) -> dict[str, Any]:
    """How long a position has been blocked, and the level that warrants."""
    ordered = sorted(history, key=lambda item: item.run_at)
    streak: list[RunOutcome] = []
    for item in reversed(ordered):
        if not item.blocked:
            break
        streak.append(item)
    streak.reverse()
    if not streak:
        return {
            "level": "NONE",
            "blocked_runs_consecutive": 0,
            "blocked_since": None,
            "automatic_override": False,
            "policy": POLICY_STATE,
        }
    since = streak[0].run_at
    age = now - since
    latest = classify(streak[-1].reasons)
    level = "BLOCKED"
    if len(streak) >= WATCH_RUNS:
        level = "WATCH"
    if len(streak) >= CRITICAL_RUNS or age >= CRITICAL_AGE:
        level = "CRITICAL"
    return {
        "level": level,
        "blocked_runs_consecutive": len(streak),
        "blocked_since": since.isoformat(),
        "blocked_seconds": round(age.total_seconds(), 3),
        "latest": latest,
        "operator_decision_required": level == "CRITICAL" and bool(latest["issue_114_reasons"]),
        "automatic_override": False,
        "policy": POLICY_STATE,
        "thresholds": {
            "watch_runs": WATCH_RUNS,
            "critical_runs": CRITICAL_RUNS,
            "critical_age_seconds": CRITICAL_AGE.total_seconds(),
        },
    }


ALTERNATIVES: Final = (
    {
        "id": "A_KEEP",
        "summary": "Keep all three blocking for SELL (today's behaviour) and add the "
        "escalation above.",
        "risk": "a position can stay open indefinitely while holder data is missing; "
        "losses run until data or the operator returns",
    },
    {
        "id": "B_SPLIT",
        "summary": "Holder reasons stop blocking SELL; TOKEN_UNKNOWN keeps blocking until "
        "the executor can bound a sale (min-out, simulated transfer).",
        "risk": "a sale proceeds on a market whose holder picture is unknown; acceptable "
        "only because holder data is an entry bar, and only with the liquidity, routing, "
        "token and accounting checks still binding",
    },
    {
        "id": "C_ESCALATE_THEN_DECIDE",
        "summary": "Keep blocking; on CRITICAL the operator decides per position "
        "(no automatic override), recorded in the ledger.",
        "risk": "needs an operator in time; until then identical to A",
    },
)


__all__ = [
    "ALTERNATIVES",
    "CRITICAL_AGE",
    "CRITICAL_RUNS",
    "ISSUE_114",
    "POLICY_STATE",
    "RESOLVED_BY",
    "WATCH_RUNS",
    "BlockClass",
    "RunOutcome",
    "classify",
    "escalation",
]
