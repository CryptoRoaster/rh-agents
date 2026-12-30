"""Finds signals when their trade arrives instead of at the next research run.

The rules are not repeated here: the triggers of A, B and C come from the frozen
`research.engine.find_signals`, those of D and E from `signals.measure`, the candidate
and its checks from `signals.decide`. Only *when* they run is new: a market is looked at
again as soon as something about it can be read, never every market every time.

A process beside the capture: it polls by the import stamp, holds no lock and no
subscription, and writes only to the sink it is given. Off by default and wired to
nothing; the sinks here keep detections in memory.

    poll    markets with something new since the mark, looked at two minutes back again
            (a row is stamped before it commits), each only when its fingerprint changed
    queue   bounded; the most urgent market first; when it is full the mark waits, so
            nothing is dropped and nothing grows without limit
    step    one market: triggers, candidate, checks; known keys are never found twice
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Final, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.signals import decide, measure, rules, runner, scoring, sources
from src.solana.signals.contracts import SignalCandidate, SignalDecision, State
from src.solana.signals.measure import Hint, Subject, Trigger
from src.solana.wallets import sql as t
from src.solana.wallets.research import engine
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.history import utc

OVERLAP: Final = timedelta(minutes=2)
POLL_SECONDS: Final = 1.0
QUEUE_LIMIT: Final = 500
RECENT: Final = timedelta(minutes=15)  # older trades are imported history: not this path
GIVE_UP: Final = timedelta(minutes=15)  # no signal is valid for longer
KNOWN_LIMIT: Final = 50_000
HINT_SECONDS: Final = 60.0
CLOSED: Final = (State.REJECTED, State.EXPIRED, State.PAPER_SIGNAL)


# ------------------------------------------------------------------------ pure rules


def triggers(subject: Subject, now: datetime) -> list[Trigger]:
    """Every trigger of A to E in what is on the tape, by the existing definitions."""
    protocol = research.PROTOCOL
    rows = [
        SimpleNamespace(
            variant=s.variant,
            trigger_signature=s.trade.signature,
            lead_wallet=s.lead,
            signal_key=engine.signal_key(protocol, s, subject.tape.mint),
        )
        for s in engine.find_signals(subject.tape, subject.histories, subject.groups_at(now))
        if s.variant in sources.STRATEGY_VARIANTS
    ]
    found = [trigger for trigger, _ in runner._research_triggers(subject, rows)]
    return [*found, *measure.confirmed_consensus(subject), *measure.accumulation(subject)]


@dataclass
class Detection:
    """One signal with every moment of its way. Nothing here is an order or a release."""

    candidate: SignalCandidate
    decisions: list[SignalDecision]
    received_at: datetime  # its trade, on this host
    seen_at: datetime  # the read that returned it: proof that it was visible
    started_at: datetime
    detected_at: datetime
    decided_at: datetime | None = None
    persisted_at: datetime | None = None

    @property
    def key(self) -> str:
        return self.candidate.key

    @property
    def valid_until(self) -> datetime:
        seconds = rules.VALID_SECONDS[self.candidate.strategy]
        return self.candidate.signal_at + timedelta(seconds=seconds)

    @property
    def state(self) -> State:
        return self.decisions[-1].state if self.decisions else State.WAITING_FOR_EVIDENCE


def examine(
    mint: str, loaded: sources.Loaded, skip: Callable[[str], bool], now: datetime
) -> list[SignalCandidate]:
    """The candidates of one market that are not known yet."""
    subject = loaded.subjects.get(mint)
    if subject is None:
        return []
    found: dict[str, SignalCandidate] = {}
    for trigger in triggers(subject, now):
        trade = subject.tape.trades[trigger.index]
        key = decide.key_of(trigger.strategy, mint, trade)
        if key in found or skip(key):
            continue
        market = loaded.market.at(mint, subject.known_at(trade))
        found[key] = decide.candidate(subject, trigger, loaded.readings[mint], market, now=now)
    return list(found.values())


def judge(
    candidate: SignalCandidate, loaded: sources.Loaded, now: datetime
) -> list[SignalDecision]:
    readings = loaded.readings.get(candidate.mint, [])
    return decide.decide(candidate, readings, scoring.Record(), now=now, mode="PROBE")


# ----------------------------------------------------------------------------- seams


@dataclass(frozen=True)
class Change:
    mint: str
    print: tuple[Any, ...]  # another one means: something new about this market
    urgent: float = 0.0  # higher first


class Feed(Protocol):
    async def changes(self, since: datetime) -> tuple[list[Change], datetime]:
        """What changed since then, and up to where that answer is complete."""

    async def load(self, mint: str) -> sources.Loaded: ...


class Sink(Protocol):
    async def put(self, detection: Detection) -> bool:
        """Stores it once; False if it was there. Raises if it could not."""

    async def update(self, detection: Detection) -> None: ...

    async def known(self) -> Sequence[str]: ...


class MemorySink:
    """Detections of an isolated run. Writes nothing anywhere."""

    def __init__(self) -> None:
        self.found: dict[str, Detection] = {}

    async def put(self, detection: Detection) -> bool:
        if detection.key in self.found:
            return False
        self.found[detection.key] = detection
        return True

    async def update(self, detection: Detection) -> None:
        self.found[detection.key] = detection

    async def known(self) -> Sequence[str]:
        return list(self.found)


class DatabaseFeed:
    """Reads the wallet memory. Few markets at a time, by the indexes on the stamps."""

    def __init__(self, source: async_sessionmaker[AsyncSession]) -> None:
        self.source = source
        self._hints: list[Hint] = []
        self._hints_at: float | None = None

    async def changes(self, since: datetime) -> tuple[list[Change], datetime]:
        prints: dict[str, list[Any]] = {}
        newest = since
        async with self.source() as session:
            for mint, stamp, happened in (
                (t.trades.c.mint, t.trades.c.imported_at, t.trades.c.event_time),
                (t.market_security.c.mint, t.market_security.c.recorded_at, None),
            ):
                query = select(mint, func.max(stamp), func.count()).where(stamp > since)
                if happened is not None:
                    query = query.where(happened > since - RECENT)
                for r in await session.execute(query.group_by(mint)):
                    prints.setdefault(str(r[0]), []).append((utc(r[1]).isoformat(), int(r[2])))
                    newest = max(newest, utc(r[1]))
        return [Change(m, tuple(p)) for m, p in prints.items()], newest

    async def load(self, mint: str) -> sources.Loaded:
        async with self.source() as session:
            if self._hints_at is None or time.monotonic() - self._hints_at >= HINT_SECONDS:
                self._hints, self._hints_at = await sources.hints(session), time.monotonic()
            return await sources.load(session, [mint], self._hints)


# -------------------------------------------------------------------------- detector


@dataclass
class _Item:
    change: Change
    seen_at: datetime
    order: int


@dataclass
class Detector:
    feed: Feed
    sink: Sink
    mark: datetime
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    limit: int = QUEUE_LIMIT
    queue: dict[str, _Item] = field(default_factory=dict)
    prints: OrderedDict[str, tuple[Any, ...]] = field(default_factory=OrderedDict)
    seen: OrderedDict[str, None] = field(default_factory=OrderedDict)
    waiting: dict[str, Detection] = field(default_factory=dict)
    failed: dict[str, _Item] = field(default_factory=dict)  # tried again with the next poll
    counts: Counter[str] = field(default_factory=Counter)
    seconds: list[float] = field(default_factory=list)  # one market each, monotonic
    _order: int = 0

    async def resume(self) -> None:
        """After a restart: what was found stays found, and the mark is looked behind."""
        for key in await self.sink.known():
            self.seen[key] = None

    async def poll(self) -> int:
        for mint, item in self.failed.items():
            if self.clock() - item.seen_at <= GIVE_UP:
                self.queue.setdefault(mint, item)
            else:
                self.counts["given_up"] += 1
        self.failed.clear()
        if len(self.queue) >= self.limit:
            self.counts["polls_held"] += 1  # the mark stays: nothing is skipped
            return 0
        changes, newest = await self.feed.changes(self.mark - OVERLAP)
        now = self.clock()
        added = 0
        for change in changes:
            if self.prints.get(change.mint) == change.print:
                continue
            if change.mint not in self.queue and len(self.queue) >= self.limit:
                self.counts["polls_held"] += 1
                return added  # the rest is found again: the mark does not move
            self.prints[change.mint] = change.print
            self.prints.move_to_end(change.mint)
            before = self.queue.get(change.mint)
            self._order += 1
            self.queue[change.mint] = _Item(
                change,
                now if before is None else before.seen_at,
                self._order if before is None else before.order,
            )
            added += before is None
        while len(self.prints) > KNOWN_LIMIT:
            self.prints.popitem(last=False)
        # Never past now: a stamp from a clock ahead must not hide what comes next.
        self.mark = max(self.mark, min(newest, now))
        self.counts["polls"] += 1
        return added

    def _next(self) -> _Item | None:
        """A market with an undecided signal first, then the more urgent, then the older."""
        if not self.queue:
            return None
        open_ = {d.candidate.mint for d in self.waiting.values()}
        mint = min(
            self.queue,
            key=lambda m: (
                m not in open_, -self.queue[m].change.urgent, self.queue[m].order,
            ),
        )  # fmt: skip
        return self.queue.pop(mint)

    async def step(self) -> int:
        """One market. A fault costs this one its turn, not the others theirs."""
        item = self._next()
        if item is None:
            return 0
        mint, started, began = item.change.mint, self.clock(), time.monotonic()
        try:
            loaded = await self.feed.load(mint)
            found = await asyncio.to_thread(examine, mint, loaded, self.seen.__contains__, started)
            for candidate in found:
                await self._new(candidate, loaded, item.seen_at, started)
            for detection in [d for d in self.waiting.values() if d.candidate.mint == mint]:
                await self._again(detection, loaded)
        except Exception as error:  # noqa: BLE001 - named, and tried again with the next poll
            self.counts[f"failed:{type(error).__name__}"] += 1
            self.failed[mint] = item
            return 0
        self.seconds.append(time.monotonic() - began)
        del self.seconds[:-10_000]
        self.counts["markets"] += 1
        return len(found)

    async def _new(
        self, candidate: SignalCandidate, loaded: sources.Loaded, seen: datetime, started: datetime
    ) -> None:
        detected = self.clock()
        subject = loaded.subjects[candidate.mint]
        trade = next(x for x in subject.tape.trades if x.signature == candidate.trigger)
        detection = Detection(
            candidate, [], subject.known_at(trade), seen, started, detected,
        )  # fmt: skip
        detection.decisions = judge(candidate, loaded, detected)
        if detection.decisions:
            detection.decided_at = max(detected, detection.decisions[-1].decided_at)
        if await self.sink.put(detection):
            detection.persisted_at = self.clock()
            self.counts["found"] += 1
        else:
            self.counts["duplicates"] += 1
        # Known only once it is stored: a failed store is tried again.
        self.seen[candidate.key] = None
        while len(self.seen) > KNOWN_LIMIT:
            self.seen.popitem(last=False)
        if detection.state not in CLOSED:
            self.waiting[candidate.key] = detection

    async def _again(self, detection: Detection, loaded: sources.Loaded) -> None:
        now = self.clock()
        decisions = judge(detection.candidate, loaded, now)
        if len(decisions) <= len(detection.decisions):
            return
        fresh = replace(
            detection, decisions=decisions, decided_at=max(now, decisions[-1].decided_at)
        )
        await self.sink.update(fresh)
        fresh.persisted_at = self.clock()
        self.counts["decided_again"] += 1
        if fresh.state in CLOSED:
            self.waiting.pop(detection.key, None)
        else:
            self.waiting[detection.key] = fresh

    async def expire(self) -> int:
        """Ends what waited until its validity was over. It is never decided later."""
        now, ended = self.clock(), 0
        for key, detection in list(self.waiting.items()):
            if now > detection.valid_until:
                if not detection.decisions:
                    del self.waiting[key]  # nothing was ever decided: nothing to end
                    self.counts["expired_undecided"] += 1
                    continue
                last = detection.decisions[-1]
                over = replace(
                    last,
                    state=State.EXPIRED,
                    reason=f"VALIDITY_ENDED;{last.reason}",
                    decided_at=detection.valid_until,
                )
                await self.sink.update(
                    replace(detection, decisions=[*detection.decisions, over], decided_at=now)
                )
                del self.waiting[key]
                self.counts["expired_waiting"] += 1
                ended += 1
        return ended

    async def run(self, stop: asyncio.Event, *, poll_seconds: float = POLL_SECONDS) -> None:
        """Until stopped. A source that is away costs time, never the capture."""
        await self.resume()
        while not stop.is_set():
            began = time.monotonic()
            for part in (self.expire, self.poll):
                try:
                    await part()
                except Exception as error:  # noqa: BLE001 - one part never stops the other
                    self.counts[f"{part.__name__}_failed:{type(error).__name__}"] += 1
            while self.queue and not stop.is_set() and time.monotonic() - began < poll_seconds:
                await self.step()
            rest = poll_seconds - (time.monotonic() - began)
            if rest > 0:
                try:
                    await asyncio.wait_for(stop.wait(), rest)
                except TimeoutError:
                    continue

    def status(self) -> Mapping[str, Any]:
        return {
            "mark": self.mark.isoformat(), "queued": len(self.queue), "limit": self.limit,
            "failed": len(self.failed), "waiting": len(self.waiting), "known": len(self.seen),
            "counts": dict(self.counts),
        }  # fmt: skip


__all__ = [
    "Change", "DatabaseFeed", "Detection", "Detector", "Feed", "MemorySink", "Sink", "examine",
    "judge", "triggers",
]  # fmt: skip
