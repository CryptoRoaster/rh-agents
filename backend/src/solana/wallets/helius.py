"""The live Helius provider port of the wallet analysis: three read methods, nothing else.

Built on the existing bounded JSON-RPC client (`src.solana.live.rpc.RpcClient`);
there is no second RPC stack and no network code here. The real HTTP
transport (`src.solana.live.net.HttpxPort`) is handed in by the pilot
launcher, after its checks; tests and the offline proof hand in a simulated
transport (`wallets.simulated`).

What the port enforces, per request:

- **Allowlist**: `getSignaturesForAddress`, `getTransaction`,
  `getMultipleAccounts`. Every other method is refused before anything is
  built or sent. One provider: HELIUS_FREE. No fallback, no WebSocket, no
  trading endpoint (the endpoint is the one Helius RPC host, HTTPS only).
- **Parameters**: canonical base58 addresses and signatures, bounded page
  sizes, `finalized`/`confirmed` commitment only, at most 100 unique accounts.
- **One reservation, one HTTP attempt**: the budgeted caller arms the port
  with the method it reserved; the transport refuses an attempt that was not
  armed (`UnbudgetedAttempt`) and disarms after one. The client's own retries
  are switched off (`retry=False`): a retry would be a new request, reserved
  again by the caller, and the analysis makes none. So attempts = requests.
- **Status first**: the HTTP status is judged before anything else in the
  answer. Only a 200 is an answer; 401/403, 429, a redirect and every other
  status go to the client's own classification unchanged (a missing `Date`
  never hides an HTTP error). No redirect is followed, nothing is retried.
- **Answers**: the request id must come back (the client checks it),
  per-method size caps, a method-specific shape check, a listing that is not
  newest-first-finalized or an account read older than one already seen is
  refused.
- **Provider clock** (a 200 only): one `Date`, or repeated identical ones,
  within 120 s of the host clock is VERIFIED; a skew beyond stops the run
  (`PROVIDER_CLOCK_SKEW`). A `Date` that does not parse to a zoned time
  stops it (`PROVIDER_DATE_MALFORMED`), so do differing or unparseable
  repeated ones (`PROVIDER_DATE_AMBIGUOUS`). An answer without `Date` leaves
  the provider clock UNKNOWN: accepted only while the run holds an
  independent attestation of the host clock (made by the run process itself
  before it sends anything, and bounded on its monotonic clock to 35 min);
  otherwise it stops the run (`PROVIDER_DATE_MISSING`). An HTTP `Date` is no
  trusted time source; it is a plausibility check on top of the attested host
  clock, never a substitute.
- **Pace** (`wallets.pacing`): at most 8 HTTP attempts in any rolling second,
  120 in any rolling minute, and 0.125 s between two starts, for all three
  methods together. The caller waits before it reserves; the transport
  records each start just before sending and refuses one the pace does not
  admit (`PaceViolation`, not sent). Helius Free documents 10 per second.
- **Halts**: HTTP 429, 401/403, a redirect, a wrong response id, a provider
  clock that cannot be trusted, an unpaced attempt or the client's own caps
  stop the whole run (`ProviderHalt`); nothing is retried automatically, and
  a 429's `Retry-After` never schedules a retry. Transport failures and 5xx
  are a wallet's failed attempt; their send status is unknown, so their
  credits stay counted.
- **Transaction versions**: `getTransaction` declares
  `maxSupportedTransactionVersion: 0` (legacy and version 0, what the decoder
  reads). A newer transaction (e.g. version 1, SIMD-0385) is answered with
  JSON-RPC error -32015: `UnsupportedTransactionVersion`, one transaction set
  aside as a coverage gap, never a provider outage, never asked again with
  another version.
- **Diagnostics**: every attempt leaves a bounded `Exchange` (method, request
  id, HTTP status, answer size, duration, number of `Date` headers and how
  they parsed, provider clock, skew when verified, a safe category and the
  validated header *names*): kept also when the answer is refused. Never a
  header value, URL, body, cookie or the key.
- **Secrets**: the API key lives only inside `HeliusEndpoint` (never in argv,
  the environment, logs, reprs, exceptions or tracebacks: transport errors
  are re-raised by type name only, outside the original exception's context).
"""

import asyncio
import email.utils
import json
import os
import re
import stat
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
from src.solana.live.rpc import (
    HttpPort,
    HttpReply,
    HttpTransportError,
    ProviderWindowClosed,
    RpcClient,
    RpcError,
)
from src.solana.wallets.address import AddressError, canonical
from src.solana.wallets.analysis import (
    UNSUPPORTED_TRANSACTION_VERSION,
    ProviderHalt,
    ProviderUnavailable,
    RunStop,
    UnsupportedTransactionVersion,
    stop_code,
)
from src.solana.wallets.history import MAX_PAGE_SIZE, HistoryError, checked_signature
from src.solana.wallets.pacing import PaceViolation, SendPacer

PROVIDER: Final = "HELIUS_FREE"
ALLOWED_METHODS: Final = frozenset(
    {"getSignaturesForAddress", "getTransaction", "getMultipleAccounts"}
)
# The stream pilot's holder read (PILOT_02) on top: a transport allows it only
# when built with `methods=STREAM_PILOT_METHODS`; the wallet pilots keep three.
STREAM_PILOT_METHODS: Final = ALLOWED_METHODS | {"getTokenLargestAccounts"}
HELIUS_HOST: Final = "mainnet.helius-rpc.com"
KEY_PATTERN: Final = re.compile(r"[A-Za-z0-9-]{16,128}")
MAX_KEY_FILE_BYTES: Final = 512
COMMITMENTS: Final = frozenset({"confirmed", "finalized"})
MAX_ACCOUNTS: Final = 100
# Per-method answer caps (bytes); the client's own cap is the largest of them.
RESPONSE_CAPS: Final = {
    "getSignaturesForAddress": 2 * 1024 * 1024,
    "getTransaction": 1024 * 1024,
    "getMultipleAccounts": 256 * 1024,
    "getTokenLargestAccounts": 64 * 1024,
}
# base64 of one account. Mints, curves and pools stay below 4 KiB, PumpSwap's fee
# configuration does not have to; the whole answer is capped by RESPONSE_CAPS.
MAX_ACCOUNT_DATA_CHARS: Final = 65_536
MAX_CLOCK_SKEW_SECONDS: Final = 120.0
# Header names kept in a diagnostic: lower-case tokens, a bounded number of them.
HEADER_NAME_PATTERN: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
MAX_HEADER_NAMES: Final = 32
MAX_DATE_CHARS: Final = 64
# Date verdicts (`Exchange.date_status`) and provider clock states.
DATE_VALID: Final = "VALID"
DATE_MISSING: Final = "MISSING"
DATE_MALFORMED: Final = "MALFORMED"
DATE_AMBIGUOUS: Final = "AMBIGUOUS"
NOT_CHECKED: Final = "NOT_CHECKED"
CLOCK_VERIFIED: Final = "VERIFIED"
CLOCK_UNKNOWN: Final = "UNKNOWN"
CLOCK_SKEWED: Final = "SKEWED"
CLOCK_UNTRUSTED: Final = "UNTRUSTED"
# An account read may lag the newest context already seen by this much (slots).
STALE_SLOT_TOLERANCE: Final = 150
CONNECT_READ_TIMEOUT_SECONDS: Final = 10.0  # per read; the whole exchange ≤ 2× this
# JSON-RPC: the transaction is newer than the declared maxSupportedTransactionVersion.
RPC_UNSUPPORTED_TRANSACTION_VERSION: Final = "RPC_-32015"


class KeyFileRefused(RuntimeError):
    """The key file is not fit to hold a secret; the message never holds its content."""


class UnbudgetedAttempt(RuntimeError):
    """An HTTP attempt without its own reservation: refused before sending."""


class TransportRefused(RuntimeError):
    """A request the transport guard refuses before sending (endpoint, method)."""


class AnswerRefused(RuntimeError):
    """An answer that arrived but cannot be used (too large, malformed, stale)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class HeliusEndpoint:
    """The Helius RPC URL with its key. Its repr and str never show the key."""

    __slots__ = ("_key",)

    def __init__(self, key: str) -> None:
        if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
            raise KeyFileRefused("KEY_MALFORMED")
        self._key = key

    @property
    def url(self) -> str:
        return f"https://{HELIUS_HOST}/?api-key={self._key}"

    @property
    def ws_url(self) -> str:
        """The Standard WebSocket endpoint (same key): only the stream probe uses it."""
        return f"wss://{HELIUS_HOST}/?api-key={self._key}"

    def redact(self, text: str) -> str:
        return text.replace(self._key, "<redacted>")

    def appears_in(self, text: str) -> bool:
        """Whether the key (any case) is part of `text`: such a text is never kept."""
        return self._key.lower() in text.lower()

    def __repr__(self) -> str:
        return f"HeliusEndpoint(https://{HELIUS_HOST}/?api-key=<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> Any:  # never pickled, copied into a subprocess or a cache
        raise TypeError("A HeliusEndpoint is not serialisable")


def load_key(path: Path) -> HeliusEndpoint:
    """The key from a private file: a regular file (not a link) of this user,
    readable by nobody else, small, one key, in a directory of this user that
    nobody else can write. Opened without following links and checked on the
    open descriptor (no swap between check and read). Nothing about its
    content is ever echoed in an error."""
    if not path.is_absolute():
        raise KeyFileRefused("KEY_FILE_PATH_NOT_ABSOLUTE")
    try:
        parent = os.stat(path.parent)
    except OSError:
        raise KeyFileRefused("KEY_FILE_MISSING") from None
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise KeyFileRefused("KEY_DIRECTORY_NOT_PRIVATE")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOCTTY", 0)
    try:
        descriptor = os.open(path, flags | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise KeyFileRefused("KEY_FILE_MISSING") from None
    except OSError:
        # ELOOP: a link; anything else: not a file this user can read.
        raise KeyFileRefused("KEY_FILE_NOT_A_REGULAR_FILE") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise KeyFileRefused("KEY_FILE_NOT_A_REGULAR_FILE")
        if info.st_uid != os.getuid():
            raise KeyFileRefused("KEY_FILE_NOT_OWNED_BY_THIS_USER")
        if info.st_mode & 0o077:
            raise KeyFileRefused("KEY_FILE_READABLE_BY_OTHERS")
        if info.st_size > MAX_KEY_FILE_BYTES:
            raise KeyFileRefused("KEY_FILE_TOO_LARGE")
        data = os.read(descriptor, MAX_KEY_FILE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_KEY_FILE_BYTES:
        raise KeyFileRefused("KEY_FILE_TOO_LARGE")
    try:
        text = data.decode("ascii").strip()
    except UnicodeDecodeError:
        raise KeyFileRefused("KEY_FILE_UNREADABLE") from None
    return HeliusEndpoint(text)


def _fault(kind: type[Exception], code: str, outcome: str) -> Exception:
    error = kind(code)
    error.outcome = outcome  # type: ignore[attr-defined]
    return error


@dataclass
class Exchange:
    """One HTTP attempt, safe to persist: no header value, URL, body or key."""

    method: str
    request_id: int | None
    http_status: int | None = None
    response_bytes: int | None = None
    elapsed_ms: int | None = None
    date_headers: int = 0
    date_status: str = NOT_CHECKED
    provider_clock: str = NOT_CHECKED
    clock_skew_seconds: float | None = None
    category: str = "IN_FLIGHT"
    header_names: list[str] = field(default_factory=list)
    header_names_dropped: int = 0
    host_clock_attested: bool = False
    # A 429's Retry-After as whole seconds (0..MAX_RETRY_AFTER_SECONDS), when
    # it holds an integer; an HTTP date or anything else is not read.
    retry_after_seconds: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


MAX_RETRY_AFTER_SECONDS: Final = 3_600


def retry_after_seconds(value: str | None) -> int | None:
    """A Retry-After header as whole seconds, capped; None when absent or not an integer."""
    if value is None:
        return None
    text = value.strip()
    if not text.isdigit() or len(text) > 6:
        return None
    return min(int(text), MAX_RETRY_AFTER_SECONDS)


def _status_category(status: int) -> str:
    """The safe category of a non-200 answer (the client raises the matching error)."""
    if status in (401, 403):
        return "PROVIDER_AUTH_REFUSED"
    if status == 429:
        return "PROVIDER_RATE_LIMITED"
    if 300 <= status < 400:
        return "PROVIDER_REDIRECT_REFUSED"
    if 500 <= status < 600:
        return "PROVIDER_SERVER_ERROR"
    return f"HTTP_{status}" if 100 <= status < 600 else "HTTP_STATUS_INVALID"


def evaluate_date(values: Sequence[str]) -> tuple[str, datetime | None]:
    """How the `Date` headers of one answer read: VALID with the instant, or why not.

    Several identical instants are one clock reading; differing ones, or any
    that does not parse, cannot be told apart and are AMBIGUOUS. A single
    value holding two dates (a port that joined repeated headers) is too."""
    if not values:
        return DATE_MISSING, None
    stamps: list[datetime | None] = []
    for raw in values:
        text = raw.strip() if isinstance(raw, str) else ""
        stamp: datetime | None = None
        if 0 < len(text) <= MAX_DATE_CHARS and text.isprintable() and text.count(":") == 2:
            try:
                stamp = email.utils.parsedate_to_datetime(text)
            except Exception:  # noqa: BLE001 - any parse failure is no reading
                stamp = None
            if stamp is not None and (stamp.tzinfo is None or stamp.utcoffset() is None):
                stamp = None  # a time without a zone ("-0000") is no reading
        stamps.append(stamp)
    if len(stamps) == 1:
        joined = values[0].upper().count("GMT") > 1 or values[0].count(":") > 2
        if stamps[0] is None:
            return (DATE_AMBIGUOUS if joined else DATE_MALFORMED), None
        return DATE_VALID, stamps[0]
    if any(item is None for item in stamps):
        return DATE_AMBIGUOUS, None
    instants = {item for item in stamps if item is not None}
    if len(instants) != 1:
        return DATE_AMBIGUOUS, None
    return DATE_VALID, next(iter(instants))


class GuardedTransport:
    """The only door to the network for this port: one armed attempt at a time,
    to the one endpoint, with an allowed method; the HTTP status judged first,
    then the answer checked for size and the provider's clock. Every attempt
    leaves an `Exchange` (`last_exchange`). Exceptions leave without the
    transport's own text."""

    def __init__(
        self,
        inner: HttpPort,
        endpoint: HeliusEndpoint,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_skew_seconds: float = MAX_CLOCK_SKEW_SECONDS,
        host_clock_attested: bool = False,
        attested_until: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        pacer: SendPacer | None = None,
        methods: frozenset[str] = ALLOWED_METHODS,
    ) -> None:
        if not methods <= STREAM_PILOT_METHODS:
            raise TransportRefused("METHOD_NOT_ALLOWED")
        self._methods = methods
        self._inner, self._endpoint, self._clock = inner, endpoint, clock
        # Every attempt's start is recorded here before it is sent; one the
        # pace does not admit is refused (never sent). Always present.
        self.pacer = pacer if pacer is not None else SendPacer(monotonic=monotonic)
        self._max_skew = max_skew_seconds
        # True only when the pilot verified a fresh, independent attestation of
        # the host clock before the run: then (and only then) an answer without
        # a `Date` is accepted, its provider clock recorded as UNKNOWN.
        # `attested_until` (this process's monotonic clock) ends that: past it
        # an answer without `Date` halts the run again, as without attestation.
        self.host_clock_attested = host_clock_attested
        self._attested_until = attested_until
        self._monotonic = monotonic
        self._armed: str | None = None
        self.attempts = 0  # HTTP attempts handed to the inner transport
        self.refused_unbudgeted = 0
        self.last_skew_seconds: float | None = None
        self.last_exchange: Exchange | None = None
        self.provider_clock: dict[str, int] = {}  # per state, over the 200 answers

    def arm(self, method: str) -> None:
        if method not in self._methods:
            raise TransportRefused("METHOD_NOT_ALLOWED")
        if self._armed is not None:
            raise UnbudgetedAttempt("an attempt is already armed")
        self._armed = method
        self.last_exchange = None

    def disarm(self) -> None:
        self._armed = None

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        method, self._armed = self._armed, None  # one attempt per reservation
        if method is None:
            self.refused_unbudgeted += 1
            raise UnbudgetedAttempt("HTTP attempt without a reservation")
        if url != self._endpoint.url:
            raise TransportRefused("ENDPOINT_NOT_ALLOWED")
        try:
            request = json.loads(body)
            sent_method = request.get("method")
        except (ValueError, AttributeError):
            raise TransportRefused("BODY_NOT_JSON_RPC") from None
        if sent_method != method:
            raise TransportRefused("METHOD_NOT_THE_RESERVED_ONE")
        self.pacer.record()  # the start of this attempt; PaceViolation: not sent
        raw_id = request.get("id")
        request_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
        exchange = Exchange(
            method=method, request_id=request_id, host_clock_attested=self.attested_now()
        )
        self.last_exchange = exchange
        self.attempts += 1
        failure: str | None = None
        reply: HttpReply | None = None
        started = self._monotonic()
        try:
            reply = await self._inner.post(url, body, timeout_seconds=timeout_seconds)
        except Exception as error:  # noqa: BLE001 - re-raised below without its text
            failure = type(error).__name__
        exchange.elapsed_ms = max(0, round((self._monotonic() - started) * 1000))
        if failure is not None or reply is None:
            exchange.category = "TRANSPORT_ERROR"
            # Outside the except block: no context chain carries the URL along.
            raise HttpTransportError(failure or "NO_REPLY")
        items = reply.header_items or tuple(reply.headers.items())
        self._describe(reply, items, exchange)
        headers = {k.lower(): v for k, v in reply.headers.items()}
        kept = {"retry-after": headers["retry-after"]} if "retry-after" in headers else {}
        exchange.retry_after_seconds = retry_after_seconds(headers.get("retry-after"))
        if reply.status != 200:
            # The status decides: the client raises auth, rate limit, redirect,
            # server error or any other status as what it is. The provider
            # clock is not judged on an answer that is not one.
            exchange.category = _status_category(reply.status)
            return HttpReply(reply.status, reply.body, kept)
        if len(reply.body) > RESPONSE_CAPS[method]:
            exchange.category = "RESPONSE_TOO_LARGE"
            raise AnswerRefused("RESPONSE_TOO_LARGE")
        self._judge_clock(exchange, items)
        exchange.category = "ANSWERED"
        return HttpReply(reply.status, reply.body, kept)

    def _describe(
        self, reply: HttpReply, items: Sequence[tuple[str, str]], exchange: Exchange
    ) -> None:
        """Status, size, header names (validated, without the key) and the dates' reading."""
        exchange.http_status = reply.status
        exchange.response_bytes = len(reply.body)
        names: set[str] = set()
        dropped = 0
        for name, _ in items:
            low = name.lower() if isinstance(name, str) else ""
            if not HEADER_NAME_PATTERN.fullmatch(low) or self._endpoint.appears_in(low):
                dropped += 1
                continue
            names.add(low)
        kept = sorted(names)
        exchange.header_names = kept[:MAX_HEADER_NAMES]
        exchange.header_names_dropped = dropped + max(0, len(kept) - MAX_HEADER_NAMES)
        dates = [value for name, value in items if isinstance(name, str) and name.lower() == "date"]
        exchange.date_headers = len(dates)
        exchange.date_status, _ = evaluate_date(dates)

    def _judge_clock(self, exchange: Exchange, items: Sequence[tuple[str, str]]) -> None:
        dates = [value for name, value in items if isinstance(name, str) and name.lower() == "date"]
        verdict, stamp = evaluate_date(dates)
        exchange.date_status = verdict
        if verdict == DATE_MISSING:
            exchange.host_clock_attested = self.attested_now()
            if exchange.host_clock_attested:
                self._clock_state(exchange, CLOCK_UNKNOWN)
                return
            self._clock_state(exchange, CLOCK_UNTRUSTED, "PROVIDER_DATE_MISSING")
        if verdict == DATE_MALFORMED:
            self._clock_state(exchange, CLOCK_UNTRUSTED, "PROVIDER_DATE_MALFORMED")
        if verdict == DATE_AMBIGUOUS or stamp is None:
            self._clock_state(exchange, CLOCK_UNTRUSTED, "PROVIDER_DATE_AMBIGUOUS")
        assert stamp is not None
        skew = (stamp - self._clock()).total_seconds()
        self.last_skew_seconds = skew
        exchange.clock_skew_seconds = round(skew, 3)
        if abs(skew) > self._max_skew:
            self._clock_state(exchange, CLOCK_SKEWED, "PROVIDER_CLOCK_SKEW")
        self._clock_state(exchange, CLOCK_VERIFIED)

    def attested_now(self) -> bool:
        """The host clock attestation holds (and has not run out) right now."""
        return self.host_clock_attested and (
            self._attested_until is None or self._monotonic() < self._attested_until
        )

    def _clock_state(self, exchange: Exchange, state: str, halt: str | None = None) -> None:
        exchange.provider_clock = state
        self.provider_clock[state] = self.provider_clock.get(state, 0) + 1
        if halt is not None:
            exchange.category = halt
            raise _fault(ProviderHalt, halt, "SENT_ANSWER_REFUSED")


def pilot_client_limits(max_requests: int, duration_seconds: int) -> BudgetLimits:
    """The client's own caps for one pilot run: no retries, one at a time.

    `max_rpc_per_minute` is a rolling-minute window: on its own it admits a
    whole minute's requests at once (LIVE02 sent 17 and 20 in its first two
    seconds and was answered 429). The per-second pace (8 per rolling second,
    0.125 s apart) is the transport's `SendPacer`, which every attempt passes."""
    return BudgetLimits(
        max_rpc_requests=max_requests,
        max_http_attempts=max_requests,
        max_retries=0,
        max_ws_messages=1,
        max_ws_bytes=1,
        max_reconnects=0,
        max_rpc_per_minute=120,  # a minute's cap only; the per-second pace is the SendPacer
        max_ws_messages_per_minute=1,
        max_concurrency=1,
        max_backfill_signatures=1,
        max_backfill_transactions=0,
        max_enrichments=0,
        max_duration_seconds=duration_seconds,
    )


class HeliusProviderPort:
    """`ProviderPort` over the existing `RpcClient`, guarded as described above."""

    def __init__(
        self,
        transport: GuardedTransport,
        endpoint: HeliusEndpoint,
        *,
        max_requests: int,
        duration_seconds: int,
        window_closed: Callable[[], bool | str | None] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.transport = transport
        # The run's gate: its reason code (STOP_REQUESTED, EXCLUSIVITY_LOST,
        # TIME_LIMIT, ...) when closed, or True for a gate that names none.
        self.window_closed: Callable[[], bool | str | None] = window_closed or (lambda: False)
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep
        extra: dict[str, Any] = {} if sleep is None else {"sleep": sleep}
        if monotonic is not None:
            extra["monotonic"] = monotonic
            if transport.pacer.monotonic is not monotonic:
                # The pace is waited for and recorded on one clock.
                if transport.pacer.starts:
                    raise ValueError("The transport's pace already runs on another clock")
                transport.pacer = SendPacer(transport.pacer.pace, monotonic=monotonic)
        self.client = RpcClient(
            transport,
            endpoint.url,
            Budget(pilot_client_limits(max_requests, duration_seconds)),
            timeout=CONNECT_READ_TIMEOUT_SECONDS,
            closed=self._gate,
            retry=False,
            max_response_bytes=max(RESPONSE_CAPS.values()),
            **extra,
        )
        self._highest_slot = 0

    def __repr__(self) -> str:
        return f"HeliusProviderPort(provider={PROVIDER}, attempts={self.attempts})"

    # -- what BudgetedPort reads -----------------------------------------------

    @property
    def attempts(self) -> int:
        return self.transport.attempts

    @property
    def last_exchange(self) -> dict[str, Any] | None:
        """The bounded diagnostic of the last armed attempt (None: nothing was sent)."""
        exchange = self.transport.last_exchange
        return None if exchange is None else exchange.as_dict()

    def arm(self, method: str) -> None:
        self.transport.arm(method)

    def disarm(self) -> None:
        self.transport.disarm()

    def _gate(self) -> str | None:
        """Why no attempt may start now, if so: the code the run's gate names,
        kept as it is; free text is a stop, never passed on; a bare True (a
        gate that names no reason) is the closed time window, as before."""
        closed = self.window_closed()
        if not closed:
            return None
        if isinstance(closed, str):
            return stop_code(closed, "STOP_REQUESTED")
        return "TIME_LIMIT"

    async def pace(self, gate: Callable[[], str | None]) -> str | None:
        """Wait until the transport's pace admits the next attempt; None then,
        or the gate's reason not to send (asked before each sleep and after)."""
        return await self.transport.pacer.wait(self._sleep, gate)

    # -- the three methods -------------------------------------------------------

    async def signatures(
        self, address: str, *, before: str | None, until: str | None, limit: int
    ) -> object:
        address = _address(address)
        before = None if before is None else _signature(before)
        until = None if until is None else _signature(until)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError("A signature page holds 1..1000 entries")
        result = await self._rpc(
            lambda: self.client.get_signatures_for_address(
                address, before=before, until=until, limit=limit, commitment="finalized"
            )
        )
        if not isinstance(result, list) or len(result) > limit:
            raise _fault(ProviderUnavailable, "LISTING_MALFORMED", "SENT_ANSWER_REFUSED")
        for item in result:
            if not isinstance(item, Mapping):
                raise _fault(ProviderUnavailable, "LISTING_MALFORMED", "SENT_ANSWER_REFUSED")
            status = item.get("confirmationStatus")
            if status is not None and status != "finalized":
                # Asked at `finalized`: anything weaker is a stale or mixed answer.
                raise _fault(ProviderUnavailable, "LISTING_NOT_FINALIZED", "SENT_ANSWER_REFUSED")
        return result

    async def transaction(
        self, signature: str, *, commitment: str, max_supported_version: int = 0
    ) -> Mapping[str, Any] | None:
        """`getTransaction` at `maxSupportedTransactionVersion` 0 (default) or 1
        (asked only by a reader whose decoder verified version 1)."""
        signature = _signature(signature)
        if commitment not in COMMITMENTS:
            raise ValueError("Transactions are read at confirmed or finalized only")
        if isinstance(max_supported_version, bool) or max_supported_version not in (0, 1):
            raise ValueError("maxSupportedTransactionVersion is 0 or 1")
        try:
            result = await self._rpc(
                lambda: self.client.get_transaction(
                    signature, commitment=commitment, max_supported_version=max_supported_version
                )
            )
        except ProviderUnavailable as error:
            if str(error) == RPC_UNSUPPORTED_TRANSACTION_VERSION:
                # Newer than the declared version: this one transaction is a
                # coverage gap. Not retried with another version parameter.
                fault = _fault(
                    UnsupportedTransactionVersion,
                    UNSUPPORTED_TRANSACTION_VERSION,
                    UNSUPPORTED_TRANSACTION_VERSION,
                )
                fault.asked_version = max_supported_version  # type: ignore[attr-defined]
                raise fault from None
            raise
        if result is None:
            return None
        return self._checked_transaction(signature, result)

    async def versioned_transaction(
        self, signature: str, *, commitment: str, max_supported_version: int
    ) -> tuple[str, Any]:
        """The one-time version diagnostic's read (`src.solana.live.version_probe`).

        Unlike `transaction`, a -32015 refusal is an answer here, not a fault:
        the version the node names is the evidence. Returns `("ANSWERED",
        result)`, `("NOT_FOUND", None)` or `("REFUSED", version)` (None: the
        refusal named no version). Every other outcome maps exactly as in
        `transaction` (halts and faults); nothing is retried."""
        signature = _signature(signature)
        if commitment not in COMMITMENTS:
            raise ValueError("Transactions are read at confirmed or finalized only")
        refused: list[int | None] = []

        async def send() -> Any:
            try:
                return await self.client.get_transaction(
                    signature, commitment=commitment, max_supported_version=max_supported_version
                )
            except RpcError as error:
                if error.code == RPC_UNSUPPORTED_TRANSACTION_VERSION:
                    refused.append(error.refused_version)
                    return None
                raise

        result = await self._rpc(send)
        if refused:
            return "REFUSED", refused[0]
        if result is None:
            return "NOT_FOUND", None
        return "ANSWERED", self._checked_transaction(signature, result)

    @staticmethod
    def _checked_transaction(signature: str, result: object) -> Mapping[str, Any]:
        if not isinstance(result, Mapping):
            raise _fault(ProviderUnavailable, "TRANSACTION_MALFORMED", "SENT_ANSWER_REFUSED")
        slot = result.get("slot")
        tx = result.get("transaction")
        meta = result.get("meta")
        if (
            isinstance(slot, bool)
            or not isinstance(slot, int)
            or slot < 0
            or not isinstance(tx, Mapping)
            or not isinstance(meta, Mapping)
        ):
            raise _fault(ProviderUnavailable, "TRANSACTION_MALFORMED", "SENT_ANSWER_REFUSED")
        signatures = tx.get("signatures")
        if not isinstance(signatures, list) or not signatures or signatures[0] != signature:
            raise _fault(
                ProviderUnavailable, "TRANSACTION_FOR_ANOTHER_SIGNATURE", "SENT_ANSWER_REFUSED"
            )
        return result

    async def multiple_accounts(self, addresses: Sequence[str]) -> Sequence[object]:
        wanted = [_address(item) for item in addresses]
        if not 1 <= len(wanted) <= MAX_ACCOUNTS or len(set(wanted)) != len(wanted):
            raise ValueError("getMultipleAccounts takes 1..100 distinct accounts")
        options: dict[str, Any] = {
            "encoding": "base64",
            "commitment": "finalized",
            "dataSlice": {"offset": 0, "length": 0},  # owner and flags only, no data
        }
        if self._highest_slot:
            options["minContextSlot"] = max(0, self._highest_slot - STALE_SLOT_TOLERANCE)
        result = await self._rpc(lambda: self.client.call("getMultipleAccounts", [wanted, options]))
        if not isinstance(result, Mapping):
            raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
        context, value = result.get("context"), result.get("value")
        slot = context.get("slot") if isinstance(context, Mapping) else None
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
        if slot < self._highest_slot - STALE_SLOT_TOLERANCE:
            raise _fault(ProviderUnavailable, "ACCOUNTS_STALE_CONTEXT", "SENT_ANSWER_REFUSED")
        if not isinstance(value, list) or len(value) != len(wanted):
            raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
        accounts: list[object] = []
        for item in value:
            if item is None:
                accounts.append(None)
                continue
            if not isinstance(item, Mapping):
                raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
            owner, executable, lamports = (
                item.get("owner"),
                item.get("executable"),
                item.get("lamports"),
            )
            if (
                not isinstance(owner, str)
                or not isinstance(executable, bool)
                or isinstance(lamports, bool)
                or not isinstance(lamports, int)
                or lamports < 0
            ):
                raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
            accounts.append({"owner": owner, "executable": executable, "lamports": lamports})
        self._highest_slot = max(self._highest_slot, slot)
        return accounts

    async def account_data(self, addresses: Sequence[str]) -> dict[str, Any]:
        """`getMultipleAccounts` with each account's data (base64), `confirmed`:
        the current state of a few mints and curves (the post-launch screen)."""
        wanted = [_address(item) for item in addresses]
        if not 1 <= len(wanted) <= MAX_ACCOUNTS or len(set(wanted)) != len(wanted):
            raise ValueError("getMultipleAccounts takes 1..100 distinct accounts")
        options = {"encoding": "base64", "commitment": "confirmed"}
        result = await self._rpc(lambda: self.client.call("getMultipleAccounts", [wanted, options]))
        if not isinstance(result, Mapping):
            raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
        context, value = result.get("context"), result.get("value")
        slot = context.get("slot") if isinstance(context, Mapping) else None
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
        if not isinstance(value, list) or len(value) != len(wanted):
            raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
        accounts: list[dict[str, Any] | None] = []
        for item in value:
            if item is None:
                accounts.append(None)
                continue
            data = item.get("data") if isinstance(item, Mapping) else None
            owner = item.get("owner") if isinstance(item, Mapping) else None
            lamports = item.get("lamports") if isinstance(item, Mapping) else None
            if (
                not isinstance(owner, str)
                or not isinstance(data, list)
                or len(data) != 2
                or data[1] != "base64"
                or not isinstance(data[0], str)
                or isinstance(lamports, bool)
                or not isinstance(lamports, int)
            ):
                raise _fault(ProviderUnavailable, "ACCOUNTS_MALFORMED", "SENT_ANSWER_REFUSED")
            if len(data[0]) > MAX_ACCOUNT_DATA_CHARS:
                raise _fault(
                    ProviderUnavailable,
                    f"ACCOUNT_TOO_LARGE:{len(accounts)}:{len(data[0])}",
                    "SENT_ANSWER_REFUSED",
                )
            accounts.append({"owner": owner, "lamports": lamports, "data": data[0]})
        self._highest_slot = max(self._highest_slot, slot)
        return {"slot": slot, "accounts": accounts}

    async def token_largest_accounts(self, mint: str) -> dict[str, Any]:
        """`getTokenLargestAccounts` (≤ 20 token accounts, `confirmed`)."""
        wanted = _address(mint)
        result = await self._rpc(
            lambda: self.client.call(
                "getTokenLargestAccounts", [wanted, {"commitment": "confirmed"}]
            )
        )
        if not isinstance(result, Mapping):
            raise _fault(ProviderUnavailable, "HOLDERS_MALFORMED", "SENT_ANSWER_REFUSED")
        context, value = result.get("context"), result.get("value")
        slot = context.get("slot") if isinstance(context, Mapping) else None
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            raise _fault(ProviderUnavailable, "HOLDERS_MALFORMED", "SENT_ANSWER_REFUSED")
        if not isinstance(value, list) or len(value) > 20:
            raise _fault(ProviderUnavailable, "HOLDERS_MALFORMED", "SENT_ANSWER_REFUSED")
        accounts: list[dict[str, str]] = []
        for item in value:
            address = item.get("address") if isinstance(item, Mapping) else None
            amount = item.get("amount") if isinstance(item, Mapping) else None
            if not isinstance(address, str) or not isinstance(amount, str) or not amount.isdigit():
                raise _fault(ProviderUnavailable, "HOLDERS_MALFORMED", "SENT_ANSWER_REFUSED")
            accounts.append({"address": _address(address), "amount": amount})
        return {"slot": slot, "accounts": accounts}

    # -- error mapping -----------------------------------------------------------

    async def _rpc(self, send: Callable[[], Awaitable[Any]]) -> Any:
        # A caller that did not wait for the pace (the budgeted caller does,
        # before it reserves) waits here; the window is asked again after it.
        reason = await self.pace(self._gate)
        if reason is not None:
            raise RunStop(reason)  # nothing sent
        try:
            return await send()
        except ProviderWindowClosed as closed:
            # Refused before the attempt: not sent. The gate's own reason.
            raise RunStop(closed.reason or "TIME_LIMIT") from None
        except BudgetExhausted as error:
            raise _fault(ProviderHalt, f"RPC_LIMIT:{error.code}", "CLIENT_LIMIT") from None
        except RpcError as error:
            code = error.code
            if error.fatal:
                raise _fault(ProviderHalt, "PROVIDER_AUTH_REFUSED", code) from None
            if code == "HTTP_429":
                halt = _fault(ProviderHalt, "PROVIDER_RATE_LIMITED", code)
                # The provider's Retry-After (whole seconds), for the caller's
                # cooldown only: nothing here retries.
                exchange = self.transport.last_exchange
                halt.retry_after_seconds = (  # type: ignore[attr-defined]
                    None if exchange is None else exchange.retry_after_seconds
                )
                raise halt from None
            if code.startswith("HTTP_3"):
                raise _fault(ProviderHalt, "PROVIDER_REDIRECT_REFUSED", code) from None
            if code == "RESPONSE_ID_MISMATCH":
                raise _fault(ProviderHalt, "RESPONSE_ID_MISMATCH", code) from None
            outcome = "SEND_STATUS_UNKNOWN" if code == "TRANSPORT_ERROR" else code
            raise _fault(ProviderUnavailable, code, outcome) from None
        except AnswerRefused as error:
            raise _fault(ProviderUnavailable, error.code, "SENT_ANSWER_REFUSED") from None
        except (UnbudgetedAttempt, TransportRefused, PaceViolation) as error:
            # Refused before sending: a wiring fault, never worked around.
            code = f"TRANSPORT_GUARD:{type(error).__name__}"
            raise _fault(ProviderHalt, code, "NOT_SENT") from None


def _address(value: str) -> str:
    try:
        return canonical(value)
    except AddressError:
        raise ValueError("Not a canonical address") from None


def _signature(value: str) -> str:
    try:
        return checked_signature(value)
    except HistoryError:
        raise ValueError("Not a canonical signature") from None


__all__ = [
    "ALLOWED_METHODS",
    "STREAM_PILOT_METHODS",
    "HELIUS_HOST",
    "PROVIDER",
    "RESPONSE_CAPS",
    "AnswerRefused",
    "Exchange",
    "GuardedTransport",
    "HeliusEndpoint",
    "HeliusProviderPort",
    "KeyFileRefused",
    "TransportRefused",
    "UnbudgetedAttempt",
    "evaluate_date",
    "load_key",
    "pilot_client_limits",
]
