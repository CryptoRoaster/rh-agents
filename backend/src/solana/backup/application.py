"""Whether this code can read a restored database: asked of the code that will."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from src.solana import persistence as discovery
from src.solana.discovery.sql import SCHEMA as DISCOVERY
from src.solana.markets import persistence as markets
from src.solana.markets.sql import SCHEMA as MARKETS
from src.solana.providerbudget import persistence as budget
from src.solana.providerbudget.sql import SCHEMA as BUDGET
from src.solana.signals import evaluation
from src.solana.signals import persistence as signals
from src.solana.signals import sql as s
from src.solana.wallets import persistence as wallets
from src.solana.wallets.sql import SCHEMA as WALLETS


def _version(found: int | None, known: int) -> dict[str, Any]:
    return {"readable": found is not None and found <= known, "version": found, "known": known}


async def _signals(connection: AsyncConnection) -> dict[str, Any]:
    async with AsyncSession(bind=connection) as session:
        reason = await signals.usable(session)
        if reason is not None:
            return {"readable": False, "reason": reason}
        verdicts = await evaluation.judged(session)
        newest = await session.scalar(select(func.max(s.signals.c.signal_at)))
        return {
            "readable": True,
            "version": signals.VERSION,
            "known": signals.VERSION,
            "hypotheses": await session.scalar(select(func.count()).select_from(s.hypotheses)),
            "frozen_for_this_code": sorted(await evaluation.frozen(session)),
            "verdicts": sum(len(item) for item in verdicts.values()),
            "newest_signal_at": None if newest is None else newest.isoformat(),
        }


async def readable(connection: AsyncConnection) -> dict[str, dict[str, Any]]:
    """Per schema of this project that the database holds: can this code read it?"""
    found: dict[str, dict[str, Any]] = {}

    async def there(schema: str) -> bool:
        query = text("SELECT to_regnamespace(:name) IS NOT NULL")
        return bool(await connection.scalar(query, {"name": schema}))

    if await there(WALLETS):
        await wallets.assert_wallet_database(connection)
        known = wallets.MIGRATIONS[-1].version
        found[WALLETS] = _version(await wallets.schema_version(connection), known)
    if await there(MARKETS):
        known = markets.MIGRATIONS[-1].version
        found[MARKETS] = _version(await markets.schema_version(connection), known)
    if await there(BUDGET):
        version = await budget.schema_version(connection)
        found[BUDGET] = _version(version, budget.VERSION)
    if await there(DISCOVERY):
        known = discovery.MIGRATIONS[-1].version
        found[DISCOVERY] = _version(await discovery.schema_version(connection), known)
    if await there(s.SCHEMA):
        await signals.assert_signal_database(connection)
        found[s.SCHEMA] = await _signals(connection)
    return found
