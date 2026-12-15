"""One paced budget for a whole continuous run: who may spend, and when (`paced-budget-v1`).

PILOT02 (2026-12-15) ran two budget models side by side and neither knew the
other:

- the ladder paced the run's 2 000 credits over its own 6 000 s horizon
  (1 200 credits an hour, almost three times the discovery plan of
  10 400 credits a day), so every launch was probed;
- the depth collection kept a fixed 700 credits and 700 requests apart for
  the baseline and, on top, reserved the whole minimum plan of every launch it
  *might* still follow (30 slots × 79 credits = 2 370 credits) while the
  ladder had promoted none of them yet. Its available budget was negative for
  the first fifty minutes: 75 trade windows, 37 holder captures and 22 wallet
  tasks were refused `NOT_RUN_BUDGET`, and its curve batch was refused 170
  times (`CURVE_BATCH_BUDGET`) once the run's spend passed 1 300 credits, while
  564 credits of the run's cap were never used.

This module replaces both with one model, owned by the run:

- **Pace.** `paced(t) = min(cap, burst + rate × elapsed)`. With
  `pace_credits_per_day` set (the continuous pilot: the DISCOVERY plan of
  10 400 credits a day), the rate is that plan per second, so a run spends at
  an intensity that could go on for 24 hours inside the shared ledger's day
  plan. The run cap stays a cap, never a target.
- **Reservations for later measurement windows.** A planned task reserves its
  minimum cost *at its due time*. The headroom at `now` is the smallest
  `paced(T) - spent - reserved(due <= T)` over `now` and every reservation's
  due time `T`: spending now may never take what a planned window needs later.
  Nothing is reserved for launches that are not followed yet.
- **Classes.** Time-critical work (`CRITICAL`: deep-follow trade windows,
  holder captures, the reads that decide the ladder) may spend the whole
  headroom; routine reads (`ROUTINE`: finality batches, sampled holder reads,
  latency samples) keep `routine_floor` credits of headroom free for them.

Pure and deterministic: it reads only the run's own spend and its own plan.
The run's hard caps (credits, requests, the 5-minute rate, the shared ledger's
day and month) are enforced elsewhere and stay the backstop.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

VERSION: Final = "paced-budget-v1"
DAY_SECONDS: Final = 86_400.0


class PacingRefused(ValueError):
    """A pacing configuration outside its bounds."""


class Priority(StrEnum):
    CRITICAL = "CRITICAL"
    ROUTINE = "ROUTINE"


@dataclass(frozen=True)
class Reservation:
    key: str
    due_at: datetime
    credits: int
    requests: int


@dataclass
class PacedBudget:
    """The run's spendable credits over time, with reservations for planned work."""

    cap_credits: int
    started_at: datetime
    burst_credits: int
    # Exactly one of the two: a daily plan (credits per 24 h), or the run cap
    # spread over a horizon (the PILOT01/02 ladder's rule, kept for its record).
    pace_credits_per_day: int | None = None
    horizon_seconds: float | None = None
    cap_requests: int | None = None
    routine_floor: int = 0
    # The baseline reads' expected spend (credits a second): headroom at a
    # later instant keeps it free, so a reservation never starves the reads
    # that decide the ladder.
    baseline_per_second: float = 0.0
    spent: Callable[[], int] = lambda: 0
    spent_requests: Callable[[], int] = lambda: 0
    reservations: dict[str, Reservation] = field(default_factory=dict)
    refusals: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.cap_credits <= 0 or self.burst_credits < 0:
            raise PacingRefused("a positive cap and a non-negative burst")
        if (self.pace_credits_per_day is None) == (self.horizon_seconds is None):
            raise PacingRefused("pace by a daily plan or by a horizon, exactly one")
        if self.pace_credits_per_day is not None and self.pace_credits_per_day <= 0:
            raise PacingRefused("a positive daily plan")
        if self.horizon_seconds is not None and self.horizon_seconds <= 0:
            raise PacingRefused("a positive horizon")
        if self.routine_floor < 0 or self.baseline_per_second < 0:
            raise PacingRefused("a non-negative routine floor and baseline rate")

    # -- the pace ---------------------------------------------------------------------

    @property
    def rate_per_second(self) -> float:
        if self.pace_credits_per_day is not None:
            return self.pace_credits_per_day / DAY_SECONDS
        assert self.horizon_seconds is not None
        return self.cap_credits / self.horizon_seconds

    def paced(self, at: datetime) -> int:
        elapsed = max(0.0, (at - self.started_at).total_seconds())
        return min(
            self.cap_credits, self.burst_credits + math.floor(self.rate_per_second * elapsed)
        )

    # -- reservations -----------------------------------------------------------------

    def reserve(self, key: str, due_at: datetime, credits: int, requests: int = 0) -> None:
        if credits < 0 or requests < 0:
            raise PacingRefused("a reservation is not negative")
        self.reservations[key] = Reservation(key, due_at, credits, requests)

    def release(self, key: str) -> None:
        self.reservations.pop(key, None)

    def reserved(self, *, excluding: str | None = None) -> int:
        return sum(item.credits for key, item in self.reservations.items() if key != excluding)

    def headroom(
        self,
        now: datetime,
        *,
        excluding: str | None = None,
        extra: tuple[tuple[datetime, int], ...] = (),
    ) -> int:
        """Credits that may be spent now without starving any planned later window.

        `extra` are reservations being considered (not yet made): a promotion
        is admitted only if its own plan fits as well."""
        spent = self.spent()
        dues = sorted(
            [
                (item.due_at, item.credits)
                for key, item in self.reservations.items()
                if key != excluding
            ]
            + list(extra)
        )
        # Work due now or overdue counts against the headroom at once.
        before = sum(credits for due, credits in dues if due <= now)
        room = self.paced(now) - spent - before
        running = before
        for due, credits in dues:
            if due <= now:
                continue
            running += credits
            baseline = math.ceil(self.baseline_per_second * (due - now).total_seconds())
            room = min(room, self.paced(due) - spent - running - baseline)
        if self.cap_requests is not None:
            requests = sum(
                item.requests for key, item in self.reservations.items() if key != excluding
            )
            room = min(room, self.cap_requests - self.spent_requests() - requests)
        return room

    def admits(
        self,
        now: datetime,
        credits: int,
        *,
        priority: Priority = Priority.CRITICAL,
        excluding: str | None = None,
        extra: tuple[tuple[datetime, int], ...] = (),
        reason: str | None = None,
        floor: int = 0,
    ) -> bool:
        floor += self.routine_floor if priority == Priority.ROUTINE else 0
        ok = credits <= self.headroom(now, excluding=excluding, extra=extra) - floor
        if not ok and reason is not None:
            self.refusals[reason] = self.refusals.get(reason, 0) + 1
        return ok

    def document(self) -> dict[str, Any]:
        return {
            "version": VERSION,
            "cap_credits": self.cap_credits,
            "cap_requests": self.cap_requests,
            "burst_credits": self.burst_credits,
            "pace_credits_per_day": self.pace_credits_per_day,
            "horizon_seconds": self.horizon_seconds,
            "rate_credits_per_hour": round(self.rate_per_second * 3600, 3),
            "routine_floor": self.routine_floor,
            "baseline_credits_per_hour": round(self.baseline_per_second * 3600, 3),
        }

    def status(self, now: datetime) -> dict[str, Any]:
        return {
            "paced_now": self.paced(now),
            "spent": self.spent(),
            "reserved": self.reserved(),
            "reservations": len(self.reservations),
            "headroom": self.headroom(now),
            "refusals": dict(sorted(self.refusals.items())),
        }


__all__ = [
    "DAY_SECONDS",
    "VERSION",
    "PacedBudget",
    "PacingRefused",
    "Priority",
    "Reservation",
]
