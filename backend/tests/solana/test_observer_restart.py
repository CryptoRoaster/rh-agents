"""Restart and crash recovery of the cost-optimised observer, in simulated time.

`discovery-live` runs this observer. A live run can be stopped (duration,
signal, stop file) or die (power, crash), and then be started again under the
same approval. These tests pin what such a restart must do:

- the approval's run budget is counted on, never reset, and every Helius
  request is in the ledger exactly once, sent or not;
- a run that died keeps its budget lease until its heartbeat is stale, so a
  second process can never spend the same approval side by side;
- replayed discovery messages are duplicates: no launch, claim or event is
  stored twice;
- an exhausted run budget refuses the restart before anything is sent.
"""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from src.solana.discovery.sql import events, launches, observer_runs, provider_claims
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver, CombinedRefused
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.enrichment import EnrichmentCaps
from src.solana.live.ledger import ledger_rows
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import (
    HeliusFixturePort,
    PumpPortalFixturePort,
    build_scenario,
)
from src.solana.live.state import LEASE_SECONDS, LedgerRefused
from tests.solana.live_support import START, SimulatedClock
from tests.solana.test_live_observer import observer

KEY = "FIXTURE-RESTART"


def combined(sessions, clock, *, duration, key=KEY, helius_credits=500, ws_messages=1000):
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = HeliusFixturePort(scenario, ws)
    run = CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key=key,
            duration_seconds=duration,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=helius_credits),
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=ws_messages),
            },
            caps=EnrichmentCaps(
                holders_min_age=timedelta(0),
                holders_sample_per_mille=1000,
                latency_sample_per_mille=1000,
                latency_samples=2,
            ),
            pass_seconds=2,
            heartbeat_seconds=0.5,
            min_reconnect_seconds=0.5,
        ),
        sessions=clock.track(sessions),
        ws_port=ws,
        ws_url=PUMPPORTAL_URL,
        http_port=http,
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return run, ws, http


async def run_rows(sessions, provider, period):
    rows = [
        r
        for r in await ledger_rows(sessions)
        if r["provider"] == provider.value and r["period"] == period
    ]
    assert len(rows) == 1, rows
    return rows[0]


async def stored_counts(sessions):
    async with sessions() as session:
        return {
            table.name: (await session.execute(select(func.count()).select_from(table))).scalar()
            for table in (launches, events, provider_claims)
        }


async def symbols(sessions):
    async with sessions() as session:
        return set((await session.execute(select(launches.c.symbol))).scalars())


async def test_a_restart_counts_on_and_books_every_request_once(live_sessions):
    first, _, http1 = combined(live_sessions, SimulatedClock(), duration=40)
    done = await asyncio.wait_for(first.run(asyncio.Event()), 30)
    assert done.stop_reason == "DURATION_REACHED"
    helius1 = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    pumpportal1 = await run_rows(live_sessions, Provider.PUMPPORTAL_FREE, "RUN")
    assert helius1["requests"] == len(http1.calls) + first.timeline["helius_charged_not_sent"]
    assert helius1["requests"] > 0 and pumpportal1["ws_messages"] > 0
    before = await stored_counts(live_sessions)

    second, _, http2 = combined(live_sessions, SimulatedClock(), duration=20)
    again = await asyncio.wait_for(second.run(asyncio.Event()), 30)
    assert again.stop_reason == "DURATION_REACHED"
    helius2 = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    pumpportal2 = await run_rows(live_sessions, Provider.PUMPPORTAL_FREE, "RUN")
    # Counted on, not reset: the run rows hold both runs, each request once.
    sent = len(http1.calls) + len(http2.calls)
    not_sent = (
        first.timeline["helius_charged_not_sent"] + second.timeline["helius_charged_not_sent"]
    )
    assert helius2["requests"] == sent + not_sent
    assert helius2["credits_used"] >= helius1["credits_used"]
    frames2 = (
        again.stats["discovery_guard"]["ws_messages"] - done.stats["discovery_guard"]["ws_messages"]
    )
    assert frames2 > 0 and pumpportal2["ws_messages"] == pumpportal1["ws_messages"] + frames2
    # The in-memory guards resume from the stored ones as well.
    assert (
        again.stats["helius_guard"]["http_attempts"] >= done.stats["helius_guard"]["http_attempts"]
    )
    # Replayed discovery messages change nothing that was stored.
    assert again.stats["claims"]["launches_created"] == 0
    assert again.stats["claims"]["duplicate_claims"] > 0
    assert await stored_counts(live_sessions) == before


async def test_a_crashed_run_keeps_its_lease_until_its_heartbeat_is_stale(live_sessions):
    clock = SimulatedClock()
    crashed, _, http1 = combined(live_sessions, clock, duration=40)
    task = asyncio.create_task(crashed.run(asyncio.Event()))
    await asyncio.wait_for(clock.park_at(12), 30)
    task.cancel()  # the process dies between two steps: no stop, no final heartbeat
    with pytest.raises(asyncio.CancelledError):
        await task
    async with live_sessions() as session:
        (row,) = (await session.execute(select(observer_runs))).all()
    assert row.stopped_at is None and row.stop_reason is None
    charged = (await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN"))["requests"]
    assert charged == len(http1.calls) + crashed.timeline["helius_charged_not_sent"]
    before = await stored_counts(live_sessions)
    crashed_symbols = await symbols(live_sessions)

    # Still within the lease: a second process is refused before it sends anything.
    soon = SimulatedClock(start=START + timedelta(seconds=clock.now + 1))
    refused, ws_refused, http_refused = combined(live_sessions, soon, duration=20)
    with pytest.raises(LedgerRefused, match="in use by run"):
        await refused.run(asyncio.Event())
    assert ws_refused.connections == 0 and http_refused.calls == []

    # After the lease: the restart resumes the same approval's budget.
    stale = row.heartbeat_at.replace(tzinfo=START.tzinfo) + LEASE_SECONDS + timedelta(seconds=1)
    later = SimulatedClock(start=stale)
    resumed, _, http2 = combined(live_sessions, later, duration=20)
    result = await asyncio.wait_for(resumed.run(asyncio.Event()), 30)
    assert result.stop_reason == "DURATION_REACHED"
    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    assert helius["requests"] == (
        charged + len(http2.calls) + resumed.timeline["helius_charged_not_sent"]
    )
    # Only what came after the crash and inside the 20 s window is new (P7 is at 21 s).
    assert crashed_symbols == {"P1", "P2", "P3", "P4"}
    assert await symbols(live_sessions) == {"P1", "P2", "P3", "P4", "P5", "P6"}
    assert result.stats["claims"]["launches_created"] == 2
    assert result.stats["claims"]["duplicate_claims"] >= 4  # the replayed P1–P4
    after = await stored_counts(live_sessions)
    assert after["solana_launches"] == before["solana_launches"] + 2


async def test_an_exhausted_run_budget_refuses_the_restart_before_sending(live_sessions):
    clock = SimulatedClock()
    first, _, _ = combined(live_sessions, clock, duration=40, ws_messages=3)
    result = await asyncio.wait_for(first.run(asyncio.Event()), 30)
    assert result.stop_reason == "BUDGET_EXHAUSTED:PUMPPORTAL_FREE_RUN_WS_MESSAGES_EXHAUSTED"
    assert clock.pending == 0
    again, ws, http = combined(live_sessions, SimulatedClock(), duration=40, ws_messages=3)
    with pytest.raises(CombinedRefused, match="PumpPortal budget exhausted"):
        await again.run(asyncio.Event())
    assert ws.connections == 0 and http.calls == []
    # Another approval key is a separate run budget; it is not blocked by this one.
    other, _, _ = combined(
        live_sessions, SimulatedClock(), duration=5, key=f"FIXTURE-{uuid4().hex[:6]}"
    )
    assert (
        await asyncio.wait_for(other.run(asyncio.Event()), 30)
    ).stop_reason == "DURATION_REACHED"


@pytest.mark.parametrize("kind", ["observer", "combined"])
async def test_a_cancelled_pause_leaves_no_timer_behind(live_sessions, kind):
    """A run cancels its deadline task while that task still waits in `_pause`
    (when it stops for another reason first). The pause's own sleep must end
    with it, not outlive the run as an orphaned timer."""
    clock = SimulatedClock()
    if kind == "observer":
        run = observer(live_sessions, clock, duration=100)
    else:
        run, _, _ = combined(live_sessions, clock, duration=100)
    pause = asyncio.create_task(run._pause(100))
    await asyncio.wait_for(clock.park_at(10), 30)
    assert clock.pending == 1
    pause.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pause
    assert clock.pending == 0
