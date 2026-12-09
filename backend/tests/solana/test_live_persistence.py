"""The observation database: own URL, isolation guard, versioned schema, state."""

import os
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from src.solana.discovery.ingest import DiscoveryIngest
from src.solana.discovery.sql import SqlLaunchStore
from src.solana.live.backfill import backfill, check_finality
from src.solana.live.budget import Budget, BudgetLimits
from src.solana.live.fixture import build_scenario
from src.solana.live.rpc import HttpReply, RpcClient, RpcError
from src.solana.live.state import Checkpoint, FinalityStatus, LedgerRefused, ObserverState
from src.solana.persistence import (
    MIGRATIONS,
    IsolationError,
    Migration,
    SchemaTooNew,
    assert_isolated,
    database_url,
    migrate,
    schema_version,
)
from src.solana.programs import NETWORK, PUMP_FUN_PROGRAM
from src.solana.transactions import EnvelopeKind
from tests.solana.conftest import _no_isolation_check
from tests.solana.live_support import START, ManualClock, ScriptedHttp

GOOD = "postgresql+asyncpg://user@/solana_discovery_live?host=/tmp"


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({}, "not set"),
        ({"SOLANA_DISCOVERY_DATABASE_URL": "  "}, "not set"),
        ({"DATABASE_URL": GOOD}, "not set"),  # the runtime URL is never borrowed
        ({"SOLANA_DISCOVERY_DATABASE_URL": "sqlite+aiosqlite:///solana.db"}, "asyncpg"),
        ({"SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@h/rh_agents"}, "solana"),
        ({"SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@h/"}, "solana"),
        ({"SOLANA_DISCOVERY_DATABASE_URL": "::not a url::"}, "URL"),
    ],
)
def test_the_database_url_is_refused_unless_solana_named_and_own(environ, message):
    with pytest.raises(IsolationError, match=message):
        database_url(environ)


def test_a_solana_named_asyncpg_url_is_accepted():
    assert database_url({"SOLANA_DISCOVERY_DATABASE_URL": GOOD}) == GOOD


async def test_migrate_is_versioned_idempotent_and_refuses_newer(live_sessions):
    engine = live_sessions.kw["bind"]
    async with engine.begin() as connection:
        assert await schema_version(connection) == len(MIGRATIONS) == 3
        assert await migrate(connection, before=_no_isolation_check) == 3  # no-op
    applied: list[int] = []
    extra = (*MIGRATIONS, Migration(4, "test step", lambda sync: applied.append(4)))
    async with engine.begin() as connection:
        assert await migrate(connection, extra, before=_no_isolation_check) == 4
        assert await schema_version(connection) == 4
    assert applied == [4]
    async with engine.begin() as connection:
        with pytest.raises(SchemaTooNew):
            await migrate(connection, before=_no_isolation_check)  # code knows only v3


async def test_migrations_must_be_numbered_without_gaps(live_sessions):
    engine = live_sessions.kw["bind"]
    async with engine.begin() as connection:
        with pytest.raises(ValueError):
            await migrate(
                connection, (Migration(2, "x", lambda s: None),), before=_no_isolation_check
            )


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="PostgreSQL databases")
async def test_the_isolation_guard_refuses_the_shared_test_database():
    # Runs wherever PostgreSQL tests run (CI included): the shared test database
    # is either not Solana-named or carries the Robinhood Alembic table, and the
    # guard must refuse it on the real server.
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            with pytest.raises(IsolationError, match="not a Solana|Robinhood"):
                await assert_isolated(connection)
            with pytest.raises(IsolationError):
                await migrate(connection)
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs PostgreSQL")
async def test_the_isolation_guard_on_dedicated_postgresql_databases():
    # The accepting path needs databases of its own. A role without CREATEDB
    # (the CI role) cannot make them: that is reported as a skip, never a pass.
    base = make_url(os.environ["TEST_DATABASE_URL"])
    admin = create_async_engine(base, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        may_create = (
            await connection.execute(
                text("SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user")
            )
        ).scalar_one()
    if not may_create:
        await admin.dispose()
        pytest.skip("the PostgreSQL test role lacks CREATEDB")
    suffix = uuid4().hex[:12]
    names = {"solana": f"solana_iso_{suffix}", "runtime": f"rh_iso_{suffix}"}
    try:
        async with admin.connect() as connection:
            for name in names.values():
                await connection.execute(text(f'CREATE DATABASE "{name}"'))
        engines = {key: create_async_engine(base.set(database=name)) for key, name in names.items()}
        try:
            async with engines["solana"].begin() as connection:
                await assert_isolated(connection)  # Solana-named, no Robinhood state: accepted
                assert await migrate(connection) == len(MIGRATIONS)
            async with engines["runtime"].connect() as connection:
                with pytest.raises(IsolationError, match="not a Solana"):
                    await assert_isolated(connection)
            async with engines["solana"].begin() as connection:
                await connection.execute(text("CREATE TABLE public.alembic_version (v text)"))
            async with engines["solana"].begin() as connection:
                with pytest.raises(IsolationError, match="Robinhood"):
                    await migrate(connection)
        finally:
            for engine in engines.values():
                await engine.dispose()
    finally:
        async with admin.connect() as connection:
            for name in names.values():
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def test_the_checkpoint_only_moves_forward_and_survives_a_restart(live_sessions):
    state = ObserverState(live_sessions)
    args = {"network": NETWORK, "program_id": PUMP_FUN_PROGRAM, "commitment": "confirmed"}
    assert await state.save_checkpoint("k", slot=10, signature="s10", now=START, **args)
    assert await state.save_checkpoint("k", slot=12, signature="s12", now=START, **args)
    assert not await state.save_checkpoint("k", slot=11, signature="s11", now=START, **args)
    restarted = ObserverState(live_sessions)  # a new process, same database
    stored = await restarted.checkpoint("k")
    assert stored is not None and (stored.last_slot, stored.last_signature) == (12, "s12")
    assert await restarted.checkpoint("other") is None


async def test_the_budget_ledger_resumes_and_cannot_be_reset_or_widened(live_sessions):
    state = ObserverState(live_sessions)
    limits = BudgetLimits(max_rpc_requests=200)
    budget = await state.open_budget("order-1", limits, now=START)
    for at in range(5):
        budget.rpc_request("getTransaction", float(at))
    await state.save_budget("order-1", budget, now=START)
    resumed = await state.open_budget("order-1", limits, now=START)
    assert resumed.counters().rpc_requests == 5  # a restart does not reset the count
    with pytest.raises(LedgerRefused, match="other limits"):
        await state.open_budget("order-1", BudgetLimits(max_rpc_requests=250), now=START)
    resumed.exhausted = "RPC_REQUESTS_EXHAUSTED"
    await state.save_budget("order-1", resumed, now=START)
    with pytest.raises(LedgerRefused, match="exhausted"):
        await state.open_budget("order-1", limits, now=START)


async def _ingest_scenario_creations(sessions) -> tuple[DiscoveryIngest, list]:
    scenario = build_scenario(START)
    ingest = DiscoveryIngest(SqlLaunchStore(sessions))
    created = [item for item in scenario.items if item.label.startswith("create-")]
    for item in created:
        await ingest.ingest_payload(
            EnvelopeKind.LOGS_NOTIFICATION, item.notification(), received_at=START, is_fixture=True
        )
    return ingest, created


async def test_finality_is_tracked_finalized_and_dropped_after_grace(live_sessions):
    state = ObserverState(live_sessions)
    _, created = await _ingest_scenario_creations(live_sessions)
    clock = ManualClock()
    signatures = [item.signature for item in created]
    statuses = {
        "value": [
            None if i == 0 else {"confirmationStatus": "finalized", "err": None}
            for i in range(len(signatures))
        ]
    }
    later = {"value": [None]}
    http = ScriptedHttp([statuses, later])
    rpc = RpcClient(
        http,
        "https://x.invalid",
        Budget(BudgetLimits()),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    tracked = await check_finality(rpc=rpc, state=state, commitment="confirmed", now=START)
    assert tracked.checked == 0  # first seen now: checked once it is older than 20 s
    first = await check_finality(
        rpc=rpc, state=state, commitment="confirmed", now=START + timedelta(seconds=30)
    )
    assert (first.finalized, first.still_pending, first.dropped) == (len(signatures) - 1, 1, 0)
    dropped = await check_finality(
        rpc=rpc, state=state, commitment="confirmed", now=START + timedelta(seconds=200)
    )
    assert dropped.dropped == 1  # unknown to the cluster after the grace period
    by_launch = await state.finality_by_launch()
    assert sorted(by_launch.values()).count(FinalityStatus.DROPPED) == 1
    assert len(http.requests) == 2  # one batched request per sweep


async def test_backfill_lists_once_skips_failed_and_seen_and_respects_the_cap(live_sessions):
    state = ObserverState(live_sessions)
    scenario = build_scenario(START)
    ingest, _ = await _ingest_scenario_creations(live_sessions)
    seen = scenario.items[0]  # already recorded through the subscription
    gap = [item for item in scenario.items if item.label.startswith("trade-A-")][:4]
    failed = next(item for item in scenario.items if item.failed)
    listing = [{"signature": item.signature, "err": None} for item in reversed(gap)] + [
        {"signature": failed.signature, "err": {"x": 1}},
        {"signature": seen.signature, "err": None},
    ]
    transactions = [gap[0].transaction(scenario.timestamp(gap[0])), None]
    http = ScriptedHttp([HttpReply(429, b"", {"Retry-After": "1"}), listing, *transactions])
    clock = ManualClock()
    budget = Budget(BudgetLimits(max_backfill_transactions=2))
    rpc = RpcClient(http, "https://x.invalid", budget, monotonic=clock.monotonic, sleep=clock.sleep)
    report = await backfill(
        rpc=rpc,
        budget=budget,
        ingest=ingest,
        state=state,
        checkpoint=Checkpoint("k", 1, "checkpoint-sig", START),
        network=NETWORK,
        program=PUMP_FUN_PROGRAM,
        commitment="confirmed",
        now=START,
        is_fixture=True,
    )
    assert http.requests[0]["params"][1]["until"] == "checkpoint-sig"
    assert report.listed == 6 and report.failed_skipped == 1 and report.already_seen == 1
    assert (report.fetched, report.not_found, report.not_fetched) == (1, 1, 2)
    assert report.unbounded is False
    assert budget.counters().rate_limited == 1
    assert ingest.stats.trades_recorded == 1


async def test_a_fatal_provider_answer_during_backfill_propagates(live_sessions):
    state = ObserverState(live_sessions)
    http = ScriptedHttp([HttpReply(403, b"")])
    clock = ManualClock()
    budget = Budget(BudgetLimits())
    rpc = RpcClient(http, "https://x.invalid", budget, monotonic=clock.monotonic, sleep=clock.sleep)
    with pytest.raises(RpcError) as raised:
        await backfill(
            rpc=rpc,
            budget=budget,
            ingest=DiscoveryIngest(SqlLaunchStore(live_sessions)),
            state=state,
            checkpoint=Checkpoint("k", 1, "c", START),
            network=NETWORK,
            program=PUMP_FUN_PROGRAM,
            commitment="confirmed",
            now=START,
            is_fixture=True,
        )
    assert raised.value.fatal
