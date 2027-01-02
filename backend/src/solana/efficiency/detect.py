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

from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.signals import decide, measure, rules, runner, scoring, sources
from src.solana.signals.contracts import SignalCandidate, SignalDecision, State
from src.solana.signals.measure import Hint, Subject, Trigger
from src.solana.wallets import sql as t
from src.solana.wallets.research import engine
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.engine import Groups
from src.solana.wallets.research.history import utc

OVERLAP: Final = timedelta(minutes=2)
POLL_SECONDS: Final = 0.5
QUEUE_LIMIT: Final = 500
RECENT: Final = timedelta(minutes=15)  # older trades are imported history: not this path
GIVE_UP: Final = timedelta(minutes=15)  # no signal is valid for longer
KNOWN_LIMIT: Final = 50_000
READING: Final = "security"  # the first part of the key of a security reading
CLOSED: Final = (State.REJECTED, State.EXPIRED, State.PAPER_SIGNAL)
OVER: Final = "STORED_AFTER_VALIDITY"


# ------------------------------------------------------------------------ pure rules


@dataclass(frozen=True)
class Known(Hint):
    """A hint with its end. The research groups wallets only by hints its newest pass still
    found; the checks of a signal use every hint ever found, as the signal service does."""

    until: datetime | None = None  # None: found by the newest pass
    # The end of the pass that found it. `seen_at` is the start of that pass, and nobody could
    # read the row then. None: no end of it is recorded.
    written_by: datetime | None = None


def research_groups(hints: Sequence[Hint], now: datetime) -> Groups:
    return Groups(
        h.members
        for h in hints
        if h.kind not in measure.OTHER_KINDS and h.seen_at <= now
        and ((until := getattr(h, "until", None)) is None or until >= now)
    )  # fmt: skip


async def hints(session: AsyncSession) -> list[Known]:
    rh = t.relation_hints.c
    rows = await session.execute(
        select(rh.kind, rh.members, rh.first_seen_at, rh.last_seen_at, rh.current)
    )
    return [
        Known(
            r.kind, tuple(sorted(str(m) for m in r.members)), utc(r.first_seen_at),
            None if r.current else utc(r.last_seen_at),
        )
        for r in rows
    ]  # fmt: skip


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
        for s in engine.find_signals(
            subject.tape, subject.histories, research_groups(subject.hints, now)
        )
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


def timely(
    decisions: Sequence[SignalDecision], valid_until: datetime, moment: datetime
) -> list[SignalDecision]:
    """A signal nobody could read before its end is none, whatever its evidence said."""
    if not decisions or moment <= valid_until or decisions[-1].state is not State.PAPER_SIGNAL:
        return list(decisions)
    last = decisions[-1]
    return [*decisions, replace(last, state=State.EXPIRED, reason=f"{OVER};{last.reason}")]


# ----------------------------------------------------------------------------- seams


@dataclass(frozen=True)
class Change:
    mint: str
    print: frozenset[Any]  # the rows seen; one that was not there before is news
    urgent: float = 0.0  # higher first


class Feed(Protocol):
    async def changes(self, since: datetime) -> tuple[list[Change], datetime]:
        """What changed since then, and up to where that answer is complete."""

    async def load(self, mint: str) -> sources.Loaded: ...


class Sink(Protocol):
    async def put(self, detection: Detection) -> bool:
        """Stores it once; False if it was there. Raises if it could not."""

    async def update(self, detection: Detection) -> bool:
        """False if it takes no further decision: what it holds is over, or was proven to be
        stored in time. Raises if it could not."""

    async def away(self) -> bool:
        """Whether it takes nothing at all now, whatever it is given."""

    async def known(self) -> Sequence[str]: ...

    async def open(self) -> Sequence[Detection]:
        """What was stored without a final decision, or as a signal whose storage was never
        confirmed (`persisted_at` is None): after a restart it waits on, and ends in time."""


class MemorySink:
    """Detections of an isolated run. Writes nothing anywhere."""

    def __init__(self) -> None:
        self.found: dict[str, Detection] = {}

    async def put(self, detection: Detection) -> bool:
        if detection.key in self.found:
            return False
        self.found[detection.key] = detection
        return True

    async def update(self, detection: Detection) -> bool:
        self.found[detection.key] = detection
        return True

    async def away(self) -> bool:
        return False

    async def known(self) -> Sequence[str]:
        return list(self.found)

    async def open(self) -> Sequence[Detection]:
        return [
            d for d in self.found.values()
            if d.state not in CLOSED
            or (d.state is State.PAPER_SIGNAL and d.persisted_at is None)
        ]  # fmt: skip


class DatabaseFeed:
    """Reads the wallet memory. Few markets at a time, by the indexes on the stamps."""

    def __init__(self, source: async_sessionmaker[AsyncSession]) -> None:
        self.source = source

    async def rows(self, since: datetime) -> list[tuple[str, datetime, tuple[str, str]]]:
        """(market, stamp, the row's own key) of everything written since then."""
        out = []
        async with self.source() as session:
            tr, ms = t.trades.c, t.market_security.c
            # Every row by its own key: a count and a newest stamp stay the same when one
            # row leaves the window while an older one is committed late.
            for query in (
                select(tr.mint, tr.imported_at, tr.signature, tr.event_index).where(
                    tr.imported_at > since, tr.event_time > since - RECENT
                ),
                select(ms.mint, ms.recorded_at, literal(READING), ms.evidence_key).where(
                    ms.recorded_at > since
                ),
            ):
                for r in await session.execute(query):
                    out.append((str(r[0]), utc(r[1]), (str(r[2]), str(r[3]))))
        return out

    async def changes(self, since: datetime) -> tuple[list[Change], datetime]:
        prints: dict[str, set[Any]] = {}
        newest = since
        for mint, stamp, key in await self.rows(since):
            prints.setdefault(mint, set()).add(key)
            newest = max(newest, stamp)
        return [Change(m, frozenset(p)) for m, p in prints.items()], newest

    async def load(self, mint: str) -> sources.Loaded:
        async with self.source() as session:
            # Every time: one the last pass dropped would hide a signal that is there, and
            # nothing would ask for this market again. They are few.
            return await sources.load(session, [mint], await hints(session))


# -------------------------------------------------------------------------- detector


@dataclass
class _Item:
    change: Change
    seen_at: datetime
    order: int
    tries: int = 0  # that failed
    failed_at: datetime | None = None  # when the first of them had failed
    tried_at: datetime | None = None  # the last of them
    again: datetime | None = None  # not before
    # These three are moments of the detector's `lasting`, not of the clock on the wall.
    news: bool = False  # something came since then


RETRY_MOST: Final = timedelta(seconds=30)


def later(item: _Item, started: datetime, now: datetime) -> _Item:
    """Tried again with the next poll, then ever later: one market whose data cannot be
    read must neither take the turns of the others nor look like a source that is away. Its
    time runs from the failure on: a try that hung for long has not used it up."""
    wait = min(RETRY_MOST, timedelta(seconds=2.0 ** min(item.tries, 10) - 1))
    return replace(
        item, tries=item.tries + 1, failed_at=item.failed_at or now, tried_at=started,
        again=now + wait, news=False,
    )  # fmt: skip


@dataclass
class Detector:
    feed: Feed
    sink: Sink
    mark: datetime
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    limit: int = QUEUE_LIMIT
    # How long something waits is not read from a clock that may be set or sleep. None: the
    # clock itself.
    lasting: Callable[[], datetime] | None = None
    queue: dict[str, _Item] = field(default_factory=dict)
    prints: OrderedDict[str, frozenset[Any]] = field(default_factory=OrderedDict)
    seen: OrderedDict[str, None] = field(default_factory=OrderedDict)
    waiting: dict[str, Detection] = field(default_factory=dict)
    undecided: set[str] = field(default_factory=set)  # held until they were over, never decided
    failed: dict[str, _Item] = field(default_factory=dict)  # tried again with the next poll
    counts: Counter[str] = field(default_factory=Counter)
    seconds: list[float] = field(default_factory=list)  # one market each, monotonic
    done: Callable[[str], None] | None = None  # told of every market that was gone through
    # And of every one that never could be: what came after the moment is not meant by it.
    gave_up: Callable[[str, datetime], None] | None = None  # by `lasting`
    give_up: timedelta = GIVE_UP
    streak: Counter[str] = field(default_factory=Counter)  # faults in a row, by part
    # The first and the last of each row: one that nobody adds to is no fault that goes on.
    failing: dict[str, tuple[datetime, datetime]] = field(default_factory=dict)
    faulty: set[str] = field(default_factory=set)  # the markets of the row of failed steps
    asked: set[str] = field(default_factory=set)  # had a turn of its own once it could be decided
    trying: tuple[_Item, datetime] | None = None  # the market being read, since when
    polled_at: datetime | None = None  # the last look that took up all it found
    polled_for: datetime | None = None  # the same by `lasting`
    resumed: bool = False
    _order: int = 0
    _preferred: bool = False  # the last turn went past a market that had waited longer

    def _lasted(self) -> datetime:
        return self.clock() if self.lasting is None else self.lasting()

    async def resume(self) -> None:
        """After a restart: what was found stays found, and the mark is looked behind."""
        for key in await self.sink.known():
            self.seen[key] = None
        for detection in await self.sink.open():
            self.waiting[detection.key] = detection
            mint = detection.candidate.mint
            if mint not in self.queue:  # a reading may have come while nobody looked
                self._order += 1
                self.queue[mint] = _Item(Change(mint, frozenset()), self.clock(), self._order)
        self.resumed = True

    async def poll(self) -> int:
        for mint, item in list(self.failed.items()):
            now = self._lasted()
            if now - (item.failed_at or now) > self.give_up:
                self.counts["given_up"] += 1
                if self.gave_up is not None:
                    self.gave_up(mint, item.tried_at or now)
                if item.news:  # nobody has tried with this yet
                    self._order += 1
                    self.queue.setdefault(mint, _Item(item.change, self.clock(), self._order))
            elif item.again is not None and now < item.again:
                continue
            else:
                self.queue.setdefault(mint, item)
            del self.failed[mint]
        if len(self.queue) >= self.limit:
            self.counts["polls_held"] += 1  # the mark stays: nothing is skipped
            return 0
        asked = self.clock()  # what is committed later than this may be missing in the answer
        changes, newest = await self.feed.changes(self.mark - OVERLAP)
        now = self.clock()
        added = 0
        for change in changes:
            if change.print <= self.prints.get(change.mint, frozenset()):
                continue
            if change.mint not in self.queue and len(self.queue) >= self.limit:
                self.counts["polls_held"] += 1
                return added  # the rest is found again: the mark does not move
            self.prints[change.mint] = change.print
            self.prints.move_to_end(change.mint)
            held = self.failed.get(change.mint)
            if held is not None:  # it is read whole when its turn comes
                held.change, held.news = change, True
                continue
            before = self.queue.get(change.mint)
            if before is not None:  # its turn, and what is known of its failed tries, stay
                before.change, before.news = change, True
                continue
            self._order += 1
            self.queue[change.mint] = _Item(change, now, self._order)
            added += 1
        while len(self.prints) > KNOWN_LIMIT:
            self.prints.popitem(last=False)
        # Never past now: a stamp from a clock ahead must not hide what comes next.
        self.mark = max(self.mark, min(newest, now))
        self.polled_at, self.polled_for = asked, self._lasted()
        self.counts["polls"] += 1
        return added

    def _fault(self, part: str) -> None:
        self.streak[part] += 1
        now = self._lasted()
        self.failing[part] = self.failing.get(part, (now, now))[0], now

    def _sound(self, part: str) -> None:
        self.streak[part] = 0
        self.failing.pop(part, None)
        if part == "step":
            self.faulty.clear()

    def _next(self) -> _Item | None:
        """A market with an undecided signal first, then the more urgent, then the older. After
        each turn given out of order the one that waited longest is next: a busy market must
        not keep the others from theirs."""
        if not self.queue:
            return None
        oldest = min(self.queue, key=lambda m: self.queue[m].order)
        if self._preferred:
            self._preferred = False
            return self.queue.pop(oldest)
        open_ = {d.candidate.mint for d in self.waiting.values()}
        mint = min(
            self.queue,
            key=lambda m: (
                m not in open_, -self.queue[m].change.urgent, self.queue[m].order,
            ),
        )  # fmt: skip
        self._preferred = mint != oldest
        return self.queue.pop(mint)

    def waits_since(self, mint: str, seen: datetime) -> datetime | None:
        """Since when a row of this market waits for its turn. None: its market is tried again
        and will be given up by name, which bounds it; the rest does not wait for it."""
        if self.trying is not None and self.trying[0].change.mint == mint:
            item, started = self.trying
            return started if item.tries else seen
        item_ = self.failed.get(mint) or self.queue.get(mint)
        return None if item_ is not None and item_.tries else seen

    async def step(self) -> int:
        """One market. A fault costs this one its turn, not the others theirs."""
        item = self._next()
        if item is None:
            return 0
        mint, started, began = item.change.mint, self.clock(), time.monotonic()
        self.trying = item, self._lasted()
        began_at = self.trying[1]
        loaded: sources.Loaded | None = None
        try:
            loaded = await self.feed.load(mint)
            seen = self.clock()  # only now is it proven that these rows could be read
            found = await asyncio.to_thread(examine, mint, loaded, self.seen.__contains__, started)
            for candidate in found:
                await self._new(candidate, loaded, seen, started)
            for detection in [d for d in self.waiting.values() if d.candidate.mint == mint]:
                await self._again(detection, loaded)
        except Exception as error:  # noqa: BLE001 - named, and tried again with the next poll
            if loaded is not None and await self.sink.away():
                # It was read: a store that is away is no fault of this market, which is
                # kept for as long as the run itself is.
                item = replace(item, failed_at=None)
            self.counts[f"failed:{type(error).__name__}"] += 1
            self._fault("step")
            self.faulty.add(mint)
            self.failed[mint] = later(item, began_at, self._lasted())
            return 0
        finally:
            self.trying = None
        self._sound("step")
        self.seconds.append(time.monotonic() - began)
        del self.seconds[:-10_000]
        self.counts["markets"] += 1
        if self.done is not None:
            self.done(mint)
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
        until = detection.valid_until
        judged = judge(candidate, loaded, detected)
        made = self.clock()
        detection.decisions = timely(judged, until, made)
        if detection.decisions:  # one that came too late was made when that was seen
            late = len(detection.decisions) > len(judged)
            detection.decided_at = made if late else max(detected, judged[-1].decided_at)
        if await self.sink.put(detection):
            self.counts["found"] += 1
            await self._confirm(detection)
        else:
            self.counts["duplicates"] += 1
            # An earlier try stored it and got no further: known ones never come this far.
            if detection.state in (State.PAPER_SIGNAL, State.EXPIRED):
                await self._confirm(detection)
        # Known only once it is stored: a failed store is tried again.
        self.seen[candidate.key] = None
        while len(self.seen) > KNOWN_LIMIT:
            self.seen.popitem(last=False)
        if detection.state not in CLOSED:
            self.waiting[candidate.key] = detection

    async def _confirm(self, detection: Detection) -> None:
        """Only now is it known when the store took it. A signal is confirmed there, or ended
        if that was past its end. Until then it counts as unconfirmed, never as in time."""
        stored = self.clock()
        ended = timely(detection.decisions, detection.valid_until, stored)
        late = len(ended) > len(detection.decisions)
        final = replace(
            detection, decisions=ended, persisted_at=stored,
            decided_at=stored if late else detection.decided_at,
        )  # fmt: skip
        if final.state in (State.PAPER_SIGNAL, State.EXPIRED):
            if await self.sink.update(final) is False and late:
                detection.persisted_at = stored  # the store saw it in time, earlier than this
                return
        if late:
            self.counts["expired_while_stored"] += 1
        detection.decisions, detection.persisted_at = ended, stored

    async def _again(self, detection: Detection, loaded: sources.Loaded) -> None:
        """Judged again with what can be read now. A reading may carry an older stamp than
        the last decision and still be news, so what it says is compared, not how many
        decisions there are. What was decided before stays; the new one comes behind it."""
        now = self.clock()
        decisions = timely(judge(detection.candidate, loaded, now), detection.valid_until, now)
        if not decisions:
            return
        last, before = decisions[-1], detection.decisions[-1] if detection.decisions else None
        if before is not None and (last.state, last.reason, last.gates) == (
            before.state, before.reason, before.gates,
        ):  # fmt: skip
            return
        fresh = replace(
            detection, decisions=[*detection.decisions, last],
            decided_at=max(now, last.decided_at), persisted_at=None,
        )  # fmt: skip
        await self.sink.update(fresh)
        await self._confirm(fresh)
        self.counts["decided_again"] += 1
        if fresh.state in CLOSED:
            self.waiting.pop(detection.key, None)
            self.asked.discard(detection.key)
        else:
            self.waiting[detection.key] = fresh

    async def expire(self) -> int:
        """Ends what waited until its validity was over. It is never decided later."""
        now, ended, failed = self.clock(), 0, False
        for key, detection in list(self.waiting.items()):
            mint = detection.candidate.mint
            if (
                not detection.decisions
                and detection.detected_at < detection.candidate.available_at <= now
                and key not in self.asked
                and not (mint in self.queue or mint in self.failed)
            ):
                # The clock of the chain was ahead of this one, and nothing is decided before
                # its moment. No further row has to come for that: its market has a turn now.
                self.asked.add(key)
                self._order += 1
                self.queue[mint] = _Item(Change(mint, frozenset()), now, self._order)
            if now > detection.valid_until:
                self.asked.discard(key)
                if not detection.decisions:
                    del self.waiting[key]  # nothing was ever decided: ended from what is stored
                    self.undecided.add(key)
                    self.counts["expired_undecided"] += 1
                    continue
                last = detection.decisions[-1]
                over = replace(
                    last,
                    state=State.EXPIRED,
                    reason=f"VALIDITY_ENDED;{last.reason}",
                    decided_at=detection.valid_until,
                )
                try:
                    await self.sink.update(
                        replace(detection, decisions=[*detection.decisions, over], decided_at=now)
                    )
                except Exception as error:  # noqa: BLE001 - tried again; the others end now
                    self.counts[f"expire_failed:{type(error).__name__}"] += 1
                    self._fault("end")
                    failed = True
                    continue
                self._sound("end")
                del self.waiting[key]
                self.counts["expired_waiting"] += 1
                ended += 1
        if not failed and "end" in self.failing:
            self._sound("end")  # what could not be ended was ended another way: it is over
        return ended

    async def run(self, stop: asyncio.Event, *, poll_seconds: float = POLL_SECONDS) -> None:
        """Until stopped. A source that is away costs time, never the capture."""
        if not self.resumed:
            await self.resume()
        asked = 0.0  # no look at the source before
        while not stop.is_set():
            began = time.monotonic()
            looks = began >= asked
            for part in (self.expire, self.poll) if looks else (self.expire,):
                try:
                    await part()
                except Exception as error:  # noqa: BLE001 - one part never stops the other
                    self.counts[f"{part.__name__}_failed:{type(error).__name__}"] += 1
                    self._fault(part.__name__)
                    if part == self.poll:  # a source that is away is asked ever more rarely
                        wait = min(RETRY_MOST.total_seconds(), 2.0 ** min(self.streak["poll"], 10))
                        asked = time.monotonic() + wait - poll_seconds
                else:
                    self._sound(part.__name__)
            # The poll does not count: however slow it is, at least one market has its turn.
            working = time.monotonic()
            if looks and working - began > poll_seconds:  # a slow source rests as long
                asked = max(asked, working + (working - began))
            while self.queue and not stop.is_set():
                await self.step()
                if time.monotonic() - working >= poll_seconds:
                    break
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
    "Known", "hints", "judge", "research_groups", "timely", "triggers",
]  # fmt: skip
