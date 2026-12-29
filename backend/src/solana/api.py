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

Further observation databases (e.g. LIVE04's own `solana_discovery_live04`,
schema 4) come from `SOLANA_DISCOVERY_EXTRA_DATABASE_URLS` (whitespace
separated), each checked like the first. Runs never mix across databases: the
run catalog lists every database's runs with their database; a run id is
served from the one database that holds it; no `run` means the newest run of
all databases; `all` means every run of the first database only, and says so.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.solana import papertrading, seriesview
from src.solana.intelligence.depth import launch_depth, run_depth
from src.solana.intelligence.runs import ALL_RUNS, RunWindow, UnknownRun, attribute, windows
from src.solana.intelligence.views import IntelligenceViews
from src.solana.live.views import Views, connection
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
from src.solana.signals import api as signals_api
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
EXTRA_URLS_ENV: Final = "SOLANA_DISCOVERY_EXTRA_DATABASE_URLS"


@dataclass(frozen=True)
class Source:
    """One observation database the cockpit reads (never mixed with another)."""

    name: str
    views: Views


class Sources:
    """The cockpit's observation databases, the first one primary."""

    def __init__(self, items: Sequence[Source]) -> None:
        if not items:
            raise ValueError("The cockpit reads at least one observation database")
        names = [item.name for item in items]
        if len(set(names)) != len(names):
            raise IsolationError("Each observation database is configured once")
        self.items = tuple(items)

    @property
    def primary(self) -> Source:
        return self.items[0]

    async def runs(self) -> list[tuple[Source, RunWindow]]:
        found = []
        for item in self.items:
            for window in windows(await item.views.state.runs(limit=10_000)):
                found.append((item, window))
        return found

    async def pick(self, run: str | None) -> Source:
        """The one database a request reads: by run id, newest run, or the primary for `all`."""
        if run == ALL_RUNS or len(self.items) == 1:
            return self.primary
        found = await self.runs()
        if run is None:
            if not found:
                return self.primary
            return max(found, key=lambda pair: pair[1].started_at)[0]
        try:
            wanted = UUID(run)
        except ValueError as error:
            raise UnknownRun(run) from error
        owners = {item.name: item for item, window in found if window.run_id == wanted}
        if len(owners) != 1:
            raise UnknownRun(run)  # unknown, or (never expected) in two databases
        return next(iter(owners.values()))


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


def _database_name(url: str) -> str:
    from sqlalchemy.engine import make_url

    return str(make_url(url).database)


def extra_urls(environ: dict[str, str] | None = None) -> list[str]:
    value = (environ if environ is not None else os.environ).get(EXTRA_URLS_ENV, "")
    found = []
    for item in value.split():
        found.append(database_url({EXTRA_URLS_ENV: item}, variable=EXTRA_URLS_ENV))
    return found


def create_app(
    sessions: async_sessionmaker[AsyncSession] | None = None,
    *,
    wallet_sessions: async_sessionmaker[AsyncSession] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    schema: int = len(MIGRATIONS),
    extra: Sequence[tuple[str, async_sessionmaker[AsyncSession], int]] = (),
    primary_name: str = "primary",
    paper_root: Path | None = None,
    signal_sessions: async_sessionmaker[AsyncSession] | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = None
        engines: list[AsyncEngine] = []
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
        items: list[Source] = []
        if sessions is None:
            url = database_url()
            engine, version = await open_database(url)
            app.state.views = Views(
                async_sessionmaker(engine, expire_on_commit=False), schema_version=version
            )
            items.append(Source(_database_name(url), app.state.views))
            try:
                for other in extra_urls():
                    other_engine, other_version = await open_database(other)
                    engines.append(other_engine)
                    items.append(
                        Source(
                            _database_name(other),
                            Views(
                                async_sessionmaker(other_engine, expire_on_commit=False),
                                schema_version=other_version,
                            ),
                        )
                    )
            except BaseException:
                for item in engines:
                    await item.dispose()
                await engine.dispose()
                raise
        else:
            app.state.views = Views(sessions, schema_version=schema)
            items.append(Source(primary_name, app.state.views))
            for name, maker, version in extra:
                items.append(Source(name, Views(maker, schema_version=version)))
        app.state.sources = Sources(items)
        try:
            async with signals_api.opened(app, signal_sessions):
                yield
        finally:
            for item in engines:
                await item.dispose()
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

    signals_api.register(app, clock)

    def views(request: Request) -> Views:
        return request.app.state.views  # type: ignore[no-any-return]

    def sources(request: Request) -> Sources:
        return request.app.state.sources  # type: ignore[no-any-return]

    def intelligence(request: Request, source: Source | None = None) -> IntelligenceViews:
        return IntelligenceViews(
            (source or sources(request).primary).views,
            getattr(request.app.state, "wallet_sessions", None),
        )

    async def scoped[T](call: Awaitable[T]) -> T:
        try:
            return await call
        except UnknownRun as error:
            raise HTTPException(status_code=404, detail="Unknown run") from error

    async def picked(request: Request, run: str | None) -> tuple[Source, IntelligenceViews]:
        source = await scoped(sources(request).pick(run))
        return source, intelligence(request, source)

    def with_database(request: Request, source: Source, found: dict[str, Any]) -> dict[str, Any]:
        # Which database answered: a cockpit with several databases never
        # leaves it implicit.
        if len(sources(request).items) == 1:
            return found
        return {**found, "database": source.name}

    @app.get("/api/solana/runs")
    async def run_catalog(request: Request) -> dict[str, Any]:
        all_sources = sources(request).items
        if len(all_sources) == 1:
            return await intelligence(request).runs()
        items: list[dict[str, Any]] = []
        unattributed: dict[str, int] = {}
        overlapping: dict[str, Any] = {}
        attribution = ""
        for source in all_sources:
            found = await intelligence(request, source).runs()
            for item in found["runs"]:
                items.append(
                    {
                        **item,
                        "database": source.name,
                        "schema_version": source.views.schema_version,
                    }
                )
            unattributed[source.name] = found["unattributed_launches"]
            overlapping[source.name] = found["overlaps"]
            attribution = found["attribution"]
        items.sort(key=lambda item: item["started_at"], reverse=True)
        return {
            "runs": items,
            "default_run_id": items[0]["run_id"] if items else None,
            "unattributed_launches": sum(unattributed.values()),
            "unattributed_by_database": unattributed,
            "overlaps": [pair for pairs in overlapping.values() for pair in pairs],
            "attribution": attribution,
            "databases": [
                {"name": item.name, "schema_version": item.views.schema_version}
                for item in all_sources
            ],
            "all_runs_scope": f"ALL_RUNS covers the database {all_sources[0].name} only; "
            "runs of other databases are selected one at a time, never mixed.",
        }

    @app.get("/api/solana/overview")
    async def overview(request: Request, run: RunQuery = None) -> dict[str, Any]:
        source, found = await picked(request, run)
        return with_database(request, source, await scoped(found.overview(run, now=clock())))

    @app.get("/api/solana/quality")
    async def quality(request: Request, run: RunQuery = None) -> dict[str, Any]:
        source, found = await picked(request, run)
        return with_database(request, source, await scoped(found.quality(run, now=clock())))

    @app.get("/api/solana/rug")
    async def rug_signals(
        request: Request,
        run: RunQuery = None,
        level: SignalLevel | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> dict[str, Any]:
        source, found = await picked(request, run)
        return with_database(
            request,
            source,
            await scoped(found.rug(run, level=level, limit=limit, offset=offset)),
        )

    @app.get("/api/solana/monitoring")
    async def monitoring(request: Request, run: RunQuery = None) -> dict[str, Any]:
        source, found = await picked(request, run)
        return with_database(request, source, await scoped(found.monitoring(run)))

    @app.get("/api/solana/collection-plan")
    async def collection_plan(request: Request, run: RunQuery = None) -> dict[str, Any]:
        source, found = await picked(request, run)
        return with_database(request, source, await scoped(found.collection_plan(run)))

    @app.get("/api/solana/budget")
    async def budget(request: Request, run: RunQuery = None) -> dict[str, Any]:
        source, found = await picked(request, run)
        return with_database(request, source, await scoped(found.budget(run)))

    # Paper trading of the stream paper pilots: read from the pilots' own run
    # directories (no database, no provider). Sync handlers: FastAPI runs them in
    # its thread pool, so reading a recorded result again never blocks the loop.
    def paper_base() -> Path:
        return paper_root if paper_root is not None else papertrading.root()

    @app.get("/api/solana/paper-trading")
    def paper_trading() -> dict[str, Any]:
        return papertrading.catalog(paper_base(), now=clock())

    # The continuous paper series (controller status, windows, books across them).
    @app.get("/api/solana/paper-series")
    def paper_series() -> dict[str, Any]:
        return seriesview.series(paper_base(), now=clock())

    @app.get("/api/solana/paper-trading/{pilot}")
    def paper_trading_pilot(
        pilot: Annotated[str, PathParam(pattern=r"^stream-paper-pilot-[0-9]{2,3}$")],
    ) -> dict[str, Any]:
        base = paper_base()
        found = next((d for d in papertrading.pilot_dirs(base) if d.name == pilot), None)
        if found is None:
            raise HTTPException(status_code=404, detail="Unknown pilot")
        return papertrading.pilot(found, now=clock())

    @app.get("/api/solana/depth")
    async def depth(request: Request, run: RunQuery = None) -> dict[str, Any]:
        if run == ALL_RUNS:
            raise HTTPException(status_code=422, detail="A depth collection belongs to one run")
        source, found = await picked(request, run)
        selection = (await scoped(found.context(run))).selection
        if selection.run is None:
            return with_database(
                request, source, {"available": False, "reason": "NO_RUN_IN_THIS_DATABASE"}
            )
        result = await run_depth(
            source.views.sessions,
            selection.run.run_id,
            schema_version=source.views.schema_version,
        )
        return with_database(request, source, {**result, "run_label": selection.run.label})

    @app.get("/api/solana/status")
    async def status(request: Request) -> dict[str, Any]:
        now = clock()
        found = await views(request).status(now=now)
        all_sources = sources(request).items
        if len(all_sources) == 1:
            return found
        # Every configured database, each with its own newest run and that run's
        # connection: a stopped run is history, never a running observer.
        databases: list[dict[str, Any]] = []
        connected: list[str] = []
        for index, source in enumerate(all_sources):
            newest = next(iter(await source.views.state.runs(limit=1)), None)
            databases.append(
                {
                    "name": source.name,
                    "role": "PRIMARY" if index == 0 else "EXTRA",
                    "schema_version": source.views.schema_version,
                    "newest_run": None
                    if newest is None
                    else {
                        "run_id": str(newest.run_id),
                        "mode": newest.mode,
                        "started_at": newest.started_at.isoformat(),
                        "stopped_at": None
                        if newest.stopped_at is None
                        else newest.stopped_at.isoformat(),
                        "stop_reason": newest.stop_reason,
                    },
                    "connection": connection(newest, now),
                }
            )
            if connection(newest, now)["connected"]:
                connected.append(source.name)
        return {
            **found,
            "status_scope": f"run, budget and counts above are the primary database "
            f"{all_sources[0].name}'s; every database is listed under databases",
            "databases": databases,
            "observer_now": {
                "state": "CONNECTED" if connected else "NO_ACTIVE_OBSERVER",
                "databases": connected,
                "basis": "heartbeat and stop of each database's newest run",
            },
        }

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
        source, chosen = await picked(request, run)
        found = await scoped(chosen.context(run))
        runs = found.dataset.runs

        def label(record: Any) -> dict[str, Any]:
            owner = attribute(record.first_detected_at, runs)
            return {
                "run_id": str(owner.run_id) if owner else None,
                "run_label": owner.label if owner else None,
            }

        result = await source.views.launches(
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
        return with_database(request, source, {**result, "selection": found.selection.as_json()})

    @app.get("/api/solana/outcomes")
    async def outcomes(
        request: Request,
        window_seconds: Annotated[int, Query(ge=1, le=259_200)] = 300,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        run: RunQuery = None,
    ) -> dict[str, Any]:
        if window_seconds not in DEFAULT_WINDOWS_SECONDS:
            raise HTTPException(status_code=422, detail="Unknown outcome window")
        source, chosen = await picked(request, run)
        found = await scoped(chosen.context(run))
        result = await source.views.outcomes(
            now=clock(),
            window_seconds=window_seconds,
            limit=limit,
            launch_ids={record.id for record in found.launches()},
        )
        return with_database(request, source, {**result, "selection": found.selection.as_json()})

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

    # Registered before `/wallets/{address}`: "trades" is a path, not an address.
    @app.get("/api/solana/wallets/trades/summary")
    async def wallet_trade_summary(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return {
                "available": False,
                "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
            }
        return await wallets(request).trade_summary()

    @app.get("/api/solana/wallets/enrichment")
    async def wallet_enrichment(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return {
                "available": False,
                "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
            }
        return await wallets(request).enrichment_status()

    @app.get("/api/solana/wallets/enrichment/measurement")
    async def wallet_enrichment_measurement(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return {
                "available": False,
                "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
            }
        return await wallets(request).enrichment_measurement()

    @app.get("/api/solana/wallets/operation")
    async def wallet_operation(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return {
                "available": False,
                "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
            }
        return await wallets(request).operation()

    # The wallet intelligence analytics (schema v10, read only; registered before
    # `/wallets/{address}`: "intelligence" is a path, not an address).
    def _no_wallets() -> dict[str, Any]:
        return {
            "available": False,
            "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
        }

    @app.get("/api/solana/wallets/intelligence")
    async def wallet_intelligence(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).intelligence("overview", now=clock())
        return found

    @app.get("/api/solana/wallets/intelligence/ranking")
    async def wallet_intelligence_ranking(
        request: Request,
        view: Annotated[str, Query(pattern=r"^[a-z_]{2,20}$")] = "all",
        q: Annotated[str, Query(max_length=44, pattern=r"^[1-9A-HJ-NP-Za-km-z]*$")] = "",
        state: Annotated[str, Query(pattern=r"^[A-Z_]{2,24}$")] = "ALL",
        profile: Annotated[str, Query(pattern=r"^[A-Z_]{2,24}$")] = "ALL",
        min_closed: Annotated[int, Query(ge=0, le=100_000)] = 0,
        rank_sort: Annotated[str, Query(pattern=r"^[a-z_0-9]{2,16}$")] = "ci_low",
        order: Annotated[str, Query(pattern=r"^(asc|desc)$")] = "desc",
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        try:
            found: dict[str, Any] = await wallets(request).intelligence(
                "ranking",
                now=clock(),
                view=view,
                query=q,
                state=state,
                profile=profile,
                min_closed=min_closed,
                sort=rank_sort,
                descending=order == "desc",
                offset=offset,
                limit=limit,
            )
        except ValueError:
            raise HTTPException(status_code=422, detail="unknown view, state or sort") from None
        return found

    @app.get("/api/solana/wallets/intelligence/compare")
    async def wallet_intelligence_compare(
        request: Request,
        addresses: Annotated[str, Query(max_length=240, pattern=r"^[1-9A-HJ-NP-Za-km-z,]+$")],
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        picked = [_address(a) for a in addresses.split(",") if a][:5]
        found: dict[str, Any] = await wallets(request).intelligence("compare", addresses=picked)
        return found

    @app.get("/api/solana/wallets/intelligence/relations")
    async def wallet_intelligence_relations(
        request: Request, limit: Annotated[int, Query(ge=1, le=200)] = 60
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).intelligence("relation_graph", limit=limit)
        return found

    @app.get("/api/solana/wallets/intelligence/validation")
    async def wallet_intelligence_validation(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).intelligence("validation", now=clock())
        return found

    @app.get("/api/solana/wallets/intelligence/contract")
    async def wallet_intelligence_contract(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).intelligence("contract", now=clock())
        return found

    @app.get("/api/solana/wallets/intelligence/costs")
    async def wallet_intelligence_costs(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).intelligence("costs")
        return found

    @app.get("/api/solana/wallets/intelligence/wallet/{address}")
    async def wallet_intelligence_wallet(request: Request, address: str) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found = await wallets(request).intelligence("wallet", address=_address(address))
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        result: dict[str, Any] = found
        return result

    # The strategy research (schema v11, read only). One filter bar, one set of
    # parameters: every route takes the same `ResearchFilter`.
    def research_filter(
        period: Annotated[str, Query(pattern=r"^[a-z0-9]{2,4}$")] = "30d",
        delay: Annotated[int, Query(ge=1, le=600)] = 30,
        size: Annotated[str, Query(pattern=r"^0\.[0-9]{1,3}$")] = "0.1",
        cost: Annotated[str, Query(pattern=r"^[a-z]{4,10}$")] = "standard",
        exit_rule: Annotated[str, Query(alias="exit", pattern=r"^[A-Z0-9]{2,10}$")] = "T60",
        security: Annotated[str, Query(pattern=r"^[a-z]{4,12}$")] = "proven",
        sample: Annotated[str, Query(pattern=r"^[a-z]{3,8}$")] = "all",
        phase: Annotated[str, Query(pattern=r"^[a-z]{3,8}$")] = "all",
        quality: Annotated[str, Query(pattern=r"^[a-z]{3,8}$")] = "all",
        profile: Annotated[str, Query(pattern=r"^(any|[A-Z_]{2,24})$")] = "any",
        age: Annotated[str, Query(pattern=r"^[a-z0-9]{3,8}$")] = "any",
        liquidity: Annotated[str, Query(pattern=r"^[a-z0-9]{3,8}$")] = "any",
        market_phase: Annotated[str, Query(pattern=r"^(any|[A-Z_]{4,12})$")] = "any",
    ) -> Any:
        from src.solana.wallets.research.views import Query as ResearchQuery

        try:
            return ResearchQuery(
                period=period,
                delay=delay,
                size=int(Decimal(size) * 1_000_000_000),
                cost=cost,
                exit=exit_rule,
                security=security,
                sample=sample,
                phase=phase,
                quality=quality,
                profile=profile,
                age=age,
                liquidity=liquidity,
                market_phase=market_phase,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None

    research_query = Annotated[Any, Depends(research_filter)]

    @app.get("/api/solana/strategy-research")
    async def strategy_research(request: Request, query: research_query) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).research("overview", query, now=clock())
        return found

    @app.get("/api/solana/strategy-research/sensitivity")
    async def strategy_sensitivity(request: Request, query: research_query) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).research("sensitivity", query, now=clock())
        return found

    @app.get("/api/solana/strategy-research/patterns")
    async def strategy_patterns(request: Request, query: research_query) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).research("patterns", query, now=clock())
        return found

    @app.get("/api/solana/strategy-research/validation")
    async def strategy_validation(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).research("validation", now=clock())
        return found

    @app.get("/api/solana/strategy-research/methodology")
    async def strategy_methodology(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).research("methodology", now=clock())
        return found

    @app.get("/api/solana/strategy-research/signals")
    async def strategy_signals(
        request: Request,
        query: research_query,
        variant: Annotated[str, Query(pattern=r"^[A-Z0-9_]{1,24}$")] = "A2",
        show: Annotated[str, Query(pattern=r"^[a-z]{3,8}$")] = "all",
        token: Annotated[str, Query(max_length=44, pattern=r"^[1-9A-HJ-NP-Za-km-z]*$")] = "",
        lead: Annotated[str, Query(max_length=44, pattern=r"^[1-9A-HJ-NP-Za-km-z]*$")] = "",
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        try:
            found: dict[str, Any] = await wallets(request).research(
                "signals",
                query,
                now=clock(),
                variant=variant,
                show=show,
                token=token,
                wallet=lead,
                offset=offset,
                limit=limit,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        return found

    @app.get("/api/solana/strategy-research/signal/{key}")
    async def strategy_signal(
        request: Request,
        key: Annotated[str, PathParam(pattern=r"^[0-9a-f]{64}$")],
        query: research_query,
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found = await wallets(request).research("signal", key, query)
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        result: dict[str, Any] = found
        return result

    @app.get("/api/solana/strategy-research/strategy/{key}")
    async def strategy_detail(
        request: Request,
        key: Annotated[str, PathParam(pattern=r"^[A-Z]$")],
        query: research_query,
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found = await wallets(request).research("strategy", key, query, now=clock())
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        result: dict[str, Any] = found
        return result

    @app.get("/api/solana/strategy-research/wallets")
    async def strategy_wallets(
        request: Request,
        query: research_query,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).research(
            "wallet_results", query, now=clock(), offset=offset, limit=limit
        )
        return found

    @app.get("/api/solana/strategy-research/wallet/{address}")
    async def strategy_wallet(
        request: Request, address: str, query: research_query
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).research(
            "wallet", _address(address), query, now=clock()
        )
        return found

    # The exit comparison, the data quality and the costs (schema v12, read only).
    def exit_filter(
        variant: Annotated[str, Query(pattern=r"^[A-Z0-9_]{1,24}$")] = "A2",
        period: Annotated[str, Query(pattern=r"^[a-z0-9]{2,4}$")] = "30d",
        delay: Annotated[int, Query(ge=1, le=600)] = 30,
        size: Annotated[str, Query(pattern=r"^0\.[0-9]{1,3}$")] = "0.1",
        cost: Annotated[str, Query(pattern=r"^[a-z]{4,10}$")] = "standard",
        security: Annotated[str, Query(pattern=r"^[a-z]{4,12}$")] = "proven",
        sample: Annotated[str, Query(pattern=r"^[a-z]{3,8}$")] = "complete",
        phase: Annotated[str, Query(pattern=r"^[a-z]{3,8}$")] = "all",
        family: Annotated[str, Query(pattern=r"^[A-Z]{3,8}$")] = "ALL",
        market: Annotated[str, Query(pattern=r"^[a-z]{3,8}$")] = "any",
        market_phase: Annotated[str, Query(pattern=r"^(any|[A-Z_]{4,12})$")] = "any",
        evidence_source: Annotated[str, Query(alias="evidence", pattern=r"^[a-z]{3,8}$")] = "any",
        lead: Annotated[str, Query(max_length=44, pattern=r"^[1-9A-HJ-NP-Za-km-z]*$")] = "",
    ) -> Any:
        from src.solana.wallets.exits.views import ExitQuery

        try:
            return ExitQuery(
                variant=variant,
                period=period,
                delay=delay,
                size=int(Decimal(size) * 1_000_000_000),
                cost=cost,
                security=security,
                sample=sample,
                phase=phase,
                family=family,
                market=market,
                market_phase=market_phase,
                source=evidence_source,
                wallet=lead,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None

    exit_query = Annotated[Any, Depends(exit_filter)]
    picked_exits = Annotated[str, Query(max_length=60, pattern=r"^[A-Z0-9_,]*$")]

    @app.get("/api/solana/strategy-research/exits")
    async def strategy_exits(
        request: Request, query: exit_query, pick: picked_exits = ""
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).exits(
            "comparison", query, now=clock(), picked=[p for p in pick.split(",") if p]
        )
        return found

    @app.get("/api/solana/strategy-research/exits/cases")
    async def strategy_exit_cases(
        request: Request,
        query: exit_query,
        pick: picked_exits = "",
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).exits(
            "cases",
            query,
            now=clock(),
            picked=[p for p in pick.split(",") if p],
            offset=offset,
            limit=limit,
        )
        return found

    @app.get("/api/solana/strategy-research/quality")
    async def strategy_quality(
        request: Request, period: Annotated[str, Query(pattern=r"^[a-z0-9]{2,4}$")] = "7d"
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        try:
            found: dict[str, Any] = await wallets(request).quality(
                "quality", now=clock(), period=period
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        return found

    @app.get("/api/solana/strategy-research/costs")
    async def strategy_costs(request: Request) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return _no_wallets()
        found: dict[str, Any] = await wallets(request).quality("costs", now=clock())
        return found

    # The independent monitor's last pass (a local file, no database: it answers
    # when the wallet database does not).
    # The Market Intelligence (its own additive schema, read only). Every route reads
    # stored evaluations: none computes one, starts a pass or asks a provider.
    def market_filter(
        q: Annotated[str, Query(max_length=60)] = "",
        quick: Annotated[str, Query(pattern=r"^[a-z_]{2,20}$")] = "all",
        scope: Annotated[str, Query(pattern=r"^[a-z]{3,10}$")] = "observed",
        age: Annotated[str, Query(pattern=r"^[a-z0-9]{2,10}$")] = "all",
        liquidity: Annotated[str, Query(pattern=r"^[a-z0-9]{2,12}$")] = "all",
        volume: Annotated[str, Query(pattern=r"^[a-z0-9]{2,12}$")] = "all",
        activity_1h: Annotated[str, Query(pattern=r"^[a-z0-9]{2,8}$")] = "all",
        activity_24h: Annotated[str, Query(pattern=r"^[a-z0-9]{2,8}$")] = "all",
        activity_7d: Annotated[str, Query(pattern=r"^[a-z0-9]{2,8}$")] = "all",
        venue: Annotated[str, Query(pattern=r"^[A-Za-z_]{2,12}$")] = "all",
        check: Annotated[str, Query(pattern=r"^[A-Za-z]{2,10}$")] = "all",
        priority: Annotated[str, Query(pattern=r"^[a-z]{2,8}$")] = "all",
        known_wallets: Annotated[str, Query(pattern=r"^[a-z0-9]{2,4}$")] = "all",
        quality: Annotated[str, Query(pattern=r"^[A-Za-z]{2,8}$")] = "all",
        stage: Annotated[str, Query(pattern=r"^[A-Za-z_]{2,12}$")] = "all",
        wallet: Annotated[str, Query(max_length=44, pattern=r"^[1-9A-HJ-NP-Za-km-z]*$")] = "",
        mints: Annotated[
            str | None, Query(max_length=9_000, pattern=r"^[1-9A-HJ-NP-Za-km-z,]*$")
        ] = None,
    ) -> Any:
        from src.solana.markets.views import Filter

        try:
            return Filter(
                q=q,
                quick=quick,
                scope=scope,
                age=age,
                liquidity=liquidity,
                volume=volume,
                activity_1h=activity_1h,
                activity_24h=activity_24h,
                activity_7d=activity_7d,
                venue=venue,
                check=check,
                priority=priority,
                wallets=known_wallets,
                quality=quality,
                stage=stage,
                wallet=wallet,
                mints=None if mints is None else tuple(x for x in mints.split(",") if x),
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None

    market_query = Annotated[Any, Depends(market_filter)]
    mint_path = Annotated[str, PathParam(pattern=r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")]

    async def markets_view(request: Request, method: str, *args: Any, **query: Any) -> Any:
        from src.solana.markets import views as market_views

        if request.app.state.wallets is None:
            return _no_wallets()
        try:
            found = await getattr(market_views, method)(
                request.app.state.wallet_sessions, *args, now=clock(), **query
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        if found is None:
            raise HTTPException(status_code=404, detail="Unknown token")
        return found

    @app.get("/api/solana/market-intelligence")
    async def market_overview(request: Request) -> Any:
        return await markets_view(request, "overview")

    @app.get("/api/solana/market-intelligence/markets")
    async def market_screener(
        request: Request,
        query: market_query,
        market_sort: Annotated[str, Query(pattern=r"^[a-z_0-9]{3,16}$")] = "score",
        order: Annotated[str, Query(pattern=r"^(asc|desc)$")] = "desc",
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> Any:
        return await markets_view(
            request,
            "screener",
            query,
            sort=market_sort,
            descending=order == "desc",
            offset=offset,
            limit=limit,
        )

    @app.get("/api/solana/market-intelligence/map")
    async def market_map(
        request: Request,
        query: market_query,
        unit: Annotated[str, Query(pattern=r"^(usd|sol)$")] = "usd",
        basis: Annotated[str, Query(pattern=r"^(now|seen)$")] = "now",
    ) -> Any:
        return await markets_view(request, "market_map", query, unit=unit, basis=basis)

    @app.get("/api/solana/market-intelligence/methodology")
    async def market_methodology(request: Request) -> Any:
        return await markets_view(request, "methodology")

    @app.get("/api/solana/market-intelligence/segments")
    async def market_segments(request: Request) -> Any:
        return await markets_view(request, "segment_view")

    @app.get("/api/solana/market-intelligence/efficiency")
    async def market_efficiency(request: Request) -> Any:
        return await markets_view(request, "efficiency")

    @app.get("/api/solana/market-intelligence/storage")
    async def market_storage(request: Request) -> Any:
        return await markets_view(request, "storage_view")

    @app.get("/api/solana/market-intelligence/market/{mint}")
    async def market_detail(request: Request, mint: mint_path) -> Any:
        return await markets_view(request, "market", mint)

    @app.get("/api/solana/market-intelligence/market/{mint}/series")
    async def market_series(
        request: Request,
        mint: mint_path,
        period: Annotated[str, Query(pattern=r"^(1h|6h|24h|7d|30d)$")] = "24h",
        anchor: Annotated[str, Query(pattern=r"^(now|seen)$")] = "now",
    ) -> Any:
        return await markets_view(request, "series", mint, period=period, anchor=anchor)

    @app.get("/api/solana/market-intelligence/market/{mint}/wallets")
    async def market_wallets(request: Request, mint: mint_path) -> Any:
        return await markets_view(request, "market_wallets", mint)

    @app.get("/api/solana/wallets/system")
    async def wallet_system() -> dict[str, Any]:
        from src.solana.wallets.monitor.run import OPERATION, default_root, monitor_directory
        from src.solana.wallets.quality.views import system

        directory = monitor_directory(default_root(), OPERATION)
        found: dict[str, Any] = await asyncio.to_thread(system, directory, now=clock())
        return found

    @app.get("/api/solana/wallets/trades/wallets")
    async def wallet_trader_list(
        request: Request,
        q: Annotated[str, Query(max_length=44, pattern=r"^[1-9A-HJ-NP-Za-km-z]*$")] = "",
        trader_quality: Annotated[str, Query(pattern=r"^[A-Z_]{2,24}$")] = "ALL",
        trader_role: Annotated[str, Query(pattern=r"^[A-Z_]{2,24}$")] = "ALL",
        trader_sort: Annotated[str, Query(pattern=r"^[a-z_]{2,16}$")] = "trades",
        trader_status: Annotated[str, Query(pattern=r"^[A-Z_]{2,24}$")] = "ALL",
        order: Annotated[str, Query(pattern=r"^(asc|desc)$")] = "desc",
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        if request.app.state.wallets is None:
            return {
                "available": False,
                "reason": f"WALLET_DATABASE_NOT_CONFIGURED ({WALLET_URL_ENV} is not set)",
            }
        try:
            return await wallets(request).trader_wallets(
                query=q,
                quality=trader_quality,
                role=trader_role,
                sort=trader_sort,
                status=trader_status,
                descending=order == "desc",
                offset=offset,
                limit=limit,
            )
        except ValueError:
            raise HTTPException(status_code=422, detail="unknown filter or sort") from None

    @app.get("/api/solana/wallets/{address}/trades")
    async def wallet_trades(
        request: Request,
        address: str,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        return await wallets(request).wallet_trades(_address(address), limit=limit)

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
        for source in sources(request).items:  # a launch id lives in one database
            found = await source.views.launch(launch_id, now=clock())
            if found is not None:
                return with_database(request, source, found)
        raise HTTPException(status_code=404, detail="Not found")

    @app.get("/api/solana/launches/{launch_id}/depth")
    async def launch_depth_view(request: Request, launch_id: UUID) -> dict[str, Any]:
        for source in sources(request).items:
            if await source.views.launch(launch_id, now=clock()) is not None:
                found = await launch_depth(
                    source.views.sessions, launch_id, schema_version=source.views.schema_version
                )
                return with_database(request, source, found)
        raise HTTPException(status_code=404, detail="Not found")

    return app


app = create_app()

__all__ = ["app", "create_app", "open_database", "open_wallet_database", "read_only"]
