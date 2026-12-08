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
- **Answers**: the request id must come back (the client checks it),
  per-method size caps, a method-specific shape check, a listing that is not
  newest-first-finalized or an account read older than one already seen is
  refused, and the provider's `Date` header must agree with the host clock
  (120 s) — a provider or host clock that cannot be trusted stops the run.
- **Halts**: HTTP 429, 401/403, a redirect, a wrong response id, a clock
  skew or the client's own caps stop the whole run (`ProviderHalt`); nothing
  is retried automatically. Transport failures and 5xx are a wallet's failed
  attempt; their send status is unknown, so their credits stay counted.
- **Secrets**: the API key lives only inside `HeliusEndpoint` (never in argv,
  the environment, logs, reprs, exceptions or tracebacks: transport errors
  are re-raised by type name only, outside the original exception's context).
"""

import email.utils
import json
import os
import re
import stat
from collections.abc import Awaitable, Callable, Mapping, Sequence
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
from src.solana.wallets.analysis import ProviderHalt, ProviderUnavailable, RunStop
from src.solana.wallets.history import MAX_PAGE_SIZE, HistoryError, checked_signature

PROVIDER: Final = "HELIUS_FREE"
ALLOWED_METHODS: Final = frozenset(
    {"getSignaturesForAddress", "getTransaction", "getMultipleAccounts"}
)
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
}
MAX_CLOCK_SKEW_SECONDS: Final = 120.0
# An account read may lag the newest context already seen by this much (slots).
STALE_SLOT_TOLERANCE: Final = 150
CONNECT_READ_TIMEOUT_SECONDS: Final = 10.0  # per read; the whole exchange ≤ 2× this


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

    def redact(self, text: str) -> str:
        return text.replace(self._key, "<redacted>")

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


class GuardedTransport:
    """The only door to the network for this port: one armed attempt at a time,
    to the one endpoint, with an allowed method; answers checked for size and
    the provider's clock. Exceptions leave without the transport's own text."""

    def __init__(
        self,
        inner: HttpPort,
        endpoint: HeliusEndpoint,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_skew_seconds: float = MAX_CLOCK_SKEW_SECONDS,
    ) -> None:
        self._inner, self._endpoint, self._clock = inner, endpoint, clock
        self._max_skew = max_skew_seconds
        self._armed: str | None = None
        self.attempts = 0  # HTTP attempts handed to the inner transport
        self.refused_unbudgeted = 0
        self.last_skew_seconds: float | None = None

    def arm(self, method: str) -> None:
        if method not in ALLOWED_METHODS:
            raise TransportRefused("METHOD_NOT_ALLOWED")
        if self._armed is not None:
            raise UnbudgetedAttempt("an attempt is already armed")
        self._armed = method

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
            sent_method = json.loads(body).get("method")
        except (ValueError, AttributeError):
            raise TransportRefused("BODY_NOT_JSON_RPC") from None
        if sent_method != method:
            raise TransportRefused("METHOD_NOT_THE_RESERVED_ONE")
        self.attempts += 1
        failure: str | None = None
        reply: HttpReply | None = None
        try:
            reply = await self._inner.post(url, body, timeout_seconds=timeout_seconds)
        except Exception as error:  # noqa: BLE001 - re-raised below without its text
            failure = type(error).__name__
        if failure is not None or reply is None:
            # Outside the except block: no context chain carries the URL along.
            raise HttpTransportError(failure or "NO_REPLY")
        if len(reply.body) > RESPONSE_CAPS[method]:
            raise AnswerRefused("RESPONSE_TOO_LARGE")
        self._check_date(reply)
        headers = {k.lower(): v for k, v in reply.headers.items()}
        kept = {"retry-after": headers["retry-after"]} if "retry-after" in headers else {}
        return HttpReply(reply.status, reply.body, kept)

    def _check_date(self, reply: HttpReply) -> None:
        if reply.status in (301, 302, 303, 307, 308):
            return  # refused as a redirect by the port; no clock reading in it
        headers = {k.lower(): v for k, v in reply.headers.items()}
        raw = headers.get("date")
        try:
            stamp = None if raw is None else email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            stamp = None
        if stamp is None or stamp.tzinfo is None:
            raise _fault(ProviderHalt, "PROVIDER_DATE_MISSING", "SENT_ANSWER_REFUSED")
        skew = (stamp - self._clock()).total_seconds()
        self.last_skew_seconds = skew
        if abs(skew) > self._max_skew:
            raise _fault(ProviderHalt, "PROVIDER_CLOCK_SKEW", "SENT_ANSWER_REFUSED")


def pilot_client_limits(max_requests: int, duration_seconds: int) -> BudgetLimits:
    """The client's own caps for one pilot run: no retries, one at a time."""
    return BudgetLimits(
        max_rpc_requests=max_requests,
        max_http_attempts=max_requests,
        max_retries=0,
        max_ws_messages=1,
        max_ws_bytes=1,
        max_reconnects=0,
        max_rpc_per_minute=120,  # Helius Free allows 10/s; the pilot stays far below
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
        window_closed: Callable[[], bool] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.transport = transport
        self.window_closed = window_closed or (lambda: False)
        extra: dict[str, Any] = {} if sleep is None else {"sleep": sleep}
        if monotonic is not None:
            extra["monotonic"] = monotonic
        self.client = RpcClient(
            transport,
            endpoint.url,
            Budget(pilot_client_limits(max_requests, duration_seconds)),
            timeout=CONNECT_READ_TIMEOUT_SECONDS,
            closed=lambda: self.window_closed(),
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

    def arm(self, method: str) -> None:
        self.transport.arm(method)

    def disarm(self) -> None:
        self.transport.disarm()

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

    async def transaction(self, signature: str, *, commitment: str) -> Mapping[str, Any] | None:
        signature = _signature(signature)
        if commitment not in COMMITMENTS:
            raise ValueError("Transactions are read at confirmed or finalized only")
        result = await self._rpc(
            lambda: self.client.get_transaction(signature, commitment=commitment)
        )
        if result is None:
            return None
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

    # -- error mapping -----------------------------------------------------------

    async def _rpc(self, send: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await send()
        except ProviderWindowClosed:
            raise RunStop("TIME_LIMIT") from None  # refused before the attempt: not sent
        except BudgetExhausted as error:
            raise _fault(ProviderHalt, f"RPC_LIMIT:{error.code}", "CLIENT_LIMIT") from None
        except RpcError as error:
            code = error.code
            if error.fatal:
                raise _fault(ProviderHalt, "PROVIDER_AUTH_REFUSED", code) from None
            if code == "HTTP_429":
                raise _fault(ProviderHalt, "PROVIDER_RATE_LIMITED", code) from None
            if code.startswith("HTTP_3"):
                raise _fault(ProviderHalt, "PROVIDER_REDIRECT_REFUSED", code) from None
            if code == "RESPONSE_ID_MISMATCH":
                raise _fault(ProviderHalt, "RESPONSE_ID_MISMATCH", code) from None
            outcome = "SEND_STATUS_UNKNOWN" if code == "TRANSPORT_ERROR" else code
            raise _fault(ProviderUnavailable, code, outcome) from None
        except AnswerRefused as error:
            raise _fault(ProviderUnavailable, error.code, "SENT_ANSWER_REFUSED") from None
        except (UnbudgetedAttempt, TransportRefused) as error:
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
    "HELIUS_HOST",
    "PROVIDER",
    "RESPONSE_CAPS",
    "AnswerRefused",
    "GuardedTransport",
    "HeliusEndpoint",
    "HeliusProviderPort",
    "KeyFileRefused",
    "TransportRefused",
    "UnbudgetedAttempt",
    "load_key",
    "pilot_client_limits",
]
