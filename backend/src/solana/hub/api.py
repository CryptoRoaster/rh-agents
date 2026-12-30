"""The hub's routes. All of them are GET and none writes, computes a run or calls out."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from fastapi import FastAPI, Query, Request
from fastapi import Path as PathParam
from pydantic import BeforeValidator

from src.solana.hub import efficiency, flow, forward, latency, links, operations, overview, quality
from src.solana.hub.parts import Kept, Sessions, iso, part

BASE: Final = "/api/solana/intelligence"
ADDRESS: Final = r"^[1-9A-HJ-NP-Za-km-z]{32,44}$"
Hours = Annotated[Literal[1, 6, 24, 168], BeforeValidator(int), Query()]
LongHours = Annotated[Literal[1, 6, 24, 168, 720], BeforeValidator(int), Query()]
Address = Annotated[str, PathParam(pattern=ADDRESS)]


def register(app: FastAPI, clock: Callable[[], datetime]) -> None:
    kept = Kept()

    def stores(request: Request) -> tuple[Sessions | None, Sessions | None]:
        views = getattr(request.app.state, "signals", None)
        return (
            getattr(request.app.state, "wallet_sessions", None),
            None if views is None else views.store,
        )

    @app.get(BASE)
    async def hub_overview(request: Request) -> dict[str, Any]:
        source, store = stores(request)
        return await kept.get("overview", 20, lambda: overview.overview(source, store, now=clock()))

    @app.get(f"{BASE}/inflow")
    async def hub_inflow(
        request: Request, hours: Annotated[Literal[2, 6, 24], BeforeValidator(int), Query()] = 24
    ) -> dict[str, Any]:
        source, _ = stores(request)
        return await kept.get(
            f"inflow:{hours}", 20, lambda: part(flow.inflow(source, hours=hours, now=clock()))
        )

    @app.get(f"{BASE}/activity")
    async def hub_activity(
        request: Request,
        kind: Literal["market", "wallet", "signal"] | None = None,
        before: datetime | None = None,
        skip: Annotated[int, Query(ge=0, le=20_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
    ) -> dict[str, Any]:
        source, store = stores(request)
        until = clock() if before is None else before
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        return await flow.activity(source, store, kind=kind, until=until, skip=skip, limit=limit)

    @app.get(f"{BASE}/agents")
    async def hub_agents(
        request: Request, limit: Annotated[int, Query(ge=1, le=20)] = 6
    ) -> dict[str, Any]:
        _, store = stores(request)
        return await kept.get(f"agents:{limit}", 20, lambda: links.protocol(store, limit=limit))

    @app.get(f"{BASE}/quality")
    async def hub_quality(request: Request, hours: Hours = 24) -> dict[str, Any]:
        source, store = stores(request)
        return await kept.get(
            f"quality:{hours}", 60,
            lambda: quality.quality(source, store, hours=hours, now=clock()),
        )  # fmt: skip

    @app.get(f"{BASE}/latency")
    async def hub_latency(request: Request, hours: Hours = 24) -> dict[str, Any]:
        source, store = stores(request)
        return await kept.get(
            f"latency:{hours}", 60,
            lambda: latency.latency(source, store, hours=hours, now=clock()),
        )  # fmt: skip

    @app.get(f"{BASE}/efficiency")
    async def hub_efficiency(request: Request, hours: LongHours = 24) -> dict[str, Any]:
        source, store = stores(request)
        return await kept.get(
            f"efficiency:{hours}", 120,
            lambda: efficiency.efficiency(source, store, hours=hours, now=clock()),
        )  # fmt: skip

    @app.get(f"{BASE}/forward")
    async def hub_forward(request: Request) -> dict[str, Any]:
        source, store = stores(request)
        return await kept.get("forward", 30, lambda: forward.forward(source, store, now=clock()))

    @app.get(f"{BASE}/operations")
    async def hub_operations(request: Request) -> dict[str, Any]:
        source, store = stores(request)

        async def build() -> dict[str, Any]:
            now = clock()
            services, budget, backup = await asyncio.gather(
                operations.services(source, store, now=now),
                operations.budget(source, now=now),
                operations.backup(now),
            )
            return {"now": iso(now), "services": services, "budget": budget, "backup": backup}

        return await kept.get("operations", 20, build)

    @app.get(f"{BASE}/groups")
    async def hub_groups(request: Request) -> dict[str, Any]:
        source, store = stores(request)
        return await kept.get("groups", 60, lambda: links.groups(source, store))

    @app.get(f"{BASE}/markets")
    async def hub_signal_markets(
        request: Request,
        chosen: Annotated[Literal["all", "persistent", "liquid", "open"], Query(alias="filter")]
        = "all",
        q: Annotated[str, Query(max_length=60)] = "",
        sort: Literal["signals", "newest", "score", "wallets"] = "newest",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    ) -> dict[str, Any]:  # fmt: skip
        source, store = stores(request)
        return await links.signal_markets(
            source, store, chosen=chosen, q=q, sort=sort, limit=limit, offset=offset, now=clock()
        )

    @app.get(f"{BASE}/market/{{mint}}")
    async def hub_market(request: Request, mint: Address) -> dict[str, Any]:
        source, store = stores(request)
        return await links.market(source, store, mint, now=clock())

    @app.get(f"{BASE}/wallet/{{address}}")
    async def hub_wallet(request: Request, address: Address) -> dict[str, Any]:
        source, store = stores(request)
        return await links.wallet(source, store, address, now=clock())


__all__ = ["BASE", "register"]
