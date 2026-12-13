"""Evidence depth for one case, computed from what was known at the decision instant.

Everything here reads a `CaseView` only, so nothing known after the instant can
enter (the view admits observations by `known_at`). The Solana side may not be
imported (`tests/offline/test_safety.py`), so the few rules shared with it are
restated and pinned against drift by tests.

- **curve path** (VECTOR, ANCHOR, ORBIT): the series of our own decoded curve
  reads. Price is the curve's marginal price (virtual quote / virtual token
  reserves, lamports per raw token: MEASURED inputs, DERIVED value). Net SOL
  flow into the curve between reads is the change of its real quote reserves:
  a DERIVED proxy of buying minus selling, never a trade count.
- **trade flow** (ORBIT, SIGNAL, VECTOR): TRADE observations, deduplicated by
  (signature, event index), a confirmed copy preferred to a stream claim,
  windows marked incomplete when a TRADE_COVERAGE_GAP overlaps them or no
  coverage was recorded. The recorded runs hold no trades: then the flow is
  absent, and says so.
- **holder series** (ATLAS, SENTINEL): concentration at detection and its
  change over the admissible holder reads.
- **analytical size check** (ANCHOR): what a constant-product curve with the
  read's virtual reserves would give for reference sizes. A model of the curve,
  not a quote: fees, slippage beyond the curve, other trades and latency are
  excluded and listed as unknown.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from src.offline.contract import Observation
from src.offline.pointintime import CaseView

RULES_VERSION: Final = "offline-evidence-depth-v1"
LAMPORTS_PER_SOL: Final = Decimal(1_000_000_000)
# Reference sizes for the analytical size check, in SOL. Not a proposed size.
REFERENCE_SIZES_SOL: Final = (Decimal("0.1"), Decimal("0.5"), Decimal("1"))
# A read gap longer than this makes the path "sparse" (reads were not regular).
SPARSE_GAP: Final = timedelta(seconds=150)
# Restated from src.solana.evidence.holders (pinned by tests/offline).
DETECTION_READ_WITHIN: Final = timedelta(seconds=60)
TREND_THRESHOLD: Final = Decimal("0.05")


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def _q(value: Decimal, places: str = "0.0001") -> str:
    return str(value.quantize(Decimal(places)))


def _instant(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.utcoffset() is not None else None


def _ref(item: Observation) -> str:
    return f"{item.kind}:{item.source}:{item.known_at.isoformat()}"


def curve_path(view: CaseView) -> dict[str, Any]:
    reads: dict[Any, Observation] = {}
    for item in view.all("CURVE_READ"):
        if item.status != "DECODED":
            continue
        slot = item.facts.get("slot")
        reads.setdefault(slot if slot is not None else item.known_at, item)
    ordered = sorted(
        reads.values(),
        key=lambda item: (item.facts.get("slot") or 0, item.known_at),
    )
    points = []
    for item in ordered:
        quote = _decimal(item.facts.get("virtual_quote_reserves"))
        token = _decimal(item.facts.get("virtual_token_reserves"))
        real = _decimal(item.facts.get("real_quote_reserves"))
        if not quote or not token or quote <= 0 or token <= 0:
            continue
        points.append((item, quote / token, real))
    gaps: list[str] = []
    if len(points) < 2:
        gaps.append("PRICE_PATH_SINGLE_POINT" if points else "PRICE_PATH_NO_POINT")
    result: dict[str, Any] = {
        "rules": RULES_VERSION,
        "basis": "DERIVED",
        "inputs_basis": "MEASURED",
        "points": len(points),
        "price_unit": "LAMPORTS_PER_RAW_TOKEN",
        "evidence": [_ref(item) for item, _, _ in points[-8:]],
    }
    if not points:
        result["gaps"] = gaps
        return result
    first, last = points[0], points[-1]
    span = last[0].known_at - first[0].known_at
    if any(
        later[0].known_at - earlier[0].known_at > SPARSE_GAP
        for earlier, later in zip(points, points[1:], strict=False)
    ):
        gaps.append("PRICE_PATH_SPARSE")
    result.update(
        {
            "first_price": str(first[1]),
            "last_price": str(last[1]),
            "span_seconds": round(span.total_seconds(), 3),
            "latest_age_seconds": round(view.age(last[0]).total_seconds(), 3),
            "curve_complete": last[0].facts.get("complete"),
        }
    )
    if len(points) >= 2:
        change = last[1] / first[1] - 1
        peak = points[0][1]
        drawdown = Decimal(0)
        for _, price, _ in points:
            peak = max(peak, price)
            drawdown = min(drawdown, price / peak - 1)
        result["price_change"] = _q(change)
        result["max_drawdown"] = _q(drawdown)
        steps = [
            (later[1] / earlier[1] - 1)
            / Decimal(max(1.0, (later[0].known_at - earlier[0].known_at).total_seconds()) / 60)
            for earlier, later in zip(points, points[1:], strict=False)
        ]
        result["change_per_minute_steps"] = [_q(step) for step in steps[-4:]]
        if len(steps) >= 2:
            result["acceleration"] = (
                "ACCELERATING"
                if steps[-1] > steps[-2] and steps[-1] > 0
                else "DECELERATING"
                if steps[-1] < steps[-2]
                else "STEADY"
            )
        else:
            gaps.append("ACCELERATION_NEEDS_THREE_POINTS")
        if first[2] is not None and last[2] is not None:
            result["net_quote_inflow_sol"] = str((last[2] - first[2]) / LAMPORTS_PER_SOL)
            result["net_inflow_basis"] = "DERIVED_FROM_RESERVES (buys minus sells, not counts)"
    result["gaps"] = gaps
    return result


def trade_events(
    view: CaseView,
) -> tuple[list[Observation], set[tuple[str, int]], int]:
    """Admitted TRADE observations, one per (signature, event index).

    A confirmed (MEASURED) copy is preferred to a stream claim; copies of the
    same rank that disagree are excluded as conflicting, never guessed between.
    Returns the events in chain order, the conflicting keys and the number of
    duplicate copies dropped.
    """
    rank = {"PROVIDER_STATED": 0, "MEASURED": 1}
    groups: dict[tuple[str, int], list[Observation]] = {}
    for item in view.all("TRADE"):
        key = (str(item.facts.get("signature")), int(item.facts.get("event_index") or 0))
        groups.setdefault(key, []).append(item)
    chosen: dict[tuple[str, int], Observation] = {}
    conflicts: set[tuple[str, int]] = set()
    duplicates = 0
    for key, copies in groups.items():
        best = max(rank.get(item.basis, -1) for item in copies)
        top = [item for item in copies if rank.get(item.basis, -1) == best]
        if len({item.facts.get("payload_sha256") for item in top}) > 1:
            conflicts.add(key)
            continue
        chosen[key] = top[0]
        duplicates += len(copies) - 1
    events = sorted(
        chosen.values(),
        key=lambda item: (item.facts.get("slot") or 0, int(item.facts.get("event_index") or 0)),
    )
    return events, conflicts, duplicates


def trade_flow(view: CaseView, *, creator: str | None) -> dict[str, Any]:
    trades = view.all("TRADE")
    gaps = view.all("TRADE_COVERAGE_GAP")
    covered = view.all("TRADE_COVERAGE")
    if not trades and not gaps and not covered:
        return {
            "rules": RULES_VERSION,
            "available": False,
            "gaps": ["TRADE_FLOW_NOT_CAPTURED"],
        }
    events, conflicts, duplicates = trade_events(view)
    buys = [item for item in events if item.facts.get("side") == "BUY"]
    sells = [item for item in events if item.facts.get("side") == "SELL"]

    def quote(items: Sequence[Observation]) -> Decimal:
        return sum(
            (_decimal(item.facts.get("quote_raw")) or Decimal(0) for item in items), Decimal(0)
        )

    by_buyer: dict[str, Decimal] = {}
    for item in buys:
        trader = item.facts.get("trader")
        if isinstance(trader, str):
            by_buyer[trader] = by_buyer.get(trader, Decimal(0)) + (
                _decimal(item.facts.get("quote_raw")) or Decimal(0)
            )
    buy_quote, sell_quote = quote(buys), quote(sells)
    incomplete = sorted({f"GAP_{item.status}" for item in gaps})
    # Complete only when a recorded coverage interval spans detection to the instant.
    start, end = view.launch.first_detected_at, view.decision_at
    spans = [
        (_instant(item.facts.get("start")), _instant(item.facts.get("end")) or end)
        for item in covered
    ]
    if not any(lo is not None and lo <= start and hi >= end for lo, hi in spans):
        incomplete.append("COVERAGE_NOT_RECORDED_FOR_CASE")
    return {
        "rules": RULES_VERSION,
        "available": True,
        "basis": "DERIVED",
        "inputs_by_basis": {
            basis: sum(1 for item in events if item.basis == basis)
            for basis in sorted({item.basis for item in events})
        },
        "trades": len(events),
        "buys": len(buys),
        "sells": len(sells),
        "buy_quote_raw": str(buy_quote),
        "sell_quote_raw": str(sell_quote),
        "unique_buyers": len(by_buyer),
        "unique_sellers": len(
            {
                item.facts.get("trader")
                for item in sells
                if isinstance(item.facts.get("trader"), str)
            }
        ),
        "top_buyer_share": None
        if buy_quote <= 0 or not by_buyer
        else _q(max(by_buyer.values()) / buy_quote),
        "creator_sells": sum(
            1 for item in sells if creator is not None and item.facts.get("trader") == creator
        ),
        "duplicates_dropped": duplicates,
        "conflicts": len(conflicts),
        "complete": not incomplete and not conflicts,
        "incomplete_reasons": incomplete + (["CONFLICTING_EVENTS_EXCLUDED"] if conflicts else []),
        "evidence": [_ref(item) for item in events[-8:]],
        "gaps": [],
    }


def holder_series(view: CaseView) -> dict[str, Any]:
    reads = [item for item in view.all("HOLDER_READ") if item.status == "DECODED"]
    if not reads:
        return {"rules": RULES_VERSION, "reads": 0, "gaps": ["NO_HOLDER_READ_KNOWN"]}
    first, last = reads[0], reads[-1]
    delay = first.known_at - view.launch.first_detected_at
    top_first = _decimal(first.facts.get("top10_share_excl_curve"))
    top_last = _decimal(last.facts.get("top10_share_excl_curve"))
    gaps: list[str] = ["LARGEST_ACCOUNTS_ONLY"]
    if delay > DETECTION_READ_WITHIN:
        gaps.append("FIRST_READ_LATE")
    if len(reads) == 1:
        gaps.append("SINGLE_READ")
    direction = "UNKNOWN"
    change = None
    if len(reads) > 1 and top_first is not None and top_last is not None:
        delta = top_last - top_first
        change = str(delta)
        direction = (
            "RISING"
            if delta >= TREND_THRESHOLD
            else "FALLING"
            if delta <= -TREND_THRESHOLD
            else "STABLE"
        )
    return {
        "rules": RULES_VERSION,
        "basis": "DERIVED",
        "inputs_basis": "MEASURED",
        "reads": len(reads),
        "first_read_delay_seconds": round(delay.total_seconds(), 3),
        "at_detection_top10_share": None
        if delay > DETECTION_READ_WITHIN or top_first is None
        else str(top_first),
        "latest_top10_share": None if top_last is None else str(top_last),
        "top10_change": change,
        "top10_direction": direction,
        "latest_age_seconds": round(view.age(last).total_seconds(), 3),
        "evidence": [_ref(item) for item in reads[-4:]],
        "gaps": gaps,
    }


def size_check(view: CaseView) -> dict[str, Any]:
    """Constant-product output for reference sizes on the newest curve read."""
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    if not reads:
        return {"rules": RULES_VERSION, "available": False, "gaps": ["NO_CURVE_READ"]}
    newest = reads[-1]
    quote = _decimal(newest.facts.get("virtual_quote_reserves"))
    token = _decimal(newest.facts.get("virtual_token_reserves"))
    real_token = _decimal(newest.facts.get("real_token_reserves"))
    if not quote or not token or quote <= 0 or token <= 0:
        return {"rules": RULES_VERSION, "available": False, "gaps": ["CURVE_RESERVES_MISSING"]}
    price = quote / token
    rows = []
    for size in REFERENCE_SIZES_SOL:
        amount_in = size * LAMPORTS_PER_SOL
        out = token - (quote * token) / (quote + amount_in)
        capped = real_token is not None and out > real_token
        effective = amount_in / out if out > 0 else None
        rows.append(
            {
                "size_sol": str(size),
                "tokens_out_raw": str(out.quantize(Decimal(1))),
                "exceeds_real_token_reserves": capped,
                "price_impact": None if effective is None else _q(effective / price - 1),
            }
        )
    return {
        "rules": RULES_VERSION,
        "available": True,
        "basis": "DERIVED",
        "model": "CONSTANT_PRODUCT_ON_VIRTUAL_RESERVES",
        "label": "analytical curve model, not a quote; no order or size is proposed",
        "read_age_seconds": round(view.age(newest).total_seconds(), 3),
        "reference_sizes": rows,
        "unknown": ["FEES", "SLIPPAGE_BEYOND_CURVE", "OTHER_TRADES", "LATENCY", "USD_VALUE"],
        "evidence": [_ref(newest)],
    }


def creator_links(view: CaseView) -> dict[str, Any]:
    funding = view.funding
    if view.creator is None:
        return {"rules": RULES_VERSION, "creator_known": False, "coverage": "UNKNOWN"}
    checkpoint = funding.checkpoint
    coverage = (
        "UNKNOWN"
        if not funding.wallet_memory_available or checkpoint is None
        else "COMPLETE"
        if (checkpoint.coverage or "") in {"COMPLETE", "HISTORY_COMPLETE"}
        else "PARTIAL"
    )
    return {
        "rules": RULES_VERSION,
        "creator_known": True,
        "creator_basis": view.creator.basis,
        "coverage": coverage,
        "complete_history_claimed": coverage == "COMPLETE",
        "prior_launches_known": view.prior_creator_launches,
        "direct_funders": [
            {"funder": edge.source, "relation": edge.relation, "status": "EVIDENCED"}
            for edge in funding.incoming[:12]
        ],
        "indirect_funders": [
            {"funder": source, "via": via, "status": "EVIDENCED"}
            for source, via in funding.indirect[:12]
        ],
        "hypotheses": [
            {
                "code": "SHARED_FUNDER",
                "status": "HYPOTHESIS",
                "funder": funder,
                "other_creators": count,
            }
            for funder, count in funding.shared_funders
        ],
        "knowledge_mode": view.mode.value,
    }


def depth(view: CaseView) -> dict[str, Any]:
    """The whole evidence-depth picture of one case at its instant."""
    return {
        "rules": RULES_VERSION,
        "decision_at": view.decision_at.isoformat(),
        "curve_path": curve_path(view),
        "trade_flow": trade_flow(
            view, creator=None if view.creator is None else view.creator.address
        ),
        "holders": holder_series(view),
        "size_check": size_check(view),
        "creator": creator_links(view),
    }


def latest_known(view: CaseView) -> datetime | None:
    """The newest instant any admitted observation was known (for look-ahead checks)."""
    return max((item.known_at for item in view.observations), default=None)


__all__ = [
    "DETECTION_READ_WITHIN",
    "REFERENCE_SIZES_SOL",
    "RULES_VERSION",
    "TREND_THRESHOLD",
    "creator_links",
    "curve_path",
    "depth",
    "holder_series",
    "latest_known",
    "size_check",
    "trade_events",
    "trade_flow",
]
