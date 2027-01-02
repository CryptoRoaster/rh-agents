"""The operation as it is: how much was watched, what it cost, how long signals took.

Measured from stored rows alone. What the rows cannot say is None with its reason; a
share is never formed over nothing, and reserved, estimated and billed credits stay three
different figures.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import observation, study
from src.solana.efficiency.load import Observed
from src.solana.hub.flow import Span, clipped, merged
from src.solana.hub.parts import iso, share
from src.solana.signals import timing
from src.solana.signals.rules import SUPPORTED_KINDS
from src.solana.wallets import discovery as dc

WINDOWS: Final = (1, 6, 24, 72, 168)
DAY_CREDITS: Final = 2_000  # the discovery's day limit in its approval
LIMITS: Final[dict[str, str]] = {
    "PACED": "stündliche Freigabe erschöpft, Tagesgrenze noch nicht",
    "REST_BELOW_ONE_CONNECTION": "Tagesrest kleiner als eine Verbindung",
    "SERIES_DISCOVERY_DAY": "Tagesgrenze der Entdeckung erreicht",
    "CONSUMER_DAY": "Tagesanteil des Verbrauchers",
    "LEDGER_DAY": "Tagesgrenze des Ledgers",
    "DISCOVERY_MONTH": "Monatsgrenze der Entdeckung",
    "MONTH": "Monatsgrenze des Ledgers",
    "BILLING": "Abrechnungsperiode",
    "UNKNOWN": "Ledger nicht gelesen oder widersprüchlich",
}


def per(credits: float | None, count: float | None) -> dict[str, Any]:
    """Credits for one. Nothing divided by nothing is not zero."""
    if credits is None:
        return {"value": None, "state": "NOT_DETERMINABLE", "reason": "CREDITS_NOT_KNOWN"}
    if not count:
        return {"value": None, "state": "NOT_DETERMINABLE", "reason": "NOTHING_TO_DIVIDE_BY"}
    return {"value": round(credits / count, 2), "state": "MEASURED", "reason": None}


def quantiles(values: Sequence[float], side: str = "NEAREST") -> dict[str, Any]:
    """Nearest rank; nothing for no value. Values that are bounds are rounded to their own
    `side`: what is at least so much down, what is at most so much up."""

    def one(value: float) -> float:
        tenths = round(value * 10, 6)  # without what a sum of fractions leaves behind
        if side == "NEAREST":
            return round(value, 1)
        return (math.floor(tenths) if side == "AT_LEAST" else math.ceil(tenths)) / 10

    names = {"p50": 50, "p75": 75, "p90": 90, "p95": 95, "p99": 99}
    if not values:
        return {"n": 0, "min": None, **dict.fromkeys(names), "max": None}
    own = sorted(values)
    out: dict[str, Any] = {"n": len(own), "min": one(own[0])}
    for name, rank in names.items():
        out[name] = one(own[max(0, -(-rank * len(own) // 100) - 1)])
    return {**out, "max": one(own[-1])}


def connected(seen: Observed) -> list[Span] | None:
    """The time with a connection: by the ledger, else only what the watches show."""
    return [(c["start"], c["end"]) for c in seen.connections] if seen.connections else None


@dataclass(frozen=True)
class Stretch:
    """Time without a connection, by why the one before it ended."""

    start: datetime
    end: datetime
    kind: str  # BUDGET / RECONNECT / STOPPED / UNKNOWN

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def short_of_credits(seen: Observed, at: datetime) -> bool:
    """Whether the allowance of the running rule refused a connection at `at`."""
    day = at.strftime("%Y-%m-%d")
    used = sum(c["reserved"] for c in seen.connections if c["start"] < at
               and c["start"].strftime("%Y-%m-%d") == day)  # fmt: skip
    most: int = min(DAY_CREDITS, dc.paced_allowance(DAY_CREDITS, at))
    return bool(most - used < dc.SESSION_RESERVED)


def stretches(seen: Observed, start: datetime, end: datetime) -> list[Stretch]:
    spans = connected(seen)
    if spans is None:
        return []  # without the ledger no pause has a known kind
    held = clipped(merged(spans), start, end)
    ends = {c["end"]: str(c["outcome"]).split(":")[0] for c in seen.connections}
    # What ended before the window tells why it opens with a pause.
    earlier = max((e for e in ends if e <= start), default=None)
    if earlier is not None:
        ends.setdefault(start, ends[earlier])
    found = []
    points = [(start, start), *held, (end, end)]
    for (_, last), (following, _) in zip(points, points[1:], strict=False):
        gap = (following - last).total_seconds()
        if gap <= 0:
            continue
        cause = ends.get(last, "")
        # A connection that ended by its bytes or by silence is followed at once unless the
        # allowance refused the next one.
        kind = "BUDGET" if cause in ("SESSION_BYTES", "IDLE") and gap >= 30 else "RECONNECT"
        if kind == "RECONNECT" and gap > dc.BACKOFF_SECONDS[-1] + 30:
            # Longer than any pause between two attempts: the credits, or nobody knows.
            short = short_of_credits(seen, last + timedelta(seconds=1))
            kind = "BUDGET" if short else "UNKNOWN"
        if cause.startswith("STOPPED"):
            kind = "STOPPED"
        found.append(Stretch(last, following, kind))
    return found


def pauses(seen: Observed, start: datetime, end: datetime) -> dict[str, Any]:
    """The time without a connection, by its kind."""
    if connected(seen) is None:
        return {"state": "NOT_DETERMINABLE", "reason": "LEDGER_NOT_READ"}
    own = stretches(seen, start, end)
    found: Counter[str] = Counter()
    for one in own:
        found[one.kind] += round(one.seconds)
    return {
        "state": "MEASURED",
        "seconds": dict(found),
        "longest_seconds": round(max((x.seconds for x in own), default=0.0)),
        "outcomes": dict(
            Counter(
                str(c["outcome"]).split(":")[0] for c in seen.connections if start < c["end"] <= end
            )
        ),
    }


def limit_of(seen: Observed, at: datetime, cost: int = dc.SESSION_RESERVED) -> str:
    """Which cap refused a connection at `at`, from the reservations of that UTC day. The
    ledger does not record refusals: this is the rule applied to what it did record. A
    counter only grows, so one with room for a connection at its last reading cannot have
    been the reason earlier. One without room is the reason only if it was so at `at`: if it
    changed since, nobody knows how much was left then."""
    if not seen.counters:
        return "UNKNOWN"
    day = at.strftime("%Y-%m-%d")
    used = sum(c["reserved"] for c in seen.connections if c["start"] < at
               and c["start"].strftime("%Y-%m-%d") == day)  # fmt: skip
    counter = seen.counters.get(("CONSUMER_DAY", f"{day}:DISCOVERY"))
    if used > (0 if counter is None else counter[1]):
        return "UNKNOWN"  # more reservations than the ledger counts: contradicting
    for name, kind, key in (
        ("BILLING", "BILLING", None), ("MONTH", "MONTH", at.strftime("%Y-%m")),
        ("LEDGER_DAY", "DAY", day),
    ):  # fmt: skip
        for (own, label), (limit, spent, changed) in seen.counters.items():
            if own != kind or limit is None or (key is not None and label != key):
                continue
            if key is None and not label[:10] <= day < label[-10:]:
                continue
            if limit - spent < cost:
                return name if changed <= at else "UNKNOWN"
    if DAY_CREDITS - used < cost:
        return "SERIES_DISCOVERY_DAY" if used >= DAY_CREDITS else "REST_BELOW_ONE_CONNECTION"
    if dc.paced_allowance(DAY_CREDITS, at) - used < cost:
        return "PACED"
    return "UNKNOWN"


def limits(seen: Observed, start: datetime, end: datetime) -> dict[str, Any]:
    """The binding cap of every budget pause, with the credits the day still had."""
    if connected(seen) is None:
        return {"state": "NOT_DETERMINABLE", "names": LIMITS, "rows": {}}
    rows: dict[str, dict[str, float]] = {}
    for one in stretches(seen, start, end):
        if one.kind != "BUDGET":
            continue
        # Asked just after the pause began: with the day's change a new day begins.
        name = limit_of(seen, one.start + timedelta(seconds=1))
        row = rows.setdefault(name, {"pauses": 0, "seconds": 0.0})
        row["pauses"] += 1
        row["seconds"] += round(one.seconds)
    return {"state": "MEASURED", "names": LIMITS, "rows": rows}


def markets(seen: Observed, start: datetime, end: datetime) -> dict[str, Any]:
    """Which markets the observation reached. The class is that of the first watch in the
    window, by a launch record; "first seen here" is only a lower bound of an age."""
    own = [w for w in (*seen.watches, *seen.running)
           if w.watched.start < end and w.watched.end > start]  # fmt: skip
    first: dict[str, Any] = {}
    times: Counter[str] = Counter()
    for w in sorted(own, key=lambda x: x.watched.start):
        first.setdefault(w.watched.mint, w)
        times[w.watched.mint] += 1
    classes: Counter[str] = Counter()
    for w in first.values():
        classes[market_class(w.watched.start, w.launched_at, w.first_seen_at)] += 1
    fresh = sum(1 for w in first.values()
                if w.first_seen_at is not None and w.first_seen_at >= start)  # fmt: skip
    return {
        "registered": seen.registered, "observed": len(first),
        "share_of_registered": None if not seen.registered
        else round(len(first) / seen.registered, 4),
        "new": fresh, "known": len(first) - fresh,
        "watched_before": sum(1 for w in first.values() if w.earlier),
        "watched_again": sum(1 for n in times.values() if n > 1),
        "by_class": dict(classes),
    }  # fmt: skip


def market_class(at: datetime, launched: datetime | None, seen: datetime | None) -> str:
    known = launched if launched is not None and launched <= at else None
    if known is None:
        old = seen is not None and at - seen >= timedelta(days=1)
        return "OLDER" if old else "UNKNOWN"
    age = at - known
    if age < timedelta(hours=1):
        return "NEW"
    return "YOUNG" if age < timedelta(days=1) else "OLDER"


def candidates(
    signals: Sequence[study.Signal], start: datetime, end: datetime, credits: float | None
) -> dict[str, Any]:
    """The central figure: candidates with every answer, and in time, per 1,000 reserved
    credits. A signal is one case whatever delay or exit is later computed for it; signals
    of several strategies on one market are one independent market."""
    once = {s.key: s for s in signals}  # the same case handed in twice is one
    own = [s for s in once.values() if start <= s.received_at < end]
    live = [s for s in own
            if (s.received_at - s.signal_at).total_seconds() <= timing.LIVE_SECONDS]  # fmt: skip

    timely = study.in_time

    def stored(s: study.Signal) -> bool | None:
        return timing.stored_in_time(study.case_of(s))

    groups = {
        "all": live,
        "complete": [s for s in live if s.answered],
        "complete_in_time": [s for s in live if s.answered and timely(s)],
        # Refused on its merits: no missing answer could have saved it.
        "decided_in_time": [s for s in live if timely(s) and (s.refused or s.answered)],
        "refused_with_every_answer": [s for s in live if s.answered and s.refused],
        "qualified": [s for s in live if s.answered and not s.refused],
        "safety_in_time": [s for s in live if timely(s)
                           and s.checks.get("security") in ("PASS", "REJECTED")],
    }  # fmt: skip
    return {
        "rows": {
            name: {
                "signals": len(found), "markets": len({s.mint for s in found}),
                "per_1000": None if not credits else round(1_000 * len(found) / credits, 2),
                "markets_per_1000": None if not credits
                else round(1_000 * len({s.mint for s in found}) / credits, 2),
            }
            for name, found in groups.items()
        },
        "late_share": share(sum(1 for s in live if stored(s) is False), len(live)),
        # The run that stored it began before the end and was over after it.
        "open_share": share(sum(1 for s in live if stored(s) is None), len(live)),
        "reconstructed_share": share(len(own) - len(live), len(own)),
    }  # fmt: skip


def _inside(a: datetime, b: datetime, start: datetime, end: datetime) -> float:
    return max(0.0, (min(b, end) - max(a, start)).total_seconds())


def _spent(connection: Mapping[str, Any], start: datetime, end: datetime) -> float:
    """The part of a reservation that belongs to the window. An attempt that failed within
    a second reserved its credits all the same: it counts whole where it started."""
    a, b, reserved = connection["start"], connection["end"], float(connection["reserved"])
    length: float = (b - a).total_seconds()
    if length < 1:
        return reserved if start <= a < end else 0.0
    return reserved * (_inside(a, b, start, end) / float(length))


def efficiency(
    seen: Observed, signals: Sequence[study.Signal], start: datetime, end: datetime
) -> dict[str, Any]:
    own = [c for c in seen.connections if start <= c["start"] < end]
    reserved = float(sum(c["reserved"] for c in own)) if seen.connections else None
    idle = float(sum(c["reserved"] for c in own if c["outcome"] == "IDLE")) if own else None
    # For a ratio both sides belong to the window: a connection or a watch that reaches
    # over its edge counts with the part inside.
    parts = [_spent(c, start, end) for c in seen.connections]
    spent = round(sum(parts), 2) if seen.connections else None
    every = (*seen.watches, *seen.running)
    watches = [w for w in every if w.watched.start < end and w.watched.end > start]
    trades = [x for w in watches for x in w.trades if start <= x[0] < end]
    new = {w for at, w, _ in trades if seen.first_known.get(w) == at}
    usable = sum(1 for _, _, kind in trades if kind in SUPPORTED_KINDS)
    hours = sum(_inside(*w.watched.span, start, end) for w in watches) / 3_600
    live = [
        s for s in signals
        if start <= s.received_at < end
        and (s.received_at - s.signal_at).total_seconds() <= timing.LIVE_SECONDS
    ]  # fmt: skip
    timely = [s for s in live if study.in_time(s)]
    checked = [s for s in timely if s.answered]
    decided = [s for s in timely if s.refused or s.answered]
    return {
        "connections": len(own) if seen.connections else None,
        "credits": {
            "reserved": reserved,  # by connections that started in the window
            "in_window": spent,  # each by its time inside: what the ratios divide
            # The provider bills whole periods: no figure of it belongs to a connection.
            "billed": None,
            "reserved_ended_by_silence": idle,
        },
        "trades": len(trades), "usable_trades": usable, "wallets": len({w for _, w, _ in trades}),
        "new_wallets": len(new),
        "signals": len(live), "signals_in_time": len(timely),
        "signals_decided": len(decided), "signals_checkable": len(checked),
        "signals_qualified": sum(1 for s in checked if not s.refused),
        "credits_per": {
            "market_hour": per(spent, hours),
            "market": per(spent, len({w.watched.mint for w in watches})),
            "new_wallet": per(spent, len(new)),
            "usable_trade": per(spent, usable),
            "signal_in_time": per(spent, len(timely)),
            "signal_decided": per(spent, len(decided)),
            "signal_checkable": per(spent, len(checked)),
            "signal_qualified": per(
                spent, sum(1 for s in checked if not s.refused)
            ),
        },
    }  # fmt: skip


def per_credit(
    seen: Observed, found: Mapping[str, Any], start: datetime, end: datetime
) -> dict[str, Any]:
    """What one reserved credit brought. A market counts with its longest unbroken watch,
    once for every length it reaches."""
    spent = found["credits"]["in_window"]
    covered = observation.coverage(seen.spans, start, end, slots=dc.WATCH_SLOTS)

    def each(count: float) -> float | None:
        return None if not spent else round(count / spent, 4)

    return {
        "market_minutes": each(covered["market_hours"] * 60),
        **{f"windows_{n}": each(covered["at_least"][str(n)]) for n in (300, 600, 3_600)},
        "new_wallets": each(found["new_wallets"]),
        "usable_trades": each(found["usable_trades"]),
    }


def latencies(
    signals: Sequence[study.Signal], start: datetime, end: datetime, begun: datetime | None
) -> dict[str, Any]:
    """Live signals only; what was read in from history is counted beside them. `begun` is
    when the operation stored its first decision ever, not the first of this window."""
    out: dict[str, Any] = {}
    for strategy in sorted({s.strategy for s in signals}):
        own = [s for s in signals if s.strategy == strategy and start <= s.received_at < end]
        prompt = [
            s for s in own if (s.received_at - s.signal_at).total_seconds() <= timing.LIVE_SECONDS
        ]
        live = [s for s in prompt if begun is not None and s.received_at >= begun]
        # The latest each was surely stored by: its stamp is only the beginning of its run. One
        # without such an end is counted as missing: no quantile here is a bound for it.
        stored = [
            (s, last) for s in live if (last := study.case_of(s).stored_surely_by) is not None
        ]
        # Of the same signals: the medians of two different sets are no bounds of one value.
        least = [
            (s, first) for s, _ in stored
            if (first := study.case_of(s).stored[0]) is not None
        ]  # fmt: skip
        waits = Counter(timing.stored_in_time(study.case_of(s)) for s in live)
        out[strategy] = {
            "live": len(live),
            "reconstructed": len(own) - len(prompt),
            "before_operation": len(prompt) - len(live),
            "missing_moments": len(live) - len(stored),
            "event_to_receipt": quantiles(
                [(s.received_at - s.signal_at).total_seconds() for s in live]
            ),
            "receipt_to_stored": quantiles(
                [(last - s.received_at).total_seconds() for s, last in stored], "AT_MOST"
            ),
            "event_to_stored": quantiles(
                [(last - s.signal_at).total_seconds() for s, last in stored], "AT_MOST"
            ),
            # The two above are upper bounds, of those with a known end; these the lower ones.
            "receipt_to_stored_at_least": quantiles(
                [(first - s.received_at).total_seconds() for s, first in least], "AT_LEAST"
            ),
            "event_to_stored_at_least": quantiles(
                [(first - s.signal_at).total_seconds() for s, first in least], "AT_LEAST"
            ),
            "in_time": waits[True], "in_time_open": waits[None],
        }  # fmt: skip
    return out


def window(
    seen: Observed,
    signals: Sequence[study.Signal],
    *,
    hours: int,
    now: datetime,
    begun: datetime | None,
) -> dict[str, Any]:
    wanted = now - timedelta(hours=hours)
    start = wanted if seen.since is None else max(wanted, seen.since)
    if seen.since is None or start >= now:
        return {"hours": hours, "state": "NO_RECORDING", "from": iso(wanted), "until": iso(now)}
    found = efficiency(seen, signals, start, now)
    return {
        "hours": hours,
        "state": "MEASURED" if start == wanted else "PARTIALLY_RECORDED",
        "from": iso(start), "until": iso(now),
        "coverage": observation.coverage(
            seen.spans, start, now, slots=dc.WATCH_SLOTS, connected=connected(seen)
        ),
        "parallel": observation.parallel(seen.spans, start, now),
        "markets": markets(seen, start, now),
        "ends": observation.ends(
            w for w in seen.spans if w.start < now and w.end > start
        ),
        "pauses": pauses(seen, start, now),
        "limits": limits(seen, start, now),
        "efficiency": found,
        "candidates": candidates(signals, start, now, found["credits"]["in_window"]),
        "per_credit": per_credit(seen, found, start, now),
        "latency": latencies(signals, start, now, begun),
    }  # fmt: skip


def table(
    seen: Observed, signals: Sequence[study.Signal], now: datetime, begun: datetime | None
) -> Mapping[str, dict[str, Any]]:
    return {str(h): window(seen, signals, hours=h, now=now, begun=begun) for h in WINDOWS}


__all__ = [
    "LIMITS", "WINDOWS", "Stretch", "candidates", "efficiency", "latencies", "limit_of", "limits",
    "markets", "pauses", "per", "per_credit", "quantiles", "stretches", "table", "window",
]  # fmt: skip
