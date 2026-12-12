"""Command line for the Solana observer.

    uv run python -m src.solana.live.run migrate
    uv run python -m src.solana.live.run fixture --duration 600 --speed 1
    uv run python -m src.solana.live.run live --duration 1800     # needs approval 01
    uv run python -m src.solana.live.run discovery-fixture --duration 120 --speed 1
    uv run python -m src.solana.live.run discovery-live --duration 4560  # needs approval 04
    uv run python -m src.solana.live.run depth-fixture --duration 260
    uv run python -m src.solana.live.run stop
    uv run python -m src.solana.live.run status
    uv run python -m src.solana.live.run budgets
    uv run python -m src.solana.live.run quality-replay [--dry-run]  # offline, a DB copy

`quality-replay` re-assesses launch and outcome quality of a recorded database
**copy** (no network module is loaded, no provider is called) and prints the
before/after report. It reads its own variable `SOLANA_REPLAY_DATABASE_URL`,
never the observer's: the database name must mark it as a copy (contain
`replay` or `copy`) and differ from `SOLANA_DISCOVERY_DATABASE_URL`. It writes
only the schema-v3 quality tables; a recording at an older schema (LIVE01 v1,
LIVE02 v2) is refused for writing, and `--dry-run` reads it inside READ ONLY
transactions instead.

Every command uses `SOLANA_DISCOVERY_DATABASE_URL` (a Solana-named database
without Robinhood migration state; see `src.solana.persistence`).

`fixture` replays the labelled synthetic pump.fun stream through the live code
path; it opens no network connection. `live` is the only command that can
reach a provider, and it refuses to start unless

- `SOLANA_LIVE_OBSERVATION_APPROVAL` equals the approved order id
  (`RH_SOLANA_LIVE_OBSERVATION_01`), and
- `SOLANA_RPC_HTTP_URL` (https) and `SOLANA_RPC_WS_URL` (wss) are set.

`discovery-live` (cost-optimised discovery) ran once, under
`RH_SOLANA_LIVE_OBSERVATION_02` (LIVE02, 2026-12-06). That approval is
**consumed** like approval 01: no further run starts under it, on any
database (a fresh database would otherwise open a fresh run budget for the
same key, multiplying one approval).

A live discovery approval is a `DiscoveryApproval`: one run, fixed in code
with everything it may do. `RH_SOLANA_LIVE_OBSERVATION_03` (LIVE03) was open
for exactly one run of at most 3600 s on `solana_discovery_live02`, with a
run budget of 1500 Helius credits and 1500 Helius requests (every attempt,
retries included), at most 5 attempts per second and 2 at a time, at most
100 reserved credits in any 300 s, only the four enrichment methods, and
PumpPortal at most 10 000 messages, 20 MB and 20 reconnects. Reaching any
of them ends the run. The approval refuses before any database or network
is touched when the key, the database name, the duration or the https URL
do not match; the run itself refuses (before anything is sent) when its
database already recorded a run under the key. That run took place on
2026-12-11, and LIVE03 is consumed: no approval is open for `discovery-live`
now, and a new run needs a new order with its own key.

`RH_SOLANA_LIVE_OBSERVATION_04` (LIVE04) is the evidence-depth collection
(`src.solana.live.depth`): one run of at most 4560 s on the fresh database
`solana_discovery_live04` (schema 4, holding no observation before), with
PumpPortal discovery for 2700 s and follow-ups of at most 1800 s per launch,
at most 60 followed launches, a run budget of 18 000 reserved Helius credits
and 6 000 requests (every attempt counted), at most 2 000 reserved credits in
any 300 s, 5 attempts per second, 2 at a time, five read methods (the four
enrichment methods and `getSignaturesForAddress`), and the first HTTP 429
ends the run. Before anything is sent it also requires: the code it runs is
the commit the operator names (`SOLANA_LIVE_CODE_SHA`, equal to `git HEAD`,
no tracked change), no other provider consumer runs on this machine, and a
claim of the approval that exists nowhere yet — a marker file on this machine
(created exclusively) and a row in the database's
`solana_depth_approval_claims` (unique key), both naming the run id, code
version, database identity, provider hosts, limits digest and duration.

Approval keys are never reused; each approval has its own run budget on top
of the Helius/PumpPortal day and month budgets in `src.solana.live.costs`.

`discovery-live --identity-file PATH` makes the observer write its own
identity (pid, process start, approval key, `RunDeadlines`) to PATH as soon as
its window starts, for `python -m src.solana.live.watchdog` (see
docs/solana-observer-watchdog.md). PATH must not exist yet; it is never
overwritten.

URLs are never printed or stored beyond scheme and host (they may carry an
API key). A run stops at its duration, on SIGINT/SIGTERM, when the stop file
appears (`stop` creates it) or when any budget limit is reached.
"""

import argparse
import asyncio
import hashlib
import json
import os
import pwd
import signal
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.solana.live.budget import BudgetLimits
from src.solana.live.codeversion import CodeVersionRefused
from src.solana.live.codeversion import code_version as _code_version
from src.solana.live.combined import (
    CombinedConfig,
    CombinedMode,
    CombinedObserver,
    CombinedRefused,
)
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.deadlines import RunDeadlines
from src.solana.live.depth import DepthConfig
from src.solana.live.depth_fixture import DepthHeliusFixturePort
from src.solana.live.fixture import FixtureHttpPort, FixtureWsPort, build_scenario
from src.solana.live.ledger import ledger_rows
from src.solana.live.observer import Observer, ObserverConfig, ObserverMode
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import HeliusFixturePort, PumpPortalFixturePort
from src.solana.live.pumpportal_fixture import build_scenario as build_discovery_scenario
from src.solana.live.state import LedgerRefused
from src.solana.live.views import Views
from src.solana.live.watchdog import (
    IdentityError,
    ProcessReader,
    check_identity_target,
    read_process,
    write_identity,
)
from src.solana.persistence import (
    MIGRATIONS,
    IsolationError,
    MigrationRefused,
    assert_isolated,
    create_engine,
    database_url,
    holds_observations,
    migrate,
    schema_version,
)

APPROVAL_ENV: Final = "SOLANA_LIVE_OBSERVATION_APPROVAL"
APPROVED_ORDER: Final = "RH_SOLANA_LIVE_OBSERVATION_01"
HTTP_URL_ENV: Final = "SOLANA_RPC_HTTP_URL"
WS_URL_ENV: Final = "SOLANA_RPC_WS_URL"
STOP_DIR: Final = Path(tempfile.gettempdir()) / f"rh-solana-observer-{os.getuid()}"
MAX_LIVE_DURATION: Final = 1_800
DISCOVERY_APPROVED_ORDER: Final = "RH_SOLANA_LIVE_OBSERVATION_02"
# The longest provider window any discovery approval may have (LIVE04: 45 min
# discovery, 30 min follow-up, 1 min margin).
MAX_DISCOVERY_LIVE_DURATION: Final = 4_560
# Approval 02's own caps for its whole lifetime (all its runs together).
LIVE02_RUN_LIMITS: Final = {
    Provider.HELIUS_FREE: PeriodLimits(credits=5_000, requests=4_000),
    Provider.PUMPPORTAL_FREE: PeriodLimits(
        credits=0, ws_messages=20_000, ws_bytes=50_000_000, reconnects=20
    ),
}
LIVE03_APPROVAL: Final = "RH_SOLANA_LIVE_OBSERVATION_03"
LIVE04_APPROVAL: Final = "RH_SOLANA_LIVE_OBSERVATION_04"


@dataclass(frozen=True)
class DiscoveryApproval:
    """One approved live discovery run, and everything it may do."""

    key: str
    database: str  # the one database the run may write (its name)
    max_duration_seconds: float
    run_limits: Mapping[Provider, PeriodLimits]  # the approval's whole budget
    allowed_methods: frozenset[str]
    helius_attempts_per_second: int
    helius_credit_rate: tuple[int, float]  # (credits, seconds), trailing window
    # The database must already hold a stopped run under this key: it names
    # the one database the approval was given for, not merely its name.
    predecessor_key: str | None = None
    # The evidence-depth collection this run carries (None: discovery only).
    depth: DepthConfig | None = None
    # The database's exact schema version, and whether it must hold no
    # observation at all before the run (a fresh database).
    schema_version: int | None = None
    fresh_database: bool = False
    # The first HTTP 429 ends the run (no retry series).
    stop_on_rate_limited: bool = False
    # No other provider consumer may run on this machine.
    exclusive: bool = False
    # The run claims the approval in its database too, bound to the code
    # version (`SOLANA_LIVE_CODE_SHA` = git HEAD), database identity, provider
    # hosts, limits and duration.
    bind_claim: bool = False


LIVE03: Final = DiscoveryApproval(
    key=LIVE03_APPROVAL,
    database="solana_discovery_live02",
    max_duration_seconds=3_600,
    run_limits=MappingProxyType(
        {
            Provider.HELIUS_FREE: PeriodLimits(credits=1_500, requests=1_500),
            Provider.PUMPPORTAL_FREE: PeriodLimits(
                credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
            ),
        }
    ),
    allowed_methods=frozenset(
        {"getMultipleAccounts", "getSignatureStatuses", "getTokenLargestAccounts", "getTransaction"}
    ),
    helius_attempts_per_second=5,
    helius_credit_rate=(100, 300.0),  # more than 20 credits a minute over 5 minutes
    predecessor_key="RH_SOLANA_LIVE_OBSERVATION_02",  # LIVE03 continues LIVE02's database
)
LIVE04: Final = DiscoveryApproval(
    key=LIVE04_APPROVAL,
    database="solana_discovery_live04",
    max_duration_seconds=4_560,
    run_limits=MappingProxyType(
        {
            Provider.HELIUS_FREE: PeriodLimits(credits=18_000, requests=6_000),
            Provider.PUMPPORTAL_FREE: PeriodLimits(
                credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
            ),
        }
    ),
    allowed_methods=frozenset(
        {
            "getMultipleAccounts",
            "getSignatureStatuses",
            "getTokenLargestAccounts",
            "getTransaction",
            "getSignaturesForAddress",
        }
    ),
    helius_attempts_per_second=5,
    helius_credit_rate=(2_000, 300.0),
    predecessor_key=None,
    depth=DepthConfig(),
    schema_version=4,
    fresh_database=True,
    stop_on_rate_limited=True,
    exclusive=True,
    bind_claim=True,
)
# Only these URL parameters may accompany an approved run's database: one
# such as `database=` or `dbname=` would connect elsewhere than the URL names.
APPROVED_URL_PARAMETERS: Final = frozenset({"host", "port"})
# One marker file per used approval, on this machine, outside any database: a
# fresh or restored database cannot reopen an approval that already ran here.
APPROVAL_MARKERS: Final = Path(".local/state/rh-solana-observer/approvals")
FIXTURE_RUN_LIMITS: Final = {
    Provider.HELIUS_FREE: PeriodLimits(credits=2_000),
    Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=5_000),
}
# The depth collection on the synthetic stream, its windows scaled to minutes.
FIXTURE_DEPTH: Final = DepthConfig(
    max_followed=6,
    discovery_seconds=40,
    follow_seconds=200,
    holder_offsets=(20, 60),
    trade_offsets=(30, 90, 180),
    curve_seconds=10,
    signature_page=20,
    tick_seconds=1,
    reserve_credits=50,
    reserve_requests=10,
)


class Refused(RuntimeError):
    """The command will not run; the message says why."""


def provider_host(url: str) -> str:
    """Scheme and host only: paths and queries may carry API keys."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or 'unknown'}"


def provider_url(environ: Mapping[str, str], name: str, scheme: str) -> str:
    value = environ.get(name, "").strip()
    parts = urlsplit(value)
    if parts.scheme != scheme or not parts.hostname or parts.username or parts.password:
        raise Refused(f"{name} must be a {scheme}:// URL with a host")
    return value


# Approval 01 was used by LIVE01 and its budget key is exhausted for good; no
# further run may start under it, whatever database is configured (a fresh
# database would otherwise open a fresh budget for the same key).
# Approval 02 (LIVE02), approval 03 (LIVE03, 2026-12-11) and approval 04
# (LIVE04, 2026-12-12, run 0dd37948-a6c7-4018-a141-f2511183bdee) likewise:
# each had its one run.
CONSUMED_APPROVALS: Final = frozenset(
    {APPROVED_ORDER, DISCOVERY_APPROVED_ORDER, LIVE03_APPROVAL, LIVE04_APPROVAL}
)
# Approvals `discovery-live` accepts now: none. LIVE03 and LIVE04 stay defined
# above as the record of what their runs were allowed to do.
DISCOVERY_APPROVALS: Final[Mapping[str, DiscoveryApproval]] = MappingProxyType({})


def approve_live(environ: Mapping[str, str]) -> tuple[str, str]:
    if environ.get(APPROVAL_ENV) in CONSUMED_APPROVALS:
        raise Refused(
            f"{environ.get(APPROVAL_ENV)} is consumed: its budget key stays exhausted and no "
            "further run starts under it. A new run needs a new, explicit approval."
        )
    if environ.get(APPROVAL_ENV) != APPROVED_ORDER:
        raise Refused(
            "Live observation is not approved: the Stage 02 observer ran only under "
            f"{APPROVED_ORDER}, which is consumed. Cost-optimised discovery runs with "
            "`discovery-live` under its own approval."
        )
    return (
        provider_url(environ, HTTP_URL_ENV, "https"),
        provider_url(environ, WS_URL_ENV, "wss"),
    )


def stop_file(directory: Path = STOP_DIR) -> Path:
    """The stop file, in a directory only this user can write (mode 0700)."""
    directory.mkdir(mode=0o700, exist_ok=True)
    status = directory.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise Refused(f"{directory} must be a directory owned by this user with mode 0700")
    return directory / "stop"


async def _database(url: str, *, require_schema: bool = True) -> async_sessionmaker:  # type: ignore[type-arg]
    engine = create_engine(url)
    async with engine.connect() as connection:
        await assert_isolated(connection)
        if require_schema and await schema_version(connection) != len(MIGRATIONS):
            raise Refused("The observation database is not migrated: run `migrate` first")
    return async_sessionmaker(engine, expire_on_commit=False)


async def _watch_stop(stop: asyncio.Event, path: Path) -> None:
    while not stop.is_set():
        if await asyncio.to_thread(path.exists):
            await asyncio.to_thread(path.unlink, missing_ok=True)
            stop.set()
            return
        await asyncio.sleep(1)


async def _observe(observer: Observer) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stop.set)
    path = stop_file()
    path.unlink(missing_ok=True)
    watcher = asyncio.create_task(_watch_stop(stop, path))
    try:
        result = await observer.run(stop)
    finally:
        watcher.cancel()
    summary = {
        "run_id": str(result.run_id),
        "mode": observer.config.mode.value,
        "stop_reason": result.stop_reason,
        "ingest": result.stats["ingest"],
        "budget": result.stats["budget"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if result.stop_reason in {"DURATION_REACHED", "STOP_REQUESTED"} else 3


REPLAY_URL_ENV: Final = "SOLANA_REPLAY_DATABASE_URL"
COPY_MARKERS: Final = ("replay", "copy")


def replay_url(environ: Mapping[str, str]) -> str:
    """The replay copy's URL: a variable of its own, a name marked as a copy,
    and never the observer's database."""
    value = database_url(environ, variable=REPLAY_URL_ENV)
    name = make_url(value).database or ""
    if not any(marker in name for marker in COPY_MARKERS):
        raise Refused(
            f"{REPLAY_URL_ENV} must name a database copy (its name contains "
            f"{' or '.join(COPY_MARKERS)}); a recording is never replayed in place"
        )
    observer = environ.get("SOLANA_DISCOVERY_DATABASE_URL", "").strip()
    try:
        same = bool(observer) and make_url(observer).database == name
    except ArgumentError:
        same = observer == value
    if same or (observer and observer == value):
        raise Refused(f"{REPLAY_URL_ENV} names the observer's own database")
    return value


async def _quality_replay(url: str, *, dry_run: bool) -> int:
    from src.solana.api import read_only
    from src.solana.live.replay import replay_report
    from src.solana.live.state import ObserverState
    from src.solana.live.views import HEARTBEAT_STALE_SECONDS

    engine = create_engine(url)
    if dry_run:
        read_only(engine)  # every transaction READ ONLY: nothing can be written
    try:
        async with engine.connect() as connection:
            await assert_isolated(connection)
            version = await schema_version(connection)
        readable = version is not None and 2 <= version <= len(MIGRATIONS)
        if not readable or (not dry_run and version != len(MIGRATIONS)):
            raise Refused(
                f"quality-replay needs schema {len(MIGRATIONS)} to store results "
                f"(found {version}); use --dry-run on an older copy, never migrate a recording"
            )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(UTC)
        runs = await ObserverState(sessions).runs(limit=1)
        if (
            runs
            and runs[0].stopped_at is None
            and ((now - runs[0].heartbeat_at).total_seconds() <= HEARTBEAT_STALE_SECONDS)
        ):
            raise Refused("An observer is writing to this database: replay only a stopped copy")
        report = await replay_report(sessions, now=now, store=not dry_run)
    finally:
        await engine.dispose()
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


def approve_discovery(
    environ: Mapping[str, str],
    approvals: Mapping[str, DiscoveryApproval] = DISCOVERY_APPROVALS,
) -> tuple[str, DiscoveryApproval]:
    """The Helius URL and the approval, or Refused: nothing is touched before."""
    given = environ.get(APPROVAL_ENV)
    if given in CONSUMED_APPROVALS:
        raise Refused(
            f"{given} is consumed: its run budget belongs to its one run and no further "
            "run starts under it, on any database. A new run needs a new, explicit approval."
        )
    approval = approvals.get(given or "")
    if approval is None:
        raise Refused(
            "Cost-optimised live discovery is not approved: no approval is open for "
            f"`discovery-live` under {given or 'no key'} ({DISCOVERY_APPROVED_ORDER} is "
            "consumed). Real provider calls need a new, separately approved order."
        )
    url = provider_url(environ, HTTP_URL_ENV, "https")
    try:
        parsed = make_url(database_url(environ))
    except ArgumentError:
        parsed = None
    if parsed is None or parsed.database != approval.database:
        raise Refused(
            f"{approval.key} is bound to the database {approval.database}: "
            "it never runs on another one"
        )
    if extra := sorted(set(parsed.query) - APPROVED_URL_PARAMETERS):
        raise Refused(
            f"{approval.key} is bound to the database {approval.database}: its URL takes "
            f"only {', '.join(sorted(APPROVED_URL_PARAMETERS))}, not {', '.join(extra)}"
        )
    return url, approval


async def check_bound_database(
    sessions: async_sessionmaker,  # type: ignore[type-arg]
    approval: DiscoveryApproval,
) -> None:
    """After connecting: the server's own database name, and the predecessor run."""
    from sqlalchemy import select, text

    from src.solana.discovery.sql import observer_runs

    async with sessions() as session:
        if session.get_bind().dialect.name == "postgresql":
            name = (await session.execute(text("select current_database()"))).scalar_one()
        else:  # SQLite (tests): the file's name
            name = Path(session.get_bind().url.database or "").stem
        if name != approval.database:
            raise Refused(
                f"{approval.key} is bound to the database {approval.database}, connected to {name}"
            )
        if approval.schema_version is not None:
            version = await schema_version(await session.connection())
            if version != approval.schema_version:
                raise Refused(
                    f"{approval.key} runs on schema {approval.schema_version} only "
                    f"(the database is at {version})"
                )
        if approval.fresh_database and await holds_observations(await session.connection()):
            raise Refused(
                f"{approval.key} runs only on a fresh database: {approval.database} "
                "already holds observations"
            )
        if approval.predecessor_key is not None:
            earlier = (
                await session.execute(
                    select(observer_runs.c.run_id).where(
                        observer_runs.c.budget_key == approval.predecessor_key,
                        observer_runs.c.stopped_at.is_not(None),
                    )
                )
            ).first()
            if earlier is None:
                raise Refused(
                    f"{approval.key} runs only on the database that holds the stopped run "
                    f"of {approval.predecessor_key}"
                )


def claim_approval(home: Path, key: str, record: Mapping[str, Any] | None = None) -> Path:
    """Mark the approval used on this machine, once (O_EXCL), or refuse."""
    directory = home / APPROVAL_MARKERS
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    status = directory.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise Refused(f"{directory} must be a directory owned by this user with mode 0700")
    path = directory / key
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise Refused(
            f"{key} was already used on this machine ({path}): an approval allows one run"
        ) from None
    with os.fdopen(descriptor, "w") as marker:
        if record is None:
            marker.write(f"{key} {datetime.now(UTC).isoformat()}\n")
        else:
            marker.write(json.dumps(dict(record), sort_keys=True, default=str) + "\n")
    return path


def code_version(environ: Mapping[str, str]) -> str:
    try:
        return _code_version(environ)
    except CodeVersionRefused as error:
        raise Refused(str(error)) from None


def limits_document(approval: DiscoveryApproval) -> dict[str, Any]:
    return {
        "key": approval.key,
        "database": approval.database,
        "max_duration_seconds": approval.max_duration_seconds,
        "run_limits": {
            provider.value: {
                name: getattr(limits, name)
                for name in ("credits", "requests", "ws_messages", "ws_bytes", "reconnects")
            }
            for provider, limits in sorted(approval.run_limits.items())
        },
        "allowed_methods": sorted(approval.allowed_methods),
        "helius_attempts_per_second": approval.helius_attempts_per_second,
        "helius_credit_rate": list(approval.helius_credit_rate),
        "depth": None if approval.depth is None else approval.depth.document(),
        "schema_version": approval.schema_version,
        "fresh_database": approval.fresh_database,
        "stop_on_rate_limited": approval.stop_on_rate_limited,
    }


def limits_digest(approval: DiscoveryApproval) -> str:
    canonical = json.dumps(limits_document(approval), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def database_identity(sessions: async_sessionmaker) -> dict[str, Any]:  # type: ignore[type-arg]
    """What names this database beyond its name (PostgreSQL); the file name on SQLite."""
    async with sessions() as session:
        if session.get_bind().dialect.name != "postgresql":
            return {"database": Path(session.get_bind().url.database or "").stem}
        row = (
            await session.execute(
                text(
                    "select current_database(), "
                    "(select oid from pg_database where datname = current_database()), "
                    "current_setting('server_version_num'), current_setting('port')"
                )
            )
        ).one()
        identity: dict[str, Any] = {
            "database": row[0],
            "oid": int(row[1]),
            "server_version_num": row[2],
            "port": row[3],
        }
    async with sessions() as session:
        try:
            system = (
                await session.execute(text("select system_identifier from pg_control_system()"))
            ).scalar_one()
            identity["system_identifier"] = str(system)
        except Exception:  # noqa: BLE001 - a role without the right: recorded as unknown
            identity["system_identifier"] = None
    return identity


def check_exclusive(own_pid: int, *, listing: str | None = None) -> None:
    """No other provider consumer (observer, launcher, wallet pilot) on this machine."""
    from src.solana.wallets.live import process_consumers

    others = process_consumers(own_pid, listing)
    if others is None:
        raise Refused("the process list cannot be read: exclusivity is not proven")
    if others:
        kinds = ", ".join(sorted({item["kind"] for item in others}))
        raise Refused(f"another provider consumer runs on this machine ({kinds})")


async def claim_in_database(
    sessions: async_sessionmaker,  # type: ignore[type-arg]
    approval: DiscoveryApproval,
    record: Mapping[str, Any],
) -> None:
    """The approval's one claim in its database (the key is unique there)."""
    from src.solana.evidence.schema_v4 import approval_claims

    try:
        async with sessions.begin() as session:
            await session.execute(
                insert(approval_claims).values(
                    approval_key=approval.key,
                    run_id=UUID(str(record["run_id"])),
                    claimed_at=datetime.fromisoformat(str(record["claimed_at"])),
                    code_version=str(record["code_version"]),
                    database_identity=dict(record["database_identity"]),
                    provider_hosts=str(record["provider_hosts"]),
                    limits_digest=str(record["limits_digest"]),
                    limits=dict(record["limits"]),
                    duration_seconds=int(record["duration_seconds"]),
                )
            )
    except IntegrityError:
        raise Refused(f"{approval.key} is already claimed in this database") from None


def check_discovery_duration(duration: float, limit: float = MAX_DISCOVERY_LIVE_DURATION) -> None:
    if not 0 < duration <= min(limit, MAX_DISCOVERY_LIVE_DURATION):
        raise Refused(
            f"A live discovery run lasts at most {min(limit, MAX_DISCOVERY_LIVE_DURATION):g} s "
            "under its approval"
        )


def check_identity_file(path: Path, *, read: ProcessReader = read_process) -> None:
    """Before the approval is claimed: the identity file can be written later."""
    try:
        check_identity_target(path, read=read)
    except IdentityError as error:
        raise Refused(f"--identity-file: {error}") from None


def identity_hook(
    path: Path, approval_key: str, *, read: ProcessReader = read_process
) -> Callable[[RunDeadlines], None]:
    """The observer's own identity, written once its deadlines are fixed."""

    def write(deadlines: RunDeadlines) -> None:
        try:
            write_identity(path, deadlines, approval_key, read=read)
        except IdentityError as error:  # before anything is opened or sent
            raise Refused(f"--identity-file: {error}") from None

    return write


async def _observe_combined(observer: CombinedObserver) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stop.set)
    path = stop_file()
    path.unlink(missing_ok=True)
    watcher = asyncio.create_task(_watch_stop(stop, path))
    try:
        result = await observer.run(stop)
    except (LedgerRefused, CombinedRefused) as error:  # refused before anything was sent
        raise Refused(str(error)) from None
    except IntegrityError:  # a second process opened the same approval at the same moment
        raise Refused("another run opened this approval at the same moment") from None
    finally:
        watcher.cancel()
    summary = {
        "run_id": str(result.run_id),
        "mode": observer.config.mode.value,
        "stop_reason": result.stop_reason,
        "claims": result.stats["claims"],
        "helius_paused": result.stats["helius_paused"],
        "gaps": len(result.stats["gaps"]),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if result.stop_reason in {"DURATION_REACHED", "STOP_REQUESTED"} else 3


async def command(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.command == "live":  # refused before any database or network is touched
        approve_live(environ)
        if not 0 < args.duration <= MAX_LIVE_DURATION:
            raise Refused(f"A live observation lasts at most {MAX_LIVE_DURATION} s in this stage")
    if args.command == "discovery-live":  # likewise refused before anything is touched
        _, approval = approve_discovery(environ)
        check_discovery_duration(args.duration, approval.max_duration_seconds)
        if approval.bind_claim:
            code_version(environ)
        if args.identity_file is not None:
            check_identity_file(args.identity_file)
    if args.command == "depth-fixture":
        if not FIXTURE_DEPTH.discovery_seconds <= args.duration <= MAX_DISCOVERY_LIVE_DURATION:
            raise Refused(
                f"depth-fixture lasts {FIXTURE_DEPTH.discovery_seconds:g}"
                f"–{MAX_DISCOVERY_LIVE_DURATION} s"
            )
        if args.identity_file is not None:
            check_identity_file(args.identity_file)
    if args.command == "quality-replay":  # its own URL: never the observer's database
        return await _quality_replay(replay_url(environ), dry_run=args.dry_run)
    url = database_url(environ)
    if args.command == "migrate":
        engine = create_engine(url)
        try:
            async with engine.begin() as connection:
                version = await migrate(connection)
        except MigrationRefused as error:
            raise Refused(str(error)) from None
        finally:
            await engine.dispose()
        print(json.dumps({"schema_version": version}))
        return 0
    if args.command == "stop":
        path = stop_file()
        path.touch()
        print(json.dumps({"stop_file": str(path)}))
        return 0
    sessions = await _database(url)
    if args.command == "status":
        print(json.dumps(await Views(sessions).status(now=datetime.now(UTC)), indent=2))
        return 0
    if args.command == "budgets":
        print(json.dumps(await ledger_rows(sessions), indent=2))
        return 0
    started = datetime.now(UTC)
    if args.command == "discovery-fixture":
        discovery = build_discovery_scenario(started, speed=args.speed)
        pumpportal = PumpPortalFixturePort(discovery)
        return await _observe_combined(
            CombinedObserver(
                CombinedConfig(
                    mode=CombinedMode.FIXTURE,
                    approval_key=f"FIXTURE-{started:%Y%m%dT%H%M%S}",
                    duration_seconds=args.duration,
                    run_limits=dict(FIXTURE_RUN_LIMITS),
                    pass_seconds=10,
                    min_reconnect_seconds=1,
                ),
                sessions=sessions,
                ws_port=pumpportal,
                ws_url=PUMPPORTAL_URL,
                http_port=HeliusFixturePort(discovery, pumpportal),
                http_url="fixture://in-process",
                provider_hosts="fixture://pumpportal+fixture://helius",
            )
        )
    if args.command == "depth-fixture":
        discovery = build_discovery_scenario(started, speed=1.0)
        pumpportal = PumpPortalFixturePort(discovery)
        return await _observe_combined(
            CombinedObserver(
                CombinedConfig(
                    mode=CombinedMode.FIXTURE,
                    approval_key=f"FIXTURE-DEPTH-{started:%Y%m%dT%H%M%S}",
                    duration_seconds=args.duration,
                    run_limits=dict(FIXTURE_RUN_LIMITS),
                    pass_seconds=10,
                    min_reconnect_seconds=1,
                    run_scope=True,
                    allowed_methods=LIVE04.allowed_methods,
                    helius_attempts_per_second=5,
                    helius_credit_rate=(2_000, 300.0),
                    stop_on_rate_limited=True,
                    depth=FIXTURE_DEPTH,
                ),
                sessions=sessions,
                ws_port=pumpportal,
                ws_url=PUMPPORTAL_URL,
                http_port=DepthHeliusFixturePort(discovery, pumpportal),
                http_url="fixture://in-process",
                provider_hosts="fixture://pumpportal+fixture://helius",
                # The watchdog's acceptance on this platform runs against a
                # fixture observer: same identity file, no provider.
                on_deadlines=None
                if args.identity_file is None
                else identity_hook(args.identity_file, f"FIXTURE-DEPTH-{started:%Y%m%dT%H%M%S}"),
            )
        )
    if args.command == "discovery-live":
        helius_url, approval = approve_discovery(environ)
        check_discovery_duration(args.duration, approval.max_duration_seconds)
        code = code_version(environ) if approval.bind_claim else None
        await check_bound_database(sessions, approval)
        if approval.exclusive:
            check_exclusive(os.getpid())
        run_id = uuid4()
        hosts = f"{provider_host(PUMPPORTAL_URL)}+{provider_host(helius_url)}"
        record: dict[str, Any] | None = None
        if approval.bind_claim:
            record = {
                "approval_key": approval.key,
                "run_id": str(run_id),
                "claimed_at": datetime.now(UTC).isoformat(),
                "code_version": code,
                "database_identity": await database_identity(sessions),
                "provider_hosts": hosts,
                "limits_digest": limits_digest(approval),
                "limits": limits_document(approval),
                "duration_seconds": int(args.duration),
            }
        # The account's own home (from the password database), not $HOME: a
        # changed environment never finds a fresh marker directory.
        claim_approval(Path(pwd.getpwuid(os.getuid()).pw_dir), approval.key, record)
        if record is not None:
            await claim_in_database(sessions, approval, record)
        from src.solana.live import net  # the only network import, after the approval

        helius = net.HttpxPort()
        try:
            return await _observe_combined(
                CombinedObserver(
                    CombinedConfig(
                        mode=CombinedMode.LIVE_OBSERVE,
                        # Its own key: a run budget (and any billing) belongs to one approval.
                        approval_key=approval.key,
                        duration_seconds=args.duration,
                        run_limits=dict(approval.run_limits),
                        stop_on_helius_exhausted=True,
                        allowed_methods=approval.allowed_methods,
                        helius_attempts_per_second=approval.helius_attempts_per_second,
                        helius_credit_rate=approval.helius_credit_rate,
                        single_run=True,
                        run_scope=True,
                        stop_on_rate_limited=approval.stop_on_rate_limited,
                        depth=approval.depth,
                    ),
                    sessions=sessions,
                    ws_port=net.WebsocketsPort(),
                    ws_url=PUMPPORTAL_URL,
                    http_port=helius,
                    http_url=helius_url,
                    provider_hosts=hosts,
                    on_deadlines=None
                    if args.identity_file is None
                    else identity_hook(args.identity_file, approval.key),
                    run_id=run_id,
                )
            )
        finally:
            await helius.aclose()
    if args.command == "fixture":
        scenario = build_scenario(started, speed=args.speed)
        ws = FixtureWsPort(scenario)
        observer = Observer(
            ObserverConfig(
                mode=ObserverMode.FIXTURE,
                budget_key=f"FIXTURE-{started:%Y%m%dT%H%M%S}",
                provider_host="fixture://in-process",
                duration_seconds=args.duration,
                idle_timeout=float(args.duration) + 60,
                pass_seconds=10,
            ),
            sessions=sessions,
            limits=BudgetLimits(),
            ws_port=ws,
            ws_url="fixture://in-process",
            http_port=FixtureHttpPort(scenario, ws),
            http_url="fixture://in-process",
        )
        return await _observe(observer)
    http_url, ws_url = approve_live(environ)
    from src.solana.live import net  # the only network import, after the approval

    http_port = net.HttpxPort()
    try:
        observer = Observer(
            ObserverConfig(
                mode=ObserverMode.LIVE_OBSERVE,
                budget_key=APPROVED_ORDER,  # one budget per approved order, never a fresh key
                provider_host=provider_host(ws_url),
                duration_seconds=args.duration,
            ),
            sessions=sessions,
            limits=BudgetLimits(),
            ws_port=net.WebsocketsPort(),
            ws_url=ws_url,
            http_port=http_port,
            http_url=http_url,
        )
        return await _observe(observer)
    finally:
        await http_port.aclose()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="python -m src.solana.live.run")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create or upgrade the observation schema")
    fixture = commands.add_parser("fixture", help="replay the labelled synthetic stream")
    fixture.add_argument("--duration", type=float, default=600)
    fixture.add_argument("--speed", type=float, default=1.0)
    live = commands.add_parser("live", help="observe a real provider (approval required)")
    live.add_argument("--duration", type=float, default=MAX_LIVE_DURATION)
    discovery_fixture = commands.add_parser(
        "discovery-fixture", help="replay the synthetic PumpPortal + Helius stream"
    )
    discovery_fixture.add_argument("--duration", type=float, default=120)
    discovery_fixture.add_argument("--speed", type=float, default=1.0)
    depth_fixture = commands.add_parser(
        "depth-fixture", help="the depth collection on the synthetic PumpPortal + Helius stream"
    )
    depth_fixture.add_argument("--duration", type=float, default=260)
    depth_fixture.add_argument(
        "--identity-file",
        type=Path,
        default=None,
        help="write this run's identity for the watchdog (a new file, mode 0600)",
    )
    discovery_live = commands.add_parser(
        "discovery-live", help="free PumpPortal discovery + selective Helius (approval 04)"
    )
    discovery_live.add_argument("--duration", type=float, default=MAX_DISCOVERY_LIVE_DURATION)
    discovery_live.add_argument(
        "--identity-file",
        type=Path,
        default=None,
        help="write this run's identity for the watchdog (a new file, mode 0600)",
    )
    commands.add_parser("stop", help="ask a running observer to stop")
    commands.add_parser("status", help="print the cockpit status as JSON")
    commands.add_parser("budgets", help="print the provider day/month/run budgets as JSON")
    replay = commands.add_parser(
        "quality-replay", help="re-assess data quality of a recorded database copy (offline)"
    )
    replay.add_argument("--dry-run", action="store_true", help="read only, store nothing")
    return root


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return asyncio.run(command(args, environ if environ is not None else os.environ))
    except (Refused, IsolationError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
