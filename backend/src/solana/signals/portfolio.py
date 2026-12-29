"""Virtual books: one per strategy and one combined, each with its own capital.

Money is bound when a position opens and comes back only with a proven exit, in
the order of time. A position without one keeps its stake bound for good: it is
neither closed at the end of the recording nor counted as zero. The combined book
decides by a fixed order which strategy takes a token first. It is a simulation of
its own; the five separate books are never added up.
"""

from __future__ import annotations

import heapq
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from src.solana.signals import execution, expectancy, rules

NAMES: Final = {**{k: v["name"] for k, v in rules.STRATEGIES.items()}, "ALL": "Gesamtportfolio"}


@dataclass
class _Open:
    key: str
    mint: str
    group: str | None
    strategy: str
    paid: int


@dataclass
class Account:
    name: str
    cash: int = rules.CAPITAL
    realised: int = 0
    peak: int = 0
    drawdown: int = 0
    most_open: int = 0
    most_bound: int = 0
    stuck: int = 0
    stuck_capital: int = 0
    pending: int = 0
    refused: Counter[str] = field(default_factory=Counter)
    open: dict[str, _Open] = field(default_factory=dict)
    curve: list[dict[str, Any]] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)

    def close(self, at: datetime, key: str, net: int) -> None:
        own = self.open.pop(key)
        self.cash += own.paid + net
        self.realised += net
        self.peak = max(self.peak, self.realised)
        self.drawdown = max(self.drawdown, self.peak - self.realised)
        self.curve.append({"at": at, "net": self.realised, "drawdown": self.realised - self.peak})

    def refusal(self, case: expectancy.Case, size: int) -> str | None:
        held = list(self.open.values())
        if sum(1 for o in held if o.mint == case.mint) >= rules.MAX_PER_TOKEN:
            return "TOKEN_ALREADY_HELD"
        if case.group and sum(o.group == case.group for o in held) >= rules.MAX_PER_GROUP:
            return "GROUP_LIMIT"
        if len(held) >= rules.MAX_OPEN:
            return "MAX_OPEN"
        return "NO_CAPITAL" if self.cash < size else None


def run(name: str, cases: Sequence[expectancy.Case]) -> Account:
    """Plays the cases in the order in which their entries happened."""
    size = int(rules.PRIMARY["size"])
    book = Account(name)
    rank = {s: i for i, s in enumerate(rules.COMBINED)}
    settled = [(c, execution.primary(c.outcome)) for c in cases if c.supported]
    settled = [(c, s) for c, s in settled if s.entry_at is not None]
    settled.sort(key=lambda x: (x[1].entry_at, rank.get(x[0].strategy, 9), x[0].key))
    exits: list[tuple[datetime, str, int]] = []
    for case, found in settled:
        assert found.entry_at is not None
        while exits and exits[0][0] <= found.entry_at:
            book.close(*heapq.heappop(exits))
        if found.status == execution.NO_ENTRY:
            book.refused["ENTRY_NOT_PROVEN"] += 1
            continue
        if found.status == execution.PENDING and found.parts is None:
            book.pending += 1
            continue
        why = book.refusal(case, size)
        if why is not None:
            book.refused[why] += 1
            continue
        book.cash -= size
        book.open[case.key] = _Open(case.key, case.mint, case.group, case.strategy, size)
        book.most_open = max(book.most_open, len(book.open))
        book.most_bound = max(book.most_bound, sum(o.paid for o in book.open.values()))
        book.entries.append(
            {"key": case.key, "strategy": case.strategy, "mint": case.mint, "at": found.entry_at}
        )
        if found.net is None:
            book.stuck += 1
            book.stuck_capital += size
        else:
            assert found.exit_at is not None
            heapq.heappush(exits, (found.exit_at, case.key, found.net))
    while exits:
        book.close(*heapq.heappop(exits))
    return book


def summary(book: Account) -> dict[str, Any]:
    tokens = Counter(e["mint"] for e in book.entries)
    return {
        "name": NAMES.get(book.name, book.name),
        "capital": rules.CAPITAL,
        "size": int(rules.PRIMARY["size"]),
        "entries": len(book.entries),
        "closed": len(book.curve),
        "realised": book.realised if book.curve else None,
        "unresolved": book.stuck,
        "unresolved_capital": book.stuck_capital,
        # What is left if every open position were lost: a bound, not a result.
        "worst_case": book.realised - book.stuck_capital if book.entries else None,
        "free": book.cash,
        "drawdown": book.drawdown if book.curve else None,
        "most_open": book.most_open,
        "most_bound": book.most_bound,
        "pending": book.pending,
        "refused": dict(book.refused),
        "tokens": len(tokens),
        "by_strategy": dict(Counter(e["strategy"] for e in book.entries)),
        "curve": book.curve,
    }


def books(cases: Mapping[str, Sequence[expectancy.Case]]) -> dict[str, Any]:
    """The five books and, simulated separately, the combined one."""
    out = {s: summary(run(s, expectancy.once(cases.get(s, []))[0])) for s in rules.STRATEGIES}
    together = [c for s in rules.STRATEGIES for c in expectancy.once(cases.get(s, []))[0]]
    out["ALL"] = summary(run("ALL", together))
    return out
