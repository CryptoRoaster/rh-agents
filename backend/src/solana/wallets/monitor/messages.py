"""The German texts of the notices: short, without a host name, path or secret."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from src.solana.wallets.monitor.checks import moment
from src.solana.wallets.monitor.incident import BEGIN, CLEARED, REMINDER, Notice

BERLIN: Final = ZoneInfo("Europe/Berlin")
MAX_PARTS: Final = 4

CAUSES: Final[dict[str, str]] = {
    "CRASH_LOOP": "Controller stürzt wiederholt ab",
    "PROCESS_GONE": "Controller-Prozess beendet",
    "HEARTBEAT_STALE": "Controller reagiert nicht",
    "STATUS_UNREADABLE": "Controller meldet keinen Status",
    "STOPPED": "Controller wurde angehalten",
    "UNREACHABLE": "Datenbank nicht erreichbar",
    "LAUNCH_FEED_SILENT": "Markt-Meldungen bleiben aus",
    "NO_TRADES": "Keine neuen Trades",
    "NOTHING_WRITTEN": "Es wird nichts gespeichert",
    "CYCLE_STALE": "Auswertung läuft nicht",
    "RUN_FAILED": "Auswertung bricht ab",
    "NO_PERIOD": "Kein laufender Abrechnungszeitraum",
    "PERIOD_ENDING": "Abrechnungszeitraum endet ohne Folgezeitraum",
    "OVERDUE": "Fällige Vorwärtsprüfung fehlt",
    "DISK_FULL": "Speicherplatz fast erschöpft",
    "DISK_LOW": "Speicherplatz knapp",
}
# The first of these that failed explains the others.
ORDER: Final = ("disk", "wallet_db", "budget_db", "controller", "discovery", "launches")
MANUAL: Final = (
    "CRASH_LOOP",
    "STOPPED",
    "NO_PERIOD",
    "PERIOD_ENDING",
    "DISK_FULL",
    "DISK_LOW",
    "POLICY_CHANGED",
)


def clock(value: datetime | str | None) -> str:
    found = moment(value)
    return "unbekannt" if found is None else f"{found.astimezone(BERLIN):%d.%m.%Y, %H:%M} Uhr"


def duration(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    if minutes < 1:
        return "unter 1 Minute"
    if minutes < 120:
        return f"{minutes} Minuten"
    hours, rest = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} Stunden {rest} Minuten"
    return f"{hours // 24} Tage {hours % 24} Stunden"


def _ranked(parts: Mapping[str, Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The part that explains the others first."""
    keys = sorted(parts, key=lambda k: ORDER.index(k) if k in ORDER else len(ORDER))
    return [parts[k] for k in keys]


def _cause(part: Mapping[str, Any]) -> str:
    code = str(part.get("code") or "")
    return CAUSES.get(code) or str(part["text"])


def _names(parts: Mapping[str, Mapping[str, Any]]) -> str:
    names = [str(p["name"]) for p in _ranked(parts)]
    more = len(names) - MAX_PARTS
    return ", ".join(names[:MAX_PARTS]) + (f" und {more} weitere" if more > 0 else "")


def text(notice: Notice, now: datetime, facts: Mapping[str, Any] | None = None) -> str:
    item, facts = notice.incident, facts or {}
    parts = dict(item["parts"])
    began = moment(item["began_at"]) or now
    root = _ranked(parts)[0]
    # What restarts by itself needs nobody until it has not come back in time.
    manual = notice.kind == REMINDER or any(p.get("code") in MANUAL for p in parts.values())
    if notice.kind == CLEARED:
        ended = moment(item.get("ended_at")) or now
        last_good = moment(item.get("last_good_at"))
        gap = (
            f"{clock(last_good)} bis {clock(ended)}"
            if facts.get("capture_affected") and last_good is not None
            else "keine in der Erfassung"
        )
        trades = facts.get("trades_since")
        return "\n".join(
            (
                "RH AGENTS – BETRIEB WIEDERHERGESTELLT",
                "",
                f"Ausfallzeit: {duration((ended - began).total_seconds())}",
                f"Discovery: {facts.get('discovery', 'unbekannt')}",
                f"Datenbank: {facts.get('database', 'unbekannt')}",
                f"Neue Trades: {'unbekannt' if trades is None else trades}",
                f"Datenlücke: {gap}",
            )
        )
    capture = any(k in parts for k in ("controller", "wallet_db", "discovery", "launches",
                                       "trades", "persistence"))  # fmt: skip
    title = "ERFASSUNG GESTÖRT" if capture else "BETRIEB EINGESCHRÄNKT"
    lines = [f"RH AGENTS – {title}", ""]
    if notice.kind == REMINDER:
        lines.append(f"Hält an seit: {duration((now - began).total_seconds())}")
    lines += [
        f"Beginn: {clock(began)}",
        f"Betroffen: {_names(parts)}",
        f"Letzte erfolgreiche Erfassung: {clock(item.get('last_good_at'))}",
        f"Ursache: {_cause(root)}",
        "Wiederherstellung: "
        + ("nicht automatisch" if root.get("code") in MANUAL else "läuft automatisch"),
        "Handlungsbedarf: " + ("ja, bitte prüfen" if manual else "derzeit keiner"),
    ]
    return "\n".join(lines)


def daily(facts: Mapping[str, Any], now: datetime) -> str:
    """The optional daily report (off by default)."""
    return "\n".join(
        (
            f"RH AGENTS – TAGESBERICHT {now.astimezone(BERLIN):%d.%m.%Y}",
            "",
            f"Zustand: {facts.get('overall', 'unbekannt')}",
            f"Neue Trades (24 h): {facts.get('trades_day', 'unbekannt')}",
            f"Neue Wallets (24 h): {facts.get('wallets_day', 'unbekannt')}",
            f"Credits heute reserviert: {facts.get('credits_day', 'unbekannt')}",
            f"Störungen (24 h): {facts.get('incidents_day', 0)}",
        )
    )


__all__ = ["BEGIN", "clock", "daily", "duration", "text", "timedelta"]
