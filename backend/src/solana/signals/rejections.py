"""What became of the signals that were refused, and what each filter was worth.

A token that rose later does not prove its refusal wrong: a refusal for a proven
safety reason stays required whatever the price did, and without a proven entry,
exit or safety evidence nothing is decided. No figure here changes a filter.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Final

from src.solana.signals import execution

REQUIRED: Final = ("security", "creator", "program", "venue", "limits", "manipulation")
CLASSES: Final[dict[str, str]] = {
    "LOSS_AVOIDED": "Verlust vermieden",
    "MISSED": "Mögliche Gelegenheit verpasst",
    "REQUIRED": "Ablehnung fachlich erforderlich",
    "UNDECIDABLE": "Wirtschaftlich unentscheidbar",
    "NO_DATA": "Fehlende Daten",
    "PENDING": "Noch offen",
}


def classify(gates: Sequence[Mapping[str, Any]], outcome: Mapping[str, Any] | None) -> str:
    failed = [g["key"] for g in gates if g["status"] == "REJECTED"]
    if any(key in REQUIRED for key in failed):
        return "REQUIRED"
    if outcome is None:
        return "NO_DATA"
    found = execution.primary(outcome)
    if found.status == execution.PENDING:
        return "PENDING"
    if found.net is None:
        return "NO_DATA" if found.status == execution.NO_ENTRY else "UNDECIDABLE"
    if found.net <= 0:
        return "LOSS_AVOIDED"
    proven = any(g["key"] == "security" and g["status"] == "PASS" for g in gates)
    # A gain nobody could have taken safely is no missed opportunity.
    return "MISSED" if proven else "UNDECIDABLE"


def filters(
    rows: Sequence[tuple[Sequence[Mapping[str, Any]], Mapping[str, Any] | None]],
) -> list[dict[str, Any]]:
    """Per check: what those it stopped would have made, and those it stopped alone."""
    stopped: dict[str, list[int | None]] = defaultdict(list)
    alone: Counter[str] = Counter()
    open_: Counter[str] = Counter()
    names: dict[str, str] = {}
    passed: dict[str, list[int]] = defaultdict(list)
    for gates, outcome in rows:
        net = None if outcome is None else execution.primary(outcome).net
        blocking = [g for g in gates if g["status"] not in ("PASS", "NOT_APPLICABLE")]
        for g in gates:
            names[g["key"]] = g["name"]
            if g["status"] == "PASS" and net is not None:
                passed[g["key"]].append(net)
        for g in blocking:
            stopped[g["key"]].append(net)
            if g["status"] != "REJECTED":
                open_[g["key"]] += 1
        if len(blocking) == 1:
            alone[blocking[0]["key"]] += 1
    out = []
    for key, name in names.items():
        nets = [n for n in stopped[key] if n is not None]
        kept = passed[key]
        out.append(
            {
                "key": key,
                "name": name,
                "stopped": len(stopped[key]),
                "open": open_[key],
                "alone": alone[key],
                "measured": len(nets),
                "losses_avoided": sum(1 for n in nets if n <= 0),
                "gains_excluded": sum(1 for n in nets if n > 0),
                "mean_stopped": round(sum(nets) / len(nets)) if nets else None,
                "mean_passed": round(sum(kept) / len(kept)) if kept else None,
                "passed": len(kept),
            }
        )
    return sorted(out, key=lambda r: (-r["stopped"], r["key"]))
