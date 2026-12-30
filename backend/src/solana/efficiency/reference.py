"""Whether a SOL/USD price could be derived from what is recorded here. Pure.

A price of SOL needs the same token traded against SOL and against a dollar token at
nearly the same time. One trade against USDC alone gives the token's price in USDC and
nothing about SOL. No price is ever assumed, and there is none to fall back to.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Any, Final

USDC: Final = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT: Final = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
DOLLARS: Final = (USDC, USDT)
APART: Final = timedelta(seconds=30)
MIN_PAIRS: Final = 5
MIN_TOKENS: Final = 2  # one market alone could be moved by one trader
MAX_SPREAD: Final = Decimal("0.05")
FRESH: Final = timedelta(minutes=5)


@dataclass(frozen=True)
class Quote:
    mint: str
    at: datetime
    dollar: bool  # quoted in a dollar token (6 decimals), else in SOL (9 decimals)
    price: Decimal  # raw quote units per raw token unit


def derive(quotes: Iterable[Quote], now: datetime) -> dict[str, Any]:
    """The price of one SOL in dollars, or why there is none."""
    by_mint: dict[str, tuple[list[Quote], list[Quote]]] = defaultdict(lambda: ([], []))
    for q in quotes:
        if q.price > 0 and q.at <= now:
            by_mint[q.mint][q.dollar].append(q)
    dollars = sum(1 for _, usd in by_mint.values() if usd)
    found: list[tuple[datetime, str, Decimal]] = []
    for mint, (sol, usd) in by_mint.items():
        for q in usd:
            near = [x for x in sol if abs(x.at - q.at) <= APART]
            if near:
                other = min(near, key=lambda x: abs(x.at - q.at))
                value = q.price / Decimal(10**6) / (other.price / Decimal(10**9))
                found.append((max(q.at, other.at), mint, value))
    facts = {"dollar_markets": dollars, "pairs": len(found)}
    if not found:
        why = "NO_MARKET_TRADED_AGAINST_BOTH" if dollars else "NO_DOLLAR_QUOTE"
        return {"state": "NOT_DERIVABLE", "reason": why, **facts}
    recent: Sequence[tuple[datetime, str, Decimal]] = [x for x in found if now - x[0] <= FRESH]
    if len(recent) < MIN_PAIRS or len({m for _, m, _ in recent}) < MIN_TOKENS:
        return {"state": "NOT_DERIVABLE", "reason": "TOO_FEW_FRESH_PAIRS", **facts}
    middle = median(v for _, _, v in recent)
    inside = [v for _, _, v in recent if abs(v / middle - 1) <= MAX_SPREAD]
    if len(inside) < MIN_PAIRS or len(inside) * 2 <= len(recent):
        return {"state": "NOT_DERIVABLE", "reason": "PRICES_DISAGREE", **facts}
    return {
        "state": "DERIVED", "price": str(median(inside)), "at": max(x[0] for x in recent),
        "source": "wi_trades: ein Token gegen SOL und gegen einen Dollar-Token", **facts,
        "outliers": len(recent) - len(inside),
    }  # fmt: skip


__all__ = ["DOLLARS", "Quote", "derive"]
