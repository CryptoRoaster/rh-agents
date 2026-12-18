"""ORBIT's reading of on-chain trade flow: components, evidence requirements, partial results.

Each component is scored only when the trade coverage at the instant supports
it (`src.offline.market.coverage`), and says why when it is not:

| component      | needs coverage        | bands                                         |
|----------------|-----------------------|-----------------------------------------------|
| buy_pressure   | COMPLETE              | buy share of traded SOL >= 0.60 POSITIVE,     |
|                |                       | <= 0.40 NEGATIVE, else BALANCED               |
| net_flow       | COMPLETE or NET_ONLY  | net SOL into the curve > 0 POSITIVE, < 0      |
|                |                       | NEGATIVE, = 0 FLAT                            |
| participation  | any captured flow     | >= 5 distinct buyers BROAD (a lower bound     |
|                |                       | holds on partial data); below 5 only on       |
|                |                       | COMPLETE: 2-4 NARROW, <= 1 SINGLE             |
| concentration  | COMPLETE              | top buyer share of bought SOL >= 0.50         |
|                |                       | CONCENTRATED, else DISPERSED                  |
| activity       | COMPLETE, >= 4 trades | trades in the later half of the observed      |
|                |                       | window vs the earlier: >= 1.5x ACCELERATING,  |
|                |                       | <= 0.67x DECELERATING, else STEADY            |
| price_move     | >= 2 price states     | first to last state >= +0.10 UP, <= -0.10     |
|                |                       | DOWN, else FLAT (curve reads are measured     |
|                |                       | states, so no trade coverage is needed)       |
| creator        | a sell seen: any;     | creator sold CREATOR_SOLD; no sell seen on    |
|                | none seen: COMPLETE   | COMPLETE coverage NO_CREATOR_SELL             |

Positive bands: POSITIVE, BROAD, DISPERSED, ACCELERATING, UP. Negative: NEGATIVE,
SINGLE, CONCENTRATED, DECELERATING, DOWN, CREATOR_SOLD.

The reading:

- a **total** exists only on COMPLETE coverage with all seven components
  scored: SUPPORTIVE with at least three positive and no negative bands,
  ADVERSE with two or more negative bands or a creator sale, else MIXED;
- otherwise a **partial** reading: ADVERSE when the scored components already
  hold two negative bands or a creator sale (observed facts, true whatever was
  missed), NO_ORGANIC_ACTIVITY when no trade but the creator's own was seen on
  net-flow-complete coverage for at least two minutes after detection, and
  no reading at all otherwise. A partial reading is never SUPPORTIVE: unread
  trades could change every positive band.

v2 (curve model v2): on a curve that moves its reserves beyond its trades
(`is_mayhem_mode`, or a reserve adjustment observed on a trade) the price is
not explained by the flow, so `price_move` is not scored there
(`PRICE_MOVE_NOT_FLOW_EXPLAINED_RESERVE_ADJUSTMENT`). Where both net flow and
price move are scored, their directions are compared (`flow_price`): on the
constant product a price rise needs net inflow, so a divergence on one
interval names a measurement or model question, never a reading.

The thresholds are fixed a priori from the shape of the measurement (a share
of 0.6 is a 3:2 imbalance; five buyers is more than a creator with a few
wallets of its own typically shows), were not fitted to any outcome, and are
pinned by tests so that a change is a visible, versioned decision.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from src.offline import market
from src.offline.evidence import trade_events
from src.offline.pointintime import CaseView

RULES_VERSION: Final = "orbit-flow-rules-v2"
BUY_SHARE_POSITIVE: Final = Decimal("0.60")
BUY_SHARE_NEGATIVE: Final = Decimal("0.40")
BROAD_BUYERS: Final = 5
CONCENTRATED_TOP_BUYER: Final = Decimal("0.50")
ACTIVITY_MIN_TRADES: Final = 4
ACTIVITY_UP: Final = Decimal("1.5")
ACTIVITY_DOWN: Final = Decimal("0.67")
PRICE_MOVE: Final = Decimal("0.10")
QUIET_MIN_OBSERVED: Final = timedelta(seconds=120)
POSITIVE: Final = frozenset({"POSITIVE", "BROAD", "DISPERSED", "ACCELERATING", "UP"})
NEGATIVE: Final = frozenset(
    {"NEGATIVE", "SINGLE", "CONCENTRATED", "DECELERATING", "DOWN", "CREATOR_SOLD"}
)
COMPONENTS: Final = (
    "buy_pressure",
    "net_flow",
    "participation",
    "concentration",
    "activity",
    "price_move",
    "creator",
)


def _scored(band: str, value: Any) -> dict[str, Any]:
    return {"status": "SCORED", "band": band, "value": value}


def _unscored(reason: str) -> dict[str, Any]:
    return {"status": "UNSCORED", "band": None, "reason": reason}


def _amount(item: Any) -> Decimal:
    try:
        return Decimal(str(item.facts.get("quote_raw") or 0))
    except ArithmeticError:
        return Decimal(0)


def _instant(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def assess(view: CaseView, *, creator: str | None) -> dict[str, Any]:
    cover = market.coverage(view)
    status = cover["status"]
    events, conflicts, _ = trade_events(view)
    history = market.history(view)
    result: dict[str, Any] = {"rules": RULES_VERSION, "coverage": status}
    components: dict[str, dict[str, Any]] = {}
    captured = status not in {market.FLOW_NOT_CAPTURED}
    complete = status == market.FLOW_COMPLETE and not conflicts
    # Within a complete observation section the window's own flow is exact;
    # what happened before it is UNKNOWN, so nothing about the whole history
    # (no creator sale, the total reading) is ever scored from it.
    windowed = complete or (status == market.FLOW_SECTION_COMPLETE and not conflicts)
    net_complete = (
        status in {market.FLOW_COMPLETE, market.FLOW_NET_ONLY, market.FLOW_SECTION_COMPLETE}
        and not conflicts
    )
    buys = [e for e in events if e.facts.get("side") == "BUY"]
    sells = [e for e in events if e.facts.get("side") == "SELL"]
    bought = sum((_amount(e) for e in buys), Decimal(0))
    sold = sum((_amount(e) for e in sells), Decimal(0))

    if not windowed:
        components["buy_pressure"] = _unscored(f"NEEDS_COMPLETE_COVERAGE_{status}")
    elif bought + sold == 0:
        components["buy_pressure"] = _unscored("NO_TRADED_VOLUME")
    else:
        share = bought / (bought + sold)
        components["buy_pressure"] = _scored(
            "POSITIVE"
            if share >= BUY_SHARE_POSITIVE
            else "NEGATIVE"
            if share <= BUY_SHARE_NEGATIVE
            else "BALANCED",
            str(share.quantize(Decimal("0.0001"))),
        )

    if not net_complete:
        components["net_flow"] = _unscored(f"NEEDS_NET_FLOW_COVERAGE_{status}")
    else:
        net = (bought - sold) / market.LAMPORTS_PER_SOL
        components["net_flow"] = _scored(
            "POSITIVE" if net > 0 else "NEGATIVE" if net < 0 else "FLAT", str(net)
        )

    buyers = {e.facts.get("trader") for e in buys if isinstance(e.facts.get("trader"), str)}
    if not captured:
        components["participation"] = _unscored("TRADE_FLOW_NOT_CAPTURED")
    elif len(buyers) >= BROAD_BUYERS:
        components["participation"] = _scored("BROAD", len(buyers))
    elif windowed:
        components["participation"] = _scored(
            "NARROW" if len(buyers) >= 2 else "SINGLE", len(buyers)
        )
    else:
        components["participation"] = _unscored(f"FEWER_THAN_{BROAD_BUYERS}_SEEN_ON_{status}")

    if not windowed:
        components["concentration"] = _unscored(f"NEEDS_COMPLETE_COVERAGE_{status}")
    elif bought <= 0:
        components["concentration"] = _unscored("NO_BUYS")
    else:
        per: dict[str, Decimal] = {}
        for item in buys:
            trader = str(item.facts.get("trader"))
            per[trader] = per.get(trader, Decimal(0)) + _amount(item)
        top = max(per.values()) / bought
        components["concentration"] = _scored(
            "CONCENTRATED" if top >= CONCENTRATED_TOP_BUYER else "DISPERSED",
            str(top.quantize(Decimal("0.0001"))),
        )

    observed_from = _instant(cover.get("observed_from"))
    observed_to = _instant(cover.get("observed_to"))
    if not windowed or observed_from is None or observed_to is None:
        components["activity"] = _unscored(f"NEEDS_COMPLETE_COVERAGE_{status}")
    elif len(events) < ACTIVITY_MIN_TRADES:
        components["activity"] = _unscored(f"FEWER_THAN_{ACTIVITY_MIN_TRADES}_TRADES")
    else:
        middle = observed_from + (observed_to - observed_from) / 2
        early = sum(1 for e in events if (e.event_time or e.known_at) < middle)
        late = len(events) - early
        ratio = Decimal(late) / Decimal(max(early, 1))
        components["activity"] = _scored(
            "ACCELERATING"
            if ratio >= ACTIVITY_UP
            else "DECELERATING"
            if ratio <= ACTIVITY_DOWN
            else "STEADY",
            {"earlier_half": early, "later_half": late},
        )

    model = market.curve_model_check(view)
    adjusting = (
        model.get("status") == market.MODEL_ADJUSTED
        or model.get("curve_variant") == market.VARIANT_MAYHEM
    )
    if int(history.get("states") or 0) < 2:
        components["price_move"] = _unscored("FEWER_THAN_TWO_PRICE_STATES")
    elif adjusting:
        components["price_move"] = _unscored("PRICE_MOVE_NOT_FLOW_EXPLAINED_RESERVE_ADJUSTMENT")
    else:
        change = Decimal(str(history["price_change"]))
        components["price_move"] = _scored(
            "UP" if change >= PRICE_MOVE else "DOWN" if change <= -PRICE_MOVE else "FLAT",
            str(change),
        )

    creator_sells = [e for e in sells if creator is not None and e.facts.get("trader") == creator]
    if creator is None:
        components["creator"] = _unscored("CREATOR_NOT_KNOWN_YET")
    elif creator_sells:
        components["creator"] = _scored("CREATOR_SOLD", len(creator_sells))
    elif complete:
        components["creator"] = _scored("NO_CREATOR_SELL", 0)
    else:
        components["creator"] = _unscored(f"NO_SELL_SEEN_ON_{status}")

    bands = [c["band"] for c in components.values() if c["status"] == "SCORED"]
    positive = sum(1 for band in bands if band in POSITIVE)
    negative = sum(1 for band in bands if band in NEGATIVE)
    creator_sold = components["creator"].get("band") == "CREATOR_SOLD"
    scored_all = all(components[name]["status"] == "SCORED" for name in COMPONENTS)
    organic = [e for e in events if creator is None or e.facts.get("trader") != creator]
    observed_after_detection = (
        None if observed_to is None else observed_to - view.launch.first_detected_at
    )
    reading: str | None
    if complete and scored_all:
        reading = (
            "ADVERSE"
            if negative >= 2 or creator_sold
            else "SUPPORTIVE"
            if positive >= 3 and negative == 0
            else "MIXED"
        )
        kind = "TOTAL"
    elif negative >= 2 or creator_sold:
        reading, kind = "ADVERSE", "PARTIAL"
    elif (
        net_complete
        and not organic
        and observed_after_detection is not None
        and observed_after_detection >= QUIET_MIN_OBSERVED
    ):
        reading, kind = "NO_ORGANIC_ACTIVITY", "PARTIAL"
    else:
        reading, kind = None, "NONE" if not bands else "PARTIAL"
    net_band = components["net_flow"].get("band")
    move_band = components["price_move"].get("band")
    flow_price = (
        "NOT_COMPARABLE"
        if net_band is None or move_band is None
        else "DIVERGENT"
        if (move_band == "UP" and net_band == "NEGATIVE")
        or (move_band == "DOWN" and net_band == "POSITIVE")
        else "CONSISTENT"
    )
    result.update(
        {
            "curve_variant": model.get("curve_variant"),
            "curve_model": model.get("status"),
            "flow_price": flow_price,
            "components": components,
            "scored": [name for name in COMPONENTS if components[name]["status"] == "SCORED"],
            "positive_bands": positive,
            "negative_bands": negative,
            "reading": reading,
            "reading_kind": kind,
            "total": None if kind != "TOTAL" else positive - negative,
            "counts_are": cover.get("counts_are"),
            "horizon_lag_seconds": cover.get("horizon_lag_seconds"),
        }
    )
    return result


__all__ = ["COMPONENTS", "RULES_VERSION", "assess"]
