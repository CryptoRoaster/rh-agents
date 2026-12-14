"""depth-runner-v2 (LIVE05), end to end in simulated time; SYNTHETIC only.

What v2 adds over the LIVE04 runner and what these tests hold it to:

- a curve read right before every trade window's signature page (the
  observed state between two windows), recorded with the window and used
  for the "curve unchanged" decision; a failed read is never "unchanged";
- the pump.fun events of every fetched transaction, with the full trade
  layout (real reserves, fees, mode) and the mayhem parameters event raw;
- up to `max_mayhem_targeted` launches followed on purpose for their
  decoded mode (never more, never one whose read does not say mayhem);
- the creator's own holding in every holder read.

No provider is called; `src.solana.live.net` is never imported.
"""

import asyncio
import base64
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from src.solana.discovery.sql import account_snapshots
from src.solana.evidence import schema_v4
from src.solana.layouts import anchor_event_discriminator
from src.solana.live.depth import (
    MAYHEM_PARAMS_EVENT,
    MAYHEM_SELECTION_RULE,
    RUNNER_VERSION,
    RUNNER_VERSION_V2,
    SELECTION_RULE,
    DepthConfig,
    DepthRefused,
    event_details_from_transaction,
)
from src.solana.live.depth_fixture import DepthHeliusFixturePort, trades_of
from src.solana.live.enrichment import holder_facts
from src.solana.live.pumpportal_fixture import build_scenario, curve_account
from src.solana.live.run import LIVE04, LIVE05
from tests.solana.live_support import SimulatedClock
from tests.solana.test_live04_depth import SMALL, depth_run, rows

V2 = replace(
    SMALL,
    max_mayhem_targeted=2,
    window_curve_reads=True,
    event_details=True,
    creator_due_seconds=10,
)
PARAMS_BODY = bytes(range(48))


class MayhemPort(DepthHeliusFixturePort):
    """SYNTHETIC: every launch but the first two is a mayhem-mode curve, and each
    of its trades is followed by a mayhem parameters event."""

    def __init__(self, scenario: Any, ws: Any) -> None:
        super().__init__(scenario, ws)
        self.mayhem = {launch.label for launch in scenario.launches[2:]}

    def _account(self, address: str) -> dict[str, Any] | None:
        for launch in self.scenario.launches:
            if launch.label in self.mayhem and self._visible(launch) and address == launch.curve:
                overrides: dict[str, Any] = {"is_mayhem_mode": True}
                if visible := self._visible_trades(launch):
                    overrides |= {
                        "virtual_quote_reserves": visible[-1].virtual_quote,
                        "virtual_token_reserves": visible[-1].virtual_tokens,
                    }
                return curve_account(launch, complete=launch.completes, overrides=overrides)
        return super()._account(address)

    def _trade_transaction(self, trade: Any, launch: Any) -> dict[str, Any]:
        transaction = super()._trade_transaction(trade, launch)
        if launch.label in self.mayhem:
            event = anchor_event_discriminator(MAYHEM_PARAMS_EVENT) + PARAMS_BODY
            logs = transaction["meta"]["logMessages"]
            logs.insert(-1, "Program data: " + base64.b64encode(event).decode())
        return transaction


async def _snapshots(sessions: Any, purpose: str) -> list[Any]:
    async with sessions() as session:
        return list(
            (
                await session.execute(
                    select(account_snapshots).where(account_snapshots.c.purpose == purpose)
                )
            ).mappings()
        )


async def test_v2_reads_the_curve_before_every_trade_window(live_sessions):
    clock = SimulatedClock()
    run, http = depth_run(live_sessions, clock, depth=V2)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    assert result.stop_reason == "DURATION_REACHED"
    report = result.stats["depth"]["report"]
    assert report["runner"] == RUNNER_VERSION_V2

    windows = await rows(live_sessions, schema_v4.trade_windows)
    assert windows
    reads = await _snapshots(live_sessions, "DEPTH_WINDOW_CURVE")
    assert reads and {read["kind"] for read in reads} == {"CURVE"}
    for window in windows:
        metrics = window["metrics"]
        before = metrics["curve_before"]
        assert before["status"] in {"DECODED", "PROVIDER_ERROR", "NOT_STORED", "NO_LAUNCH"}
        if before["status"] == "DECODED":
            assert before["slot"] is not None and before["virtual_token_reserves"] is not None
        if metrics.get("curve_unchanged"):
            # Unchanged only on a fresh decoded read; trades stay UNKNOWN, never zero.
            assert before["status"] == "DECODED"
            assert metrics["trades"] is None and not window["complete"]
    assert sum(report["window_curve_reads"].values()) == len(windows)
    # Each window's read is reserved before it is sent, like every other read.
    helius = result.stats["depth"]["report"]["requests"]
    assert helius["getMultipleAccounts"] >= len(windows)


async def test_v2_keeps_the_full_trade_details_and_the_raw_mayhem_event(live_sessions):
    clock = SimulatedClock()
    run, _ = depth_run(live_sessions, clock, depth=V2, port=MayhemPort)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    windows = await rows(live_sessions, schema_v4.trade_windows)
    items = [
        item
        for window in windows
        if "events" in window["metrics"]
        for item in window["metrics"]["events"]["items"]
    ]
    assert items, "event details recorded"
    trades = [item for item in items if item["name"] == "TradeEvent" and "side" in item]
    assert trades
    for item in trades:
        for name in ("real_sol_reserves", "real_token_reserves", "fee", "fee_basis_points"):
            assert item[name].isdigit()
        assert isinstance(item["mayhem_mode"], bool)
    params = [item for item in items if item["name"] == MAYHEM_PARAMS_EVENT]
    assert params
    assert {item["body_hex"] for item in params} == {PARAMS_BODY.hex()}
    assert {item["body_bytes"] for item in params} == {len(PARAMS_BODY)}


async def test_v2_follows_mayhem_launches_on_purpose_within_its_cap(live_sessions):
    clock = SimulatedClock()
    run, http = depth_run(live_sessions, clock, depth=V2, port=MayhemPort)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    followed = await rows(live_sessions, schema_v4.depth_followed)
    rules = Counter(item["rule"] for item in followed)
    assert len(followed) <= V2.max_followed
    assert rules[SELECTION_RULE] <= V2.max_followed - V2.max_mayhem_targeted
    assert 1 <= rules[MAYHEM_SELECTION_RULE] <= V2.max_mayhem_targeted
    assert result.stats["depth"]["report"]["mayhem_targeted"] == rules[MAYHEM_SELECTION_RULE]
    # Every launch taken for its mode was read as mayhem before it was taken.
    async with live_sessions() as session:
        snapshots = list(
            (
                await session.execute(
                    select(
                        account_snapshots.c.launch_id,
                        account_snapshots.c.facts,
                        account_snapshots.c.read_at,
                    ).where(account_snapshots.c.kind == "CURVE")
                )
            ).mappings()
        )
    for item in followed:
        if item["rule"] != MAYHEM_SELECTION_RULE:
            continue
        before = [
            row["facts"]
            for row in snapshots
            if row["launch_id"] == item["launch_id"]
            and row["read_at"].replace(tzinfo=UTC) <= item["selected_at"].replace(tzinfo=UTC)
        ]
        assert before and all(facts.get("is_mayhem_mode") is True for facts in before if facts)
        detected = item["detected_at"].replace(tzinfo=UTC)
        selected = item["selected_at"].replace(tzinfo=UTC)
        assert (selected - detected).total_seconds() <= V2.mayhem_max_age_seconds


async def test_without_mayhem_curves_no_launch_is_taken_for_its_mode(live_sessions):
    clock = SimulatedClock()
    run, _ = depth_run(live_sessions, clock, depth=V2)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    followed = await rows(live_sessions, schema_v4.depth_followed)
    assert {item["rule"] for item in followed} == {SELECTION_RULE}
    assert len(followed) <= V2.max_followed - V2.max_mayhem_targeted


async def test_v2_reads_the_creator_early_and_its_holding_with_every_holder_read(live_sessions):
    clock = SimulatedClock()
    run, _ = depth_run(live_sessions, clock, depth=V2)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    holders = [item["facts"] for item in await _snapshots(live_sessions, "DEPTH_HOLDERS")]
    decoded = [facts for facts in holders if facts and "creator_holding" in facts]
    assert decoded
    for facts in decoded:
        assert facts["creator_holding"] in {"AMONG_LARGEST", "NOT_AMONG_LARGEST", "CREATOR_UNKNOWN"}
        if facts["creator_holding"] != "AMONG_LARGEST":
            assert facts["creator_held_share"] is None  # below the largest, never zero
    tasks = await rows(live_sessions, schema_v4.depth_tasks)
    wallet = [task for task in tasks if task["need"] == "WALLET_DEEPENING" and task["depth"] == 0]
    followed = {
        item["launch_id"]: item for item in await rows(live_sessions, schema_v4.depth_followed)
    }
    for task in wallet:
        detected = followed[task["launch_id"]]["detected_at"]
        assert (task["due_at"] - detected).total_seconds() >= V2.creator_due_seconds - 1


def test_holder_facts_name_the_creator_holding():
    from functools import partial
    from types import SimpleNamespace

    record: Any = SimpleNamespace(supply_raw=1_000_000, curve_account="CURVE", creator="CREATOR")
    # depth-runner-v1 facts stay exactly as earlier runs stored them
    v1 = holder_facts(record, [("a", 600_000), ("b", 50_000)], ["CURVE", "CREATOR"])
    assert "creator_holding" not in v1 and "creator_held_share" not in v1
    assert v1["creator_among_top"] is True
    detailed = partial(holder_facts, creator_detail=True)
    among = detailed(record, [("a", 600_000), ("b", 50_000)], ["CURVE", "CREATOR"])
    assert among["creator_holding"] == "AMONG_LARGEST"
    assert among["creator_held_share"] == "0.050000"
    absent = detailed(record, [("a", 600_000), ("b", 50_000)], ["CURVE", "OTHER"])
    assert absent["creator_holding"] == "NOT_AMONG_LARGEST" and absent["creator_held_share"] is None
    record.creator = None
    unknown = detailed(record, [("a", 600_000)], ["CURVE"])
    assert unknown["creator_holding"] == "CREATOR_UNKNOWN"


def test_event_details_name_other_mints_and_never_decode_a_failed_transaction():
    scenario = build_scenario(datetime(2026, 12, 12, tzinfo=UTC))
    port = MayhemPort(scenario, ws=None)
    launch = scenario.launches[3]
    trade = trades_of(launch)[0]
    tx = port._trade_transaction(trade, launch)
    items = event_details_from_transaction(tx, mint=launch.mint)
    names = [item["name"] for item in items]
    assert names == ["TradeEvent", MAYHEM_PARAMS_EVENT]
    assert items[0]["side"] in {"BUY", "SELL"} and items[0]["order"] == 0
    other = event_details_from_transaction(tx, mint=scenario.launches[0].mint)
    assert other[0]["mint"] == "OTHER" and "side" not in other[0]
    tx["meta"]["err"] = {"InstructionError": [0, "Custom"]}
    assert event_details_from_transaction(tx, mint=launch.mint) == []
    assert event_details_from_transaction({"garbage": True}, mint=launch.mint) == []


def test_the_v2_limits_cannot_be_raised_past_the_order():
    with pytest.raises(DepthRefused):
        DepthConfig(max_followed=40, max_mayhem_targeted=11)
    with pytest.raises(DepthRefused):
        DepthConfig(max_followed=5, max_mayhem_targeted=6)
    with pytest.raises(DepthRefused):
        DepthConfig(mayhem_max_age_seconds=301)
    with pytest.raises(DepthRefused):
        DepthConfig(
            follow_seconds=100, holder_offsets=(20,), trade_offsets=(60,), creator_due_seconds=101
        )


def test_v1_stays_exactly_as_live04_ran():
    assert LIVE04.depth is not None and not LIVE04.depth.v2
    assert LIVE04.depth.runner == RUNNER_VERSION
    document = LIVE04.depth.document()
    assert "max_mayhem_targeted" not in document and document["runner"] == RUNNER_VERSION
    assert LIVE05.depth is not None and LIVE05.depth.document()["runner"] == RUNNER_VERSION_V2
    # a v1 report keeps its earlier keys exactly; the v2 counters are v2's own
    from src.solana.live.depth import DepthReport

    v1 = DepthReport().as_dict()
    assert "window_curve_reads" not in v1 and "mayhem_targeted" not in v1
    v2 = DepthReport(runner=RUNNER_VERSION_V2).as_dict()
    assert v2["window_curve_reads"] == {} and v2["mayhem_targeted"] == 0
