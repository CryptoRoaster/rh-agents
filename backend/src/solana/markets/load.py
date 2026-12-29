"""The database's knowledge about a batch of markets, as `evaluate.Facts`. Reads only.

Everything about trades, observation, account states, security, wallets and
signals comes from the existing `wi_` tables: there is no second copy of a
trade, no second wallet register and no second FIFO.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.markets import money, risk, rules
from src.solana.markets import sql as m
from src.solana.markets.activity import Bar, Change, Coverage, Trade
from src.solana.markets.evaluate import Context, Facts, Reading, Snapshot
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

CHAIN: Final = rules.CHAIN
PUMP_DECIMALS: Final = 6
MAX_TRADES: Final = 60_000  # of one batch; more are read in smaller batches


def _price(quote: Any, tokens: Any) -> float | None:
    """SOL per token from reserves (pump.fun tokens have six decimals)."""
    if not tokens:
        return None
    return float(quote) / 1e9 / (float(tokens) / 10**PUMP_DECIMALS)


async def context(session: AsyncSession, as_of: datetime) -> Context:
    prices = [
        money.Price(r.quote_mint, r.usd, utc(r.at), utc(r.known_at), r.source_key)
        for r in await session.execute(
            select(m.prices).where(
                m.prices.c.known_at <= as_of, m.prices.c.known_at > as_of - rules.HISTORY
            )
        )
    ]
    hints = [
        {
            "hint_key": r.hint_key,
            "kind": r.kind,
            "category": r.category,
            "members": list(r.members),
            "strength": r.strength,
            "counter": r.counter,
            "known_at": utc(r.first_seen_at),
            "last_seen_at": utc(r.last_seen_at).isoformat(),
        }
        for r in await session.execute(
            select(t.relation_hints).where(t.relation_hints.c.current.is_(True))
        )
    ]
    wa = t.wallet_analytics
    observed = (
        await session.execute(
            select(wa.c.address).where(wa.c.watch_state.in_(rules.OBSERVED_STATES))
        )
    ).scalars()
    active = t.wallet_activity
    bots = [
        r.address
        for r in await session.execute(select(active.c.address, active.c.bot_flags))
        if r.bot_flags
    ]
    return Context(money.Prices(prices), hints, frozenset(observed), frozenset(bots))


async def parts(session: AsyncSession, mints: Sequence[str], as_of: datetime) -> list[list[str]]:
    """The batch in parts of at most `MAX_TRADES` trades; a larger market is read alone."""
    tt = t.trades
    rows = await session.execute(
        select(tt.c.mint, func.count().label("trades"))
        .where(tt.c.chain == CHAIN, tt.c.mint.in_(mints), tt.c.event_time > as_of - rules.HISTORY)
        .group_by(tt.c.mint)
    )
    sizes = {r.mint: int(r.trades) for r in rows}
    found: list[list[str]] = []
    room = 0
    for mint in mints:
        size = sizes.get(mint, 0)
        if not found or size > room:
            found.append([])
            room = MAX_TRADES
        found[-1].append(mint)
        room -= size
    return found


async def facts(session: AsyncSession, mints: Sequence[str], as_of: datetime) -> dict[str, Facts]:
    """What is known now. `as_of` is the present: the register's own fields (pools,
    watch state, wallet lists) keep no history, so this never rebuilds a past moment."""
    since = as_of - rules.HISTORY
    found: dict[str, Facts] = {}
    for r in await session.execute(
        select(m.markets).where(m.markets.c.chain == CHAIN, m.markets.c.mint.in_(mints))
    ):
        found[r.mint] = Facts(
            mint=r.mint,
            first_seen_at=utc(r.first_seen_at),
            created_at=None if r.token_created_at is None else utc(r.token_created_at),
            created_basis=r.token_created_basis,
            pool_created_at=None if r.pool_created_at is None else utc(r.pool_created_at),
            migrated_at=None if r.migrated_at is None else utc(r.migrated_at),
            creator=r.creator,
        )
    dm = t.discovery_markets
    for r in await session.execute(
        select(dm.c.mint, dm.c.curve_kind, dm.c.state).where(
            dm.c.chain == CHAIN, dm.c.mint.in_(mints)
        )
    ):
        if r.mint in found:
            found[r.mint].curve_kind = r.curve_kind
            found[r.mint].watching = r.state == "WATCHING"
    await _trades(session, found, mints, since)
    await _coverage(session, found, mints, since)
    await _states(session, found, mints, since)
    await _directory(session, found, mints, since)
    await _security(session, found, mints)
    await _signals(session, found, mints)
    return found


async def _trades(
    session: AsyncSession, found: dict[str, Facts], mints: Sequence[str], since: datetime
) -> None:
    tt = t.trades
    rows = await session.execute(
        select(
            tt.c.mint,
            tt.c.event_time,
            tt.c.side,
            tt.c.quote_amount,
            tt.c.token_amount,
            tt.c.wallet,
            tt.c.known_at,
            tt.c.quote_mint,
            tt.c.slot,
            tt.c.signature,
            tt.c.curve_kind,
            tt.c.virtual_quote_reserves,
            tt.c.virtual_token_reserves,
            tt.c.real_quote_reserves,
        ).where(tt.c.chain == CHAIN, tt.c.mint.in_(mints), tt.c.event_time > since)
    )
    for r in rows:
        market = found.get(r.mint)
        if market is None:
            continue
        curve = r.curve_kind in ("STANDARD", "MAYHEM")
        sol = r.quote_mint is None
        at, known = utc(r.event_time), utc(r.known_at)
        market.trades.append(
            Trade(
                at=at,
                side=r.side,
                quote=int(r.quote_amount),
                tokens=int(r.token_amount),
                trader=r.wallet,
                known_at=known,
                quote_mint=r.quote_mint or WRAPPED_SOL_MINT,
                # A recorded PumpSwap trade proves no pool state (strategy research, C8).
                price=_price(r.virtual_quote_reserves, r.virtual_token_reserves)
                if curve and sol
                else None,
                slot=int(r.slot),
                signature=r.signature,
            )
        )
        if r.curve_kind == "MAYHEM":
            market.curve_kind = "MAYHEM"
        if curve and sol:
            market.readings.append(Reading(at, known, "CURVE", int(r.real_quote_reserves), "TRADE"))


async def _coverage(
    session: AsyncSession, found: dict[str, Facts], mints: Sequence[str], since: datetime
) -> None:
    for table, basis in ((t.market_watches, "TRADES"), (t.state_watches, "STATES")):
        for r in await session.execute(
            select(
                table.c.mint, table.c.subscribed_at, table.c.ended_at, table.c.recorded_at
            ).where(table.c.chain == CHAIN, table.c.mint.in_(mints), table.c.ended_at > since)
        ):
            if r.mint in found:
                found[r.mint].coverage.append(
                    Coverage(utc(r.subscribed_at), utc(r.ended_at), utc(r.recorded_at), basis)
                )


async def _states(
    session: AsyncSession, found: dict[str, Facts], mints: Sequence[str], since: datetime
) -> None:
    ms = t.market_states
    previous: dict[tuple[str, str], tuple[int, int]] = {}
    for r in await session.execute(
        select(ms)
        .where(ms.c.chain == CHAIN, ms.c.mint.in_(mints), ms.c.known_at > since)
        .order_by(ms.c.mint, ms.c.venue, ms.c.slot, ms.c.known_at)
    ):
        market = found.get(r.mint)
        if market is None:
            continue
        at, pool = utc(r.known_at), r.venue == "PUMP_AMM"
        quote, base = int(r.quote_effective), int(r.base_effective)
        key = (r.mint, r.venue)
        price = _price(quote, base)
        # A read only shows a state; a notification that changed it shows a trade.
        moved = previous.get(key) not in (None, (quote, base))
        if moved and r.basis == "NOTIFICATION":
            market.changes.append(Change(at, at, price, None))
        previous[key] = (quote, base)
        value = 2 * quote if pool else int(r.quote_real)
        market.readings.append(Reading(at, at, r.venue, value, r.basis))
    sc = t.market_screens
    for r in await session.execute(
        select(sc.c.mint, sc.c.screened_at, sc.c.quote_real, sc.c.result).where(
            sc.c.chain == CHAIN, sc.c.mint.in_(mints), sc.c.screened_at > since
        )
    ):
        if r.mint not in found:
            continue
        at = utc(r.screened_at)
        if r.quote_real is None or r.result in ("COMPLETE", "ABSENT", "UNSUPPORTED"):
            found[r.mint].looks.append(at)
        else:
            found[r.mint].readings.append(Reading(at, at, "CURVE", int(r.quote_real), "SCREEN"))


def _number(value: Any) -> float | None:
    return None if value is None else float(value)


async def _directory(
    session: AsyncSession, found: dict[str, Facts], mints: Sequence[str], since: datetime
) -> None:
    pools: dict[str, list[Any]] = defaultdict(list)
    for r in await session.execute(
        select(m.pools).where(m.pools.c.chain == CHAIN, m.pools.c.mint.in_(mints))
    ):
        pools[r.mint].append(r)
    main: dict[str, str] = {}
    for mint, items in pools.items():
        if mint not in found:
            continue
        found[mint].pools = len(items)
        known = [i for i in items if i.liquidity_usd is not None]
        if known:
            best = max(known, key=lambda i: (i.liquidity_usd, i.pool))
            total = sum(i.liquidity_usd for i in known)
            main[mint] = best.pool
            found[mint].main_pool_share = best.liquidity_usd / total if total else None
    for r in await session.execute(
        select(m.snapshots).where(
            m.snapshots.c.chain == CHAIN,
            m.snapshots.c.mint.in_(mints),
            m.snapshots.c.known_at > since,
        )
    ):
        # One market per token: the figures of its largest pool, never a sum of two.
        if r.mint in found and main.get(r.mint, r.pool) == r.pool:
            found[r.mint].snapshots.append(
                Snapshot(
                    utc(r.observed_at),
                    utc(r.known_at),
                    r.pool,
                    _number(r.liquidity_usd),
                    _number(r.price_usd),
                    dict(r.windows),
                    r.source_key,
                )
            )
    for r in await session.execute(
        select(m.bars).where(
            m.bars.c.chain == CHAIN, m.bars.c.mint.in_(mints), m.bars.c.start > since
        )
    ):
        if r.mint in found and main.get(r.mint, r.pool) == r.pool:
            found[r.mint].bars.append(
                Bar(
                    utc(r.start),
                    float(r.open),
                    float(r.high),
                    float(r.low),
                    float(r.close),
                    float(r.volume_usd),
                    utc(r.known_at),
                )
            )
    spans = m.bar_spans
    for r in await session.execute(
        select(spans).where(spans.c.chain == CHAIN, spans.c.mint.in_(mints), spans.c.end > since)
    ):
        if r.mint in found and main.get(r.mint, r.pool) == r.pool:
            found[r.mint].coverage.append(
                Coverage(utc(r.start), utc(r.end), utc(r.known_at), "DIRECTORY")
            )


async def _security(session: AsyncSession, found: dict[str, Facts], mints: Sequence[str]) -> None:
    sec = t.market_security
    for r in await session.execute(select(sec).where(sec.c.chain == CHAIN, sec.c.mint.in_(mints))):
        market = found.get(r.mint)
        if market is None:
            continue
        known, body = utc(r.known_at), dict(r.facts or {})
        market.security.append(
            risk.Security(r.verdict, known, list(r.reasons or ()), body, r.source_key)
        )
        real = (body.get("market") or {}).get("real_sol")
        if real is not None and not (body.get("market") or {}).get("complete"):
            market.readings.append(Reading(known, known, "CURVE", int(real), "SECURITY_READ"))


async def _signals(session: AsyncSession, found: dict[str, Facts], mints: Sequence[str]) -> None:
    rs = t.research_signals
    for r in await session.execute(
        select(
            rs.c.mint,
            func.count().label("total"),
            # an entry after 30 s and an exit 60 s later, both proven (the primary case)
            func.count()
            .filter(rs.c.outcomes[("x", "T60", "30", "s")].as_string() == "PRICED")
            .label("priced"),
        )
        .where(rs.c.mint.in_(mints))
        .group_by(rs.c.mint)
    ):
        if r.mint in found:
            found[r.mint].signals = int(r.total)
            found[r.mint].signals_priced = int(r.priced)
