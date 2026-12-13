"""The evidence-depth collection (LIVE04 runner), end to end in simulated time.

Every run here is synthetic (`depth_fixture`): no provider is called. The
tests check that the runner collects what it claims (trades, holder series,
curve path, creator funding to depth 2), records every task's fate, never
turns missing trades into zero trades, and stays inside every transport guard
of the approval it runs under (run credits, requests, rate window, attempts
per second, allow-list, provider window, first 429 ends the run).
"""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

from src.solana.discovery.sql import account_snapshots, provider_claims
from src.solana.evidence import schema_v4
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import HELIUS_RESERVED_CREDITS, PeriodLimits, Provider
from src.solana.live.depth import (
    DepthConfig,
    DepthRefused,
    SignatureInfo,
    funding_from_transaction,
    signature_page,
    spread,
    trades_from_transaction,
)
from src.solana.live.depth_fixture import ROOT, DepthHeliusFixturePort, trades_of
from src.solana.live.fixture import key
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import PumpPortalFixturePort, build_scenario
from src.solana.live.rpc import HttpReply
from src.solana.wallets.simulated import synthetic_signature, transfer_transaction
from tests.solana.live_support import START, SimulatedClock
from tests.solana.test_observer_restart import run_rows

KEY = "FIXTURE-LIVE04-DEPTH"
METHODS = frozenset(
    {
        "getMultipleAccounts",
        "getSignatureStatuses",
        "getTokenLargestAccounts",
        "getTransaction",
        "getSignaturesForAddress",
    }
)
SMALL = DepthConfig(
    max_followed=6,
    discovery_seconds=40,
    follow_seconds=200,
    holder_offsets=(20, 60),
    trade_offsets=(30, 90, 180),
    curve_seconds=10,
    signature_page=20,
    tick_seconds=1,
    reserve_credits=50,
    reserve_requests=10,
)


def depth_run(
    sessions: Any,
    clock: SimulatedClock,
    *,
    duration: float = 260,
    credits: int = 5_000,
    requests: int | None = None,
    depth: DepthConfig = SMALL,
    port: Any = None,
    **guards: Any,
) -> tuple[CombinedObserver, Any]:
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = port(scenario, ws) if port is not None else DepthHeliusFixturePort(scenario, ws)
    config: dict[str, Any] = {
        "allowed_methods": METHODS,
        "helius_attempts_per_second": 5,
        "helius_credit_rate": (2_000, 300.0),
        "stop_on_helius_exhausted": True,
        "stop_on_rate_limited": True,
        "single_run": True,
    } | guards
    run = CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key=KEY,
            duration_seconds=duration,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=credits, requests=requests),
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=1_000),
            },
            pass_seconds=5,
            heartbeat_seconds=1,
            min_reconnect_seconds=0.5,
            run_scope=True,
            depth=depth,
            **config,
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
    return run, http


async def rows(sessions: Any, table: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(select(table))).mappings())


# -- the whole collection ----------------------------------------------------------------


async def test_a_depth_run_collects_trades_holders_curves_and_funding(live_sessions):
    clock = SimulatedClock()
    run, http = depth_run(live_sessions, clock)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    assert result.stop_reason == "DURATION_REACHED"

    followed = await rows(live_sessions, schema_v4.depth_followed)
    # P1–P6 and P8 arrive within the 40 s discovery (P5 is a dropped claim, P7
    # is lost in the outage); at most six are followed, in detection order.
    assert 1 <= len(followed) <= 6
    assert [item["rank"] for item in sorted(followed, key=lambda r: r["rank"])] == list(
        range(1, len(followed) + 1)
    )
    assert {item["rule"] for item in followed} == {"paced-first-come-v1"}

    tasks = await rows(live_sessions, schema_v4.depth_tasks)
    assert tasks and all(task["state"] != "PLANNED" for task in tasks)
    states = Counter((task["need"], task["state"]) for task in tasks)
    assert states[("EARLY_OBSERVATION", "DONE")] >= 1
    assert states[("HOLDER_CAPTURE", "DONE")] + states[("HOLDER_CAPTURE", "PARTIAL")] >= 1

    trades = await rows(live_sessions, schema_v4.trade_observations)
    assert trades, "trades decoded from the synthetic transactions"
    assert {item["basis"] for item in trades} == {"MEASURED"}
    assert {item["source"] for item in trades} == {"HELIUS_GET_TRANSACTION"}
    assert all(item["is_fixture"] for item in trades)
    assert all(item["received_at"] is not None for item in trades)
    assert {item["occurred_at_basis"] for item in trades} <= {"EVENT_TIMESTAMP", "BLOCK_TIME", None}

    windows = await rows(live_sessions, schema_v4.trade_windows)
    assert windows
    for window in windows:
        metrics = window["metrics"]
        if metrics.get("curve_unchanged"):
            assert metrics["trades"] is None and not window["complete"]  # unknown, not zero
        elif not window["complete"]:
            assert metrics["counts_are_lower_bounds"]

    async with live_sessions() as session:
        holders = (
            await session.execute(
                select(account_snapshots.c.facts).where(
                    account_snapshots.c.purpose == "DEPTH_HOLDERS"
                )
            )
        ).scalars()
        holders = [item for item in holders if item]
        curves = (
            await session.execute(
                select(func.count())
                .select_from(account_snapshots)
                .where(account_snapshots.c.purpose == "DEPTH_CURVE")
            )
        ).scalar_one()
    assert holders and all("owners" in item for item in holders)
    assert {item["schedule_offset_seconds"] for item in holders} <= {20, 60}
    assert curves >= 1

    funding = await rows(live_sessions, schema_v4.wallet_funding)
    by_depth = Counter(item["depth"] for item in funding)
    assert by_depth[0] >= 1  # creators
    assert max(by_depth) <= 2  # never past depth 2
    assert {item["basis"] for item in funding} == {"MEASURED"}
    root = [item for item in funding if item["wallet"] == ROOT]
    for item in root:  # a full page: no funding searched past it
        assert item["coverage"] == "HISTORY_TRUNCATED" and item["funder"] is None

    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    assert helius["credits_used"] <= 5_000
    assert set(json.loads(json.dumps(helius["by_method"]))) <= METHODS
    assert run.timeline["helius_requests_after_window"] == 0
    assert set(http.calls) <= METHODS
    report = result.stats["depth"]["report"]
    assert report["followed"] == len(followed)
    assert report["trades_stored"] == len(trades)


async def test_discovery_ends_before_the_provider_window_and_follow_ups_go_on(live_sessions):
    clock = SimulatedClock()
    run, http = depth_run(live_sessions, clock)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    discovery_end = datetime.fromisoformat(run.timeline["discovery_end_at"])
    assert run.timeline["discovery_closed_at"] is not None
    async with live_sessions() as session:
        last_claim = (
            await session.execute(select(func.max(provider_claims.c.received_at)))
        ).scalar_one()
    if last_claim is not None:
        stamp = last_claim if last_claim.tzinfo else last_claim.replace(tzinfo=UTC)
        assert stamp <= discovery_end
    last_request = datetime.fromisoformat(run.timeline["last_helius_request_at"])
    assert last_request > discovery_end  # follow-ups after discovery ended
    assert last_request <= datetime.fromisoformat(run.timeline["window_end_at"])


async def test_selection_is_paced_over_the_discovery_window_and_capped(live_sessions):
    clock = SimulatedClock()
    paced = DepthConfig(
        max_followed=2,
        discovery_seconds=40,
        follow_seconds=200,
        holder_offsets=(20,),
        trade_offsets=(30,),
        burst=1,
        tick_seconds=1,
        signature_page=20,
        reserve_credits=50,
        reserve_requests=10,
    )
    run, _ = depth_run(live_sessions, clock, depth=paced, duration=120)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    followed = await rows(live_sessions, schema_v4.depth_followed)
    assert len(followed) <= 2
    not_followed = result.stats["depth"]["report"]["not_followed"]
    assert sum(not_followed.values()) >= 1
    assert set(not_followed) <= {"PACED", "MAX_FOLLOWED", "NO_MINT", "AFTER_DISCOVERY_WINDOW"}


# -- budget, rate and transport guards --------------------------------------------------


async def test_a_tight_budget_is_paced_and_never_crossed(live_sessions):
    clock = SimulatedClock()
    run, _ = depth_run(live_sessions, clock, credits=260, requests=200)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    assert helius["credits_used"] <= 260
    assert helius["requests"] <= 200
    tasks = await rows(live_sessions, schema_v4.depth_tasks)
    states = Counter(task["state"] for task in tasks)
    # Budget pacing records what it gave up; nothing stays PLANNED.
    assert states["NOT_RUN_BUDGET"] >= 1 or result.stop_reason.startswith("BUDGET_EXHAUSTED")
    assert states["PLANNED"] == 0


async def test_a_full_queue_sheds_the_least_urgent_tasks(live_sessions):
    clock = SimulatedClock()
    tiny = DepthConfig(
        max_followed=6,
        discovery_seconds=40,
        follow_seconds=200,
        holder_offsets=(20, 60),
        trade_offsets=(30, 90, 180),
        max_queue=5,
        tick_seconds=1,
        signature_page=20,
        reserve_credits=50,
        reserve_requests=10,
    )
    run, _ = depth_run(live_sessions, clock, depth=tiny, duration=60)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    assert result.stats["depth"]["report"]["shed"] >= 1
    tasks = await rows(live_sessions, schema_v4.depth_tasks)
    assert any(task["state"] == "SHED_BACKPRESSURE" for task in tasks)


class RateLimitedPort(DepthHeliusFixturePort):
    """Answers 429 to the first history read: the run must end at once."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.refused = 0

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        if request["method"] == "getSignaturesForAddress":
            self.refused += 1
            return HttpReply(429, b"", {"Retry-After": "1"})
        return await super().post(url, body, timeout_seconds=timeout_seconds)


async def test_the_first_429_ends_the_run_without_a_retry(live_sessions):
    clock = SimulatedClock()
    run, http = depth_run(live_sessions, clock, port=RateLimitedPort)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    assert result.stop_reason == "PROVIDER_FATAL:HTTP_429"
    assert http.refused == 1  # no retry series
    # Halted at the refusal, not at the window's end (the simulated clock may
    # run on while the fixture stream drains; the halt time is what counts).
    halted = datetime.fromisoformat(run.timeline["halted_at"])
    assert halted < datetime.fromisoformat(run.timeline["discovery_end_at"])
    assert run.timeline["last_helius_request_at"] <= run.timeline["halted_at"]


async def test_a_429_is_retried_when_the_approval_does_not_say_stop(live_sessions):
    """The guard is what ends the run: without it a 429 is retried as before."""
    clock = SimulatedClock()
    run, http = depth_run(
        live_sessions, clock, port=RateLimitedPort, duration=60, stop_on_rate_limited=False
    )
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    assert http.refused > 1


async def test_every_attempt_is_reserved_before_it_is_sent(live_sessions):
    clock = SimulatedClock()
    run, http = depth_run(live_sessions, clock)
    await asyncio.wait_for(run.run(asyncio.Event()), 120)
    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    sent = Counter(http.calls)
    reserved = sum(HELIUS_RESERVED_CREDITS[method] * count for method, count in sent.items())
    # The ledger reserved at least every attempt the port answered.
    assert helius["credits_used"] >= reserved
    assert helius["requests"] >= sum(sent.values())
    assert run.helius_reserved == helius["credits_used"]


async def test_a_stop_records_every_open_task_as_not_run(live_sessions):
    clock = SimulatedClock()
    run, _ = depth_run(live_sessions, clock)
    stop = asyncio.Event()

    async def stop_soon() -> None:
        await clock.sleep(35)
        stop.set()

    stopper = asyncio.create_task(stop_soon())
    result = await asyncio.wait_for(run.run(stop), 120)
    await stopper
    assert result.stop_reason == "STOP_REQUESTED"
    tasks = await rows(live_sessions, schema_v4.depth_tasks)
    states = Counter(task["state"] for task in tasks)
    assert states["PLANNED"] == 0
    assert states["WINDOW_CLOSED"] + states["MISSED_DEADLINE"] >= 1
    assert run.timeline["helius_requests_after_window"] == 0


def test_the_depth_limits_cannot_be_raised_past_the_plan():
    with pytest.raises(DepthRefused):
        DepthConfig(max_followed=61)
    with pytest.raises(DepthRefused):
        DepthConfig(max_transactions=11)
    with pytest.raises(DepthRefused):
        DepthConfig(max_queue=401)
    with pytest.raises(DepthRefused):
        DepthConfig(creator_depth=3)
    with pytest.raises(DepthRefused):
        DepthConfig(follow_seconds=1_801)
    with pytest.raises(DepthRefused):
        DepthConfig(discovery_seconds=2_701)


# -- decoding (pure) ---------------------------------------------------------------------


def _entry(index: int, *, failed: bool = False) -> dict[str, Any]:
    return {
        "signature": synthetic_signature(f"page:{index}"),
        "slot": 1_000 - index,
        "err": {"InstructionError": [0, "x"]} if failed else None,
        "blockTime": 1_765_000_000 - index,
    }


def test_a_signature_page_is_validated_never_guessed():
    page = signature_page([_entry(0), _entry(1, failed=True)], limit=10)
    assert [item.failed for item in page] == [False, True]
    for bad in ({"x": 1}, [{"signature": "short", "slot": 1}], [_entry(0)] * 11):
        with pytest.raises(ValueError):
            signature_page(bad, limit=10)


def test_spread_takes_the_oldest_first_or_spreads_evenly():
    page = [
        SignatureInfo(synthetic_signature(f"s{index}"), 100 - index, False, None)
        for index in range(10)
    ]  # newest first
    oldest = spread(page, 3, oldest_first=True)
    assert [item.slot for item in oldest] == [91, 92, 93]
    even = spread(page, 3, oldest_first=False)
    assert [item.slot for item in even] == [91, 95, 100] or [item.slot for item in even] == [
        91,
        96,
        100,
    ]
    assert spread(page, 0, oldest_first=True) == []
    assert len(spread(page, 50, oldest_first=False)) == 10


def test_trades_are_decoded_only_for_their_own_mint_and_never_from_a_failed_transaction():
    scenario = build_scenario(datetime(2026, 12, 12, tzinfo=UTC))
    launch = scenario.launches[0]
    ws = PumpPortalFixturePort(scenario)
    port = DepthHeliusFixturePort(scenario, ws)
    trade = trades_of(launch)[0]
    tx = port._trade_transaction(trade, launch)
    received = datetime(2026, 12, 12, 0, 1, tzinfo=UTC)
    events, notes = trades_from_transaction(
        tx, mint=launch.mint, received_at=received, is_fixture=True
    )
    assert len(events) == 1 and notes["TRADES"] == 1
    event = events[0]
    assert event.basis == "MEASURED" and event.received_at == received
    assert event.side == "BUY" and event.base_raw == trade.tokens and event.quote_raw == trade.sol
    other, notes = trades_from_transaction(
        tx, mint=key("another-mint"), received_at=received, is_fixture=True
    )
    assert other == [] and notes["OTHER_MINT"] == 1
    failed = {**tx, "meta": {**tx["meta"], "err": {"InstructionError": [0, "x"]}}}
    none, notes = trades_from_transaction(
        failed, mint=launch.mint, received_at=received, is_fixture=True
    )
    assert none == [] and notes["FAILED_TRANSACTION"] == 1
    garbage, notes = trades_from_transaction(
        {"meta": None}, mint=launch.mint, received_at=received, is_fixture=True
    )
    assert garbage == [] and notes["TRANSACTION_MALFORMED"] == 1


def test_a_trade_event_with_a_longer_body_is_read_by_its_documented_prefix():
    scenario = build_scenario(datetime(2026, 12, 12, tzinfo=UTC))
    launch = scenario.launches[0]
    port = DepthHeliusFixturePort(scenario, PumpPortalFixturePort(scenario))
    trade = trades_of(launch)[0]
    tx = port._trade_transaction(trade, launch)
    logs = tx["meta"]["logMessages"]
    import base64

    data = base64.b64decode(logs[2].removeprefix("Program data: ")) + b"\x00" * 16
    tx["meta"]["logMessages"] = [
        logs[0],
        logs[1],
        "Program data: " + base64.b64encode(data).decode(),
        logs[3],
    ]
    events, notes = trades_from_transaction(
        tx, mint=launch.mint, received_at=datetime.now(UTC), is_fixture=True
    )
    assert len(events) == 1 and notes["PREFIX_DECODED"] == 1
    assert events[0].base_raw == trade.tokens


def test_funding_is_a_decoded_sol_transfer_into_the_wallet():
    funder, wallet = key("funder"), key("wallet")
    tx = transfer_transaction("f", funder, wallet, 3_000_000_000, slot=500, target_empty=True)
    found = funding_from_transaction(
        tx, wallet=wallet, received_at=datetime.now(UTC), is_fixture=True
    )
    assert found is not None and found["funder"] == funder
    assert found["lamports"] == 3_000_000_000 and found["relation"] == "FUNDING_PROVEN"
    assert (
        funding_from_transaction(
            tx, wallet=key("someone-else"), received_at=datetime.now(UTC), is_fixture=True
        )
        is None
    )
    assert (
        funding_from_transaction({}, wallet=wallet, received_at=datetime.now(UTC), is_fixture=True)
        is None
    )


class NewerVersionPort(DepthHeliusFixturePort):
    """Every third trade transaction exists only in a newer version (-32015)."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.refused = 0
        self._seen = 0

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        if request["method"] == "getTransaction":
            answer = await super().post(url, body, timeout_seconds=timeout_seconds)
            parsed = json.loads(answer.body)
            logs = ((parsed.get("result") or {}).get("meta") or {}).get("logMessages") or []
            if any(line.startswith("Program data: ") for line in logs):
                self._seen += 1
                if self._seen % 3 == 0:
                    self.refused += 1
                    error = {"code": -32015, "message": "SYNTHETIC: version not supported"}
                    reply = {"jsonrpc": "2.0", "id": request["id"], "error": error}
                    return HttpReply(200, json.dumps(reply).encode(), {})
            return answer
        return await super().post(url, body, timeout_seconds=timeout_seconds)


async def test_a_newer_transaction_version_is_a_gap_and_keeps_the_rest(live_sessions):
    clock = SimulatedClock()
    run, http = depth_run(live_sessions, clock, port=NewerVersionPort)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 120)
    assert result.stop_reason == "DURATION_REACHED"
    assert http.refused >= 1
    report = result.stats["depth"]["report"]
    assert report["trade_decode"].get("UNSUPPORTED_TRANSACTION_VERSION", 0) == http.refused
    assert report["trades_stored"] > 0  # the other transactions of those windows were kept
    tasks = await rows(live_sessions, schema_v4.depth_tasks)
    assert not any(task["reason"] == "RPC_-32015" for task in tasks)  # no window lost whole
    windows = await rows(live_sessions, schema_v4.trade_windows)
    hit = [
        window
        for window in windows
        if (window["metrics"].get("transactions") or {})
        .get("decode", {})
        .get("UNSUPPORTED_TRANSACTION_VERSION")
    ]
    assert hit and not any(window["complete"] for window in hit)


def test_a_task_due_at_the_end_of_the_follow_up_keeps_time_to_start():
    from datetime import timedelta
    from uuid import uuid4

    from src.solana.live.depth import FINAL_START_SLACK, DepthCollector, Followed

    detected = START
    item = Followed(
        launch_id=uuid4(),
        rank=1,
        mint="m",
        curve="c",
        detected_at=detected,
        follow_until=detected + timedelta(seconds=1_800),
    )
    collector = DepthCollector.__new__(DepthCollector)
    last = collector._task(
        item,
        "TRADE_ACTIVITY",
        detected + timedelta(seconds=1_800),
        timedelta(seconds=120),
        offset=1_800,
    )
    assert last.deadline == item.follow_until  # never past the 30-minute follow-up
    assert last.deadline - last.due_at == FINAL_START_SLACK
    early = collector._task(
        item, "TRADE_ACTIVITY", detected + timedelta(seconds=60), timedelta(seconds=120), offset=60
    )
    assert early.due_at == detected + timedelta(seconds=60)  # earlier tasks unchanged
