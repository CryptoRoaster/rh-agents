"""From a quote amount to USD, only with a fresh enough reference. Pure.

No stablecoin is assumed to be worth one dollar and no price is assumed at all:
without a recorded reference the USD value is unknown, and says why.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Final

from src.solana.markets import rules
from src.solana.programs import WRAPPED_SOL_MINT

USDC_MINT: Final = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT: Final = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
QUOTES: Final[dict[str, tuple[str, int]]] = {
    WRAPPED_SOL_MINT: ("SOL", 9),
    USDC_MINT: ("USDC", 6),
    USDT_MINT: ("USDT", 6),
}


@dataclass(frozen=True)
class Price:
    quote_mint: str
    usd: Decimal
    at: datetime
    known_at: datetime
    source_key: str


@dataclass(frozen=True)
class Converted:
    usd: Decimal | None
    reason: str  # CONVERTED / NO_PRICE_REFERENCE / PRICE_STALE / QUOTE_UNSUPPORTED / NO_AMOUNT
    price: Price | None = None


@dataclass
class Prices:
    """Recorded references, looked up as of a moment: never a later one."""

    items: list[Price] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._by_quote: dict[str, list[Price]] = {}
        for item in sorted(self.items, key=lambda p: (p.known_at, p.at)):
            self._by_quote.setdefault(item.quote_mint, []).append(item)

    def at(self, quote_mint: str, moment: datetime) -> Price | None:
        known = self._by_quote.get(quote_mint, [])
        end = bisect_right([p.known_at for p in known], moment)
        usable = [p for p in known[:end] if p.at <= moment]
        return max(usable, key=lambda p: p.at) if usable else None

    def convert(self, raw: int | None, quote_mint: str, moment: datetime) -> Converted:
        if raw is None:
            return Converted(None, "NO_AMOUNT")
        if quote_mint not in QUOTES:
            return Converted(None, "QUOTE_UNSUPPORTED")
        price = self.at(quote_mint, moment)
        if price is None:
            return Converted(None, "NO_PRICE_REFERENCE")
        if (moment - price.at).total_seconds() > rules.PRICE_MAX_AGE:
            return Converted(None, "PRICE_STALE", price)
        return Converted(whole(raw, quote_mint) * price.usd, "CONVERTED", price)


def whole(raw: int, quote_mint: str) -> Decimal:
    return Decimal(raw) / (Decimal(10) ** QUOTES[quote_mint][1])


def merge(*parts: Iterable[Price]) -> Prices:
    return Prices([p for part in parts for p in part])
