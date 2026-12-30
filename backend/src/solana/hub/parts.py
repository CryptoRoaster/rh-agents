"""What every view of the hub shares: guarded parts, a short memory, time."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import case, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.signals import persistence as signal_store
from src.solana.signals.views import NotAvailable
from src.solana.wallets.research.history import utc

Sessions = async_sessionmaker[AsyncSession]
PART_SECONDS: Final = 5.0  # below the proxy's own limit, so a slow part is named
SUPPLEMENT_SECONDS: Final = 2.0  # what an answer can do without; well inside its part


def iso(value: datetime | None) -> str | None:
    return None if value is None else utc(value).isoformat()


def tally(condition: Any) -> Any:
    """How many rows meet a condition, zero for none."""
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def share(part: float | None, whole: float | None) -> float | None:
    return None if part is None or not whole else round(part / whole, 4)


def away(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


async def part(call: Awaitable[dict[str, Any]], *, seconds: float = PART_SECONDS) -> dict[str, Any]:
    """The answer of one source, or why it has none. A fault here stays here."""
    try:
        found = await asyncio.wait_for(call, seconds)
    except NotAvailable as error:
        return away(str(error))
    except TimeoutError:
        return away("TOO_SLOW")
    except signal_store.UNREACHABLE:
        return away("UNREACHABLE")
    return {"available": True, **found}


async def together(**calls: Awaitable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Several sources at once: slow ones cost their time once, not one after another."""
    return dict(zip(calls, await asyncio.gather(*map(part, calls.values())), strict=True))


async def ready(store: Sessions | None) -> Sessions:
    """The signal store if this code can read it."""
    if store is None:
        raise NotAvailable("SIGNAL_STORE_NOT_CONFIGURED")
    async with store() as session:
        why = await signal_store.usable(session)
    if why is not None:
        raise NotAvailable(why)
    return store


def given(source: Sessions | None) -> Sessions:
    if source is None:
        raise NotAvailable("WALLET_DATABASE_NOT_CONFIGURED")
    return source


class Kept:
    """Answers kept for some seconds; the same question is computed once at a time."""

    def __init__(self, limit: int = 64) -> None:
        self.limit = limit
        self.values: dict[str, tuple[float, dict[str, Any]]] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    async def get(
        self, key: str, seconds: float, build: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        async with self.locks.setdefault(key, asyncio.Lock()):
            found = self.values.get(key)
            if found is not None and time.monotonic() < found[0]:
                return found[1]
            value = await build()
            if len(self.values) >= self.limit:
                self.values.pop(min(self.values, key=lambda k: self.values[k][0]))
            self.values[key] = (time.monotonic() + seconds, value)
            return value


def spread(values: Sequence[float]) -> dict[str, Any]:
    """Median, 95th percentile (nearest rank) and maximum; nothing for no value."""
    if not values:
        return {"n": 0, "median": None, "p95": None, "max": None}
    own = sorted(values)
    middle = len(own) // 2
    median = own[middle] if len(own) % 2 else (own[middle - 1] + own[middle]) / 2
    rank = max(0, -(-95 * len(own) // 100) - 1)
    return {
        "n": len(own), "median": round(median, 1), "p95": round(own[rank], 1),
        "max": round(own[-1], 1),
    }  # fmt: skip
