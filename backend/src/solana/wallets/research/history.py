"""What a wallet's record looked like *before* a moment.

A wallet is judged for a signal only by positions it had closed before that
signal. `known_then` says whether this memory really had those trades at the
time; where it learnt them later, the judgement is a reconstruction of public
history (possible, but not done then) and is marked as such. Only signals whose
history was known then count in the forward sample.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from src.solana.wallets.analytics.metrics import closed_of
from src.solana.wallets.performance import Position, wallet_books
from src.solana.wallets.research import rules


def utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Prior:
    closed: int
    net: int
    net_without_top: int
    known_then: bool

    @property
    def cohort(self) -> str:
        if self.closed < rules.MIN_PRIOR_POSITIONS:
            return "NO_HISTORY"
        return "SUCCESS" if self.net > 0 else "CONTROL"


@dataclass
class WalletHistory:
    wallet: str
    positions: dict[str, list[Position]] = field(default_factory=dict)  # by mint
    _closed_at: list[datetime] = field(default_factory=list)
    _pnl: list[int] = field(default_factory=list)
    _known: list[datetime] = field(default_factory=list)

    def before(self, moment: datetime) -> Prior:
        count = bisect_left(self._closed_at, moment)
        results = self._pnl[:count]
        net = sum(results)
        return Prior(
            closed=count,
            net=net,
            net_without_top=net - max([*results, 0]),
            known_then=all(k <= moment for k in self._known[:count]),
        )


def build(wallet: str, rows: Sequence[Mapping[Any, Any]]) -> WalletHistory:
    ordered = sorted(rows, key=lambda r: (r["slot"], r["signature"], r["event_index"]))
    known = {(str(r["signature"]), int(r["event_index"])): utc(r["known_at"]) for r in ordered}
    history = WalletHistory(wallet)
    closed: list[tuple[datetime, int, datetime]] = []
    for book in wallet_books(ordered):
        history.positions[book.mint] = list(book.positions)
        for position in closed_of(book.positions):
            if position.closed_at is None:
                continue
            newest = max(known[(e.signature, e.event_index)] for e in position.events)
            closed.append((utc(position.closed_at), int(position.pnl or 0), newest))
    closed.sort(key=lambda item: item[0])
    history._closed_at = [c[0] for c in closed]
    history._pnl = [c[1] for c in closed]
    history._known = [c[2] for c in closed]
    return history
