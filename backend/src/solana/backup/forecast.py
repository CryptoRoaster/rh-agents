"""How fast the backups fill the disk, and what a retention rule would keep.

A preview only: nothing here, and nothing that calls it, removes a file.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.backup.place import moment

WINDOW: Final = timedelta(days=14)
DAILY, WEEKLY, MONTHLY = 7, 4, 6


def _moments(good: Sequence[dict[str, Any]]) -> list[tuple[datetime, dict[str, Any]]]:
    return [(at, item) for item in good if (at := moment(item.get("finished_at"))) is not None]


def growth(good: Sequence[dict[str, Any]]) -> tuple[float, float]:
    """Bytes a day for new backups, and by how much that figure rises each day."""
    dated = _moments(good)
    if not dated:
        return 0.0, 0.0
    saved: dict[str, list[tuple[datetime, float, float]]] = {}
    for at, value in dated:
        if dated[-1][0] - at <= WINDOW:
            for entry in value["datasets"]:
                if entry.get("status") == "SAVED" and float(entry.get("every_hours") or 0) > 0:
                    every = max(float(entry["every_hours"]), 1.0)
                    saved.setdefault(entry["key"], []).append((at, float(entry["bytes"]), every))
    daily = rise = 0.0
    for held in saved.values():
        (first, small, _), (last, large, every) = held[0], held[-1]
        daily += large * 24 / every
        days = (last - first).total_seconds() / 86400
        if days >= 0.5:
            rise += max(0.0, (large - small) / days) * 24 / every
    return daily, rise


def days_until(room: float, daily: float, rise: float) -> float | None:
    """The day on which `daily` a day, growing by `rise` a day, has used `room`."""
    if room <= 0:
        return 0.0
    if daily <= 0:
        return None
    if rise <= 0:
        return room / daily
    return (math.sqrt(daily * daily + 2 * rise * room) - daily) / rise


def retention(good: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """What 7 daily, 4 weekly and 6 monthly backups would need. Deletes nothing."""
    dated = _moments(good)
    keep: set[str] = set()
    for shape, count in (("%Y-%m-%d", DAILY), ("%G-%V", WEEKLY), ("%Y-%m", MONTHLY)):
        periods: dict[str, str] = {}
        for at, value in dated:
            periods[at.strftime(shape)] = value["id"]  # the last one of a period
        keep.update(list(periods.values())[-count:])
    needed = {
        str(entry.get("held_by"))
        for _, value in dated
        if value["id"] in keep
        for entry in value["datasets"]
    }
    rows = [
        {
            "id": value["id"],
            "bytes": int(value.get("bytes") or 0),
            "preview": "KEEP" if value["id"] in keep
            else "KEEP_REFERENCED" if value["id"] in needed
            else "WOULD_BE_A_CANDIDATE",
        }
        for _, value in dated
    ]  # fmt: skip
    return {
        "rule": {"daily": DAILY, "weekly": WEEKLY, "monthly": MONTHLY},
        "deletes": False,
        "backups": rows,
        "kept_bytes": sum(r["bytes"] for r in rows if r["preview"] != "WOULD_BE_A_CANDIDATE"),
        "candidate_bytes": sum(r["bytes"] for r in rows if r["preview"] == "WOULD_BE_A_CANDIDATE"),
    }
