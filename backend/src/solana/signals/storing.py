"""When a stored decision was really stored. Only SELECTs on the signal store.

A run stamps all its rows with the moment it began, then reads, judges and stores. So
`recorded_at` is the earliest the decision can have been made, and the end of the run the
latest it was stored. Runs exclude each other: the first stamp of any later run bounds an
earlier one whose own row is gone (the store keeps the last few hundred). Such a stamp is on
every row a run writes, so all tables are asked; a run that wrote nothing leaves none.

It rests on three things nobody records: that the clock of the host was not set back between
the runs, that the lock of the service held for the whole of each, and that the host did not
sleep during one. A run takes its end as its beginning plus the time of a monotonic clock, and
that clock stands still while a Mac sleeps: the end it writes is then too early, and nothing in
the store shows it.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.signals import sql as s
from src.solana.signals.timing import Available, Basis
from src.solana.wallets.research.history import utc

SOURCE = "si_runs"
# Each is the beginning of the run that wrote the row (the service takes the time once a run).
STAMPS = (
    s.signals.c.recorded_at, s.decisions.c.recorded_at, s.transitions.c.recorded_at,
    s.outcomes.c.updated_at, s.comparisons.c.updated_at, s.current.c.updated_at,
    s.mints.c.computed_at,
)  # fmt: skip


def bounded(
    stamp: datetime, finished: datetime | None, following: datetime | None,
    longest: timedelta | None,
) -> Available:  # fmt: skip
    """The end of its run; else the beginning of the next one known, however late: that is
    wide, and proven. Only without any later run the longest one is assumed for it."""
    if finished is not None:
        basis = Basis.BOUNDED if finished >= stamp else Basis.CONTRADICTORY
        return Available(finished if finished >= stamp else None, basis, SOURCE, stamp)
    if following is not None:
        return Available(following, Basis.BOUNDED, "si_* recorded_at", stamp)
    if longest is not None:
        return Available(stamp + longest, Basis.ESTIMATED, SOURCE, stamp)
    return Available(None, Basis.UNKNOWN, SOURCE, stamp)


async def ends(
    session: AsyncSession, stamps: Collection[datetime], until: datetime | None = None
) -> dict[datetime, Available]:
    """For the stamps of decisions: the latest moment each was stored by. `until`: as it could
    be told then. What was written later proves nothing for a look at an earlier state."""
    if not stamps:
        return {}
    r, first = s.runs.c, min(stamps)
    finished: dict[datetime, datetime] = {}
    longest: timedelta | None = None
    later: set[datetime] = set()
    for row in await session.execute(select(r.started_at, r.finished_at)):
        began = utc(row.started_at)
        if until is not None and began > until:
            continue
        later.add(began)
        if row.finished_at is not None and (until is None or utc(row.finished_at) <= until):
            finished[began] = utc(row.finished_at)
            took = finished[began] - began
            longest = took if longest is None else max(longest, took)
    if finished.keys() >= set(stamps):
        pass  # each has the end of its own run: nothing else can say more
    elif len(stamps) == 1:
        for column in STAMPS:
            at = await session.scalar(select(func.min(column)).where(column > first))
            if at is not None and (until is None or utc(at) <= until):
                later.add(utc(at))
    else:
        for column in STAMPS:
            wanted = [column > first, *([] if until is None else [column <= until])]
            rows = await session.execute(select(column).where(*wanted).distinct())
            later |= {utc(at) for at in rows.scalars()}
    order = sorted(later)
    out = {}
    for stamp in stamps:
        place = bisect_right(order, stamp)
        following = order[place] if place < len(order) else None
        out[stamp] = bounded(stamp, finished.get(stamp), following, longest)
    return out


__all__ = ["bounded", "ends"]
