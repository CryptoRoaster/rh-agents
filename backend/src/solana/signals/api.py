"""The read-only routes of the Signal Intelligence. All of them are GET.

Without a store, or while it is away, every route answers that it is not
available and why; the other views of the cockpit do not notice.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.signals import persistence, rules, views
from src.solana.wallets import persistence as wallets

BASE: Final = "/api/solana/signal-intelligence"
Strategy = Literal["A", "B", "C", "D", "E"]
Column = Literal["WATCH", "REVIEW", "SIGNAL", "OPEN", "CLOSED", "REJECTED"]
Level = Literal["HIGH", "MEDIUM", "LOW"]
Sort = Literal[
    "signal_at", "priority", "score", "groups", "expected", "expected_low", "valid_until",
    "symbol", "strategy", "state", "security",
]  # fmt: skip
Period = Literal["24h", "7d", "30d", "90d", "all", "custom"]
Word = Annotated[str | None, Query(pattern=r"^[A-Z0-9_]{1,30}$")]
Text = Annotated[str | None, Query(max_length=60)]
Address = Annotated[str | None, Query(pattern=r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")]
KeyPath = Annotated[str, PathParam(pattern=r"^[0-9a-f]{64}$")]


@asynccontextmanager
async def opened(
    app: FastAPI, given: async_sessionmaker[AsyncSession] | None
) -> AsyncIterator[None]:
    """Binds the store to the app. A missing or unreachable one never stops the API."""
    app.state.signals = None if given is None else views.Views(given)
    app.state.signals_reason = "SIGNAL_STORE_NOT_CONFIGURED"
    engine = None
    if given is None and os.environ.get(persistence.URL_ENV, "").strip():
        try:
            engine = persistence.create_engine(
                persistence.database_url(), pool_timeout=2.0, connect_timeout=3.0
            )
        except (persistence.SignalIsolationError, ArgumentError):
            app.state.signals_reason = "SIGNAL_STORE_MISCONFIGURED"
        else:
            wallets.read_only(engine)
            app.state.signals = views.Views(async_sessionmaker(engine, expire_on_commit=False))
    try:
        yield
    finally:
        if engine is not None:
            await engine.dispose()


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _mints(value: str | None) -> tuple[str, ...]:
    found = tuple(x for x in (value or "").split(",") if x)
    if len(found) > 200 or any(not 32 <= len(x) <= 44 or not x.isalnum() for x in found):
        raise HTTPException(status_code=422, detail="Not a list of token addresses")
    return found


def chosen(
    q: Text = None,
    strategy: Annotated[list[Strategy] | None, Query()] = None,
    column: Column | None = None,
    state: Word = None,
    market_class: Word = None,
    phase: Word = None,
    priority: Level | None = None,
    security: Word = None,
    quality: Word = None,
    sample: Word = None,
    stage: Word = None,
    reason: Annotated[str | None, Query(pattern=r"^[a-z_]{1,30}$")] = None,
    rejection: Word = None,
    wallet: Address = None,
    mints: Annotated[str | None, Query(max_length=9_000)] = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> views.Filter:
    return views.Filter(
        query=(q or "").strip() or None,
        strategy=tuple(strategy or ()),
        column=column,
        state=state,
        market_class=market_class,
        phase=phase,
        priority=priority,
        security=security,
        quality=quality,
        sample=sample,
        stage=stage,
        reason=reason,
        rejection=rejection,
        wallet=wallet,
        mints=_mints(mints),
        since=_aware(since),
        until=_aware(until),
    )


Chosen = Annotated[views.Filter, Depends(chosen)]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0, le=1_000_000)]


def register(app: FastAPI, clock: Callable[[], datetime]) -> None:
    """Straight on the app: its route inventory then lists every one of them."""

    async def ask(
        request: Request, call: Callable[[views.Views], Awaitable[dict[str, Any] | None]]
    ) -> dict[str, Any]:
        found = getattr(request.app.state, "signals", None)
        if found is None:
            reason = getattr(request.app.state, "signals_reason", "SIGNAL_STORE_NOT_CONFIGURED")
            return dict(views.unavailable(reason))
        try:
            result = await call(found)
        except views.NotAvailable as error:
            return dict(views.unavailable(str(error)))
        except (SQLAlchemyError, OSError):
            return dict(views.unavailable("SIGNAL_STORE_UNREACHABLE"))
        if result is None:
            raise HTTPException(status_code=404, detail="Unknown signal")
        return {"available": True, **result}

    @app.get(BASE)
    async def overview(request: Request) -> dict[str, Any]:
        return await ask(request, lambda v: v.overview(clock()))

    @app.get(BASE + "/signals")
    async def signals(
        request: Request, only: Chosen, sort: Sort = "signal_at", descending: bool = True,
        limit: Limit = views.PAGE, offset: Offset = 0,
    ) -> dict[str, Any]:  # fmt: skip
        return await ask(
            request,
            lambda v: v.signals(only, sort=sort, descending=descending, limit=limit, offset=offset),
        )

    @app.get(BASE + "/radar")
    async def radar(request: Request, only: Chosen) -> dict[str, Any]:
        return await ask(request, lambda v: v.radar(only))

    @app.get(BASE + "/pipeline")
    async def pipeline(request: Request, only: Chosen) -> dict[str, Any]:
        return await ask(request, lambda v: v.pipeline(only))

    @app.get(BASE + "/rejected")
    async def rejected(
        request: Request, only: Chosen, limit: Limit = views.PAGE, offset: Offset = 0
    ) -> dict[str, Any]:
        return await ask(request, lambda v: v.rejected(only, limit=limit, offset=offset))

    @app.get(BASE + "/performance")
    async def performance(
        request: Request, period: Period = "all", since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        start, end = _aware(since), _aware(until)
        if period == "custom" and (start is None or end is None or start >= end):
            raise HTTPException(status_code=422, detail="A custom period needs since < until")
        return await ask(request, lambda v: v.performance(period, since=start, until=end))

    @app.get(BASE + "/research")
    async def research(request: Request) -> dict[str, Any]:
        return await ask(request, lambda v: v.research())

    @app.get(BASE + "/methodology")
    async def methodology() -> dict[str, Any]:
        # The rules are part of this code: they need no store.
        return await views.Views(None).methodology()  # type: ignore[arg-type]

    @app.get(BASE + "/signals/{key}")
    async def detail(request: Request, key: KeyPath) -> dict[str, Any]:
        return await ask(request, lambda v: v.detail(key))

    @app.get(BASE + "/signals/{key}/scenario")
    async def scenario(
        request: Request,
        key: KeyPath,
        delay: int = rules.PRIMARY["delay"],
        size: int = rules.PRIMARY["size"],
        cost: Literal["none", "standard", "stress", "adverse"] = rules.PRIMARY["cost"],
        leave: Annotated[str, Query(alias="exit")] = rules.PRIMARY["exit"],
    ) -> dict[str, Any]:
        if delay not in rules.DELAYS or size not in rules.SIZES or leave not in rules.EXITS:
            raise HTTPException(status_code=422, detail="Not one of the offered assumptions")
        return await ask(
            request, lambda v: v.scenario(key, delay=delay, size=size, cost=cost, leave=leave)
        )
