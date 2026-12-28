"""One incident at a time, few messages: begin, rare reminders, one all-clear.

A fault is announced once it was seen on `CONFIRM` passes in a row (a hanging or
degraded part only after `PATIENCE`), so a restart or a short reconnect stays
silent. While it lasts, further faults join the same incident; reminders follow
after 30 minutes, 2, 6 and then every 24 hours and name what joined. After
`CLEAR` healthy passes exactly one all-clear is sent, and only if the begin was.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.wallets.monitor import checks
from src.solana.wallets.monitor.checks import SEVERITY, Part, moment

CONFIRM: Final = 2
CLEAR: Final = 3
PATIENCE: Final = timedelta(minutes=30)  # RECOVERING, DEGRADED
REMINDERS: Final = (timedelta(minutes=30), timedelta(hours=2), timedelta(hours=6))
REMIND_THEN: Final = timedelta(hours=24)

HISTORY: Final = 20  # ended incidents kept for the dashboard

BEGIN: Final = "BEGIN"
REMINDER: Final = "REMINDER"
CLEARED: Final = "CLEARED"


@dataclass(frozen=True)
class Notice:
    kind: str
    incident: dict[str, Any]


def step(
    state: Mapping[str, Any],
    parts: Sequence[Part],
    now: datetime,
    *,
    maintenance_until: datetime | None = None,
) -> tuple[dict[str, Any], Notice | None]:
    """The next state and at most one notice. Pure; delivery is recorded by `sent`."""
    new = dict(state)
    since: dict[str, str] = {
        k: v
        for k, v in dict(state.get("since") or {}).items()
        if any(p.key == k and SEVERITY[p.state] > 0 for p in parts)
    }
    for part in parts:
        if SEVERITY[part.state] > 0:
            since.setdefault(part.key, now.isoformat())
    new["since"] = since

    def counts(part: Part) -> bool:
        if SEVERITY[part.state] >= 2:
            return True
        began = moment(since.get(part.key))
        return SEVERITY[part.state] == 1 and began is not None and now - began >= PATIENCE

    failing = [p for p in parts if counts(p)]
    incident = dict(state["incident"]) if state.get("incident") else None
    if not failing:
        new["bad"] = 0
        if incident is None:
            return new, None
        # A part still recovering is no all-clear yet.
        calm = all(SEVERITY[p.state] == 0 for p in parts)
        new["good"] = int(state.get("good") or 0) + 1 if calm else 0
        incident.setdefault("recovered_at", now.isoformat())
        if not calm:
            incident.pop("recovered_at", None)
        new["incident"] = incident
        if new["good"] < CLEAR:
            return new, None
        new["incident"], new["good"] = None, 0
        new["last_incident"] = {**incident, "ended_at": incident["recovered_at"]}
        new["history"] = [*(state.get("history") or []), new["last_incident"]][-HISTORY:]
        if not incident.get("announced_at"):
            return new, None  # nobody was told: nothing to clear
        return new, Notice(CLEARED, dict(new["last_incident"]))
    new["good"] = 0
    new["bad"] = int(state.get("bad") or 0) + 1
    found = {p.key: p.as_dict() for p in failing}
    if incident is None:
        if new["bad"] < CONFIRM:
            return new, None
        good = [p.last_success for p in failing if p.last_success is not None]
        incident = {
            "began_at": min(since[k] for k in found),
            "last_good_at": min(good).isoformat() if good else None,
            "parts": found,
            "reminders": 0,
        }
    else:
        incident.pop("recovered_at", None)
        incident["parts"] = {**incident["parts"], **found}
    incident["now"] = sorted(found)
    new["incident"] = incident
    if maintenance_until is not None and now < maintenance_until:
        return new, None  # planned work: recorded, not reported
    if not incident.get("announced_at"):
        return new, Notice(BEGIN, dict(incident))
    count = int(incident.get("reminders") or 0)
    due = REMINDERS[count] if count < len(REMINDERS) else REMIND_THEN
    last = moment(incident.get("notified_at"))
    if last is None or now - last >= due:
        return new, Notice(REMINDER, dict(incident))
    return new, None


def readdress(state: Mapping[str, Any], via: str) -> dict[str, Any]:
    """A begin that only reached the outbox told nobody: once a recipient is approved,
    the incident is announced to them first, or ends without an all-clear."""
    new = dict(state)
    incident = dict(new.get("incident") or {})
    if incident.get("announced_at") and incident.get("announced_via") != via:
        for key in ("announced_at", "announced_via", "notified_at"):
            incident.pop(key, None)
        new["incident"] = {**incident, "reminders": 0}
    return new


def sent(
    state: Mapping[str, Any], notice: Notice, now: datetime, via: str = "OUTBOX"
) -> dict[str, Any]:
    """After a delivery: only then a begin counts as announced."""
    new = dict(state)
    if new.get("incident") and notice.kind in (BEGIN, REMINDER):
        incident = dict(new["incident"])
        incident["notified_at"] = now.isoformat()
        if notice.kind == BEGIN:
            incident["announced_at"] = now.isoformat()
            incident["announced_via"] = via
        else:
            incident["reminders"] = int(incident.get("reminders") or 0) + 1
        new["incident"] = incident
    return new


def undelivered(state: Mapping[str, Any], notice: Notice) -> dict[str, Any]:
    """An all-clear that did not go out is tried again with the next pass."""
    new = dict(state)
    if notice.kind == CLEARED:
        new["incident"] = {k: v for k, v in notice.incident.items() if k != "ended_at"}
        new["history"] = list(new.get("history") or [])[:-1]  # it ends with the message
        new["good"] = CLEAR
    return new


__all__ = [
    "BEGIN",
    "CLEARED",
    "REMINDER",
    "Notice",
    "checks",
    "readdress",
    "sent",
    "step",
    "undelivered",
]
