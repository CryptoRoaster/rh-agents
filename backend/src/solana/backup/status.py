"""What the dashboard may say about the backups. Reads the target directory only.

It never raises, writes nothing, takes no lock and starts no program. What cannot be
read is reported as such and never as a good state.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from src.solana.backup import place
from src.solana.backup.config import GIB, Config
from src.solana.backup.forecast import days_until, growth

DEFAULTS: Final = Config(target=Path("/"), tools=Path("/"), datasets=())
NEAR_DAYS: Final = 14
MAX_GAPS: Final = 20
CHECK_AGE: Final = timedelta(days=35)
HELD: Final = ("SAVED", "REFERENCED")

TEXTS: Final[dict[str, str]] = {
    "SAME_DISK": "Die Sicherungen liegen auf demselben physischen Datenträger wie die "
    "Originale. Ein Ausfall des Datenträgers oder des Rechners trifft beide.",
    "NOT_SCHEDULED": "Es ist kein automatischer Lauf eingerichtet.",
    "OVERDUE": "Die letzte erfolgreiche Sicherung ist überfällig.",
    "LAST_RUN_FAILED": "Der letzte Lauf ist fehlgeschlagen.",
    "LOW_SPACE": "Die Sicherung ist ausgesetzt: Der freie Speicher reicht nicht bis zur "
    "Mindestreserve.",
    "RESERVE_NEAR": "Die Mindestreserve wird voraussichtlich in {days} Tagen erreicht.",
    "NO_RESTORE_CHECK": "Die Wiederherstellung wurde noch nicht geprüft.",
    "RESTORE_CHECK_FAILED": "Die letzte Prüfung der Wiederherstellung ist fehlgeschlagen.",
    "RESTORE_CHECK_OLD": "Die letzte Prüfung der Wiederherstellung liegt mehr als 35 Tage zurück.",
    "DATASET_OVERDUE": "Überfällig: {name}.",
    "DATASET_NOT_HELD": "Noch nie gesichert: {name}.",
    "FILES_LOST": "Dateien einer Sicherung fehlen oder haben eine andere Größe: {name}.",
    "SECRETS_SKIPPED": "{count} Dateien wurden ausgelassen, weil sie ein Geheimnis enthalten "
    "könnten.",
    "PATHS_MISSING": "{count} eingetragene Pfade gab es beim letzten Lauf nicht.",
    "INCOMPLETE_RUNS": "{count} abgebrochene Läufe liegen im Verzeichnis. Sie gelten nicht als "
    "Sicherung.",
    "UNREADABLE_BACKUPS": "{count} Verzeichnisse haben kein lesbares Manifest und gelten nicht "
    "als Sicherung.",
}


def _warning(code: str, **values: Any) -> dict[str, str]:
    return {"code": code, "text": TEXTS[code].format(**values)}


def _empty(reason: str) -> dict[str, Any]:
    return {
        "available": False, "reason": reason, "state": "NEVER", "last_success": None,
        "last_attempt": None, "next_run_at": None, "overdue": False,
        "last_restore_check": None, "free_bytes": None, "reserve_bytes": None,
        "total_bytes": None, "backups": 0, "gaps": [],
        "forecast": {"bytes_per_day": None, "days_until_reserve": None},
        "same_disk": True, "warnings": [],
    }  # fmt: skip


def _number(value: Any, default: float) -> float:
    return float(value) if isinstance(value, int | float) and value >= 0 else default


def next_run(now: datetime, hours: list[int], minute: int) -> datetime | None:
    """The next start in the clock time of this machine, as launchd reads it."""
    local = now.astimezone()
    for day in range(3):
        for hour in sorted(hours):
            date = (local + timedelta(days=day)).date()
            at = datetime(date.year, date.month, date.day, hour, minute).astimezone()
            if at > now:
                return at.astimezone(UTC)
    return None


def _alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _attempt(target: Path, now: datetime) -> dict[str, Any] | None:
    found = place.read(target / place.ATTEMPT)
    if found is None:
        return None
    state, error = str(found.get("state")), found.get("error")
    if state == "RUNNING":
        deadline = place.moment(found.get("deadline_at"))
        if deadline is None or now > deadline or not _alive(found.get("pid")):
            state, error = "FAILED", "INTERRUPTED: the run ended without a result"
    return {
        "id": found.get("id"),
        "started_at": found.get("started_at"),
        "finished_at": found.get("finished_at"),
        "state": state,
        "error": error,
    }


def _limit(every: float, overdue: float) -> timedelta:
    """A set is late when a daily run would have saved it and none did."""
    return timedelta(hours=max(every, 24) + overdue - 24)


def _dataset(entry: dict[str, Any]) -> dict[str, Any]:
    database = entry.get("database")
    return {
        "key": entry["key"],
        "name": entry.get("name"),
        "modules": entry.get("modules") or [],
        "database": database.get("name") if isinstance(database, dict) else None,
        "schema_versions": entry.get("schema_versions") or {},
        "size_bytes": entry.get("bytes"),
        "rows": entry.get("rows"),
        "taken_at": entry.get("taken_at"),
        "held_by": entry.get("held_by"),
    }


def _gaps(moments: list[datetime], limit: timedelta, now: datetime) -> list[dict[str, Any]]:
    pairs = zip(moments, [*moments, now][1:], strict=True)
    return [
        {
            "from": start.isoformat(),
            "until": end.isoformat(),
            "hours": round((end - start).total_seconds() / 3600, 1),
        }
        for start, end in pairs
        if end - start > limit
    ][-MAX_GAPS:]


def _state(attempt: dict[str, Any] | None, last: datetime | None, overdue: bool) -> str:
    if attempt is not None:
        if attempt["state"] == "RUNNING":
            return "RUNNING"
        begun = place.moment(attempt["started_at"])
        if attempt["state"] != "OK" and (last is None or begun is None or begun >= last):
            low = attempt["state"] == "SUSPENDED_LOW_SPACE"
            return "SUSPENDED_LOW_SPACE" if low else "FAILED"
    if last is None:
        return "NEVER"
    return "OVERDUE" if overdue else "OK"


def _read(target: Path, now: datetime) -> dict[str, Any]:
    good, bad, incomplete = place.backups(target)
    options = place.read(target / place.SETTINGS) or {}
    found = _empty("NO_BACKUP")
    warnings: list[dict[str, str]] = found["warnings"]
    overdue_hours = _number(options.get("overdue_hours"), DEFAULTS.overdue_hours)
    limit = timedelta(hours=overdue_hours)

    dated = [(at, v) for v in good if (at := place.moment(v["finished_at"])) is not None]
    dated.sort(key=lambda item: item[0])
    good = [value for _, value in dated]
    last = dated[-1][0] if dated else None
    attempt = _attempt(target, now)
    late = last is not None and now - last > limit
    if good:
        newest = good[-1]
        held = [entry for entry in newest["datasets"] if entry.get("status") in HELD]
        found["last_success"] = {
            "id": newest["id"],
            "finished_at": newest["finished_at"],
            "age_seconds": max(0, int((now - dated[-1][0]).total_seconds())),
            "size_bytes": sum(int(entry.get("bytes") or 0) for entry in held),
            "datasets": [_dataset(entry) for entry in held],
        }
        found["available"], found["reason"] = True, None
        for entry in newest["datasets"]:
            name = entry.get("name") or entry["key"]
            if entry.get("status") not in HELD:
                late = True
                warnings.append(_warning("DATASET_NOT_HELD", name=name))
                continue
            taken, every = place.moment(entry.get("taken_at")), _number(entry["every_hours"], 24)
            if every and (taken is None or now - taken > _limit(every, overdue_hours)):
                late = True
                warnings.append(_warning("DATASET_OVERDUE", name=name))
            if place.holder(target, entry) is None:
                late = True
                warnings.append(_warning("FILES_LOST", name=name))
        skipped = [
            item for entry in held for item in entry.get("skipped") or []
            if item.get("state") == "SKIPPED_SECRET"
        ]  # fmt: skip
        if skipped:
            warnings.append(_warning("SECRETS_SKIPPED", count=len(skipped)))
        if missing := sum(len(entry.get("missing") or []) for entry in held):
            warnings.append(_warning("PATHS_MISSING", count=missing))

    found["last_attempt"], found["overdue"] = attempt, late
    found["state"] = _state(attempt, last, late)
    found["backups"] = len(good)
    found["gaps"] = _gaps([at for at, _ in dated], limit, now)
    if options.get("installed") is True:
        hours = [h for h in options.get("hours") or [] if isinstance(h, int) and 0 <= h <= 23]
        at = next_run(now, hours, min(59, int(_number(options.get("minute"), 0))))
        found["next_run_at"] = None if at is None else at.isoformat()
    else:
        warnings.append(_warning("NOT_SCHEDULED"))
    if late:
        warnings.insert(0, _warning("OVERDUE"))
    if found["state"] == "FAILED":
        warnings.insert(0, _warning("LAST_RUN_FAILED"))
    if found["state"] == "SUSPENDED_LOW_SPACE":
        warnings.insert(0, _warning("LOW_SPACE"))

    there = place.space(target)
    keep = max(
        int(_number(options.get("reserve_bytes"), DEFAULTS.reserve_bytes)),
        int(there.total * _number(options.get("reserve_percent"), DEFAULTS.reserve_percent) / 100),
    )
    found.update(free_bytes=there.free, total_bytes=there.total, reserve_bytes=keep)
    if good:
        daily, rise = growth(good)
        days = days_until(there.free - keep, daily, rise)
        found["forecast"] = {
            "bytes_per_day": round(daily),
            "days_until_reserve": None if days is None else round(days, 1),
        }
        if days is not None and days < NEAR_DAYS:
            warnings.append(_warning("RESERVE_NEAR", days=int(days)))

    checks = [item for item in place.lines(target / place.CHECKS) if place.moment(item.get("at"))]
    if checks:
        newest = checks[-1]
        fields = ("at", "backup_id", "state", "seconds", "bytes")
        found["last_restore_check"] = {name: newest.get(name) for name in fields}
        at = place.moment(newest["at"])
        if newest.get("state") != "PASSED":
            warnings.append(_warning("RESTORE_CHECK_FAILED"))
        elif at is not None and now - at > CHECK_AGE:
            warnings.append(_warning("RESTORE_CHECK_OLD"))
    elif good:
        warnings.append(_warning("NO_RESTORE_CHECK"))
    if incomplete and found["state"] != "RUNNING":
        warnings.append(_warning("INCOMPLETE_RUNS", count=len(incomplete)))
    if bad:
        warnings.append(_warning("UNREADABLE_BACKUPS", count=len(bad)))
    found["same_disk"] = options.get("same_disk") is not False
    if found["same_disk"]:
        warnings.append(_warning("SAME_DISK"))
    return found


def read_status(directory: Path, now: datetime) -> dict[str, Any]:
    """The state of the backups in `directory`; every field is there in every case."""
    try:
        if not directory.is_dir():
            return _empty("NOT_CONFIGURED")
        return _read(directory, now)
    except Exception:  # noqa: BLE001 - the page must show "unreadable", not fail
        return _empty("UNREADABLE")


def in_words(value: dict[str, Any]) -> str:
    free, keep = value["free_bytes"], value["reserve_bytes"]
    room = "" if free is None else f", {free / GIB:.1f} GiB free ({keep / GIB:.1f} reserved)"
    last = value["last_success"]
    return f"{value['state']}: last backup {last['id'] if last else 'none'}{room}"
