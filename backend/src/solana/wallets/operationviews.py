"""The continuous wallet operation on the cockpit (read only).

Everything here is read from the wallet memory as stored: the controller's
row (`wi_enrichment_state`, its `detail.discovery` for the discovery), the
trades and their three moments (program clock, first receipt, database
import), the per-address activity (`wi_wallet_activity`) and the discovery's
day counters (`wi_discovery_days`, written as it runs, never back-filled).

Growth counts unique addresses: an address is one row in `wi_wallets` (or,
before the register was synced, the union of register and trade addresses),
however many roles and sources it has. "New" means first received by this
system (`first_known_at`); the database import time is shown apart, so a
historical import is never counted as a discovery of today.
"""

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.persistence import schema_version
from src.solana.wallets.sql import (
    analysis_queue,
    discovery_days,
    discovery_markets,
    enrichment_items,
    enrichment_state,
    operation_days,
    trade_tx,
    trades,
    wallet_activity,
    wallet_lifecycle,
    wallet_roles,
    wallets,
)

DISCOVERY_SCHEMA: Final = 7
LIFECYCLE_SCHEMA: Final = 8
EFFICIENCY_DAYS: Final = 7
PUMPSWAP_PROGRAM: Final = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
NOT_REPORTING_SECONDS: Final = 300
HISTORY_DAYS: Final = 30
CREATOR_ROLES: Final = ("CURVE_CREATOR", "EVENT_CREATOR", "CREATE_SIGNER_CLAIMED")
LIVE_PREFIX: Final = "stream:"


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    aware = _aware(value)
    return None if aware is None else aware.isoformat()


def _day(value: datetime) -> date:
    aware = _aware(value)
    assert aware is not None
    return aware.astimezone(UTC).date()


def next_step(state: str | None, reason: str | None, resume_at: str | None) -> dict[str, Any]:
    """What the controller does next, as a code the cockpit words."""
    if state == "RUNNING":
        return {"code": "WINDOW_RUNNING", "at": None}
    if state == "NOT_REPORTING":
        return {"code": "UNKNOWN_NOT_REPORTING", "at": None, "reason": reason}
    if state in ("WAITING_FOR_BUDGET", "WAITING_FOR_WORK", "COOLDOWN", "RECOVERING"):
        return {"code": f"RESUME_{state}", "at": resume_at, "reason": reason}
    if state in ("STOPPED", "ERROR"):
        return {"code": "NONE_UNTIL_OPERATOR", "at": None, "reason": reason}
    return {"code": "STARTING", "at": None}


async def operation_status(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    current = now()
    today = current.date()
    async with sessions() as session:
        version = await schema_version(await session.connection())
        if version is None or version < DISCOVERY_SCHEMA:
            return {
                "available": False,
                "reason": f"WALLET_SCHEMA_BELOW_{DISCOVERY_SCHEMA}: the continuous operation "
                "needs wallet schema version 7 (migration not applied)",
            }
        state = (
            await session.execute(
                select(enrichment_state).order_by(enrichment_state.c.updated_at.desc()).limit(1)
            )
        ).first()
        controller = _controller(state, current)
        growth = await _growth(session, current)
        history = await _history(session, today)
        budget = await _discovery_budget(session, today)
        permanent = (
            await _permanent(session, current, today) if version >= LIFECYCLE_SCHEMA else None
        )
        markets = dict(
            (
                await session.execute(
                    select(discovery_markets.c.state, func.count()).group_by(
                        discovery_markets.c.state
                    )
                )
            )
            .tuples()
            .all()
        )
    return {
        "available": True,
        "schema": version,
        "controller": controller,
        "discovery": controller.pop("discovery"),
        "next_step": next_step(
            controller["state"], controller["reason"], controller.get("resume_at")
        ),
        "growth": growth,
        "history": history,
        "discovery_budget": budget,
        "operation": permanent,
        "markets": {str(key): int(value) for key, value in markets.items()},
        "basis": {
            "new": "first received by this system (first_known_at); the database import "
            "time is counted apart",
            "unique": "one address once, whatever its roles and sources",
            "credits": "reserved (ledger), estimated (1 + 2 per started 0.1 MB) and billed "
            "(unknown until the provider states it) are kept apart",
            "history": "only days with real records; nothing is back-filled",
            "populations": "register = every distinct address with any role (traders, "
            "creators, funders, ...); traders = addresses with a decoded trade; wallets = "
            "traders that can sign (PDAs and token accounts are kept apart)",
            "origin": "a trader's growth origin is the source of its first received trade: "
            "the live market observation (stream:), the history enrichment (provider:) or "
            "a historical import (recorded journals and pilots)",
            "billed": "never estimated into a figure: the provider states it; the request "
            "count (one reservation each) is shown as the basis",
        },
    }


def _controller(state: Any, current: datetime) -> dict[str, Any]:
    if state is None:
        return {
            "series_id": None,
            "state": None,
            "reason": None,
            "reporting": False,
            "heartbeat_at": None,
            "discovery": None,
        }
    heartbeat = _aware(state.heartbeat_at)
    reporting = (
        heartbeat is not None and (current - heartbeat).total_seconds() <= NOT_REPORTING_SECONDS
    )
    detail = dict(state.detail or {})
    discovery = detail.get("discovery")
    if isinstance(discovery, dict):
        discovery = {**discovery, "reporting": reporting}
    else:
        discovery = None
    return {
        "series_id": state.series_id,
        "state": state.state if reporting else "NOT_REPORTING",
        "stored_state": state.state,
        "reason": state.reason,
        "reporting": reporting,
        "heartbeat_at": _iso(heartbeat),
        "progress_at": _iso(state.progress_at),
        "window_id": state.window_id,
        "current_wallet": state.current_wallet,
        "current_mint": state.current_mint,
        "resume_at": detail.get("resume_at"),
        "intake": detail.get("intake"),
        "mode": detail.get("mode") or "SERIES",
        "recoveries": int(detail.get("recoveries") or 0),
        "database_fault": detail.get("database_fault"),
        "last_intake_at": detail.get("last_intake_at"),
        "budget": detail.get("budget"),
        "discovery": discovery,
    }


async def _scalar(session: AsyncSession, query: Any) -> int:
    return int((await session.execute(query)).scalar() or 0)


async def _growth(session: AsyncSession, current: datetime) -> dict[str, Any]:
    start_today = datetime(current.year, current.month, current.day, tzinfo=UTC)
    registered = await _scalar(session, select(func.count()).select_from(wallets))
    traders = await _scalar(session, select(func.count()).select_from(wallet_activity))
    traders_not_registered = await _scalar(
        session,
        select(func.count())
        .select_from(wallet_activity)
        .where(wallet_activity.c.address.not_in(select(wallets.c.address))),
    )
    last_received = (await session.execute(select(func.max(trades.c.known_at)))).scalar()
    last_imported = (await session.execute(select(func.max(trades.c.imported_at)))).scalar()
    last_live = (
        await session.execute(
            select(func.max(trades.c.known_at)).where(trades.c.source_key.startswith(LIVE_PREFIX))
        )
    ).scalar()

    def since(column: Any, days: int) -> Any:
        return (
            select(func.count())
            .select_from(wallet_activity)
            .where(column >= current - timedelta(days=days))
        )

    return {
        "unique_addresses": registered + traders_not_registered,
        "registered": registered,
        "traders": traders,
        "new_traders_today": await _scalar(
            session,
            select(func.count())
            .select_from(wallet_activity)
            .where(wallet_activity.c.first_known_at >= start_today),
        ),
        "new_traders_7d": await _scalar(session, since(wallet_activity.c.first_known_at, 7)),
        "new_traders_30d": await _scalar(session, since(wallet_activity.c.first_known_at, 30)),
        "imported_today": await _scalar(
            session,
            select(func.count())
            .select_from(wallet_activity)
            .where(wallet_activity.c.first_imported_at >= start_today),
        ),
        "recurring_traders": await _scalar(
            session,
            select(func.count())
            .select_from(wallet_activity)
            .where(wallet_activity.c.active_days >= 2),
        ),
        "bot_like": sum(
            1
            for flags in (await session.execute(select(wallet_activity.c.bot_flags))).scalars()
            if flags
        ),
        "trades_today": await _scalar(
            session,
            select(func.count()).select_from(trades).where(trades.c.known_at >= start_today),
        ),
        "trades_live": await _scalar(
            session,
            select(func.count())
            .select_from(trades)
            .where(trades.c.source_key.startswith(LIVE_PREFIX)),
        ),
        "creators": await _scalar(
            session,
            select(func.count(func.distinct(wallet_roles.c.address))).where(
                wallet_roles.c.role.in_(CREATOR_ROLES)
            ),
        ),
        "in_queue": await _scalar(
            session,
            select(func.count())
            .select_from(wallet_activity)
            .where(wallet_activity.c.analysis_state.in_(("QUEUED", "IN_ANALYSIS"))),
        ),
        "pending_intake": await _scalar(
            session,
            select(func.count())
            .select_from(wallet_activity)
            .where(
                wallet_activity.c.next_need.in_(("FIRST_ANALYSIS", "HISTORY_GAP", "NEW_ACTIVITY"))
            ),
        ),
        "analysed": await _scalar(
            session,
            select(func.count())
            .select_from(wallet_activity)
            .where(wallet_activity.c.analysis_state == "DONE"),
        ),
        "auto_admitted": await _scalar(
            session,
            select(func.count(func.distinct(analysis_queue.c.address))).where(
                analysis_queue.c.note.contains(":CONT:", autoescape=True)
            ),
        ),
        "improved_history": await _scalar(
            session,
            select(func.count(func.distinct(trades.c.wallet))).where(
                trades.c.source_key.startswith("provider:", autoescape=True)
            ),
        ),
        "last_trade_received_at": _iso(last_received),
        "last_trade_imported_at": _iso(last_imported),
        "last_live_trade_at": _iso(last_live),
    }


async def _history(session: AsyncSession, today: date) -> list[dict[str, Any]]:
    """Per UTC day of the last `HISTORY_DAYS` with any record: new traders (first
    received), new trades (received), history trades the enrichment added,
    the cumulative unique traders, and the live discovery's credits."""
    start = today - timedelta(days=HISTORY_DAYS - 1)
    start_at = datetime(start.year, start.month, start.day, tzinfo=UTC)
    firsts = (await session.execute(select(wallet_activity.c.first_known_at))).scalars().all()
    before = sum(1 for value in firsts if _day(value) < start)
    new_by_day: dict[date, int] = defaultdict(int)
    for value in firsts:
        if _day(value) >= start:
            new_by_day[_day(value)] += 1
    trade_rows = (
        await session.execute(
            select(trades.c.known_at, trades.c.source_key).where(trades.c.known_at >= start_at)
        )
    ).all()
    trades_by_day: dict[date, int] = defaultdict(int)
    added_by_day: dict[date, int] = defaultdict(int)
    for row in trade_rows:
        trades_by_day[_day(row.known_at)] += 1
        if str(row.source_key).startswith("provider:"):
            added_by_day[_day(row.known_at)] += 1
    days = (
        await session.execute(select(discovery_days).where(discovery_days.c.day >= start))
    ).all()
    live: dict[date, dict[str, Any]] = defaultdict(
        lambda: {"credits_reserved": 0, "credits_estimated": Decimal(0), "traders_new": 0}
    )
    for row in days:
        if row.source != "HELIUS_LOGS":
            continue
        entry = live[row.day]
        entry["credits_reserved"] += int(row.credits_reserved)
        entry["credits_estimated"] += Decimal(row.credits_estimated)
        entry["traders_new"] += int(row.traders_new)
    result: list[dict[str, Any]] = []
    cumulative = before
    for offset in range(HISTORY_DAYS):
        day = start + timedelta(days=offset)
        cumulative += new_by_day.get(day, 0)
        found = live.get(day)
        if not (new_by_day.get(day) or trades_by_day.get(day) or found):
            continue  # a day without any record is not shown as zero growth
        reserved = int(found["credits_reserved"]) if found else 0
        live_new = int(found["traders_new"]) if found else 0
        result.append(
            {
                "day": day.isoformat(),
                "new_traders": new_by_day.get(day, 0),
                "cumulative_traders": cumulative,
                "new_trades": trades_by_day.get(day, 0),
                "history_trades_added": added_by_day.get(day, 0),
                "live_new_traders": live_new,
                "discovery_credits_reserved": reserved,
                "discovery_credits_estimated": str(found["credits_estimated"]) if found else "0",
                "reserved_per_new_trader": round(reserved / live_new, 1) if live_new else None,
            }
        )
    return result


async def _discovery_budget(session: AsyncSession, today: date) -> dict[str, Any]:
    rows = (
        await session.execute(select(discovery_days).where(discovery_days.c.day == today))
    ).all()
    by_source = {str(row.source): row for row in rows}
    helius = by_source.get("HELIUS_LOGS")
    launches = by_source.get("PUMPPORTAL_NEW_TOKEN")
    intake = by_source.get("INTAKE")
    return {
        "day": today.isoformat(),
        "reserved_today": int(helius.credits_reserved) if helius else 0,
        "estimated_today": str(helius.credits_estimated) if helius else "0",
        "billed_today": None,
        "connected_seconds_today": int(helius.connected_seconds) if helius else 0,
        "outage_seconds_today": int(helius.outage_seconds) if helius else 0,
        "reconnects_today": int(helius.reconnects) if helius else 0,
        "trades_today": int(helius.trades) if helius else 0,
        "traders_new_today": int(helius.traders_new) if helius else 0,
        "launches_today": int(launches.launches) if launches else 0,
        "tasks_created_today": int(intake.tasks_created) if intake else 0,
        "errors_today": dict(helius.errors or {}) if helius else {},
    }


def origin_of(source_key: str) -> str:
    if source_key.startswith(LIVE_PREFIX):
        return "MARKET_OBSERVATION"
    if source_key.startswith("provider:"):
        return "HISTORY_ENRICHMENT"
    return "HISTORICAL_IMPORT"


def _ratio(numerator: int, denominator: int, digits: int = 1) -> float | None:
    return round(numerator / denominator, digits) if denominator else None


async def _permanent(session: AsyncSession, current: datetime, today: date) -> dict[str, Any]:
    """The permanent operation's figures (schema 8): lifecycle, populations,
    queue, analysis, origin of growth, quality, budget and efficiency."""
    lifecycle = {
        str(key): int(value)
        for key, value in (
            await session.execute(
                select(wallet_lifecycle.c.lifecycle, func.count()).group_by(
                    wallet_lifecycle.c.lifecycle
                )
            )
        )
        .tuples()
        .all()
    }
    roles = {
        str(key): int(value)
        for key, value in (
            await session.execute(
                select(
                    wallet_roles.c.role, func.count(func.distinct(wallet_roles.c.address))
                ).group_by(wallet_roles.c.role)
            )
        )
        .tuples()
        .all()
    }
    kinds = {
        str(key): int(value)
        for key, value in (
            await session.execute(
                select(wallet_activity.c.address_kind, func.count()).group_by(
                    wallet_activity.c.address_kind
                )
            )
        )
        .tuples()
        .all()
    }
    items = {
        str(key): int(value)
        for key, value in (
            await session.execute(
                select(enrichment_items.c.state, func.count()).group_by(enrichment_items.c.state)
            )
        )
        .tuples()
        .all()
    }
    open_wallets = await _scalar(
        session,
        select(func.count(func.distinct(enrichment_items.c.wallet))).where(
            enrichment_items.c.state.in_(("PENDING", "LISTED"))
        ),
    )
    in_analysis = [
        str(row)
        for row in (
            await session.execute(
                select(enrichment_items.c.wallet)
                .where(enrichment_items.c.state == "LISTED")
                .distinct()
                .limit(10)
            )
        ).scalars()
    ]
    last_analysis = (
        await session.execute(
            select(func.max(enrichment_items.c.updated_at)).where(
                enrichment_items.c.state == "DONE"
            )
        )
    ).scalar()
    firsts = (
        await session.execute(
            select(wallet_activity.c.first_known_at, wallet_activity.c.first_source_key)
        )
    ).all()
    origin_total: dict[str, int] = defaultdict(int)
    origin_by_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    start = today - timedelta(days=HISTORY_DAYS - 1)
    for row in firsts:
        origin = origin_of(str(row.first_source_key))
        origin_total[origin] += 1
        day = _day(row.first_known_at)
        if day >= start:
            origin_by_day[day.isoformat()][origin] += 1
    since_24h = sum(
        1
        for row in firsts
        if (current - (_aware(row.first_known_at) or current)).total_seconds() <= 24 * 3600
    )
    week = today - timedelta(days=EFFICIENCY_DAYS - 1)
    days = (
        await session.execute(select(operation_days).where(operation_days.c.day >= start))
    ).all()
    enrich = [r for r in days if r.kind == "ENRICHMENT"]
    quality_by_day = {
        r.day.isoformat(): int(r.wallets_sufficient) for r in days if r.kind == "LIFECYCLE"
    }

    def total(rows: Any, name: str, since: date | None = None) -> int:
        return sum(int(getattr(r, name)) for r in rows if since is None or r.day >= since)

    enrich_today = [r for r in enrich if r.day == today]
    disc = (
        await session.execute(
            select(discovery_days).where(
                discovery_days.c.day >= week, discovery_days.c.source == "HELIUS_LOGS"
            )
        )
    ).all()
    disc_reserved = sum(int(r.credits_reserved) for r in disc)
    disc_new = sum(int(r.traders_new) for r in disc)
    reserved = total(enrich, "credits_reserved", week)
    known = total(enrich, "transactions_known", week) + total(enrich, "cache_hits", week)
    fetched = total(enrich, "transactions_fetched", week)
    skipped = total(enrich, "listings_skipped", week)
    sufficient_week = sum(v for k, v in quality_by_day.items() if k >= week.isoformat())
    classification = {
        str(key): int(value)
        for key, value in (
            await session.execute(
                select(trade_tx.c.classification, func.count()).group_by(trade_tx.c.classification)
            )
        )
        .tuples()
        .all()
    }
    quality = {
        "sufficient": lifecycle.get("SUFFICIENT", 0),
        "partial": lifecycle.get("PARTIAL", 0),
        "missing_cost_basis": await _scalar(
            session,
            select(func.count())
            .select_from(wallet_lifecycle)
            .where(wallet_lifecycle.c.sells_without_buy > 0),
        ),
        "items_failed_or_skipped": items.get("FAILED", 0) + items.get("SKIPPED", 0),
        "transactions": classification,
        "unsupported_7d": total(enrich, "tx_unsupported", week),
        "became_sufficient_by_day": [
            {"day": key, "wallets": value} for key, value in sorted(quality_by_day.items())
        ],
        "selection_bias": "the live discovery watches the markets it picks (rewatch, fresh "
        "launches and a seeded comparison sample): wallets of unwatched markets are "
        "under-represented",
    }
    return {
        "lifecycle": lifecycle,
        "populations": {
            "register": await _scalar(session, select(func.count()).select_from(wallets)),
            "traders": sum(kinds.values()),
            "wallets": kinds.get("SIGNING_KEY", 0),
            "not_wallets": sum(v for k, v in kinds.items() if k != "SIGNING_KEY"),
            "by_kind": kinds,
            "roles": roles,
        },
        "new_traders_24h": since_24h,
        "origin": {
            "total": dict(origin_total),
            "by_day": [{"day": key, **value} for key, value in sorted(origin_by_day.items())],
        },
        "queue": {
            "items": items,
            "open_items": items.get("PENDING", 0) + items.get("LISTED", 0),
            "open_wallets": open_wallets,
            "in_analysis": in_analysis,
        },
        "analysis": {
            "last_success_at": _iso(last_analysis),
            "windows_today": total(enrich_today, "windows"),
            "trades_added_today": total(enrich_today, "trades_added"),
        },
        "budget": {
            "enrichment_reserved_today": total(enrich_today, "credits_reserved"),
            "enrichment_requests_today": total(enrich_today, "requests"),
            "billed_today": None,
        },
        "efficiency": {
            "days": EFFICIENCY_DAYS,
            "reserved_per_new_wallet": _ratio(disc_reserved, disc_new),
            "reserved_per_added_trade": _ratio(reserved, total(enrich, "trades_added", week)),
            "reserved_per_newly_sufficient_wallet": _ratio(reserved, sufficient_week),
            "avoided_requests": known + skipped,
            "cache_hit_rate": _ratio(known, known + fetched, 3),
            "enrichment_reserved": reserved,
            "enrichment_requests": total(enrich, "requests", week),
            "discovery_reserved": disc_reserved,
            "basis": "reserved credits (ledger), 7 UTC days; avoided = transactions already "
            "stored or cached plus token-account listings skipped; billed credits unknown",
        },
        "quality": quality,
        "pumpswap_program": PUMPSWAP_PROGRAM,
    }


__all__ = ["DISCOVERY_SCHEMA", "LIFECYCLE_SCHEMA", "next_step", "operation_status", "origin_of"]
