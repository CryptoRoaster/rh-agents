"""Read-only HTTP API for the Solana discovery cockpit.

A separate FastAPI application, not part of `src.api`: it serves GET routes
only, reads only the Solana observation database (every PostgreSQL
transaction is `READ ONLY`), and holds no trading route, dependency or
credential. Start it bound to loopback:

    uv run uvicorn src.solana.api:app --host 127.0.0.1 --port 8100

The wallet memory (`src.solana.wallets`) is optional: with
`SOLANA_WALLET_DATABASE_URL` set, its read-only routes under
`/api/solana/wallets` serve it (READ ONLY transactions, a database named
`solana…wallet…`); without it they answer "not configured". The observation
database comes from `SOLANA_DISCOVERY_DATABASE_URL` and is checked at
startup (Solana-named, no Robinhood migration state, known schema version);
anything else fails the startup instead of serving. A database at an older,
still readable schema version (v1: the LIVE01 observation) is served as it
is — never migrated by this read-only app — and the sections that need newer
tables say they are not available.
"""

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.solana.intelligence.runs import ALL_RUNS, UnknownRun, attribute
from src.solana.intelligence.views import IntelligenceViews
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
from src.solana.wallets.address import AddressError, canonical
from src.solana.wallets.costs import pilot_scenarios
from src.solana.wallets.graph import GraphLimitError, neighbourhood
from src.solana.wallets.persistence import (
    WALLET_URL_ENV,
    WalletIsolationError,
    assert_wallet_database,
    wallet_url,
)
from src.solana.wallets.persistence import create_engine as create_wallet_engine
from src.solana.wallets.persistence import schema_version as wallet_schema_version
from src.solana.wallets.views import WalletViews

Phase = Literal["BONDING_CURVE", "CURVE_COMPLETE", "MIGRATED"]
Quality = Literal["HIGH", "MEDIUM", "LOW", "UNSCORED"]
Mode = Literal["STANDARD", "MAYHEM", "UNKNOWN"]
PriceQualityName = Literal["VERIFIED", "VIRTUAL_ADJUSTED", "UNVERIFIED", "UNKNOWN"]
SignalLevel = Literal["REVIEW", "WATCH", "CONTEXT"]
# A run id, or `all` for every run at once (explicitly mixed).
RUN_PATTERN: Final = (
    rf"^({ALL_RUNS}|[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})$"
)
RunQuery = Annotated[str | None, Query(pattern=RUN_PATTERN)]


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


WALLET_STATEMENT_TIMEOUT_MS: Final = 5000
# A cockpit read never waits long for a connection: a full pool or a slow
# connect fails fast instead of holding the request (see wallets/graph.py).
WALLET_POOL_TIMEOUT_SECONDS: Final = 2.0
WALLET_CONNECT_TIMEOUT_SECONDS: Final = 3.0


async def open_wallet_database(url: str) -> AsyncEngine:
    """The wallet memory, read-only; refused unless it is a migrated wallet database."""
    engine = create_wallet_engine(
        url,
        pool_timeout=WALLET_POOL_TIMEOUT_SECONDS,
        connect_timeout=WALLET_CONNECT_TIMEOUT_SECONDS,
    )
    read_only(engine)

    @event.listens_for(engine.sync_engine, "begin")
    def _bounded(connection: Any) -> None:  # every cockpit read is time-bounded
        connection.exec_driver_sql(f"SET LOCAL statement_timeout = {WALLET_STATEMENT_TIMEOUT_MS}")

    async with engine.connect() as connection:
        await assert_wallet_database(connection)
        if await wallet_schema_version(connection) is None:
            raise WalletIsolationError("The wallet database is not migrated")
    return engine


WalletRoleName = Literal[
    "CURVE_CREATOR",
    "EVENT_CREATOR",
    "CREATE_SIGNER_CLAIMED",
    "TRADER",
    "MINT_AUTHORITY",
    "FREEZE_AUTHORITY",
    "FUNDER",
    "FUNDED",
    "INCIDENT_PARTICIPANT",
]
AddressKindName = Literal["PROGRAM", "TOKEN_MINT", "CURVE_ACCOUNT", "PDA", "SIGNING_KEY"]
IncidentStatusName = Literal[
    "REPORTED_EXTERNAL", "UNDER_REVIEW", "SUSPECTED", "CONFIRMED_RUG", "REJECTED", "UNKNOWN"
]


def _address(value: str) -> str:
    try:
        return canonical(value)
    except AddressError as error:
        raise HTTPException(status_code=422, detail="Not a canonical Solana address") from error


def create_app(
    sessions: async_sessionmaker[AsyncSession] | None = None,
    *,
    wallet_sessions: async_sessionmaker[AsyncSession] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    schema: int = len(MIGRATIONS),
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = None
        wallet_engine = None
        app.state.wallets = None
        if wallet_sessions is not None:
            app.state.wallets = WalletViews(wallet_sessions)
            app.state.wallet_sessions = wallet_sessions
        elif sessions is None and os.environ.get(WALLET_URL_ENV, "").strip():
            wallet_engine = await open_wallet_database(wallet_url())
            maker = async_sessionmaker(wallet_engine, expire_on_commit=False)
            app.state.wallets = WalletViews(maker)
            app.state.wallet_sessions = maker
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
            if wallet_engine is not None:
                await wallet_engine.dispose()

    app = FastAPI(
        title="RH Agents · Solana discovery (read-only)",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def views(request: Request) -> Views:
        return request.app.state.views  # type: ignore[no-any-return]

    def intelligence(request: Request) -> IntelligenceViews:
        return IntelligenceViews(
            views(request), getattr(request.app.state, "wallet_sessions", None)
        )

    async def scoped[T](call: Awaitable[T]) -> T:
        try:
            return await call
        except UnknownRun as error:
            raise HTTPException(status_code=404, detail="Unknown run") from error

    @app.get("/api/solana/runs")
    async def run_catalog(request: Request) -> dict[str, Any]:
        return await intelligence(request).runs()

    @app.get("/api/solana/overview")
    async def overview(request: Request, run: RunQuery = None) -> dict[str, Any]:
        return await scoped(intelligence(request).overview(run, now=clock()))

    @app.get("/api/solana/quality")
    async def quality(request: Request, run: RunQuery = None) -> dict[str, Any]:
        return await scoped(intelligence(request).quality(run, now=clock()))

    @app.get("/api/solana/rug")
    async def rug_signals(
        request: Request,
        run: RunQuery = None,
        level: SignalLevel | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> dict[str, Any]:
        return await scoped(intelligence(request).rug(run, level=level, limit=limit, offset=offset))

    @app.get("/api/solana/monitoring")
    async def monitoring(request: Request, run: RunQuery = None) -> dict[str, Any]:
        return await scoped(intelligence(request).monitoring(run))

    @app.get("/api/solana/collection-plan")
    async def collection_plan(request: Request, run: RunQuery = None) -> dict[str, Any]:
        return await scoped(intelligence(request).collection_plan(run))

    @app.get("/api/solana/budget")
    async def budget(request: Request, run: RunQuery = None) -> dict[str, Any]:
        return await scoped(intelligence(request).budget(run))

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
        run: RunQuery = None,
        search: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    ) -> dict[str, Any]:
        found = await scoped(intelligence(request).context(run))
        runs = found.dataset.runs

        def label(record: Any) -> dict[str, Any]:
            owner = attribute(record.first_detected_at, runs)
            return {
                "run_id": str(owner.run_id) if owner else None,
                "run_label": owner.label if owner else None,
            }

        result = await views(request).launches(
            now=clock(),
            sort=sort,
            phase=phase,
            quality=quality,
            mode=mode,
            price_quality=price_quality,
            limit=limit,
            offset=offset,
            launch_ids={record.id for record in found.launches()},
            search=search,
            annotate=label,
        )
        return {**result, "selection": found.selection.as_json()}

    @app.get("/api/solana/outcomes")
    async def outcomes(
        request: Request,
        window_seconds: Annotated[int, Query(ge=1, le=259_200)] = 300,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        run: RunQuery = None,
    ) -> dict[str, Any]:
        if window_seconds not in DEFAULT_WINDOWS_SECONDS:
            raise HTTPException(status_code=422, detail="Unknown outcome window")
        found = await scoped(intelligence(request).context(run))
        result = await views(request).outcomes(
            now=clock(),
            window_seconds=window_seconds,
            limit=limit,
            launch_ids={record.id for record in found.launches()},
        )
        return {**result, "selection": found.selection.as_json()}

    def wallets(request: Request) -> WalletViews:
        found = request.app.state.wallets
        if found is None:
            raise HTTPException(status_code=503, detail="Wallet memory not configured")
        return found  # type: ignore[no-any-return]

    @app.get("/api/solana/wallets/summary")
    async def wallet_summary(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return {
                "available": False,
                "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
            }
        return await wallets(request).summary(now=clock())

    @app.get("/api/solana/wallets")
    async def wallet_list(
        request: Request,
        role: WalletRoleName | None = None,
        kind: AddressKindName | None = None,
        creators_only: bool = False,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> dict[str, Any]:
        return await wallets(request).wallet_list(
            limit=limit, offset=offset, role=role, kind=kind, creators_only=creators_only
        )

    # Registered before `/wallets/{address}`: "analysis" is a path, not an address.
    @app.get("/api/solana/wallets/analysis")
    async def wallet_analysis(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return {
                "available": False,
                "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
            }
        found = await wallets(request).analysis_summary()
        found["cost_model"] = pilot_scenarios()
        found["budget_ledger"] = {
            "connected": False,
            "reason": "The read-only cockpit holds no budget database credentials; "
            "the ledger's own status command reports it.",
        }
        return found

    @app.get("/api/solana/wallets/analysis/queue")
    async def wallet_analysis_queue(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> dict[str, Any]:
        return await wallets(request).analysis_queue(limit=limit, offset=offset)

    @app.get("/api/solana/wallets/{address}/funding")
    async def wallet_funding(
        request: Request, address: str, as_of: datetime | None = None
    ) -> dict[str, Any]:
        if as_of is not None and as_of.tzinfo is None:
            raise HTTPException(status_code=422, detail="as_of needs a time zone")
        return await wallets(request).funding(_address(address), as_of=as_of)

    @app.get("/api/solana/wallets/{address}")
    async def wallet_detail(
        request: Request, address: str, as_of: datetime | None = None
    ) -> dict[str, Any]:
        if as_of is not None and as_of.tzinfo is None:
            raise HTTPException(status_code=422, detail="as_of needs a time zone")
        found = await wallets(request).wallet(_address(address), as_of=as_of)
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        return found

    @app.get("/api/solana/wallets/{address}/graph")
    async def wallet_graph(
        request: Request,
        address: str,
        depth: Annotated[int, Query(ge=1, le=2)] = 1,
        direction: Literal["in", "out", "both"] = "both",
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        wallets(request)
        if any(item is not None and item.tzinfo is None for item in (since, until)):
            raise HTTPException(status_code=422, detail="since/until need a time zone")
        try:
            return await neighbourhood(
                request.app.state.wallet_sessions,
                _address(address),
                depth=depth,
                direction=direction,
                since=since,
                until=until,
            )
        except GraphLimitError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/api/solana/wallet-incidents")
    async def incident_list(
        request: Request,
        status: IncidentStatusName | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> dict[str, Any]:
        return await wallets(request).incident_list(limit=limit, offset=offset, status=status)

    @app.get("/api/solana/launches/{launch_id}")
    async def launch(request: Request, launch_id: UUID) -> dict[str, Any]:
        found = await views(request).launch(launch_id, now=clock())
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        return found

    return app


app = create_app()

__all__ = ["app", "create_app", "open_database", "open_wallet_database", "read_only"]
