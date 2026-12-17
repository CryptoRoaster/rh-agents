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

An approved live run adds hard guards of its own (`CombinedConfig`), each
enforced in code before a request is sent, never by watching:

- `stop_on_helius_exhausted`: any exhausted Helius budget (run, day, month,
  in-memory guard) ends the whole run instead of pausing enrichment, and so
  does a provider refusal (any HTTP status but 200, 429 and 5xx, or ten 429s
  in a row);
- `allowed_methods`: any other JSON-RPC method stops the run unsent
  (`UNEXPECTED_METHOD:<name>`);
- `helius_attempts_per_second`: no rolling second holds more HTTP attempts,
  retries included;
- `helius_credit_rate` (credits, seconds): each enrichment pass plans only
  what the trailing window still admits; a request that would still push the
  reserved credits of the window above the cap (a retry) is not sent and
  stops the run (`BUDGET_EXHAUSTED:HELIUS_CREDIT_RATE_EXCEEDED`);
- `single_run`: the approval allows one run in its database, ever;
- `run_scope`: only launches first detected in this run are read, scored,
  measured or assessed; an earlier run's rows stay exactly as they are;
- `stop_on_rate_limited`: the first HTTP 429 ends the run (no retry series);
- `depth` (`src.solana.live.depth`): the evidence-depth collection runs as a
  third loop on the same `RpcClient` (every guard above holds for it), and
  PumpPortal discovery ends after `depth.discovery_seconds` while the provider
  window goes on for the follow-ups. Baseline passes and depth tasks take
  turns on one lock, so the rate window is planned by one of them at a time.

The window also ends on the wall clock: a machine that slept (monotonic time
stands still on macOS) never stretches it.

Passes (every `pass_seconds`): finality → enrichment → scores → outcomes.
Heartbeat every `heartbeat_seconds`. A stop (duration, signal, stop file,
budget, fatal provider error) drains both loops within `DRAIN_SECONDS`, then
runs a final database-only pass and writes the last heartbeat.

The run's phases (observation, provider deadline, local drain, and the
watchdog's TERM/KILL times) are one `RunDeadlines`, built at the start of
`run` from the same instant as the window; `on_deadlines` receives it at once
(the command line writes the watchdog's identity file from it).

The observer never trades and holds no risk, approval, execution or signing
dependency; its only outputs are rows in its own database.
"""

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import SqlLaunchStore
from src.solana.live import diagnostics_store
from src.solana.live.backfill import check_finality
from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
from src.solana.live.claims import ClaimSink
from src.solana.live.costs import (
    MAX_MULTIPLE_ACCOUNTS,
    PLANS,
    PeriodLimits,
    Provider,
    ProviderPlan,
    helius_credits,
)
from src.solana.live.deadlines import RunDeadlines
from src.solana.live.depth import DepthCollector, DepthConfig
from src.solana.live.enrichment import Enricher, EnrichmentCaps
from src.solana.live.ladder import LADDER_RULE, Ladder, LadderConfig
from src.solana.live.ledger import ProviderLedger, Spend
from src.solana.live.pacing import PacedBudget, Priority
from src.solana.live.passes import Passes
from src.solana.live.pilot import STATUS_VERSION, LadderDriver, PilotOutput, snapshot_bundle
from src.solana.live.pumpportal import Claim, PumpPortalStop, PumpPortalSubscriber
from src.solana.live.rpc import HttpPort, ProviderWindowClosed, RpcClient, RpcError
from src.solana.live.state import ObserverState, RunRecord
from src.solana.live.ws import WsPort, WsState
from src.solana.programs import PUMP_FUN_PROGRAM

DRAIN_SECONDS: Final = 15.0
# The local close after the approved window (task drain + final database pass),
# bounded separately from the window itself: no provider request belongs to it.
LOCAL_DRAIN_LIMIT_SECONDS: Final = 2 * DRAIN_SECONDS
# Credits a pass leaves free in the rate window: one retry of the dearest
# method (`getTransaction`, reserved at 10) never crosses the cap.
RATE_RESERVE_CREDITS: Final = 10
# One evidence snapshot of the pilot (database read only) is given this long.
SNAPSHOT_TIMEOUT_SECONDS: Final = 30.0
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
    # At most this many consecutive PumpPortal connections before the first
    # protocol-conformant event; then the run stops (None: no start gate).
    start_attempts: int | None = None
    # The hard guards of an approved live run (see the module docstring).
    stop_on_helius_exhausted: bool = False
    allowed_methods: frozenset[str] | None = None
    helius_attempts_per_second: int | None = None
    helius_credit_rate: tuple[int, float] | None = None
    single_run: bool = False
    run_scope: bool = False
    stop_on_rate_limited: bool = False
    depth: DepthConfig | None = None
    # The continuous pilot (`src.solana.live.ladder`): who is read, and how deeply.
    ladder: LadderConfig | None = None
    status_seconds: float = 15.0
    snapshot_seconds: float = 60.0
    # PILOT03 (`merged-pass-read-v1`, `paced-budget-v1`); the defaults keep
    # every earlier run exactly as it ran.
    merged_reads: bool = False
    mint_refresh_seconds: float | None = None
    # Finality batches are routine reads: at most every `finality_seconds`
    # (None: every pass, as before), and with a paced budget only on headroom.
    finality_seconds: float | None = None
    baseline_credits_per_hour: float = 0.0
    routine_floor_credits: int = 0

    def __post_init__(self) -> None:
        if not 0 < self.duration_seconds <= 24 * 3600:
            raise CombinedRefused("duration must be within 24 hours")
        if not self.approval_key:
            raise CombinedRefused("a run needs its approval key")
        if self.helius_credit_rate is not None and not (
            self.helius_credit_rate[0] > 0 and self.helius_credit_rate[1] > 0
        ):
            raise CombinedRefused("a credit rate cap is positive")
        if self.allowed_methods is not None and not self.allowed_methods:
            raise CombinedRefused("an allow-list names at least one method")
        if self.depth is not None:
            if not self.run_scope:
                raise CombinedRefused("a depth collection follows only its own run's launches")
            if self.depth.discovery_seconds > self.duration_seconds:
                raise CombinedRefused("discovery ends within the provider window")
            if self.run_limits.get(Provider.HELIUS_FREE, PeriodLimits()).credits is None:
                raise CombinedRefused("a depth collection needs a Helius run credit cap")
        if (self.ladder is None) != (self.depth is None or self.depth.selection != LADDER_RULE):
            raise CombinedRefused("the ladder and the depth collection's ladder rule go together")
        if self.ladder is not None:
            cap = self.run_limits.get(Provider.HELIUS_FREE, PeriodLimits()).credits
            if cap is None or self.ladder.budget_credits > cap:
                raise CombinedRefused("the ladder paces within the run's Helius credit cap")
            assert self.depth is not None
            if self.ladder.deep_follow_seconds != self.depth.follow_seconds:
                raise CombinedRefused("the ladder releases a follow when the collection ends it")
            if self.ladder.max_deep_total > self.depth.max_followed:
                raise CombinedRefused("the ladder promotes no more than the collection can follow")
        late = self.depth is not None and self.depth.late_plan
        if late and (self.ladder is None or not self.ladder.v2):
            raise CombinedRefused("the late depth plan spends from the v2 ladder's paced budget")
        if (self.merged_reads or self.mint_refresh_seconds is not None) and not late:
            raise CombinedRefused("merged pass reads belong to the paced (v3) pilot")
        if self.depth is not None and self.depth.curve_in_pass and not self.merged_reads:
            raise CombinedRefused("followed curves are read in the pass only with merged reads")
        if self.mint_refresh_seconds is not None and not 0 < self.mint_refresh_seconds <= 600:
            raise CombinedRefused("a mint refresh within the ATLAS snapshot validity (600 s)")
        if self.finality_seconds is not None and not self.pass_seconds <= self.finality_seconds:
            raise CombinedRefused("finality batches at most once a pass")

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
        on_deadlines: Callable[[RunDeadlines], None] | None = None,
        run_id: UUID | None = None,
        pilot: PilotOutput | None = None,
        schema: int | None = None,
    ) -> None:
        if (pilot is None) != (config.ladder is None) or (pilot is not None and schema is None):
            raise CombinedRefused("a ladder run writes its pilot directory, at a known schema")
        self.config = config
        self.pilot = pilot
        self._schema = schema
        self.ladder: Ladder | None = None
        self.driver: LadderDriver | None = None
        self.pilot_report: dict[str, Any] = {
            "snapshots": 0,
            "snapshot_errors": {},
            "status_writes": 0,
            "last_snapshot_at": None,
            "last_snapshot_seconds": None,
            "ladder_ticks": 0,
            "ladder_reads": 0,
            "ladder_read_launches": 0,
            "ladder_errors": {},
        }
        self._on_deadlines = on_deadlines
        self.deadlines: RunDeadlines | None = None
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
        self.run_id = run_id or uuid4()
        self.discovery_budget: Budget | None = None
        self.helius_budget: Budget | None = None
        self.subscriber: PumpPortalSubscriber | None = None
        # The approved window, fixed when `run` starts (monotonic), and when
        # each part of the stop happened (wall clock, for the run record).
        self._window_end: float | None = None
        self._wall_end: datetime | None = None
        self.scope_since: datetime | None = None
        # Reserved Helius credits of the trailing rate window: (monotonic, credits).
        self._credits_window: deque[tuple[float, int]] = deque()
        # Every Helius attempt this run charged to the ledger (credits, attempts).
        self.helius_reserved = 0
        self.helius_attempts = 0
        # Baseline passes and depth tasks take turns on the provider.
        self.helius_lock = asyncio.Lock()
        self.depth: DepthCollector | None = None
        # PILOT03: the run's one paced budget (src.solana.live.pacing).
        self.budget: PacedBudget | None = None
        self._last_finality: float | None = None
        self._discovery_end: float | None = None
        self._discovery_wall_end: datetime | None = None
        self.diagnostics_errors: dict[str, int] = {}
        self.timeline: dict[str, Any] = {
            "approved_seconds": config.duration_seconds,
            "local_drain_limit_seconds": LOCAL_DRAIN_LIMIT_SECONDS,
            "started_at": None,
            "window_end_at": None,
            # From `self.deadlines` (see `src.solana.live.deadlines`).
            "provider_deadline_at": None,
            "drain_deadline_at": None,
            "watchdog_term_at": None,
            "watchdog_kill_at": None,
            "halted_at": None,
            "last_helius_request_at": None,
            "helius_requests_after_window": 0,
            "helius_charged_not_sent": 0,
            "helius_refused_unexpected_method": 0,
            "helius_refused_credit_rate": 0,
            "last_pumpportal_frame_at": None,
            "discovery_end_at": None,
            "discovery_closed_at": None,
            "socket_closed_at": None,
            "drain_started_at": None,
            "tasks_drained_at": None,
            "final_pass_seconds": None,
            "stopped_at": None,
            "local_drain_seconds": None,
            "drain_within_deadline": None,
        }
        # The run's state for the cockpit: RUNNING, DRAINING, then STOPPED once
        # every stop field above is set (the final status is written after).
        self.run_state = "STARTING"

    # -- stopping -------------------------------------------------------------------

    def _stop(self, reason: str) -> None:
        if self._reason is None:
            self._reason = reason
        if not self._halt.is_set():
            self.timeline["halted_at"] = self._wall().isoformat()
        self._halt.set()

    def window_closed(self) -> bool:
        """No new provider request or subscription once the approved window
        ended, or once the run is stopping for any other reason."""
        if self._halt.is_set():
            return True
        if self._wall_end is not None and self._wall() >= self._wall_end:
            return True
        return self._window_end is not None and self._monotonic() >= self._window_end

    def discovery_closed(self) -> bool:
        """PumpPortal stops after its own (shorter) window; follow-ups go on."""
        if self.window_closed():
            return True
        if self._discovery_wall_end is not None and self._wall() >= self._discovery_wall_end:
            return True
        return self._discovery_end is not None and self._monotonic() >= self._discovery_end

    def credits_left(self) -> int:
        cap = self.config.run_limits.get(Provider.HELIUS_FREE, PeriodLimits()).credits
        return 0 if cap is None else cap - self.helius_reserved

    def requests_left(self) -> int:
        cap = self.config.run_limits.get(Provider.HELIUS_FREE, PeriodLimits()).requests
        return 10**9 if cap is None else cap - self.helius_attempts

    def _fail(self, error: BaseException) -> None:
        if isinstance(error, PumpPortalStop):
            self._stop(error.reason)
        elif isinstance(error, BudgetExhausted):
            self._stop(f"BUDGET_EXHAUSTED:{error.code}")
        elif isinstance(error, RpcError) and error.fatal:
            self._stop(f"PROVIDER_FATAL:{error.code}")
        else:
            self._stop(f"ERROR:{type(error).__name__}")

    # -- ledger hooks -----------------------------------------------------------------

    async def _charge_helius(self, method: str) -> None:
        # Charged immediately before the request is sent (conservative: a charge
        # is never skipped). The RPC client checks the window again after this
        # charge; a request it then refuses is counted as charged, not sent.
        allowed = self.config.allowed_methods
        if allowed is not None and method not in allowed:
            self.timeline["helius_refused_unexpected_method"] += 1
            self._stop(f"UNEXPECTED_METHOD:{method}"[:80])
            raise RpcError("UNEXPECTED_METHOD", fatal=True)
        credits = helius_credits(method)
        rate = self.config.helius_credit_rate
        if rate is not None:
            cap, seconds = rate
            now = self._monotonic()
            while self._credits_window and now - self._credits_window[0][0] >= seconds:
                self._credits_window.popleft()
            if sum(item for _, item in self._credits_window) + credits > cap:
                self.timeline["helius_refused_credit_rate"] += 1
                self._stop("BUDGET_EXHAUSTED:HELIUS_CREDIT_RATE_EXCEEDED")
                raise BudgetExhausted("HELIUS_CREDIT_RATE_EXCEEDED")
            # Entered before the ledger is awaited: a concurrent charge sees it.
            entry = (now, credits)
            self._credits_window.append(entry)
        try:
            await self.ledger.spend(
                Provider.HELIUS_FREE,
                Spend(credits=credits, requests=1, http_attempts=1, method=method),
            )
        except BaseException:
            if rate is not None and entry in self._credits_window:
                self._credits_window.remove(entry)  # refused by the ledger: nothing reserved
            raise
        self.helius_reserved += credits
        self.helius_attempts += 1
        if self.window_closed():
            self.timeline["helius_charged_not_sent"] += 1
            return
        if self._window_end is not None and self._monotonic() >= self._window_end:
            self.timeline["helius_requests_after_window"] += 1  # a defect: must stay 0
        self.timeline["last_helius_request_at"] = self._wall().isoformat()

    async def _charge_frame(self, size: int) -> None:
        self.timeline["last_pumpportal_frame_at"] = self._wall().isoformat()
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

    def _rate_room(self) -> int | None:
        """Credits the trailing rate window still admits (None: no rate cap)."""
        rate = self.config.helius_credit_rate
        if rate is None:
            return None
        cap, seconds = rate
        now = self._monotonic()
        used = sum(item for at, item in self._credits_window if now - at < seconds)
        return max(0, cap - used)

    async def _ladder_reads(self, now: datetime) -> None:
        """The ladder's due check and watch reads: one batched curve read."""
        assert self.ladder is not None
        due = self.ladder.due_reads(now)[:MAX_MULTIPLE_ACCOUNTS]
        room = self._rate_room()
        if not due or (room is not None and room <= RATE_RESERVE_CREDITS):
            return
        records = await self.store.active_launches(ids=due)
        if records:
            await self.enricher.read_curves(records, purpose="LADDER_CHECK")
            self.pilot_report["ladder_reads"] += 1
            self.pilot_report["ladder_read_launches"] += len(records)

    async def _helius_pass(self) -> None:
        async with self.helius_lock:
            await self._helius_pass_locked()

    def _extra_reads(self, now: datetime) -> list[tuple[UUID, str]]:
        """Merged reads: the ladder's due check/watch reads and the followed curves."""
        out: list[tuple[UUID, str]] = []
        if self.ladder is not None:
            out += [(launch_id, "LADDER_CHECK") for launch_id in self.ladder.due_reads(now)]
        if self.depth is not None and self.depth.config.curve_in_pass:
            out += [(launch_id, "DEPTH_CURVE") for launch_id in self.depth.curve_due(now)]
        return out

    def _finality_due(self, now: datetime) -> bool:
        seconds = self.config.finality_seconds
        if seconds is not None and self._last_finality is not None:
            if self._monotonic() - self._last_finality < seconds:
                return False
        if self.budget is not None and not self.budget.admits(
            now, 1, priority=Priority.ROUTINE, reason="FINALITY_DEFERRED"
        ):
            return False
        return True

    async def _helius_pass_locked(self) -> None:
        # Re-checked every pass: a new UTC day (or month) resumes Helius work;
        # an exhausted run guard or run budget never does.
        assert self.helius_budget is not None
        self.helius_paused = (
            await self.ledger.exhausted(Provider.HELIUS_FREE) or self.helius_budget.exhausted
        )
        if self.helius_paused is not None:
            self._helius_exhausted(self.helius_paused)
            return
        now = self._wall()
        if self.driver is not None:
            # Decide first: only admitted launches are read in this pass.
            await self.driver.tick(now, self.helius_reserved)
        try:
            room = self._rate_room()
            if (room is None or room > RATE_RESERVE_CREDITS) and self._finality_due(now):
                self._last_finality = self._monotonic()
                finality = await check_finality(
                    rpc=self._rpc,
                    state=self.state,
                    commitment=DISCOVERY_COMMITMENT,
                    now=now,
                    since=self.scope_since,
                )
                self.reports["finality"].append({"at": now.isoformat(), **finality.__dict__})
            else:
                self.reports["finality"].append({"at": now.isoformat(), "deferred": True})
            # The plan fits what the rate window still admits: the rate cap stays
            # a backstop (retries), not the normal end of a run.
            room = self._rate_room()
            limit = None if room is None else max(0, room - RATE_RESERVE_CREDITS)
            if self.budget is not None:
                # The baseline reads decide the ladder: bounded by the pace,
                # not by later reservations (their headroom keeps the baseline
                # rate free for them).
                paced = max(0, self.budget.paced(now) - self.helius_reserved)
                limit = paced if limit is None else min(limit, paced)
            report = await self.enricher.run_pass(max_credits=limit)
            self.reports["enrichment"].append({"at": now.isoformat(), **report.__dict__})
            if self.config.merged_reads:
                followed = [
                    item for item in self.enricher.last_merged if item.purpose == "DEPTH_CURVE"
                ]
                if followed and self.depth is not None:
                    self.depth.curve_read(now, len(followed), 1)
                self.pilot_report["merged_reads"] = self.pilot_report.get("merged_reads", 0) + (
                    1 if self.enricher.last_merged else 0
                )
            elif self.ladder is not None:
                await self._ladder_reads(now)
        except BudgetExhausted as error:
            # Helius ran out: enrichment pauses and discovery goes on, unless
            # this run's approval ends the whole run on it.
            self.helius_paused = error.code
            self._helius_exhausted(error.code)
        except ProviderWindowClosed:
            # The approved window ended inside the pass: nothing more is sent.
            self.reports["enrichment"].append({"at": now.isoformat(), "window_closed": True})

    def _release_deep(self, launch_id: UUID, reason: str) -> None:
        """depth-runner-v5: a launch no longer read for trades frees its ladder slot."""
        if self.ladder is not None:
            self.ladder.release(launch_id, reason, self._wall())

    def _helius_exhausted(self, code: str) -> None:
        if self.config.stop_on_helius_exhausted:
            self._stop(f"BUDGET_EXHAUSTED:{code}")

    async def _passes(self, *, with_rpc: bool) -> None:
        now = self._wall()
        if with_rpc:
            await self._helius_pass()
        scored = await self.passes.score(now)
        outcomes = await self.passes.outcomes(now)
        assessed = await self.passes.quality(now)
        self.reports["passes"].append(
            {
                "at": now.isoformat(),
                "scored": scored.scored,
                "snapshots_saved": scored.snapshots_saved,
                "windows_planned": outcomes.windows_planned,
                "windows_measured": outcomes.windows_measured,
                "quality_assessed": assessed,
            }
        )
        for name in self.reports:
            del self.reports[name][:-20]

    async def _flush(self, *, stopped: bool = False) -> None:
        assert self.subscriber is not None
        try:  # diagnostics are secondary: they never keep the run from being recorded
            await diagnostics_store.flush(
                self.sessions,
                self.run_id,
                Provider.PUMPPORTAL_FREE.value,
                self.subscriber.schema,
                self.subscriber.samples,
            )
        except Exception as error:  # noqa: BLE001 - counted in the run record
            self.diagnostics_errors[type(error).__name__[:40]] = (
                self.diagnostics_errors.get(type(error).__name__[:40], 0) + 1
            )
        await self.state.heartbeat(
            self.run_id,
            now=self._wall(),
            ws_state=self.subscriber.state.value,
            stats=self.stats(),
            stop_reason=self._reason,
            stopped=stopped,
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

    def _remaining(self) -> float:
        """Seconds left in the window, by whichever clock ends it first."""
        assert self._window_end is not None and self._wall_end is not None
        monotonic = self._window_end - self._monotonic()
        wall = (self._wall_end - self._wall()).total_seconds()
        return max(0.0, min(monotonic, wall))

    async def _deadline(self) -> None:
        # Measured from the start of `run` (not from when this task starts), so
        # setup time never extends the approved window.
        await self._pause(self._remaining())
        self._stop("DURATION_REACHED")

    async def _depth_loop(self) -> None:
        assert self.depth is not None and self.config.depth is not None
        while not self._halt.is_set():
            remaining = self._remaining()
            if remaining <= 0:
                self._stop("DURATION_REACHED")  # as in `_pilot_loop`
                break
            await self._pause(min(self.config.depth.tick_seconds, remaining))
            if self._halt.is_set():
                break
            if await self.ledger.exhausted(Provider.HELIUS_FREE) is not None:
                self._helius_exhausted("HELIUS_LEDGER_EXHAUSTED")
                break
            try:
                await self.depth.step()
            except BudgetExhausted as error:
                self._helius_exhausted(error.code)
                if not self.config.stop_on_helius_exhausted:
                    break
            except ProviderWindowClosed:
                break
            except RpcError as error:
                self._fail(error)
                break

    def pilot_status(self, *, final: bool = False) -> dict[str, Any]:
        """The run as the cockpit sees it: live observation, labelled as such."""
        assert self.subscriber is not None and self.ladder is not None
        rate = self._rate_room()
        depth = None
        if self.depth is not None:
            now = self._wall()
            depth = {
                "followed": len(self.depth.followed),
                "following_now": sum(
                    1 for item in self.depth.followed.values() if item.follow_until > now
                ),
                "queued": len(self.depth.queue),
                "max_queue": self.depth.config.max_queue,
                "report": self.depth.report.as_dict(),
            }
        return {
            "version": STATUS_VERSION,
            "label": (
                "SYNTHETIC_PILOT_FIXTURE: synthetic stream, no provider, no trade release"
                if self.config.mode == CombinedMode.FIXTURE
                else "LIVE_PILOT: continuous observation, analytical only, no trade release"
            ),
            "run_id": str(self.run_id),
            "approval_key": self.config.approval_key,
            "mode": self.config.mode.value,
            "final": final,
            "written_at": self._wall().isoformat(),
            "stop_reason": self._reason,
            "timeline": dict(self.timeline),
            "ladder": self.ladder.summary(),
            "ladder_config": self.ladder.config.document(),
            "paced_credits_now": self.ladder.paced(self._wall()),
            "run_state": self.run_state,
            "pacing": None
            if self.budget is None
            else self.budget.document() | self.budget.status(self._wall()),
            "depth": depth,
            "helius": {
                "reserved_credits": self.helius_reserved,
                "attempts": self.helius_attempts,
                "run_credit_cap": self.config.run_limits[Provider.HELIUS_FREE].credits,
                "run_request_cap": self.config.run_limits[Provider.HELIUS_FREE].requests,
                "rate_window_room": rate,
                "paused": self.helius_paused,
            },
            "pumpportal": {
                "ws_state": self.subscriber.state.value,
                # The stream's start: the first protocol-conformant event (None:
                # not yet), the connections that ended before it, the gate.
                "stream_started_at": None
                if self.subscriber.started_at is None
                else self.subscriber.started_at.isoformat(),
                "failed_starts": self.subscriber.failed_starts,
                "start_attempts": self.config.start_attempts,
                "last_frame_at": None
                if self.subscriber.last_frame_at is None
                else self.subscriber.last_frame_at.isoformat(),
                "events": dict(sorted(self.subscriber.stats.events.items())),
                "guard": None
                if self.discovery_budget is None
                else self.discovery_budget.counters().model_dump(mode="json"),
            },
            "claims": self.claims.stats.as_dict(),
            "gaps": len(self.gaps),
            "pilot": dict(self.pilot_report),
            "trade_release": "NOT_GRANTED",
        }

    async def _write_status(self, *, final: bool = False) -> None:
        assert self.pilot is not None
        try:
            await asyncio.to_thread(self.pilot.status, self.pilot_status(final=final))
            self.pilot_report["status_writes"] += 1
        except Exception as error:  # noqa: BLE001 - the status never ends the run
            errors = self.pilot_report["ladder_errors"]
            errors[f"STATUS:{type(error).__name__}"] = (
                errors.get(f"STATUS:{type(error).__name__}", 0) + 1
            )

    async def _snapshot(self) -> None:
        assert self.pilot is not None and self._schema is not None
        started = self._monotonic()
        try:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT_SECONDS):
                bundle = await snapshot_bundle(self.sessions, self._schema, self._wall)
            await asyncio.to_thread(self.pilot.snapshot, bundle)
            self.pilot_report["snapshots"] += 1
            self.pilot_report["last_snapshot_at"] = self._wall().isoformat()
        except Exception as error:  # noqa: BLE001 - counted: a snapshot never ends the run
            errors = self.pilot_report["snapshot_errors"]
            errors[type(error).__name__] = errors.get(type(error).__name__, 0) + 1
        self.pilot_report["last_snapshot_seconds"] = round(self._monotonic() - started, 3)

    async def _pilot_loop(self) -> None:
        last_snapshot = self._monotonic()
        while not self._halt.is_set():
            remaining = self._remaining()
            if remaining <= 0:
                # The window ended: the same reason the deadline task would set,
                # whichever of the two wakes first (PILOT02 and PILOT04 recorded
                # STOPPED because this loop returned before the deadline task).
                self._stop("DURATION_REACHED")
                break
            await self._pause(min(self.config.status_seconds, remaining))
            if self._halt.is_set():
                break
            if self._monotonic() - last_snapshot >= self.config.snapshot_seconds:
                last_snapshot = self._monotonic()
                await self._snapshot()
            await self._write_status()

    async def _maintain(self) -> None:
        last_pass = self._monotonic()
        while not self._halt.is_set():
            remaining = self._remaining()
            if remaining <= 0:
                self._stop("DURATION_REACHED")
                break
            await self._pause(min(self.config.heartbeat_seconds, remaining))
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
            "guards": self._guards_report(),
            "window": self._window_report(),
            "provider_schema": self.subscriber.schema.summary(),
            "diagnostic_samples": self.subscriber.samples.summary()
            | {"flush_errors": dict(self.diagnostics_errors)},
            "depth": None
            if self.depth is None
            else {
                "config": self.config.depth.document() if self.config.depth else None,
                "report": self.depth.report.as_dict(),
                "queued": len(self.depth.queue),
            },
            "ladder": None if self.ladder is None else self.ladder.summary(),
            "pilot": None if self.pilot is None else dict(self.pilot_report),
            "helius_reserved_this_run": self.helius_reserved,
            "helius_attempts_this_run": self.helius_attempts,
            "coverage_note": (
                "PumpPortal has no sequence numbers or replay: launches during a gap "
                "are not recovered and completeness is not claimed."
            ),
            **{name: list(items) for name, items in self.reports.items()},
        }

    def _guards_report(self) -> dict[str, Any]:
        rate = self.config.helius_credit_rate
        return {
            "stop_on_helius_exhausted": self.config.stop_on_helius_exhausted,
            "allowed_methods": sorted(self.config.allowed_methods or ()) or None,
            "helius_attempts_per_second": self.config.helius_attempts_per_second,
            "helius_credit_rate": None
            if rate is None
            else {"credits": rate[0], "seconds": rate[1]},
            "helius_credits_in_rate_window": sum(item for _, item in self._credits_window),
            "single_run": self.config.single_run,
            "stop_on_rate_limited": self.config.stop_on_rate_limited,
            "scope_since": self.scope_since.isoformat() if self.scope_since else None,
        }

    def _window_report(self) -> dict[str, Any]:
        report = dict(self.timeline)
        if self.subscriber is not None:
            report["socket_closed_at"] = (
                self.subscriber.socket_closed_at.isoformat()
                if self.subscriber.socket_closed_at
                else None
            )
            report["pumpportal_subscriptions_sent"] = self.subscriber.subscriptions_sent
        rpc = getattr(self, "_rpc", None)
        if rpc is not None:
            report["helius_refused_after_window"] = rpc.refused_after_close
            report["helius_in_flight"] = rpc.in_flight
        return report

    async def run(self, stop: asyncio.Event) -> CombinedResult:
        self._window_end = self._monotonic() + self.config.duration_seconds
        began = self._wall()
        self._wall_end = began + timedelta(seconds=self.config.duration_seconds)
        if self.config.run_scope:
            self.scope_since = began
            self.passes.limit_to(began)
            self.claims.scope_since = began
        self.deadlines = deadlines = RunDeadlines.build(
            began,
            approved_seconds=self.config.duration_seconds,
            local_drain_limit_seconds=LOCAL_DRAIN_LIMIT_SECONDS,
        )
        if self.config.depth is not None:
            self._discovery_end = self._monotonic() + self.config.depth.discovery_seconds
            self._discovery_wall_end = began + timedelta(
                seconds=self.config.depth.discovery_seconds
            )
            self.timeline["discovery_end_at"] = self._discovery_wall_end.isoformat()
        self.timeline["started_at"] = began.isoformat()
        self.timeline["window_end_at"] = deadlines.observation_end_at.isoformat()
        for name in (
            "provider_deadline_at",
            "drain_deadline_at",
            "watchdog_term_at",
            "watchdog_kill_at",
        ):
            self.timeline[name] = getattr(deadlines, name).isoformat()
        if self._on_deadlines is not None:  # before anything is opened or sent
            self._on_deadlines(deadlines)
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
            single_run=self.config.single_run,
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
            closed=self.window_closed,
            max_attempts_per_second=self.config.helius_attempts_per_second,
            strict=self.config.stop_on_helius_exhausted,
            stop_on_rate_limited=self.config.stop_on_rate_limited,
        )
        self.enricher = Enricher(self.sessions, self._rpc, caps=self.config.caps, wall=self._wall)
        self.enricher.scope_since = self.scope_since
        cap = self.config.run_limits.get(Provider.HELIUS_FREE, PeriodLimits())
        if self.config.depth is not None and self.config.depth.late_plan:
            assert self.config.ladder is not None and cap.credits is not None
            ladder_config = self.config.ladder
            self.budget = PacedBudget(
                cap_credits=min(cap.credits, ladder_config.budget_credits),
                started_at=began,
                burst_credits=ladder_config.burst_credits,
                pace_credits_per_day=ladder_config.pace_credits_per_day,
                horizon_seconds=None
                if ladder_config.pace_credits_per_day is not None
                else ladder_config.horizon_seconds,
                cap_requests=cap.requests,
                routine_floor=self.config.routine_floor_credits,
                baseline_per_second=self.config.baseline_credits_per_hour / 3600,
                spent=lambda: self.helius_reserved,
                spent_requests=lambda: self.helius_attempts,
            )
        if self.config.depth is not None:
            assert self.scope_since is not None and self._wall_end is not None
            self.depth = DepthCollector(
                self.config.depth,
                sessions=self.sessions,
                rpc=self._rpc,
                enricher=self.enricher,
                run_id=self.run_id,
                is_fixture=self.config.is_fixture,
                scope_since=self.scope_since,
                window_end=self._wall_end,
                credits_left=self.credits_left,
                requests_left=self.requests_left,
                rate_room=self._rate_room,
                lock=self.helius_lock,
                wall=self._wall,
                rate_reserve=RATE_RESERVE_CREDITS,
                budget=self.budget,
            )
        if self.config.ladder is not None:
            assert self.pilot is not None and self.depth is not None
            assert self.scope_since is not None
            self.ladder = Ladder(
                self.config.ladder,
                started_at=began,
                journal=self.pilot.journal,
                budget=self.budget,
                deep_plan=None if self.budget is None else self.depth.plan_costs,
            )
            self.driver = LadderDriver(
                self.ladder,
                self.sessions,
                scope_since=self.scope_since,
                is_fixture=self.config.is_fixture,
            )
            self.enricher.admit = self.ladder.admitted
            self.depth.chooser = self.ladder.to_follow
            self.depth.on_focus_drop = self._release_deep
            if self.config.merged_reads:
                self.enricher.extra_reads = self._extra_reads
                if self.config.mint_refresh_seconds is not None:
                    self.enricher.mint_refresh = timedelta(seconds=self.config.mint_refresh_seconds)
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
            closed=self.discovery_closed if self.config.depth is not None else self.window_closed,
            start_attempts=self.config.start_attempts,
        )
        subscriber = asyncio.create_task(
            self.subscriber.run(self._halt, self._on_claim, self._on_gap)
        )
        maintenance = asyncio.create_task(self._maintain())
        deadline = asyncio.create_task(self._deadline())
        external = asyncio.create_task(stop.wait())
        halted = asyncio.create_task(self._halt.wait())
        tasks: set[asyncio.Task[Any]] = {subscriber, maintenance, deadline, external, halted}
        depth_task = None
        if self.depth is not None:
            depth_task = asyncio.create_task(self._depth_loop())
            tasks.add(depth_task)
        pilot_task = None
        if self.pilot is not None:
            pilot_task = asyncio.create_task(self._pilot_loop())
            tasks.add(pilot_task)
        self.run_state = "RUNNING"
        try:
            waiting = set(tasks)
            while True:
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                # Discovery ending on its own (depth runs) is not a stop: the
                # follow-ups go on until the provider window ends.
                if (
                    self.depth is not None
                    and done == {subscriber}
                    and not subscriber.cancelled()
                    and subscriber.exception() is None
                    and not self._halt.is_set()
                    and self.discovery_closed()
                ):
                    self.timeline["discovery_closed_at"] = self._wall().isoformat()
                    waiting.discard(subscriber)
                    continue
                # The depth loop ends early only on a stop it caused itself.
                if depth_task is not None and done == {depth_task} and not self._halt.is_set():
                    failure = depth_task.exception() if not depth_task.cancelled() else None
                    if failure is not None:
                        self._fail(failure)
                    else:
                        waiting.discard(depth_task)
                        continue
                break
            if external in done:
                self._stop("STOP_REQUESTED")
            for task in (subscriber, maintenance, *((pilot_task,) if pilot_task else ())):
                failure = task.exception() if task in done and not task.cancelled() else None
                if failure is not None:
                    self._fail(failure)
            if self._remaining() <= 0:
                # Any loop that returned at the window end stopped for its duration.
                self._stop("DURATION_REACHED")
            self._stop("STOPPED")
            self.run_state = "DRAINING"
            self.timeline["drain_started_at"] = self._wall().isoformat()
            draining = (
                {subscriber, maintenance}
                | ({depth_task} if depth_task else set())
                | ({pilot_task} if pilot_task else set())
            )
            await asyncio.wait(draining, timeout=DRAIN_SECONDS)
            self.timeline["tasks_drained_at"] = self._wall().isoformat()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for task in (
                subscriber,
                maintenance,
                *((depth_task,) if depth_task else ()),
                *((pilot_task,) if pilot_task else ()),
            ):
                if task.done() and not task.cancelled():
                    failure = task.exception()
                    if failure is not None:
                        self._fail(failure)
        self._stop("STOPPED")
        final_started = self._monotonic()
        try:
            async with asyncio.timeout(DRAIN_SECONDS):  # database only, and bounded
                await self._passes(with_rpc=False)
                if self.depth is not None:
                    await self.depth.finalize()
        except Exception as error:  # noqa: BLE001 - recorded, the stop still completes
            self.reports["passes"].append({"final_pass_error": type(error).__name__})
        self.timeline["final_pass_seconds"] = round(self._monotonic() - final_started, 3)
        if self.ladder is not None:
            # Whatever is still observed ends unknown; claims stay claims.
            self.ladder.close(self._wall())
            await self._snapshot()
        stopped = self._wall()
        self.timeline["stopped_at"] = stopped.isoformat()
        closed_at = min(
            datetime.fromisoformat(self.timeline["window_end_at"]),
            datetime.fromisoformat(self.timeline["halted_at"] or stopped.isoformat()),
        )
        self.timeline["local_drain_seconds"] = round(
            max(0.0, (stopped - closed_at).total_seconds()), 3
        )
        self.timeline["drain_within_deadline"] = stopped <= deadlines.drain_deadline_at
        if self.subscriber is not None and self.subscriber.socket_closed_at is not None:
            self.timeline["socket_closed_at"] = self.subscriber.socket_closed_at.isoformat()
        self.run_state = "STOPPED"
        if self.ladder is not None:
            # Written once every stop field is set (PILOT02's final status was
            # written before `stopped_at` and the drain fields): one atomic file.
            await self._write_status(final=True)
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
    "LOCAL_DRAIN_LIMIT_SECONDS",
    "PUMPPORTAL_RUN_GUARD",
    "CombinedConfig",
    "CombinedMode",
    "CombinedObserver",
    "CombinedRefused",
    "CombinedResult",
]
