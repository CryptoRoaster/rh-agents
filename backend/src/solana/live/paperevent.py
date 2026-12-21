"""The event-driven paper operation (RH-EVENT-DRIVEN-PAPER-TRADING-01).

No fixed hours. The operation looks for market opportunities around the clock
and spends the unchanged MONITORING budget only when there is one:

- **Discovery, free.** Between segments the `eventwatch` process keeps one
  PumpPortal connection (`subscribeNewToken`, no key, no credit) and writes
  every new curve with the provider's stated reserves.
- **Trigger.** A segment starts when the discovery holds a fresh candidate
  (`CANDIDATE_MAX_AGE_SECONDS`) whose provider-implied real SOL already
  reaches one entry's exit liquidity (`pilotfeed.MIN_LIQUIDITY_LAMPORTS`): the
  same order the runner's own selection screens in, liquid first. The
  segment's plan carries these candidates first; the runner screens and judges
  each by its unchanged rules (security first) before anything is followed.
- **Segment.** One run of the existing stream paper runner (1800 s, 321
  reserved credits, every cap unchanged) under its own one-time window
  approval, then its replay and evaluation, exactly like the slot series.
- **Open positions.** A paper position still open at a segment's end is not
  closed there (no fictive exit at a technical boundary): the evaluation marks
  it `OPEN_AT_SEGMENT_END`, the next segment follows its curve first and the
  evaluation continues it on the proven states it observes. Such a segment
  starts as soon as the budget allows, without waiting for a trigger.
- **Budget.** Before every segment the ledger's caps are read (day, month,
  billing period, MONITORING share: unchanged). A discovery segment needs one
  segment's credits more in reserve (`RESERVE_SEGMENTS`) so that an open
  position can always be watched; and discovery segments are spread over the
  rest of the UTC day (`pacing_gap`). Short of budget: WAITING_FOR_BUDGET,
  no paid call, discovery goes on; it resumes when the caps allow again.
- **Ceiling.** The operation's credit ceiling (bound in its ledger record)
  counts every segment's reserved credits (an upper bound of what it paid);
  reached, the operation stops.

The free discovery and a segment never run at once: the watcher is ended and
its exit awaited before a segment starts. Kill switch, revocation, expiry and
errors behave as in the slot series (`paperseries`): no automatic restart.

**Recovery** (RH-PAPER-OPERATION-RECOVERY-01). A temporary fault between
segments (the ledger database, the network, the host clock: `transient`) does
not end the operation: the controller reports RECOVERING, waits
(`RECOVERY_BACKOFF_SECONDS`) and runs its full check again (series approval,
windows, ceiling, budget) before anything else. It gives up, as an ERROR, after
`len(RECOVERY_BACKOFF_SECONDS)` faults in a row or `RECOVERY_DAY_LIMIT` in a UTC
day. Never retried: any other fault (refusals, inconsistent data, a bug) and
any fault while a segment is in hand; they end the controller as an ERROR with
their cause in the status.

PAPER only. `trade_release` stays NOT_GRANTED; SENTINEL is unchanged.
"""

import asyncio
import contextlib
import json
import os
import signal
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from src.solana.live import calibration as cal
from src.solana.live import eventwatch as ew
from src.solana.live import paperseries as ps
from src.solana.live import pilotfeed as pf
from src.solana.live import stream_pilot as sp
from src.solana.providerbudget.ledger import ApprovalState
from src.solana.providerbudget.persistence import LedgerUnavailable

CANDIDATE_MAX_AGE_SECONDS: Final = 600.0
CANDIDATE_MIN_REAL_LAMPORTS: Final = pf.MIN_LIQUIDITY_LAMPORTS
TRIGGER_MIN_CANDIDATES: Final = 1
CANDIDATES_PER_SEGMENT: Final = pf.HISTORY_LIMIT
RESERVE_SEGMENTS: Final = 1
POLL_SECONDS: Final = 10.0
# The host clock is asked before every segment (as the slot series does); a
# lost answer is asked again, and failing that the trigger is re-checked soon.
CLOCK_ATTEMPTS: Final = 3
CLOCK_ATTEMPT_GAP_SECONDS: Final = 5.0
CLOCK_RETRY_SECONDS: Final = 60.0
WATCHER_STOP_SECONDS: Final = 20.0
# Temporary faults between segments: waits before the next full check, one per
# fault in a row; one more in a row, or more than the day limit, is an ERROR.
RECOVERY_BACKOFF_SECONDS: Final = (30.0, 60.0, 120.0, 240.0, 480.0)
RECOVERY_DAY_LIMIT: Final = 24
FAULT_DETAIL_CHARS: Final = 200
CARRY_FILE: Final = "carry.json"
SEGMENT_INPUTS: Final = "segments"
PACING_RULE: Final = "PACING_V1"


def trigger_document() -> dict[str, Any]:
    return {
        "candidate_max_age_seconds": CANDIDATE_MAX_AGE_SECONDS,
        "candidate_min_provider_real_sol_lamports": CANDIDATE_MIN_REAL_LAMPORTS,
        "trigger_min_candidates": TRIGGER_MIN_CANDIDATES,
        "candidates_per_segment": CANDIDATES_PER_SEGMENT,
        "reserve_segments_for_open_positions": RESERVE_SEGMENTS,
        "pacing": PACING_RULE,
        "discovery": {
            "provider": "PUMPPORTAL",
            "methods": ["subscribeNewToken"],
            "credits": 0,
            "day_messages": ew.DAY_MESSAGES,
            "day_bytes": ew.DAY_BYTES,
            "day_reconnects": ew.DAY_RECONNECTS,
        },
    }


def pacing_gap(available: int, needed: int, now: datetime) -> float:
    """PACING_V1: the least time between two discovery segments, spreading what
    the day's caps still pay for (one segment held back) over the rest of the
    UTC day. No fixed hour: the gap only grows when the budget shrinks."""
    left = (_next_midnight(now) - now).total_seconds()
    affordable = max(0, (available - RESERVE_SEGMENTS * needed) // max(1, needed))
    return left / max(1, affordable)


def transient(error: BaseException) -> bool:
    """A fault that passes by itself: the ledger database or the network not
    answering, the host clock not answering. Refusals, inconsistent data and
    every other fault are not (they stop the operation)."""
    if isinstance(error, DBAPIError):
        return isinstance(error, (OperationalError, InterfaceError)) or bool(
            error.connection_invalidated
        )
    return isinstance(error, (LedgerUnavailable, ps.ClockUnavailable, OSError, TimeoutError))


def fault_of(error: BaseException) -> dict[str, str]:
    return {"error": type(error).__name__, "detail": str(error)[:FAULT_DETAIL_CHARS]}


def _next_midnight(now: datetime) -> datetime:
    return datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)


def _read(path: Path) -> Any:
    with contextlib.suppress(OSError, ValueError):
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def _private_write(path: Path, value: Any) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, sort_keys=True) + "\n")


def credits_spent(root: Path, journal: list[dict[str, Any]], needed: int) -> int:
    """Every ended segment's reserved credits (from its result), the full window
    limit when a started segment has no result (an upper bound), nothing for a
    segment the ledger refused before it reserved."""
    spent = 0
    ended = {str(r.get("pilot")): r for r in journal if r.get("event") == "WINDOW_ENDED"}
    for row in journal:
        if row.get("event") != "WINDOW_STARTED":
            continue
        pilot = str(row.get("pilot"))
        result = _read(root / pilot / "result.json")
        if isinstance(result, dict) and isinstance(result.get("reserved_credits"), int):
            spent += int(result["reserved_credits"])
        elif (ended.get(pilot) or {}).get("kind") == "BUDGET":
            continue
        else:
            spent += needed
    return spent


def _study(pilot_dir: Path) -> dict[str, Any] | None:
    found = sorted((pilot_dir / "eval" / "studies").glob("stream-paper-*.json"))
    document = _read(found[-1]) if found else None
    return document if isinstance(document, dict) else None


def carry_from_pilot(pilot_dir: Path) -> list[dict[str, Any]]:
    """The open paper positions a finished segment hands on, per curve, in the
    plan's `carry` form; none when its evaluation is missing (never guessed)."""
    result = _read(pilot_dir / "result.json")
    study = _study(pilot_dir)
    if not isinstance(result, dict) or study is None:
        return []
    launches: dict[str, dict[str, Any]] = {}
    for item in (result.get("plan") or {}).get("carry") or []:
        launches[str(item["launch"]["mint"])] = dict(item["launch"])
    for follow in result.get("follows") or []:
        launch = follow.get("launch") or {}
        if isinstance(launch.get("mint"), str):
            launches.setdefault(
                str(launch["mint"]), {key: launch.get(key) for key in sp.HISTORY_KEYS}
            )
    carry: dict[str, dict[str, Any]] = {}
    for rule, book in sorted((study.get("hypotheses") or {}).items()):
        for position in book.get("positions") or []:
            closed = position.get("exit") or {}
            if not closed.get("carried"):
                continue
            mint = str(position.get("mint"))
            if mint not in launches:
                continue
            origin = position.get("origin") or {}
            item = carry.setdefault(mint, {"launch": launches[mint], "positions": []})
            item["positions"].append(
                {
                    "rule": rule,
                    "origin_run_id": str(origin.get("run_id")),
                    "origin_follow": int(origin.get("follow") or 0),
                    "decision_at": position["decision_at"],
                    "fill_at": position["fill_at"],
                    "lamports_in": int(position["lamports_in"]),
                    "tokens_minimum": int(position["tokens_minimum"]),
                    "tokens_expected": int(position["tokens_expected"]),
                    "entry_mid": str(position["entry_mid"]),
                    "invalidation": position.get("invalidation"),
                }
            )
    return sp.check_carry(list(carry.values())[: pf.MAX_CARRY])


def open_positions(carry: list[dict[str, Any]]) -> dict[str, Any]:
    by_rule: dict[str, int] = {}
    for item in carry:
        for position in item["positions"]:
            by_rule[position["rule"]] = by_rule.get(position["rule"], 0) + 1
    return {
        "curves": [str(item["launch"]["mint"]) for item in carry],
        "positions": sum(by_rule.values()),
        "by_rule": dict(sorted(by_rule.items())),
    }


@dataclass
class WatcherProcess:
    """The free discovery as its own process: started between segments, ended
    (and its exit awaited) before one."""

    directory: Path
    environ: dict[str, str]
    backend: Path = field(default_factory=lambda: Path(__file__).resolve().parents[3])
    process: Any = None

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.returncode is None

    async def start(self) -> None:
        if self.running:
            return
        log_path = self.directory / ew.DISCOVERY_DIR / "watch.log"
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as log:
            self.process = await ps._spawn(
                "src.solana.live.eventwatch",
                ["run", "--dir", str(self.directory)],
                cwd=self.backend,
                env=self.environ,
                stdout=log,
                stderr=log,
                own_session=True,
            )

    async def stop(self) -> None:
        if not self.running:
            self.process = None
            return
        with contextlib.suppress(ProcessLookupError):
            self.process.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(self.process.wait(), timeout=WATCHER_STOP_SECONDS)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()
        self.process = None


@dataclass
class EventController(ps.Controller):
    watcher: Any = None
    carry: list[dict[str, Any]] = field(default_factory=list)
    last_segment_at: datetime | None = None
    trigger: dict[str, Any] | None = None
    running_state: str = "SEGMENT_RUNNING"
    succession_checked: bool = False
    faults_in_row: int = 0
    recoveries: dict[str, int] = field(default_factory=dict)

    @property
    def carry_path(self) -> Path:
        return self.directory / CARRY_FILE

    def running_values(self) -> dict[str, Any]:
        return self.values()

    def values(self, **extra: Any) -> dict[str, Any]:
        provenance = (self.series_info or {}).get("provenance") or {}
        journal = ps.read_journal(self.journal_path)
        needed = int(provenance.get("window_credit_limit") or sp.MAX_RESERVED_CREDITS)
        return {
            "operation": "EVENT",
            "open_positions": open_positions(self.carry),
            "credits": {
                "spent_reserved": credits_spent(self.root, journal, needed),
                "ceiling": provenance.get("credit_ceiling"),
            },
            "discovery": ew.read_status(self.directory),
            "trigger": self.trigger,
            "supersedes": provenance.get("supersedes"),
            "segments_per_day": provenance.get("max_windows_per_day"),
            "next_window_at": None,
            **extra,
        }

    def save_carry(self) -> None:
        ps.write_status(self.carry_path, {"carry": self.carry, "at": self.now().isoformat()})

    def load_carry(self) -> None:
        found = _read(self.carry_path)
        self.carry = sp.check_carry(found["carry"]) if isinstance(found, dict) else []

    def take_over(self) -> None:
        """Once, on the first approved step: the open paper positions of the
        event-driven operation this one replaces become this one's carry, so a
        succession loses none (RH-PAPER-BUDGET-OPTIMIZATION-01). Its controller is
        not running (a start beside it is refused); its file is left as it was."""
        self.succession_checked = True
        provenance = (self.series_info or {}).get("provenance") or {}
        previous = str(provenance.get("supersedes") or "")
        if not ps.is_event_series(previous) or self.carry_path.exists():
            return
        found = _read(ps.series_dir(self.root, previous) / CARRY_FILE)
        # This operation has no carry of its own yet (no file): it takes the
        # previous one's whole, checked as every plan's carry is.
        self.carry = sp.check_carry(found["carry"]) if isinstance(found, dict) else []
        self.save_carry()
        self.journal("CARRY_TAKEN_OVER", supersedes=previous, carried=open_positions(self.carry))

    async def pause(self, seconds: float, state: str, reason: str, **extra: Any) -> None:
        deadline = self.now() + timedelta(seconds=max(0.0, seconds))
        while not self.stop_requested():
            now = self.now()
            self.status(state, reason, **self.values(**extra))
            if now >= deadline:
                return
            await self.sleep(min(POLL_SECONDS, (deadline - now).total_seconds()))

    def finish(self, state: str, reason: str, **values: Any) -> int:
        self.current = None
        self.journal("CONTROLLER_ENDED", state=state, reason=reason)
        self.status(state, reason, **self.values(**values))
        return ps.STOPPED_EXIT if state == "STOPPED" else ps.ERROR_EXIT

    async def run(self) -> int:
        self.started_at = self.now()
        ps._private_dir(self.directory)
        ps._private_dir(self.state_dir)
        self.load_carry()
        self.journal("CONTROLLER_STARTED", pid=os.getpid(), code_sha=self.code_sha, mode="EVENT")
        try:
            while True:
                try:
                    code = await self.step()
                except Exception as error:  # noqa: BLE001 - recovered or recorded as the cause
                    code = await self.recover(error)
                else:
                    if self.faults_in_row:
                        self.journal("RECOVERED", after=self.faults_in_row)
                        self.faults_in_row = 0
                if code is not None:
                    return code
        finally:
            if self.watcher is not None:
                await self.watcher.stop()

    async def recover(self, error: Exception) -> int | None:
        """A fault out of a step: waited out when temporary and between segments
        (bounded), else the operation ends as an ERROR naming it."""
        fault = fault_of(error)
        if self.current is not None or not transient(error):
            where = "SEGMENT" if self.current is not None else "CONTROLLER"
            return self.finish("ERROR", f"{where}_FAILED:{fault['error']}", failure=fault)
        day = self.now().date().isoformat()
        self.recoveries = {day: self.recoveries.get(day, 0) + 1}
        self.faults_in_row += 1
        if (
            self.faults_in_row > len(RECOVERY_BACKOFF_SECONDS)
            or self.recoveries[day] > RECOVERY_DAY_LIMIT
        ):
            return self.finish("ERROR", f"RECOVERY_EXHAUSTED:{fault['error']}", failure=fault)
        wait = RECOVERY_BACKOFF_SECONDS[self.faults_in_row - 1]
        recovery = {
            **fault,
            "attempt": self.faults_in_row,
            "max_attempts": len(RECOVERY_BACKOFF_SECONDS),
            "today": self.recoveries[day],
            "day_limit": RECOVERY_DAY_LIMIT,
            "retry_at": (self.now() + timedelta(seconds=wait)).isoformat(),
        }
        self.journal("RECOVERY", **recovery)
        await self.pause(wait, "RECOVERING", f"TRANSIENT:{fault['error']}", recovery=recovery)
        return None

    async def step(self) -> int | None:
        if self.stop_requested():
            return self.finish("STOPPED", "KILL_SWITCH")
        now = self.now()
        try:
            self.series_info = ps.check_series(
                await ps.series_record(self.budget, self.series_id),
                code_sha=self.code_sha,
                now=now,
            )
        except ps.SeriesRefused as refused:
            if refused.code in ("SERIES_REVOKED", "SERIES_EXPIRED"):
                return self.finish("STOPPED", refused.code)
            return self.finish("ERROR", refused.code)
        if not self.succession_checked:
            self.take_over()
        provenance = self.series_info["provenance"]
        needed = int(provenance["window_credit_limit"])
        windows = await self.budget.approvals_with_prefix(f"{self.series_id}_W")
        if len(windows) >= int(provenance["max_windows"]):
            return self.finish("STOPPED", "SERIES_COMPLETE")
        if any(w["state"] in (ApprovalState.ISSUED, ApprovalState.ACTIVE) for w in windows):
            return self.finish("ERROR", "WINDOW_LEFT_OPEN")
        journal = ps.read_journal(self.journal_path)
        if credits_spent(self.root, journal, needed) + needed > int(provenance["credit_ceiling"]):
            return self.finish("STOPPED", "CREDIT_CEILING_REACHED")
        self.last_budget = ps.headroom(await self.budget.status(), now)
        available = int(self.last_budget["available"])
        today = sum(1 for w in windows if cal._aware(w["issued_at"]).date() == now.date())
        if today >= int(provenance["max_windows_per_day"]):
            await self._discover()
            await self.pause(
                (_next_midnight(now) - now).total_seconds(), "DISCOVERY", "DAY_SEGMENTS_EXHAUSTED"
            )
            return None
        if self.carry:
            if available < needed:
                await self._discover()
                await self.pause(
                    ps.RECHECK_SECONDS, "WAITING_FOR_BUDGET", self.last_budget["binding"]
                )
                return None
            self.trigger = {"reason": "OPEN_POSITIONS", **open_positions(self.carry)}
            return await self.segment(windows, [], "OPEN_POSITIONS")
        await self._discover()
        if available < (1 + RESERVE_SEGMENTS) * needed:
            reason = (
                self.last_budget["binding"] if available < needed else "RESERVE_FOR_OPEN_POSITIONS"
            )
            await self.pause(ps.RECHECK_SECONDS, "WAITING_FOR_BUDGET", reason)
            return None
        if self.last_segment_at is not None:
            ready = self.last_segment_at + timedelta(seconds=pacing_gap(available, needed, now))
            if now < ready:
                await self.pause(
                    min(POLL_SECONDS, (ready - now).total_seconds()),
                    "DISCOVERY",
                    "BUDGET_PACING",
                    pacing_ready_at=ready.isoformat(),
                )
                return None
        found = ew.fresh_candidates(
            self.directory,
            now=now,
            max_age_seconds=CANDIDATE_MAX_AGE_SECONDS,
            min_real_lamports=CANDIDATE_MIN_REAL_LAMPORTS,
        )
        if len(found) < TRIGGER_MIN_CANDIDATES:
            await self.pause(POLL_SECONDS, "DISCOVERY", "NO_CANDIDATE", candidates_fresh=0)
            return None
        self.trigger = {
            "reason": "CANDIDATES",
            "count": len(found),
            "best": {
                "mint": found[0]["mint"],
                "provider_real_sol_lamports": found[0]["provider_real_sol_lamports"],
                "detected_at": found[0]["detected_at"],
            },
        }
        return await self.segment(windows, found[:CANDIDATES_PER_SEGMENT], "CANDIDATES")

    async def read_clock(self) -> ps.ClockReading | None:
        """The host clock, asked up to CLOCK_ATTEMPTS times: one lost answer
        (SERIES_01's first slot was skipped for one) does not drop a trigger."""
        error: ps.ClockUnavailable | None = None
        for attempt in range(CLOCK_ATTEMPTS):
            if attempt:
                await self.sleep(CLOCK_ATTEMPT_GAP_SECONDS)
            try:
                return await self.clock_reader()
            except ps.ClockUnavailable as failed:
                error = failed
        self.journal(
            "SEGMENT_SKIPPED",
            reason=f"CLOCK_SOURCE_UNAVAILABLE:{error}",
            attempts=CLOCK_ATTEMPTS,
        )
        return None

    async def _discover(self) -> None:
        if self.watcher is not None and not self.stop_requested():
            await self.watcher.start()

    async def segment(
        self, windows: list[dict[str, Any]], candidates: list[dict[str, Any]], reason: str
    ) -> int | None:
        # The host clock first: the time query is no provider consumer, so the
        # free discovery keeps running while it is asked and when it fails.
        reading = await self.read_clock()
        if reading is None:
            await self._discover()
            await self.pause(CLOCK_RETRY_SECONDS, "DISCOVERY", "CLOCK_SOURCE_UNAVAILABLE")
            return None
        if abs(reading.offset_seconds) >= ps.MAX_CLOCK_OFFSET_SECONDS:
            return self.finish("ERROR", "HOST_CLOCK_OFFSET", clock=asdict(reading))
        # The free connection ends before the segment opens its own.
        if self.watcher is not None:
            await self.watcher.stop()
        numbers = ps.pilot_numbers(self.root)
        pilot_number = (numbers[-1] if numbers else 0) + 1
        if pilot_number > ps.MAX_PILOT_NUMBER:
            return self.finish("ERROR", "PILOT_NUMBERS_EXHAUSTED")
        number = len(windows) + 1
        window_id = ps.window_id_for(self.series_id, number)
        inputs = ps._private_dir(self.directory / SEGMENT_INPUTS)
        candidates_path = inputs / f"W{number:03d}-candidates.json"
        carry_path = inputs / f"W{number:03d}-carry.json"
        _private_write(candidates_path, [{k: c[k] for k in sp.HISTORY_KEYS} for c in candidates])
        _private_write(carry_path, self.carry)
        request = ps.WindowRequest(
            series_id=self.series_id,
            window_id=window_id,
            number=number,
            pilot_dir=self.root / f"stream-paper-pilot-{pilot_number:02d}",
            state_dir=self.state_dir,
            history=tuple(ps.history_results(self.root)),
            code_sha=self.code_sha,
            clock=reading,
            slot=f"EVENT:{reason}",
            candidates=candidates_path,
            carry=carry_path,
        )
        now = self.now()
        self.current = {
            "window_id": window_id,
            "window": number,
            "pilot": request.pilot_dir.name,
            "trigger": self.trigger,
            "started_at": now.isoformat(),
        }
        self.journal(
            "WINDOW_STARTED",
            slot=request.slot,
            window_id=window_id,
            window=number,
            pilot=request.pilot_dir.name,
            trigger=self.trigger,
            carried=open_positions(self.carry),
        )
        self.last_segment_at = now
        self.status("SEGMENT_RUNNING", "SEGMENT_STARTING", **self.values())
        try:
            outcome = await self.executor(request, self.heartbeat)
        except Exception as error:  # noqa: BLE001 - recorded, never retried
            outcome = ps.WindowOutcome("ERROR", f"EXECUTOR:{type(error).__name__}")
        self.journal(
            "WINDOW_ENDED",
            window_id=window_id,
            window=number,
            pilot=request.pilot_dir.name,
            kind=outcome.kind,
            code=outcome.code,
            exit_code=outcome.exit_code,
        )
        self.windows_run += 1
        if outcome.kind == "COMPLETED":
            # Still in hand until its carry is saved: a fault before that is
            # never retried (a retry would go on without the positions).
            self.carry = carry_from_pilot(request.pilot_dir)
            self.save_carry()
            self.journal("CARRY", **open_positions(self.carry))
        self.current = None
        if outcome.kind == "STOPPED":
            record = await ps.series_record(self.budget, self.series_id)
            if record is not None and record["state"] == ApprovalState.REVOKED:
                return self.finish("STOPPED", "SERIES_REVOKED")
            return self.finish("STOPPED", outcome.code)
        if outcome.kind == "ERROR":
            return self.finish("ERROR", outcome.code)
        if self.carry:
            self.status("PAPER_POSITION_OPEN", "CARRY_PENDING", **self.values())
        return None


def ceiling_for(days: int, spent_before: int) -> int:
    """An operation's credit ceiling: the slot series' equivalent for its days,
    less what the operation it supersedes already reserved (never above)."""
    return max(0, days * ps.EVENT_DAY_CREDIT_EQUIVALENT - max(0, spent_before))


__all__ = [
    "CANDIDATE_MAX_AGE_SECONDS",
    "EventController",
    "WatcherProcess",
    "carry_from_pilot",
    "ceiling_for",
    "credits_spent",
    "open_positions",
    "pacing_gap",
    "trigger_document",
]
