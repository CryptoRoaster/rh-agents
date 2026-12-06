"""The provider budget: hard caps on every request, fail closed.

Every logical RPC request, every HTTP attempt (a retry is an attempt), every
WebSocket message and byte, every reconnect and every retry is counted
against a hard limit. Reaching any limit raises `BudgetExhausted`, marks the
budget exhausted and stops the observer: nothing then waits for a reset,
switches provider or retries past the cap.

Counters persist under a budget key (`solana_budget_ledger`). A restart with
the same key continues from the stored counters, so stopping and starting
cannot reset a cap; a key once exhausted stays exhausted; and the limits a
key was opened with cannot be changed under it.

Rolling per-minute limits are throttles for RPC (the request waits for the
window, never past the run's deadline) and a hard stop for WebSocket
messages (a stream far above plan is stopped, not slowed).
"""

import re
from collections import Counter, deque
from typing import Annotated, Final, NoReturn, Self

from pydantic import Field, model_validator

from src.core.models import Contract

Count = Annotated[int, Field(strict=True, ge=0)]
Positive = Annotated[int, Field(strict=True, gt=0)]
MINUTE: Final = 60.0


class BudgetLimits(Contract):
    max_rpc_requests: Positive = 300
    max_http_attempts: Positive = 400
    max_retries: Count = 40
    max_ws_messages: Positive = 400_000
    max_ws_bytes: Positive = 1_500_000_000
    max_reconnects: Count = 10
    max_rpc_per_minute: Positive = 30
    max_ws_messages_per_minute: Positive = 30_000
    max_concurrency: Annotated[int, Field(strict=True, ge=1, le=8)] = 2
    backoff_base_ms: Positive = 500
    backoff_max_ms: Positive = 30_000
    max_retry_after_seconds: Positive = 60
    max_backfill_signatures: Annotated[int, Field(strict=True, ge=1, le=1000)] = 200
    max_backfill_transactions: Count = 50
    max_enrichments: Count = 50
    max_duration_seconds: Positive = 1_800

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.max_http_attempts < self.max_rpc_requests:
            raise ValueError("Every request needs at least one attempt")
        if self.backoff_max_ms < self.backoff_base_ms:
            raise ValueError("Backoff cap below its base")
        if self.max_backfill_transactions + self.max_enrichments > self.max_rpc_requests:
            raise ValueError("Backfill and enrichment caps exceed the request cap")
        return self


class BudgetCounters(Contract):
    rpc_requests: Count = 0
    http_attempts: Count = 0
    retries: Count = 0
    rate_limited: Count = 0
    ws_connections: Count = 0
    ws_messages: Count = 0
    ws_bytes: Count = 0
    reconnects: Count = 0
    backfill_transactions: Count = 0
    enrichments: Count = 0
    rpc_by_method: dict[str, int] = Field(default_factory=dict)
    provider_errors: dict[str, int] = Field(default_factory=dict)


class BudgetExhausted(RuntimeError):
    """A hard limit was reached: the observer stops, fail closed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Budget:
    """Mutable counters under fixed limits; one instance per observer process."""

    def __init__(
        self,
        limits: BudgetLimits,
        counters: BudgetCounters | None = None,
        *,
        exhausted: str | None = None,
    ) -> None:
        self.limits = limits
        start = counters or BudgetCounters()
        self._values = start.model_dump(exclude={"rpc_by_method", "provider_errors"})
        self._by_method: Counter[str] = Counter(start.rpc_by_method)
        self._errors: Counter[str] = Counter(start.provider_errors)
        self._rpc_window: deque[float] = deque()
        self._ws_window: deque[float] = deque()
        self.exhausted = exhausted

    # -- reading -------------------------------------------------------------

    def counters(self) -> BudgetCounters:
        return BudgetCounters(
            **self._values,
            rpc_by_method=dict(sorted(self._by_method.items())),
            provider_errors=dict(sorted(self._errors.items())),
        )

    def __getitem__(self, name: str) -> int:
        return int(self._values[name])

    # -- enforcement ---------------------------------------------------------

    def _fail(self, code: str) -> NoReturn:
        self.exhausted = self.exhausted or code
        raise BudgetExhausted(self.exhausted)

    def ensure_open(self) -> None:
        if self.exhausted is not None:
            raise BudgetExhausted(self.exhausted)

    def _count(self, name: str, limit: int, code: str, amount: int = 1) -> None:
        self.ensure_open()
        if self._values[name] + amount > limit:
            self._fail(code)
        self._values[name] += amount

    @staticmethod
    def _trim(window: deque[float], now: float) -> None:
        while window and now - window[0] >= MINUTE:
            window.popleft()

    def rpc_wait(self, now: float) -> float:
        """Seconds until the rolling minute admits another RPC request."""
        self._trim(self._rpc_window, now)
        if len(self._rpc_window) < self.limits.max_rpc_per_minute:
            return 0.0
        return max(0.0, MINUTE - (now - self._rpc_window[0]))

    def rpc_request(self, method: str, now: float) -> None:
        self._trim(self._rpc_window, now)
        if len(self._rpc_window) >= self.limits.max_rpc_per_minute:
            self._fail("RPC_RATE_WINDOW_FULL")  # callers wait via rpc_wait first
        self._count("rpc_requests", self.limits.max_rpc_requests, "RPC_REQUESTS_EXHAUSTED")
        self._rpc_window.append(now)
        self._by_method[method] += 1

    def http_attempt(self) -> None:
        self._count("http_attempts", self.limits.max_http_attempts, "HTTP_ATTEMPTS_EXHAUSTED")

    def retry(self, reason: str) -> None:
        self._errors[reason] += 1
        self._count("retries", self.limits.max_retries, "RETRY_BUDGET_EXHAUSTED")

    def rate_limited(self) -> None:
        self._values["rate_limited"] += 1

    def provider_error(self, code: str) -> None:
        self._errors[code] += 1

    def ws_connection(self) -> None:
        self.ensure_open()
        self._values["ws_connections"] += 1

    def reconnect(self) -> None:
        self._count("reconnects", self.limits.max_reconnects, "RECONNECTS_EXHAUSTED")

    def ws_message(self, size: int, now: float) -> None:
        self._count("ws_messages", self.limits.max_ws_messages, "WS_MESSAGES_EXHAUSTED")
        self._count("ws_bytes", self.limits.max_ws_bytes, "WS_BYTES_EXHAUSTED", size)
        self._trim(self._ws_window, now)
        if len(self._ws_window) >= self.limits.max_ws_messages_per_minute:
            self._fail("WS_MESSAGE_RATE_EXCEEDED")
        self._ws_window.append(now)

    def backfill_transaction(self) -> bool:
        """Whether one more backfill fetch is within its cap (no exception)."""
        self.ensure_open()
        if self._values["backfill_transactions"] >= self.limits.max_backfill_transactions:
            return False
        self._values["backfill_transactions"] += 1
        return True

    def enrichment(self) -> bool:
        self.ensure_open()
        if self._values["enrichments"] >= self.limits.max_enrichments:
            return False
        self._values["enrichments"] += 1
        return True

    def backoff_seconds(self, attempt: int) -> float:
        """Deterministic exponential backoff, capped."""
        exponent = min(attempt, 16)
        delay = min(self.limits.backoff_base_ms * 2**exponent, self.limits.backoff_max_ms)
        return float(delay) / 1000

    def retry_after_seconds(self, header: str | None, attempt: int) -> float:
        """A provider's Retry-After, honoured only up to the configured cap."""
        if header is None or not re.fullmatch(r"[0-9]{1,6}", header.strip()):
            return self.backoff_seconds(attempt)  # absent or not delay-seconds
        seconds = int(header.strip())
        if seconds > self.limits.max_retry_after_seconds:
            self._fail("PROVIDER_RETRY_AFTER_TOO_LONG")
        return float(max(seconds, 1))


__all__ = ["Budget", "BudgetCounters", "BudgetExhausted", "BudgetLimits"]
