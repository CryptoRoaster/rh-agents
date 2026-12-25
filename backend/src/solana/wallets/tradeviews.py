"""Read-only views of the observed trades (`wi_trades`) for the cockpit.

Both views state what the data is: recorded curve trades of the followed
curves in the recorded windows, imported offline. A wallet with too few closed
positions or an incomplete history gets `INSUFFICIENT_DATA`, never a verdict.
Wallets are listed by activity (trade count), never by result.
"""

from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.performance import (
    LABEL,
    MIN_CLOSED_POSITIONS,
    evaluable,
    wallet_performance,
)
from src.solana.wallets.persistence import schema_version
from src.solana.wallets.sql import (
    analysis_runs,
    enrichment_items,
    enrichment_state,
    provider_calls,
    sources,
    trade_import_progress,
    trade_rejects,
    trade_tx,
    trades,
    wallets,
)

TRADE_SCHEMA: Final = 4
ENRICH_SCHEMA: Final = 5
ENRICH_PROFILE: Final = "TRADE_ENRICH"
# A controller that has not written for this long is reported as not reporting
# (it writes at least every 30 s while it waits, and after every step).
NOT_REPORTING_SECONDS: Final = 300
MAX_SUMMARY_TRADES: Final = 250_000
MAX_WALLET_TRADES: Final = 20_000
MOST_ACTIVE: Final = 10
SCOPE: Final = (
    "Recorded pump.fun curve trades of the curves the stream pilots followed, in "
    "their recorded windows; imported offline from the journals, no provider call."
)
_COLUMNS: Final = (
    trades.c.signature,
    trades.c.event_index,
    trades.c.slot,
    trades.c.event_time,
    trades.c.wallet,
    trades.c.mint,
    trades.c.side,
    trades.c.quote_mint,
    trades.c.quote_amount,
    trades.c.token_amount,
    trades.c.fee,
    trades.c.creator_fee,
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def _ready(session: AsyncSession) -> int | None:
    version = await schema_version(await session.connection())
    return version if version is not None and version >= TRADE_SCHEMA else None


def _unavailable() -> dict[str, Any]:
    return {
        "available": False,
        "reason": f"WALLET_SCHEMA_BELOW_{TRADE_SCHEMA}: the trade history needs wallet "
        "schema version 4 (migration not applied)",
    }


async def _enrichment_rows(
    session: AsyncSession, version: int, addresses: list[str] | None = None
) -> tuple[dict[str, list[Mapping[Any, Any]]], dict[str, frozenset[str]]]:
    """Fetched transactions and the mints read to their start, per wallet (v5)."""
    if version < ENRICH_SCHEMA:
        return {}, {}
    query = select(trade_tx)
    done = select(enrichment_items.c.wallet, enrichment_items.c.mint).where(
        enrichment_items.c.state == "DONE", enrichment_items.c.account_confirmed.is_(True)
    )
    if addresses is not None:
        query = query.where(trade_tx.c.wallet.in_(addresses))
        done = done.where(enrichment_items.c.wallet.in_(addresses))
    tx_rows: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for row in (await session.execute(query)).all():
        tx_rows[str(row.wallet)].append(row._mapping)
    complete: dict[str, set[str]] = defaultdict(set)
    for row in (await session.execute(done)).all():
        complete[str(row.wallet)].add(str(row.mint))
    return tx_rows, {wallet: frozenset(mints) for wallet, mints in complete.items()}


async def trade_summary(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with sessions() as session:
        version = await _ready(session)
        if version is None:
            return _unavailable()
        total = int((await session.execute(select(func.count()).select_from(trades))).scalar() or 0)
        rows = (
            await session.execute(
                select(*_COLUMNS)
                .order_by(trades.c.wallet, trades.c.slot, trades.c.signature, trades.c.event_index)
                .limit(MAX_SUMMARY_TRADES)
            )
        ).all()
        sides = dict(
            (await session.execute(select(trades.c.side, func.count()).group_by(trades.c.side)))
            .tuples()
            .all()
        )
        kinds = dict(
            (
                await session.execute(
                    select(trades.c.curve_kind, func.count()).group_by(trades.c.curve_kind)
                )
            )
            .tuples()
            .all()
        )
        span = (
            await session.execute(
                select(func.min(trades.c.event_time), func.max(trades.c.event_time))
            )
        ).one()
        mints = int(
            (await session.execute(select(func.count(func.distinct(trades.c.mint))))).scalar() or 0
        )
        journals = (
            await session.execute(
                select(trade_import_progress, sources.c.label)
                .join(sources, sources.c.source_key == trade_import_progress.c.source_key)
                .order_by(sources.c.label)
            )
        ).all()
        rejects = dict(
            (
                await session.execute(
                    select(trade_rejects.c.reason, func.count()).group_by(trade_rejects.c.reason)
                )
            )
            .tuples()
            .all()
        )
        by_wallet: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            by_wallet[row.wallet].append(row._mapping)
        known = (
            set(
                (
                    await session.execute(
                        select(wallets.c.address).where(wallets.c.address.in_(list(by_wallet)))
                    )
                )
                .scalars()
                .all()
            )
            if by_wallet
            else set()
        )
        tx_rows, complete = await _enrichment_rows(session, version)
    performances = {
        address: wallet_performance(
            address,
            items,
            tx_rows=tx_rows.get(address, ()),
            complete_mints=complete.get(address, frozenset()),
        )
        for address, items in by_wallet.items()
    }
    counts: dict[str, int] = defaultdict(int)
    for journal in journals:
        for key, value in (journal.counts or {}).items():
            counts[key] += int(value)
    ranked = sorted(performances.values(), key=lambda p: (-int(p["trades"]), p["address"]))
    return {
        "available": True,
        "scope": SCOPE,
        "label": LABEL,
        "trades": total,
        "trades_read": len(rows),
        "truncated": total > len(rows),
        "buys": int(sides.get("BUY", 0)),
        "sells": int(sides.get("SELL", 0)),
        "curve_kinds": {str(k): int(v) for k, v in kinds.items()},
        "first_trade_at": _iso(span[0]),
        "last_trade_at": _iso(span[1]),
        "wallets": len(performances),
        "mints": mints,
        "wallets_in_memory": len(known),
        "wallets_evaluable": sum(1 for p in performances.values() if evaluable(p)),
        "wallets_sufficient": sum(
            1 for p in performances.values() if p["verdict"] == "OBSERVED_ONLY"
        ),
        "wallets_history_complete": sum(
            1 for p in performances.values() if p["history"] == "COMPLETE_IN_OBSERVATION"
        ),
        "wallets_with_sells_without_buy": sum(
            1 for p in performances.values() if p["sells_without_buy"]
        ),
        "wallets_with_open_positions": sum(1 for p in performances.values() if p["positions_open"]),
        "wallets_bot_like": sum(1 for p in performances.values() if p["bot_like"]),
        "sufficient_rule": f"at least {MIN_CLOSED_POSITIONS} closed positions, history "
        "matched for at least 90 % of sold tokens",
        "import": {
            "journals": [
                {
                    "label": journal.label,
                    "source_key": journal.source_key,
                    "status": journal.status,
                    "lines_done": int(journal.lines_done),
                    "counts": journal.counts,
                    "updated_at": _iso(journal.updated_at),
                }
                for journal in journals
            ],
            "complete": sum(1 for journal in journals if journal.status == "COMPLETE"),
            "failed_tx_excluded": counts.get("failed_tx", 0),
            "duplicates_skipped": counts.get("trades_known", 0),
            "rejects": {str(k): int(v) for k, v in rejects.items()},
            "provider_calls": 0,
        },
        "most_active": [
            {
                "address": p["address"],
                "trades": p["trades"],
                "mints": p["mints"],
                "positions_closed": p["positions_closed"],
                "history": p["history"],
                "verdict": p["verdict"],
                "bot_like": p["bot_like"],
                "in_memory": p["address"] in known,
            }
            for p in ranked[:MOST_ACTIVE]
        ],
        "most_active_rule": "by observed trade count, never by result",
    }


async def wallet_trades(
    sessions: async_sessionmaker[AsyncSession], address: str, *, limit: int
) -> dict[str, Any]:
    async with sessions() as session:
        version = await _ready(session)
        if version is None:
            return _unavailable()
        rows = (
            await session.execute(
                select(*_COLUMNS, trades.c.curve_kind, sources.c.label)
                .join(sources, sources.c.source_key == trades.c.source_key)
                .where(trades.c.wallet == address)
                .order_by(trades.c.slot, trades.c.signature, trades.c.event_index)
                .limit(MAX_WALLET_TRADES + 1)
            )
        ).all()
        in_memory = (
            await session.execute(select(wallets.c.address).where(wallets.c.address == address))
        ).first() is not None
        tx_rows, complete = await _enrichment_rows(session, version, [address])
    truncated = len(rows) > MAX_WALLET_TRADES
    rows = rows[:MAX_WALLET_TRADES]
    performance = wallet_performance(
        address,
        [row._mapping for row in rows],
        tx_rows=tx_rows.get(address, ()),
        complete_mints=complete.get(address, frozenset()),
    )
    recent = list(reversed(rows))[:limit]
    return {
        "available": True,
        "address": address,
        "scope": SCOPE,
        "in_memory": in_memory,
        "truncated": truncated,
        "performance": performance,
        "trades": [
            {
                "signature": row.signature,
                "event_index": row.event_index,
                "slot": row.slot,
                "event_time": _iso(row.event_time),
                "mint": row.mint,
                "side": row.side,
                "quote": "SOL" if row.quote_mint is None else row.quote_mint,
                "quote_amount": str(int(row.quote_amount)),
                "token_amount": str(int(row.token_amount)),
                "known_fees": str(int(row.fee) + int(row.creator_fee)),
                "curve_kind": row.curve_kind,
                "source": row.label,
            }
            for row in recent
        ],
        "trades_total": len(rows),
    }


async def enrichment_status(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """The continuous enrichment as stored: controller state, queue, quality, credits.

    Read only. The controller writes its state to `wi_enrichment_state`; one
    that stopped writing is named NOT_REPORTING (never shown as running)."""
    from src.solana.wallets import enrichment as en

    async with sessions() as session:
        version = await schema_version(await session.connection())
        if version is None or version < ENRICH_SCHEMA:
            return {
                "available": False,
                "reason": f"WALLET_SCHEMA_BELOW_{ENRICH_SCHEMA}: the enrichment needs wallet "
                "schema version 5 (migration not applied)",
            }
        state = (
            await session.execute(
                select(enrichment_state).order_by(enrichment_state.c.updated_at.desc()).limit(1)
            )
        ).first()
        classes = dict(
            (
                await session.execute(
                    select(trade_tx.c.classification, func.count()).group_by(
                        trade_tx.c.classification
                    )
                )
            )
            .tuples()
            .all()
        )
        calls = (
            await session.execute(
                select(
                    provider_calls.c.method,
                    provider_calls.c.outcome,
                    provider_calls.c.reserved,
                    provider_calls.c.expected,
                    provider_calls.c.at,
                )
                .join(analysis_runs, analysis_runs.c.run_id == provider_calls.c.run_id)
                .where(analysis_runs.c.profile == ENRICH_PROFILE)
            )
        ).all()
        last_run = (
            await session.execute(
                select(analysis_runs)
                .where(analysis_runs.c.profile == ENRICH_PROFILE)
                .order_by(analysis_runs.c.started_at.desc())
                .limit(1)
            )
        ).first()
    progress = await en.batch_progress(sessions)
    current = now()
    today = current.date()
    used_today = [c for c in calls if c.at is not None and _aware(c.at).date() == today]
    controller: dict[str, Any] | None = None
    if state is not None:
        heartbeat = _aware(state.heartbeat_at) if state.heartbeat_at else None
        silent = heartbeat is None or current - heartbeat > timedelta(seconds=NOT_REPORTING_SECONDS)
        finished = state.state in ("STOPPED", "ERROR")
        detail = dict(state.detail or {})
        controller = {
            "series_id": state.series_id,
            "state": state.state if finished or not silent else "NOT_REPORTING",
            "reported_state": state.state,
            "reason": state.reason,
            "window_id": state.window_id,
            "current_wallet": state.current_wallet,
            "current_mint": state.current_mint,
            "started_at": _iso(state.started_at),
            "progress_at": _iso(state.progress_at),
            "heartbeat_at": _iso(state.heartbeat_at),
            "resume_at": detail.get("resume_at"),
            "budget": detail.get("budget"),
            "is_fixture": bool(state.is_fixture),
        }
    wallets_done = sum(1 for w in progress["wallets"] if w["state"] == "DONE") if progress else 0
    return {
        "available": True,
        "scope": "Trade histories of the selected wallets, extended from their token "
        "accounts (read-only provider methods under the shared budget ledger).",
        "controller": controller,
        "batch": progress,
        "wallets_selected": len(progress["wallets"]) if progress else 0,
        "wallets_done": wallets_done,
        "wallets_remaining": (len(progress["wallets"]) - wallets_done) if progress else 0,
        "quality": {
            "transactions": {str(k): int(v) for k, v in classes.items()},
            "trades_added": progress["trades_added"] if progress else 0,
            "transactions_known_skipped": progress["transactions_known"] if progress else 0,
            "token_accounts_confirmed": progress["account_confirmed"] if progress else 0,
            "token_accounts_not_confirmed": progress["account_not_confirmed"] if progress else 0,
            "items_failed": (progress["items"].get("FAILED", 0) if progress else 0),
            "items_skipped": (progress["items"].get("SKIPPED", 0) if progress else 0),
            "unsupported": progress["unsupported"] if progress else 0,
        },
        "credits": {
            "requests": len(calls),
            "reserved": sum(int(c.reserved) for c in calls),
            "expected": sum(int(c.expected) for c in calls),
            "requests_today": len(used_today),
            "reserved_today": sum(int(c.reserved) for c in used_today),
            "not_ok": sum(1 for c in calls if c.outcome != "OK"),
            "basis": "the wallet memory's audit of every request (reserved in the "
            "shared ledger before it was sent); billed credits only from operator "
            "statements",
        },
        "last_pass": None
        if last_run is None
        else {
            "approval_id": last_run.approval_id,
            "status": last_run.status,
            "stop_reason": last_run.stop_reason,
            "started_at": _iso(last_run.started_at),
            "finished_at": _iso(last_run.finished_at),
        },
        "last_progress_at": progress["last_progress_at"] if progress else None,
    }


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


__all__ = [
    "ENRICH_SCHEMA",
    "MAX_WALLET_TRADES",
    "TRADE_SCHEMA",
    "enrichment_status",
    "trade_summary",
    "wallet_trades",
]
