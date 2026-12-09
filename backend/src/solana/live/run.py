"""Command line for the Solana observer.

    uv run python -m src.solana.live.run migrate
    uv run python -m src.solana.live.run fixture --duration 600 --speed 1
    uv run python -m src.solana.live.run live --duration 1800     # needs approval
    uv run python -m src.solana.live.run stop
    uv run python -m src.solana.live.run status

Every command uses `SOLANA_DISCOVERY_DATABASE_URL` (a Solana-named database
without Robinhood migration state; see `src.solana.persistence`).

`fixture` replays the labelled synthetic pump.fun stream through the live code
path; it opens no network connection. `live` is the only command that can
reach a provider, and it refuses to start unless

- `SOLANA_LIVE_OBSERVATION_APPROVAL` equals the approved order id
  (`RH_SOLANA_LIVE_OBSERVATION_01`), and
- `SOLANA_RPC_HTTP_URL` (https) and `SOLANA_RPC_WS_URL` (wss) are set.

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
from src.solana.live.fixture import FixtureHttpPort, FixtureWsPort, build_scenario
from src.solana.live.observer import Observer, ObserverConfig, ObserverMode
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


def approve_live(environ: Mapping[str, str]) -> tuple[str, str]:
    if environ.get(APPROVAL_ENV) != APPROVED_ORDER:
        raise Refused(
            f"Live observation is not approved: {APPROVAL_ENV} must be {APPROVED_ORDER}. "
            "Real provider calls need the separate budget approval."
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


async def command(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.command == "live":  # refused before any database or network is touched
        approve_live(environ)
        if not 0 < args.duration <= MAX_LIVE_DURATION:
            raise Refused(f"A live observation lasts at most {MAX_LIVE_DURATION} s in this stage")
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
    started = datetime.now(UTC)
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
    commands.add_parser("stop", help="ask a running observer to stop")
    commands.add_parser("status", help="print the cockpit status as JSON")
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
