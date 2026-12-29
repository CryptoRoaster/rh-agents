"""What the same credits would have bought under other observation rules. Pure.

A trace-driven simulation: a simulated slot draws a watch that was really
recorded (its length, its messages, its new traders), and the connection, its
bytes, its reservation and the hourly allowance follow the constants of the
running discovery. Nothing is reallocated: this only computes.

What it cannot know it says: a market nobody watched has no recorded watch.
Established markets were watched only through account subscriptions of a few
pools, so their figures rest on those, and wallet figures for them stay None.

    A  the running rule: 120 s without a message ends the connection
    B  the same markets and budget, a quiet market hands its slot to the next
    C  account subscriptions of established pools only
    D  50 % established, 25 % 1 to 24 h, 15 % new, 10 % random
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from statistics import mean
from typing import Any, Final

STEP: Final = 10  # seconds of simulated time
SLOTS: Final = 4
SESSION_BYTES: Final = 2_000_000
SESSION_CREDITS: Final = 41
IDLE: Final = 120
MAX_WATCH: Final = 1_800
STATE_BYTES: Final = 500_000
STATE_CREDITS: Final = 11
STATE_SLOTS: Final = 15
FULL_COURSE: Final = 3_600
MIX: Final = {"established": 0.50, "young": 0.25, "fresh": 0.15, "random": 0.10}

VARIANTS: Final[dict[str, str]] = {
    "A": "Heutige Regel",
    "B": "Freie Plätze nachbesetzen, Budget unverändert",
    "C": "Nur etablierte Märkte über Kontoabonnements",
    "D": "Mischung 50/25/15/10",
}


@dataclass(frozen=True)
class Draw:
    """One recorded watch."""

    seconds: float
    messages: int
    new_traders: int
    trades: int
    censored: bool  # it ended with its connection: how long it would have gone on is open


@dataclass
class Measured:
    draws: dict[str, list[Draw]]
    bytes_per_message: float
    pool_bytes_per_hour: float | None  # account subscription of one pool
    curve_bytes_per_hour: float | None
    pool_markets: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class Outcome:
    credits: int = 0
    connections: int = 0
    connected: float = 0.0
    market_seconds: float = 0.0
    markets: int = 0
    full_courses: int = 0
    new_traders: int | None = 0
    aborted: int = 0  # watches cut off by the end of their connection
    idle_ends: int = 0
    slot_seconds: float = 0.0


@dataclass
class _Slot:
    draw: Draw
    life: float  # when the discovery would free the slot
    age: float = 0.0
    traders: float = 0.0


def _life(rng: random.Random, pool: Sequence[Draw], first: Draw) -> float:
    """A watch cut off by its connection goes on like another recorded one."""
    seconds, draw = first.seconds, first
    for _ in range(8):
        if not draw.censored:
            break
        draw = rng.choice(pool)
        seconds += draw.seconds
    return min(seconds, MAX_WATCH)


def _arrivals(rng: random.Random, expected: float) -> int:
    """Poisson: messages come in bursts and pauses, not evenly."""
    if expected > 50:
        return round(rng.gauss(expected, math.sqrt(expected)))
    limit, count, product = math.exp(-expected), 0, rng.random()
    while product > limit:
        count += 1
        product *= rng.random()
    return count


def _log_session(
    rng: random.Random,
    choose: Callable[[random.Random], Sequence[Draw]],
    measured: Measured,
    out: Outcome,
    *,
    refill: bool,
    room: float,
) -> float:
    """One log connection: its length. `room` is the time left in the day."""
    out.connections += 1
    out.credits += SESSION_CREDITS
    slots: list[_Slot] = []
    received = clock = quiet = 0.0
    while clock < room:
        while len(slots) < SLOTS:
            pool = choose(rng)
            draw = rng.choice(pool)
            slots.append(_Slot(draw, _life(rng, pool, draw)))
            out.markets += 1
        clock += STEP
        messages = 0
        for slot in slots:
            slot.age += STEP
            messages += _arrivals(rng, slot.draw.messages / slot.draw.seconds * STEP)
        received += messages * measured.bytes_per_message
        quiet = 0.0 if messages else quiet + STEP
        done = [s for s in slots if s.age >= s.life]
        if quiet >= IDLE:
            if not refill:
                out.idle_ends += 1
                break
            done, quiet = list(slots), 0.0
        for slot in done:
            slots.remove(slot)
            _finish(out, slot.draw, slot.age)
        if received >= SESSION_BYTES:
            break
    for slot in slots:
        _finish(out, slot.draw, slot.age)
        out.aborted += 1
    out.connected += clock
    out.slot_seconds += clock * SLOTS
    return clock


def _finish(out: Outcome, draw: Draw, seconds: float) -> None:
    out.market_seconds += seconds
    out.full_courses += seconds >= FULL_COURSE
    if out.new_traders is not None:
        share = min(1.0, seconds / draw.seconds) if draw.seconds else 0.0
        out.new_traders += round(draw.new_traders * share)


def _state_session(measured: Measured, out: Outcome, *, room: float) -> float:
    """One account connection following pools until its bytes are used."""
    assert measured.pool_bytes_per_hour is not None
    followed = min(STATE_SLOTS, 3)
    seconds = min(room, STATE_BYTES / (measured.pool_bytes_per_hour * followed) * 3_600)
    out.connections += 1
    out.credits += STATE_CREDITS
    out.connected += seconds
    out.market_seconds += seconds * followed
    out.slot_seconds += seconds * followed
    return seconds


def simulate_day(
    variant: str, measured: Measured, *, seed: int, day_credits: int = 2_000
) -> Outcome:
    """One UTC day under the hourly allowance; never a credit above it."""
    rng = random.Random(f"mi-simulation-1:{variant}:{seed}")
    out = Outcome()
    clock = 0.0
    everything = measured.draws["all"]
    fresh, young = measured.draws.get("fresh") or everything, measured.draws.get("young")

    def chooser(rng: random.Random) -> Sequence[Draw]:
        if variant != "D":
            return everything
        rest = MIX["young"] + MIX["fresh"] + MIX["random"]
        pick = rng.random() * rest
        if pick < MIX["young"]:
            return young or everything
        return fresh if pick < MIX["young"] + MIX["fresh"] else everything

    if variant in ("C", "D") and measured.pool_bytes_per_hour is None:
        raise ValueError("NO_MEASURED_POOL_OBSERVATION")
    if variant in ("C", "D"):
        out.new_traders = None if variant == "C" else 0
        share = 1.0 if variant == "C" else MIX["established"]
        followed = 3
        pool_time = 0.0
        state = Outcome(new_traders=None)
        while state.credits + STATE_CREDITS <= day_credits * share and pool_time < 86_400:
            pool_time += _state_session(measured, state, room=86_400 - pool_time)
        out.credits += state.credits
        out.connections += state.connections
        out.market_seconds += state.market_seconds
        out.slot_seconds += state.slot_seconds
        out.connected += state.connected
        out.markets += followed
        out.full_courses += followed if pool_time >= FULL_COURSE else 0
        if variant == "C":
            return out
    base = out.credits
    while clock < 86_400:
        hours = int(clock // 3_600) + 1
        allowed = (day_credits - base) * min(24, hours) // 24 + base
        if out.credits + SESSION_CREDITS > allowed:
            if hours >= 24:
                break
            clock = hours * 3_600.0
            continue
        clock += _log_session(
            rng, chooser, measured, out, refill=variant != "A", room=86_400 - clock
        )
    return out


def _range(values: Sequence[float]) -> dict[str, float]:
    ordered = sorted(values)
    last = len(ordered) - 1
    return {
        "mean": round(mean(ordered), 2),
        "low": round(ordered[int(0.05 * last)], 2),
        "high": round(ordered[round(0.95 * last)], 2),
    }


def compare(
    measured: Measured, *, runs: int = 60, day_credits: int = 2_000
) -> dict[str, dict[str, Any]]:
    """Every variant over the same number of simulated days, with its 5 to 95 % range."""
    found: dict[str, dict[str, Any]] = {}
    for variant, name in VARIANTS.items():
        if variant in ("C", "D") and measured.pool_bytes_per_hour is None:
            found[variant] = {
                "name": name,
                "status": "NOT_COMPUTABLE",
                "reason": "NO_MEASURED_POOL_OBSERVATION",
            }
            continue
        days = [
            simulate_day(variant, measured, seed=i, day_credits=day_credits) for i in range(runs)
        ]
        hours = [d.market_seconds / 3_600 for d in days]
        result: dict[str, Any] = {
            "name": name,
            "status": "SIMULATED",
            "credits": _range([float(d.credits) for d in days]),
            "unused_credits": _range([float(day_credits - d.credits) for d in days]),
            "connections": _range([float(d.connections) for d in days]),
            "market_hours": _range(hours),
            "credits_per_market_hour": _range(
                [d.credits / h for d, h in zip(days, hours, strict=True) if h]
            ),
            "markets": _range([float(d.markets) for d in days]),
            "connected_share": _range([min(1.0, d.connected / 86_400) for d in days]),
            "full_courses": _range([float(d.full_courses) for d in days]),
            "aborted_watches": _range([float(d.aborted) for d in days]),
            "idle_ends": _range([float(d.idle_ends) for d in days]),
            "idle_share": _range([d.idle_ends / d.connections for d in days if d.connections]),
            # Not derivable from recorded watches of other markets.
            "qualified_tokens": None,
            "proven_entries_exits": None,
        }
        full = [d for d in days if d.full_courses]
        result["credits_per_full_course"] = (
            _range([d.credits / d.full_courses for d in full]) if full else None
        )
        if all(d.new_traders is not None for d in days):
            result["new_traders"] = _range([float(d.new_traders or 0) for d in days])
            result["credits_per_new_trader"] = _range(
                [d.credits / d.new_traders for d in days if d.new_traders]
            )
        else:
            result["new_traders"] = result["credits_per_new_trader"] = None
        found[variant] = result
    return found
