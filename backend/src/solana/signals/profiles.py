"""How a wallet itself traded: its own closed positions by the market it entered.

Descriptive only. It says where a wallet was active and what was left to IT; it
is no evidence for a decision and none for what a follower would have earned.
A preference needs enough cases and one value that most of them share.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from statistics import median
from typing import Any, Final

from src.solana.signals import measure, rules
from src.solana.signals.marketport import Book
from src.solana.signals.measure import Subject
from src.solana.wallets.research.history import utc

SHARE: Final = 0.5  # a preference is what at least half of the known cases have in common
AGES: Final = (("UNDER_1H", 3_600), ("UNDER_24H", 86_400), ("OLDER", None))
DEPTHS: Final = (("UNDER_5_SOL", 5), ("UNDER_20_SOL", 20), ("UNDER_50_SOL", 50), ("DEEPER", None))
BLOCKS: Final = ("00-06 UTC", "06-12 UTC", "12-18 UTC", "18-24 UTC")


def own_positions(subject: Subject, market: Book, fixture: bool) -> list[dict[str, Any]]:
    """The closed positions of every wallet in this market, by its state at the entry."""
    where = {(x.signature, x.event_index): i for i, x in enumerate(subject.tape.trades)}
    rows = []
    for address, history in subject.histories.items():
        for number, position in enumerate(history.positions.get(subject.tape.mint, [])):
            if position.status != "CLOSED" or not position.opened_at or not position.closed_at:
                continue
            first = position.events[0]
            index = where.get((first.signature, first.event_index))
            if index is None or position.pnl is None:
                continue
            trade = subject.tape.trades[index]
            age, basis = subject.age(trade.at)
            migrated = subject.migrated_at is not None and subject.migrated_at <= trade.at
            classes = market.at(subject.tape.mint, trade.at).classes
            rows.append(
                {
                    "address": address,
                    "mint": subject.tape.mint,
                    "number": number,
                    "opened_at": trade.at,
                    "closed_at": utc(position.closed_at),
                    "net": int(position.pnl),
                    "phase": measure.phase(subject, index)["phase"],
                    "market_class": measure.market_class(age, basis, migrated, classes),
                    "age_seconds": age if basis != "AT_LEAST" else None,
                    "liquidity": trade.rq,
                    "is_fixture": fixture,
                }
            )
    return rows


def _band(value: float | None, bands: Sequence[tuple[str, int | None]]) -> str:
    if value is None:
        return "UNKNOWN"
    return next(name for name, end in bands if end is None or value < end)


def preference(values: Sequence[str]) -> dict[str, Any]:
    known = Counter(v for v in values if v != "UNKNOWN")
    total = sum(known.values())
    top, count = min(known.items(), key=lambda x: (-x[1], x[0])) if known else ("UNKNOWN", 0)
    share = round(count / total, 4) if total else None
    if total < rules.MIN_CASES:
        top = "UNKNOWN"
    elif count / total < SHARE:
        top = "NO_PREFERENCE"
    return {"value": top, "share": share, "known": total, "of": len(values)}


def stability(nets: Sequence[int]) -> str:
    """Both halves of its own time, never the whole again."""
    if len(nets) < 2 * rules.MIN_CASES:
        return "UNKNOWN"
    half = len(nets) // 2
    first, second = sum(nets[:half]), sum(nets[half:])
    if first > 0 and second > 0:
        return "STABLE_POSITIVE"
    return "STABLE_NEGATIVE" if first <= 0 and second <= 0 else "CHANGING"


def profile(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ordered = sorted(rows, key=lambda r: (r["closed_at"], r["mint"], r["number"]))
    nets = [int(r["net"]) for r in ordered]

    def of(read: Callable[[Mapping[str, Any]], str]) -> dict[str, Any]:
        return preference([read(r) for r in ordered])

    classes: dict[str, list[int]] = defaultdict(list)
    for row in ordered:
        classes[row["market_class"]].append(int(row["net"]))
    ages = [r["age_seconds"] for r in ordered if r["age_seconds"] is not None]
    holds = [(r["closed_at"] - r["opened_at"]) / timedelta(seconds=1) for r in ordered]
    enough = len(ordered) >= rules.MIN_CASES
    return {
        "positions": len(ordered),
        "net": sum(nets),
        "phase": of(lambda r: str(r["phase"])),
        "age": of(lambda r: _band(r["age_seconds"], AGES)),
        "liquidity": of(lambda r: _band(r["liquidity"] / rules.SOL, DEPTHS)),
        "hour": of(lambda r: BLOCKS[utc(r["opened_at"]).hour // 6]),
        "entry_age": round(median(ages)) if len(ages) >= rules.MIN_CASES else None,
        "hold": round(median(holds)) if enough else None,
        "by_class": [
            {
                "market_class": name,
                "positions": len(own),
                "net": sum(own),
                "mean": round(sum(own) / len(own)) if len(own) >= rules.MIN_CASES else None,
                "status": "MEASURED" if len(own) >= rules.MIN_CASES else "UNKNOWN",
            }
            for name, own in sorted(classes.items())
        ],
        "stability": stability(nets),
    }
