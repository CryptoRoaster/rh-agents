"""Observed wallet performance: FIFO over the wallet's recorded curve trades.

Only what was observed is counted, and every gap is named:

- Cost basis: a BUY costs its curve input plus both fees the event states; a
  SELL returns its curve output less both fees. Sold tokens are matched to
  earlier observed buys of the same mint, first in first out.
- A sell (or the part of one) without an observed earlier buy has an
  **unknown** cost basis. It is never valued at 0: it is left out of the
  realized figure and counted as `sells_without_buy` / `unmatched_tokens`,
  and the wallet's history is `INCOMPLETE`.
- Known fees are the protocol and creator fee of each event. Network, priority
  and tip fees are not in the event: always listed as missing.
- A position is closed when every observed token of it was sold; tokens still
  held are an open position at its cost basis, never valued at a price.
- Trades in another quote token than SOL are counted but not valued.
- Trades in one slot are ordered by slot, then signature, then event index:
  the order of two transactions in one slot is not known (named in `ordering`).

No result here is a profitability verdict: with too few closed positions or an
incomplete history the verdict is `INSUFFICIENT_DATA`; otherwise it is only
`OBSERVED_ONLY` — what this window of recordings shows, nothing more.
"""

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from statistics import median
from typing import Any, Final

MIN_CLOSED_POSITIONS: Final = 10
MIN_MATCHED_SHARE: Final = Decimal("0.9")
BOT_LIKE_MEDIAN_HOLD_SECONDS: Final = 2
LAMPORTS_PER_SOL: Final = Decimal(1_000_000_000)
FEES_NOT_OBSERVED: Final = ("NETWORK_FEE", "PRIORITY_FEE", "TIP")
LABEL: Final = (
    "OBSERVED_ONLY: realized on recorded curve trades in the recorded windows; "
    "no profitability verdict"
)
ORDERING: Final = "slot, signature, event index (order within one slot is not known)"


@dataclass(frozen=True)
class Trade:
    signature: str
    event_index: int
    slot: int
    event_time: datetime
    mint: str
    side: str  # BUY / SELL
    quote_mint: str | None
    quote_amount: int
    token_amount: int
    fee: int
    creator_fee: int


def trade_of(row: Mapping[Any, Any]) -> Trade:
    return Trade(
        signature=str(row["signature"]),
        event_index=int(row["event_index"]),
        slot=int(row["slot"]),
        event_time=row["event_time"],
        mint=str(row["mint"]),
        side=str(row["side"]),
        quote_mint=row["quote_mint"],
        quote_amount=int(row["quote_amount"]),
        token_amount=int(row["token_amount"]),
        fee=int(row["fee"]),
        creator_fee=int(row["creator_fee"]),
    )


@dataclass
class _Lot:
    tokens: int
    cost: int


@dataclass
class MintBook:
    mint: str
    trades: int = 0
    buys: int = 0
    sells: int = 0
    bought_tokens: int = 0
    sold_tokens: int = 0
    matched_tokens: int = 0
    unmatched_tokens: int = 0
    sells_without_buy: int = 0
    realized: int = 0  # matched sells only
    cost_matched: int = 0
    proceeds_unknown_basis: int = 0
    known_fees: int = 0
    closed: list[tuple[int, float]] = field(default_factory=list)  # (pnl, hold s)
    open_tokens: int = 0
    open_cost: int = 0
    not_sol: int = 0


def _sol(lamports: int | None) -> str | None:
    if lamports is None:
        return None
    return str((Decimal(lamports) / LAMPORTS_PER_SOL).quantize(Decimal("0.000000001")))


def mint_book(mint: str, trades: Iterable[Trade]) -> MintBook:
    """FIFO over one wallet's trades of one mint."""
    book = MintBook(mint)
    lots: deque[_Lot] = deque()
    opened_at: datetime | None = None
    position_pnl = 0
    ordered = sorted(trades, key=lambda t: (t.slot, t.signature, t.event_index))
    for trade in ordered:
        book.trades += 1
        if trade.quote_mint is not None:
            book.not_sol += 1  # another quote token: counted, never valued
            continue
        book.known_fees += trade.fee + trade.creator_fee
        if trade.side == "BUY":
            book.buys += 1
            book.bought_tokens += trade.token_amount
            if not lots:
                opened_at, position_pnl = trade.event_time, 0
            lots.append(
                _Lot(trade.token_amount, trade.quote_amount + trade.fee + trade.creator_fee)
            )
            continue
        book.sells += 1
        book.sold_tokens += trade.token_amount
        proceeds = trade.quote_amount - trade.fee - trade.creator_fee
        remaining = trade.token_amount
        matched_cost = matched_tokens = 0
        while remaining > 0 and lots:
            lot = lots[0]
            take = min(remaining, lot.tokens)
            cost = lot.cost * take // lot.tokens
            lot.tokens -= take
            lot.cost -= cost
            remaining -= take
            matched_tokens += take
            matched_cost += cost
            if lot.tokens == 0:
                lots.popleft()
        if trade.token_amount > 0 and matched_tokens:
            share = proceeds * matched_tokens // trade.token_amount
            pnl = share - matched_cost
            book.realized += pnl
            book.cost_matched += matched_cost
            book.matched_tokens += matched_tokens
            position_pnl += pnl
            if not lots and opened_at is not None:
                hold = (trade.event_time - opened_at).total_seconds()
                book.closed.append((position_pnl, hold))
                opened_at, position_pnl = None, 0
        if remaining > 0:
            book.sells_without_buy += 1
            book.unmatched_tokens += remaining
            if trade.token_amount > 0:
                book.proceeds_unknown_basis += proceeds * remaining // trade.token_amount
    book.open_tokens = sum(lot.tokens for lot in lots)
    book.open_cost = sum(lot.cost for lot in lots)
    return book


def wallet_performance(address: str, rows: Iterable[Mapping[Any, Any]]) -> dict[str, Any]:
    """The observed performance of one wallet over its recorded trades."""
    by_mint: dict[str, list[Trade]] = defaultdict(list)
    for row in rows:
        trade = trade_of(row)
        by_mint[trade.mint].append(trade)
    books = [mint_book(mint, items) for mint, items in sorted(by_mint.items())]
    closed = [item for book in books for item in book.closed]
    holds = [hold for _, hold in closed]
    wins = sum(1 for pnl, _ in closed if pnl > 0)
    sold = sum(b.sold_tokens for b in books)
    matched = sum(b.matched_tokens for b in books)
    unmatched_sells = sum(b.sells_without_buy for b in books)
    share = (Decimal(matched) / Decimal(sold)).quantize(Decimal("0.0001")) if sold else None
    history = "INCOMPLETE" if unmatched_sells else "COMPLETE_IN_OBSERVATION"
    gaps: list[str] = []
    if unmatched_sells:
        gaps.append("SELLS_WITHOUT_OBSERVED_BUY")
    if any(b.open_tokens for b in books):
        gaps.append("OPEN_POSITIONS_NOT_VALUED")
    if any(b.not_sol for b in books):
        gaps.append("NON_SOL_QUOTE_NOT_VALUED")
    gaps.append("NETWORK_FEES_NOT_OBSERVED")
    gaps.append("HISTORY_BEFORE_RECORDING_UNKNOWN")
    enough = len(closed) >= MIN_CLOSED_POSITIONS and (
        share is not None and share >= MIN_MATCHED_SHARE
    )
    hold_median = median(holds) if holds else None
    return {
        "address": address,
        "label": LABEL,
        "ordering": ORDERING,
        "verdict": "OBSERVED_ONLY" if enough else "INSUFFICIENT_DATA",
        "verdict_rule": (
            f"at least {MIN_CLOSED_POSITIONS} closed positions and at least "
            f"{MIN_MATCHED_SHARE} of sold tokens matched to observed buys"
        ),
        "history": history,
        "gaps": gaps,
        "fees_not_observed": list(FEES_NOT_OBSERVED),
        "bot_like": hold_median is not None and hold_median <= BOT_LIKE_MEDIAN_HOLD_SECONDS,
        "trades": sum(b.trades for b in books),
        "buys": sum(b.buys for b in books),
        "sells": sum(b.sells for b in books),
        "mints": len(books),
        "realized_observed_lamports": sum(b.realized for b in books) if matched else None,
        "realized_observed_sol": _sol(sum(b.realized for b in books)) if matched else None,
        "cost_basis_matched_lamports": sum(b.cost_matched for b in books),
        "known_fees_lamports": sum(b.known_fees for b in books),
        "positions_closed": len(closed),
        "positions_open": sum(1 for b in books if b.open_tokens),
        "open_cost_basis_lamports": sum(b.open_cost for b in books),
        "wins": wins,
        "losses": len(closed) - wins,
        "hit_rate": (
            str((Decimal(wins) / Decimal(len(closed))).quantize(Decimal("0.0001")))
            if closed
            else None
        ),
        "hold_seconds_median": hold_median,
        "hold_seconds_max": max(holds) if holds else None,
        "sells_without_buy": unmatched_sells,
        "unmatched_tokens": sum(b.unmatched_tokens for b in books),
        "proceeds_unknown_basis_lamports": sum(b.proceeds_unknown_basis for b in books),
        "matched_sell_share": str(share) if share is not None else None,
        "non_sol_trades": sum(b.not_sol for b in books),
        "by_mint": [
            {
                "mint": b.mint,
                "trades": b.trades,
                "buys": b.buys,
                "sells": b.sells,
                "status": (
                    "OPEN"
                    if b.open_tokens
                    else "CLOSED"
                    if b.closed
                    else "UNKNOWN_BASIS"
                    if b.sells_without_buy
                    else "NO_POSITION"
                ),
                "realized_observed_lamports": b.realized if b.matched_tokens else None,
                "cost_basis_matched_lamports": b.cost_matched,
                "known_fees_lamports": b.known_fees,
                "closed_positions": len(b.closed),
                "open_tokens": b.open_tokens,
                "open_cost_basis_lamports": b.open_cost,
                "sells_without_buy": b.sells_without_buy,
                "unmatched_tokens": b.unmatched_tokens,
            }
            for b in books
        ],
    }


def evaluable(performance: Mapping[str, Any]) -> bool:
    """At least one closed position whose cost basis was fully observed."""
    return int(performance.get("positions_closed") or 0) > 0


__all__ = [
    "LABEL",
    "MIN_CLOSED_POSITIONS",
    "MIN_MATCHED_SHARE",
    "MintBook",
    "Trade",
    "evaluable",
    "mint_book",
    "trade_of",
    "wallet_performance",
]
