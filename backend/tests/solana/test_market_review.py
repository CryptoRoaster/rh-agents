"""What the independent review of the Market Intelligence found, each as a test. SYNTHETIC."""

from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from src.solana.markets import (
    activity,
    directory,
    evaluate,
    ingest,
    load,
    money,
    operate,
    register,
    rules,
    runner,
    segments,
    store,
    views,
)
from src.solana.markets import sql as m
from src.solana.markets.activity import Bar, Change, Coverage
from src.solana.markets.adapters import geckoterminal as gt
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets import sql as t
from tests.solana import market_support as ms
from tests.solana.market_support import END, NOW, OTHER, POOL, POOL_B, SOL, STEP, TOKEN, step_at
from tests.solana.test_wallet_intelligence import key

DAY = timedelta(days=1)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Any]:
    async with ms.database(tmp_path) as sessions:
        yield sessions


async def page(db: Any, *pools: Any, at: Any = NOW) -> dict[str, int]:
    return await ingest.pools_page(
        db,
        gt.parse_pools(ms.pools_answer(*pools), received_at=at),
        source_key=gt.SOURCE_KEY,
        received_at=at,
        now=at,
        fixture=True,
    )


async def stored(db: Any, mint: str = TOKEN) -> Any:
    async with db() as session:
        return (await session.execute(select(m.markets).where(m.markets.c.mint == mint))).first()


def filled(table: Any, row: dict[str, Any], n: int) -> dict[str, Any]:
    """The other required columns: any value of their type."""
    for column in table.c:
        if column.name in row or column.nullable:
            continue
        kind = column.type.python_type
        row[column.name] = (
            NOW if kind is type(NOW) else f"{column.name[:16]}-{n}" if kind is str else kind()
        )
    return row


def source_row(name: str) -> dict[str, Any]:
    return filled(t.sources, {"source_key": name}, 0)


def trade_row(mint: str, at: Any, n: int) -> dict[str, Any]:
    """Only the columns the count reads carry meaning."""
    row: dict[str, Any] = {
        "chain": "solana",
        "mint": mint,
        "event_time": at,
        "side": "BUY",
        "curve_kind": "STANDARD",
        "source_key": "review",
    }
    return filled(t.trades, row, n)


def bars(*back: int, usd: float = 1_000.0, known: Any = NOW) -> list[Bar]:
    return [Bar(END - STEP * i, 1, 1, 1, 1, usd, known) for i in back]


def answered(since: timedelta = timedelta(days=3)) -> Coverage:
    return Coverage(END - since, END, NOW, "DIRECTORY")


# --- a directory's bars ---------------------------------------------------------------------------


def test_bars_bring_their_own_volume_and_no_zero_of_ours():
    found = ms.run(ms.facts(bars=bars(*range(1, 865), usd=50), coverage=[answered()]))
    values = found.values
    assert values["volume_1h_usd"] == 600 and values["volume_1h_complete"] is True
    assert values["volume_24h_usd"] == 14_400 and values["volume_24h_complete"] is True
    assert values["volume_1h"] is None  # no trade of ours: not "0 SOL"
    assert values["traders_1h"] is None and values["traders_24h"] is None
    assert values["observed_wallets"] is None
    assert found.classes["STEADY"] is True and found.classes["VOLUME_SPIKE"] is False
    # Twelve like the hours before: the development is measured on the bars alone.
    assert values["detail"]["volume_ratio"] == 1


def test_a_directory_s_volume_is_a_lower_bound_when_the_token_has_more_pools():
    few = bars(1, 2, usd=30_000)
    one = ms.run(ms.facts(bars=few, coverage=[answered()], pools=1))
    two = ms.run(ms.facts(bars=few, coverage=[answered()], pools=2))
    assert one.values["volume_1h_complete"] and not two.values["volume_1h_complete"]
    assert one.classes["VOLUME_SPIKE"] is True and one.classes["STEADY"] is False
    # Ten silent intervals of one pool are no silence of the token.
    assert two.classes["VOLUME_SPIKE"] is None and two.classes["STEADY"] is None


def test_a_market_its_bars_show_active_does_not_rest():
    found = ms.run(ms.facts(bars=bars(*range(1, 865)), coverage=[answered()]))
    assert found.values["stage"] != "COOLDOWN"
    assert found.values["last_trade_at"] == END
    assert found.values["detail"]["pauses"]["longest_proven_seconds"] <= 300
    assert found.values["detail"]["pauses"]["median_gap_seconds"] is None  # bars time no trade


def test_our_own_quiet_watch_still_ends_a_slot():
    quiet = ms.facts(coverage=[ms.watched(NOW - timedelta(minutes=20))])
    assert ms.run(quiet).values["stage"] == "COOLDOWN"


# --- time -----------------------------------------------------------------------------------------


def test_nothing_known_later_changes_an_evaluation():
    past = evaluate.Reading(step_at(1), step_at(1), "CURVE", 700 * SOL, "READ")
    later = NOW + timedelta(hours=1)
    known = ms.facts(readings=[past], bars=bars(1, 2))
    more = ms.facts(
        readings=[past, evaluate.Reading(later, later, "PUMP_AMM", 9 * SOL, "READ")],
        bars=[*bars(1, 2), *bars(3, 4, known=later)],
    )
    before, after = (ms.run(f, prices=ms.sol_price()) for f in (known, more))
    assert before.values == after.values and before.digest == after.digest
    assert before.values["liquidity_usd"] == 140_000


async def test_a_class_ends_with_the_reading_that_proved_it(db):
    three = [
        ms.directory_pool(POOL, TOKEN),
        ms.directory_pool(POOL_B, OTHER),
        ms.directory_pool(key("review-p", on_curve=False), key("review-t", on_curve=False)),
    ]
    await ms.add(db, t.discovery_markets, ms.discovery_row(TOKEN, seen=NOW - 9 * DAY))
    await register.from_discovery(db, NOW)
    await page(db, *three)
    await runner.run(db, now=NOW)
    assert (await stored(db)).older_liquid is True
    # Something else moves the checkpoints on; nothing new arrives for this market.
    later = NOW + timedelta(minutes=30)
    await page(db, ms.directory_pool(POOL_B, OTHER), at=later)
    await runner.run(db, now=later)
    end = NOW + timedelta(hours=1, minutes=1)
    await runner.run(db, now=end)
    row = await stored(db)
    assert row.older_liquid is None and row.liquidity_usd is None
    shown = await views.screener(db, views.Filter(quick="older_liquid"), now=end)
    assert [i["mint"] for i in shown["items"]] == [OTHER]  # read 31 minutes ago
    assert (await stored(db)).next_evaluation_at is None  # nothing else turns by time


def test_a_token_is_judged_again_when_it_becomes_old_enough():
    created = NOW - timedelta(hours=20)
    looked = ms.facts(created_at=created, looks=[NOW - timedelta(hours=1)])
    assert ms.run(looked).values["next_evaluation_at"] == created + DAY + timedelta(seconds=1)
    never = ms.facts(created_at=created)
    assert ms.run(never).values["next_evaluation_at"] is None  # INDEXED: no figure to turn


async def test_an_overdue_market_keeps_its_place(db):
    async with db.begin() as session:
        for mint, late in ((TOKEN, 10), (OTHER, 5)):
            row = store.market_row(mint, origin="LOCAL_HISTORY", seen_at=NOW, now=NOW)
            row["next_evaluation_at"] = NOW - timedelta(minutes=late)
            await session.execute(m.markets.insert().values(**row))
        await register.mark_due(session, [TOKEN], NOW)
        assert await runner.due(session, NOW, 1) == [TOKEN]


# --- units and what is unknown --------------------------------------------------------------------


def test_a_sol_reserve_stays_sol_when_most_trades_are_in_dollars():
    at = NOW - timedelta(minutes=1)
    prices = money.Prices(
        [
            money.Price(WRAPPED_SOL_MINT, Decimal(200), at, at, "t"),
            money.Price(money.USDC_MINT, Decimal(1), at, at, "t"),
        ]
    )
    dollars = [
        ms.trade(step_at(2), i, quote_mint=money.USDC_MINT, quote=10**6, price=None)
        for i in range(2)
    ]
    found = ms.run(
        ms.facts(
            readings=[ms.reserve(100)],
            trades=[ms.trade(step_at(1), 9), *dollars],
            coverage=[ms.watched(NOW - DAY * 2)],
        ),
        prices=prices,
    )
    assert found.values["liquidity_usd"] == 20_000 and found.classes["OLDER_LIQUID"] is not True
    assert found.values["liquidity_quote"] is None  # never under the other unit's name
    # The SOL trade is in no dollar sum, so the sum is a lower bound.
    assert found.values["volume_1h"] == 2 and found.values["volume_1h_complete"] is False


def test_an_account_watch_proves_no_volume():
    moves = [Change(step_at(i), step_at(i), 1.0, None) for i in (1, 2, 3)]
    watch = Coverage(END - timedelta(minutes=15), END, END, "STATES")
    values = ms.run(ms.facts(changes=moves, coverage=[watch])).values
    assert values["seen_active"] == 3 and values["seen_volume"] is None
    assert values["volume_1h"] is None and values["traders_24h"] is None


def test_unread_authorities_are_no_absence_of_risk():
    trades = [
        ms.trade(NOW - timedelta(minutes=2 + 4 * i), i, quote=SOL + i * 10**7) for i in range(12)
    ]
    market = {"trades": trades, "creator": "c", "pools": 1}
    unread = ms.run(ms.facts(**market, readings=[ms.reserve(100)]))
    assert unread.risk["level"] == "UNKNOWN" and "MINT_AUTHORITY" in unread.risk["unknown"]
    read = ms.run(ms.facts(**market, readings=[ms.reserve(100)], security=[ms.security()]))
    assert not {"MINT_AUTHORITY", "FREEZE_AUTHORITY", "EXTENSIONS"} & set(read.risk["unknown"])


# --- faults of one market, one pool, one answer ---------------------------------------------------


async def test_unreadable_evidence_of_one_market_stops_no_other(db):
    mints = [TOKEN, OTHER, *(key(f"review-{i}", on_curve=False) for i in range(5))]
    seen = NOW - timedelta(hours=2)
    await ms.add(db, t.discovery_markets, *(ms.discovery_row(x, seen=seen) for x in mints))
    broken = ms.security_row(TOKEN, NOW - timedelta(minutes=5))
    broken["facts"] = {"market": {"real_sol": "n/a"}}
    fine = [ms.security_row(x, NOW - timedelta(minutes=5)) for x in mints[1:]]
    await ms.add(db, t.market_security, broken, *fine)
    report = await runner.run(db, now=NOW)
    assert (report.evaluated, report.failed) == (6, 1) and report.errors == {"ValueError": 1}
    row = await stored(db)
    assert row.error == "ValueError" and row.evaluated_at is None
    assert (await stored(db, OTHER)).security_verdict == "PASS"


async def test_batches_are_bounded_by_their_trades(db, monkeypatch):
    others = [key(f"review-{i}", on_curve=False) for i in range(3)]
    await ms.add(db, t.sources, source_row("review"))
    await ms.add(
        db,
        t.trades,
        *(trade_row(TOKEN, step_at(i + 1), i) for i in range(5)),
        *(trade_row(x, step_at(1), 50 + i) for i, x in enumerate(others)),
    )
    monkeypatch.setattr(load, "MAX_TRADES", 3)
    async with db() as session:
        found = await load.parts(session, [others[0], TOKEN, others[1], others[2]], NOW)
    assert found == [[others[0]], [TOKEN], [others[1], others[2]]]


def test_a_malformed_pool_is_refused_alone():
    bad, good = ms.directory_pool(POOL, TOKEN), ms.directory_pool(POOL_B, OTHER)
    bad[0]["attributes"]["volume_usd"] = [1]
    answer = ms.pools_answer(bad, good)
    answer["included"].append({"type": "token", "id": "x", "attributes": "text"})
    found = gt.parse_pools(answer, received_at=NOW)
    assert [x.mint for x in found.listings] == [OTHER]
    assert [x.reason for x in found.rejected] == ["MALFORMED"]


async def test_a_refused_statement_registers_no_token(db):
    await page(db, ms.directory_pool(POOL, TOKEN))
    report = await page(db, ms.directory_pool(POOL, OTHER), at=NOW + timedelta(minutes=1))
    assert report["rejected"] == 1 and report["new_tokens"] == 0
    assert await stored(db, OTHER) is None


async def test_the_local_reading_of_a_pool_keeps_what_the_directory_knows(db):
    local = key("review-local", on_curve=False)
    values = {
        "chain": "solana",
        "mint": TOKEN,
        "pool": local,
        "status": "POOL_STATE_VERIFIED",
        "attempts": 1,
        "facts": {},
        "updated_at": NOW,
        "is_fixture": True,
    }
    await page(
        db,
        ms.directory_pool(POOL, TOKEN, liquidity="900000"),
        ms.directory_pool(local, TOKEN, liquidity="60000"),
    )
    await ms.add(db, t.market_pools, values)
    await register.from_pools(db, NOW + timedelta(minutes=1))
    row = await stored(db)
    assert row.pool == POOL and row.pools == 2  # the larger one stays the market
    async with db() as session:
        pool = (await session.execute(select(m.pools).where(m.pools.c.pool == local))).one()
    assert pool.status == "VERIFIED" and pool.created_at is not None
    assert pool.liquidity_usd == 60_000 and pool.source_key == gt.SOURCE_KEY


async def test_a_stop_ends_the_directory_between_two_requests(db):
    await operate.switch(
        db,
        "directory",
        enabled=True,
        operator="test",
        now=NOW,
        confirm=operate.DIGEST,
        terms_confirmed=True,
    )
    asked: list[str] = []

    class Port:
        async def __aenter__(self) -> "Port":
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def get(self, path: str, params: dict[str, Any]) -> object:
            asked.append(path)
            return ms.pools_answer(ms.directory_pool(POOL, TOKEN))

    async def no_wait(_: float) -> None:
        return None

    report = await directory.cycle(
        db, lambda: Port(), clock=lambda: NOW, sleep=no_wait, halted=lambda: len(asked) >= 1
    )
    assert report["state"] == "STOPPED" and len(asked) == 1


# --- segments and views ---------------------------------------------------------------------------


async def test_segments_read_only_evaluations_of_the_rules_in_force(db, monkeypatch):
    await page(db, ms.directory_pool(POOL, TOKEN))
    await runner.run(db, now=NOW)
    asked: list[str] = []
    async with db() as session:
        execute = session.execute

        async def noted(statement: Any, *args: Any, **values: Any) -> Any:
            asked.append(str(statement.compile(compile_kwargs={"literal_binds": True})))
            return await execute(statement, *args, **values)

        monkeypatch.setattr(session, "execute", noted)
        assert await segments.assignments(session, "none") == {}
    assert f"rules_version = '{rules.VERSION}'" in asked[0]


async def test_the_table_sorts_by_what_it_shows(db):
    third = key("review-third", on_curve=False)
    now_known = {"unknown_1h": 0, "seen_unknown": 0}
    dark = {"unknown_1h": 12, "seen_unknown": 0, "volume_1h": None, "price_change_1h": None}
    rows = (
        (TOKEN, {**dark, "active_1h": 0, "seen_active": 9, "seen_volume": 7.0, "seen_change": 0.4}),
        (OTHER, {**now_known, "active_1h": 5, "volume_1h": 3.0, "price_change_1h": 0.1}),
        (third, {**dark, "seen_unknown": 12, "active_1h": 0, "seen_active": 0}),
    )
    async with db.begin() as session:
        for mint, values in rows:
            row = store.market_row(mint, origin="LOCAL_HISTORY", seen_at=NOW, now=NOW)
            await session.execute(
                m.markets.insert().values(**{**row, "stage": "SCREENED"} | values)
            )
    for sort in ("active_1h", "volume_1h", "change"):
        found = await views.screener(db, views.Filter(), now=NOW, sort=sort)
        assert [i["mint"] for i in found["items"]] == [TOKEN, OTHER, third], sort


async def test_the_map_gives_no_dollar_volume_to_another_hour(db):
    await page(db, ms.directory_pool(POOL, TOKEN))
    await ingest.candles(
        db,
        gt.parse_candles(ms.candles_answer(TOKEN, NOW), pool=POOL, mint=TOKEN, received_at=NOW),
        mint=TOKEN,
        source_key=gt.SOURCE_KEY,
        received_at=NOW,
        now=NOW,
        fixture=True,
    )
    await runner.run(db, now=NOW)
    now = await views.market_map(db, views.Filter(), now=NOW)
    seen = await views.market_map(db, views.Filter(), now=NOW, basis="seen")
    assert now["points"][0]["size"] == 18_000 and seen["points"][0]["size"] is None
    assert activity.floor(NOW) == END
