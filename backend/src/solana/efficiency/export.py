"""The scenarios as one flat table, for a spreadsheet. Pure."""

from __future__ import annotations

import csv
from collections.abc import Mapping
from io import StringIO
from typing import Any, Final

from src.solana.efficiency.scenarios import APPROVED_REQUESTS

RANGES: Final = (
    "credits", "connections", "extensions", "time_share", "market_hours",
    "market_hours_with_trades", "markets", "usable_trades", "new_wallets", "signals", "timely",
    "decided", "decided_possible", "checkable", "checkable_possible", "readable", "positions",
    "timely_possible", "pause_hours", "requests", "safety", "safety_possible",
)  # fmt: skip
PLAIN: Final = ("checks", "most_requests", "worst_case_credits", "whole_watch_share",
                "recorded_watches", "drawn_per_recorded")  # fmt: skip


def rows(simulation: Mapping[str, Any]) -> list[dict[str, Any]]:
    names = simulation.get("names") or {}
    out = []
    limits = simulation.get("limits_by_scenario") or {}
    groups = {k: simulation.get(k) or {} for k in ("results", "approved", "variants",
                                                   "sensitivity")}  # fmt: skip
    groups["stress"] = (simulation.get("stress") or {}).get("rows") or {}
    for group, own in groups.items():
        for key, found in own.items():
            row: dict[str, Any] = {
                "group": group, "key": key,
                "name": names.get(key) or found.get("name") or names.get(key.split(":")[0], ""),
                "class": found.get("state"), "days": found.get("days"),
            }  # fmt: skip
            row["status"] = simulation.get("status")  # EXPLORATORY: chosen on what it shows
            row["approval"] = (limits.get(key) or {}).get("approval") or _approval(found)
            for name in PLAIN:
                row[name] = found.get(name)
            for name in RANGES:
                value = found.get(name)  # of a stress case only the mean is kept
                own_ = value if isinstance(value, Mapping) else {"mean": value}
                for part in ("mean", "low", "high"):
                    row[f"{name}_{part}"] = own_.get(part)
            for name in ("long_watches", "signal_windows", "provable_windows"):
                for length in ("300", "600", "3600"):
                    row[f"{name}_{length}"] = ((found.get(name) or {}).get(length) or {}).get(
                        "mean"
                    )
            for name, value in (found.get("per_1000_credits") or {}).items():
                row[f"per_1000_{name}"] = value
            for name, value in (found.get("by_kind") or {}).items():
                row[f"share_{name}"] = value
            out.append(row)
    return out


def _approval(found: Mapping[str, Any]) -> str | None:
    most = found.get("most_requests")
    if most is None:
        return None
    return "NONE" if most <= APPROVED_REQUESTS else "HIGHER_REQUEST_LIMIT"


def table(simulation: Mapping[str, Any]) -> str:
    own = rows(simulation)
    if not own:
        return ""
    text = StringIO()
    writer = csv.DictWriter(text, list(own[0]), lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(own)
    return text.getvalue()


__all__ = ["rows", "table"]
