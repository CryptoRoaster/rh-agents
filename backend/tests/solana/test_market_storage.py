"""Storage monitoring: sizes, levels, the measuring file, forecasts and the commands.

SYNTHETIC data only. No test fills a disk: free space is a number handed in.
"""

from __future__ import annotations

import ast
import json
import os
import re
from collections import namedtuple
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, func, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from src.solana.api import create_app
from src.solana.markets import cli, forecast, persistence, runner, storage, storagectl, views
from src.solana.markets import sql as m
from src.solana.markets.storage import ESTIMATED, GB, HISTORY, MB, MEASURED, UNKNOWN
from src.solana.wallets import sql as t
from tests.solana import market_support as ms
from tests.solana.market_support import NOW, TOKEN

MARKETS = Path(__file__).resolve().parents[2] / "src" / "solana" / "markets"
NEW_MODULES = ("storage", "forecast", "compact", "retention", "storagectl")
LIMITS = storage.Limits()
POSTGRES = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs PostgreSQL")


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Any]:
    async with ms.database(tmp_path) as sessions:
        yield sessions


def point(hours: float, *, size: float = 500, schema: float = 150, **values: Any) -> dict[str, Any]:
    """A measurement `hours` before NOW, sizes in MB."""
    base = {
        "format": storage.FORMAT,
        "kind": "MEASUREMENT",
        "at": (NOW - timedelta(hours=hours)).isoformat(),
        "database": "db-a",
        "disk": {"status": MEASURED, "total": 700 * GB, "free": 90 * GB},
        "database_bytes": round(size * MB),
        "other_bytes": 0,
        "schemas": None,
        "schema_bytes": round(schema * MB),
        "tables": {HISTORY: {"total": round(schema * MB), "inserted": 10, "updated": 5}},
        "wal_position": 1,
    }
    return {**base, **values}


def table(rows: int, total: float) -> dict[str, Any]:
    return {"rows": rows, "total": round(total * MB), "toast": 0}


TABLES = {
    HISTORY: table(10_000, 22),
    m.decisions.name: table(8_000, 6),
    m.markets.name: table(60_000, 80),
    m.intervals.name: table(10_000, 3),
}


def counted(**values: Any) -> dict[str, Any]:
    """Four regular hours: 1,000 history rows an hour, 400 markets a day last looked at."""
    hour = int(NOW.timestamp() // 3_600)
    recent = {h: 1_000 for h in range(hour - 4, hour)}
    base = {
        "hour": hour,
        "regular": sorted(recent),
        "tables": {HISTORY: recent, m.decisions.name: recent, m.markets.name: recent},
        "evaluated": {h: 14_000 for h in recent},
        "seen": {h: 20 for h in range(hour - 24, hour)},
        "market_hours_24h": 100.0,
    }
    return {**base, **values}


def ahead(
    points: Any = (),
    free: float | None = 90,
    raw: Any = None,
    tables: Any = TABLES,
    now: datetime = NOW,
) -> Any:
    disk = {"free": None if free is None else round(free * GB)}
    facts = {"tables": tables, "evaluated_tokens": 5_000}
    return forecast.forecast(facts, raw or counted(), disk, list(points), LIMITS, now)


# --- levels --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("free", "days", "expected"),
    [
        (50.0, 90.0, "NORMAL"),
        (49.999, 90.0, "WARNING"),
        (50.0, 89.9, "WARNING"),
        (25.0, 90.0, "WARNING"),
        (24.999, 90.0, "CRITICAL"),
        (60.0, 30.0, "WARNING"),
        (60.0, 29.9, "CRITICAL"),
        (10.0, 90.0, "CRITICAL"),
        (9.999, 90.0, "EMERGENCY"),
        (60.0, 7.0, "CRITICAL"),
        (60.0, 6.9, "EMERGENCY"),
        (0.0, None, "EMERGENCY"),
        (60.0, None, "NORMAL"),
    ],
)
def test_every_border_of_every_level(free, days, expected):
    assert storage.level(round(free * GB), days, LIMITS)["level"] == expected


def test_an_unknown_free_space_has_no_level():
    assert storage.level(None, 3.0, LIMITS)["level"] == UNKNOWN


@pytest.mark.parametrize("values", [(25, 50, 10), (50, 50, 10), (50, 25, 0), (50, 25)])
def test_limits_must_fall_and_stay_above_zero(values):
    with pytest.raises(storage.StorageRefused, match="LIMITS_FREE"):
        storage.Limits(free_gb=values)


def test_the_disk_is_unknown_when_nobody_can_say(monkeypatch, tmp_path):
    assert storage.disk(None)["reason"] == "NO_LOCAL_PATH"
    assert storage.disk(tmp_path / "missing")["status"] == UNKNOWN
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: usage(0, 0, 0))
    assert storage.disk(tmp_path)["reason"] == "NO_SIZE"
    # macOS counts purgeable space on neither side: used is what is not free.
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: usage(100, 10, 40))
    assert storage.disk(tmp_path)["used"] == 60


@pytest.mark.parametrize(
    "url",
    [None, "", "not a url", "postgresql+asyncpg://u@db.example/solana_wallet",
     "postgresql+asyncpg://u@/solana_wallet?host=/no/such/directory"],
)  # fmt: skip
def test_a_database_elsewhere_has_no_local_disk(url):
    assert storage.disk_path(url) is None


# --- the measuring file --------------------------------------------------------------------


def test_the_file_stays_outside_git_and_is_no_link(tmp_path):
    for path, reason in (
        (Path("relative.jsonl"), "NOT_ABSOLUTE"),
        (tmp_path, "NOT_REGULAR"),
        (tmp_path / "none" / "x.jsonl", "DIRECTORY_MISSING"),
        (MARKETS / "x.jsonl", "GIT_CHECKOUT"),
    ):
        with pytest.raises(storage.StorageRefused, match=reason):
            storage.check_file(path)
    link = tmp_path / "link.jsonl"
    link.symlink_to(tmp_path / "target.jsonl")
    with pytest.raises(storage.StorageRefused, match="LINK"):
        storage.append(link, point(0))
    assert not (tmp_path / "target.jsonl").exists()


def test_lines_are_only_added_and_a_broken_one_is_counted(tmp_path):
    path = tmp_path / "m.jsonl"
    storage.append(path, point(2))
    assert path.stat().st_mode & 0o777 == 0o600
    with path.open("ab") as handle:
        handle.write(b'{"format": "mi-stor')  # a write that was interrupted
    before = path.read_bytes()
    storage.append(path, point(1))
    assert path.read_bytes().startswith(before + b"\n")
    for line in (
        "[]",
        json.dumps({**point(0), "format": "other/1"}),
        json.dumps({**point(0), "at": "yesterday"}),
        json.dumps({**point(0), "at": "2026-12-29T12:00:00"}),  # no zone
        json.dumps({**point(0), "database_bytes": None}),
        json.dumps({**point(0), "database_bytes": -1}),
        json.dumps(point(-5)),  # from the future
        json.dumps(point(0, database="db-b")),
    ):
        with path.open("a") as handle:
            handle.write(line + "\n")
    log = storage.read(path, "db-a", NOW)
    assert (log.status, len(log.points), log.skipped, log.foreign) == ("READ", 2, 8, 1)
    assert storage.moment(log.points[0]) < storage.moment(log.points[1])


def test_a_missing_or_oversized_file_is_an_answer(tmp_path, monkeypatch):
    assert storage.read(None, "db-a", NOW).status == "NOT_CONFIGURED"
    assert storage.read(tmp_path / "none", "db-a", NOW).status == "NO_FILE"
    path = tmp_path / "m.jsonl"
    storage.append(path, point(1))
    monkeypatch.setattr(storage, "MAX_FILE_BYTES", 100)
    assert storage.read(path, "db-a", NOW).status == "FILE_TOO_LARGE"
    before = path.read_bytes()
    with pytest.raises(storage.StorageRefused, match="FILE_FULL"):
        storage.append(path, point(0))
    assert path.read_bytes() == before


def test_a_mistyped_path_changes_no_other_file(tmp_path):
    for text_of in ("SECRET=1\n", '{"other": 1}\n', "x" * 70_000):
        other = tmp_path / "live.env"
        other.write_text(text_of)
        with pytest.raises(storage.StorageRefused, match="NOT_A_MEASURING_FILE"):
            storage.append(other, point(0))
        assert other.read_text() == text_of


def test_a_write_cut_short_is_an_error_and_the_next_one_recovers(tmp_path, monkeypatch):
    path, real = tmp_path / "m.jsonl", os.write
    storage.append(path, point(2))
    monkeypatch.setattr(storage.os, "write", lambda handle, body: real(handle, body[:50]))
    with pytest.raises(storage.StorageRefused, match="WRITE_INCOMPLETE"):
        storage.append(path, point(1))
    monkeypatch.undo()
    storage.append(path, point(0))
    log = storage.read(path, "db-a", NOW)
    assert (len(log.points), log.skipped) == (2, 1)


@pytest.mark.parametrize(
    "values",
    [
        {"tables": {HISTORY: 5}},
        {"tables": {HISTORY: {"total": "x"}}},
        {"tables": [1]},
        {"disk": "x"},
        {"disk": {"free": "x"}},
        {"schema_bytes": "secret"},
        {"other_bytes": 1.5},
        {"kind": "SIMULATION"},
        {"kind": "SIMULATION", "sample": {}, "scenarios": [{"key": "R1"}]},
        {"kind": "SIMULATION", "sample": {}, "scenarios": 3},
    ],
)
def test_a_well_formed_but_odd_line_is_a_broken_one(tmp_path, values):
    path = tmp_path / "m.jsonl"
    storage.append(path, point(1))
    storage.append(path, point(0, **values))
    log = storage.read(path, "db-a", NOW)
    assert (len(log.points), log.skipped, log.simulation) == (1, 1, None)


# --- measured growth -----------------------------------------------------------------------


def test_without_two_points_nothing_is_measured():
    for points in ([], [point(0)]):
        found = ahead(points)
        assert {w["status"] for w in found["measured"].values()} == {"NOT_MEASURED"}
        assert found["daily"]["status"] == UNKNOWN
        left = found["days_left"]
        assert (left["status"], left["days"]) == (UNKNOWN, None)
        assert left["reason"] == "NO_DAY_MEASURED"


def test_an_hour_is_drawn_out_but_proves_no_day():
    found = ahead([point(1, size=500), point(0, size=510)])
    assert found["measured"]["1h"]["changes"]["database_bytes"] == 10 * MB
    assert found["measured"]["24h"]["status"] == "NOT_MEASURED"
    assert (found["daily"]["status"], found["daily"]["total"]) == (ESTIMATED, 240 * MB)
    assert found["days_left"]["days"] is None


def test_a_day_is_measured_with_its_own_length():
    found = ahead([point(25, size=500, schema=100), point(0, size=1_000, schema=400)])
    assert found["measured"]["24h"]["hours"] == 25.0
    assert found["daily"]["status"] == MEASURED
    assert found["daily"]["total"] == round(500 * MB * 24 / 25)
    assert found["daily"]["rest"] == found["daily"]["total"] - round(300 * MB * 24 / 25)
    # Growth was measured; that every later day grows alike is an assumption.
    left = {"status": ESTIMATED, "days": round(90 * GB / found["daily"]["total"], 1)}
    assert found["days_left"] == {**left, "at_most": False, "reason": None}


def test_old_or_partial_measurements_give_no_days_left():
    points = [point(24, size=400), point(0)]
    late = ahead(points, now=NOW + timedelta(hours=37))["days_left"]
    assert (late["status"], late["days"]) == (UNKNOWN, None)
    assert late["reason"] == "MEASUREMENT_TOO_OLD"
    alone = ahead([point(24, size=400, other_bytes=None), point(0, other_bytes=None)])
    assert alone["daily"]["complete"] is False and alone["daily"]["rest"] is None
    # What this database adds alone fills the disk by then: a bound, and it says so.
    assert alone["days_left"] == {
        "status": ESTIMATED, "days": 900.0, "at_most": True, "reason": None,
    }  # fmt: skip
    assert ahead(points, free=None)["days_left"]["reason"] == "FREE_SPACE_UNKNOWN"


def test_the_noise_of_an_hour_does_not_make_room():
    found = ahead([point(1, schema=100), point(0, schema=135)])
    assert found["daily"]["rest"] is None
    shrunk = ahead([point(24, schema=100), point(0, schema=135)])
    assert shrunk["daily"]["rest"] == 0


def test_points_too_far_from_a_window_do_not_stand_in_for_it():
    assert ahead([point(48), point(0)])["measured"]["24h"]["status"] == "NOT_MEASURED"
    assert ahead([point(28), point(0)])["measured"]["24h"]["status"] == "NOT_MEASURED"


def test_a_shrinking_database_has_no_end_date():
    found = ahead([point(24, size=600), point(12, size=900), point(0, size=550)])
    assert found["daily"]["total"] == -50 * MB
    assert (found["days_left"]["days"], found["days_left"]["reason"]) == (None, "NOT_GROWING")


def test_a_counter_that_was_reset_is_left_out():
    lost = {HISTORY: {"total": 5, "inserted": 1, "updated": 50}}
    found = ahead([point(24), point(0, tables=lost)])["measured"]["24h"]["tables"][HISTORY]
    assert "inserted" not in found and found["updated"] == 45


# --- estimated growth ----------------------------------------------------------------------


def test_too_few_regular_hours_give_no_forecast():
    found = ahead(raw=counted(regular=[1, 2]))
    assert found["basis"]["status"] == UNKNOWN
    for scenario in found["scenarios"].values():
        assert scenario["status"] == UNKNOWN and scenario["reason"] == "TOO_FEW_REGULAR_HOURS"
        assert set(scenario["added"].values()) == set(scenario["days_until"].values()) == {None}


def test_rows_a_day_rise_for_a_week_and_then_level_off():
    rows = forecast.history_rows(forecast.rates_of(counted()), "expected", 40)
    assert len(rows) == 40
    # Today 24 young hours, and the markets of yesterday that turn 26 hours old meanwhile.
    assert rows[0] == 24 * 1_000 + 20 * sum(range(22))
    # Later 480 markets a day, each judged hourly for 166 hours.
    assert all(b >= a for a, b in zip(rows[:9], rows[1:10], strict=True))
    assert rows[-1] == rows[12] == pytest.approx(24_000 + 20 * 166 * 24, rel=0.01)


def test_the_pool_of_today_drains_when_nothing_new_is_observed():
    hour = int(NOW.timestamp() // 3_600)
    raw = counted(seen={h: 5 for h in range(hour - 150, hour - 26)})
    rows = forecast.history_rows(forecast.rates_of(raw), "expected", 20)
    assert rows[0] > rows[3] > rows[-1]
    young = 1_000 - 124 * 5  # what the pool did not explain
    assert rows[-1] == pytest.approx(young * 24, rel=0.1)


def test_a_one_off_backlog_is_no_rate():
    hour = int(NOW.timestamp() // 3_600)
    raw = counted()
    raw["tables"][HISTORY] = {**raw["tables"][HISTORY], hour - 9: 500_000}
    assert forecast.rates_of(raw) == forecast.rates_of(counted())


def test_the_age_of_the_interval_table_changes_no_rate():
    def intervals(rows: int, tokens: int) -> float:
        tables = {**TABLES, m.intervals.name: table(rows, rows * 300 / MB)}
        facts = {"tables": tables, "evaluated_tokens": tokens}
        found = forecast.growth(forecast.rates_of(counted()), facts, "expected", 365)
        return found["tables"][m.intervals.name]

    assert intervals(10_000, 5_000) == pytest.approx(intervals(360_000, 180_000), rel=0.01)


def test_a_growing_table_of_unknown_size_makes_the_forecast_unknown():
    for name in (m.decisions.name, m.intervals.name, HISTORY):
        found = ahead(tables={**TABLES, name: {"rows": None, "total": 5 * MB, "toast": 0}})
        assert found["scenarios"]["expected"]["reason"] == "NO_TABLE_SIZES", name


def test_the_scenarios_are_ordered_and_the_disk_has_an_end():
    found = ahead([point(24), point(0, size=520, schema=160)])["scenarios"]
    for horizon in ("7", "30", "90", "180", "365", "730"):
        added = [found[k]["added"][horizon] for k in ("low", "expected", "high")]
        assert added == sorted(added) and added[0] > 0
    for scenario in found.values():
        days = [scenario["days_until"][k] for k in ("warning", "critical", "emergency")]
        assert days == sorted(d for d in days if d is not None)
        assert scenario["includes_rest"]
    full = ahead(free=0.001)["scenarios"]["expected"]["days_until"]
    assert full == {"warning": 0, "critical": 0, "emergency": 0}  # already so today
    assert ahead(free=50.05)["scenarios"]["expected"]["days_until"]["warning"] == 1
    unknown = ahead(free=None)["scenarios"]["expected"]
    assert set(unknown["days_until"].values()) == {None} and unknown["added"]["30"] > 0


def test_sizes_for_a_number_of_tokens_a_market_hour_and_a_day():
    units = ahead()["units"]
    so_far, whole = units["tokens_so_far"], units["tokens_full_course"]
    assert (so_far["status"], whole["status"]) == (ESTIMATED, ESTIMATED)
    assert so_far["bytes"]["10000"] == 10 * so_far["bytes"]["1000"]
    assert whole["bytes"]["1000"] > so_far["bytes"]["1000"]
    assert units["market_hour"]["bytes"] == pytest.approx(units["day"]["bytes"] / 100, abs=1)
    nothing = ahead(tables=None)
    assert {u["status"] for u in nothing["units"].values()} == {UNKNOWN}
    assert nothing["scenarios"]["low"]["reason"] == "NO_TABLE_SIZES"


# --- the database --------------------------------------------------------------------------


async def seeded(db: Any, count: int = 3) -> None:
    for n in range(count):
        mint = TOKEN if n == 0 else ms.key(f"storage-{n}", on_curve=False)
        await ms.add(db, t.discovery_markets, ms.discovery_row(mint, seen=NOW - timedelta(days=2)))
        start = NOW - timedelta(minutes=40)
        await ms.add(db, t.market_watches, ms.watch_row(mint, start, start + timedelta(minutes=3)))
    await runner.run(db, now=NOW)


async def test_an_empty_and_a_small_database(db):
    async with db() as session:
        facts = await storage.database(session)
        rates = await storage.rates(session, NOW)
    assert facts["database_bytes"] > 0 and HISTORY in facts["tables"]
    assert forecast.rates_of(rates) is None and rates["market_hours_24h"] == 0
    await seeded(db)
    async with db() as session:
        facts = await storage.database(session)
        facts["evaluated_tokens"] = await storage.evaluated_tokens(session)
        later = await storage.rates(session, NOW + timedelta(hours=1))
        points = [storage.measurement(facts, {"free": 1}, NOW)]
    assert facts["evaluated_tokens"] == 3
    assert sum(later["tables"][HISTORY].values()) == 3 and later["regular"] == []
    text_of = json.dumps(points)
    assert TOKEN not in text_of
    assert ahead(points)["days_left"]["days"] is None


async def passes(db: Any, start: datetime, minutes: range) -> None:
    async with db.begin() as session:
        for n in minutes:
            await session.execute(
                insert(m.runs).values(
                    run_id=uuid4(), trigger="SERVICE", state="COMPLETED", registered=0,
                    started_at=start + timedelta(minutes=n), evaluated=10, failed=0,
                    remaining=0, notes={},
                )
            )  # fmt: skip


async def test_an_hour_with_a_start_is_not_regular_even_with_enough_passes(db):
    start = NOW - timedelta(hours=4, minutes=2)  # 08:00
    await passes(db, start, range(12, 240))  # started at 08:12: 48 passes in that hour
    async with db() as session:
        rates = await storage.rates(session, NOW)
    first = rates["hour"] - 4
    assert rates["evaluated"][first] == 480
    assert rates["regular"] == [first + 1, first + 2, first + 3]


async def test_an_hour_after_an_interruption_is_not_regular(db):
    start = NOW - timedelta(hours=4, minutes=2)
    await passes(db, start, range(0, 65))
    await passes(db, start, range(130, 240))  # 50 passes in the hour the service came back
    async with db() as session:
        rates = await storage.rates(session, NOW)
    assert rates["regular"] == [rates["hour"] - 1]


@POSTGRES
async def test_missing_statistics_are_unknown_and_never_zero(db):
    await seeded(db)
    async with db() as session:
        found = await storage.database(session)
    row = storage._table(
        namedtuple("r", "planned live dead heap indexes toast total inserted updated "
                   "updated_in_place deleted vacuumed")(-1, 0, None, 8192, 0, 0, 8192, 0, 0, 0, 0,
                                                       None)
    )  # fmt: skip
    assert row["rows"] is None and row["rows_basis"] == UNKNOWN
    assert forecast.per_row(row) is None
    assert found["schema_bytes"] == sum(v["total"] for v in found["tables"].values())


@POSTGRES
async def test_a_role_without_rights_costs_single_figures_only(db):
    async with db() as session:
        # A superuser steps down to a role that may read tables but not the server's log
        # directory; the ordinary user of the CI has no such right to begin with.
        if (await session.execute(text("SHOW is_superuser"))).scalar() == "on":
            await session.execute(text("SET LOCAL ROLE pg_read_all_data"))
        found = await storage.database(session)
    assert "wal_bytes" in found["refused"] and found["wal_bytes"] is None
    assert found["database_bytes"] > 0 and found["tables"]


# --- the commands --------------------------------------------------------------------------


@pytest.fixture
def commands(db: Any, monkeypatch: Any, tmp_path: Path) -> Any:
    """The commands on the test database, with every statement they send."""
    engine = db.kw["bind"]
    seen: list[str] = []
    real = storagectl.reading_engine

    def opened(url: str) -> Any:
        found = real(url).execution_options(**engine.get_execution_options())

        @event.listens_for(found.sync_engine, "before_cursor_execute")
        def _seen(_c: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
            seen.append(statement.strip())

        return found

    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(storagectl, "reading_engine", opened)
    monkeypatch.setattr(storagectl, "wallet_url", lambda _: url)
    monkeypatch.setattr(storagectl, "assert_wallet_database", ms._no_check)

    async def run(*args: str) -> int:
        return await cli.run(list(args), {})

    return run, seen


async def contents(db: Any) -> dict[str, Any]:
    async with db() as session:
        rows = {}
        for x in (*m.metadata.sorted_tables, *t.metadata.sorted_tables):
            found = await session.execute(select(x))
            rows[x.name] = sorted(json.dumps(list(r), default=str, sort_keys=True) for r in found)
        return rows


async def structure(db: Any) -> Any:
    async with db() as session:
        if session.get_bind().dialect.name == "sqlite":
            query = "SELECT name, sql FROM sqlite_master ORDER BY name"
            return [tuple(r) for r in await session.execute(text(query))]
        schema = storage.schema_of(session)
        query = (
            "SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns"
            " WHERE table_schema = :s ORDER BY 1, 2"
        )
        indexes = "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :s ORDER BY 1"
        return [
            [tuple(r) for r in await session.execute(text(q), {"s": schema})]
            for q in (query, indexes)
        ]


async def test_no_command_changes_anything_in_the_database(db, commands, tmp_path, capsys):
    run, seen = commands
    await seeded(db)
    before = await contents(db), await structure(db)
    file = str(tmp_path / "m.jsonl")
    for args in (
        ["storage"],
        ["storage", "--json"],
        ["storage-measure", "--file", file],
        ["storage-forecast", "--file", file],
        ["retention-simulate", "--file", file],
        ["retention-simulate", "--json", "--rows", "2"],
    ):
        assert await run(*args) == 0, capsys.readouterr()
    assert (await contents(db), await structure(db)) == before
    allowed = ("SELECT", "PRAGMA", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO", "SHOW", "BEGIN",
               "SET TRANSACTION READ ONLY")  # fmt: skip
    assert seen and [s for s in seen if not s.upper().startswith(allowed)] == []
    log = storage.read(Path(file), None, datetime.now(UTC))
    assert len(log.points) == 1 and log.simulation is not None and log.skipped == 0
    out = capsys.readouterr().out
    assert TOKEN not in out and TOKEN not in json.dumps(log.points + [log.simulation])


@POSTGRES
async def test_the_connection_itself_refuses_to_write(db):
    url = db.kw["bind"].url.render_as_string(hide_password=False)
    engine = storagectl.reading_engine(url)
    try:
        for statement in ("CREATE TABLE no (x int)", "DELETE FROM pg_class"):
            async with engine.connect() as connection:
                with pytest.raises(DBAPIError, match="read-only|permission"):
                    await connection.execute(text(statement))
        async with engine.connect() as connection:
            assert (await connection.execute(text("SHOW transaction_read_only"))).scalar() == "on"
            limit = (await connection.execute(text("SHOW statement_timeout"))).scalar()
            assert limit == "10s"
    finally:
        await engine.dispose()


async def test_an_analysis_that_is_interrupted_leaves_no_line(db, commands, tmp_path, monkeypatch):
    run, _ = commands
    file = tmp_path / "m.jsonl"

    async def broken(*_: Any) -> Any:
        raise OSError("gone")

    monkeypatch.setattr(storage, "rates", broken)
    assert await run("storage-measure", "--file", str(file)) == 5
    assert not file.exists()


async def test_a_locked_table_costs_the_forecast_and_not_the_sizes(
    db, commands, monkeypatch, capsys
):
    run, _ = commands

    async def locked(*_: Any) -> Any:
        raise DBAPIError("SELECT", {}, Exception("lock timeout"))

    monkeypatch.setattr(storage, "rates", locked)
    assert await run("storage", "--json") == 0
    found = json.loads(capsys.readouterr().out)
    assert found["database"]["refused"]["rates"] == "FAILED"
    assert found["database"]["database_bytes"] > 0
    assert found["forecast"]["basis"]["status"] == UNKNOWN


async def test_refusals_are_words_and_no_traceback(db, commands, capsys):
    run, _ = commands
    assert await run("storage-measure", "--file", str(MARKETS / "x.jsonl")) == 3
    assert await run("storage", "--free-gb", "1,2,3") == 3
    assert await run("storage", "--days", "many") == 3
    assert await run("retention-simulate", "--rows", "0") == 3
    assert "Traceback" not in capsys.readouterr().out


async def test_an_unmigrated_database_is_refused(tmp_path, monkeypatch, capsys):
    url = f"sqlite+aiosqlite:///{tmp_path / 'solana_wallet.db'}"
    engine = create_async_engine(
        url, execution_options={"schema_translate_map": {m.SCHEMA: None, t.SCHEMA: None}}
    )
    monkeypatch.setattr(storagectl, "wallet_url", lambda _: url)
    monkeypatch.setattr(storagectl, "reading_engine", lambda _: engine)
    assert await cli.run(["storage"], {}) == 3
    assert "MARKET_SCHEMA_NOT_CURRENT" in capsys.readouterr().out


def test_no_module_of_this_feature_can_write_or_delete():
    """Read from the source, so a later edit cannot slip in a way to do it."""
    words = re.compile(
        r"\b(DELETE\s+FROM|TRUNCATE|DROP\s+(TABLE|INDEX|SCHEMA)|ALTER\s+TABLE|INSERT\s+INTO|"
        r"UPDATE\s+\w+\s+SET|VACUUM\s+FULL|REINDEX|CREATE\s+(TABLE|INDEX))\b", re.IGNORECASE
    )  # fmt: skip
    calls = {"insert", "update", "delete", "drop", "drop_all", "create", "create_all", "begin",
             "commit", "unlink", "rmtree", "remove", "rename", "truncate"}  # fmt: skip
    for name in NEW_MODULES:
        source = (MARKETS / f"{name}.py").read_text()
        assert not words.search(source), name
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call):
                called = node.func
                found = getattr(called, "attr", None) or getattr(called, "id", None)
                assert found not in calls, (name, node.lineno, found)
    options = {
        option
        for command in storagectl.COMMANDS
        for action in cli.parser()._subparsers._group_actions[0].choices[command]._actions
        for option in action.option_strings
    }
    assert options == {
        "-h", "--help", "--json", "--file", "--disk-path", "--free-gb", "--days", "--rows",
        "--from-address",
    }  # fmt: skip


def test_nothing_in_operation_uses_the_prototype():
    for path in MARKETS.rglob("*.py"):
        if path.stem in NEW_MODULES:
            continue
        source = path.read_text()
        assert "compact" not in source and "retention." not in source, path
    assert len(persistence.MIGRATIONS) == 1
    assert not {x for x in m.metadata.tables if "compact" in x}


# --- the page's route ----------------------------------------------------------------------


async def test_the_route_shows_sizes_and_reads_only(db, monkeypatch, tmp_path):
    await seeded(db)
    app = create_app(db, wallet_sessions=db, clock=lambda: NOW)
    path = "/api/solana/market-intelligence/storage"
    before = await contents(db)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            body = (await client.get(path)).json()
            assert body["available"] and body["file"]["status"] == "NOT_CONFIGURED"
            assert body["simulation"] is None and body["forecast"]["days_left"]["days"] is None
            file = tmp_path / "m.jsonl"
            monkeypatch.setenv(storage.FILE_ENV, str(file))
            own = {"database": body["database"]["database"]}
            for hours, size in ((24, 400), (0, 500)):
                storage.append(file, point(hours, size=size, **own))
            body = (await client.get(path)).json()
            assert body["file"]["points"] == 2
            assert body["forecast"]["daily"] == {
                "status": MEASURED, "complete": True, "window": "24h", "total": 100 * MB,
                "schema": 0, "rest": 100 * MB,
            }  # fmt: skip
            assert str(tmp_path) not in json.dumps(body)
            assert (await client.request("DELETE", path)).status_code == 405
    assert await contents(db) == before


async def test_the_route_says_when_the_tables_are_missing(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}",
        execution_options={"schema_translate_map": {m.SCHEMA: None, t.SCHEMA: None}},
    )
    async with ms.async_sessionmaker(engine)() as session:
        assert (await views.ready(session))["available"] is False
        assert (await session.execute(select(func.count()).select_from(text("sqlite_master")))
                ).scalar() == 0  # fmt: skip
    await engine.dispose()
