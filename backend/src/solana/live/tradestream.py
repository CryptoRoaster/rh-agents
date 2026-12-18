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
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from src.solana import transactions as tx
from src.solana.accounts import AccountLayoutError, decode_bonding_curve, is_bonding_curve_of
from src.solana.layouts import PUMP_TRADE, LayoutError, anchor_event_discriminator, decode_struct
from src.solana.live.costs import HELIUS_WS_CONNECTION_CREDITS, helius_ws_credits
from src.solana.programs import PUMP_FUN_PROGRAM

RULES: Final = "curve-trade-stream-v4"
QUOTE_RULES: Final = "indicative-curve-quote-v2"
ENABLED_BY_DEFAULT: Final = False
TRADE_DISCRIMINATOR: Final = anchor_event_discriminator("TradeEvent")
BPS: Final = 10_000
# Quote bounds: the state may be at most this old (PULSE's observation age),
# and the estimate is cut by this haircut on top of fees and rounding.
QUOTE_MAX_STATE_AGE_SECONDS: Final = 120
QUOTE_HAIRCUT_BPS: Final = 100
# The program clock's second may run slightly ahead of this host's clock.
EVENT_CLOCK_TOLERANCE_SECONDS: Final = 2
# The causal reorder: a trade waits for its predecessor at most this long
# after its receipt, or until the curve's notifications reach a slot this far
# past its own (whichever comes first). RH_SOLANA_STREAM_PROBE_01 measured a
# receipt latency of p90 1.3 s / max 1.5 s; the hold covers that twice over.
REORDER_HOLD_SECONDS: Final = 4.0
REORDER_HOLD_SLOTS: Final = 10
JOURNAL_LIMIT: Final = 1_000  # entries per curve (the probe stops at 500 frames)
ERR_TEXT_LIMIT: Final = 200
ACCOUNT_DATA_LIMIT: Final = 2_048
INSTRUCTION_PREFIX: Final = "Program log: Instruction: "
# A TradeEvent's `quote_mint` for a SOL-paired curve (the IDL default key, or
# wrapped SOL). Any other quote mint prices the curve in that token: its
# amounts and reserves are the event's `quote_*` fields, never `sol_*` (which
# the program writes as zero there; RH_SOLANA_STREAM_PAPER_PILOT_01 saw three
# such 399/413-byte events, all of other mints, refused as DECODE_FAILED).
SOL_QUOTE_MINTS: Final = frozenset(
    {"11111111111111111111111111111111", "So11111111111111111111111111111111111111112"}
)
# Gaps a single notification shows (its log could not be read in full). They
# hide at most that transaction's own events; a later trade whose reserves
# chain on, within the same section, proves the transaction left this curve's
# state unchanged (`CurveTradeStream._close_notice_gaps`).
NOTICE_GAPS: Final = frozenset(
    {
        "LOG_TRUNCATED",
        "LOG_STACK_INCONSISTENT",
        "LOG_DATA_MALFORMED",
        "LOG_INVOCATION_FAILED",
        "DECODE_FAILED",
    }
)
INSTRUCTION_NAME_LIMIT: Final = 40
INSTRUCTIONS_KEPT: Final = 12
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
    # A trade whose reserves follow the chain head but whose slot precedes it.
    SLOT_REGRESSION = "SLOT_REGRESSION"
    NOTIFICATION_MALFORMED = "NOTIFICATION_MALFORMED"
    # A trade that belongs before the chain head but arrived past the hold.
    LATE_DELIVERY = "LATE_DELIVERY"
    # Two waiting trades leave the same state: their order cannot be told.
    ORDER_AMBIGUOUS = "ORDER_AMBIGUOUS"


class Coverage(StrEnum):
    NO_TRADE_YET = "NO_TRADE_YET"
    CONTINUOUS = "CONTINUOUS"
    # A received trade waits for its predecessor: nothing is proven meanwhile.
    PENDING = "PENDING"
    GAPPED = "GAPPED"


class Admission(StrEnum):
    IN_ORDER = "IN_ORDER"
    # The predecessor was received after the trade, in the same slot.
    REORDERED_SAME_SLOT = "REORDERED_SAME_SLOT"
    # The predecessor, from an earlier slot, was received after the trade.
    REORDERED_LATE = "REORDERED_LATE"
    SECTION_START = "SECTION_START"


@dataclass(frozen=True)
class Reserves:
    virtual_sol: int
    virtual_token: int


@dataclass(frozen=True)
class Link:
    """What a trade's successor must start from.

    The real reserves and the virtual token reserve move by exactly the
    trade's amounts on every curve. The virtual SOL reserve does too, except
    on a Mayhem curve: there the program resets it within each trade, after
    the swap (RH_SOLANA_STREAM_PROBE_02: every Mayhem trade priced exactly
    against its predecessor's reported post-state, while post minus amount
    differed from it). So the virtual SOL reserve is part of the link outside
    Mayhem mode only; a missed trade still moves the real reserves."""

    real_sol: int
    real_token: int
    virtual_token: int
    virtual_sol: int | None  # None on a Mayhem curve

    def as_list(self) -> list[int | None]:
        return [self.real_sol, self.real_token, self.virtual_token, self.virtual_sol]


def link_of(state: Reserves, real_sol: int, real_token: int, *, mayhem: bool) -> Link:
    return Link(real_sol, real_token, state.virtual_token, None if mayhem else state.virtual_sol)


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
    seq: int = 0  # receipt order of its notification (probe-wide)
    # None: a SOL-paired curve. Otherwise the curve's quote token; `sol_*`,
    # `pre`/`post` virtual "sol" and `real_sol_reserves` then hold that
    # token's raw amounts and reserves (the event's `quote_*` fields).
    quote_mint: str | None = None

    @property
    def real_pre(self) -> tuple[int, int]:
        """Real reserves before the trade (the same integer restoration)."""
        if self.side is Side.BUY:
            return (
                self.real_sol_reserves - self.sol_amount,
                self.real_token_reserves + self.token_amount,
            )
        return (
            self.real_sol_reserves + self.sol_amount,
            self.real_token_reserves - self.token_amount,
        )

    @property
    def link_pre(self) -> Link:
        return link_of(self.pre, *self.real_pre, mayhem=self.mayhem)

    @property
    def link_post(self) -> Link:
        return link_of(
            self.post, self.real_sol_reserves, self.real_token_reserves, mayhem=self.mayhem
        )

    @property
    def latency_seconds(self) -> float:
        """Receipt minus the program clock's second (resolution 1 s)."""
        return (self.received_at - self.event_time).total_seconds()

    def key(self) -> tuple[str, str]:
        return (self.signature, self.digest)


class ForeignTrade(ValueError):
    """A well-formed TradeEvent of another mint (not ours, not a gap)."""


def _quote_fields(fields: Mapping[str, Any]) -> tuple[str | None, int, int, int]:
    """(quote mint or None for SOL, amount, virtual and real quote reserves)."""
    quote = str(fields["quote_mint"])
    if quote in SOL_QUOTE_MINTS:
        return (
            None,
            int(fields["sol_amount"]),
            int(fields["virtual_sol_reserves"]),
            int(fields["real_sol_reserves"]),
        )
    return (
        quote,
        int(fields["quote_amount"]),
        int(fields["virtual_quote_reserves"]),
        int(fields["real_quote_reserves"]),
    )


def _reserves(fields: Mapping[str, Any]) -> tuple[Reserves, Reserves]:
    _, sol, virtual_quote, _ = _quote_fields(fields)
    tokens = int(fields["token_amount"])
    post = Reserves(virtual_quote, int(fields["virtual_token_reserves"]))
    if fields["is_buy"]:
        pre = Reserves(post.virtual_sol - sol, post.virtual_token + tokens)
    else:
        pre = Reserves(post.virtual_sol + sol, post.virtual_token - tokens)
    return pre, post


def decode_trade(
    event: tx.RawEvent,
    *,
    signature: str,
    slot: int,
    received_at: datetime,
    mint: str | None = None,
) -> StreamTrade:
    """A pump.fun TradeEvent payload with the full pinned layout (LayoutError
    otherwise). With `mint`, an event of another mint raises `ForeignTrade`
    before any of its amounts is judged (its quote may be another token)."""
    if event.program_id != PUMP_FUN_PROGRAM or event.payload[:8] != TRADE_DISCRIMINATOR:
        raise LayoutError("not a pump.fun TradeEvent")
    fields = decode_struct(PUMP_TRADE, event.payload[8:])
    if mint is not None and str(fields["mint"]) != mint:
        raise ForeignTrade(str(fields["mint"]))
    quote_mint, quote_amount, _, real_quote = _quote_fields(fields)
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
        sol_amount=quote_amount,
        token_amount=int(fields["token_amount"]),
        pre=pre,
        post=post,
        real_sol_reserves=real_quote,
        real_token_reserves=int(fields["real_token_reserves"]),
        fee_bps=int(fields["fee_basis_points"]),
        fee=int(fields["fee"]),
        creator_fee_bps=int(fields["creator_fee_basis_points"]),
        creator_fee=int(fields["creator_fee"]),
        mayhem=bool(fields["mayhem_mode"]),
        ix_name=str(fields["ix_name"]),
        event_time=datetime.fromtimestamp(int(fields["timestamp"]), UTC),
        received_at=received_at,
        quote_mint=quote_mint,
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
                mint=mint,
            )
        except ForeignTrade:
            foreign += 1
            continue
        except (LayoutError, ValueError, KeyError):
            gaps.append(Gap.DECODE_FAILED)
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
    # Receipt order: a trade whose pre-state is not the previously *received*
    # trade's post-state (what RH_SOLANA_STREAM_PROBE_01 counted as a break).
    receipt_order_breaks: int = 0
    # Receipt slot lower than an earlier receipt's (a late notification).
    slot_regressions: int = 0
    # How the causal chain admitted each trade.
    admissions: Counter[str] = field(default_factory=Counter)
    # Seconds a trade waited for its predecessor (reordered trades only).
    reorder_waits: list[float] = field(default_factory=list)
    checkpoints_matched_live: int = 0
    virtual_resets: int = 0  # chained trades whose virtual SOL reserve was reset
    # Notification gaps a later chained trade proved harmless (`NOTICE_GAPS`).
    gaps_closed_by_chain: int = 0

    def credits(self, connections: int = 1) -> int:
        """Helius Standard WebSocket: 2 credits per started 0.1 MB, 1 per connection."""
        return helius_ws_credits(self.bytes) + connections * HELIUS_WS_CONNECTION_CREDITS


def _err_text(value: object) -> str | None:
    if value is None:
        return None
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        text = type(value).__name__
    return text[:ERR_TEXT_LIMIT]


def instructions_in(logs: Sequence[str]) -> list[str]:
    """The `Program log: Instruction: X` names (any program), bounded."""
    names: list[str] = []
    for line in logs:
        if line.startswith(INSTRUCTION_PREFIX):
            names.append(line[len(INSTRUCTION_PREFIX) :][:INSTRUCTION_NAME_LIMIT])
            if len(names) >= INSTRUCTIONS_KEPT:
                break
    return names


def trade_record(trade: StreamTrade) -> dict[str, Any]:
    """Every decoded field of one trade (public chain data), for the journal."""
    return {
        "signature": trade.signature,
        "slot": trade.slot,
        "index": trade.index,
        "digest": trade.digest,
        "seq": trade.seq,
        "side": trade.side.value,
        "trader": trade.trader,
        "ix": trade.ix_name[:INSTRUCTION_NAME_LIMIT],
        "mayhem": trade.mayhem,
        "sol": trade.sol_amount,
        "tokens": trade.token_amount,
        "pre": [trade.pre.virtual_sol, trade.pre.virtual_token],
        "post": [trade.post.virtual_sol, trade.post.virtual_token],
        "real_pre": list(trade.real_pre),
        "real_post": [trade.real_sol_reserves, trade.real_token_reserves],
        "fee_bps": trade.fee_bps,
        "fee": trade.fee,
        "creator_fee_bps": trade.creator_fee_bps,
        "creator_fee": trade.creator_fee,
        "event_time": trade.event_time.isoformat(),
        "received_at": trade.received_at.isoformat(),
        **({} if trade.quote_mint is None else {"quote_mint": trade.quote_mint}),
    }


class CurveTradeStream:
    """One followed bonding curve: decoded, de-duplicated, causally chained trades.

    Trades are chained by their reserves, never by arrival: a trade joins the
    chain when its pre-state equals the chain head's post-state exactly (and
    its slot is not earlier than the head's). A trade whose predecessor has
    not arrived yet waits, but only within the hold (`hold_seconds` after its
    receipt, or until the curve's notifications reach a slot `hold_slots`
    past its own). At the hold's end it starts a new section after a
    `CHAIN_BREAK`. Nothing is reordered on any other ground; two waiting trades
    that start at the same state are an `ORDER_AMBIGUOUS` gap.

    Every received logs and account notification is kept, as received, in
    `journal` (public chain data only), so a surprising aggregate can be
    analysed after the run.
    """

    def __init__(
        self,
        *,
        mint: str,
        curve: str,
        enabled: bool = ENABLED_BY_DEFAULT,
        hold_seconds: float = REORDER_HOLD_SECONDS,
        hold_slots: int = REORDER_HOLD_SLOTS,
        journal_limit: int = JOURNAL_LIMIT,
    ) -> None:
        if not enabled:
            raise StreamDisabled("the curve trade stream is disabled by default")
        if not is_bonding_curve_of(curve, mint):
            raise ValueError("curve is not the pump.fun bonding curve of mint")
        if hold_seconds < 0 or hold_slots < 0:
            raise ValueError("the reorder hold is not negative")
        self.mint, self.curve = mint, curve
        self.hold_seconds, self.hold_slots = hold_seconds, hold_slots
        self.journal_limit = journal_limit
        self.trades: list[StreamTrade] = []  # chain order (admitted)
        self.received: list[StreamTrade] = []  # receipt order (decoded, not duplicate)
        self.journal: list[dict[str, Any]] = []
        self.journal_dropped = 0
        self.metrics = StreamMetrics()
        self.anchored = False
        self.anchor_source: str | None = None
        self.sections: list[dict[str, Any]] = []
        self.breaks: list[dict[str, Any]] = []
        # Notification gaps (`NOTICE_GAPS`) and whether the chain closed them.
        self.notice_gaps: list[dict[str, Any]] = []
        self.admitted_at: dict[tuple[str, str], datetime] = {}
        self._gapped = False
        self._seen: set[tuple[str, str]] = set()
        self._head: Reserves | None = None  # the virtual state a quote prices on
        self._link: Link | None = None  # what the next trade must start from
        self._head_trade: StreamTrade | None = None
        self._pending: list[StreamTrade] = []
        self._by_pre: dict[Link, StreamTrade] = {}
        self._by_post: dict[Link, StreamTrade] = {}
        self._last_received: StreamTrade | None = None
        self._last_slot: int | None = None
        self._max_slot = 0
        self._now: datetime | None = None
        self._posts: set[Link] = set()
        self._states: list[tuple[int, Reserves]] = []
        self._state_links: list[Link] = []
        self._anchor: Link | None = None
        self._anchor_slot: int | None = None
        self._seq = 0

    # -- state ------------------------------------------------------------------------

    @property
    def coverage(self) -> Coverage:
        if self._gapped:
            return Coverage.GAPPED  # never undone: a gap is not inactivity
        if self._pending:
            return Coverage.PENDING  # a trade waits for its predecessor: not proven
        return Coverage.CONTINUOUS if self.trades else Coverage.NO_TRADE_YET

    @property
    def pending(self) -> tuple[StreamTrade, ...]:
        return tuple(self._pending)

    @property
    def last_state(self) -> Reserves | None:
        return self._head

    @property
    def current_section(self) -> dict[str, Any] | None:
        return self.sections[-1] if self.sections else None

    def _gap(self, gap: Gap) -> None:
        self.metrics.gaps[gap.value] += 1
        self._gapped = True

    def section_gaps(self) -> int:
        """Gaps inside the current section that no chained trade closed: a
        reader must treat the section as not proven while this is not zero."""
        section = self.current_section
        if section is None:
            return 0
        return (
            sum(self.metrics.gaps.values())
            - int(section["gaps_at_open"])
            - int(section.get("gaps_closed", 0))
        )

    def _notice(self, gaps: Sequence[Gap], slot: int, signature: str, seq: int) -> None:
        kinds = [gap.value for gap in gaps if gap.value in NOTICE_GAPS]
        if not kinds:
            return
        section = self.current_section
        self.notice_gaps.append(
            {
                "seq": seq,
                "slot": slot,
                "signature": signature,
                "kinds": kinds,
                "section": None if section is None else section["index"],
                "status": "OPEN",
                "closed_by": None,
            }
        )
        self._close_notice_gaps()

    def _close_notice_gaps(self) -> None:
        """A notification gap at slot S hides at most its own transaction's
        events. The current section is one unbroken reserve chain; when it
        holds a trade from a slot before S and one from a slot after S, every
        state between them chained, so that transaction left this curve's
        state unchanged: the gap is closed (`CLOSED_BY_CHAIN`). Same slot is
        never enough (the order within a slot is not known)."""
        section = self.current_section
        if section is None or not section["trades"]:
            return
        first, last = section.get("first_slot"), section.get("last_slot")
        if first is None or last is None:
            return
        for gap in self.notice_gaps:
            if gap["status"] != "OPEN" or gap["section"] != section["index"]:
                continue
            if int(first) < int(gap["slot"]) < int(last):
                gap["status"], gap["closed_by"] = "CLOSED_BY_CHAIN", section["last_signature"]
                section["gaps_closed"] = int(section.get("gaps_closed", 0)) + len(gap["kinds"])
                self.metrics.gaps_closed_by_chain += len(gap["kinds"])

    def _next_seq(self, seq: int | None) -> int:
        self._seq = self._seq + 1 if seq is None else seq
        return self._seq

    def _clock(self, now: datetime, slot: int | None = None) -> None:
        self._now = now if self._now is None else max(self._now, now)
        if slot is not None:
            self._max_slot = max(self._max_slot, slot)

    def _record(self, entry: dict[str, Any]) -> None:
        if len(self.journal) < self.journal_limit:
            self.journal.append(entry)
        else:
            self.journal_dropped += 1

    # -- input ------------------------------------------------------------------------

    def frame(self, size_bytes: int) -> None:
        """Every received frame counts, parsed or not (billed by volume)."""
        self.metrics.messages += 1
        self.metrics.bytes += max(0, size_bytes)

    def accept(
        self, result: Mapping[str, Any], received_at: datetime, *, seq: int | None = None
    ) -> list[StreamTrade]:
        """One `logsNotification` result; returns this mint's new (decoded,
        not duplicate) trades in receipt order. They join the chain (`trades`)
        when their predecessor is known, or as a new section at the hold's end."""
        order = self._next_seq(seq)
        entry: dict[str, Any] = {
            "seq": order,
            "kind": "logs",
            "received_at": received_at.isoformat(),
            "raw": result,
        }
        try:
            envelope = tx.from_logs_notification(result, received_at=received_at, is_fixture=False)
        except tx.PayloadError:
            self._gap(Gap.NOTIFICATION_MALFORMED)
            entry["status"] = "NOTIFICATION_MALFORMED"
            self._record(entry)
            return []
        # What was overdue before this notification arrived expires first: a
        # predecessor arriving after the hold never rescues its successor.
        self._clock(received_at)
        self._drain()
        self._clock(received_at, envelope.slot)
        self.metrics.notifications += 1
        value = result.get("value")
        entry.update(
            slot=envelope.slot,
            signature=envelope.signature,
            err=_err_text(value.get("err") if isinstance(value, Mapping) else None),
            instructions=instructions_in(envelope.logs or ()),
            log_lines=len(envelope.logs or ()),
        )
        if envelope.failed:
            self.metrics.failed += 1
            entry["status"] = "FAILED"
            self._record(entry)
            self._drain()
            return []
        if self._last_slot is not None and envelope.slot < self._last_slot:
            self.metrics.slot_regressions += 1  # a late notification; the chain decides
        self._last_slot = max(envelope.slot, self._last_slot or 0)
        trades, gaps, foreign = trades_in(envelope, mint=self.mint)
        self.metrics.foreign_events += foreign
        for gap in gaps:
            self._gap(gap)
        self._notice(gaps, envelope.slot, envelope.signature, order)
        if not trades and not gaps:
            self.metrics.without_trade += 1
        fresh: list[StreamTrade] = []
        duplicates = 0
        for decoded in trades:
            trade = replace(decoded, seq=order)
            if trade.key() in self._seen:
                self.metrics.duplicates += 1
                duplicates += 1
                continue
            self._seen.add(trade.key())
            self._unanchor_if_earlier(trade)
            previous = self._last_received
            if previous is not None and trade.link_pre != previous.link_post:
                self.metrics.receipt_order_breaks += 1
            self._last_received = trade
            self.received.append(trade)
            self.metrics.trades += 1
            self.metrics.latencies.append(trade.latency_seconds)
            self._pending.append(trade)
            fresh.append(trade)
        entry.update(
            status="GAP"
            if gaps
            else "TRADE"
            if trades
            else "FOREIGN_ONLY"
            if foreign
            else "NO_TRADE",
            flags=[gap.value for gap in gaps],
            foreign=foreign,
            duplicates=duplicates,
            trades=[trade_record(trade) for trade in fresh],
        )
        self._record(entry)
        self._drain()
        return fresh

    def observe_account(
        self,
        data_base64: str,
        slot: int,
        received_at: datetime | None = None,
        *,
        seq: int | None = None,
        lamports: int | None = None,
    ) -> Reserves | None:
        """An `accountSubscribe` state of the curve (base64). Kept for the
        cross-check; None if it does not decode. Before the first trade it
        anchors the chain."""
        order = self._next_seq(seq)
        entry: dict[str, Any] = {
            "seq": order,
            "kind": "account",
            "received_at": None if received_at is None else received_at.isoformat(),
            "slot": slot,
            "lamports": lamports,
            "data": data_base64[:ACCOUNT_DATA_LIMIT],
        }
        if received_at is not None:
            self._clock(received_at)
            self._drain()
            self._clock(received_at, slot)
        else:
            self._max_slot = max(self._max_slot, slot)
        try:
            facts = decode_bonding_curve(base64.b64decode(data_base64, validate=True))
        except (AccountLayoutError, binascii.Error, ValueError):
            self._gap(Gap.DECODE_FAILED)
            entry["status"] = "DECODE_FAILED"
            self._record(entry)
            return None
        state = Reserves(facts.virtual_quote_reserves, facts.virtual_token_reserves)
        link = link_of(
            state,
            facts.real_quote_reserves,
            facts.real_token_reserves,
            mayhem=facts.is_mayhem_mode,
        )
        entry.update(
            status="DECODED",
            state=[state.virtual_sol, state.virtual_token],
            real=[facts.real_quote_reserves, facts.real_token_reserves],
            complete=facts.complete,
            mayhem=facts.is_mayhem_mode,
        )
        self._record(entry)
        self.metrics.account_states += 1
        self._states.append((slot, state))
        self._state_links.append(link)
        if self._link is None and not self.received:
            self.anchor(state, source="ACCOUNT_STATE", slot=slot, link=link)
        elif link == self._link and not self._pending:
            self.metrics.checkpoints_matched_live += 1
            section = self.current_section
            if section is not None:
                section["verified_through_slot"] = max(
                    slot, int(section.get("verified_through_slot") or 0)
                )
        self._drain()
        return state

    def anchor(self, state: Reserves, *, source: str, link: Link, slot: int | None = None) -> bool:
        """A known curve state before any trade (an account state, or a
        creation transaction read): the first trade must start from it."""
        if self._link is not None or self.trades:
            return False
        self._head, self._link, self._anchor, self._anchor_slot = state, link, link, slot
        self.anchored, self.anchor_source = True, source
        self.sections.append(self._section(opened_by=f"ANCHOR_{source}", slot=slot, anchored=True))
        self._drain()
        return True

    def _unanchor_if_earlier(self, trade: StreamTrade) -> None:
        """An account state is the curve's state at the *end* of its slot: a
        trade of that slot (or an earlier one) received after it happened
        before it, so the state cannot be that trade's predecessor. The anchor
        is withdrawn (kept as a checkpoint) instead of breaking the chain."""
        if (
            self.anchor_source == "ACCOUNT_STATE"
            and not self.trades
            and self._anchor_slot is not None
            and trade.slot <= self._anchor_slot
        ):
            self._head, self._link, self._anchor_slot = None, None, None
            self.anchored, self.anchor_source = False, None
            if self.sections and self.sections[-1]["trades"] == 0:
                self.sections.pop()
            self.metrics.admissions["ANCHOR_WITHDRAWN"] += 1

    def tick(self, now: datetime, slot: int | None = None) -> None:
        """Time (and slot) seen on the connection: waiting trades may expire."""
        self._clock(now, slot)
        self._drain()

    # -- the causal chain -------------------------------------------------------------

    def _section(self, *, opened_by: str, slot: int | None, anchored: bool) -> dict[str, Any]:
        return {
            "index": len(self.sections),
            "opened_by": opened_by,
            "anchored": anchored,
            "first_slot": slot,
            "last_slot": slot,
            "trades": 0,
            "first_signature": None,
            "last_signature": None,
            "first_event_time": None,
            "last_event_time": None,
            "first_received_at": None,
            "last_received_at": None,
            "last_admitted_at": None,
            "verified_through_slot": None,
            "closed_by": None,
            # Every gap counted before this section opened (its own break
            # included): a later count means a gap inside the section, which
            # a reader must treat as not proven (the stream paper pilot does).
            "gaps_at_open": sum(self.metrics.gaps.values()),
            # Gaps of this section a later chained trade closed (`NOTICE_GAPS`).
            "gaps_closed": 0,
        }

    def _expired(self, trade: StreamTrade) -> bool:
        assert self._now is not None
        waited = (self._now - trade.received_at).total_seconds()
        return waited >= self.hold_seconds or self._max_slot - trade.slot > self.hold_slots

    def _admit(self, trade: StreamTrade, how: Admission) -> None:
        now = self._now or trade.received_at
        self._pending.remove(trade)
        if self._head is not None and trade.pre.virtual_sol != self._head.virtual_sol:
            # Chained by the link, the virtual SOL reserve was reset (Mayhem).
            self.metrics.virtual_resets += 1
        self._head, self._link, self._head_trade = trade.post, trade.link_post, trade
        self.trades.append(trade)
        self._posts.add(trade.link_post)
        self._by_pre.setdefault(trade.link_pre, trade)
        self._by_post.setdefault(trade.link_post, trade)
        self.admitted_at[trade.key()] = now
        self.metrics.admissions[how.value] += 1
        if how in (Admission.REORDERED_SAME_SLOT, Admission.REORDERED_LATE):
            self.metrics.reorder_waits.append(round((now - trade.received_at).total_seconds(), 3))
        section = self.sections[-1]
        if section["trades"] == 0:
            section.update(
                first_slot=trade.slot,
                first_signature=trade.signature,
                first_event_time=trade.event_time.isoformat(),
                first_received_at=trade.received_at.isoformat(),
            )
        section.update(
            trades=section["trades"] + 1,
            last_slot=trade.slot,
            last_signature=trade.signature,
            last_event_time=trade.event_time.isoformat(),
            last_received_at=max(
                str(section["last_received_at"] or ""), trade.received_at.isoformat()
            ),
            last_admitted_at=now.isoformat(),
        )
        self._close_notice_gaps()

    def _how(self, trade: StreamTrade) -> Admission:
        """In order, or reordered: a later-received trade had to come first."""
        head = self._head_trade
        if head is None or head.seq <= trade.seq:
            return Admission.IN_ORDER
        if head.slot == trade.slot:
            return Admission.REORDERED_SAME_SLOT
        return Admission.REORDERED_LATE

    def _root(self) -> StreamTrade:
        """The waiting trade no other waiting trade leads to; earliest slot, then receipt."""
        posts = {trade.link_post for trade in self._pending}
        roots = [trade for trade in self._pending if trade.link_pre not in posts]
        return min(roots or self._pending, key=lambda t: (t.slot, t.seq, t.index))

    def _late(self, trade: StreamTrade) -> bool:
        """An expired trade that belongs *before* the chain's head: it arrived
        past the hold. Kept apart (`LATE_DELIVERY`), never spliced in."""
        successor = self._by_pre.get(trade.link_post)
        predecessor = self._by_post.get(trade.link_pre)
        if successor is None and (predecessor is None or predecessor is self._head_trade):
            return False
        self._pending.remove(trade)
        self._gap(Gap.LATE_DELIVERY)
        filled = next(
            (
                item
                for item in self.breaks
                if item["before_link"] == trade.link_post.as_list()
                and item["after_link"] == trade.link_pre.as_list()
            ),
            None,
        )
        if filled is not None:
            filled["filled_late_by"] = trade.signature
        self.metrics.admissions["LATE_BEYOND_HOLD"] += 1
        return True

    def _break(self, trade: StreamTrade) -> None:
        previous = self._head_trade
        if self._head is None or self._link is None:
            opened_by = "STREAM_START"
        else:
            opened_by = "CHAIN_BREAK"
            self._gap(Gap.CHAIN_BREAK)
            if previous is not None and previous.slot == trade.slot:
                self.metrics.breaks_same_slot += 1
            if trade.mayhem or (previous is not None and previous.mayhem):
                self.metrics.breaks_mayhem += 1
            self.metrics.breaks_by_ix[trade.ix_name[:40]] += 1
            head = self._head
            real_after = (
                None
                if previous is None
                else [previous.real_sol_reserves, previous.real_token_reserves]
            )
            self.breaks.append(
                {
                    "after_signature": None if previous is None else previous.signature,
                    "after_slot": None if previous is None else previous.slot,
                    "after_post": [head.virtual_sol, head.virtual_token],
                    "after_real_post": real_after,
                    "after_link": self._link.as_list(),
                    "before_link": trade.link_pre.as_list(),
                    "before_signature": trade.signature,
                    "before_slot": trade.slot,
                    "before_seq": trade.seq,
                    "before_pre": [trade.pre.virtual_sol, trade.pre.virtual_token],
                    "before_real_pre": list(trade.real_pre),
                    "delta_virtual": [
                        trade.pre.virtual_sol - head.virtual_sol,
                        trade.pre.virtual_token - head.virtual_token,
                    ],
                    "delta_real": None
                    if real_after is None
                    else [trade.real_pre[0] - real_after[0], trade.real_pre[1] - real_after[1]],
                    "same_slot": previous is not None and previous.slot == trade.slot,
                    "mayhem": trade.mayhem or (previous is not None and previous.mayhem),
                    "ix": trade.ix_name[:INSTRUCTION_NAME_LIMIT],
                    "detected_at": None if self._now is None else self._now.isoformat(),
                }
            )
            if self.sections:
                self.sections[-1]["closed_by"] = "CHAIN_BREAK"
        self.sections.append(self._section(opened_by=opened_by, slot=trade.slot, anchored=False))
        self._head, self._link, self._head_trade = trade.pre, trade.link_pre, None
        self._admit(trade, Admission.SECTION_START)

    def _drain(self, *, flush: bool = False) -> None:
        while self._pending:
            head = self._link
            if head is not None:
                floor = -1 if self._head_trade is None else self._head_trade.slot
                ready = [t for t in self._pending if t.link_pre == head and t.slot >= floor]
                if len(ready) == 1:
                    self._admit(ready[0], self._how(ready[0]))
                    continue
                if len(ready) > 1:
                    # Two trades leave the same state: reserves cannot order them.
                    self._gap(Gap.ORDER_AMBIGUOUS)
                    first = min(ready, key=lambda t: (t.slot, t.seq, t.index))
                    self._admit(first, self._how(first))
                    continue
                contradicting = [t for t in self._pending if t.link_pre == head and t.slot < floor]
                for trade in contradicting:
                    # Its reserves follow the head, its slot precedes it.
                    self._pending.remove(trade)
                    self._gap(Gap.SLOT_REGRESSION)
                if contradicting:
                    continue
            oldest = min(self._pending, key=lambda t: (t.received_at, t.seq))
            if not flush and (self._now is None or not self._expired(oldest)):
                return
            expired = [t for t in self._pending if flush or self._expired(t)]
            if any(self._late(trade) for trade in expired):
                continue
            self._break(self._root())

    def finish(self) -> dict[str, Any]:
        """Close the stream: waiting trades expire, then account states are
        matched against streamed post-trade states (cross-check).

        Only post-trade states (and the anchor) count: a pre-trade state would
        also match the state a missed trade left behind."""
        self._drain(flush=True)
        known = set(self._posts)
        if self._anchor is not None:
            known.add(self._anchor)
        self.metrics.account_states_matched = sum(1 for link in self._state_links if link in known)
        if self.sections and self.sections[-1]["closed_by"] is None:
            self.sections[-1]["closed_by"] = "STREAM_END"
        return self.report()

    def detail(self, limit: int = 600) -> dict[str, Any]:
        """Compact trades (chain order) and account states (public chain data)."""
        return {
            "trades": [trade_record(t) for t in self.trades[:limit]],
            "account_states": [
                {"slot": slot, "state": [state.virtual_sol, state.virtual_token]}
                for slot, state in self._states[:limit]
            ],
        }

    def report(self) -> dict[str, Any]:
        def pct(values: list[float], q: float) -> float | None:
            ordered = sorted(values)
            if not ordered:
                return None
            return ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1) + 0.5))]

        latencies = self.metrics.latencies
        return {
            "rules": RULES,
            "mint": self.mint,
            "curve": self.curve,
            "coverage": self.coverage.value,
            "anchored": self.anchored,
            "anchor_source": self.anchor_source,
            "hold": {"seconds": self.hold_seconds, "slots": self.hold_slots},
            "messages": self.metrics.messages,
            "bytes": self.metrics.bytes,
            "ws_credits_excluding_connection": helius_ws_credits(self.metrics.bytes),
            "notifications": self.metrics.notifications,
            "failed_transactions": self.metrics.failed,
            "without_trade": self.metrics.without_trade,
            "trades": self.metrics.trades,
            "chained": len(self.trades),
            "pending": len(self._pending),
            "buys": sum(1 for t in self.received if t.side is Side.BUY),
            "sells": sum(1 for t in self.received if t.side is Side.SELL),
            "duplicates": self.metrics.duplicates,
            "foreign_events": self.metrics.foreign_events,
            "gaps": dict(self.metrics.gaps),
            "gaps_closed_by_chain": self.metrics.gaps_closed_by_chain,
            "notice_gaps": [dict(gap) for gap in self.notice_gaps],
            "non_sol_quote_trades": sum(1 for t in self.received if t.quote_mint is not None),
            "latency_seconds": {
                "p50": pct(latencies, 0.5),
                "p90": pct(latencies, 0.9),
                "max": pct(latencies, 1.0),
            },
            "account_states": self.metrics.account_states,
            "account_states_matched": self.metrics.account_states_matched,
            "checkpoints_matched_live": self.metrics.checkpoints_matched_live,
            "virtual_resets": self.metrics.virtual_resets,
            "mayhem_trades": sum(1 for t in self.received if t.mayhem),
            "ix_names": dict(Counter(t.ix_name[:40] for t in self.received)),
            "receipt_order_breaks": self.metrics.receipt_order_breaks,
            "slot_regressions": self.metrics.slot_regressions,
            "admissions": dict(self.metrics.admissions),
            "reorder_wait_seconds": {
                "p50": pct(self.metrics.reorder_waits, 0.5),
                "max": pct(self.metrics.reorder_waits, 1.0),
            },
            "chain_breaks": {
                "same_slot": self.metrics.breaks_same_slot,
                "mayhem": self.metrics.breaks_mayhem,
                "by_ix": dict(self.metrics.breaks_by_ix),
            },
            "breaks": list(self.breaks),
            "sections": [dict(section) for section in self.sections],
            "journal_entries": len(self.journal),
            "journal_dropped": self.journal_dropped,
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


def curve_lamport_delta(answer: Mapping[str, Any], curve: str) -> int | None:
    """The curve account's lamport change in a `getTransaction` answer
    (json encoding: static keys, then loaded writable, then readonly); None
    when the curve is not among the keys or the balances are not readable."""
    transaction, meta = answer.get("transaction"), answer.get("meta")
    if not isinstance(transaction, Mapping) or not isinstance(meta, Mapping):
        return None
    message = transaction.get("message")
    keys = message.get("accountKeys") if isinstance(message, Mapping) else None
    loaded = meta.get("loadedAddresses") or {}
    if not isinstance(keys, list) or not isinstance(loaded, Mapping):
        return None
    every = [*keys, *(loaded.get("writable") or []), *(loaded.get("readonly") or [])]
    pre, post = meta.get("preBalances"), meta.get("postBalances")
    if curve not in every or not isinstance(pre, list) or not isinstance(post, list):
        return None
    index = every.index(curve)
    if index >= len(pre) or index >= len(post):
        return None
    before, after = pre[index], post[index]
    if not isinstance(before, int) or not isinstance(after, int):
        return None
    return after - before


def compare_with_transaction(
    streamed: list[StreamTrade],
    answer: Mapping[str, Any],
    *,
    mint: str,
    curve: str | None = None,
) -> dict[str, Any]:
    """Streamed trades of one signature against the full `getTransaction`
    answer: both carriers decoded there, the log copy must equal the self-CPI
    copy, and each must equal what the stream delivered. With `curve`, the
    curve account's lamport change is set beside the trades' SOL amounts
    (buys in, sales out): the real movement, read independently of the event
    (a diagnostic; fees the curve account keeps make up the residual)."""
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
    reserve: dict[str, Any] = {}
    if curve is not None:
        delta = curve_lamport_delta(answer, curve)
        expected = sum(
            trade.sol_amount if trade.side is Side.BUY else -trade.sol_amount
            for trade in rpc_trades
        )
        # Diagnostic, not a match: REAL sales leave part of their fees in the
        # curve account (residual = buyback fee + holder rewards, +-1 lamport),
        # outside the virtual reserves the chain checks.
        reserve = {
            "curve_lamport_delta": delta,
            "trades_sol_delta": expected,
            "lamport_residual": None if delta is None else delta - expected,
        }
    return {
        **reserve,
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


def curve_quote(
    *,
    state: Reserves,
    real_sol: int,
    real_token: int,
    fee_bps: int,
    creator_fee_bps: int,
    side: Side,
    amount: int,
    haircut_bps: int = QUOTE_HAIRCUT_BPS,
) -> tuple[int, int, str]:
    """`(minimum_out, expected_out, unit)` on one standard curve state: the
    arithmetic `indicative_quote` applies, shared with `quote_backtest`.

    BUY: `amount` = lamports spent in all (curve input plus both fees);
    `expected_out` = raw tokens the constant product gives for the largest
    curve input those lamports cover, less the one lamport the real buys
    showed. SELL: `amount` = raw tokens sold; `expected_out` = lamports after
    both fees (rounded up, as observed)."""
    if amount <= 0:
        raise QuoteRefused("AMOUNT_NOT_POSITIVE")
    if not 0 <= haircut_bps < BPS:
        raise QuoteRefused("HAIRCUT_INVALID")
    vs, vt = state.virtual_sol, state.virtual_token
    if side is Side.BUY:
        curve_in = amount * BPS // (BPS + fee_bps + creator_fee_bps)
        while curve_in > 0 and (
            curve_in
            + _ceil_div(curve_in * fee_bps, BPS)
            + _ceil_div(curve_in * creator_fee_bps, BPS)
            > amount
        ):
            curve_in -= 1
        margin = curve_in - 1  # one lamport: the rounding the real buys showed
        if margin <= 0:
            raise QuoteRefused("AMOUNT_TOO_SMALL")
        expected = vt * margin // (vs + margin)
        if expected > real_token:
            raise QuoteRefused("EXCEEDS_REAL_TOKEN_RESERVES")
        return expected * (BPS - haircut_bps) // BPS, expected, "RAW_TOKEN"
    gross = vs * amount // (vt + amount)
    if gross > real_sol:
        raise QuoteRefused("EXCEEDS_REAL_SOL_RESERVES")
    net = max(
        0,
        gross - _ceil_div(gross * fee_bps, BPS) - _ceil_div(gross * creator_fee_bps, BPS),
    )
    return net * (BPS - haircut_bps) // BPS, net, "LAMPORT"


def fee_tier(trades: Sequence[StreamTrade]) -> StreamTrade | None:
    """The newest trade that paid the curve's fees: the tier a paper trade
    would pay. A fee-free trade (RH_SOLANA_STREAM_PROBE_02: one account,
    fee 0 bps, made 79 % of the trades on both Mayhem curves) says nothing
    about it."""
    return next((t for t in reversed(trades) if t.fee_bps or t.creator_fee_bps), None)


def indicative_quote(
    stream: CurveTradeStream,
    *,
    side: Side,
    amount: int,
    now: datetime,
    haircut_bps: int = QUOTE_HAIRCUT_BPS,
    max_state_age_seconds: int = QUOTE_MAX_STATE_AGE_SECONDS,
) -> dict[str, Any]:
    """A conservative paper estimate on the newest chained state (never executable).

    BUY: `amount` = lamports the buyer spends in all (curve input plus the
    curve's fees); returns the fewest tokens expected. SELL: `amount` = raw
    tokens sold; returns the fewest lamports expected after the curve's fees.
    The state must be fresh by both clocks: its receipt and the program
    clock's second the trade itself carries.
    """
    if amount <= 0:
        raise QuoteRefused("AMOUNT_NOT_POSITIVE")
    if not 0 <= haircut_bps < BPS:
        raise QuoteRefused("HAIRCUT_INVALID")
    if not stream.trades:
        raise QuoteRefused("FEES_UNKNOWN_NO_TRADE_OBSERVED")
    # v2: the newest state must sit in a proven section (no waiting trade, no
    # gap inside it that the chain did not close). A gap before the section
    # does not touch it: every TradeEvent reports the curve's state after it.
    if stream.pending:
        raise QuoteRefused(f"STREAM_{Coverage.PENDING.value}")
    if stream.section_gaps():
        raise QuoteRefused("STREAM_GAP_IN_SECTION")
    newest = stream.trades[-1]
    if newest.mayhem or any(trade.mayhem for trade in stream.received):
        raise QuoteRefused("MAYHEM_NOT_MODELLED_RESERVE_ADJUSTMENT")
    if any(trade.quote_mint is not None for trade in stream.received):
        raise QuoteRefused("NON_SOL_QUOTE_NOT_MODELLED")
    age = (now - newest.received_at).total_seconds()
    event_age = (now - newest.event_time).total_seconds()
    if age > max_state_age_seconds or age < 0 or event_age > max_state_age_seconds:
        raise QuoteRefused("STATE_STALE")
    if event_age < -EVENT_CLOCK_TOLERANCE_SECONDS:
        raise QuoteRefused("EVENT_TIME_AHEAD_OF_CLOCK")
    tier = fee_tier(stream.trades)
    if tier is None:
        raise QuoteRefused("FEES_UNKNOWN_NO_FEE_BEARING_TRADE")
    state = stream.last_state
    assert state is not None
    minimum, _, unit = curve_quote(
        state=state,
        real_sol=newest.real_sol_reserves,
        real_token=newest.real_token_reserves,
        fee_bps=tier.fee_bps,
        creator_fee_bps=tier.creator_fee_bps,
        side=side,
        amount=amount,
        haircut_bps=haircut_bps,
    )
    return {
        "rules": QUOTE_RULES,
        "label": "INDICATIVE paper estimate, not an executable quote",
        "executable": False,
        "guaranteed": False,
        "side": side.value,
        "amount_in": str(amount),
        "minimum_out": str(minimum),
        "unit_out": unit,
        "fee_bps_applied": tier.fee_bps + tier.creator_fee_bps,
        "fee_source": f"TradeEvent {tier.signature}",
        "haircut_bps": haircut_bps,
        "state_slot": newest.slot,
        "state_age_seconds": round(age, 3),
        "state_event_age_seconds": round(event_age, 3),
        "model": "CONSTANT_PRODUCT_ON_VIRTUAL_RESERVES",
        "curve_variant": "STANDARD",
        "excluded": list(QUOTE_EXCLUDED),
    }


def quote_backtest(trades: Sequence[StreamTrade]) -> dict[str, Any]:
    """The quote's arithmetic against what real trades did (offline check).

    For each chained pair (the previous trade's post-state equals this
    trade's pre-state), the quote is computed on that state with the fee
    basis points the *previous* trade carried (what a quote could have known)
    for this trade's own input; the result is compared with what the trade
    actually received. Mayhem trades are grouped apart (`MAYHEM:`).

    The fee tier is the live quote's (`fee_tier` over the earlier trades). A
    trade that paid another tier (a fee-free account) is counted as
    `other_fee_tier` and not compared: a paper trade would not pay its tier."""
    rows: Counter[str] = Counter()
    worst: dict[str, int] = {}
    slack: list[float] = []
    for position, (previous, trade) in enumerate(zip(trades, trades[1:], strict=False)):
        if previous.link_post != trade.link_pre:
            rows["not_chained"] += 1
            continue
        # Mayhem trades are checked apart (the live quote still refuses them).
        mode = "MAYHEM:" if trade.mayhem or previous.mayhem else ""
        group = f"{mode}{trade.side.value}:{trade.ix_name[:INSTRUCTION_NAME_LIMIT]}"
        tier = fee_tier(trades[: position + 1])
        if tier is None:
            rows[f"{group}:no_fee_tier_yet"] += 1
            continue
        if (tier.fee_bps, tier.creator_fee_bps) != (trade.fee_bps, trade.creator_fee_bps):
            rows[f"{group}:other_fee_tier"] += 1
            continue
        if trade.fee != _ceil_div(trade.sol_amount * trade.fee_bps, BPS) or (
            trade.creator_fee != _ceil_div(trade.sol_amount * trade.creator_fee_bps, BPS)
        ):
            rows[f"{group}:fee_not_ceil_of_bps"] += 1
        if trade.side is Side.BUY:
            amount = trade.sol_amount + trade.fee + trade.creator_fee
            actual = trade.token_amount
        else:
            amount = trade.token_amount
            actual = trade.sol_amount - trade.fee - trade.creator_fee
        try:
            minimum, expected, _ = curve_quote(
                state=previous.post,
                real_sol=previous.real_sol_reserves,
                real_token=previous.real_token_reserves,
                fee_bps=tier.fee_bps,
                creator_fee_bps=tier.creator_fee_bps,
                side=trade.side,
                amount=amount,
            )
        except QuoteRefused as refused:
            rows[f"{group}:refused:{refused.code}"] += 1
            continue
        rows[f"{group}:n"] += 1
        diff = expected - actual
        worst[group] = max(worst.get(group, 0), abs(diff))
        rows[f"{group}:expected_exact" if diff == 0 else f"{group}:expected_off"] += 1
        if minimum <= actual:
            rows[f"{group}:conservative"] += 1
        else:
            rows[f"{group}:minimum_above_actual"] += 1
        if actual > 0:
            slack.append(round((actual - minimum) / actual, 6))
    ordered = sorted(slack)
    return {
        "rules": QUOTE_RULES,
        "label": "OFFLINE backtest of the indicative quote on chained real trades",
        "counts": dict(sorted(rows.items())),
        "max_abs_expected_error": worst,
        "slack_share": {
            "p50": ordered[len(ordered) // 2] if ordered else None,
            "min": ordered[0] if ordered else None,
        },
    }


__all__ = [
    "ENABLED_BY_DEFAULT",
    "NOTICE_GAPS",
    "SOL_QUOTE_MINTS",
    "ForeignTrade",
    "QUOTE_RULES",
    "REORDER_HOLD_SECONDS",
    "REORDER_HOLD_SLOTS",
    "RULES",
    "Admission",
    "Coverage",
    "CurveTradeStream",
    "Gap",
    "Link",
    "QuoteRefused",
    "Reserves",
    "Side",
    "StreamDisabled",
    "StreamTrade",
    "compare_with_transaction",
    "curve_lamport_delta",
    "curve_quote",
    "decode_trade",
    "fee_tier",
    "indicative_quote",
    "instructions_in",
    "link_of",
    "quote_backtest",
    "trade_record",
    "trades_in",
]
