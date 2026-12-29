"""The operator's commands of the Market Intelligence. No network module is reachable here.

    status       activation, last pass, checkpoints
    policy       the operation's limits and their digest
    rules        classes, score and hypotheses with their digests
    migrate      creates the additive schema (touches no existing table)
    sync         one local pass over new data
    segments     recomputes the strategy segments
    simulate     compares the observation variants (reads the ledger, changes nothing)
    price        enters an attested USD reference of SOL
    freeze       fixes the segment hypotheses before any forward signal counts
    enable / disable   service | directory
    storage, storage-measure, storage-forecast, retention-simulate
                 sizes, growth and savings; read-only connections (`storagectl.py`)
    serve        the continuous evaluation; does nothing without its activation

`serve` started from here has no way to a directory. Only
`ops/market-intelligence/serve.py serve` brings one, and it is used
only while the `directory` activation is in force.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from src.solana.markets import (
    directory,
    hypotheses,
    ingest,
    measure,
    money,
    operate,
    persistence,
    rules,
    runner,
    segments,
    service,
    storage,
    storagectl,
    store,
)
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets.persistence import assert_wallet_database, read_only, wallet_url

BUDGET_URL_ENV: Final = "SOLANA_BUDGET_DATABASE_URL"
STATEMENT_TIMEOUT_MS: Final = 60_000
LOCK_TIMEOUT_MS: Final = 2_000  # it never waits long for anything the capture holds


class Refused(ValueError):
    """The command cannot run as asked."""


def engine_for(url: str) -> AsyncEngine:
    extra: dict[str, Any] = {}
    if make_url(url).drivername == "postgresql+asyncpg":
        extra["connect_args"] = {
            "timeout": 10,
            "server_settings": {
                "application_name": "market-intelligence",
                "statement_timeout": str(STATEMENT_TIMEOUT_MS),
                "lock_timeout": str(LOCK_TIMEOUT_MS),
            },
        }
    return create_async_engine(url, pool_pre_ping=True, pool_size=3, max_overflow=1, **extra)


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def parser() -> argparse.ArgumentParser:
    found = argparse.ArgumentParser(prog="marketctl", description=__doc__)
    commands = found.add_subparsers(dest="command", required=True)
    for name in ("status", "policy", "rules", "migrate", "segments"):
        commands.add_parser(name)
    sync = commands.add_parser("sync")
    sync.add_argument("--max-markets", type=int, default=10_000)
    sync.add_argument("--time-budget", type=float, default=300.0)
    simulate = commands.add_parser("simulate")
    simulate.add_argument("--runs", type=int, default=60)
    price = commands.add_parser("price")
    price.add_argument("--usd", required=True)
    price.add_argument("--at", required=True, help="UTC, ISO 8601")
    price.add_argument("--source", required=True)
    price.add_argument("--operator", required=True)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("--operator", required=True)
    freeze.add_argument("--confirm-protocol", required=True)
    enable = commands.add_parser("enable")
    enable.add_argument("part", choices=operate.PARTS)
    enable.add_argument("--operator", required=True)
    enable.add_argument("--confirm-policy", required=True)
    enable.add_argument("--day-requests", type=int, default=operate.MAX_DAY_REQUESTS)
    enable.add_argument("--terms-confirmed", action="store_true")
    enable.add_argument("--reason", default="")
    disable = commands.add_parser("disable")
    disable.add_argument("part", choices=operate.PARTS)
    disable.add_argument("--operator", required=True)
    disable.add_argument("--reason", default="")
    storagectl.add_commands(commands)
    serve = commands.add_parser("serve")
    serve.add_argument("--stop-file", type=Path)
    return found


def attested_price(args: argparse.Namespace, now: datetime) -> money.Price:
    try:
        usd, at = Decimal(args.usd), datetime.fromisoformat(args.at.replace("Z", "+00:00"))
    except (InvalidOperation, ValueError):
        raise Refused("PRICE_UNREADABLE") from None
    if not usd.is_finite() or usd <= 0:
        raise Refused("PRICE_NOT_POSITIVE")
    if at.utcoffset() is None:
        raise Refused("TIME_WITHOUT_ZONE")
    if not timedelta(0) <= now - at <= timedelta(seconds=rules.PRICE_MAX_AGE):
        raise Refused(f"PRICE_NOT_CURRENT: at most {rules.PRICE_MAX_AGE} s old")
    if not args.operator.strip() or not args.source.strip():
        raise Refused("SOURCE_AND_OPERATOR_REQUIRED")
    key = f"operator:{args.operator.strip()[:30]}:{args.source.strip()[:30]}"
    return money.Price(WRAPPED_SOL_MINT, usd, at.astimezone(UTC), now, key)


async def run(
    argv: Sequence[str],
    environ: Mapping[str, str],
    *,
    port_factory: directory.PortFactory | None = None,
) -> int:
    args = parser().parse_args(list(argv))
    if args.command == "policy":
        _print({"policy": operate.POLICY, "digest": operate.DIGEST, "rules": operate.document()})
        return 0
    if args.command == "rules":
        _print(
            {
                "rules": rules.VERSION,
                "document": rules.document(),
                "hypotheses": hypotheses.PROTOCOL,
                "hypotheses_document": hypotheses.document(),
            }
        )
        return 0
    if args.command in storagectl.COMMANDS:
        try:
            return await storagectl.run(args, environ)
        except (storage.StorageRefused, persistence.MarketSchemaError) as refused:
            _print({"refused": str(refused)})
            return 3
        except (OSError, SQLAlchemyError) as error:
            # The driver's own text may name the server: only the kind of fault is shown.
            _print({"failed": type(error).__name__})
            return 5
    engine = engine_for(wallet_url(environ))
    budget_engine: AsyncEngine | None = None
    try:
        async with engine.begin() as connection:
            await assert_wallet_database(connection)
            if args.command == "migrate":
                _print({"schema": await persistence.migrate(connection)})
                return 0
            if await persistence.schema_version(connection) != len(persistence.MIGRATIONS):
                raise Refused("MARKET_SCHEMA_NOT_CURRENT: run `migrate` first")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(UTC)
        if args.command == "status":
            async with sessions() as session:
                activation = await operate.activation(session)
                _print(
                    {
                        "policy": operate.POLICY,
                        "parts": {p: operate.state_of(activation, p) for p in operate.PARTS},
                        "activation": activation,
                        "service": await store.get_state(session, service.KEY),
                        "last_run": await store.get_state(session, runner.LAST_RUN),
                        "directory_requests_today": await operate.requests_today(session, now),
                        "hypotheses": await hypotheses.frozen(session),
                    }
                )
        elif args.command == "sync":
            report = await runner.run(
                sessions,
                now=now,
                max_markets=args.max_markets,
                time_budget_seconds=args.time_budget,
            )
            _print(report.as_dict())
        elif args.command == "segments":
            found = await segments.compute(sessions, now=now)
            async with sessions.begin() as session:
                await store.set_state(session, segments.KEY, found, now)
            _print({"at": found["at"], "version": found["version"]})
        elif args.command == "simulate":
            url = environ.get(BUDGET_URL_ENV, "").strip()
            budget = None
            if url:
                budget_engine = engine_for(url)
                read_only(budget_engine)
                budget = async_sessionmaker(budget_engine, expire_on_commit=False)
            result = await measure.report(sessions, budget, now=now, runs=args.runs)
            async with sessions.begin() as session:
                await store.set_state(session, measure.KEY, result, now)
            _print(result)
        elif args.command == "price":
            async with sessions.begin() as session:
                await ingest.store_prices(session, [attested_price(args, now)])
            _print({"stored": True, "usd": args.usd, "at": args.at, "source": args.source})
        elif args.command == "freeze":
            if args.confirm_protocol != hypotheses.PROTOCOL:
                raise Refused(f"CONFIRM_PROTOCOL: {hypotheses.PROTOCOL}")
            _print(await hypotheses.freeze(sessions, operator=args.operator, now=now))
        elif args.command in ("enable", "disable"):
            on = args.command == "enable"
            _print(
                await operate.switch(
                    sessions,
                    args.part,
                    enabled=on,
                    operator=args.operator,
                    now=now,
                    confirm=args.confirm_policy if on else "",
                    day_requests=args.day_requests if on else 0,
                    terms_confirmed=args.terms_confirmed if on else False,
                    reason=args.reason,
                )
            )
        elif args.command == "serve":
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for name in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(name, stop.set)
            ended = await service.Service(
                sessions,
                stop=stop,
                clock=lambda: datetime.now(UTC),
                port_factory=port_factory,
                stop_file=args.stop_file,
            ).run()
            _print({"ended": ended})
            if ended == "DUPLICATE":
                return 4  # no success: launchd tries again once the other one is gone
    except (
        Refused,
        operate.ActivationRefused,
        hypotheses.FreezeRefused,
        persistence.MarketSchemaError,
        runner.AlreadyRunning,
    ) as refused:
        _print({"refused": str(refused)})
        return 3
    finally:
        await engine.dispose()
        if budget_engine is not None:
            await budget_engine.dispose()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()
