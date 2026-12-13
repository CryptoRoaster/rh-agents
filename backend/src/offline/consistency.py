"""Cross-agent evidence checks for one case: no look-ahead, and where findings disagree.

Run after every specialist has assessed the same point-in-time view, before
the record is written to the ledger:

- **look-ahead**: every evidence reference of every finding must have been
  known by the decision instant. A violation is a defect of this system, not a
  finding about the token: `LookAheadError` stops the replay.
- **conflicts**: pairs of findings that point in different directions (e.g.
  ORBIT sees net buying while the curve's own reserves fell). Recorded for FUSE
  and the reader; nothing is resolved here and no verdict changes.
- **agreements**: independent sources that say the same (e.g. trade flow and
  curve reserves both show inflow).
- **coverage**: which role had which evidence at all, so a case with thin
  evidence cannot look like a confident one.

Since v2 every trade-flow-versus-curve conflict is analysed on the case's own
evidence (`src.offline.market.reconcile`) and given a cause:

- WINDOW_MISMATCH: on the interval both cover, trades and reserves agree; the
  disagreement came from comparing different measurement windows;
- TIME_OFFSET: fewer than two curve reads fall inside the trade horizon, so
  the two cannot be put on one interval;
- PARTIAL_COVERAGE: the aligned interval was not read completely (sampled,
  truncated or unread time), so the trade side is a lower bound;
- GENUINE_CONTRADICTION: aligned, completely covered, and still opposite signs;
- UNRESOLVED: aligned and covered, same sign but amounts that do not add up,
  or trades in the boundary slots that cannot be ordered against the read.

Price normalisation and virtual reserves are checked and named as not a cause:
both sides are lamports of quote moved, compared on real reserves. Nothing is
resolved into a verdict; the raw conflict codes stay as they were.
"""

from datetime import datetime
from typing import Any, Final

from src.offline import market
from src.offline.findings import AgentFinding
from src.offline.pointintime import CaseView

CAUSE: Final = {
    "CONSISTENT_ON_ALIGNED_INTERVAL": "WINDOW_MISMATCH",
    "TIME_OFFSET": "TIME_OFFSET",
    "PARTIAL_COVERAGE": "PARTIAL_COVERAGE",
    "GENUINE_CONTRADICTION": "GENUINE_CONTRADICTION",
    "MAGNITUDE_MISMATCH": "UNRESOLVED",
    "SAME_SLOT_ORDER_UNKNOWN": "UNRESOLVED",
    "NOT_COMPARABLE": "NOT_COMPARABLE",
}

VERSION: Final = "cross-agent-consistency-v2"


class LookAheadError(RuntimeError):
    """A finding cites evidence known after its decision instant."""


def check(
    found: dict[str, AgentFinding], decided_at: datetime, view: CaseView | None = None
) -> dict[str, Any]:
    for role, finding in found.items():
        for ref in finding.evidence:
            if ref.known_at > decided_at:
                raise LookAheadError(
                    f"{role} cites {ref.kind} known at {ref.known_at.isoformat()} "
                    f"after the instant {decided_at.isoformat()}"
                )
    conflicts: list[str] = []
    agreements: list[str] = []
    orbit = set(found["ORBIT"].reason_codes) if "ORBIT" in found else set()
    if "TRADE_FLOW_NET_BUYING" in orbit and "CURVE_NET_OUTFLOW" in orbit:
        conflicts.append("TRADE_FLOW_VS_CURVE_RESERVES")
    if "TRADE_FLOW_NET_SELLING" in orbit and "CURVE_NET_INFLOW" in orbit:
        conflicts.append("TRADE_FLOW_VS_CURVE_RESERVES")
    if "TRADE_FLOW_NET_BUYING" in orbit and "CURVE_NET_INFLOW" in orbit:
        agreements.append("TRADE_FLOW_AND_CURVE_SHOW_INFLOW")
    if "TRADE_FLOW_NET_SELLING" in orbit and "CURVE_NET_OUTFLOW" in orbit:
        agreements.append("TRADE_FLOW_AND_CURVE_SHOW_OUTFLOW")
    atlas = found.get("ATLAS")
    if found.get("ORBIT") and found["ORBIT"].verdict == "INTERESTING" and atlas:
        if atlas.verdict == "BLOCKED":
            conflicts.append("ORBIT_INTERESTING_ATLAS_BLOCKED")
        if "CREATOR_SOLD_EARLY_REVIEW" in atlas.reason_codes:
            conflicts.append("ORBIT_INTERESTING_CREATOR_SOLD")
    vector = found.get("VECTOR")
    if vector and "PRICE_PATH_ACCELERATING" in vector.reason_codes and "CURVE_NET_OUTFLOW" in orbit:
        conflicts.append("PRICE_ACCELERATING_WITH_OUTFLOW")
    coverage = {
        role: {
            "evidence_refs": len(finding.evidence),
            "data_gaps": len(finding.data_gaps),
        }
        for role, finding in sorted(found.items())
    }
    analysis: list[dict[str, Any]] = []
    if view is not None and "TRADE_FLOW_VS_CURVE_RESERVES" in conflicts:
        reconciled = market.reconcile(view)
        analysis.append(
            {
                "conflict": "TRADE_FLOW_VS_CURVE_RESERVES",
                "cause": CAUSE.get(reconciled["status"], "UNRESOLVED"),
                "reconciliation": reconciled,
            }
        )
    return {
        "version": VERSION,
        "lookahead_violations": 0,
        "conflicts": sorted(set(conflicts)),
        "conflict_analysis": analysis,
        "agreements": sorted(set(agreements)),
        "coverage": coverage,
    }


__all__ = ["CAUSE", "VERSION", "LookAheadError", "check"]
