"""RH-MARKET-INTELLIGENCE-SCREENER-01: the 28 required domain tests, numbered as ordered.

Everything here is SYNTHETIC. No provider is called; the database is a throwaway.
"""

import ast
import asyncio
import json
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy import func, select

from src.solana.api import create_app
from src.solana.markets import (
    activity,
    directory,
    evaluate,
    hypotheses,
    ingest,
    integration,
    money,
    operate,
    register,
    rules,
    runner,
    score,
    segments,
    service,
    simulate,
    views,
)
from src.solana.markets import sql as m
from src.solana.markets.adapters import geckoterminal as gt
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets.research import book
from src.solana.wallets.research import rules as research
from tests.solana import market_support as ms
from tests.solana.market_support import NOW, OTHER, POOL, POOL_B, SOL, TOKEN, step_at
from tests.solana.test_wallet_discovery import FakeLedger, FakePort, candidate, ev, watcher
from tests.solana.test_wallet_discovery import decoded as stream_trades
from tests.solana.test_wallet_intelligence import key

SRC = Path(__file__).resolve().parents[2] / "src"
FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
CREATED_LONG_AGO = NOW - timedelta(days=30)
FULL_WEEK = ms.watched(NOW - timedelta(days=7, hours=1))


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Any]:
    async with ms.database(tmp_path) as sessions:
        yield sessions


async def one(sessions: Any, query: Any) -> Any:
    async with sessions() as session:
        return (await session.execute(query)).scalar()


async def pool_page(sessions: Any, *pools: Any, at: Any = NOW) -> dict[str, int]:
    return await ingest.pools_page(
        sessions,
        gt.parse_pools(ms.pools_answer(*pools), received_at=at),
        source_key=gt.SOURCE_KEY,
        received_at=at,
        now=at,
        fixture=True,
    )


def hourly_trades(hours: int, per_hour: int = 1) -> list[activity.Trade]:
    found = []
    for hour in range(hours):
        for n in range(per_hour):
            found.append(ms.trade(step_at(12 * hour + n + 1), n))
    return found


# --- 01 to 05: identity, sources, units --------------------------------------------------


async def test_01_token_age_and_pool_age_stay_apart(db):
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=9)))
    await register.from_discovery(db, NOW)
    await pool_page(db, ms.directory_pool(POOL, TOKEN, created="2026-12-28T12:02:00Z"))
    found = (await views.screener(db, views.Filter(), now=NOW))["items"] or (
        await views.screener(db, views.Filter(scope="all"), now=NOW)
    )["items"]
    (row,) = found
    assert row["token_age_seconds"] == 9 * 86_400 and row["age_band"] == "7to30d"
    assert row["pool_age_seconds"] == 86_400
    # A pool alone proves no creation date of the token.
    await pool_page(db, ms.directory_pool(POOL_B, OTHER))
    other = (await views.market(db, OTHER, now=NOW))["market"]
    assert other["token_age_seconds"] is None and other["pool_age_seconds"] is not None
    assert other["known_for_seconds"] == 0


async def test_02_several_pools_are_one_token_and_never_a_sum(db):
    await pool_page(
        db,
        ms.directory_pool(POOL, TOKEN, liquidity="300000"),
        ms.directory_pool(POOL_B, TOKEN, liquidity="90000"),
    )
    await runner.run(db, now=NOW)
    page = await views.screener(db, views.Filter(), now=NOW)
    assert page["total"] == 1
    (row,) = page["items"]
    assert row["pools"] == 2 and row["pool"] == POOL
    assert row["liquidity_usd"] == 300_000  # the largest pool, not 390,000
    assert len((await views.market(db, TOKEN, now=NOW))["pools"]) == 2


async def test_03_the_same_token_from_several_sources_is_one_row(db):
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=2)))
    assert await register.from_discovery(db, NOW) == 1
    first = await pool_page(db, ms.directory_pool(POOL, TOKEN))
    again = await pool_page(db, ms.directory_pool(POOL, TOKEN))
    assert first["new_tokens"] == again["new_tokens"] == 0 and again["snapshots"] == 0
    assert await register.from_discovery(db, NOW) == 0
    assert await one(db, select(func.count()).select_from(m.markets)) == 1
    origins = await one(db, select(m.markets.c.origins))
    assert {"LAUNCH_FEED", "DIRECTORY"} <= set(origins)
    # The same symbol on another mint is another token.
    await pool_page(db, ms.directory_pool(POOL_B, OTHER))
    assert await one(db, select(func.count()).select_from(m.markets)) == 2


def test_04_different_quote_assets_never_mix():
    amounts = [ms.trade(step_at(1), n) for n in range(3)]
    usdc = ms.trade(step_at(2), 9, quote_mint=money.USDC_MINT, quote=5_000_000_000)
    found = ms.run(ms.facts(trades=[*amounts, usdc], coverage=[FULL_WEEK]), prices=ms.sol_price())
    assert found.quote_mint == WRAPPED_SOL_MINT
    assert found.values["volume_1h"] == 3.0  # SOL only
    assert found.values["volume_1h_usd"] == 600.0
    assert found.values["active_1h"] == 2  # the USDC trade still proves activity
    assert found.values["detail"]["foreign_quote_trades"] == 1
    assert money.whole(5_000_000_000, money.USDC_MINT) == 5_000
    assert ms.sol_price().convert(1, OTHER, NOW).reason == "QUOTE_UNSUPPORTED"


def test_05_a_stale_price_converts_nothing():
    market = ms.facts(readings=[ms.reserve(1_000)])
    fresh = ms.run(market, prices=ms.sol_price()).values
    assert (fresh["liquidity_usd"], fresh["liquidity_reason"]) == (200_000, "CONVERTED")
    limit = timedelta(seconds=rules.PRICE_MAX_AGE)
    edge = ms.run(market, prices=ms.sol_price(at=NOW - limit)).values
    assert edge["liquidity_usd"] == 200_000
    old = ms.run(market, prices=ms.sol_price(at=NOW - limit - timedelta(seconds=1)))
    assert old.values["liquidity_usd"] is None
    assert old.values["liquidity_reason"] == "PRICE_STALE"
    assert old.values["liquidity_quote"] == 1_000  # what was read stays visible
    assert old.classes["OLDER_LIQUID"] is None  # unknown, not "too small"
    assert ms.run(market).values["liquidity_reason"] == "NO_PRICE_REFERENCE"


# --- 06 to 10: activity and classes ---------------------------------------------------------


def test_06_a_spike_is_not_steady_trading():
    burst = [ms.trade(step_at(n % 2 + 1), n, quote=20 * SOL) for n in range(20)]
    spike = ms.run(
        ms.facts(trades=burst, coverage=[FULL_WEEK], created_at=CREATED_LONG_AGO),
        prices=ms.sol_price(),
    )
    assert spike.classes["VOLUME_SPIKE"] is True and spike.classes["STEADY"] is False
    assert spike.values["pattern"] == "SPIKE"
    even = [ms.trade(step_at(n % 12 + 1), n, quote=20 * SOL) for n in range(24)]
    steady = ms.run(
        ms.facts(trades=even, coverage=[FULL_WEEK], created_at=CREATED_LONG_AGO),
        prices=ms.sol_price(),
    )
    assert steady.classes["STEADY"] is True and steady.classes["VOLUME_SPIKE"] is False
    # Steady by count alone is not steady by the stricter variant.
    tiny = [ms.trade(step_at(n + 1), 1, quote=1_000) for n in range(12)]
    thin = ms.run(ms.facts(trades=tiny, coverage=[FULL_WEEK]), prices=ms.sol_price())
    assert thin.classes["STEADY"] is True and thin.classes["STEADY_STRICT"] is False


def test_07_missing_observation_is_not_inactivity():
    nothing = ms.run(ms.facts())
    assert nothing.classes["STEADY"] is None and nothing.values["unknown_1h"] == 12
    assert nothing.values["volume_1h"] is None  # not zero
    silent = ms.run(ms.facts(coverage=[FULL_WEEK]))
    assert silent.classes["STEADY"] is False and silent.values["unknown_1h"] == 0
    assert silent.values["volume_1h"] == 0.0
    broken = ms.run(ms.facts(coverage=[ms.watched(NOW - timedelta(minutes=30))]))
    states = [s.state for s in broken.grid.last(12)]
    assert states.count(activity.State.SILENT) == 5
    assert states.count(activity.State.PARTIAL) == 1  # interrupted
    assert states.count(activity.State.UNOBSERVED) == 6
    young = ms.run(ms.facts(created_at=NOW - timedelta(minutes=30), coverage=[FULL_WEEK]))
    assert [s.state for s in young.grid.last(12)][0] is activity.State.BEFORE_START


@pytest.mark.parametrize(
    ("hours", "watched", "expected"),
    [(20, True, True), (19, True, False), (19, False, None), (20, False, True)],
)
def test_08_twenty_of_twenty_four_hours(hours, watched, expected):
    trades = [*hourly_trades(hours), *(ms.trade(step_at(n + 1), n) for n in range(12))]
    found = ms.run(
        ms.facts(
            trades=trades,
            coverage=[FULL_WEEK] if watched else [],
            readings=[ms.reserve(1_000)],
            created_at=CREATED_LONG_AGO,
        ),
        prices=ms.sol_price(),
    )
    assert found.values["active_24h"] == hours
    assert found.classes["PERSISTENT"] is expected


@pytest.mark.parametrize(
    ("steps", "watched", "expected"),
    [(10, True, True), (9, True, False), (9, False, None), (10, False, True)],
)
def test_09_ten_of_twelve_intervals(steps, watched, expected):
    trades = [ms.trade(step_at(n + 1), n) for n in range(steps)]
    # The interval still running never counts.
    trades.append(ms.trade(NOW - timedelta(seconds=20), 99))
    found = ms.run(ms.facts(trades=trades, coverage=[FULL_WEEK] if watched else []))
    assert found.values["active_1h"] == steps
    assert found.classes["STEADY"] is expected


@pytest.mark.parametrize(
    ("age", "sol", "older"),
    [
        (86_400, 500, True),
        (86_399, 500, False),
        (86_400, 499.999, False),
        (86_400, 500.001, True),
    ],
)
def test_10_thresholds_exactly_and_just_below(age, sol, older):
    found = ms.run(
        ms.facts(
            created_at=NOW - timedelta(seconds=age),
            first_seen_at=NOW - timedelta(seconds=60),
            readings=[ms.reserve(sol)],
        ),
        prices=ms.sol_price(),
    )
    assert found.classes["OLDER_LIQUID"] is older


def test_10b_established_and_spike_thresholds_and_bands():
    def market(sol: float, days: int, age: float = 7) -> evaluate.Evaluation:
        trades = [ms.trade(step_at(288 * d + 1), d) for d in range(days)]
        return ms.run(
            ms.facts(
                trades=trades,
                coverage=[FULL_WEEK],
                readings=[ms.reserve(sol)],
                created_at=NOW - timedelta(days=age),
            ),
            prices=ms.sol_price(),
        )

    assert market(1_250, 6).classes["ESTABLISHED"] is True
    assert market(1_249.99, 6).classes["ESTABLISHED"] is False
    assert market(1_250, 5).classes["ESTABLISHED"] is False
    assert market(1_250, 6, age=6.9999).classes["ESTABLISHED"] is False
    for bands in (rules.AGE_BANDS, rules.LIQUIDITY_BANDS):
        for name, low, high in bands:
            assert rules.band(low, bands) == name
            if high is not None:
                assert rules.band(high - 0.001, bands) == name
                assert rules.band(high, bands) != name
    assert rules.band(None, rules.AGE_BANDS) is None


# --- 11 to 15: score, security, groups, look-ahead --------------------------------------------


def rich() -> evaluate.Facts:
    trades = [
        ms.trade(step_at(n % 84 + 1), n % 40, side="BUY" if n % 2 else "SELL", quote=SOL + n)
        for n in range(400)
    ]
    return ms.facts(
        trades=trades,
        coverage=[FULL_WEEK],
        readings=[ms.reserve(2_000)],
        security=[ms.security()],
        created_at=CREATED_LONG_AGO,
    )


def test_11_the_score_is_reproducible_and_never_scaled_up():
    first, second = (ms.run(rich(), prices=ms.sol_price()) for _ in range(2))
    assert first.digest == second.digest and first.components == second.components
    assert first.values["score"] == pytest.approx(
        sum(c["points"] for c in first.components), abs=0.11
    )
    assert sum(rules.WEIGHTS.values()) == 100
    assert 0 < first.values["score"] <= 100
    by_key = {c["key"]: c for c in ms.run(ms.facts()).components}
    assert set(by_key) == set(rules.WEIGHTS) == set(score.FORMULAS)
    assert all(c["points"] == 0 for c in by_key.values())
    # Without a price reference the 20 liquidity points are lost, not redistributed.
    without = ms.run(rich())
    assert without.values["score"] < first.values["score"]
    lost = {c["key"]: c["points"] for c in first.components}
    for part in without.components:
        if part["key"] != "liquidity":
            assert part["points"] == lost[part["key"]]


async def stored(db: Any, values: dict[str, Any], mint: str = TOKEN) -> None:
    row = runner.store.market_row(mint, origin="DIRECTORY", seen_at=NOW, now=NOW, fixture=True)
    base = {
        "stage": "WATCHLIST",
        "evaluated_at": NOW,
        "score": 90.0,
        "score_possible": 100,
        "data_quality": "GOOD",
        "risk_level": "NONE",
        "security_verdict": "PASS",
        "security_at": NOW - timedelta(minutes=5),
    }
    await ms.add(db, m.markets, {**row, **base, **values})


@pytest.mark.parametrize(
    "values",
    [
        {"security_verdict": None, "security_at": None},
        {"security_verdict": "UNKNOWN"},
        {"security_at": NOW - timedelta(seconds=rules.SECURITY_MAX_AGE + 1)},
        {"risk_level": "UNKNOWN"},
        {"data_quality": "THIN"},
        {"evaluated_at": NOW - timedelta(seconds=rules.EVALUATION_MAX_AGE + 1)},
    ],
)
async def test_12_without_a_current_check_there_is_no_top_market(db, values):
    await stored(db, values)
    async with db() as session:
        found = await views.top(session, NOW)
    assert found["items"] == [] and found["complete"] is False


async def test_12b_top_markets_are_never_filled_up(db):
    await stored(db, {})
    await stored(db, {"security_verdict": None, "security_at": None, "score": 99.0}, OTHER)
    async with db() as session:
        found = await views.top(session, NOW)
        assert [i["mint"] for i in found["items"]] == [TOKEN] and not found["complete"]
        # The same row, read later: the PASS has expired without any new write.
        later = await views.top(session, NOW + timedelta(minutes=11))
        assert later["items"] == []


async def test_13_a_high_score_overrides_no_security_result(db):
    bad = ms.run(
        ms.facts(**{**rich().__dict__, "security": [ms.security("FAIL")]}), prices=ms.sol_price()
    )
    good = ms.run(rich(), prices=ms.sol_price())
    assert bad.values["score"] == good.values["score"]  # shown apart, never set off
    assert bad.security["status"] == "FAIL"
    old = [ms.security("FAIL", NOW - timedelta(days=9))]
    assert ms.run(ms.facts(security=old)).security["status"] == "FAIL"  # does not expire
    await stored(db, {"security_verdict": "FAIL", "score": 100.0})
    async with db() as session:
        assert (await views.top(session, NOW))["items"] == []
    (row,) = (await views.screener(db, views.Filter(), now=NOW))["items"]
    assert row["check"] == "WARNING" and row["score"] == 100.0


def test_14_a_dependent_group_counts_once():
    trades = [ms.trade(step_at(n % 12 + 1), n) for n in range(16)]
    members = sorted({x.trader for x in trades})
    assert len(members) == 16
    observed = frozenset(members)
    hint = {
        "hint_key": "h",
        "kind": "SAME_SLOT_BUYS",
        "category": "STATISTICAL",
        "members": members,
        "strength": 10,
        "counter": "c",
        "known_at": NOW - timedelta(hours=1),
        "last_seen_at": NOW.isoformat(),
    }
    market = ms.facts(trades=trades, coverage=[FULL_WEEK])
    apart = ms.run(market, observed=observed)
    joined = ms.run(market, observed=observed, hints=[hint])
    assert apart.values["observed_independent"] == 16
    assert joined.values["observed_wallets"] == 16
    assert joined.values["observed_independent"] == 1
    points = {c["key"]: c["points"] for c in joined.components}
    assert points["wallets"] == 3 and joined.values["score"] < apart.values["score"]
    unknown_then = {**hint, "known_at": NOW + timedelta(seconds=1)}
    later = ms.run(market, observed=observed, hints=[unknown_then])
    assert later.values["observed_independent"] == 16


def test_15_an_evaluation_uses_nothing_known_later():
    past = NOW - timedelta(hours=3)
    base = rich()
    known = ms.facts(
        trades=[x for x in base.trades if x.known_at <= past],
        coverage=[ms.watched(NOW - timedelta(days=7), past)],
        readings=[ms.reserve(1_500, past - timedelta(minutes=1))],
        created_at=CREATED_LONG_AGO,
    )
    everything = ms.facts(
        trades=[*base.trades, ms.trade(past - timedelta(minutes=9), 77, known_at=NOW)],
        coverage=[*known.coverage, ms.watched(past, NOW)],
        readings=[*known.readings, ms.reserve(9_000)],
        security=[ms.security("FAIL")],
        created_at=CREATED_LONG_AGO,
    )
    prices = money.Prices(
        [*ms.sol_price(at=past - timedelta(minutes=2)).items, *ms.sol_price("900").items]
    )
    before = ms.run(known, past, prices=prices)
    after = ms.run(everything, past, prices=prices)
    assert before.digest == after.digest
    assert before.values == after.values


# --- 16 to 18: wallets and frozen research ------------------------------------------------------


async def test_16_a_trade_is_booked_once_in_the_one_register(db):
    buyer = key("market-buyer")
    found = stream_trades("mi-once", 900, [ev(buyer, TOKEN, buy=True, sol=SOL, tokens=9)])
    first = await integration.record(db, found, run="T1", now=NOW, fixture=True)
    again = await integration.record(db, found, run="T2", now=NOW, fixture=True)
    assert (first.trades_new, again.trades_new) == (1, 0)
    assert await one(db, select(func.count()).select_from(t.trades)) == 1
    assert await one(db, select(t.wallet_activity.c.trades)) == 1
    assert await one(db, select(t.trades.c.source_key)) == "stream:market-intelligence:T1"
    # A known trade of the running discovery stays its trade.
    theirs = await dc.ingest(
        db, found, source=dc.live_source("S", fixture=True), now=NOW, fixture=True
    )
    assert theirs.trades_new == 0


async def test_16b_wallet_notes_are_bounded_and_enter_no_queue(db):
    buyers = [key(f"market-note-{n}") for n in range(30)]
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=60)))
    await register.from_discovery(db, NOW)
    for n, buyer in enumerate(buyers):
        await integration.record(
            db,
            stream_trades(f"mi-note-{n}", 900 + n, [ev(buyer, TOKEN, buy=True, sol=SOL, tokens=9)]),
            run="T",
            now=NOW,
            fixture=True,
        )
    queued = await one(db, select(func.count()).select_from(t.analysis_queue))
    at = await one(db, select(func.max(t.trades.c.event_time)))
    at = (at if at.tzinfo else at.replace(tzinfo=NOW.tzinfo)) + timedelta(hours=1)
    first = await integration.note_wallets(db, now=at, fixture=True)
    assert first["added"] == integration.DAY_NOTES
    again = await integration.note_wallets(db, now=at, fixture=True)
    assert again["added"] == 0 and again["state"] == "DAY_LIMIT"
    assert await one(db, select(func.count()).select_from(t.analysis_queue)) == queued
    states = set(await _column(db, t.wallet_activity.c.analysis_state))
    assert states == {"NONE"}


async def _column(db: Any, column: Any) -> list[Any]:
    async with db() as session:
        return list((await session.execute(select(column))).scalars())


def signal_row(n: int, *, age: int | None, at: Any, mint: str = TOKEN) -> dict[str, Any]:
    return {
        "signal_key": f"{n:064d}",
        "protocol": research.PROTOCOL,
        "phase": "FORWARD",
        "strategy": "A",
        "variant": "A2",
        "chain": "solana",
        "mint": mint,
        "signal_at": at,
        "known_at": at,
        "recorded_at": at,
        "trigger_signature": f"sig{n}",
        "lead_wallet": key(f"market-lead-{n}"),
        "wallets": [],
        "cohort": "ALL",
        "overlap": False,
        "security": "PASS",
        "security_detail": {},
        "market_kind": "STANDARD",
        "liquidity": 50 * SOL,
        "token_age": age,
        "market_phase": "EARLY",
        "case_key": f"{n:064d}",
        "features": {},
        "outcomes": {},
        "resolved": True,
        "updated_at": at,
        "is_fixture": True,
    }


async def everything(db: Any, *tables: Any) -> str:
    found = []
    async with db() as session:
        for table in tables:
            rows = (await session.execute(select(table).order_by(*table.primary_key))).all()
            found.append([dict(r._mapping) for r in rows])
    return json.dumps(found, default=str, sort_keys=True)


RESEARCH_TABLES = (
    t.research_signals,
    t.research_protocols,
    t.research_runs,
    t.research_state,
    t.research_validation,
    t.validation_results,
    t.rank_snapshots,
)


async def test_17_existing_research_results_stay_as_they_are(db):
    ages = [600, 7_200, 90_000, None]
    await ms.add(
        db,
        t.research_signals,
        *(signal_row(n, age=a, at=NOW - timedelta(hours=1)) for n, a in enumerate(ages)),
    )
    before = await everything(db, *RESEARCH_TABLES)
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=9)))
    await runner.run(db, now=NOW)
    found = await segments.compute(db, now=NOW)
    assert await everything(db, *RESEARCH_TABLES) == before
    row = found["delays"]["30"]["A2"]
    parts = row["segments"]
    assert sum(p["signals"] for p in parts.values()) == row["total"]["signals"] == 4
    assert parts["FRESH"]["signals"] == parts["YOUNG"]["signals"] == 1
    assert parts["OLDER_UNPROVEN"]["signals"] == parts["AGE_UNKNOWN"]["signals"] == 1
    assert all(not p["assessable"] for p in parts.values())
    assert set(found["delays"]) == {str(d) for d in research.DELAYS}


def test_17b_a_segment_comes_from_what_was_known_at_the_signal():
    at = NOW
    good = {"ESTABLISHED": True, "OLDER_LIQUID": True}
    past = segments.Past(at - timedelta(minutes=10), at - timedelta(minutes=10), good)
    assert segments.segment(90_000, past, at) == "ESTABLISHED"
    stale = segments.Past(at - timedelta(hours=2), at - timedelta(hours=1), good)
    assert segments.segment(90_000, stale, at) == "OLDER_UNPROVEN"
    confirmed = segments.Past(at - timedelta(hours=2), at - timedelta(minutes=1), good)
    assert segments.segment(90_000, confirmed, at) == "ESTABLISHED"
    future = segments.Past(at + timedelta(seconds=1), at + timedelta(minutes=1), good)
    assert segments.segment(90_000, future, at) == "OLDER_UNPROVEN"
    assert book.COUNTED  # the research's own book is what judges


async def test_18_hypotheses_are_frozen_once_and_the_research_rules_are_untouched(db):
    assert research.PROTOCOL == "wi-research-1:42f38abfb434"  # the running forward sample
    with pytest.raises(hypotheses.FreezeRefused, match="OPERATOR"):
        await hypotheses.freeze(db, operator=" ", now=NOW)
    first = await hypotheses.freeze(db, operator="test", now=NOW)
    again = await hypotheses.freeze(db, operator="other", now=NOW + timedelta(days=1))
    assert first == again and first["frozen_at"] == NOW.isoformat()
    async with db.begin() as session:
        await runner.store.set_state(
            session, hypotheses.KEY, {**first, "protocol": "mi-hypotheses-1:other"}, NOW
        )
    with pytest.raises(hypotheses.FreezeRefused, match="ALREADY_FROZEN"):
        await hypotheses.freeze(db, operator="test", now=NOW)


# --- 19 to 22: budget, approvals, resume, parallel work -------------------------------------


def measured() -> simulate.Measured:
    """The recorded mix in small: mostly quiet watches, some busy, a few storms."""
    quiet = [simulate.Draw(150, 0 if n % 6 else 2, 1, 1, False) for n in range(30)]
    busy = [simulate.Draw(280, 190, 9, 50, False), simulate.Draw(49, 1_200, 5, 36, False)]
    return simulate.Measured({"all": [*quiet, *busy]}, 1_800.0, 1_750_000.0, 185_000.0, 10)


def test_19_the_adaptive_refill_stays_within_the_same_budget():
    for variant in simulate.VARIANTS:
        for seed in range(5):
            day = simulate.simulate_day(variant, measured(), seed=seed, day_credits=2_000)
            assert day.credits <= 2_000
            assert day.credits == day.connections * simulate.SESSION_CREDITS or variant in "CD"
    found = simulate.compare(measured(), runs=8)
    assert max(found[v]["credits"]["high"] for v in found) <= 2_000  # the unchanged limit
    assert found["B"]["idle_ends"]["high"] == 0
    assert found["B"]["market_hours"]["mean"] >= found["A"]["market_hours"]["mean"]
    assert found == simulate.compare(measured(), runs=8)  # seeded
    unmeasured = simulate.Measured({"all": measured().draws["all"]}, 1_800.0, None, None)
    assert simulate.compare(unmeasured, runs=2)["C"]["status"] == "NOT_COMPUTABLE"


class QuietConnection:
    """Confirms subscriptions and then says nothing."""

    def __init__(self, clock: list[float]) -> None:
        self.clock, self.inbox, self.sent = clock, [], []

    async def send(self, text: str) -> None:
        message = json.loads(text)
        self.sent.append(message["method"])
        number = message["id"]
        self.inbox.append(json.dumps({"jsonrpc": "2.0", "id": number, "result": number}))

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        self.clock[0] += 30
        raise TimeoutError

    async def close(self) -> None:
        return None


@pytest.mark.parametrize("refill", [False, True])
async def test_19b_a_silent_connection_refills_once_and_only_when_switched_on(db, refill):
    for mint in (TOKEN, OTHER):
        await candidate(db, mint)
    clock = [0.0]
    connection, gate = QuietConnection(clock), FakeLedger(allow=1)
    run = watcher(db, FakePort([connection]), gate, asyncio.Event())
    run.monotonic = lambda: clock[0]
    assert run.refill_on_idle is False  # the running operation's rule is unchanged
    run.refill_on_idle = refill
    assert await run.session() == "IDLE"
    assert connection.sent.count("logsSubscribe") == (2 if refill else 1)
    assert len(gate.settled) == 1 and gate.allow == 0  # one reservation, whatever happens


async def test_20_no_approval_is_taken_over_or_used_twice(db):
    assert not await operate.take_request(db, NOW)  # nothing is allowed by default
    with pytest.raises(operate.ActivationRefused, match="CONFIRM_POLICY"):
        await operate.switch(db, "service", enabled=True, operator="t", now=NOW, confirm="x")
    with pytest.raises(operate.ActivationRefused, match="TERMS"):
        await operate.switch(
            db, "directory", enabled=True, operator="t", now=NOW, confirm=operate.DIGEST
        )
    with pytest.raises(operate.ActivationRefused, match="DAY_REQUESTS"):
        await operate.switch(
            db,
            "directory",
            enabled=True,
            operator="t",
            now=NOW,
            confirm=operate.DIGEST,
            terms_confirmed=True,
            day_requests=operate.MAX_DAY_REQUESTS + 1,
        )
    await _allow_directory(db, 2)
    assert [await operate.take_request(db, NOW) for _ in range(3)] == [True, True, False]
    # Switching off and on again gives no used request back.
    await operate.switch(db, "directory", enabled=False, operator="t", now=NOW)
    assert not await operate.take_request(db, NOW)
    await _allow_directory(db, 2)
    assert not await operate.take_request(db, NOW)
    assert await operate.take_request(db, NOW + timedelta(days=1))
    changed = {"service": {"enabled": True, "policy": "mi-operation-1:older"}}
    assert operate.state_of(changed, "service") == "POLICY_CHANGED"


async def _allow_directory(db: Any, requests: int) -> None:
    await operate.switch(
        db,
        "directory",
        enabled=True,
        operator="test",
        now=NOW,
        confirm=operate.DIGEST,
        terms_confirmed=True,
        day_requests=requests,
    )


async def seed_markets(db: Any, count: int) -> list[str]:
    mints = [key(f"market-seed-{n}", on_curve=False) for n in range(count)]
    for n, mint in enumerate(mints):
        start = NOW - timedelta(hours=2, minutes=n)
        await ms.add(db, t.discovery_markets, ms.discovery_row(mint, seen=NOW - timedelta(days=3)))
        await ms.add(db, t.market_watches, ms.watch_row(mint, start, start + timedelta(minutes=20)))
    return mints


async def test_21_an_interrupted_pass_resumes_without_doing_anything_twice(db):
    await seed_markets(db, 6)
    first = await runner.run(db, now=NOW, max_markets=2)
    assert (first.evaluated, first.remaining, first.state) == (2, 4, "PARTIAL")
    # A pass that died leaves an open row and nothing else.
    await ms.add(
        db,
        m.runs,
        {
            "run_id": __import__("uuid").uuid4(),
            "started_at": NOW,
            "state": "RUNNING",
            "trigger": "TEST",
            "registered": 0,
            "evaluated": 0,
            "failed": 0,
            "remaining": 0,
            "notes": {},
        },
    )
    second = await runner.run(db, now=NOW)
    assert (second.registered, second.remaining, second.state) == (0, 0, "COMPLETED")
    assert second.evaluated >= 4
    states = await _column(db, m.runs.c.state)
    assert "RUNNING" not in states and states.count("FAILED") == 1
    # Changes of the last ten minutes are looked at again (a late commit is not
    # missed); an evaluation that finds the same writes no second history row.
    history = await everything(db, m.score_history, m.decisions)
    await runner.run(db, now=NOW)
    assert await everything(db, m.score_history, m.decisions) == history
    assert await one(db, select(func.count()).select_from(m.score_history)) == 6


async def test_21b_one_broken_market_stops_no_other(db, monkeypatch):
    mints = await seed_markets(db, 3)
    real = evaluate.evaluate

    def broken(found: Any, context: Any, as_of: Any) -> Any:
        if found.mint == mints[1]:
            raise ZeroDivisionError
        return real(found, context, as_of)

    monkeypatch.setattr(evaluate, "evaluate", broken)
    report = await runner.run(db, now=NOW)
    assert (report.evaluated, report.failed) == (2, 1)
    assert report.errors == {"ZeroDivisionError": 1}
    retry = await one(
        db, select(m.markets.c.next_evaluation_at).where(m.markets.c.mint == mints[1])
    )
    assert retry.replace(tzinfo=NOW.tzinfo) > NOW


async def test_22_it_runs_beside_the_capture_and_only_once(db):
    if db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("advisory locks and concurrent writers need PostgreSQL")
    await seed_markets(db, 8)
    async with runner.single(db):
        with pytest.raises(runner.AlreadyRunning):
            await runner.run(db, now=NOW)

    async def capture() -> int:
        stored = 0
        for n in range(10):
            found = stream_trades(
                f"mi-par-{n}",
                2_000 + n,
                [ev(key(f"market-par-{n}"), TOKEN, buy=True, sol=SOL, tokens=9)],
            )
            stored += (
                await dc.ingest(
                    db, found, source=dc.live_source("S", fixture=True), now=NOW, fixture=True
                )
            ).trades_new
        return stored

    report, stored_trades = await asyncio.wait_for(
        asyncio.gather(runner.run(db, now=NOW), capture()), 30
    )
    assert stored_trades == 10 and report.failed == 0 and report.evaluated >= 8


# --- 23 to 26: API, proxy, isolation, activation --------------------------------------------------


@pytest.fixture
async def api(db: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(db, wallet_sessions=db, clock=lambda: NOW)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


BASE = "/api/solana/market-intelligence"
PATHS = (
    BASE,
    f"{BASE}/markets",
    f"{BASE}/map",
    f"{BASE}/methodology",
    f"{BASE}/segments",
    f"{BASE}/efficiency",
    f"{BASE}/market/{TOKEN}",
    f"{BASE}/market/{TOKEN}/series",
    f"{BASE}/market/{TOKEN}/wallets",
)


async def test_23_the_api_reads_stored_results_and_calls_nobody(db, api, monkeypatch):
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=9)))
    await runner.run(db, now=NOW)

    async def forbidden(*_: Any, **__: Any) -> Any:
        raise AssertionError("a read reached a provider or started a pass")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(runner, "run", forbidden)
    monkeypatch.setattr(directory, "cycle", forbidden)
    before = await everything(db, m.markets, m.state, m.runs)
    for path in PATHS:
        answer = await api.get(path)
        assert answer.status_code == 200, (path, answer.text)
        assert "available" in answer.json()
        for method in ("POST", "PUT", "DELETE"):
            assert (await api.request(method, path)).status_code == 405
    assert await everything(db, m.markets, m.state, m.runs) == before
    assert (await api.get(f"{BASE}/market/{OTHER}")).status_code == 404
    for bad in ("quick=nope", "age=soon", "market_sort=drop", "mints=;", "limit=101"):
        assert (await api.get(f"{BASE}/markets?{bad}")).status_code == 422, bad
    assert (await api.get(f"{BASE}/market/{TOKEN}/series?period=2h")).status_code == 422


def test_24_the_proxy_allows_exactly_the_real_routes():
    routes = {
        r.path
        for r in create_app(None).routes
        if isinstance(r, APIRoute) and r.path.startswith(BASE)
    }
    assert routes == {re.sub(TOKEN, "{mint}", path) for path in PATHS}
    allowed = (FRONTEND / "lib" / "solana.ts").read_text()
    for path in routes:
        name = path.removeprefix("/api/solana/").replace("/{mint}", "")
        assert name.split("/")[0] in allowed, path


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found |= {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
    return found


def test_25_the_capture_does_not_know_the_market_intelligence():
    # Three packages read every store and belong to no capture; the capture knows none.
    readers = {
        SRC / "solana" / "hub": {"sql", "store", "views", "runner"},
        SRC / "solana" / "backup": {"sql", "persistence"},
        SRC / "solana" / "efficiency": {"sql", "rules", "measure", "simulate"},
    }
    for path in (SRC / "solana").rglob("*.py"):
        if (SRC / "solana" / "markets") in path.parents or path.name == "api.py":
            continue
        known = _imports(path)
        reader = next((x for x in readers if x in path.parents), None)
        if reader is not None:
            used = {n.split(".")[3] for n in known if n.startswith("src.solana.markets.")}
            assert used <= readers[reader], path
            continue
        assert not any(n.startswith("src.solana.markets") for n in known), path
        others = ("src.solana.hub", "src.solana.backup", "src.solana.efficiency")
        assert not any(n.startswith(others) for n in known), path
    sql = (SRC / "solana" / "markets" / "sql.py").read_text()
    assert "ForeignKey" not in sql
    assert {x.schema for x in m.metadata.tables.values()} == {m.SCHEMA} != {t.SCHEMA}
    # It writes to no table of the capture; trades go through the discovery's own ingest.
    for path in (SRC / "solana" / "markets").rglob("*.py"):
        text = path.read_text()
        assert not re.search(r"(insert|update|delete)\(\s*t\.", text), path


async def test_25b_a_pass_changes_no_table_of_the_capture(db):
    await seed_markets(db, 3)
    capture = (
        t.discovery_markets,
        t.market_watches,
        t.trades,
        t.wallet_activity,
        t.analysis_queue,
        t.enrichment_items,
        t.enrichment_state,
        t.discovery_days,
    )
    before = await everything(db, *capture)
    await runner.run(db, now=NOW)
    await segments.compute(db, now=NOW)
    await integration.note_wallets(db, now=NOW, fixture=True)
    assert await everything(db, *capture) == before


async def test_26_nothing_is_activated_silently(db):
    opened = 0

    def factory() -> Any:
        nonlocal opened
        opened += 1
        raise AssertionError("a port was opened without an activation")

    found = await directory.cycle(db, factory, clock=lambda: NOW)
    assert found == {"state": "NOT_ACTIVATED", "requests": 0} and opened == 0
    stop = asyncio.Event()
    ended = await service.Service(db, stop=stop, clock=lambda: NOW, port_factory=factory).run()
    assert ended == "NOT_ACTIVATED" and opened == 0
    assert await one(db, select(func.count()).select_from(m.runs)) == 0
    for path in (SRC / "solana" / "markets").rglob("*.py"):
        names = _imports(path)
        assert not any(n.startswith(("src.markets", "src.solana.live.net")) for n in names), path


# --- 27, 28: concurrency and late data -----------------------------------------------------------


async def test_27_market_and_wallet_updates_at_the_same_time(db):
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - timedelta(days=9)))
    trader = key("market-both")
    found = stream_trades("mi-both", 4_000, [ev(trader, TOKEN, buy=True, sol=SOL, tokens=9)])
    if db.kw["bind"].dialect.name == "postgresql":
        await asyncio.wait_for(
            asyncio.gather(
                integration.record(db, found, run="T", now=NOW, fixture=True),
                runner.run(db, now=NOW),
            ),
            30,
        )
    else:
        await integration.record(db, found, run="T", now=NOW, fixture=True)
    # Whichever came first, the next pass sees the trade and it is there once.
    later = NOW + timedelta(minutes=5)
    await runner.run(db, now=later)
    detail = await views.market_wallets(db, TOKEN, now=later)
    assert (detail["wallets"], detail["trades"]) == (1, 1)
    assert detail["items"][0]["wallet"] == trader
    row = (await views.market(db, TOKEN, now=later))["market"]
    assert row["last_trade_at"] is not None


async def test_28_late_data_changes_no_earlier_decision(db):
    (mint,) = await seed_markets(db, 1)
    await runner.run(db, now=NOW)
    history = await everything(db, m.score_history, m.decisions)
    old = json.loads(history)
    at = NOW - timedelta(hours=2)
    # Recorded only now, although it happened before the first evaluation.
    late = ms.watch_row(
        mint,
        at - timedelta(minutes=40),
        at - timedelta(minutes=5),
        n=1,
        recorded_at=NOW + timedelta(minutes=30),
    )
    await ms.add(db, t.market_watches, late)
    await ms.add(db, t.market_security, ms.security_row(mint, NOW + timedelta(minutes=30), "FAIL"))
    await runner.run(db, now=NOW + timedelta(minutes=31))
    new = json.loads(await everything(db, m.score_history, m.decisions))
    assert new[0][: len(old[0])] == old[0] and len(new[0]) == len(old[0]) + 1
    assert all(d in new[1] for d in old[1])
    assert [h["security_status"] for h in new[0]] == ["UNKNOWN", "FAIL"]


# --- the directory from page to class ---------------------------------------------------------


class FakePortFactory:
    """The documented answers for one established market; counts what was asked."""

    def __init__(self, clock: Any) -> None:
        self.clock, self.asked = clock, []

    async def __aenter__(self) -> "FakePortFactory":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def get(self, path: str, params: dict[str, Any]) -> object:
        self.asked.append((path, params))
        if path.endswith("/pools"):
            others = [
                ms.directory_pool(
                    key(f"mi-p{n}", on_curve=False), key(f"mi-t{n}", on_curve=False), symbol=f"S{n}"
                )
                for n in range(3)
            ]
            return ms.pools_answer(ms.directory_pool(POOL, TOKEN, liquidity="900000"), *others)
        if path != gt.candles_path(POOL):  # another token than the one asked for
            return ms.candles_answer(OTHER, self.clock())
        return ms.candles_answer(TOKEN, self.clock())


async def test_an_activated_directory_finds_an_established_market(db):
    await _allow_directory(db, 100)
    moment = [NOW]
    port = FakePortFactory(lambda: moment[0])
    waits: list[float] = []

    async def pause(seconds: float) -> None:
        waits.append(seconds)

    async with db.begin() as session:  # all ranking pages of this hour are read
        await runner.store.set_state(session, directory.KEY, {"page_index": 19}, NOW)
    found = await directory.cycle(db, lambda: port, clock=lambda: moment[0], sleep=pause)
    assert found["state"] == "ACTIVE" and found["requests"] == 4 and found["tokens"] == 4
    assert found["refused"] == "BASE_TOKEN_MISMATCH"  # one bad pool stops nothing
    asked = [path for path, _ in port.asked[1:]]
    assert len(set(asked)) == 3  # and is not asked again at once
    assert waits == [directory.SPACING_SECONDS] * 3  # paced, no burst
    assert port.asked[1][0] == gt.candles_path(POOL)  # the most liquid first
    await runner.run(db, now=NOW)
    row = (await views.market(db, TOKEN, now=NOW))["market"]
    # 1000 bars reach back 83 hours: persistently active is proven, seven days are not.
    assert row["classes"]["STEADY"] and row["classes"]["PERSISTENT"] is not False
    assert row["active_24h"] == 24 and row["active_1h"] == 12
    assert row["classes"]["ESTABLISHED"] is None
    assert row["check"] == "OPEN"  # the directory proves no security
    chart = await views.market_map(db, views.Filter(), now=NOW)
    assert TOKEN in {p["mint"] for p in chart["points"]} and chart["target"]["steps"] == 10


async def test_a_failing_directory_backs_off_and_counts_what_it_sent(db):
    await _allow_directory(db, 100)

    class Broken(FakePortFactory):
        async def get(self, path: str, params: dict[str, Any]) -> object:
            raise ConnectionError

    port = Broken(lambda: NOW)
    first = await directory.cycle(db, lambda: port, clock=lambda: NOW)
    assert first["state"] == "FAILED" and first["requests"] == 1
    second = await directory.cycle(db, lambda: port, clock=lambda: NOW)
    assert second["state"] == "BACKOFF"
    async with db() as session:
        assert await operate.requests_today(session, NOW) == 1
