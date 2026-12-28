"""The calibrated reservation: off by default, bound per window, self-revoking."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from src.solana.providerbudget.ledger import BillingStatement, record_billing_statement
from src.solana.providerbudget.sql import approvals, reservations
from src.solana.wallets import enrichseries as es
from src.solana.wallets.analytics import costmodel, tariff
from tests.solana.test_wallet_enrichment import Rig, seed_default
from tests.solana.test_wallet_operation import OP, controller, journal, operation_rig, stop_after

VERSION = costmodel.CALIBRATED.version
HISTORY = costmodel.HISTORY_METHODS
LIMITS = {"WALLET_INTEL": 16_000, "DISCOVERY": 2_000, "MONITORING": 1_000, "ATLAS": 1_000}


def interval(delta: int | None, *, history: int = 1_000, ws: tuple[int, int] = (0, 0)) -> Any:
    usage = {"getTransaction": {"answered": history}, "getMultipleAccounts": {"answered": 100}}
    return {"from": "a", "to": "b", **costmodel.judge_interval(usage, delta, websocket=ws)}


async def reading(rig: Rig, credits: int) -> None:
    await record_billing_statement(
        rig.budget.sessions,
        BillingStatement(
            provider="HELIUS_FREE",
            period_id="cwd-test-2026-12",
            credits_used=credits,
            as_of=rig.clock(),
            basis="PROVIDER_DASHBOARD",
            provenance={"test": True},
        ),
        now=rig.clock(),
    )


async def calls(rig: Rig, count: int, *, at: datetime) -> None:
    row = {
        "provider": "HELIUS_FREE",
        "consumer": "WALLET_INTEL",
        "approval_id": "EARLIER",
        "method": "getTransaction",
        "reserved": 10,
        "expected": 1,
        "state": "SETTLED",
        "request_sent": True,
        "outcome": "OK",
        "counter_keys": [],
        "created_at": at,
        "settled_at": at,
    }
    async with rig.budget.sessions.begin() as session:
        await session.execute(
            reservations.insert(),
            [
                *({"id": uuid4(), **row} for _ in range(count)),
                {"id": uuid4(), **row, "method": "getMultipleAccounts", "reserved": 1},
            ],
        )


async def measured_rig(tmp_path: Any, wallet_sessions: Any, ledger_db: Any, billed: int) -> Rig:
    """300 history calls on an earlier day between two dashboard readings."""
    await seed_default(wallet_sessions)
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    await reading(rig, 1_000)
    await calls(rig, 300, at=rig.clock() + timedelta(minutes=5))
    rig.clock.move(days=1)
    await reading(rig, 1_000 + billed)
    rig.clock.move(minutes=1)
    return rig


async def enable(rig: Rig, **change: Any) -> dict[str, Any]:
    values = {"enabled": True, "operator": "operator", "confirm_model": VERSION, **change}
    return await tariff.switch(rig.wallet_sessions, rig.budget.sessions, now=rig.clock(), **values)


async def reserved_per_history_call(rig: Rig) -> set[int]:
    async with rig.budget.sessions() as session:
        rows = await session.execute(
            select(reservations.c.reserved).where(
                reservations.c.approval_id.like(f"{OP}_W%"), reservations.c.method.in_(HISTORY)
            )
        )
        return {int(value) for value in rows.scalars()}


def test_a_reading_supports_the_reservation_only_if_it_covers_every_doubt():
    assert tariff.supported([])[:2] == (False, "NO_READING")
    assert tariff.supported([interval(1_100)])[0]
    assert tariff.supported([interval(10_100)])[1] == "READING:SUPPORTS_WORST_CASE"
    assert tariff.supported([interval(5_000)])[1] == "READING:USAGE_OUTSIDE_LEDGER"
    # An unmeasured WebSocket share could hide a dearer history call: 2.4 on average.
    hidden = tariff.supported([interval(2_500, ws=(0, 3_000))])
    assert hidden[1] == "READING_ABOVE_RESERVATION" and hidden[2]["history_cost_max"] == 2.4
    assert tariff.supported([interval(2_500, ws=(1_000, 3_000))])[0]
    alone = {"getTransaction": {"answered": 300}}
    for delta, good in ((300, True), (3_000, False), (100, False)):
        single = {"from": "a", "to": "b", **costmodel.judge_interval(alone, delta)}
        assert single["verdict"] == "MEASURED_SINGLE_METHOD"
        assert tariff.supported([single])[0] is good
    # The newest telling reading decides; one over a few calls decides nothing.
    assert not tariff.supported([interval(1_100), interval(10_100)])[0]
    assert tariff.supported([interval(1_100), interval(None, history=5)])[0]


def test_the_guard_keeps_a_day_in_the_plan_even_at_the_dearest_price():
    def at(hour: int) -> datetime:
        return datetime(2026, 12, 29, hour, tzinfo=UTC)

    whole = tariff.guard_requests(0, LIMITS, at(23), slots=6)
    assert whole == (1_000_000 // 31 - 4_000) // 10
    assert (whole * 10 + 4_000) * 31 <= 1_000_000
    assert tariff.guard_requests(0, LIMITS, at(0), slots=6) == whole // 6  # spread over the day
    assert tariff.guard_requests(whole * 10, LIMITS, at(23), slots=6) == 0
    dearer = {**LIMITS, "MONITORING": 16_000}  # a larger share of another consumer counts
    assert tariff.guard_requests(0, dearer, at(23), slots=6) < whole


def test_only_the_models_own_name_lowers_a_windows_reservation():
    assert tariff.bound_reservation({"cost_model": VERSION})["getTransaction"] == 2
    for provenance in (None, {}, {"cost_model": "other"}, {"cost_model": {"getTransaction": 1}}):
        assert tariff.bound_reservation(provenance)["getTransaction"] == 10


async def test_activation_needs_an_operator_the_model_and_a_supporting_reading(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await measured_rig(tmp_path, wallet_sessions, ledger_db, billed=3_001)
    with pytest.raises(tariff.TariffRefused, match="READING:SUPPORTS_WORST_CASE"):
        await enable(rig)
    with pytest.raises(tariff.TariffRefused, match="OPERATOR_REQUIRED"):
        await enable(rig, operator=" ")
    with pytest.raises(tariff.TariffRefused, match="CONFIRM_MODEL"):
        await enable(rig, confirm_model="x")
    assert await tariff.activation(wallet_sessions) == {}


async def test_without_an_activation_a_window_reserves_the_conservative_cost(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await measured_rig(tmp_path, wallet_sessions, ledger_db, billed=301)
    stop_after(rig, 2)
    assert await controller(rig).run() == 0, [r for r in journal(rig) if r["event"] == "UNEXPECTED"]
    assert await reserved_per_history_call(rig) == {10}
    (started, *_) = [r for r in journal(rig) if r["event"] == "WINDOW_STARTED"]
    assert started["cost_model"]["reason"] == "NOT_ACTIVATED"


async def test_an_activated_window_reserves_two_within_the_guard_and_is_bound_to_it(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await measured_rig(tmp_path, wallet_sessions, ledger_db, billed=301)
    entry = await enable(rig)
    assert entry["evidence"]["history_cost_max"] == 1.0
    stop_after(rig, 2)
    assert await controller(rig).run() == 0, [r for r in journal(rig) if r["event"] == "UNEXPECTED"]
    assert await reserved_per_history_call(rig) == {2}
    async with rig.budget.sessions() as session:
        window = (
            await session.execute(
                select(approvals).where(approvals.c.approval_id == rig.windows[0])
            )
        ).one()
    assert window.provenance["cost_model"] == VERSION
    slot_share = tariff.guard_requests(0, {}, rig.clock(), slots=es.PACING_SLOTS)
    assert 0 < window.request_limit <= slot_share


async def test_a_contradicting_reading_or_a_switch_off_returns_to_the_conservative_cost(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await measured_rig(tmp_path, wallet_sessions, ledger_db, billed=301)
    await enable(rig)

    async def now() -> tariff.Choice:
        return await tariff.choose(
            wallet_sessions, rig.budget.sessions, day_limits=LIMITS, now=rig.clock(), slots=6
        )

    assert (await now()).calibrated
    await calls(rig, 300, at=rig.clock())
    rig.clock.move(minutes=5)
    await reading(rig, 1_301 + 3_001)  # the tariff changed
    found = await now()
    assert not found.calibrated and found.reason == "READING:SUPPORTS_WORST_CASE"
    await enable(rig, enabled=False)
    assert (await now()).reason == "NOT_ACTIVATED"


async def test_an_unreadable_state_is_dear_never_cheap(tmp_path, wallet_sessions, ledger_db):
    rig = await measured_rig(tmp_path, wallet_sessions, ledger_db, billed=301)
    await enable(rig)

    def broken() -> Any:
        raise OSError("gone")

    found = await tariff.choose(
        wallet_sessions,
        broken,  # type: ignore[arg-type]
        day_limits=LIMITS,
        now=rig.clock(),
        slots=6,
    )
    assert not found.calibrated and found.reason == "UNREADABLE:OSError"


async def test_a_spent_guard_waits_for_the_next_slot_instead_of_opening_a_window(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await measured_rig(tmp_path, wallet_sessions, ledger_db, billed=301)
    await enable(rig)
    await calls(rig, 2_830, at=rig.clock())  # today, worst case: the whole day's share
    stop_after(rig, 1)
    assert await controller(rig).run() == 0, [r for r in journal(rig) if r["event"] == "UNEXPECTED"]
    assert rig.windows == []
    reasons = [r.get("reason") for r in journal(rig) if r["event"] == "STATE"]
    assert "BUDGET:WORST_CASE_GUARD" in reasons
    async with rig.budget.sessions() as session:
        opened = await session.scalar(
            select(func.count()).where(approvals.c.approval_id.like(f"{OP}_W%"))
        )
    assert opened == 0


async def test_the_stored_cost_document_names_the_model_in_force(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await measured_rig(tmp_path, wallet_sessions, ledger_db, billed=301)
    before = costmodel.model_document(activation=None)
    after = costmodel.model_document(activation=await enable(rig))
    assert before["in_force"]["reserved"]["getTransaction"] == 10
    assert after["in_force"]["reserved"]["getTransaction"] == 2
    assert "freigegeben" in after["decision"]
