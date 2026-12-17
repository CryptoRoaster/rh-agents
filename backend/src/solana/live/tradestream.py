"""Targeted pump.fun trade stream from `logsSubscribe` notifications.

RH-MARKET-STREAM-FEASIBILITY-01.

**Disabled by default.** Nothing in the runtime builds a `CurveTradeStream`;
constructing one without `enabled=True` raises `StreamDisabled`. It is a pure
adapter: it opens no connection and calls no provider. The one-time stream
probe (`stream_probe`) is its only caller.

What a `logsNotification` for a subscription `{"mentions": [curve]}` carries:
slot, signature, error and the transaction's log lines, nothing else (no block
time, no accounts, no instructions). pump.fun writes its `TradeEvent` twice in
a successful trade: as a `Program data:` log line (`emit!`) and as a self-CPI
(`emit_cpi!`). Four real transactions (legacy, v0 and v1, standard and Mayhem;
`tests/solana/fixtures/transaction_version_probe_01.json`) carry both with the
same payload digest, so the log line alone holds the whole event: mint, side,
trader, amounts, post-trade virtual and real reserves, fee basis points and
amounts, Mayhem flag, instruction name and the program clock's unix second.
The self-CPI copy is only in `getTransaction`; it is not needed here.

What can go wrong, and what it becomes (never guessed past):

- a failed transaction: reverted, no event (counted `FAILED`);
- a truncated or inconsistent log, or a `Program data:` line that does not
  decode: its events may be missing (`GAP`, kind per flag);
- an event of another mint in the same transaction: not ours (`FOREIGN`);
- a duplicate (same signature and payload digest): dropped (`DUPLICATE`);
- a missed notification (dropped connection, provider gap, reordering): the
  reserves do not chain. Every TradeEvent carries the curve's virtual reserves
  *after* the trade, and the trade's own amounts restore the state *before*
  it exactly (buy: quote - sol, token + tokens; sale: quote + sol,
  token - tokens; integer arithmetic, no rounding involved). Each trade's
  pre-state must equal the previous trade's post-state; any difference is a
  `CHAIN_BREAK` gap. The first trade of a stream has no predecessor: its
  pre-state is `UNANCHORED` unless a curve state was observed first.

Coverage is `CONTINUOUS` only while no gap was seen since the first trade.
A gap is never read as inactivity; once gapped, the stream stays `GAPPED`.

The indicative quote at the end is a paper-trading estimate on the newest
streamed state, never executable and never a promise: it applies the
constant product the real trades obeyed (sales exact, buys within one
lamport in the four samples), the fee basis points the curve's own newest
trade carried (rounded up, as observed), a one-lamport rounding margin and a
safety haircut. Mayhem curves are refused (their virtual reserves move beyond
the trade; `NOT_MODELLED_RESERVE_ADJUSTMENT`), as is a stale or gapped state.
"""

import base64
import binascii
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from src.solana import transactions as tx
from src.solana.accounts import AccountLayoutError, decode_bonding_curve, is_bonding_curve_of
from src.solana.layouts import PUMP_TRADE, LayoutError, anchor_event_discriminator, decode_struct
from src.solana.live.costs import HELIUS_WS_CONNECTION_CREDITS, helius_ws_credits
from src.solana.programs import PUMP_FUN_PROGRAM

RULES: Final = "curve-trade-stream-v1"
QUOTE_RULES: Final = "indicative-curve-quote-v1"
ENABLED_BY_DEFAULT: Final = False
TRADE_DISCRIMINATOR: Final = anchor_event_discriminator("TradeEvent")
BPS: Final = 10_000
# Quote bounds: the state may be at most this old (PULSE's observation age),
# and the estimate is cut by this haircut on top of fees and rounding.
QUOTE_MAX_STATE_AGE_SECONDS: Final = 120
QUOTE_HAIRCUT_BPS: Final = 100
QUOTE_EXCLUDED: Final = (
    "NETWORK_FEE",
    "PRIORITY_FEE",
    "TIPS",
    "TOKEN_ACCOUNT_RENT",
    "OTHER_TRADES_BEFORE_EXECUTION",
    "LATENCY",
)


class StreamDisabled(RuntimeError):
    """The stream adapter is off unless explicitly enabled."""


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Gap(StrEnum):
    LOG_TRUNCATED = "LOG_TRUNCATED"
    LOG_STACK_INCONSISTENT = "LOG_STACK_INCONSISTENT"
    LOG_DATA_MALFORMED = "LOG_DATA_MALFORMED"
    LOG_INVOCATION_FAILED = "LOG_INVOCATION_FAILED"
    DECODE_FAILED = "DECODE_FAILED"
    CHAIN_BREAK = "CHAIN_BREAK"
    SLOT_REGRESSION = "SLOT_REGRESSION"
    NOTIFICATION_MALFORMED = "NOTIFICATION_MALFORMED"


class Coverage(StrEnum):
    NO_TRADE_YET = "NO_TRADE_YET"
    CONTINUOUS = "CONTINUOUS"
    GAPPED = "GAPPED"


@dataclass(frozen=True)
class Reserves:
    virtual_sol: int
    virtual_token: int


@dataclass(frozen=True)
class StreamTrade:
    signature: str
    slot: int
    index: int  # TradeEvent order within the transaction
    digest: str
    mint: str
    side: Side
    trader: str
    sol_amount: int
    token_amount: int
    pre: Reserves
    post: Reserves
    real_sol_reserves: int
    real_token_reserves: int
    fee_bps: int
    fee: int
    creator_fee_bps: int
    creator_fee: int
    mayhem: bool
    ix_name: str
    event_time: datetime
    received_at: datetime

    @property
    def latency_seconds(self) -> float:
        """Receipt minus the program clock's second (resolution 1 s)."""
        return (self.received_at - self.event_time).total_seconds()

    def key(self) -> tuple[str, str]:
        return (self.signature, self.digest)


def _reserves(fields: Mapping[str, Any]) -> tuple[Reserves, Reserves]:
    sol, tokens = int(fields["sol_amount"]), int(fields["token_amount"])
    post = Reserves(int(fields["virtual_sol_reserves"]), int(fields["virtual_token_reserves"]))
    if fields["is_buy"]:
        pre = Reserves(post.virtual_sol - sol, post.virtual_token + tokens)
    else:
        pre = Reserves(post.virtual_sol + sol, post.virtual_token - tokens)
    return pre, post


def decode_trade(
    event: tx.RawEvent, *, signature: str, slot: int, received_at: datetime
) -> StreamTrade:
    """A pump.fun TradeEvent payload with the full pinned layout (LayoutError otherwise)."""
    if event.program_id != PUMP_FUN_PROGRAM or event.payload[:8] != TRADE_DISCRIMINATOR:
        raise LayoutError("not a pump.fun TradeEvent")
    fields = decode_struct(PUMP_TRADE, event.payload[8:])
    pre, post = _reserves(fields)
    if pre.virtual_sol <= 0 or pre.virtual_token <= 0:
        raise LayoutError("pre-trade reserves not positive")
    return StreamTrade(
        signature=signature,
        slot=slot,
        index=event.index,
        digest=event.digest,
        mint=str(fields["mint"]),
        side=Side.BUY if fields["is_buy"] else Side.SELL,
        trader=str(fields["user"]),
        sol_amount=int(fields["sol_amount"]),
        token_amount=int(fields["token_amount"]),
        pre=pre,
        post=post,
        real_sol_reserves=int(fields["real_sol_reserves"]),
        real_token_reserves=int(fields["real_token_reserves"]),
        fee_bps=int(fields["fee_basis_points"]),
        fee=int(fields["fee"]),
        creator_fee_bps=int(fields["creator_fee_basis_points"]),
        creator_fee=int(fields["creator_fee"]),
        mayhem=bool(fields["mayhem_mode"]),
        ix_name=str(fields["ix_name"]),
        event_time=datetime.fromtimestamp(int(fields["timestamp"]), UTC),
        received_at=received_at,
    )


def trades_in(
    envelope: tx.TransactionEnvelope, *, mint: str
) -> tuple[list[StreamTrade], list[Gap], int]:
    """This mint's trades in one transaction, the gaps it shows, and foreign events."""
    extraction = tx.extract_events(envelope)
    gaps = [Gap(flag) for flag in extraction.flags]
    trades: list[StreamTrade] = []
    foreign = 0
    for event in extraction.events:
        if event.carrier is not tx.Carrier.LOG_DATA:
            continue  # the self-CPI copy of the same event (getTransaction only)
        if event.program_id != PUMP_FUN_PROGRAM or event.payload[:8] != TRADE_DISCRIMINATOR:
            continue
        try:
            trade = decode_trade(
                event,
                signature=envelope.signature,
                slot=envelope.slot,
                received_at=envelope.received_at,
            )
        except (LayoutError, ValueError, KeyError):
            gaps.append(Gap.DECODE_FAILED)
            continue
        if trade.mint != mint:
            foreign += 1
            continue
        trades.append(trade)
    return trades, gaps, foreign


@dataclass
class StreamMetrics:
    messages: int = 0
    bytes: int = 0
    notifications: int = 0
    failed: int = 0
    without_trade: int = 0
    trades: int = 0
    duplicates: int = 0
    foreign_events: int = 0
    gaps: Counter[str] = field(default_factory=Counter)
    latencies: list[float] = field(default_factory=list)
    account_states: int = 0
    account_states_matched: int = 0
    # Diagnosis of chain breaks (why the reserves did not chain), never a repair.
    breaks_same_slot: int = 0
    breaks_mayhem: int = 0
    breaks_by_ix: Counter[str] = field(default_factory=Counter)

    def credits(self, connections: int = 1) -> int:
        """Helius Standard WebSocket: 2 credits per started 0.1 MB, 1 per connection."""
        return helius_ws_credits(self.bytes) + connections * HELIUS_WS_CONNECTION_CREDITS


class CurveTradeStream:
    """One followed bonding curve: decoded, de-duplicated, chain-checked trades."""

    def __init__(self, *, mint: str, curve: str, enabled: bool = ENABLED_BY_DEFAULT) -> None:
        if not enabled:
            raise StreamDisabled("the curve trade stream is disabled by default")
        if not is_bonding_curve_of(curve, mint):
            raise ValueError("curve is not the pump.fun bonding curve of mint")
        self.mint, self.curve = mint, curve
        self.trades: list[StreamTrade] = []
        self.metrics = StreamMetrics()
        self.coverage = Coverage.NO_TRADE_YET
        self.anchored = False
        self._seen: set[tuple[str, str]] = set()
        self._last: Reserves | None = None
        self._last_slot: int | None = None
        self._posts: set[Reserves] = set()
        self._states: list[tuple[int, Reserves]] = []
        self._anchor: Reserves | None = None
        self._last_trade: StreamTrade | None = None

    def _gap(self, gap: Gap) -> None:
        self.metrics.gaps[gap.value] += 1
        self.coverage = Coverage.GAPPED  # never undone: a gap is not inactivity

    def frame(self, size_bytes: int) -> None:
        """Every received frame counts, parsed or not (billed by volume)."""
        self.metrics.messages += 1
        self.metrics.bytes += max(0, size_bytes)

    def accept(self, result: Mapping[str, Any], received_at: datetime) -> list[StreamTrade]:
        """One `logsNotification` result; returns the new trades of this mint."""
        try:
            envelope = tx.from_logs_notification(result, received_at=received_at, is_fixture=False)
        except tx.PayloadError:
            self._gap(Gap.NOTIFICATION_MALFORMED)
            return []
        self.metrics.notifications += 1
        if envelope.failed:
            self.metrics.failed += 1
            return []
        if self._last_slot is not None and envelope.slot < self._last_slot:
            self._gap(Gap.SLOT_REGRESSION)
        self._last_slot = max(envelope.slot, self._last_slot or 0)
        trades, gaps, foreign = trades_in(envelope, mint=self.mint)
        self.metrics.foreign_events += foreign
        for gap in gaps:
            self._gap(gap)
        if not trades and not gaps:
            self.metrics.without_trade += 1
        fresh: list[StreamTrade] = []
        for trade in trades:
            if trade.key() in self._seen:
                self.metrics.duplicates += 1
                continue
            self._seen.add(trade.key())
            if self._last is not None and trade.pre != self._last:
                self._gap(Gap.CHAIN_BREAK)
                previous = self._last_trade
                if previous is not None and previous.slot == trade.slot:
                    self.metrics.breaks_same_slot += 1
                if trade.mayhem or (previous is not None and previous.mayhem):
                    self.metrics.breaks_mayhem += 1
                self.metrics.breaks_by_ix[trade.ix_name[:40]] += 1
            if self.coverage is Coverage.NO_TRADE_YET:
                self.coverage = Coverage.CONTINUOUS
            self._last = trade.post
            self._last_trade = trade
            self._posts.add(trade.post)
            self.trades.append(trade)
            self.metrics.trades += 1
            self.metrics.latencies.append(trade.latency_seconds)
            fresh.append(trade)
        return fresh

    def observe_account(self, data_base64: str, slot: int) -> Reserves | None:
        """An `accountSubscribe` state of the curve (base64): kept for the
        end-of-stream cross-check (`account_states_matched`); None if it does
        not decode. Before the first trade it anchors the chain."""
        try:
            facts = decode_bonding_curve(base64.b64decode(data_base64, validate=True))
        except (AccountLayoutError, binascii.Error, ValueError):
            self._gap(Gap.DECODE_FAILED)
            return None
        state = Reserves(facts.virtual_quote_reserves, facts.virtual_token_reserves)
        self.metrics.account_states += 1
        self._states.append((slot, state))
        if self._last is None and not self.trades:
            self._last, self.anchored, self._anchor = state, True, state
        return state

    def finish(self) -> dict[str, Any]:
        """Account states matched by a streamed post-trade state (cross-check).

        Only post-trade states (and the anchor) count: a pre-trade state would
        also match the state a missed trade left behind."""
        known = set(self._posts)
        if self._anchor is not None:
            known.add(self._anchor)
        self.metrics.account_states_matched = sum(1 for _, state in self._states if state in known)
        return self.report()

    def detail(self, limit: int = 600) -> dict[str, Any]:
        """Compact trades and account states (public chain data) for offline analysis."""
        return {
            "trades": [
                {
                    "signature": t.signature,
                    "slot": t.slot,
                    "index": t.index,
                    "side": t.side.value,
                    "ix": t.ix_name[:40],
                    "mayhem": t.mayhem,
                    "sol": t.sol_amount,
                    "tokens": t.token_amount,
                    "pre": [t.pre.virtual_sol, t.pre.virtual_token],
                    "post": [t.post.virtual_sol, t.post.virtual_token],
                    "fee_bps": t.fee_bps,
                    "creator_fee_bps": t.creator_fee_bps,
                    "event_time": t.event_time.isoformat(),
                    "received_at": t.received_at.isoformat(),
                }
                for t in self.trades[:limit]
            ],
            "account_states": [
                {"slot": slot, "state": [state.virtual_sol, state.virtual_token]}
                for slot, state in self._states[:limit]
            ],
        }

    @property
    def last_state(self) -> Reserves | None:
        return self._last

    def report(self) -> dict[str, Any]:
        latencies = sorted(self.metrics.latencies)

        def pct(q: float) -> float | None:
            if not latencies:
                return None
            return latencies[min(len(latencies) - 1, int(q * (len(latencies) - 1) + 0.5))]

        return {
            "rules": RULES,
            "mint": self.mint,
            "curve": self.curve,
            "coverage": self.coverage.value,
            "anchored": self.anchored,
            "messages": self.metrics.messages,
            "bytes": self.metrics.bytes,
            "ws_credits_excluding_connection": helius_ws_credits(self.metrics.bytes),
            "notifications": self.metrics.notifications,
            "failed_transactions": self.metrics.failed,
            "without_trade": self.metrics.without_trade,
            "trades": self.metrics.trades,
            "buys": sum(1 for t in self.trades if t.side is Side.BUY),
            "sells": sum(1 for t in self.trades if t.side is Side.SELL),
            "duplicates": self.metrics.duplicates,
            "foreign_events": self.metrics.foreign_events,
            "gaps": dict(self.metrics.gaps),
            "latency_seconds": {"p50": pct(0.5), "p90": pct(0.9), "max": pct(1.0)},
            "account_states": self.metrics.account_states,
            "account_states_matched": self.metrics.account_states_matched,
            "mayhem_trades": sum(1 for t in self.trades if t.mayhem),
            "ix_names": dict(Counter(t.ix_name[:40] for t in self.trades)),
            "chain_breaks": {
                "same_slot": self.metrics.breaks_same_slot,
                "mayhem": self.metrics.breaks_mayhem,
                "by_ix": dict(self.metrics.breaks_by_ix),
            },
        }


# -- comparison with a getTransaction answer ------------------------------------------


COMPARED_FIELDS: Final = (
    "mint",
    "side",
    "trader",
    "sol_amount",
    "token_amount",
    "post",
    "fee",
    "creator_fee",
    "mayhem",
)


def compare_with_transaction(
    streamed: list[StreamTrade], answer: Mapping[str, Any], *, mint: str
) -> dict[str, Any]:
    """Streamed trades of one signature against the full `getTransaction`
    answer: both carriers decoded there, the log copy must equal the self-CPI
    copy, and each must equal what the stream delivered."""
    envelope = tx.from_get_transaction(answer, received_at=datetime.now(UTC), is_fixture=False)
    extraction = tx.extract_events(envelope)
    by_carrier: dict[str, list[str]] = {"LOG_DATA": [], "CPI_EVENT": []}
    for event in extraction.events:
        if event.program_id == PUMP_FUN_PROGRAM and event.payload[:8] == TRADE_DISCRIMINATOR:
            by_carrier[event.carrier.value].append(event.digest)
    rpc_trades, gaps, _ = trades_in(envelope, mint=mint)
    mismatches: list[str] = []
    if len(rpc_trades) != len(streamed):
        mismatches.append("TRADE_COUNT")
    for ours, theirs in zip(streamed, rpc_trades, strict=False):
        for name in COMPARED_FIELDS:
            if getattr(ours, name) != getattr(theirs, name):
                mismatches.append(name.upper())
        if ours.slot != theirs.slot:
            mismatches.append("SLOT")
    block_time = envelope.block_time
    return {
        "signature": envelope.signature,
        "failed": envelope.failed,
        "rpc_trades": len(rpc_trades),
        "stream_trades": len(streamed),
        "carriers_agree": sorted(by_carrier["LOG_DATA"]) == sorted(by_carrier["CPI_EVENT"]),
        "gaps": [gap.value for gap in gaps],
        "mismatches": sorted(set(mismatches)),
        "match": not mismatches and not envelope.failed,
        "block_time": None if block_time is None else block_time.isoformat(),
        "receipt_after_block_seconds": None
        if block_time is None or not streamed
        else round((streamed[0].received_at - block_time).total_seconds(), 3),
    }


# -- indicative quote ------------------------------------------------------------------


class QuoteRefused(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def indicative_quote(
    stream: CurveTradeStream,
    *,
    side: Side,
    amount: int,
    now: datetime,
    haircut_bps: int = QUOTE_HAIRCUT_BPS,
    max_state_age_seconds: int = QUOTE_MAX_STATE_AGE_SECONDS,
) -> dict[str, Any]:
    """A conservative paper estimate on the newest streamed state (never executable).

    BUY: `amount` = lamports the buyer spends in all (curve input plus the
    curve's fees); returns the fewest tokens expected. SELL: `amount` = raw
    tokens sold; returns the fewest lamports expected after the curve's fees.
    """
    if amount <= 0:
        raise QuoteRefused("AMOUNT_NOT_POSITIVE")
    if not 0 <= haircut_bps < BPS:
        raise QuoteRefused("HAIRCUT_INVALID")
    if not stream.trades:
        raise QuoteRefused("FEES_UNKNOWN_NO_TRADE_OBSERVED")
    if stream.coverage is not Coverage.CONTINUOUS:
        raise QuoteRefused(f"STREAM_{stream.coverage.value}")
    newest = stream.trades[-1]
    if newest.mayhem or any(trade.mayhem for trade in stream.trades):
        raise QuoteRefused("MAYHEM_NOT_MODELLED_RESERVE_ADJUSTMENT")
    age = (now - newest.received_at).total_seconds()
    if age > max_state_age_seconds or age < 0:
        raise QuoteRefused("STATE_STALE")
    state = stream.last_state
    assert state is not None
    fee_bps = newest.fee_bps + newest.creator_fee_bps
    vs, vt = state.virtual_sol, state.virtual_token
    if side is Side.BUY:
        curve_in = amount * BPS // (BPS + fee_bps)
        while curve_in > 0 and (
            curve_in
            + _ceil_div(curve_in * newest.fee_bps, BPS)
            + _ceil_div(curve_in * newest.creator_fee_bps, BPS)
            > amount
        ):
            curve_in -= 1
        margin = curve_in - 1  # one lamport: the rounding the real buys showed
        if margin <= 0:
            raise QuoteRefused("AMOUNT_TOO_SMALL")
        gross = vt * margin // (vs + margin)
        if gross > newest.real_token_reserves:
            raise QuoteRefused("EXCEEDS_REAL_TOKEN_RESERVES")
        minimum = gross * (BPS - haircut_bps) // BPS
        unit = "RAW_TOKEN"
    else:
        gross = vs * amount // (vt + amount)
        if gross > newest.real_sol_reserves:
            raise QuoteRefused("EXCEEDS_REAL_SOL_RESERVES")
        net = (
            gross
            - _ceil_div(gross * newest.fee_bps, BPS)
            - _ceil_div(gross * newest.creator_fee_bps, BPS)
        )
        minimum = max(0, net) * (BPS - haircut_bps) // BPS
        unit = "LAMPORT"
    return {
        "rules": QUOTE_RULES,
        "label": "INDICATIVE paper estimate, not an executable quote",
        "executable": False,
        "guaranteed": False,
        "side": side.value,
        "amount_in": str(amount),
        "minimum_out": str(minimum),
        "unit_out": unit,
        "fee_bps_applied": fee_bps,
        "fee_source": f"TradeEvent {newest.signature}",
        "haircut_bps": haircut_bps,
        "state_slot": newest.slot,
        "state_age_seconds": round(age, 3),
        "model": "CONSTANT_PRODUCT_ON_VIRTUAL_RESERVES",
        "curve_variant": "STANDARD",
        "excluded": list(QUOTE_EXCLUDED),
    }


__all__ = [
    "ENABLED_BY_DEFAULT",
    "QUOTE_RULES",
    "RULES",
    "Coverage",
    "CurveTradeStream",
    "Gap",
    "QuoteRefused",
    "Reserves",
    "Side",
    "StreamDisabled",
    "StreamTrade",
    "compare_with_transaction",
    "decode_trade",
    "indicative_quote",
    "trades_in",
]
