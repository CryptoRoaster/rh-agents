"""OFFLINE_DEMO: the recorded stream, end to end, persisted on the isolated store.

The stream is SYNTHETIC (see `fixture_builder`). This proves the pipeline —
detection, phase, duplicates, score, UNKNOWN handling, storage, metrics —
not anything about real Solana launches.
"""

import json
import os
from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from src.solana.demo import main, run_stream, score_all
from src.solana.discovery.models import LaunchPhase
from src.solana.discovery.sql import _IDENTIFIER, SCHEMA, create_schema
from src.solana.metrics import discovery_metrics
from src.solana.outcomes import OutcomeStatus, plan_outcome_windows
from src.solana.programs import LaunchSource
from src.solana.scoring import Priority, ScoreConfig
from tests.solana.fixture_builder import FIXTURE_PATH, LABEL, key, render


def test_fixtures_are_reproducible_and_labelled():
    assert FIXTURE_PATH.read_text() == render()
    stream = json.loads(FIXTURE_PATH.read_text())
    assert stream["fixture"] == LABEL and "SYNTHETIC" in LABEL


async def test_the_stream_end_to_end_on_the_sql_store(stream, sql_store):
    ingest = await run_stream(stream, sql_store, is_fixture=True)
    now = datetime.fromisoformat(stream["now"])
    launches, scores = await score_all(sql_store, now=now, config=ScoreConfig())
    by_mint = {record.mint: record for record in launches}
    scored = {score.launch_id: score for score in scores}

    # New tokens detected, one per curve, all marked as fixtures.
    assert len(launches) == 7 and all(record.is_fixture for record in launches)
    assert {record.source for record in launches} == set(LaunchSource)

    # Launch phase captured and advanced by later events.
    assert by_mint[key("mint-A")].phase == LaunchPhase.BONDING_CURVE
    assert by_mint[key("mint-C")].phase == LaunchPhase.MIGRATED
    assert by_mint[key("mint-G")].phase == LaunchPhase.CURVE_COMPLETE

    # Duplicates recognised: the replayed creation, and every second carrier.
    assert ingest.stats.duplicate_events == 1 and ingest.stats.carrier_echoes == 17
    assert ingest.stats.duplicate_launches == 0

    # Faults counted, nothing invented from them.
    assert ingest.stats.failed_transactions_skipped == 1
    assert ingest.stats.payload_errors == 1
    assert ingest.stats.decode_errors == {"PUMP_FUN": 1}
    # The fixture's extra event is one the pinned IDL names but discovery ignores.
    assert ingest.stats.undecoded_events == {}
    assert ingest.stats.ignored_events == {"PUMP_FUN:SetParamsEvent": 1}
    assert ingest.stats.refusals == {"DBC_MINT_INSTRUCTION_MISMATCH": 1}
    assert ingest.stats.orphan_trades == 1
    assert key("mint-H") not in by_mint and key("mint-J") not in by_mint

    # 5D score computed; UNKNOWN handled as UNKNOWN.
    a = scored[by_mint[key("mint-A")].id]
    assert a.unknown == () and a.total == 60 and a.priority == Priority.MEDIUM
    unresolved = next(record for record in launches if record.mint is None)
    assert unresolved.source == LaunchSource.RAYDIUM_LAUNCHLAB
    assert unresolved.created_at is None and unresolved.detection_latency_ms is None
    assert scored[unresolved.id].priority == Priority.UNSCORED
    d = by_mint[key("mint-D")]
    assert d.price is None and "VIRTUAL_QUOTE_RESERVES_DISAGREE" in d.flags

    # Observations stored: scores and outcome windows persist; windows stay PENDING.
    await sql_store.save_scores(scores)
    windows = [window for record in launches for window in plan_outcome_windows(record)]
    assert await sql_store.save_outcome_windows(windows) == 49  # 7 launches x 7 windows
    assert await sql_store.save_outcome_windows(windows) == 0  # planned once
    stored = await sql_store.outcome_windows()
    assert len(stored) == 49 and {window.status for window in stored} == {OutcomeStatus.PENDING}
    assert await sql_store.score_count() == 7

    # Measured, from the records.
    metrics = discovery_metrics(
        launches,
        ingest.stats,
        scores,
        window_start=datetime.fromisoformat(stream["t0"]),
        window_end=now,
        bucket=timedelta(minutes=2),
    )
    assert metrics.launches == 7 and metrics.by_source == {
        "METEORA_DBC": 1,
        "PUMP_FUN": 4,
        "RAYDIUM_LAUNCHLAB": 2,
    }
    assert (metrics.latency.measured, metrics.latency.unknown) == (6, 1)
    assert metrics.latency.median_ms == 10_000 and metrics.latency.p90_ms == 120_000
    assert (metrics.latency.under_30s, metrics.latency.under_60s) == (4, 5)
    assert metrics.requests == {"rpc_requests": 0, "http_requests": 0}
    assert metrics.phases == {"BONDING_CURVE": 5, "CURVE_COMPLETE": 1, "MIGRATED": 1}
    assert metrics.missing_fields["mint"] == 1 and metrics.fixture_launches == 7


async def test_the_demo_command_prints_a_labelled_report(capsys):
    assert await main(["--stream", str(FIXTURE_PATH)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "SYNTHETIC" in report["label"] and len(report["launches"]) == 7
    assert report["metrics"]["requests"] == {"rpc_requests": 0, "http_requests": 0}
    assert report["outcome_windows_planned"] == 49


HOSTILE = 'x"; DROP SCHEMA public; --'


def test_schema_names_are_plain_identifiers_only():
    assert _IDENTIFIER.fullmatch(HOSTILE) is None
    assert _IDENTIFIER.fullmatch("test_solana_0123abcd") is not None


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="PostgreSQL DDL")
async def test_create_schema_refuses_a_hostile_schema_name_on_postgresql():
    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"],
        execution_options={"schema_translate_map": {SCHEMA: HOSTILE}},
    )
    try:
        with pytest.raises(ValueError):
            async with engine.begin() as connection:
                await create_schema(connection)
    finally:
        await engine.dispose()
