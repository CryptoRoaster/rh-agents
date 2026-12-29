"""The link to the Wallet Intelligence: one trade table, one register, one queue.

- A market observation stores its trades through the discovery's own `ingest`:
  the primary key (chain, signature, event) makes a trade that is already known
  a no-op, and the existing register and FIFO see it exactly once.
- Interesting wallets are only noted here. The existing intake decides on its
  own budget and order whether it fetches a history; a note moves nobody ahead.
- While the enrichment has more than a week of work, nothing is noted at all.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import rules, store
from src.solana.markets import sql as m
from src.solana.wallets import sql as t
from src.solana.wallets.enrichment import OPEN_STATES
from src.solana.wallets.research.history import utc

if TYPE_CHECKING:
    from src.solana.live.tradestream import StreamTrade

DAY_NOTES: Final = 20
OPEN_NOTES: Final = 100
MAX_BACKLOG_DAYS: Final = 7.0
KEY: Final = "wallet_notes"
KNOWN: Final = ("QUEUED", "IN_ANALYSIS", "DONE")
REASONS: Final[dict[str, str]] = {
    "OLDER_MARKET": "handelt Token, die älter als 24 Stunden sind",
    "SEVERAL_OLDER_MARKETS": "handelt mehrere ältere Token",
    "REPEATED_TRADES": "mehrere belegte Trades",
    "BUYS_AND_SELLS": "Käufe und Verkäufe belegt",
}


async def record(
    sessions: async_sessionmaker[AsyncSession],
    found: Sequence[StreamTrade],
    *,
    run: str,
    now: datetime,
    fixture: bool = False,
) -> Any:
    """Trades of a market observation, into the existing trade table and register."""
    from src.solana.wallets.discovery import ingest
    from src.solana.wallets.store import SourceSpec

    source = SourceSpec(
        source_key=f"stream:market-intelligence:{run}"[:80],
        kind="STREAM_LIVE",
        label="Market Intelligence",
        fingerprint=run,
        provenance={"component": "market-intelligence", "run": run},
        is_fixture=fixture,
    )
    return await ingest(
        sessions,
        found,
        source=source,
        now=now,
        fixture=fixture,
        day_source="MARKET_INTELLIGENCE",
        markets=False,
    )


async def backlog_days(session: AsyncSession, now: datetime) -> float | None:
    """How long the existing enrichment needs for its open items at its recent pace."""
    items = t.enrichment_items
    waiting = (
        await session.execute(
            select(func.count()).select_from(items).where(items.c.state.in_(OPEN_STATES))
        )
    ).scalar_one()
    done = (
        await session.execute(
            select(func.count())
            .select_from(items)
            .where(items.c.state == "DONE", items.c.updated_at > now - timedelta(days=1))
        )
    ).scalar_one()
    if not waiting:
        return 0.0
    return round(int(waiting) / int(done), 1) if done else None


async def note_wallets(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    day_notes: int = DAY_NOTES,
    fixture: bool = False,
) -> dict[str, Any]:
    """Wallets that traded markets older than a day, with the reasons. Bounded, idempotent."""
    async with sessions.begin() as session:
        backlog = await backlog_days(session, now)
        wa, table = t.wallet_activity, m.wallet_notes
        settled = select(wa.c.address).where(wa.c.analysis_state.in_(KNOWN))
        await session.execute(
            update(table)
            .where(table.c.state == "NOTED", table.c.address.in_(settled))
            .values(state="KNOWN", updated_at=now)
        )
        today = datetime(now.year, now.month, now.day, tzinfo=now.tzinfo)
        noted = (
            await session.execute(
                select(func.count()).select_from(table).where(table.c.noted_at >= today)
            )
        ).scalar_one()
        waiting = (
            await session.execute(
                select(func.count()).select_from(table).where(table.c.state == "NOTED")
            )
        ).scalar_one()
        room = max(0, min(day_notes - int(noted), OPEN_NOTES - int(waiting)))
        result: dict[str, Any] = {
            "at": now.isoformat(),
            "backlog_days": backlog,
            "noted_today": int(noted),
            "waiting": int(waiting),
            "added": 0,
            "state": "OK",
        }
        if backlog is None or backlog > MAX_BACKLOG_DAYS:
            result["state"] = "HELD_BACKLOG"
        elif room == 0:
            result["state"] = "DAY_LIMIT"
        else:
            result["added"] = await _add(session, now, room, fixture)
        await store.set_state(session, KEY, result, now)
    return result


async def _add(session: AsyncSession, now: datetime, room: int, fixture: bool) -> int:
    tt, wa = t.trades, t.wallet_activity
    rows = await session.execute(
        select(
            tt.c.wallet,
            tt.c.mint,
            tt.c.side,
            tt.c.event_time,
            m.markets.c.token_created_at,
            m.markets.c.first_seen_at,
        )
        .join(m.markets, m.markets.c.mint == tt.c.mint)
        .join(wa, wa.c.address == tt.c.wallet)
        .where(
            tt.c.event_time > now - rules.HISTORY,
            wa.c.analysis_state.not_in(KNOWN),
            wa.c.address_kind == "SIGNING_KEY",
            wa.c.is_fixture.is_(fixture),
        )
    )
    older: dict[str, set[str]] = defaultdict(set)
    sides: dict[str, set[str]] = defaultdict(set)
    count: dict[str, int] = defaultdict(int)
    for r in rows:
        since = utc(r.token_created_at or r.first_seen_at)
        count[r.wallet] += 1
        sides[r.wallet].add(r.side)
        if (utc(r.event_time) - since).total_seconds() >= rules.OLDER_MIN_AGE:
            older[r.wallet].add(r.mint)
    bots = {
        r.address
        for r in await session.execute(select(wa.c.address, wa.c.bot_flags))
        if r.bot_flags
    }
    ranked = []
    for wallet, mints in older.items():
        if wallet in bots:
            continue
        reasons = ["OLDER_MARKET"]
        weight = 2
        if len(mints) >= 2:
            reasons.append("SEVERAL_OLDER_MARKETS")
            weight += 2
        if count[wallet] >= 3:
            reasons.append("REPEATED_TRADES")
            weight += 1
        if len(sides[wallet]) == 2:
            reasons.append("BUYS_AND_SELLS")
            weight += 1
        ranked.append((-weight, wallet, reasons, sorted(mints)[:10]))
    values = [
        {
            "chain": rules.CHAIN,
            "address": wallet,
            "noted_at": now,
            "weight": -weight,
            "reasons": reasons,
            "markets": mints,
            "state": "NOTED",
            "updated_at": now,
            "is_fixture": fixture,
        }
        for weight, wallet, reasons, mints in sorted(ranked)
    ]
    known = set((await session.execute(select(m.wallet_notes.c.address))).scalars())
    fresh = [v for v in values if v["address"] not in known][:room]
    return await store.insert_new(session, m.wallet_notes, fresh, ["chain", "address"])
