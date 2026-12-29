"""The storage commands of `marketctl`. They read the database and change nothing in it.

    storage              what the data takes now, free space and its level
    storage-measure      the same as one line of an append-only file (`--file`)
    storage-forecast     growth and how long the disk lasts
    retention-simulate   what other ways of keeping the history would save

Every connection is opened read-only at the server, with short limits for statements
and locks. Without `--json` the answer is for reading.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from src.solana.markets import forecast, persistence, retention, storage
from src.solana.markets.storage import GB, MB, UNKNOWN, StorageRefused
from src.solana.wallets.persistence import assert_wallet_database, read_only, wallet_url

COMMANDS: Final = ("storage", "storage-measure", "storage-forecast", "retention-simulate")
STATEMENT_TIMEOUT_MS: Final = 10_000
LOCK_TIMEOUT_MS: Final = 500


def add_commands(commands: Any) -> None:
    for name in COMMANDS:
        found = commands.add_parser(name)
        found.add_argument("--json", action="store_true", help="machine-readable")
        found.add_argument(
            "--file",
            type=Path,
            required=name == "storage-measure",
            help="the append-only measuring file, outside any Git checkout",
        )
        found.add_argument("--disk-path", type=Path, help="a path on the database's volume")
        found.add_argument("--free-gb", default="50,25,10", help="warning, critical, emergency")
        found.add_argument("--days", default="90,30,7", help="warning, critical, emergency")
        if name == "retention-simulate":
            found.add_argument("--rows", type=int, default=retention.SAMPLE_ROWS)
            found.add_argument("--from-address", default="", help="where the sample starts")


def reading_engine(url: str) -> AsyncEngine:
    extra: dict[str, Any] = {}
    if make_url(url).drivername == "postgresql+asyncpg":
        extra["connect_args"] = {
            "timeout": 10,
            "server_settings": {
                "application_name": "market-storage",
                "default_transaction_read_only": "on",
                "statement_timeout": str(STATEMENT_TIMEOUT_MS),
                "lock_timeout": str(LOCK_TIMEOUT_MS),
            },
        }
    engine = create_async_engine(url, pool_size=1, max_overflow=0, **extra)
    read_only(engine)
    return engine


def _three(text: str, name: str) -> tuple[float, float, float]:
    try:
        first, second, third = (float(v) for v in text.split(","))
    except ValueError:
        raise StorageRefused(f"{name}: three numbers, as in 50,25,10") from None
    return first, second, third


@dataclass(frozen=True)
class Found:
    facts: dict[str, Any]
    disk: dict[str, Any]
    log: storage.Log
    limits: storage.Limits
    rates: dict[str, Any]


@contextlib.asynccontextmanager
async def _opened(url: str) -> AsyncIterator[Any]:
    engine = reading_engine(url)
    try:
        async with engine.connect() as connection:
            await assert_wallet_database(connection)
            if await persistence.schema_version(connection) != len(persistence.MIGRATIONS):
                raise StorageRefused("MARKET_SCHEMA_NOT_CURRENT")
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


async def collect(
    session: Any,
    *,
    now: datetime,
    file: Path | None,
    disk_path: Path | None,
    disk_basis: str,
    limits: storage.Limits,
) -> Found:
    facts = await storage.database(session)
    facts["evaluated_tokens"] = await storage.evaluated_tokens(session)
    disk, log = await asyncio.gather(
        asyncio.to_thread(storage.disk, disk_path, disk_basis),
        asyncio.to_thread(storage.read, file, facts["database"], now),
    )
    try:
        async with session.begin_nested():
            rates = await storage.rates(session, now)
    except DBAPIError as error:  # a lock or a slow disk: no forecast, but the sizes stand
        facts["refused"]["rates"] = str(getattr(error.orig, "sqlstate", None) or "FAILED")
        rates = storage.no_rates(now)
    return Found(facts, disk, log, limits, rates)


def overview(found: Found, now: datetime) -> dict[str, Any]:
    ahead = forecast.forecast(
        found.facts, found.rates, found.disk, found.log.points, found.limits, now
    )
    left = ahead["days_left"]
    return {
        "at": now.isoformat(),
        "disk": found.disk,
        "level": storage.level(found.disk["free"], left["days"], found.limits),
        "limits": found.limits.as_dict(),
        "database": {k: v for k, v in found.facts.items() if k not in ("tables", "indexes")},
        "tables": storage.largest(found.facts["tables"], "total", 20),
        "indexes": storage.largest(found.facts["indexes"], "bytes", 20),
        "forecast": ahead,
        "file": {
            "status": found.log.status,
            "points": len(found.log.points),
            "skipped_lines": found.log.skipped,
            "other_databases": found.log.foreign,
            "last_at": found.log.points[-1]["at"] if found.log.points else None,
        },
        "simulation": found.log.simulation,
    }


async def run(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    limits = storage.Limits(_three(args.free_gb, "FREE_GB"), _three(args.days, "DAYS"))
    url, now = wallet_url(environ), datetime.now(UTC)
    if args.file is not None:
        storage.check_file(args.file)
    where, basis = (args.disk_path, "OPERATOR") if args.disk_path else (
        storage.disk_path(url), "SOCKET_DIRECTORY")  # fmt: skip
    async with _opened(url) as session:
        found = await collect(
            session, now=now, file=args.file, disk_path=where, disk_basis=basis, limits=limits
        )
        if args.command == "retention-simulate":
            sampled = await retention.sample(session, args.rows, args.from_address)
        else:
            sampled = None
    if sampled is not None:
        table = (found.facts["tables"] or {}).get(storage.HISTORY)
        result = retention.report(sampled, table, forecast.rates_of(found.rates), now)
        if args.file is not None:
            storage.append(args.file, retention.summary(result, found.facts["database"]))
        _show(result, args.json, simulation_text)
        return 0
    if args.command == "storage-measure":
        storage.append(args.file, storage.measurement(found.facts, found.disk, now))
        found = Found(
            found.facts,
            found.disk,
            storage.read(args.file, found.facts["database"], now),
            limits,
            found.rates,
        )
    text = forecast_text if args.command == "storage-forecast" else storage_text
    _show(overview(found, now), args.json, text)
    return 0


def _show(value: dict[str, Any], machine: bool, text: Any) -> None:
    if machine:
        print(json.dumps(value, indent=2, ensure_ascii=False, default=str))
    else:
        print("\n".join(text(value)))


# --------------------------------------------------------------------------------- text


def size(value: float | None) -> str:
    if value is None:
        return UNKNOWN
    if abs(value) >= GB:
        return f"{value / GB:,.2f} GB"
    return f"{value / MB:,.2f} MB"


def _count(value: float | None) -> str:
    return UNKNOWN if value is None else f"{value:,.0f}"


def storage_text(v: Mapping[str, Any]) -> list[str]:
    disk, base, ahead = v["disk"], v["database"], v["forecast"]
    lines = [
        f"Speicher, gemessen {v['at']}   (1 GB = 1.000.000.000 Bytes)",
        "",
        f"Zustand               {v['level']['level']}: {v['level']['text']}",
        f"Datenträger           {size(disk['total'])}, frei {size(disk['free'])}"
        + (f" ({disk['free_share']:.1%})" if disk["free"] is not None else f" ({disk['reason']})"),
        f"Datenbank             {size(base['database_bytes'])}",
        f"Market Intelligence   {size(base['schema_bytes'])}",
        f"Restlaufzeit          {_left(ahead['days_left'])}",
        f"Messdatei             {v['file']['status']}, {v['file']['points']} Messpunkte, "
        f"{v['file']['skipped_lines']} unlesbare Zeilen",
        "",
        f"{'Tabelle':<20}{'Zeilen':>12}{'Daten':>12}{'TOAST':>12}{'Indizes':>12}{'Gesamt':>12}",
    ]
    for t in v["tables"][:8]:
        lines.append(
            f"{t['name']:<20}{_count(t['rows']):>12}{size(t['heap']):>12}{size(t['toast']):>12}"
            f"{size(t['indexes']):>12}{size(t['total']):>12}"
        )
    if v["indexes"]:
        lines += ["", "Größte Indizes"]
        lines += [f"  {i['name']:<34}{size(i['bytes']):>12}" for i in v["indexes"][:5]]
    if base["refused"]:
        lines += ["", f"Nicht lesbar mit dieser Rolle: {', '.join(sorted(base['refused']))}"]
    return lines


def _left(found: Mapping[str, Any]) -> str:
    if found["days"] is not None:
        return (
            f"{found['days']:,.0f} Tage, bis der Datenträger voll ist "
            f"({found['status']} aus gemessenem Tageszuwachs)"
        )
    reasons = {
        "NO_DAY_MEASURED": "noch kein voller Tag gemessen",
        "NOT_GROWING": "im gemessenen Zeitraum kein Wachstum",
        "MEASUREMENT_TOO_OLD": "letzte Messung älter als 36 Stunden",
        "OTHER_DATABASES_UNKNOWN": "Wachstum der übrigen Datenbanken nicht messbar",
        "FREE_SPACE_UNKNOWN": "freier Speicher unbekannt",
    }
    return f"{UNKNOWN}: {reasons.get(str(found['reason']), 'nicht bestimmbar')}"


def _reached(day: int | None, free: int | None) -> str:
    if free is None:
        return UNKNOWN
    if day is None:
        return "nicht in 730"
    return "bereits unterschritten" if day == 0 else str(day)


def forecast_text(v: Mapping[str, Any]) -> list[str]:
    ahead = v["forecast"]
    basis, whole = ahead["basis"], ahead["daily"]
    lines = [
        f"Prognose vom {v['at']}",
        "",
        "Gemessen (Differenz zweier Messpunkte)",
    ]
    for key, w in ahead["measured"].items():
        lines.append(
            f"  {key:<5}{w['status']}"
            + (
                f"  Market Intelligence {size(w['changes']['schema_bytes'])}, "
                f"Datenbank {size(w['changes']['database_bytes'])} in {w['hours']} h"
                if "changes" in w
                else ""
            )
        )
    lines += [
        "",
        f"Je Tag, {'alle Datenbanken' if whole['complete'] else 'nur diese Datenbank'}: "
        f"{size(whole['total'])} ({whole['status']}"
        + (f", Fenster {whole['window']})" if whole["window"] else ")"),
        f"Restlaufzeit: {_left(ahead['days_left'])}",
        "",
        f"Geschätzt für Market Intelligence: {basis['status']}, Grundlage {basis['quality']}, "
        f"{basis['regular_hours']} reguläre Stunden",
        f"  stündlich neu bewertete Märkte: jetzt {_count(basis['judged_hourly_now'])}, "
        f"eingependelt {_count(basis['judged_hourly_settled'])}",
        "",
        f"{'Szenario':<10}{'je Tag jetzt':>14}{'eingependelt':>14}"
        + "".join(f"{h + ' T':>12}" for h in ("7", "30", "90", "180", "365", "730")),
    ]
    for key, s in ahead["scenarios"].items():
        lines.append(
            f"{key:<10}{size(s['per_day_now']):>14}{size(s['per_day_settled']):>14}"
            + "".join(f"{size(s['added'][h]):>12}" for h in s["added"])
        )
    rest = "mit" if ahead["scenarios"]["expected"]["includes_rest"] else "ohne"
    lines += ["", f"Tage bis zur Schwelle ({rest} Wachstum der übrigen Datenbanken)"]
    for key, s in ahead["scenarios"].items():
        lines.append(
            f"  {key:<10}"
            + ", ".join(
                f"{k.upper()} {_reached(d, v['disk']['free'])}" for k, d in s["days_until"].items()
            )
            if s["status"] != UNKNOWN
            else f"  {key:<10}{UNKNOWN}: {s['reason']}"
        )
    return lines


def simulation_text(v: Mapping[str, Any]) -> list[str]:
    s = v["sample"]
    lines = [
        f"Simulation vom {v['at']}. {v['note']}",
        f"Grundlage: {_count(s['rows'])} von {_count(s['of_rows'])} Zeilen, "
        f"{_count(s['markets'])} Märkte, {_count(s['different_results'])} verschiedene Ergebnisse, "
        f"{_count(s['signals'])} Signale ({s['status']})",
        "",
    ]
    for item in v["scenarios"]:
        lines.append(f"{item['key']}  {item['name']}  [{item['grade']}]")
        lines += [f"    {text}" for text in _sizes(item["sizes"])]
        if item["effects"]:
            e = item["effects"]
            lines.append(
                f"    auf die ganze Stichprobe angewandt: fehlende Zeilen "
                f"{_count(e['rows_missing'])}, geänderte Signallesungen "
                f"{_count(e['readings_changed'])} von {_count(e['readings_checked'])}, Signale in "
                f"anderer Marktklasse {_count(e['signals_in_another_class'])}"
            )
        for p in item.get("periods", ()):
            year = p["sizes"]["horizons"].get("365")
            lines.append(
                f"    {p['days']:>3} Tage: nach einem Jahr "
                f"{size(year['saved']) if year else UNKNOWN} weniger; betrifft heute "
                f"{_count(p['rows_touched_now'])} Zeilen"
                + ("; kürzer als die Forward-Validierung"
                   if p["shorter_than_forward_validation"] else "")
            )  # fmt: skip
        lines += [f"    Wiederherstellung: {item['recovery']}", f"    Risiko: {item['risk']}", ""]
    if v["worst_case"] and v["worst_case"]["horizons"]:
        worst = v["worst_case"]["horizons"]["365"]
        word = "weniger" if worst["saved"] >= 0 else "mehr"
        lines.append(
            f"R1, falls sich ab heute kein Ergebnis mehr wiederholt: "
            f"{abs(worst['share']):.0%} {word} als heute nach einem Jahr"
        )
    return lines


def _sizes(found: Mapping[str, Any]) -> list[str]:
    if not found["now"]:
        return [] if found["status"] == UNKNOWN else [found["status"]]
    parts = [("heute", found["now"])] + [
        (f"{h} Tage", found["horizons"][h]) for h in ("30", "365", "730") if h in found["horizons"]
    ]
    return [
        f"{when:<9}{size(p['bytes']):>12}, gespart {size(p['saved'])} ({p['share']:.0%})"
        for when, p in parts
    ]
