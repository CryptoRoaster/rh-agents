"""How a day's discovery credits are released over the day. Pure, and off by default.

The running operation releases the day in hourly shares (`discovery.paced_allowance`):
the connections of an hour run back to back at its start and nothing is watched for the
rest of it. The plans here release the same credits differently. None can release more
than the day's limit, and none is used unless a caller hands it to the ledger gate.

A plan answers one question: how many credits may have been reserved in all by `now`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

DAY: Final = 86_400
HOUR: Final = 3_600


@dataclass(frozen=True)
class Pacing:
    key: str
    name: str
    step: int = HOUR  # a share is released every `step` seconds
    spread: bool = False  # connections evenly over what is left of the day
    carry: int | None = None  # credits saved up from unused shares, at most
    reserve: float = 0.0  # share of the day held back ...
    reserve_hour: int = 24  # ... until this UTC hour
    # Shares of the day by purpose, each released evenly. BASE is for anything; another one
    # only for a connection that serves it, until `reserve_hour`: then what is left is free.
    quotas: tuple[tuple[str, float], ...] = ()
    borrow: int = 0  # credits of later shares for a market that is just being watched


BASE: Final = "BASE"
EXTEND: Final = "EXTEND"  # a market that trades or is close to a full window
NEW: Final = "NEW"  # a fresh launch waits for a slot
COMPARE: Final = "COMPARE"  # the draw by chance is due
RUNNING: Final = "RUNNING"  # the connection before this one ended inside a watch


OF_ROTATION: Final[Mapping[str, str]] = {"FRESH": NEW, "COMPARISON": COMPARE, "REWATCH": EXTEND}


def purposes(following: str, running: bool) -> frozenset[str]:
    """What the next connection serves: the reason its first slot is filled for, and
    whether the one before it ended while a market was trading."""
    own = {OF_ROTATION[following]}
    return frozenset(own | {EXTEND, RUNNING} if running else own)


def _start(now: datetime) -> datetime:
    return datetime(now.year, now.month, now.day, tzinfo=UTC)


def _elapsed(now: datetime) -> float:
    return (now - _start(now)).total_seconds()


def allowance(
    pacing: Pacing,
    day_credits: int,
    now: datetime,
    *,
    used: int,
    cost: int,
    last_start: datetime | None = None,
    wanted: frozenset[str] = frozenset(),
    before: int | None = None,
) -> int:
    """The credits that may have been reserved by `now`, never above the day's limit.

    `used` is what the day has reserved so far, `cost` one connection, `last_start` the
    start of the newest one, `wanted` what the next connection would serve, `before` what
    the day had reserved when the current step began (`step_of`): what was saved up is
    measured against that, and a plan that saves up cannot answer without it."""
    elapsed = _elapsed(now)
    usable = day_credits
    if elapsed < pacing.reserve_hour * HOUR:
        usable -= math.ceil(day_credits * pacing.reserve)
    if pacing.spread:
        left = (usable - used) // cost if cost > 0 else 0
        if left <= 0:
            return min(used, day_credits)
        if last_start is not None and last_start >= _start(now):
            since = (now - last_start).total_seconds()
            # Measured from the last start, so waiting never adds up to a burst.
            gap = (DAY - _elapsed(last_start)) / (left + 1)
            if since < gap:
                return min(used, day_credits)
        return min(used + cost, usable)
    steps = DAY // pacing.step
    if pacing.quotas:
        late = elapsed >= pacing.reserve_hour * HOUR
        share_open = sum(q for name, q in pacing.quotas if late or name == BASE or name in wanted)
        usable = min(day_credits, math.floor(day_credits * share_open + 1e-9))
    released = usable * min(steps, int(elapsed // pacing.step) + 1) // steps
    if pacing.borrow and RUNNING in wanted:
        released = min(usable, released + pacing.borrow)
    if pacing.carry is not None:
        # What earlier shares left unused is lost beyond this much; the day only gets smaller.
        # Measured from the beginning of the step: from `used` it would move along with every
        # reservation and bound nothing.
        if before is None:
            raise ValueError("BEFORE_IS_NEEDED")
        share = math.ceil(usable / steps)
        released = min(released, before + max(cost, share + pacing.carry))
    return min(released, usable, day_credits)


def step_of(pacing: Pacing, now: datetime) -> datetime:
    """The beginning of the step `now` lies in."""
    return _start(now) + timedelta(seconds=int(_elapsed(now) // pacing.step) * pacing.step)


def next_release(pacing: Pacing, now: datetime) -> datetime:
    """When the answer can change without a reservation: the wait of a refused gate."""
    step = 60 if pacing.spread else pacing.step
    return _start(now) + timedelta(seconds=(int(_elapsed(now) // step) + 1) * step)


PLANS: Final[Mapping[str, Pacing]] = {
    p.key: p
    for p in (
        Pacing("HOURLY", "Stundenweise Freigabe (heutige Regel)"),
        Pacing("QUARTER", "Freigabe je Viertelstunde", step=900),
        Pacing("FIVE", "Freigabe je fünf Minuten", step=300),
        Pacing("SPREAD", "Gleichmäßig über den Rest des Tages", spread=True),
        Pacing(
            "ADAPTIVE", "50/25/15/5 nach Zweck, 5 % Reserve bis 18 Uhr UTC", step=300,
            quotas=((BASE, 0.50), (EXTEND, 0.25), (NEW, 0.15), (COMPARE, 0.05), ("LATE", 0.05)),
            reserve_hour=18,
        ),
        Pacing("CONTINUITY", "Je fünf Minuten, zwei Verbindungen Vorgriff für laufende Märkte",
               step=300, borrow=82),
        Pacing("CARRY", "Stundenweise, höchstens eine Verbindung angespart", carry=41),
        Pacing(
            "RESERVE", "Gleichmäßig, 10 % bis 18 Uhr UTC zurückgehalten",
            spread=True, reserve=0.10, reserve_hour=18,
        ),
    )
}  # fmt: skip

__all__ = [
    "BASE", "COMPARE", "EXTEND", "NEW", "PLANS", "RUNNING", "Pacing", "allowance", "next_release",
    "purposes", "step_of",
]  # fmt: skip
