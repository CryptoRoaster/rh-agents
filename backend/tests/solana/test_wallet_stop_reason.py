"""The reason a closed gate names survives the whole sending path (offline).

RL01-FINAL-REVIEW P2-02: the run's gate (`WalletAnalyzer._closed`, the
budgeted port's `closed`) names why no request may be sent: STOP_REQUESTED,
EXCLUSIVITY_LOST, TIME_LIMIT. The provider port and its `RpcClient` reduced
it to a bool and reported every close they saw as TIME_LIMIT, so a stop or a
lost exclusivity after the reservation (during the audit write, the client's
own minute wait, just before the transport) was audited as
`NOT_SENT:TIME_LIMIT` and became the run's stop reason.

These tests close the gate at each of the seven checks on one send, wired as
`live.run_pilot` wires it (`live.bind_window`), and assert: nothing is sent,
a reservation made is released as not sent, and the reason is the gate's own.
SimulatedHelius, SQLite ledgers and a virtual clock; no socket, no key.
"""

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select

from src.solana.live.budget import Budget, BudgetLimits
from src.solana.live.rpc import ProviderWindowClosed, RpcClient
from src.solana.wallets.analysis import BudgetedPort, RunStop, WalletAnalyzer
from src.solana.wallets.helius import GuardedTransport, HeliusEndpoint, HeliusProviderPort
from src.solana.wallets.history import LEAN_PILOT
from src.solana.wallets.live import bind_window
from src.solana.wallets.simulated import (
    SimulatedHelius,
    pilot_scenario,
    register_synthetic_creators,
    synthetic_key,
    synthetic_signature,
)
from src.solana.wallets.sql import analysis_runs, provider_calls
from tests.solana.test_provider_budget import Clock
from tests.solana.test_wallet_rate_limit import (
    APPROVAL,
    DUMMY_KEY,
    Rig,
    VirtualTime,
    _fill_second,
    _ledger,
    _reservations,
    _rig,
)
from tests.solana.test_wallet_transport import SOURCE

REASONS = ("STOP_REQUESTED", "EXCLUSIVITY_LOST", "TIME_LIMIT")
CHECKS_ON_ONE_SEND = 7  # analysis 237, 240 (pace), 269; helius _rpc pace; rpc 101, 103, 117


def _wire(rig: Rig, gate: Callable[[], str | None]) -> None:
    """As `live.run_pilot` wires it: the run's gate, and the port bound to it."""
    rig.budgeted.closed = gate
    bind_window(rig.port, rig.budgeted)


def _closing_from(k: int, reason: str) -> tuple[Callable[[], str | None], list[int]]:
    calls = [0]

    def gate() -> str | None:
        calls[0] += 1
        return reason if calls[0] >= k else None

    return gate, calls


async def test_one_send_asks_the_gate_at_seven_checks(ledger_db):
    rig = await _rig(ledger_db)
    gate, calls = _closing_from(10**9, "STOP_REQUESTED")
    _wire(rig, gate)
    await rig.budgeted.transaction(synthetic_signature("n"), rig.creator, commitment="finalized")
    assert len(rig.sim.requests) == 1
    assert calls[0] == CHECKS_ON_ONE_SEND


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("k", range(1, CHECKS_ON_ONE_SEND + 1))
async def test_the_gate_closing_at_any_check_keeps_its_reason_and_sends_nothing(
    ledger_db, k, reason
):
    rig = await _rig(ledger_db)
    gate, _ = _closing_from(k, reason)
    _wire(rig, gate)
    with pytest.raises(RunStop) as stop:
        await rig.budgeted.transaction(
            synthetic_signature(f"k{k}"), rig.creator, commitment="finalized"
        )
    assert stop.value.reason == reason
    assert not isinstance(stop.value, ProviderWindowClosed)
    assert len(rig.sim.requests) == 0 and rig.port.attempts == 0
    states = await _reservations(rig.budget)
    if k <= 2:  # before the reservation (the first check, the pace's gate)
        assert states == []
    else:  # reserved, then provably not sent: released, labelled with the reason
        assert states == [("RELEASED", False, f"NOT_SENT:{reason}")]
    assert [call.outcome for call in rig.budgeted.calls] == (
        [] if k <= 2 else [f"NOT_SENT:{reason}"]
    )


@pytest.mark.parametrize("reason", REASONS)
async def test_a_close_during_the_audit_write_keeps_its_reason(ledger_db, reason):
    rig = await _rig(ledger_db)
    flag: list[str] = []
    _wire(rig, lambda: flag[0] if flag else None)
    written: list[str] = []

    async def sink(record: Any) -> None:
        written.append(record.outcome)
        if record.outcome == "IN_FLIGHT":
            flag.append(reason)  # closed while the audit row is written

    rig.budgeted.sink = sink
    with pytest.raises(RunStop) as stop:
        await rig.budgeted.transaction(
            synthetic_signature("a"), rig.creator, commitment="finalized"
        )
    assert stop.value.reason == reason
    assert len(rig.sim.requests) == 0
    assert await _reservations(rig.budget) == [("RELEASED", False, f"NOT_SENT:{reason}")]
    assert written == ["IN_FLIGHT", f"NOT_SENT:{reason}"]


@pytest.mark.parametrize("reason", REASONS)
async def test_a_close_during_the_pace_wait_keeps_its_reason(ledger_db, reason):
    """Before the reservation: the budgeted port's own wait for the pace."""
    rig = await _rig(ledger_db)
    await _fill_second(rig)
    closes_at = rig.time.now + 0.05  # inside the next wait
    _wire(rig, lambda: reason if rig.time.now >= closes_at else None)
    before = await _reservations(rig.budget)
    with pytest.raises(RunStop) as stop:
        await rig.budgeted.transaction(
            synthetic_signature("late"), rig.creator, commitment="finalized"
        )
    assert stop.value.reason == reason
    assert len(rig.sim.requests) == 8 and await _reservations(rig.budget) == before


@pytest.mark.parametrize("reason", REASONS)
async def test_a_close_during_the_provider_ports_own_wait_keeps_its_reason(ledger_db, reason):
    """A caller without the ledger: the provider port waits for the pace itself."""
    rig = await _rig(ledger_db)
    for i in range(8):
        rig.transport.arm("getTransaction")
        await rig.port.transaction(synthetic_signature(f"direct:{i}"), commitment="finalized")
    closes_at = rig.time.now + 0.05
    rig.port.window_closed = lambda: reason if rig.time.now >= closes_at else None
    rig.transport.arm("getTransaction")
    with pytest.raises(RunStop) as stop:
        await rig.port.transaction(synthetic_signature("direct:late"), commitment="finalized")
    assert stop.value.reason == reason
    assert len(rig.sim.requests) == 8 and rig.port.attempts == 8


@pytest.mark.parametrize("reason", REASONS)
async def test_a_close_during_the_clients_minute_wait_keeps_its_reason(ledger_db, reason):
    """After the reservation: the RpcClient's own rolling-minute wait."""
    rig = await _rig(ledger_db)
    closes_at = rig.time.now + 5.0
    _wire(rig, lambda: reason if rig.time.now >= closes_at else None)
    budget = rig.port.client.budget
    for _ in range(budget.limits.max_rpc_per_minute):  # logical requests, no HTTP start
        budget.rpc_request("getTransaction", rig.time.now)
    with pytest.raises(RunStop) as stop:
        await rig.budgeted.transaction(
            synthetic_signature("w"), rig.creator, commitment="finalized"
        )
    assert stop.value.reason == reason
    assert len(rig.sim.requests) == 0 and rig.port.attempts == 0
    assert await _reservations(rig.budget) == [("RELEASED", False, f"NOT_SENT:{reason}")]


async def test_a_bare_true_is_still_the_closed_time_window(ledger_db):
    """A gate that names no reason (a bool, as before) is reported as before."""
    rig = await _rig(ledger_db)
    rig.port.window_closed = lambda: True
    rig.transport.arm("getTransaction")
    with pytest.raises(RunStop, match="TIME_LIMIT"):
        await rig.port.transaction(synthetic_signature("b"), commitment="finalized")
    assert len(rig.sim.requests) == 0


@pytest.mark.parametrize(
    "named",
    [
        "provider window closed: /Users/someone/.helius-key",
        f"https://mainnet.helius-rpc.com/?api-key={DUMMY_KEY}",  # the dummy, never a key
        "stop requested",
        "X" * 41,
    ],
)
async def test_free_text_from_a_gate_is_never_passed_on(ledger_db, named):
    """Only a plain code travels; free text (a path, a URL with a key) does not."""
    from src.solana.wallets.analysis import stop_code

    rig = await _rig(ledger_db)
    rig.port.window_closed = lambda: named
    rig.transport.arm("getTransaction")
    with pytest.raises(RunStop) as stop:
        await rig.port.transaction(synthetic_signature("t"), commitment="finalized")
    assert stop.value.reason == "STOP_REQUESTED"
    assert len(rig.sim.requests) == 0
    assert stop_code(named, "STOP_REQUESTED") == "STOP_REQUESTED"
    assert stop_code("EXCLUSIVITY_LOST", "STOP_REQUESTED") == "EXCLUSIVITY_LOST"


# --- the RpcClient stays as it was for its other consumers ---------------------------------


class _NoPort:
    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> Any:
        raise AssertionError("nothing may be sent")


@pytest.mark.parametrize(
    ("closed", "reason"),
    [(True, None), ("EXCLUSIVITY_LOST", "EXCLUSIVITY_LOST")],
)
async def test_the_rpc_client_names_the_reason_only_when_it_is_given_one(closed, reason):
    client = RpcClient(
        _NoPort(), "http://unused.invalid", Budget(BudgetLimits()), closed=lambda: closed
    )
    with pytest.raises(ProviderWindowClosed) as error:
        await client.call("getSlot", [])
    assert str(error.value) == "provider window closed"  # unchanged message
    assert error.value.reason == reason
    assert client.refused_after_close == 1


def test_the_window_closed_error_is_constructed_as_before():
    error = ProviderWindowClosed("provider window closed")
    assert str(error) == "provider window closed" and error.reason is None


# --- the analyzer: the run's stop reason and its audit ---------------------------------------


async def test_the_run_report_and_audit_keep_a_lost_exclusivity(wallet_sessions, ledger_db):
    """Exclusivity lost after the first reservation was audited: the analyzer's
    run stops with EXCLUSIVITY_LOST, in its report, its run row and its audit."""
    clock = Clock()
    time_ = VirtualTime(clock)
    creators = [synthetic_key(f"reason:{i}") for i in range(2)]
    await register_synthetic_creators(wallet_sessions, creators, now=clock())
    sim = SimulatedHelius(
        pilot_scenario(creators, prefix="reason"), clock=clock, monotonic=time_.monotonic
    )
    endpoint = HeliusEndpoint(DUMMY_KEY)
    transport = GuardedTransport(sim, endpoint, clock=clock, monotonic=time_.monotonic)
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

    def stop_requested() -> str | None:
        # Lost once the first request's IN_FLIGHT row is written (as the
        # 30 s re-scan could find it): every check from then on is past the
        # reservation, in the provider port or its client.
        calls = budgeted.calls
        lost = bool(calls) and calls[0].persisted
        return "EXCLUSIVITY_LOST" if lost else None

    analyzer = WalletAnalyzer(
        wallet_sessions,
        budgeted,
        profile=LEAN_PILOT,
        source=SOURCE,
        ledger_id=budget.ledger_id,
        clock=clock,
        monotonic=time_.monotonic,
        stop_requested=stop_requested,
    )
    report = await analyzer.run(creators)
    assert len(sim.requests) == 0
    assert report.stop_reason == "EXCLUSIVITY_LOST"
    assert await _reservations(budget) == [("RELEASED", False, "NOT_SENT:EXCLUSIVITY_LOST")]
    async with wallet_sessions() as session:
        [run] = (await session.execute(select(analysis_runs))).all()
        outcomes = [row.outcome for row in (await session.execute(select(provider_calls))).all()]
    assert (run.status, run.stop_reason) == ("STOPPED", "EXCLUSIVITY_LOST")
    assert outcomes == ["NOT_SENT:EXCLUSIVITY_LOST"]
