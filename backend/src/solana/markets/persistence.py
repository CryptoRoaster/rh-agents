"""The market schema's own migrations, inside a wallet database that already exists.

Additive only. The wallet schema must be readable (version 12 or later) and is
never migrated from here, so the running controller, which insists on its own
schema version, can restart at any time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import func, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateSchema

from src.solana.markets.sql import SCHEMA, V1_TABLES, metadata, schema_versions
from src.solana.wallets.persistence import assert_wallet_database
from src.solana.wallets.persistence import schema_version as wallet_version

WALLET_SCHEMA_MIN: Final = 12
LOCK_TIMEOUT_MS: Final = 2_000


class MarketSchemaError(RuntimeError):
    """The database is not a current wallet database, or was migrated by newer code."""


def _v1(sync: Connection) -> None:
    metadata.create_all(sync, tables=list(V1_TABLES), checkfirst=True)


@dataclass(frozen=True)
class Migration:
    version: int
    description: str
    apply: Callable[[Connection], None]


MIGRATIONS: Final = (
    Migration(1, "Market Intelligence: register, pools, evidence, evaluations, history", _v1),
)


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
    wallet = await wallet_version(connection)
    if wallet is None or wallet < WALLET_SCHEMA_MIN:
        raise MarketSchemaError(f"WALLET_SCHEMA_BELOW_{WALLET_SCHEMA_MIN}")
    if connection.dialect.name == "postgresql":
        # New objects need no lock on a table in use; if anything ever did, give up.
        await connection.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))

    def prepare(sync: Connection) -> None:
        target = _target(sync)
        if sync.dialect.name == "postgresql" and target is not None:
            sync.execute(CreateSchema(target, if_not_exists=True))
        schema_versions.create(sync, checkfirst=True)

    await connection.run_sync(prepare)
    current = await schema_version(connection) or 0
    if current > len(MIGRATIONS):
        raise MarketSchemaError(f"Market schema version {current} > known {len(MIGRATIONS)}")
    for item in MIGRATIONS[current:]:
        await connection.run_sync(item.apply)
        await connection.execute(
            schema_versions.insert().values(
                version=item.version, description=item.description, applied_at=now()
            )
        )
    return len(MIGRATIONS)
