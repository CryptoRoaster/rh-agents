"""The shared budget ledger's database: its own URL, refused unless clearly that.

`SOLANA_BUDGET_DATABASE_URL` names it — never `DATABASE_URL`, never an
observation or wallet URL. It is refused unless it is `postgresql+asyncpg://`
with a database name containing both `solana` and `budget`, and the database
holds no Robinhood migration state, no observation schema and no wallet
memory. `SOLANA_BUDGET_LEDGER_ID` pins the ledger a process may use: another
ledger (a fresh database, a restored copy of another one) is refused.

`migrate` creates the tables only. The ledger identity — and with it any
budget — exists only after an explicit `init` (see `ledger.init_ledger`).
"""

import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func, inspect, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateSchema

from src.solana.providerbudget.sql import (
    SCHEMA,
    V1_TABLES,
    V2_TABLES,
    metadata,
    schema_versions,
)

BUDGET_URL_ENV: Final = "SOLANA_BUDGET_DATABASE_URL"
LEDGER_ID_ENV: Final = "SOLANA_BUDGET_LEDGER_ID"
VERSION: Final = 2


class BudgetIsolationError(RuntimeError):
    """The database is not clearly the shared budget ledger: refused."""


class LedgerUnavailable(RuntimeError):
    """No usable ledger (missing, unmigrated, other identity): fail closed."""


def budget_url(environ: Mapping[str, str] | None = None) -> str:
    value = (environ if environ is not None else os.environ).get(BUDGET_URL_ENV, "").strip()
    if not value:
        raise BudgetIsolationError(f"{BUDGET_URL_ENV} is not set; DATABASE_URL is never used")
    try:
        url = make_url(value)
    except ArgumentError as error:
        raise BudgetIsolationError(f"{BUDGET_URL_ENV} is not a database URL") from error
    if url.drivername != "postgresql+asyncpg":
        raise BudgetIsolationError(f"{BUDGET_URL_ENV} must use postgresql+asyncpg")
    name = url.database or ""
    if "solana" not in name or "budget" not in name:
        raise BudgetIsolationError("The budget database name must contain 'solana' and 'budget'")
    if "wallet" in name or "copy" in name or "replay" in name:
        raise BudgetIsolationError("A wallet database or an observation copy is not a ledger")
    return value


def pinned_ledger(environ: Mapping[str, str] | None = None) -> UUID:
    value = (environ if environ is not None else os.environ).get(LEDGER_ID_ENV, "").strip()
    try:
        return UUID(value)
    except ValueError:
        raise LedgerUnavailable(f"{LEDGER_ID_ENV} must name the ledger id (a UUID)") from None


async def assert_budget_database(connection: AsyncConnection) -> None:
    if connection.dialect.name != "postgresql":
        return  # the light suite's SQLite is private by construction
    name = (await connection.execute(text("SELECT current_database()"))).scalar_one()
    if "solana" not in name or "budget" not in name:
        raise BudgetIsolationError(f"Database {name!r} is not a Solana budget ledger")
    for marker, what in (
        ("public.alembic_version", "Robinhood migration state"),
        ("solana_discovery.solana_launches", "an observation schema"),
        ("solana_wallet_intel.wi_wallets", "a wallet memory"),
    ):
        found = (await connection.execute(text(f"SELECT to_regclass('{marker}')"))).scalar_one()
        if found is not None:
            raise BudgetIsolationError(f"Database {name!r} holds {what}")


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
    check: Callable[[AsyncConnection], Any] = assert_budget_database,
) -> int:
    await check(connection)

    def prepare(sync: Connection) -> None:
        target = _target(sync)
        if sync.dialect.name == "postgresql" and target is not None:
            sync.execute(CreateSchema(target, if_not_exists=True))
        schema_versions.create(sync, checkfirst=True)

    await connection.run_sync(prepare)
    current = await schema_version(connection) or 0
    if current > VERSION:
        raise LedgerUnavailable(f"Budget schema version {current} > known {VERSION}")
    if current < 1:
        await connection.run_sync(lambda sync: metadata.create_all(sync, tables=list(V1_TABLES)))
        await connection.execute(
            schema_versions.insert().values(
                version=1,
                description="Shared provider budget: identity, billing periods, counters, "
                "reservations, clock watermark, billing records, approvals",
                applied_at=now(),
            )
        )
    if current < 2:
        await connection.run_sync(lambda sync: metadata.create_all(sync, tables=list(V2_TABLES)))
        await connection.execute(
            schema_versions.insert().values(
                version=2,
                description="Plan changes: audited reallocations of the consumers' day shares "
                "within the unchanged day cap",
                applied_at=now(),
            )
        )
    return VERSION


__all__ = [
    "BUDGET_URL_ENV",
    "LEDGER_ID_ENV",
    "VERSION",
    "BudgetIsolationError",
    "LedgerUnavailable",
    "assert_budget_database",
    "budget_url",
    "migrate",
    "pinned_ledger",
    "schema_version",
]
