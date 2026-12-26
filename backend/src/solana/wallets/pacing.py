"""The send pace of the wallet pilot: when an HTTP attempt may start.

LIVE02 (RH_SOLANA_WALLET_GRAPH_LIVE_02) sent 17 requests in its first second
and 20 in its second, and was answered 429 by Helius Free (documented limit:
10 requests per second). The client's own pace was a rolling-minute window
(`BudgetLimits.max_rpc_per_minute=120`), which admits a whole minute's
requests at once; one request at a time (`max_concurrency=1`) orders them
but does not space them.

A `SendPacer` holds every rule at once, on one monotonic clock, over the
instants HTTP attempts actually started (not logical requests):

- at most `per_second` starts in any rolling second (8, below the provider's 10),
- at most `per_minute` starts in any rolling minute (120, as before),
- at least `min_interval` between two starts (0.125 s): an even pace, never a burst.

Nothing accumulates while the pilot is idle, so there is no burst after a
pause, at a second or minute boundary, or after the scheduler was late: the
next start is always measured from the starts that happened. Every method
shares the one pacer, and a failed attempt counts (its start is recorded
before it is sent).

Two places use it. The budgeted caller waits (`wait`) before it reserves:
the wait sleeps in chunks of at most a second and asks its gate (run window,
approval end, stop request) before each chunk and once more when the pace
admits the send; the reservation that follows checks the approval and the
request and credit limits again. The guarded transport records the start
(`record`) immediately before handing the attempt to the network and refuses
one that would break the pace (`PaceViolation`): a path that did not wait is
refused, never sent.

Scope: one pacer per transport, in one process. It is not a cross-process
limit. The pilot's aggregate rate rests on it together with the pilot's
exclusivity (one pilot process holds the key; the launcher refuses to start
otherwise, and re-scans while running) and on the ledger and memory locks
held for the whole run.
"""

import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

ROLLING_SECOND: Final = 1.0
ROLLING_MINUTE: Final = 60.0
# A sleep is never longer than this: the gate is asked again after each one.
MAX_SLEEP_SECONDS: Final = 1.0
# Rounding on a float clock must not leave a start a hair early: waits add this.
WAIT_MARGIN_SECONDS: Final = 1e-6
# A clock that does not move while sleeping must not wait forever.
MAX_WAIT_ROUNDS: Final = 200
SEND_PACE_STALLED: Final = "SEND_PACE_STALLED"


class PaceViolation(RuntimeError):
    """An HTTP attempt reached the transport before the pace admits it: not sent."""


@dataclass(frozen=True)
class Pace:
    per_second: int
    per_minute: int
    min_interval: float

    def __post_init__(self) -> None:
        if not 1 <= self.per_second <= self.per_minute:
            raise ValueError("A pace admits at least one start a second, at most per_minute")
        if not 0 < self.min_interval <= ROLLING_SECOND:
            raise ValueError("The minimum interval lies within (0, 1] seconds")


# Helius Free documents 10 requests per second; the pilot keeps to 8.
PILOT_PACE: Final = Pace(per_second=8, per_minute=120, min_interval=0.125)
# The trade history enrichment (RH-WALLET-INTELLIGENCE-OPTIMIZATION-01): on
# 2026-12-25 its first window sent about 6.5 requests a second at the pilot's
# pace and was answered 429 after 117 requests in 18 seconds (2026-12-08: the
# same pattern). Its windows keep to 2 a second, 60 a minute, 0.5 s apart: a
# day's share of 16,000 reserved credits is 1,600 requests, about 14 minutes.
ENRICHMENT_PACE: Final = Pace(per_second=2, per_minute=60, min_interval=0.5)


class SendPacer:
    def __init__(
        self, pace: Pace = PILOT_PACE, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self.pace = pace
        self.monotonic = monotonic
        self._recent: deque[float] = deque(maxlen=pace.per_minute)
        self.starts = 0
        self.waited_seconds = 0.0
        self.refused = 0
        self._max_per_second = 0
        self._max_per_minute = 0
        self._min_gap: float | None = None

    def delay(self, now: float) -> float:
        """Seconds until an attempt may start at `now` (0: it may start now)."""
        recent, pace = self._recent, self.pace
        due = 0.0
        if recent:
            due = max(due, recent[-1] + pace.min_interval - now)
        if len(recent) >= pace.per_second:
            due = max(due, recent[-pace.per_second] + ROLLING_SECOND - now)
        if len(recent) >= pace.per_minute:
            due = max(due, recent[-pace.per_minute] + ROLLING_MINUTE - now)
        return max(0.0, due)

    async def wait(
        self, sleep: Callable[[float], Awaitable[None]], gate: Callable[[], str | None]
    ) -> str | None:
        """Wait until the pace admits a start; None then, or why not to send.

        `gate` is asked before every sleep and once more after the last one."""
        for _ in range(MAX_WAIT_ROUNDS):
            if (reason := gate()) is not None:
                return reason
            due = self.delay(self.monotonic())
            if due <= 0:
                return None
            step = min(due + WAIT_MARGIN_SECONDS, MAX_SLEEP_SECONDS)
            await sleep(step)
            self.waited_seconds += step
        return SEND_PACE_STALLED

    def record(self) -> None:
        """An attempt starts now: refused (`PaceViolation`) if the pace forbids it."""
        now = self.monotonic()
        if self._recent and now < self._recent[-1]:
            self.refused += 1
            raise PaceViolation("SEND_CLOCK_WENT_BACK")
        if self.delay(now) > 0:
            self.refused += 1
            raise PaceViolation("SEND_BEFORE_ITS_PACE")
        if self._recent:
            gap = now - self._recent[-1]
            self._min_gap = gap if self._min_gap is None else min(self._min_gap, gap)
        self._recent.append(now)
        self.starts += 1
        self._max_per_second = max(
            self._max_per_second, sum(1 for at in self._recent if now - at < ROLLING_SECOND)
        )
        self._max_per_minute = max(
            self._max_per_minute, sum(1 for at in self._recent if now - at < ROLLING_MINUTE)
        )

    def stats(self) -> dict[str, Any]:
        """What the pace held over this pacer's starts (for the run report)."""
        return {
            "scope": "one transport in one process",
            "limit_per_rolling_second": self.pace.per_second,
            "limit_per_rolling_minute": self.pace.per_minute,
            "min_interval_ms": round(self.pace.min_interval * 1000),
            "starts": self.starts,
            "max_per_rolling_second": self._max_per_second,
            "max_per_rolling_minute": self._max_per_minute,
            "min_gap_ms": None if self._min_gap is None else round(self._min_gap * 1000, 3),
            "waited_seconds": round(self.waited_seconds, 3),
            "refused_unpaced": self.refused,
        }


__all__ = [
    "MAX_SLEEP_SECONDS",
    "MAX_WAIT_ROUNDS",
    "PILOT_PACE",
    "SEND_PACE_STALLED",
    "Pace",
    "PaceViolation",
    "SendPacer",
]
