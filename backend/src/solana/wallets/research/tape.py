"""The recorded market of one mint, with the silence a live subscription proves.

`analytics.market.MintMarket` proves a state only between two directly linked
trades. That leaves the end of every recording unknown, and with it exactly
the markets that died: judging only markets that kept trading would flatter
every strategy. While a market was subscribed (`wi_market_watches`), the absence
of a trade was observed too, so after the last recorded trade the state still
stands until the subscription ended (less `SETTLE`). Nothing else is added:
outside a subscription, or where the reserve chain breaks, the state stays
UNKNOWN.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final

from src.solana.wallets.analytics.market import CurveState, MarketTrade, MintMarket

SETTLE: Final = timedelta(seconds=5)  # a notification may still be on its way


@dataclass(frozen=True)
class Security:
    known_at: datetime
    verdict: str
    reasons: tuple[str, ...]
    facts: dict[str, object] = field(default_factory=dict)
    source_key: str = ""


@dataclass
class Tape(MintMarket):
    watches: list[tuple[datetime, datetime]] = field(default_factory=list)
    security: list[Security] = field(default_factory=list)
    amm_trades: int = 0

    def _silent(self, last: int, moment: datetime) -> bool:
        """No trade after the last recorded one until `moment`, by observation."""
        if last != len(self.trades) - 1:
            return False
        at = self.trades[last].at
        return any(
            start <= at + timedelta(seconds=1) and moment <= end - SETTLE
            for start, end in self.watches
        )

    def state_at(self, moment: datetime) -> tuple[CurveState | None, str]:
        state, why = super().state_at(moment)
        if state is not None or why != "NO_PROVEN_SUCCESSOR":
            return state, why
        last = self._end_of_chain(bisect_right(self._times, moment.timestamp()) - 1)
        if not self._silent(last, moment):
            return None, why
        tier = self._fee_tier(last)
        if tier is None:
            return None, "FEE_TIER_UNKNOWN"
        trade = self.trades[last]
        return (
            CurveState(
                trade.vq, trade.vt, trade.rq, trade.rt, tier[0], tier[1], "OBSERVED_SILENCE"
            ),
            "PROVEN",
        )

    def _end_of_chain(self, last: int) -> int:
        """Within one second the sort order may differ from the chain order."""
        stamp = self._times[last]
        for _ in range(64):
            following = self._next.get(last)
            if following is None or self._times[following] > stamp:
                return last
            last = following
        return last

    def window_proven(self, start: datetime, end: datetime) -> bool:
        if super().window_proven(start, end):
            return True
        if not self.trades:
            return False
        index = bisect_right(self._times, start.timestamp()) - 1
        if index < 0:
            return False
        for _ in range(len(self.trades)):
            following = self._next.get(index)
            if following is None:
                return self._silent(index, end)
            if self._times[following] >= end.timestamp():
                return True
            index = following
        return False

    def proven_since(self, index: int) -> int:
        """The first trade of the unbroken chain that reaches trade `index`."""
        return self._chain_start[index] if index < len(self._chain_start) else index

    _chain_start: list[int] = field(default_factory=list, repr=False)

    def prepare(self) -> Tape:
        before = len(self.trades)
        super().prepare()
        self.amm_trades = before - len(self.trades)
        self._order_by_chain()
        previous = {b: a for a, b in self._next.items()}
        starts: list[int] = []
        for index in range(len(self.trades)):
            earlier = previous.get(index)
            starts.append(starts[earlier] if earlier is not None and earlier < index else index)
        self._chain_start = starts
        return self

    def _order_by_chain(self) -> None:
        """Within one slot the signature order is arbitrary: follow the chain."""
        previous = {b: a for a, b in self._next.items()}
        order: list[int] = []
        placed: set[int] = set()
        for index in range(len(self.trades)):
            if index in placed:
                continue
            head = index
            seen = {head}
            while True:
                earlier = previous.get(head)
                if (
                    earlier is None
                    or earlier in placed
                    or earlier in seen
                    or self.trades[earlier].slot != self.trades[index].slot
                ):
                    break
                head = earlier
                seen.add(head)
            while head is not None and head not in placed:
                if self.trades[head].slot != self.trades[index].slot:
                    break
                order.append(head)
                placed.add(head)
                following = self._next.get(head)
                if following is None:
                    break
                head = following
        position = {old: new for new, old in enumerate(order)}
        self.trades = [self.trades[i] for i in order]
        self._next = {position[a]: position[b] for a, b in self._next.items()}
        self._times = [t.at.timestamp() for t in self.trades]

    def index_at(self, moment: datetime) -> int:
        return bisect_right(self._times, moment.timestamp()) - 1

    def security_at(self, moment: datetime, max_age: int) -> tuple[str, dict[str, object]]:
        """The newest reading known at `moment`: PASS, FAIL or UNKNOWN."""
        known = [s for s in self.security if s.known_at <= moment]
        if not known:
            later = bool(self.security)
            return "UNKNOWN", {"reason": "ONLY_LATER_EVIDENCE" if later else "NO_EVIDENCE"}
        newest = max(known, key=lambda s: s.known_at)
        age = int((moment - newest.known_at).total_seconds())
        detail: dict[str, object] = {
            "known_at": newest.known_at.isoformat(),
            "age_seconds": age,
            "reasons": list(newest.reasons),
            "facts": dict(newest.facts),
            "source": newest.source_key,
        }
        if age > max_age and newest.verdict == "PASS":
            return "UNKNOWN", {**detail, "reason": "EVIDENCE_TOO_OLD"}
        return newest.verdict, detail


def make_tape(
    mint: str,
    trades: Iterable[MarketTrade],
    *,
    creator: str | None = None,
    launched_at: datetime | None = None,
    launch_basis: str | None = None,
    watches: Sequence[tuple[datetime, datetime]] = (),
    security: Sequence[Security] = (),
) -> Tape:
    tape = Tape(
        mint,
        launched_at=launched_at,
        launch_basis=launch_basis,
        creator=creator,
        trades=list(trades),
        watches=sorted(watches),
        security=list(security),
    )
    return tape.prepare()


__all__ = ["SETTLE", "Security", "Tape", "make_tape", "replace"]
