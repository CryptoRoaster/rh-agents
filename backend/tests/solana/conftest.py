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
