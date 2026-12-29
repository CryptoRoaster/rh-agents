"""Reads the wallet memory, never writes it. Bounded, few markets at a time."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.signals import marketport
from src.solana.signals.measure import Hint, Subject
from src.solana.wallets import sql as t
from src.solana.wallets.exits import runner as exits
from src.solana.wallets.research import rules as research
from src.solana.wallets.research import runner as base
from src.solana.wallets.research.history import WalletHistory, utc
from src.solana.wallets.research.tape import Security

EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
COMMIT_LAG: Final = timedelta(minutes=2)
STRATEGY_VARIANTS: Final = {"A2": "A", "B3_60": "B", "C": "C"}
BASELINES: Final = ("A1", "A2_CONTROL", "M", "RANDOM", "FIRST_SECURE")
CHANGES: Final[dict[str, Any]] = {
    "trade": (t.trades.c.mint, t.trades.c.imported_at),
    "signal": (t.research_signals.c.mint, t.research_signals.c.updated_at),
    "watch": (t.market_watches.c.mint, t.market_watches.c.recorded_at),
    "security": (t.market_security.c.mint, t.market_security.c.recorded_at),
    "pool": (t.market_pools.c.mint, t.market_pools.c.updated_at),
    "state": (t.market_states.c.mint, t.market_states.c.recorded_at),
    "state_watch": (t.state_watches.c.mint, t.state_watches.c.recorded_at),
}


def moment(value: Any) -> datetime:
    return utc(datetime.fromisoformat(str(value))) if value else EPOCH


async def changed(
    session: AsyncSession, marks: Mapping[str, str], now: datetime
) -> tuple[set[str], dict[str, str]]:
    """The markets with new evidence since the marks, and the next marks. The last two
    minutes are looked at again: a row is stamped before it is committed."""
    found: set[str] = set()
    fresh: dict[str, str] = {}
    for key, (mint, stamp) in CHANGES.items():
        newest = await session.scalar(select(func.max(stamp)))
        since = moment(marks.get(key))
        fresh[key] = (EPOCH if newest is None else min(utc(newest), now - COMMIT_LAG)).isoformat()
        rows = await session.execute(select(mint).where(stamp > since).distinct())
        found |= {str(m) for m in rows.scalars()}
    return found, fresh


async def newest_activity(session: AsyncSession) -> dict[str, datetime | None]:
    """How fresh the recording is, for the display."""
    out: dict[str, datetime | None] = {}
    for key, column in (
        ("trade", t.trades.c.event_time),
        ("launch", t.discovery_markets.c.first_seen_at),
        ("security", t.market_security.c.known_at),
    ):
        found = await session.scalar(select(func.max(column)))
        out[key] = None if found is None else utc(found)
    return out


@dataclass
class Loaded:
    subjects: dict[str, Subject]
    signals: dict[str, list[Any]]
    readings: dict[str, list[Security]]
    market: marketport.Book
    amm: dict[str, int]
    fixtures: set[str]


async def hints(session: AsyncSession) -> list[Hint]:
    """Every relation ever found, with the moment it was: also one that is not repeated
    by the newest pass had been known until then."""
    rh = t.relation_hints
    rows = await session.execute(select(rh.c.kind, rh.c.members, rh.c.first_seen_at))
    return [
        Hint(r.kind, tuple(sorted(str(m) for m in r.members)), utc(r.first_seen_at)) for r in rows
    ]


async def conspicuous(session: AsyncSession) -> tuple[str, ...]:
    """The largest group of wallets that bought in the same slots, as it is now."""
    rh = t.relation_hints
    row = (
        await session.execute(
            select(rh.c.members)
            .where(rh.c.kind == "SAME_SLOT_BUYS", rh.c.current.is_(True))
            .order_by(rh.c.member_count.desc(), rh.c.hint_key)
            .limit(1)
        )
    ).scalar()
    return tuple(sorted(str(m) for m in row or []))


async def load(session: AsyncSession, mints: Sequence[str], known: Sequence[Hint]) -> Loaded:
    batch = await exits.load(session, mints)
    rs, wl = t.research_signals, t.launches
    signals: dict[str, list[Any]] = defaultdict(list)
    for row in await session.execute(
        select(rs)
        .where(
            rs.c.mint.in_(mints),
            rs.c.protocol == research.PROTOCOL,
            rs.c.variant.in_([*STRATEGY_VARIANTS, *BASELINES]),
        )
        .order_by(rs.c.signal_at, rs.c.signal_key)
    ):
        signals[row.mint].append(row)
    launches = {
        r.mint: r
        for r in await session.execute(
            select(
                wl.c.mint,
                wl.c.launched_at,
                wl.c.creator_address,
                wl.c.launched_at_basis,
                wl.c.first_known_at,
                wl.c.updated_at,
            ).where(wl.c.mint.in_(mints))
        )
    }
    market = await marketport.load(session, mints)
    histories = base._histories(batch.base)
    out = Loaded({}, signals, {}, market, {}, set())
    for mint in mints:
        rows = batch.base.trades.get(mint) or []
        if not rows:
            continue
        out.subjects[mint] = _subject(mint, batch, histories, known, launches.get(mint))
        out.readings[mint] = sorted(batch.base.security.get(mint, []), key=lambda r: r.known_at)
        out.amm[mint] = out.subjects[mint].tape.amm_trades
    marked = await session.execute(
        select(t.trades.c.mint)
        .where(t.trades.c.mint.in_(mints), t.trades.c.is_fixture.is_(True))
        .distinct()
    )
    out.fixtures |= {str(m) for m in marked.scalars()}
    return out


def _subject(
    mint: str,
    batch: exits.Batch,
    histories: Mapping[str, WalletHistory],
    known: Sequence[Hint],
    launch: Any,
) -> Subject:
    evidence = exits.evidence_of(mint, batch)
    found = batch.base.markets.get(mint)
    readings = batch.base.security.get(mint, [])
    # Each with the moment it was here: a launch record has none of its own for the
    # creator, so its last change is the latest it can have been.
    named: list[tuple[datetime, str]] = []
    if found is not None and found.creator:
        named.append((utc(found.first_seen_at), str(found.creator)))
    if launch is not None and launch.creator_address:
        named.append((utc(launch.updated_at), str(launch.creator_address)))
    named += [(r.known_at, str(r.facts["creator"])) for r in readings if r.facts.get("creator")]
    creator_known_at, creator = min(named, default=(None, None))
    evidence.tape.creator = creator
    launched = basis = launch_known_at = None
    if found is not None and str(found.source).endswith("NEW_TOKEN"):
        launched, basis = utc(found.first_seen_at), "LAUNCH_FEED"
        launch_known_at = launched
    elif launch is not None and launch.launched_at is not None:
        launched, basis = utc(launch.launched_at), launch.launched_at_basis or "LAUNCH_RECORD"
        launch_known_at = utc(launch.first_known_at)
    rows = batch.base.trades[mint]
    traders = {str(r["wallet"]) for r in rows}
    pool = batch.pools.get(mint)
    return Subject(
        evidence,
        {w: histories[w] for w in traders if w in histories},
        known,
        known={(str(r["signature"]), int(r["event_index"])): utc(r["known_at"]) for r in rows},
        times=[(utc(r["event_time"]), utc(r["known_at"])) for r in rows],
        launched_at=launched,
        launch_basis=basis,
        first_seen_at=min(utc(r["event_time"]) for r in rows),
        pool=None if pool is None else getattr(pool, "pool", None),
        migrated_at=evidence.completed_at,
        creator_known_at=creator_known_at,
        launch_known_at=launch_known_at,
    )
