"""The independent look at the chosen rules: written down before the data is there. Pure.

The rule that chose S13 was changed after both halves of the recording had been seen. All
of its figures are therefore EXPLORATORY, whatever half they come from. Only recordings from
after `SEEN_UNTIL` can test it, once, by what is fixed here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import register, scenarios
from src.solana.signals import rules

# The last moment of the recording anybody looked at while choosing the rules.
SEEN_UNTIL: Final = datetime(2026, 12, 30, 8, 22, 56, 278540, tzinfo=UTC)
# The first figures of this work were made from a recording that reached 98 minutes further,
# before the limit above was written down. The rules were not chosen on them, but nobody can
# call that stretch unseen: the time of the look counts from here. The plan stays as it is.
LOOKED_UNTIL: Final = datetime(2026, 12, 30, 10, 0, 49, 729914, tzinfo=UTC)
OUTAGE: Final = timedelta(hours=2)  # of one UTC day; with more of it the day does not count
NUMBER: Final = "S13@49"
ROW: Final = "PLAN@49"  # the rule of the plan in a report, beside what the report chooses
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


def setup() -> scenarios.Setup | None:
    """The rule of the plan, if the code of today still has every parameter of it and no
    other. What the code does with them is not in it: a change of that needs a new
    `register.VERSION`."""
    try:
        found = register.built(PLAN["rule_parameters"])
        own = register.parameters(found)
    except (KeyError, TypeError, ValueError):
        return None
    return found if register.identify(NUMBER, own) == PLAN["rule"] else None


def reproducible() -> bool:
    return setup() is not None


def guard(now: datetime) -> None:
    """Every command asks this before it reads: the unseen part is for the one look alone."""
    if now > SEEN_UNTIL:
        raise ValueError("UNSEEN_DATA")


def counted(start: datetime, end: datetime, outages: Sequence[tuple[datetime, datetime]]) -> float:
    """Days from `start` to `end` without the UTC days whose recording was away for longer
    than the plan allows."""
    days, at = 0.0, start
    while at < end:
        midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
        following = midnight + timedelta(days=1)
        away = sum(
            (max(timedelta(0), min(b, following) - max(a, midnight)) for a, b in outages),
            timedelta(0),
        )
        if away <= OUTAGE:
            days += (min(end, following) - at) / timedelta(days=1)
        at = following
    return days


SIDES: Final = ("running", "fast")  # of the comparison; the plan asks for its cases on each


def state(
    first: datetime | None, last: datetime, cases: Mapping[str, int], chosen: str | None = None,
    *, outages: Sequence[tuple[datetime, datetime]] | None = None, recorded: bool = False,
    taken: bool = False,
) -> dict[str, Any]:  # fmt: skip
    """What the unseen part allows today. Too little of it is no result, in either way.
    READY says that the one look may be taken, with the rule written in the plan. `chosen` is
    the rule a report came to by itself; on new data it is another one and no part of it.

    `outages`: when the recording was away; not knowing it is no proof that it was there.
    `cases`: by side, `SIDES`; one that is not named has none. `taken`: there is one look.
    `recorded`: the unseen part was recorded under the rule of the plan itself. Replaying the
    running rule's recording cannot stand in: the rule would have known other wallets and
    watches, so all its checks that rest on them stay open and no case of it is complete."""
    start = None if first is None else max(first, LOOKED_UNTIL)
    days = 0.0 if start is None else counted(start, last, outages or ())
    reason = None
    if not reproducible():
        reason = "RULE_NOT_REPRODUCIBLE"
    elif days < PLAN["least_days"]:
        reason = "UNSEEN_DATA_TOO_SHORT"
    elif outages is None:
        reason = "OUTAGES_UNKNOWN"
    elif not recorded:
        reason = "RULE_NEEDS_ITS_OWN_RECORDING"
    elif taken:
        reason = "LOOK_ALREADY_TAKEN"
    elif min(cases.get(side, 0) for side in SIDES) < PLAN["least_cases"]:
        reason = "TOO_FEW_CASES"
    return {
        "plan": PLAN, "digest": DIGEST, "unseen_days": round(days, 2), "unseen_cases": dict(cases),
        "chosen_by_this_report": chosen, "chosen_is_the_plan": chosen == PLAN["rule"],
        "state": "NOT_RUN" if reason else "READY", "reason": reason,
        "looked_until": LOOKED_UNTIL.isoformat(),
        "earliest": (LOOKED_UNTIL + timedelta(days=PLAN["least_days"])).isoformat(),
        # True whatever the calendar says: see above.
        "needs_its_own_recording": not recorded,
    }  # fmt: skip


__all__ = [
    "DIGEST", "LOOKED_UNTIL", "NUMBER", "PLAN", "ROW", "SEEN_UNTIL", "counted", "guard",
    "SIDES", "reproducible", "setup", "state",
]  # fmt: skip
