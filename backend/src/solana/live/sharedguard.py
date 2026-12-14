"""The shared provider ledger and the provider clock for an approved discovery run.

LIVE01–LIVE04 charged only their own database's ledger (`ProviderLedger`):
a fresh database opened a fresh day budget, and the cross-consumer day,
month and consumer caps were checked by hand before the start. From LIVE05
on (`DiscoveryApproval.shared_ledger`) every Helius attempt also passes the
shared budget ledger (`src.solana.providerbudget`), as the wallet pilot and
the cost calibration do:

- **before** the attempt, `SharedBudget.reserve` (consumer `DISCOVERY`, the
  run's approval and claim token, the method's reservation of the versioned
  cost model): the day cap, the month cap, the billing period, the DISCOVERY
  day share and the approval's own request/credit caps, with the ledger's
  clock checks (no time before the watermark, no unvouched jump, no drift
  against this process's monotonic clock). A refusal ends the run
  (`BudgetExhausted`), nothing is sent;
- **after** it, `settle`: only a request proven unsent would give credits
  back, so every attempt that reached the transport is settled as sent;
- every 200 answer's provider clock is judged as in the wallet pilot
  (`wallets.helius.evaluate_date`): a valid `Date` within 120 s of the host
  clock is VERIFIED; a skewed, malformed or ambiguous one ends the run
  (`PROVIDER_FATAL`); a missing one is accepted only while the host clock
  attestation this process made holds (`attested_until`, monotonic), and is
  recorded as provider clock UNKNOWN. LIVE04 met answers without `Date`
  and the cost calibration 01 stopped on its first one: that is why the run
  attests the host clock itself before it starts.

The port wraps the transport below the `RpcClient`, so the run's own
guards (allow-list, per-second pace, credit rate, run budget, window) still
come first and nothing here sends anything on its own.
"""

import asyncio
import json
import time
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from src.solana.live.budget import BudgetExhausted
from src.solana.live.costs import HELIUS_EXPECTED_CREDITS, HELIUS_RESERVED_CREDITS
from src.solana.live.rpc import HttpPort, HttpReply, ProviderWindowClosed, RpcError
from src.solana.providerbudget.ledger import BudgetRefused, Consumer, SharedBudget
from src.solana.providerbudget.persistence import LedgerUnavailable
from src.solana.wallets.helius import (
    CLOCK_SKEWED,
    CLOCK_UNKNOWN,
    CLOCK_UNTRUSTED,
    CLOCK_VERIFIED,
    DATE_MISSING,
    DATE_VALID,
    MAX_CLOCK_SKEW_SECONDS,
    evaluate_date,
)

SHARED_LEDGER_VERSION: Final = "discovery-shared-ledger-v1"


def expected_credits(method: str) -> int:
    """What the ledger records as expected: the confirmed bill, else the reservation."""
    reserved = HELIUS_RESERVED_CREDITS[method]
    expected, _ = HELIUS_EXPECTED_CREDITS.get(method, (None, None))
    return reserved if expected is None else min(int(expected), reserved)


def _outcome(status: int) -> str:
    if status == 200:
        return "ANSWERED"
    if status in (401, 403):
        return "PROVIDER_AUTH_REFUSED"
    if status == 429:
        return "PROVIDER_RATE_LIMITED"
    if 300 <= status < 400:
        return "PROVIDER_REDIRECT_REFUSED"
    if 500 <= status < 600:
        return "PROVIDER_SERVER_ERROR"
    return f"HTTP_{status}"


class SharedLedgerPort:
    """An `HttpPort` that books every attempt in the shared ledger and judges
    the provider clock of every answer (see the module text)."""

    def __init__(
        self,
        inner: HttpPort,
        budget: SharedBudget,
        *,
        approval_id: str,
        claim: str,
        allowed_methods: frozenset[str],
        attested_until: float | None,
        consumer: Consumer = Consumer.DISCOVERY,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        max_skew_seconds: float = MAX_CLOCK_SKEW_SECONDS,
    ) -> None:
        self._inner, self._budget = inner, budget
        self.approval_id, self._claim, self.consumer = approval_id, claim, consumer
        self._allowed = allowed_methods
        # None: no attestation; then an answer without `Date` ends the run.
        self._attested_until = attested_until
        self._clock, self._monotonic, self._max_skew = clock, monotonic, max_skew_seconds
        self.reserved = 0
        self.requests = 0
        self.settled: Counter[str] = Counter()
        self.settle_failures = 0
        self.refused: str | None = None
        self.halted: str | None = None
        self.provider_clock: Counter[str] = Counter()
        self.date_status: Counter[str] = Counter()
        self.max_abs_skew_seconds: float | None = None
        # The run's window check (set by the run once its observer exists): a
        # window that closed while the ledger was asked sends nothing, and the
        # reservation is released as proven unsent.
        self.closed: Callable[[], bool] = lambda: False
        self.released_after_close = 0

    def attested_now(self) -> bool:
        return self._attested_until is not None and self._monotonic() < self._attested_until

    def stats(self) -> dict[str, Any]:
        return {
            "version": SHARED_LEDGER_VERSION,
            "approval_id": self.approval_id,
            "consumer": self.consumer.value,
            "requests": self.requests,
            "reserved_credits": self.reserved,
            "settled": dict(sorted(self.settled.items())),
            "settle_failures": self.settle_failures,
            "released_after_close": self.released_after_close,
            "refused": self.refused,
            "halted": self.halted,
            "provider_clock": dict(sorted(self.provider_clock.items())),
            "date_status": dict(sorted(self.date_status.items())),
            "max_abs_skew_seconds": self.max_abs_skew_seconds,
            "host_clock_attested_now": self.attested_now(),
        }

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        if self.halted is not None:
            raise RpcError(self.halted, fatal=True)
        try:
            method = json.loads(body).get("method")
        except (ValueError, AttributeError):
            method = None
        if not isinstance(method, str) or method not in self._allowed:
            raise RpcError("UNEXPECTED_METHOD", fatal=True)
        reserved = HELIUS_RESERVED_CREDITS[method]
        try:
            reservation = await self._budget.reserve(
                consumer=self.consumer,
                approval_id=self.approval_id,
                method=method,
                reserved=reserved,
                expected=expected_credits(method),
                claim=self._claim,
            )
        except BudgetRefused as refused:
            self.refused = refused.code
            raise BudgetExhausted(f"SHARED_LEDGER:{refused.code}"[:80]) from None
        except LedgerUnavailable:
            self.refused = "LEDGER_UNAVAILABLE"
            raise BudgetExhausted("SHARED_LEDGER:LEDGER_UNAVAILABLE") from None
        if self.closed():
            try:
                await self._budget.settle(reservation.id, sent=False, outcome="WINDOW_CLOSED")
            except Exception:  # noqa: BLE001 - unsettled stays reserved (counted as spent)
                self.settle_failures += 1
            self.released_after_close += 1
            raise ProviderWindowClosed("provider window closed", reason="WINDOW_CLOSED")
        self.requests += 1
        self.reserved += reserved
        try:
            reply = await self._inner.post(url, body, timeout_seconds=timeout_seconds)
        except BaseException:
            # Not proven unsent: settled as sent (its credits stay spent).
            await self._settle(reservation.id, "TRANSPORT_ERROR")
            raise
        try:
            await self._settle(reservation.id, _outcome(reply.status))
        except asyncio.CancelledError:
            # The caller's exchange timeout fired after the answer arrived: the
            # caller would count it a transport error and send again. The
            # answer was received and billed, so nothing more is sent.
            self.halted = "SHARED_LEDGER_EXCHANGE_INTERRUPTED"
            raise
        if reply.status == 200:
            self._judge_clock(reply)
        return reply

    async def _settle(self, reservation_id: UUID, outcome: str) -> None:
        try:
            # Shielded: a cancelled caller still leaves the reservation settled.
            await asyncio.shield(self._budget.settle(reservation_id, sent=True, outcome=outcome))
            self.settled[outcome] += 1
        except Exception:  # noqa: BLE001 - a ledger that cannot settle ends the run
            self.settle_failures += 1
            self.halted = "SHARED_LEDGER_SETTLE_FAILED"
            raise BudgetExhausted("SHARED_LEDGER:SETTLE_FAILED") from None

    def _judge_clock(self, reply: HttpReply) -> None:
        items = reply.header_items or tuple(reply.headers.items())
        dates = [value for name, value in items if isinstance(name, str) and name.lower() == "date"]
        verdict, stamp = evaluate_date(dates)
        self.date_status[verdict] += 1
        if verdict == DATE_MISSING:
            if self.attested_now():
                self.provider_clock[CLOCK_UNKNOWN] += 1
                return
            self._halt(CLOCK_UNTRUSTED, "PROVIDER_DATE_MISSING")
        if verdict != DATE_VALID or stamp is None:
            self._halt(CLOCK_UNTRUSTED, f"PROVIDER_DATE_{verdict}")
        assert stamp is not None
        skew = (stamp - self._clock()).total_seconds()
        if self.max_abs_skew_seconds is None or abs(skew) > self.max_abs_skew_seconds:
            self.max_abs_skew_seconds = round(abs(skew), 3)
        if abs(skew) > self._max_skew:
            self._halt(CLOCK_SKEWED, "PROVIDER_CLOCK_SKEW")
        self.provider_clock[CLOCK_VERIFIED] += 1

    def _halt(self, state: str, code: str) -> None:
        self.provider_clock[state] += 1
        self.halted = code
        raise RpcError(code, fatal=True)

    async def aclose(self) -> None:
        aclose = getattr(self._inner, "aclose", None)
        if callable(aclose):
            await aclose()


def claim_token(run_id: UUID) -> str:
    """The run's claim on its shared-ledger approval (the run id, not a secret)."""
    return f"discovery-run:{run_id}"


def ledger_document(info: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """An approval as the run record keeps it (times as ISO text)."""
    if info is None:
        return None
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in info.items()
    }
