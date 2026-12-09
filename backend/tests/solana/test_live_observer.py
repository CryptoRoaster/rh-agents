"""The observer end to end on the labelled synthetic stream (no network).

The fixture ports serve the same live code path a provider would: the
subscription drops once, the backfill recovers the lost frames (after a 429),
finality checks run, scores and outcome windows are written, and the run stops
at its duration. A sped-up clock keeps the 7-minute timeline to seconds.
"""

import asyncio
from collections import Counter

import pytest
from sqlalchemy import select

from src.solana.discovery.sql import SqlLaunchStore, outcome_windows, scores
from src.solana.live.budget import BudgetLimits
from src.solana.live.fixture import FixtureHttpPort, FixtureWsPort, build_scenario
from src.solana.live.observer import Observer, ObserverConfig, ObserverMode, ObserverRefused
from src.solana.live.state import LedgerRefused, ObserverState
from tests.solana.live_support import ScaledClock

FACTOR = 60


def observer(
    sessions, clock, *, duration, key="fixture-test", limits=None, mode=ObserverMode.FIXTURE
):
    scenario = build_scenario(clock.start)
    ws = FixtureWsPort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    return Observer(
        ObserverConfig(
            mode=mode,
            budget_key=key,
            provider_host="fixture://in-process",
            duration_seconds=duration,
            idle_timeout=duration + 60,
        ),
        sessions=sessions,
        limits=limits or BudgetLimits(),
        ws_port=ws,
        ws_url="fixture://in-process",
        http_port=FixtureHttpPort(scenario, ws),
        http_url="fixture://in-process",
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


async def test_a_fixture_run_end_to_end(live_sessions):
    clock = ScaledClock(FACTOR)
    run = observer(live_sessions, clock, duration=420)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 60)
    assert result.stop_reason == "DURATION_REACHED"

    launches = {r.symbol: r for r in await SqlLaunchStore(live_sessions).launches()}
    assert set(launches) == {"FXA", "FXB", "FXC", "FXD", "FXE", "FXF"}  # G and H failed
    assert all(r.is_fixture for r in launches.values())
    assert launches["FXD"].phase.value == "MIGRATED"

    stats = result.stats
    assert stats["ingest"]["duplicate_events"] >= 1  # B's creation delivered twice
    assert stats["ingest"]["failed_transactions_skipped"] >= 1  # H
    assert stats["ws_events"]["frame_not_json"] == 1
    budget = stats["budget"]
    assert budget["reconnects"] >= 1 and budget["rate_limited"] == 1
    assert set(budget["rpc_by_method"]) == {
        "getSignaturesForAddress",
        "getTransaction",
        "getSignatureStatuses",
    }
    (recovery,) = stats["backfill"]
    assert recovery["fetched"] == 4 and recovery["failed_skipped"] == 1  # E's creation among them
    assert recovery["not_fetched"] == 0 and recovery["unbounded"] is False

    state = ObserverState(live_sessions)
    finality = Counter((await state.finality_by_launch()).values())
    assert finality["DROPPED"] == 1 and finality["FINALIZED"] == 5
    (stored_run,) = await state.runs()
    assert stored_run.stop_reason == "DURATION_REACHED" and stored_run.stopped_at is not None
    assert stored_run.is_fixture and stored_run.mode == "FIXTURE"
    assert (
        await state.checkpoint("mainnet-beta:6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P:confirmed")
    ) is not None

    async with live_sessions() as session:
        rows = (await session.execute(select(scores.c.launch_id, scores.c.evidence_quality))).all()
        windows = (
            await session.execute(
                select(
                    outcome_windows.c.launch_id,
                    outcome_windows.c.window_seconds,
                    outcome_windows.c.status,
                )
            )
        ).all()
    assert rows, "score snapshots were stored"
    quality = {launch_id: q for launch_id, q in rows}
    assert quality[launches["FXF"].id] == "LOW"  # disagreeing quote fields, dropped signature
    five = {launch_id: status for launch_id, seconds, status in windows if seconds == 300}
    assert five[launches["FXA"].id] == "MEASURED"
    assert five[launches["FXC"].id] == "NO_ACTIVITY"  # the illiquid candidate is kept
    assert five[launches["FXD"].id] == "CURVE_CLOSED"
    assert len(windows) == 6 * 7  # every candidate keeps every window


async def test_a_restart_resumes_budget_and_checkpoint_and_records_no_duplicates(live_sessions):
    first = observer(live_sessions, ScaledClock(FACTOR), duration=60)
    done = await asyncio.wait_for(first.run(asyncio.Event()), 30)
    spent = done.stats["budget"]["rpc_requests"]
    before = len(await SqlLaunchStore(live_sessions).launches())

    second = observer(live_sessions, ScaledClock(FACTOR), duration=40)
    again = await asyncio.wait_for(second.run(asyncio.Event()), 30)
    assert again.stats["budget"]["rpc_requests"] >= spent  # counted on, not reset
    assert again.stats["backfill"], "a restart with a checkpoint backfills first"
    assert again.stats["ingest"]["launches_new"] == 0  # the replayed creations are duplicates
    assert len(await SqlLaunchStore(live_sessions).launches()) == before
    assert len(await ObserverState(live_sessions).runs()) == 2


async def test_an_exhausted_budget_stops_fail_closed_and_stays_closed(live_sessions):
    limits = BudgetLimits(max_ws_messages=12)
    run = observer(live_sessions, ScaledClock(FACTOR), duration=300, key="tight", limits=limits)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)
    assert result.stop_reason == "BUDGET_EXHAUSTED:WS_MESSAGES_EXHAUSTED"
    assert result.stats["budget"]["ws_messages"] == 12
    row = await ObserverState(live_sessions).budget_row("tight")
    assert row is not None and row["exhausted"] == "WS_MESSAGES_EXHAUSTED"
    with pytest.raises(LedgerRefused):
        await observer(
            live_sessions, ScaledClock(FACTOR), duration=10, key="tight", limits=limits
        ).run(asyncio.Event())


async def test_a_stop_request_ends_the_run_cleanly(live_sessions):
    stop = asyncio.Event()
    run = observer(live_sessions, ScaledClock(FACTOR), duration=600)
    task = asyncio.create_task(run.run(stop))
    await asyncio.sleep(0.3)
    stop.set()
    result = await asyncio.wait_for(task, 30)
    assert result.stop_reason == "STOP_REQUESTED"
    (stored,) = await ObserverState(live_sessions).runs()
    assert stored.stop_reason == "STOP_REQUESTED" and stored.ws_state == "STOPPED"


async def test_fixture_and_live_data_never_share_a_database(live_sessions):
    await asyncio.wait_for(
        observer(live_sessions, ScaledClock(FACTOR), duration=20).run(asyncio.Event()), 30
    )
    live = observer(
        live_sessions, ScaledClock(FACTOR), duration=20, key="live", mode=ObserverMode.LIVE_OBSERVE
    )
    with pytest.raises(ObserverRefused, match="fixture"):
        await live.run(asyncio.Event())


def test_configuration_is_refused_outside_its_bounds():
    with pytest.raises(ObserverRefused):
        ObserverConfig(ObserverMode.FIXTURE, "k", "h", 10, commitment="processed")
    with pytest.raises(ObserverRefused):
        ObserverConfig(ObserverMode.FIXTURE, "k", "h", 0)
