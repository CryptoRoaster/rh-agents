"""The wallet pilot's request pace after RH_SOLANA_WALLET_GRAPH_LIVE_02 (offline).

LIVE02 stopped after 37 requests in about 1.5 s with PROVIDER_RATE_LIMITED
(HTTP 429): 17 requests went out in its first second, 20 in its second.
Helius Free documents 10 requests per second. The pilot's only pace was the
client's rolling-minute window (`max_rpc_per_minute=120`), which admits a
whole minute's requests at once; `max_concurrency=1` orders requests but
does not space them.

These tests drive the real reading path (`GuardedTransport` → `RpcClient` →
`HeliusProviderPort` → `BudgetedPort` → the shared ledger) on a virtual
monotonic clock. The provider is `wallets.simulated.SimulatedHelius` with a
SYNTHETIC model of a 10-per-rolling-second limit (429 beyond it); no socket
is opened and the only "key" is a dummy string.
"""

import asyncio
import dataclasses
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from src.solana.live.budget import Budget
from src.solana.live.net import HttpxPort
from src.solana.live.rpc import RpcClient, RpcError
from src.solana.providerbudget.ledger import BudgetRefused, LedgerPlan, SharedBudget, init_ledger
from src.solana.providerbudget.sql import reservations
from src.solana.wallets.analysis import BudgetedPort, ProviderHalt, RunStop, WalletAnalyzer
from src.solana.wallets.helius import (
    GuardedTransport,
    HeliusEndpoint,
    HeliusProviderPort,
    pilot_client_limits,
)
from src.solana.wallets.history import LEAN_PILOT
from src.solana.wallets.live import bind_window
from src.solana.wallets.pacing import (
    MAX_SLEEP_SECONDS,
    MAX_WAIT_ROUNDS,
    PILOT_PACE,
    SEND_PACE_STALLED,
    Pace,
    PaceViolation,
    SendPacer,
)
from src.solana.wallets.pilot import PILOT_LIMITS
from src.solana.wallets.simulated import (
    SimulatedHelius,
    SimulatedScenario,
    pilot_scenario,
    register_synthetic_creators,
    synthetic_key,
    synthetic_signature,
)
from tests.solana.test_provider_budget import PERIOD, Clock, _approval
from tests.solana.test_wallet_pilot import pilot  # noqa: F401 - the simulated pilot fixture
from tests.solana.test_wallet_transport import SOURCE, _mock

DUMMY_KEY = "dummy-secret-0123456789abcdef"  # never a real key
APPROVAL = "FIXTURE_RATE_LIMIT"
PROVIDER_LIMIT_PER_SECOND = 10  # Helius Free, as documented (SYNTHETIC model here)
PILOT_PER_SECOND = 8
PILOT_PER_MINUTE = 120
PILOT_MIN_INTERVAL = 0.125


class VirtualTime:
    """A monotonic clock that only moves when someone sleeps on it. `wall`
    (the ledger's clock) moves along; `overshoot` makes every sleep late, as a
    busy scheduler would."""

    def __init__(self, wall: Clock | None = None, *, overshoot: float = 0.0) -> None:
        self.now = 5_000.0
        self.sleeps: list[float] = []
        self.wall = wall
        self.overshoot = overshoot

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.now += seconds + self.overshoot
        if self.wall is not None:
            self.wall.move(seconds=seconds + self.overshoot)
        await asyncio.sleep(0)


def paced(sent: list[float]) -> dict[str, Any]:
    """The densest second and minute, and the smallest gap, over send instants."""
    per_second = max((sum(1 for b in sent if a - 1.0 < b <= a) for a in sent), default=0)
    per_minute = max((sum(1 for b in sent if a - 60.0 < b <= a) for a in sent), default=0)
    gaps = [later - earlier for earlier, later in zip(sent, sent[1:], strict=False)]
    return {
        "per_second": per_second,
        "per_minute": per_minute,
        "min_gap": min(gaps) if gaps else None,
    }


class Rig:
    def __init__(
        self,
        budget: SharedBudget,
        clock: Clock,
        *,
        provider_limit: int | None,
        overshoot: float = 0.0,
    ) -> None:
        self.budget = budget
        self.time = VirtualTime(clock, overshoot=overshoot)
        self.clock = clock
        self.endpoint = HeliusEndpoint(DUMMY_KEY)
        self.sim = SimulatedHelius(
            SimulatedScenario(),
            clock=clock,
            monotonic=self.time.monotonic,
            rate_limit_per_second=provider_limit,
        )
        self.transport = GuardedTransport(
            self.sim, self.endpoint, clock=clock, monotonic=self.time.monotonic
        )
        self.port = HeliusProviderPort(
            self.transport,
            self.endpoint,
            max_requests=450,
            duration_seconds=1800,
            sleep=self.time.sleep,
            monotonic=self.time.monotonic,
        )
        self.budgeted = BudgetedPort(self.port, budget, approval_id=APPROVAL, clock=clock)
        self.budgeted.claim = "run-token"
        self.creator = synthetic_key("rate:creator")


async def _ledger(
    ledger_db: Callable[[], Any],
    clock: Clock,
    *,
    claim: bool = True,
    approval_id: str = APPROVAL,
    **caps: Any,
) -> SharedBudget:
    sessions = await ledger_db()
    period = dataclasses.replace(PERIOD, reserved_limit=600_000)
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=LedgerPlan(), periods=[period], statements=[]
    )
    budget = SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )
    values = {"wallet_limit": 50, "request_limit": 450, "credit_limit": 5000, **caps}
    await budget.issue(_approval(approval_id, **values))
    await budget.activate(approval_id, actor="test")
    if claim:
        await budget.claim(approval_id, run_token="run-token", actor="test")
    return budget


async def _rig(
    ledger_db: Callable[[], Any],
    *,
    provider_limit: int | None = PROVIDER_LIMIT_PER_SECOND,
    overshoot: float = 0.0,
    **caps: Any,
) -> Rig:
    clock = Clock()
    if caps:
        return Rig(
            await _ledger(ledger_db, clock, **caps),
            clock,
            provider_limit=provider_limit,
            overshoot=overshoot,
        )
    sessions = await ledger_db()
    period = dataclasses.replace(PERIOD, reserved_limit=600_000)
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=LedgerPlan(), periods=[period], statements=[]
    )
    budget = SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )
    await budget.issue(_approval(APPROVAL, wallet_limit=50, request_limit=450, credit_limit=5000))
    await budget.activate(APPROVAL, actor="test")
    await budget.claim(APPROVAL, run_token="run-token", actor="test")
    return Rig(budget, clock, provider_limit=provider_limit, overshoot=overshoot)


async def _reservations(budget: SharedBudget) -> list[tuple[str, bool, str | None]]:
    async with budget.sessions() as session:
        rows = (await session.execute(select(reservations))).all()
    return [(row.state, bool(row.request_sent), row.outcome) for row in rows]


# --- F1: reproduced, and held -------------------------------------------------------------


async def test_back_to_back_requests_stay_within_the_pilot_pace(ledger_db):
    """LIVE02 in small: 30 transaction reads one after another, nothing else in
    between. Before the fix the first 11 left within the same instant and the
    11th was answered 429 (PROVIDER_RATE_LIMITED)."""
    rig = await _rig(ledger_db)
    for i in range(30):
        await rig.budgeted.transaction(
            synthetic_signature(f"rate:{i}"), rig.creator, commitment="finalized"
        )
    assert rig.sim.rate_limited == 0
    seen = paced(rig.sim.sent_at)
    assert len(rig.sim.sent_at) == 30
    assert seen["per_second"] <= PILOT_PER_SECOND
    assert seen["min_gap"] is not None and seen["min_gap"] >= PILOT_MIN_INTERVAL


@pytest.mark.parametrize("count", [9, 40])
async def test_methods_share_one_pace(ledger_db, count):
    rig = await _rig(ledger_db)
    funder = synthetic_key("rate:funder")
    for i in range(count):
        if i % 3 == 0:
            await rig.budgeted.signatures(rig.creator, before=None, until=None, limit=1000)
        elif i % 3 == 1:
            await rig.budgeted.transaction(
                synthetic_signature(f"mix:{i}"), rig.creator, commitment="finalized"
            )
        else:
            await rig.budgeted.multiple_accounts([funder], rig.creator)
    seen = paced(rig.sim.sent_at)
    assert rig.sim.rate_limited == 0 and len(rig.sim.sent_at) == count
    assert seen["per_second"] <= PILOT_PER_SECOND
    assert seen["min_gap"] >= PILOT_MIN_INTERVAL


async def test_the_minute_cap_still_holds_and_waits_without_a_burst(ledger_db):
    rig = await _rig(ledger_db)
    funder = synthetic_key("rate:minute")
    for _ in range(130):
        await rig.budgeted.multiple_accounts([funder], rig.creator)
    seen = paced(rig.sim.sent_at)
    assert rig.sim.rate_limited == 0 and len(rig.sim.sent_at) == 130
    assert seen["per_minute"] == PILOT_PER_MINUTE  # filled, never exceeded
    assert seen["per_second"] <= PILOT_PER_SECOND and seen["min_gap"] >= PILOT_MIN_INTERVAL
    # The wait for the minute is slept in chunks of at most a second.
    assert max(rig.time.sleeps) <= MAX_SLEEP_SECONDS + 1e-9
    # After the minute's wait the pace resumes evenly: no catch-up burst.
    after = [at for at in rig.sim.sent_at if at > rig.sim.sent_at[119]]
    assert len(after) == 10 and paced(after)["min_gap"] >= PILOT_MIN_INTERVAL


async def test_no_burst_after_a_long_idle_or_at_second_boundaries(ledger_db):
    rig = await _rig(ledger_db)
    funder = synthetic_key("rate:idle")
    for _ in range(5):
        await rig.budgeted.multiple_accounts([funder], rig.creator)
    rig.time.now += 3_600.0  # an hour of nothing: no credit accumulates
    rig.time.now = float(int(rig.time.now)) + 0.999  # just before a second boundary
    for _ in range(20):
        await rig.budgeted.multiple_accounts([funder], rig.creator)
    seen = paced(rig.sim.sent_at)
    assert seen["per_second"] <= PILOT_PER_SECOND and seen["min_gap"] >= PILOT_MIN_INTERVAL
    later = rig.sim.sent_at[5:]
    assert all(b - a >= PILOT_MIN_INTERVAL for a, b in zip(later, later[1:], strict=False))


async def test_a_late_scheduler_never_causes_a_catch_up_burst(ledger_db):
    # Every sleep returns 0.4 s late: the next start is measured from the
    # starts that happened, never from a schedule, so nothing is sent "to catch up".
    rig = await _rig(ledger_db, overshoot=0.4)
    for i in range(25):
        await rig.budgeted.transaction(
            synthetic_signature(f"late:{i}"), rig.creator, commitment="finalized"
        )
    seen = paced(rig.sim.sent_at)
    assert rig.sim.rate_limited == 0
    assert seen["per_second"] <= PILOT_PER_SECOND and seen["min_gap"] >= PILOT_MIN_INTERVAL


def test_the_old_minute_window_alone_admits_a_whole_minute_at_once():
    """The root cause, held as a fact: the client's rolling-minute budget (kept
    unchanged for every other client) admits 120 requests at one instant."""
    budget = Budget(pilot_client_limits(450, 1800))
    for _ in range(120):
        assert budget.rpc_wait(0.0) == 0.0
        budget.rpc_request("getTransaction", 0.0)
    assert budget.rpc_wait(0.0) == 60.0


async def test_live02_is_reproduced_on_the_old_unpaced_send_path(ledger_db):
    """The RPC client over the simulated provider without the guard's pace:
    the 11th request in the same instant is answered 429, as in LIVE02."""
    time_ = VirtualTime()
    clock = Clock()
    sim = SimulatedHelius(
        SimulatedScenario(), clock=clock, monotonic=time_.monotonic, rate_limit_per_second=10
    )
    client = RpcClient(
        sim,
        HeliusEndpoint(DUMMY_KEY).url,
        Budget(pilot_client_limits(450, 1800)),
        retry=False,
        sleep=time_.sleep,
        monotonic=time_.monotonic,
    )
    for i in range(10):
        await client.get_transaction(synthetic_signature(f"old:{i}"), commitment="finalized")
    with pytest.raises(RpcError, match="HTTP_429"):
        await client.get_transaction(synthetic_signature("old:10"), commitment="finalized")
    assert len(sim.sent_at) == 11 and len(set(sim.sent_at)) == 1 and time_.sleeps == []


async def test_a_path_that_skips_the_wait_is_refused_before_sending(ledger_db):
    """No way around the pace: the RPC client straight on the guarded transport
    (no wait) gets its second attempt refused, never sent."""
    time_ = VirtualTime()
    clock = Clock()
    sim = SimulatedHelius(SimulatedScenario(), clock=clock, monotonic=time_.monotonic)
    endpoint = HeliusEndpoint(DUMMY_KEY)
    transport = GuardedTransport(sim, endpoint, clock=clock, monotonic=time_.monotonic)
    client = RpcClient(
        transport,
        endpoint.url,
        Budget(pilot_client_limits(450, 1800)),
        retry=False,
        sleep=time_.sleep,
        monotonic=time_.monotonic,
    )
    transport.arm("getTransaction")
    await client.get_transaction(synthetic_signature("skip:0"), commitment="finalized")
    transport.arm("getTransaction")
    with pytest.raises(PaceViolation, match="SEND_BEFORE_ITS_PACE"):
        await client.get_transaction(synthetic_signature("skip:1"), commitment="finalized")
    assert len(sim.requests) == 1 and transport.attempts == 1
    assert transport.pacer.stats()["refused_unpaced"] == 1


async def test_through_the_budgeted_port_an_unpaced_attempt_is_a_halt_and_not_sent(ledger_db):
    rig = await _rig(ledger_db)
    await rig.budgeted.transaction(synthetic_signature("u:0"), rig.creator, commitment="finalized")

    async def no_wait(gate: Callable[[], str | None]) -> str | None:
        return None  # a broken caller that does not wait

    rig.port.pace = no_wait  # type: ignore[method-assign]
    with pytest.raises(ProviderHalt, match="TRANSPORT_GUARD:PaceViolation"):
        await rig.budgeted.transaction(
            synthetic_signature("u:1"), rig.creator, commitment="finalized"
        )
    assert len(rig.sim.requests) == 1 and rig.transport.attempts == 1
    states = sorted(await _reservations(rig.budget))
    assert [(state, sent) for state, sent, _ in states] == [
        ("RELEASED", False),
        ("SETTLED", True),
    ]


def test_the_pace_is_validated_and_fixed_for_the_pilot():
    assert (PILOT_PACE.per_second, PILOT_PACE.per_minute, PILOT_PACE.min_interval) == (
        8,
        120,
        0.125,
    )
    for bad in ((0, 120, 0.125), (121, 120, 0.125), (8, 120, 0.0), (8, 120, 1.5)):
        with pytest.raises(ValueError):
            Pace(*bad)
    # The caps this order keeps: nothing raised, the minute cap as it was.
    limits = pilot_client_limits(450, 1800)
    assert (limits.max_rpc_per_minute, limits.max_retries, limits.max_concurrency) == (120, 0, 1)
    assert (PILOT_LIMITS.max_requests, PILOT_LIMITS.max_reserved_credits) == (450, 5000)


def test_the_pacer_refuses_a_clock_going_back_and_reports_what_it_held():
    now = [10.0]
    pacer = SendPacer(monotonic=lambda: now[0])
    pacer.record()
    now[0] = 9.0
    with pytest.raises(PaceViolation, match="SEND_CLOCK_WENT_BACK"):
        pacer.record()
    now[0] = 10.125
    pacer.record()
    stats = pacer.stats()
    assert (stats["starts"], stats["min_gap_ms"], stats["refused_unpaced"]) == (2, 125.0, 1)
    assert stats["max_per_rolling_second"] == 2 and stats["scope"].startswith("one transport")


# --- T02: liveness and deadlines while waiting -------------------------------------------


async def _fill_second(rig: Rig) -> None:
    for i in range(8):
        await rig.budgeted.transaction(
            synthetic_signature(f"fill:{i}"), rig.creator, commitment="finalized"
        )


async def test_the_window_closing_during_the_wait_reserves_and_sends_nothing(ledger_db):
    rig = await _rig(ledger_db)
    await _fill_second(rig)
    deadline = rig.time.now + 0.05  # the run window ends inside the next wait
    rig.budgeted.closed = lambda: "TIME_LIMIT" if rig.time.now >= deadline else None
    before = await _reservations(rig.budget)
    with pytest.raises(RunStop, match="TIME_LIMIT"):
        await rig.budgeted.transaction(
            synthetic_signature("late"), rig.creator, commitment="finalized"
        )
    assert len(rig.sim.requests) == 8 and await _reservations(rig.budget) == before


async def test_a_stop_during_a_long_wait_is_seen_within_a_second(ledger_db):
    rig = await _rig(ledger_db)
    for _ in range(120):  # the minute is full: the next start is ~45 s away
        await rig.budgeted.multiple_accounts([synthetic_key("stop:f")], rig.creator)
    sleeps_before = len(rig.time.sleeps)
    stop_at = rig.time.now + 1.5
    rig.budgeted.closed = lambda: "STOP_REQUESTED" if rig.time.now >= stop_at else None
    with pytest.raises(RunStop, match="STOP_REQUESTED"):
        await rig.budgeted.multiple_accounts([synthetic_key("stop:f")], rig.creator)
    assert len(rig.time.sleeps) - sleeps_before <= 3  # chunks of ≤ 1 s, no busy loop
    assert len(rig.sim.requests) == 120


async def test_an_approval_ending_during_the_wait_is_refused_by_the_ledger(ledger_db):
    clock = Clock()
    # The approval ends 0.95 s after the start; the ledger clock moves with the
    # waits, so the ninth request, due at 1.0 s, is refused as it reserves.
    budget = await _ledger(ledger_db, clock, ends_at=clock() + timedelta(seconds=0.95))
    rig = Rig(budget, clock, provider_limit=PROVIDER_LIMIT_PER_SECOND)
    await _fill_second(rig)
    before = await _reservations(budget)
    with pytest.raises(BudgetRefused):
        await rig.budgeted.transaction(
            synthetic_signature("after-end"), rig.creator, commitment="finalized"
        )
    assert len(rig.sim.requests) == 8 and await _reservations(budget) == before


async def test_cancelling_during_the_wait_reserves_and_sends_nothing(ledger_db):
    rig = await _rig(ledger_db)
    await _fill_second(rig)
    blocked = asyncio.Event()

    async def hang(seconds: float) -> None:
        blocked.set()
        await asyncio.Event().wait()  # never returns: cancelled from outside

    rig.port._sleep = hang
    before = await _reservations(rig.budget)
    task = asyncio.create_task(
        rig.budgeted.transaction(synthetic_signature("c"), rig.creator, commitment="finalized")
    )
    # The request is waiting for its pace (bounded: a test never hangs here).
    await asyncio.wait_for(blocked.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(rig.sim.requests) == 8 and await _reservations(rig.budget) == before


async def test_an_exhausted_budget_sends_nothing_more(ledger_db):
    rig = await _rig(ledger_db, request_limit=3)
    for i in range(3):
        await rig.budgeted.transaction(
            synthetic_signature(f"b:{i}"), rig.creator, commitment="finalized"
        )
    with pytest.raises(BudgetRefused):
        await rig.budgeted.transaction(
            synthetic_signature("b:3"), rig.creator, commitment="finalized"
        )
    assert len(rig.sim.requests) == 3


async def test_a_clock_that_does_not_move_ends_the_wait_instead_of_looping():
    now = [0.0]
    pacer = SendPacer(monotonic=lambda: now[0])
    pacer.record()
    slept: list[float] = []

    async def frozen(seconds: float) -> None:
        slept.append(seconds)  # time never passes

    assert await pacer.wait(frozen, lambda: None) == SEND_PACE_STALLED
    assert len(slept) == MAX_WAIT_ROUNDS


# --- T06 / F4: budget and retries ----------------------------------------------------------


async def test_each_send_is_one_reservation_and_waiting_reserves_nothing(ledger_db):
    rig = await _rig(ledger_db)
    for i in range(20):
        await rig.budgeted.transaction(
            synthetic_signature(f"r:{i}"), rig.creator, commitment="finalized"
        )
    states = await _reservations(rig.budget)
    assert len(states) == 20 == len(rig.sim.requests)
    assert all(state == ("SETTLED", True, "OK") for state in states)
    assert rig.time.sleeps  # it waited, and no wait made a reservation


async def test_a_429_stops_at_once_without_retry_and_its_credits_stay_counted(ledger_db):
    rig = await _rig(ledger_db, provider_limit=None)
    rig.sim.queue_fault("getTransaction", "rate_limit")
    sleeps = len(rig.time.sleeps)
    with pytest.raises(ProviderHalt, match="PROVIDER_RATE_LIMITED"):
        await rig.budgeted.transaction(
            synthetic_signature("429"), rig.creator, commitment="finalized"
        )
    assert len(rig.sim.requests) == 1 and len(rig.time.sleeps) == sleeps  # no Retry-After wait
    assert await _reservations(rig.budget) == [("SETTLED", True, "HTTP_429")]


# --- the readiness scenario: LIVE02 reproduced end to end, and held ------------------------


async def _analysis(
    wallet_sessions: Any, ledger_db: Any, *, pacer: SendPacer | None
) -> tuple[Any, SimulatedHelius, GuardedTransport]:
    clock = Clock()
    time_ = VirtualTime(clock)
    creators = [synthetic_key(f"live02:{i}") for i in range(8)]
    await register_synthetic_creators(wallet_sessions, creators, now=clock())
    sim = SimulatedHelius(
        pilot_scenario(creators, prefix="live02"),
        clock=clock,
        monotonic=time_.monotonic,
        rate_limit_per_second=PROVIDER_LIMIT_PER_SECOND,
    )
    http = HttpxPort(transport=_mock(sim))
    endpoint = HeliusEndpoint(DUMMY_KEY)
    transport = GuardedTransport(
        http, endpoint, clock=clock, monotonic=time_.monotonic, pacer=pacer
    )
    port = HeliusProviderPort(
        transport,
        endpoint,
        max_requests=450,
        duration_seconds=1800,
        sleep=time_.sleep,
        monotonic=time_.monotonic,
    )
    budget = await _ledger(ledger_db, clock, claim=False)
    budgeted = BudgetedPort(port, budget, approval_id=APPROVAL, clock=clock)
    bind_window(port, budgeted)
    analyzer = WalletAnalyzer(
        wallet_sessions,
        budgeted,
        profile=LEAN_PILOT,
        source=SOURCE,
        ledger_id=budget.ledger_id,
        clock=clock,
        monotonic=time_.monotonic,
    )
    try:
        report = await analyzer.run(creators)
    finally:
        await http.aclose()
    return report, sim, transport


async def test_live02_readiness_the_old_pace_is_stopped_by_the_provider(wallet_sessions, ledger_db):
    """The pre-fix pace, as a pacer (a whole minute admitted at once): the
    run stops on the provider's 429 within its first second, as LIVE02 did."""
    old = SendPacer(Pace(per_second=120, per_minute=120, min_interval=1e-9))
    report, sim, transport = await _analysis(wallet_sessions, ledger_db, pacer=old)
    assert report.stop_reason == "PROVIDER_RATE_LIMITED"
    assert sim.rate_limited == 1 and transport.attempts == PROVIDER_LIMIT_PER_SECOND + 1
    assert paced(sim.sent_at)["per_second"] == PROVIDER_LIMIT_PER_SECOND + 1


async def test_live02_readiness_the_pilot_pace_runs_through(wallet_sessions, ledger_db):
    report, sim, transport = await _analysis(wallet_sessions, ledger_db, pacer=None)
    summary = report.summary()
    assert report.stop_reason is None and sim.rate_limited == 0
    assert transport.attempts == len(sim.sent_at) > PROVIDER_LIMIT_PER_SECOND + 1
    seen = paced(sim.sent_at)
    assert seen["per_second"] <= PILOT_PER_SECOND and seen["min_gap"] >= PILOT_MIN_INTERVAL
    stats = transport.pacer.stats()
    assert stats["max_per_rolling_second"] <= PILOT_PER_SECOND
    assert stats["min_gap_ms"] >= 125 and stats["refused_unpaced"] == 0
    assert summary["summary_version"] == 3 and summary["not_reached"] == 0


async def test_the_simulated_pilot_reports_its_pace(pilot):  # noqa: F811
    await pilot.setup()
    result = await pilot.run()
    pace = result["send_pace"]
    assert pace["starts"] == result["http_attempts"] > PILOT_PER_SECOND
    assert pace["max_per_rolling_second"] <= PILOT_PER_SECOND
    assert pace["max_per_rolling_minute"] <= PILOT_PER_MINUTE
    assert pace["min_gap_ms"] >= 125 and pace["refused_unpaced"] == 0
    assert pace["waited_seconds"] > 0  # virtual time: the waits really happened


def test_each_rule_binds_on_its_own():
    """With the pilot pace the 125 ms gap alone already yields 8 a second; a
    pace whose second cap is tighter than its gap shows that rule holds too."""
    now = [0.0]
    pacer = SendPacer(Pace(per_second=3, per_minute=5, min_interval=0.1), monotonic=lambda: now[0])
    for at in (0.0, 0.1, 0.2):
        now[0] = at
        pacer.record()
    assert pacer.delay(0.3) == pytest.approx(0.7)  # the second's cap, not the gap
    now[0] = 0.3
    with pytest.raises(PaceViolation, match="SEND_BEFORE_ITS_PACE"):
        pacer.record()
    for at in (1.0, 1.1):
        now[0] = at
        pacer.record()
    assert pacer.delay(1.2) == pytest.approx(58.8)  # the minute's cap
    assert pacer.stats()["max_per_rolling_second"] == 3


async def test_the_provider_port_waits_for_a_caller_without_the_ledger(ledger_db):
    """A caller that arms the transport itself (no budgeted port) is paced by
    the provider port too: it waits, it is not refused."""
    rig = await _rig(ledger_db)
    for i in range(12):
        rig.transport.arm("getTransaction")
        await rig.port.transaction(synthetic_signature(f"direct:{i}"), commitment="finalized")
    seen = paced(rig.sim.sent_at)
    assert len(rig.sim.sent_at) == 12 and rig.sim.rate_limited == 0
    assert seen["per_second"] <= PILOT_PER_SECOND and seen["min_gap"] >= PILOT_MIN_INTERVAL
    assert rig.transport.pacer.stats()["refused_unpaced"] == 0
