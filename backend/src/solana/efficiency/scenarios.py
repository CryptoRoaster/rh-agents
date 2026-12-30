"""What other rules would have made of the same credits: S0 to S15. Pure, seeded.

An extension of `markets.simulate`, whose arrival process and constants it uses. A slot
draws a watch that was really recorded; its trades, new wallets and signals count only
up to the moment the simulated rule would have ended it, and only as far as they were
recorded. A watch that would have gone on longer adds time, never trades: what nobody
saw is not assumed.

Watches are drawn from one part of the recording to choose parameters and from the later
part to judge them. Everything here is SIMULATED; nothing is reserved and nothing asked.
"""

from __future__ import annotations

import random
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from statistics import mean
from typing import Any, Final

from src.solana.hub.parts import share
from src.solana.markets.simulate import STEP, _arrivals
from src.solana.wallets import dayplan, watchpolicy
from src.solana.wallets import discovery as dc

DAY: Final = 86_400
DAY_CREDITS: Final = 2_000
CLASSES: Final = ("fresh", "comparison", "rewatch")
OF_ROTATION: Final = {"FRESH": "fresh", "COMPARISON": "comparison", "REWATCH": "rewatch"}
TARGETS: Final = (0.50, 0.60, 0.70, 0.80)
AFTER: Final = 90.0  # seconds of observation the primary entry and exit need: 30 s and 60 s
MIN_WATCHES: Final = 20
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

    offset: float  # seconds into the watch
    strategy: str
    open_checks: frozenset[str]
    refused: bool  # by a check on its merits: decided, whatever else is open
    # Stored before its end by the running operation: 0 or 1, and for a signal from before
    # that operation existed the measured share of its strategy.
    timely_now: float
    timely_fast: bool  # by the event-driven detection of the replay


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
    mint: str = ""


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

    @property
    def cost(self) -> int:
        """Always the whole maximum: a cheaper reservation needs a smaller connection."""
        return dc.estimated_credits(self.session_bytes)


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
    trades: int = 0
    usable: int = 0
    new_wallets: int = 0
    signals: Counter[str] = field(default_factory=Counter)
    timely: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # in time and with a final answer
    decided: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # in time, every check answered
    checkable: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    # undecided for a reading alone
    readable: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    positions: Counter[str] = field(default_factory=Counter)  # observed through the exit
    outcomes: Counter[str] = field(default_factory=Counter)
    pauses: list[tuple[float, float]] = field(default_factory=list)
    by_hour: list[int] = field(default_factory=lambda: [0] * 24)


@dataclass
class _Slot:
    trace: Trace
    until: float  # seconds of its own time when it makes room
    age: float = 0.0

    def sent(self, rng: random.Random, step: float) -> tuple[int, int]:
        """Messages without and with a trade in the next `step` seconds; none in its last
        silence or after its end. Beyond the recording trades are paid for at the rate the
        market had, though none of them is counted as seen."""
        trace = self.trace
        # The assumed silence never swallows a recorded trade, and a watch shorter than a
        # step still sent all it sent.
        latest = min(trace.seconds, trace.trades[-1]) if trace.trades else 0.0
        sending = max(1.0, trace.seconds - trace.silent, latest)
        left = (self.until if not trace.silent else sending) - self.age
        span = max(0.0, min(step, left))
        plain = _arrivals(rng, max(0, trace.messages - len(trace.trades)) / sending * span)
        end = self.age + span
        trades = bisect_right(trace.trades, end) - bisect_right(trace.trades, self.age)
        if not self.age:
            trades += bisect_right(trace.trades, 0.0)
        beyond = end - max(self.age, trace.seconds)
        if beyond > 0:
            trades += _arrivals(rng, len(trace.trades) / sending * beyond)
        return plain, trades


def cut(trace: Trace, policy: watchpolicy.WatchPolicy | None) -> float:
    """When a policy would have ended this watch, by what it had shown until then."""
    end = trace.seconds
    if policy is None:
        return end
    if policy.probe_seconds and trace.seconds > policy.probe_seconds:
        # Without a trade the first message is unknown: a watch with messages stays.
        if not trace.messages:
            end = min(end, float(policy.probe_seconds))
    if policy.yield_messages and trace.messages >= policy.yield_messages:
        rate = trace.messages / trace.seconds
        for count in range(policy.yield_messages, trace.messages + 1, 25):
            at = count / rate
            if bisect_right(trace.trades, at) < policy.yield_share * count:
                end = min(end, at)
                break
    return end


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
        return end
    rate = trace.messages / trace.seconds
    alike = [
        t for t in pool
        if t.seconds > end and not t.censored
        and (rate + FLOOR) / NEAR <= t.messages / t.seconds + FLOOR <= (rate + FLOOR) * NEAR
    ]  # fmt: skip
    longest = float(dc.MAX_WATCH_SECONDS)
    until = max(end, cut(rng.choice(alike), policy)) if alike else longest
    if rate:
        until = min(until, max(end, dc.STORM_MESSAGES / rate))
    return min(until, longest)


def _close(day: Day, slot: _Slot, setup: Setup) -> None:
    trace, seen = slot.trace, min(slot.age, slot.trace.seconds)
    day.watches += 1
    day.markets.add(trace.mint)
    day.market_seconds += slot.age
    day.assumed_seconds += slot.age - seen
    traded = bisect_right(trace.trades, seen)
    if traded:
        day.active_seconds += seen
    for length in (30, 60, 120, 300, 600, 900):
        day.long[length] += slot.age >= length
    day.trades += traded
    day.usable += bisect_right(trace.usable, seen)
    day.new_wallets += bisect_right(trace.new_wallets, seen)
    for raised in trace.signals:
        if raised.offset > seen:
            continue
        name = raised.strategy
        day.signals[name] += 1
        timely = raised.timely_fast if setup.fast else raised.timely_now
        if raised.offset + AFTER <= seen:
            day.positions[name] += 1
        if not timely:
            continue
        day.timely[name] += timely
        day.decided[name] += timely * (raised.refused or not raised.open_checks)
        if not raised.open_checks:
            day.checkable[name] += timely
        elif (
            setup.security_first and not raised.refused
            and raised.open_checks <= {"security", "program", "limits"}
        ):  # fmt: skip
            day.readable[name] += timely


def _connection(
    rng: random.Random, traces: Mapping[str, Sequence[Trace]], setup: Setup, prices: Prices,
    day: Day, room: float, position: int,
) -> tuple[float, int]:  # fmt: skip
    policy = setup.policy
    limit = setup.session_bytes - (0 if policy is None else policy.margin_bytes)
    refill = policy is not None and policy.refill_after is not None
    wait = min(dc.IDLE_SECONDS, policy.refill_after or 1e9) if policy else dc.IDLE_SECONDS
    slots = setup.slots if policy is None or policy.slots is None else policy.slots
    rotation = (policy and policy.rotation) or setup.rotation
    held: list[_Slot] = []
    received = clock = quiet = 0.0
    outcome = "DAY_ENDED"
    while clock < room:
        while len(held) < slots:
            pool = traces[OF_ROTATION[rotation[position % len(rotation)]]]
            position += 1
            trace = rng.choice(pool)
            held.append(_Slot(trace, _life(rng, pool, trace, policy)))
            quiet = 0.0  # the answer to the subscription is a message too
        clock += STEP
        messages = 0
        for slot in held:
            plain, trades = slot.sent(rng, STEP)
            messages += plain + trades
            received += plain * prices.plain + trades * prices.trade
            slot.age += STEP
        quiet = 0.0 if messages else quiet + STEP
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
        if received >= limit:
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
    return clock, position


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
    idle_from: float | None = None
    while clock < DAY - STEP:
        now = start + timedelta(seconds=clock)
        allowed = dayplan.allowance(
            pacing, day_credits, now, used=day.credits, cost=setup.cost, last_start=last
        )
        if day.credits + setup.cost > min(allowed, day_credits):
            idle_from = clock if idle_from is None else idle_from
            following = (dayplan.next_release(pacing, now) - start).total_seconds()
            clock = min(float(DAY), following)
            continue
        if idle_from is not None:
            day.pauses.append((idle_from, clock))
            idle_from = None
        day.credits += setup.cost
        day.connections += 1
        day.by_hour[int(clock // 3_600)] += setup.cost
        last = now
        took, position = _connection(
            rng, traces, setup, prices, day, DAY - clock, position
        )  # fmt: skip
        clock += took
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


def report(days: Sequence[Day]) -> dict[str, Any]:
    def total(name: str) -> Any:
        return lambda d: sum(getattr(d, name).values())

    pauses = [[b - a for a, b in d.pauses if b > a] for d in days]
    strategies = sorted({s for d in days for s in d.signals})
    evaluable = total("checkable")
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
        "at_least_300": _range([d.long[300] for d in days], 1),
        "trades": _range([d.trades for d in days], 1),
        "usable_trades": _range([d.usable for d in days], 1),
        "new_wallets": _range([d.new_wallets for d in days], 1),
        "signals": _range([total("signals")(d) for d in days], 1),
        "timely": _range([total("timely")(d) for d in days], 1),
        "decided": _range([total("decided")(d) for d in days], 1),
        "checkable": _range([evaluable(d) for d in days]),
        "readable": _range([total("readable")(d) for d in days]),
        "positions": _range([total("positions")(d) for d in days], 1),
        "by_strategy": {
            s: {
                k: round(mean(getattr(d, k)[s] for d in days), 2)
                for k in ("signals", "timely", "decided", "checkable", "readable",
                          "positions")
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
    return report([simulate_day(traces, setup, prices, n, day_credits) for n in range(days)])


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


def scenarios(
    best: watchpolicy.WatchPolicy, disconnects: float = 0.0
) -> dict[str, tuple[str, Setup]]:
    """Each one changes one thing against S0; the combinations are simulated as a whole.
    `disconnects`: breaks per connected hour as measured, the same for all but S14."""
    refill = watchpolicy.POLICIES["REFILL"]
    plans = dayplan.PLANS
    choice = replace(best, refill_after=None, slots=None, key="CHOICE")
    robust = replace(best, key="ROBUST")
    everything = Setup(best, plans["SPREAD"], fast=True, security_first=True)
    found = {
        "S0": ("Bestand", Setup()),
        "S1": ("Freie Plätze nachbesetzen", Setup(refill)),
        "S2": ("Kleinere Verbindung, kleinere Reservierung", Setup(session_bytes=1_000_000)),
        "S3": ("Budget gleichmäßig über den Tag", Setup(pacing=plans["SPREAD"])),
        "S4": ("Marktauswahl und Verlängerung", Setup(choice)),
        "S5": ("Weniger Märkte, länger", Setup(slots=2)),
        "S6": ("Sicherheitsprüfung nach Dringlichkeit", Setup(security_first=True)),
        "S7": ("Schnelle lokale Erkennung", Setup(fast=True)),
        "S9": ("Beste Kombination", Setup(best, plans["SPREAD"], fast=True)),
        "S10": ("Robuste Kombination mit Reserve", Setup(robust, plans["RESERVE"], fast=True)),
        "S14": ("Gesamtsystem bei dreifach so vielen Abbrüchen", everything),
        "S15": ("Gesamtsystem", everything),
    }
    return {
        k: (name, replace(s, disconnects=disconnects * (3 if k == "S14" else 1)))
        for k, (name, s) in found.items()
    }


def rated(
    policy: watchpolicy.WatchPolicy, traces: Mapping[str, Sequence[Trace]], prices: Prices,
    *, days: int, disconnects: float = 0.0,
) -> dict[str, Any]:  # fmt: skip
    setup = Setup(policy, dayplan.PLANS["SPREAD"], disconnects=disconnects)
    found = run(traces, setup, prices, days=days)
    return {
        "policy": policy.key, "usable_trades": found["usable_trades"]["mean"],
        "time_share": found["time_share"]["mean"],
        "hours_with_trades": found["market_hours_with_trades"]["mean"],
        "signals": found["signals"]["mean"],
    }  # fmt: skip


def chosen(rows: Sequence[Mapping[str, Any]]) -> watchpolicy.WatchPolicy:
    """The policy with the most trades on supported curves per credit in the earlier part.
    Trades, not signals or results: those are too few, and choosing by them would be
    choosing the outcome."""
    best = max(rows, key=lambda r: (r["usable_trades"], r["policy"]))
    return next(p for p in GRID if p.key == best["policy"])


def rivals(rows: Sequence[Mapping[str, Any]], count: int = 3) -> list[watchpolicy.WatchPolicy]:
    """The next best policies: where they come close, the choice between them is chance."""
    own = sorted(rows, key=lambda r: (r["usable_trades"], r["policy"]), reverse=True)
    return [next(p for p in GRID if p.key == r["policy"]) for r in own[1 : count + 1]]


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
    "CLASSES", "Day", "Prices", "Raised", "Setup", "Trace", "cut", "grouped", "report", "run",
    "chosen", "rated", "rivals", "scenarios", "simulate_day", "targets",
]  # fmt: skip
