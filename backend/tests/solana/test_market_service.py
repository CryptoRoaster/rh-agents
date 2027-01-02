"""The Market Intelligence as a process: recovery, revocation, STOP, port, commands. SYNTHETIC."""

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from src.markets.geckoterminal import solana_port
from src.markets.geckoterminal.errors import RateLimitError
from src.solana.markets import (
    cli,
    directory,
    measure,
    money,
    operate,
    runner,
    service,
    store,
    views,
)
from src.solana.markets import sql as m
from src.solana.wallets import sql as t
from tests.solana import market_support as ms
from tests.solana.market_support import NOW, POOL, TOKEN


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Any]:
    async with ms.database(tmp_path) as sessions:
        yield sessions


async def allow(db: Any, enabled: bool = True, part: str = "service", **values: Any) -> None:
    await operate.switch(
        db,
        part,
        enabled=enabled,
        operator="test",
        now=NOW,
        confirm=operate.DIGEST,
        terms_confirmed=True,
        **values,
    )


async def memory(db: Any) -> dict[str, Any]:
    async with db() as session:
        return dict(await store.get_state(session, service.KEY) or {})


def make(db: Any, stop: asyncio.Event, **values: Any) -> service.Service:
    base = {"clock": lambda: NOW, "interval": 0.01, "backoff": (0.01, 0.01)}
    return service.Service(db, stop=stop, **{**base, **values})


async def test_the_service_recovers_from_an_outage_and_says_so(db, monkeypatch):
    await allow(db)
    stop, calls, states = asyncio.Event(), 0, []
    real = runner.run

    async def flaky(*args: Any, **values: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        if calls == 4:
            stop.set()
        return await real(*args, **values)

    monkeypatch.setattr(runner, "run", flaky)
    found = make(db, stop)
    beat = found._beat

    async def noted(state: str, **more: Any) -> None:
        states.append((state, found.failures, found.last_error))
        await beat(state, **more)

    monkeypatch.setattr(found, "_beat", noted)
    assert await asyncio.wait_for(found.run(), 20) == "STOPPED"
    assert states[0] == ("RECOVERING", 1, "TRANSIENT:OperationalError")
    assert states[1][:2] == ("RECOVERING", 2) and states[2] == ("RUNNING", 0, None)
    assert (await memory(db))["state"] == "STOPPED"


async def test_a_revocation_ends_the_service_by_itself(db):
    await allow(db)
    stop = asyncio.Event()
    found = make(db, stop)

    async def revoke() -> None:
        while (await memory(db)).get("state") != "RUNNING":  # noqa: ASYNC110 - polls the DB
            await asyncio.sleep(0.01)
        await allow(db, enabled=False)

    ended, _ = await asyncio.wait_for(asyncio.gather(found.run(), revoke()), 20)
    assert ended == "NOT_ACTIVATED" and not stop.is_set()


async def test_a_stop_file_keeps_it_down(db, tmp_path):
    await allow(db)
    file = tmp_path / "STOP"
    file.touch()
    assert await make(db, asyncio.Event(), stop_file=file).run() == "STOPPED"
    async with db() as session:
        assert (await session.execute(m.runs.select())).first() is None


async def test_the_second_service_leaves_before_it_sends_or_evaluates_anything(db, monkeypatch):
    for part in operate.PARTS:
        await allow(db, part=part)
    seen: list[int] = []

    @contextlib.asynccontextmanager
    async def taken(_: Any, key: int = runner.LOCK_KEY) -> AsyncIterator[Any]:
        seen.append(key)
        raise runner.AlreadyRunning
        yield

    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("the second service worked")

    monkeypatch.setattr(runner, "single", taken)
    monkeypatch.setattr(runner, "run", never)
    monkeypatch.setattr(directory, "cycle", never)
    assert await make(db, asyncio.Event()).run() == "DUPLICATE"
    assert seen == [service.LOCK_KEY] != [runner.LOCK_KEY]
    assert await memory(db) == {}


async def test_an_operator_s_sync_only_delays_the_service(db, monkeypatch):
    await allow(db)
    stop, calls = asyncio.Event(), []

    async def busy_once(*_: Any, **__: Any) -> runner.Report:
        calls.append(1)
        if len(calls) == 1:
            raise runner.AlreadyRunning
        stop.set()
        return runner.Report()

    monkeypatch.setattr(runner, "run", busy_once)
    assert await asyncio.wait_for(make(db, stop).run(), 20) == "STOPPED"
    assert len(calls) == 2


async def test_a_service_that_loses_its_lock_takes_it_again_before_it_works(db, monkeypatch):
    await allow(db)
    stop, order = asyncio.Event(), []

    @contextlib.asynccontextmanager
    async def fragile(_: Any, key: int = runner.LOCK_KEY) -> AsyncIterator[Any]:
        order.append("lock")

        async def held() -> None:
            if order.count("lock") == 1 and "run" in order:
                raise OperationalError("SELECT 1", {}, Exception("gone"))

        yield held

    async def once(*_: Any, **__: Any) -> runner.Report:
        order.append("run")
        if order.count("run") == 2:
            stop.set()
        return runner.Report()

    monkeypatch.setattr(runner, "single", fragile)
    monkeypatch.setattr(runner, "run", once)
    assert await asyncio.wait_for(make(db, stop).run(), 20) == "STOPPED"
    assert order == ["lock", "run", "lock", "run"]


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs PostgreSQL locking")
async def test_two_services_and_two_callers_are_kept_apart_by_the_database(db):
    async with runner.single(db, service.LOCK_KEY) as held:
        await held()
        with pytest.raises(runner.AlreadyRunning):
            async with runner.single(db, service.LOCK_KEY):
                pass
        async with runner.single(db):  # a pass has its own lock
            pass
    await allow(db, part="directory", day_requests=12)
    granted = await asyncio.gather(*(operate.take_request(db, NOW) for _ in range(20)))
    assert sum(granted) == 12
    async with db() as session:
        assert await operate.requests_today(session, NOW) == 12


# --- what the dashboard says about the capture --------------------------------------------------


@pytest.mark.parametrize(
    ("beat", "discovery", "state"),
    [
        (None, {}, "UNKNOWN"),
        (600, {"state": "WATCHING"}, "NO_HEARTBEAT"),
        (10, None, "NOT_APPROVED"),
        (10, {"state": "WATCHING", "last_trade_at": 30}, "ACTIVE"),
        (10, {"state": "WATCHING", "last_trade_at": 1_200}, "SILENT"),
        (10, {"state": "WATCHING"}, "SILENT"),  # a running process alone is not "active"
        (10, {"state": "WAITING_FOR_BUDGET", "reason": "PACED"}, "BUDGET_PAUSE"),
        (10, {"state": "WAITING_FOR_BUDGET", "reason": "NO_APPROVAL"}, "NOT_APPROVED"),
        (10, {"state": "RECONNECTING", "reason": "DISCONNECTED:WsClosed"}, "RECOVERING"),
        (10, {"state": "RECONNECTING", "reason": "HANDSHAKE_503"}, "SOURCE_UNAVAILABLE"),
        (10, {"state": "IDLE", "reason": "NO_MARKET_READY"}, "NO_MARKET"),
    ],
)
def test_the_capture_state_is_named_from_evidence(beat, discovery, state):
    found = None if discovery is None else dict(discovery)
    if found and "last_trade_at" in found:
        found["last_trade_at"] = (NOW - timedelta(seconds=found["last_trade_at"])).isoformat()
    heartbeat = None if beat is None else NOW - timedelta(seconds=beat)
    assert views.capture_state(heartbeat=heartbeat, discovery=found, now=NOW) == state
    assert views.CAPTURE_STATES[state]


# --- the only port to a network ------------------------------------------------------------------


async def test_the_port_makes_one_attempt_and_only_the_documented_reads():
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(429 if len(seen) == 2 else 200, json={"data": []})

    async with solana_port.open_port(httpx.MockTransport(answer)) as port:
        assert await port.get("networks/solana/pools", {"page": 1}) == {"data": []}
        with pytest.raises(RateLimitError):  # one counted request is one attempt: no retry
            await port.get(f"networks/solana/pools/{POOL}/ohlcv/minute", {"limit": 5})
        for path in ("networks/eth/pools", "networks/solana/pools/x/ohlcv/minute", "../v3/x"):
            with pytest.raises(solana_port.PathRefused):
                await port.get(path, {})
    assert len(seen) == 2
    assert {r.url.host for r in seen} == {"api.geckoterminal.com"}
    assert all(r.method == "GET" and "authorization" not in r.headers for r in seen)
    assert "@" not in str(seen[0].headers.get("user-agent"))


# --- the operator's commands -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"usd": "abc"}, "UNREADABLE"),
        ({"usd": "0"}, "NOT_POSITIVE"),
        ({"usd": "NaN"}, "NOT_POSITIVE"),
        ({"at": "2026-12-29T12:00:00"}, "WITHOUT_ZONE"),
        ({"at": "2026-12-29T11:00:00Z"}, "NOT_CURRENT"),
        ({"at": "2026-12-29T12:30:00Z"}, "NOT_CURRENT"),
        ({"operator": " "}, "REQUIRED"),
    ],
)
def test_an_attested_price_needs_a_source_and_a_current_time(values, reason):
    base = {"usd": "200", "at": "2026-12-29T12:00:00Z", "source": "exchange", "operator": "test"}
    args = [x for k, v in {**base, **values}.items() for x in (f"--{k}", v)]
    with pytest.raises(cli.Refused, match=reason):
        cli.attested_price(cli.parser().parse_args(["price", *args]), NOW)
    good = [x for k, v in base.items() for x in (f"--{k}", v)]
    price = cli.attested_price(cli.parser().parse_args(["price", *good]), NOW)
    assert price.usd == Decimal(200) and price.source_key == "operator:test:exchange"


async def test_policy_and_rules_need_no_database(capsys):
    assert await cli.run(["policy"], {}) == 0
    assert json.loads(capsys.readouterr().out)["digest"] == operate.DIGEST
    assert await cli.run(["rules"], {}) == 0
    assert operate.document()["trade_release"] == "NOT_GRANTED"


# --- the observation comparison from recorded rows -----------------------------------------------


async def test_the_comparison_reports_what_was_measured_and_what_was_not(db):
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=2)))
    await runner.run(db, now=NOW)
    start = NOW - timedelta(hours=1)
    await ms.add(
        db, t.market_watches, ms.watch_row(TOKEN, start, start + timedelta(minutes=2), n=5)
    )
    found = await measure.report(db, None, now=NOW, runs=2)
    assert found["measured"] == {"status": "NOT_MEASURED"} and found["variants"] is None
    assert found["reason"] == "BYTES_PER_MESSAGE_NOT_MEASURED"
    assert found["inputs"]["pool_bytes_per_hour"] is None
    plan = {item["key"]: item for item in found["scenarios"]}
    assert plan["A"]["credits_per_month"] == plan["B"]["credits_per_month"] == 0
    assert plan["B"]["markets"] == 63 and plan["B"]["requests_per_day"] == 2_000
    # Nothing was read by account here: the paid plans promise no market hours.
    assert plan["C"]["market_hours_per_day"] is None and plan["C"]["credits_proven"] is None
    assert plan["D"]["credits_per_month"] == 150_000
    items = [
        {"start": start, "end": start + timedelta(seconds=s), "outcome": o, "reserved": 41}
        for s, o in ((900, "SESSION_BYTES"), (121, "IDLE"))
    ]
    actual = measure.actual(items, 3_600.0)
    assert actual["idle_share"] == 0.5 and actual["credits_reserved_idle"] == 41
    assert actual["credits_per_market_hour"] == 82.0


async def test_the_measurement_reads_nothing_written_after_its_end(db):
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=2)))
    await runner.run(db, now=NOW)
    start = NOW - timedelta(hours=3)
    for n in range(2):  # the second watch and the second hour of the pool end an hour later
        begun = start + timedelta(hours=n)
        ended = begun + timedelta(hours=1)
        await ms.add(db, t.market_watches, ms.watch_row(TOKEN, begun, ended, n=5))
        row = {
            "watch_key": f"{n:064d}", "chain": "solana", "mint": TOKEN, "venue": "PUMP_AMM",
            "stage": "ACTIVE", "source_key": "stream:x", "subscribed_at": begun,
            "ended_at": ended, "end_reason": "QUIET", "messages": 1, "bytes": 1_000 * 10**n,
            "states": 1, "recorded_at": ended, "is_fixture": False,
        }  # fmt: skip
        names = set(t.state_watches.c.keys())
        await ms.add(db, t.state_watches, {k: v for k, v in row.items() if k in names})
    async with db() as session:
        early = await measure.measured(session, [], start + timedelta(hours=1))
        whole = await measure.measured(session, [])
    assert early.pool_bytes_per_hour == 1_000 and whole.pool_bytes_per_hour == 5_500
    assert (len(early.draws["all"]), len(whole.draws["all"])) == (1, 2)


@pytest.mark.parametrize("launch", [None, "before", "after"])
async def test_the_age_of_a_market_is_the_one_known_at_the_end(db, launch):
    """The register fills a start in whenever it learns of one, and keeps no moment for it."""
    start, end = NOW - timedelta(hours=3), NOW - timedelta(hours=1)
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=start, source="TRADES"))
    if launch:
        changed = end + timedelta(minutes=5 if launch == "after" else -5)
        await ms.add(
            db,
            t.launches,
            {
                "id": uuid4(), "chain": "solana", "mint": TOKEN, "launched_at": start,
                "launched_at_basis": "BLOCK_TIME", "first_known_at": start,
                "updated_at": changed, "is_fixture": False, "launch_mode": "STANDARD",
                "mode_basis": "x", "price_quality": "x", "liquidity_quality": "x",
                "creator_status": "UNKNOWN", "authority_status": "NOT_READ",
            },
        )  # fmt: skip
    await runner.run(db, now=NOW)
    await ms.add(
        db, t.market_watches, ms.watch_row(TOKEN, start, start + timedelta(minutes=1), n=5)
    )
    async with db() as session:
        then = await measure.measured(session, [], end)
        now = await measure.measured(session, [])
    assert len(then.draws["all"]) == 1
    assert len(then.draws["fresh"]) == (launch == "before")
    assert len(now.draws["fresh"]) == (launch is not None)


async def test_the_word_of_the_feed_is_the_start_until_one_is_proven(db):
    start = NOW - timedelta(hours=3)
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=start))
    await runner.run(db, now=NOW)
    await ms.add(
        db, t.market_watches, ms.watch_row(TOKEN, start, start + timedelta(minutes=1), n=5)
    )
    async with db() as session:
        found = await measure.measured(session, [], NOW)
    assert len(found.draws["fresh"]) == 1


async def test_what_was_drawn_does_not_hang_on_where_the_rows_lie(db):
    """A database keeps no order of its own: an update moves a row to another place."""
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=2)))
    await runner.run(db, now=NOW)
    for n in (3, 1, 2):
        begun = NOW - timedelta(hours=n)
        row = ms.watch_row(TOKEN, begun, begun + timedelta(minutes=n), n=5)
        await ms.add(db, t.market_watches, {**row, "watch_key": f"{n:064d}"})
    async with db() as session:
        found = await measure.measured(session, [])
    assert [d.seconds for d in found.draws["all"]] == [60.0, 120.0, 180.0]


def test_a_later_price_is_never_used_for_an_earlier_moment():
    early = money.Price(money.USDC_MINT, Decimal(1), NOW, NOW, "a")
    late = money.Price(
        money.USDC_MINT, Decimal(2), NOW + timedelta(minutes=1), NOW + timedelta(minutes=1), "b"
    )
    prices = money.Prices([late, early])
    assert prices.convert(10**6, money.USDC_MINT, NOW).usd == 1
    assert prices.convert(10**6, money.USDC_MINT, NOW - timedelta(seconds=1)).usd is None
