"""Point-in-time market evidence on one price basis: history, flow coverage, reconciliation.

Everything reads a `CaseView` only, so nothing known after the instant enters.

**Price basis.** A bonding-curve price is quote over base. Our curve reads and
the observed trades carry the same two numbers, the curve's *virtual* quote
reserves (lamports) and virtual token reserves (raw token units), so both give
the curve's marginal price in LAMPORTS_PER_RAW_TOKEN: for a read the reserves
it read, for a trade the reserves the trade left (the trade event reports the
post-trade state). That is one basis, so trade and curve prices are merged
without conversion. A trade's own average price (quote amount over base
amount) is a different quantity, an execution average, and is kept apart.

Normalising to SOL_PER_TOKEN needs the mint's decimals from our own mint read
known by the instant; without it the raw basis is kept and the gap is stated.
There is no USD anywhere: no SOL/USD rate was recorded and none is invented.
The previous gap `MARKET_HISTORY_PRICE_BASIS_MISMATCH` came from comparing this
SOL basis with the live VECTOR gate's USD requirement; the offline Solana setup
rules below work in the SOL basis and say so.

**Flow coverage.** The depth collector's trade windows say, per window, whether
every trade was read (COVERED), whether the curve was unchanged so signatures
were not read (CURVE_UNCHANGED_NOT_READ: net flow zero, the trade count not
measured), or whether the read was sampled or truncated. Unread time is
UNCOVERED. Missing trades are never counted as zero: only a COVERED window
proves "no trade", and a quiet window proves only "no net change".

**Reconciliation.** Trade flow and the curve's reserves are compared on the
*same* interval: the trades between two of our curve reads (by slot) must add up
to the change in the curve's real quote reserves. That separates a measurement
window mismatch from partial coverage and from a genuine contradiction.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from src.offline.contract import Observation
from src.offline.evidence import trade_events
from src.offline.pointintime import CaseView

RULES_VERSION: Final = "offline-market-evidence-v1"
LAMPORTS_PER_SOL: Final = Decimal(1_000_000_000)
RAW_UNIT: Final = "LAMPORTS_PER_RAW_TOKEN"
SOL_UNIT: Final = "SOL_PER_TOKEN"
# Window classes, strongest first. A second is attributed to the strongest
# class of any admitted window covering it.
COMPLETE: Final = "COMPLETE"
QUIET: Final = "QUIET_NET_ZERO"
SAMPLED: Final = "SAMPLED"
TRUNCATED: Final = "TRUNCATED"
OTHER_GAP: Final = "GAP_OTHER"
UNCOVERED: Final = "UNCOVERED"
RANK: Final = {COMPLETE: 5, QUIET: 4, SAMPLED: 3, TRUNCATED: 2, OTHER_GAP: 1}
GAP_CLASS: Final = {
    "CURVE_UNCHANGED_NOT_READ": QUIET,
    "SAMPLED": SAMPLED,
    "PAGE_TRUNCATED": TRUNCATED,
}
# Coverage of a case at its instant.
FLOW_NOT_CAPTURED: Final = "NOT_CAPTURED"
FLOW_COMPLETE: Final = "COMPLETE"
FLOW_NET_ONLY: Final = "NET_FLOW_ONLY"
FLOW_PARTIAL: Final = "PARTIAL"
FLOW_UNKNOWN: Final = "COVERAGE_UNKNOWN"
# Relative tolerance for "the trades add up to the reserve change" and for the
# constant-product invariant: integer rounding of on-chain arithmetic only.
TOLERANCE: Final = Decimal("0.000001")


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def _instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.utcoffset() is not None else None


def _q(value: Decimal, places: str = "0.0001") -> str:
    return str(value.quantize(Decimal(places)))


def _seconds(delta: timedelta) -> float:
    return round(delta.total_seconds(), 3)


@dataclass(frozen=True)
class PricePoint:
    """One state of the curve: when it held, when we knew it, and its reserves."""

    at: datetime
    known_at: datetime
    slot: int | None
    source: str  # TRADE or CURVE_READ
    virtual_quote: Decimal
    virtual_token: Decimal
    real_quote: Decimal | None
    # The newest instant this same state was known to still hold (a later read
    # of unchanged reserves confirms it); equal to `known_at` until then.
    seen_known_at: datetime

    @property
    def price(self) -> Decimal:
        return self.virtual_quote / self.virtual_token


def decimals(view: CaseView) -> int | None:
    """The mint's decimals from our own decoded mint read known by the instant."""
    for item in reversed(view.all("MINT_READ")):
        value = item.facts.get("decimals")
        if item.status == "DECODED" and isinstance(value, int) and 0 <= value <= 18:
            return value
    return None


def sol_per_token(price: Decimal, places: int) -> Decimal:
    """LAMPORTS_PER_RAW_TOKEN to SOL_PER_TOKEN: x 10^decimals / 10^9."""
    return price * (Decimal(10) ** places) / LAMPORTS_PER_SOL


def _point(item: Observation, at: datetime) -> PricePoint | None:
    quote = _decimal(item.facts.get("virtual_quote_reserves"))
    token = _decimal(item.facts.get("virtual_token_reserves"))
    if quote is None or token is None or quote <= 0 or token <= 0:
        return None
    slot = item.facts.get("slot")
    return PricePoint(
        at=at,
        known_at=item.known_at,
        slot=slot if isinstance(slot, int) else None,
        source=item.kind,
        virtual_quote=quote,
        virtual_token=token,
        real_quote=_decimal(item.facts.get("real_quote_reserves")),
        seen_known_at=item.known_at,
    )


def points(view: CaseView) -> list[PricePoint]:
    """Every admitted curve state, in chain order, consecutive equal states merged.

    A trade's state holds from its event time (the trade's own timestamp, or the
    instant we knew it when that is missing); a read's from when it was read.
    """
    found: list[PricePoint] = []
    events, _, _ = trade_events(view)
    for item in events:
        point = _point(item, item.event_time or item.known_at)
        if point is not None:
            found.append(point)
    for item in view.all("CURVE_READ"):
        if item.status != "DECODED":
            continue
        point = _point(item, item.known_at)
        if point is not None:
            found.append(point)
    found.sort(key=lambda p: (p.slot if p.slot is not None else -1, p.at, p.source))
    merged: list[PricePoint] = []
    for point in found:
        if merged and (point.virtual_quote, point.virtual_token) == (
            merged[-1].virtual_quote,
            merged[-1].virtual_token,
        ):
            merged[-1] = replace(
                merged[-1], seen_known_at=max(merged[-1].seen_known_at, point.known_at)
            )
            continue
        merged.append(point)
    return merged


def coverage(view: CaseView, *, until: datetime | None = None) -> dict[str, Any]:
    """How completely trades were read from detection to the newest admitted window.

    Seconds per class over [first window start, newest window end]; the time
    after the newest window up to the instant is the horizon lag, never covered.
    """
    windows: list[tuple[datetime, datetime, str]] = []
    for item in view.all("TRADE_COVERAGE"):
        start = _instant(item.facts.get("window_start")) or _instant(item.facts.get("start"))
        end = _instant(item.facts.get("end"))
        if start is not None and end is not None and end > start:
            windows.append((start, end, COMPLETE))
    for item in view.all("TRADE_COVERAGE_GAP"):
        start, end = _instant(item.facts.get("start")), _instant(item.facts.get("end"))
        if start is not None and end is not None and end > start:
            windows.append((start, end, GAP_CLASS.get(item.status or "", OTHER_GAP)))
    trades = bool(view.all("TRADE"))
    if not windows:
        return {
            "rules": RULES_VERSION,
            "status": FLOW_UNKNOWN if trades else FLOW_NOT_CAPTURED,
            "windows": 0,
            "note": "trades without recorded windows: counts are lower bounds"
            if trades
            else "no trade read for this launch: missing, never zero",
        }
    detected = view.launch.first_detected_at
    lo = min(start for start, _, _ in windows)
    hi = max(end for _, end, _ in windows)
    if until is not None:
        hi = min(hi, until)
    cuts = sorted({lo, hi, *(t for s, e, _ in windows for t in (s, e) if lo <= t <= hi)})
    seconds: dict[str, float] = {}
    for left, right in zip(cuts, cuts[1:], strict=False):
        over = [kind for start, end, kind in windows if start <= left and end >= right]
        kind = max(over, key=lambda k: RANK[k]) if over else UNCOVERED
        seconds[kind] = seconds.get(kind, 0.0) + (right - left).total_seconds()
    partial = any(seconds.get(kind) for kind in (SAMPLED, TRUNCATED, OTHER_GAP, UNCOVERED))
    late_start = lo > detected
    status = (
        FLOW_PARTIAL
        if partial or late_start
        else FLOW_NET_ONLY
        if seconds.get(QUIET)
        else FLOW_COMPLETE
    )
    return {
        "rules": RULES_VERSION,
        "status": status,
        "windows": len(windows),
        "observed_from": lo.isoformat(),
        "observed_to": hi.isoformat(),
        "starts_before_detection": not late_start,
        "observed_to_after_detection_seconds": _seconds(hi - detected),
        "horizon_lag_seconds": _seconds(view.decision_at - hi),
        "seconds_by_class": {key: round(value, 3) for key, value in sorted(seconds.items())},
        "counts_are": "exact"
        if status == FLOW_COMPLETE
        else "lower bounds (quiet windows prove net zero only)"
        if status == FLOW_NET_ONLY
        else "lower bounds (sampled, truncated or unread time)",
    }


def history(view: CaseView) -> dict[str, Any]:
    """The merged price history in one basis, with what it can and cannot show."""
    merged = points(view)
    places = decimals(view)
    result: dict[str, Any] = {
        "rules": RULES_VERSION,
        "basis": "DERIVED",
        "inputs_basis": "MEASURED",
        "price_unit": RAW_UNIT,
        "normalized_unit": None if places is None else SOL_UNIT,
        "decimals": places,
        "decimals_basis": None if places is None else "MEASURED (our mint read)",
        "usd": "NOT_AVAILABLE (no SOL/USD rate recorded; none invented)",
        "states": len(merged),
        "trade_states": sum(1 for p in merged if p.source == "TRADE"),
        "curve_read_states": sum(1 for p in merged if p.source == "CURVE_READ"),
        "gaps": [] if places is not None else ["DECIMALS_UNKNOWN_RAW_BASIS_KEPT"],
    }
    if not merged:
        result["gaps"].append("NO_PRICE_STATE")
        return result
    first, last = merged[0], merged[-1]
    high = max(p.price for p in merged)
    low = min(p.price for p in merged)
    peak = first.price
    drawdown = Decimal(0)
    for point in merged:
        peak = max(peak, point.price)
        drawdown = min(drawdown, point.price / peak - 1)

    def shown(price: Decimal) -> str:
        return str(price if places is None else sol_per_token(price, places))

    result.update(
        {
            "first_at": first.at.isoformat(),
            "last_at": last.at.isoformat(),
            "span_seconds": _seconds(last.at - first.at),
            "latest_age_seconds": _seconds(view.decision_at - max(p.seen_known_at for p in merged)),
            "observed_span_seconds": _seconds(max(p.seen_known_at for p in merged) - first.at),
            "latest_state_age_seconds": _seconds(view.decision_at - last.at),
            "first_price": shown(first.price),
            "last_price": shown(last.price),
            "high_price": shown(high),
            "low_price": shown(low),
            "price_change": _q(last.price / first.price - 1),
            "max_drawdown": _q(drawdown),
            "last_to_high": _q(last.price / high),
            "tail": [
                {
                    "after_detection_seconds": _seconds(p.at - view.launch.first_detected_at),
                    "source": p.source,
                    "price": shown(p.price),
                }
                for p in merged[-8:]
            ],
        }
    )
    if len(merged) < 2:
        result["gaps"].append("SINGLE_PRICE_STATE")
    return result


def reconcile(view: CaseView) -> dict[str, Any]:
    """Trade flow against the curve's own reserve change, on the same interval.

    Two windows usually differ: trades are read from before detection to the
    newest trade window, curve reads span their own first and newest read. The
    comparison is therefore made on the curve reads that lie inside the trade
    horizon. Trades strictly between the two reads (by slot) are summed; a trade
    in either boundary slot cannot be ordered against the read and is counted
    apart. Every direction disagreement gets a class instead of being hidden.
    """
    reads = sorted(
        (
            item
            for item in view.all("CURVE_READ")
            if item.status == "DECODED"
            and isinstance(item.facts.get("slot"), int)
            and _decimal(item.facts.get("real_quote_reserves")) is not None
        ),
        key=lambda item: (item.facts["slot"], item.known_at),
    )
    if len(reads) < 2:
        return {
            "rules": RULES_VERSION,
            "status": "NOT_COMPARABLE",
            "reason": "FEWER_THAN_TWO_CURVE_READS",
        }
    horizon = coverage(view)
    if horizon["status"] in {FLOW_NOT_CAPTURED, FLOW_UNKNOWN}:
        return {
            "rules": RULES_VERSION,
            "status": "NOT_COMPARABLE",
            "reason": "NO_TRADE_WINDOWS",
        }
    observed_from = _instant(horizon["observed_from"])
    observed_to = _instant(horizon["observed_to"])
    assert observed_from is not None and observed_to is not None
    windows = {
        "trade_window": [horizon["observed_from"], horizon["observed_to"]],
        "curve_window": [reads[0].known_at.isoformat(), reads[-1].known_at.isoformat()],
    }
    inside_horizon = [r for r in reads if observed_from <= r.known_at <= observed_to]
    if len(inside_horizon) < 2:
        return {
            "rules": RULES_VERSION,
            "status": "TIME_OFFSET",
            "reason": "FEWER_THAN_TWO_CURVE_READS_INSIDE_THE_TRADE_HORIZON",
            **windows,
        }
    first, last = inside_horizon[0], inside_horizon[-1]
    lo, hi = int(first.facts["slot"]), int(last.facts["slot"])
    curve_delta = (_decimal(last.facts["real_quote_reserves"]) or Decimal(0)) - (
        _decimal(first.facts["real_quote_reserves"]) or Decimal(0)
    )
    events, conflicts, _ = trade_events(view)
    slotted = [e for e in events if isinstance(e.facts.get("slot"), int)]
    inside = [e for e in slotted if lo < e.facts["slot"] < hi]
    boundary = [e for e in slotted if e.facts["slot"] in (lo, hi)]
    signed = Decimal(0)
    for item in inside:
        amount = _decimal(item.facts.get("quote_raw")) or Decimal(0)
        signed += amount if item.facts.get("side") == "BUY" else -amount
    # Coverage of exactly the aligned interval.
    aligned = coverage(view, until=last.known_at)
    gaps = aligned.get("seconds_by_class") or {}
    covered = not any(gaps.get(k) for k in (SAMPLED, TRUNCATED, OTHER_GAP, UNCOVERED))
    scale = max(abs(curve_delta), Decimal(1))
    matches = abs(signed - curve_delta) <= scale * TOLERANCE
    if conflicts or not covered:
        status = "PARTIAL_COVERAGE"
    elif matches:
        status = "CONSISTENT_ON_ALIGNED_INTERVAL"
    elif boundary:
        status = "SAME_SLOT_ORDER_UNKNOWN"
    elif signed != 0 and curve_delta != 0 and (signed > 0) != (curve_delta > 0):
        status = "GENUINE_CONTRADICTION"
    else:
        status = "MAGNITUDE_MISMATCH"
    return {
        "rules": RULES_VERSION,
        "status": status,
        **windows,
        "aligned_interval": {
            "from": first.known_at.isoformat(),
            "to": last.known_at.isoformat(),
            "slots": [lo, hi],
        },
        "curve_real_quote_change_sol": str(curve_delta / LAMPORTS_PER_SOL),
        "trades_inside": len(inside),
        "trades_on_boundary_slots": len(boundary),
        "trade_net_quote_sol": str(signed / LAMPORTS_PER_SOL),
        "coverage_of_interval": aligned.get("status"),
        "price_normalization": "NOT_A_CAUSE: both sides are lamports of quote moved",
        "virtual_reserves": "NOT_A_CAUSE: compared on real quote reserves",
    }


def curve_model_check(view: CaseView) -> dict[str, Any]:
    """Whether observed trades obey the constant-product curve, from their own reserves.

    A trade reports the post-trade virtual reserves and its amounts, so its
    pre-trade reserves follow (buy: quote - amount, token + amount; sell the
    reverse) and the invariant k = quote x token can be compared before and
    after. Agreement within integer rounding also shows the quote amount moved
    the reserves in full, i.e. fees are charged outside the reserves.
    """
    events, _, _ = trade_events(view)
    residuals: list[Decimal] = []
    for item in events:
        quote = _decimal(item.facts.get("virtual_quote_reserves"))
        token = _decimal(item.facts.get("virtual_token_reserves"))
        q_amount = _decimal(item.facts.get("quote_raw"))
        b_amount = _decimal(item.facts.get("base_raw"))
        if quote is None or token is None or q_amount is None or b_amount is None:
            continue
        if quote <= 0 or token <= 0:
            continue
        if item.facts.get("side") == "BUY":
            pre_q, pre_t = quote - q_amount, token + b_amount
        else:
            pre_q, pre_t = quote + q_amount, token - b_amount
        if pre_q <= 0 or pre_t <= 0:
            continue
        residuals.append(abs(pre_q * pre_t / (quote * token) - 1))
    if not residuals:
        return {"rules": RULES_VERSION, "status": "NO_TRADES_TO_CHECK", "trades": 0}
    worst = max(residuals)
    # Integer division on chain leaves at most one raw unit per trade; relative to
    # reserves of 10^9..10^15 that is far below the tolerance.
    return {
        "rules": RULES_VERSION,
        "status": "CONSISTENT" if worst <= TOLERANCE else "INCONSISTENT",
        "trades": len(residuals),
        "max_relative_invariant_change": f"{worst:.3e}",
        "fees": "outside the reserves (not in the trade's quote amount); amount UNKNOWN"
        if worst <= TOLERANCE
        else "UNKNOWN",
    }


__all__ = [
    "COMPLETE",
    "FLOW_COMPLETE",
    "FLOW_NET_ONLY",
    "FLOW_NOT_CAPTURED",
    "FLOW_PARTIAL",
    "FLOW_UNKNOWN",
    "RAW_UNIT",
    "RULES_VERSION",
    "SOL_UNIT",
    "PricePoint",
    "coverage",
    "curve_model_check",
    "decimals",
    "history",
    "points",
    "reconcile",
    "sol_per_token",
]
