"""The launcher of the wallet funding pilot (RH_SOLANA_WALLET_GRAPH_LIVE_01).

    uv run python -m src.solana.wallets.live manifest --out FILE [--fixture]
    uv run python -m src.solana.wallets.live preflight --manifest FILE --approval-id ID [...]
    uv run python -m src.solana.wallets.live run --manifest FILE --approval-id ID \\
        --transport helius --confirm-live-provider-calls ID
    uv run python -m src.solana.wallets.live run --manifest FILE --approval-id ID \\
        --transport simulated            # SYNTHETIC: fixture manifest, no network
    uv run python -m src.solana.wallets.live stop
    uv run python -m src.solana.wallets.live close-run --run-id UUID --approval-id ID

Nothing here runs by itself and nothing here issues an approval. A real run
(`--transport helius`) needs, all at once:

- a REAL manifest that verifies (20 + 5 creators, digest, limits) and still
  matches the wallet memory, which must hold no synthetic analysis data;
- an approval in the pinned shared ledger that is ACTIVE, for HELIUS_FREE,
  for exactly the three read methods, within the pilot caps (≤ 50 wallets,
  ≤ 450 requests, ≤ 5,000 credits, ≤ 30 min), whose id names a wallet graph
  live order — and the same id typed again (`--confirm-live-provider-calls`)
  and in `SOLANA_WALLET_GRAPH_LIVE_APPROVAL`;
- exclusivity: no observer, no other Helius consumer or launcher, no other
  pilot (process scan, the key file not open elsewhere, an advisory lock on
  the ledger and on the wallet memory for the whole run);
- the key in its private file (`SOLANA_HELIUS_KEY_FILE`, default
  `~/.config/rh-solana-observer/helius-api-key`): read here, never from argv
  or the environment, never printed;
- the host clock attested by the run itself: the operator states the UTC time
  read from an independent source (`--stated-utc`, `--clock-source`,
  `--operator`); this process compares it with the host clock (60 s), records
  it in the pinned ledger and from then on holds the host clock with its own
  monotonic clock (drift, deadline). Until 35 minutes after that attestation
  (monotonic: the run's 30 and 5 for its start), an answer without a
  provider `Date` is accepted (provider clock UNKNOWN); a `Date` that is
  there is still checked.

Only then is the network module (`src.solana.live.net`) imported. The run
stops at its deadline, on `stop` (a stop file in
`SOLANA_WALLET_PILOT_STATE_DIR`), on SIGINT/SIGTERM, on a budget refusal or a
provider halt; it always closes the run, audits every request, keeps the
checkpoints and consumes the approval. There is no automatic repetition.
`close-run` closes a run that crashed (process gone, run still RUNNING): it
marks it FAILED and consumes its approval, so it can never be continued.

Exit codes: 0 done, 2 refused, 3 run stopped early (reason printed).
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as create_budget_engine

from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    RETIRED_APPROVALS,
    ApprovalState,
    BudgetRefused,
    SharedBudget,
)
from src.solana.providerbudget.persistence import (
    BudgetIsolationError,
    LedgerUnavailable,
    assert_budget_database,
    budget_url,
    pinned_ledger,
)
from src.solana.providerbudget.persistence import schema_version as budget_schema
from src.solana.wallets.analysis import AnalysisRefused, BudgetedPort, WalletAnalyzer
from src.solana.wallets.helius import (
    ALLOWED_METHODS,
    GuardedTransport,
    HeliusEndpoint,
    HeliusProviderPort,
    KeyFileRefused,
    load_key,
)
from src.solana.wallets.history import LEAN_PILOT, ApprovalCaps, effective_limits
from src.solana.wallets.pacing import PILOT_PACE
from src.solana.wallets.persistence import (
    MIGRATIONS,
    WalletIsolationError,
    assert_wallet_database,
    create_engine,
    schema_version,
    wallet_url,
)
from src.solana.wallets.pilot import (
    PILOT_LIMITS,
    PILOT_SEED,
    ManifestRefused,
    build_manifest,
    queue_batch,
    verify_against_memory,
    verify_against_queue,
    verify_manifest,
)
from src.solana.wallets.sql import analysis_runs, provider_calls
from src.solana.wallets.store import SourceSpec

REFUSED: Final = 2
STOPPED: Final = 3
LIVE_APPROVAL_PATTERN: Final = re.compile(r"RH_SOLANA_WALLET_GRAPH_LIVE_[0-9]{2}")
FIXTURE_APPROVAL_PATTERN: Final = re.compile(r"FIXTURE_[A-Z0-9_]{1,60}")
LIVE_CONFIRM_ENV: Final = "SOLANA_WALLET_GRAPH_LIVE_APPROVAL"
KEY_FILE_ENV: Final = "SOLANA_HELIUS_KEY_FILE"
STATE_DIR_ENV: Final = "SOLANA_WALLET_PILOT_STATE_DIR"
DEFAULT_KEY_FILE: Final = Path.home() / ".config" / "rh-solana-observer" / "helius-api-key"
STOP_FILE: Final = "STOP"
PS_BINARIES: Final = ("/bin/ps", "/usr/bin/ps")
LSOF_BINARIES: Final = ("/usr/sbin/lsof", "/usr/bin/lsof", "/sbin/lsof")
RESCAN_SECONDS: Final = 30.0  # exclusivity is checked again while the run lasts
PILOT_SCOPE: Final = "WALLET_GRAPH_PILOT"
# pg advisory locks held for a whole run: one pilot per ledger, one per memory.
LOCK_KEYS: Final = {"LEDGER": 7_301_924_118, "WALLET_MEMORY": 7_301_924_119}
# Command lines of other provider consumers: the observer and its launchers,
# and another pilot run. The read-only API and cockpit are not consumers.
CONSUMER_PATTERNS: Final = {
    "OBSERVER": re.compile(r"src[./]solana[./]live[./]run\b"),
    "OBSERVER_LAUNCHER": re.compile(r"run-live(-[a-z0-9]+)?\.sh"),
    "WALLET_PILOT": re.compile(r"src[./]solana[./]wallets[./]live\b.*\brun\b"),
    # The one-time cost calibration's block (it scans with these patterns too).
    "COST_CALIBRATION": re.compile(r"src[./]solana[./]live[./]calibration\b.*\bblock\b"),
    # The one-time transaction-version diagnostic's run (RH-TRANSACTION-VERSION-RECOVERY-01).
    "VERSION_PROBE": re.compile(r"src[./]solana[./]live[./]version_probe\b.*\brun\b"),
    "STREAM_PROBE": re.compile(r"src[./]solana[./]live[./]stream_probe\b.*\brun\b"),
    # The stream paper pilot's run (RH-STREAM-PAPER-PILOT-01).
    "STREAM_PILOT": re.compile(r"src[./]solana[./]live[./]stream_pilot\b.*\brun\b"),
    # The PumpPortal connection probe (one connection: never beside an observer).
    "PUMPPORTAL_PROBE": re.compile(r"src[./]solana[./]live[./]probe\b.*\bpumpportal\b"),
    # The event-driven operation's free discovery (one PumpPortal connection):
    # never beside a run that opens its own (RH-EVENT-DRIVEN-PAPER-TRADING-01).
    "EVENT_DISCOVERY": re.compile(r"src[./]solana[./]live[./]eventwatch\b.*\brun\b"),
    # The continuous trade history enrichment's controller (it scans with these
    # patterns before every window: never beside another Helius consumer).
    "WALLET_ENRICHMENT": re.compile(r"src[./]solana[./]wallets[./]enrichctl\b.*\bstart\b"),
}


class Refused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def bind_window(port: HeliusProviderPort, budgeted: BudgetedPort) -> None:
    """The provider port asks the run's own gate before every attempt and keeps
    the reason it names (late bound: the analyzer sets `budgeted.closed` for
    its run)."""
    port.window_closed = lambda: budgeted.closed()


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


def _quiet_transport_logs() -> None:
    """httpx logs every request URL at INFO; the URL holds the key. Never let it."""
    for name in ("httpx", "httpcore", "hpack"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.WARNING)
        logger.propagate = False


# -- exclusivity -------------------------------------------------------------------


def _binary(candidates: Sequence[str]) -> str | None:
    """The first of fixed absolute paths that exists (never looked up in PATH)."""
    return next((item for item in candidates if os.path.isfile(item)), None)


def process_consumers(own_pid: int, listing: str | None = None) -> list[dict[str, Any]] | None:
    """Other processes that are (or launch) provider consumers. Only pid and the
    pattern's name are reported, never a command line (it might hold a secret).
    This process and its ancestors (the `uv run` that started it) are not others.
    None: the process list could not be read (not exclusive)."""
    scanned = listing is None
    if listing is None:
        ps_binary = _binary(PS_BINARIES)
        if ps_binary is None:
            return None
        try:
            done = subprocess.run(
                [ps_binary, "-A", "-ww", "-o", "pid=,ppid=,command="],
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode != 0:
            return None
        listing = done.stdout
    rows: dict[int, tuple[int, str]] = {}
    for line in listing.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        rows[int(parts[0])] = (int(parts[1]), parts[2])
    if scanned and own_pid not in rows:
        return None  # a listing without this process is no listing: not exclusive
    mine = set()
    pid = own_pid
    while pid in rows and pid not in mine and pid > 1:
        mine.add(pid)
        pid = rows[pid][0]
    mine.add(own_pid)
    found = []
    for pid, (_, command) in sorted(rows.items()):
        if pid in mine:
            continue
        for name, pattern in CONSUMER_PATTERNS.items():
            if pattern.search(command):
                found.append({"pid": pid, "kind": name})
                break
    return found


def key_file_openers(path: Path, own_pid: int) -> list[int] | None:
    """Pids that hold the key file open (None: lsof unavailable — not exclusive)."""
    lsof_binary = _binary(LSOF_BINARIES)
    if lsof_binary is None:
        return None
    try:
        done = subprocess.run(
            [lsof_binary, "-t", "--", str(path)], capture_output=True, text=True, timeout=20
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    # 1 is both "nobody has it open" and an error: only a quiet 1 means nobody.
    if done.returncode not in (0, 1) or (done.returncode == 1 and done.stderr.strip()):
        return None
    return [int(item) for item in done.stdout.split() if item.isdigit() and int(item) != own_pid]


def exclusivity(key_file: Path | None, *, listing: str | None = None) -> dict[str, Any]:
    own = os.getpid()
    consumers = process_consumers(own, listing)
    openers = [] if key_file is None or not key_file.exists() else key_file_openers(key_file, own)
    exclusive = consumers == [] and openers == []
    return {
        "exclusive": exclusive,
        "other_consumers": consumers,
        "key_file_open_elsewhere": openers,
        "note": "The discovery runtime keeps its own budget ledger: exclusivity is the absence "
        "of its processes, not a shared lock (separate hardening).",
    }


@contextlib.asynccontextmanager
async def advisory_lock(engine: AsyncEngine, name: str) -> Any:
    """Held for the whole run: a second pilot on the same database is refused.
    PostgreSQL only (every runtime database is); anything else is refused."""
    if engine.dialect.name != "postgresql":
        raise Refused("PILOT_LOCK_NEEDS_POSTGRESQL")
    key = LOCK_KEYS[name]
    async with engine.connect() as connection:
        got = (
            await connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        ).scalar_one()
        await connection.commit()
        if not got:
            raise Refused(f"PILOT_ALREADY_RUNNING_ON_{name}")
        try:
            yield
        finally:
            await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            await connection.commit()


# -- checks ------------------------------------------------------------------------


def _approval_id(value: str, *, simulated: bool) -> str:
    if value in RETIRED_APPROVALS:
        raise Refused("APPROVAL_CONSUMED")
    pattern = FIXTURE_APPROVAL_PATTERN if simulated else LIVE_APPROVAL_PATTERN
    if not pattern.fullmatch(value):
        raise Refused("APPROVAL_ID_NOT_FOR_THIS_TRANSPORT")
    return value


def check_approval(info: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ledger's approval fits the pilot: active, Helius Free, three methods, caps."""
    if info is None:
        raise Refused("APPROVAL_UNKNOWN")
    if info["state"] != ApprovalState.ACTIVE:
        raise Refused(f"APPROVAL_{info['state']}")
    if info["claimed"]:
        raise Refused("APPROVAL_ALREADY_CLAIMED")
    if info["scope"] != PILOT_SCOPE:
        raise Refused("APPROVAL_SCOPE")
    if info["provider"] != HELIUS_FREE:
        raise Refused("APPROVAL_PROVIDER")
    if set(info["methods"]) != set(ALLOWED_METHODS):
        raise Refused("APPROVAL_METHODS")
    limits = PILOT_LIMITS
    if (
        info["wallet_limit"] > limits.max_total_addresses
        or info["request_limit"] > limits.max_requests
        or info["credit_limit"] > limits.max_reserved_credits
        or info["max_duration_seconds"] > limits.max_duration_seconds
    ):
        raise Refused("APPROVAL_EXCEEDS_PILOT_LIMITS")
    return dict(info)


@dataclass
class Context:
    wallet_engine: AsyncEngine
    wallet_sessions: async_sessionmaker[AsyncSession]
    budget_engine: AsyncEngine | None
    ledger: SharedBudget | None
    database: str

    @property
    def budget(self) -> SharedBudget:
        if self.ledger is None:
            raise LedgerUnavailable("No ledger is open for this command")
        return self.ledger


async def _open(environ: Mapping[str, str], *, ledger: bool = True) -> Context:
    """The wallet memory and (unless only a manifest is made) the pinned ledger."""
    url = wallet_url(environ)
    wallet_engine = create_engine(url)
    context = Context(
        wallet_engine,
        async_sessionmaker(wallet_engine, expire_on_commit=False),
        None,
        None,
        str(make_url(url).database),
    )
    try:
        async with wallet_engine.connect() as connection:
            await assert_wallet_database(connection)
            if await schema_version(connection) != len(MIGRATIONS):
                raise Refused("WALLET_SCHEMA_NOT_CURRENT: run `wallets.cli migrate` first")
        if ledger:
            context.budget_engine = create_budget_engine(budget_url(environ), pool_pre_ping=True)
            async with context.budget_engine.connect() as connection:
                await assert_budget_database(connection)
                if await budget_schema(connection) is None:
                    raise LedgerUnavailable("The ledger schema is missing")
            context.ledger = SharedBudget(
                async_sessionmaker(context.budget_engine, expire_on_commit=False),
                ledger_id=pinned_ledger(environ),
            )
            await context.ledger.check()
    except BaseException:
        await _close(context)
        raise
    return context


async def _close(context: Context) -> None:
    await context.wallet_engine.dispose()
    if context.budget_engine is not None:
        await context.budget_engine.dispose()


def _read_manifest(path: Path, *, simulated: bool) -> tuple[dict[str, Any], list[str]]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ManifestRefused("MANIFEST_UNREADABLE") from None
    return manifest, verify_manifest(manifest, expect_fixture=simulated)


def _key_file(environ: Mapping[str, str]) -> Path:
    value = environ.get(KEY_FILE_ENV, "").strip()
    return Path(value) if value else DEFAULT_KEY_FILE


def _state_dir(environ: Mapping[str, str]) -> Path:
    value = environ.get(STATE_DIR_ENV, "").strip()
    if not value or not Path(value).is_absolute():
        raise Refused(f"{STATE_DIR_ENV} must name an absolute directory")
    path = Path(value)
    if not path.is_dir():
        raise Refused("PILOT_STATE_DIR_MISSING")
    return path


# An attestation made by the run lasts for the run: its 30 minutes plus 5 for
# its start (claim, scans), measured on the run's own monotonic clock.
ATTESTATION_RUN_LIFETIME_SECONDS: Final = 2_100
OPERATOR_NAME: Final = re.compile(r"[A-Za-z0-9_.@ -]{1,60}")  # as providerbudget.cli


@dataclass(frozen=True)
class ClockStatement:
    """The UTC time an operator read from a source outside this host."""

    stated: datetime
    source: str
    operator: str


async def host_clock_evidence(
    budget: SharedBudget,
    *,
    required: bool,
    statement: ClockStatement | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    lifetime_seconds: float = ATTESTATION_RUN_LIFETIME_SECONDS,
) -> dict[str, Any] | None:
    """The host clock attestation a run's time checks stand on, made here.

    With a statement, this process attests the host clock in the ledger
    (`SharedBudget.attest_clock`: 60 s, no regression, no unvouched jump, no
    drift) and reads it back fresh; `attested_until` is then this process's
    monotonic clock plus the attestation's lifetime, so a host clock that
    stopped or slept before the run cannot stretch it. An attestation made
    by another process is not enough for a real run: it cannot be bound to
    this process's monotonic clock. Fail closed: a real run without one is
    refused; a simulated run without one gets None (an answer without a
    provider `Date` then stops it, as before)."""
    if statement is None:
        if required:
            raise Refused(
                "HOST_CLOCK_NOT_ATTESTED: a real run states the time read from an "
                "independent source (--stated-utc, --clock-source, --operator)"
            )
        return None
    try:
        made = await budget.attest_clock(
            actor=statement.operator, stated=statement.stated, source=statement.source
        )
        anchor = monotonic()
        # Exactly this process's attestation, not the latest of any process.
        evidence = await budget.fresh_clock_attestation(event_id=made["event_id"])
    except BudgetRefused as refused:
        raise Refused(f"{refused.code}: the host clock attestation was refused") from None
    if not 0 < lifetime_seconds <= 2 * 3600:
        raise ValueError("An attestation lasts a run: 1 s .. 2 h")
    remaining = lifetime_seconds - float(evidence["age_seconds"])
    return {**evidence, "attested_until": anchor + max(0.0, remaining)}


async def preflight(
    context: Context,
    manifest_path: Path,
    approval_id: str,
    *,
    simulated: bool,
    environ: Mapping[str, str],
    listing: str | None = None,
) -> dict[str, Any]:
    """Everything a run checks before it may send anything; sends nothing.

    The host clock is attested by the run itself; the preflight only says
    that a real run will require it."""
    checked, _, _ = await _preflight(
        context,
        manifest_path,
        approval_id,
        simulated=simulated,
        environ=environ,
        listing=listing,
        attest=False,
    )
    return checked


async def _preflight(
    context: Context,
    manifest_path: Path,
    approval_id: str,
    *,
    simulated: bool,
    environ: Mapping[str, str],
    listing: str | None = None,
    attest: bool = True,
    statement: ClockStatement | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """The checks, and the manifest as read once (the run uses exactly this)."""
    if not simulated and listing is not None:
        raise Refused("SIMULATION_HOOKS_ON_A_REAL_RUN")
    approval_id = _approval_id(approval_id, simulated=simulated)
    manifest, addresses = _read_manifest(manifest_path, simulated=simulated)
    info = check_approval(await context.budget.approval(approval_id))
    await verify_against_memory(context.wallet_sessions, addresses, fixture=simulated)
    await verify_against_queue(context.wallet_sessions, manifest)
    effective = effective_limits(
        LEAN_PILOT,
        ApprovalCaps(
            wallet_limit=info["wallet_limit"],
            request_limit=info["request_limit"],
            credit_limit=info["credit_limit"],
            max_duration_seconds=info["max_duration_seconds"],
        ),
        requested_wallets=len(addresses),
        budget_remaining=None,
    )
    if effective["primaries"] < len(addresses):
        raise Refused("APPROVAL_TOO_SMALL_FOR_THE_MANIFEST: shrink the manifest, never the checks")
    key_file = None if simulated else _key_file(environ)
    key_status = "NOT_USED_SIMULATED"
    if key_file is not None:
        load_key(key_file)  # permissions and format; the key is not kept or printed
        key_status = "OK"
    excl = exclusivity(key_file, listing=listing)
    if not excl["exclusive"]:
        raise Refused("NOT_EXCLUSIVE: " + json.dumps(excl, sort_keys=True))
    state = _state_dir(environ)
    if (state / STOP_FILE).exists():
        raise Refused("STOP_FILE_PRESENT: remove it before a new run")
    attestation = (
        await host_clock_evidence(context.budget, required=not simulated, statement=statement)
        if attest
        else None
    )
    checked = {
        "approval": {k: v for k, v in info.items() if k not in ("claimed", "claimed_by")},
        "manifest_digest": manifest["digest"],
        "primaries": len(addresses),
        "effective_limits": {
            "primaries": effective["primaries"],
            "hard_maximum": effective["hard_maximum"],
            "duration_seconds": effective["duration_seconds"],
            "max_total_addresses": LEAN_PILOT.max_total_addresses,
            "send_pace": {
                "per_rolling_second": PILOT_PACE.per_second,
                "per_rolling_minute": PILOT_PACE.per_minute,
                "min_interval_ms": round(PILOT_PACE.min_interval * 1000),
                "scope": "this pilot process (exclusive: one process holds the key)",
                "http_429": "STOPS_THE_RUN (no retry, Retry-After not used)",
            },
        },
        "exclusivity": excl,
        "key_file": key_status,
        "host_clock": {
            "attested": attestation is not None,
            "attested_at": None if attestation is None else attestation["attested_at"],
            "detail": None if attestation is None else attestation["detail"],
            "attested_until_monotonic": (
                None if attestation is None else attestation["attested_until"]
            ),
            "missing_provider_date": (
                "ACCEPTED_PROVIDER_CLOCK_UNKNOWN_WHILE_THE_ATTESTATION_HOLDS"
                if attestation is not None
                else "STOPS_THE_RUN"
                if simulated
                else "ACCEPTED_ONCE_THE_RUN_ATTESTS_THE_HOST_CLOCK"
            ),
            "real_run_requires": "--stated-utc, --clock-source, --operator (attested by the run)",
        },
        "transport": "simulated" if simulated else "helius",
        "ledger_id": str(context.budget.ledger_id),
        "wallet_database": context.database,
    }
    return checked, manifest, addresses


async def run_pilot(
    context: Context,
    manifest_path: Path,
    approval_id: str,
    *,
    simulated: bool,
    environ: Mapping[str, str],
    listing: str | None = None,
    simulated_faults: Mapping[str, Sequence[str]] | None = None,
    simulated_on_send: Callable[[str], None] | None = None,
    lock: Callable[[AsyncEngine, str], Any] = advisory_lock,
    statement: ClockStatement | None = None,
) -> dict[str, Any]:
    """One pilot run. `simulated_*` and `lock` exist for the offline proof
    (a SQLite test memory has no advisory locks); the command line never sets them."""
    if not simulated and (
        simulated_faults
        or simulated_on_send
        or lock is not advisory_lock
        or listing is not None  # a real run always scans the real process list
    ):
        raise Refused("SIMULATION_HOOKS_ON_A_REAL_RUN")
    checked, manifest, addresses = await _preflight(
        context,
        manifest_path,
        approval_id,
        simulated=simulated,
        environ=environ,
        listing=listing,
        statement=statement,
    )
    state = _state_dir(environ)
    stop_flag = asyncio.Event()
    key_file = None if simulated else _key_file(environ)
    last_scan = [time.monotonic()]
    lost: list[str] = []

    def stop_requested() -> str | None:
        """A stop (signal, stop file) or lost exclusivity, re-scanned while running."""
        if stop_flag.is_set() or (state / STOP_FILE).exists():
            return "STOP_REQUESTED"
        if not lost and time.monotonic() - last_scan[0] >= RESCAN_SECONDS:
            last_scan[0] = time.monotonic()
            try:
                exclusive = exclusivity(key_file, listing=listing)["exclusive"]
            except Exception:  # noqa: BLE001 - a scan that fails is no proof
                exclusive = False
            if not exclusive:
                lost.append("EXCLUSIVITY_LOST")
        return lost[0] if lost else None

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop_flag.set)
    approval = checked["approval"]
    duration = min(LEAN_PILOT.max_duration_seconds, int(approval["max_duration_seconds"]))
    if simulated:
        from src.solana.wallets.simulated import SimulatedHelius, pilot_scenario

        endpoint = HeliusEndpoint("simulated-not-a-key-0000")
        inner: Any = SimulatedHelius(
            pilot_scenario(addresses), faults=simulated_faults, on_send=simulated_on_send
        )
    else:
        endpoint = load_key(_key_file(environ))
        _quiet_transport_logs()
        from src.solana.live import net  # the network, only past every check above

        inner = net.HttpxPort()
    transport = GuardedTransport(
        inner,
        endpoint,
        host_clock_attested=bool(checked["host_clock"]["attested"]),
        attested_until=checked["host_clock"]["attested_until_monotonic"],
    )
    pacing: dict[str, Any] = {}
    if simulated:
        # SIMULATED only: the client's rolling-minute limit and the send pace
        # are kept and exercised, but their waits pass on a virtual clock
        # instead of real time.
        offset = [0.0]

        async def virtual_sleep(seconds: float) -> None:
            offset[0] += seconds
            await asyncio.sleep(0)

        pacing = {"sleep": virtual_sleep, "monotonic": lambda: time.monotonic() + offset[0]}
    port = HeliusProviderPort(
        transport,
        endpoint,
        max_requests=int(approval["request_limit"]),
        duration_seconds=duration,
        **pacing,
    )
    budgeted = BudgetedPort(port, context.budget, approval_id=approval_id)
    bind_window(port, budgeted)
    source = SourceSpec(
        source_key=(
            "fixture:simulated-helius:wallet-graph-pilot"
            if simulated
            else "provider:helius-free:wallet-graph-pilot"
        ),
        kind="FIXTURE" if simulated else "PROVIDER",
        label=(
            "SYNTHETIC simulated Helius answers (offline proof)"
            if simulated
            else "Helius Free RPC, wallet graph pilot"
        ),
        fingerprint=str(manifest["digest"]),
        provenance={"manifest_digest": manifest["digest"], "approval_id": approval_id},
        is_fixture=simulated,
    )
    analyzer = WalletAnalyzer(
        context.wallet_sessions,
        budgeted,
        profile=LEAN_PILOT,
        source=source,
        ledger_id=context.budget.ledger_id,
        duration_seconds=duration,
        stop_requested=stop_requested,
    )
    if context.budget_engine is None:
        raise LedgerUnavailable("No ledger is open for this run")
    ledger_engine = context.budget_engine
    try:
        async with (
            lock(ledger_engine, "LEDGER"),
            lock(context.wallet_engine, "WALLET_MEMORY"),
        ):
            # Again under the locks: no manifest superseded this one since the
            # preflight (a manifest is built under the memory lock).
            await verify_against_queue(context.wallet_sessions, manifest)
            report = await analyzer.run(addresses, queue_batch=queue_batch(manifest))
    finally:
        aclose = getattr(inner, "aclose", None)
        if callable(aclose):
            await aclose()
    after = await context.budget.approval(approval_id)
    async with context.wallet_sessions() as session:
        audited = (
            await session.execute(
                select(provider_calls.c.reserved, provider_calls.c.outcome).where(
                    provider_calls.c.run_id == report.run_id
                )
            )
        ).all()
    return {
        "run_id": str(report.run_id),
        "summary": report.summary(),
        "not_reached": len(report.not_reached),
        "local_finish_seconds": report.local_finish_seconds,
        "http_attempts": transport.attempts,
        # What the send pace held over this run's attempts (one process).
        "send_pace": transport.pacer.stats(),
        "unbudgeted_attempts_refused": transport.refused_unbudgeted,
        "provider_clock_skew_seconds": transport.last_skew_seconds,
        "provider_clock": dict(sorted(transport.provider_clock.items())),
        "host_clock_attested": transport.host_clock_attested,
        "requests_audited": len(audited),
        "reserved_credits": sum(
            int(row.reserved) for row in audited if not str(row.outcome).startswith("NOT_SENT:")
        ),
        "approval_state_after": None if after is None else after["state"],
        "manifest_digest": manifest["digest"],
        "transport": "simulated" if simulated else "helius",
    }


async def close_run(
    context: Context,
    run_id: UUID,
    approval_id: str,
    *,
    lock: Callable[[AsyncEngine, str], Any] = advisory_lock,
) -> dict[str, Any]:
    """Close a run whose process is gone: FAILED, approval consumed. Refused while
    any pilot holds the ledger or memory lock (a live run is never closed under
    it). A run that finished but could not consume its approval (it stays
    claimed by that run) has the approval consumed here."""
    if context.budget_engine is None:
        raise LedgerUnavailable("No ledger is open for this command")
    async with (
        lock(context.budget_engine, "LEDGER"),
        lock(context.wallet_engine, "WALLET_MEMORY"),
    ):
        return await _close_run(context, run_id, approval_id)


async def _close_run(context: Context, run_id: UUID, approval_id: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    token = f"wallet-analysis:{run_id}"
    info = await context.budget.approval(approval_id)
    held = info is not None and info["state"] == ApprovalState.ACTIVE
    held = held and info is not None and info.get("claimed_by") == token
    async with context.wallet_sessions.begin() as session:
        row = (
            await session.execute(
                select(analysis_runs).where(analysis_runs.c.run_id == run_id).with_for_update()
            )
        ).one_or_none()
        if row is None:
            raise Refused("RUN_UNKNOWN")
        if row.approval_id != approval_id:
            raise Refused("RUN_APPROVAL_MISMATCH")
        if row.status != "RUNNING" and not held:
            raise Refused(f"RUN_NOT_RUNNING:{row.status}")
        status = row.status
        if row.status == "RUNNING":
            status = "FAILED"
            await session.execute(
                update(analysis_runs)
                .where(analysis_runs.c.run_id == run_id, analysis_runs.c.status == "RUNNING")
                .values(finished_at=now, status=status, stop_reason="ABORTED_PROCESS_GONE")
            )
    if held:
        await context.budget.finish(approval_id, actor=f"close-run:{run_id}")
    after = await context.budget.approval(approval_id)
    return {"run_id": str(run_id), "status": status, "approval_state": after and after["state"]}


# -- command line ------------------------------------------------------------------


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.wallets.live")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("manifest")
    make.add_argument("--out", required=True, type=Path)
    make.add_argument("--seed", default=PILOT_SEED)
    make.add_argument("--fixture", action="store_true")
    for name in ("preflight", "run"):
        command = commands.add_parser(name)
        command.add_argument("--manifest", required=True, type=Path)
        command.add_argument("--approval-id", required=True)
        command.add_argument("--transport", choices=["helius", "simulated"], default="helius")
        if name == "run":
            command.add_argument("--confirm-live-provider-calls", default=None)
            command.add_argument("--stated-utc", default=None)
            command.add_argument("--clock-source", default=None)
            command.add_argument("--operator", default=None)
    commands.add_parser("stop")
    close = commands.add_parser("close-run")
    close.add_argument("--run-id", required=True, type=UUID)
    close.add_argument("--approval-id", required=True)
    args = parser.parse_args(argv)
    if args.command == "stop":
        try:
            state = _state_dir(environ)
        except Refused as error:
            sys.stderr.write(f"REFUSED: {error.code}\n")
            return REFUSED
        (state / STOP_FILE).touch()
        _print({"stop_file": str(state / STOP_FILE)})
        return 0
    context: Context | None = None
    try:
        context = await _open(environ, ledger=args.command != "manifest")
        if args.command == "manifest":
            if args.out.exists():
                raise Refused("MANIFEST_FILE_EXISTS: never overwritten")
            # Under the memory lock: a manifest never supersedes the batch of a
            # pilot that is running.
            async with advisory_lock(context.wallet_engine, "WALLET_MEMORY"):
                manifest = await build_manifest(
                    context.wallet_sessions,
                    now=datetime.now(UTC),
                    seed=args.seed,
                    fixture=args.fixture,
                    database=context.database,
                )
            args.out.write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
            _print({"manifest": str(args.out), "digest": manifest["digest"], **manifest["counts"]})
            return 0
        if args.command == "close-run":
            _print(await close_run(context, args.run_id, args.approval_id))
            return 0
        simulated = args.transport == "simulated"
        if args.command == "preflight":
            _print(
                await preflight(
                    context, args.manifest, args.approval_id, simulated=simulated, environ=environ
                )
            )
            return 0
        if not simulated and (
            args.confirm_live_provider_calls != args.approval_id
            or environ.get(LIVE_CONFIRM_ENV, "") != args.approval_id
        ):
            raise Refused("LIVE_CALLS_NOT_CONFIRMED")
        result = await run_pilot(
            context,
            args.manifest,
            args.approval_id,
            simulated=simulated,
            environ=environ,
            statement=_statement(args.stated_utc, args.clock_source, args.operator),
        )
        _print(result)
        return STOPPED if result["summary"]["stop_reason"] else 0
    except (
        Refused,
        ManifestRefused,
        KeyFileRefused,
        BudgetRefused,
        LedgerUnavailable,
        BudgetIsolationError,
        WalletIsolationError,
        AnalysisRefused,
    ) as error:
        code = getattr(error, "code", None) or str(error)
        sys.stderr.write(f"REFUSED: {code}\n")
        return REFUSED
    except (OSError, SQLAlchemyError) as error:
        # An unreachable or failing database: fail closed, by type only.
        sys.stderr.write(f"REFUSED: DATABASE_UNREACHABLE ({type(error).__name__})\n")
        return REFUSED
    finally:
        if context is not None:
            await _close(context)


def _statement(
    stated: str | None, source: str | None, operator: str | None
) -> ClockStatement | None:
    """The operator's time statement from the command line; all three or none."""
    given = [item is not None for item in (stated, source, operator)]
    if not any(given):
        return None
    if not all(given):
        raise Refused("CLOCK_STATEMENT_INCOMPLETE: --stated-utc, --clock-source and --operator")
    assert stated is not None and source is not None and operator is not None
    try:
        moment = datetime.fromisoformat(stated.replace("Z", "+00:00"))
    except ValueError:
        raise Refused("STATED_TIME_INVALID") from None
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise Refused("STATED_TIME_NEEDS_A_TIME_ZONE")
    if not OPERATOR_NAME.fullmatch(operator):
        raise Refused("OPERATOR_NAME_INVALID")
    return ClockStatement(stated=moment.astimezone(UTC), source=source, operator=operator)


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()
