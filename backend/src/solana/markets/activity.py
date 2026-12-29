"""Trading activity on a 5-minute grid, with what is known kept apart from what is not. Pure.

An interval is one of

    ACTIVE        at least one proven trade
    SILENT        observed from start to end, no trade
    PARTIAL       observed for a part of it only, no trade seen (interrupted)
    UNOBSERVED    not observed at all
    BEFORE_START  the token did not exist yet

A missing observation is never inactivity: a threshold is True when the proven
active intervals reach it, False only when it could not be reached even if every
unknown interval had traded, and None (unknown) otherwise.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from statistics import median
from typing import Any, Final

from src.solana.markets import rules

TOLERANCE: Final = 1.0  # seconds: program clocks have a resolution of one second


class State(StrEnum):
    ACTIVE = "ACTIVE"
    SILENT = "SILENT"
    PARTIAL = "PARTIAL"
    UNOBSERVED = "UNOBSERVED"
    BEFORE_START = "BEFORE_START"


UNKNOWN: Final = (State.PARTIAL, State.UNOBSERVED)


@dataclass(frozen=True)
class Trade:
    at: datetime
    side: str  # BUY / SELL
    quote: int  # raw quote units
    tokens: int
    trader: str
    known_at: datetime
    quote_mint: str
    price: float | None = None  # quote per token after the trade
    slot: int = 0
    signature: str = ""
    counted: bool = True  # False: in another unit, so its amount is in no sum


@dataclass(frozen=True)
class Coverage:
    start: datetime
    end: datetime
    known_at: datetime
    basis: str  # TRADES (log watch) / STATES (account watch) / DIRECTORY


@dataclass(frozen=True)
class Change:
    """A proven change of the market's own account: a trade without its trader."""

    at: datetime
    known_at: datetime
    price: float | None
    liquidity: int | None


@dataclass(frozen=True)
class Bar:
    """A directory's own 5-minute bar; it exists only where the directory saw trades."""

    start: datetime
    open: float
    high: float
    low: float
    close: float
    volume_usd: float
    known_at: datetime


@dataclass
class Slot:
    start: datetime
    trades: int = 0
    buys: int = 0
    sells: int = 0
    changes: int = 0
    quote: int = 0
    traders: set[str] = field(default_factory=set)
    covered: float = 0.0
    trade_covered: float = 0.0  # observed for trades themselves, not only for account states
    bar_covered: float = 0.0  # a directory's answer speaks for it
    uncounted: int = 0
    state: State = State.UNOBSERVED
    first: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    bar: Bar | None = None  # a directory's own figures: USD, never mixed with `quote`

    @property
    def volume_complete(self) -> bool:
        full = rules.STEP.total_seconds() - TOLERANCE
        return self.trade_covered >= full and not self.uncounted

    @property
    def bar_complete(self) -> bool:
        return self.bar is not None or self.bar_covered >= rules.STEP.total_seconds() - TOLERANCE


@dataclass(frozen=True)
class Tally:
    active: int
    silent: int
    partial: int
    unobserved: int
    before: int = 0

    @property
    def total(self) -> int:
        return self.active + self.silent + self.partial + self.unobserved + self.before

    @property
    def unknown(self) -> int:
        return self.partial + self.unobserved

    def at_least(self, needed: int) -> bool | None:
        if self.active >= needed:
            return True
        return None if self.active + self.unknown >= needed else False

    def at_most(self, limit: int) -> bool | None:
        if self.active > limit:
            return False
        return True if self.active + self.unknown <= limit else None

    def as_dict(self) -> dict[str, int]:
        return {
            "active": self.active,
            "silent": self.silent,
            "partial": self.partial,
            "unobserved": self.unobserved,
            "before": self.before,
            "total": self.total,
        }


def floor(moment: datetime) -> datetime:
    step = int(rules.STEP.total_seconds())
    return datetime.fromtimestamp(int(moment.timestamp()) // step * step, UTC)


def merged(items: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    found: list[tuple[datetime, datetime]] = []
    for start, end in sorted(items):
        if end <= start:
            continue
        if found and start <= found[-1][1]:
            found[-1] = (found[-1][0], max(found[-1][1], end))
        else:
            found.append((start, end))
    return found


@dataclass
class Grid:
    """All intervals of a market that carry any information, as of one moment."""

    as_of: datetime
    created_at: datetime | None
    slots: dict[datetime, Slot]

    @property
    def end(self) -> datetime:
        """The end of the last completed interval."""
        return floor(self.as_of)

    def slot(self, start: datetime) -> Slot:
        found = self.slots.get(start)
        if found is None:
            found = Slot(start)
        if (
            found.state is not State.ACTIVE
            and self.created_at is not None
            and start + rules.STEP <= self.created_at
        ):
            found.state = State.BEFORE_START
        return found

    def last(self, count: int, end: datetime | None = None) -> list[Slot]:
        """The `count` intervals before `end` (default: the completed ones), oldest first."""
        stop = end or self.end
        return [self.slot(stop - rules.STEP * (count - i)) for i in range(count)]

    def steps(self, count: int, end: datetime | None = None) -> Tally:
        return tally([s.state for s in self.last(count, end)])

    def blocks(self, count: int, size: int, end: datetime | None = None) -> list[State]:
        """`count` blocks of `size` intervals each (hours, days), oldest first."""
        width, stop = rules.STEP * size, end or self.end
        first = stop - width * count
        states: list[list[State]] = [[] for _ in range(count)]
        early = [0] * count  # recorded intervals that lie before the token
        for start in self.slots:
            if first <= start < stop:
                index = int((start - first) / width)
                states[index].append(self.slot(start).state)
                if self.created_at is not None and start + rules.STEP <= self.created_at:
                    early[index] += 1
        for index, known in enumerate(states):
            # Intervals without any record: before the token, or not observed.
            before = 0
            if self.created_at is not None:
                before = min(size, max(0, (self.created_at - first - width * index) // rules.STEP))
            if len(known) - early[index] < size - before:
                known.append(State.UNOBSERVED)
            if early[index] < before:
                known.append(State.BEFORE_START)
        return [block_state(known) for known in states]

    def hours(self, count: int = rules.HOURS_PER_DAY, end: datetime | None = None) -> Tally:
        return tally(self.blocks(count, rules.STEPS_PER_HOUR, end))

    def days(self, count: int = rules.DAYS_PER_WEEK) -> Tally:
        return tally(self.blocks(count, rules.STEPS_PER_HOUR * rules.HOURS_PER_DAY))


def block_state(states: Sequence[State]) -> State:
    if State.ACTIVE in states:
        return State.ACTIVE
    seen = set(states)
    if seen == {State.BEFORE_START}:
        return State.BEFORE_START
    if seen <= {State.SILENT, State.BEFORE_START}:
        return State.SILENT
    if seen <= {State.UNOBSERVED, State.BEFORE_START}:
        return State.UNOBSERVED
    return State.PARTIAL


def tally(states: Iterable[State]) -> Tally:
    found = Counter(states)
    return Tally(
        found[State.ACTIVE],
        found[State.SILENT],
        found[State.PARTIAL],
        found[State.UNOBSERVED],
        found[State.BEFORE_START],
    )


def _spread(
    slots: dict[datetime, Slot], periods: Iterable[tuple[datetime, datetime]], name: str
) -> None:
    for start, end in periods:
        at = floor(start)
        while at < end:
            seconds = (min(end, at + rules.STEP) - max(start, at)).total_seconds()
            if seconds > 0:
                slot = slots.setdefault(at, Slot(at))
                setattr(slot, name, getattr(slot, name) + seconds)
            at += rules.STEP


def build(
    trades: Sequence[Trade],
    coverage: Sequence[Coverage],
    changes: Sequence[Change] = (),
    bars: Sequence[Bar] = (),
    *,
    as_of: datetime,
    created_at: datetime | None = None,
    since: datetime | None = None,
    one_market: bool = True,
) -> Grid:
    """The grid as it could be known at `as_of`: later knowledge is left out.

    Every observation follows one curve or one pool. `one_market=False`: the token
    has more of them, so silence in the observed one is no silence of the token."""
    start_limit = since or as_of - rules.HISTORY
    slots: dict[datetime, Slot] = {}
    prices: list[tuple[datetime, int, float]] = []
    for trade in trades:
        if trade.known_at > as_of or trade.at > as_of or trade.at < start_limit:
            continue
        slot = slots.setdefault(floor(trade.at), Slot(floor(trade.at)))
        slot.trades += 1
        slot.buys += trade.side == "BUY"
        slot.sells += trade.side == "SELL"
        slot.quote += trade.quote if trade.counted else 0
        slot.uncounted += not trade.counted
        slot.traders.add(trade.trader)
        if trade.price is not None:
            prices.append((trade.at, trade.slot, trade.price))
    for change in changes:
        if change.known_at > as_of or change.at > as_of or change.at < start_limit:
            continue
        slot = slots.setdefault(floor(change.at), Slot(floor(change.at)))
        slot.changes += 1
        if change.price is not None:
            prices.append((change.at, 0, change.price))
    known = [c for c in coverage if c.known_at <= as_of and c.end > start_limit]
    clipped = [(max(c.start, start_limit), min(c.end, as_of), c.basis) for c in known]
    _spread(slots, merged((a, b) for a, b, _ in clipped), "covered")
    for basis, name in (("TRADES", "trade_covered"), ("DIRECTORY", "bar_covered")):
        _spread(slots, merged((a, b) for a, b, kind in clipped if kind == basis), name)
    for bar in bars:
        if bar.known_at > as_of or bar.start < start_limit or bar.start + rules.STEP > as_of:
            continue
        slots.setdefault(bar.start, Slot(bar.start)).bar = bar
    for at, _, price in sorted(prices):
        slot = slots[floor(at)]
        slot.first = price if slot.first is None else slot.first
        slot.high = price if slot.high is None else max(slot.high, price)
        slot.low = price if slot.low is None else min(slot.low, price)
        slot.close = price
    full = rules.STEP.total_seconds() - TOLERANCE
    for slot in slots.values():
        if slot.trades or slot.changes or slot.bar is not None:
            slot.state = State.ACTIVE
        elif slot.covered >= full and one_market:
            slot.state = State.SILENT
        elif slot.covered > 0:
            slot.state = State.PARTIAL
    return Grid(as_of, created_at, slots)


def pauses(
    trades: Sequence[Trade],
    coverage: Sequence[Coverage],
    as_of: datetime,
    signs: Sequence[datetime] = (),
) -> dict[str, Any]:
    """Pauses inside observation (proven) and between recorded trades (an upper bound).

    `signs`: moments of proven trading without a recorded trade (account changes,
    both ends of a directory's bar). They end a pause; they are no trade times."""
    times = sorted(t.at for t in trades if t.known_at <= as_of and t.at <= as_of)
    known = [c for c in coverage if c.known_at <= as_of]
    periods = merged((c.start, min(c.end, as_of)) for c in known)
    proven = 0.0
    gaps: list[float] = []
    for start, end in periods:
        points = [start, *sorted(t for t in [*times, *signs] if start <= t <= end), end]
        proven = max(
            proven,
            *(b.timestamp() - a.timestamp() for a, b in zip(points, points[1:], strict=False)),
        )
    for start, end in merged((c.start, min(c.end, as_of)) for c in known if c.basis == "TRADES"):
        inside = [t for t in times if start <= t <= end]
        gaps.extend((b - a).total_seconds() for a, b in zip(inside, inside[1:], strict=False))
    between = [(b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)]
    return {
        "longest_proven_seconds": round(proven) if periods else None,
        "longest_between_trades_seconds": round(max(between)) if between else None,
        "median_gap_seconds": round(float(median(gaps)), 1) if gaps else None,
        "gaps_measured": len(gaps),
    }


def volume_of(slots: Sequence[Slot]) -> tuple[int, bool]:
    """Recorded volume and whether the whole window was observed (else: at least)."""
    return sum(s.quote for s in slots), all(
        s.volume_complete or s.state is State.BEFORE_START for s in slots
    )


def bar_volume_of(slots: Sequence[Slot]) -> tuple[float, bool]:
    """The same from a directory's bars, in USD: its largest pool alone."""
    return sum(s.bar.volume_usd for s in slots if s.bar is not None), all(
        s.bar_complete or s.state is State.BEFORE_START for s in slots
    )


def strongest_share(volumes: Sequence[float], count: int = 3) -> float | None:
    volumes = sorted(volumes, reverse=True)
    total = sum(volumes)
    return round(sum(volumes[:count]) / total, 4) if total else None


def windows(trades: Sequence[Trade], as_of: datetime) -> Mapping[str, dict[str, int]]:
    """Trades, buys, sells and distinct wallets in the last 5m … 24h (rolling)."""
    found = {}
    for name, seconds in (
        ("5m", 300),
        ("15m", 900),
        ("1h", 3_600),
        ("6h", 21_600),
        ("24h", 86_400),
    ):
        start = as_of - timedelta(seconds=seconds)
        inside = [t for t in trades if start < t.at <= as_of and t.known_at <= as_of]
        buyers = {t.trader for t in inside if t.side == "BUY"}
        sellers = {t.trader for t in inside if t.side == "SELL"}
        found[name] = {
            "trades": len(inside),
            "buys": sum(1 for t in inside if t.side == "BUY"),
            "sells": sum(1 for t in inside if t.side == "SELL"),
            "buyers": len(buyers),
            "sellers": len(sellers),
            "wallets": len(buyers | sellers),
        }
    return found
