"""The independent look at the chosen rules: written down before the data is there. Pure.

The rule that chose S13 was changed after both halves of the recording had been seen. All
of its figures are therefore EXPLORATORY, whatever half they come from. Only recordings from
after `SEEN_UNTIL` can test it, once, by what is fixed here.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import register
from src.solana.signals import rules

# The last moment of the recording anybody looked at while choosing the rules.
SEEN_UNTIL: Final = datetime(2026, 12, 30, 8, 22, 56, 278540, tzinfo=UTC)
NUMBER: Final = "S13@49"
# As the recording up to `SEEN_UNTIL` chose them. Written out, so that nothing on new data
# has to choose, or could choose otherwise.
PARAMETERS: Final[dict[str, Any]] = {
    "policy": {
        "key": "Y75_10_S3_600_AFTER_3",
        "name": "Raster",
        "refill_after": 90,
        "max_refills": 3,
        "probe_seconds": 0,
        "yield_messages": 75,
        "yield_share": 0.1,
        "extend_trades": 10,
        "extend_recent": 60,
        "slots": 3,
        "rotation": ["FRESH", "COMPARISON", "FRESH", "FRESH", "REWATCH", "FRESH"],
        "margin_bytes": 16000,
        "frame_bytes": 0,
        "hold_seconds": 600,
        "hold_trades": 3,
        "near_seconds": 0,
        "slots_low": None,
        "low_share": 0.0,
        "spares": ["COMPARISON"],
    },
    "pacing": {
        "key": "HOURLY",
        "name": "Stundenweise Freigabe (heutige Regel)",
        "step": 3600,
        "spread": False,
        "carry": None,
        "reserve": 0.0,
        "reserve_hour": 24,
        "quotas": [],
        "borrow": 0,
    },
    "session_bytes": 500000,
    "slots": 4,
    "fast": True,
    "security_first": True,
    "rotation": ["REWATCH", "FRESH", "COMPARISON", "FRESH"],
    "extend_bytes": 0,
    "proofs": True,
    "requests": 49,
}
PLAN: Final[dict[str, Any]] = {
    "about": "v3/S13 innerhalb der freigegebenen 49 Anfragen gegen v3/S0",
    "status_of_earlier_results": "EXPLORATORY",
    "parameters": "gewählt allein aus Aufzeichnungen bis `seen_until`, danach fest: die Regel "
    "mit genau dieser Kennung; eine auf neuen Daten neu gewählte ist eine andere",
    "rule": "v3/S13@49:8f72fd3a7dac",
    "rule_parameters": PARAMETERS,
    "seen_until": SEEN_UNTIL.isoformat(),
    "primary": register.PRIMARY_NAME,
    "accepted_if": [
        f"mindestens {register.MIN_CASES} vollständig, rechtzeitig und kausal korrekt bewertbare "
        "Kandidaten je Seite in der neuen Aufzeichnung",
        "untere Grenze des Unterschieds je 1.000 Credits über null, Intervall über ganze Tage",
        "verwertbare Trades je 1.000 Credits nicht mehr als 10 % unter S0",
        "keine Überschreitung von Credits oder Anfragen an irgendeinem Tag",
    ],
    "least_days": 14,
    "least_cases": register.MIN_CASES,
    "missing": "offene Prüfungen zählen als nicht bewertbar; nichts wird ergänzt; ein Tag mit "
    "mehr als 2 h Ausfall der Aufzeichnung zählt auf beiden Seiten nicht",
    "looks": 1,
    "not_allowed": "ein anderes Kriterium, eine andere Regel oder ein zweiter Blick",
}
DIGEST: Final = rules.digest_of(PLAN)[:12]


def reproducible() -> bool:
    """Whether the code of today still has every parameter of the plan and no other. What the
    code does with them is not in it: a change of that needs a new `register.VERSION`."""
    try:
        own = register.parameters(register.built(PLAN["rule_parameters"]))
    except (KeyError, TypeError, ValueError):
        return False
    return bool(register.identify(NUMBER, own) == PLAN["rule"])


def state(
    first: datetime | None, last: datetime, cases: Mapping[str, int], chosen: str | None = None
) -> dict[str, Any]:
    """What the unseen part allows today. Too little of it is no result, in either way.
    READY says that the one look may be taken, with the rule written in the plan. `chosen` is
    the rule a report came to by itself; on new data it is another one and no part of it."""
    start = None if first is None else max(first, SEEN_UNTIL)
    days = 0.0 if start is None else max(0.0, (last - start) / timedelta(days=1))
    enough = days >= PLAN["least_days"] and min(cases.values(), default=0) >= PLAN["least_cases"]
    same = reproducible()
    return {
        "plan": PLAN, "digest": DIGEST, "unseen_days": round(days, 2), "unseen_cases": dict(cases),
        "chosen_by_this_report": chosen, "chosen_is_the_plan": chosen == PLAN["rule"],
        "state": "READY" if enough and same else "NOT_RUN",
        "reason": "RULE_NOT_REPRODUCIBLE" if not same
        else None if enough else "UNSEEN_DATA_TOO_SHORT",
        "earliest": (SEEN_UNTIL + timedelta(days=PLAN["least_days"])).isoformat(),
    }  # fmt: skip


__all__ = ["DIGEST", "NUMBER", "PLAN", "SEEN_UNTIL", "reproducible", "state"]
