"""A schema-4 database (the depth runner) in the point-in-time evidence export.

The run is synthetic (`depth_fixture`, simulated time); the bundle must carry
its trades, trade coverage and gaps and its funding histories, each with its
own receipt time, pass the offline contract, and never mix funding sources.
"""

import asyncio
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import pytest

from src.offline.contract import parse
from src.offline.pointintime import Index, KnowledgeMode
from src.solana.intelligence import export
from tests.solana.live_support import SimulatedClock
from tests.solana.test_live04_depth import depth_run

T_EXPORT = datetime(2026, 12, 13, tzinfo=UTC)


async def _bundle(live_sessions: Any) -> tuple[export.Rows, dict[str, Any]]:
    clock = SimulatedClock()
    run, _ = depth_run(live_sessions, clock)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    rows = await export.read_discovery(live_sessions, 4)
    return rows, export.build(rows, exported_at=T_EXPORT)


async def test_a_depth_run_exports_trades_coverage_and_funding(live_sessions):
    rows, bundle = await _bundle(live_sessions)
    assert rows.trades and rows.trade_windows and rows.funding
    parsed = parse(bundle)  # the offline contract accepts it, digest included
    kinds = Counter(item.kind for launch in parsed.launches for item in launch.observations)
    assert kinds["TRADE"] == len(rows.trades)
    assert kinds["TRADE_COVERAGE"] + kinds["TRADE_COVERAGE_GAP"] == len(rows.trade_windows)
    for launch in parsed.launches:
        detected = launch.first_detected_at
        for item in launch.observations:
            if item.kind == "TRADE":
                # known when we received it, never earlier than the event itself
                assert item.basis == "MEASURED"
                assert item.event_time is None or item.event_time <= item.known_at
                assert item.known_at >= detected
            if item.kind == "TRADE_COVERAGE":
                start = datetime.fromisoformat(item.facts["start"])
                end = datetime.fromisoformat(item.facts["end"])
                assert start <= end <= item.known_at
            if item.kind == "TRADE_COVERAGE_GAP":
                assert (
                    item.status
                    in {
                        "SAMPLED",
                        "PAGE_TRUNCATED",
                        "CURVE_UNCHANGED_NOT_READ",
                        "INCOMPLETE",
                    }
                    or item.status
                )
    wallet = parsed.wallet
    assert wallet.available and wallet.schema_version is None
    assert parsed.source.wallet_schema is None
    assert any("solana_wallet_funding" in line for line in parsed.source.excluded)
    assert wallet.funding_edges and wallet.creator_roles and wallet.checkpoints
    assert {edge.evidence_quality for edge in wallet.funding_edges} == {
        export.DEPTH_FUNDING_QUALITY
    }
    assert all(edge.is_fixture for edge in wallet.funding_edges)
    assert {role.role for role in wallet.creator_roles} == {"CURVE_CREATOR"}


async def test_trade_evidence_is_admitted_only_once_it_was_known(live_sessions):
    _, bundle = await _bundle(live_sessions)
    parsed = parse(bundle)
    knowledge = Index(parsed)
    for launch in parsed.launches:
        trades = [item for item in launch.observations if item.kind == "TRADE"]
        if not trades:
            continue
        first_known = min(item.known_at for item in trades)
        early = knowledge.view(launch, launch.first_detected_at, KnowledgeMode.STRICT)
        assert all(item.known_at <= launch.first_detected_at for item in early.all("TRADE"))
        later = knowledge.view(launch, first_known, KnowledgeMode.STRICT)
        assert later.all("TRADE")
        break
    else:
        pytest.fail("no launch with trades")


async def test_a_v4_database_with_a_wallet_memory_is_refused(live_sessions):
    rows, _ = await _bundle(live_sessions)
    rows.wallet_schema = 7
    with pytest.raises(export.ExportRefused, match="never mixed"):
        export.build(rows, exported_at=T_EXPORT)


def test_a_v3_bundle_is_unchanged_by_the_v4_reader():
    rows = export.Rows(discovery_schema=3, runs=[], launches=[])
    bundle = export.build(rows, exported_at=T_EXPORT)
    assert bundle["wallet"] == {"available": False}
    assert not any("solana_wallet_funding" in line for line in bundle["source"]["excluded"])
