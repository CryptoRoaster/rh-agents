"""Directory answers into the register: idempotent, with a reason for every refusal."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import money, register, rules, store
from src.solana.markets import sql as m
from src.solana.markets.adapters.geckoterminal import Candles, Listing, Page

MAX_PRICE_SPREAD: Final = Decimal("0.02")


def _key(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def reference_prices(listings: Sequence[Listing]) -> dict[str, Decimal]:
    """The quote assets' USD price as the most liquid pools of one answer state it:
    the median of up to five, and none at all when those disagree by over 2 %."""
    found: dict[str, Decimal] = {}
    for quote in money.QUOTES:
        stated = sorted(
            (x for x in listings if x.quote_mint == quote and x.quote_price_usd is not None),
            key=lambda x: (-(x.liquidity_usd or Decimal(0)), x.pool),
        )[:5]
        values = sorted(x.quote_price_usd for x in stated if x.quote_price_usd is not None)
        if len(values) < 3 or values[-1] / values[0] - 1 > MAX_PRICE_SPREAD:
            continue
        found[quote] = values[len(values) // 2]
    return found


async def store_prices(
    session: AsyncSession, prices: Sequence[money.Price], *, fixture: bool = False
) -> int:
    rows = [
        {
            "price_key": _key(p.source_key, p.quote_mint, p.at.isoformat()),
            "quote_mint": p.quote_mint,
            "usd": p.usd,
            "at": p.at,
            "known_at": p.known_at,
            "source_key": p.source_key[:80],
            "is_fixture": fixture,
        }
        for p in prices
    ]
    return await store.insert_new(session, m.prices, rows, ["price_key"])


async def pools_page(
    sessions: async_sessionmaker[AsyncSession],
    page: Page,
    *,
    source_key: str,
    received_at: datetime,
    now: datetime,
    fixture: bool = False,
) -> dict[str, int]:
    report = {
        "listed": len(page.listings),
        "new_tokens": 0,
        "new_pools": 0,
        "snapshots": 0,
        "rejected": len(page.rejected),
        "prices": 0,
    }
    async with sessions.begin() as session:
        for item in page.listings:
            report["new_tokens"] += await store.insert_new(
                session,
                m.markets,
                [
                    store.market_row(
                        item.mint,
                        origin="DIRECTORY",
                        seen_at=received_at,
                        now=now,
                        fixture=fixture,
                        venue=item.venue,
                        pool=item.pool,
                    )
                ],
                ["chain", "mint"],
            )
            await store.add_origin(session, item.mint, "DIRECTORY", received_at)
            known = (
                await session.execute(
                    select(m.pools).where(
                        m.pools.c.chain == rules.CHAIN, m.pools.c.pool == item.pool
                    )
                )
            ).first()
            if known is not None and known.mint != item.mint:
                # The same pool named for another token: neither statement is used.
                report["rejected"] += 1
                await store.insert_new(
                    session,
                    m.decisions,
                    [_rejection(item.mint, "POOL_OF_ANOTHER_TOKEN", received_at, now, fixture)],
                    ["decision_key"],
                )
                continue
            report["new_pools"] += known is None
            verified = known is not None and known.status == "VERIFIED"
            await store.upsert(
                session,
                m.pools,
                {
                    "chain": rules.CHAIN,
                    "pool": item.pool,
                    "mint": item.mint,
                    "venue": item.venue,
                    "quote_mint": item.quote_mint,
                    "quote_symbol": item.quote_symbol,
                    "created_at": item.pool_created_at,
                    "created_basis": None if item.pool_created_at is None else "DIRECTORY",
                    "status": "VERIFIED" if verified else "STATED",
                    "liquidity_usd": None
                    if item.liquidity_usd is None
                    else float(item.liquidity_usd),
                    "liquidity_at": received_at,
                    "source_key": source_key,
                    "first_known_at": received_at if known is None else known.first_known_at,
                    "updated_at": now,
                    "is_fixture": fixture,
                },
                ["chain", "pool"],
            )
            report["snapshots"] += await store.insert_new(
                session,
                m.snapshots,
                [
                    {
                        "snapshot_key": _key(source_key, item.pool, received_at.isoformat()),
                        "chain": rules.CHAIN,
                        "mint": item.mint,
                        "pool": item.pool,
                        "source_key": source_key,
                        "observed_at": received_at,
                        "known_at": received_at,
                        "recorded_at": now,
                        "liquidity_usd": item.liquidity_usd,
                        "price_usd": item.price_usd,
                        "quote_price_usd": item.quote_price_usd,
                        "windows": item.windows,
                        "is_fixture": fixture,
                    }
                ],
                ["snapshot_key"],
            )
            await _identity(session, item)
        for refused in page.rejected:
            if refused.mint is not None:
                await store.insert_new(
                    session,
                    m.decisions,
                    [_rejection(refused.mint, refused.reason, received_at, now, fixture)],
                    ["decision_key"],
                )
        report["prices"] += await store_prices(
            session,
            [
                money.Price(quote, usd, received_at, received_at, source_key)
                for quote, usd in reference_prices(page.listings).items()
            ],
            fixture=fixture,
        )
        mints = [x.mint for x in page.listings]
        await register._count_pools(session, mints)
        await _main_pool(session, mints)
        await register.mark_due(session, mints, now)
    return report


def _rejection(
    mint: str, reason: str, at: datetime, now: datetime, fixture: bool
) -> dict[str, Any]:
    return store.decision_row(
        mint,
        as_of=at,
        kind="REJECT",
        before=None,
        after="REJECTED",
        reason=reason,
        inputs={},
        now=now,
        fixture=fixture,
    )


async def _identity(session: AsyncSession, item: Listing) -> None:
    """Symbol and name as the directory states them: shown, never a key."""
    if item.symbol is None and item.name is None:
        return
    await session.execute(
        update(m.markets)
        .where(m.markets.c.chain == rules.CHAIN, m.markets.c.mint == item.mint)
        .values(symbol=item.symbol, name=item.name, identity_basis="DIRECTORY")
    )


async def _main_pool(session: AsyncSession, mints: Sequence[str]) -> None:
    """The token's market is its most liquid pool; the pool age is that pool's age."""
    for mint in sorted(set(mints)):
        rows = (
            await session.execute(
                select(m.pools).where(m.pools.c.chain == rules.CHAIN, m.pools.c.mint == mint)
            )
        ).all()
        stated = [r for r in rows if r.liquidity_usd is not None]
        if not stated:
            continue
        best = max(stated, key=lambda r: (r.liquidity_usd, r.pool))
        await session.execute(
            update(m.markets)
            .where(m.markets.c.chain == rules.CHAIN, m.markets.c.mint == mint)
            .values(
                pool=best.pool,
                venue=best.venue,
                pool_created_at=best.created_at,
                pool_created_basis=best.created_basis,
            )
        )


async def candles(
    sessions: async_sessionmaker[AsyncSession],
    found: Candles,
    *,
    mint: str,
    source_key: str,
    received_at: datetime,
    now: datetime,
    fixture: bool = False,
) -> int:
    if found.start is None or found.end is None:
        return 0
    async with sessions.begin() as session:
        added = await store.insert_new(
            session,
            m.bars,
            [
                {
                    "chain": rules.CHAIN,
                    "pool": found.pool,
                    "start": bar.start,
                    "mint": mint,
                    "source_key": source_key,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume_usd": bar.volume_usd,
                    "known_at": received_at,
                    "is_fixture": fixture,
                }
                for bar in found.bars
            ],
            ["chain", "pool", "start"],
        )
        await store.insert_new(
            session,
            m.bar_spans,
            [
                {
                    "span_key": _key(source_key, found.pool, found.start, found.end),
                    "chain": rules.CHAIN,
                    "mint": mint,
                    "pool": found.pool,
                    "source_key": source_key,
                    "start": found.start,
                    "end": found.end,
                    "known_at": received_at,
                    "is_fixture": fixture,
                }
            ],
            ["span_key"],
        )
        await register.mark_due(session, [mint], now)
    return added
