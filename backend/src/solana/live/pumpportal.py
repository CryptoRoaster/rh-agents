"""PumpPortal discovery: the two free subscriptions, one connection, nothing else.

PumpPortal (https://pumpportal.fun/data-api/real-time/) streams pump.fun
token creations (`subscribeNewToken`) and migrations (`subscribeMigration`)
over one WebSocket. Its documentation states, read on 2026-12-06:

- "There is no charge for data received from the subscribeNewToken and
  subscribeMigration methods." Trade subscriptions are metered and need an
  API key with a funded wallet: they are **never sent** — the only messages
  this client can produce are the two free subscriptions
  (`ALLOWED_METHODS`), and the URL must not carry an API key.
- "PLEASE ONLY USE ONE WEBSOCKET CONNECTION AT A TIME"; clients that open many
  connections may be banned for an hour. One connection, reconnects bounded
  and backed off, every reconnect counted.
- Data is at the `processed` commitment.
- No event schema is documented. The fields read below are the ones the
  stream is known to carry; each is optional, validated, and anything absent
  stays UNKNOWN. A message the parser does not understand is counted, never
  guessed at.

What PumpPortal says is a **provider claim**, not on-chain evidence. Claims
are stored apart (`solana_provider_claims`), launches created from them are
flagged `PROVIDER_CLAIM_PUMPPORTAL`, and their numbers (`vSolInBondingCurve`,
`marketCapSol`, …) are kept as the provider's decimal text, never turned into
raw on-chain amounts. Verification is selective enrichment's job (signature
status, bonding-curve and mint accounts read from the chain).

Completeness is not claimed: there is no sequence number, so a gap while the
socket was down (or a message the provider never sent) cannot be detected
from the stream itself. Disconnected intervals are recorded as discovery gaps.
"""

import asyncio
import hashlib
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Final
from urllib.parse import urlsplit

from src.solana.accounts import is_bonding_curve_of
from src.solana.address import Base58Error, b58decode
from src.solana.live.budget import Budget
from src.solana.live.diagnostics import (
    DiagnosticSampler,
    Finding,
    Observation,
    SchemaTracker,
    schema_observations,
)
from src.solana.live.ws import WsClosed, WsHandshakeRefused, WsPort, WsState

PROVIDER: Final = "PUMPPORTAL"
PUMPPORTAL_URL: Final = "wss://pumpportal.fun/api/data"
ALLOWED_METHODS: Final = frozenset({"subscribeNewToken", "subscribeMigration"})
# Named so that a test can prove they are refused; not exhaustive by design:
# anything outside ALLOWED_METHODS is refused.
PAID_METHODS: Final = frozenset({"subscribeTokenTrade", "subscribeAccountTrade"})
STATED_COMMITMENT: Final = "processed"
PUMP_POOL: Final = "pump"
MAX_LABEL: Final = 512
MAX_FRAME_BYTES: Final = 64 * 1024
# A provider number is kept as exact decimal text; beyond these bounds it is
# not a plausible reserve, amount or market cap and is dropped (a hostile
# `1e50000000` would otherwise expand into a 50-million-character string).
MAX_NUMBER_EXPONENT: Final = 30
MAX_NUMBER_DIGITS: Final = 40
POLL_SECONDS: Final = 0.5


class ForbiddenSubscription(ValueError):
    """Only the two free PumpPortal subscriptions may ever be sent."""


class ClaimKind(StrEnum):
    NEW_TOKEN = "NEW_TOKEN"
    MIGRATION = "MIGRATION"


def subscription_message(method: str) -> str:
    if method not in ALLOWED_METHODS:
        raise ForbiddenSubscription(method)
    return json.dumps({"method": method}, separators=(",", ":"))


FREE_FRAMES: Final = frozenset(subscription_message(method) for method in ALLOWED_METHODS)


def checked_url(url: str) -> str:
    """The PumpPortal data URL, refused if it carries a key or points elsewhere."""
    parts = urlsplit(url)
    if parts.scheme != "wss" or parts.hostname != "pumpportal.fun" or parts.path != "/api/data":
        raise ValueError("PumpPortal URL must be wss://pumpportal.fun/api/data")
    if parts.query or parts.fragment or parts.username or parts.password:
        # An API key links a wallet that metered methods charge; none is sent.
        raise ValueError("PumpPortal URL must not carry an API key, query or credentials")
    return url


@dataclass(frozen=True)
class Claim:
    kind: ClaimKind
    signature: str
    mint: str
    curve_account: str | None
    pool: str | None
    received_at: datetime
    payload_sha256: str
    facts: dict[str, Any]
    flags: tuple[str, ...]


@dataclass
class ParseOutcome:
    claim: Claim | None = None
    event: str | None = None  # what to count when there is no claim
    # How the message deviates from the fields the parser knows (counted, never facts).
    schema: tuple[Observation, ...] = ()


def _address(value: Any, *, size: int = 32) -> str | None:
    if not isinstance(value, str) or not 32 <= len(value) <= 88:
        return None
    try:
        return value if len(b58decode(value)) == size else None
    except (Base58Error, ValueError):
        return None


def _storable(text: str) -> bool:
    """Text PostgreSQL can store (TEXT and JSONB): no NUL or other control
    characters and no lone surrogates."""
    return not any(
        ord(char) < 0x20 or 0x7F <= ord(char) < 0xA0 or 0xD800 <= ord(char) <= 0xDFFF
        for char in text
    )


def _label(value: Any, flags: list[str], name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_LABEL or not _storable(value):
        flags.append(f"{name.upper()}_INVALID")
        return None
    return value


def _number(value: Any, flags: list[str], name: str) -> str | None:
    """A provider-stated number as exact decimal text (never a float), bounded."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        flags.append(f"{name.upper()}_INVALID")
        return None
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        flags.append(f"{name.upper()}_INVALID")
        return None
    if (
        not number.is_finite()
        or number.is_signed()  # reserves, amounts and caps are never negative
        or abs(number.adjusted()) > MAX_NUMBER_EXPONENT
        or len(number.as_tuple().digits) > MAX_NUMBER_DIGITS
    ):
        flags.append(f"{name.upper()}_OUT_OF_RANGE")
        return None
    return format(number, "f")


def parse_message(text: str | bytes, received_at: datetime) -> ParseOutcome:
    raw = text.encode() if isinstance(text, str) else text
    try:
        message = json.loads(raw, parse_float=Decimal, parse_int=int)
    except (ValueError, RecursionError, ArithmeticError):
        # ArithmeticError: Decimal refuses exponents beyond its range
        # (decimal.InvalidOperation) while the JSON is being parsed.
        return ParseOutcome(event="frame_not_json")
    if not isinstance(message, dict):
        return ParseOutcome(event="frame_not_object")
    if "txType" not in message:
        if "errors" in message or "error" in message:
            return ParseOutcome(event="provider_error_message")
        if "message" in message:
            return ParseOutcome(event="acknowledgement")
        return ParseOutcome(event="unknown_message")
    tx_type = message.get("txType")
    schema = schema_observations(message)
    if tx_type == "create":
        kind = ClaimKind.NEW_TOKEN
    elif tx_type == "migrate":
        kind = ClaimKind.MIGRATION
    else:
        # Trades only come from the metered subscriptions, which are never sent.
        # A fixed counter key: provider text never becomes a key.
        return ParseOutcome(event="unexpected_tx_type", schema=schema)
    signature = _address(message.get("signature"), size=64)
    mint = _address(message.get("mint"))
    if signature is None or mint is None:
        return ParseOutcome(event="claim_without_signature_or_mint", schema=schema)
    pool = message.get("pool")
    flags: list[str] = ["PROVIDER_CLAIM_PUMPPORTAL", "PROCESSED_COMMITMENT_STATED"]
    if pool is None:
        flags.append("POOL_UNSTATED")
    elif not isinstance(pool, str) or len(pool) > 40 or not _storable(pool):
        return ParseOutcome(event="pool_invalid", schema=schema)
    elif kind == ClaimKind.NEW_TOKEN and pool != PUMP_POOL:
        return ParseOutcome(event="foreign_pool", schema=schema)
    curve = _address(message.get("bondingCurveKey"))
    if kind == ClaimKind.NEW_TOKEN and curve is None:
        return ParseOutcome(event="new_token_without_bonding_curve", schema=schema)
    if curve is not None and not is_bonding_curve_of(curve, mint):
        # The stated curve is not the pump.fun curve of the stated mint: the
        # claim would link one token's curve to another's mint. Never relaxed.
        if kind == ClaimKind.NEW_TOKEN:
            return ParseOutcome(event="curve_not_derived_from_mint", schema=schema)
        flags.append("CURVE_NOT_DERIVED_FROM_MINT")
        curve = None
    facts: dict[str, Any] = {
        "name": _label(message.get("name"), flags, "name"),
        "symbol": _label(message.get("symbol"), flags, "symbol"),
        "uri": _label(message.get("uri"), flags, "uri"),
        "creator": _address(message.get("traderPublicKey")),
        "initial_buy_tokens": _number(message.get("initialBuy"), flags, "initial_buy"),
        "sol_amount": _number(message.get("solAmount"), flags, "sol_amount"),
        "v_tokens_in_bonding_curve": _number(
            message.get("vTokensInBondingCurve"), flags, "v_tokens_in_bonding_curve"
        ),
        "v_sol_in_bonding_curve": _number(
            message.get("vSolInBondingCurve"), flags, "v_sol_in_bonding_curve"
        ),
        "market_cap_sol": _number(message.get("marketCapSol"), flags, "market_cap_sol"),
        "units": "provider-stated UI units (tokens / SOL), not raw on-chain amounts",
    }
    return ParseOutcome(
        claim=Claim(
            kind=kind,
            signature=signature,
            mint=mint,
            curve_account=curve,
            pool=pool if isinstance(pool, str) else None,
            received_at=received_at,
            payload_sha256=hashlib.sha256(raw).hexdigest(),
            facts=facts,
            flags=tuple(dict.fromkeys(flags)),
        ),
        schema=schema,
    )


OnClaim = Callable[[Claim], Awaitable[None]]
OnFrame = Callable[[int], Awaitable[None]]
OnGap = Callable[[datetime, datetime, str], Awaitable[None]]


@dataclass
class Gap:
    started_at: datetime
    ended_at: datetime
    reason: str


@dataclass
class SubscriberStats:
    events: Counter[str] = field(default_factory=Counter)
    gaps: list[Gap] = field(default_factory=list)


class GuardedConnection:
    """The subscriber's view of the socket: every outgoing frame is checked.

    The allowlist is enforced where text leaves the process, not only where
    it is composed: a frame that is not exactly one of the two free
    subscriptions raises `ForbiddenSubscription` and is never sent.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def send(self, text: str) -> None:
        # Exact text: only the frames `subscription_message` builds for the
        # two free methods (no extra keys, no duplicate keys, no lookalikes).
        if text not in FREE_FRAMES:
            raise ForbiddenSubscription(text[:80] if isinstance(text, str) else "non-text")
        await self._inner.send(text)

    async def recv(self) -> str | bytes:
        return await self._inner.recv()  # type: ignore[no-any-return]

    async def close(self) -> None:
        await self._inner.close()


# Handshake answers that end a run at once (no reconnect): rate limited,
# unauthorised, forbidden. Any redirect (3xx) likewise: it is never followed.
FATAL_HANDSHAKE_STATUSES: Final = frozenset({401, 403, 429})


class PumpPortalStop(Exception):
    """The discovery stream ends the run: `reason` is the run's stop reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def handshake_stop(error: WsHandshakeRefused) -> PumpPortalStop | None:
    if error.redirect:
        return PumpPortalStop(f"PROVIDER_FATAL:PUMPPORTAL_REDIRECT_{error.status}")
    if error.status in FATAL_HANDSHAKE_STATUSES:
        return PumpPortalStop(f"PROVIDER_FATAL:PUMPPORTAL_HTTP_{error.status}")
    return None


class PumpPortalSubscriber:
    """One connection, the two free subscriptions, bounded reconnects.

    `start_attempts`, when set: until the first protocol-conformant event (a
    parsed claim; PumpPortal documents no subscription acknowledgement, so an
    acknowledgement is not taken as proof) at most that many consecutive
    connections are made; then the run stops (`START_CONNECTION_FAILED`)
    instead of spending its reconnects on a stream that never started.
    """

    def __init__(
        self,
        port: WsPort,
        url: str,
        budget: Budget,
        *,
        on_frame: OnFrame,
        on_connect: Callable[[bool], Awaitable[None]] | None = None,
        idle_timeout: float = 120.0,
        connect_timeout: float = 15.0,
        min_reconnect_seconds: float = 5.0,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        closed: Callable[[], bool] | None = None,
        start_attempts: int | None = None,
    ) -> None:
        if start_attempts is not None and not 1 <= start_attempts <= 20:
            raise ValueError("start_attempts must be 1..20")
        self._port, self._url, self.budget = port, checked_url(url), budget
        self._start_attempts = start_attempts
        self.started_at: datetime | None = None  # the first protocol-conformant event
        self.failed_starts = 0
        # `closed()`: the approved window is over. No connection, subscription
        # or further receive happens after it; the open socket is closed.
        self._closed = closed or (lambda: False)
        self.connected_at: datetime | None = None
        self.socket_closed_at: datetime | None = None
        self.last_frame_at: datetime | None = None
        self.subscriptions_sent = 0
        # `on_frame` and `on_connect` charge the provider ledger: every frame
        # (count and bytes) and every reconnect, before it is processed/made.
        self._on_frame, self._on_connect = on_frame, on_connect
        self._idle, self._connect_timeout = idle_timeout, connect_timeout
        self._min_reconnect = min_reconnect_seconds
        self._wall, self._monotonic, self._sleep = wall, monotonic, sleep
        self.state = WsState.DISCONNECTED
        self.stats = SubscriberStats()
        self.schema = SchemaTracker()
        self.samples = DiagnosticSampler()
        self._down_since: datetime | None = None

    async def run(self, stop: asyncio.Event, on_claim: OnClaim, on_gap: OnGap) -> None:
        """Subscribe and deliver until `stop`; BudgetExhausted propagates."""
        first, attempt = True, 0
        try:
            while not stop.is_set() and not self._closed():
                if not first:
                    self.budget.reconnect()
                    self.stats.events["reconnect"] += 1
                    # Never faster than `min_reconnect_seconds`: PumpPortal bans
                    # clients that open connections in quick succession.
                    delay = max(self._min_reconnect, self.budget.backoff_seconds(attempt))
                    await self._sleep(delay)
                    if stop.is_set() or self._closed():
                        break
                if self._on_connect is not None:
                    await self._on_connect(not first)
                if self._closed():
                    break  # the window closed while the connection was charged
                first = False
                self.state = WsState.CONNECTING
                try:
                    delivered = await self._session(stop, on_claim, on_gap)
                except WsHandshakeRefused as error:
                    self.stats.events[f"handshake:HTTP_{error.status}"] += 1
                    fatal = handshake_stop(error)
                    if fatal is not None:
                        raise fatal from None
                    delivered = False
                except (WsClosed, TimeoutError, OSError) as error:
                    self.stats.events[f"disconnect:{type(error).__name__}"] += 1
                    delivered = False
                if self.started_at is None and not stop.is_set() and not self._closed():
                    self.failed_starts += 1
                    if (
                        self._start_attempts is not None
                        and self.failed_starts >= self._start_attempts
                    ):
                        self.stats.events["start_connection_failed"] += 1
                        raise PumpPortalStop("START_CONNECTION_FAILED")
                if self._down_since is None:
                    self._down_since = self._wall()  # a gap opens when the line drops
                self.state = WsState.DISCONNECTED
                attempt = 0 if delivered else attempt + 1
        finally:
            # A gap still open at the stop is the run's end, not a gap.
            self.state = WsState.STOPPED

    async def _session(self, stop: asyncio.Event, on_claim: OnClaim, on_gap: OnGap) -> bool:
        self.budget.ws_connection()
        connection = GuardedConnection(
            await self._port.connect(self._url, timeout_seconds=self._connect_timeout)
        )
        self.connected_at = self._wall()
        try:
            for method in sorted(ALLOWED_METHODS):
                if self._closed():
                    return False  # the window closed while connecting: subscribe nothing
                await connection.send(subscription_message(method))
                self.subscriptions_sent += 1
            self.state = WsState.SUBSCRIBED
            self.stats.events["subscribed"] += 1
            if self._down_since is not None:
                now = self._wall()
                gap = Gap(self._down_since, now, "DISCONNECTED")
                self.stats.gaps.append(gap)
                del self.stats.gaps[:-50]
                await on_gap(gap.started_at, gap.ended_at, gap.reason)
                self._down_since = None
            last = self._monotonic()
            delivered = False
            while not stop.is_set() and not self._closed():
                try:
                    frame = await asyncio.wait_for(connection.recv(), POLL_SECONDS)
                except TimeoutError:
                    if self._monotonic() - last > self._idle:
                        self.stats.events["idle_timeout"] += 1
                        return delivered
                    continue
                if self._closed():
                    # Arrived while the window closed: not charged, parsed or claimed.
                    self.stats.events["frame_after_window"] += 1
                    break
                last = self._monotonic()
                self.last_frame_at = self._wall()
                size = len(frame.encode() if isinstance(frame, str) else frame)
                self.budget.ws_message(size, self._monotonic())
                await self._on_frame(size)
                now = self._wall()
                if size > MAX_FRAME_BYTES:
                    self.stats.events["frame_too_large"] += 1
                    self.schema.refused("frame_too_large", now)
                    self.samples.offer("frame_too_large", frame, now)
                    continue
                outcome = parse_message(frame, now)
                for observation in outcome.schema:
                    self.schema.observe(observation, now)
                if outcome.claim is None:
                    event = outcome.event or "unparsed"
                    self.stats.events[event] += 1
                    if event != "acknowledgement":
                        self.schema.refused(event, now)
                        self.samples.offer(event, frame, now)
                    continue
                if any(item.finding != Finding.FIELD_SET for item in outcome.schema):
                    # Accepted, but with fields the parser does not know (or lacks):
                    # a bounded sample, the claim itself is unaffected.
                    self.samples.offer("schema_deviation", frame, now)
                delivered = True
                if self.started_at is None:
                    self.started_at = now
                self.stats.events[f"claim:{outcome.claim.kind.value}"] += 1
                await on_claim(outcome.claim)
            return delivered
        finally:
            try:
                await connection.close()
            except (WsClosed, OSError):
                self.stats.events["close_error"] += 1
            self.socket_closed_at = self._wall()


__all__ = [
    "ALLOWED_METHODS",
    "FATAL_HANDSHAKE_STATUSES",
    "PumpPortalStop",
    "PAID_METHODS",
    "PROVIDER",
    "PUMPPORTAL_URL",
    "STATED_COMMITMENT",
    "Claim",
    "ClaimKind",
    "ForbiddenSubscription",
    "Gap",
    "GuardedConnection",
    "ParseOutcome",
    "PumpPortalSubscriber",
    "checked_url",
    "parse_message",
    "subscription_message",
]
