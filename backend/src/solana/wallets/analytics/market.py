"""The observed market of one mint: its recorded trades, the proven curve states, curve math.

A curve's state at a moment is known only where the recorded trades prove it.
Each pump.fun TradeEvent states the reserves after the trade. The real reserves
and the virtual token reserve move by exactly the trade's amounts, so a trade's
state *before* it can be restored (`pre`) and compared with another trade's
state after it (`post`). When trade B's `pre` equals trade A's `post`, B
followed A directly: no trade happened in between (the link of
`src.solana.live.tradestream.Link`; the virtual SOL reserve is left out because
a Mayhem curve resets it inside each trade, RH_SOLANA_STREAM_PROBE_02).

So the state at time t is PROVEN when a recorded trade A at or before t is
followed directly by a recorded trade B after t: between them the curve stood
at A's post-state. Before the first trade the state is proven only when that
trade's `pre` is the documented initial state of a standard curve. Everywhere
else the state is UNKNOWN, and nothing is priced there: no interpolation, no
guess. Block times have a one second resolution: trades in the same second as
t are taken to come before t (named in `TIME_RULE`).

Curve math is the constant product of the bonding curve on the virtual
reserves, with the fee tiers the trades state. A fill that would take more
tokens than the real reserves hold (the curve would complete) is refused.
PumpSwap pool trades (`PUMP_AMM`) carry no proven chain here: their states are
UNKNOWN for pricing.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from src.solana.quality import (
    DOCUMENTED_INITIAL_VIRTUAL_SOL,
    INITIAL_REAL_TOKEN_RESERVES,
    INITIAL_VIRTUAL_TOKEN_RESERVES,
)

LAMPORTS_PER_SOL: Final = 1_000_000_000
TOKEN_SUPPLY_RAW: Final = 1_000_000_000_000_000  # 1e9 tokens, 6 decimals
BPS: Final = 10_000
MAX_CHAIN_STEPS: Final = 64
AMM_KIND: Final = "PUMP_AMM"
TIME_RULE: Final = (
    "block time resolution 1 s: recorded trades in the same second as the modelled moment "
    "count as before it"
)
INITIAL_LINK: Final = (0, INITIAL_REAL_TOKEN_RESERVES, INITIAL_VIRTUAL_TOKEN_RESERVES)
INITIAL_STATE: Final = (
    DOCUMENTED_INITIAL_VIRTUAL_SOL,
    INITIAL_VIRTUAL_TOKEN_RESERVES,
    0,
    INITIAL_REAL_TOKEN_RESERVES,
)


@dataclass(frozen=True)
class MarketTrade:
    signature: str
    event_index: int
    slot: int
    at: datetime
    wallet: str
    side: str
    quote_amount: int
    token_amount: int
    fee_bps: int
    creator_fee_bps: int
    vq: int  # virtual quote reserve after the trade
    vt: int  # virtual token reserve after the trade
    rq: int  # real quote reserve after the trade
    rt: int  # real token reserve after the trade
    curve_kind: str
    quote_mint: str | None
    source_key: str = ""

    @property
    def post_link(self) -> tuple[int, int, int]:
        return (self.rq, self.rt, self.vt)

    @property
    def pre_link(self) -> tuple[int, int, int]:
        if self.side == "BUY":
            return (
                self.rq - self.quote_amount,
                self.rt + self.token_amount,
                self.vt + self.token_amount,
            )
        return (
            self.rq + self.quote_amount,
            self.rt - self.token_amount,
            self.vt - self.token_amount,
        )

    @property
    def state(self) -> tuple[int, int, int, int]:
        return (self.vq, self.vt, self.rq, self.rt)


def market_trade(row: Mapping[Any, Any]) -> MarketTrade:
    return MarketTrade(
        signature=str(row["signature"]),
        event_index=int(row["event_index"]),
        slot=int(row["slot"]),
        at=row["event_time"],
        wallet=str(row["wallet"]),
        side=str(row["side"]),
        quote_amount=int(row["quote_amount"]),
        token_amount=int(row["token_amount"]),
        fee_bps=int(row["fee_bps"]),
        creator_fee_bps=int(row["creator_fee_bps"]),
        vq=int(row["virtual_quote_reserves"]),
        vt=int(row["virtual_token_reserves"]),
        rq=int(row["real_quote_reserves"]),
        rt=int(row["real_token_reserves"]),
        curve_kind=str(row["curve_kind"]),
        quote_mint=row["quote_mint"],
        source_key=str(row.get("source_key") or ""),
    )


@dataclass(frozen=True)
class CurveState:
    """A proven curve state: the reserves and the fee tier that applies there."""

    vq: int
    vt: int
    rq: int
    rt: int
    fee_bps: int
    creator_fee_bps: int
    basis: str  # LINKED_TRADES / INITIAL_STATE

    @property
    def price(self) -> Decimal:
        """Lamports per raw token unit."""
        return Decimal(self.vq) / Decimal(self.vt)

    @property
    def market_cap_sol(self) -> Decimal:
        return price_mcap(self.vq, self.vt)


def price_mcap(vq: int, vt: int) -> Decimal:
    """Market capitalisation in SOL at the virtual price (supply 1e9 tokens)."""
    return (Decimal(vq) * TOKEN_SUPPLY_RAW / Decimal(vt) / LAMPORTS_PER_SOL).quantize(
        Decimal("0.001")
    )


@dataclass
class MintMarket:
    """Every recorded trade of one mint, ordered by the reserve chain where it is proven."""

    mint: str
    launched_at: datetime | None = None
    launch_basis: str | None = None
    creator: str | None = None
    curve_kind: str | None = None
    trades: list[MarketTrade] = field(default_factory=list)
    truncated: bool = False
    _times: list[float] = field(default_factory=list, repr=False)
    _next: dict[int, int] = field(default_factory=dict, repr=False)  # index -> successor
    _starts_initial: bool = field(default=False, repr=False)

    def prepare(self) -> MintMarket:
        """Order the trades and find, for each, its direct successor (the chain)."""
        curve = [t for t in self.trades if t.curve_kind != AMM_KIND and t.quote_mint is None]
        curve.sort(key=lambda t: (t.slot, t.at, t.signature, t.event_index))
        by_pre: dict[tuple[int, int, int], list[int]] = {}
        for index, trade in enumerate(curve):
            by_pre.setdefault(trade.pre_link, []).append(index)
        self._next = {}
        for index, trade in enumerate(curve):
            followers = [i for i in by_pre.get(trade.post_link, []) if i != index]
            if len(followers) == 1:  # two followers: the order is ambiguous, prove nothing
                self._next[index] = followers[0]
        self.trades = curve
        self._times = [t.at.timestamp() for t in curve]
        self._starts_initial = bool(curve) and curve[0].pre_link == INITIAL_LINK
        if self.curve_kind is None and curve:
            self.curve_kind = curve[0].curve_kind
        return self

    def _fee_tier(self, upto: int) -> tuple[int, int] | None:
        """The fee tier of the newest fee-paying trade at or before `upto`."""
        for trade in reversed(self.trades[: upto + 1]):
            if trade.fee_bps > 0:
                return trade.fee_bps, trade.creator_fee_bps
        return None

    def state_at(self, moment: datetime) -> tuple[CurveState | None, str]:
        """The proven state at `moment`, or None with the reason it is unknown."""
        if not self.trades:
            return None, "NO_RECORDED_TRADE"
        stamp = moment.timestamp()
        last = bisect_right(self._times, stamp) - 1  # newest trade at or before moment
        if last < 0:
            if self._starts_initial and self.trades[0].curve_kind == "STANDARD":
                tier = self._fee_tier(len(self.trades) - 1)
                if tier is None:
                    return None, "FEE_TIER_UNKNOWN"
                vq, vt, rq, rt = INITIAL_STATE
                return CurveState(vq, vt, rq, rt, tier[0], tier[1], "INITIAL_STATE"), "PROVEN"
            return None, "BEFORE_FIRST_RECORDED_TRADE"
        successor = self._next.get(last)
        steps = 0
        # Within one slot the sort order may differ from the chain order: follow
        # the chain while its next trade is still at or before the moment.
        while successor is not None and self._times[successor] <= stamp:
            steps += 1
            if steps > MAX_CHAIN_STEPS:
                return None, "CHAIN_ORDER_CONFLICT"
            last, successor = successor, self._next.get(successor)
        if successor is None:
            return None, "NO_PROVEN_SUCCESSOR"
        trade = self.trades[last]
        tier = self._fee_tier(last)
        if tier is None:
            return None, "FEE_TIER_UNKNOWN"
        return (
            CurveState(trade.vq, trade.vt, trade.rq, trade.rt, tier[0], tier[1], "LINKED_TRADES"),
            "PROVEN",
        )

    def trades_between(self, start: datetime, end: datetime) -> list[MarketTrade]:
        """Recorded trades with start <= time < end (block time order)."""
        lo = bisect_right(self._times, start.timestamp() - 1e-9)
        hi = bisect_right(self._times, end.timestamp() - 1e-9)
        return self.trades[lo:hi]

    def window_proven(self, start: datetime, end: datetime) -> bool:
        """True when every trade in [start, end) is recorded: the reserve chain
        runs unbroken from the state at `start` to a recorded trade at or after `end`."""
        if not self.trades:
            return False
        end_stamp = end.timestamp()
        index = bisect_right(self._times, start.timestamp()) - 1
        if index < 0:
            if not (self._starts_initial and self.trades[0].curve_kind == "STANDARD"):
                return False
            if self._times[0] >= end_stamp:
                return True
            index = 0
        while True:
            following = self._next.get(index)
            if following is None:
                return False
            if self._times[following] >= end_stamp:
                return True
            index = following


def buy_fill(state: CurveState, spend: int) -> tuple[int, int] | None:
    """Tokens bought for `spend` lamports in total (fees included) and the
    lamports that reached the curve; None when the fill would complete the curve."""
    if spend <= 0:
        return None
    net = spend * BPS // (BPS + state.fee_bps + state.creator_fee_bps)
    tokens = net * state.vt // (state.vq + net)
    if tokens <= 0 or tokens > state.rt:
        return None
    return tokens, net


def sell_fill(state: CurveState, tokens: int) -> int | None:
    """Lamports received for selling `tokens` (fees deducted)."""
    if tokens <= 0:
        return 0
    gross = tokens * state.vq // (state.vt + tokens)
    if gross > state.rq:
        return None
    fee = -(-gross * state.fee_bps // BPS)
    creator = -(-gross * state.creator_fee_bps // BPS)
    return max(gross - fee - creator, 0)


def build_markets(
    rows: Iterable[Mapping[Any, Any]],
    launches: Mapping[str, Mapping[Any, Any]],
    *,
    truncated: frozenset[str] = frozenset(),
) -> dict[str, MintMarket]:
    markets: dict[str, MintMarket] = {}
    for row in rows:
        mint = str(row["mint"])
        market = markets.get(mint)
        if market is None:
            launch = launches.get(mint) or {}
            market = MintMarket(
                mint,
                launched_at=launch.get("launched_at"),
                launch_basis=launch.get("basis"),
                creator=launch.get("creator"),
                truncated=mint in truncated,
            )
            markets[mint] = market
        market.trades.append(market_trade(row))
    for market in markets.values():
        market.prepare()
    return markets


__all__ = [
    "AMM_KIND",
    "CurveState",
    "LAMPORTS_PER_SOL",
    "MarketTrade",
    "MintMarket",
    "TIME_RULE",
    "build_markets",
    "buy_fill",
    "market_trade",
    "price_mcap",
    "sell_fill",
]
