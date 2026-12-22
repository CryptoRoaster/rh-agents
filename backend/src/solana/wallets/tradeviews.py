"""Read-only views of the observed trades (`wi_trades`) for the cockpit.

Both views state what the data is: recorded curve trades of the followed
curves in the recorded windows, imported offline. A wallet with too few closed
positions or an incomplete history gets `INSUFFICIENT_DATA`, never a verdict.
Wallets are listed by activity (trade count), never by result.
"""

from collections import defaultdict
from datetime import datetime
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
    sources,
    trade_import_progress,
    trade_rejects,
    trades,
    wallets,
)

TRADE_SCHEMA: Final = 4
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


async def trade_summary(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with sessions() as session:
        if await _ready(session) is None:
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
    performances = {
        address: wallet_performance(address, items) for address, items in by_wallet.items()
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
        if await _ready(session) is None:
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
    truncated = len(rows) > MAX_WALLET_TRADES
    rows = rows[:MAX_WALLET_TRADES]
    performance = wallet_performance(address, [row._mapping for row in rows])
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


__all__ = ["MAX_WALLET_TRADES", "TRADE_SCHEMA", "trade_summary", "wallet_trades"]
