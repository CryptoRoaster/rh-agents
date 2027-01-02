"""The intelligence hub: one read-only answer over the stores that exist anyway.

SYNTHETIC FIXTURES only, no provider. PostgreSQL runs when TEST_DATABASE_URL is set;
the source and the signal store are then two schemas of it. The hub leaves fixtures
out of every figure, so the rows seeded here drop that mark; nothing else reads them.
"""
# ruff: noqa: F811 (`pair` is a fixture of another module)

from __future__ import annotations

import inspect
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from asyncpg.exceptions import (
    ConnectionDoesNotExistError,
    InvalidAuthorizationSpecificationError,
    InvalidCatalogNameError,
)
from sqlalchemy import delete, event, insert, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.api import create_app
from src.solana.hub import efficiency, flow, forward, links, operations, overview, parts, quality
from src.solana.hub.api import BASE
from src.solana.hub.parts import spread
from src.solana.markets import persistence as market_store
from src.solana.markets import sql as m
from src.solana.signals import evaluation, gates, operate, rules, runner
from src.solana.signals import sql as s
from src.solana.wallets import sql as t
from src.solana.wallets.exits import runner as exit_runner
from src.solana.wallets.monitor import checks
from src.solana.wallets.research import rules as research
from tests.solana.test_signal_store import (  # noqa: F401 (pair is a fixture)
    WHEN,
    Pair,
    fill,
    go,
    pair,
)
from tests.solana.test_wallet_analytics import _no_check

HOUR = timedelta(hours=1)
STREAM = "stream:synthetic"


@asynccontextmanager
async def client(
    pair: Pair | None, *, now: datetime = WHEN, store: bool = True, source: bool = True
) -> AsyncIterator[httpx.AsyncClient]:
    engine = create_async_engine("sqlite+aiosqlite://")  # the discovery database is not asked
    app = create_app(
        async_sessionmaker(engine), clock=lambda: now,
        signal_sessions=pair.store if pair and store else None,
        wallet_sessions=pair.source if pair and source else None,
    )  # fmt: skip
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http
    await engine.dispose()


async def get(http: httpx.AsyncClient, path: str = "", status: int = 200) -> Any:
    answer = await http.get(BASE + path)
    assert answer.status_code == status, answer.text
    return answer.json()


async def real(pair: Pair) -> None:
    """The seeded rows without their fixture mark."""
    for sessions, tables in (
        (pair.source, t.metadata.sorted_tables),
        (pair.store, s.metadata.sorted_tables),
    ):
        async with sessions.begin() as session:
            for table in tables:
                if "is_fixture" in table.c:
                    await session.execute(update(table).values(is_fixture=False))


async def filled(pair: Pair) -> list[str]:
    async with pair.source_engine.begin() as connection:
        await market_store.migrate(connection, check=_no_check)
    return await fill(pair)


async def ready(pair: Pair) -> list[str]:
    mints = await filled(pair)
    await go(pair, evaluate=True)
    await real(pair)
    pair.writes.clear()
    return mints


async def put(sessions: Any, table: Any, *rows: dict[str, Any]) -> None:
    async with sessions.begin() as session:
        await session.execute(insert(table), list(rows))


def watch(n: int, start: datetime, end: datetime, **kw: Any) -> dict[str, Any]:
    return {
        "watch_key": f"watch-{n}", "chain": "solana", "source_key": STREAM,
        "mint": f"SynthMint{'ABC'[n % 3]}".ljust(43, "1"),
        "subscribed_at": start, "ended_at": end, "end_reason": "QUIET", "messages": 1,
        "trades": n, "recorded_at": end, "is_fixture": False, **kw,
    }  # fmt: skip


def launch(n: int, at: datetime) -> dict[str, Any]:
    return {
        "chain": "solana", "mint": f"SynthLaunch{'ABCDEFGHJKLM'[n]}".ljust(43, "1"),
        "source": flow.LAUNCHES, "curve_kind": "STANDARD", "state": "CANDIDATE",
        "comparison_sample": False, "first_seen_at": at, "watched_seconds": 0, "watches": 0,
        "trades_seen": 0, "traders_seen": 0, "new_traders": 0, "credits_reserved": 0,
        "updated_at": at, "is_fixture": False,
    }  # fmt: skip


# --- the joint answer ----------------------------------------------------------------------


async def test_every_route_answers_and_nothing_is_written(pair):
    mints = await ready(pair)
    written: list[str] = []

    @event.listens_for(pair.store_engine.sync_engine, "before_cursor_execute")
    def _seen(_c: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if not statement.lstrip().upper().startswith(("SELECT", "PRAGMA", "SET", "SHOW", "BEGIN")):
            written.append(statement)

    async with client(pair) as http:
        paths = [
            "", "/inflow", "/activity", "/agents", "/quality", "/latency", "/forward",
            "/operations", "/groups", "/markets", f"/market/{mints[0]}", f"/wallet/{mints[0]}",
        ]  # fmt: skip
        for path in paths:
            await get(http, path)
        for method in ("post", "put", "patch", "delete"):
            for path in paths:
                assert (await getattr(http, method)(BASE + path)).status_code == 405
    assert written == [] and pair.writes == []


async def test_the_overview_counts_each_candidate_once_and_grants_nothing(pair):
    await ready(pair)
    async with client(pair) as http:
        found = await get(http)
    signals, books = found["signals"], found["strategies"]["items"]
    assert found["mode"] == "PASSIVE" and found["trade_release"] == "NOT_GRANTED"
    assert signals["signals"] > 0
    assert sum(signals["states"].values()) == signals["signals"]
    assert sum(b["counts"]["total"] for b in books) == signals["signals"]
    for b in books:
        assert b["counts"]["live"] + b["counts"]["reconstructed"] == b["counts"]["total"]
        assert sum(x["signals"] for x in b["reasons"]) <= (
            b["counts"]["rejected"] + b["counts"]["expired"]
        )
    # Five books of their own: no figure adds them up.
    assert [b["key"] for b in books] == list(rules.STRATEGIES)
    assert not {"net", "total", "sum"} & set(found["strategies"])


async def test_refused_and_expired_stay_apart_and_a_high_score_passes_nothing(pair):
    await ready(pair)
    async with pair.store.begin() as session:
        c = s.current.c
        first, second = (await session.execute(s.current.select().order_by(c.key).limit(2))).all()
        await session.execute(
            update(s.current).values(qualified=False, state="EXPIRED", score=1)
        )  # fmt: skip
        await session.execute(
            update(s.current).where(c.key == first.key)
            .values(state="REJECTED", reason="security:REJECTED", score=99)
        )  # fmt: skip
        await session.execute(update(s.current).where(c.key == second.key).values(score=98))
    async with client(pair) as http:
        signals = (await get(http))["signals"]
    assert signals["rejected"] == 1 and signals["expired"] == signals["signals"] - 1
    assert signals["qualified"] == 0
    assert signals["best_refused"]["key"] == first.key and signals["best_refused"]["score"] == 99


async def test_no_qualified_signal_is_said_and_never_filled_up(pair):
    await ready(pair)
    async with pair.store.begin() as session:
        await session.execute(update(s.current).values(qualified=False, state="REJECTED"))
    async with client(pair) as http:
        found = await get(http)
    assert found["signals"]["qualified"] == 0
    assert "NONE_QUALIFIED" in [a["code"] for a in found["alerts"]]
    assert all(b["forward_positions"] == 0 for b in found["strategies"]["items"])


async def test_only_qualified_signals_after_the_freeze_count_ahead(pair):
    await ready(pair)
    async with pair.store.begin() as session:
        c = s.current.c
        keys = [r.key for r in await session.execute(s.current.select().order_by(c.key).limit(4))]
        await session.execute(
            update(s.current).values(strategy="D", sample="DEVELOPMENT", qualified=False)
        )  # fmt: skip
        for key, qualified, sample, outcome in (
            (keys[0], True, "FORWARD", "PROVEN"),
            (keys[1], False, "FORWARD", "PROVEN"),  # refused: never a forward position
            (keys[2], True, "DEVELOPMENT", "PROVEN"),  # before the freeze
            (keys[3], True, "FORWARD", "UNRESOLVED"),
        ):
            await session.execute(
                update(s.current).where(c.key == key)
                .values(qualified=qualified, sample=sample, outcome=outcome, episode=key[-20:])
            )  # fmt: skip
    async with client(pair) as http:
        items = (await get(http))["strategies"]["items"]
    own = next(x for x in items if x["key"] == "D")
    have = {x["key"]: x for x in own["progress"]["forward"]}
    assert own["forward_positions"] == have["positions"]["have"] == 1
    assert have["tokens"]["have"] == have["days"]["have"] == 1
    assert have["unresolved"]["have"] == 0.5 and not have["unresolved"]["met"]
    assert [x["need"] for x in own["progress"]["forward"]] == [150, 60, 20, rules.MAX_UNRESOLVED]


async def test_one_opportunity_counts_ahead_once_as_in_the_verdict(pair):
    await ready(pair)
    async with pair.store.begin() as session:
        c = s.current.c
        keys = [r.key for r in await session.execute(s.current.select().order_by(c.key).limit(3))]
        await session.execute(update(s.current).values(qualified=False))
        await session.execute(
            update(s.current).where(c.key.in_(keys)).values(
                strategy="D", sample="FORWARD", qualified=True, outcome="PROVEN",
                mint="SynthMintA".ljust(43, "1"), episode="one",
            )
        )  # fmt: skip
    async with client(pair) as http:
        items = (await get(http))["strategies"]["items"]
    own = next(x for x in items if x["key"] == "D")
    assert own["counts"]["qualified_forward"] == 3 and own["forward_positions"] == 1


async def test_met_minimums_alone_confirm_nothing(pair, monkeypatch):
    """150 positions with a clear loss are enough data and no success."""
    await ready(pair)
    monkeypatch.setattr(rules, "MINIMUMS", dict.fromkeys(rules.MINIMUMS, 0))
    async with client(pair) as http:
        items = (await get(http))["strategies"]["items"]
    assert all(x["progress"]["forward"][0]["met"] for x in items)
    assert not any(x["confirmed"] for x in items)


async def test_each_strategy_names_exactly_the_checks_that_were_applied(pair):
    await ready(pair)
    applied: dict[str, set[str]] = {}
    async with pair.store() as session:
        for r in await session.execute(
            select(s.current.c.strategy, s.decisions.c.document).join(
                s.decisions, s.decisions.c.key == s.current.c.key
            )
        ):
            applied.setdefault(r.strategy, set()).update(g["key"] for g in r.document["gates"])
    async with client(pair) as http:
        items = {x["key"]: x for x in (await get(http))["strategies"]["items"]}
    assert len(applied) >= 3
    for key, own in applied.items():
        assert set(items[key]["checks"]) == own, key
    # Which gates `gates.own` adds, read from its code: D and E have no seeded signal.
    source = inspect.getsource(gates.own) + inspect.getsource(gates.established)
    named = set(re.findall(r'item\(\s*"(\w+)"', source))
    assert named == set(overview.OWNED)


def test_a_minimum_that_is_met_never_stands_in_for_another():
    rows = overview.progress(
        {"figures": {"positions": 500, "tokens": 59, "days": 19}, "unresolved_share": 0.21}
    )
    assert [x["met"] for x in rows] == [True, False, False, False]
    assert not overview.progress({})[3]["met"]  # nothing known is not "nothing unresolved"


# --- partial availability ---------------------------------------------------------------------


async def test_without_any_store_every_part_says_so():
    async with client(None) as http:
        found = await get(http)
        for key in ("signals", "markets", "wallets", "strategies"):
            assert not found[key]["available"] and "NOT_CONFIGURED" in found[key]["reason"]
        assert found["forward"]["looks"] == [] and set(found["forward"]["missing"]) == {
            "signals", "research",
        }  # fmt: skip
        assert (await get(http, "/inflow"))["reason"] == "WALLET_DATABASE_NOT_CONFIGURED"
        assert set((await get(http, "/activity"))["missing"]) == {"market", "wallet", "signal"}
        services = (await get(http, "/operations"))["services"]
        assert [x["key"] for x in services["items"]] == ["api"]


async def test_one_missing_store_leaves_the_others_readable(pair):
    await ready(pair)
    async with client(pair, store=False) as http:
        found = await get(http)
        assert not found["signals"]["available"] and found["wallets"]["available"]
        assert found["alerts"][0]["code"] == "SOURCE_AWAY"
        feed = await get(http, "/activity")
        assert set(feed["missing"]) == {"signal"}
    async with client(pair, source=False) as http:
        found = await get(http)
        assert found["signals"]["available"] and not found["wallets"]["available"]
        # The list is the signal store's; only the market figures are missing.
        markets = await get(http, "/markets")
        assert markets["available"] and markets["market_missing"].endswith("NOT_CONFIGURED")
        assert not (await get(http, "/markets?filter=persistent"))["available"]


@pytest.mark.parametrize(
    "fault",
    [
        ConnectionRefusedError("no such socket /secret/path"),
        InvalidCatalogNameError('database "secret" does not exist'),
        InvalidAuthorizationSpecificationError("no pg_hba.conf entry for user secret"),
        ConnectionDoesNotExistError("connection was closed: secret"),
        OperationalError("select secret", {}, Exception("secret")),
    ],
)
async def test_an_unreadable_store_is_a_named_fault_not_an_error(pair, monkeypatch, fault):
    await ready(pair)

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise fault

    monkeypatch.setattr(overview, "_wallets", broken)
    async with client(pair) as http:
        found = await get(http)
    assert found["wallets"] == {"available": False, "reason": "UNREACHABLE"}
    assert found["signals"]["available"] and "secret" not in json.dumps(found)


async def test_a_missing_market_schema_is_a_missing_part(pair):
    await fill(pair)
    async with client(pair) as http:
        found = await get(http)
        listed = await get(http, "/markets")
        refused = await get(http, "/markets?filter=liquid")
    assert not found["markets"]["available"] and "SCHEMA" in found["markets"]["reason"]
    assert any(x["code"] == "SOURCE_AWAY" and x["view"] == "markets" for x in found["alerts"])
    assert listed["available"] and "SCHEMA" in listed["market_missing"]
    assert not refused["available"]


async def test_a_source_that_is_away_takes_nothing_of_another_with_it(pair, monkeypatch):
    await ready(pair)

    async def slow(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError

    async with client(pair, source=False, now=WHEN + timedelta(minutes=1)) as http:
        listed = await get(http, "/markets")
        delays = await get(http, "/latency?hours=168")
    assert listed["available"] and listed["items"] and listed["market_missing"]
    assert all(x["market"] is None for x in listed["items"])
    assert delays["signals"]["available"] and delays["signals"]["signals"]
    assert not delays["capture"]["available"]

    monkeypatch.setattr(forward, "_research", slow)
    async with client(pair) as http:
        looks = (await get(http))["forward"]
    assert looks["available"] and looks["missing"] == {"research": "TOO_SLOW"}

    await put(pair.source, t.relation_hints, {
        "hint_key": "h", "kind": "SAME_SLOT_BUYS", "category": "STATISTICAL",
        "members": ["a", "b", "c"], "member_count": 3, "strength": 80, "evidence": {},
        "counter": "x", "first_seen_at": WHEN, "last_seen_at": WHEN, "current": True,
        "rules_version": "x", "is_fixture": False,
    })  # fmt: skip

    async def refused(*_a: Any, **_k: Any) -> Any:
        raise InvalidCatalogNameError("gone")

    monkeypatch.setattr(links, "ready", refused)
    async with client(pair) as http:
        group = await get(http, "/groups")
    assert group["group"]["member_count"] == 3 and group["signals_missing"] == "UNREACHABLE"
    assert all(x["signals"] is None for x in group["members"])


# --- what came in ------------------------------------------------------------------------------


async def test_a_planned_pause_a_quiet_watch_and_a_gap_are_three_things(pair):
    await filled(pair)
    now = datetime(2026, 12, 10, 12, 1, tzinfo=UTC)
    top = datetime(2026, 12, 10, 12, tzinfo=UTC)
    await put(
        pair.source, t.market_watches,
        watch(0, top - 2 * HOUR, top - 2 * HOUR + timedelta(minutes=20)),
        watch(1, top - HOUR, top),
    )  # fmt: skip
    # Launches kept coming until 11:00; before 10:00 nothing at all was recorded.
    await put(
        pair.source, t.discovery_markets,
        *[launch(n, top - 2 * HOUR + timedelta(minutes=5 * n)) for n in range(12)],
    )  # fmt: skip
    async with client(pair, now=now) as http:
        found = await get(http, "/inflow?hours=6")
    states = {b["at"][11:16]: b["state"] for b in found["buckets"]}
    assert states["10:05"] == states["11:30"] == "QUIET"
    assert states["10:30"] == "PAUSED" and states["08:30"] == "NO_RECORDING"
    by = {b["at"][11:16]: b["trades"] for b in found["buckets"]}
    assert by["11:30"] == 0 and by["10:30"] is None  # unknown is not zero
    causes = [g["cause"] for g in found["gaps"]]
    assert causes == ["NO_RECORDING", "HOURLY_BUDGET"]
    # Windows are cut in UTC and their share is of the time that has passed.
    assert found["until"].endswith("+00:00") and found["observed_seconds"] == 80 * 60


@pytest.mark.parametrize(
    ("state", "cause"), [("WAITING_FOR_BUDGET", "HOURLY_BUDGET"), ("RECONNECTING", "NOT_WATCHED")]
)
def test_a_gap_still_open_has_the_cause_the_discovery_names(state, cause):
    now = datetime(2026, 12, 10, 12, 20, tzinfo=UTC)
    start = now - timedelta(minutes=20)
    launches = {int(start.timestamp()) + 120 * n: 1 for n in range(11)}
    running = {"fresh": True, "state": state}
    assert flow._gap(start, now, launches, 120, now, running)["cause"] == cause
    assert flow._gap(start, now, {}, 120, now, running)["cause"] == "NO_RECORDING"


async def test_the_average_is_over_watched_time_and_a_share_never_above_one(pair):
    await filled(pair)
    now = datetime(2026, 12, 10, 12, 0, 30, tzinfo=UTC)
    await put(pair.source, t.market_watches, watch(0, now - HOUR, now - timedelta(minutes=30)))
    await put(
        pair.source, t.discovery_markets,
        *[launch(n, now - timedelta(minutes=5 * n)) for n in range(12)],
        {**launch(0, now - HOUR), "mint": "SynthLaunchZ".ljust(43, "1")},
    )  # fmt: skip
    async with client(pair, now=now) as http:
        flowed = await get(http, "/inflow?hours=2")
        found = await get(http, "/quality?hours=1")
    assert flowed["observed_seconds"] == 1800
    assert flowed["mean"] == round(flowed["total"] / 1800 * 120, 1)
    by = {x["key"]: x for x in found["capture"]["metrics"]}
    # Twelve whole minutes; the one that has only begun is not one of them.
    assert by["launches"]["denominator"] == 60 and by["launches"]["numerator"] == 12


async def test_a_day_window_is_stable_over_the_change_of_the_day(pair):
    await filled(pair)
    now = datetime(2026, 12, 10, 0, 7, tzinfo=UTC)
    async with client(pair, now=now) as http:
        for hours, size in ((2, 120), (6, 300), (24, 900)):
            found = await get(http, f"/inflow?hours={hours}")
            first, last = (datetime.fromisoformat(found["buckets"][n]["at"]) for n in (0, -1))
            assert len(found["buckets"]) == hours * 3600 // size
            assert last <= now < last + timedelta(seconds=size)
            assert last - first == timedelta(hours=hours, seconds=-size)
        await get(http, "/inflow?hours=3", 422)


async def test_paging_through_activities_loses_and_repeats_nothing(pair):
    await ready(pair)
    at = WHEN - HOUR
    # One analysis run writes many changes of one moment; one watch was stored late.
    await put(
        pair.source, t.watch_history,
        *[
            {"id": uuid4(), "chain": "solana", "at": at, "is_fixture": False,
             "address": f"SynthWa11et{n}".ljust(43, "1").replace("0", "z"),
             "from_state": "NEW", "to_state": "INACTIVE", "rules_version": "x",
             "changes": [], "figures": {}}
            for n in range(7)
        ],
    )  # fmt: skip
    await put(
        pair.source, t.market_watches,
        watch(1, at - HOUR, at - timedelta(seconds=1), recorded_at=at + timedelta(minutes=5)),
        watch(2, at - HOUR, at),
    )  # fmt: skip
    async with client(pair) as http:
        whole = await get(http, "/activity?limit=100")
        assert whole["next"] is None
        shown, path = [], "/activity?limit=3"
        for _ in range(100):
            page = await get(http, path)
            shown += [e["id"] for e in page["items"]]
            if page["next"] is None:
                break
            before = page["next"]["before"].replace("+", "%2B")
            path = f"/activity?limit=3&before={before}&skip={page['next']['skip']}"
        assert shown == [e["id"] for e in whole["items"]]
        assert len(set(shown)) == len(shown) > 10
        only = await get(http, "/activity?kind=signal&limit=5")
        assert {e["kind"] for e in only["items"]} == {"signal"}


# --- quality, latency, looks -------------------------------------------------------------------


def _checks(**status: str) -> list[dict[str, str]]:
    return [{"key": k, "status": v} for k, v in status.items()]


def test_merits_and_missing_evidence_are_never_one_number():
    found = quality.needs(
        [
            _checks(security="PASS", venue="PASS"),
            _checks(security="PASS", venue="REJECTED"),
            _checks(security="UNKNOWN", venue="REJECTED"),
            _checks(security="STALE", venue="PASS"),
            _checks(liquidity_usd="UNKNOWN", security="UNKNOWN"),
        ]
    )
    assert found["groups"] == {
        "PASSED": 1, "MERITS_ONLY": 1, "MERITS_AND_DATA": 1, "DATA_ONLY": 2,
    }  # fmt: skip
    best = found["improvements"][0]
    assert best["key"] == "SECURITY" and best["alone"] == 1 and best["affected"] == 3
    usd = next(x for x in found["improvements"] if x["key"] == "USD")
    assert usd["alone"] == 0 and usd["among_undecided"] == 1


async def test_a_missing_price_or_security_reading_is_unknown_not_zero(pair):
    await ready(pair)
    async with client(pair) as http:
        found = await get(http, "/quality?hours=24")
    metrics = {x["key"]: x for x in found["capture"]["metrics"]}
    assert metrics["usd"]["numerator"] == 0 and metrics["usd"]["denominator"] == 24
    assert metrics["pumpswap"]["state"] == "UNKNOWN" and metrics["pumpswap"]["share"] is None
    for x in (*metrics.values(), *found["signals"]["metrics"]):
        assert x["basis"] and x["limits"] and x["unit"]
    ages = {x["key"]: x for x in found["ages"]["items"]}
    assert ages["prices"]["at"] is None and ages["prices"]["age_seconds"] is None


async def test_live_late_and_imported_signals_have_rows_of_their_own(pair):
    await ready(pair)
    async with client(pair, now=WHEN + timedelta(minutes=1)) as http:
        found = await get(http, "/latency?hours=24")
    assert found["signals"]["signals"] > 0
    assert {r["mode"] for r in found["signals"]["rows"]} <= {"LIVE", "LATE", "HISTORY"}
    # The fixtures are nine days old when they are decided: none of them is live.
    assert "LIVE" not in {r["mode"] for r in found["signals"]["rows"]}
    assert found["display"]["state"] == "NOT_MEASURED"


def test_the_percentile_is_a_measured_value():
    assert spread([]) == {"n": 0, "median": None, "p95": None, "max": None}
    assert spread([5, 1, 9]) == {"n": 3, "median": 5, "p95": 9, "max": 9}
    assert spread(range(1, 101))["p95"] == 95


async def test_a_look_is_dated_after_its_last_exits_and_needs_no_signal(pair):
    await filled(pair)
    await exit_runner.freeze(pair.source, operator="op", now=WHEN)
    await runner.freeze(pair.store, operator="op", now=WHEN)
    late = WHEN + timedelta(hours=24)
    async with client(pair, now=late) as http:
        found = await get(http, "/forward")
    own = [x for x in found["looks"] if x["strategies"] == ["D"] and x["hours"] == 24][0]
    assert own["state"] == "WAITING_FOR_EXITS" and own["window_until"] == late.isoformat()
    assert (
        datetime.fromisoformat(own["earliest_at"]) - late
        == timedelta(seconds=rules.FINAL_AFTER) + evaluation.SETTLED
    )
    due = datetime.fromisoformat(own["earliest_at"]) + timedelta(minutes=1)
    async with client(pair, now=due) as http:
        found = await get(http, "/forward")
    own = [x for x in found["looks"] if x["strategies"] == ["D"] and x["hours"] == 24][0]
    # Not one signal of D: the look is due all the same.
    assert own["state"] == "DUE" and own["verdicts"] == {}
    assert found["next"]["state"] == "DUE"
    assert {x["group"] for x in found["looks"]} >= {research.PROTOCOL}


async def test_a_market_that_failed_is_named_and_does_not_hide_the_look(pair):
    mints = await filled(pair)
    await go(pair)
    await runner.freeze(pair.store, operator="op", now=WHEN - timedelta(days=2))
    async with pair.store.begin() as session:
        await session.execute(
            update(s.mints).where(s.mints.c.mint == mints[0]).values(error="KeyError: '30'")
        )
    due = WHEN - timedelta(days=2) + timedelta(hours=24 + 26 + 1, minutes=1)
    async with client(pair, now=due) as http:
        found = await get(http, "/forward")
    own = [x for x in found["looks"] if x["strategies"] == ["D"] and x["hours"] == 24][0]
    assert own["state"] == "WAITING_FOR_MARKETS" and own["missing_markets"] == 1
    assert "Tag" in own["waiting_for"]


# --- links -------------------------------------------------------------------------------------


async def test_market_wallet_and_signal_lead_to_each_other_by_their_own_keys(pair):
    await ready(pair)
    async with client(pair) as http:
        stock = await get(http, "/markets?limit=2&sort=signals")
        assert stock["total"] == stock["signal_markets"] >= len(stock["items"]) > 0
        assert [x["signals"] for x in stock["items"]] == sorted(
            (x["signals"] for x in stock["items"]), reverse=True
        )
        mint = stock["items"][0]["mint"]
        own = await get(http, f"/market/{mint}")
        assert own["signals"]["total"] == stock["items"][0]["signals"]
        wallets = own["signals"]["wallets"]
        assert len({w["address"] for w in wallets}) == len(wallets) > 0
        back = await get(http, f"/wallet/{wallets[0]['address']}")
        assert mint in {x["mint"] for x in back["signals"]["items"]}
        assert mint in {x["mint"] for x in back["markets"]["items"]}
        rest = await get(http, "/markets?limit=2&offset=2&sort=signals")
        assert not {x["mint"] for x in rest["items"]} & {x["mint"] for x in stock["items"]}
        # A symbol is no key: a search for one finds, a join by one does not exist.
        assert (await get(http, "/markets?q=nothing-like-it"))["items"] == []
        await get(http, "/market/not-an-address", 422)
        await get(http, "/markets?filter=profitable", 422)


async def test_a_filter_in_usd_without_any_price_is_named_unanswerable(pair):
    await ready(pair)
    async with client(pair) as http:
        async with pair.source.begin() as session:
            await session.execute(update(m.markets).values(liquidity_usd=None))
        unknown = await get(http, "/markets?filter=liquid")
        assert unknown["usd_known"] is False and unknown["total"] == 0
        async with pair.source.begin() as session:
            await session.execute(
                insert(m.markets).values(
                    chain="solana", mint="1" * 43, origin="TEST", origins={}, in_sample=False,
                    first_seen_at=WHEN, pools=0, stage="TEST",
                    stage_reason="TEST", stage_since=WHEN, liquidity_usd=1.0,
                    updated_at=WHEN, is_fixture=False,
                )
            )  # fmt: skip
        # A price that is too low is an answer; no price at all is none.
        empty = await get(http, "/markets?filter=liquid")
        assert empty["usd_known"] is True and empty["total"] == 0


async def test_the_group_names_what_speaks_against_it(pair):
    await ready(pair)
    members = [f"SynthWa11et{c}".ljust(43, "1") for c in "ABCDE"]

    def hint(n: int, size: int, current: bool, at: datetime) -> dict[str, Any]:
        return {
            "hint_key": f"hint-{n}", "kind": "SAME_SLOT_BUYS", "category": "STATISTICAL",
            "members": members[:size], "member_count": size, "strength": 80,
            "evidence": {"mints": ["m"]}, "counter": "automatic traders react to the same event",
            "first_seen_at": at, "last_seen_at": at, "current": current, "rules_version": "x",
            "is_fixture": False,
        }  # fmt: skip

    await put(
        pair.source, t.relation_hints,
        hint(1, 3, False, WHEN - 2 * HOUR), hint(2, 5, True, WHEN - HOUR),
    )  # fmt: skip
    async with client(pair) as http:
        found = await get(http, "/groups")
    assert found["group"]["member_count"] == 5 == len(found["members"])
    assert found["group"]["counter"]
    assert [x["members"] for x in found["history"]] == [3, 5]


# --- operation ---------------------------------------------------------------------------------


async def test_optional_parts_that_are_off_are_not_faults(pair, monkeypatch, tmp_path):
    monkeypatch.delenv(operations.BACKUP_ENV, raising=False)
    monkeypatch.setattr(operations, "default_root", lambda: tmp_path)
    await ready(pair)
    async with client(pair) as http:
        found = await get(http, "/operations")
    by = {x["key"]: x for x in found["services"]["items"]}
    assert by["signals"]["state"] == "NOT_ACTIVATED"
    assert by["monitor"]["state"] == "UNKNOWN"
    assert found["backup"] == {"available": False, "reason": "NOT_CONFIGURED"}


async def test_a_running_service_without_a_heartbeat_is_down(pair, monkeypatch, tmp_path):
    monkeypatch.setattr(operations, "default_root", lambda: tmp_path)
    await ready(pair)
    await operate.switch(
        pair.store, enabled=True, operator="op", now=WHEN - HOUR, confirm=operate.DIGEST
    )
    async with client(pair) as http:
        found = await get(http, "/operations")
    own = next(x for x in found["services"]["items"] if x["key"] == "signals")
    assert own["state"] == "DOWN"


@pytest.mark.parametrize(
    ("state", "age", "shown"),
    [
        ("WAITING_FOR_BUDGET", 0, "WAITING_FOR_BUDGET"),
        ("HEALTHY", 0, "HEALTHY"),
        ("ERROR", 0, "DOWN"),
        ("STOPPED", 0, "DOWN"),
        ("RECOVERING", 0, "DEGRADED"),
        ("DISABLED", 0, "NOT_ACTIVATED"),
        ("A_LATER_WORD", 0, "UNKNOWN"),
        ("HEALTHY", 3600, "UNKNOWN"),  # an old report proves nothing about now
    ],
)
async def test_a_planned_pause_is_no_fault_and_an_old_report_no_proof(
    pair, monkeypatch, state, age, shown
):  # fmt: skip
    at = (WHEN - timedelta(seconds=age)).isoformat()
    monkeypatch.setattr(
        operations.quality_views, "system",
        lambda _directory, *, now: {
            "available": True, "stale": age > 300, "at": at,
            "parts": [{"key": "trades", "name": "Trades", "state": state, "text": "x",
                       "last_success": at}],
        },
    )  # fmt: skip
    await ready(pair)
    async with client(pair) as http:
        found = await get(http, "/operations")
    own = next(x for x in found["services"]["items"] if x["key"] == "trades")
    assert own["state"] == shown
    assert (own["reason"] or "").startswith("Tages") == (state == "WAITING_FOR_BUDGET")


def test_every_word_of_the_monitor_has_a_meaning_here():
    assert set(operations.MONITOR) == set(checks.SEVERITY)
    assert set(operations.MONITOR.values()) <= set(operations.STATES)


async def test_credits_of_a_day_not_yet_copied_are_unknown_not_zero(pair):
    await ready(pair)
    model = {"by_consumer": [{"day": "2026-12-09", "consumer": "discovery", "reserved": 5,
                              "requests": 1}]}  # fmt: skip
    for at, known in ((WHEN - timedelta(days=1), False), (WHEN, True)):
        async with pair.source.begin() as session:
            await session.execute(delete(t.analytics_state).where(
                t.analytics_state.c.key == "cost_model"))  # fmt: skip
            await session.execute(
                insert(t.analytics_state).values(key="cost_model", value=model, updated_at=at)
            )
        async with client(pair) as http:
            found = (await get(http, "/operations"))["budget"]
        assert found["available"]
        assert (found["today"]["reserved"] is not None) == known
        assert (found["today"]["free"] is not None) == known


def test_versions_that_differ_are_said(tmp_path):
    git = tmp_path / ".git"
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs/heads/main").write_text("a" * 40)
    assert operations.own_version(tmp_path / "module.py") == "a" * 40
    (git / "refs/heads/main").unlink()
    (git / "packed-refs").write_text(f"# pack-refs\n{'b' * 40} refs/heads/main\n")
    operations.own_version.cache_clear()
    assert operations.own_version(tmp_path / "module.py") == "b" * 40
    operations.own_version.cache_clear()
    (git / "HEAD").write_text("not a commit")
    assert operations.own_version(tmp_path / "module.py") is None
    operations.own_version.cache_clear()


@pytest.mark.parametrize("state", ["none", "failed", "absent"])
async def test_the_state_of_the_backup_is_read_and_never_guessed(monkeypatch, tmp_path, state):
    target = tmp_path / "backups"
    target.mkdir(mode=0o700)
    if state == "absent":
        target = tmp_path / "absent"
    if state == "failed":
        (target / "attempt.json").write_text(
            json.dumps({"id": "20261210T040000Z", "state": "FAILED", "error": "TOOL_MISSING",
                        "started_at": (WHEN - HOUR).isoformat(),
                        "finished_at": (WHEN - HOUR).isoformat()})
        )  # fmt: skip
    monkeypatch.setenv(operations.BACKUP_ENV, str(target))
    found = await operations.backup(WHEN)
    assert not found["available"]
    assert found["reason"] == ("NOT_CONFIGURED" if state == "absent" else "NO_BACKUP")


def test_the_hub_package_neither_writes_nor_calls_out():
    source = "\n".join(p.read_text() for p in sorted(Path(operations.__file__).parent.glob("*.py")))
    imported = " ".join(re.findall(r"^(?:from|import) .*$", source, re.M))
    for word in ("insert", "update", "delete", "httpx", "websockets", "subprocess", "aiohttp"):
        assert not re.search(rf"\b{word}\b", imported), word
    assert not re.search(r"\.begin\(|\.commit\(|\bpost\(|write_text", source)


async def test_each_span_of_the_efficiency_has_an_answer_of_its_own(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They are kept for two minutes: the one asked for first must not answer the other."""
    await ready(pair)
    passed, built, real = 0.0, [], efficiency.efficiency

    async def counted(*args: Any, hours: int, **kw: Any) -> dict[str, Any]:
        built.append(hours)
        return await real(*args, hours=hours, **kw)

    monkeypatch.setattr(efficiency, "efficiency", counted)
    monkeypatch.setattr(parts, "time", SimpleNamespace(monotonic=lambda: passed))
    async with client(pair) as http:
        for passed, hours in ((0.0, 24), (1.0, 168), (119.0, 24), (121.0, 24)):  # noqa: B007
            assert (await get(http, f"/efficiency?hours={hours}"))["hours"] == hours
    assert built == [24, 168, 24]
