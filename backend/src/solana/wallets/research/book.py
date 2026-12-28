"""From signals to a book: which signals count, why the others do not. Pure.

Each signal gets exactly one reason, the first that applies in this order, so
the counts of a funnel add up to the signals. An excluded signal is never
priced as zero and never dropped silently. An entry whose exit is not proven
does not improve the result: it is counted apart, and `worst_case_net` shows
the book with each of them as a total loss of the stake.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.wallets.research import costs, rules, stats
from src.solana.wallets.research.history import utc

COUNTED: Final = "COUNTED"
REASONS: Final[dict[str, str]] = {
    "LATE_INFORMATION": "Information kam erst später",
    "SECURITY_FAILED": "Sicherheitsprüfung nicht bestanden",
    "SECURITY_UNKNOWN": "Sicherheit nicht belegt",
    "UNSUPPORTED_MARKET": "Markt nicht unterstützt",
    "OVERLAPPING": "Position im selben Markt schon offen",
    "ENTRY_UNKNOWN": "Kurs beim Einstieg fehlt",
    "LIQUIDITY": "Liquidität reicht nicht",
    "EXIT_UNKNOWN": "Kurs beim Ausstieg fehlt",
    "CAPITAL_LIMIT": "Kapitalgrenze erreicht",
    "OTHER_SAMPLE": "Kein gemeinsamer Fall",
    COUNTED: "Gewertet",
}
OPEN_EXITS: Final = ("WALLET_STILL_HOLDS",)


@dataclass(frozen=True)
class Params:
    delay: int = int(rules.PRIMARY["delay"])
    size: int = int(rules.PRIMARY["size"])
    cost: str = str(rules.PRIMARY["cost"])
    exit: str = str(rules.PRIMARY["exit"])
    basis: str = str(rules.PRIMARY["security"])  # proven / theoretical
    sample: str = "all"  # all / common

    def exit_of(self, variant: str) -> str:
        """The exit a variant uses: a full copy always sells as the wallet does,
        and only strategy A knows a wallet to follow."""
        if variant == "A1":
            return "WALLET"
        if self.exit == "WALLET" and not variant.startswith("A"):
            return str(rules.PRIMARY["exit"])
        return self.exit


@dataclass(frozen=True)
class Case:
    """One stored signal with the one entry and exit the parameters ask for."""

    key: str
    variant: str
    mint: str
    signal_at: datetime
    case: str
    lead: str | None
    overlap: bool
    security: str
    market_kind: str
    entry: Mapping[str, Any] | None
    exit: Mapping[str, Any] | None
    pattern: str | None = None
    late: bool = False  # a forward signal whose inputs were not known in time


@dataclass
class Judged:
    case: Case
    reason: str
    detail: str | None = None
    position: stats.Position | None = None


@dataclass
class Book:
    variant: str
    judged: list[Judged] = field(default_factory=list)

    @property
    def positions(self) -> list[stats.Position]:
        return [j.position for j in self.judged if j.reason == COUNTED and j.position is not None]

    def funnel(self) -> dict[str, int]:
        found = Counter(j.reason for j in self.judged)
        return {reason: found.get(reason, 0) for reason in REASONS}


def judge(case: Case, params: Params) -> Judged:
    if case.late:
        return Judged(case, "LATE_INFORMATION")
    if case.security == "FAIL":
        return Judged(case, "SECURITY_FAILED")
    if case.security != "PASS" and params.basis == "proven":
        return Judged(case, "SECURITY_UNKNOWN")
    if case.market_kind != "STANDARD":
        return Judged(case, "UNSUPPORTED_MARKET", case.market_kind)
    if case.overlap:
        return Judged(case, "OVERLAPPING")
    entry = case.entry
    if entry is None or entry.get("s") != "PROVEN":
        return Judged(case, "ENTRY_UNKNOWN", None if entry is None else str(entry.get("s")))
    state = costs.unpack(entry["st"])
    if state.rq < rules.MIN_REAL_SOL:
        return Judged(case, "LIQUIDITY", "BELOW_MINIMUM")
    out = case.exit
    if out is None or out.get("s") != "PRICED":
        why = None if out is None else str(out.get("s"))
        if why == "UNSUPPORTED_MARKET":
            return Judged(case, "UNSUPPORTED_MARKET", "PUMP_AMM")
        return Judged(case, "EXIT_UNKNOWN", why)
    legs = [(int(leg[0]), int(leg[1]), costs.unpack(leg[2])) for leg in out["l"]]
    result, why_not = costs.settle(state, legs, params.size, params.cost)
    if result is None:
        return Judged(case, "LIQUIDITY", why_not)
    entry_at = utc(case.signal_at) + timedelta(seconds=params.delay)
    return Judged(
        case,
        COUNTED,
        str(out.get("w") or ""),
        stats.Position(
            key=case.key,
            mint=case.mint,
            case=case.case,
            lead=case.lead,
            entry_at=entry_at,
            exit_at=entry_at + timedelta(seconds=int(out.get("h") or 0)),
            size=params.size,
            impact_flag=result.impact_flag,
            **result.as_dict(),
        ),
    )


def build(variant: str, cases: Sequence[Case], params: Params) -> Book:
    """The book of one variant: signals in time order, at most
    `MAX_OPEN_POSITIONS` open at once."""
    book = Book(variant)
    open_until: list[datetime] = []
    for case in sorted(cases, key=lambda c: (c.signal_at, c.key)):
        judged = judge(case, params)
        if judged.position is not None:
            entry_at = judged.position.entry_at
            open_until = [end for end in open_until if end > entry_at]
            exit_at = judged.position.exit_at
            if len(open_until) >= rules.MAX_OPEN_POSITIONS:
                judged = Judged(case, "CAPITAL_LIMIT")
            else:
                open_until.append(exit_at)
        book.judged.append(judged)
    return book


def common_cases(books: Mapping[str, Book]) -> set[str]:
    """Cases (one market, one interval) in which every given book has a position."""
    sets = [{p.case for p in book.positions} for book in books.values()]
    return set.intersection(*sets) if sets else set()


def restrict(book: Book, cases: set[str]) -> Book:
    """The book on the common cases only: the first position of each case."""
    out = Book(book.variant)
    used: set[str] = set()
    for judged in book.judged:
        if judged.reason != COUNTED:
            out.judged.append(judged)
            continue
        if judged.case.case in cases and judged.case.case not in used:
            used.add(judged.case.case)
            out.judged.append(judged)
        else:
            out.judged.append(Judged(judged.case, "OTHER_SAMPLE"))
    return out


def summary(book: Book, params: Params, *, seed: str = "") -> dict[str, Any]:
    funnel = book.funnel()
    signals = len(book.judged)
    counted = funnel[COUNTED]
    figures = stats.figures(book.positions, seed=f"{seed}|{book.variant}|{params}")
    unresolved = funnel["EXIT_UNKNOWN"]
    worst = None
    if counted or unresolved:
        worst = int(figures.get("net") or 0) + unresolved * costs.total_loss(
            params.size, params.cost
        )
    checked = signals - funnel["SECURITY_UNKNOWN"] - funnel["LATE_INFORMATION"]
    entries = counted + unresolved
    return {
        "variant": book.variant,
        "exit": params.exit_of(book.variant),
        "signals": signals,
        "signal_tokens": len({j.case.mint for j in book.judged}),
        "security_checked": sum(1 for j in book.judged if j.case.security in ("PASS", "FAIL")),
        "security_passed": sum(1 for j in book.judged if j.case.security == "PASS"),
        "permitted": checked - funnel["SECURITY_FAILED"],
        "entries_proven": entries,
        "coverage": round(counted / signals, 4) if signals else None,
        "funnel": funnel,
        "still_open": sum(
            1 for j in book.judged if j.reason == "EXIT_UNKNOWN" and j.detail in OPEN_EXITS
        ),
        "exit_missing_share": round(unresolved / entries, 4) if entries else None,
        "worst_case_net": worst,
        "figures": figures,
    }


__all__ = [
    "Book",
    "COUNTED",
    "Case",
    "Judged",
    "Params",
    "REASONS",
    "build",
    "common_cases",
    "judge",
    "restrict",
    "summary",
]
