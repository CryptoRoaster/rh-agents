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
  and tip fees are not in the event: they are known only for a transaction the
  enrichment fetched (`wi_trade_tx`, schema v5). There the network fee (when the
  wallet paid it) and its tips to known tip accounts are added to the trade's
  cost (a BUY) or taken from its proceeds (a SELL), split evenly over the
  wallet's trades in that transaction; every other trade keeps them unknown
  and the coverage says how many (`tx_cost_coverage`).
- Tokens the wallet received by a plain transfer (TRANSFER_IN) are held at an
  **unknown** cost basis: sold, they count like a sell without a buy (left out
  of the realized figure), named `sells_from_transfer`. Tokens it sent away
  (TRANSFER_OUT) leave its lots without a result. A token movement by another
  program (a swap outside the curve) is UNSUPPORTED: named, never valued, and
  the history is `INCOMPLETE`.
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
TIPS_UNKNOWN: Final = "TIPS_TO_UNRECOGNISED_SERVICES"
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
    tx_cost: int | None = None  # network fee and tips of its transaction, if known
    # The curve state after the trade (wi_trades), when the row carries it:
    # (virtual quote, virtual token, real quote, real token) reserves.
    reserves: tuple[int, int, int, int] | None = None
    curve_kind: str | None = None


@dataclass(frozen=True)
class TokenMovement:
    """A change of the wallet's tokens of one mint outside its curve trades."""

    signature: str
    slot: int
    kind: str  # TRANSFER_IN, TRANSFER_OUT, UNSUPPORTED
    tokens: int  # the wallet's balance change (signed)


def _reserves(row: Mapping[Any, Any]) -> tuple[int, int, int, int] | None:
    keys = (
        "virtual_quote_reserves",
        "virtual_token_reserves",
        "real_quote_reserves",
        "real_token_reserves",
    )
    if not all(key in row and row[key] is not None for key in keys):
        return None
    vq, vt, rq, rt = (int(row[key]) for key in keys)
    return (vq, vt, rq, rt)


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
        reserves=_reserves(row),
        curve_kind=str(row["curve_kind"]) if "curve_kind" in row else None,
    )


@dataclass
class _Lot:
    tokens: int
    cost: int
    known: bool = True  # False: received by transfer, cost basis unknown


@dataclass
class PositionEvent:
    """One trade of a position: its time, side, tokens and SOL net of the
    known costs (a BUY's cost, a SELL's proceeds), and the curve after it."""

    at: datetime
    slot: int
    signature: str
    event_index: int
    side: str
    tokens: int
    lamports: int
    reserves: tuple[int, int, int, int] | None
    curve_kind: str | None
    pnl: int | None = None  # a SELL's result on its matched tokens (None: unknown basis)


@dataclass
class Position:
    """One position of a wallet in one mint, FIFO: it opens with the first lot
    into an empty book and ends when the book is empty again.

    status: CLOSED (left by a sale of observed cost basis: has a result), OPEN
    (tokens still held: never valued), TRANSFERRED_OUT (left by a transfer: no
    result), UNKNOWN_BASIS (opened by tokens received by transfer: its cost is
    unknown, so it has no result), PARTIAL_BASIS (emptied, but some sold tokens
    had no observed cost basis: the matched part is realized, the position is
    not a closed round trip and counts in no position figure)."""

    mint: str
    opened_at: datetime | None
    status: str = "OPEN"
    closed_at: datetime | None = None
    pnl: int | None = None
    cost: int = 0  # cost basis of its sold, matched tokens
    proceeds: int = 0  # proceeds of those tokens
    open_cost: int = 0
    events: list[PositionEvent] = field(default_factory=list)
    unmatched_tokens: int = 0  # sold tokens of this position without observed basis

    @property
    def buys(self) -> int:
        return sum(1 for event in self.events if event.side == "BUY")

    @property
    def sells(self) -> int:
        return sum(1 for event in self.events if event.side == "SELL")

    @property
    def hold_seconds(self) -> float | None:
        if self.opened_at is None or self.closed_at is None:
            return None
        return (self.closed_at - self.opened_at).total_seconds()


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
    partial_positions: int = 0  # emptied with sold tokens of unknown basis
    open_tokens: int = 0
    open_cost: int = 0
    not_sol: int = 0
    tx_costs: int = 0  # network fees and tips added (known ones only)
    tx_cost_known: int = 0  # trades whose transaction cost is known
    transfers_in: int = 0
    transfers_out: int = 0
    tokens_in_by_transfer: int = 0
    sells_from_transfer: int = 0
    transfer_out_unmatched: int = 0
    unsupported: int = 0
    open_unknown_tokens: int = 0  # held tokens received by transfer
    positions: list[Position] = field(default_factory=list)


def _sol(lamports: int | None) -> str | None:
    if lamports is None:
        return None
    return str((Decimal(lamports) / LAMPORTS_PER_SOL).quantize(Decimal("0.000000001")))


def _ordered(
    trades: Iterable[Trade], movements: Iterable[TokenMovement]
) -> list[Trade | TokenMovement]:
    items: list[Trade | TokenMovement] = [*trades, *movements]
    return sorted(
        items,
        key=lambda item: (
            item.slot,
            item.signature,
            item.event_index if isinstance(item, Trade) else 1_000_000,
        ),
    )


def mint_book(
    mint: str, trades: Iterable[Trade], movements: Iterable[TokenMovement] = ()
) -> MintBook:
    """FIFO over one wallet's trades (and other token movements) of one mint.

    A position opens with the first lot into an empty book and closes when the
    book is empty again. It counts as closed (hit rate, hold time) only when
    its last tokens left by a sale of observed cost basis; a position emptied
    by a transfer out has no result."""
    book = MintBook(mint)
    lots: deque[_Lot] = deque()
    opened_at: datetime | None = None
    position_pnl = 0
    current: Position | None = None

    def end(status: str, at: datetime | None) -> None:
        nonlocal current
        if current is not None:
            current.status = status
            current.closed_at = at
            book.positions.append(current)
        current = None

    def take(amount: int) -> tuple[int, int, int, int]:
        """Remove `amount` tokens FIFO: (known tokens, their cost, unknown, missing)."""
        known = cost_known = unknown = 0
        while amount > 0 and lots:
            lot = lots[0]
            part = min(amount, lot.tokens)
            cost = lot.cost * part // lot.tokens
            lot.tokens -= part
            lot.cost -= cost
            amount -= part
            if lot.known:
                known += part
                cost_known += cost
            else:
                unknown += part
            if lot.tokens == 0:
                lots.popleft()
        return known, cost_known, unknown, amount

    for item in _ordered(trades, movements):
        if isinstance(item, TokenMovement):
            if item.kind == "UNSUPPORTED":
                book.unsupported += 1
            elif item.kind == "TRANSFER_IN" and item.tokens > 0:
                book.transfers_in += 1
                book.tokens_in_by_transfer += item.tokens
                if not lots:
                    opened_at, position_pnl = None, 0  # no observed opening cost
                    current = Position(mint, None, status="UNKNOWN_BASIS")
                lots.append(_Lot(item.tokens, 0, known=False))
            elif item.kind == "TRANSFER_OUT" and item.tokens < 0:
                book.transfers_out += 1
                *_, missing = take(-item.tokens)
                book.transfer_out_unmatched += missing
                if not lots:
                    opened_at, position_pnl = None, 0  # left by transfer: no result
                    end("TRANSFERRED_OUT", None)
            continue
        trade = item
        book.trades += 1
        if trade.quote_mint is not None:
            book.not_sol += 1  # another quote token: counted, never valued
            continue
        book.known_fees += trade.fee + trade.creator_fee
        extra = 0
        if trade.tx_cost is not None:
            extra = trade.tx_cost
            book.tx_costs += extra
            book.tx_cost_known += 1
        if trade.side == "BUY":
            book.buys += 1
            book.bought_tokens += trade.token_amount
            if not lots:
                opened_at, position_pnl = trade.event_time, 0
                current = Position(mint, trade.event_time)
            cost = trade.quote_amount + trade.fee + trade.creator_fee + extra
            lots.append(_Lot(trade.token_amount, cost))
            if current is not None:
                current.events.append(_event(trade, cost))
            continue
        book.sells += 1
        book.sold_tokens += trade.token_amount
        proceeds = trade.quote_amount - trade.fee - trade.creator_fee - extra
        sale = _event(trade, proceeds)
        if current is not None:
            current.events.append(sale)
        matched_tokens, matched_cost, transfer_tokens, remaining = take(trade.token_amount)
        if current is not None:
            current.unmatched_tokens += transfer_tokens + remaining
        if trade.token_amount > 0 and matched_tokens:
            share = proceeds * matched_tokens // trade.token_amount
            pnl = share - matched_cost
            sale.pnl = pnl
            book.realized += pnl
            book.cost_matched += matched_cost
            book.matched_tokens += matched_tokens
            position_pnl += pnl
            if current is not None:
                current.cost += matched_cost
                current.proceeds += share
            if not lots and opened_at is not None:
                # A round trip only when every sold token of it had an observed
                # basis: a position emptied by a sale beyond its buys (or of
                # tokens received by transfer) is PARTIAL_BASIS, not a win or loss.
                if current is not None and current.unmatched_tokens:
                    current.pnl = position_pnl
                    book.partial_positions += 1
                    end("PARTIAL_BASIS", trade.event_time)
                else:
                    hold = (trade.event_time - opened_at).total_seconds()
                    book.closed.append((position_pnl, hold))
                    if current is not None:
                        current.pnl = position_pnl
                    end("CLOSED", trade.event_time)
        if transfer_tokens:
            book.sells_from_transfer += 1
            book.unmatched_tokens += transfer_tokens
            if trade.token_amount > 0:
                book.proceeds_unknown_basis += proceeds * transfer_tokens // trade.token_amount
        if remaining > 0:
            book.sells_without_buy += 1
            book.unmatched_tokens += remaining
            if trade.token_amount > 0:
                book.proceeds_unknown_basis += proceeds * remaining // trade.token_amount
        if not lots:
            opened_at, position_pnl = None, 0
            if current is not None:  # emptied by a sale of unknown basis
                end("UNKNOWN_BASIS", trade.event_time)
    book.open_tokens = sum(lot.tokens for lot in lots)
    book.open_cost = sum(lot.cost for lot in lots if lot.known)
    book.open_unknown_tokens = sum(lot.tokens for lot in lots if not lot.known)
    if current is not None:
        current.open_cost = book.open_cost
        book.positions.append(current)  # still held (OPEN or UNKNOWN_BASIS)
    return book


def _event(trade: Trade, lamports: int) -> PositionEvent:
    return PositionEvent(
        at=trade.event_time,
        slot=trade.slot,
        signature=trade.signature,
        event_index=trade.event_index,
        side=trade.side,
        tokens=trade.token_amount,
        lamports=lamports,
        reserves=trade.reserves,
        curve_kind=trade.curve_kind,
    )


def _tx_costs(tx_rows: Iterable[Mapping[Any, Any]]) -> dict[str, int]:
    """Per transaction the wallet's known network cost: its fee if it paid it, plus tips."""
    costs: dict[str, int] = {}
    for row in tx_rows:
        signature = str(row["signature"])
        if signature in costs:
            continue  # one transaction, several mints: its cost once
        fee = int(row["network_fee"]) if row["wallet_paid_fee"] else 0
        costs[signature] = fee + int(row["tips"])
    return costs


def _movements(tx_rows: Iterable[Mapping[Any, Any]]) -> dict[str, list[TokenMovement]]:
    found: dict[str, list[TokenMovement]] = defaultdict(list)
    for row in tx_rows:
        kind = str(row["classification"])
        if kind in ("TRANSFER_IN", "TRANSFER_OUT", "UNSUPPORTED"):
            found[str(row["mint"])].append(
                TokenMovement(
                    str(row["signature"]), int(row["slot"]), kind, int(row["token_delta"])
                )
            )
    return found


def wallet_performance(
    address: str,
    rows: Iterable[Mapping[Any, Any]],
    *,
    tx_rows: Iterable[Mapping[Any, Any]] = (),
    complete_mints: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """The observed performance of one wallet over its recorded trades.

    `tx_rows`: the wallet's fetched transactions (`wi_trade_tx`), for the known
    network costs and the token movements outside the curve. `complete_mints`:
    mints whose associated token account history was read to its start."""
    books = wallet_books(rows, tx_rows=tx_rows)
    return books_summary(address, books, complete_mints)


def wallet_books(
    rows: Iterable[Mapping[Any, Any]], *, tx_rows: Iterable[Mapping[Any, Any]] = ()
) -> list[MintBook]:
    """The wallet's FIFO books per mint (the one computation every figure uses)."""
    tx_list = list(tx_rows)
    costs = _tx_costs(tx_list)
    moved = _movements(tx_list)
    trade_list = [trade_of(row) for row in rows]
    per_signature: dict[str, int] = defaultdict(int)
    for trade in trade_list:
        per_signature[trade.signature] += 1
    seen: dict[str, int] = defaultdict(int)
    by_mint: dict[str, list[Trade]] = defaultdict(list)
    for trade in trade_list:
        if trade.signature in costs:
            count = per_signature[trade.signature]
            part = costs[trade.signature] // count
            if seen[trade.signature] == 0:
                part += costs[trade.signature] - part * count  # the remainder once
            seen[trade.signature] += 1
            trade = Trade(**{**trade.__dict__, "tx_cost": part})
        by_mint[trade.mint].append(trade)
    mints = sorted(set(by_mint) | set(moved))
    return [mint_book(mint, by_mint.get(mint, []), moved.get(mint, [])) for mint in mints]


def books_summary(
    address: str, books: list[MintBook], complete_mints: frozenset[str]
) -> dict[str, Any]:
    closed = [item for book in books for item in book.closed]
    holds = [hold for _, hold in closed]
    wins = sum(1 for pnl, _ in closed if pnl > 0)
    sold = sum(b.sold_tokens for b in books)
    matched = sum(b.matched_tokens for b in books)
    unmatched_sells = sum(b.sells_without_buy for b in books)
    unsupported = sum(b.unsupported for b in books)
    share = (Decimal(matched) / Decimal(sold)).quantize(Decimal("0.0001")) if sold else None
    history = "INCOMPLETE" if unmatched_sells or unsupported else "COMPLETE_IN_OBSERVATION"
    valued = sum(b.trades - b.not_sol for b in books)
    cost_known = sum(b.tx_cost_known for b in books)
    gaps: list[str] = []
    if unmatched_sells:
        gaps.append("SELLS_WITHOUT_OBSERVED_BUY")
    if any(b.tokens_in_by_transfer for b in books):
        gaps.append("TOKENS_RECEIVED_BY_TRANSFER_UNKNOWN_BASIS")
    if unsupported:
        gaps.append("UNSUPPORTED_TOKEN_MOVEMENTS")
    if any(b.open_tokens for b in books):
        gaps.append("OPEN_POSITIONS_NOT_VALUED")
    if any(b.not_sol for b in books):
        gaps.append("NON_SOL_QUOTE_NOT_VALUED")
    if cost_known == 0:
        gaps.append("NETWORK_FEES_NOT_OBSERVED")
    elif cost_known < valued:
        gaps.append("NETWORK_FEES_PARTIAL")
    else:
        gaps.append(TIPS_UNKNOWN)
    complete = [b.mint for b in books if b.mint in complete_mints]
    if books and len(complete) == len(books):
        gaps.append("NON_ASSOCIATED_TOKEN_ACCOUNTS_NOT_READ")
    else:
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
        "fees_not_observed": (
            list(FEES_NOT_OBSERVED) if cost_known < valued or not valued else [TIPS_UNKNOWN]
        ),
        "tx_cost_coverage": {
            "trades_with_known_cost": cost_known,
            "trades_valued": valued,
            "share": (
                str((Decimal(cost_known) / Decimal(valued)).quantize(Decimal("0.0001")))
                if valued
                else None
            ),
        },
        "network_costs_known_lamports": sum(b.tx_costs for b in books),
        "transfers_in": sum(b.transfers_in for b in books),
        "transfers_out": sum(b.transfers_out for b in books),
        "sells_from_transfer": sum(b.sells_from_transfer for b in books),
        "unsupported_movements": unsupported,
        "token_account_history": {"complete": len(complete), "mints": len(books)},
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
        "positions_partial_basis": sum(b.partial_positions for b in books),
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
                    "UNSUPPORTED"
                    if b.unsupported
                    else "OPEN"
                    if b.open_tokens
                    else "CLOSED"
                    if b.closed
                    else "PARTIAL_BASIS"
                    if b.partial_positions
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
                "transfers_in": b.transfers_in,
                "transfers_out": b.transfers_out,
                "unsupported_movements": b.unsupported,
                "network_costs_known_lamports": b.tx_costs,
                "token_account_history_complete": b.mint in complete_mints,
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
    "Position",
    "PositionEvent",
    "TokenMovement",
    "Trade",
    "books_summary",
    "evaluable",
    "mint_book",
    "trade_of",
    "wallet_books",
    "wallet_performance",
]
