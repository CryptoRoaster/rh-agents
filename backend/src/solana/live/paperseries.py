"""Continuous paper operation: a series of stream paper pilots (RH-CONTINUOUS-PAPER-TRADING-01).

The operator approves a *series* once instead of every pilot: a time-bounded,
revocable record in the existing provider-budget ledger (scope
`STREAM_PAPER_SERIES`). A small controller then runs the existing stream
paper runner (`stream_pilot`: plan, issue, activate, run), the existing
watchdog and the existing offline evaluation (`stream_pilot replay`,
`offline.streampaper`) once per observation window, on its own.

Series record (issued by the operator, never by the controller):

- bound to one code commit and to the runner's unchanged limits, paper terms
  and rules: a series cannot outlive a strategy change;
- in force while ISSUED, its start has passed and its end has not; revoked by
  `revoke` (ledger state REVOKED), which no later code reverses;
- it reserves nothing itself: no provider method, zero credit and request
  caps; the windows reserve.

Windows: each is its own one-time approval `<series>_W<NNN>` with the per-run
caps of a single pilot (1800 s, 321 reserved credits, 12 HTTP reads, 10 MB,
10 000 messages, one curve). The number is the count of the series' window
approvals so far plus one, so an id is never issued twice and a consumed,
locked or abandoned window is never reused. At most `MAX_WINDOWS_PER_DAY`
per UTC day and `max_windows` in all; one at a time. The day, month,
consumer (MONITORING) and billing caps of the ledger stay exactly as they are:
before a window the controller reads them and waits (WAITING_FOR_BUDGET)
instead of starting a run that would be refused.

Schedule: three UTC slots a day (`SLOTS_UTC`), each usable once and only
within `SLOT_GRACE_SECONDS` of its start.

Stops: the runner's STOP file (`stream_pilot stop`, here the series' own state
directory, which is every window's state directory) stops the running window
and the controller; a revoked or expired series, or the last window, stops it
(STOPPED). Anything unexpected — a refused run that is not a budget refusal, a
run stopped by its own gate or the watchdog, a replay that differs, an
evaluation that refuses, a host clock off by a second or more — ends the
controller with ERROR. It never restarts by itself; `start` after an ERROR
needs `--acknowledge-error`.

Nothing here signs, holds a wallet or sends an order: paper only,
`trade_release` NOT_GRANTED.
"""

import argparse
import asyncio
import contextlib
import fcntl
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from src.solana.live import calibration as cal
from src.solana.live import stream_pilot as sp
from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    ApprovalSpec,
    ApprovalState,
    BudgetRefused,
    Consumer,
    SharedBudget,
)

ORDER: Final = "RH-CONTINUOUS-PAPER-TRADING-01"
SERIES_PATTERN: Final = re.compile(r"RH_SOLANA_STREAM_PAPER_SERIES_[0-9]{2}")
WINDOW_PATTERN: Final = re.compile(r"(RH_SOLANA_STREAM_PAPER_SERIES_[0-9]{2})_W([0-9]{3})")
# Opened in code by the commit the operator approves; issued (in force) and
# revoked only in the ledger.
OPEN_SERIES: Final[frozenset[str]] = frozenset(
    {
        "RH_SOLANA_STREAM_PAPER_SERIES_01",
        "RH_SOLANA_STREAM_PAPER_SERIES_02",
        "RH_SOLANA_STREAM_PAPER_SERIES_03",
        # RH-PAPER-OPERATION-RECOVERY-01: an approval binds its code, so the
        # recovered controller runs as SERIES_03's successor.
        "RH_SOLANA_STREAM_PAPER_SERIES_04",
    }
)
# RH-EVENT-DRIVEN-PAPER-TRADING-01: these series run event-driven segments
# (`paperevent`), no fixed slots; every other open series runs the slots.
EVENT_SERIES: Final[frozenset[str]] = frozenset(
    {
        "RH_SOLANA_STREAM_PAPER_SERIES_02",
        "RH_SOLANA_STREAM_PAPER_SERIES_03",
        "RH_SOLANA_STREAM_PAPER_SERIES_04",
    }
)
EVENT_ORDER: Final = "RH-EVENT-DRIVEN-PAPER-TRADING-01"
# At most this many segments start in one UTC day, as the operation's approval
# states it (`max_windows_per_day`): 8 unless the approval names another number
# (RH-PAPER-BUDGET-OPTIMIZATION-01), never above 48: one 1800 s segment per half
# hour fills a day. The ledger's day shares still bind first.
EVENT_DEFAULT_SEGMENTS_PER_DAY: Final = 8
EVENT_MAX_SEGMENTS_PER_DAY: Final = 48
# The slot series' daily equivalent (three windows), the bound the first
# event operation was approved under; kept for that operation's ceiling.
EVENT_DAY_CREDIT_EQUIVALENT: Final = 3 * 321
SERIES_SCOPE: Final = "STREAM_PAPER_SERIES"
# Not a provider method: the series record can never carry a reservation.
SERIES_METHOD: Final = "paper-series-authorization"
MAX_SERIES_DAYS: Final = 7
MAX_WINDOWS_PER_DAY: Final = 3
MAX_WINDOWS: Final = MAX_SERIES_DAYS * MAX_WINDOWS_PER_DAY
SLOTS_UTC: Final[tuple[tuple[int, int], ...]] = ((5, 0), (13, 0), (21, 0))
SLOT_GRACE_SECONDS: Final = 3_600
WINDOW_VALID_SECONDS: Final = sp.MAX_WINDOW_SECONDS
CONSUMER: Final = Consumer.MONITORING
HEARTBEAT_SECONDS: Final = 30.0
# A waiting controller re-reads the ledger (revocation, expiry) this often.
RECHECK_SECONDS: Final = 300.0
SERIES_DIR: Final = "paper-series"
STATUS_FILE: Final = "status.json"
JOURNAL_FILE: Final = "windows.jsonl"
LOCK_FILE: Final = "controller.lock"
OPERATOR: Final = "paper-series"
SNTP_HOST: Final = "time.apple.com"
MAX_CLOCK_OFFSET_SECONDS: Final = 1.0
# Pilot directories are numbered stream-paper-pilot-NN, from 100 on with three
# digits: a 48-segment day uses about half a hundred numbers.
MAX_PILOT_NUMBER: Final = 999
STATES: Final = (
    "RUNNING",
    "WAITING_FOR_BUDGET",
    "WAITING_FOR_NEXT_WINDOW",
    "STOPPED",
    "ERROR",
)
# The event-driven operation's controller states (`paperevent`); the dashboard
# tells SCANNING from FOLLOWING by the running segment's own live state.
EVENT_STATES: Final = (
    "DISCOVERY",
    "SEGMENT_RUNNING",
    "PAPER_POSITION_OPEN",
    "WAITING_FOR_BUDGET",
    # A temporary fault outside a segment, retried a bounded number of times
    # (RH-PAPER-OPERATION-RECOVERY-01).
    "RECOVERING",
    "STOPPED",
    "ERROR",
)
STOPPED_EXIT: Final = 0
ERROR_EXIT: Final = 1
REFUSED_EXIT: Final = 2


class SeriesRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ClockUnavailable(RuntimeError):
    """No answer from the time source: the slot is skipped, nothing is sent."""


# -- the series record ---------------------------------------------------------------


def _json(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _doc(value: Mapping[str, Any]) -> dict[str, Any]:
    return dict(_json(value))


def is_event_series(series_id: str) -> bool:
    return series_id in EVENT_SERIES


def event_terms(
    code_sha: str,
    *,
    days: int,
    credit_ceiling: int,
    supersedes: str,
    segments_per_day: int = EVENT_DEFAULT_SEGMENTS_PER_DAY,
) -> dict[str, Any]:
    """What an event-driven operation binds: the code, the runner's unchanged rules,
    limits and paper terms, its time, its segments per day and its credit ceiling
    (RH-EVENT-DRIVEN-PAPER-TRADING-01, RH-PAPER-BUDGET-OPTIMIZATION-01).

    The ceiling is at most what its days and segments could reserve: every
    segment's unchanged 321 credits."""
    from src.solana.live import paperevent as pe

    if not 1 <= days <= MAX_SERIES_DAYS:
        raise SeriesRefused("SERIES_DAYS_OUT_OF_RANGE")
    if not 1 <= segments_per_day <= EVENT_MAX_SEGMENTS_PER_DAY:
        raise SeriesRefused("SERIES_SEGMENTS_PER_DAY_OUT_OF_RANGE")
    if not 0 < credit_ceiling <= days * segments_per_day * sp.MAX_RESERVED_CREDITS:
        raise SeriesRefused("SERIES_CREDIT_CEILING_OUT_OF_RANGE")
    if not SERIES_PATTERN.fullmatch(supersedes):
        raise SeriesRefused("SERIES_SUPERSEDES_INVALID")
    return _doc(
        {
            "kind": SERIES_SCOPE,
            "mode": "EVENT",
            "order": EVENT_ORDER,
            "code_sha": code_sha,
            "pilot_order": sp.ORDER,
            "rules": sp.RULES,
            "consumer": CONSUMER.value,
            "limits": sp.limits_document(),
            "paper": dict(sp.PAPER_TERMS),
            "days": days,
            "supersedes": supersedes,
            "credit_ceiling": credit_ceiling,
            "max_windows": days * segments_per_day,
            "max_windows_per_day": segments_per_day,
            "window_seconds": sp.RUN_SECONDS,
            "window_credit_limit": sp.MAX_RESERVED_CREDITS,
            "trigger": pe.trigger_document(),
            "trade_release": "NOT_GRANTED",
        }
    )


def terms_of(info: Mapping[str, Any], code_sha: str) -> dict[str, Any]:
    """The terms a ledger series record must carry for this code (by its mode)."""
    provenance = info.get("provenance") or {}
    days = provenance.get("days")
    if not isinstance(days, int):
        raise SeriesRefused("SERIES_BINDING_MISMATCH")
    if is_event_series(str(info["approval_id"])):
        ceiling, supersedes = provenance.get("credit_ceiling"), provenance.get("supersedes")
        per_day = provenance.get("max_windows_per_day")
        if (
            not isinstance(ceiling, int)
            or not isinstance(per_day, int)
            or not isinstance(supersedes, str)
        ):
            raise SeriesRefused("SERIES_BINDING_MISMATCH")
        return event_terms(
            code_sha,
            days=days,
            credit_ceiling=ceiling,
            supersedes=supersedes,
            segments_per_day=per_day,
        )
    return series_terms(code_sha, days=days)


def series_terms(code_sha: str, *, days: int) -> dict[str, Any]:
    """What a series binds: the code, the runner's unchanged rules and limits, the caps."""
    if not 1 <= days <= MAX_SERIES_DAYS:
        raise SeriesRefused("SERIES_DAYS_OUT_OF_RANGE")
    return _doc(
        {
            "kind": SERIES_SCOPE,
            "order": ORDER,
            "code_sha": code_sha,
            "pilot_order": sp.ORDER,
            "rules": sp.RULES,
            "consumer": CONSUMER.value,
            "limits": sp.limits_document(),
            "paper": dict(sp.PAPER_TERMS),
            "days": days,
            "max_windows": days * MAX_WINDOWS_PER_DAY,
            "max_windows_per_day": MAX_WINDOWS_PER_DAY,
            "window_seconds": sp.RUN_SECONDS,
            "window_credit_limit": sp.MAX_RESERVED_CREDITS,
            "slots_utc": [f"{h:02d}:{m:02d}" for h, m in SLOTS_UTC],
            "slot_grace_seconds": SLOT_GRACE_SECONDS,
            "trade_release": "NOT_GRANTED",
        }
    )


def series_spec(
    series_id: str,
    *,
    code_sha: str,
    starts_at: datetime,
    days: int,
    issued_by: str,
    credit_ceiling: int | None = None,
    supersedes: str | None = None,
    segments_per_day: int = EVENT_DEFAULT_SEGMENTS_PER_DAY,
) -> ApprovalSpec:
    if not SERIES_PATTERN.fullmatch(series_id):
        raise SeriesRefused("SERIES_ID_INVALID")
    if series_id not in OPEN_SERIES:
        raise SeriesRefused("SERIES_NOT_OPEN_IN_CODE")
    if supersedes == series_id:
        raise SeriesRefused("SERIES_SUPERSEDES_INVALID")
    if not re.fullmatch(r"[0-9a-f]{40}", code_sha):
        raise SeriesRefused("CODE_SHA_INVALID")
    return ApprovalSpec(
        approval_id=series_id,
        scope=SERIES_SCOPE,
        provider=HELIUS_FREE,
        methods=(SERIES_METHOD,),
        max_duration_seconds=WINDOW_VALID_SECONDS,
        wallet_limit=0,
        request_limit=0,
        credit_limit=0,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(days=days),
        issued_by=issued_by,
        provenance=series_terms(code_sha, days=days)
        if not is_event_series(series_id)
        else event_terms(
            code_sha,
            days=days,
            credit_ceiling=int(credit_ceiling or 0),
            supersedes=str(supersedes or ""),
            segments_per_day=segments_per_day,
        ),
    )


def check_succession(old: Mapping[str, Any], spec: ApprovalSpec) -> None:
    """An operation that replaces an event-driven one never outlasts it
    (RH-PAPER-BUDGET-OPTIMIZATION-01: no extension past the approved end)."""
    if not is_event_series(str(old["approval_id"])):
        return
    if cal._aware(spec.ends_at) > cal._aware(old["ends_at"]):
        raise SeriesRefused("SERIES_OUTLASTS_SUPERSEDED")


def check_series(info: Mapping[str, Any] | None, *, code_sha: str, now: datetime) -> dict[str, Any]:
    """The ledger's series record is in force and bound to exactly this code."""
    if info is None:
        raise SeriesRefused("SERIES_UNKNOWN")
    if info["approval_id"] not in OPEN_SERIES:
        raise SeriesRefused("SERIES_NOT_OPEN_IN_CODE")
    if info["scope"] != SERIES_SCOPE:
        raise SeriesRefused("SERIES_SCOPE")
    state = str(info["state"])
    if state == ApprovalState.REVOKED:
        raise SeriesRefused("SERIES_REVOKED")
    if state != ApprovalState.ISSUED:
        raise SeriesRefused(f"SERIES_{state}")
    if info["credit_limit"] != 0 or info["request_limit"] != 0 or info["wallet_limit"] != 0:
        raise SeriesRefused("SERIES_CAPS")
    if list(info["methods"]) != [SERIES_METHOD]:
        raise SeriesRefused("SERIES_METHODS")
    provenance = info.get("provenance") or {}
    if provenance != terms_of(info, code_sha):
        raise SeriesRefused("SERIES_BINDING_MISMATCH")
    if now < cal._aware(info["starts_at"]):
        raise SeriesRefused("SERIES_NOT_STARTED")
    if now >= cal._aware(info["ends_at"]):
        raise SeriesRefused("SERIES_EXPIRED")
    return dict(info)


def series_of(window_id: str) -> tuple[str, int]:
    match = WINDOW_PATTERN.fullmatch(window_id)
    if match is None:
        raise SeriesRefused("WINDOW_ID_INVALID")
    return match.group(1), int(match.group(2))


def window_id_for(series_id: str, number: int) -> str:
    return f"{series_id}_W{number:03d}"


async def series_record(budget: SharedBudget, series_id: str) -> dict[str, Any] | None:
    return await cal.approval_record(budget, series_id)


async def series_in_force(
    budget: SharedBudget, window_id: str, *, code_sha: str, now: datetime
) -> dict[str, Any]:
    """Before a window's activation and run: its series is still in force."""
    series_id, _ = series_of(window_id)
    return check_series(await series_record(budget, series_id), code_sha=code_sha, now=now)


async def authorize_window(
    budget: SharedBudget, window_id: str, *, code_sha: str, now: datetime
) -> dict[str, Any]:
    """Whether the series may issue exactly this window now (else SeriesRefused).

    The next number only (never a gap, never a reuse), within the series' total
    and per-day caps, and none of its windows still ISSUED or ACTIVE."""
    series_id, number = series_of(window_id)
    info = check_series(await series_record(budget, series_id), code_sha=code_sha, now=now)
    windows = await budget.approvals_with_prefix(f"{series_id}_W")
    if any(w["state"] in (ApprovalState.ISSUED, ApprovalState.ACTIVE) for w in windows):
        raise SeriesRefused("WINDOW_IN_PROGRESS")
    if number != len(windows) + 1:
        raise SeriesRefused("WINDOW_NOT_NEXT")
    if number > int(info["provenance"]["max_windows"]):
        raise SeriesRefused("SERIES_WINDOWS_EXHAUSTED")
    today = now.date()
    if sum(1 for w in windows if cal._aware(w["issued_at"]).date() == today) >= int(
        info["provenance"]["max_windows_per_day"]
    ):
        raise SeriesRefused("SERIES_DAY_WINDOWS_EXHAUSTED")
    return {"series_id": series_id, "window": number, "series": info}


# -- schedule and budget ------------------------------------------------------------


def slot_key(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%MZ")


def slots_of(day: date) -> list[datetime]:
    return [datetime(day.year, day.month, day.day, h, m, tzinfo=UTC) for h, m in SLOTS_UTC]


def due_slot(now: datetime, used: set[str]) -> datetime | None:
    """The slot open now (started, within its grace, not used yet), if any."""
    for day in (now.date() - timedelta(days=1), now.date()):
        for slot in slots_of(day):
            if slot <= now < slot + timedelta(seconds=SLOT_GRACE_SECONDS):
                if slot_key(slot) not in used:
                    return slot
    return None


def next_slot(after: datetime, used: set[str], *, until: datetime) -> datetime | None:
    """The first unused slot starting after `after` and before `until`."""
    day = after.date()
    while True:
        for slot in slots_of(day):
            if slot >= until:
                return None
            if slot > after and slot_key(slot) not in used:
                return slot
        day += timedelta(days=1)


def _next_midnight(now: datetime) -> datetime:
    tomorrow = now.date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=UTC)


def _next_month(now: datetime) -> datetime:
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, tzinfo=UTC)


def headroom(status: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """Credits a window may still reserve now under the ledger's own caps (unchanged).

    The smallest of the day, month, running billing period and MONITORING
    day shares; a cap the ledger does not show yet counts as unused. No
    running billing period: nothing is available (fail closed)."""
    plan = status["plan"]
    day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    used: dict[tuple[str, str], int] = {
        (str(c["kind"]), str(c["key"])): int(c["reserved_used"]) for c in status["counters"]
    }
    running = [p for p in status["billing_periods"] if p.get("running")]
    share = plan["consumer_day_limits"].get(CONSUMER.value)
    caps: list[dict[str, Any]] = [
        {
            "kind": "DAY",
            "limit": int(plan["day_reserved_limit"]),
            "used": used.get(("DAY", day), 0),
            "reset_at": _next_midnight(now),
        },
        {
            "kind": "CONSUMER_DAY",
            "limit": 0 if share is None else int(share),
            "used": used.get(("CONSUMER_DAY", f"{day}:{CONSUMER.value}"), 0),
            "reset_at": _next_midnight(now),
        },
        {
            "kind": "MONTH",
            "limit": int(plan["month_reserved_limit"]),
            "used": used.get(("MONTH", month), 0),
            "reset_at": _next_month(now),
        },
    ]
    if len(running) == 1:
        period = running[0]
        caps.append(
            {
                "kind": "BILLING",
                "limit": int(period["reserved_limit"]),
                "used": used.get(("BILLING", str(period["period_id"])), 0),
                "reset_at": None,  # the next period is registered by an operator
            }
        )
    else:
        caps.append({"kind": "BILLING", "limit": 0, "used": 0, "reset_at": None})
    for cap in caps:
        cap["available"] = max(0, cap["limit"] - cap["used"])
    binding = min(caps, key=lambda cap: cap["available"])
    needed = sp.MAX_RESERVED_CREDITS
    short = [cap for cap in caps if cap["available"] < needed]
    resets = [cap["reset_at"] for cap in short]
    reset_at = None if not short or any(r is None for r in resets) else max(resets)
    return _doc(
        {
            "available": binding["available"],
            "needed": needed,
            "enough": not short,
            "binding": binding["kind"],
            "caps": caps,
            "reset_at": reset_at,
            "open_reservations": int(status.get("open_reservations", 0)),
        }
    )


# -- the clock --------------------------------------------------------------------


def sntp_offset_of(output: str) -> float:
    """The offset the system `sntp` prints first (`+0.002324 +/- 0.009318 host ip`)."""
    first = output.strip().split()
    try:
        return float(first[0])
    except (IndexError, ValueError):
        raise ClockUnavailable("NO_VALID_ANSWER") from None


@dataclass(frozen=True)
class ClockReading:
    offset_seconds: float
    source: str
    read_at: datetime


# -- the journal and the status -------------------------------------------------------


def series_dir(root: Path, series_id: str) -> Path:
    return root / SERIES_DIR / series_id


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SeriesRefused("SERIES_DIR_NOT_PRIVATE")
    return path


def read_journal(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def append_journal(path: Path, row: Mapping[str, Any]) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(_json(row), sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def write_status(path: Path, document: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(_json(document), handle, indent=1, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def used_slots(journal: Sequence[Mapping[str, Any]]) -> set[str]:
    return {str(row["slot"]) for row in journal if row.get("slot")}


def unfinished_window(journal: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    started: dict[str, Mapping[str, Any]] = {}
    for row in journal:
        if row.get("event") == "WINDOW_STARTED":
            started[str(row["window_id"])] = row
        elif row.get("event") == "WINDOW_ENDED":
            started.pop(str(row["window_id"]), None)
    return dict(next(iter(started.values()))) if started else None


PILOT_DIR: Final = re.compile(r"^stream-paper-pilot-(\d{2,3})$")


def pilot_numbers(root: Path) -> list[int]:
    if not root.is_dir():
        return []
    return sorted(
        int(match.group(1))
        for item in root.iterdir()
        if (match := PILOT_DIR.match(item.name)) and item.is_dir()
    )


def history_results(root: Path, *, count: int = 2) -> list[Path]:
    """The newest recorded results (as the single pilots used their two predecessors')."""
    found = [
        root / f"stream-paper-pilot-{n:02d}" / "result.json" for n in reversed(pilot_numbers(root))
    ]
    return [path for path in found if path.is_file()][:count]


# -- one window -----------------------------------------------------------------------


@dataclass(frozen=True)
class WindowRequest:
    series_id: str
    window_id: str
    number: int
    pilot_dir: Path
    state_dir: Path
    history: tuple[Path, ...]
    code_sha: str
    clock: ClockReading
    slot: str
    # Event-driven segments: the free discovery's ranked candidates and the
    # open paper positions to watch (files the plan reads), else None.
    candidates: Path | None = None
    carry: Path | None = None


@dataclass(frozen=True)
class WindowOutcome:
    kind: str  # COMPLETED, BUDGET, STOPPED, ERROR
    code: str
    exit_code: int | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)


Executor = Callable[[WindowRequest, Callable[[], Awaitable[bool]]], Awaitable[WindowOutcome]]

BUDGET_CODES: Final = frozenset({"BILLING_PERIOD_UNREGISTERED"})
OUT_NAMES: Final[Mapping[str, str]] = {
    "confirm-clock": "confirm-clock.json",
    "issue": "issue.json",
    "activate": "activate.json",
    "replay": "replay.json",
    "lock": "lock.json",
}


def is_budget_refusal(code: str) -> bool:
    return code.endswith("_EXHAUSTED") or code in BUDGET_CODES


def refusal_code(stderr: str) -> str:
    for line in reversed(stderr.splitlines()):
        if line.startswith("REFUSED: "):
            return line.removeprefix("REFUSED: ").strip().split(":", 1)[0] or "REFUSED"
    return "NO_REFUSAL_CODE"


# The only commands the controller starts: the runner's own modules, with this
# interpreter, and the system SNTP client (as the single pilots' launch scripts).
RUNNER_MODULES: Final = frozenset(
    {
        "src.solana.live.eventwatch",
        "src.solana.live.stream_pilot",
        "src.solana.live.watchdog",
        "src.solana.providerbudget.cli",
        "src.offline.streampaper",
    }
)
SNTP_BINARY: Final = "/usr/bin/sntp"
SNTP_TIMEOUT_SECONDS: Final = 10.0


async def _spawn(
    module: str,
    args: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdout: Any,
    stderr: Any,
    own_session: bool = False,
) -> asyncio.subprocess.Process:
    if module not in RUNNER_MODULES:
        raise SeriesRefused("COMMAND_NOT_ALLOWED")
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        module,
        *args,
        cwd=cwd,
        env=dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        start_new_session=own_session,
    )


async def read_sntp(host: str = SNTP_HOST) -> ClockReading:
    """One reading of the system SNTP client; no answer: ClockUnavailable."""
    try:
        process = await asyncio.create_subprocess_exec(
            SNTP_BINARY,
            host,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(process.communicate(), timeout=SNTP_TIMEOUT_SECONDS)
    except (OSError, TimeoutError):
        raise ClockUnavailable("SNTP_UNAVAILABLE") from None
    if process.returncode != 0:
        raise ClockUnavailable("SNTP_FAILED")
    return ClockReading(
        offset_seconds=sntp_offset_of(out.decode("utf-8", errors="replace")),
        source=f"sntp {host} (paper-series)",
        read_at=datetime.now(UTC),
    )


class SubprocessExecutor:
    """The existing commands, in the order the single pilots' launch scripts ran them."""

    def __init__(self, environ: Mapping[str, str], *, backend: Path | None = None) -> None:
        self.environ = dict(environ)
        self.backend = backend or Path(__file__).resolve().parents[3]

    def _env(self, request: WindowRequest) -> dict[str, str]:
        return {
            **self.environ,
            "SOLANA_LIVE_CODE_SHA": request.code_sha,
            sp.STATE_DIR_ENV: str(request.state_dir),
            sp.LIVE_CONFIRM_ENV: request.window_id,
        }

    async def _step(
        self, request: WindowRequest, name: str, module: str, *args: str
    ) -> tuple[int, str]:
        """One existing command; its answer kept under the single pilots' file names."""
        run = request.pilot_dir
        target = run / OUT_NAMES.get(name, f"{name}.out")
        with target.open("wb") as out, (run / f"{name}.err").open("wb") as err:
            process = await _spawn(
                module, args, cwd=self.backend, env=self._env(request), stdout=out, stderr=err
            )
            code = await process.wait()
        return code, (run / f"{name}.err").read_text(encoding="utf-8", errors="replace")

    async def _lock(self, request: WindowRequest, reason: str) -> None:
        await self._step(
            request,
            "lock",
            "src.solana.live.stream_pilot",
            "lock",
            "--approval-id",
            request.window_id,
            "--reason",
            reason[:40],
        )

    def _stated(self, request: WindowRequest) -> str:
        now = datetime.now(UTC) + timedelta(seconds=request.clock.offset_seconds)
        return now.isoformat()

    async def __call__(
        self, request: WindowRequest, heartbeat: Callable[[], Awaitable[bool]]
    ) -> WindowOutcome:
        run = request.pilot_dir
        run.mkdir(mode=0o700)
        (run / "sntp.json").write_text(
            json.dumps(_json(asdict(request.clock)), sort_keys=True) + "\n", encoding="utf-8"
        )
        sp_module = "src.solana.live.stream_pilot"
        code, err = await self._step(
            request,
            "confirm-clock",
            "src.solana.providerbudget.cli",
            "confirm-clock",
            "--stated-utc",
            self._stated(request),
            "--operator",
            OPERATOR,
        )
        if code != 0 and "CLOCK_CONFIRMATION_NOT_NEEDED" not in err:
            return WindowOutcome("ERROR", f"CONFIRM_CLOCK:{refusal_code(err)}", code)
        history: list[str] = []
        for path in request.history:
            history += ["--history-result", str(path)]
        if request.candidates is not None:
            history += ["--candidates", str(request.candidates)]
        if request.carry is not None:
            history += ["--carry", str(request.carry)]
        code, err = await self._step(
            request, "plan", sp_module, "plan", "--out", str(run / "plan.json"), *history
        )
        if code != 0:
            return WindowOutcome("ERROR", f"PLAN:{refusal_code(err)}", code)
        now = datetime.now(UTC)
        code, err = await self._step(
            request,
            "issue",
            sp_module,
            "issue",
            "--plan",
            str(run / "plan.json"),
            "--approval-id",
            request.window_id,
            "--starts-at",
            now.isoformat(),
            "--ends-at",
            (now + timedelta(seconds=WINDOW_VALID_SECONDS)).isoformat(),
            "--issued-by",
            f"series:{request.series_id}",
        )
        if code != 0:
            # Not issued: nothing to lock, the number stays free.
            return WindowOutcome("ERROR", f"ISSUE:{refusal_code(err)}", code)
        code, err = await self._step(
            request,
            "activate",
            sp_module,
            "activate",
            "--plan",
            str(run / "plan.json"),
            "--approval-id",
            request.window_id,
            "--confirm-approval-id",
            request.window_id,
            "--operator",
            OPERATOR,
        )
        if code != 0:
            await self._lock(request, "activation-refused")
            return WindowOutcome("ERROR", f"ACTIVATE:{refusal_code(err)}", code)
        outcome = await self._run(request, heartbeat)
        if outcome.kind != "COMPLETED":
            await self._lock(request, f"window-{outcome.kind.lower()}")
            return outcome
        code, _ = await self._step(
            request, "replay", sp_module, "replay", "--result", str(run / "result.json")
        )
        if code != 0:
            return WindowOutcome("ERROR", "REPLAY_NOT_EQUIVALENT", code)
        code, err = await self._step(
            request,
            "eval",
            "src.offline.streampaper",
            "--result",
            str(run / "result.json"),
            "--out",
            str(run / "eval"),
        )
        if code != 0:
            return WindowOutcome("ERROR", f"EVALUATION:{refusal_code(err)}", code)
        return outcome

    async def _run(
        self, request: WindowRequest, heartbeat: Callable[[], Awaitable[bool]]
    ) -> WindowOutcome:
        run = request.pilot_dir
        out = (run / "run.out").open("wb")
        err = (run / "run.err").open("wb")
        try:
            # Its own session: the run and its watchdog outlive a controller that dies.
            process = await _spawn(
                "src.solana.live.stream_pilot",
                [
                    "run",
                    "--plan",
                    str(run / "plan.json"),
                    "--approval-id",
                    request.window_id,
                    "--confirm-live-provider-calls",
                    request.window_id,
                    "--identity-file",
                    str(run / "identity.json"),
                    "--out",
                    str(run / "result.json"),
                    "--stated-utc",
                    self._stated(request),
                    "--clock-source",
                    request.clock.source,
                    "--operator",
                    OPERATOR,
                ],
                cwd=self.backend,
                env=self._env(request),
                stdout=out,
                stderr=err,
                own_session=True,
            )
        finally:
            out.close()
            err.close()
        watchdog = False
        while True:
            try:
                code = await asyncio.wait_for(process.wait(), timeout=5.0)
                break
            except TimeoutError:
                pass
            if not watchdog and (run / "identity.json").is_file():
                watchdog = True
                log = (run / "watchdog.out").open("wb")
                try:
                    await _spawn(
                        "src.solana.live.watchdog",
                        ["--identity-file", str(run / "identity.json")],
                        cwd=self.backend,
                        env=self._env(request),
                        stdout=log,
                        stderr=log,
                        own_session=True,
                    )
                finally:
                    log.close()
            if not await heartbeat():
                (request.state_dir / sp.STOP_FILE).touch()
        (run / "exit-code").write_text(f"{code}\n", encoding="utf-8")
        stderr = (run / "run.err").read_text(encoding="utf-8", errors="replace")
        stopped = (request.state_dir / sp.STOP_FILE).exists()
        if code == 0:
            return WindowOutcome("COMPLETED", "RUN_COMPLETED", code)
        if code == sp.REFUSED:
            reason = refusal_code(stderr)
            if reason == "STOP_FILE_PRESENT" or stopped:
                return WindowOutcome("STOPPED", "KILL_SWITCH", code)
            if is_budget_refusal(reason):
                return WindowOutcome("BUDGET", reason, code)
            return WindowOutcome("ERROR", f"RUN_REFUSED:{reason}", code)
        if stopped:
            return WindowOutcome("STOPPED", "KILL_SWITCH", code)
        return WindowOutcome("ERROR", f"RUN_EXIT_{code}", code)


# -- the controller -------------------------------------------------------------------


@dataclass
class Controller:
    budget: SharedBudget
    series_id: str
    root: Path
    code_sha: str
    executor: Executor
    clock_reader: Callable[[], Awaitable[ClockReading]]
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    started_at: datetime | None = None
    windows_run: int = 0
    current: dict[str, Any] | None = None
    last_budget: dict[str, Any] | None = None
    series_info: dict[str, Any] | None = None
    running_state: str = "RUNNING"

    def running_values(self) -> dict[str, Any]:
        return {}

    @property
    def directory(self) -> Path:
        return series_dir(self.root, self.series_id)

    @property
    def state_dir(self) -> Path:
        return self.directory / "state"

    @property
    def journal_path(self) -> Path:
        return self.directory / JOURNAL_FILE

    def stop_requested(self) -> bool:
        return (self.state_dir / sp.STOP_FILE).exists()

    def journal(self, event: str, **values: Any) -> None:
        append_journal(self.journal_path, {"event": event, "at": self.now().isoformat(), **values})

    def status(self, state: str, reason: str, **values: Any) -> None:
        if state not in (*STATES, *EVENT_STATES):
            raise ValueError(state)
        series = self.series_info or {}
        provenance = series.get("provenance") or {}
        journal = read_journal(self.journal_path)
        ended = [row for row in journal if row.get("event") == "WINDOW_ENDED"]
        write_status(
            self.directory / STATUS_FILE,
            {
                "view": "paper-series-status-v1",
                "series_id": self.series_id,
                "state": state,
                "reason": reason,
                "updated_at": self.now().isoformat(),
                "heartbeat_seconds": HEARTBEAT_SECONDS,
                "pid": os.getpid(),
                "code_sha": self.code_sha,
                "controller_started_at": None
                if self.started_at is None
                else self.started_at.isoformat(),
                "series": {
                    "starts_at": series.get("starts_at"),
                    "ends_at": series.get("ends_at"),
                    "state": series.get("state"),
                    "max_windows": provenance.get("max_windows"),
                    "max_windows_per_day": provenance.get("max_windows_per_day"),
                    "slots_utc": provenance.get("slots_utc"),
                    "window_seconds": provenance.get("window_seconds"),
                    "window_credit_limit": provenance.get("window_credit_limit"),
                },
                "windows": {
                    "ended": len(ended),
                    "completed": sum(1 for row in ended if row.get("kind") == "COMPLETED"),
                },
                "current": self.current,
                "budget": self.last_budget,
                "next_window_at": values.pop("next_window_at", None),
                **values,
                "trade_release": "NOT_GRANTED",
                "mode": "PAPER",
            },
        )

    async def heartbeat(self) -> bool:
        """While a window runs: still allowed? (A revoked series stops the run.)"""
        self.status(self.running_state, "WINDOW_RUNNING", **self.running_values())
        try:
            check_series(
                await series_record(self.budget, self.series_id),
                code_sha=self.code_sha,
                now=self.now(),
            )
        except SeriesRefused as refused:
            if refused.code in ("SERIES_REVOKED", "SERIES_EXPIRED"):
                # An expired series lets the window it started finish.
                return refused.code != "SERIES_REVOKED"
        except Exception:  # noqa: BLE001 - an unreadable ledger is checked by the run itself
            return True
        return True

    async def wait_until(self, moment: datetime, state: str, reason: str) -> None:
        deadline = min(moment, self.now() + timedelta(seconds=RECHECK_SECONDS))
        while not self.stop_requested():
            now = self.now()
            if now >= deadline:
                return
            self.status(state, reason, next_window_at=moment.isoformat())
            await self.sleep(min(HEARTBEAT_SECONDS, (deadline - now).total_seconds()))

    def finish(self, state: str, reason: str, **values: Any) -> int:
        self.current = None
        self.journal("CONTROLLER_ENDED", state=state, reason=reason)
        self.status(state, reason, **values)
        return STOPPED_EXIT if state == "STOPPED" else ERROR_EXIT

    async def run(self) -> int:
        self.started_at = self.now()
        _private_dir(self.state_dir)
        self.journal("CONTROLLER_STARTED", pid=os.getpid(), code_sha=self.code_sha)
        while True:
            if self.stop_requested():
                return self.finish("STOPPED", "KILL_SWITCH")
            now = self.now()
            try:
                self.series_info = check_series(
                    await series_record(self.budget, self.series_id),
                    code_sha=self.code_sha,
                    now=now,
                )
            except SeriesRefused as refused:
                if refused.code in ("SERIES_REVOKED", "SERIES_EXPIRED"):
                    return self.finish("STOPPED", refused.code)
                return self.finish("ERROR", refused.code)
            provenance = self.series_info["provenance"]
            windows = await self.budget.approvals_with_prefix(f"{self.series_id}_W")
            if len(windows) >= int(provenance["max_windows"]):
                return self.finish("STOPPED", "SERIES_COMPLETE")
            if any(w["state"] in (ApprovalState.ISSUED, ApprovalState.ACTIVE) for w in windows):
                return self.finish("ERROR", "WINDOW_LEFT_OPEN")
            journal = read_journal(self.journal_path)
            used = used_slots(journal)
            ends_at = cal._aware(self.series_info["ends_at"])
            slot = due_slot(now, used)
            if slot is None:
                upcoming = next_slot(now, used, until=ends_at)
                if upcoming is None:
                    return self.finish("STOPPED", "SERIES_EXPIRED")
                # Waiting either way; the state says whether the budget binds now.
                self.last_budget = headroom(await self.budget.status(), now)
                if self.last_budget["enough"]:
                    await self.wait_until(upcoming, "WAITING_FOR_NEXT_WINDOW", "NEXT_SLOT")
                else:
                    await self.wait_until(
                        upcoming, "WAITING_FOR_BUDGET", self.last_budget["binding"]
                    )
                continue
            key = slot_key(slot)
            today = sum(1 for w in windows if cal._aware(w["issued_at"]).date() == now.date())
            if today >= MAX_WINDOWS_PER_DAY:
                self.journal("SLOT_SKIPPED", slot=key, reason="DAY_WINDOWS_EXHAUSTED")
                continue
            self.last_budget = headroom(await self.budget.status(), now)
            if not self.last_budget["enough"]:
                self.journal("SLOT_SKIPPED", slot=key, reason="BUDGET", budget=self.last_budget)
                reset = self.last_budget["reset_at"]
                after = now if reset is None else max(now, datetime.fromisoformat(reset))
                upcoming = next_slot(after, used | {key}, until=ends_at)
                if upcoming is None:
                    return self.finish("STOPPED", "SERIES_EXPIRED_WAITING_FOR_BUDGET")
                await self.wait_until(upcoming, "WAITING_FOR_BUDGET", self.last_budget["binding"])
                continue
            try:
                reading = await self.clock_reader()
            except ClockUnavailable as error:
                self.journal("SLOT_SKIPPED", slot=key, reason=f"CLOCK_SOURCE_UNAVAILABLE:{error}")
                continue
            if abs(reading.offset_seconds) >= MAX_CLOCK_OFFSET_SECONDS:
                self.journal("SLOT_SKIPPED", slot=key, reason="HOST_CLOCK_OFFSET")
                return self.finish("ERROR", "HOST_CLOCK_OFFSET", clock=asdict(reading))
            numbers = pilot_numbers(self.root)
            pilot_number = (numbers[-1] if numbers else 0) + 1
            if pilot_number > MAX_PILOT_NUMBER:
                return self.finish("ERROR", "PILOT_NUMBERS_EXHAUSTED")
            number = len(windows) + 1
            request = WindowRequest(
                series_id=self.series_id,
                window_id=window_id_for(self.series_id, number),
                number=number,
                pilot_dir=self.root / f"stream-paper-pilot-{pilot_number:02d}",
                state_dir=self.state_dir,
                history=tuple(history_results(self.root)),
                code_sha=self.code_sha,
                clock=reading,
                slot=key,
            )
            self.current = {
                "window_id": request.window_id,
                "window": number,
                "pilot": request.pilot_dir.name,
                "slot": key,
                "started_at": now.isoformat(),
            }
            self.journal(
                "WINDOW_STARTED",
                slot=key,
                window_id=request.window_id,
                window=number,
                pilot=request.pilot_dir.name,
            )
            self.status("RUNNING", "WINDOW_STARTING")
            try:
                outcome = await self.executor(request, self.heartbeat)
            except Exception as error:  # noqa: BLE001 - recorded, never retried
                outcome = WindowOutcome("ERROR", f"EXECUTOR:{type(error).__name__}")
            self.journal(
                "WINDOW_ENDED",
                window_id=request.window_id,
                window=number,
                pilot=request.pilot_dir.name,
                kind=outcome.kind,
                code=outcome.code,
                exit_code=outcome.exit_code,
            )
            self.current = None
            self.windows_run += 1
            if outcome.kind == "STOPPED":
                record = await series_record(self.budget, self.series_id)
                if record is not None and record["state"] == ApprovalState.REVOKED:
                    return self.finish("STOPPED", "SERIES_REVOKED")
                return self.finish("STOPPED", outcome.code)
            if outcome.kind == "ERROR":
                return self.finish("ERROR", outcome.code)
            # COMPLETED or a budget refusal: the slot is used, the loop goes on.


# -- command line ---------------------------------------------------------------------


def _root(environ: Mapping[str, str]) -> Path:
    from src.solana.papertrading import root

    return root(environ)


@contextlib.contextmanager
def single_controller(directory: Path) -> Any:
    """One controller per series on this host (a second start is refused)."""
    _private_dir(directory)
    descriptor = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SeriesRefused("CONTROLLER_ALREADY_RUNNING") from None
        os.ftruncate(descriptor, 0)
        os.write(descriptor, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(descriptor)


def now_in_force(info: Mapping[str, Any]) -> bool:
    return str(info["state"]) == ApprovalState.ISSUED and datetime.now(UTC) < cal._aware(
        info["ends_at"]
    )


def other_controllers(root: Path, series_id: str) -> list[str]:
    """Other series whose controller holds its lock now: never two at once."""
    busy = []
    folder = root / SERIES_DIR
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        if path.name == series_id or not SERIES_PATTERN.fullmatch(path.name):
            continue
        lock = path / LOCK_FILE
        if not lock.exists():
            continue
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            busy.append(path.name)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return busy


def start_check(directory: Path, *, acknowledge_error: bool) -> list[dict[str, Any]]:
    """What a start must not pass over: an ERROR or a window that never ended."""
    status_path = directory / STATUS_FILE
    previous = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    journal = read_journal(directory / JOURNAL_FILE)
    open_window = unfinished_window(journal)
    if (previous.get("state") == "ERROR" or open_window) and not acknowledge_error:
        raise SeriesRefused(
            "UNFINISHED_WINDOW" if open_window else f"PREVIOUS_ERROR:{previous.get('reason')}"
        )
    return [open_window] if open_window else []


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(_json(value), indent=1, sort_keys=True) + "\n")


async def _clock_reader() -> ClockReading:
    return await read_sntp(SNTP_HOST)


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.paperseries")
    commands = parser.add_subparsers(dest="command", required=True)
    issue = commands.add_parser("issue")
    issue.add_argument("--series-id", required=True)
    issue.add_argument("--confirm-series-id", required=True)
    issue.add_argument("--days", type=int, default=MAX_SERIES_DAYS)
    issue.add_argument("--starts-at", default=None)
    issue.add_argument("--operator", required=True)
    # An event-driven operation (EVENT_SERIES): its credit ceiling and the
    # series it supersedes (which must no longer be in force).
    issue.add_argument("--credit-ceiling", type=int, default=None)
    issue.add_argument("--supersedes", default=None)
    issue.add_argument("--segments-per-day", type=int, default=EVENT_DEFAULT_SEGMENTS_PER_DAY)
    revoke = commands.add_parser("revoke")
    revoke.add_argument("--series-id", required=True)
    revoke.add_argument("--confirm-series-id", required=True)
    revoke.add_argument("--operator", required=True)
    start = commands.add_parser("start")
    start.add_argument("--series-id", required=True)
    start.add_argument("--acknowledge-error", action="store_true")
    stop = commands.add_parser("stop")
    stop.add_argument("--series-id", required=True)
    show = commands.add_parser("status")
    show.add_argument("--series-id", required=True)
    args = parser.parse_args(argv)
    from src.solana.live.codeversion import CodeVersionRefused, code_version
    from src.solana.providerbudget.persistence import BudgetIsolationError, LedgerUnavailable

    if not SERIES_PATTERN.fullmatch(args.series_id):
        sys.stderr.write("REFUSED: SERIES_ID_INVALID\n")
        return REFUSED_EXIT
    directory = series_dir(_root(environ), args.series_id)
    context: Any = None
    try:
        if args.command == "stop":
            (_private_dir(directory / "state") / sp.STOP_FILE).touch()
            _print({"stop_file": str(directory / "state" / sp.STOP_FILE)})
            return 0
        context = await cal._open_ledger(environ)
        budget: SharedBudget = context.budget
        if args.command == "status":
            status_path = directory / STATUS_FILE
            _print(
                {
                    "series": await series_record(budget, args.series_id),
                    "windows": await budget.approvals_with_prefix(f"{args.series_id}_W"),
                    "controller": json.loads(status_path.read_text(encoding="utf-8"))
                    if status_path.exists()
                    else None,
                }
            )
            return 0
        if args.command in ("issue", "revoke") and args.confirm_series_id != args.series_id:
            raise SeriesRefused("SERIES_ID_NOT_CONFIRMED")
        if args.command == "revoke":
            await budget.finish(
                args.series_id, actor=f"{args.operator}"[:60], state=ApprovalState.REVOKED
            )
            _print(await series_record(budget, args.series_id))
            return 0
        code_sha = code_version(environ)
        if args.command == "issue":
            starts = datetime.now(UTC) if args.starts_at is None else cal._utc(args.starts_at)
            old: dict[str, Any] | None = None
            if is_event_series(args.series_id):
                old = await series_record(budget, str(args.supersedes or ""))
                if old is None:
                    raise SeriesRefused("SUPERSEDED_SERIES_UNKNOWN")
                if now_in_force(old):
                    raise SeriesRefused("SUPERSEDED_SERIES_STILL_IN_FORCE")
            spec = series_spec(
                args.series_id,
                code_sha=code_sha,
                starts_at=starts,
                days=args.days,
                issued_by=args.operator[:80],
                credit_ceiling=args.credit_ceiling,
                supersedes=args.supersedes,
                segments_per_day=args.segments_per_day,
            )
            if old is not None:
                check_succession(old, spec)
            await budget.issue(spec)
            _print(await series_record(budget, args.series_id))
            return 0
        # start
        with single_controller(directory):
            abandoned = start_check(directory, acknowledge_error=args.acknowledge_error)
            for row in abandoned:
                await cal.lock(budget, str(row["window_id"]), actor="paper-series-abandoned")
                append_journal(
                    directory / JOURNAL_FILE,
                    {
                        "event": "WINDOW_ENDED",
                        "at": datetime.now(UTC).isoformat(),
                        "window_id": row["window_id"],
                        "window": row.get("window"),
                        "pilot": row.get("pilot"),
                        "kind": "ABANDONED",
                        "code": "CONTROLLER_RESTARTED_ACKNOWLEDGED",
                    },
                )
            if is_event_series(args.series_id):
                from src.solana.live import paperevent as pe

                busy = other_controllers(_root(environ), args.series_id)
                if busy:
                    raise SeriesRefused("OTHER_CONTROLLER_RUNNING")
                return await pe.EventController(
                    budget=budget,
                    series_id=args.series_id,
                    root=_root(environ),
                    code_sha=code_sha,
                    executor=SubprocessExecutor(environ),
                    clock_reader=_clock_reader,
                    watcher=pe.WatcherProcess(directory, dict(environ)),
                ).run()
            if other_controllers(_root(environ), args.series_id):
                raise SeriesRefused("OTHER_CONTROLLER_RUNNING")
            controller = Controller(
                budget=budget,
                series_id=args.series_id,
                root=_root(environ),
                code_sha=code_sha,
                executor=SubprocessExecutor(environ),
                clock_reader=_clock_reader,
            )
            return await controller.run()
    except (
        SeriesRefused,
        BudgetRefused,
        LedgerUnavailable,
        BudgetIsolationError,
        CodeVersionRefused,
        cal.CalibrationRefused,
    ) as error:
        code = getattr(error, "code", None) or str(error)
        sys.stderr.write(f"REFUSED: {code}\n")
        return REFUSED_EXIT
    finally:
        if context is not None:
            await context.engine.dispose()


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    # `python -m` runs this file as `__main__`, a second copy beside the module
    # that `paperevent` imports: its classes (ClockUnavailable, SeriesRefused)
    # would differ from the ones the controller catches, and one lost SNTP
    # answer ended SERIES_03's controller (RH-PAPER-OPERATION-RECOVERY-01).
    # Everything therefore runs in the one imported module.
    from src.solana.live import paperseries as _module

    _module.main()


__all__ = [
    "MAX_WINDOWS",
    "MAX_WINDOWS_PER_DAY",
    "OPEN_SERIES",
    "SERIES_PATTERN",
    "SERIES_SCOPE",
    "SLOTS_UTC",
    "WINDOW_PATTERN",
    "ClockReading",
    "Controller",
    "SeriesRefused",
    "SubprocessExecutor",
    "WindowOutcome",
    "WindowRequest",
    "authorize_window",
    "check_series",
    "due_slot",
    "headroom",
    "next_slot",
    "series_in_force",
    "series_spec",
    "series_terms",
]
