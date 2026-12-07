"""Read-only HTTP API for the Solana discovery cockpit.

A separate FastAPI application, not part of `src.api`: it serves GET routes
only, reads only the Solana observation database (every PostgreSQL
transaction is `READ ONLY`), and holds no trading route, dependency or
credential. Start it bound to loopback:

    uv run uvicorn src.solana.api:app --host 127.0.0.1 --port 8100

The database comes from `SOLANA_DISCOVERY_DATABASE_URL` and is checked at
startup (Solana-named, no Robinhood migration state, known schema version);
anything else fails the startup instead of serving. A database at an older,
still readable schema version (v1: the LIVE01 observation) is served as it
is — never migrated by this read-only app — and the sections that need newer
tables say they are not available.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.solana.live.views import Views
from src.solana.outcomes import DEFAULT_WINDOWS_SECONDS
from src.solana.persistence import (
    MIGRATIONS,
    OLDEST_READABLE,
    IsolationError,
    assert_isolated,
    create_engine,
    database_url,
    schema_version,
)

Phase = Literal["BONDING_CURVE", "CURVE_COMPLETE", "MIGRATED"]
Quality = Literal["HIGH", "MEDIUM", "LOW", "UNSCORED"]
Mode = Literal["STANDARD", "MAYHEM", "UNKNOWN"]
PriceQualityName = Literal["VERIFIED", "VIRTUAL_ADJUSTED", "UNVERIFIED", "UNKNOWN"]


def read_only(engine: AsyncEngine) -> None:
    """Make every PostgreSQL transaction of this engine READ ONLY."""
    if engine.dialect.name != "postgresql":
        return

    @event.listens_for(engine.sync_engine, "begin")
    def _begin(connection: Any) -> None:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")


async def open_database(url: str) -> tuple[AsyncEngine, int]:
    engine = create_engine(url)
    read_only(engine)
    async with engine.connect() as connection:
        await assert_isolated(connection)
        version = await schema_version(connection)
        if version is None or not OLDEST_READABLE <= version <= len(MIGRATIONS):
            raise IsolationError(
                f"Schema version {version} is not readable "
                f"({OLDEST_READABLE}..{len(MIGRATIONS)}); run the migrate command"
            )
    return engine, version


def create_app(
    sessions: async_sessionmaker[AsyncSession] | None = None,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    schema: int = len(MIGRATIONS),
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = None
        if sessions is None:
            engine, version = await open_database(database_url())
            app.state.views = Views(
                async_sessionmaker(engine, expire_on_commit=False), schema_version=version
            )
        else:
            app.state.views = Views(sessions, schema_version=schema)
        try:
            yield
        finally:
            if engine is not None:
                await engine.dispose()

    app = FastAPI(
        title="RH Agents · Solana discovery (read-only)",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def views(request: Request) -> Views:
        return request.app.state.views  # type: ignore[no-any-return]

    @app.get("/api/solana/status")
    async def status(request: Request) -> dict[str, Any]:
        return await views(request).status(now=clock())

    @app.get("/api/solana/launches")
    async def launches(
        request: Request,
        sort: Literal["age", "score"] = "age",
        phase: Phase | None = None,
        quality: Quality | None = None,
        mode: Mode | None = None,
        price_quality: PriceQualityName | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> dict[str, Any]:
        return await views(request).launches(
            now=clock(),
            sort=sort,
            phase=phase,
            quality=quality,
            mode=mode,
            price_quality=price_quality,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/solana/outcomes")
    async def outcomes(
        request: Request,
        window_seconds: Annotated[int, Query(ge=1, le=259_200)] = 300,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        if window_seconds not in DEFAULT_WINDOWS_SECONDS:
            raise HTTPException(status_code=422, detail="Unknown outcome window")
        return await views(request).outcomes(
            now=clock(), window_seconds=window_seconds, limit=limit
        )

    @app.get("/api/solana/launches/{launch_id}")
    async def launch(request: Request, launch_id: UUID) -> dict[str, Any]:
        found = await views(request).launch(launch_id, now=clock())
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        return found

    return app


app = create_app()

__all__ = ["app", "create_app", "open_database", "read_only"]
