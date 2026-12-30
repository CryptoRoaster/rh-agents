"""The operation as it is: how much was watched, what it cost, how long signals took.

Measured from stored rows alone. What the rows cannot say is None with its reason; a
share is never formed over nothing, and reserved, estimated and billed credits stay three
different figures.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import observation, study, timing
from src.solana.efficiency.load import Observed
from src.solana.hub.flow import Span, clipped, merged
from src.solana.hub.parts import iso
from src.solana.signals.rules import SUPPORTED_KINDS
from src.solana.wallets import discovery as dc

WINDOWS: Final = (1, 6, 24, 72, 168)


def per(credits: float | None, count: float | None) -> dict[str, Any]:
    """Credits for one. Nothing divided by nothing is not zero."""
    if credits is None:
        return {"value": None, "state": "NOT_DETERMINABLE", "reason": "CREDITS_NOT_KNOWN"}
    if not count:
        return {"value": None, "state": "NOT_DETERMINABLE", "reason": "NOTHING_TO_DIVIDE_BY"}
    return {"value": round(credits / count, 2), "state": "MEASURED", "reason": None}


def quantiles(values: Sequence[float]) -> dict[str, Any]:
    """Nearest rank; nothing for no value."""
    names = {"p50": 50, "p75": 75, "p90": 90, "p95": 95, "p99": 99}
    if not values:
        return {"n": 0, "min": None, **dict.fromkeys(names), "max": None}
    own = sorted(values)
    out: dict[str, Any] = {"n": len(own), "min": round(own[0], 1)}
    for name, share in names.items():
        out[name] = round(own[max(0, -(-share * len(own) // 100) - 1)], 1)
    return {**out, "max": round(own[-1], 1)}


def connected(seen: Observed) -> list[Span] | None:
    """The time with a connection: by the ledger, else only what the watches show."""
    return [(c["start"], c["end"]) for c in seen.connections] if seen.connections else None


def pauses(seen: Observed, start: datetime, end: datetime) -> dict[str, Any]:
    """The time without a connection, by why the one before it ended."""
    spans = connected(seen)
    if spans is None:
        return {"state": "NOT_DETERMINABLE", "reason": "LEDGER_NOT_READ"}
    held = clipped(merged(spans), start, end)
    ends = {c["end"]: str(c["outcome"]).split(":")[0] for c in seen.connections}
    # What ended before the window tells why it opens with a pause.
    earlier = max((e for e in ends if e <= start), default=None)
    if earlier is not None:
        ends.setdefault(start, ends[earlier])
    found: Counter[str] = Counter()
    longest = 0.0
    points = [(start, start), *held, (end, end)]
    for (_, last), (following, _) in zip(points, points[1:], strict=False):
        gap = (following - last).total_seconds()
        if gap <= 0:
            continue
        cause = ends.get(last, "")
        # A connection that ended by its bytes or by silence is followed at once unless the
        # allowance refused the next one.
        kind = "BUDGET" if cause in ("SESSION_BYTES", "IDLE") and gap >= 30 else "RECONNECT"
        if gap > dc.BACKOFF_SECONDS[-1] + 30:
            kind = "BUDGET"  # longer than any pause between two attempts
        if cause.startswith("STOPPED"):
            kind = "STOPPED"
        found[kind] += round(gap)
        longest = max(longest, gap)
    return {
        "state": "MEASURED",
        "seconds": dict(found),
        "longest_seconds": round(longest),
        "outcomes": dict(
            Counter(
                str(c["outcome"]).split(":")[0] for c in seen.connections if start < c["end"] <= end
            )
        ),
    }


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
    share = [_spent(c, start, end) for c in seen.connections]
    spent = round(sum(share), 2) if seen.connections else None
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
    timely = [s for s in live if s.persisted_at is not None and s.persisted_at <= s.valid_until]
    checked = [s for s in timely if not s.open]
    decided = [s for s in timely if s.refused or not s.open]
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
        stored = [s for s in live if s.persisted_at is not None]
        out[strategy] = {
            "live": len(live),
            "reconstructed": len(own) - len(prompt),
            "before_operation": len(prompt) - len(live),
            "missing_moments": len(live) - len(stored),
            "event_to_receipt": quantiles(
                [(s.received_at - s.signal_at).total_seconds() for s in live]
            ),
            "receipt_to_stored": quantiles(
                [(s.persisted_at - s.received_at).total_seconds() for s in stored if s.persisted_at]
            ),
            "event_to_stored": quantiles(
                [(s.persisted_at - s.signal_at).total_seconds() for s in stored if s.persisted_at]
            ),
            "in_time": sum(
                1 for s in stored if s.persisted_at and s.persisted_at <= s.valid_until
            ),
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
    return {
        "hours": hours,
        "state": "MEASURED" if start == wanted else "PARTIALLY_RECORDED",
        "from": iso(start), "until": iso(now),
        "coverage": observation.coverage(
            seen.spans, start, now, slots=dc.WATCH_SLOTS, connected=connected(seen)
        ),
        "ends": observation.ends(
            w for w in seen.spans if w.start < now and w.end > start
        ),
        "pauses": pauses(seen, start, now),
        "efficiency": efficiency(seen, signals, start, now),
        "latency": latencies(signals, start, now, begun),
    }  # fmt: skip


def table(
    seen: Observed, signals: Sequence[study.Signal], now: datetime, begun: datetime | None
) -> Mapping[str, dict[str, Any]]:
    return {str(h): window(seen, signals, hours=h, now=now, begun=begun) for h in WINDOWS}


__all__ = ["WINDOWS", "efficiency", "latencies", "pauses", "per", "quantiles", "table", "window"]
