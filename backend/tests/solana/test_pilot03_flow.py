"""PILOT03's rules on the synthetic stream: paced budget, late plan, merged reads.

Everything here is SYNTHETIC (no provider). The same observer as an approved
run, with the v2 ladder, the v3 depth collection and merged pass reads.
"""

import asyncio
import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from sqlalchemy import select

from src.solana.discovery.sql import account_snapshots
from src.solana.evidence import schema_v4
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.depth_fixture import DepthHeliusFixturePort
from src.solana.live.pilot import PilotOutput
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import PumpPortalFixturePort, build_scenario
from src.solana.live.run import (
    FIXTURE_PILOT03_DEPTH,
    FIXTURE_PILOT03_LADDER,
    FIXTURE_PILOT03_OPTIONS,
    FIXTURE_PILOT_DEPTH,
    FIXTURE_PILOT_LADDER,
    LIVE04,
    PILOT01_CAPS,
)
from src.solana.persistence import MIGRATIONS
from tests.solana.live_support import SimulatedClock

KEY = "FIXTURE-PILOT03-FLOW"


def _dir(tmp_path: Path, name: str) -> Path:
    parent = tmp_path / f"pilots-{name}"
    parent.mkdir(mode=0o700)
    return parent / "run"


def observer(
    sessions: Any, clock: SimulatedClock, out: Path, *, v3: bool, duration: float = 260
) -> CombinedObserver:
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    options = (
        replace(FIXTURE_PILOT03_OPTIONS, snapshot_seconds=30).combined()
        if v3
        else {"status_seconds": 5, "snapshot_seconds": 30}
    )
    return CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key=KEY,
            duration_seconds=duration,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=2_000, requests=1_500),
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=1_000),
            },
            pass_seconds=5,
            heartbeat_seconds=1,
            min_reconnect_seconds=0.5,
            run_scope=True,
            allowed_methods=LIVE04.allowed_methods,
            helius_attempts_per_second=5,
            helius_credit_rate=(2_000, 300.0),
            stop_on_helius_exhausted=True,
            stop_on_rate_limited=True,
            single_run=True,
            depth=FIXTURE_PILOT03_DEPTH if v3 else FIXTURE_PILOT_DEPTH,
            ladder=FIXTURE_PILOT03_LADDER if v3 else FIXTURE_PILOT_LADDER,
            caps=PILOT01_CAPS,
            **options,
        ),
        sessions=clock.track(sessions),
        pilot=PilotOutput.create(out),
        schema=len(MIGRATIONS),
        ws_port=ws,
        ws_url=PUMPPORTAL_URL,
        http_port=DepthHeliusFixturePort(scenario, ws),
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


async def _rows(sessions: Any, table: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(select(table))).mappings())


async def test_the_paced_pilot_captures_trades_and_misses_no_window_silently(
    live_sessions, tmp_path
):
    clock = SimulatedClock()
    out = _dir(tmp_path, "v3")
    run = observer(live_sessions, clock, out, v3=True)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 240)
    assert result.stop_reason == "DURATION_REACHED"
    assert run.budget is not None and run.depth is not None

    tasks = await _rows(live_sessions, schema_v4.depth_tasks)
    states = Counter((row["need"], row["state"]) for row in tasks)
    # Nothing is planned that was already out of reach at the promotion: an
    # early observation of a launch promoted minutes later is NOT_PLANNED,
    # never a missed deadline.
    assert not any(
        state == "MISSED_DEADLINE" and kind == "EARLY_OBSERVATION" for kind, state in states
    )
    # Every followed launch has a trade window at once (the catch-up).
    followed = await _rows(live_sessions, schema_v4.depth_followed)
    assert followed, "the ladder promoted at least one launch"
    catch_up = [
        row
        for row in tasks
        if row["need"] == "TRADE_ACTIVITY" and (row["detail"] or {}).get("label") == "CATCH_UP"
    ]
    assert {row["launch_id"] for row in catch_up} == {row["launch_id"] for row in followed}
    # Trades were captured through the decoder (not inferred from silence).
    trades = await _rows(live_sessions, schema_v4.trade_observations)
    assert any(row["source"] != "PUMPPORTAL_STREAM" for row in trades), (
        "the catch-up windows fetched and decoded transactions"
    )

    # Within the pace, the caps and the plan; nothing over-reserved at the end.
    assert run.helius_reserved <= run.budget.paced(clock.wall())
    assert run.helius_reserved <= 2_000 and run.helius_attempts <= 1_500
    assert not run.budget.reservations

    # Merged reads: no curve read twice in one pass for two purposes.
    reads = await _rows(live_sessions, account_snapshots)
    by_second = Counter(
        (row["launch_id"], row["kind"], row["read_at"].replace(microsecond=0)) for row in reads
    )
    assert max(by_second.values()) == 1

    status = json.loads((out / "observer-status.json").read_text())
    assert status["final"] is True and status["run_state"] == "STOPPED"
    timeline = status["timeline"]
    assert timeline["stopped_at"] is not None
    assert timeline["local_drain_seconds"] is not None
    assert timeline["drain_within_deadline"] is True
    pacing = status["pacing"]
    assert pacing["version"] == "paced-budget-v1" and pacing["reservations"] == 0
    assert status["trade_release"] == "NOT_GRANTED"


async def test_pilot02_rules_on_the_same_stream_show_its_defects(live_sessions, tmp_path):
    """The reference: PILOT02's rules (v1 ladder, v2 depth) on the same stream.

    Its early observations are planned for launches promoted minutes later and
    so miss their deadline, and its ladder reads a curve the outcome pass read
    in the same pass: the two defects PILOT03 removes (SIMULATED)."""
    clock = SimulatedClock()
    out = _dir(tmp_path, "v1")
    run = observer(live_sessions, clock, out, v3=False)
    await asyncio.wait_for(run.run(asyncio.Event()), 240)
    assert run.budget is None
    tasks = await _rows(live_sessions, schema_v4.depth_tasks)
    early = Counter(row["state"] for row in tasks if row["need"] == "EARLY_OBSERVATION")
    assert early and set(early) == {"MISSED_DEADLINE"}
    status = json.loads((out / "observer-status.json").read_text())
    # The stop fields are written before the final status (fixed for every run).
    assert status["timeline"]["stopped_at"] is not None
