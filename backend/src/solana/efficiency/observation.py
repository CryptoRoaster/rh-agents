"""What was observed of a market, and when: one answer for every reader. Pure.

A trade count alone says nothing about completeness. Whether a market was quiet or
nobody was looking is decided by the subscriptions, whether trades are missing inside
one by the reserve chain (`Tape`). Both are kept apart, and what neither shows stays
UNKNOWN.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.hub.flow import Span, clipped, gaps, merged, seconds
from src.solana.hub.parts import share

LENGTHS: Final = (30, 60, 120, 300, 600, 900, 1_800, 3_600)
SETTLE: Final = timedelta(seconds=5)  # a notification may still be on its way

OBSERVED: Final = "OBSERVED"
QUIET: Final = "OBSERVED_NO_TRADES"
PARTIAL: Final = "PARTIAL"
NOT_OBSERVED: Final = "NOT_OBSERVED"
DISCONNECTED: Final = "DISCONNECTED"
BUDGET_PAUSE: Final = "BUDGET_PAUSE"
FAULT: Final = "FAULT"
UNKNOWN: Final = "UNKNOWN"
STATES: Final[dict[str, str]] = {
    OBSERVED: "beobachtet, mit Trades",
    QUIET: "beobachtet, belegt ohne Trades",
    PARTIAL: "teilweise beobachtet oder Trades fehlen",
    NOT_OBSERVED: "nicht beobachtet",
    DISCONNECTED: "Verbindung unterbrochen",
    BUDGET_PAUSE: "Budgetpause",
    FAULT: "technische Störung",
    UNKNOWN: "unbekannt",
}


@dataclass(frozen=True)
class Watched:
    """One subscription of one market."""

    mint: str
    start: datetime
    end: datetime
    reason: str = "ENDED"
    trades: int = 0

    @property
    def span(self) -> Span:
        return self.start, self.end


@dataclass(frozen=True)
class Pause:
    """A stretch without any connection, with its known cause."""

    start: datetime
    end: datetime
    cause: str  # BUDGET_PAUSE / DISCONNECTED / FAULT


@dataclass
class Course:
    """Everything recorded about the observation of one market."""

    mint: str
    watches: Sequence[Watched] = ()
    trades: Sequence[datetime] = ()  # event times
    breaks: Sequence[datetime] = ()  # trades whose predecessor is missing in the chain
    pauses: Sequence[Pause] = ()
    recorded_from: datetime | None = None  # before this nothing says what was watched
    spans: list[Span] = field(init=False)

    def __post_init__(self) -> None:
        self.spans = merged([w.span for w in self.watches])
        self.trades = sorted(self.trades)
        self.breaks = sorted(self.breaks)

    def _count(self, times: Sequence[datetime], start: datetime, end: datetime) -> int:
        return bisect_right(times, end) - bisect_left(times, start)

    def state(self, start: datetime, end: datetime) -> str:
        """What is known of `start` to `end`. Only a whole and unbroken observation
        counts as one; everything less names its cause or stays UNKNOWN."""
        if end < start:
            raise ValueError("END_BEFORE_START")
        inside = clipped(self.spans, start, end) if end > start else []
        whole = any(a <= start and end <= b for a, b in self.spans)
        if whole:
            if self._count(self.breaks, start, end):
                return PARTIAL
            return OBSERVED if self._count(self.trades, start, end) else QUIET
        if self.recorded_from is None or start < self.recorded_from:
            return PARTIAL if inside else UNKNOWN
        if seconds(inside) > 0:
            return PARTIAL
        causes = {p.cause for p in self.pauses if p.start < end and p.end > start}
        for cause in (FAULT, DISCONNECTED, BUDGET_PAUSE):
            if cause in causes:
                return cause
        return NOT_OBSERVED

    def longest(self) -> float:
        return max(((b - a).total_seconds() for a, b in self.spans), default=0.0)

    def around(self, moment: datetime, before: int, after: int) -> dict[str, Any]:
        """The observation before and after a signal, and what both prove."""
        lo, hi = moment - timedelta(seconds=before), moment + timedelta(seconds=after)
        span = next(((a, b) for a, b in self.spans if a <= moment <= b), None)
        return {
            "before": self.state(lo, moment),
            "after": self.state(moment, hi),
            "seconds_before": 0.0 if span is None else (moment - span[0]).total_seconds(),
            "seconds_after": 0.0 if span is None else (span[1] - moment).total_seconds(),
        }

    def provable(self, moment: datetime) -> bool:
        """Whether an entry or exit at `moment` rests on an observed market: watched then
        and for as long as a notification may take, with no trade missing before it."""
        return any(
            a <= moment and moment + SETTLE <= b and not self._count(self.breaks, a, moment)
            for a, b in self.spans
        )

    def quality(self) -> float | None:
        """Share of the recorded trades whose predecessor is known. None without any."""
        return None if not self.trades else round(1 - len(self.breaks) / len(self.trades), 4)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mint": self.mint,
            "intervals": [[a.isoformat(), b.isoformat()] for a, b in self.spans],
            "seconds": round(seconds(self.spans), 1),
            "longest_seconds": round(self.longest(), 1),
            "trades": len(self.trades),
            "missing_links": len(self.breaks),
            "price_course_quality": self.quality(),
        }


def coverage(
    watches: Sequence[Watched], start: datetime, end: datetime, *, slots: int,
    connected: Sequence[Span] | None = None,
) -> dict[str, Any]:  # fmt: skip
    """The time with at least one market under observation, and how the slots were used.
    Overlapping watches count once for the time and each for the market hours."""
    span = (end - start).total_seconds()
    own = [w for w in watches if w.start < end and w.end > start]
    held = {w: seconds(clipped([w.span], start, end)) for w in own}
    active = merged(clipped([w.span for w in own], start, end))
    market = sum(held.values())
    useful = sum(s for w, s in held.items() if w.trades)
    linked = None if connected is None else merged(clipped(connected, start, end))
    possible = None if linked is None else seconds(linked) * slots
    per_market: dict[str, list[Span]] = {}
    for watch in own:
        per_market.setdefault(watch.mint, []).append(watch.span)
    longest = [
        max((b - a).total_seconds() for a, b in merged(clipped(spans, start, end)))
        for spans in per_market.values()
    ]
    between = gaps(active, start, end, 1)
    return {
        "seconds": span,
        "covered_seconds": round(seconds(active), 1),
        "share": share(seconds(active), span),
        "market_hours": round(market / 3_600, 2),
        "market_hours_with_trades": round(useful / 3_600, 2),
        "watches": len(own),
        "markets": len(per_market),
        "slot_hours_day": round(span * slots / 3_600, 2),
        "slot_hours_connected": None if possible is None else round(possible / 3_600, 2),
        "slot_use": share(market, possible),
        "slot_use_with_trades": share(useful, possible),
        "idle_slot_hours": None
        if possible is None
        else round(max(0.0, possible - market) / 3_600, 2),
        "at_least": {str(n): sum(1 for x in longest if x >= n) for n in LENGTHS},
        "pauses": len(between),
        "longest_pause_seconds": round(max((seconds([g]) for g in between), default=0.0)),
        # How many trades the network had is not recorded anywhere here.
        "trade_coverage_total": UNKNOWN,
    }


def parallel(watches: Sequence[Watched], start: datetime, end: datetime) -> dict[str, float]:
    """Seconds with exactly 0, 1, 2, ... markets under observation at once."""
    per_market: dict[str, list[Span]] = {}
    for watch in watches:
        per_market.setdefault(watch.mint, []).append(watch.span)
    edges: list[tuple[datetime, int]] = []
    for spans in per_market.values():
        for a, b in merged(clipped(spans, start, end)):
            edges += [(a, 1), (b, -1)]
    out: dict[str, float] = {}
    at, held = start, 0
    for moment, step in sorted(edges):
        if moment > at:
            out[str(held)] = out.get(str(held), 0.0) + (moment - at).total_seconds()
        at, held = max(at, moment), held + step
    if end > at:
        out[str(held)] = out.get(str(held), 0.0) + (end - at).total_seconds()
    return {k: round(v, 1) for k, v in sorted(out.items())}


def ends(watches: Iterable[Watched]) -> dict[str, dict[str, Any]]:
    """Why watches ended, with the time and the trades each reason stands for."""
    found: dict[str, list[Watched]] = {}
    for watch in watches:
        found.setdefault(watch.reason.split(":")[0], []).append(watch)
    return {
        key: {
            "watches": len(own),
            "hours": round(sum((w.end - w.start).total_seconds() for w in own) / 3_600, 2),
            "trades": sum(w.trades for w in own),
        }
        for key, own in sorted(found.items(), key=lambda x: -len(x[1]))
    }


def tallied(states: Iterable[str]) -> Mapping[str, int]:
    out = dict.fromkeys(STATES, 0)
    for state in states:
        out[state] += 1
    return out


__all__ = [
    "BUDGET_PAUSE", "DISCONNECTED", "FAULT", "LENGTHS", "NOT_OBSERVED", "OBSERVED", "PARTIAL",
    "QUIET", "STATES", "UNKNOWN", "Course", "Pause", "Watched", "coverage", "ends", "parallel",
    "tallied",
]  # fmt: skip
