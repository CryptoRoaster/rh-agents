"""Whether the time before a signal was observed without a gap, and who could know it when.

"Watched for 300 seconds at some time" says nothing about a signal. For every length the
stretch that ends with the trigger is judged, by two independent proofs:

    CHAIN   every trade of the stretch continues the reserves of the one before it, back to
            a trade before the stretch. This is what the checks in force ask for.
    WATCH   one subscription was confirmed over the whole stretch and no trade is missing
            inside it. The checks in force do not use it.

A proof counts at a moment only if its rows had been written by then. Pure.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.hub.flow import Span, clipped, merged
from src.solana.wallets.watchproof import COMMIT, Proof, covers, known, spans

LENGTHS: Final = (30, 60, 120, 300, 600, 900, 1_800, 3_600)

KNOWN: Final = "PROVABLE_AT_DECISION"
LATER: Final = "PROVEN_ONLY_LATER"
BROKEN: Final = "TECHNICAL_BREAK"
PAUSED: Final = "BUDGET_PAUSE"
SHORT: Final = "WATCH_BEGAN_LATER"
ROTATED: Final = "ENDED_BY_RULE"
MISSING: Final = "NOT_OBSERVED"
UNKNOWN: Final = "UNKNOWN"
PROOFS: Final = ("chain", "watch", "watch_only", "in_validity")
STATES: Final[dict[str, str]] = {
    KNOWN: "vollständig und zur Entscheidung belegbar",
    LATER: "vollständig, aber erst danach belegt",
    BROKEN: "Verbindung gewechselt oder abgebrochen, oder Trades fehlen",
    PAUSED: "Budgetpause im Fenster",
    SHORT: "Beobachtung begann erst im Fenster",
    ROTATED: "Platz nach Regel freigegeben, später neu beobachtet",
    MISSING: "nicht beobachtet",
    UNKNOWN: "Vollständigkeit unbekannt",
}


@dataclass(frozen=True)
class Link:
    """One recorded trade: its place in the reserve chain and when its row was written."""

    at: datetime
    written: datetime
    chained: bool  # the trade before it is recorded
    first: bool = False  # the market's own first trade: nothing can be missing before it


@dataclass
class Market:
    mint: str
    links: Sequence[Link] = ()  # in chain order
    proofs: Sequence[Proof] = ()
    pauses: Sequence[Span] = ()  # without credits
    breaks: Sequence[Span] = ()  # without a connection for any other reason
    recorded_from: datetime | None = None
    dark: Sequence[Span] = ()  # without a connection, and nothing tells why
    _times: list[datetime] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._times = [x.at for x in self.links]

    def chain(
        self, start: datetime, end: datetime, by: datetime | None = None,
        commit: timedelta = COMMIT,
    ) -> datetime | None:  # fmt: skip
        """When the chain over the stretch could be read as a whole. None: it does not
        reach back over the start. Block times are whole seconds: among the trades of the
        last one, the newest that was there `by` then ends the stretch."""
        last = bisect_right(self._times, end) - 1
        if last < 0:
            return None
        if by is not None:
            same = range(bisect_left(self._times, end), last + 1)
            last = max((i for i in same if self.links[i].written + commit < by), default=last)
        written, index = self.links[last].written, last
        while self.links[index].at > start:
            link = self.links[index]
            written = max(written, link.written)
            if link.first:
                return written
            if not link.chained or index == 0:
                return None
            index -= 1
        return max(written, self.links[index].written)

    def since(self, start: datetime) -> Market:
        """The market as one who came at `start` knows it: without any trade from before.
        What had its block before it and was received after it is left out as well."""
        return replace(self, links=self.links[bisect_left(self._times, start) :])

    def unbroken(self, start: datetime, moment: datetime) -> float:
        """Seconds before the moment in which one who watched since `start` missed no trade,
        by the rule of `_gap`: the first trade seen says nothing of what came before it."""
        lo, hi = bisect_left(self._times, start), bisect_right(self._times, moment)
        broken = (x.at for x in reversed(self.links[lo + 1 : hi]) if not x.chained and not x.first)
        return (moment - next(broken, start)).total_seconds()

    def _gap(self, start: datetime, end: datetime) -> bool:
        """A trade inside the stretch whose predecessor is missing though it was watched.
        The first one inside has its predecessor before the stretch: that is a gap only if
        one watch saw both, for then it should have seen what is missing between them."""
        lo, hi = bisect_right(self._times, start), bisect_right(self._times, end)
        if any(not x.chained and not x.first for x in self.links[lo + 1 : hi]):
            return True
        if not 0 < lo < hi or self.links[lo].chained or self.links[lo].first:
            return False
        before, at = self._times[lo - 1], self._times[lo]
        return any(p.start <= before and p.until >= at for p in self.proofs)

    def watch(self, start: datetime, end: datetime) -> datetime | None:
        """When the observation of the whole stretch could be read. None: never."""
        # The trigger itself is received a moment after its block time.
        whole = [p for p in self.proofs if p.start <= start]
        if self._gap(start, end):
            return None
        own = [p.recorded_at for p in whole if p.until >= end]
        for p in whole:
            # A running proof ends a moment before its frame (`ARRIVAL`). The trades from
            # there to the trigger have to follow one another without one missing.
            if not p.final and start < p.until < end:
                tail = self.chain(p.until, end)
                own += [] if tail is None else [max(p.recorded_at, tail)]
        if own:
            return min(own)
        if not covers(spans(self.proofs), start, end):
            return None
        # Several overlapping watches together: known with the last of them.
        inside = [p for p in self.proofs if p.start < end and p.until > start]
        return max(p.recorded_at for p in inside)

    def state(
        self, moment: datetime, length: int, decided: datetime | None,
        commit: timedelta = COMMIT,
    ) -> dict[str, Any]:  # fmt: skip
        """The stretch of `length` seconds that ends at `moment`. `commit`: the longest from
        the stamp of a row until another process can read it."""
        start = moment - timedelta(seconds=length)
        chain, watched = self.chain(start, moment, decided, commit), self.watch(start, moment)
        found = [x for x in (chain, watched) if x is not None]
        out: dict[str, Any] = {
            "chain": chain is not None, "watch": watched is not None,
            "known_at": min(found) if found else None,
        }  # fmt: skip
        if found:
            # A stamp is taken before its commit: the row counts strictly after both.
            timely = decided is not None and min(found) + commit < decided
            return {**out, "state": KNOWN if timely else LATER}
        return {**out, "state": self._why(start, moment)}

    def _why(self, start: datetime, end: datetime) -> str:
        if self.recorded_from is None or start < self.recorded_from:
            return UNKNOWN
        proven = clipped(spans(self.proofs), start, end)
        if not proven:
            if clipped(self.pauses, start, end):
                return PAUSED
            return UNKNOWN if clipped(self.dark, start, end) else MISSING
        if self._gap(start, end):
            return BROKEN
        if len(proven) == 1 and proven[0][0] > start:
            # Nothing of this market was seen earlier in the stretch: no gap, a late start.
            return SHORT
        # It was seen, then not, then again (or not up to the end): why the gap?
        gap = (proven[-2][1], proven[-1][0]) if len(proven) > 1 else (proven[0][1], end)
        if clipped(self.breaks, *gap):
            return BROKEN
        if clipped(self.pauses, *gap):
            return PAUSED
        return UNKNOWN if clipped(self.dark, *gap) else ROTATED

    def longest(self) -> float:
        return max(((b - a).total_seconds() for a, b in spans(self.proofs)), default=0.0)


@dataclass(frozen=True)
class Trigger:
    key: str
    strategy: str
    mint: str
    at: datetime
    decided: datetime | None  # when the decision read its rows, or the latest that can be
    valid_until: datetime | None = None
    commit: timedelta = COMMIT


def per_market(markets: Iterable[Market], start: datetime, end: datetime) -> dict[str, int]:
    """Markets with an unbroken watch of at least each length at some time in the span."""
    longest = []
    for m in markets:
        inside = merged(clipped(spans(m.proofs), start, end))
        longest.append(max(((b - a).total_seconds() for a, b in inside), default=0.0))
    return {str(n): sum(1 for x in longest if x >= n) for n in LENGTHS}


def per_signal(triggers: Iterable[Trigger], markets: Mapping[str, Market]) -> dict[str, Any]:
    """By strategy and length: how many signals had the stretch before them, how many could
    know it when they were decided, and why the others did not."""
    states: dict[tuple[str, int], Counter[str]] = {}
    proofs: dict[tuple[str, int], Counter[str]] = {}
    ever: dict[tuple[str, int], int] = Counter()
    signals: Counter[str] = Counter()
    for trigger in triggers:
        signals[trigger.strategy] += 1
        market = markets.get(trigger.mint, Market(trigger.mint))
        long = market.longest()
        for n in LENGTHS:
            place = trigger.strategy, n
            found = market.state(trigger.at, n, trigger.decided, trigger.commit)
            states.setdefault(place, Counter())[found["state"]] += 1
            own = proofs.setdefault(place, Counter())
            own["chain"] += found["chain"]
            own["watch"] += found["watch"]
            own["watch_only"] += found["watch"] and not found["chain"]
            known_at, end = found["known_at"], trigger.valid_until
            own["in_validity"] += (
                known_at is not None and end is not None and known_at + trigger.commit < end
            )
            ever[place] += long >= n
    return {
        "states": STATES,
        "strategies": {
            strategy: {
                "signals": count,
                "lengths": {
                    str(n): {
                        "ever_in_the_market": ever[strategy, n],
                        "before_the_signal": states[strategy, n][KNOWN]
                        + states[strategy, n][LATER],
                        **{k: states[strategy, n][k] for k in STATES},
                        **{k: proofs[strategy, n][k] for k in PROOFS},
                    }
                    for n in LENGTHS
                },
            }
            for strategy, count in sorted(signals.items())
        },
    }


def provable(market: Market, start: datetime, end: datetime, at: datetime) -> bool:
    """The WATCH proof alone, with only the rows a reader had at `at`."""
    return not market._gap(start, end) and covers(spans(known(market.proofs, at)), start, end)


__all__ = [
    "KNOWN", "LATER", "LENGTHS", "STATES", "Link", "Market", "Trigger", "per_market", "per_signal",
    "provable",
]  # fmt: skip
