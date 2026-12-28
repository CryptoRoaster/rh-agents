"""The wallet-memory database: its own URL, refused unless it is clearly that.

`SOLANA_WALLET_DATABASE_URL` names it — never `DATABASE_URL`, never the
observation URL. It is refused unless

- it is `postgresql+asyncpg://` with a database name containing both
  `solana` and `wallet`,
- the database carries no Robinhood migration state (`public.alembic_version`),
- it holds no observation schema (`solana_discovery.solana_launches`): an
  observation database (LIVE01, LIVE02, a replay) is never written to by the
  wallet memory.

An import reads an observation database **only through READ ONLY
transactions**, and that source must be a marked copy (its database name
contains `copy` or `replay`) different from the wallet database. Both checks
fail closed.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import event, func, inspect, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.schema import CreateSchema

from src.solana.wallets.sql import (
    SCHEMA,
    V1_TABLES,
    V2_TABLES,
    V3_TABLES,
    V4_TABLES,
    V5_TABLES,
    V6_TABLES,
    V7_TABLES,
    V8_TABLES,
    V9_TABLES,
    V10_INDEXES,
    V10_TABLES,
    V11_TABLES,
    V12_TABLES,
    metadata,
    schema_versions,
)

WALLET_URL_ENV: Final = "SOLANA_WALLET_DATABASE_URL"
SOURCE_URL_ENV: Final = "SOLANA_WALLET_SOURCE_DATABASE_URL"
COPY_MARKERS: Final = ("copy", "replay")


class WalletIsolationError(RuntimeError):
    """The database is not clearly the wallet memory (or a source copy): refused."""


class WalletSchemaTooNew(RuntimeError):
    """Migrated by newer code: refused, never downgraded."""


@dataclass(frozen=True)
class WalletMigration:
    version: int
    description: str
    apply: Callable[[Connection], None]


def _v1(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V1_TABLES))


def _v2(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V2_TABLES))


def _v3(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V3_TABLES))


def _v4(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V4_TABLES))


def _v5(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V5_TABLES))


def _v6(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V6_TABLES))


def _v7(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V7_TABLES))


def _v8(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V8_TABLES))


def _v9(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V9_TABLES))


def _v10(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V10_TABLES))
    for index in V10_INDEXES:
        index.create(sync, checkfirst=True)


def _v11(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V11_TABLES))


def _v12(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V12_TABLES))


MIGRATIONS: Final = (
    WalletMigration(
        1,
        "Wallet memory: sources, imports, evidence (+status), wallets, roles, creator "
        "history, launch outcomes, incidents (+history), reputation, service and external "
        "labels, funding edges",
        _v1,
    ),
    WalletMigration(
        2,
        "Incremental wallet analysis: transaction cache, wallet signatures, analysis "
        "checkpoints, prioritised queue, analysis runs, provider call log",
        _v2,
    ),
    WalletMigration(
        3,
        "Transport diagnostics per provider request (status, size, duration, Date "
        "headers, provider clock, header names; no values): additive",
        _v3,
    ),
    WalletMigration(
        4,
        "Observed curve trades from recorded stream journals (one row per TradeEvent), "
        "resumable import progress, rejected lines: additive",
        _v4,
    ),
    WalletMigration(
        5,
        "Trade history enrichment: work items per wallet and mint, per-transaction fees, "
        "tips and token movements, the enrichment controller's state: additive",
        _v5,
    ),
    WalletMigration(
        6,
        "Wallet intelligence optimisation: raw transaction cache, every token account read "
        "per work item and how it was found, account discoveries: additive",
        _v6,
    ),
    WalletMigration(
        7,
        "Continuous wallet discovery: per-address trade activity and intake state, "
        "discovery market checkpoints, discovery day counters: additive",
        _v7,
    ),
    WalletMigration(
        8,
        "Permanent wallet operation: wallet lifecycle (state, analysis time, coverage, "
        "next check) and the analysis day figures: additive",
        _v8,
    ),
    WalletMigration(
        9,
        "Analysis windows from the shared ledger: requests and reserved credits per method "
        "and outcome, caps, pass counts (cache, reuse): additive",
        _v9,
    ),
    WalletMigration(
        10,
        "Wallet intelligence analytics (local, no provider): figures per wallet, watch-list "
        "history, relation hints, immutable ranking snapshots and forward validation, runs, "
        "state, day figures; trade import/fetch time indexes: additive",
        _v10,
    ),
    WalletMigration(
        11,
        "Wallet strategy research (local, no provider): market observation intervals, "
        "recorded security readings, frozen protocols, hypothetical signals with their "
        "outcomes, forward validation, runs, progress: additive",
        _v11,
    ),
    WalletMigration(
        12,
        "Research data quality: account states and their observation intervals, curve "
        "screens, PumpSwap pools, the separate exit protocol, provider readings",
        _v12,
    ),
)


def _url(value: str, variable: str) -> Any:
    if not value:
        raise WalletIsolationError(f"{variable} is not set; DATABASE_URL is never used")
    try:
        url = make_url(value)
    except ArgumentError as error:
        raise WalletIsolationError(f"{variable} is not a database URL") from error
    if url.drivername != "postgresql+asyncpg":
        raise WalletIsolationError(f"{variable} must use postgresql+asyncpg")
    if not url.database or "solana" not in url.database:
        raise WalletIsolationError(f"{variable}: the database name must contain 'solana'")
    return url


def wallet_url(environ: Mapping[str, str] | None = None) -> str:
    value = (environ if environ is not None else os.environ).get(WALLET_URL_ENV, "").strip()
    url = _url(value, WALLET_URL_ENV)
    if "wallet" not in url.database:
        raise WalletIsolationError("The wallet database name must contain 'wallet'")
    return value


def source_url(environ: Mapping[str, str] | None = None) -> str:
    """The observation copy to import from; must be marked and differ from the target."""
    env = environ if environ is not None else os.environ
    value = env.get(SOURCE_URL_ENV, "").strip()
    url = _url(value, SOURCE_URL_ENV)
    if not any(marker in url.database for marker in COPY_MARKERS):
        raise WalletIsolationError(
            "Imports read only a marked copy: the source database name must contain "
            + " or ".join(repr(item) for item in COPY_MARKERS)
        )
    target = env.get(WALLET_URL_ENV, "").strip()
    if target and (value == target or make_url(target).database == url.database):
        raise WalletIsolationError("The source and the wallet database must differ")
    if "wallet" in url.database:
        raise WalletIsolationError("A wallet database is not an observation source")
    return value


def create_engine(
    url: str, *, pool_timeout: float = 30.0, connect_timeout: float | None = None
) -> AsyncEngine:
    """`pool_timeout` bounds the wait for a pooled connection, `connect_timeout`
    a new connection's setup (asyncpg); the cockpit API sets both low."""
    extra: dict[str, Any] = {}
    if connect_timeout is not None and make_url(url).drivername == "postgresql+asyncpg":
        extra["connect_args"] = {"timeout": connect_timeout}
    return create_async_engine(
        url, pool_pre_ping=True, pool_size=4, max_overflow=2, pool_timeout=pool_timeout, **extra
    )


def read_only(engine: AsyncEngine) -> None:
    """Every PostgreSQL transaction of this engine is READ ONLY."""
    if engine.dialect.name != "postgresql":
        return

    @event.listens_for(engine.sync_engine, "begin")
    def _begin(connection: Any) -> None:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")


async def assert_wallet_database(connection: AsyncConnection) -> None:
    if connection.dialect.name != "postgresql":
        return  # the light suite's SQLite is private by construction
    name = (await connection.execute(text("SELECT current_database()"))).scalar_one()
    if "solana" not in name or "wallet" not in name:
        raise WalletIsolationError(f"Database {name!r} is not a Solana wallet database")
    robinhood = (
        await connection.execute(text("SELECT to_regclass('public.alembic_version')"))
    ).scalar_one()
    if robinhood is not None:
        raise WalletIsolationError(f"Database {name!r} carries Robinhood migration state")
    observation = (
        await connection.execute(text("SELECT to_regclass('solana_discovery.solana_launches')"))
    ).scalar_one()
    if observation is not None:
        raise WalletIsolationError(f"Database {name!r} holds an observation schema")


async def assert_source_copy(connection: AsyncConnection) -> None:
    if connection.dialect.name != "postgresql":
        return
    name = (await connection.execute(text("SELECT current_database()"))).scalar_one()
    if "solana" not in name or not any(marker in name for marker in COPY_MARKERS):
        raise WalletIsolationError(f"Database {name!r} is not a marked observation copy")
    robinhood = (
        await connection.execute(text("SELECT to_regclass('public.alembic_version')"))
    ).scalar_one()
    if robinhood is not None:
        raise WalletIsolationError(f"Database {name!r} carries Robinhood migration state")
    read_only_state = (await connection.execute(text("SHOW transaction_read_only"))).scalar_one()
    if read_only_state != "on":
        raise WalletIsolationError("The source connection is not READ ONLY")


def _target(sync: Connection) -> str | None:
    translate = sync.get_execution_options().get("schema_translate_map") or {}
    target = translate.get(SCHEMA, SCHEMA)
    if target is not None and not isinstance(target, str):
        raise ValueError("Schema name must be a string")
    return target


async def schema_version(connection: AsyncConnection) -> int | None:
    def read(sync: Connection) -> int | None:
        if not inspect(sync).has_table(schema_versions.name, schema=_target(sync)):
            return None
        value = sync.execute(select(func.max(schema_versions.c.version))).scalar()
        return int(value) if value is not None else None

    return await connection.run_sync(read)


async def migrate(
    connection: AsyncConnection,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    check: Callable[[AsyncConnection], Any] = assert_wallet_database,
) -> int:
    await check(connection)

    def prepare(sync: Connection) -> None:
        target = _target(sync)
        if sync.dialect.name == "postgresql" and target is not None:
            sync.execute(CreateSchema(target, if_not_exists=True))
        schema_versions.create(sync, checkfirst=True)

    await connection.run_sync(prepare)
    current = await schema_version(connection) or 0
    if current > len(MIGRATIONS):
        raise WalletSchemaTooNew(f"Wallet schema version {current} > known {len(MIGRATIONS)}")
    for item in MIGRATIONS[current:]:
        await connection.run_sync(item.apply)
        await connection.execute(
            schema_versions.insert().values(
                version=item.version, description=item.description, applied_at=now()
            )
        )
    return len(MIGRATIONS)


__all__ = [
    "COPY_MARKERS",
    "MIGRATIONS",
    "SOURCE_URL_ENV",
    "WALLET_URL_ENV",
    "WalletIsolationError",
    "WalletSchemaTooNew",
    "assert_source_copy",
    "assert_wallet_database",
    "create_engine",
    "migrate",
    "read_only",
    "schema_version",
    "source_url",
    "wallet_url",
]
