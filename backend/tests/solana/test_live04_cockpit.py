"""The cockpit with two observation databases (a v3-style primary and LIVE04's v4).

Runs never mix across databases: the catalog lists both with their database,
a run id is served by the database that holds it, no `run` means the newest
run, `all` stays inside the primary database and says so.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.api import EXTRA_URLS_ENV, Sources, create_app, extra_urls
from src.solana.persistence import SCHEMA, IsolationError
from tests.solana.conftest import _no_isolation_check
from tests.solana.live_support import START, SimulatedClock
from tests.solana.test_live04_depth import depth_run
from tests.solana.test_live_observer import observer


@pytest.fixture
async def second_sessions(tmp_path: Any) -> AsyncIterator[async_sessionmaker[Any]]:
    from src.solana.persistence import migrate

    url = os.environ.get("TEST_DATABASE_URL")
    schema = f"test_solana_b_{uuid4().hex}" if url else None
    admin = create_async_engine(url) if url else None
    engine = create_async_engine(
        url or f"sqlite+aiosqlite:///{tmp_path / 'second.db'}",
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


@pytest.fixture
async def two(live_sessions, second_sessions):
    old = SimulatedClock()
    await asyncio.wait_for(observer(live_sessions, old, duration=150).run(asyncio.Event()), 30)
    new = SimulatedClock(START + timedelta(days=6))
    run, _ = depth_run(second_sessions, new)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    app = create_app(
        live_sessions,
        clock=new.wall,
        primary_name="solana_discovery_live02",
        extra=[("solana_discovery_live04", second_sessions, 4)],
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, run.run_id


async def test_the_catalog_lists_both_databases_newest_first(two):
    client, live04 = two
    catalog = (await client.get("/api/solana/runs")).json()
    assert [item["name"] for item in catalog["databases"]] == [
        "solana_discovery_live02",
        "solana_discovery_live04",
    ]
    assert catalog["runs"][0]["run_id"] == str(live04)
    assert catalog["runs"][0]["database"] == "solana_discovery_live04"
    assert catalog["runs"][0]["schema_version"] == 4
    assert catalog["default_run_id"] == str(live04)
    assert {item["database"] for item in catalog["runs"]} == {
        "solana_discovery_live02",
        "solana_discovery_live04",
    }
    assert "never mixed" in catalog["all_runs_scope"]


async def test_a_run_is_served_by_its_own_database(two):
    client, live04 = two
    catalog = (await client.get("/api/solana/runs")).json()
    older = next(item for item in catalog["runs"] if item["database"].endswith("live02"))
    for path in ("overview", "quality", "monitoring", "budget", "launches", "outcomes", "rug"):
        mine = (await client.get(f"/api/solana/{path}", params={"run": str(live04)})).json()
        assert mine["database"] == "solana_discovery_live04", path
        theirs = (await client.get(f"/api/solana/{path}", params={"run": older["run_id"]})).json()
        assert theirs["database"] == "solana_discovery_live02", path
    default = (await client.get("/api/solana/overview")).json()
    assert default["database"] == "solana_discovery_live04"  # the newest run
    everything = (await client.get("/api/solana/overview", params={"run": "all"})).json()
    assert everything["database"] == "solana_discovery_live02"  # `all`: primary only
    missing = await client.get("/api/solana/overview", params={"run": str(uuid4())})
    assert missing.status_code == 404


async def test_launches_of_one_run_never_include_the_other_database(two):
    client, live04 = two
    catalog = (await client.get("/api/solana/runs")).json()
    older = next(item for item in catalog["runs"] if item["database"].endswith("live02"))
    mine = (await client.get("/api/solana/launches", params={"run": str(live04)})).json()
    theirs = (await client.get("/api/solana/launches", params={"run": older["run_id"]})).json()
    ids_mine = {item["id"] for item in mine["items"]}
    ids_theirs = {item["id"] for item in theirs["items"]}
    assert ids_mine and ids_theirs and not ids_mine & ids_theirs
    one = next(iter(ids_mine))
    detail = await client.get(f"/api/solana/launches/{one}")
    assert detail.status_code == 200 and detail.json()["database"] == "solana_discovery_live04"


def test_extra_databases_are_validated_like_the_first():
    good = "postgresql+asyncpg://u@/solana_discovery_live04?host=/x"
    assert extra_urls({EXTRA_URLS_ENV: f"  {good}  "}) == [good]
    assert extra_urls({}) == []
    for bad in ("sqlite+aiosqlite:///x.db", "postgresql+asyncpg://u@/rh_agents?host=/x"):
        with pytest.raises(IsolationError):
            extra_urls({EXTRA_URLS_ENV: bad})


def test_a_database_is_configured_once():
    with pytest.raises(IsolationError):
        Sources([_Source("a"), _Source("a")])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        Sources([])


class _Source:
    def __init__(self, name: str) -> None:
        self.name = name


async def test_the_depth_views_show_live04_and_say_none_for_older_runs(two):
    client, live04 = two
    depth = (await client.get("/api/solana/depth", params={"run": str(live04)})).json()
    assert depth["available"] and depth["database"] == "solana_discovery_live04"
    assert depth["followed"] and depth["tasks"] and depth["trades"]["buys"] >= 0
    assert "not a bill" in depth["note"]
    catalog = (await client.get("/api/solana/runs")).json()
    older = next(item for item in catalog["runs"] if item["database"].endswith("live02"))
    none = (await client.get("/api/solana/depth", params={"run": older["run_id"]})).json()
    assert none["available"] is False
    refused = await client.get("/api/solana/depth", params={"run": "all"})
    assert refused.status_code == 422
    launch_id = depth["followed"][0]["launch_id"]
    detail = (await client.get(f"/api/solana/launches/{launch_id}/depth")).json()
    assert detail["available"] and detail["database"] == "solana_discovery_live04"
    assert {"trades", "windows", "holders", "curve", "funding", "tasks"} <= set(detail)
    for window in detail["windows"]:
        if window["curve_unchanged"]:
            assert window["trades"] is None  # unknown, never zero
    for item in depth["followed"]:
        assert item["follow_up_end"] in {"REACHED", "SHORT", "NO_WINDOW"}
        if item["follow_up_end"] == "SHORT":
            assert item["covered_to_seconds"] < item["follow_up_seconds"]
    assert sum(depth["follow_up_end"].values()) == len(depth["followed"])
    assert "follow_up_end" in detail and "covered_to_seconds" in detail["windows"][0]


def test_a_final_window_started_early_is_not_full_follow_up_coverage():
    """The 1800 s window starts before the follow-up ends; its label is not its reach."""
    from src.solana.intelligence.depth import _follow_coverage

    detected = START
    until = detected + timedelta(seconds=1_800)
    short = _follow_coverage(detected, until, detected + timedelta(seconds=1_771.5))
    assert short == {
        "follow_up_end": "SHORT",
        "covered_to_seconds": 1771.5,
        "follow_up_seconds": 1800.0,
    }
    assert _follow_coverage(detected, until, until)["follow_up_end"] == "REACHED"
    assert _follow_coverage(detected, until, None)["follow_up_end"] == "NO_WINDOW"


async def test_the_status_lists_every_database_and_no_run_as_live(two):
    client, live04 = two
    status = (await client.get("/api/solana/status")).json()
    assert [(d["name"], d["role"]) for d in status["databases"]] == [
        ("solana_discovery_live02", "PRIMARY"),
        ("solana_discovery_live04", "EXTRA"),
    ]
    extra = status["databases"][1]
    assert extra["schema_version"] == 4
    assert extra["newest_run"]["run_id"] == str(live04)
    assert extra["newest_run"]["stopped_at"] is not None
    # Both runs ended: history, not a running observer.
    assert all(d["connection"]["connected"] is False for d in status["databases"])
    assert status["observer_now"]["state"] == "NO_ACTIVE_OBSERVER"
    assert "primary database solana_discovery_live02" in status["status_scope"]
