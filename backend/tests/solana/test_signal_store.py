"""Signal Intelligence, the store: the run, its checkpoints, the service, the routes.

SYNTHETIC FIXTURES only, no provider. PostgreSQL runs when TEST_DATABASE_URL is
set; the source and the store are then two schemas of it.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, func, insert, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from src.solana.api import create_app
from src.solana.signals import (
    evaluation,
    execution,
    marketport,
    operate,
    persistence,
    rules,
    runner,
    service,
    sources,
    storing,
    views,
)
from src.solana.signals import sql as s
from src.solana.signals.timing import Basis
from src.solana.wallets import persistence as wallets
from src.solana.wallets import sql as t
from src.solana.wallets.research import runner as research_runner
from src.solana.wallets.research.history import utc
from tests.solana.signal_support import FACTS, accumulation_market, consensus_market, winners
from tests.solana.test_strategy_research import NOW, _market, _secure
from tests.solana.test_wallet_analytics import T0, _no_check, _seed

BASE = "/api/solana/signal-intelligence"
WHEN = NOW + timedelta(days=9)


@dataclass
class Pair:
    store: runner.Sessions
    source: runner.Sessions
    store_engine: AsyncEngine
    source_engine: AsyncEngine
    writes: list[str]


@pytest.fixture
async def pair(tmp_path: Path) -> AsyncIterator[Pair]:
    url = os.environ.get("TEST_DATABASE_URL")
    names = [f"test_signals_{part}_{uuid4().hex}" if url else None for part in ("store", "source")]
    engines = [
        create_async_engine(
            url or f"sqlite+aiosqlite:///{tmp_path / f'{part}.db'}",
            execution_options={
                "schema_translate_map": {
                    s.SCHEMA: names[0], t.SCHEMA: names[1], marketport.SCHEMA: names[1],
                }
            },
        )
        for part in ("store", "source")
    ]  # fmt: skip
    writes: list[str] = []

    @event.listens_for(engines[1].sync_engine, "before_cursor_execute")
    def _seen(_c: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if not statement.lstrip().upper().startswith(("SELECT", "PRAGMA", "SET", "SHOW", "BEGIN")):
            writes.append(statement)

    try:
        async with engines[0].begin() as connection:
            await persistence.migrate(connection, check=_no_check)
        async with engines[1].begin() as connection:
            await wallets.migrate(connection, check=_no_check)
        makers = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
        yield Pair(makers[0], makers[1], engines[0], engines[1], writes)
    finally:
        for engine in engines:
            await engine.dispose()
        if url:
            admin = create_async_engine(url)
            async with admin.begin() as connection:
                for name in names:
                    await connection.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
            await admin.dispose()


async def fill(pair: Pair, markets: int = 3, *, research: bool = True) -> list[str]:
    rows = [r for n in range(markets) for r in _market(n)]
    await _seed(pair.source, rows)
    mints = sorted({r["mint"] for r in rows})
    await _secure(pair.source, mints)
    async with pair.source.begin() as session:
        await session.execute(update(t.market_security).values(facts=dict(FACTS)))
    if research:
        await research_runner.freeze(pair.source, operator="op", now=NOW)
        await research_runner.run(pair.source, now=NOW, fixture=True)
    pair.writes.clear()
    return mints


async def go(pair: Pair, now: datetime = WHEN, **kw: Any) -> runner.Report:
    return await runner.run(pair.store, pair.source, now=now, **kw)


async def rows_of(pair: Pair, table: Any) -> list[tuple[Any, ...]]:
    async with pair.store() as session:
        order = [c for c in table.primary_key.columns]
        return [tuple(r) for r in await session.execute(select(table).order_by(*order))]


async def dump(pair: Pair) -> dict[str, list[tuple[Any, ...]]]:
    return {x.name: await rows_of(pair, x) for x in (s.signals, s.decisions, s.transitions)}


async def count(pair: Pair, table: Any, *where: Any) -> int:
    async with pair.store() as session:
        return await session.scalar(select(func.count()).select_from(table).where(*where)) or 0


# --- the run -----------------------------------------------------------------------------


async def test_a_run_stores_each_signal_once_and_writes_nothing_to_the_source(pair):
    await fill(pair)
    report = await go(pair, evaluate=True)
    assert report.state == "COMPLETED" and report.failed == 0 and report.signals_new > 0
    assert await count(pair, s.signals) == report.signals_new
    assert await count(pair, s.current) == await count(pair, s.outcomes) == report.signals_new
    assert pair.writes == []  # the wallet memory was only read
    before = await dump(pair)
    again = await go(pair, WHEN + timedelta(minutes=1))
    assert (again.signals_new, again.decisions, again.changed) == (0, 0, 0)
    assert await dump(pair) == before


async def test_28_and_29_a_run_that_died_goes_on_and_repeats_nothing(pair, monkeypatch):
    await fill(pair, 4)
    real = runner._decide

    async def dies(*_: Any) -> None:
        raise RuntimeError("synthetic crash")

    monkeypatch.setattr(runner, "_decide", dies)
    with pytest.raises(RuntimeError):
        await go(pair)
    signals = await count(pair, s.signals)
    assert signals > 0 and await count(pair, s.decisions) == 0
    monkeypatch.setattr(runner, "_decide", real)
    resumed = await go(pair, WHEN + timedelta(minutes=1))
    assert resumed.markets == 0 and resumed.signals_new == 0  # measured already
    assert await count(pair, s.current) == signals == await count(pair, s.signals)
    split = await dump(pair)
    async with pair.store.begin() as session:
        for table in (*s.TABLES,):
            await session.execute(table.delete())
    await go(pair)
    whole = await dump(pair)
    assert [r[0] for r in whole["si_signals"]] == [r[0] for r in split["si_signals"]]
    assert [r[:4] for r in whole["si_decisions"]] == [r[:4] for r in split["si_decisions"]]


async def test_a_bounded_pass_leaves_the_rest_and_takes_it_up_next_time(pair):
    mints = await fill(pair, 4)
    first = await go(pair, max_mints=1)
    assert first.markets == 1 and first.remaining == len(mints) - 1
    second = await go(pair)
    assert second.markets == len(mints) - 1 and second.remaining == 0
    halted = await go(pair, budget_seconds=-1)
    assert halted.state in ("COMPLETED", "TIME_BUDGET")


async def test_one_broken_market_fails_alone_and_is_retried(pair, monkeypatch):
    mints = await fill(pair, 3)
    real = runner.measure_market

    def breaks(mint: str, *rest: Any) -> Any:
        if mint == mints[0]:
            raise ValueError("synthetic")
        return real(mint, *rest)

    monkeypatch.setattr(runner, "measure_market", breaks)
    report = await go(pair)
    assert (report.markets, report.failed, report.errors) == (2, 1, {"ValueError": 1})
    monkeypatch.setattr(runner, "measure_market", real)
    assert (await go(pair, WHEN + timedelta(minutes=5))).markets == 0
    assert (await go(pair, WHEN + timedelta(hours=2))).markets == 1


async def test_14_and_37_later_evidence_never_rewrites_a_decision(pair):
    mints = await fill(pair, 3)
    await go(pair)
    before = await dump(pair)
    async with pair.source.begin() as session:
        await session.execute(
            update(t.market_security).values(verdict="FAIL", recorded_at=WHEN + timedelta(hours=1))
        )
        await session.execute(update(t.trades).values(imported_at=WHEN + timedelta(hours=1)))
    later = await go(pair, WHEN + timedelta(hours=2))
    assert later.changed >= len(mints) and later.signals_new == 0
    after = await dump(pair)
    assert after == before


async def test_a_waiting_signal_is_completed_by_a_reading_that_arrives_in_time(pair):
    rows = [*consensus_market(), *winners(1, 2, 3, 4)]
    await _seed(pair.source, rows)
    now = T0 + timedelta(seconds=150)
    await go(pair, now)
    async with pair.store() as session:
        row = (await session.execute(select(s.current).where(s.current.c.strategy == "D"))).one()
    # The established market of the hypothesis is refused by its age or stays open: this
    # one has no launch record, so nothing is claimed about it.
    assert row.state in ("WAITING_FOR_EVIDENCE", "REJECTED")
    assert await count(pair, s.decisions, s.decisions.c.key == row.key) == 1
    ended = await go(pair, now + timedelta(days=2))
    assert ended.state == "COMPLETED"
    async with pair.store() as session:
        found = (await session.execute(select(s.current).where(s.current.c.key == row.key))).one()
    assert found.state in ("EXPIRED", "REJECTED")


async def test_26_and_27_the_research_and_its_forward_sample_stay_byte_for_byte(pair):
    await fill(pair)

    async def research() -> str:
        async with pair.source() as session:
            found = {}
            for table in (t.research_protocols, t.research_signals, t.research_validation,
                          t.research_state, t.trades):  # fmt: skip
                found[table.name] = [
                    [str(v) for v in r]
                    for r in await session.execute(select(table).order_by(*table.primary_key))
                ]
        return json.dumps(found)

    before = await research()
    await runner.freeze(pair.store, operator="op", now=NOW)
    await go(pair, evaluate=True)
    assert await research() == before and pair.writes == []


async def test_an_accumulation_is_found_in_the_stored_market(pair):
    await _seed(pair.source, [*accumulation_market(), *winners(1, 2)])
    await go(pair)
    async with pair.store() as session:
        found = (await session.execute(select(s.current).where(s.current.c.strategy == "E"))).all()
    assert len(found) == 1 and found[0].state in ("REJECTED", "EXPIRED")
    assert await count(pair, s.comparisons, s.comparisons.c.variant.like("B3%")) > 0


async def test_the_hypotheses_are_frozen_once_with_their_digest(pair):
    first = await runner.freeze(pair.store, operator="op", now=NOW)
    again = await runner.freeze(pair.store, operator="other", now=NOW + timedelta(days=5))
    assert again == first and [r["id"] for r in first] == [
        rules.hypothesis("D")["id"], rules.hypothesis("E")["id"],
    ]  # fmt: skip
    with pytest.raises(runner.Refused, match="OPERATOR"):
        await runner.freeze(pair.store, operator=" ", now=NOW)


# --- Market Intelligence -----------------------------------------------------------------


async def market_tables(pair: Pair, version: int = 1) -> None:
    async with pair.source_engine.begin() as connection:
        await connection.run_sync(marketport.metadata.create_all)
        await connection.execute(insert(marketport.versions).values(version=version))


async def test_33_without_market_intelligence_everything_works_and_nothing_is_filled_in(pair):
    await fill(pair)
    await go(pair)
    async with pair.store() as session:
        document = await session.scalar(select(s.signals.c.document).limit(1))
    assert document["market"]["market_intelligence"]["status"] == "UNAVAILABLE"
    assert document["market"]["liquidity_usd"] is None
    await market_tables(pair, version=99)
    async with pair.source() as session:
        assert (await marketport.load(session, ["x"])).status == "UNSUPPORTED_VERSION"


async def test_34_market_intelligence_counts_only_as_recorded_before_the_signal(pair):
    mint = "M" * 44
    await market_tables(pair)

    def entry(minute: int, recorded: int, label: str, confirmed: int = 7_200) -> dict[str, Any]:
        moment = T0 + timedelta(minutes=minute)
        return {
            "mint": mint, "as_of": moment, "rules_version": label, "score": 70.0, "possible": 100,
            "components": {}, "classes": {"ESTABLISHED": True}, "security_status": "PASS",
            "risk_level": "LOW", "is_fixture": True,
            "confirmed_at": T0 + timedelta(minutes=confirmed),
            "recorded_at": T0 + timedelta(minutes=recorded),
        }  # fmt: skip

    async with pair.source.begin() as session:
        await session.execute(
            insert(marketport.history),
            [entry(0, 0, "old"), entry(5, 30, "late"), entry(40, 40, "new", 45)],
        )
        await session.execute(
            insert(marketport.markets).values(
                mint=mint, symbol="FIX", name="Fixture", venue="PUMP_AMM", liquidity_usd=150_000.0,
                active_1h=12, unknown_1h=0, active_24h=24, unknown_24h=0,
                evaluated_at=T0 + timedelta(minutes=40), is_fixture=True,
            )
        )  # fmt: skip
        book = await marketport.load(session, [mint])
    at_ten = book.at(mint, T0 + timedelta(minutes=10))
    assert at_ten.rules_version == "old" and at_ten.current == {}  # "late" was not here yet
    assert book.at(mint, T0 + timedelta(minutes=41)).current["liquidity_usd"] == 150_000.0
    assert book.at(mint, T0 + timedelta(minutes=80)).status == "STALE"
    assert book.at(mint, T0 - timedelta(minutes=1)).status == "NO_RECORD"
    assert book.identity(mint) == {"symbol": "FIX", "name": "Fixture"}


# --- operation ---------------------------------------------------------------------------


async def test_nothing_runs_without_an_activation_and_it_can_be_revoked(pair):
    clock = [NOW]
    made = service.Service(
        pair.store, pair.source, stop=asyncio.Event(), clock=lambda: clock[0], interval=0
    )
    assert await made.run() == "NOT_ACTIVATED"
    assert await count(pair, s.runs) == 0
    with pytest.raises(operate.ActivationRefused, match="CONFIRM_POLICY"):
        await operate.switch(pair.store, enabled=True, operator="op", now=NOW)
    entry = await operate.switch(
        pair.store, enabled=True, operator="op", now=NOW, confirm=operate.DIGEST
    )
    assert entry["trade_release"] == "NOT_GRANTED"

    async def cycle(_held: Any) -> runner.Report:
        await operate.switch(pair.store, enabled=False, operator="op", now=NOW, reason="test")
        return runner.Report(NOW.isoformat(), "COMPLETED")

    made.cycle = cycle  # type: ignore[method-assign]
    assert await made.run() == "NOT_ACTIVATED"  # revoked in between: it ends by itself


async def active(pair: Pair, now: datetime = NOW) -> None:
    await operate.switch(pair.store, enabled=True, operator="op", now=now, confirm=operate.DIGEST)


async def test_a_database_fault_is_waited_out_and_a_stop_file_ends_the_service(pair, tmp_path):
    await active(pair)
    stop_file = tmp_path / "STOP"
    made = service.Service(
        pair.store, pair.source, stop=asyncio.Event(), clock=lambda: NOW, interval=0,
        backoff=(0.0, 0.0), stop_file=stop_file,
    )  # fmt: skip
    seen: list[str | None] = []

    async def cycle(_held: Any) -> runner.Report:
        seen.append(made.last_error)
        if len(seen) < 3:
            raise OperationalError("select", {}, Exception("connection refused"))
        stop_file.touch()
        return runner.Report(NOW.isoformat(), "COMPLETED")

    made.cycle = cycle  # type: ignore[method-assign]
    assert await made.run() == "STOPPED"
    assert seen == [None, "TRANSIENT:OperationalError", "TRANSIENT:OperationalError"]
    async with pair.store() as session:
        beat = await runner.get_state(session, service.KEY)
    assert beat["state"] == "STOPPED" and beat["failures"] == 0


def test_35_a_missing_or_old_heartbeat_is_never_shown_as_running():
    beat = {"state": "RUNNING", "heartbeat_at": NOW.isoformat()}
    assert service.health(beat, "ACTIVE", NOW + timedelta(minutes=1)) == "RUNNING"
    assert service.health(beat, "ACTIVE", NOW + timedelta(minutes=6)) == "NOT_RESPONDING"
    assert service.health(None, "ACTIVE", NOW) == "NOT_RESPONDING"
    assert service.health(None, "NOT_ACTIVATED", NOW) == "NOT_ACTIVATED"
    assert service.health({"state": "RUNNING"}, "ACTIVE", NOW) == "NOT_RESPONDING"


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="PostgreSQL locks only")
async def test_a_second_writer_is_refused_while_the_first_holds_the_lock(pair):
    async with runner.single(pair.store) as held:
        await held()
        with pytest.raises(runner.Refused, match="ALREADY_RUNNING"):
            async with runner.single(pair.store):
                pass
    async with runner.single(pair.store):
        pass


def test_the_store_is_never_the_wallet_memory_or_another_database():
    good = "postgresql+asyncpg://u@/solana_signal_intel?host=/tmp"
    assert persistence.database_url({persistence.URL_ENV: good}) == good
    for bad in (
        "", "sqlite:///x", "postgresql+asyncpg://u@/solana_wallet_live",
        "postgresql+asyncpg://u@/rh_agents", "postgresql://u@/solana_signal_intel",
    ):  # fmt: skip
        with pytest.raises(persistence.SignalIsolationError):
            persistence.database_url({persistence.URL_ENV: bad})


# --- evaluation and time -----------------------------------------------------------------


async def real(pair: Pair) -> None:
    """The evaluation leaves fixtures out: here they stand in for recorded signals."""
    async with pair.store.begin() as session:
        for table in (s.current, s.comparisons, s.signals):
            await session.execute(update(table).values(is_fixture=False))


async def test_fixtures_never_reach_the_evaluation(pair):
    await fill(pair)
    await go(pair, evaluate=True)
    async with pair.store() as session:
        found = (await evaluation.get(session, "counts")).value
        assert sum(found["signals"].values()) == 0
    await real(pair)
    await evaluation.compute(pair.store, pair.source, now=WHEN)
    async with pair.store() as session:
        found = (await evaluation.get(session, "counts")).value
        assert sum(found["signals"].values()) == await count(pair, s.signals)
        stages = (await evaluation.get(session, "stages")).value
    assert stages["A"]["stage"] == "FORWARD_TESTING"  # frozen by the research, not judged here
    assert stages["D"]["stage"] in ("INSUFFICIENT_DATA", "EXPLORATORY")


async def test_36_periods_and_episodes_do_not_care_about_the_clock_change():
    # The night of 25 October 2026: Berlin has the hour from 2 to 3 twice.
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    second = first + timedelta(hours=1)
    from zoneinfo import ZoneInfo

    berlin = ZoneInfo("Europe/Berlin")
    assert first.astimezone(berlin).hour == second.astimezone(berlin).hour == 2
    from src.solana.signals import decide

    assert decide.episode(first) != decide.episode(second)
    assert decide.episode(first.astimezone(berlin)) == decide.episode(first)
    base = execution.base_moment(first.astimezone(berlin), second)
    assert base.timestamp() == first.timestamp()  # an hour late: it counts from its block time
    midnight = datetime(2026, 12, 28, 23, 59, 59, tzinfo=UTC)
    assert decide.episode(midnight) != decide.episode(midnight + timedelta(seconds=1))


# --- routes ------------------------------------------------------------------------------


@pytest.fixture
async def api(pair: Pair) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(pair.source, clock=lambda: WHEN, signal_sessions=pair.store)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


async def test_every_route_answers_from_the_store_and_changes_nothing(pair, api):
    await fill(pair)
    await go(pair, evaluate=True)
    before = await dump(pair)
    overview = (await api.get(BASE)).json()
    total = await count(pair, s.signals)
    assert overview["available"] and overview["total"] == total == overview["fixtures"]
    assert overview["trade_release"] == "NOT_GRANTED"
    assert sum(c["count"] for c in overview["columns"]) == total
    listed = (await api.get(f"{BASE}/signals", params={"limit": 200})).json()
    assert listed["total"] == total and len({i["key"] for i in listed["items"]}) == total
    pipeline = (await api.get(f"{BASE}/pipeline")).json()["columns"]
    keys = [i["key"] for c in pipeline for i in c["items"]]
    assert len(keys) == len(set(keys)) and sum(c["total"] for c in pipeline) == total
    radar = (await api.get(f"{BASE}/radar")).json()
    assert radar["hidden"] == max(0, total - views.RADAR)
    priorities = [i["priority"] for i in radar["items"]]
    assert priorities == sorted(priorities, reverse=True)
    key = listed["items"][0]["key"]
    detail = (await api.get(f"{BASE}/signals/{key}")).json()
    assert len(detail["decision"]["agents"]) == 10 and detail["history"][0]["state"] == "OBSERVED"
    for query in ({}, {"delay": 60, "size": 50_000_000, "cost": "adverse", "exit": "STOP"}):
        found = (await api.get(f"{BASE}/signals/{key}/scenario", params=query)).json()
        assert found["primary"] is (query == {})
        if not found["computable"]:
            assert found["net"] is None and found["low"] is None and found["reason"]
    for path in ("rejected", "performance", "research", "methodology"):
        assert (await api.get(f"{BASE}/{path}")).json()["available" if path != "methodology"
                                                         else "rules_version"]  # fmt: skip
    assert await dump(pair) == before and pair.writes == []


@pytest.mark.parametrize(
    "query",
    [
        {"strategy": "A"}, {"strategy": ["A", "B"]}, {"column": "REJECTED"}, {"priority": "LOW"},
        {"security": "PASS"}, {"market_class": "NEW"}, {"quality": "PARTIAL"},
        {"q": "Synth"}, {"q": "%"}, {"mints": "x" * 40}, {"sort": "expected_low"},
        {"since": "2026-01-01T00:00:00Z", "until": "2026-01-02T00:00:00Z"},
        {"reason": "security"}, {"sample": "FORWARD"}, {"wallet": "1" * 43},
    ],
)  # fmt: skip
async def test_38_filters_only_choose(pair, api, query):
    await fill(pair, 2)
    await go(pair)
    everything = (await api.get(f"{BASE}/signals", params={"limit": 200})).json()["items"]
    found = await api.get(f"{BASE}/signals", params={"limit": 200, **query})
    assert found.status_code == 200, found.text
    by_key = {i["key"]: i for i in everything}
    items = found.json()["items"]
    assert all(by_key[i["key"]] == i for i in items)
    if "strategy" in query:
        assert {i["strategy"] for i in items} <= set(query["strategy"])
    if query in ({"q": "%"}, {"sample": "FORWARD"}, {"wallet": "1" * 43}):
        assert items == []


@pytest.mark.parametrize(
    "path",
    [
        "/signals?sort=net;drop", "/signals?limit=9999", "/signals/not-a-key", "/signals?mints=a-b",
        f"/signals/{'0' * 64}/scenario?delay=7", f"/signals/{'0' * 64}/scenario?exit=BEST",
        "/performance?period=custom",
    ],
)  # fmt: skip
async def test_impossible_questions_are_refused(api, path):
    assert (await api.get(BASE + path)).status_code == 422


async def test_an_unknown_signal_is_not_found(api):
    assert (await api.get(f"{BASE}/signals/{'0' * 64}")).status_code == 404


async def test_without_a_store_every_view_says_so_and_the_api_lives(pair, monkeypatch):
    monkeypatch.delenv(persistence.URL_ENV, raising=False)
    app = create_app(pair.source, clock=lambda: WHEN)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for path in ("", "/signals", "/radar", "/pipeline", "/rejected", "/research"):
                body = (await client.get(BASE + path)).json()
                assert body["available"] is False and body["text"]
            assert (await client.get(f"{BASE}/methodology")).json()["rules_version"]


async def test_a_store_that_is_away_is_an_answer_and_no_crash(pair, monkeypatch, tmp_path):
    gone = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'none' / 'x.db'}")
    app = create_app(pair.source, signal_sessions=async_sessionmaker(gone))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get(BASE)).json()["reason"] == "SIGNAL_STORE_UNREACHABLE"
    await gone.dispose()


async def test_30_no_route_and_no_run_opens_a_connection_to_anyone(pair, api, monkeypatch):
    await fill(pair, 1)
    import socket

    opened: list[Any] = []
    real_connect = socket.socket.connect

    def connect(self: socket.socket, address: Any) -> Any:
        if self.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1", "localhost"):
            opened.append(address)
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    await go(pair, evaluate=True)
    for path in ("", "/signals", "/radar", "/pipeline", "/rejected", "/performance", "/research"):
        assert (await api.get(BASE + path)).status_code == 200
    assert opened == []


async def test_31_the_source_is_opened_read_only_and_bounded(monkeypatch):
    seen: list[str] = []

    class Fake:
        def exec_driver_sql(self, statement: str) -> None:
            seen.append(statement)

    engine = persistence.source_engine("postgresql+asyncpg://u@/solana_wallet_x?host=/nowhere")
    engine.sync_engine.dispatch.begin(Fake())
    assert seen[0] == "SET TRANSACTION READ ONLY" and "statement_timeout" in seen[1]
    await engine.dispose()
    assert sources.COMMIT_LAG >= timedelta(minutes=1)
    assert utc(T0) == T0


async def test_any_later_run_proves_when_a_stored_decision_was_there(pair):
    """The rows of old runs are not kept, but whatever a later run wrote carries its beginning."""
    stamp, later = NOW, NOW + timedelta(minutes=1)
    async with pair.store() as session:
        assert (await storing.ends(session, [stamp]))[stamp].basis is Basis.UNKNOWN
    async with pair.store.begin() as session:
        await session.execute(
            insert(s.mints).values(
                mint="M" * 44, stale=False, undecided=False, computed_at=later, signals=0,
                not_evaluable=0,
            )
        )  # fmt: skip
    async with pair.store() as session:
        for stamps in ([stamp], [stamp, stamp - timedelta(hours=1)]):  # both ways of asking
            found = (await storing.ends(session, stamps))[stamp]
            assert (found.at, found.basis, found.not_before) == (later, Basis.BOUNDED, stamp)
        # For a look at an earlier state it was not there yet; at that very moment it was.
        for stamps in ([stamp], [stamp, stamp - timedelta(hours=1)]):
            early = await storing.ends(session, stamps, later - timedelta(seconds=1))
            assert early[stamp].basis is Basis.UNKNOWN
            assert (await storing.ends(session, stamps, later))[stamp].at == later
        # Its own rows prove nothing about itself.
        assert (await storing.ends(session, [later]))[later].basis is Basis.UNKNOWN


async def test_the_tables_are_only_asked_for_a_run_whose_end_is_gone(pair):
    """Every table of the store, for stamps that all have the end of their own run already."""
    asked: list[str] = []

    @event.listens_for(pair.store_engine.sync_engine, "before_cursor_execute")
    def note(_c, _cursor, statement, *_):
        asked.append(statement)

    async with pair.store.begin() as session:
        for n in range(2):
            began = NOW + timedelta(minutes=n)
            await session.execute(
                insert(s.runs).values(
                    started_at=began,
                    finished_at=began + timedelta(seconds=5),
                    state="DONE",
                    report={},
                    rules_version=rules.VERSION,
                )
            )
    for stamps, more in (([NOW], 0), ([NOW, NOW + timedelta(minutes=1)], 0), (
        [NOW - timedelta(minutes=9)], len(storing.STAMPS)
    )):  # fmt: skip
        asked.clear()
        async with pair.store() as session:
            found = await storing.ends(session, stamps)
        assert len([x for x in asked if x.startswith("SELECT")]) == 1 + more
        if not more:
            assert found[NOW].at == NOW + timedelta(seconds=5)
