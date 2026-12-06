"""Command line for the Solana observer.

    uv run python -m src.solana.live.run migrate
    uv run python -m src.solana.live.run fixture --duration 600 --speed 1
    uv run python -m src.solana.live.run live --duration 1800     # needs approval 01
    uv run python -m src.solana.live.run discovery-fixture --duration 120 --speed 1
    uv run python -m src.solana.live.run discovery-live --duration 3600  # needs approval 02
    uv run python -m src.solana.live.run stop
    uv run python -m src.solana.live.run status
    uv run python -m src.solana.live.run budgets

Every command uses `SOLANA_DISCOVERY_DATABASE_URL` (a Solana-named database
without Robinhood migration state; see `src.solana.persistence`).

`fixture` replays the labelled synthetic pump.fun stream through the live code
path; it opens no network connection. `live` is the only command that can
reach a provider, and it refuses to start unless

- `SOLANA_LIVE_OBSERVATION_APPROVAL` equals the approved order id
  (`RH_SOLANA_LIVE_OBSERVATION_01`), and
- `SOLANA_RPC_HTTP_URL` (https) and `SOLANA_RPC_WS_URL` (wss) are set.

`discovery-live` (cost-optimised discovery) refuses to start unless

- `SOLANA_LIVE_OBSERVATION_APPROVAL` equals `RH_SOLANA_LIVE_OBSERVATION_02`,
- `SOLANA_RPC_HTTP_URL` (https, Helius) is set; the PumpPortal URL is fixed
  (`wss://pumpportal.fun/api/data`, no API key) and only the two free
  subscriptions are ever sent.

Approval 01's key stays exhausted and is never reused; approval 02 has its
own run budget (`LIVE02_RUN_LIMITS`) on top of the Helius/PumpPortal day and
month budgets in `src.solana.live.costs`.

URLs are never printed or stored beyond scheme and host (they may carry an
API key). A run stops at its duration, on SIGINT/SIGTERM, when the stop file
appears (`stop` creates it) or when any budget limit is reached.
"""

import argparse
import asyncio
import json
import os
import signal
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import async_sessionmaker

from src.solana.live.budget import BudgetLimits
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.fixture import FixtureHttpPort, FixtureWsPort, build_scenario
from src.solana.live.ledger import ledger_rows
from src.solana.live.observer import Observer, ObserverConfig, ObserverMode
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import HeliusFixturePort, PumpPortalFixturePort
from src.solana.live.pumpportal_fixture import build_scenario as build_discovery_scenario
from src.solana.live.views import Views
from src.solana.persistence import (
    MIGRATIONS,
    IsolationError,
    assert_isolated,
    create_engine,
    database_url,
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
MAX_DISCOVERY_LIVE_DURATION: Final = 3_600
# Approval 02's own caps for its whole lifetime (all its runs together).
LIVE02_RUN_LIMITS: Final = {
    Provider.HELIUS_FREE: PeriodLimits(credits=5_000, requests=4_000),
    Provider.PUMPPORTAL_FREE: PeriodLimits(
        credits=0, ws_messages=20_000, ws_bytes=50_000_000, reconnects=20
    ),
}
FIXTURE_RUN_LIMITS: Final = {
    Provider.HELIUS_FREE: PeriodLimits(credits=2_000),
    Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=5_000),
}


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
CONSUMED_APPROVALS: Final = frozenset({APPROVED_ORDER})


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


def approve_discovery(environ: Mapping[str, str]) -> str:
    if environ.get(APPROVAL_ENV) != DISCOVERY_APPROVED_ORDER:
        raise Refused(
            f"Cost-optimised live discovery is not approved: {APPROVAL_ENV} must be "
            f"{DISCOVERY_APPROVED_ORDER}. Real provider calls need that separate approval."
        )
    return provider_url(environ, HTTP_URL_ENV, "https")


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
        approve_discovery(environ)
        if not 0 < args.duration <= MAX_DISCOVERY_LIVE_DURATION:
            raise Refused(
                f"A live discovery run lasts at most {MAX_DISCOVERY_LIVE_DURATION} s in this stage"
            )
    url = database_url(environ)
    if args.command == "migrate":
        engine = create_engine(url)
        try:
            async with engine.begin() as connection:
                version = await migrate(connection)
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
    if args.command == "discovery-live":
        helius_url = approve_discovery(environ)
        from src.solana.live import net  # the only network import, after the approval

        helius = net.HttpxPort()
        try:
            return await _observe_combined(
                CombinedObserver(
                    CombinedConfig(
                        mode=CombinedMode.LIVE_OBSERVE,
                        approval_key=DISCOVERY_APPROVED_ORDER,
                        duration_seconds=args.duration,
                        run_limits=dict(LIVE02_RUN_LIMITS),
                    ),
                    sessions=sessions,
                    ws_port=net.WebsocketsPort(),
                    ws_url=PUMPPORTAL_URL,
                    http_port=helius,
                    http_url=helius_url,
                    provider_hosts=f"{provider_host(PUMPPORTAL_URL)}+{provider_host(helius_url)}",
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
    discovery_live = commands.add_parser(
        "discovery-live", help="free PumpPortal discovery + selective Helius (approval 02)"
    )
    discovery_live.add_argument("--duration", type=float, default=MAX_DISCOVERY_LIVE_DURATION)
    commands.add_parser("stop", help="ask a running observer to stop")
    commands.add_parser("status", help="print the cockpit status as JSON")
    commands.add_parser("budgets", help="print the provider day/month/run budgets as JSON")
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
