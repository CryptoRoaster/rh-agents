"""Trade flow: normalised trade events, coverage, and window metrics with provenance.

Three kinds of statement are kept apart everywhere:

- PROVIDER_STATED: a trade as a stream provider reported it (e.g. PumpPortal,
  `processed` commitment, no sequence numbers). A claim, not a confirmation.
- MEASURED: a trade decoded by this system from a confirmed transaction
  (`TradeEvent` in the program logs of a fetched transaction).
- DERIVED: every metric computed here from the events above.

Normalisation (`normalize`) is deterministic and order-independent:

- **duplicates**: one event per `(signature, event_index)`. A repeat with the
  same payload digest is dropped and counted. A MEASURED event replaces a
  PROVIDER_STATED one for the same key (a confirmation outranks a claim). Two
  events with the same key and basis but different payloads are a
  **conflict**: neither is used, and the key is reported.
- **order**: chain order `(slot, event_index)`. An event without a slot is
  placed by `occurred_at`, then `received_at`, and the flow says so
  (`ordered_by_time`). How many events arrived out of chain order is counted.
- **reconnects and missing messages**: a stream has no sequence numbers, so a
  lost message cannot be detected from the stream itself. Every disconnect,
  reconnect, rate-limit pause or unsubscribed interval is recorded as a
  `CoverageGap`; any window that overlaps a gap, or lies outside the covered
  interval, is **incomplete** and its counts are lower bounds.
- **refused events**: unknown side, negative amounts, naive times. Counted,
  never guessed into shape.

Nothing here is a trading signal. Patterns are named observations with their
own thresholds (`PATTERN_THRESHOLDS`), never a fraud label or a probability.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal

RULES_VERSION: Final = "tradeflow-v1"
Basis = Literal["PROVIDER_STATED", "MEASURED"]
Side = Literal["BUY", "SELL"]
# SAMPLED: only some of the window's transactions were fetched (a transaction
# cap or the budget); PAGE_TRUNCATED: the signature page was full, so earlier
# signatures of the window may be missing; UNSUPPORTED_VERSION: a fetched
# transaction was in a version the decoder does not read (provider -32015).
# Each makes every count a lower bound.
GapReason = Literal[
    "DISCONNECTED",
    "RECONNECTING",
    "RATE_LIMITED",
    "NOT_SUBSCRIBED",
    "PROVIDER_ERROR",
    "SAMPLED",
    "PAGE_TRUNCATED",
    "UNSUPPORTED_VERSION",
    # depth-runner-v5: listed signatures not read yet, and a transaction of the
    # chain that could not be read or decoded (both partial, never inactivity).
    "BACKLOG",
    "CHAIN_HOLE",
]
_BASIS_RANK: Final = {"PROVIDER_STATED": 0, "MEASURED": 1}

PATTERN_THRESHOLDS: Final[dict[str, Decimal]] = {
    # Trades within BURST_SECONDS that make a burst.
    "burst_trades": Decimal(8),
    "burst_seconds": Decimal(10),
    # Share of the window's quote volume on the sell side that is one-sided.
    "one_sided_sell_share": Decimal("0.80"),
    # Share of buy volume by the largest buyer.
    "dominant_buyer_share": Decimal("0.50"),
    # Second-half trade rate over first-half rate.
    "acceleration_ratio": Decimal(2),
    "deceleration_ratio": Decimal("0.5"),
}


class RefusedEvent(ValueError):
    """An event that cannot be normalised: never guessed into shape."""


@dataclass(frozen=True)
class TradeEvent:
    launch_key: str  # mint or curve account the trade binds to
    signature: str
    event_index: int  # position of the event inside its transaction
    slot: int | None
    side: Side
    trader: str | None
    base_raw: int
    quote_raw: int | None
    occurred_at: datetime | None  # on-chain time (block or event timestamp)
    received_at: datetime  # when this system had it: the point-in-time key
    source: str
    basis: Basis
    commitment: str | None
    payload_sha256: str
    # Curve reserves after the trade, when the event carries them.
    virtual_quote_reserves: int | None = None
    virtual_token_reserves: int | None = None
    # Where `occurred_at` comes from: "EVENT_TIMESTAMP" (the program's clock in
    # the event), "BLOCK_TIME" (the block's time) or None (unknown).
    occurred_at_basis: str | None = None

    @property
    def key(self) -> tuple[str, int]:
        return (self.signature, self.event_index)

    def price(self) -> Decimal | None:
        """Quote per raw base: from post-trade reserves, else from the amounts."""
        if self.virtual_quote_reserves and self.virtual_token_reserves:
            return Decimal(self.virtual_quote_reserves) / Decimal(self.virtual_token_reserves)
        if self.quote_raw and self.base_raw:
            return Decimal(self.quote_raw) / Decimal(self.base_raw)
        return None


@dataclass(frozen=True)
class CoverageGap:
    start: datetime
    end: datetime
    reason: GapReason

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.start < end and start < self.end


def check(event: TradeEvent) -> None:
    if event.side not in ("BUY", "SELL"):
        raise RefusedEvent(f"unknown side {event.side!r}")
    if event.base_raw < 0 or (event.quote_raw is not None and event.quote_raw < 0):
        raise RefusedEvent("negative amount")
    if event.basis not in _BASIS_RANK:
        raise RefusedEvent(f"unknown basis {event.basis!r}")
    if event.event_index < 0 or (event.slot is not None and event.slot < 0):
        raise RefusedEvent("negative slot or event index")
    for name in ("received_at", "occurred_at"):
        value = getattr(event, name)
        if value is not None and value.utcoffset() is None:
            raise RefusedEvent(f"{name} is not timezone-aware")
    if not event.signature or len(event.payload_sha256) != 64:
        raise RefusedEvent("signature or payload digest missing")


@dataclass
class NormalizedFlow:
    events: tuple[TradeEvent, ...]
    covered_from: datetime | None
    covered_to: datetime | None
    gaps: tuple[CoverageGap, ...]
    duplicates_dropped: int = 0
    confirmed_replaced_claims: int = 0
    conflicts: tuple[tuple[str, int], ...] = ()
    refused: dict[str, int] = field(default_factory=dict)
    out_of_order_arrivals: int = 0
    ordered_by_time: int = 0
    # Claims later replaced by a confirmation, by key: known before it arrived.
    superseded_claims: dict[tuple[str, int], TradeEvent] = field(default_factory=dict)

    def as_known_at(self, at: datetime) -> list[TradeEvent]:
        """Each trade as this system knew it at `at`: confirmed, claimed, or not yet."""
        known: list[TradeEvent] = []
        for item in self.events:
            if item.received_at <= at:
                known.append(item)
            elif (claim := self.superseded_claims.get(item.key)) and claim.received_at <= at:
                known.append(claim)
        return known

    def report(self) -> dict[str, Any]:
        basis = Counter(item.basis for item in self.events)
        return {
            "rules": RULES_VERSION,
            "events": len(self.events),
            "by_basis": dict(sorted(basis.items())),
            "duplicates_dropped": self.duplicates_dropped,
            "confirmed_replaced_claims": self.confirmed_replaced_claims,
            "conflicts": len(self.conflicts),
            "refused": dict(sorted(self.refused.items())),
            "out_of_order_arrivals": self.out_of_order_arrivals,
            "ordered_by_time": self.ordered_by_time,
            "covered_from": None if self.covered_from is None else self.covered_from.isoformat(),
            "covered_to": None if self.covered_to is None else self.covered_to.isoformat(),
            "gaps": [
                {"start": g.start.isoformat(), "end": g.end.isoformat(), "reason": g.reason}
                for g in self.gaps
            ],
        }


def _order_key(event: TradeEvent) -> tuple[int, Any, Any, int]:
    if event.slot is not None:
        return (0, event.slot, event.event_index, 0)
    return (1, event.occurred_at or event.received_at, event.received_at, event.event_index)


def normalize(
    events: Iterable[TradeEvent],
    *,
    covered_from: datetime | None,
    covered_to: datetime | None,
    gaps: Sequence[CoverageGap] = (),
) -> NormalizedFlow:
    """One deterministic flow from raw events, whatever order they arrived in."""
    refused: Counter[str] = Counter()
    groups: dict[tuple[str, int], list[TradeEvent]] = defaultdict(list)
    arrival: list[TradeEvent] = []
    for event in events:
        try:
            check(event)
        except RefusedEvent as error:
            refused[str(error).split(" ", 1)[0].upper()] += 1
            continue
        arrival.append(event)
        groups[event.key].append(event)
    # Decided per key over all its copies, so arrival order cannot change the result.
    chosen: dict[tuple[str, int], TradeEvent] = {}
    claims: dict[tuple[str, int], TradeEvent] = {}
    conflicts: set[tuple[str, int]] = set()
    duplicates = replaced = 0
    for key, copies in groups.items():
        best = max(_BASIS_RANK[item.basis] for item in copies)
        top = [item for item in copies if _BASIS_RANK[item.basis] == best]
        if len({item.payload_sha256 for item in top}) > 1:
            conflicts.add(key)
            continue
        chosen[key] = min(top, key=lambda item: item.received_at)
        duplicates += len(top) - 1
        lower = [item for item in copies if _BASIS_RANK[item.basis] < best]
        if lower:
            replaced += 1
            duplicates += len(lower) - 1
            # Until the confirmation arrived, the earliest claim was what was known.
            claims[key] = min(lower, key=lambda item: item.received_at)
    ordered = sorted(chosen.values(), key=_order_key)
    position = {item.key: index for index, item in enumerate(ordered)}
    received = sorted(
        (item for item in arrival if item.key in position), key=lambda item: item.received_at
    )
    out_of_order = 0
    highest = -1
    for item in received:
        if position[item.key] < highest:
            out_of_order += 1
        highest = max(highest, position[item.key])
    return NormalizedFlow(
        events=tuple(ordered),
        covered_from=covered_from,
        covered_to=covered_to,
        gaps=tuple(sorted(gaps, key=lambda g: (g.start, g.end))),
        duplicates_dropped=duplicates,
        confirmed_replaced_claims=replaced,
        conflicts=tuple(sorted(conflicts)),
        refused=dict(refused),
        out_of_order_arrivals=out_of_order,
        ordered_by_time=sum(1 for item in ordered if item.slot is None),
        superseded_claims=claims,
    )


def _share(part: int, whole: int) -> str | None:
    return None if whole <= 0 else str((Decimal(part) / Decimal(whole)).quantize(Decimal("0.0001")))


def window_metrics(
    flow: NormalizedFlow,
    start: datetime,
    end: datetime,
    *,
    known_at: datetime,
    creator: str | None = None,
) -> dict[str, Any]:
    """Metrics of trades in [start, end) that this system had received by `known_at`.

    `known_at` is the point-in-time bound: an event received later is not
    counted, whatever its chain time. A window is complete only when it lies
    inside the covered interval, overlaps no gap and ends by `known_at`;
    otherwise every count is a lower bound and the reasons are listed.
    """
    if end <= start:
        raise ValueError("A window ends after it starts")
    incomplete: list[str] = []
    if flow.covered_from is None or flow.covered_to is None:
        incomplete.append("NOT_COVERED")
    else:
        if start < flow.covered_from:
            incomplete.append("STARTS_BEFORE_COVERAGE")
        if end > flow.covered_to:
            incomplete.append("ENDS_AFTER_COVERAGE")
    overlapping = [gap for gap in flow.gaps if gap.overlaps(start, end)]
    incomplete.extend(sorted({f"GAP_{gap.reason}" for gap in overlapping}))
    if end > known_at:
        incomplete.append("WINDOW_NOT_ELAPSED")
    if flow.conflicts:
        incomplete.append("CONFLICTING_EVENTS_EXCLUDED")

    trades = [
        item
        for item in flow.as_known_at(known_at)
        if start <= (item.occurred_at or item.received_at) < end
    ]
    buys = [item for item in trades if item.side == "BUY"]
    sells = [item for item in trades if item.side == "SELL"]
    buy_quote = sum(item.quote_raw or 0 for item in buys)
    sell_quote = sum(item.quote_raw or 0 for item in sells)
    by_buyer: Counter[str] = Counter()
    for item in buys:
        if item.trader:
            by_buyer[item.trader] += item.quote_raw or 0
    seconds = Decimal(str((min(end, known_at) - start).total_seconds()))
    minutes = seconds / 60 if seconds > 0 else None
    prices = [price for item in trades if (price := item.price()) is not None]
    first_half_end = start + (end - start) / 2
    first = sum(1 for item in trades if (item.occurred_at or item.received_at) < first_half_end)
    second = len(trades) - first
    patterns = _patterns(trades, buy_quote, sell_quote, by_buyer, first, second, creator)
    creator_sells = [item for item in sells if creator and item.trader == creator]
    drawdown = None
    if prices:
        peak = prices[0]
        worst = Decimal(0)
        for price in prices:
            peak = max(peak, price)
            worst = min(worst, price / peak - 1)
        drawdown = str(worst.quantize(Decimal("0.0001")))
    return {
        "rules": RULES_VERSION,
        "basis": "DERIVED",
        "inputs_by_basis": dict(sorted(Counter(item.basis for item in trades).items())),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "known_at": known_at.isoformat(),
        "complete": not incomplete,
        "incomplete_reasons": incomplete,
        "counts_are_lower_bounds": bool(incomplete),
        "trades": len(trades),
        "buys": len(buys),
        "sells": len(sells),
        "buy_quote_raw": str(buy_quote),
        "sell_quote_raw": str(sell_quote),
        "net_quote_raw": str(buy_quote - sell_quote),
        "trades_per_minute": None
        if minutes is None
        else str((Decimal(len(trades)) / minutes).quantize(Decimal("0.01"))),
        "unique_buyers": len({item.trader for item in buys if item.trader}),
        "unique_sellers": len({item.trader for item in sells if item.trader}),
        "traders_unknown": sum(1 for item in trades if not item.trader),
        "top_buyer_share": _share(max(by_buyer.values(), default=0), buy_quote),
        "top3_buyer_share": _share(sum(v for _, v in by_buyer.most_common(3)), buy_quote),
        "first_price": None if not prices else str(prices[0]),
        "last_price": None if not prices else str(prices[-1]),
        "price_change": None
        if len(prices) < 2
        else str((prices[-1] / prices[0] - 1).quantize(Decimal("0.0001"))),
        "max_drawdown": drawdown,
        "rate_first_half": first,
        "rate_second_half": second,
        "creator_sells": len(creator_sells),
        "creator_sold_base_raw": str(sum(item.base_raw for item in creator_sells)),
        "creator_known": creator is not None,
        "patterns": patterns,
        "thresholds": {key: str(value) for key, value in PATTERN_THRESHOLDS.items()},
    }


def _patterns(
    trades: list[TradeEvent],
    buy_quote: int,
    sell_quote: int,
    by_buyer: Counter[str],
    first: int,
    second: int,
    creator: str | None,
) -> list[str]:
    found: list[str] = []
    times = [item.occurred_at or item.received_at for item in trades]
    span = timedelta(seconds=float(PATTERN_THRESHOLDS["burst_seconds"]))
    need = int(PATTERN_THRESHOLDS["burst_trades"])
    for index in range(len(times) - need + 1):
        if times[index + need - 1] - times[index] <= span:
            found.append("BURST")
            break
    total = buy_quote + sell_quote
    if (
        total > 0
        and Decimal(sell_quote) / Decimal(total) >= PATTERN_THRESHOLDS["one_sided_sell_share"]
    ):
        found.append("ONE_SIDED_SELLING")
    if buy_quote > 0 and by_buyer:
        top = Decimal(max(by_buyer.values())) / Decimal(buy_quote)
        if top >= PATTERN_THRESHOLDS["dominant_buyer_share"]:
            found.append("DOMINANT_BUYER")
    if first > 0 and Decimal(second) / Decimal(first) >= PATTERN_THRESHOLDS["acceleration_ratio"]:
        found.append("ACCELERATING")
    if first > 0 and Decimal(second) / Decimal(first) <= PATTERN_THRESHOLDS["deceleration_ratio"]:
        found.append("DECELERATING")
    if creator and any(item.side == "SELL" and item.trader == creator for item in trades):
        found.append("CREATOR_SELLING")
    round_trips = defaultdict(set)
    for item in trades:
        if item.trader:
            round_trips[item.trader].add(item.side)
    if any(len(sides) == 2 for sides in round_trips.values()):
        # Same trader on both sides in one window: an observation, not wash trading.
        found.append("SAME_TRADER_BOTH_SIDES")
    return found


def as_observation(event: TradeEvent) -> dict[str, Any]:
    """The bundle form of one trade (`rh-solana-evidence-v1`, kind TRADE).

    `known_at` is the receipt time: the export may only carry trades whose
    receipt time was stored (schema v4, `src.solana.evidence.schema_v4`).
    """
    return {
        "kind": "TRADE",
        "event_time": None if event.occurred_at is None else event.occurred_at.isoformat(),
        "known_at": event.received_at.isoformat(),
        "basis": event.basis,
        "source": event.source,
        "status": event.commitment,
        "facts": {
            "signature": event.signature,
            "event_index": event.event_index,
            "slot": event.slot,
            "side": event.side,
            "trader": event.trader,
            "base_raw": str(event.base_raw),
            "quote_raw": None if event.quote_raw is None else str(event.quote_raw),
            "virtual_quote_reserves": None
            if event.virtual_quote_reserves is None
            else str(event.virtual_quote_reserves),
            "virtual_token_reserves": None
            if event.virtual_token_reserves is None
            else str(event.virtual_token_reserves),
            "payload_sha256": event.payload_sha256,
        },
    }


def coverage_observation(
    start: datetime, end: datetime | None, *, known_at: datetime, source: str
) -> dict[str, Any]:
    """A covered interval of a trade source in bundle form (kind TRADE_COVERAGE).

    An open interval (`end` None) was still covered when it was recorded.
    """
    return {
        "kind": "TRADE_COVERAGE",
        "event_time": start.isoformat(),
        "known_at": known_at.isoformat(),
        "basis": "MEASURED",
        "source": source,
        "status": "COVERED",
        "facts": {"start": start.isoformat(), "end": None if end is None else end.isoformat()},
    }


def gap_observation(gap: CoverageGap, *, known_at: datetime, source: str) -> dict[str, Any]:
    """A coverage gap in bundle form (kind TRADE_COVERAGE_GAP), known when recorded."""
    return {
        "kind": "TRADE_COVERAGE_GAP",
        "event_time": gap.start.isoformat(),
        "known_at": known_at.isoformat(),
        "basis": "MEASURED",
        "source": source,
        "status": gap.reason,
        "facts": {"start": gap.start.isoformat(), "end": gap.end.isoformat()},
    }


__all__ = [
    "PATTERN_THRESHOLDS",
    "RULES_VERSION",
    "CoverageGap",
    "NormalizedFlow",
    "RefusedEvent",
    "TradeEvent",
    "as_observation",
    "coverage_observation",
    "gap_observation",
    "normalize",
    "window_metrics",
]
