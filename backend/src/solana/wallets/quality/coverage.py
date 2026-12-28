"""Observation time and its gaps. Pure.

Three different things, never equated: how long a market was subscribed, how far
apart its first and last recorded trade are, and how long after a signal every
change is proven."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Any, Final

HORIZONS: Final = (120, 300, 900, 1_800, 3_600)

END_REASONS: Final[dict[str, str]] = {
    "QUIET": "Kein Handel: freigegeben",
    "QUIET_NO_TRADE": "Kein Handel: freigegeben",
    "CONNECTION_ENDED": "Verbindung endete",
    "STORM_CAP": "Nachrichtengrenze je Markt",
    "MESSAGE_SHARE": "Nachrichtengrenze je Markt",
    "FIRST_LOOK_DONE": "Erster Blick abgeschlossen",
    "FOLLOW_TIME_REACHED": "Geplante Dauer erreicht",
    "HORIZON": "Geplante Dauer erreicht",
    "STREAM_END": "Lauf beendet",
    "RUN_ENDED": "Lauf beendet",
    "MIGRATED": "Zu PumpSwap gewechselt",
}


@dataclass(frozen=True)
class Seen:
    mint: str
    start: datetime
    end: datetime
    reason: str


def merged(items: Iterable[Seen]) -> dict[str, list[tuple[datetime, datetime]]]:
    """Per market the uninterrupted intervals; overlapping ones are one."""
    by_mint: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for item in sorted(items, key=lambda s: (s.mint, s.start)):
        known = by_mint[item.mint]
        if known and item.start <= known[-1][1]:
            known[-1] = (known[-1][0], max(known[-1][1], item.end))
        else:
            known.append((item.start, item.end))
    return by_mint


def seconds(start: datetime, end: datetime) -> float:
    return max((end - start).total_seconds(), 0.0)


def _middle(values: Sequence[float]) -> float | None:
    return round(float(median(values)), 1) if values else None


def durations(
    watches: Sequence[Seen],
    states: Sequence[Seen],
    spans: Mapping[str, tuple[datetime, datetime]],
) -> dict[str, Any]:
    subscribed = [seconds(w.start, w.end) for w in watches]
    longest = {
        mint: max(seconds(a, b) for a, b in found)
        for mint, found in merged([*watches, *states]).items()
    }
    trade_spans = [seconds(a, b) for a, b in spans.values()]
    reasons = Counter(w.reason.split(":")[0] for w in watches)
    by_reason = {
        reason: {
            "watches": count,
            "name": END_REASONS.get(reason, reason),
            "median_seconds": _middle(
                [seconds(w.start, w.end) for w in watches if w.reason.split(":")[0] == reason]
            ),
        }
        for reason, count in reasons.most_common()
    }
    return {
        "watches": len(watches),
        "markets": len(longest),
        "subscription_median": _middle(subscribed),
        "subscription_max": round(max(subscribed), 1) if subscribed else None,
        "account_watches": len(states),
        "account_median": _middle([seconds(s.start, s.end) for s in states]),
        "trade_span_median": _middle(trade_spans),
        "markets_with_trades": len(trade_spans),
        "continuous_median": _middle(list(longest.values())),
        "markets_reaching": {
            str(h): sum(1 for value in longest.values() if value >= h) for h in HORIZONS
        },
        "end_reasons": by_reason,
    }


# What has to hold before a signal can be judged, in this order.
FUNNEL: Final = (
    ("signals", "Signale erkannt"),
    ("security", "Sicherheit belegt"),
    ("entry", "Einstieg nach 30 s beobachtbar"),
    ("exit", "Ausstieg nach 60 s beobachtbar"),
    ("complete", "Verlauf 10 min vollständig"),
)


def funnel(rows: Iterable[tuple[str, str, Mapping[str, Any], int]]) -> dict[str, Any]:
    """rows: (variant, stage, reach, count). Each step contains the ones after it,
    so the losses between two steps add up to all signals that did not get through."""
    steps = Counter[str]()
    lost = {key: Counter[str]() for key, _ in FUNNEL}
    for _, _, reach, count in rows:
        steps["signals"] += count
        known = set(reach.get("steps") or ())
        gap = str(reach.get("gap") or "UNKNOWN")
        if reach.get("security") != "SECURITY_VERIFIED":
            lost["security"][str(reach.get("security") or "SECURITY_UNKNOWN")] += count
            continue
        steps["security"] += count
        if "ENTRY_OBSERVABLE" not in known:
            lost["entry"][gap] += count
            continue
        steps["entry"] += count
        if "EXIT_OBSERVABLE" not in known:
            lost["exit"][gap] += count
            continue
        steps["exit"] += count
        if "RESEARCH_COMPLETE" not in known:
            lost["complete"][gap] += count
            continue
        steps["complete"] += count
    return {
        "steps": [
            {"key": key, "name": name, "count": steps[key], "lost": dict(lost[key].most_common())}
            for key, name in FUNNEL
        ]
    }
