"""The collector of an activated market directory. Without an activation it makes no
connection: the factory of the network port is not even called.

Two kinds of requests: the ranking pages, to find markets that exist already,
and the 5-minute bars of a found market, whose one answer shows more than three
days of activity at once. What it learns is the directory's word (`ingest.py`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from typing import Any, Final, Protocol

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import ingest, operate, rules, store
from src.solana.markets import sql as m
from src.solana.markets.adapters import geckoterminal as gt
from src.solana.wallets.research.history import utc

KEY: Final = "directory"
PAGES_EVERY: Final = timedelta(hours=1)
BARS_EVERY: Final = timedelta(hours=1)
REFUSED_REST: Final = timedelta(days=1)
MISMATCH_REST: Final = timedelta(days=365)  # which token is the base does not change
BACKOFF: Final = (60, 300, 900, 3_600)
MIN_BAR_LIQUIDITY: Final = 50_000
CYCLE_REQUESTS: Final = 4
SPACING_SECONDS: Final = 60 / operate.MAX_PER_MINUTE


class Port(Protocol):
    async def get(self, path: str, params: dict[str, str | int]) -> object: ...


PortFactory = Callable[[], AbstractAsyncContextManager[Port]]


async def _wanted(
    session: AsyncSession, now: datetime, limit: int, refused: Sequence[str] = ()
) -> list[tuple[str, str]]:
    """Markets whose activity one more request would settle: old and liquid first,
    never read before those read longest ago. Never chosen by a price change."""
    newest = (
        select(m.bar_spans.c.mint, func.max(m.bar_spans.c.known_at).label("read"))
        .group_by(m.bar_spans.c.mint)
        .subquery()
    )
    rows = await session.execute(
        select(m.markets.c.mint, m.markets.c.pool)
        .join(m.pools, m.pools.c.pool == m.markets.c.pool)
        .outerjoin(newest, newest.c.mint == m.markets.c.mint)
        .where(
            m.pools.c.liquidity_usd >= MIN_BAR_LIQUIDITY,
            m.pools.c.pool.not_in(list(refused)),
            or_(newest.c.read.is_(None), newest.c.read < now - BARS_EVERY),
        )
        .order_by(
            newest.c.read.is_not(None),
            newest.c.read,
            m.pools.c.liquidity_usd.desc(),
            m.markets.c.mint,
        )
        .limit(limit)
    )
    return [(r.mint, r.pool) for r in rows]


def _refused(memory: dict[str, Any], now: datetime) -> list[str]:
    return [
        pool
        for pool, at in (memory.get("refused") or {}).items()
        if now - datetime.fromisoformat(at) < REFUSED_REST
    ]


def _next_page(memory: dict[str, Any], now: datetime) -> tuple[str, int] | None:
    """The ranking is read in passes: every page of both orders, once an hour."""
    index = int(memory.get("page_index") or 0)
    total = len(gt.SORTS) * gt.MAX_PAGES
    if index >= total:
        done = memory.get("pages_done_at")
        if done and now - datetime.fromisoformat(done) < PAGES_EVERY:
            return None
        index = memory["page_index"] = 0
    return gt.SORTS[index // gt.MAX_PAGES], index % gt.MAX_PAGES + 1


async def cycle(
    sessions: async_sessionmaker[AsyncSession],
    port_factory: PortFactory | None,
    *,
    clock: Callable[[], datetime],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    requests: int = CYCLE_REQUESTS,
    fixture: bool = False,
    halted: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    now = clock()
    async with sessions() as session:
        state = operate.state_of(await operate.activation(session), "directory")
        memory = dict(await store.get_state(session, KEY) or {})
    if state != "ACTIVE" or port_factory is None:
        return {"state": state if state != "ACTIVE" else "NO_PORT", "requests": 0}
    wait = memory.get("retry_at")
    if wait and now < datetime.fromisoformat(wait):
        return {"state": "BACKOFF", "requests": 0, "retry_at": wait}
    report: dict[str, Any] = {"state": "ACTIVE", "requests": 0, "tokens": 0, "bars": 0}
    try:
        async with port_factory() as port:
            for number in range(requests):
                now = clock()
                page = _next_page(memory, now)
                async with sessions() as session:
                    wanted = [] if page else await _wanted(session, now, 1, _refused(memory, now))
                if page is None and not wanted:
                    report["state"] = "NOTHING_DUE"
                    break
                if number:
                    await sleep(SPACING_SECONDS)
                if halted():
                    report["state"] = "STOPPED"
                    break
                if not await operate.take_request(sessions, clock()):
                    report["state"] = "DAY_LIMIT"
                    break
                report["requests"] += 1
                if page is not None:
                    answer = await port.get(gt.pools_path(), gt.pools_query(page[1], page[0]))
                    received = clock()
                    found = await ingest.pools_page(
                        sessions,
                        gt.parse_pools(answer, received_at=received),
                        source_key=gt.SOURCE_KEY,
                        received_at=received,
                        now=received,
                        fixture=fixture,
                    )
                    report["tokens"] += found["new_tokens"]
                    memory["page_index"] = int(memory.get("page_index") or 0) + 1
                    memory["pages_done_at"] = received.isoformat()
                else:
                    mint, pool = wanted[0]
                    answer = await port.get(gt.candles_path(pool), gt.candles_query())
                    received = clock()
                    try:
                        candles = gt.parse_candles(
                            answer, pool=pool, mint=mint, received_at=received
                        )
                    except gt.DirectoryContractError as refusal:
                        # This pool alone: it rests a day instead of being asked first forever.
                        lasting = "BASE_TOKEN_MISMATCH" in str(refusal)
                        rested = received + (
                            MISMATCH_REST - REFUSED_REST if lasting else timedelta()
                        )
                        memory["refused"] = {
                            **{p: memory["refused"][p] for p in _refused(memory, received)},
                            pool: rested.isoformat(),
                        }
                        report["refused"] = str(refusal)
                        continue
                    report["bars"] += await ingest.candles(
                        sessions,
                        candles,
                        mint=mint,
                        source_key=gt.SOURCE_KEY,
                        received_at=received,
                        now=received,
                        fixture=fixture,
                    )
        memory.update(failures=0, retry_at=None)
        await _source(sessions, clock(), report["requests"], None)
    except Exception as error:  # the directory failing never stops the evaluation
        name = type(error).__name__
        failures = int(memory.get("failures") or 0) + 1
        pause = BACKOFF[min(failures, len(BACKOFF)) - 1]
        memory.update(failures=failures, retry_at=(clock() + timedelta(seconds=pause)).isoformat())
        report.update(state="FAILED", error=name, retry_at=memory["retry_at"])
        await _source(sessions, clock(), report["requests"], name)
    async with sessions.begin() as session:
        await store.set_state(session, KEY, memory, clock())
    return report


async def _source(
    sessions: async_sessionmaker[AsyncSession], now: datetime, requests: int, error: str | None
) -> None:
    async with sessions.begin() as session:
        known = (
            await session.execute(select(m.sources).where(m.sources.c.source_key == gt.SOURCE_KEY))
        ).first()
        ok = error is None and requests > 0
        last_ok = None if known is None else known.last_success_at
        last_error = None if known is None else known.last_error_at
        await store.upsert(
            session,
            m.sources,
            {
                "source_key": gt.SOURCE_KEY,
                "kind": "DIRECTORY",
                "name": "GeckoTerminal",
                "enabled": True,
                "last_success_at": now if ok else None if last_ok is None else utc(last_ok),
                "last_error_at": now
                if error is not None
                else None
                if last_error is None
                else utc(last_error),
                "last_error": error,
                "requests": (0 if known is None else int(known.requests)) + requests,
                "facts": {"rules": rules.VERSION},
                "updated_at": now,
            },
            ["source_key"],
        )
