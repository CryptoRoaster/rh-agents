"""The continuous paper series (RH-CONTINUOUS-PAPER-TRADING-01). Offline only.

Ledgers are throwaway SQLite files (or PostgreSQL schemas with
TEST_DATABASE_URL); time is a test clock; a window is a fake executor that
issues, activates, reserves and consumes its one-time approval in the real
ledger exactly as the runner would. Nothing is contacted.
"""

import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.solana import seriesview
from src.solana.live import paperseries as ps
from src.solana.live import stream_pilot as sp
from src.solana.providerbudget.ledger import (
    ApprovalSpec,
    ApprovalState,
    BillingPeriodSpec,
    BudgetRefused,
    Consumer,
    LedgerPlan,
    SharedBudget,
    init_ledger,
)
from src.solana.providerbudget.persistence import migrate
from src.solana.providerbudget.sql import SCHEMA

SERIES = "RH_SOLANA_STREAM_PAPER_SERIES_01"
SHA = "a" * 40
OTHER_SHA = "b" * 40
T0 = datetime(2026, 12, 21, 4, 50, tzinfo=UTC)
PERIOD = BillingPeriodSpec(
    provider="HELIUS_FREE",
    period_id="test-2026-12",
    starts_at=datetime(2026, 12, 6, tzinfo=UTC),
    ends_at=datetime(2027, 1, 6, tzinfo=UTC),
    provider_plan_credits=1_000_000,
    reserved_limit=600_000,
    provenance={"test": True},
)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now
        self.mono = 1_000.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def move(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.mono += seconds


async def _no_check(connection: Any) -> None:
    """The shared test database is not named like a ledger."""


@pytest.fixture
async def ledger(tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable[SharedBudget]]]:
    url = os.environ.get("TEST_DATABASE_URL")
    made: list[tuple[Any, str | None]] = []

    async def create(clock: Clock, *, monitoring: int = 1_000) -> SharedBudget:
        schema = f"test_series_{uuid4().hex}" if url else None
        engine = create_async_engine(
            url or f"sqlite+aiosqlite:///{tmp_path / f'ledger-{len(made)}.db'}",
            execution_options={"schema_translate_map": {SCHEMA: schema}},
        )
        made.append((engine, schema))
        async with engine.begin() as connection:
            await migrate(connection, check=_no_check)
        from sqlalchemy.ext.asyncio import async_sessionmaker

        sessions = async_sessionmaker(engine, expire_on_commit=False)
        plan = LedgerPlan(
            day_reserved_limit=20_000,
            month_reserved_limit=600_000,
            consumer_day_limits={"DISCOVERY": 13_000, "MONITORING": monitoring},
        )
        ledger_id = await init_ledger(
            sessions, label="test", now=clock(), plan=plan, periods=[PERIOD], statements=[]
        )
        return SharedBudget(
            sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
        )

    yield create
    for engine, schema in made:
        await engine.dispose()
        if url and schema:
            admin = create_async_engine(url)
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


async def _series(budget: SharedBudget, clock: Clock, *, days: int = 7, sha: str = SHA) -> None:
    await budget.issue(
        ps.series_spec(SERIES, code_sha=sha, starts_at=clock(), days=days, issued_by="kai")
    )


def _window_spec(window_id: str, now: datetime) -> ApprovalSpec:
    return ApprovalSpec(
        approval_id=window_id,
        scope=sp.SCOPE,
        provider="HELIUS_FREE",
        methods=sp.METHODS,
        max_duration_seconds=sp.MAX_WINDOW_SECONDS,
        wallet_limit=0,
        request_limit=sp.MAX_CONNECTIONS + sp.MAX_HTTP_READS,
        credit_limit=sp.MAX_RESERVED_CREDITS,
        starts_at=now,
        ends_at=now + timedelta(seconds=sp.MAX_WINDOW_SECONDS),
        issued_by=f"series:{SERIES}",
        provenance={"test": True},
    )


class FakeRunner:
    """One window as the runner would spend it: issue, activate, reserve, consume."""

    def __init__(self, budget: SharedBudget, clock: Clock) -> None:
        self.budget, self.clock = budget, clock
        self.requests: list[ps.WindowRequest] = []
        self.plan: dict[int, Callable[[ps.WindowRequest], Awaitable[ps.WindowOutcome]]] = {}

    async def __call__(
        self, request: ps.WindowRequest, heartbeat: Callable[[], Awaitable[bool]]
    ) -> ps.WindowOutcome:
        self.requests.append(request)
        request.pilot_dir.mkdir(mode=0o700)
        attempt = len(self.requests)  # the plan is keyed by attempt, from 1
        if attempt in self.plan:
            return await self.plan[attempt](request)
        # As the executor does: the clock confirmed after a gap the ledger cannot vouch for.
        try:
            await self.budget.confirm_clock(actor="paper-series", stated=self.clock())
        except BudgetRefused as refused:
            assert refused.code == "CLOCK_CONFIRMATION_NOT_NEEDED"
        await ps.authorize_window(self.budget, request.window_id, code_sha=SHA, now=self.clock())
        await self.budget.issue(_window_spec(request.window_id, self.clock()))
        await self.budget.activate(request.window_id, actor="paper-series")
        await self.budget.reserve(
            consumer=Consumer.MONITORING,
            approval_id=request.window_id,
            method="websocket",
            reserved=sp.MAX_RESERVED_CREDITS,
            expected=50,
        )
        assert await heartbeat()
        self.clock.move(1_800)
        await self.budget.finish(request.window_id, actor="paper-series")
        return ps.WindowOutcome("COMPLETED", "RUN_COMPLETED", 0)


def _controller(
    budget: SharedBudget, clock: Clock, root: Path, runner: Any, **changes: Any
) -> ps.Controller:
    async def sleep(seconds: float) -> None:
        clock.move(seconds)

    async def reading() -> ps.ClockReading:
        return ps.ClockReading(offset_seconds=0.01, source="test", read_at=clock())

    values: dict[str, Any] = {
        "budget": budget,
        "series_id": SERIES,
        "root": root,
        "code_sha": SHA,
        "executor": runner,
        "clock_reader": reading,
        "now": clock,
        "sleep": sleep,
    }
    values.update(changes)
    return ps.Controller(**values)


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fewer heartbeats per simulated day; the logic is unchanged.
    monkeypatch.setattr(ps, "HEARTBEAT_SECONDS", 1_800.0)
    monkeypatch.setattr(ps, "RECHECK_SECONDS", 3_600.0)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    return root


def _journal(root: Path) -> list[dict[str, Any]]:
    return ps.read_journal(ps.series_dir(root, SERIES) / ps.JOURNAL_FILE)


def _status(root: Path) -> dict[str, Any]:
    return dict(json.loads((ps.series_dir(root, SERIES) / ps.STATUS_FILE).read_text()))


# -- the series record ---------------------------------------------------------------


async def test_series_is_in_force_only_bound_issued_and_within_its_days(ledger: Any) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock, days=2)
    info = await ps.series_record(budget, SERIES)
    assert info is not None and info["state"] == ApprovalState.ISSUED
    assert info["credit_limit"] == 0 and info["methods"] == [ps.SERIES_METHOD]
    assert info["provenance"]["max_windows"] == 6
    assert info["provenance"]["paper"] == json.loads(json.dumps(dict(sp.PAPER_TERMS)))
    ps.check_series(info, code_sha=SHA, now=clock())
    with pytest.raises(ps.SeriesRefused, match="SERIES_BINDING_MISMATCH"):
        ps.check_series(info, code_sha=OTHER_SHA, now=clock())
    with pytest.raises(ps.SeriesRefused, match="SERIES_NOT_STARTED"):
        ps.check_series(info, code_sha=SHA, now=clock() - timedelta(seconds=1))
    with pytest.raises(ps.SeriesRefused, match="SERIES_EXPIRED"):
        ps.check_series(info, code_sha=SHA, now=clock() + timedelta(days=2))
    await budget.finish(SERIES, actor="kai", state=ApprovalState.REVOKED)
    with pytest.raises(ps.SeriesRefused, match="SERIES_REVOKED"):
        ps.check_series(await ps.series_record(budget, SERIES), code_sha=SHA, now=clock())


async def test_series_record_can_never_carry_a_reservation(ledger: Any) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock)
    await budget.activate(SERIES, actor="someone")  # even activated by mistake
    with pytest.raises(BudgetRefused, match="APPROVAL_METHOD_NOT_ALLOWED"):
        await budget.reserve(
            consumer=Consumer.MONITORING,
            approval_id=SERIES,
            method="websocket",
            reserved=1,
            expected=1,
        )
    with pytest.raises(ps.SeriesRefused, match="SERIES_ACTIVE"):
        ps.check_series(await ps.series_record(budget, SERIES), code_sha=SHA, now=clock())


def test_series_terms_and_ids_are_fixed() -> None:
    with pytest.raises(ps.SeriesRefused, match="SERIES_DAYS_OUT_OF_RANGE"):
        ps.series_terms(SHA, days=8)
    with pytest.raises(ps.SeriesRefused, match="SERIES_NOT_OPEN_IN_CODE"):
        ps.series_spec(
            "RH_SOLANA_STREAM_PAPER_SERIES_04",
            code_sha=SHA,
            starts_at=T0,
            days=7,
            issued_by="kai",
        )
    terms = ps.series_terms(SHA, days=7)
    assert terms["max_windows"] == 21 and terms["max_windows_per_day"] == 3
    assert terms["window_seconds"] == 1_800 and terms["window_credit_limit"] == 321
    assert terms["limits"]["max_http_reads"] == 12
    assert terms["limits"]["max_bytes"] == 10_000_000
    assert terms["limits"]["max_messages"] == 10_000
    assert terms["limits"]["max_concurrent_curves"] == 1


# -- windows -----------------------------------------------------------------------


async def test_windows_are_sequential_one_at_a_time_and_never_reused(ledger: Any) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock)
    first = ps.window_id_for(SERIES, 1)
    with pytest.raises(ps.SeriesRefused, match="WINDOW_NOT_NEXT"):
        await ps.authorize_window(budget, ps.window_id_for(SERIES, 2), code_sha=SHA, now=clock())
    await ps.authorize_window(budget, first, code_sha=SHA, now=clock())
    await budget.issue(_window_spec(first, clock()))
    with pytest.raises(ps.SeriesRefused, match="WINDOW_IN_PROGRESS"):
        await ps.authorize_window(budget, ps.window_id_for(SERIES, 2), code_sha=SHA, now=clock())
    await budget.activate(first, actor="t")
    await budget.finish(first, actor="t")
    # The consumed id: the ledger never issues it again, the series never asks.
    with pytest.raises(ps.SeriesRefused, match="WINDOW_NOT_NEXT"):
        await ps.authorize_window(budget, first, code_sha=SHA, now=clock())
    with pytest.raises(BudgetRefused, match="APPROVAL_EXISTS_CONSUMED"):
        await budget.issue(_window_spec(first, clock()))
    await ps.authorize_window(budget, ps.window_id_for(SERIES, 2), code_sha=SHA, now=clock())


async def test_three_windows_a_day_and_the_series_total(ledger: Any) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock, days=1)  # 3 windows in all
    for number in (1, 2, 3):
        window = ps.window_id_for(SERIES, number)
        await ps.authorize_window(budget, window, code_sha=SHA, now=clock())
        await budget.issue(_window_spec(window, clock()))
        await budget.finish(window, actor="t", state=ApprovalState.REVOKED)
    with pytest.raises(ps.SeriesRefused, match="SERIES_WINDOWS_EXHAUSTED"):
        await ps.authorize_window(budget, ps.window_id_for(SERIES, 4), code_sha=SHA, now=clock())


async def test_day_cap_counts_the_utc_day(ledger: Any) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock, days=2)
    for number in (1, 2, 3):
        window = ps.window_id_for(SERIES, number)
        await budget.issue(_window_spec(window, clock()))
        await budget.finish(window, actor="t", state=ApprovalState.REVOKED)
    with pytest.raises(ps.SeriesRefused, match="SERIES_DAY_WINDOWS_EXHAUSTED"):
        await ps.authorize_window(budget, ps.window_id_for(SERIES, 4), code_sha=SHA, now=clock())
    await ps.authorize_window(
        budget, ps.window_id_for(SERIES, 4), code_sha=SHA, now=clock() + timedelta(days=1)
    )


async def test_a_window_of_a_revoked_series_is_refused(ledger: Any) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock)
    await budget.finish(SERIES, actor="kai", state=ApprovalState.REVOKED)
    with pytest.raises(ps.SeriesRefused, match="SERIES_REVOKED"):
        await ps.series_in_force(budget, ps.window_id_for(SERIES, 1), code_sha=SHA, now=clock())


def test_runner_accepts_only_windows_of_a_series_open_in_code() -> None:
    window = ps.window_id_for(SERIES, 1)
    assert sp.approval_id_for(window, simulated=False) == window
    with pytest.raises(sp.PilotRefused, match="APPROVAL_NOT_OPEN_IN_CODE"):
        sp.approval_id_for("RH_SOLANA_STREAM_PAPER_SERIES_04_W001", simulated=False)
    with pytest.raises(sp.PilotRefused, match="APPROVAL_ID_NOT_FOR_THIS_TRANSPORT"):
        sp.approval_id_for(SERIES, simulated=False)  # the series itself never runs
    with pytest.raises(sp.PilotRefused, match="APPROVAL_CONSUMED"):
        sp.approval_id_for("RH_SOLANA_STREAM_PAPER_PILOT_03", simulated=False)
    plan = sp.build_plan(run_id="00000000-0000-4000-8000-000000000301", fixture=True)
    bound = sp.binding(plan, SHA, window)
    assert bound["series"] == SERIES and bound["series_window"] == 1
    assert {k: v for k, v in bound.items() if not k.startswith("series")} == sp.binding(plan, SHA)
    spec = sp.pilot_approval(
        plan,
        approval_id=window,
        code_sha=SHA,
        starts_at=T0,
        ends_at=T0 + timedelta(minutes=40),
        issued_by="series",
    )
    assert spec.credit_limit == 321 and spec.request_limit == 13
    assert spec.scope == sp.SCOPE and spec.provenance == bound


# -- budget and schedule ---------------------------------------------------------------


def _ledger_status(**used: int) -> dict[str, Any]:
    day, month = "2026-12-21", "2026-12"
    rows = {
        "DAY": ("DAY", day),
        "CONSUMER_DAY": ("CONSUMER_DAY", f"{day}:MONITORING"),
        "MONTH": ("MONTH", month),
        "BILLING": ("BILLING", "p"),
    }
    return {
        "plan": {
            "day_reserved_limit": 20_000,
            "month_reserved_limit": 600_000,
            "consumer_day_limits": {"MONITORING": 1_000},
        },
        "counters": [
            {"kind": rows[k][0], "key": rows[k][1], "reserved_used": v} for k, v in used.items()
        ],
        "billing_periods": [{"period_id": "p", "reserved_limit": 600_000, "running": True}],
        "open_reservations": 0,
    }


def test_headroom_is_the_smallest_unchanged_cap() -> None:
    now = datetime(2026, 12, 21, 13, 0, tzinfo=UTC)
    fresh = ps.headroom(_ledger_status(), now)
    assert fresh["enough"] and fresh["available"] == 1_000 and fresh["binding"] == "CONSUMER_DAY"
    short = ps.headroom(_ledger_status(CONSUMER_DAY=963), now)
    assert not short["enough"] and short["available"] == 37
    assert short["reset_at"] == "2026-12-22 00:00:00+00:00"
    month = ps.headroom(_ledger_status(MONTH=599_800), now)
    assert month["binding"] == "MONTH" and month["reset_at"] == "2027-01-01 00:00:00+00:00"
    no_period = _ledger_status()
    no_period["billing_periods"] = []
    closed = ps.headroom(no_period, now)
    assert not closed["enough"] and closed["binding"] == "BILLING" and closed["reset_at"] is None


def test_slots_spread_over_the_day_each_used_once() -> None:
    at = datetime(2026, 12, 21, 13, 30, tzinfo=UTC)
    assert ps.due_slot(at, set()) == datetime(2026, 12, 21, 13, 0, tzinfo=UTC)
    assert ps.due_slot(at, {"2026-12-21T13:00Z"}) is None
    assert ps.due_slot(at + timedelta(hours=1), set()) is None  # past its grace
    until = datetime(2026, 12, 28, tzinfo=UTC)
    assert ps.next_slot(at, set(), until=until) == datetime(2026, 12, 21, 21, 0, tzinfo=UTC)
    late = datetime(2026, 12, 21, 22, 30, tzinfo=UTC)
    assert ps.next_slot(late, set(), until=until) == datetime(2026, 12, 22, 5, 0, tzinfo=UTC)
    assert ps.next_slot(late, set(), until=datetime(2026, 12, 22, 4, tzinfo=UTC)) is None
    assert ps.SLOTS_UTC == ((5, 0), (13, 0), (21, 0))


# -- the controller ---------------------------------------------------------------------


async def test_consecutive_windows_budget_wait_and_next_budget_day(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=700)  # two windows' credits a day
    await _series(budget, clock, days=2)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)
    seen: list[str] = []
    controller = _controller(budget, clock, root, runner)
    original = controller.status

    def record(state: str, reason: str, **values: Any) -> None:
        seen.append(state)
        original(state, reason, **values)

    controller.status = record  # type: ignore[method-assign]
    code = await controller.run()
    assert code == ps.STOPPED_EXIT
    assert [r.window_id[-4:] for r in runner.requests] == ["W001", "W002", "W003", "W004"]
    assert [r.pilot_dir.name for r in runner.requests] == [
        f"stream-paper-pilot-{n:02d}" for n in (1, 2, 3, 4)
    ]
    windows = await budget.approvals_with_prefix(f"{SERIES}_W")
    assert [w["state"] for w in windows] == ["CONSUMED"] * 4
    skipped = [r for r in _journal(root) if r["event"] == "SLOT_SKIPPED"]
    assert [r["slot"] for r in skipped] == ["2026-12-21T21:00Z", "2026-12-22T21:00Z"]
    assert all(r["reason"] == "BUDGET" for r in skipped)
    assert {"RUNNING", "WAITING_FOR_BUDGET", "WAITING_FOR_NEXT_WINDOW"} <= set(seen)
    assert _status(root)["state"] == "STOPPED"
    # No window ran while the budget was short; the next day's budget resumed it.
    assert runner.requests[2].slot == "2026-12-22T05:00Z"
    # Each window's history: the previous results (none written by the fake).
    assert runner.requests[0].history == ()


async def test_series_complete_after_its_last_window(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock, days=1)
    runner = FakeRunner(budget, clock)
    root = _root(tmp_path)
    assert await _controller(budget, clock, root, runner).run() == ps.STOPPED_EXIT
    assert len(runner.requests) == 3
    assert _status(root)["reason"] == "SERIES_COMPLETE"


async def test_kill_switch_stops_before_and_during_a_window(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)

    async def stopped(request: ps.WindowRequest) -> ps.WindowOutcome:
        (request.state_dir / sp.STOP_FILE).touch()  # `stream_pilot stop` mid-run
        return ps.WindowOutcome("STOPPED", "KILL_SWITCH", 3)

    runner.plan[1] = stopped
    assert await _controller(budget, clock, root, runner).run() == ps.STOPPED_EXIT
    assert _status(root)["state"] == "STOPPED" and _status(root)["reason"] == "KILL_SWITCH"
    assert len(runner.requests) == 1
    # Still present: a new start stops at once, before any window.
    again = FakeRunner(budget, clock)
    assert await _controller(budget, clock, root, again).run() == ps.STOPPED_EXIT
    assert again.requests == []


async def test_revocation_stops_the_series_and_the_running_window(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)
    heartbeats: list[bool] = []

    async def revoked(request: ps.WindowRequest) -> ps.WindowOutcome:
        await budget.finish(SERIES, actor="kai", state=ApprovalState.REVOKED)
        heartbeats.append(await controller.heartbeat())
        return ps.WindowOutcome("STOPPED", "KILL_SWITCH", 3)

    runner.plan[1] = revoked
    controller = _controller(budget, clock, root, runner)
    assert await controller.run() == ps.STOPPED_EXIT
    assert heartbeats == [False]  # the executor then sets the runner's STOP file
    assert _status(root)["reason"] == "SERIES_REVOKED"


async def test_an_error_ends_the_controller_and_is_never_passed_over(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)

    async def failed(request: ps.WindowRequest) -> ps.WindowOutcome:
        return ps.WindowOutcome("ERROR", "RUN_EXIT_1", 1)

    runner.plan[2] = failed
    assert await _controller(budget, clock, root, runner).run() == ps.ERROR_EXIT
    assert len(runner.requests) == 2 and _status(root)["state"] == "ERROR"
    directory = ps.series_dir(root, SERIES)
    with pytest.raises(ps.SeriesRefused, match="PREVIOUS_ERROR:RUN_EXIT_1"):
        ps.start_check(directory, acknowledge_error=False)
    assert ps.start_check(directory, acknowledge_error=True) == []


async def test_a_window_left_unfinished_needs_an_acknowledged_start(tmp_path: Path) -> None:
    directory = tmp_path / "series"
    directory.mkdir(mode=0o700)
    ps.append_journal(
        directory / ps.JOURNAL_FILE,
        {"event": "WINDOW_STARTED", "window_id": f"{SERIES}_W001", "pilot": "p", "slot": "s"},
    )
    with pytest.raises(ps.SeriesRefused, match="UNFINISHED_WINDOW"):
        ps.start_check(directory, acknowledge_error=False)
    assert ps.start_check(directory, acknowledge_error=True)[0]["window_id"].endswith("W001")


async def test_budget_refused_by_the_run_waits_instead_of_failing(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock, days=1)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)

    async def refused(request: ps.WindowRequest) -> ps.WindowOutcome:
        return ps.WindowOutcome("BUDGET", "CONSUMER_DAY_EXHAUSTED", 2)

    runner.plan[1] = refused
    assert await _controller(budget, clock, root, runner).run() == ps.STOPPED_EXIT
    # The refused attempt issued nothing; the next slot ran the first window.
    assert [r.window_id[-4:] for r in runner.requests] == ["W001", "W001", "W002"]


async def test_host_clock_offset_is_an_error_and_no_window_starts(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)

    async def off() -> ps.ClockReading:
        return ps.ClockReading(offset_seconds=2.5, source="test", read_at=clock())

    controller = _controller(budget, clock, root, runner, clock_reader=off)
    assert await controller.run() == ps.ERROR_EXIT
    assert runner.requests == [] and _status(root)["reason"] == "HOST_CLOCK_OFFSET"


async def test_unreachable_time_source_skips_the_slot(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock, days=1)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)
    calls = 0

    async def flaky() -> ps.ClockReading:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ps.ClockUnavailable("timeout")
        return ps.ClockReading(offset_seconds=0.0, source="test", read_at=clock())

    controller = _controller(budget, clock, root, runner, clock_reader=flaky)
    assert await controller.run() == ps.STOPPED_EXIT
    assert [r.slot for r in runner.requests] == ["2026-12-21T13:00Z", "2026-12-21T21:00Z"]


def test_one_controller_per_series(tmp_path: Path) -> None:
    directory = tmp_path / "series"
    with ps.single_controller(directory):
        with pytest.raises(ps.SeriesRefused, match="CONTROLLER_ALREADY_RUNNING"):
            with ps.single_controller(directory):
                pass
    with ps.single_controller(directory):  # released again
        pass


def test_refusal_classification() -> None:
    assert ps.refusal_code("x\nREFUSED: DAY_EXHAUSTED\n") == "DAY_EXHAUSTED"
    assert ps.refusal_code("REFUSED: HOST_CLOCK_NOT_ATTESTED: text") == "HOST_CLOCK_NOT_ATTESTED"
    assert ps.is_budget_refusal("CONSUMER_DAY_EXHAUSTED")
    assert ps.is_budget_refusal("BILLING_PERIOD_UNREGISTERED")
    assert not ps.is_budget_refusal("APPROVAL_LIMITS")
    assert not ps.is_budget_refusal("NOT_EXCLUSIVE")


# -- the view across windows -------------------------------------------------------------


def _position(rule: str, mint: str, fill: str, net: int | None, exit_at: str | None) -> dict:
    closed = net is not None
    return {
        "rule": rule,
        "follow": 1,
        "mint": mint,
        "status": "CLOSED" if closed else "UNRESOLVED",
        "entry": {"fill_at": fill},
        "exit": {"fill_at": exit_at} if closed else None,
        "result": {"pnl_after_all_costs_lamports": net} if closed else None,
        "costs": {"total_lamports": 8_000_000} if closed else None,
    }


def _view(pilot: str, run_id: str, phase: str, positions: dict[str, list[dict]]) -> dict:
    books = []
    for rule in ("AGENTS", "FLOW_MOMENTUM", "FIRST_SECURE_INSTANT"):
        items = positions.get(rule, [])
        books.append(
            {
                "rule": rule,
                "available": True,
                "positions": items,
                "pnl_after_all_costs_lamports": sum(
                    (p["result"] or {}).get("pnl_after_all_costs_lamports", 0) for p in items
                ),
            }
        )
    return {
        "id": pilot,
        "run_id": run_id,
        "status": {"phase": phase},
        "study": {} if phase == "COMPLETED" else None,
        "books": books,
        "activity": {
            "selection": {"pool": 400},
            "candidates": {"screened_curves": 200},
            "follows": [{}, {}],
            "eligible_instants": 40,
            "resources": {
                "reserved_credits": {"used": 290},
                "http_reads": {"used": 9},
                "messages": {"used": 2_500},
                "bytes": {"used": 1_800_000},
                "run_seconds": 1_800,
            },
            "agents": {"verdicts": {"PULSE": {"TRIGGERED": 2, "NOT_TRIGGERED": 38}}},
        },
    }


def test_aggregate_counts_each_run_and_position_once_and_values_no_open_position() -> None:
    a = _view(
        "stream-paper-pilot-04",
        "run-a",
        "COMPLETED",
        {
            "AGENTS": [_position("AGENTS", "m1", "t1", 20_000_000, "2026-12-21T05:20:00")],
            "FIRST_SECURE_INSTANT": [_position("FIRST_SECURE_INSTANT", "m2", "t2", None, None)],
        },
    )
    b = _view(
        "stream-paper-pilot-05",
        "run-b",
        "COMPLETED",
        {"AGENTS": [_position("AGENTS", "m3", "t3", -30_000_000, "2026-12-21T13:20:00")]},
    )
    c = _view(
        "stream-paper-pilot-06",
        "run-c",
        "COMPLETED",
        {"AGENTS": [_position("AGENTS", "m4", "t4", 5_000_000, "2026-12-21T21:20:00")]},
    )
    running = _view(
        "stream-paper-pilot-07",
        "run-d",
        "RUNNING",
        {"AGENTS": [_position("AGENTS", "m5", "t5", 99_000_000, "2026-12-22T05:20:00")]},
    )
    twice = dict(a, id="stream-paper-pilot-08")  # the same run seen again
    result = seriesview.aggregate([a, b, c, running, twice])
    agents, flow, fsi = result["books"]
    assert agents["closed_trades"] == 3 and agents["wins"] == 2 and agents["losses"] == 1
    assert agents["pnl_after_all_costs_lamports"] == -5_000_000
    assert agents["hit_rate"] == round(2 / 3, 4)
    assert agents["max_drawdown_lamports"] == 30_000_000
    assert agents["equity"][-1]["cumulative_lamports"] == -5_000_000
    assert flow["closed_trades"] == 0 and flow["hit_rate"] is None
    assert fsi["unresolved_positions"] == 1 and fsi["pnl_after_all_costs_lamports"] == 0
    assert fsi["closed_trades"] == 0  # no exit invented at the window's end
    assert result["totals"]["windows_evidenced"] == 3
    assert result["totals"]["reserved_credits"] == 870
    assert result["agent_verdicts"]["PULSE"]["TRIGGERED"] == 6
    reasons = {(e["pilot"], e["reason"]) for e in result["excluded"]}
    assert ("stream-paper-pilot-07", "NOT_EVIDENCED_RUNNING") in reasons
    assert ("stream-paper-pilot-08", "RUN_COUNTED_ALREADY") in reasons


def test_aggregate_withholds_a_book_whose_positions_differ_from_its_total() -> None:
    view = _view(
        "stream-paper-pilot-04",
        "run-a",
        "COMPLETED",
        {"AGENTS": [_position("AGENTS", "m1", "t1", 20_000_000, "x")]},
    )
    view["books"][0]["pnl_after_all_costs_lamports"] = 1
    result = seriesview.aggregate([view])
    assert result["books"][0]["closed_trades"] == 0
    assert {"pilot": "stream-paper-pilot-04", "rule": "AGENTS", "reason": "BOOK_TOTAL_DIFFERS"} in (
        result["excluded"]
    )


def test_a_silent_controller_is_shown_as_error() -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    fresh = {
        "state": "WAITING_FOR_NEXT_WINDOW",
        "reason": "NEXT_SLOT",
        "heartbeat_seconds": 30,
        "updated_at": (now - timedelta(seconds=60)).isoformat(),
    }
    assert seriesview.effective_state(fresh, now) == ("WAITING_FOR_NEXT_WINDOW", "NEXT_SLOT")
    silent = dict(fresh, updated_at=(now - timedelta(minutes=10)).isoformat())
    assert seriesview.effective_state(silent, now) == ("ERROR", "CONTROLLER_NOT_REPORTING")
    done = dict(silent, state="STOPPED", reason="SERIES_COMPLETE")
    assert seriesview.effective_state(done, now) == ("STOPPED", "SERIES_COMPLETE")


async def test_series_view_reads_status_journal_and_windows(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _series(budget, clock, days=1)
    root = _root(tmp_path)
    assert seriesview.series(root, now=clock())["reason"] == "NO_SERIES"
    runner = FakeRunner(budget, clock)
    await _controller(budget, clock, root, runner).run()
    view = seriesview.series(root, now=clock())
    assert view["available"] and view["series_id"] == SERIES
    assert view["state"] == "STOPPED" and view["reason"] == "SERIES_COMPLETE"
    assert [w["window_id"][-4:] for w in view["windows"]] == ["W003", "W002", "W001"]
    assert all(w["outcome"] == "COMPLETED" for w in view["windows"])
    # The fake wrote no run files: nothing is evidenced, nothing is made up.
    assert view["cumulative"]["totals"]["windows_evidenced"] == 0
    assert view["trade_release"] == "NOT_GRANTED"


# -- what the controller may start -------------------------------------------------------


def test_the_controller_starts_only_the_runner_commands_and_sntp() -> None:
    """No network module, no `subprocess`; processes only through two fixed helpers."""
    import ast

    source = Path(ps.__file__).read_text()
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    for forbidden in ("socket", "subprocess", "httpx", "websockets", "src.solana.live.net"):
        assert not any(name == forbidden or name.startswith(f"{forbidden}.") for name in imported)
    assert source.count("create_subprocess_exec(") == 2  # `_spawn` and `read_sntp`
    assert "os.system" not in source and "os.exec" not in source and "os.spawn" not in source
    assert ps.RUNNER_MODULES == {
        "src.solana.live.eventwatch",
        "src.solana.live.stream_pilot",
        "src.solana.live.watchdog",
        "src.solana.providerbudget.cli",
        "src.offline.streampaper",
    }
    assert ps.SNTP_BINARY == "/usr/bin/sntp"


async def test_spawn_refuses_any_other_command(tmp_path: Path) -> None:
    with pytest.raises(ps.SeriesRefused, match="COMMAND_NOT_ALLOWED"):
        await ps._spawn("src.solana.live.run", [], cwd=tmp_path, env={}, stdout=None, stderr=None)


def test_sntp_output_is_read_or_refused() -> None:
    assert ps.sntp_offset_of("+0.002324 +/- 0.009318 time.apple.com 17.253.14.45\n") == 0.002324
    assert ps.sntp_offset_of("-1.5 +/- 0.1 host ip") == -1.5
    with pytest.raises(ps.ClockUnavailable):
        ps.sntp_offset_of("sntp: no answer")
