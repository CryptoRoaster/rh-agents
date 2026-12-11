"""The shared provider budget: atomic, persistent, fail closed. Offline only.

Time is a test clock (never the system clock). Ledgers live in throwaway
SQLite files or throwaway PostgreSQL schemas (TEST_DATABASE_URL).
"""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.solana.live.run import CONSUMED_APPROVALS as LIVE_CONSUMED
from src.solana.providerbudget.ledger import (
    CONSUMED_APPROVALS,
    ApprovalSpec,
    ApprovalState,
    BillingPeriodSpec,
    BudgetRefused,
    Consumer,
    LedgerPlan,
    SharedBudget,
    init_ledger,
    register_billing_period,
)
from src.solana.providerbudget.persistence import (
    BudgetIsolationError,
    LedgerUnavailable,
    assert_budget_database,
    budget_url,
    migrate,
    pinned_ledger,
)
from src.solana.providerbudget.sql import SCHEMA, approvals, clock_events, counters, identity

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
PLAN = LedgerPlan(
    day_reserved_limit=100,
    month_reserved_limit=250,
    consumer_day_limits={"DISCOVERY": 60, "WALLET_INTEL": 40},
)
PERIOD = BillingPeriodSpec(
    provider="HELIUS_FREE",
    period_id="test-2026-12",
    starts_at=datetime(2026, 12, 6, tzinfo=UTC),
    ends_at=datetime(2027, 1, 6, tzinfo=UTC),
    provider_plan_credits=1_000_000,
    reserved_limit=1_000,
    provenance={"test": True},
)


class Clock:
    """A test wall clock with its own monotonic clock.

    `move` is time passing (forward: both clocks advance; backward: only the
    wall clock, i.e. someone set it back). `jump` sets the wall clock only."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now
        self.mono = 1_000.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def move(self, **delta: float) -> None:
        step = timedelta(**delta)
        self.now = self.now + step
        if step > timedelta(0):
            self.mono += step.total_seconds()

    def jump(self, **delta: float) -> None:
        self.now = self.now + timedelta(**delta)


async def _no_check(connection: Any) -> None:
    """The shared test database is not named like a ledger; the guard is tested below."""


@pytest.fixture
async def ledger_db(tmp_path: Path) -> AsyncIterator[Callable[[], Any]]:
    """A factory of fresh, migrated (but not initialised) ledger databases."""
    url = os.environ.get("TEST_DATABASE_URL")
    made: list[tuple[Any, str | None]] = []

    async def create() -> async_sessionmaker[AsyncSession]:
        schema = f"test_budget_{uuid4().hex}" if url else None
        engine = create_async_engine(
            url or f"sqlite+aiosqlite:///{tmp_path / f'ledger-{len(made)}.db'}",
            execution_options={"schema_translate_map": {SCHEMA: schema}},
            **({"pool_size": 20, "max_overflow": 10} if url else {}),
        )
        made.append((engine, schema))
        async with engine.begin() as connection:
            await migrate(connection, check=_no_check)
        return async_sessionmaker(engine, expire_on_commit=False)

    yield create
    for engine, schema in made:
        await engine.dispose()
        if url and schema:
            admin = create_async_engine(url)
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


async def _ledger(create: Callable[[], Any], clock: Clock) -> tuple[Any, SharedBudget]:
    sessions = await create()
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=PLAN, periods=[PERIOD], statements=[]
    )
    return sessions, SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )


def _approval(approval_id: str = "TEST_APPROVAL", **changes: Any) -> ApprovalSpec:
    values: dict[str, Any] = {
        "approval_id": approval_id,
        "scope": "WALLET_GRAPH_TEST",
        "provider": "HELIUS_FREE",
        "methods": ("getSignaturesForAddress", "getTransaction", "getMultipleAccounts"),
        "max_duration_seconds": 1800,
        "wallet_limit": 3,
        "request_limit": 50,
        "credit_limit": 200,
        "starts_at": T0 - timedelta(hours=1),
        "ends_at": T0 + timedelta(days=3),
        "issued_by": "test",
        "provenance": {"test": True},
    }
    values.update(changes)
    return ApprovalSpec(**values)


async def _active(budget: SharedBudget, approval_id: str = "TEST_APPROVAL", **changes: Any) -> None:
    await budget.issue(_approval(approval_id, **changes))
    await budget.activate(approval_id, actor="test")


def _reserve(
    budget: SharedBudget,
    credits: int = 10,
    *,
    consumer: Consumer = Consumer.WALLET_INTEL,
    approval: str = "TEST_APPROVAL",
    method: str = "getTransaction",
    wallet: str | None = None,
) -> Any:
    return budget.reserve(
        consumer=consumer,
        approval_id=approval,
        method=method,
        reserved=credits,
        expected=min(1, credits),
        wallet=wallet,
    )


async def _counter(sessions: Any, kind: str, key: str) -> Any:
    async with sessions() as session:
        return (
            await session.execute(
                select(counters).where(counters.c.kind == kind, counters.c.key == key)
            )
        ).one()


# --- fail closed ------------------------------------------------------------------


async def test_a_missing_or_unmigrated_ledger_is_never_created_implicitly(ledger_db, tmp_path):
    sessions = await ledger_db()
    budget = SharedBudget(sessions, ledger_id=uuid4(), clock_source=Clock())
    with pytest.raises(LedgerUnavailable, match="no identity"):
        await _reserve(budget)
    async with sessions() as session:
        assert (await session.execute(select(identity))).all() == []
    bare = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bare.db'}")
    try:
        unmigrated = SharedBudget(async_sessionmaker(bare), ledger_id=uuid4(), clock_source=Clock())
        with pytest.raises(LedgerUnavailable, match="not migrated"):
            await unmigrated.check()
    finally:
        await bare.dispose()


async def test_another_ledger_is_refused_after_a_database_switch(ledger_db):
    clock = Clock()
    first, budget = await _ledger(ledger_db, clock)
    await _active(budget)
    second, _ = await _ledger(ledger_db, clock)  # a fresh ledger: new identity
    switched = SharedBudget(second, ledger_id=budget.ledger_id, clock_source=clock)
    with pytest.raises(LedgerUnavailable, match="not the pinned ledger"):
        await _reserve(switched)
    with pytest.raises(LedgerUnavailable, match="never re-created"):
        await init_ledger(first, label="again", now=clock(), plan=PLAN, periods=[], statements=[])


async def test_the_plan_is_read_from_the_ledger_and_cannot_be_edited_unnoticed(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    async with sessions() as session, session.begin():
        row = (await session.execute(select(identity))).one()
        raised = dict(row.plan) | {"day_reserved_limit": 1_000_000}
        await session.execute(update(identity).values(plan=raised))
    with pytest.raises(LedgerUnavailable, match="digest"):
        await budget.check()


# --- caps ---------------------------------------------------------------------------


async def test_consumers_share_the_day_each_within_its_share(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, request_limit=100, credit_limit=1_000)
    for _ in range(4):
        await _reserve(budget, 10)  # wallet intelligence: 40 of its 40
    with pytest.raises(BudgetRefused, match="CONSUMER_DAY_EXHAUSTED"):
        await _reserve(budget, 10)
    for _ in range(6):
        await _reserve(budget, 10, consumer=Consumer.DISCOVERY)  # day now 100 of 100
    with pytest.raises(BudgetRefused, match="EXHAUSTED"):
        await _reserve(budget, 1, consumer=Consumer.DISCOVERY)
    day = await _counter(sessions, "DAY", "2026-12-08")
    assert (day.reserved_used, day.requests, day.expected_used) == (100, 10, 10)
    with pytest.raises(BudgetRefused, match="CONSUMER_UNKNOWN"):
        await _reserve(budget, 1, consumer=Consumer.ATLAS)  # no share in this plan


async def test_the_month_caps_the_days_and_an_exhausted_row_stays_exhausted(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    spent = 0
    with pytest.raises(BudgetRefused, match="MONTH_EXHAUSTED"):
        for day in range(6):  # 60 discovery credits a day against a 250 month
            await _daily_approval(budget, clock, f"DAY_{day}")
            for _ in range(6):
                await _reserve(budget, 10, consumer=Consumer.DISCOVERY, approval=f"DAY_{day}")
                spent += 10
            clock.move(days=1)
    assert spent == 250
    month = await _counter(sessions, "MONTH", "2026-12")
    assert month.exhausted == "MONTH_EXHAUSTED" and month.reserved_used == 250
    with pytest.raises(BudgetRefused, match="MONTH_EXHAUSTED"):
        await _reserve(budget, 1, consumer=Consumer.DISCOVERY, approval="DAY_4")


async def _daily_approval(budget: SharedBudget, clock: Clock, approval_id: str) -> None:
    await budget.issue(
        _approval(
            approval_id,
            request_limit=1_000,
            credit_limit=1_000,
            starts_at=clock() - timedelta(minutes=1),
            ends_at=clock() + timedelta(days=1),
        )
    )
    await budget.activate(approval_id, actor="test")


async def test_an_approval_caps_its_credits_requests_wallets_and_methods(ledger_db):
    clock = Clock()
    _, budget = await _ledger(ledger_db, clock)
    await _active(budget, credit_limit=30, request_limit=5, wallet_limit=2)
    await _reserve(budget, 10, wallet="WalletA")
    await _reserve(budget, 10, wallet="WalletB")
    await _reserve(budget, 1, wallet="WalletA")  # a known wallet does not count twice
    with pytest.raises(BudgetRefused, match="APPROVAL_WALLET_LIMIT"):
        await _reserve(budget, 1, wallet="WalletC")
    with pytest.raises(BudgetRefused, match="APPROVAL_METHOD_NOT_ALLOWED"):
        await _reserve(budget, 1, method="getProgramAccounts")
    with pytest.raises(BudgetRefused, match="APPROVAL_EXHAUSTED"):
        await _reserve(budget, 10)  # 21 + 10 > 30


async def test_concurrent_reservations_never_pass_a_cap(ledger_db):
    clock = Clock()
    sessions, first = await _ledger(ledger_db, clock)
    await _active(first, request_limit=1_000, credit_limit=1_000)
    second = SharedBudget(sessions, ledger_id=first.ledger_id, clock_source=clock)  # 2nd agent

    async def attempt(budget: SharedBudget, consumer: Consumer) -> bool:
        try:
            await _reserve(budget, 10, consumer=consumer)
            return True
        except BudgetRefused:
            return False

    results = await asyncio.gather(
        *(attempt(first, Consumer.DISCOVERY) for _ in range(15)),
        *(attempt(second, Consumer.WALLET_INTEL) for _ in range(15)),
    )
    day = await _counter(sessions, "DAY", "2026-12-08")
    assert sum(results) * 10 == day.reserved_used <= 100
    assert sum(results) == 10  # 60 discovery + 40 wallet intelligence


# --- settle, retry, restart ------------------------------------------------------


async def test_only_a_request_proven_unsent_gives_its_credits_back(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget)
    sent = await _reserve(budget, 10)
    unsent = await _reserve(budget, 10)
    crashed = await _reserve(budget, 10)  # never settled: a crash
    retry = await _reserve(budget, 10)  # a retry is its own reservation
    assert await budget.settle(sent.id, sent=True, outcome="OK", billed=1) == "SETTLED"
    assert await budget.settle(unsent.id, sent=False, outcome="NOT_SENT") == "RELEASED"
    assert await budget.settle(unsent.id, sent=True, outcome="OK") == "RELEASED"  # no change
    assert await budget.settle(retry.id, sent=True, outcome="PROVIDER_ERROR") == "SETTLED"
    restarted = SharedBudget(sessions, ledger_id=budget.ledger_id, clock_source=clock)
    day = await _counter(sessions, "DAY", "2026-12-08")
    assert day.reserved_used == 30 and day.released == 10 and crashed.reserved == 10
    assert (await restarted.status())["open_reservations"] == 1


async def test_a_consumed_approval_is_never_usable_again(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget)
    await _reserve(budget, 1)
    await budget.finish("TEST_APPROVAL", actor="test")
    with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
        await _reserve(budget, 1)
    with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
        await budget.activate("TEST_APPROVAL", actor="test")
    with pytest.raises(BudgetRefused, match="APPROVAL_EXISTS_CONSUMED"):
        await budget.issue(_approval())
    restarted = SharedBudget(sessions, ledger_id=budget.ledger_id, clock_source=clock)
    with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
        await _reserve(restarted, 1)


async def test_every_used_live_approval_stays_consumed_in_every_ledger(ledger_db):
    assert CONSUMED_APPROVALS == LIVE_CONSUMED
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    for approval_id in sorted(CONSUMED_APPROVALS):
        with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
            await budget.issue(_approval(approval_id))
        with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
            await _reserve(budget, 1, approval=approval_id)
    async with sessions() as session:
        states = dict(
            (await session.execute(select(approvals.c.approval_id, approvals.c.state))).all()
        )
    assert states == {item: "CONSUMED" for item in CONSUMED_APPROVALS}


async def test_an_approval_expires_by_its_duration_and_stays_expired(ledger_db):
    clock = Clock()
    _, budget = await _ledger(ledger_db, clock)
    await _active(budget, max_duration_seconds=600)
    await _reserve(budget, 1)
    clock.move(minutes=11)
    with pytest.raises(BudgetRefused, match="APPROVAL_EXPIRED"):
        await _reserve(budget, 1)
    with pytest.raises(BudgetRefused, match="APPROVAL_EXPIRED"):
        await _reserve(budget, 1)  # persisted EXPIRED, not re-checked by time only
    status = await budget.status()
    assert status["approvals"]["TEST_APPROVAL"] == ApprovalState.EXPIRED
    with pytest.raises(BudgetRefused, match="APPROVAL_NOT_STARTED|OUTSIDE_WINDOW"):
        await budget.issue(_approval("LATER", starts_at=clock() + timedelta(hours=1)))
        await budget.activate("LATER", actor="test")


# --- time ------------------------------------------------------------------------


async def test_a_clock_set_back_is_refused_and_recorded(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, max_duration_seconds=86_400)
    clock.move(hours=1)
    await _reserve(budget, 10)
    clock.jump(hours=-2)  # set back behind the watermark
    with pytest.raises(BudgetRefused, match="CLOCK_REGRESSION"):
        await _reserve(budget, 10)
    clock.jump(seconds=-3, hours=2)  # set right again, within the watermark's tolerance
    await _reserve(budget, 10)
    async with sessions() as session:
        kinds = (await session.execute(select(clock_events.c.kind))).scalars().all()
    assert kinds == ["CLOCK_REGRESSION"]


async def test_a_clock_set_forward_opens_no_new_day_without_vouched_or_confirmed_time(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, max_duration_seconds=86_400, ends_at=T0 + timedelta(days=60))
    await _reserve(budget, 10)
    clock.jump(hours=20)  # set forward in this process: tomorrow's row must not open
    with pytest.raises(BudgetRefused, match="CLOCK_FORWARD_JUMP"):
        await _reserve(budget, 10)
    async with sessions() as session:
        opened = (await session.execute(select(counters.c.key))).scalars().all()
    assert "2026-12-09" not in opened
    # A restarted process cannot tell 20 h of real time from a clock set ahead either.
    restarted = SharedBudget(
        sessions, ledger_id=budget.ledger_id, clock_source=clock, monotonic=clock.monotonic
    )
    with pytest.raises(BudgetRefused, match="CLOCK_FORWARD_JUMP"):
        await _reserve(restarted, 10)
    # An operator states the time from an independent source; a wrong statement is refused.
    with pytest.raises(BudgetRefused, match="CLOCK_CONFIRMATION_MISMATCH"):
        await restarted.confirm_clock(actor="operator", stated=clock() - timedelta(hours=20))
    await restarted.confirm_clock(actor="operator", stated=clock() + timedelta(seconds=30))
    await _reserve(restarted, 10)
    assert (await _counter(sessions, "DAY", "2026-12-09")).reserved_used == 10
    with pytest.raises(BudgetRefused, match="CLOCK_CONFIRMATION_NOT_NEEDED"):
        await restarted.confirm_clock(actor="operator", stated=clock())
    async with sessions() as session:
        kinds = (await session.execute(select(clock_events.c.kind))).scalars().all()
    assert kinds.count("CLOCK_FORWARD_JUMP") == 2 and "CLOCK_FORWARD_CONFIRMED" in kinds
    clock.jump(days=30)  # past the registered period: never opened from the clock
    with pytest.raises(BudgetRefused, match="CLOCK_FORWARD_JUMP"):
        await _reserve(restarted, 1)


async def test_time_this_process_watched_pass_crosses_days_and_months(ledger_db):
    clock = Clock(datetime(2026, 12, 31, 18, 0, tzinfo=UTC))
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, max_duration_seconds=86_400, ends_at=clock() + timedelta(days=2))
    await _reserve(budget, 10)
    clock.move(hours=8)  # a quiet night: UTC day, month (2027-01) inside one period
    await _reserve(budget, 10)
    assert (await _counter(sessions, "DAY", "2027-01-01")).reserved_used == 10
    assert (await _counter(sessions, "MONTH", "2027-01")).reserved_used == 10
    assert (await _counter(sessions, "BILLING", PERIOD.period_id)).reserved_used == 20
    async with sessions() as session:
        kinds = (await session.execute(select(clock_events.c.kind))).scalars().all()
    assert kinds == ["CLOCK_FORWARD_IDLE"]


async def test_a_clock_set_within_a_running_process_is_refused_for_good(ledger_db):
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, max_duration_seconds=86_400)
    await _reserve(budget, 10)
    clock.jump(hours=2)  # below the jump threshold, but the monotonic clock disagrees
    with pytest.raises(BudgetRefused, match="CLOCK_DRIFT"):
        await _reserve(budget, 10)
    clock.jump(hours=-2)  # set right again: this process stays refused
    with pytest.raises(BudgetRefused, match="CLOCK_DRIFT"):
        await _reserve(budget, 10)
    async with sessions() as session:
        kinds = (await session.execute(select(clock_events.c.kind))).scalars().all()
    assert kinds == ["CLOCK_DRIFT"]


async def test_a_new_billing_period_only_by_registration(ledger_db):
    clock = Clock(datetime(2027, 1, 5, 23, 0, tzinfo=UTC))
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, ends_at=datetime(2027, 1, 8, tzinfo=UTC), max_duration_seconds=86_400)
    await _reserve(budget, 10)
    clock.move(hours=2)  # 2027-01-06 01:00: the period has ended
    with pytest.raises(BudgetRefused, match="BILLING_PERIOD_UNREGISTERED"):
        await _reserve(budget, 10)
    await register_billing_period(
        sessions,
        BillingPeriodSpec(
            provider="HELIUS_FREE",
            period_id="test-2027-01",
            starts_at=datetime(2027, 1, 6, tzinfo=UTC),
            ends_at=datetime(2027, 2, 6, tzinfo=UTC),
            provider_plan_credits=1_000_000,
            reserved_limit=1_000,
            provenance={"test": True},
        ),
        now=clock(),
    )
    await _reserve(budget, 10)
    assert (await _counter(sessions, "BILLING", "test-2027-01")).reserved_used == 10
    with pytest.raises(ValueError, match="never overlap"):
        await register_billing_period(sessions, PERIOD, now=clock())


async def test_naive_times_are_refused(ledger_db):
    sessions = await ledger_db()
    with pytest.raises(ValueError, match="time zone"):
        await init_ledger(sessions, label="x", now=datetime(2026, 12, 8), periods=[], statements=[])


# --- isolation ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("", "not set"),
        ("sqlite+aiosqlite:///solana_budget.db", "postgresql\\+asyncpg"),
        ("postgresql+asyncpg://u@/rh_agents", "'solana' and 'budget'"),
        ("postgresql+asyncpg://u@/solana_wallet_budget", "wallet database"),
        ("postgresql+asyncpg://u@/solana_budget_copy", "wallet database"),
    ],
)
def test_the_budget_url_must_name_a_dedicated_ledger(value, message):
    with pytest.raises(BudgetIsolationError, match=message):
        budget_url({"SOLANA_BUDGET_DATABASE_URL": value})
    assert budget_url({"SOLANA_BUDGET_DATABASE_URL": "postgresql+asyncpg://u@/solana_budget"})


def test_the_ledger_id_must_be_pinned():
    with pytest.raises(LedgerUnavailable):
        pinned_ledger({})
    value = uuid4()
    assert pinned_ledger({"SOLANA_BUDGET_LEDGER_ID": str(value)}) == value


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="PostgreSQL guard")
async def test_the_guard_refuses_a_database_not_named_for_the_ledger():
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            with pytest.raises(BudgetIsolationError):
                await assert_budget_database(connection)
    finally:
        await engine.dispose()


def test_the_budget_package_imports_no_network_client():
    import ast

    root = Path(__file__).resolve().parents[2] / "src" / "solana" / "providerbudget"
    banned = {"httpx", "websockets", "aiohttp", "requests", "solana", "solders", "nacl"}
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            for name in names:
                assert name.split(".")[0] not in banned, (path.name, name)
                assert not name.startswith("src.solana.live.") or name == "src.solana.live.costs"


async def test_status_marks_the_counters_today_charges(ledger_db):
    clock = Clock()
    _, budget = await _ledger(ledger_db, clock)
    await _active(budget)
    await _reserve(budget)
    clock.move(days=1)
    status = await budget.status()
    current = {(row["kind"], row["key"]): row["current"] for row in status["counters"]}
    assert current[("DAY", "2026-12-08")] is False and current[("MONTH", "2026-12")] is True
    assert current[("CONSUMER_DAY", "2026-12-08:WALLET_INTEL")] is False
    assert current[("BILLING", PERIOD.period_id)] is True
    assert current[("APPROVAL", "TEST_APPROVAL")] is False
    assert [row["running"] for row in status["billing_periods"]] == [True]


async def test_activation_passes_the_clock_watermark(ledger_db):
    clock = Clock()
    _, budget = await _ledger(ledger_db, clock)
    await _active(budget)  # sets the watermark at T0
    await budget.issue(_approval("LATE_APPROVAL"))
    clock.move(hours=-1)  # a clock set back cannot stretch an approval's end
    with pytest.raises(BudgetRefused, match="CLOCK_REGRESSION"):
        await budget.activate("LATE_APPROVAL", actor="test")
    clock.jump(hours=1)  # set right again
    end = await budget.activate("LATE_APPROVAL", actor="test")
    assert end == T0 + timedelta(seconds=1800)


# --- approval claim ------------------------------------------------------------------


async def test_an_approval_is_claimed_by_one_run_once_and_binds_its_reservations(ledger_db):
    clock = Clock()
    _, budget = await _ledger(ledger_db, clock)
    await budget.issue(_approval())
    with pytest.raises(BudgetRefused, match="APPROVAL_ISSUED"):
        await budget.claim("TEST_APPROVAL", run_token="run-one-token", actor="test")
    await budget.activate("TEST_APPROVAL", actor="test")
    with pytest.raises(BudgetRefused, match="APPROVAL_NOT_CLAIMED"):
        await budget.reserve(
            consumer=Consumer.WALLET_INTEL,
            approval_id="TEST_APPROVAL",
            method="getTransaction",
            reserved=10,
            expected=1,
            wallet=None,
            claim="run-one-token",
        )
    await budget.claim("TEST_APPROVAL", run_token="run-one-token", actor="test")
    info = await budget.approval("TEST_APPROVAL")
    assert info is not None and info["claimed"] and info["state"] == "ACTIVE"
    with pytest.raises(BudgetRefused, match="APPROVAL_ALREADY_CLAIMED"):
        await budget.claim("TEST_APPROVAL", run_token="run-two-token", actor="test")
    for claim in (None, "run-two-token"):
        with pytest.raises(BudgetRefused, match="APPROVAL_CLAIMED_BY_ANOTHER_RUN"):
            await budget.reserve(
                consumer=Consumer.WALLET_INTEL,
                approval_id="TEST_APPROVAL",
                method="getTransaction",
                reserved=10,
                expected=1,
                wallet=None,
                claim=claim,
            )
    await budget.reserve(
        consumer=Consumer.WALLET_INTEL,
        approval_id="TEST_APPROVAL",
        method="getTransaction",
        reserved=10,
        expected=1,
        wallet=None,
        claim="run-one-token",
    )
    await budget.finish("TEST_APPROVAL", actor="test")
    with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
        await budget.claim("TEST_APPROVAL", run_token="run-three-token", actor="test")
    for approval_id in CONSUMED_APPROVALS:
        with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
            await budget.claim(approval_id, run_token="run-four-token", actor="test")
    assert await budget.approval("UNKNOWN_APPROVAL") is None


async def test_status_shows_the_plan_digest_and_every_statement_with_its_time(ledger_db):
    from src.solana.providerbudget.ledger import BillingStatement, record_billing_statement

    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    stated = T0 - timedelta(hours=1)
    for credits in (1_026, 1_100):  # two readings are two records, never a sum
        await record_billing_statement(
            sessions,
            BillingStatement(
                provider="HELIUS_FREE",
                period_id=PERIOD.period_id,
                credits_used=credits,
                basis="PROVIDER_DASHBOARD",
                provenance={"test": True},
                as_of=stated,
            ),
            now=clock(),
        )
    status = await budget.status()
    assert len(status["plan_sha256"]) == 64
    assert [item["credits_used"] for item in status["billing_statements"]] == [1_026, 1_100]
    assert {item["as_of"] for item in status["billing_statements"]} == {stated.isoformat()}
    assert all(item["reserved_used"] == 0 for item in status["counters"])


async def test_a_reservation_and_its_clock_events_commit_together(ledger_db, monkeypatch):
    """Found in review: events written in a second transaction after the reservation."""
    clock = Clock(datetime(2026, 12, 31, 18, 0, tzinfo=UTC))
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, max_duration_seconds=86_400, ends_at=clock() + timedelta(days=2))
    await _reserve(budget, 10)
    clock.move(hours=8)

    async def no_second_transaction(events: Any) -> None:
        raise AssertionError("a reservation writes its events in its own transaction")

    monkeypatch.setattr(budget, "_events", no_second_transaction)
    await _reserve(budget, 10)
    async with sessions() as session:
        kinds = (await session.execute(select(clock_events.c.kind))).scalars().all()
    assert kinds == ["CLOCK_FORWARD_IDLE"]
