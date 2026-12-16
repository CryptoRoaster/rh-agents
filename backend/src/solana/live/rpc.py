"""Bounded Solana JSON-RPC over HTTP.

The client speaks through an `HttpPort` (a real one lives in `live.net`; tests
and fixture runs use in-process ports), and every request passes the budget:
one logical request, then one counted HTTP attempt per try. Retries happen
only for transport failures, HTTP 429/5xx and the JSON-RPC errors listed in
`RETRYABLE_RPC_ERRORS`; each retry is counted against the retry budget and
waits a deterministic, capped backoff (or the provider's Retry-After, up to a
cap). Anything else is an `RpcError`; authentication failures are fatal.
There is no provider fallback: one configured endpoint, or none.
"""

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from src.solana.live.budget import Budget

# -32005 node behind, -32004 block not available (transient on a lagging node),
# -32603 internal error.
RETRYABLE_RPC_ERRORS: Final = frozenset({-32005, -32004, -32603})
MAX_RESPONSE_BYTES: Final = 8 * 1024 * 1024
FATAL_HTTP: Final = frozenset({401, 403})
# `strict`: this many 429 or 5xx answers without a 200 between them end the run
# (a provider limit that does not lift is a stop, not a reason to keep retrying
# until the budget ends).
MAX_RATE_LIMITED_STREAK: Final = 10
# JSON-RPC -32015: the transaction's version is newer than the request's
# `maxSupportedTransactionVersion`. A node names the version in the message
# ("Transaction version (1) is not supported by the requesting client. ...").
# Only the parsed integer is kept, never the provider's text; a message that
# does not name it leaves the version UNKNOWN.
UNSUPPORTED_TRANSACTION_VERSION: Final = -32015
_REFUSED_VERSION: Final = re.compile(r"[Tt]ransaction version \((\d{1,3})\)")


class HttpTransportError(Exception):
    """The request did not complete (connect, TLS, timeout, reset)."""


class ProviderWindowClosed(Exception):
    """The approved observation window is over (or the run is stopping): no new
    provider request is sent. Not a provider error; nothing was charged.

    `reason` is the code the `closed` check named (e.g. STOP_REQUESTED), or
    None when it only said "closed"."""

    def __init__(self, *args: object, reason: str | None = None) -> None:
        super().__init__(*args)
        self.reason = reason


class RpcError(Exception):
    def __init__(
        self, code: str, *, fatal: bool = False, refused_version: int | None = None
    ) -> None:
        super().__init__(code)
        self.code = code
        self.fatal = fatal
        # -32015 only: the transaction version the provider named, else None
        # (not stated, or another error).
        self.refused_version = refused_version


def refused_version(error: Any) -> int | None:
    """The version a -32015 answer names in its message, or None (UNKNOWN)."""
    if not isinstance(error, dict):
        return None
    message = error.get("message")
    if not isinstance(message, str):
        return None
    found = _REFUSED_VERSION.search(message[:512])
    return None if found is None else int(found.group(1))


@dataclass(frozen=True)
class HttpReply:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)
    # Every header line as received (name, value), repeated names kept apart.
    # `headers` joins repeated names into one value; a port that can tell them
    # apart fills this too, so a doubled header is not mistaken for one value.
    header_items: tuple[tuple[str, str], ...] = ()


class HttpPort(Protocol):
    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply: ...


class RpcClient:
    def __init__(
        self,
        port: HttpPort,
        url: str,
        budget: Budget,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timeout: float = 15.0,
        charge: Callable[[str], Awaitable[None]] | None = None,
        closed: Callable[[], bool | str | None] | None = None,
        retry: bool = True,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_attempts_per_second: int | None = None,
        strict: bool = False,
        stop_on_rate_limited: bool = False,
    ) -> None:
        # `charge` (optional) spends the provider's day/month/run credits for
        # one HTTP attempt of `method` before it is sent, and raises
        # `BudgetExhausted` instead when they are used up.
        self._port, self._url, self.budget = port, url, budget
        self._charge = charge
        # `closed()` is true once the approved window ended or the run stops:
        # checked before admission and before every attempt (retries included).
        # A caller may return its reason code instead of True; it is kept on
        # the `ProviderWindowClosed` it raises.
        self._closed = closed or (lambda: False)
        # `retry=False`: one HTTP attempt per request. A failure that would be
        # retried is raised as `RpcError` instead (the caller decides; nothing
        # is sent again behind its back).
        self._retry = retry
        if not 0 < max_response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError("A response cap is positive and within the transport's cap")
        self._max_response_bytes = max_response_bytes
        # `max_attempts_per_second` (optional): no rolling second ever holds
        # more HTTP attempts than this, retries included (the per-minute
        # admission window counts logical requests only, and lets a burst
        # through at the start of a minute).
        if max_attempts_per_second is not None and max_attempts_per_second < 1:
            raise ValueError("At least one attempt per second")
        self._per_second = max_attempts_per_second
        self._sent: deque[float] = deque()
        self._pacing = asyncio.Lock()
        # `strict` (an approved live run): every answer other than 200, 429 or
        # 5xx is fatal (a 402, 413 or other refusal ends the run), and so is a
        # run of `MAX_RATE_LIMITED_STREAK` 429s.
        self._strict = strict
        # `stop_on_rate_limited`: the first 429 is fatal, never retried (an
        # approval that says a rate limit ends the run, not a retry series).
        self._stop_on_429 = stop_on_rate_limited
        self._rate_limited_streak = 0
        self.refused_after_close = 0
        self.in_flight = 0
        self._monotonic, self._sleep, self._timeout = monotonic, sleep, timeout
        self._semaphore = asyncio.Semaphore(budget.limits.max_concurrency)
        self._admission = asyncio.Lock()
        self._next_id = 0

    async def call(self, method: str, params: Sequence[Any]) -> Any:
        # Admission is serialised: concurrent callers (backfill, finality,
        # enrichment) wait for the rolling minute one after another, so none of
        # them ever finds the window full after waiting for it.
        self._refuse_if_closed()
        async with self._admission:
            self._refuse_if_closed()
            self.budget.ensure_open()
            while (wait := self.budget.rpc_wait(self._monotonic())) > 0:
                await self._sleep(wait)
            self.budget.rpc_request(method, self._monotonic())
        self._next_id += 1
        request_id = self._next_id
        body = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": list(params)},
            separators=(",", ":"),
        ).encode()
        async with self._semaphore:
            attempt = 0
            while True:
                await self._admit_attempt(method)
                # Nothing is awaited between the admission and the send.
                self.in_flight += 1
                try:
                    delay, reason = await self._attempt(body, request_id, attempt)
                finally:
                    self.in_flight -= 1
                if reason is None:
                    return delay  # the result, on success
                if not self._retry:
                    self.budget.provider_error(reason)
                    raise RpcError(reason)
                self.budget.retry(reason)
                await self._sleep(float(delay))
                attempt += 1

    async def _admit_attempt(self, method: str) -> None:
        """Window open, attempt counted, budget charged; with a per-second cap,
        also a free slot in the rolling second, taken at the moment of sending."""
        if self._per_second is None:
            await self._check_and_charge(method)
            return
        # Held through the charge, so the slot's time is the send time: no
        # rolling second ever holds more sends, however long the ledger takes.
        async with self._pacing:
            while True:
                now = self._monotonic()
                while self._sent and now - self._sent[0] >= 1.0:
                    self._sent.popleft()
                if len(self._sent) < self._per_second:
                    break
                self._refuse_if_closed()  # never wait out a closed window
                # At least 1 ms: a remainder of ~1e-16 s would not move a clock.
                await self._sleep(max(0.001, 1.0 - (now - self._sent[0])))
            await self._check_and_charge(method)
            self._sent.append(self._monotonic())

    async def _check_and_charge(self, method: str) -> None:
        self._refuse_if_closed()
        self.budget.http_attempt()
        if self._charge is not None:
            await self._charge(method)
            # The charge awaited the ledger: the window may have closed.
            self._refuse_if_closed()

    def _refuse_if_closed(self) -> None:
        if closed := self._closed():
            self.refused_after_close += 1
            reason = closed if isinstance(closed, str) else None
            raise ProviderWindowClosed("provider window closed", reason=reason)

    async def _attempt(self, body: bytes, request_id: int, attempt: int) -> tuple[Any, str | None]:
        """(result, None) on success, (delay, reason) for a retry; raises otherwise."""
        try:
            # The port's timeout is per read; this one bounds the whole exchange.
            async with asyncio.timeout(self._timeout * 2):
                reply = await self._port.post(self._url, body, timeout_seconds=self._timeout)
        except (HttpTransportError, TimeoutError, OSError):
            return self.budget.backoff_seconds(attempt), "TRANSPORT_ERROR"
        if reply.status == 429 or 500 <= reply.status < 600:
            self._rate_limited_streak += 1
            if self._strict and self._rate_limited_streak >= MAX_RATE_LIMITED_STREAK:
                self.budget.provider_error(f"HTTP_{reply.status}_PERSISTENT")
                raise RpcError(f"HTTP_{reply.status}_PERSISTENT", fatal=True)
        else:
            self._rate_limited_streak = 0
        if reply.status == 429:
            self.budget.rate_limited()
            if self._stop_on_429:
                self.budget.provider_error("HTTP_429")
                raise RpcError("HTTP_429", fatal=True)
            retry_after = {k.lower(): v for k, v in reply.headers.items()}.get("retry-after")
            return self.budget.retry_after_seconds(retry_after, attempt), "HTTP_429"
        if 500 <= reply.status < 600:
            return self.budget.backoff_seconds(attempt), f"HTTP_{reply.status}"
        if reply.status != 200:
            self.budget.provider_error(f"HTTP_{reply.status}")
            raise RpcError(f"HTTP_{reply.status}", fatal=self._strict or reply.status in FATAL_HTTP)
        if len(reply.body) > self._max_response_bytes:
            self.budget.provider_error("RESPONSE_TOO_LARGE")
            raise RpcError("RESPONSE_TOO_LARGE")
        try:
            message = json.loads(reply.body)
        except ValueError:
            self.budget.provider_error("RESPONSE_NOT_JSON")
            raise RpcError("RESPONSE_NOT_JSON") from None
        if not isinstance(message, dict) or message.get("id") != request_id:
            self.budget.provider_error("RESPONSE_ID_MISMATCH")
            raise RpcError("RESPONSE_ID_MISMATCH")
        error = message.get("error")
        if error is not None:
            raw = error.get("code") if isinstance(error, dict) else None
            # Only a plain integer is echoed into counters and the cockpit.
            valid = isinstance(raw, int) and not isinstance(raw, bool) and -(2**31) <= raw < 2**31
            code = raw if valid else "MALFORMED"
            if code in RETRYABLE_RPC_ERRORS:
                return self.budget.backoff_seconds(attempt), f"RPC_{code}"
            self.budget.provider_error(f"RPC_{code}")
            raise RpcError(
                f"RPC_{code}",
                refused_version=refused_version(error)
                if code == UNSUPPORTED_TRANSACTION_VERSION
                else None,
            )
        if "result" not in message:
            self.budget.provider_error("RESPONSE_WITHOUT_RESULT")
            raise RpcError("RESPONSE_WITHOUT_RESULT")
        return message["result"], None

    # -- the methods this stage uses ---------------------------------------------

    async def get_transaction(
        self, signature: str, *, commitment: str, max_supported_version: int = 0
    ) -> Any:
        """`getTransaction` (json). `max_supported_version` is the highest
        transaction version the caller can decode: 0 (legacy and v0, every
        path that existed before) or 1 (SIMD-0385 transactions, only where the
        decoder was verified for them). A newer transaction is refused by the
        node with -32015 (`RpcError.refused_version`)."""
        if isinstance(max_supported_version, bool) or max_supported_version not in (0, 1):
            raise ValueError("maxSupportedTransactionVersion is 0 or 1")
        return await self.call(
            "getTransaction",
            [
                signature,
                {
                    "encoding": "json",
                    "commitment": commitment,
                    "maxSupportedTransactionVersion": max_supported_version,
                },
            ],
        )

    async def get_signatures_for_address(
        self,
        address: str,
        *,
        until: str | None,
        limit: int,
        commitment: str,
        before: str | None = None,
    ) -> Any:
        options: dict[str, Any] = {"limit": limit, "commitment": commitment}
        if before is not None:
            options["before"] = before
        if until is not None:
            options["until"] = until
        return await self.call("getSignaturesForAddress", [address, options])

    async def get_signature_statuses(self, signatures: Sequence[str]) -> Any:
        if not 0 < len(signatures) <= 256:
            raise ValueError("getSignatureStatuses takes 1..256 signatures")
        return await self.call(
            "getSignatureStatuses", [list(signatures), {"searchTransactionHistory": False}]
        )

    async def get_multiple_accounts(self, addresses: Sequence[str], *, commitment: str) -> Any:
        if not 0 < len(addresses) <= 100:
            raise ValueError("getMultipleAccounts takes 1..100 accounts")
        return await self.call(
            "getMultipleAccounts",
            [list(addresses), {"encoding": "base64", "commitment": commitment}],
        )

    async def get_token_largest_accounts(self, mint: str, *, commitment: str) -> Any:
        return await self.call("getTokenLargestAccounts", [mint, {"commitment": commitment}])


__all__ = [
    "RETRYABLE_RPC_ERRORS",
    "UNSUPPORTED_TRANSACTION_VERSION",
    "HttpPort",
    "HttpReply",
    "HttpTransportError",
    "ProviderWindowClosed",
    "RpcClient",
    "RpcError",
    "refused_version",
]
