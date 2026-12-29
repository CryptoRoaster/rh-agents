"""The market register: every token this system knows, once, with how it was found.

Candidate paths (`origins`): LAUNCH_FEED (a new-token message), LOCAL_HISTORY
(an earlier run or import), WALLET_TRADES (traded by a wallet whose history was
read), MIGRATION (its curve completed into a pool), DIRECTORY (an activated
market directory), RANDOM_SAMPLE (the hash draw), REACTIVATED (traded again).

Incremental and idempotent: each stream has a checkpoint and re-reads a small
overlap, because two transactions may commit in another order than their
timestamps. Reads the `wi_` tables, writes `mi_` tables only.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import rules, store
from src.solana.markets import sql as m
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

BATCH: Final = 2_000
OVERLAP: Final = timedelta(minutes=10)
EPOCH: Final = datetime(2020, 1, 1, tzinfo=UTC)
ORIGINS: Final[dict[str, str]] = {
    "LAUNCH_FEED": "Launch-Meldung",
    "LOCAL_HISTORY": "früher lokal erfasst",
    "WALLET_TRADES": "von bekannten Wallets gehandelt",
    "MIGRATION": "Wechsel in einen Pool",
    "DIRECTORY": "Marktverzeichnis",
    "RANDOM_SAMPLE": "zufällige Vergleichsstichprobe",
    "REACTIVATED": "nach Ruhephase wieder aktiv",
}
_FEED: Final = "PUMPPORTAL_NEW_TOKEN"


async def _position(session: AsyncSession, stream: str) -> datetime:
    known = await store.checkpoint(session, stream)
    return EPOCH if known is None else known - OVERLAP


async def from_discovery(
    sessions: async_sessionmaker[AsyncSession], now: datetime, *, limit: int = 200_000
) -> int:
    """Tokens of the running discovery. The feed's message arrives within seconds
    of the creation, but it is the feed's word: the basis says so."""
    dm = t.discovery_markets
    added = read = 0
    async with sessions() as session:
        position = await _position(session, "discovery")
    cursor: tuple[datetime, str] = (position, "")
    while read < limit:
        async with sessions.begin() as session:
            rows = (
                await session.execute(
                    select(
                        dm.c.mint, dm.c.first_seen_at, dm.c.source, dm.c.creator, dm.c.is_fixture
                    )
                    .where(
                        dm.c.chain == rules.CHAIN,
                        or_(
                            dm.c.first_seen_at > cursor[0],
                            and_(dm.c.first_seen_at == cursor[0], dm.c.mint > cursor[1]),
                        ),
                    )
                    .order_by(dm.c.first_seen_at, dm.c.mint)
                    .limit(BATCH)
                )
            ).all()
            if not rows:
                break
            values = []
            for r in rows:
                seen = utc(r.first_seen_at)
                feed = r.source == _FEED
                values.append(
                    store.market_row(
                        r.mint,
                        origin="LAUNCH_FEED" if feed else "WALLET_TRADES",
                        seen_at=seen,
                        now=now,
                        fixture=r.is_fixture,
                        venue="CURVE",
                        creator=r.creator,
                        creator_basis="FEED_CLAIM" if r.creator and feed else None,
                        token_created_at=seen if feed else None,
                        token_created_basis="LAUNCH_FEED_RECEIVED" if feed else None,
                    )
                )
            added += await store.insert_new(session, m.markets, values, ["chain", "mint"])
            read += len(rows)
            cursor = (utc(rows[-1].first_seen_at), rows[-1].mint)
            await store.set_checkpoint(session, "discovery", cursor[0], now)
    return added


async def from_launches(sessions: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Launches of earlier runs, and the block times where one was proven."""
    wl = t.launches
    added = 0
    async with sessions.begin() as session:
        position = await _position(session, "launches")
        rows = (
            await session.execute(
                select(wl).where(wl.c.chain == rules.CHAIN, wl.c.updated_at > position)
            )
        ).all()
        values = []
        for r in rows:
            values.append(
                store.market_row(
                    r.mint,
                    origin="LOCAL_HISTORY",
                    seen_at=utc(r.first_known_at),
                    now=now,
                    fixture=r.is_fixture,
                    venue="CURVE",
                    creator=r.creator_address or r.creator_claimed,
                    creator_basis="CHAIN" if r.creator_address else "FEED_CLAIM",
                    token_created_at=None if r.launched_at is None else utc(r.launched_at),
                    token_created_basis=r.launched_at_basis,
                )
            )
        added = await store.insert_new(session, m.markets, values, ["chain", "mint"])
        for r in rows:
            await store.add_origin(session, r.mint, "LOCAL_HISTORY", utc(r.first_known_at))
            if r.launched_at is not None:  # a proven time replaces the feed's word
                await session.execute(
                    update(m.markets)
                    .where(
                        m.markets.c.chain == rules.CHAIN,
                        m.markets.c.mint == r.mint,
                        or_(
                            m.markets.c.token_created_basis.is_(None),
                            m.markets.c.token_created_basis == "LAUNCH_FEED_RECEIVED",
                        ),
                    )
                    .values(
                        token_created_at=utc(r.launched_at),
                        token_created_basis=r.launched_at_basis,
                    )
                )
        if rows:
            newest = max(utc(r.updated_at) for r in rows)
            await store.set_checkpoint(session, "launches", newest, now)
    return added


async def from_pools(sessions: async_sessionmaker[AsyncSession], now: datetime) -> list[str]:
    """Curves that completed into a PumpSwap pool, as the observation read them."""
    wp = t.market_pools
    touched: list[str] = []
    async with sessions.begin() as session:
        position = await _position(session, "pools")
        rows = (
            await session.execute(
                select(wp).where(wp.c.chain == rules.CHAIN, wp.c.updated_at > position)
            )
        ).all()
        for r in rows:
            verified = r.status == "POOL_STATE_VERIFIED"
            migrated = None if r.migration_known_at is None else utc(r.migration_known_at)
            await store.upsert(
                session,
                m.pools,
                {
                    "chain": rules.CHAIN,
                    "pool": r.pool,
                    "mint": r.mint,
                    "venue": "PUMP_AMM",
                    "quote_mint": r.quote_mint,
                    "quote_symbol": None,
                    "created_at": None,
                    "created_basis": None,
                    "status": "VERIFIED" if verified else r.status[:30],
                    "source_key": "local:observation",
                    "first_known_at": migrated or utc(r.updated_at),
                    "updated_at": now,
                    "is_fixture": r.is_fixture,
                },
                ["chain", "pool"],
                keep=(
                    "created_at",
                    "created_basis",
                    "quote_symbol",
                    "source_key",
                    "first_known_at",
                ),
            )
            await store.insert_new(
                session,
                m.markets,
                [
                    store.market_row(
                        r.mint,
                        origin="MIGRATION",
                        seen_at=migrated or utc(r.updated_at),
                        now=now,
                        fixture=r.is_fixture,
                    )
                ],
                ["chain", "mint"],
            )
            await store.add_origin(session, r.mint, "MIGRATION", migrated or utc(r.updated_at))
            values: dict[str, Any] = {"migrated_at": migrated}
            if verified:  # only a pool that was read replaces the curve as the market
                values.update(venue="PUMP_AMM", pool=r.pool)
            await session.execute(
                update(m.markets)
                .where(m.markets.c.chain == rules.CHAIN, m.markets.c.mint == r.mint)
                .values(**values)
            )
            touched.append(r.mint)
        if touched:
            await _count_pools(session, touched)
            await main_pool(session, touched)  # a larger pool a directory knows stays the market
            await mark_due(session, touched, now)
            newest = max(utc(r.updated_at) for r in rows)
            await store.set_checkpoint(session, "pools", newest, now)
    return touched


async def main_pool(session: AsyncSession, mints: Iterable[str]) -> None:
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


async def _count_pools(session: AsyncSession, mints: Iterable[str]) -> None:
    for mint in sorted(set(mints)):
        count = (
            await session.execute(
                select(func.count())
                .select_from(m.pools)
                .where(m.pools.c.chain == rules.CHAIN, m.pools.c.mint == mint)
            )
        ).scalar_one()
        await session.execute(
            update(m.markets)
            .where(m.markets.c.chain == rules.CHAIN, m.markets.c.mint == mint)
            .values(pools=int(count))
        )


async def mark_due(session: AsyncSession, mints: Iterable[str], now: datetime) -> None:
    names = sorted(set(mints))
    for start in range(0, len(names), 500):
        await session.execute(
            update(m.markets)
            .where(
                m.markets.c.chain == rules.CHAIN, m.markets.c.mint.in_(names[start : start + 500])
            )
            # One that waits longer keeps its place in the queue.
            .values(
                next_evaluation_at=case(
                    (m.markets.c.next_evaluation_at < now, m.markets.c.next_evaluation_at),
                    else_=now,
                )
            )
        )


# stream -> (table, column with the time a row arrived here)
STREAMS: Final[dict[str, tuple[Any, str]]] = {
    "trades": (t.trades, "imported_at"),
    "watches": (t.market_watches, "recorded_at"),
    "state_watches": (t.state_watches, "recorded_at"),
    "states": (t.market_states, "recorded_at"),
    "security": (t.market_security, "recorded_at"),
    "screens": (t.market_screens, "screened_at"),
    "snapshots": (m.snapshots, "recorded_at"),
    "bar_spans": (m.bar_spans, "known_at"),
}


async def collect_changes(
    sessions: async_sessionmaker[AsyncSession], now: datetime
) -> dict[str, int]:
    """Marks every market with new evidence as due, in the same transaction that
    moves the checkpoint: after a crash nothing is lost and nothing counts twice."""
    found: dict[str, int] = {}
    for stream, (table, column) in STREAMS.items():
        moment = table.c[column]
        async with sessions.begin() as session:
            position = await _position(session, stream)
            rows = (
                await session.execute(
                    select(table.c.mint, func.max(moment).label("newest"))
                    .where(table.c.chain == rules.CHAIN, moment > position)
                    .group_by(table.c.mint)
                )
            ).all()
            if not rows:
                continue
            mints = [r.mint for r in rows]
            if stream == "trades":
                await _add_traded(session, mints, now)
            await mark_due(session, mints, now)
            await store.set_checkpoint(session, stream, max(utc(r.newest) for r in rows), now)
            found[stream] = len(mints)
    return found


async def _add_traded(session: AsyncSession, mints: list[str], now: datetime) -> None:
    """Tokens known only because a wallet traded them (candidate path C)."""
    for start in range(0, len(mints), 500):
        part = mints[start : start + 500]
        known = set(
            (
                await session.execute(
                    select(m.markets.c.mint).where(
                        m.markets.c.chain == rules.CHAIN, m.markets.c.mint.in_(part)
                    )
                )
            ).scalars()
        )
        missing = [x for x in part if x not in known]
        if not missing:
            continue
        rows = await session.execute(
            select(
                t.trades.c.mint,
                func.min(t.trades.c.known_at).label("seen"),
                func.max(t.trades.c.curve_kind).label("kind"),
            )
            .where(t.trades.c.chain == rules.CHAIN, t.trades.c.mint.in_(missing))
            .group_by(t.trades.c.mint)
        )
        values = [
            store.market_row(
                r.mint,
                origin="WALLET_TRADES",
                seen_at=utc(r.seen),
                now=now,
                venue="PUMP_AMM" if r.kind == "PUMP_AMM" else "CURVE",
            )
            for r in rows
        ]
        await store.insert_new(session, m.markets, values, ["chain", "mint"])
