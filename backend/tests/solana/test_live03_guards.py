"""The hard guards an approved live discovery run (LIVE03) is held to, in simulated time.

Each guard is enforced in code before a request is sent, and each test also
shows the run without the guard, so that a guard that silently did nothing
would fail here:

- a Helius budget that runs out ends the whole run (not only enrichment);
- an unexpected JSON-RPC method stops the run unsent;
- no rolling second holds more than the allowed HTTP attempts, retries included;
- reserved credits above the trailing-window cap stop the run unsent;
- the approval allows a single run in its database: a clean stop or a crash
  never lets it resume, extend or repeat;
- the window also ends on the wall clock (a machine that slept);
- a run scoped to its own launches leaves an earlier run's rows untouched and
  buys nothing about them.
"""

import asyncio
import hashlib
import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from src.solana.discovery.sql import (
    account_snapshots,
    launch_quality,
    launches,
    observer_runs,
    outcome_windows,
    provider_claims,
    scores,
    signature_finality,
)
from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
from src.solana.live.claims import MIGRATION_CLAIMED
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.enrichment import EnrichmentCaps
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import (
    HeliusFixturePort,
    PumpPortalFixturePort,
    build_scenario,
)
from src.solana.live.rpc import HttpReply, RpcClient, RpcError
from src.solana.live.state import LEASE_SECONDS, LedgerRefused
from tests.solana.live_support import START, SimulatedClock
from tests.solana.test_observer_restart import run_rows

KEY = "FIXTURE-LIVE03-GUARDS"


def guarded(
    sessions,
    clock,
    *,
    duration,
    key=KEY,
    helius_credits=500,
    wall=None,
    **guards: Any,
):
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
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=1000),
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
            **guards,
        ),
        sessions=clock.track(sessions),
        ws_port=ws,
        ws_url=PUMPPORTAL_URL,
        http_port=http,
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
        wall=wall or clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return run, ws, http


# -- Helius exhaustion ends the run ----------------------------------------------------


@pytest.mark.parametrize("stop_on_exhausted", [True, False])
async def test_an_exhausted_helius_budget_ends_the_whole_run(live_sessions, stop_on_exhausted):
    clock = SimulatedClock()
    run, _, http = guarded(
        live_sessions,
        clock,
        duration=40,
        helius_credits=3,
        stop_on_helius_exhausted=stop_on_exhausted,
    )
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)
    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    assert helius["credits_used"] <= 3 and len(http.calls) <= 3
    if stop_on_exhausted:
        assert result.stop_reason == "BUDGET_EXHAUSTED:HELIUS_FREE_RUN_CREDITS_EXHAUSTED"
        assert clock.now < 40  # ended at once, not at the window's end
    else:  # without the guard only enrichment pauses and discovery runs on
        assert result.stop_reason == "DURATION_REACHED"
        assert result.stats["helius_paused"] == "HELIUS_FREE_RUN_CREDITS_EXHAUSTED"
    assert result.stats["window"]["helius_requests_after_window"] == 0


# -- unexpected methods ---------------------------------------------------------------


async def test_an_unexpected_method_stops_the_run_before_it_is_sent(live_sessions):
    allowed = frozenset({"getMultipleAccounts", "getTokenLargestAccounts", "getTransaction"})
    clock = SimulatedClock()
    run, _, http = guarded(live_sessions, clock, duration=40, allowed_methods=allowed)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)
    assert result.stop_reason == "UNEXPECTED_METHOD:getSignatureStatuses"
    assert "getSignatureStatuses" not in http.calls  # never sent
    assert set(http.calls) <= allowed
    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    assert "getSignatureStatuses" not in helius["by_method"]  # never charged either
    assert result.stats["window"]["helius_refused_unexpected_method"] == 1
    assert clock.now < 40


async def test_the_four_enrichment_methods_pass_the_allow_list(live_sessions):
    allowed = frozenset(
        {"getMultipleAccounts", "getSignatureStatuses", "getTokenLargestAccounts", "getTransaction"}
    )
    run, _, http = guarded(live_sessions, SimulatedClock(), duration=40, allowed_methods=allowed)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)
    assert result.stop_reason == "DURATION_REACHED"
    assert set(http.calls) == allowed  # each of them was really used


# -- credit rate ------------------------------------------------------------------------


@pytest.mark.parametrize("cap", [16, None])
async def test_a_run_plans_within_the_credit_rate_cap(live_sessions, cap):
    clock = SimulatedClock()
    run, _, http = guarded(
        live_sessions,
        clock,
        duration=40,
        helius_credit_rate=None if cap is None else (cap, 300.0),
    )
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)
    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    assert result.stop_reason == "DURATION_REACHED"
    if cap is None:  # the scenario spends far more than the cap without the guard
        assert helius["credits_used"] > 16
        return
    # The whole run lies in one 300 s window: it never reserved more than the cap,
    # because each pass planned only what the window still admitted.
    assert 0 < helius["credits_used"] <= cap
    assert len(http.calls) == helius["requests"] - run.timeline["helius_charged_not_sent"]
    assert result.stats["window"]["helius_refused_credit_rate"] == 0
    deferred = [item.get("deferred_credits", 0) for item in result.stats["enrichment"]] + [
        1 for item in result.stats["finality"] if item.get("deferred")
    ]
    assert sum(deferred) > 0  # work was left for later, not bought


async def test_the_credit_rate_window_rolls(live_sessions):
    # 3 credits in any 4 s, charged one by one at chosen moments.
    clock = SimulatedClock()
    run, _, _ = guarded(live_sessions, clock, duration=40, helius_credit_rate=(3, 4.0))
    for moment in (0.0, 1.0, 2.0, 4.0):  # at 4.0 the charge from 0.0 has left the window
        clock.now = moment
        await run._charge_helius("getMultipleAccounts")
    clock.now = 4.5  # 1.0, 2.0 and 4.0 are still inside: a fourth credit is one too many
    with pytest.raises(BudgetExhausted, match="HELIUS_CREDIT_RATE_EXCEEDED"):
        await run._charge_helius("getMultipleAccounts")
    helius = await run_rows(live_sessions, Provider.HELIUS_FREE, "RUN")
    assert helius["credits_used"] == 4  # the refused one was never charged
    assert run.window_closed()  # and the run is stopping


# -- attempts per second ----------------------------------------------------------------


class _TimedHttp:
    """Answers the first try of every third request with 429, everything else with a result."""

    def __init__(self, clock: SimulatedClock) -> None:
        self.clock, self.sent, self._tried = clock, [], set()

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        self.sent.append(self.clock.monotonic())
        await self.clock.sleep(0.05)  # a short, simulated round trip
        if request["id"] % 3 == 0 and request["id"] not in self._tried:
            self._tried.add(request["id"])
            return HttpReply(429, b"", {"Retry-After": "1"})
        return HttpReply(
            200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": 1}).encode()
        )


@pytest.mark.parametrize("per_second", [5, None])
@pytest.mark.parametrize("slow_ledger", [False, True])
async def test_no_rolling_second_holds_more_attempts_than_allowed(per_second, slow_ledger):
    clock = SimulatedClock()
    port = _TimedHttp(clock)
    charges = 0

    async def charge(method: str) -> None:
        # A ledger that is slow now and then: the pace counts the send, not the charge.
        nonlocal charges
        charges += 1
        if slow_ledger and charges % 4 == 1:
            await clock.sleep(0.3)

    rpc = RpcClient(
        port,
        "fixture://helius",
        Budget(BudgetLimits(max_rpc_requests=100, max_http_attempts=200, max_rpc_per_minute=300)),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        max_attempts_per_second=per_second,
        charge=charge,
    )
    await asyncio.wait_for(
        asyncio.gather(*(rpc.call("getMultipleAccounts", []) for _ in range(30))), 30
    )
    assert len(port.sent) == 40  # every request once, every third one twice (its retry)
    assert charges == 40  # and every attempt charged before it was sent
    busiest = max(sum(1 for t in port.sent if start <= t < start + 1.0) for start in port.sent)
    if per_second is None:
        assert busiest > 5  # without the pacer, retries and requests bunch up
    else:
        assert busiest <= per_second


# -- a single run per approval ----------------------------------------------------------


async def test_the_approval_allows_one_run_never_a_second(live_sessions):
    first, _, _ = guarded(live_sessions, SimulatedClock(), duration=10, single_run=True)
    done = await asyncio.wait_for(first.run(asyncio.Event()), 30)
    assert done.stop_reason == "DURATION_REACHED"

    again, ws, http = guarded(live_sessions, SimulatedClock(), duration=10, single_run=True)
    with pytest.raises(LedgerRefused, match="single run"):
        await asyncio.wait_for(again.run(asyncio.Event()), 30)
    assert ws.elapsed() == 0.0 and http.calls == []  # nothing connected, nothing sent
    async with live_sessions() as session:
        runs = (await session.execute(select(observer_runs.c.run_id))).all()
    assert len(runs) == 1

    # The same key without the guard would resume (the restart path of other runs).
    resumed, _, _ = guarded(live_sessions, SimulatedClock(), duration=10)
    assert (await asyncio.wait_for(resumed.run(asyncio.Event()), 30)).stop_reason == (
        "DURATION_REACHED"
    )


async def test_a_crashed_single_run_is_never_resumed(live_sessions):
    clock = SimulatedClock()
    crashed, _, _ = guarded(live_sessions, clock, duration=40, single_run=True)
    task = asyncio.create_task(crashed.run(asyncio.Event()))
    await asyncio.wait_for(clock.park_at(12), 30)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    clock.resume()

    # Long after its lease went stale, the approval is still used up.
    later = SimulatedClock(START + LEASE_SECONDS * 10)
    again, ws, http = guarded(live_sessions, later, duration=40, single_run=True)
    with pytest.raises(LedgerRefused, match="single run"):
        await asyncio.wait_for(again.run(asyncio.Event()), 30)
    assert ws.elapsed() == 0.0 and http.calls == []


# -- the wall clock ends the window too -------------------------------------------------


async def test_a_machine_that_slept_does_not_stretch_the_window(live_sessions):
    clock = SimulatedClock()
    jump = timedelta(0)

    def wall():
        return clock.wall() + jump

    run, _, http = guarded(live_sessions, clock, duration=40, wall=wall)
    task = asyncio.create_task(run.run(asyncio.Event()))
    await asyncio.wait_for(clock.park_at(10), 30)
    sent_before = len(http.calls)
    jump = timedelta(hours=1)  # the machine slept: wall time moved, monotonic did not
    clock.resume()
    result = await asyncio.wait_for(task, 30)
    assert result.stop_reason == "DURATION_REACHED"
    assert clock.now < 12  # within a heartbeat of waking, not 30 s later
    assert len(http.calls) == sent_before  # nothing sent after the wall-clock end
    assert result.stats["window"]["helius_requests_after_window"] == 0


# -- a run scoped to its own launches ---------------------------------------------------


async def _rows(sessions) -> dict[str, str]:
    """A digest per table: an earlier run's rows, exactly as stored."""
    digests = {}
    async with sessions() as session:
        for table in (
            launches,
            outcome_windows,
            signature_finality,
            account_snapshots,
            scores,
            launch_quality,
        ):
            rows = (await session.execute(select(table))).all()
            text = sorted(repr(tuple(row)) for row in rows)
            digests[table.name] = hashlib.sha256("\n".join(text).encode()).hexdigest()
    return digests


@pytest.mark.parametrize("scoped", [True, False])
async def test_a_scoped_run_leaves_an_earlier_runs_rows_untouched(live_sessions, scoped):
    # An earlier run sees P1–P6 and stops before P6's migration claim (18 s).
    earlier, _, _ = guarded(live_sessions, SimulatedClock(), duration=17.5, key="FIXTURE-EARLIER")
    assert (await asyncio.wait_for(earlier.run(asyncio.Event()), 30)).stop_reason == (
        "DURATION_REACHED"
    )
    async with live_sessions() as session:
        old = {row.id: row.symbol for row in await session.execute(select(launches))}
    assert len(old) == 6
    before = await _rows(live_sessions)

    # An hour later (every old outcome window is due) the same stream comes back.
    clock = SimulatedClock(START + timedelta(hours=1))
    run, _, http = guarded(live_sessions, clock, duration=40, run_scope=scoped)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)
    assert result.stop_reason == "DURATION_REACHED"
    async with live_sessions() as session:
        new = {
            row.id: row.symbol
            for row in await session.execute(select(launches))
            if row.id not in old
        }
        migration = (
            await session.execute(
                select(provider_claims).where(provider_claims.c.kind == "MIGRATION")
            )
        ).one()
        p6 = (await session.execute(select(launches).where(launches.c.symbol == "P6"))).one()
    assert new and not set(new.values()) & set(old.values())  # the replayed six are duplicates
    assert migration.launch_id == p6.id  # the new claim is stored and linked

    if not scoped:  # unscoped, the run changes and buys about the earlier launches
        assert await _rows(live_sessions) != before
        assert MIGRATION_CLAIMED in p6.flags
        return
    # Rows about the run's own launch were added; every other row is as it was.
    assert await _rows(live_sessions) != before
    assert await _rows_without(live_sessions, list(new)) == before
    assert MIGRATION_CLAIMED not in p6.flags
    assert result.stats["claims"]["migrations_out_of_scope"] == 1
    async with live_sessions() as session:
        old_windows = (
            await session.execute(
                select(outcome_windows.c.status).where(outcome_windows.c.launch_id.in_(list(old)))
            )
        ).scalars()
        assert set(old_windows) == {"PENDING"}  # due, but never measured by this run
    assert http.calls  # the run's own launch was enriched


async def _rows_without(sessions, new_ids) -> dict[str, str]:
    """`_rows`, leaving out every row about the given (new) launches."""
    digests = {}
    async with sessions() as session:
        for table in (
            launches,
            outcome_windows,
            signature_finality,
            account_snapshots,
            scores,
            launch_quality,
        ):
            column = table.c.id if table is launches else table.c.launch_id
            rows = (await session.execute(select(table).where(column.not_in(new_ids)))).all()
            text = sorted(repr(tuple(row)) for row in rows)
            digests[table.name] = hashlib.sha256("\n".join(text).encode()).hexdigest()
    return digests


# -- provider refusals in a strict (live) run -------------------------------------------


@pytest.mark.parametrize("strict", [True, False])
async def test_a_provider_refusal_is_fatal_in_a_strict_run(strict):
    from tests.solana.live_support import ManualClock, ScriptedHttp

    clock = ManualClock()
    http = ScriptedHttp([HttpReply(402, b"payment required")])
    rpc = RpcClient(
        http,
        "fixture://helius",
        Budget(BudgetLimits()),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        strict=strict,
    )
    with pytest.raises(RpcError) as error:
        await rpc.call("getMultipleAccounts", [])
    assert error.value.code == "HTTP_402" and error.value.fatal is strict


@pytest.mark.parametrize("strict", [True, False])
async def test_a_rate_limit_that_does_not_lift_ends_a_strict_run(strict):
    from tests.solana.live_support import ManualClock, ScriptedHttp

    clock = ManualClock()
    http = ScriptedHttp([HttpReply(429, b"", {"Retry-After": "1"}) for _ in range(12)] + [1])
    rpc = RpcClient(
        http,
        "fixture://helius",
        Budget(BudgetLimits()),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        strict=strict,
    )
    if not strict:  # retried within the retry budget until it lifts
        assert await rpc.call("getMultipleAccounts", []) == 1
        return
    with pytest.raises(RpcError) as error:
        await rpc.call("getMultipleAccounts", [])
    assert error.value.code == "HTTP_429_PERSISTENT" and error.value.fatal
    assert len(http.requests) == 10  # the tenth 429 in a row ends it


async def test_alternating_429_and_5xx_still_end_a_strict_run():
    from tests.solana.live_support import ManualClock, ScriptedHttp

    clock = ManualClock()
    replies = [HttpReply(429 if i % 2 else 503, b"") for i in range(12)] + [1]
    http = ScriptedHttp(replies)
    rpc = RpcClient(
        http,
        "fixture://helius",
        Budget(BudgetLimits()),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        strict=True,
    )
    with pytest.raises(RpcError) as error:
        await rpc.call("getMultipleAccounts", [])
    assert error.value.fatal and error.value.code.endswith("_PERSISTENT")
    assert len(http.requests) == 10  # no 200 between them: one streak


def test_a_plan_is_cut_to_its_credits_lowest_priority_first():
    from src.solana.live.enrichment import Plan

    full = Plan(
        accounts=[f"a{i}" for i in range(60)],  # 2 batches: 2 credits
        snapshots=[f"s{i}" for i in range(10)],  # 1 batch: 1 credit
        holders=[(f"h{i}", False) for i in range(3)],  # 6 credits
        latency=["t0"],  # 10 credits
    )
    assert full.credits() == 19
    assert full.within(19).credits() == 19
    cut = full.within(5)
    assert cut.latency == [] and len(cut.holders) == 1 and cut.credits() == 5
    assert cut.accounts == full.accounts and cut.snapshots == full.snapshots
    two = full.within(2)
    assert two.accounts == full.accounts and two.snapshots == [] and two.credits() == 2
    one = full.within(1)
    assert one.accounts == full.accounts[:50] and one.credits() == 1  # the newest kept
    assert full.within(0).credits() == 0
    assert full.credits() == 19  # the original plan is left as it was
