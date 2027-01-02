"""What a running observation has proven so far. Off by default.

`wi_market_watches` gets its row when a watch ends. Until then nothing in the store says
that the market is observed, however long it already is. A proof here is written while the
watch runs: from the confirmed subscription up to shortly before the connection's last
received frame, or before the first trade that was lost or not decoded, never up to the clock.

How shortly: a trade takes a moment to arrive, and a frame of another market says nothing of
one that is still on its way. `ARRIVAL` is kept free for it. What it does not cover is a
provider that is slower than it ever was in the recording. Frames that waited here while the
reader was busy are covered, in its queue or still in the socket: a proof goes no further than
when nothing was last found to be there (`discovery`); after a long pause, when the rest may
wait at the sender, that takes a whole second without a frame. It is evidence of a connection that
worked, not of silence.
A host clock that was wrong all along is not noticed either; one that leaps is (`discovery`).

Rows are only added. Each says how far the observation had reached (`confirmed_until`, the
event side) and when that was written down (`recorded_at`, the side of what could be
known), so a reader asking for a moment gets what was provable then. The final row of the
watch has the same key and replaces them for readers that come after it. That row stays what
it is without proofs, for the readers of today: to the last frame. The last proof of a watch,
written just before it, says how far it is proven, and `finals` goes no further.

The table has a metadata of its own: it belongs to no installed schema version, and no
running process creates, reads or writes it.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    func,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.store import insert_ignore

CHAIN: Final = "solana"
EVERY: Final = timedelta(seconds=15)  # without a new trade, at most this often
# From the block to the receipt: at most 1.8 s in all 269 live signals of the recording.
ARRIVAL: Final = timedelta(seconds=3)
COMMIT: Final = timedelta(seconds=1)  # until another process can read a row; see `note`
DOUBT_SECONDS: Final = 600  # after this a write reported as failed is taken for that

metadata = MetaData(schema=t.SCHEMA)
watch_proofs = Table(
    "wi_watch_proofs",
    metadata,
    Column("watch_key", String(64), primary_key=True),
    Column("confirmed_until", DateTime(timezone=True), primary_key=True),
    Column("ended", Boolean, primary_key=True),  # the last one of its watch, see `close`
    Column("chain", String(20), nullable=False),
    Column("mint", t.Address, nullable=False),
    Column("source_key", String(80), nullable=False),
    Column("subscribed_at", DateTime(timezone=True), nullable=False),
    Column("messages", Integer, nullable=False),
    Column("trades", Integer, nullable=False),
    Column("blind", Boolean, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_watch_proofs_mint", "chain", "mint", "recorded_at"),
)


def watch_key(mint: str, source_key: str, start: datetime) -> str:
    """One subscription of one market; its running proofs and its final row share it."""
    return hashlib.sha256(f"{CHAIN}|{mint}|{source_key}|{start.isoformat()}".encode()).hexdigest()


class Watching(Protocol):
    @property
    def mint(self) -> str: ...
    @property
    def confirmed_at(self) -> datetime | None: ...
    @property
    def blind_at(self) -> datetime | None: ...
    @property
    def lost_at(self) -> datetime | None: ...
    @property
    def messages(self) -> int: ...
    @property
    def trades(self) -> int: ...


def reached(watch: Watching, last_frame_at: datetime | None) -> datetime | None:
    """How far a watch is proven. None: not subscribed yet, or nothing received since."""
    if watch.confirmed_at is None or last_frame_at is None:
        return None
    # What was lost was received then; its trade happened before that, like any other.
    lost = [x for x in (watch.blind_at, watch.lost_at) if x is not None]
    until = min([last_frame_at, *lost]) - ARRIVAL
    return until if until > watch.confirmed_at else None


@dataclass(frozen=True)
class Proof:
    """One statement about one subscription, with the moment it was written down."""

    key: str
    mint: str
    start: datetime
    until: datetime
    recorded_at: datetime
    final: bool = False
    blind: bool = False


def known(proofs: Iterable[Proof], moment: datetime, commit: timedelta = COMMIT) -> list[Proof]:
    """One proof per subscription, as a reader at `moment` could have had it. A stamp is
    taken before its commit, so a row counts only strictly after stamp plus `commit`. A last
    one that says nothing is proven takes back what earlier ones said, and is none itself."""
    best: dict[str, Proof] = {}
    for proof in proofs:
        if proof.recorded_at + commit >= moment:
            continue
        old = best.get(proof.key)
        if old is None:
            best[proof.key] = proof
        elif proof.final and old.final:
            best[proof.key] = min(old, proof, key=lambda p: p.until)  # contradicting: the less
        elif proof.final or (not old.final and proof.until > old.until):
            best[proof.key] = proof
    return sorted((p for p in best.values() if p.until > p.start), key=lambda p: (p.start, p.key))


def spans(proofs: Iterable[Proof]) -> list[tuple[datetime, datetime]]:
    """The proven time. Overlaps count once; a gap, however short, stays one."""
    out: list[tuple[datetime, datetime]] = []
    for start, end in sorted((p.start, p.until) for p in proofs):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def covers(proven: Sequence[tuple[datetime, datetime]], start: datetime, end: datetime) -> bool:
    return any(a <= start and end <= b for a, b in proven)


class Recorder(Protocol):
    """What the discovery calls after it has stored the trades it received."""

    async def note(
        self, watches: Sequence[Watching], *, source_key: str, last_frame_at: datetime | None,
        now: datetime, traded: bool, fixture: bool,
    ) -> int: ...  # fmt: skip

    async def close(
        self, watch: Watching, *, source_key: str, last_frame_at: datetime | None,
        now: datetime, fixture: bool,
    ) -> None: ...  # fmt: skip

    async def late(
        self, table: Table, keys: Sequence[Mapping[str, Any]], stamp: datetime, readable: datetime
    ) -> None: ...

    def doubt(
        self, table: Table, key: Mapping[str, Any], stamp: datetime, spent: float
    ) -> None: ...


class ProofStore:
    """Writes running proofs. A watch gets a new one only after new frames: with a trade
    at once, otherwise every `EVERY`.

    A row is stamped before its commit, and a reader adds `COMMIT`. One whose commit took
    longer gets the later stamp afterwards: until then it says more than a reader could have
    had. If that fails it is owed, and nothing new is proven before it is made good. So is one
    whose write was reported as failed: it may stand all the same, and is then stamped with the
    moment it was seen. A process that dies in between leaves it so."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], every: timedelta = EVERY,
        tick: Callable[[], float] = time.monotonic,
    ) -> None:  # fmt: skip
        self.sessions, self.every, self.tick = sessions, every, tick
        # key: (reached, written, its own trades by then)
        self._last: dict[str, tuple[datetime, datetime, int]] = {}
        # Rows that could be read later than their stamp says: the table, their keys, both.
        self._owed: list[tuple[Table, Mapping[str, Any], datetime, datetime]] = []
        # Rows nobody knows of whether they stand: their stamp, and the tick it was taken at.
        self._doubted: list[tuple[Table, Mapping[str, Any], datetime, float]] = []

    async def note(
        self, watches: Sequence[Watching], *, source_key: str, last_frame_at: datetime | None,
        now: datetime, traded: bool, fixture: bool,
    ) -> int:  # fmt: skip
        began = self.tick()  # `now` was taken a moment ago: all that follows comes after it
        await self._pay()
        rows: list[tuple[str, dict[str, Any]]] = []
        kept: dict[str, tuple[datetime, datetime, int]] = {}
        for watch in watches:
            until, start = reached(watch, last_frame_at), watch.confirmed_at
            if until is None or start is None:
                continue
            key = watch_key(watch.mint, source_key, start)
            before = self._last.get(key)
            if before is not None:
                kept[key] = before
                moved = traded and watch.trades != before[2]  # its own, not a neighbour's
                if until <= before[0] or (not moved and now - before[1] < self.every):
                    continue
            rows.append((key, _row(key, watch, until, start, source_key, now, fixture)))
        await self._write([row for _, row in rows], now, began)
        # Only after the commit: a write that failed is tried again with the next frame.
        self._last = kept | {
            key: (row["confirmed_until"], now, int(row["trades"])) for key, row in rows
        }
        return len(rows)

    async def close(
        self, watch: Watching, *, source_key: str, last_frame_at: datetime | None,
        now: datetime, fixture: bool,
    ) -> None:  # fmt: skip
        """How far a watch that ended is proven, also if that is nothing: then up to its own
        beginning. `finals` takes the recorded watch no further than this."""
        began, start = self.tick(), watch.confirmed_at
        if start is None:
            return
        await self._pay()
        key = watch_key(watch.mint, source_key, start)
        until = reached(watch, last_frame_at) or start
        row = _row(key, watch, until, start, source_key, now, fixture) | {"ended": True}
        await self._write([row], now, began)
        self._last.pop(key, None)

    async def _write(self, rows: Sequence[Mapping[str, Any]], now: datetime, began: float) -> None:
        if not rows:
            return
        names = ("watch_key", "confirmed_until", "ended")
        keys = [{k: row[k] for k in names} for row in rows]
        try:
            async with self.sessions.begin() as session:
                for row in rows:
                    await insert_ignore(session, watch_proofs, dict(row), list(names))
        except BaseException:
            self._doubted += [(watch_proofs, key, now, began) for key in keys]
            raise
        took = timedelta(seconds=self.tick() - began)
        if took > COMMIT:
            await self.late(watch_proofs, keys, now, now + took)

    async def late(
        self, table: Table, keys: Sequence[Mapping[str, Any]], stamp: datetime, readable: datetime
    ) -> None:
        """These rows were stamped with `stamp` and could be read from `readable` on."""
        self._owed += [(table, key, stamp, readable) for key in keys]
        await self._pay()

    def doubt(self, table: Table, key: Mapping[str, Any], stamp: datetime, spent: float) -> None:
        """Writing this row was reported as failed, `spent` seconds after its stamp."""
        self._doubted.append((table, key, stamp, self.tick() - spent))

    async def _pay(self) -> None:
        if not self._owed and not self._doubted:
            return
        async with self.sessions.begin() as session:
            seen, open_ = [], []
            for table, key, stamp, taken in self._doubted:
                there = select(table.c.recorded_at).where(
                    *(table.c[name] == value for name, value in key.items())
                )
                found = (await session.execute(there)).first()
                spent = self.tick() - taken  # after the look: it may have had to connect anew
                if found is not None:
                    seen.append((table, key, stamp, stamp + timedelta(seconds=spent)))
                elif spent < DOUBT_SECONDS:  # its commit may still be under way
                    open_.append((table, key, stamp, taken))
            for table, key, stamp, readable in [*self._owed, *seen]:
                await session.execute(
                    update(table)
                    .where(
                        *(table.c[name] == value for name, value in key.items()),
                        table.c.recorded_at == stamp,
                    )
                    .values(recorded_at=readable)
                )
        self._owed.clear()
        self._doubted = open_


def _row(
    key: str, watch: Watching, until: datetime, start: datetime, source_key: str,
    now: datetime, fixture: bool,
) -> dict[str, Any]:  # fmt: skip
    return {
        "watch_key": key, "confirmed_until": until, "ended": False, "chain": CHAIN,
        "mint": watch.mint, "source_key": source_key[:80], "subscribed_at": start,
        "messages": watch.messages, "trades": watch.trades,
        "blind": watch.blind_at is not None or watch.lost_at is not None, "recorded_at": now,
        "is_fixture": fixture,
    }  # fmt: skip


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def running(session: AsyncSession, mints: Sequence[str]) -> list[Proof]:
    """The proofs written beside the rows, for `known`. One that ends where it starts says
    that the watch ended with nothing proven."""
    p = watch_proofs.c
    rows = await session.execute(
        select(p.watch_key, p.mint, p.subscribed_at, p.confirmed_until, p.recorded_at, p.blind,
               p.ended)
        .where(p.chain == CHAIN, p.mint.in_(list(mints)))
    )  # fmt: skip
    return [
        Proof(
            r.watch_key, r.mint, _utc(r.subscribed_at), _utc(r.confirmed_until),
            _utc(r.recorded_at), final=bool(r.ended), blind=bool(r.blind),
        )
        for r in rows
    ]  # fmt: skip


async def finals(session: AsyncSession, mints: Sequence[str]) -> list[Proof]:
    """The rows of watches that ended. They reach to the last frame itself, so what may still
    have been on its way is taken off here as well. Of a watch with proofs they say no more
    than its last one does, which knows of every loss. A row without one is from before they
    were written, or says itself no more than was proven."""
    w, p = t.market_watches.c, watch_proofs.c
    rows = await session.execute(
        select(w.watch_key, w.mint, w.subscribed_at, w.ended_at, w.recorded_at,
               func.min(p.confirmed_until).label("until"))
        .outerjoin(watch_proofs, and_(p.watch_key == w.watch_key, p.ended))
        .where(w.chain == CHAIN, w.mint.in_(list(mints)))
        .group_by(w.watch_key, w.mint, w.subscribed_at, w.ended_at, w.recorded_at)
    )  # fmt: skip
    out = []
    for r in rows:
        until = _utc(r.ended_at) - ARRIVAL
        if r.until is not None:
            until = min(until, _utc(r.until))
        out.append(
            Proof(
                r.watch_key, r.mint, _utc(r.subscribed_at), until, _utc(r.recorded_at), final=True
            )
        )
    return out


__all__ = [
    "ARRIVAL", "COMMIT", "EVERY", "Proof", "ProofStore", "Recorder", "covers", "finals", "known",
    "metadata", "reached", "running", "spans", "watch_key", "watch_proofs",
]  # fmt: skip
