"""What other rules would have made of the same credits: S0 to S13. Pure, seeded.

An extension of `markets.simulate`, whose arrival process and constants it uses. A slot
draws a watch that was really recorded; its trades, new wallets and signals count only
up to the moment the simulated rule would have ended it, and only as far as they were
recorded. A watch that would have gone on longer adds time, never trades: what nobody
saw is not assumed. A check is answered only by what the simulated rule would have known:
see `knowledge`. What it cannot tell is counted apart, as possible and never as reached.

Watches are drawn from one part of the recording to choose parameters and from the later
part to judge them. Everything here is SIMULATED; nothing is reserved and nothing asked.
"""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from statistics import mean
from typing import Any, Final

from src.solana.efficiency import knowledge
from src.solana.efficiency.knowledge import Checks
from src.solana.hub.parts import share
from src.solana.markets.simulate import STEP, _arrivals
from src.solana.wallets import dayplan, watchpolicy
from src.solana.wallets import discovery as dc

DAY: Final = 86_400
DAY_CREDITS: Final = 2_000
# What the day's approval of the running discovery carries: `DiscoveryLedger._approval`.
APPROVED_REQUESTS: Final = DAY_CREDITS // dc.SESSION_RESERVED + 1
CLASSES: Final = ("fresh", "comparison", "rewatch")
OF_ROTATION: Final = {"FRESH": "fresh", "COMPARISON": "comparison", "REWATCH": "rewatch"}
REASON_OF: Final = {kind: reason for reason, kind in OF_ROTATION.items()}
TARGETS: Final = (0.50, 0.60, 0.70, 0.80)
AFTER: Final = 90.0  # seconds of observation the primary entry and exit need: 30 s and 60 s
LATE: Final = 2.0  # assumed seconds from the end of a watch to its last message: tick and way
MIN_WATCHES: Final = 20
LENGTHS: Final = (30, 60, 120, 300, 600, 900, 1_800, 3_600)
NEAR: Final = 3.0  # a similar flow of messages: within this factor ...
FLOOR: Final = 0.02  # ... above one message in 50 seconds, below which all are alike


@dataclass(frozen=True)
class Prices:
    """Bytes of one message. A trade carries its whole log, a failed transaction little:
    one price for both would make the markets with many trades look cheap."""

    plain: float
    trade: float

    def times(self, factor: float) -> Prices:
        return Prices(self.plain * factor, self.trade * factor)


@dataclass(frozen=True)
class Raised:
    """A signal of a recorded watch."""

    offset: float  # seconds into the watch, by its receipt
    strategy: str
    # The answers of the decision the running operation stored, and of the fast one. A
    # decision made again within the validity counts if it knew more. None: no decision.
    now: Checks | None
    fast: Checks | None
    # Stored before its end by the running operation: 0 or 1, and for a signal from before
    # that operation existed the measured share of its strategy.
    timely_now: float
    timely_fast: bool  # by the event-driven detection of the replay
    # Seconds before it that its trades alone prove without a gap, back to before the watch.
    chain: float = 0.0
    # Stored early enough for an entry 30 seconds later, still inside its validity.
    exec_now: float = 0.0
    exec_fast: bool = False
    # Of `chain`, what the rows there at the decision proved: as it runs, and detected fast.
    chain_now: float = 0.0
    chain_fast: float = 0.0
    # In time, and its evidence shown to have been there before the decision.
    sound_now: float = 0.0
    sound_fast: bool = True  # the replay lets it be read before: SIMULATED, never measured
    # False: from before the running service. Its shares are those of others, so it is a
    # weight in a simulated day and never a case of its own.
    rated: bool = True
    lag: float = 0.0  # seconds from its block to its receipt: a window ends at the block
    # The three chains from the trades since the start of this watch alone. What an earlier
    # one received, a rule that watches otherwise may not have had.
    own_chain: float = 0.0
    own_now: float = 0.0
    own_fast: float = 0.0
    # Seconds before it without a missing trade since this watch began. None: no trades are
    # known to tell it by, and the age of the watch stands for it.
    unbroken: float | None = None


@dataclass(frozen=True)
class Trace:
    """One recorded watch, as a slot could draw it."""

    kind: str  # one of CLASSES
    seconds: float
    messages: int
    trades: tuple[float, ...]  # offsets
    usable: tuple[float, ...]  # of them on a supported curve
    new_wallets: tuple[float, ...]
    signals: tuple[Raised, ...] = ()
    censored: bool = False  # ended with its connection
    first_look: bool = False  # ended by the first-look rule
    silent: float = 0.0  # seconds without any message before its end
    assumed: float = 0.0  # of `seconds`, those at its end in which nobody looked any more
    mint: str = ""

    @property
    def sending(self) -> float:
        """Until when it sent, evenly but for its trades, which have their own moments. The
        assumed silence never swallows one of them, and a watch shorter than a second still
        sent all it sent."""
        latest = min(self.seconds, self.trades[-1]) if self.trades else 0.0
        return max(1.0, self.seconds - self.silent, latest)

    @property
    def plain(self) -> int:
        """Messages without a trade."""
        return max(0, self.messages - len(self.trades))

    def flow(self, until: float) -> float:
        """Messages a second in its first `until` seconds."""
        sent = self.plain * min(1.0, until / self.sending) + bisect_right(self.trades, until)
        return sent / until


@dataclass(frozen=True)
class Setup:
    """One set of rules."""

    policy: watchpolicy.WatchPolicy | None = None
    pacing: dayplan.Pacing | None = None
    session_bytes: int = dc.SESSION_BYTES
    slots: int = dc.WATCH_SLOTS
    fast: bool = False  # event-driven detection
    security_first: bool = False
    disconnects: float = 0.0  # chance per hour of a connection to break
    rotation: tuple[str, ...] = dc.ROTATION
    extend_bytes: int = 0  # a running connection may reserve this much more, again and again
    proofs: bool = False  # what a running watch has proven counts at the decision
    # Requests of one day: connections and extensions. None: as many as the credits carry,
    # which today's approval does not allow (`APPROVED_REQUESTS`).
    requests: int | None = None
    # Sources that a worse condition of the recording has changed (`stress`).
    altered: frozenset[str] = frozenset()

    @property
    def changed(self) -> frozenset[str]:
        """Which sources of a check would have said something else under these rules."""
        same = Setup(
            fast=self.fast, security_first=self.security_first, disconnects=self.disconnects,
            proofs=self.proofs, requests=self.requests, altered=self.altered,
        )  # fmt: skip
        # Today's plan is the same whether it is left out or written down.
        own = replace(self, pacing=None) if self.pacing == dayplan.PLANS["HOURLY"] else self
        capture = frozenset() if own == same else frozenset(
            {knowledge.WATCHES, knowledge.WALLETS, knowledge.READING}
        )  # fmt: skip
        return (
            self.altered
            | capture
            | (frozenset({knowledge.READING}) if self.security_first else frozenset())
        )

    @property
    def cost(self) -> int:
        """Always the whole maximum: a cheaper reservation needs a smaller connection."""
        return dc.estimated_credits(self.session_bytes)

    @property
    def more(self) -> int:
        return dc.estimated_credits(self.extend_bytes)


@dataclass
class Day:
    credits: int = 0
    connections: int = 0
    connected: float = 0.0
    silent: float = 0.0  # of it before an end or a refill for silence: nothing proves it
    market_seconds: float = 0.0
    active_seconds: float = 0.0  # of watches with at least one trade
    assumed_seconds: float = 0.0  # beyond what was recorded: time only
    markets: set[str] = field(default_factory=set)
    watches: int = 0
    long: Counter[int] = field(default_factory=Counter)
    long_active: Counter[int] = field(default_factory=Counter)  # of them with trades
    kinds: Counter[str] = field(default_factory=Counter)
    # Of them with the whole length inside the recording: nothing of it is assumed.
    recorded: Counter[int] = field(default_factory=Counter)
    extensions: int = 0
    # Signals with an unbroken stretch of this length directly before them, and those whose
    # stretch could be proven when they were decided, in time.
    before: Counter[int] = field(default_factory=Counter)
    provable: dict[int, float] = field(default_factory=lambda: defaultdict(float))
    timely_possible: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    trades: int = 0
    usable: int = 0
    new_wallets: int = 0
    signals: Counter[str] = field(default_factory=Counter)
    timely: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # in time and with a final answer
    decided: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # in time, sound, every check answered: the primary figure
    checkable: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # What the rule may have reached beyond that: it rests on what nobody recorded.
    decided_open: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    checkable_open: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    qualified: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    qualified_open: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    safe: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    safe_open: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # undecided for a reading alone
    readable: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    positions: Counter[str] = field(default_factory=Counter)  # observed through the exit
    outcomes: Counter[str] = field(default_factory=Counter)
    pauses: list[tuple[float, float]] = field(default_factory=list)
    by_hour: list[int] = field(default_factory=lambda: [0] * 24)

    @property
    def requests(self) -> int:
        """Every reservation is one: a connection, and each extension of it."""
        return self.connections + self.extensions


@dataclass
class _Slot:
    trace: Trace
    until: float  # seconds of its own time when it makes room
    age: float = 0.0

    def sent(self, rng: random.Random, step: float) -> tuple[int, int]:
        """Messages without and with a trade in the next `step` seconds; none in its last
        silence or after its end. Beyond the recording trades are paid for at the rate the
        market had, though none of them is counted as seen."""
        trace, sending = self.trace, self.trace.sending
        left = (self.until if not trace.silent else sending) - self.age
        span = max(0.0, min(step, left))
        plain = _arrivals(rng, trace.plain / sending * span)
        end = self.age + span
        trades = bisect_right(trace.trades, end) - bisect_right(trace.trades, self.age)
        if not self.age:
            trades += bisect_right(trace.trades, 0.0)
        beyond = end - max(self.age, trace.seconds)
        if beyond > 0:
            trades += _arrivals(rng, len(trace.trades) / sending * beyond)
        return plain, trades


def _flooded(trace: Trace, policy: watchpolicy.WatchPolicy | None) -> float | None:
    """When the yield rule ends it: the one end that no guaranteed time puts off. By the same
    course of messages `_Slot.sent` sends and pays for."""
    if policy is None or not policy.yield_messages or not trace.plain:
        return None
    moments = [0.0, *trace.trades]
    for shown, since in enumerate(moments):
        # So many messages, with the trades shown by then, are too few trades.
        most = math.floor(shown / policy.yield_share + 1e-9) + 1 if policy.yield_share else math.inf
        plain = max(policy.yield_messages, most) - shown
        if plain > trace.plain:
            continue
        at = max(since, plain / trace.plain * trace.sending)
        if at < (moments[shown + 1] if shown < len(trace.trades) else math.inf):
            return at
    return None


def _held(trace: Trace, policy: watchpolicy.WatchPolicy | None, until: float) -> float:
    """The same end with a guaranteed time and nearly full windows kept, never beyond what
    the storm rule allows."""
    if policy is None or not (policy.hold_seconds or policy.near_seconds):
        return until
    if _flooded(trace, policy) is not None:
        return until
    share = len(trace.trades) / trace.messages if trace.messages else 1.0
    if policy.yield_messages and not trace.silent and share < policy.yield_share:
        # Too few messages for the yield rule so far; going on, it ends the watch then.
        most = max(until, policy.yield_messages * trace.seconds / trace.messages)
    else:
        most = float(dc.MAX_WATCH_SECONDS)
    shown, longer = bisect_right(trace.trades, until), until
    if policy.hold_seconds and shown >= policy.hold_trades:
        longer = max(longer, float(policy.hold_seconds))
    for length in watchpolicy.WINDOWS:
        near = length - policy.near_seconds <= longer < length + watchpolicy.PROVEN_AFTER
        if shown and policy.near_seconds and near:
            longer = float(length + watchpolicy.PROVEN_AFTER)
            break
    if trace.messages and not trace.silent:  # one that fell silent sends no storm any more
        longer = min(longer, dc.STORM_MESSAGES * trace.seconds / trace.messages)
    return max(until, min(longer, most))


def cut(trace: Trace, policy: watchpolicy.WatchPolicy | None) -> float:
    """When a policy would have ended this watch, by what it had shown until then."""
    end = trace.seconds
    if policy is None:
        return end
    if policy.probe_seconds and trace.seconds > policy.probe_seconds:
        # Without a trade the first message is unknown: a watch with messages stays.
        if not trace.messages:
            end = min(end, float(policy.probe_seconds))
    flooded = _flooded(trace, policy)
    return end if flooded is None else min(end, flooded)


def _life(
    rng: random.Random, pool: Sequence[Trace], trace: Trace,
    policy: watchpolicy.WatchPolicy | None,
) -> float:  # fmt: skip
    """How long it would have held its slot. A watch cut off with its connection goes on
    like a recorded one that lasted longer at a similar flow of messages: the busy ones
    are cut off most often, and any other continuation would make them look cheap."""
    end = cut(trace, policy)
    open_end = end >= trace.seconds and (
        trace.censored
        or bool(
            trace.first_look and policy is not None and policy.extend_trades
            and len(trace.trades) >= policy.extend_trades
            and trace.seconds - trace.trades[-1] <= policy.extend_recent
        )
    )  # fmt: skip
    if not open_end:
        return _held(trace, policy, end)
    rate = trace.messages / trace.seconds
    alike = [
        t for t in pool
        if t.seconds > end and not t.censored
        and (rate + FLOOR) / NEAR <= t.flow(end) + FLOOR <= (rate + FLOOR) * NEAR
    ]  # fmt: skip
    longest = float(dc.MAX_WATCH_SECONDS)
    until = max(end, cut(rng.choice(alike), policy)) if alike else longest
    if rate:
        until = min(until, max(end, dc.STORM_MESSAGES / rate))
    return _held(trace, policy, min(until, longest))


def _close(day: Day, slot: _Slot, setup: Setup) -> None:
    trace, seen = slot.trace, min(slot.age, slot.trace.seconds - slot.trace.assumed)
    day.watches += 1
    day.markets.add(trace.mint)
    day.market_seconds += slot.age
    day.assumed_seconds += slot.age - seen
    traded = bisect_right(trace.trades, seen)
    if traded:
        day.active_seconds += seen
    day.kinds[trace.kind] += 1
    for length in LENGTHS:
        day.long[length] += slot.age >= length
        day.long_active[length] += slot.age >= length and traded > 0
        day.recorded[length] += seen >= length and traded > 0
    day.trades += traded
    day.usable += bisect_right(trace.usable, seen)
    day.new_wallets += bisect_right(trace.new_wallets, seen)
    for raised in trace.signals:
        if raised.offset > seen:
            continue
        name = raised.strategy
        day.signals[name] += 1
        timely = float(raised.timely_fast) if setup.fast else raised.timely_now
        # As its checks do (`knowledge.reaching`): other watches, no chain from before this one.
        alone = knowledge.WATCHES in setup.changed
        reach = raised.own_chain if alone else raised.chain
        if setup.fast:
            shown = raised.own_fast if alone else raised.chain_fast
        else:
            shown = raised.own_now if alone else raised.chain_now
        # A window ends at the block of its signal, which is before its receipt.
        whole = raised.offset - raised.lag if raised.unbroken is None else raised.unbroken
        for length in LENGTHS:
            watched = whole >= length
            day.before[length] += watched or reach >= length
            there = shown >= length
            # A running proof is there seconds after its frame: in the validity, but only a
            # decision made again (see `protocols`) can use it.
            day.provable[length] += timely * (there or (setup.proofs and watched))
        if raised.offset + AFTER <= seen:
            day.positions[name] += 1
            day.timely_possible[name] += raised.exec_fast if setup.fast else raised.exec_now
        if not timely:
            continue
        day.timely[name] += timely
        checks = raised.fast if setup.fast else raised.now
        before = knowledge.reaching(raised.offset - raised.lag, name)
        told = knowledge.judge(checks, setup.changed, before)
        sound = timely * raised.sound_fast if setup.fast else min(timely, raised.sound_now)
        for part, open_, answer, weight in (
            (day.decided, day.decided_open, told.decided, timely),
            (day.checkable, day.checkable_open, told.complete, sound),
            (day.qualified, day.qualified_open, told.qualified, sound),
            (day.safe, day.safe_open, told.safety, timely),
        ):
            if answer is None:
                open_[name] += weight
            elif answer:
                part[name] += weight
        if (
            setup.security_first and checks is not None and checks.open
            and not checks.refused and checks.open <= knowledge.SAFETY
        ):  # fmt: skip
            day.readable[name] += timely


def _connection(
    rng: random.Random, traces: Mapping[str, Sequence[Trace]], setup: Setup, prices: Prices,
    day: Day, room: float, position: int, grant: Callable[[float, bool, int], bool] | None = None,
) -> tuple[float, int, bool]:  # fmt: skip
    """`grant`: asks for the credits of an extension, by the seconds into the connection."""
    policy = setup.policy
    limit = setup.session_bytes - watchpolicy.reserve_of(policy)
    refill = policy is not None and policy.refill_after is not None
    wait = min(dc.IDLE_SECONDS, policy.refill_after or 1e9) if policy else dc.IDLE_SECONDS
    most = setup.slots if policy is None or policy.slots is None else policy.slots
    if setup.extend_bytes:
        limit = min(limit, setup.session_bytes - dc.EXTEND_MARGIN_BYTES)
    rotation = (policy and policy.rotation) or setup.rotation
    held: list[_Slot] = []
    received = clock = quiet = 0.0
    outcome, running = "DAY_ENDED", False
    while clock < room:
        slots = watchpolicy.slots_now(policy, most, 1 - received / limit)
        while len(held) < slots:
            pool = traces[OF_ROTATION[rotation[position % len(rotation)]]]
            position += 1
            trace = rng.choice(pool)
            rule = watchpolicy.rules_for(policy, REASON_OF[trace.kind])
            held.append(_Slot(trace, _life(rng, pool, trace, rule)))
            quiet = 0.0  # the answer to the subscription is a message too
        clock += STEP
        messages, before = 0, received
        for slot in held:
            plain, trades = slot.sent(rng, STEP)
            messages += plain + trades
            received += plain * prices.plain + trades * prices.trade
            slot.age += STEP
        quiet = 0.0 if messages else quiet + STEP
        full = received >= limit
        if full:
            running = any(_trading(s) for s in held)
            # A burst may need more than one extension: every one is asked for.
            while (
                full
                and setup.extend_bytes
                and grant is not None
                and grant(clock, running, position)
            ):
                limit += setup.extend_bytes
                full = received >= limit
        if full and received > before:
            # The bytes were used up inside the step: what came after them was never sent.
            unused = min(float(STEP), STEP * (received - limit) / (received - before))
            clock -= unused
            for slot in held:
                slot.age = max(0.0, slot.age - unused)
        done = [s for s in held if s.age >= s.until]
        if quiet >= wait:
            day.silent += quiet
            for slot in held:  # as recorded: observed up to the last frame
                slot.age = max(0.0, min(slot.age, slot.until) - quiet)
            if not refill:
                outcome = "IDLE"
                break
            done, quiet = list(held), 0.0
        for slot in done:
            slot.age = min(slot.age, slot.until)
            held.remove(slot)
            _close(day, slot, setup)
            if not slot.trace.silent:
                # It still sends until the end of its subscription has arrived: paid, unseen.
                rate = LATE / max(1.0, slot.trace.seconds)
                trades = len(slot.trace.trades)
                received += rate * (
                    max(0, slot.trace.messages - trades) * prices.plain + trades * prices.trade
                )
        if full:
            outcome = "SESSION_BYTES"
            break
        if setup.disconnects and rng.random() < setup.disconnects * STEP / 3_600:
            outcome = "DISCONNECTED"
            break
    for slot in held:
        slot.age = min(slot.age, slot.until)
        _close(day, slot, setup)
    day.outcomes[outcome] += 1
    day.connected += clock
    return clock, position, running and outcome == "SESSION_BYTES"


def _trading(slot: _Slot) -> bool:
    recent = bisect_right(slot.trace.trades, slot.age - dc.TRADING_SECONDS)
    return bisect_right(slot.trace.trades, slot.age) > recent


def simulate_day(
    traces: Mapping[str, Sequence[Trace]], setup: Setup, prices: Prices,
    seed: int, day_credits: int = DAY_CREDITS,
) -> Day:  # fmt: skip
    """One UTC day, the same draws for every setup until their rules part. The release of
    every step is asked before a connection opens, and no day reserves more than its
    credits, whatever the plan."""
    rng = random.Random(f"efficiency-1:{seed}")
    day, clock, position, start = Day(), 0.0, 0, datetime(2027, 1, 1, tzinfo=UTC)
    pacing = setup.pacing or dayplan.PLANS["HOURLY"]
    last: datetime | None = None
    further: datetime | None = None  # the last extension
    began: tuple[datetime, int] | None = None  # the step, and what was reserved by then
    idle_from: float | None = None
    running, ended = False, 0.0
    rotation = (setup.policy and setup.policy.rotation) or setup.rotation

    def allowed(at: float, cost: int, runs: bool, place: int, after: datetime | None) -> bool:
        nonlocal began
        now = start + timedelta(seconds=at)
        wanted = dayplan.purposes(rotation[place % len(rotation)], runs)
        step = dayplan.step_of(pacing, now)
        if began is None or began[0] != step:
            began = step, day.credits
        most = dayplan.allowance(
            pacing, day_credits, now, used=day.credits, cost=cost, last_start=after,
            wanted=wanted, before=began[1],
        )  # fmt: skip
        if setup.requests is not None and day.requests >= setup.requests:
            return False
        return day.credits + cost <= min(most, day_credits)

    def spend(at: float, cost: int) -> None:
        day.credits += cost
        day.by_hour[int(at // 3_600)] += cost

    def extended(into: float, runs: bool, place: int, opened: float) -> bool:
        nonlocal further
        at = opened + into
        after = last if further is None or last is None else max(last, further)
        if at >= DAY or not allowed(at, setup.more, runs, place, after):
            return False
        further = start + timedelta(seconds=at)
        spend(at, setup.more)
        day.extensions += 1
        return True

    while clock < DAY - STEP:
        now = start + timedelta(seconds=clock)
        # Between two connections nobody watches: after a while nobody knows if it still runs.
        runs = running and clock - ended <= dc.TRADING_SECONDS
        if not allowed(clock, setup.cost, runs, position, last):
            idle_from = clock if idle_from is None else idle_from
            following = (dayplan.next_release(pacing, now) - start).total_seconds()
            clock = min(float(DAY), following)
            continue
        if idle_from is not None:
            day.pauses.append((idle_from, clock))
            idle_from = None
        spend(clock, setup.cost)
        last = now  # an extension begins no connection
        day.connections += 1
        took, position, running = _connection(
            rng, traces, setup, prices, day, DAY - clock, position,
            partial(extended, opened=clock),
        )  # fmt: skip
        clock += took
        ended = clock
        if setup.disconnects:
            clock += dc.BACKOFF_SECONDS[0]
    if idle_from is not None:
        day.pauses.append((idle_from, float(DAY)))
    if day.credits > day_credits:
        raise AssertionError("BUDGET_EXCEEDED")
    return day


def _range(values: Sequence[float], digits: int = 2) -> dict[str, float]:
    own = sorted(values)
    last = len(own) - 1
    return {
        "mean": round(mean(own), digits), "low": round(own[int(0.05 * last)], digits),
        "high": round(own[round(0.95 * last)], digits),
    }  # fmt: skip


def _per(days: Sequence[Day], part: Any, unit: float = 1.0) -> float | None:
    """Credits for one: over all days together, so a day without any is not left out."""
    whole = sum(part(d) for d in days) / unit
    return round(sum(d.credits for d in days) / whole, 2) if whole else None


def _per_1000(days: Sequence[Day], part: Callable[[Day], float]) -> float | None:
    credits = sum(d.credits for d in days)
    return round(1_000 * sum(part(d) for d in days) / credits, 2) if credits else None


def report(days: Sequence[Day]) -> dict[str, Any]:
    def total(name: str) -> Any:
        return lambda d: sum(getattr(d, name).values())

    pauses = [[b - a for a, b in d.pauses if b > a] for d in days]
    strategies = sorted({s for d in days for s in d.signals})
    evaluable = total("checkable")

    def possible(name: str) -> Any:
        """The certain ones and those nobody can answer: the most it can have been."""
        return lambda d: total(name)(d) + total(f"{name}_open")(d)

    return {
        "state": "SIMULATED", "days": len(days),
        "credits": _range([d.credits for d in days], 0),
        "connections": _range([d.connections for d in days], 1),
        "time_share": _range([(d.connected - d.silent) / DAY for d in days], 4),
        "connected_share": _range([d.connected / DAY for d in days], 4),
        "market_hours": _range([d.market_seconds / 3_600 for d in days]),
        "market_hours_with_trades": _range([d.active_seconds / 3_600 for d in days]),
        "assumed_share": share(
            sum(d.assumed_seconds for d in days), sum(d.market_seconds for d in days)
        ),
        "markets": _range([len(d.markets) for d in days], 1),
        "watches": _range([d.watches for d in days], 1),
        "recorded_long_watches": {
            str(n): _range([d.recorded[n] for d in days], 1) for n in LENGTHS
        },
        "at_least_300": _range([d.long[300] for d in days], 1),
        "long_watches": {str(n): _range([d.long[n] for d in days], 1) for n in LENGTHS},
        "long_watches_with_trades": {
            str(n): _range([d.long_active[n] for d in days], 1) for n in LENGTHS
        },
        "signal_windows": {str(n): _range([d.before[n] for d in days]) for n in LENGTHS},
        "provable_windows": {str(n): _range([d.provable[n] for d in days]) for n in LENGTHS},
        "timely_possible": _range([total("timely_possible")(d) for d in days]),
        "extensions": _range([d.extensions for d in days], 1),
        "requests": _range([d.requests for d in days], 1),
        "most_requests": max(d.requests for d in days),
        "by_kind": {
            k: share(sum(d.kinds[k] for d in days), sum(d.watches for d in days)) for k in CLASSES
        },
        "per_1000_credits": {
            name: _per_1000(days, part)
            for name, part in (
                ("signals", total("signals")), ("timely", total("timely")),
                ("decided", total("decided")), ("checkable", evaluable),
                ("checkable_possible", possible("checkable")),
                ("decided_possible", possible("decided")), ("safety", total("safe")),
                ("timely_possible", total("timely_possible")), ("positions", total("positions")),
                ("usable_trades", lambda d: d.usable), ("new_wallets", lambda d: d.new_wallets),
                ("long_watches_300", lambda d: d.long[300]),
                ("long_watches_300_with_trades", lambda d: d.long_active[300]),
                ("market_minutes", lambda d: d.market_seconds / 60),
            )
        },
        "trades": _range([d.trades for d in days], 1),
        "usable_trades": _range([d.usable for d in days], 1),
        "new_wallets": _range([d.new_wallets for d in days], 1),
        "signals": _range([total("signals")(d) for d in days], 1),
        "timely": _range([total("timely")(d) for d in days], 1),
        "decided": _range([total("decided")(d) for d in days], 1),
        "checkable": _range([evaluable(d) for d in days]),
        "checkable_possible": _range([possible("checkable")(d) for d in days]),
        "decided_possible": _range([possible("decided")(d) for d in days], 1),
        "qualified": _range([total("qualified")(d) for d in days]),
        "qualified_possible": _range([possible("qualified")(d) for d in days]),
        "safety": _range([total("safe")(d) for d in days]),
        "safety_possible": _range([possible("safe")(d) for d in days]),
        # The primary figure is only comparable where no check lost its ground.
        "checks": "NOT_VERIFIED" if any(d.checkable_open or d.decided_open for d in days)
        else "VERIFIED",
        "without_price_share": share(
            sum(total("signals")(d) - total("positions")(d) for d in days),
            sum(total("signals")(d) for d in days),
        ),
        "whole_watch_share": share(
            sum(d.recorded[300] for d in days), sum(d.watches for d in days)
        ),
        "readable": _range([total("readable")(d) for d in days]),
        "positions": _range([total("positions")(d) for d in days], 1),
        "by_strategy": {
            s: {
                k: round(mean(getattr(d, k)[s] for d in days), 2)
                for k in ("signals", "timely", "decided", "checkable", "checkable_open",
                          "readable", "positions")
            }
            for s in strategies
        },
        "credits_per_market_hour": _per(days, lambda d: d.market_seconds, 3_600),
        "credits_per_hour_with_trades": _per(days, lambda d: d.active_seconds, 3_600),
        "credits_per_usable_trade": _per(days, lambda d: d.usable),
        "credits_per_new_wallet": _per(days, lambda d: d.new_wallets),
        "credits_per_timely": _per(days, total("timely")),
        "credits_per_decided": _per(days, total("decided")),
        "credits_per_checkable": _per(days, evaluable),
        "credits_per_position": _per(days, total("positions")),
        "first_pause_hour": _range(
            [min((a for a, _ in d.pauses), default=float(DAY)) / 3_600 for d in days]
        ),
        "pause_hours": _range([sum(p) / 3_600 for p in pauses]),
        "longest_pause_minutes": _range([max(p, default=0.0) / 60 for p in pauses], 1),
        "worst_case_credits": max(d.credits for d in days),
        "credits_by_hour": [round(mean(d.by_hour[h] for d in days), 1) for h in range(24)],
        "outcomes": dict(sum((d.outcomes for d in days), Counter[str]())),
    }  # fmt: skip


def run(
    traces: Mapping[str, Sequence[Trace]], setup: Setup, prices: Prices, *,
    days: int, day_credits: int = DAY_CREDITS,
) -> dict[str, Any]:  # fmt: skip
    found = report([simulate_day(traces, setup, prices, n, day_credits) for n in range(days)])
    pool = sum(len(own) for own in traces.values())
    # The same recorded watch is drawn again and again: no simulated day is a day of trading.
    return {**found, "recorded_watches": pool,
            "drawn_per_recorded": round(found["watches"]["mean"] * days / pool, 1)}  # fmt: skip


def grouped(traces: Sequence[Trace]) -> dict[str, list[Trace]]:
    found: dict[str, list[Trace]] = {k: [t for t in traces if t.kind == k] for k in CLASSES}
    for kind, own in found.items():
        if len(own) < MIN_WATCHES:
            raise ValueError(f"TOO_FEW_WATCHES:{kind}:{len(own)}")
    return found


# ------------------------------------------------------------------- the named scenarios

GRID: Final = [
    watchpolicy.WatchPolicy(
        f"Y{messages}_{round(100 * least)}_S{slots}", "Raster", refill_after=90, max_refills=3,
        yield_messages=messages, yield_share=least, extend_trades=10, slots=slots,
        rotation=watchpolicy.ROTATION_FRESH, margin_bytes=16_000,
    )
    for messages in (75, 150, 300)
    for least in (0.02, 0.05, 0.10)
    for slots in (2, 3, 4)
]  # fmt: skip


@dataclass(frozen=True)
class Choice:
    """What the earlier part of the recording chose, one thing after the other."""

    policy: watchpolicy.WatchPolicy
    session_bytes: int = dc.SESSION_BYTES
    extend_bytes: int = 0
    pacing: str = "SPREAD"
    # The rules with the most usable trades in the earlier part, shown beside the choice.
    trades: watchpolicy.WatchPolicy | None = None


SIZES: Final[dict[str, tuple[int, int]]] = {
    "0.25": (250_000, 0), "0.5": (500_000, 0), "1.0": (1_000_000, 0), "1.5": (1_500_000, 0),
    "2.0": (2_000_000, 0),
    "0.5+0.5": (500_000, 500_000), "1.0+0.5": (1_000_000, 500_000),
    "2.0+0.5": (2_000_000, 500_000),
}  # fmt: skip
HOLDS: Final[dict[str, dict[str, int]]] = {
    "NONE": {}, "NEAR_60": {"near_seconds": 60},
    "300": {"hold_seconds": 300}, "600": {"hold_seconds": 600}, "900": {"hold_seconds": 900},
    "300_AFTER_3": {"hold_seconds": 300, "hold_trades": 3},
    "600_AFTER_3": {"hold_seconds": 600, "hold_trades": 3},
    "900_AFTER_3": {"hold_seconds": 900, "hold_trades": 3},
}  # fmt: skip


def variants(best: Choice, disconnects: float = 0.0) -> dict[str, tuple[str, str, Setup]]:
    """One dimension at a time, as (dimension, name, rules): against today's rules for the
    size, the release and the number of markets, against the chosen ones for the rest."""
    found: dict[str, tuple[str, str, Setup]] = {}
    refill = watchpolicy.POLICIES["REFILL"]
    for key, (size, more) in SIZES.items():
        found[f"size:{key}"] = "size", f"{key} MB", Setup(session_bytes=size, extend_bytes=more)
        found[f"size_refill:{key}"] = (
            "size_refill", f"{key} MB, nachbesetzt",
            Setup(refill, session_bytes=size, extend_bytes=more),
        )  # fmt: skip
    for key, plan in dayplan.PLANS.items():
        found[f"pacing:{key}"] = "pacing", plan.name, Setup(pacing=plan)
        found[f"pacing_best:{key}"] = (
            "pacing_best", plan.name,
            replace(whole(best), pacing=plan),
        )  # fmt: skip
    for count in (1, 2, 3, 4):
        found[f"slots:{count}"] = "slots", f"{count} Märkte", Setup(slots=count)
    low = replace(refill, key="LOW", refill_after=None, margin_bytes=0, slots_low=2, low_share=0.5)
    found["slots:DYNAMIC"] = "slots", "4, unter halbem Rest 2", Setup(low)
    for key in HOLDS:
        own = held(best.policy, key, f"HOLD_{key}")
        found[f"hold:{key}"] = "hold", f"Mindestdauer {key}", replace(whole(best), policy=own)
    if best.trades is not None:
        found["goal:TRADES"] = (
            "goal", "Nach nutzbaren Trades gewählt", replace(whole(best), policy=best.trades),
        )  # fmt: skip
    return {k: (d, n, replace(s, disconnects=disconnects)) for k, (d, n, s) in found.items()}


def held(policy: watchpolicy.WatchPolicy, name: str, key: str) -> watchpolicy.WatchPolicy:
    own = HOLDS[name]
    return replace(
        policy, key=key, hold_seconds=own.get("hold_seconds", 0),
        hold_trades=own.get("hold_trades", 0), near_seconds=own.get("near_seconds", 0),
    )  # fmt: skip


def whole(best: Choice) -> Setup:
    return Setup(
        best.policy, dayplan.PLANS[best.pacing], session_bytes=best.session_bytes,
        extend_bytes=best.extend_bytes, fast=True, security_first=True, proofs=True,
    )  # fmt: skip


def scenarios(best: Choice, disconnects: float = 0.0) -> dict[str, tuple[str, Setup]]:
    """Each one changes one thing against S0; the combinations are simulated as a whole. S8
    follows accounts of established pools, a different source: `report.established`.
    `disconnects`: breaks per connected hour as measured, the same for all."""
    refill = watchpolicy.POLICIES["REFILL"]
    plans = dayplan.PLANS
    choice = replace(best.policy, refill_after=None, slots=None, margin_bytes=0, key="CHOICE")
    size = Setup(session_bytes=best.session_bytes, extend_bytes=best.extend_bytes)
    if size == Setup():  # today's size was the best one: the nearest other one is shown
        size = Setup(session_bytes=1_500_000)
    # Likewise: where today's release was the best one, the even one shows what it would do.
    even = best.pacing if best.pacing != "HOURLY" else "SPREAD"
    combined = replace(whole(best), security_first=False, proofs=False)
    found = {
        "S0": ("Bestand", Setup()),
        "S1": ("Freie Plätze nachbesetzen", Setup(refill)),
        "S2": ("Andere Reservierungsgröße", size),
        "S3": ("Budget gleichmäßiger über den Tag", Setup(pacing=plans[even])),
        "S4": ("Marktauswahl und Verlängerung", Setup(choice)),
        "S5": ("Weniger Märkte, länger", Setup(slots=2)),
        "S6": ("Sicherheitsprüfung nach Dringlichkeit", Setup(security_first=True)),
        "S7": ("Schnelle lokale Erkennung", Setup(fast=True)),
        "S9": ("Beste Kombination", combined),
        "S10": ("Robuste Kombination mit Reserve", replace(combined, pacing=plans["RESERVE"])),
        "S11": ("Laufende Beobachtungsnachweise", Setup(proofs=True)),
        "S12": ("Korrekte Verfügbarkeit, realistischer Einstieg", Setup(fast=True, proofs=True)),
        "S13": ("Gesamtkonfiguration, Kandidat für einen Versuch", whole(best)),
    }
    return {k: (name, replace(s, disconnects=disconnects)) for k, (name, s) in found.items()}


def rated(
    best: Choice, traces: Mapping[str, Sequence[Trace]], prices: Prices,
    *, days: int, disconnects: float = 0.0,
) -> dict[str, Any]:  # fmt: skip
    setup, policy = replace(whole(best), disconnects=disconnects), best.policy
    found = run(traces, setup, prices, days=days)
    return {
        "policy": policy.key, "usable_trades": found["usable_trades"]["mean"],
        "time_share": found["time_share"]["mean"],
        "hours_with_trades": found["market_hours_with_trades"]["mean"],
        "signals": found["signals"]["mean"],
        "long_watches_300": found["recorded_long_watches"]["300"]["mean"],
        "size": best.session_bytes, "more": best.extend_bytes, "pacing": best.pacing,
    }  # fmt: skip


def better(rows: Sequence[Mapping[str, Any]], least: float = 0.95) -> int:
    """The place of the row with the most full windows of trading markets, among those that
    watch nearly as much of the day as the best one. Only windows that lie inside the
    recording count, or holding a market would pay itself. Neither looks at a result."""
    most = max(r["time_share"] for r in rows)
    kept = [n for n, r in enumerate(rows) if r["time_share"] >= least * most]
    return max(kept, key=lambda n: (rows[n]["long_watches_300"], rows[n]["time_share"], -n))


def chosen(rows: Sequence[Mapping[str, Any]], by: str = "") -> watchpolicy.WatchPolicy:
    """The policy of the grid, by the rule of `better`: coverage and full windows are what
    is asked for. Never by signals or results: those are too few, and choosing by them would
    be choosing the outcome. `by`: another figure alone, for comparison."""
    best = max(rows, key=lambda r: (r[by], r["policy"])) if by else rows[better(rows)]
    return next(p for p in GRID if p.key == best["policy"])


def rivals(rows: Sequence[Mapping[str, Any]], count: int = 3) -> list[watchpolicy.WatchPolicy]:
    """The next best policies: where they come close, the choice between them is chance."""
    first = chosen(rows).key
    own = sorted(rows, key=lambda r: (r["time_share"], r["policy"]), reverse=True)
    names = [r["policy"] for r in own if r["policy"] != first][:count]
    return [next(p for p in GRID if p.key == name) for name in names]


def targets(results: Mapping[str, dict[str, Any]], optimism: float = 1.0) -> list[dict[str, Any]]:
    """Which simulated rules reach a share of the day, at the unchanged credits. The
    lower end of the days counts, less what S0 promised beyond the measured time."""
    optimism = max(1.0, optimism)
    out = []
    for goal in TARGETS:
        reached = {k: v for k, v in results.items() if v["time_share"]["low"] / optimism >= goal}
        almost = [k for k, v in results.items() if v["time_share"]["mean"] / optimism >= goal]
        least = min(reached, key=lambda k: results[k]["time_share"]["mean"], default=None)
        out.append(
            {
                "share": goal,
                "state": "SIMULATED_REACHED" if reached else "NOT_REACHED",
                "by": sorted(reached),
                "by_the_mean_only": sorted(set(almost) - set(reached)),
                "with": None if least is None else {
                    k: results[least][k]
                    for k in ("time_share", "market_hours", "market_hours_with_trades",
                              "credits", "markets", "usable_trades", "new_wallets", "signals")
                },
            }
        )  # fmt: skip
    return out


__all__ = [
    "CLASSES", "HOLDS", "LENGTHS", "SIZES", "Choice", "Day", "Prices", "Raised", "Setup",
    "Trace", "better", "chosen", "cut", "grouped", "held", "rated", "report", "rivals", "run",
    "scenarios", "simulate_day", "targets", "variants", "whole",
]  # fmt: skip
