"""The Solana observation database: its own URL, its own versioned schema.

Solana observations never share a database with the Robinhood trading
runtime. The URL comes from `SOLANA_DISCOVERY_DATABASE_URL` only — never from
`DATABASE_URL` — and is refused unless

- it is `postgresql+asyncpg://` with a database name containing `solana`, and
- the database carries no Robinhood migration state (`public.alembic_version`).

Both checks fail closed: a URL that could point at a runtime or observe
database is not used, whatever else it says.

Schema versions are applied in order by `migrate` and recorded in
`solana_schema_version`. Version 1 is the first schema ever deployed (Stage 01
created its tables only in throwaway test schemas). A database whose version
is newer than this code knows is refused, never downgraded.

Version 4 (point-in-time trade capture and the evidence-depth collection,
`src.solana.evidence.schema_v4`) is **fresh-only**: it is applied to a
database that holds no launch and no observer run, never to one with recorded
runs. The LIVE01–LIVE03 databases therefore stay at their version for good;
the read-only cockpit reads versions 1..4.
"""

import os
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import func, inspect, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.schema import CreateSchema

from src.solana.discovery.sql import (
    SCHEMA,
    V1_TABLES,
    V2_TABLES,
    V3_TABLES,
    launches,
    metadata,
    observer_runs,
    schema_versions,
)
from src.solana.evidence import schema_v4
from src.solana.migration import Migration

DATABASE_URL_ENV: Final = "SOLANA_DISCOVERY_DATABASE_URL"
_IDENTIFIER: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class IsolationError(RuntimeError):
    """The database could be shared with the trading runtime: refused."""


class SchemaTooNew(RuntimeError):
    """The database was migrated by newer code: refused, never downgraded."""


class MigrationRefused(RuntimeError):
    """A fresh-only version would be applied to a database with observations."""


def _v1(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V1_TABLES))


def _v2(sync: Connection) -> None:
    # Additive only: new tables; no version-1 table or row is changed.
    metadata.create_all(sync, tables=list(V2_TABLES))


def _v3(sync: Connection) -> None:
    # Additive only: derived quality, bounded diagnostics and schema findings
    # live in new tables; no earlier table, column or row is changed.
    metadata.create_all(sync, tables=list(V3_TABLES))


MIGRATIONS: Final = (
    Migration(
        1,
        "Solana discovery schema: launches, events, trades, scores, outcomes, "
        "checkpoints, budget ledger, observer runs, signature finality",
        _v1,
    ),
    Migration(
        2,
        "Cost-optimised discovery: provider claims, day/month provider budgets, "
        "account snapshots (additive)",
        _v2,
    ),
    Migration(
        3,
        "Data quality: launch and outcome quality, bounded diagnostic samples, "
        "provider schema findings (additive)",
        _v3,
    ),
    schema_v4.MIGRATION,
)
# The oldest version the read-only cockpit can still show (schema v1 = LIVE01).
OLDEST_READABLE: Final = 1


def database_url(
    environ: Mapping[str, str] | None = None, *, variable: str = DATABASE_URL_ENV
) -> str:
    """The observation database URL, validated; raises IsolationError otherwise."""
    value = (environ if environ is not None else os.environ).get(variable, "").strip()
    if not value:
        raise IsolationError(f"{variable} is not set; DATABASE_URL is never used")
    try:
        url = make_url(value)
    except ArgumentError as error:
        raise IsolationError(f"{variable} is not a database URL") from error
    if url.drivername != "postgresql+asyncpg":
        raise IsolationError(f"{variable} must use postgresql+asyncpg")
    if not url.database or "solana" not in url.database:
        raise IsolationError("The observation database name must contain 'solana'")
    return value


def create_engine(url: str) -> AsyncEngine:
    return create_async_engine(url, pool_pre_ping=True, pool_size=4, max_overflow=2)


async def assert_isolated(connection: AsyncConnection) -> None:
    """Refuse a PostgreSQL database that is, or looks like, a Robinhood database."""
    if connection.dialect.name != "postgresql":
        return  # the light test suite's in-memory SQLite is private by construction
    name = (await connection.execute(text("SELECT current_database()"))).scalar_one()
    if "solana" not in name:
        raise IsolationError(f"Database {name!r} is not a Solana observation database")
    robinhood = (
        await connection.execute(text("SELECT to_regclass('public.alembic_version')"))
    ).scalar_one()
    if robinhood is not None:
        raise IsolationError(f"Database {name!r} carries Robinhood migration state")


def _target(sync: Connection) -> str | None:
    translate = sync.get_execution_options().get("schema_translate_map") or {}
    target = translate.get(SCHEMA, SCHEMA)
    if target is not None and (not isinstance(target, str) or not _IDENTIFIER.fullmatch(target)):
        raise ValueError("Schema name must be a plain lowercase identifier")
    return target


async def schema_version(connection: AsyncConnection) -> int | None:
    """The applied schema version, or None for a database never migrated."""

    def read(sync: Connection) -> int | None:
        if not inspect(sync).has_table(schema_versions.name, schema=_target(sync)):
            return None
        value = sync.execute(select(func.max(schema_versions.c.version))).scalar()
        return int(value) if value is not None else None

    return await connection.run_sync(read)


async def holds_observations(connection: AsyncConnection) -> bool:
    """Whether the database already holds a launch or an observer run."""

    def read(sync: Connection) -> bool:
        target = _target(sync)
        inspector = inspect(sync)
        for table in (launches, observer_runs):
            if (
                inspector.has_table(table.name, schema=target)
                and sync.execute(select(func.count()).select_from(table)).scalar_one()
            ):
                return True
        return False

    return await connection.run_sync(read)


async def migrate(
    connection: AsyncConnection,
    migrations: tuple[Migration, ...] = MIGRATIONS,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    before: Callable[[AsyncConnection], Awaitable[None]] = assert_isolated,
) -> int:
    """Apply every pending version in order; return the version reached."""
    if [item.version for item in migrations] != list(range(1, len(migrations) + 1)):
        raise ValueError("Migrations must be numbered 1..n without gaps")
    await before(connection)

    def prepare(sync: Connection) -> None:
        target = _target(sync)
        if sync.dialect.name == "postgresql" and target is not None:
            sync.execute(CreateSchema(target, if_not_exists=True))
        schema_versions.create(sync, checkfirst=True)

    await connection.run_sync(prepare)
    current = await schema_version(connection) or 0
    if current > len(migrations):
        raise SchemaTooNew(f"Database schema version {current} > known {len(migrations)}")
    for item in migrations[current:]:
        if item.fresh_only and await holds_observations(connection):
            raise MigrationRefused(
                f"Schema version {item.version} is applied only to a database without "
                "observations; a database with recorded runs keeps its version "
                f"({current}) and is never migrated to it"
            )
        await connection.run_sync(item.apply)
        await connection.execute(
            schema_versions.insert().values(
                version=item.version, description=item.description, applied_at=now()
            )
        )
    return len(migrations)


__all__ = [
    "DATABASE_URL_ENV",
    "MIGRATIONS",
    "OLDEST_READABLE",
    "IsolationError",
    "Migration",
    "MigrationRefused",
    "SchemaTooNew",
    "assert_isolated",
    "create_engine",
    "database_url",
    "holds_observations",
    "migrate",
    "schema_version",
]
