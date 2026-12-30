"""The signal store's database: named by its own variable, never the wallet memory's.

`SOLANA_SIGNAL_DATABASE_URL` names it. It is refused unless it is PostgreSQL over
asyncpg with both `solana` and `signal` in the database name, carries no Robinhood
migration state and is not the database a capture writes to. The sources are read
through `SOLANA_WALLET_DATABASE_URL`, in READ ONLY transactions only.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from asyncpg.exceptions import (  # type: ignore[import-untyped]
    InterfaceError,
    PostgresError,
)
from sqlalchemy import event, func, inspect, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.schema import CreateSchema

from src.solana.signals import sql as s
from src.solana.wallets import persistence as wallets

URL_ENV: Final = "SOLANA_SIGNAL_DATABASE_URL"
SOURCE_ENV: Final = wallets.WALLET_URL_ENV
VERSION: Final = 1
MISSING: Final = "SIGNAL_SCHEMA_MISSING"
OTHER: Final = "SIGNAL_SCHEMA_OTHER_VERSION"
READ_TIMEOUT_MS: Final = 15_000  # one statement on the shared source
# A refused login or a missing database is raised by the driver itself, not wrapped.
UNREACHABLE: Final = (SQLAlchemyError, OSError, PostgresError, InterfaceError)


class SignalIsolationError(RuntimeError):
    """The database is not clearly the signal store: refused."""


def database_url(environ: Mapping[str, str] | None = None) -> str:
    value = (os.environ if environ is None else environ).get(URL_ENV, "").strip()
    if not value:
        raise SignalIsolationError(f"{URL_ENV} is not set")
    try:
        url = make_url(value)
    except ArgumentError as error:
        raise SignalIsolationError(f"{URL_ENV} is not a database URL") from error
    name = url.database or ""
    if url.drivername != "postgresql+asyncpg" or "solana" not in name or "signal" not in name:
        raise SignalIsolationError(
            f"{URL_ENV} must be postgresql+asyncpg with 'solana' and 'signal' in its name"
        )
    return value


async def assert_signal_database(connection: AsyncConnection) -> None:
    if connection.dialect.name != "postgresql":
        return  # the light suite's SQLite is private by construction
    name = (await connection.execute(text("SELECT current_database()"))).scalar_one()
    if "solana" not in name or "signal" not in name:
        raise SignalIsolationError(f"Database {name!r} is not a Solana signal database")
    for table in ("public.alembic_version", "solana_wallet_intel.wi_trades"):
        found = await connection.execute(text("SELECT to_regclass(:t)"), {"t": table})
        if found.scalar_one() is not None:
            raise SignalIsolationError(f"Database {name!r} holds {table}")


def create_engine(
    url: str, *, pool_timeout: float = 30.0, connect_timeout: float | None = None
) -> AsyncEngine:
    return wallets.create_engine(url, pool_timeout=pool_timeout, connect_timeout=connect_timeout)


def source_engine(url: str) -> AsyncEngine:
    """The wallet memory for reading: READ ONLY, bounded, and few connections."""
    engine = wallets.create_engine(url, pool_timeout=10.0, connect_timeout=5.0)
    wallets.read_only(engine)

    @event.listens_for(engine.sync_engine, "begin")
    def _bounded(connection: Any) -> None:
        if engine.dialect.name == "postgresql":
            connection.exec_driver_sql(f"SET LOCAL statement_timeout = {READ_TIMEOUT_MS}")

    return engine


def _target(sync: Connection) -> str | None:
    translate = sync.get_execution_options().get("schema_translate_map") or {}
    target = translate.get(s.SCHEMA, s.SCHEMA)
    return None if target is None else str(target)


async def version(connection: AsyncConnection) -> int | None:
    def read(sync: Connection) -> int | None:
        if not inspect(sync).has_table(s.schema_versions.name, schema=_target(sync)):
            return None
        found = sync.execute(select(func.max(s.schema_versions.c.version))).scalar()
        return None if found is None else int(found)

    return await connection.run_sync(read)


async def usable(session: AsyncSession) -> str | None:
    """None if this code can read the store, otherwise the reason it cannot."""
    found = await version(await session.connection())
    if found is None:
        return MISSING
    return None if found == VERSION else OTHER


async def migrate(
    connection: AsyncConnection,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    check: Callable[[AsyncConnection], Any] = assert_signal_database,
) -> int:
    await check(connection)
    found = await version(connection)
    if found is not None and found > VERSION:
        raise SignalIsolationError(f"Signal schema {found} is newer than this code ({VERSION})")
    if found == VERSION:
        return VERSION

    def create(sync: Connection) -> None:
        target = _target(sync)
        if sync.dialect.name == "postgresql" and target is not None:
            sync.execute(CreateSchema(target, if_not_exists=True))
        s.schema_versions.create(sync, checkfirst=True)
        s.metadata.create_all(sync, tables=list(s.TABLES), checkfirst=True)

    await connection.run_sync(create)
    await connection.execute(
        s.schema_versions.insert().values(
            version=VERSION, description="signals, decisions, outcomes", applied_at=now()
        )
    )
    return VERSION
