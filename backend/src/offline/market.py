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
    # A transaction the decoder could not read (newer version): partially
    # observed exactly like a sampled window, never inactivity.
    "UNSUPPORTED_VERSION": SAMPLED,
}
# Coverage of a case at its instant.
FLOW_NOT_CAPTURED: Final = "NOT_CAPTURED"
FLOW_COMPLETE: Final = "COMPLETE"
FLOW_NET_ONLY: Final = "NET_FLOW_ONLY"
FLOW_PARTIAL: Final = "PARTIAL"
FLOW_UNKNOWN: Final = "COVERAGE_UNKNOWN"
# Complete over an observation section that began after detection: every trade
# from the section's start on was read, the market history before it is
# UNKNOWN (never assumed quiet). Only bundles whose coverage windows say so
# (`observation: SECTION`, the post-launch paper pilot) can reach it.
FLOW_SECTION_COMPLETE: Final = "SECTION_COMPLETE"
OBSERVATION_SECTION: Final = "SECTION"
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
    sections = 0
    for item in view.all("TRADE_COVERAGE"):
        start = _instant(item.facts.get("window_start")) or _instant(item.facts.get("start"))
        end = _instant(item.facts.get("end"))
        if start is not None and end is not None and end > start:
            windows.append((start, end, COMPLETE))
            sections += item.facts.get("observation") == OBSERVATION_SECTION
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
    # A late start is a complete *section* only when every window is a
    # declared observation section and nothing inside [lo, hi] is missing.
    section = late_start and not partial and sections == len(windows) and not seconds.get(QUIET)
    status = (
        FLOW_SECTION_COMPLETE
        if section
        else FLOW_PARTIAL
        if partial or late_start
        else FLOW_NET_ONLY
        if seconds.get(QUIET)
        else FLOW_COMPLETE
    )
    extra: dict[str, Any] = {}
    if section:
        extra = {
            "history_before_observation": "UNKNOWN",
            "observation_started_after_detection_seconds": _seconds(lo - detected),
        }
    return {
        "rules": RULES_VERSION,
        "status": status,
        "windows": len(windows),
        "observed_from": lo.isoformat(),
        "observed_to": hi.isoformat(),
        **extra,
        "starts_before_detection": not late_start,
        "observed_to_after_detection_seconds": _seconds(hi - detected),
        "horizon_lag_seconds": _seconds(view.decision_at - hi),
        "seconds_by_class": {key: round(value, 3) for key, value in sorted(seconds.items())},
        "counts_are": "exact"
        if status == FLOW_COMPLETE
        else "exact within the observed section; history before it UNKNOWN"
        if status == FLOW_SECTION_COMPLETE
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


CURVE_MODEL_RULES: Final = "offline-curve-model-v3"
# pump.fun's initial virtual token reserves (the global default); restated here
# because the offline side may not import src.solana, pinned by a test against
# `src.solana.quality.INITIAL_VIRTUAL_TOKEN_RESERVES`.
INITIAL_VIRTUAL_TOKEN: Final = Decimal(1_073_000_000_000_000)
# Curve variants, read from our own decoded curve account (`is_mayhem_mode`).
VARIANT_STANDARD: Final = "STANDARD"
VARIANT_MAYHEM: Final = "MAYHEM_MODE"
VARIANT_UNKNOWN: Final = "UNKNOWN"
# Per-trade results of the curve model check.
TRADE_CONSISTENT: Final = "EXECUTION_CONSISTENT"
TRADE_ADJUSTED: Final = "EXECUTION_CONSISTENT_RESERVES_ADJUSTED"
TRADE_OWN_FIELDS: Final = "OWN_FIELDS_CONSISTENT_PRE_STATE_NOT_OBSERVED"
# v3: no observed pre-state, but on a STANDARD curve (our read) the pre-state
# follows from the held-out-validated invariant; RECONSTRUCTED, never OBSERVED.
TRADE_RECONSTRUCTED: Final = "EXECUTION_CONSISTENT_PRE_STATE_RECONSTRUCTED"
TRADE_UNVERIFIED: Final = "UNVERIFIED_PRE_STATE_NOT_OBSERVED"
TRADE_INCONSISTENT: Final = "EXECUTION_INCONSISTENT"
# Executed on the model, but the reserves moved beyond the trade on a curve not
# read as MAYHEM_MODE: no evidenced explanation, so the model does not hold.
TRADE_UNEXPLAINED: Final = "RESERVES_MOVED_BEYOND_TRADE_UNEXPLAINED"
# Case results.
MODEL_NO_TRADES: Final = "NO_TRADES_TO_CHECK"
MODEL_CONSISTENT: Final = "CONSISTENT"
MODEL_ADJUSTED: Final = "CONSISTENT_WITH_RESERVE_ADJUSTMENT"
MODEL_PARTIAL: Final = "PARTIALLY_VERIFIED"
MODEL_INCONSISTENT: Final = "INCONSISTENT"
# Statuses under which a trade's execution on the constant product is shown.
EXECUTION_VALIDATED: Final = frozenset({MODEL_CONSISTENT, MODEL_ADJUSTED})


def curve_variant(view: CaseView) -> dict[str, Any]:
    """The curve variant from our newest decoded curve read known by the instant."""
    for item in reversed(view.all("CURVE_READ")):
        flag = item.facts.get("is_mayhem_mode")
        if item.status == "DECODED" and isinstance(flag, bool):
            return {
                "variant": VARIANT_MAYHEM if flag else VARIANT_STANDARD,
                "basis": "MEASURED (our curve read: is_mayhem_mode)",
                "known_at": item.known_at.isoformat(),
            }
    return {"variant": VARIANT_UNKNOWN, "basis": None, "known_at": None}


def _relative_k_change(before: tuple[Decimal, Decimal], after: tuple[Decimal, Decimal]) -> Decimal:
    return abs(after[0] * after[1] / (before[0] * before[1]) - 1)


def trade_checks(view: CaseView) -> list[dict[str, Any]]:
    """Each admitted trade against the constant product, on the best pre-state we have.

    The **observed** pre-state is a state known by the instant (an earlier
    trade's post-trade reserves or one of our curve reads, at or before the
    trade's slot) whose virtual token reserves equal the trade's post-trade
    token reserves plus (buy) or minus (sell) its token amount, exactly in raw
    units. Exact equality of a 10^15-scale integer is what proves the two
    states adjacent; nothing is matched approximately. On that pre-state the
    trade's amounts must keep `quote x token` (TOLERANCE, unchanged from v1).
    Where the reported post-trade reserves then differ from the executed ones,
    the curve moved its reserves beyond the trade: the difference is reported,
    its mechanism is not modelled. That is accepted as the curve's behaviour
    only where our read marks the curve MAYHEM_MODE (where it was observed and
    then validated on held-out reads); on any other curve it stays unexplained
    and the model does not hold for the case.

    Without an observed pre-state only the trade's **own** fields remain (v1):
    post-trade reserves minus the amounts. That test is weaker: a reserve
    adjustment of the same trade shifts both sides and can pass unseen.

    v3 adds two cost-free sources, both kept apart from the observed one:

    - a post-trade state of *another* trade in the same slot whose token
      reserve matches exactly is an observed pre-state, but only when no state
      from an earlier slot matches and exactly one same-slot trade does (a
      buy and an exact sell-back would otherwise be ambiguous);
    - on a curve our read marks STANDARD, with its initial virtual quote
      reserves read, the pre-state is RECONSTRUCTED from the invariant that
      held on every held-out standard read (`curvevalidation`): quote =
      initial quote x INITIAL_VIRTUAL_TOKEN / token. Never on a mayhem or
      unknown curve, whose reserves are known to leave that invariant.
    """
    events, _, _ = trade_events(view)
    variant = curve_variant(view)["variant"]
    mayhem = variant == VARIANT_MAYHEM
    initial_quote = _initial_quote(view) if variant == VARIANT_STANDARD else None
    posts: list[tuple[int, Decimal, Decimal, int]] = []
    for number, item in enumerate(events):
        slot_value = item.facts.get("slot")
        post_quote = _decimal(item.facts.get("virtual_quote_reserves"))
        post_token = _decimal(item.facts.get("virtual_token_reserves"))
        if isinstance(slot_value, int) and post_quote and post_token:
            posts.append((slot_value, post_quote, post_token, number))
    states: list[tuple[int, Decimal, Decimal, str]] = []
    for item in view.all("CURVE_READ"):
        if item.status != "DECODED" or not isinstance(item.facts.get("slot"), int):
            continue
        quote = _decimal(item.facts.get("virtual_quote_reserves"))
        token = _decimal(item.facts.get("virtual_token_reserves"))
        if quote and token and quote > 0 and token > 0:
            states.append((int(item.facts["slot"]), quote, token, "CURVE_READ"))
    results: list[dict[str, Any]] = []
    for number, item in enumerate(events):
        quote = _decimal(item.facts.get("virtual_quote_reserves"))
        token = _decimal(item.facts.get("virtual_token_reserves"))
        q_amount = _decimal(item.facts.get("quote_raw"))
        b_amount = _decimal(item.facts.get("base_raw"))
        slot = item.facts.get("slot")
        if (
            quote is None
            or token is None
            or q_amount is None
            or b_amount is None
            or quote <= 0
            or token <= 0
        ):
            continue
        buy = item.facts.get("side") == "BUY"
        sign = 1 if buy else -1
        own_pre = (quote - sign * q_amount, token + sign * b_amount)
        row: dict[str, Any] = {
            "signature": item.facts.get("signature"),
            "slot": slot,
            "side": "BUY" if buy else "SELL",
        }
        if own_pre[0] <= 0 or own_pre[1] <= 0:
            row["result"] = TRADE_UNVERIFIED
            row["own_fields"] = "PRE_STATE_NOT_POSITIVE"
            results.append(row)
            continue
        own = _relative_k_change(own_pre, (quote, token))
        row["own_fields_relative_k_change"] = f"{own:.3e}"
        candidates = [
            s for s in states if s[2] == own_pre[1] and (not isinstance(slot, int) or s[0] <= slot)
        ]
        observed = candidates[-1] if candidates else None
        if observed is None and isinstance(slot, int):
            earlier = [s for s in states if s[2] == own_pre[1] and s[0] < slot]
            same = [p for p in posts if p[0] == slot and p[2] == own_pre[1] and p[3] != number]
            if not earlier and len(same) == 1:
                observed = (same[0][0], same[0][1], same[0][2], "TRADE_SAME_SLOT")
        if observed is None:
            row["pre_state"] = "NOT_OBSERVED"
            row["result"] = TRADE_OWN_FIELDS if own <= TOLERANCE else TRADE_UNVERIFIED
            if initial_quote is not None:
                rebuilt = initial_quote * INITIAL_VIRTUAL_TOKEN / own_pre[1]
                fits = abs(own_pre[0] / rebuilt - 1) <= TOLERANCE
                row["reconstruction"] = "STANDARD_INVARIANT_" + ("MATCH" if fits else "MISMATCH")
                if fits and own <= TOLERANCE:
                    row["pre_state"] = "RECONSTRUCTED_STANDARD_INVARIANT"
                    row["result"] = TRADE_RECONSTRUCTED
        else:
            pre = (observed[1], observed[2])
            executed = (pre[0] + sign * q_amount, pre[1] - sign * b_amount)
            change = (
                _relative_k_change(pre, executed)
                if executed[0] > 0 and executed[1] > 0
                else Decimal(1)
            )
            adjustment_quote = quote - executed[0]
            adjustment_token = token - executed[1]
            adjusted = abs(adjustment_quote) > TOLERANCE * executed[0] or adjustment_token != 0
            row.update(
                {
                    "pre_state": observed[3],
                    "execution_relative_k_change": f"{change:.3e}",
                    "reserve_adjustment_quote_lamports": str(adjustment_quote),
                    "reserve_adjustment_token_raw": str(adjustment_token),
                }
            )
            if change > TOLERANCE:
                row["result"] = TRADE_INCONSISTENT
            elif not adjusted:
                row["result"] = TRADE_CONSISTENT
            else:
                row["result"] = TRADE_ADJUSTED if mayhem else TRADE_UNEXPLAINED
                if adjusted and q_amount > 0:
                    # In the trade's own direction: positive when the curve moved
                    # its quote reserves further the way the trade moved them.
                    row["adjustment_per_quote_moved"] = _q(
                        adjustment_quote / (sign * q_amount), "0.001"
                    )
        results.append(row)
        if isinstance(slot, int):
            states.append((slot, quote, token, "TRADE"))
            states.sort(key=lambda s: s[0])
    return results


def _initial_quote(view: CaseView) -> Decimal | None:
    """The curve's initial virtual quote reserves from our newest decoded read."""
    for item in reversed(view.all("CURVE_READ")):
        value = _decimal(item.facts.get("initial_virtual_quote_reserves"))
        if item.status == "DECODED" and value is not None and value > 0:
            return value
    return None


def curve_model_check(view: CaseView) -> dict[str, Any]:
    """Whether observed trades executed on the constant product, and what else moved.

    v1 compared each trade's post-trade reserves with themselves minus the
    amounts. On LIVE04 64 of 184 trades failed that, all of them on curves our
    reads mark `is_mayhem_mode`. On the *observed* pre-state those trades
    executed exactly on the constant product; their curves then moved the
    virtual quote reserves beyond the trade (`trade_checks`). v2 therefore
    separates three questions: did the trade execute on the model (observed
    pre-state), did the reserves move beyond it (adjustment), and where no
    pre-state was observed, only the trade's own fields can be checked.
    Fees: where execution holds, the quote amount moved the reserves in full,
    so fees are charged outside the reserves; their amount stays UNKNOWN.
    """
    rows = trade_checks(view)
    variant = curve_variant(view)
    if not rows:
        return {
            "rules": RULES_VERSION,
            "model_rules": CURVE_MODEL_RULES,
            "status": MODEL_NO_TRADES,
            "trades": 0,
            "curve_variant": variant["variant"],
        }
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["result"]] = counts.get(row["result"], 0) + 1
    if counts.get(TRADE_INCONSISTENT) or counts.get(TRADE_UNEXPLAINED):
        status = MODEL_INCONSISTENT
    elif counts.get(TRADE_UNVERIFIED):
        status = MODEL_PARTIAL
    elif counts.get(TRADE_ADJUSTED):
        status = MODEL_ADJUSTED
    else:
        status = MODEL_CONSISTENT
    observed = counts.get(TRADE_CONSISTENT, 0) + counts.get(TRADE_ADJUSTED, 0)
    factors = sorted(
        Decimal(row["adjustment_per_quote_moved"])
        for row in rows
        if row.get("adjustment_per_quote_moved") is not None
    )
    own = [
        Decimal(row["own_fields_relative_k_change"])
        for row in rows
        if "own_fields_relative_k_change" in row
    ]
    return {
        "rules": RULES_VERSION,
        "model_rules": CURVE_MODEL_RULES,
        "status": status,
        "trades": len(rows),
        "by_result": dict(sorted(counts.items())),
        "pre_state_observed": observed
        + counts.get(TRADE_INCONSISTENT, 0)
        + counts.get(TRADE_UNEXPLAINED, 0),
        "pre_state_reconstructed": counts.get(TRADE_RECONSTRUCTED, 0),
        "curve_variant": variant["variant"],
        "reserve_adjustment": None
        if not factors
        else {
            "trades": len(factors),
            "quote_adjustment_per_quote_moved_min": str(factors[0]),
            "quote_adjustment_per_quote_moved_max": str(factors[-1]),
            "mechanism": "NOT_MODELLED (observed, not documented in the pinned IDL)",
        },
        "max_relative_invariant_change": None if not own else f"{max(own):.3e}",
        "fees": "outside the reserves (the quote amount moved them in full); amount UNKNOWN"
        if status in EXECUTION_VALIDATED
        else "UNKNOWN",
        "tolerance": str(TOLERANCE),
    }


__all__ = [
    "COMPLETE",
    "CURVE_MODEL_RULES",
    "EXECUTION_VALIDATED",
    "MODEL_ADJUSTED",
    "MODEL_CONSISTENT",
    "MODEL_INCONSISTENT",
    "MODEL_NO_TRADES",
    "MODEL_PARTIAL",
    "TRADE_ADJUSTED",
    "TRADE_CONSISTENT",
    "TRADE_INCONSISTENT",
    "TRADE_OWN_FIELDS",
    "TRADE_RECONSTRUCTED",
    "TRADE_UNEXPLAINED",
    "TRADE_UNVERIFIED",
    "VARIANT_MAYHEM",
    "VARIANT_STANDARD",
    "VARIANT_UNKNOWN",
    "FLOW_COMPLETE",
    "FLOW_NET_ONLY",
    "FLOW_NOT_CAPTURED",
    "FLOW_PARTIAL",
    "FLOW_UNKNOWN",
    "INITIAL_VIRTUAL_TOKEN",
    "RAW_UNIT",
    "RULES_VERSION",
    "SOL_UNIT",
    "PricePoint",
    "coverage",
    "curve_model_check",
    "curve_variant",
    "decimals",
    "history",
    "points",
    "reconcile",
    "sol_per_token",
    "trade_checks",
]
