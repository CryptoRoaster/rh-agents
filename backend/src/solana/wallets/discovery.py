"""The continuous wallet discovery (RH-CONTINUOUS-WALLET-DISCOVERY-01).

Markets are observed to find wallets, not to trade: nothing here quotes,
prices, values or orders anything.

    launch feed (PumpPortal subscribeNewToken, free, no key)
    → market recorded (`wi_discovery_markets`, CANDIDATE)
    → market selection (`pick`): rewatch productive known markets, fresh
      launches, a seeded comparison sample; Mayhem curves at most
      `MAYHEM_SLOTS` of the slots
    → Helius `logsSubscribe` mentioning the selected curves (one connection,
      several subscriptions; consumer DISCOVERY, one ledger reservation per
      connection of at most `SESSION_BYTES`)
    → pump.fun TradeEvents decoded from the program's own log
      (`trades.decode_notification`, the journal import's decoder)
    → `ingest`: `wi_trades` (idempotent), trader registered, activity rebuilt
      (`register.refresh_activity`), market and day counters updated
    → the controller's intake (`register.admit`) takes ranked wallets into the
      queue; the enrichment works them.

A trader is the TradeEvent's `user`: the program writes it into its own log,
which the decoder reads after checking the program id, the discriminator and
the exact layout. Mayhem curves carry the same event layout (only their
virtual reserves restart), so the attribution is the same; they are still
bounded to a share of the slots.

Robustness (the paper series' lessons): every connection failure, a socket
closed before its first message, a silent socket or a refused subscription is
retried with a bounded backoff (`BACKOFF_SECONDS`), never in a fast loop; a
rejected key (HTTP 401/403) or a redirect is fatal and ends the controller;
the ledger refusing a reservation pauses the watch until it allows one again;
the free launch feed keeps running meanwhile. Each market and each source
fails alone. Every received trade is committed before it is counted.

Spending: the ledger's DISCOVERY day share and the series' discovery day cap
bind, and it is spread over the day: by any moment of the UTC day at most the
share of the cap the elapsed hours (+1) allow is reserved
(`paced_allowance`), so the day's credits are never gone right after
midnight. Reserved, estimated (1 + 2 per started 0.1 MB, the provider's
WebSocket rate) and billed credits stay apart; billed is unknown until the
provider states it.
"""

import asyncio
import contextlib
import hashlib
import json
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.address import b58decode, b58encode, decode_fixed
from src.solana.live.tradestream import StreamTrade
from src.solana.programs import PUMP_FUN_PROGRAM
from src.solana.wallets import dayplan, register, watchpolicy, watchproof
from src.solana.wallets.address import (
    PDA_MARKER,
    AddressError,
    CurvePoint,
    canonical,
    curve_point,
)
from src.solana.wallets.rules import CHAIN, EvidenceType, Verification, WalletRole
from src.solana.wallets.sql import discovery_days, discovery_markets, market_watches, trades
from src.solana.wallets.store import (
    EvidenceSpec,
    RoleSpec,
    SourceSpec,
    add_evidence,
    add_role,
    ensure_source,
    insert_ignore,
    refresh_wallets,
)
from src.solana.wallets.trades import decode_notification, trade_row

RULES: Final = "wi-discovery-v1"
SOURCE_KIND: Final = "STREAM_LIVE"
HELIUS_SOURCE: Final = "HELIUS_LOGS"
LAUNCH_SOURCE: Final = "PUMPPORTAL_NEW_TOKEN"
REPLAY_SOURCE: Final = "JOURNAL_REPLAY"
SELECTION_SEED: Final = "cwd01-market-comparison"
WS_METHOD: Final = "websocket"
COMMITMENT: Final = "confirmed"
BONDING_CURVE_SEED: Final = b"bonding-curve"

# One Helius connection: at most SESSION_BYTES received, then closed and, if the
# ledger allows, a new one with a new reservation (1 + 2 per started 0.1 MB).
SESSION_BYTES: Final = 2_000_000
WS_BASE_CREDITS: Final = 1
WS_CREDITS_PER_STEP: Final = 2
WS_STEP_BYTES: Final = 100_000

WATCH_SLOTS: Final = 4  # curves watched at once
MAYHEM_SLOTS: Final = 1  # of WATCH_SLOTS
FIRST_WATCH_SECONDS: Final = 300  # a first look
MAX_WATCH_SECONDS: Final = 1_800  # one watch, however productive
QUIET_SECONDS: Final = 150  # no trade for this long ends a watch
EXTEND_NEW_TRADERS: Final = 3  # new traders in the first look that earn the full watch
# Ends by the limits of the budget and of the market itself: nothing holds a watch beyond them.
LIMITS: Final = ("GRADUATED", "STORM_CAP", "WATCH_TIME")
STORM_MESSAGES: Final = 1_200  # notifications of one market in one watch: a storm
MAX_WATCHES: Final = 4  # watches of one market in all
REWATCH_SECONDS: Final = 3_600
STORM_REST_SECONDS: Final = 4 * 3_600
FRESH_MIN_AGE_SECONDS: Final = 60
FRESH_MAX_AGE_SECONDS: Final = 6 * 3_600
# The order slots are filled in (deterministic; a slot type without candidates
# passes to the next): productive known markets, fresh launches, a seeded
# comparison draw, fresh launches again.
ROTATION: Final = ("REWATCH", "FRESH", "COMPARISON", "FRESH")

BACKOFF_SECONDS: Final = (5.0, 15.0, 30.0, 60.0, 120.0, 300.0)
LAUNCH_MIN_RECONNECT_SECONDS: Final = 30.0  # PumpPortal bans fast reconnects
SUBSCRIBE_TIMEOUT_SECONDS: Final = 15.0
IDLE_SECONDS: Final = 120.0  # a subscribed socket silent this long is replaced
FLUSH_SECONDS: Final = 2.0
FLUSH_TRADES: Final = 200
TICK_SECONDS: Final = 1.0
TRADING_SECONDS: Final = 60  # a market with a trade this recent is running
CLOCK_LEAP_SECONDS: Final = 1.0  # more than this between two frames is no adjustment
# Only with proofs. A frame is read from the socket by the loop, one part of it in a round: who
# still has none after so many rounds had read all that was there when the wait began. Enough
# for the largest frame allowed. A frame that came while it was waited for, within `PROMPT` of
# that and with the loop free, is as good as new: `watchproof.ARRIVAL` covers it.
ROUNDS: Final = 8
# An empty socket alone does not say that all was read: after a pause, however short, the rest
# may still wait at the sender. Only a whole `TICK` without a frame says so, if the next wait
# follows at once: after other work in between, half a large frame may lie there and look like
# nothing. `BETWEEN`, a block that goes unnoticed (`SLICE` and `BLOCKED`), `PROMPT` and the time a
# trade needs until it is here (at most 1.8 s so far) together are no longer than `ARRIVAL`.
BETWEEN_SECONDS: Final = 0.15
PROMPT_SECONDS: Final = 0.9
# A wait in vain is made of pieces this long, and says nothing if they ended late by more than
# that in all: then the loop was blocked, and what came in may not have been read.
SLICE_SECONDS: Final = 0.05
BLOCKED_SECONDS: Final = 0.1
EXTEND_MARGIN_BYTES: Final = 16_000  # room for one more usual frame while credits are asked for
BUDGET_RECHECK_SECONDS: Final = 300.0  # the ledger refused a connection: look again
IDLE_RECHECK_SECONDS: Final = 60.0  # no market ready to watch


class DiscoveryFatal(RuntimeError):
    """A safety-critical end (rejected key, redirect): the controller stops."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# -- pure rules -----------------------------------------------------------------------------


def bonding_curve_address(mint: str) -> str:
    """The pump.fun bonding-curve account of `mint` (canonical bump)."""
    seeds = BONDING_CURVE_SEED + decode_fixed(canonical(mint), 32)
    suffix = b58decode(PUMP_FUN_PROGRAM) + PDA_MARKER
    for bump in range(255, -1, -1):
        candidate = b58encode(hashlib.sha256(seeds + bytes([bump]) + suffix).digest())
        if curve_point(candidate) is CurvePoint.OFF_CURVE:
            return candidate
    raise AddressError("No program address for these seeds")  # never for real seeds


def estimated_credits(received_bytes: int) -> int:
    """The provider's stated WebSocket rate: 1 per connection, 2 per started 0.1 MB."""
    return WS_BASE_CREDITS + WS_CREDITS_PER_STEP * math.ceil(max(0, received_bytes) / WS_STEP_BYTES)


SESSION_RESERVED: Final = estimated_credits(SESSION_BYTES)


def paced_allowance(day_credits: int, now: datetime) -> int:
    """What may be reserved by `now` on its UTC day: the elapsed hours (+1) of 24."""
    start = datetime(now.year, now.month, now.day, tzinfo=UTC)
    hours = int((now - start).total_seconds() // 3_600) + 1
    return day_credits * min(24, hours) // 24


@dataclass(frozen=True)
class Market:
    mint: str
    curve: str | None
    state: str
    source: str
    curve_kind: str
    comparison_sample: bool
    first_seen_at: datetime
    watches: int
    new_traders: int
    next_watch_at: datetime | None


def market_key(mint: str, seed: str = SELECTION_SEED) -> str:
    return hashlib.sha256(f"{seed}:{mint}".encode()).hexdigest()


def pick(
    markets: Sequence[Market],
    *,
    watching: Mapping[str, str],
    slots: int,
    now: datetime,
    started: int,
    screened: Mapping[str, str] | None = None,
    rotation: Sequence[str] = ROTATION,
) -> list[tuple[Market, str]]:
    """Which markets to start watching now (with why), filling free slots in
    `rotation` order from the `started`-th position. Deterministic.

    `screened` (only while the operator's observation activation stands): fresh
    launches whose curve a screen found holding SOL come first, unscreened ones
    next. The REWATCH and COMPARISON slots never look at it."""
    found = screened or {}

    def rank(market: Market) -> int:
        result = found.get(market.mint)
        return 0 if result == "LIVE" else 1 if result is None else 2

    free = slots - len(watching)
    if free <= 0:
        return []
    mayhem_in_use = sum(1 for kind in watching.values() if kind == "MAYHEM")
    taken = set(watching)

    def ready(market: Market) -> bool:
        if market.mint in taken or market.curve is None:
            return False
        return market.curve_kind != "MAYHEM" or mayhem_in_use < MAYHEM_SLOTS

    def fresh(market: Market) -> bool:
        age = (now - market.first_seen_at).total_seconds()
        return (
            market.state == "CANDIDATE"
            and FRESH_MIN_AGE_SECONDS <= age <= FRESH_MAX_AGE_SECONDS
            and ready(market)
        )

    pools: dict[str, list[Market]] = {
        "REWATCH": sorted(
            (
                m
                for m in markets
                if m.state == "RESTING"
                and m.next_watch_at is not None
                and m.next_watch_at <= now
                and ready(m)
            ),
            key=lambda m: (-m.new_traders, m.next_watch_at or now, m.mint),
        ),
        "FRESH": sorted(
            (m for m in markets if fresh(m)),
            key=lambda m: (rank(m), -m.first_seen_at.timestamp(), m.mint),
        ),
        # A resting market only once its rest is over (a storm rests 4 h).
        "COMPARISON": sorted(
            (
                m
                for m in markets
                if m.state in ("CANDIDATE", "RESTING")
                and (m.next_watch_at is None or m.next_watch_at <= now)
                and ready(m)
            ),
            key=lambda m: market_key(m.mint),
        ),
    }
    chosen: list[tuple[Market, str]] = []
    position = started
    attempts = 0
    while len(chosen) < free and attempts < len(rotation) * (free + 1):
        kind = rotation[position % len(rotation)]
        position += 1
        attempts += 1
        pool = pools[kind]
        while pool and (pool[0].mint in taken or not ready(pool[0])):
            pool.pop(0)
        if not pool:
            continue
        market = pool.pop(0)
        taken.add(market.mint)
        if market.curve_kind == "MAYHEM":
            mayhem_in_use += 1
        chosen.append((market, kind))
    return chosen


@dataclass
class Watch:
    """One market under observation (in memory; its checkpoint is the row)."""

    mint: str
    curve: str
    kind: str  # STANDARD / MAYHEM / UNKNOWN
    reason: str
    started_at: datetime
    last_trade_at: datetime | None = None
    messages: int = 0
    trades: int = 0
    new_traders: int = 0
    graduated: bool = False
    subscription: int | None = None
    confirmed_at: datetime | None = None  # the subscription was acknowledged
    blind_at: datetime | None = None  # a trade of it could not be decoded
    # Only with proofs: the first thing lost, and when it can have come. Nothing is proven past
    # it. The recorded watch does not ask for it and stays what it is without proofs.
    lost_at: datetime | None = None


def watch_due_end(watch: Watch, now: datetime, *, watches_before: int) -> str | None:
    """Why a watch ends now, or None."""
    age = (now - watch.started_at).total_seconds()
    if watch.graduated:
        return "GRADUATED"
    if watch.messages >= STORM_MESSAGES:
        return "STORM_CAP"
    if age >= MAX_WATCH_SECONDS:
        return "WATCH_TIME"
    last = watch.last_trade_at or watch.started_at
    if (now - last).total_seconds() >= QUIET_SECONDS:
        return "QUIET"
    if (
        age >= FIRST_WATCH_SECONDS
        and watches_before == 0
        and watch.new_traders < EXTEND_NEW_TRADERS
    ):
        return "FIRST_LOOK_DONE"
    return None


def after_watch(
    end: str, *, watches: int, new_traders: int, trades: int, now: datetime
) -> tuple[str, str, datetime | None]:
    """(state, reason, next watch) of a market after a watch ended for `end`."""
    if end == "GRADUATED":
        return "DONE", "GRADUATED", None
    if watches >= MAX_WATCHES:
        return "DONE", "WATCH_LIMIT", None
    if end in ("STORM_CAP", "LOW_YIELD"):  # the second only under a policy
        return "RESTING", end, now + timedelta(seconds=STORM_REST_SECONDS)
    if trades == 0:
        if watches >= 2:
            return "DONE", "QUIET", None
        return "RESTING", "QUIET", now + timedelta(seconds=REWATCH_SECONDS)
    wait = REWATCH_SECONDS if new_traders else 2 * REWATCH_SECONDS
    return "RESTING", end, now + timedelta(seconds=wait)


# -- the store -------------------------------------------------------------------------------


def live_source(series_id: str, *, fixture: bool = False) -> SourceSpec:
    key = f"stream:helius-logs:{series_id}"[:80]
    return SourceSpec(
        source_key=key,
        kind=SOURCE_KIND,
        label=f"Helius logs, continuous wallet discovery {series_id}"[:80],
        fingerprint=hashlib.sha256(key.encode()).hexdigest(),
        provenance={"rules": RULES, "commitment": COMMITMENT, "decoder": "pump-trade-v1"},
        is_fixture=fixture,
    )


def launch_source(*, fixture: bool = False) -> SourceSpec:
    key = "stream:pumpportal:new-token"
    return SourceSpec(
        source_key=key,
        kind=SOURCE_KIND,
        label="PumpPortal subscribeNewToken (provider claims)",
        fingerprint=hashlib.sha256(key.encode()).hexdigest(),
        provenance={"rules": RULES, "verification": Verification.PROVIDER_STATED.value},
        is_fixture=fixture,
    )


_DAY_COUNTERS: Final = (
    "messages",
    "trades",
    "trades_new",
    "traders_new",
    "traders_known",
    "launches",
    "tasks_created",
    "credits_reserved",
    "connected_seconds",
    "outage_seconds",
    "reconnects",
)


async def bump_day(
    session: AsyncSession,
    day: date,
    source: str,
    now: datetime,
    *,
    estimated: Decimal = Decimal(0),
    error: str | None = None,
    fixture: bool = False,
    **counts: int,
) -> None:
    row = (
        await session.execute(
            select(discovery_days).where(
                discovery_days.c.day == day, discovery_days.c.source == source
            )
        )
    ).one_or_none()
    if row is None:
        await insert_ignore(
            session,
            discovery_days,
            {
                "day": day,
                "source": source,
                **{name: 0 for name in _DAY_COUNTERS},
                "credits_estimated": Decimal(0),
                "errors": {},
                "updated_at": now,
                "is_fixture": fixture,
            },
            ["day", "source"],
        )
        row = (
            await session.execute(
                select(discovery_days).where(
                    discovery_days.c.day == day, discovery_days.c.source == source
                )
            )
        ).one()
    values: dict[str, Any] = {
        name: int(getattr(row, name)) + int(counts.get(name, 0)) for name in _DAY_COUNTERS
    }
    values["credits_estimated"] = Decimal(row.credits_estimated) + estimated
    errors = dict(row.errors or {})
    if error is not None:
        errors[error[:60]] = int(errors.get(error[:60], 0)) + 1
    values["errors"] = dict(sorted(errors.items())[:40])
    values["updated_at"] = now
    await session.execute(
        update(discovery_days)
        .where(discovery_days.c.day == day, discovery_days.c.source == source)
        .values(**values)
    )


async def upsert_market(
    session: AsyncSession,
    *,
    mint: str,
    source: str,
    now: datetime,
    curve: str | None = None,
    creator: str | None = None,
    fixture: bool = False,
) -> bool:
    """A market the discovery knows of (CANDIDATE); True if it is new."""
    return await insert_ignore(
        session,
        discovery_markets,
        {
            "chain": CHAIN,
            "mint": mint,
            "curve": curve or bonding_curve_address(mint),
            "creator": creator,
            "source": source,
            "curve_kind": "UNKNOWN",
            "state": "CANDIDATE",
            "reason": None,
            "comparison_sample": False,
            "first_seen_at": now,
            "last_trade_at": None,
            "watched_seconds": 0,
            "watches": 0,
            "trades_seen": 0,
            "traders_seen": 0,
            "new_traders": 0,
            "credits_reserved": 0,
            "next_watch_at": None,
            "updated_at": now,
            "is_fixture": fixture,
        },
        ["chain", "mint"],
    )


async def record_launch(
    sessions: async_sessionmaker[AsyncSession],
    *,
    mint: str,
    curve: str | None,
    creator: str | None,
    signature: str,
    received_at: datetime,
    payload_sha256: str,
    fixture: bool = False,
) -> bool:
    """A PumpPortal launch claim: a candidate market and its provider-stated
    creator (role CREATE_SIGNER_CLAIMED, PROVIDER_STATED; never verified here)."""
    source = launch_source(fixture=fixture)
    async with sessions.begin() as session:
        await ensure_source(session, source, received_at)
        new = await upsert_market(
            session,
            mint=mint,
            source=LAUNCH_SOURCE,
            now=received_at,
            curve=curve,
            creator=creator,
            fixture=fixture,
        )
        if creator is not None:
            evidence_id, _ = await add_evidence(
                session,
                EvidenceSpec(
                    evidence_type=EvidenceType.PROVIDER_CLAIM,
                    source_key=source.source_key,
                    subject_kind="WALLET",
                    subject=creator,
                    launch_mint=mint,
                    known_at=received_at,
                    observed_at=received_at,
                    observed_at_basis="RECEIVED",
                    signature=signature,
                    provider="pumpportal",
                    content={"claim": "create", "payload_sha256": payload_sha256},
                    is_fixture=fixture,
                ),
                received_at,
            )
            await add_role(
                session,
                RoleSpec(
                    address=creator,
                    role=WalletRole.CREATE_SIGNER_CLAIMED,
                    evidence_id=evidence_id,
                    known_at=received_at,
                    verification=Verification.PROVIDER_STATED,
                    observed_at=received_at,
                    launch_mint=mint,
                ),
            )
            await refresh_wallets(session, [creator], received_at)
        await bump_day(
            session,
            received_at.date(),
            LAUNCH_SOURCE,
            received_at,
            messages=1,
            launches=int(new),
            fixture=fixture,
        )
    return new


@dataclass
class IngestReport:
    trades: int = 0
    trades_new: int = 0
    traders_new: int = 0
    traders_known: int = 0
    new_addresses: list[str] = field(default_factory=list)


async def ingest(
    sessions: async_sessionmaker[AsyncSession],
    found: Sequence[StreamTrade],
    *,
    source: SourceSpec,
    now: datetime,
    fixture: bool = False,
    day_source: str = HELIUS_SOURCE,
    markets: bool = True,
) -> IngestReport:
    """Store decoded trades (idempotent), register their traders, rebuild their
    activity and (live only, `markets`) the markets' counters: one transaction.
    A replay counts under its own `day_source`, never as the live stream."""
    report = IngestReport(trades=len(found))
    if not found:
        return report
    async with sessions.begin() as session:
        await ensure_source(session, source, now)
        new_by_mint: Counter[str] = Counter()
        traders_by_mint: dict[str, set[str]] = {}
        last_by_mint: dict[str, datetime] = {}
        kind_by_mint: dict[str, str] = {}
        for trade in found:
            inserted = await insert_ignore(
                session,
                trades,
                trade_row(trade, source_key=source.source_key, imported_at=now, is_fixture=fixture),
                ["chain", "signature", "event_index"],
            )
            report.trades_new += int(inserted)
            new_by_mint[trade.mint] += int(inserted)
            traders_by_mint.setdefault(trade.mint, set()).add(trade.trader)
            event_time = trade.event_time
            if trade.mint not in last_by_mint or event_time > last_by_mint[trade.mint]:
                last_by_mint[trade.mint] = event_time
            kind_by_mint[trade.mint] = "MAYHEM" if trade.mayhem else "STANDARD"
        addresses = sorted({trade.trader for trade in found})
        refreshed = await register.refresh_activity(session, addresses, now)
        report.new_addresses = list(refreshed["new"])
        report.traders_new = len(report.new_addresses)
        report.traders_known = len(addresses) - report.traders_new
        new_set = set(report.new_addresses)
        for mint, traders_seen in traders_by_mint.items() if markets else ():
            await upsert_market(session, mint=mint, source="TRADES", now=now, fixture=fixture)
            row = (
                await session.execute(
                    select(discovery_markets).where(
                        discovery_markets.c.chain == CHAIN, discovery_markets.c.mint == mint
                    )
                )
            ).one()
            previous_last = row.last_trade_at
            last = last_by_mint[mint]
            if previous_last is not None:
                previous = (
                    previous_last if previous_last.tzinfo else previous_last.replace(tzinfo=UTC)
                )
                last = max(previous, last)
            await session.execute(
                update(discovery_markets)
                .where(discovery_markets.c.chain == CHAIN, discovery_markets.c.mint == mint)
                .values(
                    trades_seen=int(row.trades_seen) + new_by_mint[mint],
                    traders_seen=int(row.traders_seen) + len(traders_seen),
                    new_traders=int(row.new_traders) + len(traders_seen & new_set),
                    last_trade_at=last,
                    curve_kind=kind_by_mint[mint],
                    updated_at=now,
                )
            )
        await bump_day(
            session,
            now.date(),
            day_source,
            now,
            trades=report.trades,
            trades_new=report.trades_new,
            traders_new=report.traders_new,
            traders_known=report.traders_known,
            fixture=fixture,
        )
    return report


async def load_markets(
    sessions: async_sessionmaker[AsyncSession], *, fixture: bool = False
) -> list[Market]:
    async with sessions() as session:
        rows = (
            await session.execute(
                select(discovery_markets).where(
                    discovery_markets.c.chain == CHAIN,
                    discovery_markets.c.state.in_(("CANDIDATE", "RESTING")),
                    discovery_markets.c.is_fixture.is_(fixture),
                )
            )
        ).all()

    def aware(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    return [
        Market(
            mint=str(row.mint),
            curve=row.curve,
            state=str(row.state),
            source=str(row.source),
            curve_kind=str(row.curve_kind),
            comparison_sample=bool(row.comparison_sample),
            first_seen_at=aware(row.first_seen_at) or datetime.now(UTC),
            watches=int(row.watches),
            new_traders=int(row.new_traders),
            next_watch_at=aware(row.next_watch_at),
        )
        for row in rows
    ]


async def seed_known_markets(
    sessions: async_sessionmaker[AsyncSession],
    now: datetime,
    *,
    since: timedelta = timedelta(days=7),
    limit: int = 200,
    fixture: bool = False,
) -> int:
    """Known markets with recent recorded trades become RESTING candidates (to
    be looked at again), most active first. Idempotent."""
    from sqlalchemy import func

    async with sessions.begin() as session:
        rows = (
            await session.execute(
                select(trades.c.mint, func.count(), func.max(trades.c.event_time))
                .where(
                    trades.c.chain == CHAIN,
                    trades.c.event_time >= now - since,
                    trades.c.is_fixture.is_(fixture),
                )
                .group_by(trades.c.mint)
                .order_by(func.count().desc(), trades.c.mint)
                .limit(limit)
            )
        ).all()
        added = 0
        for row in rows:
            created = await upsert_market(
                session, mint=str(row[0]), source="TRADES", now=now, fixture=fixture
            )
            if created:
                await session.execute(
                    update(discovery_markets)
                    .where(discovery_markets.c.chain == CHAIN, discovery_markets.c.mint == row[0])
                    .values(state="RESTING", reason="KNOWN_ACTIVE", next_watch_at=now)
                )
                added += 1
    return added


async def mark_watch(
    sessions: async_sessionmaker[AsyncSession],
    market: Market,
    reason: str,
    now: datetime,
) -> None:
    async with sessions.begin() as session:
        await session.execute(
            update(discovery_markets)
            .where(discovery_markets.c.chain == CHAIN, discovery_markets.c.mint == market.mint)
            .values(
                state="WATCHING",
                reason=reason,
                comparison_sample=market.comparison_sample or reason == "COMPARISON",
                updated_at=now,
            )
        )


async def end_watch(
    sessions: async_sessionmaker[AsyncSession],
    watch: Watch,
    end: str,
    now: datetime,
    *,
    credits: int = 0,
) -> tuple[str, str]:
    async with sessions.begin() as session:
        row = (
            await session.execute(
                select(discovery_markets).where(
                    discovery_markets.c.chain == CHAIN, discovery_markets.c.mint == watch.mint
                )
            )
        ).one()
        watches = int(row.watches) + 1
        state, reason, next_at = after_watch(
            end, watches=watches, new_traders=watch.new_traders, trades=watch.trades, now=now
        )
        await session.execute(
            update(discovery_markets)
            .where(discovery_markets.c.chain == CHAIN, discovery_markets.c.mint == watch.mint)
            .values(
                state=state,
                reason=reason,
                watches=watches,
                watched_seconds=int(row.watched_seconds)
                + int((now - watch.started_at).total_seconds()),
                credits_reserved=int(row.credits_reserved) + credits,
                next_watch_at=next_at,
                updated_at=now,
            )
        )
    return state, reason


async def record_watch(
    sessions: async_sessionmaker[AsyncSession],
    watch: Watch,
    end: str,
    *,
    source_key: str,
    last_frame_at: datetime | None,
    now: datetime,
    fixture: bool = False,
) -> bool:
    """The interval in which every trade of the market was received (schema v11):
    from the acknowledged subscription to the connection's last frame, or to the
    first trade that could not be decoded. The research reads it to know that a
    market was silent, not unobserved. False when nothing was proven."""
    start = watch.confirmed_at
    ends = [t for t in (last_frame_at, watch.blind_at) if t is not None]
    if start is None or last_frame_at is None or min(ends) <= start:
        return False
    key = watchproof.watch_key(watch.mint, source_key, start)
    async with sessions.begin() as session:
        return await insert_ignore(
            session,
            market_watches,
            {
                "watch_key": key,
                "chain": CHAIN,
                "mint": watch.mint,
                "source_key": source_key[:80],
                "subscribed_at": start,
                "ended_at": min(ends),
                "end_reason": end[:40],
                "messages": watch.messages,
                "trades": watch.trades,
                "recorded_at": now,
                "is_fixture": fixture,
            },
            ["watch_key"],
        )


async def release_watching(sessions: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """At start: markets a crashed run left WATCHING rest (looked at again)."""
    async with sessions.begin() as session:
        result = await session.execute(
            update(discovery_markets)
            .where(discovery_markets.c.chain == CHAIN, discovery_markets.c.state == "WATCHING")
            .values(state="RESTING", reason="RUN_ENDED", next_watch_at=now, updated_at=now)
        )
    return int(getattr(result, "rowcount", 0) or 0)


# -- the runner ------------------------------------------------------------------------------


class WsConnectionLike(Protocol):
    async def send(self, text: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


class WsPortLike(Protocol):
    async def connect(self, url: str, *, timeout_seconds: float) -> Any: ...


class LedgerGate(Protocol):
    """What the discovery needs from the controller's ledger side."""

    async def reserve_session(self, credits: int) -> Any | None:
        """A reservation for one connection, or None (not allowed now)."""

    async def settle_session(
        self, reservation: Any, *, received_bytes: int, outcome: str, messages: int = 0
    ) -> None: ...


@dataclass
class DiscoveryStatus:
    state: str = "STARTING"  # WATCHING WAITING_FOR_BUDGET RECONNECTING IDLE STOPPED ERROR
    reason: str | None = None
    launch_feed: str = "DISCONNECTED"
    watching: list[str] = field(default_factory=list)
    last_trade_at: datetime | None = None
    last_new_trader_at: datetime | None = None
    last_launch_at: datetime | None = None
    session_bytes: int = 0
    sessions: int = 0
    reconnects: int = 0
    trades_new: int = 0
    traders_new: int = 0
    # Notifications still in flight for a subscription this side already ended
    # (expected after an unsubscribe): counted, not an error.
    late_notifications: int = 0
    errors: Counter[str] = field(default_factory=Counter)

    def document(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "launch_feed": self.launch_feed,
            "watching": list(self.watching),
            "last_trade_at": None if self.last_trade_at is None else self.last_trade_at.isoformat(),
            "last_new_trader_at": (
                None if self.last_new_trader_at is None else self.last_new_trader_at.isoformat()
            ),
            "last_launch_at": None
            if self.last_launch_at is None
            else self.last_launch_at.isoformat(),
            "session_bytes": self.session_bytes,
            "sessions": self.sessions,
            "reconnects": self.reconnects,
            "trades_new": self.trades_new,
            "traders_new": self.traders_new,
            "late_notifications": self.late_notifications,
            "errors": dict(sorted(self.errors.items())[:20]),
        }


class TradeWatcher:
    """The Helius side: one connection at a time, several curve subscriptions."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        port: WsPortLike,
        url: Callable[[], str],
        ledger: LedgerGate,
        source: SourceSpec,
        status: DiscoveryStatus,
        stop: asyncio.Event,
        fixture: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        on_ingest: Callable[[IngestReport], Awaitable[None]] | None = None,
        slots: int = WATCH_SLOTS,
        session_bytes: int = SESSION_BYTES,
        screened: Callable[[datetime], Awaitable[Mapping[str, str]]] | None = None,
        refill_on_idle: bool = False,
        policy: watchpolicy.WatchPolicy | None = None,
        proofs: watchproof.Recorder | None = None,
        extend_bytes: int = 0,
    ) -> None:
        # Off in the running operation, like `refill_on_idle`: see `watchpolicy`.
        self.policy = policy
        # Off in the running operation: what a watch has proven before it ends, and
        # further credits for a connection that has used up its bytes.
        self.proofs, self.extend_bytes = proofs, extend_bytes
        self.screened = screened
        # Off in the running operation. IDLE_SECONDS ends a connection before
        # QUIET_SECONDS could free a slot, so four quiet markets give away the rest
        # of a paid connection. With this the slots are refilled once instead; the
        # answer to the new subscriptions shows whether the socket still lives.
        self.refill_on_idle = refill_on_idle
        self.sessions, self.port, self.url, self.ledger = sessions, port, url, ledger
        self.source, self.status, self.stop, self.fixture = source, status, stop, fixture
        self.clock, self.sleep, self.monotonic = clock, sleep, monotonic
        self.on_ingest = on_ingest
        self.slots, self.session_bytes = slots, session_bytes
        if policy is not None and policy.slots is not None:
            self.slots = min(slots, policy.slots)
        self.held: dict[str, datetime] = {}  # with a policy: markets kept until this moment
        self.watches: dict[str, Watch] = {}
        self.by_subscription: dict[int, str] = {}
        self.ended_subscriptions: set[int] = set()
        self.messages = 0
        self.pending: dict[int, tuple[str, str]] = {}  # request id -> (action, mint)
        self.buffer: list[StreamTrade] = []
        self.started = 0
        self.failures = 0
        self.request_id = 100
        self.watches_before: dict[str, int] = {}
        self.last_frame_at: datetime | None = None
        # With proofs: up to when everything that had arrived was read, by this clock and by
        # `monotonic`, and how far the frames read since then may speak.
        self._drained: tuple[datetime, float] | None = None
        self._reading: asyncio.Task[Any] | None = None  # only with proofs
        # When the last wait began, if it found nothing there and brought nothing.
        self._silent: float | None = None
        self.proven_at: datetime | None = None
        self._came: datetime | None = None  # the frame being read came after this, for proofs
        self.byte_limit = session_bytes
        # When the last connection ended, if a market was trading then.
        self.running_at: datetime | None = None
        self._pace: tuple[datetime, float] | None = None  # both clocks at the frame before
        self.clock_leapt = False  # in this connection: nothing later is proven by it

    # one connection --------------------------------------------------------------

    async def _send_subscribe(self, connection: WsConnectionLike, watch: Watch) -> None:
        self.request_id += 1
        self.pending[self.request_id] = ("subscribe", watch.mint)
        await connection.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": self.request_id,
                    "method": "logsSubscribe",
                    "params": [{"mentions": [watch.curve]}, {"commitment": COMMITMENT}],
                },
                separators=(",", ":"),
            )
        )

    async def _send_unsubscribe(self, connection: WsConnectionLike, watch: Watch) -> None:
        if watch.subscription is None:
            return
        self.request_id += 1
        self.pending[self.request_id] = ("unsubscribe", watch.mint)
        self.by_subscription.pop(watch.subscription, None)
        self.ended_subscriptions.add(watch.subscription)
        await connection.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": self.request_id,
                    "method": "logsUnsubscribe",
                    "params": [watch.subscription],
                },
                separators=(",", ":"),
            )
        )

    async def _flush(self) -> None:
        if not self.buffer:
            return
        found, self.buffer = self.buffer, []
        now = self.clock()
        report = await ingest(
            self.sessions, found, source=self.source, now=now, fixture=self.fixture
        )
        new = set(report.new_addresses)
        for trade in found:
            watch = self.watches.get(trade.mint)
            if watch is not None and trade.trader in new:
                watch.new_traders += 1
                new.discard(trade.trader)
        self.status.trades_new += report.trades_new
        self.status.traders_new += report.traders_new
        if report.traders_new:
            self.status.last_new_trader_at = now
        if self.on_ingest is not None:
            await self.on_ingest(report)

    async def _prove(self, now: datetime, traded: bool) -> None:
        """Only with an empty buffer: a proof never precedes the trades it speaks of."""
        if self.proofs is None or self.buffer:
            return
        self._check_clock(now)
        if self.clock_leapt:
            return
        try:
            await self.proofs.note(
                list(self.watches.values()),
                source_key=self.source.source_key,
                last_frame_at=self.proven_at,
                now=now,
                traded=traded,
                fixture=self.fixture,
            )
        except Exception:  # noqa: BLE001 - evidence only: the capture goes on
            self.status.errors["PROOF_NOT_RECORDED"] += 1

    def _lose(self, moment: datetime, mint: str | None = None) -> None:
        """Something received at `moment` was lost: of one market, or of any. Only asked when
        proofs are written; the recorded watches stay what they always were."""
        if self.proofs is None:
            return
        for watch in self.watches.values():
            if watch.confirmed_at is not None and mint in (None, watch.mint):
                watch.lost_at = min(watch.lost_at or moment, moment)

    async def _receive(self, connection: Any) -> tuple[Any | None, bool, bool]:
        """The next frame, or None after a while; whether nothing was there to be read when it
        was asked for; and whether the frame was read as it came. How long the wait took says
        neither: another task may have blocked the loop, with frames in the socket nobody had
        looked at yet. So a wait in vain counts only if the loop was free all along, told by
        many short waits, and a frame is new only if it was free until it was read."""
        if self.proofs is None:
            try:
                return await asyncio.wait_for(connection.recv(), TICK_SECONDS), False, False
            except TimeoutError:
                return None, False, False
        if self._reading is None:
            self._reading = asyncio.create_task(connection.recv())
        reading = self._reading  # kept over the end of a wait: no frame is lost with it
        for _ in range(ROUNDS):
            await asyncio.sleep(0)
        empty, late = not reading.done(), 0.0
        if empty:
            loop = asyncio.get_running_loop()
            asked = loop.time()
            until = asked + TICK_SECONDS
            while not reading.done() and (left := until - asked) > 0:
                await asyncio.wait({reading}, timeout=min(SLICE_SECONDS, left))
                woken = loop.time()
                late += max(0.0, woken - asked - min(SLICE_SECONDS, left))
                asked = woken
            if not reading.done():
                return None, late <= BLOCKED_SECONDS, False
        self._reading = None
        try:
            return reading.result(), empty, empty and late <= BLOCKED_SECONDS
        except TimeoutError:
            return None, True, False

    async def _read_no_more(self) -> None:
        reading, self._reading = self._reading, None
        if reading is not None:
            reading.cancel()
            await asyncio.wait({reading})
            if not reading.cancelled():
                reading.exception()  # asked for, so nobody misses it

    def _arrived(
        self, now: datetime, asked: float, *, empty: bool, frame: bool, fresh: bool
    ) -> None:
        """A frame is stamped when it is read. One that was there at once may have waited in
        the queue while this loop did something else, and others may wait behind it: all that
        is known is that it came after nothing was last found to be there. That was when the
        wait began, not when it ended, and it takes a whole wait in vain before. `fresh`: it
        was read as it came. Otherwise the time it lay here would be missing from `ARRIVAL`,
        which a large frame before a trade may need."""
        tick, silent = self.monotonic(), self._silent
        self._silent = asked if empty and not frame else None
        if self._drained is None or (
            empty and silent is not None and asked - silent <= TICK_SECONDS + BETWEEN_SECONDS
        ):
            self._drained = (now - timedelta(seconds=tick - asked), asked)
        if frame:
            last, then = self._drained
            self._came = reach = now if fresh and tick - then <= PROMPT_SECONDS else last
            self.proven_at = reach if self.proven_at is None else max(self.proven_at, reach)

    def _lost(self, read: datetime, mint: str | None = None) -> None:
        """What this frame said is lost, and it may have waited since before it was read."""
        self._lose(read if self._came is None else min(read, self._came), mint)

    def _check_clock(self, now: datetime, ending: Watch | None = None) -> None:
        """A clock that was put forward would prove time that has not been yet. `ending`: a
        watch that is no longer among the running ones, and not written down yet."""
        if self.proofs is None:
            return
        tick = self.monotonic()
        if self._pace is not None:  # each leap anew: what the first one left may lie ahead now
            before, then = self._pace
            if abs((now - before).total_seconds() - (tick - then)) > CLOCK_LEAP_SECONDS:
                self.clock_leapt = True
                self.status.errors["CLOCK_LEAPT"] += 1
                self._lose(min(before, now))
                if ending is not None:
                    ending.lost_at = min(ending.lost_at or now, before, now)
        self._pace = (now, tick)

    async def _more_credits(self) -> Any | None:
        """A further reservation for this connection, or None: then it ends as before."""
        extend = getattr(self.ledger, "extend_session", None)
        if not self.extend_bytes or extend is None or not self.watches:
            return None
        self._say_wanted(self._trading(self.clock()))
        try:
            return await extend(estimated_credits(self.extend_bytes))
        except Exception:  # noqa: BLE001 - counted; the connection itself is sound
            self.status.errors["EXTENSION_NOT_RESERVED"] += 1
            return None

    def _trading(self, now: datetime) -> bool:
        recent = timedelta(seconds=TRADING_SECONDS)
        return any(
            w.last_trade_at is not None and now - w.last_trade_at <= recent
            for w in self.watches.values()
        )

    def _still_running(self) -> bool:
        """Nobody watches the market between two connections: after a while nobody knows."""
        recent = timedelta(seconds=TRADING_SECONDS)
        return self.running_at is not None and self.clock() - self.running_at <= recent

    def _say_wanted(self, running: bool) -> None:
        """Tells a gate that shares the day by purpose what the credits would serve."""
        if hasattr(self.ledger, "wanted"):
            rotation = (self.policy and self.policy.rotation) or ROTATION
            following = rotation[self.started % len(rotation)]
            self.ledger.wanted = dayplan.purposes(following, running)

    def _on_notification(self, message: Mapping[str, Any], received: datetime) -> None:
        params = message.get("params")
        if not isinstance(params, dict):
            self.status.errors["MALFORMED_NOTIFICATION"] += 1
            self._lost(received)
            return
        subscription = params.get("subscription")
        mint = self.by_subscription.get(subscription)  # type: ignore[arg-type]
        result = params.get("result")
        if mint is None and subscription in self.ended_subscriptions:
            self.status.late_notifications += 1
            return
        if mint is None or not isinstance(result, dict):
            self.status.errors["FOREIGN_SUBSCRIPTION"] += 1
            if mint is not None or not isinstance(subscription, int):
                self._lost(received, mint)
            return
        watch = self.watches.get(mint)
        if watch is None:
            return
        watch.messages += 1
        decoded = decode_notification(result, received)
        if decoded.rejects:
            self.status.errors["TRADE_DECODE_FAILED"] += len(decoded.rejects)
            watch.blind_at = watch.blind_at or received
        if decoded.rejects or decoded.incomplete:
            self._lost(received, mint)
        for trade in decoded.trades:
            if trade.mint != mint:
                continue  # an event of another market in the same transaction
            watch.trades += 1
            watch.last_trade_at = received
            watch.kind = "MAYHEM" if trade.mayhem else "STANDARD"
            if trade.real_token_reserves == 0:
                watch.graduated = True
            self.buffer.append(trade)
            self.status.last_trade_at = received

    async def _start_watches(self, connection: WsConnectionLike, now: datetime) -> None:
        markets = await load_markets(self.sessions, fixture=self.fixture)
        chosen = pick(
            markets,
            watching={mint: watch.kind for mint, watch in self.watches.items()},
            slots=self._slots(),
            now=now,
            started=self.started,
            screened=None if self.screened is None else await self.screened(now),
            rotation=(self.policy and self.policy.rotation) or ROTATION,
        )
        for market, reason in chosen:
            assert market.curve is not None
            watch = Watch(market.mint, market.curve, market.curve_kind, reason, now)
            self.watches[market.mint] = watch
            self.started += 1
            await mark_watch(self.sessions, market, reason, now)
            await self._send_subscribe(connection, watch)
        self.status.watching = sorted(self.watches)

    def _slots(self) -> int:
        left = 1 - self.status.session_bytes / max(1, self.byte_limit)
        return watchpolicy.slots_now(self.policy, self.slots, left)

    async def _end_due(self, connection: WsConnectionLike | None, now: datetime) -> None:
        for mint, watch in list(self.watches.items()):
            if mint not in self.watches_before:
                self.watches_before[mint] = await self._watches_before(mint)
            end = watch_due_end(watch, now, watches_before=self.watches_before[mint])
            rule = watchpolicy.rules_for(self.policy, watch.reason)
            if self._kept(watch, end, now):
                continue
            if rule is not None:
                end = self._by_policy(rule, watch, end, now)
            if end is not None:
                self.watches_before.pop(mint, None)
                await self._end(connection, watch, end, now)

    def _kept(self, watch: Watch, end: str | None, now: datetime) -> bool:
        """A position observed so far keeps its market, whatever it was picked for and
        whatever a policy says. The limits of the budget and of the market end it all the
        same."""
        until = self.held.get(watch.mint)
        if until is None or end in LIMITS:
            return False
        if now < until:
            return True
        del self.held[watch.mint]
        return False

    def _by_policy(
        self, policy: watchpolicy.WatchPolicy, watch: Watch, end: str | None, now: datetime
    ) -> str | None:
        if end in LIMITS:
            return end  # no policy lifts them
        early = watchpolicy.ends_early(policy, watch, now)
        if early == "LOW_YIELD":
            return early if end is None else end  # what a flood costs, no window is worth
        if (end or early) and watchpolicy.holds(policy, watch, now):
            return None
        if end is not None:
            return None if watchpolicy.goes_on(policy, watch, now, end) else end
        return early

    async def _watches_before(self, mint: str) -> int:
        async with self.sessions() as session:
            value = (
                await session.execute(
                    select(discovery_markets.c.watches).where(
                        discovery_markets.c.chain == CHAIN, discovery_markets.c.mint == mint
                    )
                )
            ).scalar_one_or_none()
        return int(value or 0)

    async def _end(
        self, connection: WsConnectionLike | None, watch: Watch, end: str, now: datetime
    ) -> None:
        if connection is not None:
            with contextlib.suppress(Exception):
                await self._send_unsubscribe(connection, watch)
        await self._flush()
        self.watches.pop(watch.mint, None)
        self.status.watching = sorted(self.watches)
        await end_watch(self.sessions, watch, end, now)
        # Where proofs are written this row is one: what was done before it took its time.
        began = 0.0 if self.proofs is None else self.monotonic()
        if self.proofs is not None:
            now = self.clock()
            self._check_clock(now, watch)
        # The row stays what it is without proofs. How far the watch is proven stands beside it,
        # and is written first: a row without it would count as proven to its end.
        last = self.last_frame_at
        if self.proofs is not None and watch.confirmed_at is not None:
            try:
                await self.proofs.close(
                    watch,
                    source_key=self.source.source_key,
                    last_frame_at=self.proven_at,
                    now=now,
                    fixture=self.fixture,
                )
            except Exception:  # noqa: BLE001 - then the row itself says no more than is proven
                self.status.errors["PROOF_NOT_RECORDED"] += 1
                last = self.proven_at
                if last is not None and watch.lost_at is not None:
                    last = min(last, watch.lost_at)
        try:
            stored = await record_watch(
                self.sessions,
                watch,
                end,
                source_key=self.source.source_key,
                last_frame_at=last,
                now=now,
                fixture=self.fixture,
            )
            if self.proofs is not None and stored and watch.confirmed_at is not None:
                took = timedelta(seconds=self.monotonic() - began)
                if took > watchproof.COMMIT:
                    key = watchproof.watch_key(
                        watch.mint, self.source.source_key, watch.confirmed_at
                    )
                    await self.proofs.late(market_watches, [{"watch_key": key}], now, now + took)
        except Exception:  # noqa: BLE001 - research evidence only: the discovery goes on
            self.status.errors["WATCH_NOT_RECORDED"] += 1
            if self.proofs is not None and watch.confirmed_at is not None:
                # It may stand all the same, readable only later than its stamp says.
                key = watchproof.watch_key(watch.mint, self.source.source_key, watch.confirmed_at)
                spent = self.monotonic() - began
                self.proofs.doubt(market_watches, {"watch_key": key}, now, spent)

    async def _end_all(self, end: str) -> None:
        now = self.clock()
        for watch in list(self.watches.values()):
            await self._end(None, watch, end, now)
        self.by_subscription.clear()
        self.ended_subscriptions.clear()
        self.pending.clear()
        self.status.watching = []

    async def session(self) -> str:
        """One connection under one reservation; returns why it ended."""
        self._say_wanted(self._still_running())
        frame_limit = 0 if self.policy is None else self.policy.frame_bytes
        kept = watchpolicy.reserve_of(self.policy)
        if self.extend_bytes:
            kept = max(kept, EXTEND_MARGIN_BYTES)
        if kept >= self.session_bytes:
            # Before anything is reserved: it would pay for a connection and read nothing.
            return "FRAME_LIMIT_NEEDS_MORE_BYTES" if frame_limit else "MARGIN_NEEDS_MORE_BYTES"
        port = self.port
        if frame_limit:  # a port that cannot do it is not used in its place, nor paid for
            try:
                port = self.port.limited(frame_limit)  # type: ignore[attr-defined]
            except (AttributeError, ValueError):
                return "FRAME_LIMIT_NOT_POSSIBLE"
        reservation = await self.ledger.reserve_session(estimated_credits(self.session_bytes))
        if reservation is None:
            return "BUDGET"  # asked again later, for a while still for the market that was running
        self.running_at, self._pace, self.clock_leapt = None, None, False
        counted = received = 0
        further: list[Any] = []
        self.messages = 0
        self.last_frame_at = self.proven_at = self._came = self._drained = None
        self._silent = None
        outcome = "ENDED"
        connection: WsConnectionLike | None = None
        try:
            try:
                connection = await port.connect(
                    self.url(), timeout_seconds=SUBSCRIBE_TIMEOUT_SECONDS
                )
            except Exception as error:  # noqa: BLE001 - classified below
                outcome = _connect_failure(error)
                return outcome
            self.status.sessions += 1
            self.status.state = "WATCHING"
            self.status.reason = None
            last_frame = self.monotonic()
            last_flush = self.monotonic()
            first_message = False
            refills = 0
            policy = self.policy
            most_refills = 1 if policy is None else policy.max_refills
            wait = IDLE_SECONDS
            if policy is not None and policy.refill_after is not None:
                wait = min(IDLE_SECONDS, policy.refill_after)
            refill = self.refill_on_idle or wait < IDLE_SECONDS
            byte_limit = self.session_bytes - watchpolicy.reserve_of(policy)
            if self.extend_bytes:  # asked for before the reserved bytes are used up
                byte_limit = min(byte_limit, self.session_bytes - EXTEND_MARGIN_BYTES)
            self.byte_limit = byte_limit
            if self.proofs is not None:  # nothing is subscribed yet, so nothing can wait
                # The clock is watched from here, too: the first subscriptions take time.
                self._drained = self._pace = (self.clock(), self.monotonic())
            await self._start_watches(connection, self.clock())
            while not self.stop.is_set():
                asked = 0.0 if self.proofs is None else self.monotonic()
                frame, empty, fresh = await self._receive(connection)
                if frame is None and frame_limit:
                    # What is no message arrives, too: pings, a part of one.
                    received = max(counted, _taken(connection))
                    self.status.session_bytes = received
                now = self.clock()
                self._check_clock(now)
                if self.proofs is not None:
                    self._arrived(now, asked, empty=empty, frame=frame is not None, fresh=fresh)
                if frame is not None:
                    last_frame = self.monotonic()
                    self.last_frame_at = now
                    size = len(frame.encode() if isinstance(frame, str) else frame)
                    if frame_limit:  # whether heads are billed is unknown: they count
                        size += watchpolicy.FRAME_HEAD
                    counted += size
                    # With a limit also what was taken from the socket and not read yet.
                    received = max(counted, _taken(connection)) if frame_limit else counted
                    self.status.session_bytes = received
                    first_message, refills = True, 0
                    message = _json_object(frame)
                    self.messages += 1
                    if message is None:
                        self.status.errors["FRAME_NOT_JSON"] += 1
                        self._lost(now)
                    elif message.get("method") == "logsNotification":
                        self._on_notification(message, now)
                    elif "id" in message:
                        self._on_answer(message)
                    elif not isinstance(message.get("method"), str):
                        self._lost(now)  # neither an answer nor of a known kind
                elif self.monotonic() - last_frame > wait:
                    if not (refill and first_message and self.watches) or refills >= most_refills:
                        outcome = "IDLE" if first_message else "NO_FIRST_MESSAGE"
                        break
                    refills, last_frame = refills + 1, self.monotonic()
                    for watch in list(self.watches.values()):
                        if self._kept(watch, "QUIET", now):
                            continue
                        self.watches_before.pop(watch.mint, None)
                        await self._end(connection, watch, "QUIET", now)
                if (
                    len(self.buffer) >= FLUSH_TRADES
                    or self.monotonic() - last_flush >= FLUSH_SECONDS
                ):
                    traded = bool(self.buffer)
                    await self._flush()
                    last_flush = self.monotonic()
                    # Stamped now, not at the frame: the trades were written in between.
                    await self._prove(self.clock(), traded)
                await self._end_due(connection, now)
                # One frame may be larger than one extension: every one is asked for.
                while received >= byte_limit:
                    more = await self._more_credits()
                    if more is None:
                        break
                    further.append(more)
                    byte_limit += self.extend_bytes
                    self.byte_limit = byte_limit
                if received >= byte_limit:
                    outcome = "SESSION_BYTES"
                    self.running_at = now if self._trading(now) else None
                    break
                if len(self.watches) < self._slots():
                    await self._start_watches(connection, now)
                if not self.watches and frame is None:
                    # nothing to watch: keep the connection only while markets may come
                    if self.monotonic() - last_frame > QUIET_SECONDS:
                        outcome = "NOTHING_TO_WATCH"
                        break
            else:
                outcome = "STOPPED"
            self.failures = 0 if first_message else self.failures
        except DiscoveryFatal:
            raise
        except Exception as error:  # noqa: BLE001 - one connection fails alone
            outcome = f"DISCONNECTED:{type(error).__name__}"[:40]
        finally:
            with contextlib.suppress(Exception):
                await self._flush()
            await self._end_all("RUN_ENDED" if self.stop.is_set() else "CONNECTION_ENDED")
            await self._read_no_more()
            if connection is not None:
                with contextlib.suppress(Exception):
                    await connection.close()
                if frame_limit:  # a refused message was never handed on, and did arrive
                    received = max(received, _taken(connection))
            told = outcome
            if outcome == "SESSION_BYTES" and further:
                told = "SESSION_BYTES:EXTENDED"  # said here: the others may stay unsettled
            elif outcome == "SESSION_BYTES" and self.byte_limit < self.session_bytes:
                told = "SESSION_BYTES:KEPT"  # some were kept free: it did not use them all
            try:
                await self.ledger.settle_session(
                    reservation, received_bytes=received, outcome=told, messages=self.messages
                )
            finally:
                # Each on its own: a fault with one, or being cancelled in it, leaves no
                # other reservation open.
                cancelled: asyncio.CancelledError | None = None
                for more in further:  # the bytes are counted once, with the first one
                    try:
                        await self.ledger.settle_session(more, received_bytes=0, outcome="EXTENDED")
                    except asyncio.CancelledError as error:
                        cancelled = error
                        self.status.errors["EXTENSION_NOT_SETTLED"] += 1
                    except Exception:  # noqa: BLE001 - counted; its credits stay reserved
                        self.status.errors["EXTENSION_NOT_SETTLED"] += 1
                if cancelled is not None:
                    raise cancelled
            self.status.session_bytes = 0
        return outcome

    def _on_answer(self, message: Mapping[str, Any]) -> None:
        request = message.get("id")
        if not isinstance(request, int) or request not in self.pending:
            return
        action, mint = self.pending.pop(request)
        if action != "subscribe":
            return
        result = message.get("result")
        watch = self.watches.get(mint)
        if "error" in message or not isinstance(result, int) or isinstance(result, bool):
            self.status.errors["SUBSCRIBE_REFUSED"] += 1
            if watch is not None:
                watch.graduated = False
                watch.messages = STORM_MESSAGES  # ends it now; the market rests
            return
        if watch is not None:
            watch.subscription = result
            watch.confirmed_at = self.clock()
            self._check_clock(watch.confirmed_at)  # put back just now, it lies before the proof
            if self.clock_leapt:
                watch.lost_at = watch.confirmed_at
            self.by_subscription[result] = mint

    async def run(self) -> None:
        """Sessions until stopped; bounded backoff between failed ones."""
        await release_watching(self.sessions, self.clock())
        while not self.stop.is_set():
            outcome = await self.session()
            if self.stop.is_set():
                break
            if outcome in ("SESSION_BYTES", "NOTHING_TO_WATCH", "ENDED", "IDLE"):
                self.failures = 0
                if outcome == "NOTHING_TO_WATCH":
                    self.status.state, self.status.reason = "IDLE", "NO_MARKET_READY"
                    await self._wait(IDLE_RECHECK_SECONDS)
                continue
            if outcome == "BUDGET":
                refusal = getattr(self.ledger, "last_refusal", None) or "DISCOVERY_ALLOWANCE"
                self.status.state, self.status.reason = "WAITING_FOR_BUDGET", str(refusal)[:60]
                hint = getattr(self.ledger, "recheck_seconds", None)
                await self._wait(min(hint or BUDGET_RECHECK_SECONDS, BUDGET_RECHECK_SECONDS))
                continue
            if outcome.startswith("FATAL:"):
                raise DiscoveryFatal(outcome)
            self.failures += 1
            self.status.reconnects += 1
            self.status.errors[outcome[:40]] += 1
            wait = BACKOFF_SECONDS[min(self.failures, len(BACKOFF_SECONDS)) - 1]
            self.status.state, self.status.reason = "RECONNECTING", outcome
            async with self.sessions.begin() as session:
                await bump_day(
                    session,
                    self.clock().date(),
                    HELIUS_SOURCE,
                    self.clock(),
                    reconnects=1,
                    outage_seconds=int(wait),
                    error=outcome,
                    fixture=self.fixture,
                )
            await self._wait(wait)
        self.status.state = "STOPPED"

    async def _wait(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), seconds)


def _taken(connection: object) -> int:
    return getattr(connection, "taken_bytes", None) or 0


def _connect_failure(error: Exception) -> str:
    from src.solana.live.ws import WsHandshakeRefused

    if isinstance(error, WsHandshakeRefused):
        if error.redirect or error.status in (401, 403):
            return f"FATAL:HELIUS_HANDSHAKE_{error.status}"
        return f"HANDSHAKE_{error.status}"
    return f"CONNECT_FAILED:{type(error).__name__}"[:40]


def _json_object(frame: str | bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(frame)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


class LaunchFeed:
    """The free side: PumpPortal's new-token claims become candidate markets."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        port: WsPortLike,
        status: DiscoveryStatus,
        stop: asyncio.Event,
        fixture: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        url: str = "wss://pumpportal.fun/api/data",
    ) -> None:
        self.sessions, self.port, self.status, self.stop = sessions, port, status, stop
        self.fixture, self.clock, self.url = fixture, clock, url
        self.failures = 0

    async def run(self) -> None:
        from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
        from src.solana.live.pumpportal import (
            ClaimKind,
            PumpPortalStop,
            PumpPortalSubscriber,
        )

        while not self.stop.is_set():
            limits = BudgetLimits(
                max_reconnects=20,
                max_ws_messages=400_000,
                max_ws_bytes=1_500_000_000,
                max_duration_seconds=86_400,
                backoff_base_ms=int(LAUNCH_MIN_RECONNECT_SECONDS * 1000),
                backoff_max_ms=300_000,
            )
            meter = Budget(limits)

            async def on_frame(size: int, _meter: Budget = meter) -> None:
                _meter.ws_message(size, time.monotonic())

            async def on_connect(reconnected: bool) -> None:
                self.status.launch_feed = "CONNECTING"

            async def on_claim(claim: Any) -> None:
                self.status.launch_feed = "CONNECTED"
                if claim.kind is not ClaimKind.NEW_TOKEN:
                    return
                creator = claim.facts.get("creator")
                try:
                    await record_launch(
                        self.sessions,
                        mint=claim.mint,
                        curve=claim.curve_account,
                        creator=creator if isinstance(creator, str) else None,
                        signature=claim.signature,
                        received_at=claim.received_at,
                        payload_sha256=claim.payload_sha256,
                        fixture=self.fixture,
                    )
                except Exception:  # noqa: BLE001 - one claim fails alone
                    self.status.errors["LAUNCH_RECORD_FAILED"] += 1
                    return
                self.status.last_launch_at = claim.received_at

            async def on_gap(start: datetime, end: datetime, reason: str) -> None:
                self.status.launch_feed = "RECONNECTING"

            subscriber = PumpPortalSubscriber(
                self.port,
                self.url,
                meter,
                on_frame=on_frame,
                on_connect=on_connect,
                min_reconnect_seconds=LAUNCH_MIN_RECONNECT_SECONDS,
            )
            try:
                await subscriber.run(self.stop, on_claim, on_gap)
                self.failures = 0
            except PumpPortalStop as stopped:
                if stopped.reason.startswith("PROVIDER_FATAL"):
                    self.status.launch_feed = "ERROR"
                    self.status.errors[stopped.reason[:40]] += 1
                    # The free feed is not safety-critical: it rests a long time.
                    await self._wait(3_600.0)
                    continue
                self.failures += 1
            except BudgetExhausted as exhausted:
                self.status.errors[f"LAUNCH_{exhausted.code}"[:40]] += 1
                self.failures += 1
            except Exception as error:  # noqa: BLE001 - the free feed fails alone
                self.status.errors[f"LAUNCH_{type(error).__name__}"[:40]] += 1
                self.failures += 1
            if self.stop.is_set():
                break
            self.status.launch_feed = "RECONNECTING"
            step = min(max(self.failures, 1), len(BACKOFF_SECONDS)) - 1
            await self._wait(BACKOFF_SECONDS[step] * 6)
        self.status.launch_feed = "STOPPED"

    async def _wait(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), max(seconds, LAUNCH_MIN_RECONNECT_SECONDS))


async def replay(
    sessions: async_sessionmaker[AsyncSession],
    notifications: Iterable[tuple[Mapping[str, Any], datetime]],
    *,
    source: SourceSpec,
    now: datetime,
    fixture: bool = False,
    batch: int = 500,
) -> dict[str, Any]:
    """Recorded `logsNotification` results through the live path (`ingest`):
    the offline proof of the pipeline. Returns the summed counts."""
    totals = Counter[str]()
    pending: list[StreamTrade] = []

    async def flush() -> None:
        if not pending:
            return
        report = await ingest(
            sessions,
            list(pending),
            source=source,
            now=now,
            fixture=fixture,
            day_source=REPLAY_SOURCE,
            markets=False,
        )
        pending.clear()
        totals["trades"] += report.trades
        totals["trades_new"] += report.trades_new
        totals["traders_new"] += report.traders_new
        totals["traders_known"] += report.traders_known

    for notification, received in notifications:
        totals["notifications"] += 1
        decoded = decode_notification(notification, received)
        totals["rejects"] += len(decoded.rejects)
        pending.extend(decoded.trades)
        if len(pending) >= batch:
            await flush()
    await flush()
    return dict(totals)


def journal_notifications(path: Any) -> Iterable[tuple[Mapping[str, Any], datetime]]:
    """The `logs` entries of one stream journal (`trades.find_journals`)."""
    with open(path, "rb") as handle:
        for raw in handle:
            try:
                document = json.loads(raw)
            except ValueError:
                continue
            entry = document.get("entry") if isinstance(document, dict) else None
            if not isinstance(entry, dict) or entry.get("kind") != "logs":
                continue
            notification = entry.get("raw")
            try:
                received = datetime.fromisoformat(str(entry.get("received_at")))
            except ValueError:
                continue
            if isinstance(notification, dict):
                yield notification, received if received.tzinfo else received.replace(tzinfo=UTC)


__all__ = [
    "BACKOFF_SECONDS",
    "HELIUS_SOURCE",
    "LAUNCH_SOURCE",
    "MAYHEM_SLOTS",
    "ROTATION",
    "RULES",
    "SESSION_BYTES",
    "SESSION_RESERVED",
    "WATCH_SLOTS",
    "DiscoveryFatal",
    "DiscoveryStatus",
    "IngestReport",
    "LaunchFeed",
    "LedgerGate",
    "Market",
    "TradeWatcher",
    "Watch",
    "after_watch",
    "bonding_curve_address",
    "end_watch",
    "estimated_credits",
    "ingest",
    "journal_notifications",
    "launch_source",
    "live_source",
    "load_markets",
    "mark_watch",
    "paced_allowance",
    "pick",
    "record_launch",
    "release_watching",
    "replay",
    "seed_known_markets",
    "upsert_market",
    "watch_due_end",
]
