"""Discovery schema v4: additive, fresh-only, and refused by the previous (v3) runtime.

Runs on PostgreSQL in a throwaway schema when TEST_DATABASE_URL is set, else
on a temporary SQLite file. No operative database is touched.
"""

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, insert, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from src.offline.contract import Observation
from src.solana import persistence
from src.solana.discovery.sql import SCHEMA, launches, metadata
from src.solana.evidence import schema_v4

T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


async def _no_isolation_check(connection: Any) -> None:
    """The shared test database is not a Solana database; isolation is tested elsewhere."""


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    url = os.environ.get("TEST_DATABASE_URL")
    schema = f"test_solana_{uuid4().hex}" if url else None
    admin = create_async_engine(url) if url else None
    built = create_async_engine(
        url or f"sqlite+aiosqlite:///{tmp_path / 'v4.db'}",
        execution_options={"schema_translate_map": {SCHEMA: schema}},
    )
    if not url:

        @event.listens_for(built.sync_engine, "connect")
        def foreign_keys(connection: Any, _: Any) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

    try:
        yield built
    finally:
        await built.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


def test_the_runtime_is_at_version_4_and_v4_is_fresh_only():
    assert [item.version for item in persistence.MIGRATIONS] == [1, 2, 3, 4]
    assert persistence.MIGRATIONS[3] is schema_v4.MIGRATION
    assert schema_v4.MIGRATION.fresh_only
    assert not any(item.fresh_only for item in persistence.MIGRATIONS[:3])
    names = {table.name for table in schema_v4.V4_TABLES}
    # Its own catalogue: v4 tables never join the v1..v3 metadata.
    assert not names & set(table.name for table in metadata.tables.values())


async def _migrate_v4(engine: AsyncEngine) -> int:
    async with engine.begin() as connection:
        return await persistence.migrate(connection, before=_no_isolation_check)


async def test_v4_is_additive_on_an_isolated_database(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await persistence.migrate(
            connection, persistence.MIGRATIONS[:3], before=_no_isolation_check
        )
        before = await connection.run_sync(
            lambda sync: {
                name: [col["name"] for col in inspect(sync).get_columns(name, schema=_schema(sync))]
                for name in inspect(sync).get_table_names(schema=_schema(sync))
            }
        )
    assert await _migrate_v4(engine) == 4
    async with engine.begin() as connection:
        after = await connection.run_sync(
            lambda sync: {
                name: [col["name"] for col in inspect(sync).get_columns(name, schema=_schema(sync))]
                for name in inspect(sync).get_table_names(schema=_schema(sync))
            }
        )
        assert await persistence.schema_version(connection) == 4
    for name, columns in before.items():
        assert after[name] == columns, name  # no earlier table changed
    assert set(after) - set(before) == {table.name for table in schema_v4.V4_TABLES}


def _schema(sync: Any) -> str | None:
    translate = sync.get_execution_options().get("schema_translate_map") or {}
    value = translate.get(SCHEMA, SCHEMA)
    return value if isinstance(value, str) else None


async def test_the_v3_runtime_refuses_a_v4_database(engine: AsyncEngine) -> None:
    await _migrate_v4(engine)
    previous = persistence.MIGRATIONS[:3]  # what the b3ea688 runtime knows
    async with engine.begin() as connection:
        with pytest.raises(persistence.SchemaTooNew):
            await persistence.migrate(connection, previous, before=_no_isolation_check)
        version = await persistence.schema_version(connection)
    assert version == 4
    assert not persistence.OLDEST_READABLE <= version <= len(previous)
    assert persistence.OLDEST_READABLE <= version <= len(persistence.MIGRATIONS)


async def test_v4_is_refused_on_a_database_with_observations(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await persistence.migrate(
            connection, persistence.MIGRATIONS[:3], before=_no_isolation_check
        )
        await connection.execute(
            insert(launches).values(
                id=uuid4(),
                network="mainnet-beta",
                source="PUMP_FUN",
                curve_kind="PUMP_BONDING_CURVE",
                curve_account="CurveRecorded",
                first_detected_at=T0,
                first_signature="sig-recorded",
                phase="BONDING",
                is_fixture=False,
                missing_at_detection=[],
                **_launch_defaults(),
            )
        )
    with pytest.raises(persistence.MigrationRefused):
        async with engine.begin() as connection:
            await persistence.migrate(connection, before=_no_isolation_check)
    async with engine.begin() as connection:
        assert await persistence.schema_version(connection) == 3
        tables = await connection.run_sync(
            lambda sync: set(inspect(sync).get_table_names(schema=_schema(sync)))
        )
    assert not tables & {table.name for table in schema_v4.V4_TABLES}


async def test_trade_observations_keep_receipt_time_basis_and_constraints(
    engine: AsyncEngine,
) -> None:
    await _migrate_v4(engine)
    launch_id = uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            insert(launches).values(
                id=launch_id,
                network="mainnet-beta",
                source="PUMP_FUN",
                curve_kind="PUMP_BONDING_CURVE",
                curve_account="CurveSynthetic",
                first_detected_at=T0,
                first_signature="sig-synthetic",
                phase="BONDING",
                is_fixture=False,
                missing_at_detection=[],
                **_launch_defaults(),
            )
        )
        row = {
            "launch_id": launch_id,
            "signature": "sig1",
            "event_index": 0,
            "slot": 100,
            "side": "BUY",
            "trader": "BuyerA",
            "base_raw": 10,
            "quote_raw": 1_000,
            "occurred_at": T0 + timedelta(seconds=1),
            "received_at": T0 + timedelta(seconds=2),
            "source": "synthetic",
            "basis": "PROVIDER_STATED",
            "commitment": "processed",
            "payload_sha256": "a" * 64,
            "is_fixture": False,
        }
        await connection.execute(insert(schema_v4.trade_observations).values(id=uuid4(), **row))
        confirmed = {
            **row,
            "basis": "MEASURED",
            "commitment": "confirmed",
            "received_at": T0 + timedelta(seconds=9),
        }
        await connection.execute(
            insert(schema_v4.trade_observations).values(id=uuid4(), **confirmed)
        )
        exported = await connection.run_sync(lambda sync: schema_v4.observations(sync, launch_id))
    assert [item["basis"] for item in exported] == ["PROVIDER_STATED", "MEASURED"]
    for item in exported:
        Observation.model_validate(item)
    with pytest.raises(IntegrityError):
        async with engine.begin() as connection:
            await connection.execute(insert(schema_v4.trade_observations).values(id=uuid4(), **row))
    with pytest.raises(IntegrityError):
        async with engine.begin() as connection:
            await connection.execute(
                insert(schema_v4.trade_observations).values(
                    id=uuid4(), **{**row, "signature": "sig2", "basis": "GUESSED"}
                )
            )
    async with engine.begin() as connection:
        count = (await connection.execute(select(schema_v4.trade_observations.c.id))).all()
    assert len(count) == 2


def _launch_defaults() -> dict[str, Any]:
    """Required launch columns beyond the identity, filled with neutral values."""
    required = {
        column.name
        for column in launches.columns
        if not column.nullable and column.default is None and column.server_default is None
    }
    given = {
        "id",
        "network",
        "source",
        "curve_kind",
        "curve_account",
        "first_detected_at",
        "first_signature",
        "phase",
        "is_fixture",
        "missing_at_detection",
    }
    values: dict[str, Any] = {}
    for name in sorted(required - given):
        column = launches.columns[name]
        python = getattr(column.type, "python_type", str)
        values[name] = (
            T0
            if python is datetime
            else 0
            if python in (int, float)
            else False
            if python is bool
            else []
            if python in (list, dict)
            else "SYNTHETIC"
        )
    return values
