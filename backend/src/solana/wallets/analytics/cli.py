"""Command line of the wallet intelligence analytics (local; never a provider).

python -m src.solana.wallets.analyticsctl <command>

status                    activation, last runs, counts (read only)
run [--max-wallets N] [--time-budget S] [--now ISO]
                          one analytics pass (writes the analytics tables)
enable --operator NAME [--reason TEXT] [--max-wallets N] [--time-budget S]
       [--interval S]     the audited activation of the automatic cycle
disable --operator NAME [--reason TEXT]
cost-model [--since ISO] [--until ISO] [--dashboard-delta N] [--no-store]
                          the cost model from the ledger (read only) and the
                          measured items; stored for the dashboard unless --no-store
cost-status               the reservation model in use, its evidence (read only)
cost-enable --operator NAME --confirm-model VERSION [--reason TEXT]
                          reserve the calibrated cost per history call in the
                          permanent operation: only with the operator's explicit
                          approval, refused unless a dashboard reading supports it
cost-disable --operator NAME [--reason TEXT]
contract                  the agents' read-only data contract
benchmark --wallets N     an isolated SYNTHETIC benchmark (no database)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any


def _json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_json(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _print(value: Any) -> None:
    import sys

    sys.stdout.write(json.dumps(_json(value), indent=1, sort_keys=True, default=str) + "\n")


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="analyticsctl")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    run = commands.add_parser("run")
    run.add_argument("--max-wallets", type=int, default=1500)
    run.add_argument("--time-budget", type=float, default=120.0)
    run.add_argument("--now")
    enable = commands.add_parser("enable")
    enable.add_argument("--operator", required=True)
    enable.add_argument("--reason", default="")
    enable.add_argument("--max-wallets", type=int, default=1500)
    enable.add_argument("--time-budget", type=int, default=120)
    enable.add_argument("--interval", type=int, default=900)
    disable = commands.add_parser("disable")
    disable.add_argument("--operator", required=True)
    disable.add_argument("--reason", default="")
    cost = commands.add_parser("cost-model")
    cost.add_argument("--since")
    cost.add_argument("--until")
    cost.add_argument("--dashboard-delta", type=int)
    cost.add_argument("--no-store", action="store_true")
    commands.add_parser("cost-status")
    for name in ("cost-enable", "cost-disable"):
        tariff_switch = commands.add_parser(name)
        tariff_switch.add_argument("--operator", required=True)
        tariff_switch.add_argument("--reason", default="")
        if name == "cost-enable":
            tariff_switch.add_argument("--confirm-model", required=True)
    commands.add_parser("contract")
    bench = commands.add_parser("benchmark")
    bench.add_argument("--wallets", type=int, default=10_000)
    bench.add_argument("--trades-per-wallet", type=int, default=12)
    return parser


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    from src.solana.wallets import live
    from src.solana.wallets.analytics import costmodel, operate, tariff, views
    from src.solana.wallets.analytics import runner as rn

    args = _parser().parse_args(list(argv))
    if args.command == "benchmark":
        from src.solana.wallets.analytics import benchmark

        _print(benchmark.run(args.wallets, trades_per_wallet=args.trades_per_wallet))
        return 0
    now = datetime.now(UTC)
    context = await live._open(environ, ledger=args.command.startswith("cost-"))
    try:
        sessions = context.wallet_sessions
        if args.command == "status":
            _print(
                {
                    "activation": await operate.activation(sessions),
                    "overview": {
                        k: v
                        for k, v in (await views.overview(sessions, now=now)).items()
                        if k in ("figures", "watch_states", "last_run", "stale", "rules")
                    },
                }
            )
        elif args.command == "run":
            report = await rn.run(
                sessions,
                now=_time(args.now) or now,
                trigger="CLI",
                max_wallets=args.max_wallets,
                time_budget_seconds=args.time_budget,
            )
            _print(report.as_dict())
        elif args.command == "enable":
            _print(
                await operate.enable(
                    sessions,
                    operator=args.operator,
                    now=now,
                    reason=args.reason,
                    max_wallets=args.max_wallets,
                    time_budget_seconds=args.time_budget,
                    interval_seconds=args.interval,
                )
            )
        elif args.command == "disable":
            _print(
                await operate.disable(sessions, operator=args.operator, now=now, reason=args.reason)
            )
        elif args.command in ("cost-status", "cost-enable", "cost-disable"):
            from sqlalchemy.ext.asyncio import async_sessionmaker

            ledger = async_sessionmaker(context.budget_engine, expire_on_commit=False)
            if args.command != "cost-status":
                await tariff.switch(
                    sessions,
                    ledger,
                    enabled=args.command == "cost-enable",
                    operator=args.operator,
                    now=now,
                    confirm_model=getattr(args, "confirm_model", ""),
                    reason=args.reason,
                )
            good, why, basis = await tariff.evidence(sessions, ledger, now=now)
            _print(
                {
                    "activation": await tariff.activation(sessions),
                    "evidence": {"supported": good, "reason": why, "reading": basis},
                    "calibrated": costmodel.CALIBRATED.as_dict(),
                }
            )
        elif args.command == "cost-model":
            from sqlalchemy.ext.asyncio import async_sessionmaker

            assert context.budget_engine is not None
            budget = async_sessionmaker(context.budget_engine, expire_on_commit=False)
            _print(
                await costmodel.refresh(
                    sessions,
                    budget,
                    now=now,
                    since=_time(args.since),
                    until=_time(args.until),
                    dashboard_delta=args.dashboard_delta,
                    store=not args.no_store,
                )
            )
        elif args.command == "contract":
            _print(await views.contract(sessions, now=now))
    except (operate.ActivationRefused, rn.AnalyticsRefused, tariff.TariffRefused) as refused:
        _print({"refused": str(refused)})
        return 3
    finally:
        await live._close(context)
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run(__import__("sys").argv[1:], os.environ)))


__all__ = ["main", "run"]
