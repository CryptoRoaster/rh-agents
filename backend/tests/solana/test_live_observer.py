"""The observer end to end on the labelled synthetic stream (no network).

The fixture ports serve the same live code path a provider would: the
subscription drops once, the backfill recovers the lost frames (after a 429),
finality checks run, scores and outcome windows are written, and the run stops
at its duration. A simulated clock runs the 7-minute timeline in virtual
time: it only moves when every task waits, so each run processes the same
frames before its deadline however fast the machine is.
"""

import asyncio
from collections import Counter

import pytest
from sqlalchemy import select

from src.solana.discovery.sql import (
    SqlLaunchStore,
    events,
    launches,
    outcome_windows,
    scores,
    trades,
)
from src.solana.live.budget import BudgetLimits
from src.solana.live.fixture import FixtureHttpPort, FixtureWsPort, build_scenario
from src.solana.live.observer import Observer, ObserverConfig, ObserverMode, ObserverRefused
from src.solana.live.state import LedgerRefused, ObserverState
from tests.solana.live_support import SimulatedClock

STREAM = "mainnet-beta:6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P:confirmed"


class CountingWs(FixtureWsPort):
    """The fixture port, counting connection attempts (refused ones too) and
    every frame it hands to the subscriber."""

    attempts = frames = 0

    async def connect(self, url, *, timeout_seconds):
        self.attempts += 1
        connection = await super().connect(url, timeout_seconds=timeout_seconds)
        receive = connection.recv

        async def counted():
            frame = await receive()
            self.frames += 1
            return frame

        connection.recv = counted
        return connection


def observer(
    sessions, clock, *, duration, key="fixture-test", limits=None, mode=ObserverMode.FIXTURE
):
    scenario = build_scenario(clock.start)
    sessions = clock.track(sessions)  # database work holds the simulated clock
    ws = CountingWs(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    run = Observer(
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
    run.fixture_ws = ws  # what the subscriber was offered, for the assertions
    return run


async def test_a_fixture_run_end_to_end(live_sessions):
    clock = SimulatedClock()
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
    assert (await state.checkpoint(STREAM)) is not None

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


async def _row_counts(sessions):
    async with sessions() as session:
        return {
            table.name: len((await session.execute(select(table))).all())
            for table in (launches, events, trades)
        }


async def test_a_restart_resumes_budget_and_checkpoint_and_records_no_duplicates(live_sessions):
    state = ObserverState(live_sessions)
    first = observer(live_sessions, SimulatedClock(), duration=60)
    done = await asyncio.wait_for(first.run(asyncio.Event()), 30)
    assert done.stop_reason == "DURATION_REACHED"
    spent = done.stats["budget"]
    # Virtual time: the first minute is always processed in full. E's creation
    # fell into the outage and came back through the backfill.
    symbols = {r.symbol for r in await SqlLaunchStore(live_sessions).launches()}
    assert symbols == {"FXA", "FXB", "FXC", "FXD", "FXE", "FXF"}
    stored = await state.budget_row("fixture-test")
    assert stored is not None and stored["counters"] == spent  # saved exactly as spent
    checkpoint = await state.checkpoint(STREAM)
    assert checkpoint is not None
    before = await _row_counts(live_sessions)

    second = observer(live_sessions, SimulatedClock(), duration=40)
    again = await asyncio.wait_for(second.run(asyncio.Event()), 30)
    assert again.stop_reason == "DURATION_REACHED"
    budget = again.stats["budget"]
    # Counted on, not reset, and nothing booked twice: the second run adds
    # exactly its own frames, connections and requests to the first run's.
    ws = second.fixture_ws
    assert budget["ws_messages"] == spent["ws_messages"] + ws.frames
    assert budget["ws_connections"] == spent["ws_connections"] + ws.attempts
    assert budget["reconnects"] == spent["reconnects"] + again.stats["ws_events"]["reconnect"]
    assert budget["rate_limited"] == spent["rate_limited"] + 1  # the fixture's one 429
    assert budget["rpc_requests"] > spent["rpc_requests"]  # the restart's own backfill
    assert sum(budget["rpc_by_method"].values()) == budget["rpc_requests"]
    assert (await state.budget_row("fixture-test"))["counters"] == budget
    # The restart backfilled from the stored checkpoint before anything else.
    assert again.stats["backfill"], "a restart with a checkpoint backfills first"
    assert again.stats["ingest"]["launches_new"] == 0  # the replayed creations are duplicates
    assert again.stats["ingest"]["duplicate_events"] > 0
    assert await _row_counts(live_sessions) == before  # no launch, event or trade twice
    # The checkpoint never moves back to the replayed, older slots.
    resumed = await state.checkpoint(STREAM)
    assert resumed is not None and resumed.last_slot == checkpoint.last_slot
    runs = await state.runs()
    assert len(runs) == 2 and all(run.stop_reason == "DURATION_REACHED" for run in runs)


async def test_the_same_restart_gives_the_same_result_every_time(live_sessions):
    """Determinism: the outcome of a run depends on virtual time only."""
    outcomes = []
    for key in ("first", "second"):
        clock = SimulatedClock()
        result = await asyncio.wait_for(
            observer(live_sessions, clock, duration=60, key=key).run(asyncio.Event()), 30
        )
        outcomes.append(
            (
                result.stop_reason,
                clock.now,
                result.stats["ws_events"],
            )
        )
    first, second = outcomes
    # The second run replays into the same database: everything is a duplicate,
    # but the frames it read and the moment it stopped are identical.
    assert first[0] == second[0] == "DURATION_REACHED"
    assert first[1] == second[1] and first[2] == second[2]


async def test_an_exhausted_budget_stops_fail_closed_and_stays_closed(live_sessions):
    limits = BudgetLimits(max_ws_messages=12)
    clock = SimulatedClock()
    run = observer(live_sessions, clock, duration=300, key="tight", limits=limits)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)
    assert result.stop_reason == "BUDGET_EXHAUSTED:WS_MESSAGES_EXHAUSTED"
    assert clock.pending == 0
    assert result.stats["budget"]["ws_messages"] == 12
    row = await ObserverState(live_sessions).budget_row("tight")
    assert row is not None and row["exhausted"] == "WS_MESSAGES_EXHAUSTED"
    with pytest.raises(LedgerRefused):
        await observer(
            live_sessions, SimulatedClock(), duration=10, key="tight", limits=limits
        ).run(asyncio.Event())


async def test_a_stop_request_ends_the_run_cleanly(live_sessions):
    stop = asyncio.Event()
    clock = SimulatedClock()
    run = observer(live_sessions, clock, duration=600)
    task = asyncio.create_task(run.run(stop))
    await asyncio.wait_for(clock.park_at(18), 30)  # a stop request 18 s into the run
    stop.set()
    clock.resume()
    result = await asyncio.wait_for(task, 30)
    assert result.stop_reason == "STOP_REQUESTED"
    assert clock.pending == 0
    (stored,) = await ObserverState(live_sessions).runs()
    assert stored.stop_reason == "STOP_REQUESTED" and stored.ws_state == "STOPPED"


async def test_fixture_and_live_data_never_share_a_database(live_sessions):
    await asyncio.wait_for(
        observer(live_sessions, SimulatedClock(), duration=20).run(asyncio.Event()), 30
    )
    live = observer(
        live_sessions, SimulatedClock(), duration=20, key="live", mode=ObserverMode.LIVE_OBSERVE
    )
    with pytest.raises(ObserverRefused, match="fixture"):
        await live.run(asyncio.Event())


def test_configuration_is_refused_outside_its_bounds():
    with pytest.raises(ObserverRefused):
        ObserverConfig(ObserverMode.FIXTURE, "k", "h", 10, commitment="processed")
    with pytest.raises(ObserverRefused):
        ObserverConfig(ObserverMode.FIXTURE, "k", "h", 0)
