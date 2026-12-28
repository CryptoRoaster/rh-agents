"""What the observation writes and reads back: states, intervals, screens, pools."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.accounts import CurveFacts
from src.solana.wallets import sql as t
from src.solana.wallets.observe import policy, pools
from src.solana.wallets.store import insert_ignore

CHAIN: Final = "solana"
CURVE: Final = "CURVE"
AMM: Final = "PUMP_AMM"
SCREEN_KEEP: Final = timedelta(days=30)


def utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class State:
    """One observed state; `basis` NOTIFICATION, READ or JOURNAL."""

    mint: str
    venue: str
    slot: int
    known_at: datetime
    quote_effective: int
    base_effective: int
    quote_real: int
    base_real: int
    complete: bool = False
    basis: str = "NOTIFICATION"

    def row(self, source: str, now: datetime, fixture: bool) -> dict[str, Any]:
        # The same state seen by a notification and by a read is two rows: the
        # read is what an interval is checked against.
        text = "|".join(
            str(v)
            for v in (
                CHAIN,
                self.mint,
                self.venue,
                self.slot,
                self.quote_effective,
                self.base_effective,
                self.basis,
            )
        )
        return {
            "state_key": hashlib.sha256(text.encode()).hexdigest(),
            "chain": CHAIN,
            "mint": self.mint,
            "venue": self.venue,
            "slot": self.slot,
            "known_at": self.known_at,
            "quote_effective": self.quote_effective,
            "base_effective": self.base_effective,
            "quote_real": self.quote_real,
            "base_real": self.base_real,
            "complete": self.complete,
            "basis": self.basis,
            "source_key": source[:80],
            "recorded_at": now,
            "is_fixture": fixture,
        }


def curve_state(
    mint: str, facts: CurveFacts, *, slot: int, known_at: datetime, basis: str
) -> State:
    return State(
        mint,
        CURVE,
        slot,
        known_at,
        facts.virtual_quote_reserves,
        facts.virtual_token_reserves,
        facts.real_quote_reserves,
        facts.real_token_reserves,
        facts.complete,
        basis,
    )


def amm_state(mint: str, state: pools.PoolState, *, known_at: datetime, basis: str) -> State:
    return State(
        mint,
        AMM,
        state.slot,
        known_at,
        state.quote,
        state.base,
        state.quote_vault,
        state.base,
        False,
        basis,
    )


async def add_states(
    session: AsyncSession, found: Sequence[State], source: str, now: datetime, *, fixture: bool
) -> int:
    new = 0
    for item in found:
        new += await insert_ignore(
            session, t.market_states, item.row(source, now, fixture), ["state_key"]
        )
    return new


async def add_state_watch(
    session: AsyncSession,
    *,
    mint: str,
    venue: str,
    stage: str,
    source: str,
    start: datetime,
    end: datetime,
    reason: str,
    messages: int,
    received: int,
    states: int,
    now: datetime,
    fixture: bool,
) -> bool:
    key = hashlib.sha256(f"{CHAIN}|{mint}|{venue}|{source}|{start.isoformat()}".encode())
    return await insert_ignore(
        session,
        t.state_watches,
        {
            "watch_key": key.hexdigest(),
            "chain": CHAIN,
            "mint": mint,
            "venue": venue,
            "stage": stage,
            "source_key": source[:80],
            "subscribed_at": start,
            "ended_at": end,
            "end_reason": reason[:40],
            "messages": messages,
            "bytes": received,
            "states": states,
            "recorded_at": now,
            "is_fixture": fixture,
        },
        ["watch_key"],
    )


# --------------------------------------------------------------------------- markets


async def candidates(
    session: AsyncSession, now: datetime, *, fixture: bool
) -> list[policy.Candidate]:
    dm, ms = t.discovery_markets, t.market_screens
    last = (
        select(ms.c.mint, func.max(ms.c.screened_at).label("at"))
        .where(ms.c.screened_at >= now - timedelta(days=2))
        .group_by(ms.c.mint)
        .subquery()
    )
    rows = await session.execute(
        select(
            dm.c.mint,
            dm.c.curve,
            dm.c.curve_kind,
            dm.c.state,
            dm.c.first_seen_at,
            dm.c.last_trade_at,
            last.c.at,
        )
        .outerjoin(last, last.c.mint == dm.c.mint)
        .where(
            dm.c.chain == CHAIN,
            dm.c.curve.is_not(None),
            dm.c.is_fixture.is_(fixture),
            dm.c.first_seen_at >= now - timedelta(days=2),
        )
    )
    return [
        policy.Candidate(
            r.mint,
            r.curve,
            r.curve_kind,
            r.state,
            utc(r.first_seen_at),
            None if r.last_trade_at is None else utc(r.last_trade_at),
            None if r.at is None else utc(r.at),
        )
        for r in rows.all()
    ]


async def active_markets(
    session: AsyncSession, watching: Sequence[str], now: datetime, *, fixture: bool
) -> list[policy.Active]:
    """Markets with stream trades in the last hour, and watched ones a screen
    found LIVE before their first recorded trade."""
    tr, dm, ms = t.trades, t.discovery_markets, t.market_screens
    since = now - timedelta(seconds=policy.HORIZON_SECONDS)
    rows = await session.execute(
        select(
            tr.c.mint, tr.c.event_time, tr.c.real_quote_reserves, tr.c.real_token_reserves,
            tr.c.curve_kind,
        )
        .where(
            tr.c.chain == CHAIN,
            tr.c.event_time >= since,
            tr.c.source_key.like("stream:%"),
            tr.c.is_fixture.is_(fixture),
        )
        .order_by(tr.c.slot, tr.c.event_index)
    )  # fmt: skip
    newest: dict[str, Any] = {r.mint: r for r in rows.all()}
    wanted = sorted({*newest, *watching})
    if not wanted:
        return []
    markets = {
        r.mint: r
        for r in (
            await session.execute(
                select(dm.c.mint, dm.c.curve, dm.c.creator, dm.c.curve_kind).where(
                    dm.c.chain == CHAIN, dm.c.mint.in_(wanted), dm.c.curve.is_not(None)
                )
            )
        ).all()
    }
    screens = {
        r.mint: r
        for r in (
            await session.execute(
                select(ms.c.mint, ms.c.screened_at, ms.c.quote_real)
                .where(
                    ms.c.mint.in_(wanted),
                    ms.c.result == policy.LIVE,
                    ms.c.screened_at >= now - timedelta(seconds=policy.SCREEN_VALID_SECONDS),
                )
                .order_by(ms.c.screened_at)
            )
        ).all()
    }
    # The trade that completed a curve may be missing: a noted migration is enough.
    migrated = set(
        (
            await session.execute(
                select(t.market_pools.c.mint).where(t.market_pools.c.mint.in_(wanted))
            )
        ).scalars()
    )
    found = []
    for mint, market in markets.items():
        trade, screen = newest.get(mint), screens.get(mint)
        if trade is not None:
            found.append(
                policy.Active(
                    mint,
                    market.curve,
                    trade.curve_kind,
                    int(trade.real_quote_reserves),
                    utc(trade.event_time),
                    mint in watching,
                    market.creator,
                    int(trade.real_token_reserves) == 0 or mint in migrated,
                )
            )
        elif screen is not None and mint in watching:
            found.append(
                policy.Active(
                    mint,
                    market.curve,
                    "STANDARD",
                    int(screen.quote_real or 0),
                    utc(screen.screened_at),
                    True,
                    market.creator,
                    mint in migrated,
                )
            )
    return found


async def readings_today(
    session: AsyncSession, mints: Sequence[str], now: datetime
) -> dict[str, tuple[int, datetime]]:
    ms = t.market_security
    start = datetime(now.year, now.month, now.day, tzinfo=UTC)
    rows = await session.execute(
        select(ms.c.mint, func.count(), func.max(ms.c.known_at))
        .where(ms.c.mint.in_(list(mints)), ms.c.known_at >= start - timedelta(hours=1))
        .group_by(ms.c.mint)
    )
    return {r[0]: (int(r[1]), utc(r[2])) for r in rows.all()}


async def creator_risks(session: AsyncSession, creator: str | None) -> dict[str, Any]:
    """What the wallet memory already holds about the creator. Hints, not proof."""
    if creator is None:
        return {"creator": "UNKNOWN"}
    dm, rm, rh = t.discovery_markets, t.relation_members, t.relation_hints
    launches = await session.scalar(
        select(func.count()).select_from(dm).where(dm.c.creator == creator)
    )
    kinds = (
        await session.execute(
            select(rh.c.kind)
            .join(rm, rm.c.hint_key == rh.c.hint_key)
            .where(rm.c.address == creator, rh.c.current.is_(True))
            .distinct()
        )
    ).scalars()
    return {"launches_seen": int(launches or 0), "relation_hints": sorted(kinds.all())}


# --------------------------------------------------------------------------- screens


async def add_screen(
    session: AsyncSession,
    mint: str,
    *,
    now: datetime,
    slot: int,
    result: str,
    quote_real: int | None,
    fixture: bool,
) -> None:
    ms = t.market_screens
    before = (
        await session.execute(
            select(ms.c.quote_real)
            .where(ms.c.chain == CHAIN, ms.c.mint == mint, ms.c.screened_at < now)
            .order_by(ms.c.screened_at.desc())
            .limit(1)
        )
    ).first()
    await insert_ignore(
        session,
        ms,
        {
            "chain": CHAIN,
            "mint": mint,
            "screened_at": now,
            "slot": slot,
            "result": result,
            "quote_real": quote_real,
            "changed": None
            if before is None or before[0] is None or quote_real is None
            else int(before[0]) != quote_real,
            "is_fixture": fixture,
        },
        ["chain", "mint", "screened_at"],
    )


async def prune_screens(session: AsyncSession, now: datetime) -> None:
    await session.execute(
        delete(t.market_screens).where(t.market_screens.c.screened_at < now - SCREEN_KEEP)
    )


async def screened(sessions: async_sessionmaker[AsyncSession], now: datetime) -> dict[str, str]:
    """mint: the newest valid screen result (for the discovery's FRESH order)."""
    ms = t.market_screens
    async with sessions() as session:
        rows = await session.execute(
            select(ms.c.mint, ms.c.result)
            .where(ms.c.screened_at >= now - timedelta(seconds=policy.SCREEN_VALID_SECONDS))
            .order_by(ms.c.screened_at)
        )
        return {r.mint: r.result for r in rows.all()}


# --------------------------------------------------------------------------- pools


async def note_migration(
    session: AsyncSession, mint: str, curve: str, now: datetime, *, fixture: bool
) -> bool:
    return await insert_ignore(
        session,
        t.market_pools,
        {
            "chain": CHAIN,
            "mint": mint,
            "curve": curve,
            "pool": pools.canonical_pool(mint),
            "status": pools.UNKNOWN,
            "migration_known_at": now,
            "attempts": 0,
            "next_read_at": now,
            "facts": {},
            "updated_at": now,
            "is_fixture": fixture,
        },
        ["chain", "mint"],
    )


async def pool_rows(session: AsyncSession, now: datetime) -> list[Any]:
    """Pools of markets that migrated within the observation horizon."""
    mp = t.market_pools
    rows = await session.execute(
        select(mp)
        .where(mp.c.migration_known_at >= now - timedelta(seconds=policy.HORIZON_SECONDS))
        .order_by(mp.c.migration_known_at.desc())
    )
    return list(rows.all())


async def set_pool(session: AsyncSession, mint: str, now: datetime, **values: Any) -> None:
    await session.execute(
        update(t.market_pools)
        .where(t.market_pools.c.chain == CHAIN, t.market_pools.c.mint == mint)
        .values(updated_at=now, **values)
    )


BUMP_LOCK: Final = 8_112_028


async def bump(session: AsyncSession, now: datetime, **counts: int) -> None:
    """The day's counters in `wi_research_state` (what was reserved and seen)."""
    key = "observe_days"
    rs = t.research_state
    if session.get_bind().dialect.name == "postgresql":
        # The passes and the stream count at the same time: one after the other.
        await session.execute(select(func.pg_advisory_xact_lock(BUMP_LOCK)))
    value = (await session.execute(select(rs.c.value).where(rs.c.key == key))).scalar()
    days: dict[str, dict[str, int]] = dict(value) if isinstance(value, Mapping) else {}
    today = dict(days.get(now.date().isoformat()) or {})
    for name, count in counts.items():
        today[name] = int(today.get(name, 0)) + count
    days[now.date().isoformat()] = today
    kept = dict(sorted(days.items())[-60:])
    await session.execute(delete(rs).where(rs.c.key == key))
    await session.execute(insert(rs).values(key=key, value=kept, updated_at=now))
