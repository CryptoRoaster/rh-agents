"""What each part of the operation is doing, from readings already taken. Pure.

Every part gets its own state and the time of its last success. The overall
state is the worst of the parts that must work; a part nobody switched on is
shown as such and never counted, and waiting for budget is no fault.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

HEALTHY: Final = "HEALTHY"
DEGRADED: Final = "DEGRADED"
RECOVERING: Final = "RECOVERING"
WAITING_FOR_BUDGET: Final = "WAITING_FOR_BUDGET"
WAITING_FOR_DATA: Final = "WAITING_FOR_DATA"
STALE: Final = "STALE"
ERROR: Final = "ERROR"
STOPPED: Final = "STOPPED"
DISABLED: Final = "DISABLED"  # not switched on: shown, never counted

# Worst last. Waiting is normal operation.
SEVERITY: Final = {
    DISABLED: 0,
    HEALTHY: 0,
    WAITING_FOR_BUDGET: 0,
    WAITING_FOR_DATA: 0,
    RECOVERING: 1,
    DEGRADED: 1,
    STALE: 2,
    STOPPED: 3,
    ERROR: 3,
}

HEARTBEAT_LATE: Final = 180
HEARTBEAT_DEAD: Final = 600
LAUNCH_STALE: Final = 900
TRADE_QUIET: Final = 3 * 3_600
PERSIST_STALE: Final = 900
CYCLE_STALE: Final = 3  # intervals
DISK_LOW: Final = 15 * 10**9
DISK_CRITICAL: Final = 5 * 10**9
VALIDATION_GRACE: Final = timedelta(hours=3)


@dataclass(frozen=True)
class Part:
    key: str
    name: str
    state: str
    text: str  # what it is doing, one sentence
    last_success: datetime | None = None
    code: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "state": self.state,
            "text": self.text,
            "last_success": None if self.last_success is None else self.last_success.isoformat(),
            "code": self.code,
        }


@dataclass
class Readings:
    """One pass of raw readings. `None` means it could not be read."""

    now: datetime
    status: Mapping[str, Any] | None = None
    supervisor: Mapping[str, Any] | None = None
    process_alive: bool | None = None
    hold: str | None = None
    stop_file: bool = False
    wallet_db: Mapping[str, Any] | None = None
    wallet_db_error: str | None = None
    budget_db: Mapping[str, Any] | None = None
    budget_db_error: str | None = None
    disk_free: int | None = None
    alerts: Mapping[str, Any] | None = None  # the transport, its reason, its last failure
    process: Mapping[str, Any] | None = None  # the controller's memory and CPU time
    notes: list[str] = field(default_factory=list)


def moment(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        found = value
    else:
        try:
            found = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def _age(now: datetime, value: datetime | None) -> float | None:
    return None if value is None else (now - value).total_seconds()


def _controller(r: Readings) -> Part:
    def part(state: str, text: str, code: str | None = None) -> Part:
        return Part("controller", "Controller", state, text, beat, code)

    status = r.status or {}
    beat = moment(status.get("heartbeat_at"))
    if r.hold:
        return part(ERROR, "Zu viele Abstürze in einer Stunde, Neustart angehalten", "CRASH_LOOP")
    if r.status is None:
        return part(ERROR, "Statusdatei fehlt oder ist nicht lesbar", "STATUS_UNREADABLE")
    state, reason = str(status.get("state")), str(status.get("reason") or "")
    if state == "STOPPED" or (r.stop_file and r.process_alive is False):
        return part(STOPPED, f"Angehalten ({reason or 'STOP'})", "STOPPED")
    if state == "ERROR":
        return part(ERROR, f"Mit Fehler beendet ({reason})", reason.split(":")[0] or "ERROR")
    if r.process_alive is False:
        return part(ERROR, "Prozess läuft nicht mehr", "PROCESS_GONE")
    age = _age(r.now, beat)
    if age is None or age > HEARTBEAT_DEAD:
        return part(STALE, "Kein Lebenszeichen seit über 10 Minuten", "HEARTBEAT_STALE")
    if state == "RECOVERING":
        return part(RECOVERING, f"Wartet auf Wiederherstellung ({reason})", reason.split(":")[0])
    if age > HEARTBEAT_LATE:
        return part(DEGRADED, "Lebenszeichen verspätet", "HEARTBEAT_LATE")
    if state == WAITING_FOR_BUDGET:
        return part(HEALTHY, "Läuft; Analyse wartet auf die nächste Budgetfreigabe")
    return part(HEALTHY, "Läuft")


def _database(key: str, name: str, found: Mapping[str, Any] | None, error: str | None,
              now: datetime) -> Part:  # fmt: skip
    if found is None:
        return Part(key, name, ERROR, "Nicht erreichbar", None, error or "UNREACHABLE")
    return Part(key, name, HEALTHY, "Antwortet", now)


def _discovery(r: Readings, live: bool) -> list[Part]:
    detail = dict((r.status or {}).get("detail") or {})
    found = dict(detail.get("discovery") or {})
    launch, trade = moment(found.get("last_launch_at")), moment(found.get("last_trade_at"))
    if not live or not found:
        text = "Unbekannt: der Controller meldet nichts"
        return [
            Part("discovery", "Discovery-Verbindung", STALE, text, trade, "NO_REPORT"),
            Part("launches", "Neue Märkte", STALE, text, launch, "NO_REPORT"),
        ]
    state, reason = str(found.get("state")), str(found.get("reason") or "")
    known = {
        "WATCHING": (HEALTHY, f"Beobachtet {len(found.get('watching') or [])} Märkte"),
        "WAITING_FOR_BUDGET": (WAITING_FOR_BUDGET, "Wartet auf die nächste Budgetfreigabe"),
        "IDLE": (WAITING_FOR_DATA, "Kein Markt zur Beobachtung bereit"),
        "STARTING": (RECOVERING, "Startet"),
        "RECONNECTING": (RECOVERING, "Verbindet neu"),
        "RECOVERING": (RECOVERING, "Erholt sich von einem Fehler"),
        "STOPPED": (STOPPED, "Angehalten"),
    }
    mapped, text = known.get(state, (ERROR, f"Unerwarteter Zustand {state}"))
    seen = _age(r.now, launch)
    started = _age(r.now, moment((r.status or {}).get("started_at"))) or 0
    if seen is None and started < LAUNCH_STALE:
        feed = Part("launches", "Neue Märkte", RECOVERING, "Wartet auf die erste Meldung", None)
    elif seen is None or seen > LAUNCH_STALE:
        feed = Part(
            "launches",
            "Neue Märkte",
            STALE,
            "Seit über 15 Minuten keine neue Markt-Meldung",
            launch,
            "LAUNCH_FEED_SILENT",
        )
    else:
        feed = Part("launches", "Neue Märkte", HEALTHY, "Meldungen treffen ein", launch)
    code = None if SEVERITY[mapped] == 0 else (reason or state).split(":")[0][:40]
    return [Part("discovery", "Discovery-Verbindung", mapped, text, trade, code), feed]


def _capture(r: Readings, discovery: Part) -> list[Part]:
    db = r.wallet_db
    if db is None:
        return [
            Part("trades", "Trades", ERROR, "Datenbank nicht lesbar", None, "DATABASE"),
            Part("persistence", "Speicherung", ERROR, "Datenbank nicht lesbar", None, "DATABASE"),
        ]
    trade, write = moment(db.get("last_trade")), moment(db.get("last_write"))
    quiet, age = _age(r.now, trade), _age(r.now, write)
    if discovery.state == WAITING_FOR_BUDGET:
        trades = Part("trades", "Trades", WAITING_FOR_BUDGET, "Pause bis zum Budget", trade)
    elif quiet is not None and quiet <= TRADE_QUIET:
        trades = Part("trades", "Trades", HEALTHY, "Neue Trades werden gespeichert", trade)
    else:
        trades = Part(
            "trades", "Trades", STALE, "Seit über 3 Stunden kein neuer Trade", trade, "NO_TRADES"
        )
    if age is not None and age <= PERSIST_STALE:
        stored = Part("persistence", "Speicherung", HEALTHY, "Schreibt", write)
    else:
        stored = Part(
            "persistence",
            "Speicherung",
            STALE,
            "Seit über 15 Minuten nichts gespeichert",
            write,
            "NOTHING_WRITTEN",
        )
    return [trades, stored]


def _cycle(key: str, name: str, found: Mapping[str, Any] | None, now: datetime) -> Part:
    """A local side task: enabled, last run, its interval, open work."""
    if found is None:
        return Part(key, name, ERROR, "Datenbank nicht lesbar", None, "DATABASE")
    if not found.get("enabled"):
        return Part(key, name, DISABLED, "Nicht aktiviert")
    last, interval = moment(found.get("last")), int(found.get("interval") or 900)
    age = _age(now, last)
    pending = int(found.get("pending") or 0)
    if age is None or age > CYCLE_STALE * interval + 300:
        return Part(key, name, STALE, "Rechnet nicht mehr", last, "CYCLE_STALE")
    if found.get("broken"):  # it starts on time and breaks off: recent, yet useless
        return Part(key, name, DEGRADED, "Letzter Lauf abgebrochen", last, "RUN_FAILED")
    if found.get("failed"):
        return Part(key, name, DEGRADED, f"{found['failed']} Märkte mit Rechenfehler", last,
                    "MARKETS_FAILED")  # fmt: skip
    text = "Aktuell" if not pending else f"{pending} offen, wird abgearbeitet"
    return Part(key, name, HEALTHY, text, last)


def _observation(r: Readings) -> list[Part]:
    detail = dict((r.status or {}).get("detail") or {})
    found = dict(detail.get("observation") or {})
    names = {"security": "Sicherheitsprüfung", "observation": "Vertiefte Beobachtung"}
    parts = []
    for key, name in names.items():
        item = dict(found.get(key) or {})
        if found.get("state") == RECOVERING:
            parts.append(
                Part(
                    key,
                    name,
                    RECOVERING,
                    "Erholt sich von einem Fehler",
                    None,
                    str(found.get("reason") or RECOVERING),
                )  # fmt: skip
            )
            continue
        if item.get("policy_changed"):
            parts.append(
                Part(
                    key,
                    name,
                    DEGRADED,
                    "Regeln geändert: neue Freigabe nötig",
                    None,
                    "POLICY_CHANGED",
                )  # fmt: skip
            )
            continue
        if not item.get("enabled"):
            parts.append(Part(key, name, DISABLED, "Nicht freigegeben"))
            continue
        reads = dict(found.get("reads") or {})
        last = moment(
            dict(item.get("last_reading") or {}).get("at")
            if key == "security"
            else dict(item.get("stream") or {}).get("last_state_at") or item.get("last_screen")
        )
        if int(reads.get("failures") or 0) >= 3:
            parts.append(
                Part(
                    key,
                    name,
                    DEGRADED,
                    "Abfragen schlagen fehl",
                    last,
                    str(reads.get("last_error") or "READ_FAILED")[:40],
                )  # fmt: skip
            )
        elif item.get("refusal") in ("DAY_LIMIT", "PACED"):
            parts.append(Part(key, name, WAITING_FOR_BUDGET, "Tagesanteil verbraucht", last))
        else:
            used, limit = item.get("reserved_today"), item.get("day_credits")
            parts.append(Part(key, name, HEALTHY, f"{used} von {limit} Credits heute", last))
    return parts


def _enrichment(r: Readings, live: bool) -> Part:
    key, name = "enrichment", "Wallet-Anreicherung"
    last = moment((r.wallet_db or {}).get("last_enriched"))
    if not live:
        return Part(key, name, STALE, "Unbekannt: der Controller meldet nichts", last, "NO_REPORT")
    state = str((r.status or {}).get("state"))
    known = {
        "RUNNING": (HEALTHY, "Holt frühere Trades"),
        "STARTING": (RECOVERING, "Startet"),
        "WAITING_FOR_WORK": (WAITING_FOR_DATA, "Keine offene Wallet"),
        "WAITING_FOR_BUDGET": (WAITING_FOR_BUDGET, "Planmäßige Pause bis zum nächsten Budget"),
        "COOLDOWN": (WAITING_FOR_DATA, "Pause nach Anbietergrenze"),
        "RECOVERING": (RECOVERING, "Erholt sich von einem Fehler"),
    }
    mapped, text = known.get(state, (HEALTHY, "Läuft"))
    return Part(key, name, mapped, text, last, state if SEVERITY[mapped] else None)


def _pumpswap(r: Readings, observation: Part) -> Part:
    """The pools of migrated markets: read with the observation, never apart from it."""
    key, name = "pumpswap", "PumpSwap-Erfassung"
    if observation.state == DISABLED:
        return Part(key, name, DISABLED, "Nicht freigegeben")
    found = (r.wallet_db or {}).get("pools") or {}
    last = moment(found.get("last_state"))
    unread = int(found.get("unread") or 0)
    if unread and SEVERITY[observation.state] == 0:
        return Part(key, name, DEGRADED, f"{unread} Pools seit der Migration nicht lesbar",
                    last, "POOLS_UNREAD")  # fmt: skip
    return Part(key, name, observation.state, f"{int(found.get('verified') or 0)} Pools belegt",
                last, observation.code)  # fmt: skip


def _alerts(r: Readings) -> Part:
    key, name = "alerts", "Benachrichtigung"
    found = r.alerts or {}
    last = moment(found.get("delivered_at"))
    if not found or found.get("reason") == "NOT_APPROVED":
        return Part(key, name, DISABLED, "Nicht freigegeben: Meldungen bleiben auf diesem Gerät")
    if found.get("reason"):
        return Part(key, name, DEGRADED, "Versandweg nicht nutzbar", last, str(found["reason"]))
    if found.get("failure"):
        return Part(key, name, DEGRADED, "Letzte Meldung nicht zugestellt", last,
                    str(found["failure"]))  # fmt: skip
    return Part(key, name, HEALTHY, "Versand freigegeben", last)


def _budget(r: Readings) -> Part:
    key, name = "budget", "Budget und Abrechnung"
    found = r.budget_db
    if found is None:
        return Part(key, name, ERROR, "Budget-Datenbank nicht lesbar", None, "DATABASE")
    ends = moment(found.get("period_ends"))
    used, limit = int(found.get("day_used") or 0), int(found.get("day_limit") or 0)
    if ends is None:
        return Part(key, name, ERROR, "Kein laufender Abrechnungszeitraum", None, "NO_PERIOD")
    if ends - r.now < timedelta(hours=24) and not found.get("renewal"):
        return Part(
            key, name, DEGRADED, "Zeitraum endet in unter 24 h ohne Folgezeitraum", r.now,
            "PERIOD_ENDING"
        )  # fmt: skip
    if limit and used >= limit:
        return Part(key, name, WAITING_FOR_BUDGET, "Tagesbudget reserviert", r.now)
    return Part(key, name, HEALTHY, f"{used} von {limit} Credits heute reserviert", r.now)


def _validation(r: Readings) -> Part:
    key, name = "validation", "Vorwärtsprüfung"
    db = r.wallet_db
    if db is None:
        return Part(key, name, ERROR, "Datenbank nicht lesbar", None, "DATABASE")
    due = [
        d
        for d in (moment(v) for v in db.get("validation_due") or [])
        if d is not None and r.now - d > VALIDATION_GRACE
    ]
    last = moment(db.get("validation_last"))
    if due:
        return Part(key, name, DEGRADED, f"{len(due)} fällige Prüfung fehlt", last, "OVERDUE")
    following = moment(db.get("validation_next"))
    if following is None:
        return Part(key, name, WAITING_FOR_DATA, "Keine Prüfung geplant", last)
    return Part(key, name, HEALTHY, "Nächste Prüfung geplant", last)


def _disk(r: Readings) -> Part:
    key, name = "disk", "Speicherplatz"
    if r.disk_free is None:
        return Part(key, name, DEGRADED, "Nicht lesbar", None, "UNREADABLE")
    text = f"{r.disk_free / 10**9:.0f} GB frei"
    if r.disk_free < DISK_CRITICAL:
        return Part(key, name, ERROR, text, r.now, "DISK_FULL")
    if r.disk_free < DISK_LOW:
        return Part(key, name, DEGRADED, text, r.now, "DISK_LOW")
    return Part(key, name, HEALTHY, text, r.now)


def assess(r: Readings) -> list[Part]:
    controller = _controller(r)
    live = SEVERITY[controller.state] < 2
    discovery = _discovery(r, live)
    db = r.wallet_db
    cycles = dict((db or {}).get("cycles") or {})
    names = {
        "analytics": "Wallet-Analyse",
        "research": "Strategieforschung",
        "exits": "Exit-Vergleich",
    }
    observation = _observation(r)
    parts = [
        controller,
        _database("wallet_db", "Wallet-Datenbank", db, r.wallet_db_error, r.now),
        _database("budget_db", "Budget-Datenbank", r.budget_db, r.budget_db_error, r.now),
        *discovery,
        *_capture(r, discovery[0]),
        _enrichment(r, live),
        *(
            _cycle(k, n, None if db is None else dict(cycles.get(k) or {}), r.now)
            for k, n in names.items()
        ),
        *observation,
        _pumpswap(r, observation[1]),
        _budget(r),
        _validation(r),
        _disk(r),
        _alerts(r),
    ]
    return parts


def overall(parts: Sequence[Part]) -> str:
    """The worst state of the parts that are switched on."""
    worst = max(parts, key=lambda p: SEVERITY[p.state])
    if SEVERITY[worst.state] > 0:
        return worst.state
    return WAITING_FOR_BUDGET if any(p.state == WAITING_FOR_BUDGET for p in parts) else HEALTHY
