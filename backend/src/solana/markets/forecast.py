"""How the stored data grows, and for how long the disk lasts. Pure arithmetic.

Two sources, never mixed up. A difference between two measurements is MEASURED. A
figure computed from recent row counts is ESTIMATED, and so is every forecast.

A straight line through the first days would be wrong. A market is judged every five
minutes for 26 hours after its last look and then hourly until day eight, and each
hourly pass writes a history row, because an hour is a gap in the confirmation. So
rows a day keep rising for a week after observation starts, and only then level off.
The forecast follows that pool of markets instead of extending a rate.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.markets import sql as m
from src.solana.markets.storage import (
    ESTIMATED,
    GB,
    HISTORY,
    LOOK_AGAIN,
    LOOK_UNTIL,
    MEASURED,
    UNKNOWN,
    Limits,
    moment,
)

WINDOWS: Final[dict[str, timedelta]] = {
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "72h": timedelta(hours=72),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
DAY_WINDOWS: Final = ("30d", "7d", "72h", "24h")  # long enough to speak of a day
HORIZONS: Final = (7, 30, 90, 180, 365, 730)
MAX_POINT_AGE: Final = timedelta(hours=36)  # an older last point says nothing about now
TOLERANCE: Final = 0.15  # how far a window may miss its length
MIN_REGULAR_HOURS: Final = 3
GOOD_REGULAR_HOURS: Final = 24
# (observed markets, rows of young markets: lowest / mean hour, new tokens, what it means)
SCENARIOS: Final[dict[str, tuple[float, str, float, str]]] = {
    "low": (0.5, "lowest", 0.75, "Halb so viele neu beobachtete Märkte wie zuletzt"),
    "expected": (1.0, "mean", 1.0, "Beobachtung wie in den letzten 24 Stunden"),
    "high": (3.0, "mean", 1.5, "Dreifache Marktbeobachtung und mehr neue Token"),
}
OLD_FROM: Final = round(LOOK_AGAIN.total_seconds() / 3_600)
OLD_UNTIL: Final = round(LOOK_UNTIL.total_seconds() / 3_600)


# ------------------------------------------------------------------------------ measured


def windows(points: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """What the measurements themselves say, for each length that has two of them."""
    found: dict[str, dict[str, Any]] = {}
    for key, length in WINDOWS.items():
        found[key] = {"status": "NOT_MEASURED"}
        if len(points) < 2:
            continue
        last = points[-1]
        target = moment(last) - length
        first = min(points[:-1], key=lambda p: abs((moment(p) - target).total_seconds()))
        span = moment(last) - moment(first)
        if abs(span - length) > max(length * TOLERANCE, timedelta(minutes=5)):
            continue
        hours = span.total_seconds() / 3_600
        changes = {
            name: _difference(first, last, name)
            for name in ("schema_bytes", "database_bytes", "other_bytes")
        }
        before, after = ((p.get("disk") or {}).get("free") for p in (first, last))
        found[key] = {
            "status": MEASURED,
            "from": first["at"],
            "until": last["at"],
            "hours": round(hours, 2),
            "changes": changes,
            "free_change": None if before is None or after is None else after - before,
            "per_day": {
                k: None if v is None else round(v * 24 / hours) for k, v in changes.items()
            },
            # Less than a day says little about a day: the time of day and one-off work show.
            "speaks_for_a_day": key in DAY_WINDOWS,
            "tables": _tables(first, last),
        }
    return found


def _difference(first: Mapping[str, Any], last: Mapping[str, Any], name: str) -> int | None:
    a, b = first.get(name), last.get(name)
    return None if a is None or b is None else int(b) - int(a)


def _tables(first: Mapping[str, Any], last: Mapping[str, Any]) -> dict[str, dict[str, int]]:
    before, after = first.get("tables") or {}, last.get("tables") or {}
    found = {}
    for name in sorted(set(before) & set(after)):
        both = {
            k: after[name][k] - before[name][k]
            for k in ("total", "inserted", "updated")
            if after[name].get(k) is not None and before[name].get(k) is not None
        }
        # A counter that fell was reset: its difference means nothing.
        found[name] = {k: v for k, v in both.items() if k == "total" or v >= 0}
    return found


def daily(measured: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Growth of the whole server a day: proven from a day on, else drawn out from hours.

    `complete` says whether the other databases are in it. What hours say about them is
    mostly noise, so `rest` needs a day."""
    for key in (*DAY_WINDOWS, "6h", "1h"):
        item = measured.get(key) or {}
        if item.get("status") != MEASURED or item["per_day"]["database_bytes"] is None:
            continue
        whole = item["per_day"]["database_bytes"]
        schema = item["per_day"]["schema_bytes"]
        other = item["per_day"]["other_bytes"]
        total, proven = whole + (other or 0), item["speaks_for_a_day"]
        known = proven and schema is not None and other is not None
        return {
            "status": MEASURED if proven else ESTIMATED,
            "complete": other is not None,
            "window": key,
            "total": total,
            "schema": schema,
            "rest": max(0, total - schema) if known else None,
        }
    empty = dict.fromkeys(("window", "total", "schema", "rest"))
    return {"status": UNKNOWN, "complete": False, **empty}


def days_left(
    whole: Mapping[str, Any], free: int | None, last: Mapping[str, Any] | None, now: datetime
) -> dict[str, Any]:
    """Until the disk is full if the measured day repeated itself: an ESTIMATE on measured
    growth. In the first week of observation growth still rises, so it says too much.

    `at_most`: other databases grow by an amount this role may not see, so the disk is
    full on that day or earlier. As a bound it can still raise a level."""
    reason = None
    if whole["status"] != MEASURED or last is None:
        reason = "NO_DAY_MEASURED"
    elif now - moment(last) > MAX_POINT_AGE:
        reason = "MEASUREMENT_TOO_OLD"
    elif free is None:
        reason = "FREE_SPACE_UNKNOWN"
    elif whole["total"] <= 0:
        reason = "NOT_GROWING"
    if reason is not None or free is None:
        return {"status": UNKNOWN, "days": None, "at_most": False, "reason": reason}
    return {
        "status": ESTIMATED,
        "days": round(free / whole["total"], 1),
        "at_most": not whole["complete"],
        "reason": None,
    }


# ----------------------------------------------------------------------------- estimated


@dataclass(frozen=True)
class Rates:
    """What a regular hour brings now, and the markets that will still be judged hourly."""

    hours: int
    young_mean: float
    young_lowest: float
    decisions: float
    tokens: float
    evaluations: float
    arrivals: float  # markets last looked at, per hour, over the last 24
    seen: Mapping[int, int]
    hour: int

    def pool(self, hour: int) -> int:
        return sum(n for h, n in self.seen.items() if hour - OLD_UNTIL <= h < hour - OLD_FROM)


def rates_of(raw: Mapping[str, Any]) -> Rates | None:
    """None when there are too few regular hours to speak of a rate at all."""
    regular = raw["regular"]
    if len(regular) < MIN_REGULAR_HOURS:
        return None
    seen, hour = raw["seen"], raw["hour"]

    def mean(name: str) -> float:
        rows: int = sum(raw["tables"][name].get(h, 0) for h in regular)
        return rows / len(regular)

    empty = Rates(0, 0, 0, 0, 0, 0, 0, seen, hour)
    young = [max(0, raw["tables"][HISTORY].get(h, 0) - empty.pool(h)) for h in regular]
    return Rates(
        hours=len(regular),
        young_mean=sum(young) / len(young),
        young_lowest=min(young),
        decisions=mean(m.decisions.name),
        tokens=mean(m.markets.name),
        evaluations=sum(raw["evaluated"].get(h, 0) for h in regular) / len(regular),
        arrivals=sum(n for h, n in seen.items() if hour - 24 <= h < hour) / 24,
        seen=seen,
        hour=hour,
    )


def history_rows(found: Rates, scenario: str, days: int) -> list[float]:
    """New history rows of each of the next days."""
    share, young_kind, _, _ = SCENARIOS[scenario]
    young = (found.young_lowest if young_kind == "lowest" else found.young_mean) * max(1.0, share)
    arriving = found.arrivals * share
    settled = OLD_UNTIL // 24 + 1
    rows = []
    for day in range(min(days, settled + 1)):
        total = 0.0
        for hour in range(found.hour + day * 24, found.hour + (day + 1) * 24):
            coming = max(0, hour - OLD_FROM - found.hour)  # arrived from now on, and old
            leaving = max(0, hour - OLD_UNTIL - found.hour)
            total += young + found.pool(hour) + arriving * (coming - leaving)
        rows.append(total)
    return rows + [rows[-1]] * (days - len(rows)) if rows else []


def per_row(table: Mapping[str, Any] | None) -> float | None:
    """Physical bytes a row takes now, with its indexes and the space updates left behind."""
    if not table or not table.get("rows") or table.get("total") is None:
        return None
    return float(table["total"]) / float(table["rows"])


def growth(
    found: Rates | None, facts: Mapping[str, Any], scenario: str, days: int
) -> dict[str, Any]:
    """Added bytes of the schema by day, and by table over the whole time."""
    tables, evaluated = facts["tables"], facts.get("evaluated_tokens") or 0
    sizes = {
        name: per_row((tables or {}).get(name))
        for name in (HISTORY, m.decisions.name, m.markets.name, m.intervals.name)
    }
    empty: dict[str, Any] = {"status": UNKNOWN, "days": [], "tables": {}, "rows": []}
    if found is None:
        return {**empty, "reason": "TOO_FEW_REGULAR_HOURS"}
    growing = {HISTORY: True, m.markets.name: True, m.decisions.name: found.decisions > 0,
               m.intervals.name: found.arrivals > 0 and evaluated > 0}  # fmt: skip
    if any(sizes[name] is None for name, grows in growing.items() if grows):
        return {**empty, "reason": "NO_TABLE_SIZES"}  # unknown is not nothing
    share, _, tokens, _ = SCENARIOS[scenario]
    history = history_rows(found, scenario, days)
    interval_rows = ((tables or {}).get(m.intervals.name) or {}).get("rows") or 0
    other = {
        m.decisions.name: found.decisions * 24 * max(1.0, share) * (sizes[m.decisions.name] or 0),
        m.markets.name: found.tokens * 24 * tokens * (sizes[m.markets.name] or 0),
        m.intervals.name: found.arrivals
        * 24
        * share
        * (interval_rows / evaluated if evaluated else 0)  # both since the beginning
        * (sizes[m.intervals.name] or 0),
    }
    width = sizes[HISTORY] or 0.0
    return {
        "status": ESTIMATED,
        "reason": None,
        "days": [rows * width + sum(other.values()) for rows in history],
        "tables": {HISTORY: sum(history) * width, **{k: v * days for k, v in other.items()}},
        "rows": history,
    }


def crossing(free: int | None, days: Sequence[float], rest: float, floor: float) -> int | None:
    """The first day on which less than `floor` is free, 0 if it is so now. None: not
    within `days`."""
    if free is None:
        return None
    if free < floor:
        return 0
    left = float(free)
    for number, added in enumerate(days, 1):
        left -= added + rest
        if left < floor:
            return number
    return None


def forecast(
    facts: Mapping[str, Any],
    raw: Mapping[str, Any],
    disk: Mapping[str, Any],
    points: Sequence[Mapping[str, Any]],
    limits: Limits,
    now: datetime,
) -> dict[str, Any]:
    measured = windows(points)
    whole = daily(measured)
    found = rates_of(raw)
    free = disk.get("free")
    # The disk is shared: what the other tables and databases add is known only by measuring.
    rest = whole["rest"]
    scenarios = {}
    for key, (_, _, _, meaning) in SCENARIOS.items():
        run = growth(found, facts, key, HORIZONS[-1])
        days = run["days"]
        known = run["status"] != UNKNOWN
        scenarios[key] = {
            "status": run["status"],
            "reason": run["reason"],
            "meaning": meaning,
            "per_day_now": round(days[0]) if known else None,
            "per_day_settled": round(days[-1]) if known else None,
            "history_rows_per_day_now": round(run["rows"][0]) if known else None,
            "history_rows_per_day_settled": round(run["rows"][-1]) if known else None,
            "added": {str(h): round(sum(days[:h])) if known else None for h in HORIZONS},
            "tables_365": {k: round(v) for k, v in _until(found, facts, key, 365).items()},
            "days_until": {
                level.lower(): crossing(free, days, rest or 0, floor * GB) if known else None
                for level, floor in zip(
                    ("WARNING", "CRITICAL", "EMERGENCY"), limits.free_gb, strict=True
                )
            },
            "includes_rest": rest is not None,
        }
    return {
        "measured": measured,
        "daily": whole,
        "scenarios": scenarios,
        "days_left": days_left(whole, free, points[-1] if points else None, now),
        "basis": {
            "status": UNKNOWN if found is None else ESTIMATED,
            "regular_hours": len(raw["regular"]),
            "quality": "NONE"
            if found is None
            else "GOOD"
            if found.hours >= GOOD_REGULAR_HOURS
            else "THIN",
            "measurements": len(points),
            "first": points[0]["at"] if points else None,
            "last": points[-1]["at"] if points else None,
            "judged_hourly_now": None if found is None else found.pool(found.hour),
            "judged_hourly_settled": None
            if found is None
            else round(found.arrivals * (OLD_UNTIL - OLD_FROM)),
            "evaluations_per_hour": None if found is None else round(found.evaluations),
            "newly_observed_per_day": None if found is None else round(found.arrivals * 24),
            "new_tokens_per_day": None if found is None else round(found.tokens * 24),
        },
        "units": _units(found, facts, raw),
    }


def _until(
    found: Rates | None, facts: Mapping[str, Any], scenario: str, days: int
) -> dict[str, float]:
    tables: dict[str, float] = growth(found, facts, scenario, days)["tables"]
    return tables


def _units(found: Rates | None, facts: Mapping[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
    """Bytes for a number of evaluated tokens, one observed market hour, and a day."""
    tables = facts["tables"] or {}
    history, evaluated = tables.get(HISTORY) or {}, facts.get("evaluated_tokens")
    width = per_row(history)
    empty: dict[str, Any] = {"status": UNKNOWN, "bytes": None}
    result: dict[str, Any] = {
        "tokens_so_far": empty,
        "tokens_full_course": empty,
        "market_hour": empty,
        "day": empty,
    }
    if evaluated and width is not None:
        own = sum(
            int((tables.get(name) or {}).get("total") or 0)
            for name in (HISTORY, m.decisions.name, m.intervals.name)
        ) + int((tables.get(m.markets.name) or {}).get("toast") or 0)
        one = own / evaluated
        result["tokens_so_far"] = {
            "status": ESTIMATED,
            "bytes": {str(n): round(one * n) for n in (1_000, 10_000, 100_000)},
        }
    if found is not None and width is not None:
        run = growth(found, facts, "expected", HORIZONS[-1])["days"]
        if not run:
            return result
        day = run[0]
        if found.arrivals:
            # Once the pool has settled, a day's rows belong to as many whole courses as
            # markets are newly observed on it.
            course = run[-1] / (found.arrivals * 24)
            result["tokens_full_course"] = {
                "status": ESTIMATED,
                "bytes": {str(n): round(course * n) for n in (1_000, 10_000, 100_000)},
            }
        result["day"] = {"status": ESTIMATED, "bytes": round(day)}
        if raw["market_hours_24h"]:
            result["market_hour"] = {
                "status": ESTIMATED,
                "bytes": round(day / raw["market_hours_24h"]),
            }
    return result
