"""What the stored data weighs: catalog figures, free disk space and a local measuring file.

Everything here reads. The database is asked for its own statistics and for counts
over indexed recent hours, never for the rows of a large table; what the role may not
see is UNKNOWN with its reason. A measurement can be kept in one append-only file
outside the database and outside any Git checkout. It holds sizes and counts: no
address, no market, no connection data.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import Integer, cast, func, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.markets import rules, store
from src.solana.markets import sql as m
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

FORMAT: Final = "mi-storage/1"
FILE_ENV: Final = "SOLANA_MARKET_STORAGE_FILE"
GB: Final = 1_000_000_000  # decimal, as disks are sold; `df -h` prints 1024-based units
MB: Final = 1_000_000
MEASURED: Final = "MEASURED"
ESTIMATED: Final = "ESTIMATED"
SIMULATED: Final = "SIMULATED"
UNKNOWN: Final = "UNKNOWN"

HISTORY: Final = m.score_history.name
MAX_FILE_BYTES: Final = 64 * MB  # one measurement is about 6 kB: years of hourly ones
RATE_HOURS: Final = 48  # how far back rows are counted by hour
REGULAR_RUNS: Final = 45  # service passes that make an hour a regular one (57 is usual)
LOOK_AGAIN: Final = timedelta(hours=26)  # `evaluate.next_evaluation`: then hourly …
LOOK_UNTIL: Final = timedelta(days=8)  # … until the last look is this old

LEVELS: Final = ("NORMAL", "WARNING", "CRITICAL", "EMERGENCY")
LEVEL_TEXT: Final[dict[str, str]] = {
    "NORMAL": "Ausreichend freier Speicher",
    "WARNING": "Speicher wird knapp",
    "CRITICAL": "Speicher ist knapp",
    "EMERGENCY": "Speicher ist fast erschöpft",
    UNKNOWN: "Nicht bestimmbar",
}


class StorageRefused(ValueError):
    """The measuring file or a limit cannot be used as asked."""


@dataclass(frozen=True)
class Limits:
    """From when a level applies: free bytes below, or proven days left below."""

    free_gb: tuple[float, float, float] = (50.0, 25.0, 10.0)
    days: tuple[float, float, float] = (90.0, 30.0, 7.0)

    def __post_init__(self) -> None:
        for name, values in (("FREE", self.free_gb), ("DAYS", self.days)):
            if len(values) != 3 or not values[0] > values[1] > values[2] > 0:
                raise StorageRefused(f"LIMITS_{name}: three falling values above zero")

    def as_dict(self) -> dict[str, Any]:
        return {
            level: {"free_gb": self.free_gb[i], "days": self.days[i]}
            for i, level in enumerate(LEVELS[1:])
        }


def level(free: int | None, days: float | None, limits: Limits) -> dict[str, Any]:
    """Information only: nothing in this code acts on a level. `days` rests on the growth of
    a whole measured day (`forecast.days_left`); the model's scenarios never raise a level."""
    if free is None:
        return {"level": UNKNOWN, "text": LEVEL_TEXT[UNKNOWN], "reason": "FREE_SPACE_UNKNOWN"}
    found, reason = "NORMAL", "ABOVE_ALL_LIMITS"
    for index, name in enumerate(LEVELS[1:]):
        if free < limits.free_gb[index] * GB:
            found, reason = name, "FREE_SPACE"
        elif days is not None and days < limits.days[index]:
            found, reason = name, "DAYS_LEFT"
    return {"level": found, "text": LEVEL_TEXT[found], "reason": reason}


# --------------------------------------------------------------------------------- disk


def disk_path(url: str | URL | None) -> Path | None:
    """A local server's socket directory lies on the machine whose disk it fills. It says
    nothing certain about the volume of the data directory, so an operator can name one."""
    try:
        parsed = make_url(url or "")
    except ArgumentError:
        return None
    if parsed.drivername.startswith("sqlite") and parsed.database:
        return Path(parsed.database).parent
    host = parsed.query.get("host") or parsed.host
    if isinstance(host, str) and host.startswith("/"):
        path = Path(host)
        return path if path.is_dir() else None
    return None


def disk(path: Path | None, basis: str = "OPERATOR") -> dict[str, Any]:
    if path is None:
        return {"status": UNKNOWN, "reason": "NO_LOCAL_PATH", "total": None, "free": None}
    try:
        found = shutil.disk_usage(path)
    except OSError as error:
        reason = type(error).__name__
        return {"status": UNKNOWN, "reason": reason, "total": None, "free": None}
    if found.total <= 0:
        return {"status": UNKNOWN, "reason": "NO_SIZE", "total": None, "free": None}
    return {
        "status": MEASURED,
        "basis": basis,
        "total": found.total,
        "free": found.free,
        "used": found.total - found.free,
        "free_share": round(found.free / found.total, 4),
    }


# ----------------------------------------------------------------------------- database


@dataclass
class _Reader:
    """Statements that may be refused, each in a savepoint: one refusal costs one figure."""

    session: AsyncSession
    refused: dict[str, str] = field(default_factory=dict)

    async def rows(self, name: str, statement: str, **values: Any) -> list[Any] | None:
        try:
            async with self.session.begin_nested():
                return list((await self.session.execute(text(statement), values)).all())
        except DBAPIError as error:
            self.refused[name] = str(getattr(error.orig, "sqlstate", None) or "FAILED")
            return None

    async def value(self, name: str, statement: str, **values: Any) -> Any:
        found = await self.rows(name, statement, **values)
        return found[0][0] if found else None


_TABLES: Final = """
SELECT c.relname AS name, c.reltuples::bigint AS planned, s.n_live_tup AS live,
       s.n_dead_tup AS dead, pg_relation_size(c.oid) AS heap, pg_indexes_size(c.oid) AS indexes,
       coalesce(pg_total_relation_size(nullif(c.reltoastrelid, 0)), 0) AS toast,
       pg_total_relation_size(c.oid) AS total, s.n_tup_ins AS inserted, s.n_tup_upd AS updated,
       s.n_tup_hot_upd AS updated_in_place, s.n_tup_del AS deleted,
       greatest(s.last_autovacuum, s.last_vacuum) AS vacuumed
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE n.nspname = :schema AND c.relkind = 'r' ORDER BY total DESC, name
"""
_INDEXES: Final = """
SELECT i.indexrelname AS name, i.relname AS "table", pg_relation_size(i.indexrelid) AS bytes,
       i.idx_scan AS scans
FROM pg_stat_user_indexes i WHERE i.schemaname = :schema ORDER BY bytes DESC, name
"""
_SCHEMAS: Final = """
SELECT n.nspname AS name, sum(pg_total_relation_size(c.oid))::bigint AS bytes
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'
GROUP BY 1 ORDER BY 2 DESC
"""


def schema_of(session: AsyncSession) -> str | None:
    options = session.get_bind().get_execution_options()
    target = (options.get("schema_translate_map") or {}).get(m.SCHEMA, m.SCHEMA)
    return None if target is None else str(target)


def _identity(*parts: Any) -> str:
    """Tells two databases apart in one file without naming either."""
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


async def database(session: AsyncSession) -> dict[str, Any]:
    if session.get_bind().dialect.name != "postgresql":
        return await _light(session)
    reader = _Reader(session)
    schema = schema_of(session)
    name = await reader.value("name", "SELECT current_database()")
    system = await reader.value("system", "SELECT system_identifier FROM pg_control_system()")
    tables = await reader.rows("tables", _TABLES, schema=schema)
    indexes = await reader.rows("indexes", _INDEXES, schema=schema)
    schemas = await reader.rows("schemas", _SCHEMAS)
    others = await reader.rows(
        "others",
        "SELECT CASE WHEN has_database_privilege(datname, 'CONNECT') "
        "THEN pg_database_size(datname) END AS bytes FROM pg_database "
        "WHERE datname <> current_database() AND NOT datistemplate",
    )
    found: dict[str, Any] = {
        "database": _identity(system, name),
        "engine": "postgresql",
        "database_bytes": await reader.value(
            "database", "SELECT pg_database_size(current_database())"
        ),
        "other_databases": None
        if others is None
        else {
            "count": len(others),
            "bytes": sum(int(r.bytes) for r in others if r.bytes is not None),
            "not_permitted": sum(1 for r in others if r.bytes is None),
        },
        "schemas": None if schemas is None else {r.name: int(r.bytes) for r in schemas},
        "schema": schema,
        "tables": None if tables is None else {r.name: _table(r) for r in tables},
        "indexes": None
        if indexes is None
        else {r.name: {"table": r.table, "bytes": int(r.bytes), "scans": r.scans} for r in indexes},
        # A position in the log, not its size: old segments are reused.
        "wal_position": await reader.value(
            "wal_position", "SELECT (pg_current_wal_lsn() - '0/0'::pg_lsn)::bigint"
        ),
        "wal_bytes": await reader.value(
            "wal_bytes", "SELECT sum(size)::bigint FROM pg_ls_waldir()"
        ),
        "temporary_bytes": await reader.value(
            "temporary_bytes",
            "SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()",
        ),
        "statistics_since": await reader.value(
            "statistics_since",
            "SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()",
        ),
        "refused": reader.refused,
    }
    found["schema_bytes"] = (
        None if tables is None else sum(int(v["total"]) for v in found["tables"].values())
    )
    return found


def _table(r: Any) -> dict[str, Any]:
    planned = None if r.planned is None or r.planned < 0 else int(r.planned)
    live = None if r.live is None else int(r.live)
    # Counters start at zero after a restore or a crash; the planner's figure then knows more.
    rows = max((v for v in (planned, live) if v is not None), default=None)
    if planned is None and not live and int(r.heap) > 0:
        rows = None  # data, but never counted: unknown, not zero
    return {
        "rows": rows,
        "rows_basis": UNKNOWN if rows is None else ESTIMATED,
        "dead": r.dead,
        "heap": int(r.heap),
        "indexes": int(r.indexes),
        "toast": int(r.toast),
        "total": int(r.total),
        "inserted": r.inserted,
        "updated": r.updated,
        "updated_in_place": r.updated_in_place,
        "deleted": r.deleted,
        "vacuumed_at": None if r.vacuumed is None else r.vacuumed.isoformat(),
    }


async def evaluated_tokens(session: AsyncSession) -> int | None:
    """Tokens with an evaluation, from the last pass's own totals: no count over the table."""
    summary = await store.get_state(session, "summary")
    found = summary.get("compared") if isinstance(summary, dict) else None
    return found if isinstance(found, int) else None


async def _light(session: AsyncSession) -> dict[str, Any]:
    """The light suite's SQLite: one file, no size per table."""
    pages = (await session.execute(text("PRAGMA page_count"))).scalar_one()
    width = (await session.execute(text("PRAGMA page_size"))).scalar_one()
    tables = {}
    for table in m.V1_TABLES:
        rows = (await session.execute(select(func.count()).select_from(table))).scalar_one()
        tables[table.name] = {
            "rows": int(rows),
            "rows_basis": MEASURED,
            **dict.fromkeys(("dead", "heap", "indexes", "toast", "total")),
            **dict.fromkeys(("inserted", "updated", "updated_in_place", "deleted", "vacuumed_at")),
        }
    return {
        "database": _identity("sqlite", session.get_bind().engine.url.database),
        "engine": "sqlite",
        "database_bytes": int(pages) * int(width),
        "other_databases": None,
        "schemas": None,
        "schema": None,
        "tables": tables,
        "indexes": None,
        "wal_position": None,
        "wal_bytes": None,
        "temporary_bytes": None,
        "statistics_since": None,
        "schema_bytes": None,
        "refused": {},
    }


# -------------------------------------------------------------------------------- rates

COUNTED: Final[dict[str, tuple[Any, str]]] = {  # tables that say on an index when a row came
    m.score_history.name: (m.score_history, "as_of"),
    m.decisions.name: (m.decisions, "as_of"),
    m.markets.name: (m.markets, "first_seen_at"),
}


def _hour(session: AsyncSession, column: Any) -> Any:
    if session.get_bind().dialect.name == "postgresql":
        return func.floor(func.extract("epoch", column) / 3_600)
    return cast(func.strftime("%s", column), Integer) // 3_600


def no_rates(now: datetime) -> dict[str, Any]:
    hour = int(now.timestamp() // 3_600)
    return {"hour": hour, "regular": [], "tables": {}, "evaluated": {}, "seen": {},
            "market_hours_24h": None}  # fmt: skip


async def rates(session: AsyncSession, now: datetime) -> dict[str, Any]:
    """Rows by hour of the last two days, and which of these hours were regular operation.

    The first pass after a start works off a backlog, and an hour in which the service
    started or stood still says nothing about a day. Only whole hours with a usual
    number of service passes count, so neither gets into a rate.
    """
    whole = int(now.timestamp() // 3_600)
    since = now - timedelta(hours=RATE_HOURS)
    tables: dict[str, dict[int, int]] = {}
    for name, (table, column) in COUNTED.items():
        hour = _hour(session, table.c[column])
        tables[name] = {
            int(h): int(n)
            for h, n in (
                await session.execute(
                    select(hour, func.count()).where(table.c[column] >= since).group_by(hour)
                )
            ).tuples()
        }
    hour = _hour(session, m.runs.c.started_at)
    passes = {
        int(h): (int(n), int(e or 0))
        for h, n, e in (
            await session.execute(
                select(hour, func.count(), func.sum(m.runs.c.evaluated))
                .where(m.runs.c.trigger == "SERVICE", m.runs.c.started_at >= since)
                .group_by(hour)
            )
        ).tuples()
    }
    full = {h for h, (n, _) in passes.items() if n >= REGULAR_RUNS and h < whole}
    # A start early in an hour still leaves enough passes: its backlog shows only in the
    # hour before, which was not a full one.
    regular = sorted(h for h in full if h - 1 in full)
    hour = _hour(session, m.markets.c.seen_end)
    seen = {
        int(h): int(n)
        for h, n in (
            await session.execute(
                select(hour, func.count())
                .where(m.markets.c.seen_end >= now - LOOK_UNTIL - timedelta(days=2))
                .group_by(hour)
            )
        ).tuples()
    }
    watched = await session.execute(
        select(t.market_watches.c.subscribed_at, t.market_watches.c.ended_at).where(
            t.market_watches.c.chain == rules.CHAIN,
            t.market_watches.c.recorded_at >= now - timedelta(days=1),
        )
    )
    seconds = sum((utc(r.ended_at) - utc(r.subscribed_at)).total_seconds() for r in watched)
    return {
        "hour": whole,
        "regular": regular,
        "tables": tables,
        "evaluated": {h: e for h, (_, e) in passes.items()},
        "seen": seen,
        "market_hours_24h": round(seconds / 3_600, 2),
    }


# --------------------------------------------------------------------- the measuring file


def measurement(
    facts: Mapping[str, Any], disk_facts: Mapping[str, Any], now: datetime
) -> dict[str, Any]:
    """One line of the file. Names of our own tables, sizes and counters; nothing else."""
    keep = ("rows", "dead", "heap", "indexes", "toast", "total", "inserted", "updated", "deleted")
    return {
        "format": FORMAT,
        "kind": "MEASUREMENT",
        "at": now.isoformat(),
        "database": facts["database"],
        "disk": {k: disk_facts.get(k) for k in ("status", "total", "free")},
        "database_bytes": facts["database_bytes"],
        # A sum that leaves out what the role may not see would pass for the whole.
        "other_bytes": None
        if not facts["other_databases"] or facts["other_databases"]["not_permitted"]
        else facts["other_databases"]["bytes"],
        "schemas": facts["schemas"],
        "schema_bytes": facts["schema_bytes"],
        "tables": None
        if facts["tables"] is None
        else {n: {k: v[k] for k in keep} for n, v in facts["tables"].items()},
        "wal_position": facts["wal_position"],
    }


def check_file(path: Path) -> Path:
    """An absolute path outside every Git checkout, and no link."""
    if not path.is_absolute():
        raise StorageRefused("FILE_NOT_ABSOLUTE")
    if path.is_symlink():
        raise StorageRefused("FILE_IS_A_LINK")
    if path.exists() and not stat.S_ISREG(path.stat().st_mode):
        raise StorageRefused("FILE_NOT_REGULAR")
    if not path.parent.is_dir():
        raise StorageRefused("DIRECTORY_MISSING")
    if any((parent / ".git").exists() for parent in path.resolve().parents):
        raise StorageRefused("FILE_INSIDE_A_GIT_CHECKOUT")
    return path


def _ours(start: bytes) -> bool:
    """A mistyped path must not put a line into somebody else's file."""
    for part in start.splitlines():
        try:
            line = json.loads(part)
        except ValueError:
            continue
        if isinstance(line, dict) and line.get("format") == FORMAT:
            return True
    return False


def append(path: Path, line: Mapping[str, Any]) -> None:
    """Adds one line in one write; earlier lines are never touched, not even broken ones."""
    check_file(path)
    body = json.dumps(line, sort_keys=True, separators=(",", ":"), default=str).encode() + b"\n"
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
    handle = os.open(path, flags, 0o600)
    try:
        size = os.fstat(handle).st_size
        if size + len(body) > MAX_FILE_BYTES:
            raise StorageRefused("FILE_FULL")
        if size and not _ours(os.pread(handle, 64_000, 0)):
            raise StorageRefused("NOT_A_MEASURING_FILE")
        if size and os.pread(handle, 1, size - 1) != b"\n":
            body = b"\n" + body  # an interrupted write before this one keeps its own line
        if os.write(handle, body) != len(body):  # a full disk: the reader skips the rest
            raise StorageRefused("WRITE_INCOMPLETE")
        os.fsync(handle)
    finally:
        os.close(handle)


@dataclass
class Log:
    """What a measuring file holds for one database."""

    status: str
    points: list[dict[str, Any]] = field(default_factory=list)
    simulation: dict[str, Any] | None = None
    skipped: int = 0
    foreign: int = 0


def _usable(line: Any) -> bool:
    if not isinstance(line, dict) or line.get("format") != FORMAT:
        return False
    try:
        zoned = datetime.fromisoformat(str(line["at"])).utcoffset() is not None
    except (KeyError, ValueError):
        return False
    if not zoned or not isinstance(line.get("database"), str):
        return False
    if line.get("kind") == "SIMULATION":
        return _simulated(line)
    size, disk_facts, tables = line.get("database_bytes"), line.get("disk"), line.get("tables")
    return (
        isinstance(size, int)
        and size >= 0
        and all(_number(line.get(k)) for k in ("schema_bytes", "other_bytes"))
        and (disk_facts is None or isinstance(disk_facts, dict) and _number(disk_facts.get("free")))
        and (
            tables is None
            or isinstance(tables, dict)
            and all(isinstance(v, dict) and all(map(_number, v.values())) for v in tables.values())
        )
    )


def _number(value: Any) -> bool:
    return value is None or isinstance(value, int)


def _simulated(line: Mapping[str, Any]) -> bool:
    """The parts the page reads are there; what they say was computed by `retention`."""
    items = line.get("scenarios")
    return (
        isinstance(line.get("sample"), dict)
        and isinstance(items, list)
        and all(
            isinstance(x, dict)
            and {"key", "name", "grade", "risk"} <= set(x)
            and all(
                isinstance(y.get("sizes"), dict) and isinstance(y["sizes"].get("horizons"), dict)
                for y in (x, *(x.get("periods") or ()))
                if isinstance(y, dict)
            )
            for x in items
        )
    )


def read(path: Path | None, database_id: str | None, now: datetime) -> Log:
    """Every readable line of this database, by time. A broken line is counted and left out;
    one from the future is broken too."""
    if path is None:
        return Log("NOT_CONFIGURED")
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return Log("FILE_TOO_LARGE")
        raw = path.read_bytes()
    except FileNotFoundError:
        return Log("NO_FILE")
    except OSError as error:
        return Log(type(error).__name__)
    found = Log("READ")
    for part in raw.splitlines():
        if not part.strip():
            continue
        try:
            line = json.loads(part)
        except ValueError:
            line = None
        if not _usable(line) or moment(line) > now + timedelta(minutes=5):
            found.skipped += 1
        elif database_id is not None and line["database"] != database_id:
            found.foreign += 1
        elif line.get("kind") == "SIMULATION":
            if found.simulation is None or moment(line) >= moment(found.simulation):
                found.simulation = line
        else:
            found.points.append(line)
    found.points.sort(key=moment)
    return found


def moment(line: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(str(line["at"]))


def largest(items: Mapping[str, Mapping[str, Any]] | None, key: str, count: int) -> Sequence[Any]:
    ranked = sorted((items or {}).items(), key=lambda i: -(i[1][key] or 0))
    return [{"name": name, **value} for name, value in ranked[:count]]
