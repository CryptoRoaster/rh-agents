"""RH-PAPER-BUDGET-OPTIMIZATION-01: day shares reallocated within the unchanged
caps, up to 48 segments a day, a succession without loss. Offline only."""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, func, select

from src.solana import papertrading as pt
from src.solana import seriesview
from src.solana.live import eventwatch as ew
from src.solana.live import paperevent as pe
from src.solana.live import paperseries as ps
from src.solana.live import stream_pilot as sp
from src.solana.providerbudget.ledger import BudgetRefused, Consumer
from src.solana.providerbudget.persistence import VERSION, migrate, schema_version
from src.solana.providerbudget.sql import counters, plan_changes, schema_versions
from tests.solana.pilot_support import Curve
from tests.solana.test_paper_event import FakeWatcher, _candidate, _carry_item
from tests.solana.test_paper_series import SHA, FakeRunner
from tests.solana.test_paper_series import Clock as SeriesClock
from tests.solana.test_provider_budget import Clock, _active, _counter, _ledger, _reserve

OLD = "RH_SOLANA_STREAM_PAPER_SERIES_02"
NEW = "RH_SOLANA_STREAM_PAPER_SERIES_03"


# -- the ledger: shares move, the caps do not -------------------------------------------


async def test_shares_move_within_the_unchanged_day_cap(ledger_db: Any) -> None:
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget)
    await _reserve(budget, 30, consumer=Consumer.WALLET_INTEL)
    with pytest.raises(BudgetRefused, match="CONSUMER_DAY"):
        await _reserve(budget, 20, consumer=Consumer.WALLET_INTEL)
    day = clock().strftime("%Y-%m-%d")
    assert (await _counter(sessions, "CONSUMER_DAY", f"{day}:WALLET_INTEL")).exhausted

    for shares, code in (
        ({"DISCOVERY": 41, "WALLET_INTEL": 60}, "SHARES_INVALID_OR_ABOVE_DAY_CAP"),
        ({"WALLET_INTEL": 60}, "SHARES_MUST_NAME_EVERY_CONSUMER"),
        ({"DISCOVERY": 60, "WALLET_INTEL": 40, "ATLAS": 0}, "SHARES_MUST_NAME_EVERY_CONSUMER"),
        ({"DISCOVERY": 60, "WALLET_INTEL": 40}, "SHARES_UNCHANGED"),
        ({"DISCOVERY": 75, "WALLET_INTEL": 25}, "SHARE_BELOW_TODAYS_RESERVATIONS"),
        ({"DISCOVERY": -1, "WALLET_INTEL": 60}, "SHARES_INVALID_OR_ABOVE_DAY_CAP"),
    ):
        with pytest.raises(BudgetRefused, match=code):
            await budget.reallocate_shares(shares, actor="test", order="TEST")

    done = await budget.reallocate_shares(
        {"DISCOVERY": 40, "WALLET_INTEL": 60}, actor="test", order="TEST"
    )
    assert done["consumer_day_limits"] == {"DISCOVERY": 40, "WALLET_INTEL": 60}
    assert done["day_reserved_limit"] == 100 and done["month_reserved_limit"] == 250
    (row,) = done["counters"]
    assert row["limit_before"] == 40 and row["limit_after"] == 60 and row["reopened"]
    plan = await budget.check()  # the stored plan still matches its digest
    assert dict(plan.consumer_day_limits) == {"DISCOVERY": 40, "WALLET_INTEL": 60}

    # the raised share is open today; the lowered one binds; the day cap is unchanged
    await _reserve(budget, 20, consumer=Consumer.WALLET_INTEL)
    await _reserve(budget, 40, consumer=Consumer.DISCOVERY)
    with pytest.raises(BudgetRefused):
        await _reserve(budget, 1, consumer=Consumer.DISCOVERY)
    day_row = await _counter(sessions, "DAY", day)
    assert day_row.reserved_limit == 100 and day_row.reserved_used == 90

    async with sessions() as session:
        (change,) = (await session.execute(select(plan_changes))).all()
    assert change.actor == "test" and change.order_id == "TEST"
    assert change.previous_plan["consumer_day_limits"] == {"DISCOVERY": 60, "WALLET_INTEL": 40}
    assert change.plan["consumer_day_limits"] == {"DISCOVERY": 40, "WALLET_INTEL": 60}


async def test_a_ledger_of_schema_1_is_migrated_to_2(ledger_db: Any) -> None:
    sessions = await ledger_db()
    engine = sessions.kw["bind"]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: plan_changes.drop(sync))
        await connection.execute(delete(schema_versions).where(schema_versions.c.version == 2))
        assert await schema_version(connection) == 1
    async with engine.begin() as connection:
        assert await migrate(connection, check=_no_check) == VERSION == 2
        assert await migrate(connection, check=_no_check) == 2  # idempotent
        assert await schema_version(connection) == 2
        count = (await connection.execute(select(func.count()).select_from(plan_changes))).scalar()
        assert count == 0
        assert (await connection.execute(select(func.count()).select_from(counters))).scalar() == 0


async def _no_check(connection: Any) -> None:
    """The shared test database is not named like a ledger."""


# -- the series: up to 48 segments a day, never past the replaced end -------------------


def test_an_operation_may_name_up_to_48_segments_a_day() -> None:
    terms = ps.event_terms(
        SHA, days=6, credit_ceiling=6 * 48 * 321, supersedes=OLD, segments_per_day=48
    )
    assert terms["max_windows_per_day"] == 48 and terms["max_windows"] == 288
    assert terms["window_credit_limit"] == sp.MAX_RESERVED_CREDITS == 321
    assert terms["limits"] == json.loads(json.dumps(sp.limits_document()))
    with pytest.raises(ps.SeriesRefused, match="SERIES_SEGMENTS_PER_DAY_OUT_OF_RANGE"):
        ps.event_terms(SHA, days=6, credit_ceiling=100, supersedes=OLD, segments_per_day=49)
    with pytest.raises(ps.SeriesRefused, match="SERIES_CREDIT_CEILING_OUT_OF_RANGE"):
        ps.event_terms(
            SHA, days=6, credit_ceiling=6 * 48 * 321 + 1, supersedes=OLD, segments_per_day=48
        )
    assert NEW in ps.OPEN_SERIES and ps.is_event_series(NEW)


def test_a_successor_never_outlasts_the_operation_it_replaces() -> None:
    clock = SeriesClock()
    old = {"approval_id": OLD, "ends_at": clock() + timedelta(days=5, hours=20)}
    late = ps.series_spec(
        NEW,
        code_sha=SHA,
        starts_at=clock(),
        days=6,
        issued_by="paper-series",
        credit_ceiling=1_000,
        supersedes=OLD,
        segments_per_day=48,
    )
    with pytest.raises(ps.SeriesRefused, match="SERIES_OUTLASTS_SUPERSEDED"):
        ps.check_succession(old, late)
    aligned = ps.series_spec(
        NEW,
        code_sha=SHA,
        starts_at=old["ends_at"] - timedelta(days=6),
        days=6,
        issued_by="paper-series",
        credit_ceiling=1_000,
        supersedes=OLD,
        segments_per_day=48,
    )
    ps.check_succession(old, aligned)  # ends exactly when the replaced one does
    ps.check_succession({"approval_id": "RH_SOLANA_STREAM_PAPER_SERIES_01", "ends_at": 0}, late)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    return root


async def _issue(budget: Any, clock: SeriesClock, *, per_day: int, ceiling: int) -> None:
    await budget.issue(
        ps.series_spec(
            NEW,
            code_sha=SHA,
            starts_at=clock(),
            days=6,
            issued_by="paper-series",
            credit_ceiling=ceiling,
            supersedes=OLD,
            segments_per_day=per_day,
        )
    )


def _controller(budget: Any, clock: SeriesClock, root: Path, runner: Any, sleep: Any) -> Any:
    async def reading() -> ps.ClockReading:
        return ps.ClockReading(offset_seconds=0.01, source="test", read_at=clock())

    return pe.EventController(
        budget=budget,
        series_id=NEW,
        root=root,
        code_sha=SHA,
        executor=runner,
        clock_reader=reading,
        now=clock,
        sleep=sleep,
        watcher=FakeWatcher([]),
    )


def _journal(root: Path) -> list[dict[str, Any]]:
    return ps.read_journal(ps.series_dir(root, NEW) / ps.JOURNAL_FILE)


async def test_a_larger_monitoring_share_runs_more_than_eight_segments_a_day(
    ledger: Any, tmp_path: Path
) -> None:
    clock = SeriesClock(SeriesClock().now.replace(hour=0, minute=1))
    budget = await ledger(clock, monitoring=7_000)  # 13 000 + 7 000: the day cap
    await _issue(budget, clock, per_day=48, ceiling=6 * 48 * 321)
    root = _root(tmp_path)
    directory = ps._private_dir(ps.series_dir(root, NEW))
    stop = clock() + timedelta(hours=23, minutes=30)

    def discover() -> None:
        row = _candidate(clock, f"m-{clock().isoformat()}", 2.0, age=1)
        ew._append(ew.candidates_file(directory, clock().date()), row)

    async def sleep(seconds: float) -> None:
        clock.move(seconds)
        discover()
        if clock() >= stop:
            (ps._private_dir(directory / "state") / sp.STOP_FILE).touch()

    discover()
    runner = FakeRunner(budget, clock)
    assert await _controller(budget, clock, root, runner, sleep).run() == ps.STOPPED_EXIT
    started = [r for r in _journal(root) if r["event"] == "WINDOW_STARTED"]
    # 7000 a day pays 21 segments of 321; one is held back for open positions
    assert 8 < len(started) <= 21
    assert {r["at"][:10] for r in started} == {clock().date().isoformat()}
    status = json.loads((directory / ps.STATUS_FILE).read_text())
    assert status["segments_per_day"] == 48 and status["supersedes"] == OLD


async def test_open_positions_of_the_replaced_operation_are_taken_over(
    ledger: Any, tmp_path: Path
) -> None:
    clock = SeriesClock()
    budget = await ledger(clock)
    await _issue(budget, clock, per_day=48, ceiling=10_000)
    root = _root(tmp_path)
    item = _carry_item(Curve("succession"))
    old_dir = ps._private_dir(ps.series_dir(root, OLD))
    ps.write_status(old_dir / pe.CARRY_FILE, {"carry": [item], "at": clock().isoformat()})
    before = (old_dir / pe.CARRY_FILE).read_bytes()
    calls = {"n": 0}

    async def sleep(seconds: float) -> None:
        clock.move(seconds)
        calls["n"] += 1
        if calls["n"] >= 2:
            directory = ps.series_dir(root, NEW)
            (ps._private_dir(directory / "state") / sp.STOP_FILE).touch()

    runner = FakeRunner(budget, clock)
    assert await _controller(budget, clock, root, runner, sleep).run() == ps.STOPPED_EXIT
    taken = [r for r in _journal(root) if r["event"] == "CARRY_TAKEN_OVER"]
    assert len(taken) == 1 and taken[0]["supersedes"] == OLD
    assert taken[0]["carried"]["positions"] == 1
    (request,) = runner.requests  # the position is watched first, no trigger needed
    assert request.slot == "EVENT:OPEN_POSITIONS"
    assert json.loads(request.carry.read_text()) == [item]
    assert (old_dir / pe.CARRY_FILE).read_bytes() == before  # the old record is kept


# -- the view: one succession, one set of books ------------------------------------------


def _status(directory: Path, **values: Any) -> None:
    ps.write_status(
        directory / ps.STATUS_FILE,
        {
            "state": "DISCOVERY",
            "reason": "NO_CANDIDATE",
            "updated_at": SeriesClock()().isoformat(),
            "heartbeat_seconds": 30,
            **values,
        },
    )


def _window(directory: Path, series: str, number: int, pilot: str) -> None:
    ps.append_journal(
        directory / ps.JOURNAL_FILE,
        {
            "event": "WINDOW_STARTED",
            "at": SeriesClock()().isoformat(),
            "window_id": f"{series}_W{number:03d}",
            "window": number,
            "pilot": pilot,
            "slot": "EVENT:CANDIDATES",
        },
    )


def test_the_view_keeps_the_replaced_operations_windows(tmp_path: Path) -> None:
    root = _root(tmp_path)
    first = ps._private_dir(ps.series_dir(root, "RH_SOLANA_STREAM_PAPER_SERIES_01"))
    _status(first, state="STOPPED", reason="SERIES_REVOKED")
    _window(first, "RH_SOLANA_STREAM_PAPER_SERIES_01", 1, "stream-paper-pilot-04")
    old = ps._private_dir(ps.series_dir(root, OLD))
    _status(old, state="STOPPED", reason="SERIES_REVOKED", operation="EVENT")
    _window(old, OLD, 1, "stream-paper-pilot-05")
    new = ps._private_dir(ps.series_dir(root, NEW))
    _status(new, operation="EVENT", supersedes=OLD, segments_per_day=48)
    _window(new, NEW, 1, "stream-paper-pilot-06")
    view = seriesview.series(root, now=SeriesClock()())
    assert view["series_id"] == NEW and view["chain"] == [OLD, NEW]
    assert [(w["series_id"], w["pilot"]) for w in view["windows"]] == [
        (NEW, "stream-paper-pilot-06"),
        (OLD, "stream-paper-pilot-05"),
    ]  # the slot series is no event-driven predecessor: not chained
    assert view["segments_per_day"] == 48 and view["supersedes"] == OLD
    # a predecessor that names itself is never followed in a circle
    _status(old, operation="EVENT", supersedes=NEW)
    assert seriesview.series(root, now=SeriesClock()())["chain"] == [OLD, NEW]


# -- pilot numbers past 99 ----------------------------------------------------------------


def test_pilot_numbers_go_past_99_in_order(tmp_path: Path) -> None:
    root = _root(tmp_path)
    for number in (7, 99, 100, 101):
        (root / f"stream-paper-pilot-{number:02d}").mkdir()
    (root / "stream-paper-pilot-1000").mkdir()  # beyond the bound: not a pilot
    assert ps.pilot_numbers(root) == [7, 99, 100, 101]
    assert [p.name for p in pt.pilot_dirs(root)][-2:] == [
        "stream-paper-pilot-100",
        "stream-paper-pilot-101",
    ]
    assert ps.MAX_PILOT_NUMBER == 999
