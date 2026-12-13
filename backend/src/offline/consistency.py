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

Since v3 the price-path conflict `PRICE_ACCELERATING_WITH_OUTFLOW` is analysed
too (`price_step`): the acceleration is read on the path's last step, the
outflow over the whole path. On that last step:

- the real quote reserves did not fall: WINDOW_MISMATCH (two windows compared);
- they fell while the price rose, on a curve that moves its reserves beyond
  its trades (`is_mayhem_mode` or an observed reserve adjustment):
  MODEL_VARIANT_RESERVE_ADJUSTMENT, a property of the curve, not of the data;
- they fell while the price rose on a STANDARD curve: DATA_INCONSISTENT, since
  the constant product cannot do that; the reads themselves are in question;
- variant unknown or fewer than two reads: UNRESOLVED / NOT_COMPARABLE.

Every cause is also given an origin (`ORIGIN`): MEASUREMENT (windows, timing,
coverage), MODEL (the curve variant), DATA (the evidence contradicts the
validated model), GENUINE (aligned and covered, still opposite) or UNRESOLVED.
So FUSE separates model and data questions from genuine contradictions.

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

ORIGIN: Final = {
    "WINDOW_MISMATCH": "MEASUREMENT",
    "TIME_OFFSET": "MEASUREMENT",
    "PARTIAL_COVERAGE": "MEASUREMENT",
    "MODEL_VARIANT_RESERVE_ADJUSTMENT": "MODEL",
    "DATA_INCONSISTENT": "DATA",
    "GENUINE_CONTRADICTION": "GENUINE",
    "UNRESOLVED": "UNRESOLVED",
    "NOT_COMPARABLE": "UNRESOLVED",
}

VERSION: Final = "cross-agent-consistency-v3"


def price_step(view: CaseView) -> dict[str, Any]:
    """The last step between two of our curve reads: price change and real quote change."""
    reads: dict[int, Any] = {}
    for item in view.all("CURVE_READ"):
        slot = item.facts.get("slot")
        if item.status == "DECODED" and isinstance(slot, int):
            reads.setdefault(slot, item)
    ordered = [reads[slot] for slot in sorted(reads)]
    usable = []
    for item in ordered:
        quote = market._decimal(item.facts.get("virtual_quote_reserves"))
        token = market._decimal(item.facts.get("virtual_token_reserves"))
        real = market._decimal(item.facts.get("real_quote_reserves"))
        if quote and token and real is not None and quote > 0 and token > 0:
            usable.append((item, quote / token, real))
    if len(usable) < 2:
        return {"status": "NOT_COMPARABLE", "cause": "NOT_COMPARABLE"}
    (first, p0, r0), (last, p1, r1) = usable[-2], usable[-1]
    model = market.curve_model_check(view)
    variant = model.get("curve_variant")
    adjusting = model.get("status") == market.MODEL_ADJUSTED or variant == market.VARIANT_MAYHEM
    if r1 >= r0:
        cause = "WINDOW_MISMATCH"
    elif p1 <= p0:
        cause = "WINDOW_MISMATCH"
    elif adjusting:
        cause = "MODEL_VARIANT_RESERVE_ADJUSTMENT"
    elif variant == market.VARIANT_STANDARD:
        cause = "DATA_INCONSISTENT"
    else:
        cause = "UNRESOLVED"
    return {
        "status": "ANALYSED",
        "cause": cause,
        "last_step_slots": [first.facts["slot"], last.facts["slot"]],
        "last_step_price_change": market._q(p1 / p0 - 1),
        "last_step_real_quote_change_sol": str((r1 - r0) / market.LAMPORTS_PER_SOL),
        "curve_variant": variant,
    }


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
        cause = CAUSE.get(reconciled["status"], "UNRESOLVED")
        analysis.append(
            {
                "conflict": "TRADE_FLOW_VS_CURVE_RESERVES",
                "cause": cause,
                "origin": ORIGIN[cause],
                "reconciliation": reconciled,
            }
        )
    if view is not None and "PRICE_ACCELERATING_WITH_OUTFLOW" in conflicts:
        step = price_step(view)
        analysis.append(
            {
                "conflict": "PRICE_ACCELERATING_WITH_OUTFLOW",
                "cause": step["cause"],
                "origin": ORIGIN[step["cause"]],
                "price_step": step,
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


__all__ = ["CAUSE", "ORIGIN", "VERSION", "LookAheadError", "check", "price_step"]
