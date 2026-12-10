"""The observation loop: subscribe, ingest, checkpoint, score, measure, stop.

One observer process runs one subscription (pump.fun at `confirmed` by
default) into the Solana observation database. It stops, and records why,
when any of these happens:

- the configured duration is reached (`DURATION_REACHED`);
- a stop is requested (signal or stop file: `STOP_REQUESTED`);
- any budget limit is reached (`BUDGET_EXHAUSTED:<code>`) — fail closed;
- the provider refuses authentication (`PROVIDER_FATAL:<code>`);
- the subscriber or a pass fails unexpectedly (`ERROR:<type>`).

On every stop the checkpoint, the budget ledger and a final heartbeat are
written, so a restart continues from the checkpoint (with a bounded backfill)
under the same, already-spent budget.

The observer never trades: it holds no risk, approval, execution or signing
dependency, and its only outputs are rows in its own database.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.ingest import DiscoveryIngest
from src.solana.discovery.sql import SqlLaunchStore
from src.solana.live.backfill import backfill, check_finality
from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
from src.solana.live.passes import Passes
from src.solana.live.rpc import HttpPort, RpcClient, RpcError
from src.solana.live.state import Checkpoint, ObserverState, RunRecord
from src.solana.live.ws import LogsSubscriber, WsPort, WsState
from src.solana.programs import NETWORK, PUMP_FUN_PROGRAM
from src.solana.transactions import EnvelopeKind, PayloadError, from_logs_notification

COMMITMENTS: Final = frozenset({"confirmed", "finalized"})
DRAIN_SECONDS: Final = 15.0


class ObserverMode(StrEnum):
    FIXTURE = "FIXTURE"
    LIVE_OBSERVE = "LIVE_OBSERVE"


class ObserverRefused(RuntimeError):
    """The observer will not start (mixed data, bad configuration)."""


@dataclass(frozen=True)
class ObserverConfig:
    mode: ObserverMode
    budget_key: str
    provider_host: str
    duration_seconds: float
    network: str = NETWORK
    program: str = PUMP_FUN_PROGRAM
    commitment: str = "confirmed"
    heartbeat_seconds: float = 5.0
    pass_seconds: float = 30.0
    idle_timeout: float = 90.0

    def __post_init__(self) -> None:
        if self.commitment not in COMMITMENTS:
            raise ObserverRefused("commitment must be confirmed or finalized")
        if not 0 < self.duration_seconds <= 24 * 3600:
            raise ObserverRefused("duration must be within 24 hours")

    @property
    def stream_key(self) -> str:
        return f"{self.network}:{self.program}:{self.commitment}"

    @property
    def is_fixture(self) -> bool:
        return self.mode == ObserverMode.FIXTURE


@dataclass
class RunResult:
    run_id: UUID
    stop_reason: str
    stats: dict[str, Any] = field(default_factory=dict)


class Observer:
    def __init__(
        self,
        config: ObserverConfig,
        *,
        sessions: async_sessionmaker[AsyncSession],
        limits: BudgetLimits,
        ws_port: WsPort,
        ws_url: str,
        http_port: HttpPort,
        http_url: str,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config, self.limits = config, limits
        self.state = ObserverState(sessions)
        self.store = SqlLaunchStore(sessions)
        self.ingest = DiscoveryIngest(self.store)
        self.passes = Passes(self.store, self.state)
        self._ws = (ws_port, ws_url)
        self._http = (http_port, http_url)
        self._wall, self._monotonic, self._sleep = wall, monotonic, sleep
        self._halt = asyncio.Event()
        self._reason: str | None = None
        self._latest: tuple[int, str] | None = None
        self._checkpoint: Checkpoint | None = None
        self._enriched: set[UUID] = set()
        self.reports: dict[str, list[dict[str, Any]]] = {
            "backfill": [],
            "finality": [],
            "passes": [],
        }
        self.budget: Budget | None = None
        self.subscriber: LogsSubscriber | None = None
        self.run_id = uuid4()

    # -- stopping ----------------------------------------------------------------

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

    # -- callbacks ---------------------------------------------------------------

    async def _on_connected(self, reconnected: bool) -> None:
        checkpoint = self._checkpoint
        if self._latest is not None:
            checkpoint = Checkpoint(self.config.stream_key, *self._latest, self._wall())
        if checkpoint is None:
            return  # a first start has no gap to recover
        if not reconnected and self._checkpoint is None:
            return
        assert self.budget is not None
        report = await backfill(
            rpc=self._rpc,
            budget=self.budget,
            ingest=self.ingest,
            state=self.state,
            checkpoint=checkpoint,
            network=self.config.network,
            program=self.config.program,
            commitment=self.config.commitment,
            now=self._wall(),
            is_fixture=self.config.is_fixture,
        )
        self.reports["backfill"].append({"at": self._wall().isoformat(), **report.as_dict()})
        self._checkpoint = None  # recovered once; later gaps use this run's own position

    async def _on_notification(self, result: Mapping[str, Any], received_at: datetime) -> None:
        try:
            envelope = from_logs_notification(
                result, received_at=received_at, is_fixture=self.config.is_fixture
            )
        except (PayloadError, TypeError, ValueError, OverflowError):
            self.ingest.stats.payload_errors += 1
            return
        await self.ingest.ingest(envelope)
        if self._latest is None or envelope.slot >= self._latest[0]:
            self._latest = (envelope.slot, envelope.signature)

    # -- periodic work -----------------------------------------------------------

    async def _flush(self, *, stopped: bool = False) -> None:
        now = self._wall()
        if self._latest is not None:
            await self.state.save_checkpoint(
                self.config.stream_key,
                network=self.config.network,
                program_id=self.config.program,
                commitment=self.config.commitment,
                slot=self._latest[0],
                signature=self._latest[1],
                now=now,
            )
        assert self.budget is not None and self.subscriber is not None
        await self.state.save_budget(self.config.budget_key, self.budget, now=now)
        await self.state.heartbeat(
            self.run_id,
            now=now,
            ws_state=self.subscriber.state.value,
            stats=self.stats(),
            stop_reason=self._reason,
            stopped=stopped,
        )

    async def _passes(self, *, with_rpc: bool) -> None:
        now = self._wall()
        if with_rpc:
            finality = await check_finality(
                rpc=self._rpc, state=self.state, commitment=self.config.commitment, now=now
            )
            self.reports["finality"].append({"at": now.isoformat(), **finality.__dict__})
            await self._enrich(now)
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
            del self.reports[name][:-20]  # keep the stats row bounded

    async def _enrich(self, now: datetime) -> None:
        """One `getTransaction` for a launch whose creation was seen in logs only."""
        assert self.budget is not None
        for record in await self.store.launches():
            if record.id in self._enriched or not any(
                flag.endswith("LOGS_ONLY") for flag in record.flags
            ):
                continue
            if not self.budget.enrichment():
                return
            self._enriched.add(record.id)
            try:
                result = await self._rpc.get_transaction(
                    record.first_signature, commitment=self.config.commitment
                )
            except RpcError as error:
                if error.fatal:
                    raise
                continue
            if result is not None:
                await self.ingest.ingest_payload(
                    EnvelopeKind.GET_TRANSACTION,
                    result,
                    received_at=now,
                    is_fixture=self.config.is_fixture,
                )

    async def _pause(self, seconds: float) -> None:
        """Sleep, but wake at once on a halt: stopping never waits for a timer."""
        sleeper: asyncio.Future[Any] = asyncio.ensure_future(self._sleep(seconds))
        halted: asyncio.Future[Any] = asyncio.create_task(self._halt.wait())
        try:
            await asyncio.wait({sleeper, halted}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Also when this pause is itself cancelled (the deadline task at the
            # end of a run that stopped for another reason): no timer outlives it.
            for task in (sleeper, halted):
                task.cancel()
            await asyncio.gather(sleeper, halted, return_exceptions=True)

    async def _deadline(self) -> None:
        """The hard duration: independent of any pass or request in flight."""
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
            except (BudgetExhausted, RpcError) as error:
                self._fail(error)

    # -- the run -----------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        assert self.budget is not None and self.subscriber is not None
        ingest = self.ingest.stats.as_dict()
        counters = self.budget.counters()
        ingest["rpc_requests"] = counters.rpc_requests
        ingest["http_requests"] = counters.http_attempts
        return {
            "mode": self.config.mode.value,
            "ws_state": self.subscriber.state.value,
            "ws_events": dict(sorted(self.subscriber.events.items())),
            "ingest": ingest,
            "budget": counters.model_dump(mode="json"),
            "limits": self.limits.model_dump(mode="json"),
            "budget_exhausted": self.budget.exhausted,
            "duration_seconds": self.config.duration_seconds,
            **{name: list(items) for name, items in self.reports.items()},
        }

    async def run(self, stop: asyncio.Event) -> RunResult:
        has_other = await self.state.has_launches(is_fixture=not self.config.is_fixture)
        if has_other:
            raise ObserverRefused(
                "This database holds "
                + ("live" if self.config.is_fixture else "fixture")
                + " observations; fixture and live data never share a database"
            )
        now = self._wall()
        self._checkpoint = await self.state.checkpoint(self.config.stream_key)
        # Budget and run row in one transaction: the run holds the budget's lease.
        self.budget = await self.state.open_budget(
            self.config.budget_key,
            self.limits,
            now=now,
            run=RunRecord(
                run_id=self.run_id,
                mode=self.config.mode.value,
                is_fixture=self.config.is_fixture,
                budget_key=self.config.budget_key,
                provider_host=self.config.provider_host,
                program_id=self.config.program,
                commitment=self.config.commitment,
                started_at=now,
                heartbeat_at=now,
                stopped_at=None,
                stop_reason=None,
                ws_state=WsState.DISCONNECTED.value,
                stats={},
            ),
        )
        self._rpc = RpcClient(
            self._http[0], self._http[1], self.budget, monotonic=self._monotonic, sleep=self._sleep
        )
        self.subscriber = LogsSubscriber(
            self._ws[0],
            self._ws[1],
            self.budget,
            program=self.config.program,
            commitment=self.config.commitment,
            idle_timeout=self.config.idle_timeout,
            wall=self._wall,
            monotonic=self._monotonic,
            sleep=self._sleep,
        )
        subscriber = asyncio.create_task(
            self.subscriber.run(self._halt, self._on_connected, self._on_notification)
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
            # Drain: the subscriber and the maintenance loop finish the step they
            # are in (an open database transaction is never cut in half) and see
            # the halt. Cancelling is the last resort for a step that hangs.
            await asyncio.wait({subscriber, maintenance}, timeout=DRAIN_SECONDS)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if subscriber.done() and not subscriber.cancelled():
                error = subscriber.exception()
                if error is not None:
                    self._fail(error)
        self._stop("STOPPED")  # only names a reason when nothing else did
        try:
            async with asyncio.timeout(DRAIN_SECONDS):  # database only, and bounded
                await self._passes(with_rpc=False)
        except Exception as error:  # noqa: BLE001 - recorded, the stop still completes
            self.reports["passes"].append({"final_pass_error": type(error).__name__})
        await self._flush(stopped=True)
        assert self._reason is not None
        return RunResult(self.run_id, self._reason, self.stats())


__all__ = ["Observer", "ObserverConfig", "ObserverMode", "ObserverRefused", "RunResult"]
