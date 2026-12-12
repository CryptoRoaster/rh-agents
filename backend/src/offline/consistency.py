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
"""

from datetime import datetime
from typing import Any, Final

from src.offline.findings import AgentFinding

VERSION: Final = "cross-agent-consistency-v1"


class LookAheadError(RuntimeError):
    """A finding cites evidence known after its decision instant."""


def check(found: dict[str, AgentFinding], decided_at: datetime) -> dict[str, Any]:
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
    return {
        "version": VERSION,
        "lookahead_violations": 0,
        "conflicts": sorted(set(conflicts)),
        "agreements": sorted(set(agreements)),
        "coverage": coverage,
    }


__all__ = ["VERSION", "LookAheadError", "check"]
