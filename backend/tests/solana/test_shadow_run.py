"""The isolated shadow run: nothing lost, nothing twice, nothing written elsewhere.

SYNTHETIC FIXTURES only, in databases made for the test. No run is started anywhere else.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.backup.config import Config
from src.solana.backup.place import Space, reserve, space
from src.solana.efficiency import detect, room, shadow
from src.solana.efficiency import shadowsql as q
from src.solana.signals.contracts import State
from src.solana.wallets import persistence as wallets
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc
from tests.solana.signal_support import FACTS, consensus_market
from tests.solana.test_wallet_analytics import _seed

CALM = shadow.Usage(100.0, 0.0)
GIB = 1024**3


def places(free: float = 500.0, total: float = 700.0, **other: float | None) -> room.Room:
    """Every place with so many GiB free, `other` ones by name."""
    return room.Room(
        tuple(
            room.Place(name, None, None, "MISSING")
            if (own := other.get(name, free)) is None
            else room.Place(name, int(own * GIB), int(total * GIB))
            for name in room.REQUIRED
        )
    )


LAST: datetime = max(r["event_time"] for r in consensus_market())


async def _no_check(_: Any) -> None:
    return None


@dataclass
class Rig:
    store: shadow.Sessions
    source: shadow.Sessions
    writes: list[str]
    now: datetime

    def clock(self) -> datetime:
        self.now += timedelta(milliseconds=1)  # no two moments are the same
        return self.now

    def tick(self) -> float:
        """Here time passes with the clock, unless a test says otherwise."""
        return self.now.timestamp()

    def run(self, **kw: Any) -> shadow.Run:
        base = {"code_sha": "c" * 40, "hours": 1.0, "clock": self.clock, "tick": self.tick,
                "measure": lambda: CALM,
                "check": _no_check, "room": places}  # fmt: skip
        return shadow.Run(self.store, self.source, **{**base, **kw})

    async def arrive(self, stamp: datetime) -> None:
        await _seed(self.source, consensus_market())
        async with self.source.begin() as session:
            await session.execute(update(t.trades).values(imported_at=stamp))
            # The buys that make the signals are received live, not only stamped so.
            fresh = t.trades.c.event_time > LAST - timedelta(minutes=5)
            await session.execute(update(t.trades).where(fresh).values(known_at=stamp))
        self.writes.clear()


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    url = os.environ.get("TEST_DATABASE_URL")
    names = [f"test_shadow_{part}_{uuid4().hex}" if url else None for part in ("store", "source")]
    engines = [
        create_async_engine(
            url or f"sqlite+aiosqlite:///{tmp_path / f'{part}.db'}",
            execution_options={"schema_translate_map": {q.SCHEMA: names[0], t.SCHEMA: names[1]}},
        )
        for part in ("store", "source")
    ]
    writes: list[str] = []

    @event.listens_for(engines[1].sync_engine, "before_cursor_execute")
    def _seen(_c: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if not statement.lstrip().upper().startswith(("SELECT", "PRAGMA", "SET", "SHOW", "BEGIN")):
            writes.append(statement)

    now = LAST + timedelta(seconds=2)
    try:
        async with engines[0].begin() as connection:
            await shadow.create(connection, now=now - timedelta(hours=1), check=_no_check)
        async with engines[1].begin() as connection:
            await wallets.migrate(connection, check=_no_check)
        makers = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
        yield Rig(makers[0], makers[1], writes, now)
    finally:
        for engine in engines:
            await engine.dispose()
        if url:
            admin = create_async_engine(url)
            async with admin.begin() as connection:
                for name in names:  # made by this test, a moment ago
                    await connection.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
            await admin.dispose()


async def rows(rig: Rig, table: Any) -> list[Any]:
    async with rig.store() as session:
        return list((await session.execute(select(table))).all())


async def work(run: shadow.Run) -> str | None:
    assert run.detector is not None
    await run.detector.poll()
    while run.detector.queue:
        await run.detector.step()
    return await run.beat()


async def watch(rig: Rig, run: shadow.Run, until: datetime) -> None:
    """Time passes while it looks: a clock that is only put forward is no time watched."""
    assert run.detector is not None
    while rig.now < until:
        rig.now = min(until, rig.now + timedelta(seconds=25))
        await run.detector.expire()
        await work(run)


async def test_a_run_stores_once_with_every_moment_and_writes_nowhere_else(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert await work(run) is None
    found, decided = await rows(rig, q.signals), await rows(rig, q.decisions)
    assert found and {r.run_id for r in found} == {run.run_id}
    for r in found:
        moments = [utc(x) for x in (r.signal_at, r.received_at)] + [
            utc(x) for x in (r.started_at, r.seen_at, r.detected_at, r.stored_at)
        ]
        assert moments[2:] == sorted(moments[2:]) and moments[0] <= moments[1] <= moments[3]
        mine = [d for d in decided if d.key == r.key]
        assert mine and all(utc(d.decided_at) >= utc(r.seen_at) for d in mine)  # never earlier
        assert r.confirmed_at is None or utc(r.confirmed_at) > utc(r.stored_at)
        assert r.state != str(State.PAPER_OPEN)
    (row,) = await rows(rig, q.runs)
    assert (row.label, row.code_sha, row.state) == ("SHADOW", "c" * 40, "RUNNING")
    assert row.rules_version.startswith("si-rules-1") and row.status["events"]["events"] > 0
    assert rig.writes == []  # the source is only read


async def test_a_restart_goes_on_from_the_safe_mark_and_repeats_nothing(rig: Rig) -> None:
    first = rig.run()
    await first.start()
    await rig.arrive(rig.now)
    await work(first)
    before = [await rows(rig, x) for x in (q.signals, q.decisions, q.events)]
    with pytest.raises(shadow.ShadowRefused, match="ANOTHER_RUN_WRITES"):
        await rig.run().start()  # one writer
    rig.now += shadow.LEASE + timedelta(seconds=1)  # it broke off without an end
    second = rig.run()
    await second.start()
    await work(second)
    after = [await rows(rig, x) for x in (q.signals, q.decisions, q.events)]
    assert [len(x) for x in after] == [len(x) for x in before]
    assert {(d.key, d.seq, d.state) for d in after[1]} == {(d.key, d.seq, d.state)
                                                           for d in before[1]}  # fmt: skip
    assert {r.state for r in await rows(rig, q.runs)} == {"BROKEN_OFF", "RUNNING"}
    with pytest.raises(shadow.LeaseLost):  # the old one can write no more
        await first.beat()


async def test_what_was_only_queued_when_it_broke_off_is_not_lost(rig: Rig) -> None:
    first = rig.run()
    await first.start()
    await rig.arrive(rig.now)
    assert first.detector is not None
    await first.detector.poll()  # its mark has moved; the market waits in memory only
    assert first.detector.mark >= rig.now - timedelta(seconds=1)
    await first.beat()
    (row,) = await rows(rig, q.runs)
    assert utc(row.safe_mark) < first.detector.mark or first.tracker.pending
    rig.now += timedelta(minutes=5)  # past the overlap of two minutes
    second = rig.run()
    await second.start()
    await work(second)
    assert await rows(rig, q.signals) and second.tracker.counts["handled"] > 0


async def test_a_store_that_is_away_keeps_everything_until_it_is_back(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None
    good, run.sink.store = run.sink.store, None  # type: ignore[assignment]
    await run.detector.poll()
    await run.detector.step()
    assert run.detector.failed and run.tracker.pending and not run.tracker.handled
    run.sink.store = good
    await work(run)
    assert await rows(rig, q.signals) and not run.tracker.pending


async def test_a_broken_transaction_leaves_nothing_behind(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None
    append = shadow.Sink._append

    async def fails(self: Any, *args: Any) -> None:
        await append(self, *args)
        raise ConnectionError("cut")

    monkeypatch.setattr(shadow.Sink, "_append", fails)
    await run.detector.poll()
    await run.detector.step()
    assert await rows(rig, q.signals) == [] and await rows(rig, q.decisions) == []
    monkeypatch.setattr(shadow.Sink, "_append", append)
    await work(run)
    assert await rows(rig, q.signals)


async def test_a_lost_event_is_found_and_a_short_run_has_no_result(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    short = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert (short["state"], short["reason"]) == ("NOT_RUN", "RUN_SHORTER_THAN_WINDOW")
    await watch(rig, run, rig.now + timedelta(hours=1))  # it looks until its end
    await run.finish("FINISHED", None)
    told = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    events = told["events"]
    assert events["complete"] is True and events["lost"] == 0 and events["in_the_source"] > 0
    assert events["noted"] == events["handled"] >= events["in_the_source"]
    assert events["imported_history"] > 0  # named, and no gap
    assert told["seconds"]["receipt_to_confirmed"]["n"] == told["signals"]["found"] > 0
    assert told["signals"]["unconfirmed"] == 0 and told["signals"]["found_in_time"] > 0
    assert events["open_at_the_end"] == 0
    async with rig.store.begin() as session:  # as if one had never been noted
        newest = select(q.events).order_by(q.events.c.stamp.desc(), q.events.c.event)
        fresh = consensus_market()[-1]["signature"]
        one = (await session.execute(newest.where(q.events.c.event.startswith(fresh)))).one()
        await session.execute(
            q.events.delete().where(q.events.c.event == one.event, q.events.c.mint == one.mint)
        )
    told = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert told["events"]["lost"] == 1 and told["events"]["complete"] is False
    with pytest.raises(ValueError, match="WINDOW"):
        await shadow.evaluate(rig.store, rig.source, None, run.run_id, 2)


@pytest.mark.parametrize(
    ("guard", "used", "reason"),
    [
        ({"more_memory_mb": 10}, replace(CALM, memory_mb=200.0), "GUARD:MEMORY"),
        ({"read_ms": 0.0}, CALM, "GUARD:SOURCE_SLOW"),
        ({"waiting_seconds": -1.0}, CALM, "GUARD:BACKLOG"),
    ],
)
async def test_a_guard_ends_only_this_run(
    rig: Rig, guard: dict[str, float], used: shadow.Usage, reason: str
) -> None:
    seen = [CALM]
    run = rig.run(guards=shadow.Guards(**guard), measure=lambda: seen[-1])
    stop = asyncio.Event()
    await rig.arrive(rig.now)
    original = run.start

    async def start() -> detect.Detector:
        found = await original()
        seen.append(used)
        return found

    run.start = start  # type: ignore[method-assign]
    ended = await asyncio.wait_for(run.go(stop, beat_seconds=0.01), 20)
    assert ended == f"ENDED_BY_GUARD:{reason}" and not stop.is_set()
    (row,) = await rows(rig, q.runs)
    assert (row.state, row.reason) == ("ENDED_BY_GUARD", reason) and row.finished_at is not None
    (held,) = await rows(rig, q.lease)
    assert held.run_id is None  # the next one may write


def test_the_reserve_is_the_one_of_the_backup_and_counts_in_gib(tmp_path: Path) -> None:
    config = Config(tmp_path, tmp_path, ())
    for total in (100 * GIB, 716 * GIB, 4_000 * GIB):
        assert room.Reserve().of(total) == reserve(config, total) >= 40 * GIB
    need = shadow.Guards().growth(0.0)
    assert need == 1_000_000_000 + GIB  # what the store may hold, and what goes beside it
    assert shadow.Guards().growth(400.0) == 600_000_000 + GIB
    assert shadow.Guards().growth(2_000.0) == GIB
    assert places(41.95).short(need) is None
    # 42 GB are 39.1 GiB: counted in the wrong unit they would pass.
    assert places(42e9 / GIB).short(0) == "FREE_DISK:source"
    assert places(20e9 / GIB).short(0) == "FREE_DISK:source"
    shown = places(42e9 / GIB).told()[0]
    assert (shown["free_gib"], shown["reserve_gib"]) == (39.12, 40.0)
    assert places(40.0).short(0) is None and places(40.0).short(1) == "ROOM_FORECAST:source"
    assert places(39.999).short(0) == "FREE_DISK:source"
    assert places(199.0, total=4_000.0).short(0) == "FREE_DISK:source"  # five percent are more


@pytest.mark.parametrize("name", room.REQUIRED)
def test_room_elsewhere_does_not_hide_a_full_place(name: str) -> None:
    assert places(**{name: 12.0}).short(0) == f"FREE_DISK:{name}"
    assert places(**{name: 41.0}).short(2 * GIB) == f"ROOM_FORECAST:{name}"
    assert places(**{name: None}).short(0) == f"ROOM_UNKNOWN:{name}"
    left = room.Room(tuple(p for p in places().places if p.name != name))
    assert left.short(0) == f"ROOM_UNKNOWN:{name}"
    assert room.Room().short(0) == "ROOM_UNKNOWN:source"


def test_the_places_are_measured_where_they_are(tmp_path: Path) -> None:
    for name in room.REQUIRED:
        (tmp_path / name).mkdir()
    paths = {name: tmp_path / name for name in room.REQUIRED}
    assert {p.name: p.problem for p in room.look(paths).places} == {
        **dict.fromkeys(room.REQUIRED), "source": "NO_DATABASE_THERE", "store": "NO_DATABASE_THERE",
    }  # fmt: skip
    for name in room.CLUSTERS:
        (paths[name] / "PG_VERSION").write_text("17\n")
    found = room.look(paths)
    real: Space = space(tmp_path)
    for place in found.places:
        assert place.problem is None and place.total == real.total
        assert place.free is not None and abs(place.free - real.free) < GIB
    # A missing one is not measured at its parent, as the backup does for its own target.
    gone = room.look({**paths, "state": tmp_path / "away" / "deeper"})
    assert gone.short(0) == "ROOM_UNKNOWN:state"
    assert {"name": "state", "problem": "MISSING", "free_gib": None, "reserve_gib": None} in (
        gone.told()
    )


def test_what_the_operator_wrote_can_only_be_stricter(tmp_path: Path) -> None:
    own = room.Reserve()
    assert room.reserve(None) == room.reserve(tmp_path) == own
    written = tmp_path / "settings.json"
    for text_, wanted in (
        ("not json", own), ("[]", own), (json.dumps({"reserve_bytes": "60"}), own),
        (json.dumps({"reserve_bytes": 20 * GIB, "reserve_percent": 1}), own),
        (json.dumps({"reserve_bytes": 60 * GIB, "reserve_percent": 10}),
         room.Reserve(60 * GIB, 10.0)),
        (json.dumps({"reserve_bytes": True, "reserve_percent": None}), own),
    ):  # fmt: skip
        written.write_text(text_)
        assert room.reserve(tmp_path) == wanted
        assert room.look({"backup": tmp_path}).reserve == wanted


@pytest.mark.parametrize(
    ("found", "why"),
    [
        (places(12.0), "FREE_DISK:source"), (places(backup=39.0), "FREE_DISK:backup"),
        (places(41.0), "ROOM_FORECAST:source"), (places(logs=None), "ROOM_UNKNOWN:logs"),
        (room.Room(), "ROOM_UNKNOWN:source"),
    ],
)  # fmt: skip
async def test_without_room_nothing_is_started_nor_written(
    rig: Rig, found: room.Room, why: str
) -> None:
    before = await rows(rig, q.lease)
    with pytest.raises(shadow.ShadowRefused, match=why):
        await rig.run(room=lambda: found).go(asyncio.Event(), beat_seconds=0.01)
    assert await rows(rig, q.runs) == [] and await rows(rig, q.lease) == before


async def test_a_run_that_was_not_told_where_to_look_does_not_start(rig: Rig) -> None:
    run = shadow.Run(rig.store, rig.source, "c" * 40, 1.0, clock=rig.clock, check=_no_check)
    with pytest.raises(shadow.ShadowRefused, match="ROOM_UNKNOWN:source"):
        await run.start()


@pytest.mark.parametrize(
    ("later", "why"),
    [
        (places(temporary=39.9), "GUARD:FREE_DISK:temporary"),
        (places(40.5), "GUARD:ROOM_FORECAST:source"),
        (places(store=None), "GUARD:ROOM_UNKNOWN:store"),
    ],
)  # fmt: skip
async def test_a_run_ends_when_a_place_fills_or_is_gone(
    rig: Rig, later: room.Room, why: str
) -> None:
    seen = [places()]
    run = rig.run(room=lambda: seen[-1])
    await run.start()
    assert await work(run) is None
    seen.append(later)
    assert await work(run) == why
    told = run.status()["resources"]["room"]
    assert [p["name"] for p in told] == list(room.REQUIRED)


async def test_it_ends_when_asked_and_when_its_time_is_over(rig: Rig) -> None:
    stop = asyncio.Event()
    stop.set()
    assert await rig.run().go(stop, beat_seconds=0.01) == "STOPPED:ASKED"
    ended = await asyncio.wait_for(
        rig.run(hours=0.00001).go(asyncio.Event(), beat_seconds=0.01), 20
    )
    assert ended == "FINISHED"
    for hours in (0, 169):
        with pytest.raises(shadow.ShadowRefused, match="RUN_LENGTH"):
            await rig.run(hours=hours).start()


def test_an_event_given_up_is_named_and_moves_the_mark() -> None:
    tracker = shadow.Tracker()
    tracker.told([("m", LAST, ("s", "0"))], LAST)
    assert tracker.safe(LAST + timedelta(hours=1)) == LAST
    late = LAST + shadow.GIVE_UP + timedelta(seconds=1)
    tracker.give_up("other", late, late)
    tracker.give_up("m", LAST - timedelta(seconds=1), late)  # tried before it came
    assert tracker.pending  # the detector still tries
    tracker.give_up("m", late, late)
    assert tracker.counts["given_up"] == 1 and not tracker.pending
    assert [v[3] for v in tracker.handled.values()] == ["GIVEN_UP"]


# ------------------------------------------- what an independent review found, once each


class Kill(BaseException):
    """The process ends here."""


async def reading(rig: Rig, stamp: datetime) -> str:
    key = f"reading-{stamp.timestamp()}"
    async with rig.source.begin() as session:
        await session.execute(
            insert(t.market_security).values(
                evidence_key=key, chain="solana", mint=consensus_market()[0]["mint"],
                known_at=stamp, source_key="observe:fixture", verdict="PASS", reasons=[],
                facts=dict(FACTS), rules_version="x", recorded_at=stamp, is_fixture=False,
            )
        )  # fmt: skip
    rig.writes.clear()
    return key


async def test_a_market_that_can_never_be_read_is_given_up_and_ends_no_run(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    good, tried = run.feed.load, 0

    async def bad(_: str) -> Any:
        nonlocal tried
        tried += 1
        raise RuntimeError("never")

    run.feed.load = bad  # type: ignore[method-assign]
    began = rig.now
    while rig.now - began < timedelta(minutes=10):  # nothing else happens in all this time
        assert await work(run) is None
        rig.now += timedelta(seconds=5)
    assert run.detector is not None and run.detector.counts["given_up"] == 1
    assert 5 < tried < shadow.Guards().faults  # later and later, and not as if all were away
    assert run.tracker.counts["given_up"] > 0 and not run.tracker.pending
    assert {e.state for e in await rows(rig, q.events)} == {"GIVEN_UP"}
    await run.finish("FINISHED", None)
    # The next run does not hang on it again.
    second = rig.run()
    await second.start()
    second.feed.load = good  # type: ignore[method-assign]
    assert await work(second) is None and not second.tracker.pending


async def test_one_failed_try_after_a_long_wait_gives_nothing_up(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    good, first = run.feed.load, True

    async def once(mint: str) -> Any:
        nonlocal first
        if first:
            first = False
            raise ConnectionError("once")
        return await good(mint)

    run.feed.load = once  # type: ignore[method-assign]
    assert run.detector is not None
    await run.detector.poll()
    rig.now += shadow.GIVE_UP + timedelta(seconds=5)  # it waited in the queue
    await run.detector.step()
    await work(run)
    assert not run.detector.counts["given_up"] and await rows(rig, q.signals)


async def test_what_came_after_the_last_try_is_not_given_up_with_the_rest(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    good = run.feed.load

    async def bad(_: str) -> Any:
        raise ConnectionError("away")

    run.feed.load = bad  # type: ignore[method-assign]
    detector = run.detector
    assert detector is not None
    began = rig.now
    while rig.now - began < shadow.GIVE_UP - timedelta(seconds=3):
        await work(run)
        rig.now += timedelta(seconds=1)
    await work(run)
    (held,) = detector.failed.values()  # and it is not its turn again within a second
    held.again = max(held.again or rig.now, rig.now + timedelta(seconds=1))
    fresh = await reading(rig, rig.now)
    await detector.poll()
    assert detector.failed and next(iter(detector.failed.values())).news
    run.feed.load = good  # type: ignore[method-assign]
    rig.now += timedelta(seconds=5)  # over, before the next try would have been due
    await work(run)
    state = {e.event: e.state for e in await rows(rig, q.events)}
    assert state[f"{detect.READING}|{fresh}"] == "HANDLED"
    assert await rows(rig, q.signals) and not run.tracker.pending


async def failing_until(rig: Rig, run: Any, seconds: int, every: int) -> list[str | None]:
    """One market fails for good while it goes on trading; what each beat says."""
    told = []
    for n in range(seconds):
        if n % every == 0:
            await reading(rig, rig.now)
        await work(run)
        told.append(await run.beat())
        rig.now += timedelta(seconds=1)
    return told


async def test_a_market_that_fails_while_it_trades_is_given_up_all_the_same(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    tries = 0

    async def bad(_: str) -> Any:
        nonlocal tries
        tries += 1
        raise ConnectionError("away")

    run.feed.load = bad  # type: ignore[method-assign]
    assert run.detector is not None
    run.guards = replace(run.guards, faults=1_000)  # others that go well would end the streak
    told = await failing_until(rig, run, 330, 1)
    # Every new row kept what was known of the failed tries: ever later, and then given up.
    assert run.detector.counts["given_up"] == 1 and tries < 30
    assert not any(told)


async def test_a_market_that_fails_after_a_long_wait_does_not_end_the_run(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None
    await run.detector.poll()
    rig.now += timedelta(seconds=70)  # its turn comes late

    async def bad(_: str) -> Any:
        raise ConnectionError("away")

    run.feed.load = bad  # type: ignore[method-assign]
    run.guards = replace(run.guards, faults=1_000)
    told = await failing_until(rig, run, 250, 1_000)
    assert run.detector.counts["given_up"] == 1 and not any(told)
    # One read that hangs is still seen, also of a market that failed before.
    item = detect._Item(detect.Change("m", frozenset()), rig.now, 1, tries=3)
    begun = rig.now - timedelta(seconds=400)
    run.detector.trying = item, begun
    assert run.detector.waits_since("m", rig.now) == begun


async def test_a_store_that_hangs_at_the_start_keeps_nobody(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hangs(self: Any) -> Any:
        await asyncio.sleep(3_600)

    monkeypatch.setattr(shadow.Run, "start", hangs)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(rig.run(start_limit=0.05).go(asyncio.Event()), 2)


async def test_a_signal_is_ended_once_whoever_notices(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    assert run.detector is not None and run.detector.waiting
    rig.now += timedelta(hours=1)
    assert await run.sink.end_overdue(()) > 0
    await run.detector.expire()
    ends = [d.key for d in await rows(rig, q.decisions) if d.state == str(State.EXPIRED)]
    assert ends and len(ends) == len(set(ends))


async def test_a_store_that_hangs_keeps_nobody(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    run = rig.run(guards=shadow.Guards(waiting_seconds=0.2), end_seconds=0.1, beat_limit=0.1)

    async def hangs(self: Any, *_: Any) -> Any:
        while True:  # not even its own end comes
            try:
                await asyncio.sleep(3)
                return None
            except asyncio.CancelledError:
                continue

    monkeypatch.setattr(shadow.Run, "beat", hangs)
    monkeypatch.setattr(shadow.Run, "finish", hangs)
    ended = await asyncio.wait_for(run.go(asyncio.Event(), beat_seconds=0.01), 2.5)
    assert ended == "ENDED_BY_GUARD:GUARD:STORE_AWAY:END_NOT_STORED"
    (row,) = await rows(rig, q.runs)
    assert row.state == "RUNNING"  # the next one names it BROKEN_OFF


async def test_what_was_read_and_not_gone_through_at_the_end_is_not_lost(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    assert run.detector is not None and run.began is not None
    await watch(rig, run, run.began + timedelta(minutes=59, seconds=50))
    await reading(rig, rig.now)
    await run.detector.poll()  # and then its time is over
    rig.now = run.began + timedelta(hours=1)
    await run.beat()
    await run.finish("FINISHED", None)
    told = (await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1))["events"]
    assert told["lost"] == 0 and told["open_at_the_end"] > 0 and told["complete"] is None


async def test_only_faults_in_a_row_end_a_run(rig: Rig) -> None:
    run = rig.run(guards=shadow.Guards(faults=3))
    await run.start()
    await rig.arrive(rig.now)
    assert await work(run) is None
    assert run.detector is not None
    run.detector.counts["failed:OperationalError"] = 500  # long over
    assert await run.beat() is None
    good = run.feed.load

    async def away(_: str) -> Any:
        raise ConnectionError("away")

    run.feed.load = away  # type: ignore[method-assign]
    for n in range(3):
        run.detector.queue[f"m{n}"] = detect._Item(detect.Change(f"m{n}", frozenset()), rig.now, n)
        assert await run.beat() is None
        await run.detector.step()
    assert await run.beat() is None  # so many at once are one moment
    rig.now += timedelta(seconds=299)
    run.detector.failed.clear()
    await run.detector.poll()
    assert await run.beat() is None  # and nothing has failed since
    rig.now += timedelta(seconds=2)
    run.detector.queue["m3"] = detect._Item(detect.Change("m3", frozenset()), rig.now, 3)
    await run.detector.step()
    assert await run.beat() == "GUARD:FAULTS"  # it goes on
    run.feed.load = good  # type: ignore[method-assign]
    run.detector.failed.clear()
    await reading(rig, rig.now)
    assert await work(run) is None and not run.detector.failing


async def test_a_read_that_never_returns_keeps_nobody(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = asyncio.Event()

    async def hangs(self: Any, mint: str) -> Any:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(shadow.Feed, "load", hangs)
    await rig.arrive(rig.now)
    run = rig.run(guards=shadow.Guards(waiting_seconds=0.3), end_seconds=0.1)
    real = run.start

    async def start() -> detect.Detector:
        found = await real()
        found.mark -= timedelta(minutes=1)
        return found

    run.start = start  # type: ignore[method-assign]
    ended = await asyncio.wait_for(run.go(asyncio.Event(), beat_seconds=0.02), 20)
    assert entered.is_set() and ended == "ENDED_BY_GUARD:GUARD:BACKLOG"
    (row,) = await rows(rig, q.runs)
    assert row.state == "ENDED_BY_GUARD" and row.status["counts"]["cancelled"] == 1
    (held,) = await rows(rig, q.lease)
    assert held.run_id is None


async def test_a_signal_counts_from_its_own_storing_and_not_from_the_first(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, paper = detect.judge, False

    def judge(candidate: Any, loaded: Any, now: datetime) -> Any:
        found = real(candidate, loaded, now)
        if paper:
            found = [*found[:-1], replace(found[-1], state=State.PAPER_SIGNAL, reason="ALL")]
        return found

    monkeypatch.setattr(detect, "judge", judge)
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    (first, *_) = await rows(rig, q.signals)
    assert first.confirmed_at is not None and first.state == str(State.WAITING_FOR_EVIDENCE)
    assert run.detector is not None
    assert run.began is not None
    paper, rig.now = True, utc(first.valid_until) - timedelta(seconds=5)
    confirm = run.sink._confirmed

    async def slow(keys: Any) -> None:  # the commit takes until after its end; then it dies
        rig.now += timedelta(seconds=30)
        raise Kill

    run.sink._confirmed = slow  # type: ignore[method-assign]
    item = detect._Item(detect.Change(first.mint, frozenset()), rig.now, 0)
    run.detector.queue[first.mint] = item
    with pytest.raises(Kill):
        await run.detector.step()
    run.sink._confirmed = confirm  # type: ignore[method-assign]
    ((state, unseen),) = {
        (s.state, any(d.confirmed_at is None for d in await rows(rig, q.decisions)))
        for s in await rows(rig, q.signals) if s.state == str(State.PAPER_SIGNAL)
    }  # fmt: skip
    assert (state, unseen) == (str(State.PAPER_SIGNAL), True)
    paper, rig.now = False, rig.now + timedelta(hours=2)
    second = rig.run()
    await second.start()
    await work(second)
    ends = {s.state for s in await rows(rig, q.signals)}
    assert ends == {str(State.EXPIRED)}  # it was never seen to be stored in time
    assert all(d.confirmed_at is not None for d in await rows(rig, q.decisions))
    async with rig.store.begin() as session:  # as if it had died only after an hour
        await session.execute(
            update(q.runs)
            .where(q.runs.c.run_id == run.run_id)
            .values(heartbeat_at=q.runs.c.ends_at, status={
                **run.status(), "last_look": (run.began + timedelta(hours=1)).isoformat(),
            })
        )  # fmt: skip
    told = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    signals = told["signals"]
    assert signals["found_in_time"] > 0  # the finding was, ...
    # ... this not: only a later run saw that it was stored.
    assert (signals["paper_signals"], signals["paper_signals_in_time"]) == (0, 0)
    assert signals["unconfirmed"] == 1


async def test_an_open_signal_ends_though_its_trigger_is_never_found_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    assert str(State.WAITING_FOR_EVIDENCE) in {s.state for s in await rows(rig, q.signals)}
    monkeypatch.setattr(detect, "triggers", lambda *_: [])  # the wallet groups have changed
    before = len(await rows(rig, q.decisions))
    rig.now += timedelta(hours=1)
    second = rig.run()
    await second.start()
    assert {s.state for s in await rows(rig, q.signals)} <= {
        str(State.EXPIRED), str(State.REJECTED),
    }  # fmt: skip
    decided = await rows(rig, q.decisions)
    assert len(decided) > before
    assert any(str(d.reason).startswith(shadow.AWAY) for d in decided)
    assert await second.sink.unfinished() == []
    await work(second)
    assert len(await rows(rig, q.decisions)) == len(decided)  # once


async def test_a_security_reading_that_came_late_is_found_missing(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    seen = await reading(rig, rig.now)
    await work(run)
    stamp = rig.now
    rig.now += timedelta(minutes=5)  # committed only now, behind the mark and its overlap
    assert run.detector is not None
    run.detector.mark = rig.now
    lost = await reading(rig, stamp)
    await work(run)
    run.gaps.clear()  # the five minutes were put forward by this test
    await watch(rig, run, rig.now + timedelta(hours=1))
    await run.finish("FINISHED", None)
    noted = {e.event for e in await rows(rig, q.events)}
    assert f"{detect.READING}|{seen}" in noted and f"{detect.READING}|{lost}" not in noted
    told = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert (told["events"]["lost"], told["events"]["complete"]) == (1, False)


async def test_what_came_after_the_last_look_is_open_and_stays_so(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    assert run.began is not None
    await watch(rig, run, run.began + timedelta(hours=1))
    await reading(rig, rig.now - timedelta(milliseconds=300))
    await run.beat()
    await run.finish("FINISHED", None)
    first = (await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1))["events"]
    assert (first["lost"], first["open_at_the_end"], first["complete"]) == (0, 1, None)
    second = rig.run()
    await second.start()
    await work(second)  # it takes it up ...
    again = (await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1))["events"]
    assert again == first  # ... and what is said of the first run stays


async def test_the_source_cannot_be_written_whatever_it_was_opened_with(rig: Rig) -> None:
    async with shadow.read_only(rig.source)() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL only")
        with pytest.raises(DBAPIError, match="read-only"):
            await session.execute(t.market_security.delete())


async def test_a_store_that_is_not_isolated_is_refused_at_the_start(rig: Rig) -> None:
    async def refuses(_: Any) -> None:
        raise shadow.ShadowRefused("holds another store")

    with pytest.raises(shadow.ShadowRefused, match="another store"):
        await rig.run(check=refuses).start()
    assert await rows(rig, q.runs) == []


@pytest.mark.parametrize(
    "url",
    [
        "", "nonsense", "sqlite+aiosqlite:///shadow.db",
        "postgresql+asyncpg:///solana_signal_intel_x", "postgresql+asyncpg:///shadow",
    ],
)  # fmt: skip
def test_only_a_store_named_for_it_is_taken(url: str) -> None:
    with pytest.raises(shadow.ShadowRefused):
        shadow.database_url({shadow.URL_ENV: url})
    good = "postgresql+asyncpg:///solana_signal_shadow_x"
    assert shadow.database_url({shadow.URL_ENV: good}) == good
    with pytest.raises(shadow.ShadowRefused, match="another store"):
        shadow.database_url({shadow.URL_ENV: good, "SOLANA_SIGNAL_DATABASE_URL": good})


def test_nothing_of_the_operation_knows_the_shadow_run() -> None:
    root = Path(shadow.__file__).parents[2]
    named = subprocess.run(
        ["grep", "-rlE", "efficiency.* import .*shadow|efficiency\\.shadow", str(root)],
        capture_output=True, text=True, check=False,
    ).stdout.split()  # fmt: skip
    assert {Path(p).name for p in named if p.endswith(".py")} == {"shadow.py"}
    assert not shadow.configured()
    tables = {x.name for x in q.TABLES}
    assert all(name.startswith("sh_") for name in tables)  # none of another store


# ------------------------------------------ what the review of 1 January 2027 found


async def closed(rig: Rig, run: shadow.Run) -> dict[str, Any]:
    assert run.began is not None
    await watch(rig, run, run.began + timedelta(hours=1, seconds=5))
    await run.finish("FINISHED", None)
    return await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)


async def test_waiting_for_evidence_is_no_decision(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    told = await closed(rig, run)
    states = {(d.seq, d.state) for d in await rows(rig, q.decisions)}
    assert states == {(1, str(State.WAITING_FOR_EVIDENCE)), (2, str(State.EXPIRED))}
    signals = told["signals"]
    assert signals["found_in_time"] == signals["never_decided"] == signals["found"] == 1
    assert (signals["decided"], signals["decided_in_time"]) == (0, 0)
    assert told["seconds"]["receipt_to_last_decision"]["n"] == 0
    assert signals["by_state"] == {str(State.EXPIRED): 1}


async def test_what_was_given_up_or_never_came_is_not_complete(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)

    async def bad(_: str) -> Any:
        raise RuntimeError("never")

    run.feed.load = bad  # type: ignore[method-assign]
    told = (await closed(rig, run))["events"]
    assert told["given_up"] > 0 and told["lost"] == 0 and told["complete"] is False
    second = rig.run()
    await second.start()
    nothing = (await closed(rig, second))["events"]
    assert nothing["in_the_source"] == 0 and nothing["complete"] is None


def beating(run: shadow.Run) -> asyncio.Event:
    """Set with the first beat of a run that goes by itself."""
    real, first = run.beat, asyncio.Event()

    async def beat() -> str | None:
        first.set()
        return await real()

    run.beat = beat  # type: ignore[method-assign]
    return first


async def test_a_clock_put_forward_is_no_time_watched(rig: Rig) -> None:
    run = rig.run(hours=168.0, tick=time.monotonic)
    first = beating(run)
    task = asyncio.create_task(run.go(asyncio.Event(), beat_seconds=0.02))
    await asyncio.wait_for(first.wait(), 10)
    rig.now += timedelta(hours=169)
    assert await asyncio.wait_for(task, 20) == "FINISHED"
    told = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 168)
    assert (told["state"], told["reason"]) == ("NOT_RUN", "WINDOW_NOT_WATCHED")
    assert told["watched"]["share"] < 0.01 and "events" not in told


async def test_a_pause_is_named_and_a_short_one_leaves_the_window(rig: Rig) -> None:
    for pause, state in ((29, "MEASURED"), (35, "MEASURED"), (600, "NOT_RUN")):
        run = rig.run()
        await run.start()
        await work(run)
        rig.now += timedelta(seconds=pause)
        await work(run)
        told = await closed(rig, run)
        assert told["state"] == state
        assert told["watched"]["gaps"] == (pause > 30)
    (_, _, last) = sorted(await rows(rig, q.runs), key=lambda r: r.started_at)
    assert last.status["gaps"]["seconds"] == pytest.approx(600, abs=1)
    assert shadow.watched({}, LAST, rig.now)["share"] is None  # not noted is not watched


async def test_a_look_that_hangs_ends_the_run_though_nothing_waits(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    assert await work(run) is None
    rig.now += timedelta(seconds=299)
    assert await run.beat() is None
    rig.now += timedelta(seconds=2)
    assert await run.beat() == "GUARD:NOT_LOOKING"


async def test_every_read_ends_and_is_measured_also_one_that_fails(rig: Rig) -> None:
    run = rig.run()
    await run.start()
    assert run.detector is not None
    run.feed.limit = 0.02
    good = run.feed.source

    class Hangs:
        async def __aenter__(self) -> Any:
            await asyncio.Event().wait()

        async def __aexit__(self, *_: Any) -> bool:
            return False

    for n in range(2 * shadow.FAILING[0]):
        run.feed.source = Hangs if n % 2 else good  # type: ignore[assignment]
        if n % 2:
            with pytest.raises(TimeoutError):
                await run.detector.poll()
        else:
            await run.detector.poll()
    run.feed.source = good
    polls = run.status()["milliseconds"]["poll"]
    assert (polls["count"], polls["failed"]) == (40, 20) and polls["p95"] >= 20
    # So many within seconds are an outage, and early in a run a large share of all reads.
    assert await run.beat() is None
    begun, *rest = run.feed.recent
    bad = next(x for x in rest if x[1])
    long = run.guards.waiting_seconds
    run.feed.recent = deque([(begun[0] - long, *bad[1:]), *rest])
    assert await run.beat() == "GUARD:READS_FAIL"  # though none failed twice in a row
    run.feed.recent.clear()
    assert await run.beat() is None


async def test_a_source_that_is_away_is_asked_ever_more_rarely(rig: Rig) -> None:
    run, asked = rig.run(), 0
    detector = await run.start()

    async def away(_: datetime) -> Any:
        nonlocal asked
        asked += 1
        raise ConnectionRefusedError("restart")

    good, run.feed.rows = run.feed.rows, away  # type: ignore[method-assign]
    halt = asyncio.Event()
    task = asyncio.create_task(detector.run(halt, poll_seconds=0.01))
    await asyncio.sleep(1.0)
    assert asked == 1  # the next one after two seconds, then four
    rig.now += timedelta(seconds=60)  # as long as a restart takes
    assert await run.beat() is None
    run.feed.rows = good  # type: ignore[method-assign]
    await asyncio.sleep(1.5)
    assert detector.polled_at is not None and detector.streak["poll"] == 0
    assert "poll" not in detector.failing
    halt.set()
    await task


async def test_after_a_long_pause_it_begins_at_the_present_and_says_what_it_left(rig: Rig) -> None:
    first = rig.run()
    await first.start()
    await work(first)
    await first.finish("STOPPED", "ASKED")
    left = datetime.fromisoformat(first.status()["looked_until"])
    rig.now += timedelta(days=21)
    second = rig.run()
    detector = await second.start()
    assert detector.mark == second.began - shadow.LOOK_BACK  # type: ignore[operator]
    assert shadow.LOOK_BACK >= timedelta(minutes=15) + detect.OVERLAP
    skipped = second.status()["skipped"]
    assert [datetime.fromisoformat(x) for x in skipped] == [left - detect.OVERLAP, detector.mark]
    await work(second)
    await second.finish("STOPPED", "ASKED")
    third = rig.run()
    await third.start()
    assert third.status()["skipped"] is None  # a moment later nothing is left out


async def test_much_work_after_a_long_calm_is_noticed(rig: Rig) -> None:
    used = [CALM]
    run = rig.run(hours=168.0, measure=lambda: used[-1])
    await run.start()
    assert await work(run) is None
    for step in (*[3_600] * 20, *[60] * 15):  # a day passes, calmly
        rig.now += timedelta(seconds=step)
        await work(run)
    for minute in range(1, 12):
        rig.now += timedelta(minutes=1)
        used.append(replace(CALM, processor_seconds=57.0 * minute))
        ended = await work(run)
        if ended is not None:
            break
    assert ended == "GUARD:PROCESSOR" and minute <= 6
    assert run.status()["resources"]["processor_share_whole"] < 0.02


async def test_a_run_that_is_cancelled_did_not_finish(rig: Rig) -> None:
    run = rig.run(hours=168.0)
    first = beating(run)
    task = asyncio.create_task(run.go(asyncio.Event(), beat_seconds=0.02))
    await asyncio.wait_for(first.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (row,) = await rows(rig, q.runs)
    assert (row.state, row.reason) == ("FAILED", "INTERRUPTED")


async def test_a_later_run_changes_nothing_of_an_earlier_one(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, paper = detect.judge, False

    def judge(candidate: Any, loaded: Any, now: datetime) -> Any:
        found = real(candidate, loaded, now)
        if paper:
            found = [*found[:-1], replace(found[-1], state=State.PAPER_SIGNAL, reason="ALL")]
        return found

    monkeypatch.setattr(detect, "judge", judge)
    run = rig.run()
    await run.start()
    assert run.began is not None
    await watch(rig, run, run.began + timedelta(minutes=59, seconds=30))
    await rig.arrive(rig.now)
    async with rig.source.begin() as session:  # the same market, an hour later
        late = rig.now - LAST - timedelta(seconds=1)
        for row in (await session.execute(select(t.trades))).all():
            await session.execute(
                update(t.trades)
                .where(t.trades.c.signature == row.signature,
                       t.trades.c.event_index == row.event_index)
                .values(event_time=utc(row.event_time) + late)
            )  # fmt: skip
    await watch(rig, run, run.began + timedelta(hours=1))
    await run.finish("FINISHED", None)
    before = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert before["signals"]["found"] > 0 and before["signals"]["paper_signals"] == 0
    paper = True
    second = rig.run()
    await second.start()
    await work(second)
    assert str(State.PAPER_SIGNAL) in {d.state for d in await rows(rig, q.decisions)}
    after = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert after == before


async def test_what_only_a_later_run_confirms_is_not_the_earlier_ones(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = rig.run()
    await run.start()
    assert run.began is not None and run.detector is not None
    await watch(rig, run, run.began + timedelta(minutes=59, seconds=55))
    await rig.arrive(rig.now)
    await moved(rig, rig.now - LAST - timedelta(seconds=1))

    async def away(_keys: Any) -> None:
        raise ConnectionError("between the commit and its confirmation")

    monkeypatch.setattr(run.sink, "_confirmed", away)
    await run.detector.poll()
    while run.detector.queue:
        await run.detector.step()
    rig.now = max(rig.now, run.began + timedelta(hours=1, seconds=1))
    await run.detector.poll()
    await run.finish("FINISHED", None)
    before = await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1)
    assert before["signals"]["unconfirmed"] == before["signals"]["found"] > 0
    second = rig.run()
    await second.start()
    await work(second)
    assert all(x.confirmed_at is not None for x in await rows(rig, q.signals))
    assert await shadow.evaluate(rig.store, rig.source, None, run.run_id, 1) == before


async def moved(rig: Rig, by: timedelta) -> None:
    async with rig.source.begin() as session:
        for row in (await session.execute(select(t.trades))).all():
            await session.execute(
                update(t.trades)
                .where(t.trades.c.signature == row.signature,
                       t.trades.c.event_index == row.event_index)
                .values(event_time=utc(row.event_time) + by)
            )  # fmt: skip


async def test_a_run_whose_lease_is_gone_writes_no_end(rig: Rig) -> None:
    """It hung, another one took over and ended it: what it still holds is the other's."""
    first = rig.run()
    await first.start()
    await work(first)
    rig.now += timedelta(seconds=70)
    second = rig.run()
    await second.start()
    await work(second)
    rig.now += timedelta(seconds=2)
    await reading(rig, rig.now)
    assert first.detector is not None and second.began is not None
    await first.detector.poll()
    while first.detector.queue:
        await first.detector.step()
    with pytest.raises(shadow.LeaseLost):
        await first.finish("STOPPED", "ASKED")
    states = {r.run_id: r.state for r in await rows(rig, q.runs)}
    assert states == {first.run_id: "BROKEN_OFF", second.run_id: "RUNNING"}
    assert first.run_id not in {e.run_id for e in await rows(rig, q.events)}
    await watch(rig, second, second.began + timedelta(hours=1, seconds=5))
    await second.finish("FINISHED", None)
    told = await shadow.evaluate(rig.store, rig.source, None, second.run_id, 1)
    assert (told["events"]["lost"], told["events"]["noted"]) == (0, 1)


async def test_a_stop_after_the_lease_went_is_told_as_what_it_is(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, stop = rig.run(), asyncio.Event()
    real = run.beat

    async def beat() -> str | None:
        found = await real()
        if not stop.is_set():
            async with rig.store.begin() as session:
                await session.execute(update(q.lease).values(run_id="another"))
                await session.execute(update(q.runs).values(state="BROKEN_OFF"))
            stop.set()
        return found

    monkeypatch.setattr(run, "beat", beat)
    assert await run.go(stop, beat_seconds=0.01) == "FAILED:LEASE_LOST"
    assert [r.state for r in await rows(rig, q.runs)] == ["BROKEN_OFF"]
    assert [r.run_id for r in await rows(rig, q.lease)] == ["another"]


def test_gaps_after_a_window_take_nothing_from_it() -> None:
    hour = timedelta(hours=1)

    def told(first: timedelta, more: int, until: timedelta = hour) -> dict[str, Any]:
        times = [
            [(LAST + first + n * timedelta(minutes=10) + timedelta(seconds=s)).isoformat()
             for s in (0, 31)]
            for n in range(5)
        ]  # fmt: skip
        status = {
            "gaps": {"times": times, "more": more},
            "last_look": (LAST + 99 * hour).isoformat(),
        }
        return shadow.watched(status, LAST, LAST + until)

    assert told(2 * hour, 7)["share"] == 1.0 and told(2 * hour, 7)["gaps"] == 0
    assert told(timedelta(0), 0)["gaps"] == 5
    for missing in (told(timedelta(0), 7), told(2 * hour, 7, 9 * hour)):  # one may lie within it
        assert missing["share"] is None and missing["gaps"] == 12


async def test_a_signal_at_the_edge_is_dated_the_same_way_on_both_sides(
    rig: Rig, tmp_path: Path
) -> None:
    """The operation counts from the last trade it used, which may come after the trigger."""
    await rig.arrive(rig.now)
    run = rig.run()
    await run.start()
    await work(run)
    (own,) = await rows(rig, q.signals)
    assert run.began is not None
    edge = run.began + timedelta(hours=1)
    async with rig.store.begin() as session:
        await session.execute(
            update(q.signals).values(
                signal_at=edge - timedelta(seconds=2),
                received_at=edge - timedelta(seconds=1),
                seen_at=edge,
                candidate={
                    **own.candidate,
                    "available_at": (edge + timedelta(seconds=2)).isoformat(),
                },
            )
        )
    await watch(rig, run, edge + timedelta(seconds=5))
    await run.finish("FINISHED", None)
    o = shadow.operation.signals
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'edge.db'}",
        execution_options={"schema_translate_map": {o.schema: None}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(lambda c: o.create(c))
        await connection.execute(
            insert(o).values(
                key=own.key, strategy="D", variant="x", rules_version="x", mint=own.mint,
                venue="x", signal_at=edge - timedelta(seconds=2), episode="x", trigger="x",
                available_at=edge + timedelta(seconds=2), document={}, is_fixture=False,
                recorded_at=edge + timedelta(seconds=2),
            )
        )  # fmt: skip
    told = await shadow.evaluate(
        rig.store, rig.source, async_sessionmaker(engine), run.run_id, 1
    )  # fmt: skip
    assert told["signals"]["found"] == 1
    for name in ("in_both", "only_reference", "only_shadow"):
        assert told["reference"][name] == 0
    await engine.dispose()


async def test_the_comparison_names_what_is_no_difference(rig: Rig, tmp_path: Path) -> None:
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    (own,) = await rows(rig, q.signals)
    await closed(rig, run)
    o = shadow.operation.signals
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'reference.db'}",
        execution_options={"schema_translate_map": {o.schema: None}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(lambda c: o.create(c))
        last = utc(run.looked or LAST)
        assert run.began is not None
        for key, at, known in (
            (own.key, utc(own.signal_at), utc(own.received_at)),
            ("missed", utc(own.signal_at), utc(own.received_at)),
            ("imported", run.began - timedelta(days=3), utc(own.received_at)),
            ("open", last, last - timedelta(seconds=90)),
        ):
            await connection.execute(
                insert(o).values(
                    key=key, strategy="D", variant="x", rules_version="x", mint=own.mint,
                    venue="x", signal_at=at, available_at=known, episode="x", trigger="x",
                    document={}, recorded_at=known, is_fixture=False,
                )
            )  # fmt: skip
    reference = async_sessionmaker(engine, expire_on_commit=False)
    for wait, settled in ((29, False), (31, True)):
        told = await shadow.evaluate(
            rig.store, rig.source, reference, run.run_id, 1,
            now=run.began + timedelta(hours=1, minutes=wait),
        )  # fmt: skip
        assert told["reference"] == {
            "signals": 2, "in_both": 1, "only_reference": 1, "only_shadow": 0,
            "imported_history": 1, "after_the_last_look": 1, "settled": settled,
            "stored_much_later": 0,
            "found_by_an_earlier_run": 0,
        }  # fmt: skip
    await engine.dispose()


async def test_every_refusal_has_its_name(rig: Rig, tmp_path: Path) -> None:
    extra = room.Room((*places().places, room.Place("index", None, None, "MISSING")))
    assert extra.short(0) == "ROOM_UNKNOWN:index"
    (tmp_path / "settings.json").write_text('{"reserve_bytes": Infinity, "reserve_percent": NaN}')
    assert not places(10.0**6, 10.0**6).short(0)
    strict = replace(places(10.0**6, 10.0**6), reserve=room.reserve(tmp_path))
    assert strict.short(0) == "FREE_DISK:source"
    run = rig.run()
    rig.now += timedelta(hours=6)
    await run.start()
    rig.now -= timedelta(hours=5)  # the clock was wrong and is right again
    with pytest.raises(shadow.ShadowRefused, match="CLOCK_BEHIND_LEASE"):
        await rig.run().start()
    async with rig.store.begin() as session:
        await session.execute(update(q.schema_versions).values(version=q.VERSION + 1))
        with pytest.raises(shadow.ShadowRefused, match="SCHEMA_VERSION"):
            await shadow.create(await session.connection(), now=rig.now, check=_no_check)
    with pytest.raises(shadow.ShadowRefused, match="SCHEMA_VERSION"):
        await rig.run().start()


async def test_what_a_start_left_out_is_kept_though_it_broke_off(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mark that leaves it out is stored at once. So is that it does."""
    first = rig.run()
    await first.start()
    await work(first)
    await first.finish("STOPPED", "ASKED")
    rig.now += timedelta(days=2)
    await reading(rig, rig.now - timedelta(days=1))

    async def fails(*_: Any) -> None:
        raise ConnectionError

    second = rig.run()
    with monkeypatch.context() as patch:
        patch.setattr(shadow.Sink, "end_overdue", fails)
        with pytest.raises(ConnectionError):
            await second.start()
    rig.now += timedelta(seconds=70)
    third = rig.run()
    await third.start()
    assert second.skipped is not None
    told = {r.run_id: r.status.get("skipped") for r in await rows(rig, q.runs)}
    assert told[second.run_id] == [x.isoformat() for x in second.skipped]


async def test_a_signal_in_imported_history_is_no_find(rig: Rig) -> None:
    """One live reading makes the run go through the market, and through what was imported."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    async with rig.source.begin() as session:
        await session.execute(update(t.trades).values(known_at=rig.now, imported_at=rig.now))
    await moved(rig, -timedelta(hours=5))
    await reading(rig, rig.now)
    await work(run)
    assert len(await rows(rig, q.signals)) == 1
    told = await closed(rig, run)
    assert (told["signals"]["imported_history"], told["signals"]["found"]) == (1, 0)
    assert told["signals"]["never_decided"] == told["seconds"]["receipt_to_confirmed"]["n"] == 0


@pytest.mark.parametrize("minutes", [5, 20, 70])
async def test_the_same_key_is_the_same_signal_whatever_dates_it(
    rig: Rig, tmp_path: Path, minutes: int
) -> None:
    """An older trade imported later moves the date of the operation, not the signal."""
    run = rig.run()
    await run.start()
    await rig.arrive(rig.now)
    await work(run)
    (own,) = await rows(rig, q.signals)
    await closed(rig, run)
    o = shadow.operation.signals
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'same.db'}",
        execution_options={"schema_translate_map": {o.schema: None}},
    )
    at = utc(own.signal_at) + timedelta(minutes=minutes)
    async with engine.begin() as connection:
        await connection.run_sync(lambda c: o.create(c))
        await connection.execute(
            insert(o).values(
                key=own.key, strategy="D", variant="x", rules_version="x", mint=own.mint,
                venue="x", signal_at=own.signal_at, episode="x", trigger="x", available_at=at,
                document={}, is_fixture=False, recorded_at=at,
            )
        )  # fmt: skip
    told = (
        await shadow.evaluate(rig.store, rig.source, async_sessionmaker(engine), run.run_id, 1)
    )["reference"]
    await engine.dispose()
    assert (told["in_both"], told["only_shadow"], told["only_reference"]) == (1, 0, 0)
    assert (told["signals"], told["imported_history"]) == (1, 0)


async def test_a_store_that_is_away_switches_no_guard_off(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [500.0]
    run = rig.run(room=lambda: places(free[0]))
    detector = await run.start()

    async def started() -> detect.Detector:
        return detector

    async def away(*_: Any) -> None:
        free[0] = 1.0  # what fills the disk is often what stops the store
        raise ConnectionError

    monkeypatch.setattr(run, "start", started)
    monkeypatch.setattr(run, "_events", away)
    ended = await asyncio.wait_for(run.go(asyncio.Event(), beat_seconds=0.01), 20)
    assert ended.startswith("ENDED_BY_GUARD:GUARD:FREE_DISK")


@pytest.mark.parametrize("readings", [1, 2, 4])
async def test_a_restart_repeats_no_decision_that_is_stored(rig: Rig, readings: int) -> None:
    """Several readings between two looks are one decision while it runs; judged anew they are
    several, and those in between were never this run's nor the next one's."""
    first = rig.run()
    await first.start()
    await rig.arrive(rig.now)
    await work(first)
    for _ in range(readings):
        rig.now += timedelta(seconds=3)
        await reading(rig, rig.now)
    async with rig.source.begin() as session:
        await session.execute(update(t.market_security).values(verdict="UNKNOWN"))
    await work(first)
    await first.finish("STOPPED", "ASKED")

    def told(found: list[Any]) -> list[tuple[Any, ...]]:
        return sorted((d.key, d.seq, d.state, d.reason, d.run_id, str(d.gates)) for d in found)

    stored = told(await rows(rig, q.decisions))
    assert max(seq for _, seq, *_ in stored) == 2
    for _ in range(2):
        rig.now += timedelta(seconds=5)
        again = rig.run()
        await again.start()
        await work(again)
        await again.finish("STOPPED", "ASKED")
        assert told(await rows(rig, q.decisions)) == stored
    # What is news after the restart is stored, once and behind the others.
    rig.now += timedelta(seconds=5)
    last = rig.run()
    await last.start()
    await reading(rig, rig.now)
    await work(last)
    more = [x for x in told(await rows(rig, q.decisions)) if x not in stored]
    assert more and {(seq, run) for _, seq, _, _, run, _ in more} == {(3, last.run_id)}


async def test_a_run_that_ends_while_another_starts_is_no_clock_set_back(rig: Rig) -> None:
    one = rig.run()
    await one.start()
    await watch(rig, one, rig.now + timedelta(minutes=30))

    async def check(_: Any) -> None:
        await one.finish("STOPPED", "ASKED")  # the other has read its clock by now

    with pytest.raises(shadow.ShadowRefused, match="ANOTHER_RUN_WRITES"):
        await rig.run(check=check).start()
    (ended,) = await rows(rig, q.runs)
    assert ended.state == "STOPPED" and shadow.CLOCK_BEHIND not in ended.status
    rig.now += timedelta(seconds=5)
    after = rig.run()
    await after.start()
    assert after.skipped is None  # all of it was watched
