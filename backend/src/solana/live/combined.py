"""The cost-optimised observer: free PumpPortal discovery + selective Helius enrichment.

Two providers, two budgets, one database:

- **Discovery** runs on PumpPortal's two free subscriptions over one
  WebSocket. Every frame and reconnect is charged to the PUMPPORTAL_FREE
  ledger rows (day, month, run). Its exhaustion stops the run
  (`BUDGET_EXHAUSTED:<code>`), fail closed.
- **Enrichment** (accounts, curve snapshots at outcome due times, holder
  reads, latency samples) and **finality** (batched signature statuses) run
  on Helius. Every HTTP attempt is charged to the HELIUS_FREE ledger rows
  before it is sent. When a Helius day, month or run budget is exhausted,
  Helius work **pauses** and discovery continues; the pause is recorded and
  shown. No other provider is tried, nothing is bought.

Passes (every `pass_seconds`): finality → enrichment → scores → outcomes.
Heartbeat every `heartbeat_seconds`. A stop (duration, signal, stop file,
budget, fatal provider error) drains both loops within `DRAIN_SECONDS`, then
runs a final database-only pass and writes the last heartbeat.

The observer never trades and holds no risk, approval, execution or signing
dependency; its only outputs are rows in its own database.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import SqlLaunchStore
from src.solana.live.backfill import check_finality
from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
from src.solana.live.claims import ClaimSink
from src.solana.live.costs import PLANS, PeriodLimits, Provider, ProviderPlan, helius_credits
from src.solana.live.enrichment import Enricher, EnrichmentCaps
from src.solana.live.ledger import ProviderLedger, Spend
from src.solana.live.passes import Passes
from src.solana.live.pumpportal import Claim, PumpPortalSubscriber
from src.solana.live.rpc import HttpPort, RpcClient, RpcError
from src.solana.live.state import ObserverState, RunRecord
from src.solana.live.ws import WsPort, WsState
from src.solana.programs import PUMP_FUN_PROGRAM

DRAIN_SECONDS: Final = 15.0
DISCOVERY_COMMITMENT: Final = "processed"


class CombinedMode(StrEnum):
    FIXTURE = "FIXTURE"
    LIVE_OBSERVE = "LIVE_OBSERVE"


class CombinedRefused(RuntimeError):
    """The observer will not start (mixed data, bad configuration)."""


# In-memory per-run guards (rate, concurrency, backoff) on top of the ledger.
PUMPPORTAL_RUN_GUARD: Final = BudgetLimits(
    max_rpc_requests=1,
    max_http_attempts=1,
    max_retries=0,
    max_ws_messages=200_000,
    max_ws_bytes=400_000_000,
    max_reconnects=20,
    max_rpc_per_minute=1,
    max_ws_messages_per_minute=2_000,
    max_backfill_transactions=0,
    max_enrichments=0,
    max_duration_seconds=86_400,
)
HELIUS_RUN_GUARD: Final = BudgetLimits(
    max_rpc_requests=25_000,
    max_http_attempts=30_000,
    max_retries=500,
    max_ws_messages=1,
    max_ws_bytes=1,
    max_reconnects=0,
    max_rpc_per_minute=300,  # 5 req/s: half the Free plan's 10 RPS
    max_ws_messages_per_minute=1,
    max_concurrency=2,
    max_backfill_transactions=0,
    max_enrichments=0,
    max_duration_seconds=86_400,
)


@dataclass(frozen=True)
class CombinedConfig:
    mode: CombinedMode
    approval_key: str
    duration_seconds: float
    run_limits: dict[Provider, PeriodLimits]
    plans: dict[Provider, ProviderPlan] = field(default_factory=lambda: dict(PLANS))
    caps: EnrichmentCaps = field(default_factory=EnrichmentCaps)
    heartbeat_seconds: float = 5.0
    pass_seconds: float = 30.0
    idle_timeout: float = 120.0
    min_reconnect_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not 0 < self.duration_seconds <= 24 * 3600:
            raise CombinedRefused("duration must be within 24 hours")
        if not self.approval_key:
            raise CombinedRefused("a run needs its approval key")

    @property
    def is_fixture(self) -> bool:
        return self.mode == CombinedMode.FIXTURE


@dataclass
class CombinedResult:
    run_id: UUID
    stop_reason: str
    stats: dict[str, Any] = field(default_factory=dict)


class CombinedObserver:
    def __init__(
        self,
        config: CombinedConfig,
        *,
        sessions: async_sessionmaker[AsyncSession],
        ws_port: WsPort,
        ws_url: str,
        http_port: HttpPort,
        http_url: str,
        provider_hosts: str,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.sessions = sessions
        self.state = ObserverState(sessions)
        self.store = SqlLaunchStore(sessions)
        self.passes = Passes(self.store, self.state)
        self.claims = ClaimSink(sessions, is_fixture=config.is_fixture)
        self.ledger = ProviderLedger(
            sessions,
            config.plans,
            run_key=config.approval_key,
            run_limits=config.run_limits,
            clock=wall,
        )
        self._ws = (ws_port, ws_url)
        self._http = (http_port, http_url)
        self._hosts = provider_hosts
        self._wall, self._monotonic, self._sleep = wall, monotonic, sleep
        self._halt = asyncio.Event()
        self._reason: str | None = None
        self.helius_paused: str | None = None
        self.gaps: list[dict[str, str]] = []
        self.reports: dict[str, list[dict[str, Any]]] = {
            "finality": [],
            "enrichment": [],
            "passes": [],
        }
        self.run_id = uuid4()
        self.discovery_budget: Budget | None = None
        self.helius_budget: Budget | None = None
        self.subscriber: PumpPortalSubscriber | None = None

    # -- stopping -------------------------------------------------------------------

    def _stop(self, reason: str) -> None:
        if self._reason is None:
            self._reason = reason
        self._halt.set()

    def _fail(self, error: BaseException) -> None:
        if isinstance(error, BudgetExhausted):
            self._stop(f"BUDGET_EXHAUSTED:{error.code}")
        elif isinstance(error, RpcError) and error.fatal:
            self._stop(f"PROVIDER_FATAL:{error.code}")
        else:
            self._stop(f"ERROR:{type(error).__name__}")

    # -- ledger hooks -----------------------------------------------------------------

    async def _charge_helius(self, method: str) -> None:
        await self.ledger.spend(
            Provider.HELIUS_FREE,
            Spend(credits=helius_credits(method), requests=1, http_attempts=1, method=method),
        )

    async def _charge_frame(self, size: int) -> None:
        await self.ledger.spend(Provider.PUMPPORTAL_FREE, Spend(ws_messages=1, ws_bytes=size))

    async def _charge_connect(self, reconnect: bool) -> None:
        await self.ledger.spend(
            Provider.PUMPPORTAL_FREE,
            Spend(reconnects=1 if reconnect else 0, method="reconnect" if reconnect else "connect"),
        )

    # -- callbacks --------------------------------------------------------------------

    async def _on_claim(self, claim: Claim) -> None:
        await self.claims.accept(claim)

    async def _on_gap(self, started: datetime, ended: datetime, reason: str) -> None:
        self.gaps.append(
            {"started_at": started.isoformat(), "ended_at": ended.isoformat(), "reason": reason}
        )
        del self.gaps[:-50]

    # -- periodic work ------------------------------------------------------------------

    async def _helius_pass(self) -> None:
        # Re-checked every pass: a new UTC day (or month) resumes Helius work;
        # an exhausted run guard or run budget never does.
        assert self.helius_budget is not None
        self.helius_paused = (
            await self.ledger.exhausted(Provider.HELIUS_FREE) or self.helius_budget.exhausted
        )
        if self.helius_paused is not None:
            return
        now = self._wall()
        try:
            finality = await check_finality(
                rpc=self._rpc, state=self.state, commitment=DISCOVERY_COMMITMENT, now=now
            )
            self.reports["finality"].append({"at": now.isoformat(), **finality.__dict__})
            report = await self.enricher.run_pass()
            self.reports["enrichment"].append({"at": now.isoformat(), **report.__dict__})
        except BudgetExhausted as error:
            # Helius ran out: enrichment pauses, discovery goes on.
            self.helius_paused = error.code

    async def _passes(self, *, with_rpc: bool) -> None:
        now = self._wall()
        if with_rpc:
            await self._helius_pass()
        scored = await self.passes.score(now)
        outcomes = await self.passes.outcomes(now)
        self.reports["passes"].append(
            {
                "at": now.isoformat(),
                "scored": scored.scored,
                "snapshots_saved": scored.snapshots_saved,
                "windows_planned": outcomes.windows_planned,
                "windows_measured": outcomes.windows_measured,
            }
        )
        for name in self.reports:
            del self.reports[name][:-20]

    async def _flush(self, *, stopped: bool = False) -> None:
        assert self.subscriber is not None
        await self.state.heartbeat(
            self.run_id,
            now=self._wall(),
            ws_state=self.subscriber.state.value,
            stats=self.stats(),
            stop_reason=self._reason,
            stopped=stopped,
        )

    async def _pause(self, seconds: float) -> None:
        sleeper: asyncio.Future[Any] = asyncio.ensure_future(self._sleep(seconds))
        halted: asyncio.Future[Any] = asyncio.create_task(self._halt.wait())
        await asyncio.wait({sleeper, halted}, return_when=asyncio.FIRST_COMPLETED)
        for task in (sleeper, halted):
            task.cancel()
        await asyncio.gather(sleeper, halted, return_exceptions=True)

    async def _deadline(self) -> None:
        await self._pause(self.config.duration_seconds)
        self._stop("DURATION_REACHED")

    async def _maintain(self) -> None:
        started = self._monotonic()
        last_pass = started
        while not self._halt.is_set():
            elapsed = self._monotonic() - started
            if elapsed >= self.config.duration_seconds:
                self._stop("DURATION_REACHED")
                break
            await self._pause(
                min(self.config.heartbeat_seconds, self.config.duration_seconds - elapsed)
            )
            if self._halt.is_set():
                break
            try:
                if self._monotonic() - last_pass >= self.config.pass_seconds:
                    last_pass = self._monotonic()
                    await self._passes(with_rpc=True)
                await self._flush()
            except RpcError as error:
                self._fail(error)

    # -- the run --------------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        assert self.subscriber is not None
        assert self.discovery_budget is not None and self.helius_budget is not None
        return {
            "mode": self.config.mode.value,
            "approval_key": self.config.approval_key,
            "discovery_provider": Provider.PUMPPORTAL_FREE.value,
            "enrichment_provider": Provider.HELIUS_FREE.value,
            "ws_state": self.subscriber.state.value,
            "ws_events": dict(sorted(self.subscriber.stats.events.items())),
            "claims": self.claims.stats.as_dict(),
            "gaps": list(self.gaps),
            "helius_paused": self.helius_paused,
            "discovery_guard": self.discovery_budget.counters().model_dump(mode="json"),
            "helius_guard": self.helius_budget.counters().model_dump(mode="json"),
            "budget_exhausted": self.discovery_budget.exhausted,
            "duration_seconds": self.config.duration_seconds,
            "coverage_note": (
                "PumpPortal has no sequence numbers or replay: launches during a gap "
                "are not recovered and completeness is not claimed."
            ),
            **{name: list(items) for name, items in self.reports.items()},
        }

    async def run(self, stop: asyncio.Event) -> CombinedResult:
        if await self.state.has_launches(is_fixture=not self.config.is_fixture):
            raise CombinedRefused(
                "This database holds "
                + ("live" if self.config.is_fixture else "fixture")
                + " observations; fixture and live data never share a database"
            )
        # Refuse at once when a provider budget is already used up.
        if (code := await self.ledger.exhausted(Provider.PUMPPORTAL_FREE)) is not None:
            raise CombinedRefused(f"PumpPortal budget exhausted ({code})")
        now = self._wall()
        self.discovery_budget = await self.state.open_budget(
            self.config.approval_key,
            PUMPPORTAL_RUN_GUARD,
            now=now,
            run=RunRecord(
                run_id=self.run_id,
                mode=self.config.mode.value,
                is_fixture=self.config.is_fixture,
                budget_key=self.config.approval_key,
                provider_host=self._hosts,
                program_id=PUMP_FUN_PROGRAM,  # what the free subscriptions report on
                commitment=DISCOVERY_COMMITMENT,
                started_at=now,
                heartbeat_at=now,
                stopped_at=None,
                stop_reason=None,
                ws_state=WsState.DISCONNECTED.value,
                stats={},
            ),
        )
        self.helius_budget = await self.state.open_budget(
            f"{self.config.approval_key}:HELIUS", HELIUS_RUN_GUARD, now=now
        )
        self._rpc = RpcClient(
            self._http[0],
            self._http[1],
            self.helius_budget,
            monotonic=self._monotonic,
            sleep=self._sleep,
            charge=self._charge_helius,
        )
        self.enricher = Enricher(self.sessions, self._rpc, caps=self.config.caps, wall=self._wall)
        self.subscriber = PumpPortalSubscriber(
            self._ws[0],
            self._ws[1],
            self.discovery_budget,
            on_frame=self._charge_frame,
            on_connect=self._charge_connect,
            idle_timeout=self.config.idle_timeout,
            min_reconnect_seconds=self.config.min_reconnect_seconds,
            wall=self._wall,
            monotonic=self._monotonic,
            sleep=self._sleep,
        )
        subscriber = asyncio.create_task(
            self.subscriber.run(self._halt, self._on_claim, self._on_gap)
        )
        maintenance = asyncio.create_task(self._maintain())
        deadline = asyncio.create_task(self._deadline())
        external = asyncio.create_task(stop.wait())
        halted = asyncio.create_task(self._halt.wait())
        tasks: set[asyncio.Task[Any]] = {subscriber, maintenance, deadline, external, halted}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if external in done:
                self._stop("STOP_REQUESTED")
            for task in (subscriber, maintenance):
                failure = task.exception() if task in done and not task.cancelled() else None
                if failure is not None:
                    self._fail(failure)
            self._halt.set()
            await asyncio.wait({subscriber, maintenance}, timeout=DRAIN_SECONDS)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for task in (subscriber, maintenance):
                if task.done() and not task.cancelled() and task.exception() is not None:
                    self._fail(task.exception())  # type: ignore[arg-type]
        self._stop("STOPPED")
        try:
            async with asyncio.timeout(DRAIN_SECONDS):  # database only, and bounded
                await self._passes(with_rpc=False)
        except Exception as error:  # noqa: BLE001 - recorded, the stop still completes
            self.reports["passes"].append({"final_pass_error": type(error).__name__})
        await self.state.save_budget(
            self.config.approval_key, self.discovery_budget, now=self._wall()
        )
        await self.state.save_budget(
            f"{self.config.approval_key}:HELIUS", self.helius_budget, now=self._wall()
        )
        await self._flush(stopped=True)
        assert self._reason is not None
        return CombinedResult(self.run_id, self._reason, self.stats())


__all__ = [
    "HELIUS_RUN_GUARD",
    "PUMPPORTAL_RUN_GUARD",
    "CombinedConfig",
    "CombinedMode",
    "CombinedObserver",
    "CombinedRefused",
    "CombinedResult",
]
