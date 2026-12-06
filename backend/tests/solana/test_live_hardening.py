"""Regressions for the Stage 02 security review (hard bounds, leases, inputs)."""

import asyncio
import os
import stat
from datetime import timedelta
from fractions import Fraction
from uuid import uuid4

import pytest

from src.solana.live import observer as observer_module
from src.solana.live.budget import Budget, BudgetLimits
from src.solana.live.rpc import HttpReply, RpcClient, RpcError
from src.solana.live.run import Refused, main, stop_file
from src.solana.live.state import LedgerRefused, ObserverState, RunRecord
from src.solana.live.views import _decimal
from src.solana.outcomes import _decimal as outcome_decimal
from tests.solana.live_support import START, ManualClock, ScaledClock, ScriptedHttp
from tests.solana.test_live_observer import FACTOR, observer

URL = "https://rpc.example.invalid/?api-key=secret"


async def test_the_run_duration_is_hard_even_when_a_pass_hangs(live_sessions, monkeypatch):
    monkeypatch.setattr(observer_module, "DRAIN_SECONDS", 0.5)
    run = observer(live_sessions, ScaledClock(FACTOR), duration=120)

    async def hang(*, with_rpc: bool) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(run, "_passes", hang)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 20)
    assert result.stop_reason == "DURATION_REACHED"
    assert {"final_pass_error": "TimeoutError"} in result.stats["passes"]
    (stored,) = await ObserverState(live_sessions).runs()
    assert stored.stopped_at is not None


async def test_a_hanging_provider_is_cut_by_the_total_request_timeout():
    class Hanging:
        async def post(self, url, body, *, timeout_seconds):
            await asyncio.Event().wait()

    budget = Budget(BudgetLimits(max_retries=0))
    rpc = RpcClient(Hanging(), URL, budget, timeout=0.05)
    with pytest.raises(Exception, match="RETRY_BUDGET_EXHAUSTED"):
        await rpc.call("getSlot", [])
    assert budget.counters().provider_errors == {"TRANSPORT_ERROR": 1}


async def test_concurrent_callers_wait_for_the_rate_window_one_after_another():
    clock = ManualClock()
    budget = Budget(BudgetLimits(max_rpc_per_minute=1))
    rpc = RpcClient(
        ScriptedHttp([1, 2, 3]), URL, budget, monotonic=clock.monotonic, sleep=clock.sleep
    )
    await rpc.call("getSlot", [])
    results = await asyncio.gather(rpc.call("getSlot", []), rpc.call("getSlot", []))
    assert sorted(results) == [2, 3]
    assert budget.exhausted is None and budget.counters().rpc_requests == 3


@pytest.mark.parametrize(
    ("code", "label"),
    [
        ("x" * 50, "RPC_MALFORMED"),
        (True, "RPC_MALFORMED"),
        (2**40, "RPC_MALFORMED"),
        (-32602, "RPC_-32602"),
    ],
)
async def test_provider_error_codes_are_never_echoed_unchecked(code, label):
    body = b'{"jsonrpc":"2.0","id":1,"error":{"code":%s}}' % (
        f'"{code}"'.encode() if isinstance(code, str) else str(code).lower().encode()
    )
    budget = Budget(BudgetLimits())
    rpc = RpcClient(ScriptedHttp([HttpReply(200, body)]), URL, budget)
    with pytest.raises(RpcError) as raised:
        await rpc.call("getSlot", [])
    assert raised.value.code == label
    assert budget.counters().provider_errors == {label: 1}


@pytest.mark.parametrize("header", ["²", "1e3", "-5", " 3 ", "9999999"])
def test_retry_after_accepts_only_plain_ascii_seconds(header):
    budget = Budget(BudgetLimits())
    if header.strip() == "3":
        assert budget.retry_after_seconds(header, 0) == 3.0
    elif header == "9999999":
        assert budget.retry_after_seconds(header, 0) == budget.backoff_seconds(0)
    else:
        assert budget.retry_after_seconds(header, 0) == budget.backoff_seconds(0)


def test_huge_ratios_are_formatted_exactly_instead_of_failing():
    value = Fraction(10**300, 3) * 10**255
    assert _decimal(value, 18).startswith("3333")
    assert outcome_decimal(Fraction(10**200, 7)).startswith("1428571")


def record(run_id, at):
    return RunRecord(
        run_id=run_id,
        mode="LIVE_OBSERVE",
        is_fixture=False,
        budget_key="order",
        provider_host="wss://provider.invalid",
        program_id="p",
        commitment="confirmed",
        started_at=at,
        heartbeat_at=at,
        stopped_at=None,
        stop_reason=None,
        ws_state="DISCONNECTED",
        stats={},
    )


async def test_one_budget_is_never_spent_by_two_runs_at_once(live_sessions):
    state = ObserverState(live_sessions)
    limits = BudgetLimits()
    first, second, third = uuid4(), uuid4(), uuid4()
    await state.open_budget("order", limits, now=START, run=record(first, START))
    with pytest.raises(LedgerRefused, match="in use"):
        await state.open_budget("order", limits, now=START, run=record(second, START))
    later = START + timedelta(seconds=31)  # the first run's heartbeat went stale
    await state.open_budget("order", limits, now=later, run=record(second, later))
    with pytest.raises(LedgerRefused, match="in use"):
        await state.open_budget("order", limits, now=later, run=record(third, later))
    await state.heartbeat(
        second, now=later, ws_state="STOPPED", stats={}, stop_reason="STOP_REQUESTED", stopped=True
    )
    await state.open_budget("order", limits, now=later, run=record(third, later))
    assert len(await state.runs()) == 3


def test_the_live_budget_key_cannot_be_chosen():
    with pytest.raises(SystemExit):
        main(["live", "--budget-key", "fresh"], {})


def test_the_stop_file_lives_in_a_private_directory(tmp_path):
    private = tmp_path / "observer"
    path = stop_file(private)
    assert path.parent == private
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    os.chmod(private, 0o755)
    with pytest.raises(Refused, match="0700"):
        stop_file(private)


async def test_a_signature_list_longer_than_asked_for_is_cut_to_the_limit(live_sessions):
    from src.solana.live.backfill import backfill
    from src.solana.live.state import Checkpoint
    from src.solana.programs import NETWORK, PUMP_FUN_PROGRAM
    from tests.solana.test_live_persistence import _ingest_scenario_creations

    ingest, _ = await _ingest_scenario_creations(live_sessions)
    listing = [{"signature": f"synthetic-{n}", "err": None} for n in range(40)]
    budget = Budget(BudgetLimits(max_backfill_signatures=5, max_backfill_transactions=0))
    clock = ManualClock()
    rpc = RpcClient(
        ScriptedHttp([listing]), URL, budget, monotonic=clock.monotonic, sleep=clock.sleep
    )
    report = await backfill(
        rpc=rpc,
        budget=budget,
        ingest=ingest,
        state=ObserverState(live_sessions),
        checkpoint=Checkpoint("k", 1, "checkpoint-sig", START),
        network=NETWORK,
        program=PUMP_FUN_PROGRAM,
        commitment="confirmed",
        now=START,
        is_fixture=True,
    )
    assert report.listed == 5 and report.unbounded is True
    assert report.errors == ["SIGNATURE_LIST_OVER_LIMIT"]
    assert report.not_fetched == 5
