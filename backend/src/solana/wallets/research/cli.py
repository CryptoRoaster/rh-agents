"""Command line of the strategy research (local; never a provider, never an order).

python -m src.solana.wallets.researchctl <command>

status                    activation, last runs, progress (read only)
import-evidence           security readings and observation intervals of the
                          recorded pilots (local files) into the wallet memory
freeze --operator NAME    freeze the current rules (the forward sample begins)
run [--max-markets N] [--time-budget S]
                          one research pass (needs a frozen protocol)
enable --operator NAME [--reason TEXT] [--max-markets N] [--time-budget S]
       [--interval S]     the audited activation of the automatic cycle
disable --operator NAME [--reason TEXT]
audit-follower [--store] [--wallet ADDRESS ...]
                          what the existing follower simulation compares
rules                     the current rule set and its digest
"""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from src.solana.wallets.analytics.cli import _print


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="researchctl")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "import-evidence", "rules"):
        commands.add_parser(name)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("--operator", required=True)
    run = commands.add_parser("run")
    run.add_argument("--max-markets", type=int, default=20_000)
    run.add_argument("--time-budget", type=float, default=600.0)
    enable = commands.add_parser("enable")
    enable.add_argument("--operator", required=True)
    enable.add_argument("--reason", default="")
    enable.add_argument("--max-markets", type=int, default=500)
    enable.add_argument("--time-budget", type=int, default=60)
    enable.add_argument("--interval", type=int, default=900)
    disable = commands.add_parser("disable")
    disable.add_argument("--operator", required=True)
    disable.add_argument("--reason", default="")
    audit = commands.add_parser("audit-follower")
    audit.add_argument("--store", action="store_true")
    audit.add_argument("--wallet", action="append", default=[])
    return parser


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    from src.solana.papertrading import root as pilot_root
    from src.solana.wallets import live
    from src.solana.wallets.research import evidence, follower, operate, rules, runner, views

    args = _parser().parse_args(list(argv))
    if args.command == "rules":
        _print({"protocol": rules.PROTOCOL, "rules": rules.document()})
        return 0
    now = datetime.now(UTC)
    context = await live._open(environ, ledger=False)
    try:
        sessions = context.wallet_sessions
        if args.command == "status":
            await runner.require_schema(sessions)
            async with sessions() as session:
                _print({"protocol": rules.PROTOCOL, **await views.status(session, now)})
        elif args.command == "import-evidence":
            await runner.require_schema(sessions)
            _print(await evidence.import_pilots(sessions, pilot_root(environ), now=now))
        elif args.command == "freeze":
            _print(await runner.freeze(sessions, operator=args.operator, now=now))
        elif args.command == "run":
            report = await runner.run(
                sessions,
                now=now,
                max_mints=args.max_markets,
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
                    max_markets=args.max_markets,
                    time_budget_seconds=args.time_budget,
                    interval_seconds=args.interval,
                )
            )
        elif args.command == "disable":
            _print(
                await operate.disable(sessions, operator=args.operator, now=now, reason=args.reason)
            )
        elif args.command == "audit-follower":
            document = await follower.audit(sessions, now=now, wallets=args.wallet)
            if args.store:
                async with sessions.begin() as session:
                    await runner.set_state(session, "follower_audit", document, now)
            _print(document)
    except (operate.ActivationRefused, runner.ResearchRefused) as refused:
        _print({"refused": str(refused)})
        return 3
    finally:
        await live._close(context)
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run(__import__("sys").argv[1:], os.environ)))


__all__ = ["main", "run"]
