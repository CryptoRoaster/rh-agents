"""Which order of the day's safety readings would have been there in time. Pure.

The recorded watches run once more in steps of five seconds. An order sees only what had
been received by then; a reading is there `READ_SECONDS` after it was asked for and holds
900 seconds. What it would have said is unknown: a signal that had a reading in time is
counted as reached, never as passed.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import priority
from src.solana.efficiency.load import Observed
from src.solana.efficiency.study import Signal
from src.solana.hub.parts import share
from src.solana.signals.rules import SECURITY_MAX_AGE, SUPPORTED_KINDS
from src.solana.wallets.research.tape import Security

STEP: Final = timedelta(seconds=5)
DAY_CREDITS: Final = 100
EACH: Final = 2  # credits of one market, the operation's own upper bound
HOLDS: Final = timedelta(seconds=SECURITY_MAX_AGE)
READ: Final = timedelta(seconds=priority.READ_SECONDS)
ORDERS: Final[dict[str, str]] = {
    "NEWEST": "zuletzt gehandelter Markt zuerst, sofort (heutige Reihenfolge)",
    "NEWEST_EVEN": "dieselbe Reihenfolge, gleichmäßig über den Tag",
    "PRIORITY": "nach Dringlichkeit, sofort",
    "PRIORITY_EVEN": "nach Dringlichkeit, gleichmäßig; andere Märkte nur mit Überschuss",
    "ON_DEMAND": "nur bei einem offenen Signal",
}


@dataclass
class _Run:
    used: Counter[str] = field(default_factory=Counter)  # readings by UTC day
    read: dict[str, list[datetime]] = field(default_factory=lambda: defaultdict(list))
    tiers: Counter[int] = field(default_factory=Counter)

    def room(self, now: datetime, even: bool) -> int:
        most = DAY_CREDITS // EACH
        if even:
            seconds = now.hour * 3_600 + now.minute * 60 + now.second
            most = min(most, 2 + most * seconds // 86_400)
        return most - self.used[now.date().isoformat()]

    def holds(self, mint: str, now: datetime) -> bool:
        own = self.read.get(mint, [])
        return bool(own) and now - own[-1] <= HOLDS


def _wants(
    seen: Observed, live: Sequence[Any], open_: Sequence[Signal], now: datetime
) -> list[priority.Want]:
    wants = [
        priority.Want(s.mint, frozenset(s.open), bool(s.refused), s.valid_until) for s in open_
    ]
    for watch in live:
        count = bisect_right(watch.trades, now, key=lambda t: t[0])
        own = [t for t in watch.trades[:count] if t[2] in SUPPORTED_KINDS]
        if not own:
            continue
        recent = {t[1] for t in own if now - t[0] <= timedelta(seconds=300)}
        known = sum(
            1 for w in recent
            if (first := seen.first_known.get(w)) is not None and first < watch.watched.start
        )  # fmt: skip
        age = (now - watch.watched.start).total_seconds()
        wants.append(
            priority.Want(
                watch.watched.mint, last_trade_at=own[-1][0], buyers=len(recent),
                known_wallets=known, window_left=300 - age if age < 300 else None,
            )
        )  # fmt: skip
    return wants


def order(name: str, seen: Observed, signals: Sequence[Signal]) -> _Run:
    run, even = _Run(), name.endswith("EVEN")
    watches = sorted(seen.watches, key=lambda w: w.watched.start)
    pending = sorted(
        (s for s in signals if s.detected_at and s.open & priority.SECURITY_CHECKS),
        key=lambda s: s.detected_at or s.received_at,
    )
    if not watches:
        return run
    now, place, asked = watches[0].watched.start, 0, 0
    live: list[Any] = []
    open_: list[Signal] = []
    while place < len(watches) or live or open_ or asked < len(pending):
        while place < len(watches) and watches[place].watched.start <= now:
            live.append(watches[place])
            place += 1
        while asked < len(pending) and (pending[asked].detected_at or now) <= now:
            open_.append(pending[asked])
            asked += 1
        live = [w for w in live if w.watched.end > now]
        open_ = [s for s in open_ if s.valid_until > now and not run.holds(s.mint, now)]
        if not live and not open_:
            following = [x for x in (
                watches[place].watched.start if place < len(watches) else None,
                pending[asked].detected_at if asked < len(pending) else None,
            ) if x is not None]  # fmt: skip
            if not following:
                break
            now = max(now + STEP, min(following))
            continue
        for want in _next(name, run, _wants(seen, live, open_, now), now, even):
            run.used[now.date().isoformat()] += 1
            run.read[want.mint].append(now)
            placed = priority.rank(want, now)
            run.tiers[placed[0] if placed else 5] += 1
        now += STEP
    return run


def _next(
    name: str, run: _Run, wants: Sequence[priority.Want], now: datetime, even: bool
) -> list[priority.Want]:
    room = run.room(now, even)
    due = [w for w in wants if not run.holds(w.mint, now)]
    if room <= 0 or not due:
        return []
    if name.startswith("NEWEST"):
        own = [w for w in due if w.last_trade_at is not None]
        own.sort(key=lambda w: (len(run.read.get(w.mint, [])), now - (w.last_trade_at or now)))
        return own[:1]
    ranked = sorted(
        ((placed, w.mint, w) for w in due if (placed := priority.rank(w, now)) is not None),
        key=lambda x: x[:2],
    )
    if not ranked:
        return []
    tier = ranked[0][0][0]
    if name == "ON_DEMAND" and tier > 1:
        return []
    if even and tier >= priority.OTHER and room < 4:
        return []  # nothing speaks for this market yet: the credits wait for one with a reason
    return [ranked[0][2]]


def compare(seen: Observed, signals: Sequence[Signal]) -> dict[str, Any]:
    """Every order over the same recording and the same credits. Signals refused on their
    merits are left out: no reading could have changed them."""
    wanted = [s for s in signals if s.supported and not s.refused]
    rows = []
    for name, text in ORDERS.items():
        run = order(name, seen, signals)
        found: Counter[str] = Counter()
        for s in wanted:
            done = [at + READ for at in run.read.get(s.mint, [])]
            before = any(at <= s.received_at <= at + HOLDS for at in done)
            in_time = before or any(s.received_at < at <= s.valid_until for at in done)
            found["before"] += before
            found["in_time"] += in_time
            found["complete"] += in_time and s.open <= priority.SECURITY_CHECKS
        readings = [(m, at) for m, own in run.read.items() for at in own]
        used_by = sum(
            1 for m, at in readings
            if any(s.mint == m and at + READ <= s.valid_until and s.received_at <= at + READ + HOLDS
                   for s in wanted)
        )  # fmt: skip
        rows.append(
            {
                "order": name, "name": text, "readings": len(readings),
                "credits": len(readings) * EACH,
                "worst_day_credits": max(run.used.values(), default=0) * EACH,
                "signals": len(wanted), **{k: found[k] for k in ("before", "in_time", "complete")},
                "in_time_share": share(found["in_time"], len(wanted)),
                "per_1000_credits": None if not readings
                else round(1_000 * found["in_time"] / (len(readings) * EACH), 1),
                "without_a_signal": len(readings) - used_by,
                "repeated": len(readings) - len(run.read),
                "by_tier": {str(k): v for k, v in sorted(run.tiers.items())},
            }
        )  # fmt: skip
    return {"state": "SIMULATED", "tiers": priority.TIERS, "rows": rows,
            "result_of_the_reading": "UNKNOWN"}  # fmt: skip


def operated(
    signals: Sequence[Signal], readings: Mapping[str, Sequence[Security]]
) -> dict[str, Any]:
    """What the readings of the running operation did for the signals."""
    found: Counter[str] = Counter()
    for s in signals:
        own = [r.known_at for r in readings.get(s.mint, [])]
        if any(at <= s.received_at <= at + HOLDS for at in own):
            found["before_and_valid"] += 1
        elif any(s.received_at < at <= s.valid_until for at in own):
            found["after_but_in_validity"] += 1
        elif any(at > s.valid_until for at in own):
            found["too_late"] += 1
        elif own:
            found["expired"] += 1
        else:
            found["never"] += 1
    every = [(m, r) for m, own in readings.items() for r in own]
    reused = sum(
        1 for m, r in every
        if any(s.mint == m and r.known_at <= s.received_at <= r.known_at + HOLDS for s in signals)
    )  # fmt: skip
    return {
        "state": "MEASURED", "signals": len(signals), "by_signal": dict(found),
        "readings": len(every), "markets": sum(1 for own in readings.values() if own),
        "repeated": len(every) - sum(1 for own in readings.values() if own),
        "used_by_a_signal": reused,
        "without_a_verdict": sum(1 for _, r in every if r.verdict not in ("PASS", "FAIL")),
        "verdicts": dict(Counter(r.verdict for _, r in every)),
    }  # fmt: skip


__all__ = ["DAY_CREDITS", "ORDERS", "compare", "operated", "order"]
