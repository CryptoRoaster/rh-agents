"""Shared fixtures: the recorded stream, and a launch store on an isolated database.

With TEST_DATABASE_URL the SQL store runs on PostgreSQL inside a throwaway
schema that is dropped afterwards; without it, on in-memory SQLite (the light
suite). Either way nothing outside the test's own schema is touched.
"""

import json
import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.discovery.sql import SCHEMA, SqlLaunchStore, create_schema
from tests.solana.fixture_builder import FIXTURE_PATH


@pytest.fixture
def stream() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(FIXTURE_PATH.read_text())
    return loaded


@pytest.fixture
async def sql_store() -> AsyncIterator[SqlLaunchStore]:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        schema = f"test_solana_{uuid4().hex}"
        admin = create_async_engine(url)
        engine = create_async_engine(
            url, execution_options={"schema_translate_map": {SCHEMA: schema}}
        )
    else:
        schema = None
        admin = None
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            execution_options={"schema_translate_map": {SCHEMA: None}},
        )

        @event.listens_for(engine.sync_engine, "connect")
        def enable_foreign_keys(connection: Any, _: Any) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

    try:
        async with engine.begin() as connection:
            await create_schema(connection)
        yield SqlLaunchStore(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


async def _no_isolation_check(connection: Any) -> None:
    """The shared test database carries Robinhood state by design; the isolation
    guard itself is tested on dedicated databases (test_live_persistence)."""


@pytest.fixture
async def live_sessions(tmp_path: Any) -> AsyncIterator[async_sessionmaker[Any]]:
    """A migrated observation schema (Stage 02), isolated like `sql_store`.

    Without PostgreSQL it is a temporary SQLite file (not `:memory:`): the
    observer works concurrently, and every connection must see one database.
    """
    from src.solana.persistence import migrate

    url = os.environ.get("TEST_DATABASE_URL")
    schema = f"test_solana_{uuid4().hex}" if url else None
    admin = create_async_engine(url) if url else None
    engine = create_async_engine(
        url or f"sqlite+aiosqlite:///{tmp_path / 'observation.db'}",
        execution_options={"schema_translate_map": {SCHEMA: schema}},
        **({} if url else {"connect_args": {"timeout": 30}}),
    )
    if not url:

        @event.listens_for(engine.sync_engine, "connect")
        def enable_foreign_keys(connection: Any, _: Any) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

    try:
        async with engine.begin() as connection:
            await migrate(connection, before=_no_isolation_check)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


# Shared by the wallet test modules and the paper series' tests (defined next
# to the tests that introduced them); imported last because those modules
# import helpers from this one.
from tests.solana.test_paper_series import ledger  # noqa: E402, F401
from tests.solana.test_provider_budget import ledger_db  # noqa: E402, F401
from tests.solana.test_wallet_intelligence import wallet_sessions  # noqa: E402, F401
