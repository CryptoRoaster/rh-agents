"""The continuous pilot on the synthetic stream: ladder, reads, deep follows, pilot files.

Everything here is SYNTHETIC (no provider). The run uses the observer exactly as
an approved run would (run scope, method allow-list, rate caps, first 429
stops), with the frugal ladder choosing who is read and followed.
"""

import asyncio
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from src.solana.discovery.sql import account_snapshots, launches
from src.solana.evidence import schema_v4
from src.solana.live.combined import (
    CombinedConfig,
    CombinedMode,
    CombinedObserver,
    CombinedRefused,
)
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.depth import SELECTION_RULE, DepthRefused
from src.solana.live.depth_fixture import DepthHeliusFixturePort
from src.solana.live.ladder import LADDER_RULE, Stage
from src.solana.live.pilot import PilotOutput, PilotRefused
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import PumpPortalFixturePort, build_scenario
from src.solana.live.run import (
    FIXTURE_PILOT_DEPTH,
    FIXTURE_PILOT_LADDER,
    LIVE04,
    PILOT01_CAPS,
)
from src.solana.persistence import MIGRATIONS
from tests.solana.live_support import SimulatedClock

KEY = "FIXTURE-CONTINUOUS-PILOT"


def pilot_dir(tmp_path: Path) -> Path:
    parent = tmp_path / "pilots"
    parent.mkdir(mode=0o700)
    return parent / "run"


def pilot_run(
    sessions: Any, clock: SimulatedClock, out: Path, *, duration: float = 260
) -> CombinedObserver:
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    return CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key=KEY,
            duration_seconds=duration,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=5_000, requests=None),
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
            depth=FIXTURE_PILOT_DEPTH,
            ladder=FIXTURE_PILOT_LADDER,
            caps=PILOT01_CAPS,
            status_seconds=5,
            snapshot_seconds=30,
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


async def test_the_pilot_observes_through_its_ladder_end_to_end(live_sessions, tmp_path):
    clock = SimulatedClock()
    out = pilot_dir(tmp_path)
    run = pilot_run(live_sessions, clock, out)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 180)
    assert result.stop_reason == "DURATION_REACHED"

    journal = [json.loads(line) for line in (out / "ladder.jsonl").read_text().splitlines()]
    assert [item["seq"] for item in journal] == list(range(1, len(journal) + 1))
    reached = Counter(item["to"] for item in journal)
    assert reached["CLAIM_ONLY"] >= 1 and reached["PROBE"] >= 1

    # Only admitted launches were read at all: a launch that stayed CLAIM_ONLY has no read.
    stages = {item["launch_id"]: item["to"] for item in journal}
    admitted = {item["launch_id"] for item in journal if item["to"] == "PROBE"}
    reads = await _rows(live_sessions, account_snapshots)
    assert {str(row["launch_id"]) for row in reads} <= admitted

    # Deep follows are exactly the ladder's promotions, under its rule and slot bound.
    followed = await _rows(live_sessions, schema_v4.depth_followed)
    promoted = {
        item["launch_id"]
        for item in journal
        if item["to"] == "DEEP_FOLLOW" and item["from"] == "WATCH"
    }
    assert {str(row["launch_id"]) for row in followed} == promoted
    assert {row["rule"] for row in followed} <= {LADDER_RULE}
    assert run.ladder is not None and run.ladder.closed
    assert not any(
        track.stage in {Stage.PROBE, Stage.WATCH, Stage.DEEP_FOLLOW}
        for track in run.ladder.tracks.values()
    )
    assert set(stages.values()) <= {stage.value for stage in Stage}

    status = json.loads((out / "observer-status.json").read_text())
    assert status["final"] is True
    assert status["trade_release"] == "NOT_GRANTED"
    assert status["label"].startswith("SYNTHETIC_PILOT_FIXTURE")  # never shown as live
    assert status["mode"] == "FIXTURE"
    assert status["helius"]["reserved_credits"] <= status["helius"]["run_credit_cap"]
    assert status["pilot"]["snapshots"] >= 2 and not status["pilot"]["snapshot_errors"]
    snapshots = sorted((out / "snapshots").glob("bundle-*.json"))
    assert 1 <= len(snapshots) <= 3
    bundle = json.loads(snapshots[-1].read_text())
    assert bundle["format"] and len(bundle["launches"]) >= 1
    assert oct(os.stat(out).st_mode & 0o777) == "0o700"
    assert all(oct(os.stat(path).st_mode & 0o777) == "0o600" for path in out.rglob("*.json*"))
    # The ladder issued its own check/watch reads, batched.
    assert status["pilot"]["ladder_reads"] >= 1


def test_a_pilot_never_reuses_its_directory(tmp_path):
    out = pilot_dir(tmp_path)
    PilotOutput.create(out)
    with pytest.raises(PilotRefused):
        PilotOutput.create(out)
    with pytest.raises(PilotRefused):
        PilotOutput.create(Path(__file__).resolve().parent / "pilot-in-repo")


def test_the_ladder_and_its_depth_rule_go_together():
    base: dict[str, Any] = {
        "mode": CombinedMode.FIXTURE,
        "approval_key": KEY,
        "duration_seconds": 260,
        "run_limits": {Provider.HELIUS_FREE: PeriodLimits(credits=5_000)},
        "run_scope": True,
    }
    with pytest.raises(CombinedRefused):
        CombinedConfig(**base, depth=FIXTURE_PILOT_DEPTH)  # the ladder rule, no ladder
    from dataclasses import replace

    with pytest.raises(CombinedRefused):
        CombinedConfig(
            **base,
            depth=replace(FIXTURE_PILOT_DEPTH, selection=SELECTION_RULE),
            ladder=FIXTURE_PILOT_LADDER,
        )
    with pytest.raises(CombinedRefused):  # the ladder never paces past the run cap
        CombinedConfig(
            **base | {"run_limits": {Provider.HELIUS_FREE: PeriodLimits(credits=100)}},
            depth=FIXTURE_PILOT_DEPTH,
            ladder=FIXTURE_PILOT_LADDER,
        )
    with pytest.raises(DepthRefused):
        replace(FIXTURE_PILOT_DEPTH, discovery_seconds=5_401)
    with pytest.raises(DepthRefused):
        replace(FIXTURE_PILOT_DEPTH, selection="anything")
    # Without the ladder the 45-minute discovery bound is unchanged.
    with pytest.raises(DepthRefused):
        replace(FIXTURE_PILOT_DEPTH, selection=SELECTION_RULE, discovery_seconds=2_701)


async def test_launches_table_is_only_written_by_claims(live_sessions, tmp_path):
    """The ladder decides, it never invents a launch: every tracked id is a stored claim."""
    clock = SimulatedClock()
    out = pilot_dir(tmp_path)
    run = pilot_run(live_sessions, clock, out, duration=120)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    stored = {row["id"] for row in await _rows(live_sessions, launches)}
    assert run.ladder is not None and set(run.ladder.tracks) <= stored
