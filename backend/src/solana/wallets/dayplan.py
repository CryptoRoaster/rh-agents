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
) -> int:
    """The credits that may have been reserved by `now`, never above the day's limit.

    `used` is what the day has reserved so far, `cost` one connection, `last_start` the
    start of the newest one."""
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
    released = usable * min(steps, int(elapsed // pacing.step) + 1) // steps
    if pacing.carry is not None:
        # What earlier shares left unused is lost beyond this much; the day only gets smaller.
        share = math.ceil(usable / steps)
        released = min(released, used + max(cost, share + pacing.carry))
    return min(released, usable, day_credits)


def next_release(pacing: Pacing, now: datetime) -> datetime:
    """When the answer can change without a reservation: the wait of a refused gate."""
    step = 60 if pacing.spread else pacing.step
    return _start(now) + timedelta(seconds=(int(_elapsed(now) // step) + 1) * step)


PLANS: Final[Mapping[str, Pacing]] = {
    p.key: p
    for p in (
        Pacing("HOURLY", "Stundenweise Freigabe (heutige Regel)"),
        Pacing("QUARTER", "Freigabe je Viertelstunde", step=900),
        Pacing("SPREAD", "Gleichmäßig über den Rest des Tages", spread=True),
        Pacing("CARRY", "Stundenweise, höchstens eine Verbindung angespart", carry=41),
        Pacing(
            "RESERVE", "Gleichmäßig, 10 % bis 18 Uhr UTC zurückgehalten",
            spread=True, reserve=0.10, reserve_hour=18,
        ),
    )
}  # fmt: skip

__all__ = ["PLANS", "Pacing", "allowance", "next_release"]
