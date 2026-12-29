"""SYNTHETIC markets for the Market Intelligence tests. No provider is called."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.solana.markets import evaluate, money, persistence, risk
from src.solana.markets.activity import Coverage, Trade
from src.solana.markets.sql import SCHEMA as MARKET_SCHEMA
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets import sql as t
from src.solana.wallets.persistence import migrate as migrate_wallets
from src.solana.wallets.sql import SCHEMA as WALLET_SCHEMA
from tests.solana.test_wallet_intelligence import key

NOW = datetime(2026, 12, 29, 12, 2, tzinfo=UTC)
END = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)  # the last completed interval ends here
STEP = timedelta(minutes=5)
SOL = 10**9
TOKEN = key("market-token", on_curve=False)
OTHER = key("market-other", on_curve=False)
POOL = key("market-pool", on_curve=False)
POOL_B = key("market-pool-b", on_curve=False)


async def _no_check(connection: Any) -> None:
    """The shared test database is a throwaway schema, not a wallet database."""


@asynccontextmanager
async def database(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.environ.get("TEST_DATABASE_URL")
    schema = f"test_market_{uuid4().hex}" if url else None
    admin = create_async_engine(url) if url else None
    engine = create_async_engine(
        url or f"sqlite+aiosqlite:///{tmp_path / 'wallet.db'}",
        execution_options={"schema_translate_map": {WALLET_SCHEMA: schema, MARKET_SCHEMA: schema}},
    )
    try:
        async with engine.begin() as connection:
            await migrate_wallets(connection, check=_no_check)
            await persistence.migrate(connection, check=_no_check)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


def sol_price(usd: str = "200", at: datetime = NOW - timedelta(minutes=1)) -> money.Prices:
    return money.Prices([money.Price(WRAPPED_SOL_MINT, Decimal(usd), at, at, "test")])


def trade(at: datetime, n: int = 0, **values: Any) -> Trade:
    base: dict[str, Any] = {
        "at": at,
        "side": "BUY",
        "quote": SOL,
        "tokens": 1_000_000,
        "trader": key(f"market-trader-{n}"),
        "known_at": at,
        "quote_mint": WRAPPED_SOL_MINT,
        "price": 0.001,
        "slot": 1_000 + n,
        "signature": f"sig-{at.isoformat()}-{n}",
    }
    return Trade(**{**base, **values})


def step_at(back: int) -> datetime:
    """Inside the interval `back` steps before the end (1 = the newest completed)."""
    return END - STEP * back + timedelta(seconds=30)


def watched(start: datetime, end: datetime = NOW, known: datetime | None = None) -> Coverage:
    return Coverage(start, end, known or end, "TRADES")


def facts(**values: Any) -> evaluate.Facts:
    base: dict[str, Any] = {"mint": TOKEN, "first_seen_at": NOW - timedelta(days=2)}
    return evaluate.Facts(**{**base, **values})


def reserve(sol: float, at: datetime = NOW - timedelta(minutes=1)) -> evaluate.Reading:
    return evaluate.Reading(at, at, "PUMP_AMM", int(sol * SOL), "READ")


def security(verdict: str = "PASS", at: datetime = NOW - timedelta(minutes=5)) -> risk.Security:
    return risk.Security(
        verdict,
        at,
        [],
        {"mint_authority": None, "freeze_authority": None, "extensions": []},
        "test",
    )


def run(found: evaluate.Facts, as_of: datetime = NOW, **context: Any) -> evaluate.Evaluation:
    return evaluate.evaluate(found, evaluate.Context(**context), as_of)


async def add(sessions: Any, table: Any, *rows: dict[str, Any]) -> None:
    async with sessions.begin() as session:
        for row in rows:
            await session.execute(table.insert().values(**row))


def discovery_row(mint: str, *, seen: datetime, **values: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "chain": "solana",
        "mint": mint,
        "source": "PUMPPORTAL_NEW_TOKEN",
        "curve_kind": "STANDARD",
        "state": "RESTING",
        "comparison_sample": False,
        "first_seen_at": seen,
        "watched_seconds": 0,
        "watches": 0,
        "trades_seen": 0,
        "traders_seen": 0,
        "new_traders": 0,
        "credits_reserved": 0,
        "updated_at": seen,
        "is_fixture": True,
    }
    return {**base, **values}


def watch_row(mint: str, start: datetime, end: datetime, n: int = 0, **values: Any) -> dict:
    base = {
        "watch_key": f"{mint[:20]}-{start.isoformat()}-{n}"[:64],
        "chain": "solana",
        "mint": mint,
        "source_key": "stream:helius-logs:test",
        "subscribed_at": start,
        "ended_at": end,
        "end_reason": "QUIET",
        "messages": 40,
        "trades": 4,
        "recorded_at": end,
        "is_fixture": True,
    }
    return {**base, **values}


def security_row(mint: str, at: datetime, verdict: str = "PASS") -> dict[str, Any]:
    return {
        "evidence_key": f"{mint[:20]}-{at.isoformat()}"[:64],
        "chain": "solana",
        "mint": mint,
        "known_at": at,
        "source_key": "test",
        "verdict": verdict,
        "reasons": [],
        "facts": {"mint_authority": None, "freeze_authority": None, "extensions": []},
        "rules_version": "test",
        "recorded_at": at,
        "is_fixture": True,
    }


def directory_pool(
    pool: str,
    mint: str,
    *,
    liquidity: str = "300000",
    created: str = "2026-12-01T00:00:00Z",
    quote: str = WRAPPED_SOL_MINT,
    volume_1h: str = "20000",
    symbol: str = "SYN",
    quote_price: str = "200",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One pool in the documented JSON:API shape."""
    window = {"buys": 20, "sells": 15, "buyers": 14, "sellers": 11}
    item = {
        "id": f"solana_{pool}",
        "type": "pool",
        "attributes": {
            "address": pool,
            "name": f"{symbol} / SOL",
            "pool_created_at": created,
            "reserve_in_usd": liquidity,
            "base_token_price_usd": "0.02",
            "quote_token_price_usd": quote_price,
            "volume_usd": {"h1": volume_1h, "h24": "400000"},
            "transactions": {"h1": window, "h24": window},
            "price_change_percentage": {"h1": "2.5"},
        },
        "relationships": {
            "base_token": {"data": {"id": f"solana_{mint}", "type": "token"}},
            "quote_token": {"data": {"id": f"solana_{quote}", "type": "token"}},
            "dex": {"data": {"id": "pumpswap", "type": "dex"}},
        },
    }
    included = [
        {
            "id": f"solana_{mint}",
            "type": "token",
            "attributes": {"address": mint, "symbol": symbol, "name": f"Synthetic {symbol}"},
        }
    ]
    return item, included


def pools_answer(*pools: tuple[dict[str, Any], list[dict[str, Any]]]) -> dict[str, Any]:
    return {"data": [p[0] for p in pools], "included": [i for p in pools for i in p[1]]}


def candles_answer(mint: str, received: datetime, count: int = 1_000) -> dict[str, Any]:
    end = int(received.timestamp()) // 300 * 300
    rows = [[end - 300 * i, "0.02", "0.021", "0.019", "0.02", "1500"] for i in range(1, count + 1)]
    return {
        "data": {"attributes": {"ohlcv_list": rows}},
        "meta": {"base": {"address": mint}},
    }


TRADES = t.trades
