"""Services, budget and backup in one answer. Only states that are written down.

A running process is no proof of a working capture: every service is judged by its
heartbeat and by the age of what it last stored. A planned budget pause is a state
of its own and never a fault.
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from sqlalchemy import func, select

from src.solana.hub.parts import PART_SECONDS, Sessions, away, given, iso, part, ready, together
from src.solana.markets import sql as m
from src.solana.markets import views as market_views
from src.solana.signals import rules as signal_rules
from src.solana.signals import service as signal_service
from src.solana.signals import sql as s
from src.solana.signals import views as signal_views
from src.solana.wallets import sql as t
from src.solana.wallets.monitor.run import OPERATION, default_root, monitor_directory
from src.solana.wallets.operationviews import operation_status
from src.solana.wallets.quality import views as quality_views

BACKUP_ENV: Final = "SOLANA_BACKUP_DIR"
SHA: Final = re.compile(r"[0-9a-f]{40}")
STATES: Final = {
    "HEALTHY": "Arbeitet",
    "WAITING_FOR_BUDGET": "Planmäßige Budgetpause",
    "DEGRADED": "Eingeschränkt",
    "STALE": "Veraltet",
    "DOWN": "Ausgefallen",
    "WAITING_FOR_DATA": "Wartet auf Daten",
    "NOT_ACTIVATED": "Nicht freigegeben",
    "UNKNOWN": "Unbekannt",
}
# The monitor's words for the same conditions. One it adds later is unknown, not fine.
MONITOR: Final = {
    "HEALTHY": "HEALTHY", "WAITING_FOR_BUDGET": "WAITING_FOR_BUDGET",
    "WAITING_FOR_DATA": "WAITING_FOR_DATA", "RECOVERING": "DEGRADED", "DEGRADED": "DEGRADED",
    "STALE": "STALE", "STOPPED": "DOWN", "ERROR": "DOWN", "DISABLED": "NOT_ACTIVATED",
}  # fmt: skip


def service(
    key: str, name: str, state: str, text: str, *, module: str, now: datetime,
    success: str | None = None, heartbeat: str | None = None, backlog: int | None = None,
    version: str | None = None, reason: str | None = None, resume_at: str | None = None,
    seconds: float | None = None,
) -> dict[str, Any]:  # fmt: skip
    age = None if success is None else (now - datetime.fromisoformat(success)).total_seconds()
    return {
        "key": key, "name": name, "module": module, "state": state,
        "state_name": STATES.get(state, state), "text": text, "last_success_at": success,
        "age_seconds": None if age is None else round(age), "heartbeat_at": heartbeat,
        "backlog": backlog, "version": version, "reason": reason, "resume_at": resume_at,
        "run_seconds": seconds,
    }  # fmt: skip


MODULES: Final = {
    "controller": "Wallet", "wallet_db": "Datenbank", "budget_db": "Datenbank",
    "discovery": "Markt", "launches": "Markt", "trades": "Markt", "persistence": "Datenbank",
    "enrichment": "Wallet", "analytics": "Wallet", "research": "Strategie", "exits": "Strategie",
    "security": "Markt", "observation": "Markt", "pumpswap": "Markt", "budget": "Budget",
    "validation": "Strategie", "disk": "System", "alerts": "System",
}  # fmt: skip


async def _wallet_services(source: Sessions, now: datetime) -> list[dict[str, Any]]:
    directory = monitor_directory(default_root(), OPERATION)
    seen = await asyncio.to_thread(quality_views.system, directory, now=now)
    e = t.enrichment_state.c
    async with source() as session:
        row = (
            await session.execute(
                select(e.detail, e.heartbeat_at).order_by(e.updated_at.desc()).limit(1)
            )
        ).first()
        ei = t.enrichment_items.c
        open_ = await session.scalar(
            select(func.count())
            .select_from(t.enrichment_items)
            .where(ei.state.in_(("PENDING", "LISTED", "DEFERRED")))
        )
    detail = dict(row.detail or {}) if row is not None else {}
    beat = None if row is None else iso(row.heartbeat_at)
    code = detail.get("code_sha")
    if not seen["available"]:
        return [
            service("monitor", "Überwachung", "UNKNOWN", str(seen["reason"]), module="System",
                    now=now, reason="MONITOR_NOT_RUNNING")
        ]  # fmt: skip
    resume = detail.get("resume_at")
    out = [
        service(
            "monitor", "Überwachung", "STALE" if seen["stale"] else "HEALTHY",
            "Seit über 5 Minuten kein Durchlauf" if seen["stale"] else "Prüft jede Minute",
            module="System", now=now, success=seen["at"],
        )
    ]  # fmt: skip
    for p in seen["parts"]:
        waiting = p["state"] == "WAITING_FOR_BUDGET"
        out.append(
            service(
                p["key"], p["name"],
                "UNKNOWN" if seen["stale"] else MONITOR.get(p["state"], "UNKNOWN"),
                p["text"],
                module=MODULES.get(p["key"], "System"), now=now, success=p.get("last_success"),
                heartbeat=beat if p["key"] in ("controller", "discovery", "enrichment") else None,
                backlog=open_ if p["key"] == "enrichment" else None,
                version=code if p["key"] == "controller" else None,
                reason="Tages- oder Stundenanteil verbraucht" if waiting else p.get("code"),
                resume_at=None if not waiting or p["key"] != "enrichment" or resume is None
                else iso(datetime.fromisoformat(str(resume))),
            )
        )  # fmt: skip
    return out


async def _market_service(source: Sessions, now: datetime) -> list[dict[str, Any]]:
    async with source() as session:
        missing = await market_views.ready(session)
        if missing is not None:
            return [
                service("markets", "Marktbewertung", "NOT_ACTIVATED", "Ohne Marktbestand",
                        module="Markt", now=now, reason=missing["reason"])
            ]  # fmt: skip
        found = await market_views._service(session, now)
        r = m.runs.c
        ok = await session.scalar(select(func.max(r.finished_at)).where(r.state == "COMPLETED"))
        took = await session.scalar(select(r.seconds).order_by(r.started_at.desc()).limit(1))
    failed = found["last_run_state"] in ("FAILED", "RUN_FAILED") or bool(found["last_run_failed"])
    state = (
        "NOT_ACTIVATED" if found["state"] == "NOT_ACTIVATED"
        else "DOWN" if found["state"] == "NO_HEARTBEAT"
        else "STALE" if found["stale"]
        else "DEGRADED" if failed or found["last_error"] or found["state"] != "RUNNING"
        else "HEALTHY"
    )  # fmt: skip
    return [
        service(
            "markets", "Marktbewertung", state, found["text"], module="Markt", now=now,
            success=iso(ok), heartbeat=found["heartbeat_at"], backlog=found["remaining"],
            reason=found["last_error"] or (found["last_run_state"] if failed else None),
            seconds=took,
        )
    ]  # fmt: skip


async def _signal_service(store: Sessions, now: datetime) -> list[dict[str, Any]]:
    found = await signal_views.Views(store).overview(now)
    async with store() as session:
        r = s.runs.c
        ok = await session.scalar(select(func.max(r.finished_at)).where(r.state == "COMPLETED"))
    own, last = found["service"], found["last_run"] or {}
    state = {
        "RUNNING": "HEALTHY", "RECOVERING": "DEGRADED", "NOT_RESPONDING": "DOWN",
        "NOT_ACTIVATED": "NOT_ACTIVATED",
    }.get(own["state"], "DEGRADED")  # fmt: skip
    if state == "HEALTHY" and (last.get("state") != "COMPLETED" or last.get("failed")):
        state = "DEGRADED"
    return [
        service(
            "signals", "Signalauswertung", state, own["name"], module="Signale", now=now,
            success=iso(ok), heartbeat=own["heartbeat_at"], backlog=found["markets_waiting"],
            reason=own["last_error"], seconds=last.get("seconds"),
        )
    ]  # fmt: skip


async def services(
    source: Sessions | None, store: Sessions | None, *, now: datetime
) -> dict[str, Any]:
    async def wallet() -> dict[str, Any]:
        return {"items": await _wallet_services(given(source), now)}

    async def market() -> dict[str, Any]:
        return {"items": await _market_service(given(source), now)}

    async def signal() -> dict[str, Any]:
        return {"items": await _signal_service(await ready(store), now)}

    found = await together(wallets=wallet(), markets=market(), signals=signal())
    items = [x for p in found.values() for x in p.get("items", [])]
    items.append(
        service("api", "Schnittstelle", "HEALTHY", "Beantwortet diese Abfrage", module="System",
                now=now, success=iso(now), version=own_version())
    )  # fmt: skip
    versions = sorted({x["version"] for x in items if x["version"]})
    return {
        "items": items, "names": STATES,
        "missing": {k: p["reason"] for k, p in found.items() if not p["available"]},
        "versions": {
            "known": versions, "differ": len(versions) > 1,
            "silent": [x["name"] for x in items if x["key"] in ("markets", "signals")],
            "signal_rules": signal_rules.VERSION,
        },
        "heartbeat_stale_seconds": int(signal_service.HEARTBEAT_STALE.total_seconds()),
    }  # fmt: skip


@lru_cache(maxsize=1)
def own_version(start: Path = Path(__file__)) -> str | None:
    """The commit this checkout stands at, read from git's own files without starting a
    program. Unknown is said, not guessed."""
    try:
        marker = next(p / ".git" for p in start.resolve().parents if (p / ".git").exists())
        own = marker
        if marker.is_file():  # a worktree names its directory
            own = (marker.parent / marker.read_text().split("gitdir:", 1)[1].strip()).resolve()
        head = (own / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head if SHA.fullmatch(head) else None
        ref = head.split(":", 1)[1].strip()
        common = own / "commondir"
        shared = (own / common.read_text().strip()).resolve() if common.exists() else own
        for place in (own, shared):
            if (place / ref).is_file():
                found = (place / ref).read_text().strip()
                return found if SHA.fullmatch(found) else None
        for line in (shared / "packed-refs").read_text().splitlines():
            sha, _, name = line.partition(" ")
            if name == ref and SHA.fullmatch(sha):
                return sha
    except (OSError, StopIteration, IndexError, UnicodeDecodeError):
        return None
    return None


def figure(value: Any) -> float | None:
    """A credit figure as a number; the stored views give some of them as text."""
    try:
        return None if value is None else round(float(value), 1)
    except (TypeError, ValueError):
        return None


def moment(value: Any) -> str | None:
    """A stored moment as ISO 8601, whichever way the status wrote it down."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).isoformat()
    except ValueError:
        return None


async def budget(source: Sessions | None, *, now: datetime) -> dict[str, Any]:
    """Credits by what is known about them: reserved, modelled, and measured only if a
    provider's figure is there."""

    async def spent() -> dict[str, Any]:
        found = await quality_views.costs(given(source), now=now)
        operation = await operation_status(given(source), now=lambda: now)
        controller = operation.get("controller") or {}
        limits = found.get("limits") or {}
        today = found.get("today") or {}
        discovery = operation.get("discovery_budget") or {}
        own = controller.get("budget") or {}
        permanent = (operation.get("operation") or {}).get("budget") or {}
        month = own.get("used_this_month")
        # The ledger is copied with the hourly cost model: before the first copy of a new
        # day its credits are not known, which is not zero.
        at = moment(found.get("computed_at"))
        current = at is not None and datetime.fromisoformat(at).astimezone(UTC).date() == now.date()
        today = today if current else {}
        reserved = today.get("reserved")
        return {
            "day": now.date().isoformat(), "resets_at": "00:00 UTC",
            "limits": limits,
            "today": {
                "reserved": reserved, "modelled": figure(today.get("expected")),
                "requests": today.get("requests"),
                "free": None if reserved is None or not limits.get("day")
                else max(0, limits["day"] - reserved),
                "billed": permanent.get("billed_today"),
            },
            "month": {"reserved_enrichment": month, "limit": limits.get("month")},
            "consumers": [
                {
                    "key": "discovery", "name": "Discovery", "limit": limits.get("discovery"),
                    "reserved": discovery.get("reserved_today"),
                    "modelled": figure(discovery.get("estimated_today")), "measured": None,
                },
                {
                    "key": "enrichment", "name": "Wallet-Anreicherung",
                    "limit": limits.get("enrichment"),
                    "reserved": permanent.get("enrichment_reserved_today"),
                    "modelled": None, "measured": permanent.get("billed_today"),
                },
                {
                    "key": "local", "name": "Lokale Auswertungen", "limit": None, "reserved": 0,
                    "modelled": 0, "measured": 0,
                },
            ],
            "enrichment": {
                "available": own.get("available"), "binding": own.get("binding"),
                "resume_at": moment(controller.get("resume_at")),
                "state": controller.get("state"),
                "reason": controller.get("reason"),
            },
            "areas": found.get("areas") or [],
            "computed_at": found.get("computed_at"),
            "billing": controller.get("billing"),
            "calibration": ((found.get("calibration") or {}).get("in_force") or {}).get("version"),
            "basis": "Reserviert: im Budgetbuch gebucht. Modelliert: aus dem Kostenmodell "
                     "geschätzt. Gemessen: nur, wenn der Anbieter einen Wert nannte.",
        }  # fmt: skip

    return await part(spent())


async def backup(now: datetime) -> dict[str, Any]:
    directory = os.environ.get(BACKUP_ENV, "").strip()
    if not directory:
        return away("NOT_CONFIGURED")
    from src.solana.backup import status as backup_status

    try:
        found: dict[str, Any] = await asyncio.wait_for(
            asyncio.to_thread(backup_status.read_status, Path(directory), now), PART_SECONDS
        )
    except TimeoutError:  # a disk that does not answer
        return away("TOO_SLOW")
    return found
