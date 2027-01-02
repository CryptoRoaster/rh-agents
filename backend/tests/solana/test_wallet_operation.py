"""The permanent wallet operation (RH-PERMANENT-WALLET-INTELLIGENCE-01).

Offline. Fixture ledgers, fixture wallet memories, in-memory sockets and the
enrichment's fixture chain: no provider is called. Covered: the unbounded,
revocable approval and its audited code binding; running past the old seven
days and across day, month and billing-period ends (pausing, never stopping);
the intake beside an open backlog with alternating turns; the resumption
after a crash and after a database outage; the kill switch and revocation;
the discovery's start (terms from the record) and its reserved credits; the
watched markets; the wallet lifecycle, the day figures and the view.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from src.solana.providerbudget.ledger import (
    ApprovalState,
    BillingPeriodSpec,
    BudgetRefused,
    SharedBudget,
    register_billing_period,
)
from src.solana.providerbudget.persistence import LedgerUnavailable
from src.solana.wallets import discovery as dc
from src.solana.wallets import enrichseries as es
from src.solana.wallets import operation as op
from src.solana.wallets import register as rg
from src.solana.wallets import tradeviews as tv
from src.solana.wallets.dayplan import PLANS
from src.solana.wallets.operationviews import operation_status, origin_of
from src.solana.wallets.sql import (
    analysis_queue,
    discovery_days,
    enrichment_items,
    operation_days,
    wallet_lifecycle,
)
from tests.solana.test_provider_budget import Clock
from tests.solana.test_wallet_discovery import (
    MINT_C,
    NEWBIE,
    FakeConnection,
    FakeLedger,
    FakePort,
    candidate,
    continuous_ledger,
    ev,
    notification,
    seed_traders,
    watcher,
)
from tests.solana.test_wallet_enrichment import (
    MINT,
    SECOND,
    SHA,
    SOL,
    T0,
    Rig,
    rows,
    scenario,
    seed_default,
)

OP = "RH_WALLET_OPERATION_01"
OTHER_SHA = "b" * 40
SERIES_03 = "RH_WALLET_ENRICHMENT_SERIES_03"


def spec(**change: Any) -> Any:
    values: dict[str, Any] = {
        "code_sha": SHA,
        "batch_ids": [],
        "starts_at": T0,
        "issued_by": "operator",
        "day_credits": 1_000,
        "month_credits": 31_000,
        "day_wallets": 5,
        "month_wallets": 100,
        "discovery_day_credits": 0,
        "discovery_month_credits": 0,
    }
    values.update(change)
    return es.operation_spec(OP, **values)


async def operation_rig(tmp_path: Path, wallet_sessions: Any, ledger_db: Any, **change: Any) -> Rig:
    chain, _ = scenario()
    clock = Clock()
    budget = await continuous_ledger(ledger_db, clock, wallet_day=1_000)
    await budget.issue(spec(starts_at=clock(), **change))
    return Rig(tmp_path, wallet_sessions, budget, clock, chain)


def controller(rig: Rig, **extra: Any) -> es.Controller:
    return es.Controller(
        series_id=OP,
        code_sha=SHA,
        budget_factory=lambda: rig.budget,
        wallet_sessions=rig.wallet_sessions,
        directory=rig.directory,
        executor=rig.executor,
        clock=rig.clock,
        sleep=rig.sleep,
        read_clock=rig.read_clock,
        is_fixture=True,
        pid=4242,
        **extra,
    )


def stop_after(rig: Rig, sleeps: int) -> None:
    count = [0]

    def on_sleep() -> None:
        count[0] += 1
        if count[0] >= sleeps:
            (rig.directory / es.STOP_FILE).touch()

    rig.on_sleep = on_sleep


def journal(rig: Rig) -> list[dict[str, Any]]:
    return es.read_journal(rig.directory / es.JOURNAL_FILE)


# -- the approval ------------------------------------------------------------------------


async def test_the_operation_has_no_end_binds_its_policy_and_refuses_beyond_its_ceilings(
    tmp_path, wallet_sessions, ledger_db
):
    issued = spec()
    assert issued.ends_at == es.NO_EXPIRY and issued.approval_id == OP
    terms = dict(issued.provenance)
    assert terms["mode"] == "PERMANENT" and terms["expires"].startswith("NEVER")
    assert "days" not in terms and "total_credit_limit" not in terms
    assert terms["day_credit_limit"] == 1_000 and terms["month_credit_limit"] == 31_000
    assert terms["continuous"]["month_wallets"] == 100
    assert terms["discovery"]["month_credit_limit"] == 0
    assert terms["trade_release"] == "NOT_GRANTED"
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    record = await es.approval_record(rig.budget, OP)
    assert record is not None and record["bound_code"] == SHA
    # The old seven days are no limit: a year on it is still in force.
    for later in (timedelta(days=8), timedelta(days=40), timedelta(days=400)):
        es.check_series(record, code_sha=SHA, now=T0 + later)
    refusals = {
        "SERIES_DAY_CREDITS_OUT_OF_RANGE": {"day_credits": 8_010},
        "OPERATION_MONTH_CREDITS_OUT_OF_RANGE": {"month_credits": 31_010},
        "SERIES_DAY_WALLETS_OUT_OF_RANGE": {"day_wallets": 201},
        "OPERATION_MONTH_WALLETS_OUT_OF_RANGE": {"month_wallets": 6_001, "day_wallets": 200},
        "SERIES_DISCOVERY_CREDITS_OUT_OF_RANGE": {"discovery_day_credits": 2_001},
        "OPERATION_DISCOVERY_MONTH_OUT_OF_RANGE": {
            "discovery_day_credits": 2_000,
            "discovery_month_credits": 62_001,
        },
        "CODE_SHA_INVALID": {"code_sha": "not-a-sha"},
    }
    for code, change in refusals.items():
        with pytest.raises(es.SeriesRefused) as refused:
            spec(**change)
        assert refused.value.code == code
    # The ceilings themselves are allowed (the order's limits).
    spec(day_credits=8_000, month_credits=248_000, day_wallets=200, month_wallets=6_000)
    with pytest.raises(es.SeriesRefused) as refused:
        es.series_spec(OP, code_sha=SHA, starts_at=T0, days=7, issued_by="operator")
    assert refused.value.code == "OPERATION_HAS_NO_DAYS"
    with pytest.raises(es.SeriesRefused):
        es.profile_of("RH_WALLET_OPERATION_02")  # not open in code
    tampered = {**record, "provenance": {**record["provenance"], "trade_release": "GRANTED"}}
    with pytest.raises(es.SeriesRefused) as refused:
        es.check_series(tampered, code_sha=SHA, now=T0)
    assert refused.value.code == "SERIES_BINDING_MISMATCH"


async def test_a_new_code_is_bound_only_by_an_audited_event_and_revocation_ends_it(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    before = await es.approval_record(rig.budget, OP)
    assert before is not None
    with pytest.raises(es.SeriesRefused) as refused:
        es.check_series(before, code_sha=OTHER_SHA, now=T0)
    assert refused.value.code == "CODE_NOT_BOUND"
    with pytest.raises(ValueError):
        await rig.budget.record_event(OP, event="RAISE_BUDGET", actor="operator", detail="x")
    await rig.budget.record_event(OP, event="CODE_BOUND", actor="operator", detail=OTHER_SHA)
    after = await es.approval_record(rig.budget, OP)
    assert after is not None and after["bound_code"] == OTHER_SHA
    assert [h["code_sha"] for h in after["code_history"]] == [OTHER_SHA]
    assert after["provenance"] == before["provenance"]  # the stored terms never move
    es.check_series(after, code_sha=OTHER_SHA, now=T0 + timedelta(days=30))
    with pytest.raises(es.SeriesRefused) as refused:
        es.check_series(after, code_sha=SHA, now=T0)
    assert refused.value.code == "CODE_NOT_BOUND"
    await rig.budget.finish(OP, actor="operator", state=ApprovalState.REVOKED)
    revoked = await es.approval_record(rig.budget, OP)
    with pytest.raises(es.SeriesRefused) as refused:
        es.check_series(revoked, code_sha=OTHER_SHA, now=T0)
    assert refused.value.code == "SERIES_REVOKED"
    with pytest.raises(BudgetRefused) as ledger_refused:
        await rig.budget.record_event(OP, event="CODE_BOUND", actor="operator", detail=SHA)
    assert ledger_refused.value.code == "APPROVAL_REVOKED"


def test_window_ids_months_and_the_month_cap_bound_the_operation_not_its_life():
    day = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)
    assert es.window_id_for(OP, 1, day.date()) == f"{OP}_W2026123101"
    assert es.WINDOW_PATTERN.fullmatch(f"{OP}_W2026123101")
    assert es.window_id_for(SERIES_03, 7) == f"{SERIES_03}_W007"
    with pytest.raises(es.SeriesRefused):
        es.window_id_for(OP, 100, day.date())
    january = datetime(2027, 1, 1, 0, 5, tzinfo=UTC)
    assert es.window_prefixes(OP, january) == (f"{OP}_W202612", f"{OP}_W202701")
    assert es.next_month(day) == datetime(2027, 1, 1, tzinfo=UTC)
    status = {
        "plan": {
            "day_reserved_limit": 20_000,
            "month_reserved_limit": 600_000,
            "consumer_day_limits": {"WALLET_INTEL": 16_000},
        },
        "counters": [
            {"kind": "APPROVAL", "key": f"{OP}_W2026123101", "reserved_used": 900},
            {"kind": "APPROVAL", "key": f"{OP}_W2027010101", "reserved_used": 100},
        ],
        "billing_periods": [{"running": True, "reserved_limit": 100_000, "period_id": "p"}],
    }
    windows = [
        {"approval_id": f"{OP}_W2026123101", "issued_at": day},
        {"approval_id": f"{OP}_W2027010101", "issued_at": january},
    ]
    terms = dict(spec(month_credits=1_000).provenance)
    room = es.allowance(status, windows, terms, january)
    # December's 900 do not count against January: 1,000 - 100 this month.
    assert "SERIES_TOTAL" not in room["caps"] and room["caps"]["OPERATION_MONTH"] == 900
    assert room["used_this_month"] == 100


# -- running -----------------------------------------------------------------------------


async def test_the_operation_runs_past_seven_days_and_waits_through_a_period_end(
    tmp_path, wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    rig.clock.move(days=10)  # beyond any old series' seven days
    stop_after(rig, 3)
    assert await controller(rig).run() == 0
    first_day = rig.clock().date()
    assert rig.windows and rig.windows[0] == f"{OP}_W{first_day:%Y%m%d}01"
    items = await rows(wallet_sessions, enrichment_items)
    assert items and {i.state for i in items} == {"DONE"}
    started = [r for r in journal(rig) if r["event"] == "WINDOW_STARTED"]
    assert started[0]["batch_id"] == str(rg.daily_batch_id(OP, first_day))
    # The billing period ends 2027-01-06; on 01-10 there is new work: the
    # operation waits for the next period (never BILLING_PERIOD_END).
    rig.clock.move(days=23)
    (rig.directory / es.STOP_FILE).unlink()
    await seed_traders(wallet_sessions, rig.clock())
    stop_after(rig, 2)
    assert await controller(rig).run() == 0
    reasons = [r.get("reason") for r in journal(rig) if r["event"] == "STATE"]
    assert "BUDGET:BILLING" in reasons and "BILLING_PERIOD_END" not in reasons
    assert reasons[-1] == "STOP_REQUESTED"
    windows_before = len(rig.windows)
    await register_billing_period(
        rig.budget.sessions,
        BillingPeriodSpec(
            provider="HELIUS_FREE",
            period_id="cwd-test-2027-01",
            starts_at=datetime(2027, 1, 6, tzinfo=UTC),
            ends_at=datetime(2027, 2, 6, tzinfo=UTC),
            provider_plan_credits=1_000_000,
            reserved_limit=100_000,
            provenance={"test": True},
        ),
        now=rig.clock(),
    )
    (rig.directory / es.STOP_FILE).unlink()
    stop_after(rig, 3)
    assert await controller(rig).run() == 0
    january = rig.windows[windows_before:]
    assert january and january[0].startswith(f"{OP}_W202701")


async def test_new_wallets_get_in_while_a_backlog_is_open_and_turns_alternate(
    tmp_path, wallet_sessions, ledger_db
):
    await seed_traders(wallet_sessions)
    await rg.sync_register(wallet_sessions, T0)
    # A backlog handed over from series 03: NEWBIE's items, still open.
    handed = await rg.admit(
        wallet_sessions,
        series_id=SERIES_03,
        now=T0,
        day_wallets=1,
        total_wallets=10,
        fixture=True,
    )
    assert handed["admitted"] == 1
    backlog = rg.daily_batch_id(SERIES_03, T0.date())
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db, batch_ids=[backlog])
    rig.outcomes = ["TIME_LIMIT", "TIME_LIMIT", "TIME_LIMIT"]  # items stay open
    assert await controller(rig).run() == 0  # the 4th forced end is a stop
    rows_ = journal(rig)
    intake = next(r for r in rows_ if r["event"] == "INTAKE")
    first_window = next(i for i, r in enumerate(rows_) if r["event"] == "WINDOW_STARTED")
    assert intake["admitted"] == 1 and rows_.index(intake) < first_window  # despite the backlog
    own = str(rg.daily_batch_id(OP, T0.date()))
    turns = [r["batch_id"] for r in rows_ if r["event"] == "WINDOW_STARTED"]
    assert turns == [own, str(backlog), own, str(backlog)]
    queued = {r.address for r in await rows(wallet_sessions, analysis_queue)}
    assert queued == {NEWBIE, SECOND}


async def test_a_crash_resumes_by_itself_but_an_error_a_stop_or_a_revocation_never(
    tmp_path, wallet_sessions, ledger_db
):
    directory = es.private_dir(tmp_path / "op")
    es.append_journal(
        directory / es.JOURNAL_FILE,
        {"event": "WINDOW_STARTED", "at": T0, "window_id": f"{OP}_W2026120801"},
    )
    es.write_status(directory / es.STATUS_FILE, {"state": "RUNNING"})
    assert es.start_check(directory, acknowledge_error=False, resume_crashed=True) == (
        f"{OP}_W2026120801"
    )
    with pytest.raises(es.SeriesRefused) as refused:
        es.start_check(directory, acknowledge_error=False)  # a series still needs the operator
    assert refused.value.code == "UNFINISHED_WINDOW"
    es.append_journal(
        directory / es.JOURNAL_FILE,
        {"event": "WINDOW_ENDED", "at": T0, "window_id": f"{OP}_W2026120801"},
    )
    es.write_status(directory / es.STATUS_FILE, {"state": "ERROR", "reason": "HOST_CLOCK_OFF"})
    with pytest.raises(es.SeriesRefused) as refused:
        es.start_check(directory, acknowledge_error=False, resume_crashed=True)
    assert refused.value.code.startswith("PREVIOUS_ERROR")
    # A STOP file is a kill switch that survives restarts.
    await seed_default(wallet_sessions)
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    (rig.directory / es.STOP_FILE).touch()
    for _ in range(2):
        assert await controller(rig).run() == 0
    assert rig.windows == []
    # A revocation stops it for good.
    (rig.directory / es.STOP_FILE).unlink()
    await rig.budget.finish(OP, actor="operator", state=ApprovalState.REVOKED)
    run = controller(rig)
    assert await run.run() == 0 and (run.state, run.reason) == ("STOPPED", "SERIES_REVOKED")


def test_only_an_outage_is_transient_a_ledger_mismatch_stays_hard():
    outage = OperationalError("SELECT 1", {}, ConnectionRefusedError("refused"))
    assert es.transient_fault(outage)
    assert es.transient_fault(ConnectionRefusedError("refused"))
    assert es.transient_fault(TimeoutError())
    try:
        raise LedgerUnavailable("not reachable") from outage
    except LedgerUnavailable as error:
        assert es.transient_fault(error)
    assert not es.transient_fault(LedgerUnavailable("The ledger plan does not match its digest"))
    schema = ProgrammingError("SELECT", {}, Exception("relation missing"))
    assert not es.transient_fault(schema)
    try:
        raise LedgerUnavailable("not migrated") from schema
    except LedgerUnavailable as error:
        assert not es.transient_fault(error)
    assert not es.transient_fault(ValueError("a bug"))


async def test_a_database_outage_is_waited_out_and_never_an_error(
    tmp_path, wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    run = controller(rig)
    real = run._series
    failures = [OperationalError("SELECT", {}, ConnectionRefusedError("down"))]

    async def flaky() -> dict[str, Any]:
        if failures:
            raise failures.pop()
        return await real()

    run._series = flaky  # type: ignore[method-assign]
    stop_after(rig, 4)
    assert await run.run() == 0
    events = journal(rig)
    assert any(r["event"] == "TRANSIENT_FAULT" for r in events)
    recovering = [r for r in events if r.get("state") == "RECOVERING"]
    assert recovering and recovering[0]["reason"] == "DATABASE_UNAVAILABLE:OperationalError"
    assert not [r for r in events if r.get("state") == "ERROR"]
    assert rig.windows, "after the outage it went on"
    assert run.recoveries == 1


# -- discovery ---------------------------------------------------------------------------


async def test_the_discovery_reads_its_terms_from_the_record_before_any_round(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await operation_rig(
        tmp_path,
        wallet_sessions,
        ledger_db,
        discovery_day_credits=480,
        discovery_month_credits=480 * 31,
    )
    run = controller(rig)
    assert run.terms == {}  # the controller has not run a round yet
    gate = op.DiscoveryLedger(run)
    handle = await gate.reserve_session(dc.SESSION_RESERVED)
    assert handle is not None, gate.last_refusal  # no DISCOVERY_NOT_GRANTED, no wait
    assert gate.binding is not None and "DISCOVERY_MONTH" in op.discovery_caps(
        await rig.budget.status(),
        gate.terms,
        approval_used=0,
        series_used=0,
        now=rig.clock(),
    )
    (day,) = await rows(wallet_sessions, discovery_days)
    assert day.credits_reserved == dc.SESSION_RESERVED  # counted while the session runs
    await gate.settle_session(handle, received_bytes=10_000, outcome="ENDED", messages=12)
    (day,) = await rows(wallet_sessions, discovery_days)
    assert (day.credits_reserved, day.messages) == (dc.SESSION_RESERVED, 12)


async def test_another_release_of_the_day_changes_only_when_never_how_much(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await operation_rig(
        tmp_path,
        wallet_sessions,
        ledger_db,
        discovery_day_credits=480,
        discovery_month_credits=480 * 31,
    )
    run = controller(rig)
    assert op.DiscoveryLedger(run).pacing is None  # what the running operation uses
    assert op.DiscoveryLedger(run).recheck_seconds is None
    gate = op.DiscoveryLedger(run, PLANS["SPREAD"])
    first = await gate.reserve_session(dc.SESSION_RESERVED)
    assert first is not None, gate.last_refusal
    await gate.settle_session(first, received_bytes=10_000, outcome="ENDED", messages=1)
    assert await gate.reserve_session(dc.SESSION_RESERVED) is None  # its share comes later
    assert gate.binding == "PACED" and 0 < (gate.recheck_seconds or 0) <= 60
    # More credits for an open connection begin none: the next one waits as it would have.
    began = gate._last_start
    rig.clock.move(hours=8)
    gate.pacing = None
    assert await gate.extend_session(11) is not None, gate.last_refusal
    assert gate._last_start == began is not None
    caps = op.discovery_caps(
        await rig.budget.status(), gate.terms, approval_used=0, series_used=0,
        now=rig.clock(), paced=10**9,
    )  # fmt: skip
    assert caps["PACED"] <= 480  # no plan lifts the day


class Recording(FakeConnection):
    def __init__(self, script: list[Any], seen: list[list[str]], status: Any) -> None:
        super().__init__(script)
        self.seen, self.status = seen, status

    async def recv(self) -> str:
        self.seen.append(list(self.status.watching))
        return await super().recv()


async def test_the_watcher_publishes_its_markets_and_late_notifications_are_no_error(
    wallet_sessions,
):
    await candidate(wallet_sessions, MINT)
    stop = asyncio.Event()
    gate = FakeLedger()
    seen: list[list[str]] = []
    frames = [
        notification(6_999, "disc-late-a", 600, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=9)]),
        notification(7_001, "disc-live-a", 601, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=9)]),
    ]
    run = watcher(wallet_sessions, FakePort([]), gate, stop)
    connection = Recording(frames, seen, run.status)
    run.port = FakePort([connection])
    run.ended_subscriptions.add(6_999)  # unsubscribed by this side before
    await run.session()
    assert [MINT] in seen  # the dashboard's "watched markets" while it ran
    assert run.status.watching == []  # nothing after the connection ended
    assert run.status.late_notifications == 1
    assert "FOREIGN_SUBSCRIPTION" not in run.status.errors
    assert gate.messages >= 3  # the confirmation and both notifications


# -- lifecycle, figures, view --------------------------------------------------------------


def test_the_lifecycle_names_where_a_wallet_stands_never_by_profit():
    base: dict[str, Any] = {
        "kind": "SIGNING_KEY",
        "state": rg.NONE,
        "need": rg.NEED_FIRST,
        "bot_like": False,
        "mints": 2,
        "last_trade_at": T0,
        "items": {"total": 0, "failed": 0},
        "sufficient": False,
        "now": T0,
    }

    def of(**change: Any) -> str:
        return rg.lifecycle_of(**{**base, **change})[0]

    assert of() == "NEW"
    assert of(kind="PROGRAM_DERIVED") == "NOT_A_WALLET"
    assert of(state=rg.QUEUED) == "QUEUED"
    assert of(state=rg.IN_ANALYSIS) == "IN_ANALYSIS"
    done = {"state": rg.DONE, "need": rg.NEED_NONE}
    assert of(**done, items={"total": 2, "failed": 0}, sufficient=True) == "SUFFICIENT"
    assert of(**done, items={"total": 2, "failed": 1}) == "PARTIAL"
    assert of(**done, items={"total": 2, "failed": 0}) == "PARTIAL"
    assert of(**done, items={"total": 2, "failed": 2}) == "BLOCKED"
    assert of(state=rg.DONE, need=rg.NEED_NEW, items={"total": 1, "failed": 0}) == "REFRESH_DUE"
    assert of(bot_like=True) == "DEFERRED"
    assert of(mints=rg.EXPENSIVE_MINTS + 1) == "DEFERRED"
    assert of(last_trade_at=T0 - timedelta(days=rg.INACTIVE_DAYS)) == "INACTIVE"
    assert of(need=rg.NEED_NONE) == "INACTIVE"


async def test_the_chain_discovery_to_dashboard_with_lifecycle_and_figures(
    tmp_path, wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    await rg.sync_register(wallet_sessions, T0)
    (before,) = await rows(wallet_sessions, wallet_lifecycle)
    assert (before.lifecycle, before.analysed_at) == ("NEW", None)
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    stop_after(rig, 3)
    assert await controller(rig).run() == 0
    (after,) = await rows(wallet_sessions, wallet_lifecycle)
    assert after.lifecycle in ("SUFFICIENT", "PARTIAL") and after.analysed_at is not None
    assert after.items_total >= 1 and after.items_open == 0 and after.next_check_at is not None
    (figures,) = [r for r in await rows(wallet_sessions, operation_days) if r.kind == "ENRICHMENT"]
    assert figures.windows >= 1 and figures.credits_reserved > 0
    # The requests are the ledger's request counters of the windows, never
    # reserved // 10 (getMultipleAccounts reserves 1 credit a request).
    counters = (await rig.budget.status())["counters"]
    windows = [c for c in counters if c["kind"] == "APPROVAL" and es.WINDOW_PATTERN.match(c["key"])]
    assert figures.requests == sum(c["requests"] for c in windows) > 0
    assert figures.credits_reserved == sum(c["reserved_used"] for c in windows)
    assert figures.trades_added >= 1
    view = await operation_status(wallet_sessions, now=rig.clock)
    assert view["schema"] == 12 and view["controller"]["mode"] == "PERMANENT"
    figures_view = view["operation"]
    assert sum(figures_view["lifecycle"].values()) == 1
    assert figures_view["populations"]["wallets"] == 1
    assert figures_view["queue"]["open_items"] == 0
    assert figures_view["analysis"]["last_success_at"] is not None
    assert figures_view["efficiency"]["reserved_per_added_trade"] is not None
    assert figures_view["budget"]["billed_today"] is None  # never estimated into a figure
    assert set(figures_view["origin"]["total"]) <= {
        "MARKET_OBSERVATION",
        "HISTORY_ENRICHMENT",
        "HISTORICAL_IMPORT",
    }
    assert origin_of("stream:helius-logs:X") == "MARKET_OBSERVATION"
    assert origin_of("provider:helius:enrich") == "HISTORY_ENRICHMENT"
    analysed = await tv.trader_wallets(wallet_sessions, status="ANALYSED", now=rig.clock)
    assert analysed["total"] == 1
    refresh = await tv.trader_wallets(wallet_sessions, status="REFRESH_DUE", now=rig.clock)
    assert refresh["total"] == 0
    status_doc = json.loads((rig.directory / es.STATUS_FILE).read_text())
    assert status_doc["mode"] == "PERMANENT"


async def test_the_operation_month_cap_pauses_until_the_next_month(
    tmp_path, wallet_sessions, ledger_db, monkeypatch
):
    await seed_default(wallet_sessions)
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db, month_credits=1_000)
    real = es.allowance

    def spent(*args: Any, **kwargs: Any) -> dict[str, Any]:
        room = real(*args, **kwargs)
        caps = {**room["caps"], "OPERATION_MONTH": 0}
        return {**room, "caps": caps, "available": 0, "binding": "OPERATION_MONTH"}

    monkeypatch.setattr(es, "allowance", spent)
    stop_after(rig, 2)
    run = controller(rig)
    assert await run.run() == 0
    waits = [r for r in journal(rig) if r.get("reason") == "BUDGET:OPERATION_MONTH"]
    assert waits and str(waits[0]["resume_at"]).startswith("2027-01-01")
    assert rig.windows == []
    assert (run.state, run.reason) == ("STOPPED", "STOP_REQUESTED")  # paused, never ended


def _uuid(value: str) -> UUID:
    return UUID(value)


def test_fair_turns_never_starve_a_batch():
    a, b, c = (UUID(int=n) for n in (1, 2, 3))
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    assert es.fair_pick([a, b], {}, {b}) == b  # never served: the intake's own first
    assert es.fair_pick([a, b], {b: epoch}, {b}) == a
    served = {a: epoch + timedelta(hours=2), b: epoch + timedelta(hours=1), c: epoch}
    assert es.fair_pick([a, b, c], served, set()) == c


def test_the_operation_ids_are_seen_as_one_family():
    assert es.SERIES_PATTERN.fullmatch(OP) and es.OPERATION_PATTERN.fullmatch(OP)
    assert es.DISCOVERY_DAY_PATTERN.fullmatch(f"{OP}_D20270101")
    assert es.series_of(f"{OP}_W2027010103") == OP
    assert not es.OPERATION_PATTERN.fullmatch(SERIES_03)


async def test_a_second_family_member_in_force_is_refused(tmp_path, wallet_sessions, ledger_db):
    rig = await operation_rig(tmp_path, wallet_sessions, ledger_db)
    assert await es.series_in_force(rig.budget, other_than=SERIES_03) == [OP]
    assert await es.series_in_force(rig.budget, other_than=OP) == []


_ = (MINT_C, SharedBudget)


# -- the launchd supervisor ----------------------------------------------------------------

SUPERVISOR = Path(__file__).resolve().parents[3] / "ops" / "wallet-enrichment" / "supervise.sh"


def supervise(
    tmp_path: Path, *, exit_code: int, state: str | None, ready: bool = True, stop: bool = False
) -> tuple[int, bool]:
    """Run supervise.sh with a fake controller and pg_isready; returns its exit
    code and whether the controller was started."""
    import subprocess

    root = tmp_path / "root"
    directory = root / "wallet-enrichment" / OP
    directory.mkdir(parents=True)
    if stop:
        (directory / "STOP").touch()
    marker = tmp_path / "started"
    runner = tmp_path / "run.sh"
    status = json.dumps({"state": state}) if state else ""
    runner.write_text(
        "#!/bin/bash\n"
        f"touch {marker}\n"
        + (f"echo '{status}' > {directory / 'status.json'}\n" if status else "")
        + f"exit {exit_code}\n"
    )
    isready = tmp_path / "pg_isready"
    isready.write_text(f"#!/bin/bash\nexit {0 if ready else 2}\n")
    isready.chmod(0o755)
    done = subprocess.run(
        ["/bin/bash", str(SUPERVISOR), OP, "/dev/null", str(tmp_path), "55438"],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "SOLANA_WALLET_ENRICHMENT_ROOT": str(root),
            "WALLET_RUN_SCRIPT": str(runner),
            "PG_ISREADY": str(isready),
            "PG_WAIT_TRIES": "2",
            "PG_WAIT_SECONDS": "0",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done.returncode, marker.exists()


@pytest.mark.parametrize(
    ("exit_code", "state", "restart"),
    [
        (0, "STOPPED", False),  # STOP file, revocation, shutdown: final
        (1, "ERROR", False),  # a hard stop needs the operator
        (3, None, False),  # a refusal (another controller, previous ERROR, ...)
        (137, "RUNNING", True),  # killed without a final state: launchd restarts
        (1, "WAITING_FOR_BUDGET", True),  # died mid-pause: restart
    ],
)
def test_the_supervisor_restarts_only_an_end_without_a_final_state(
    tmp_path, exit_code, state, restart
):
    code, started = supervise(tmp_path, exit_code=exit_code, state=state)
    assert started and (code != 0) is restart


def test_the_supervisor_respects_the_stop_file_and_waits_for_the_database(tmp_path):
    code, started = supervise(tmp_path / "a", exit_code=0, state="STOPPED", stop=True)
    assert (code, started) == (0, False)  # the kill switch holds across reboots
    code, started = supervise(tmp_path / "b", exit_code=0, state="STOPPED", ready=False)
    assert (code, started) == (75, False)  # launchd retries after its interval


async def test_the_cost_plan_uses_the_measured_rate_once_enough_items_finished(wallet_sessions):
    from src.solana.wallets import enrichment as en

    await seed_traders(wallet_sessions)
    await rg.sync_register(wallet_sessions, T0)
    report = await rg.admit(
        wallet_sessions, series_id=OP, now=T0, day_wallets=5, total_wallets=5, fixture=True
    )
    batch = UUID(report["batch_id"])
    first = await en.cost_plan(wallet_sessions, batch)
    assert set(first["basis_by_reason"].values()) == {"ASSUMED"}  # nothing finished yet
    # Twelve finished SELL_WITHOUT_BUY items that took 16 transactions each.
    from sqlalchemy import insert

    async with wallet_sessions.begin() as session:
        for number in range(12):
            await session.execute(
                insert(enrichment_items).values(
                    batch_id=UUID(int=number + 1),
                    wallet=NEWBIE,
                    mint=f"done-{number}",
                    priority=0,
                    reason="SELL_WITHOUT_BUY",
                    state="DONE",
                    attempts=1,
                    reached_start=True,
                    pages_read=1,
                    listed=20,
                    fetched=16,
                    known=1,
                    trades_added=16,
                    unsupported=0,
                    failed_listed=0,
                    updated_at=T0,
                    is_fixture=True,
                )
            )
    second = await en.cost_plan(wallet_sessions, batch)
    assert second["basis_by_reason"]["SELL_WITHOUT_BUY"] == "MEASURED(12)"
    assert second["measured"]["SELL_WITHOUT_BUY"]["transactions_per_item"] == 16.0
    assert second["transactions_expected"] > first["transactions_expected"]
    assert second["transactions_assumed_first_model"] == first["transactions_expected"]
