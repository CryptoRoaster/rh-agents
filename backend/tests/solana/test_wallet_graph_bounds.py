"""Wallet graph bounds: time (incl. pool wait), cancellation, release, hubs.

Every address and signature here is SYNTHETIC (sha256 of a label). No RPC.
PostgreSQL-only cases run where TEST_DATABASE_URL is set (CI, local gates).
"""

import asyncio
import os
import time
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.solana.wallets import graph
from src.solana.wallets.graph import (
    MAX_CONCURRENT_QUERIES,
    GraphLimits,
    common_counterparties,
    neighbourhood,
    paths,
)
from src.solana.wallets.persistence import migrate
from src.solana.wallets.sql import SCHEMA as WALLET_SCHEMA
from tests.solana.test_wallet_intelligence import T0, _edge, _no_check, key

PG = os.environ.get("TEST_DATABASE_URL")
needs_pg = pytest.mark.skipif(not PG, reason="PostgreSQL pool and statement timeout")


async def _slow_edges(*_: Any, **__: Any) -> tuple[list[Any], bool]:
    await asyncio.sleep(30)
    raise AssertionError("not reached")  # pragma: no cover


async def test_a_slow_query_is_cut_off_and_says_nothing(wallet_sessions, monkeypatch):
    monkeypatch.setattr(graph, "_edges_of", _slow_edges)
    started = time.monotonic()
    result = await neighbourhood(
        wallet_sessions, key("slow"), limits=GraphLimits(timeout_seconds=0.2)
    )
    assert time.monotonic() - started < 2
    assert result["truncation_reasons"] == ["TIMEOUT"]
    assert result["nodes"] == [] and result["edges"] == [] and result["truncated"] is True
    assert "nothing can be said" in result["note"]
    assert result["direction"] == "both"
    # The slot is released: a following query runs normally.
    monkeypatch.undo()
    again = await neighbourhood(wallet_sessions, key("slow"))
    assert again["truncation_reasons"] == [] and again["nodes"][0]["address"] == key("slow")


async def test_waiting_for_a_connection_counts_against_its_own_bound(wallet_sessions, monkeypatch):
    original = AsyncSession.connection

    async def stuck(self: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(30)
        return await original(self, *args, **kwargs)  # pragma: no cover

    monkeypatch.setattr(AsyncSession, "connection", stuck)
    started = time.monotonic()
    result = await neighbourhood(
        wallet_sessions, key("pool"), limits=GraphLimits(setup_seconds=0.2)
    )
    assert time.monotonic() - started < 1.5
    assert result["truncation_reasons"] == ["CONNECTION_TIMEOUT"]
    assert result["nodes"] == []


async def test_more_concurrent_queries_than_slots_are_refused_quickly(wallet_sessions, monkeypatch):
    release = asyncio.Event()

    async def held(*_: Any, **__: Any) -> tuple[list[Any], bool]:
        await release.wait()
        return [], False

    monkeypatch.setattr(graph, "_edges_of", held)
    running = [
        asyncio.create_task(neighbourhood(wallet_sessions, key(f"busy-{index}")))
        for index in range(MAX_CONCURRENT_QUERIES)
    ]
    await asyncio.sleep(0.1)
    started = time.monotonic()
    refused = await neighbourhood(
        wallet_sessions, key("busy-extra"), limits=GraphLimits(setup_seconds=0.2)
    )
    assert time.monotonic() - started < 1
    assert refused["truncation_reasons"] == ["BUSY"]
    release.set()
    done = await asyncio.gather(*running)
    assert all(item["truncation_reasons"] == [] for item in done)


async def test_an_error_that_is_not_a_timeout_is_not_hidden(wallet_sessions, monkeypatch):
    async def broken(*_: Any, **__: Any) -> tuple[list[Any], bool]:
        raise DBAPIError("SELECT", {}, RuntimeError("relation does not exist"))

    monkeypatch.setattr(graph, "_edges_of", broken)
    with pytest.raises(DBAPIError):
        await neighbourhood(wallet_sessions, key("broken"))


async def _pg_sessions(**engine: Any) -> tuple[Any, async_sessionmaker[AsyncSession], str]:
    assert PG is not None
    schema = f"test_wgraph_{os.urandom(6).hex()}"
    made = create_async_engine(
        PG, execution_options={"schema_translate_map": {WALLET_SCHEMA: schema}}, **engine
    )
    async with made.begin() as connection:
        await migrate(connection, check=_no_check)
    return made, async_sessionmaker(made, expire_on_commit=False), schema


async def _drop(made: Any, schema: str) -> None:
    await made.dispose()
    admin = create_async_engine(PG or "")
    async with admin.begin() as connection:
        await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    await admin.dispose()


@needs_pg
async def test_a_full_pool_yields_a_bounded_answer_not_an_error():
    made, sessions, schema = await _pg_sessions(pool_size=1, max_overflow=0, pool_timeout=30)
    try:
        async with made.connect() as hog:  # the only pooled connection, held
            await hog.execute(text("SELECT 1"))
            started = time.monotonic()
            result = await neighbourhood(
                sessions, key("full-pool"), limits=GraphLimits(setup_seconds=0.3)
            )
            assert time.monotonic() - started < 1.5
            assert result["truncation_reasons"] == ["CONNECTION_TIMEOUT"]
        # Freed again: the next query reads.
        assert (await neighbourhood(sessions, key("full-pool")))["truncation_reasons"] == []
        assert made.pool.checkedout() == 0
    finally:
        await _drop(made, schema)


@needs_pg
async def test_a_server_statement_timeout_is_a_timeout_and_the_connection_is_released(
    monkeypatch,
):
    made, sessions, schema = await _pg_sessions()

    async def sleepy(session: AsyncSession, *_: Any, **__: Any) -> tuple[list[Any], bool]:
        await session.execute(text("SELECT pg_sleep(5)"))
        return [], False  # pragma: no cover

    async def short(session: AsyncSession, seconds: float) -> None:
        await session.execute(text("SET LOCAL statement_timeout = 100"))

    try:
        monkeypatch.setattr(graph, "_edges_of", sleepy)
        monkeypatch.setattr(graph, "_timeout", short)  # server cuts before the client does
        started = time.monotonic()
        result = await neighbourhood(sessions, key("server"))
        assert time.monotonic() - started < 2
        assert result["truncation_reasons"] == ["TIMEOUT"]
        monkeypatch.undo()
        # Client-side cancellation mid-query: the connection is not reused broken.
        monkeypatch.setattr(graph, "_edges_of", sleepy)
        cut = await neighbourhood(sessions, key("client"), limits=GraphLimits(timeout_seconds=0.2))
        assert cut["truncation_reasons"] == ["TIMEOUT"]
        monkeypatch.undo()
        assert made.pool.checkedout() == 0
        assert (await neighbourhood(sessions, key("client")))["truncation_reasons"] == []
    finally:
        await _drop(made, schema)


async def test_an_unlabelled_distributor_is_a_hub_not_a_bridge(wallet_sessions):
    hub, creator_a, creator_b = key("hub"), key("hub-creator-a"), key("hub-creator-b")
    limits = GraphLimits(per_node_edges=5)
    await _edge(wallet_sessions, hub, creator_a, "hub-a")
    await _edge(wallet_sessions, hub, creator_b, "hub-b")
    for index in range(5):
        await _edge(wallet_sessions, hub, key(f"hub-fan-{index}"), f"hub-fan-{index}")
    around = await neighbourhood(
        wallet_sessions, creator_a, depth=2, direction="both", limits=limits
    )
    nodes = {item["address"]: item for item in around["nodes"]}
    assert nodes[hub]["hub"] is True and nodes[hub]["expanded"] is False
    assert f"POTENTIAL_HUB:{hub}" in around["truncation_reasons"]
    assert creator_b not in nodes  # not reached through the hub
    assert nodes[hub]["service"] is False  # a hub is not labelled an exchange
    common = await common_counterparties(
        wallet_sessions, [creator_a, creator_b], role="funders", limits=limits
    )
    assert common["common"] == [] and common["excluded_hub"] == [hub]
    # Not a path's middle either: A -> hub -> B is never reported.
    route = await paths(wallet_sessions, creator_a, creator_b, limits=limits)
    assert route["paths"] == []
    # From the hub itself only what was read is reported, and it says it was cut.
    direct = await paths(wallet_sessions, hub, creator_b, limits=limits)
    assert direct["truncated"] is True and all(len(item) == 1 for item in direct["paths"])


async def test_a_shared_funder_below_the_hub_bound_is_reported_as_a_relation(wallet_sessions):
    funder, first, second = key("small-funder"), key("small-a"), key("small-b")
    await _edge(wallet_sessions, funder, first, "small-a")
    await _edge(wallet_sessions, funder, second, "small-b")
    common = await common_counterparties(wallet_sessions, [first, second], role="funders")
    assert common["common"] == [funder] and common["excluded_hub"] == []
    assert "not proof of common control" in common["note"]
    assert T0 is not None
