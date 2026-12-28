"""Command line of the observation, the exits and the cost readings.

python -m src.solana.wallets.observectl <command>

status                    both switches, today's use, epochs, exit protocol (read only)
policy                    the observation policy and its digest
enable PART --operator NAME --confirm-policy DIGEST [--day-credits N] [--reason TEXT]
                          PART: security (at most 100 reserved credits a day) or
                          observation (at most 400). Uses the provider from then on:
                          only with the operator's explicit approval
disable PART --operator NAME [--reason TEXT]
exits-freeze --operator NAME
                          freeze the exit protocol (its forward sample begins); local
exits-run [--max-markets N] [--time-budget S]
exits-rules               the exit rules, hypotheses and digest
readings                  dashboard readings against the ledger, and what a reading
                          taken now should show (read only)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import async_sessionmaker

from src.solana.wallets.analytics.cli import _print
from src.solana.wallets.observe import operate, policy


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="observectl")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "policy", "exits-rules", "readings"):
        commands.add_parser(name)
    enable = commands.add_parser("enable")
    enable.add_argument("part", choices=operate.PARTS)
    enable.add_argument("--operator", required=True)
    enable.add_argument("--confirm-policy", required=True)
    enable.add_argument("--day-credits", type=int)
    enable.add_argument("--reason", default="")
    disable = commands.add_parser("disable")
    disable.add_argument("part", choices=operate.PARTS)
    disable.add_argument("--operator", required=True)
    disable.add_argument("--reason", default="")
    freeze = commands.add_parser("exits-freeze")
    freeze.add_argument("--operator", required=True)
    run = commands.add_parser("exits-run")
    run.add_argument("--max-markets", type=int, default=500)
    run.add_argument("--time-budget", type=float, default=120.0)
    return parser


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    from src.solana.wallets import live
    from src.solana.wallets.analytics import costmodel
    from src.solana.wallets.exits import rules as exit_rules
    from src.solana.wallets.exits import runner as exits
    from src.solana.wallets.research import runner

    args = _parser().parse_args(list(argv))
    if args.command == "policy":
        _print({"policy": policy.POLICY, "digest": policy.DIGEST, "rules": policy.document()})
        return 0
    if args.command == "exits-rules":
        _print({"protocol": exit_rules.PROTOCOL, "rules": exit_rules.document()})
        return 0
    now = datetime.now(UTC)
    context = await live._open(environ, ledger=args.command == "readings")
    try:
        sessions = context.wallet_sessions
        if args.command == "status":
            async with sessions() as session:
                protocol = await runner.protocol_row(session, exit_rules.PROTOCOL)
                _print(
                    {
                        "policy": policy.POLICY,
                        "activation": await operate.activation(sessions),
                        "days": await runner.get_state(session, "observe_days"),
                        "epochs": await operate.epochs(session),
                        "exits": {
                            "protocol": exit_rules.PROTOCOL,
                            "frozen_at": None if protocol is None else str(protocol.frozen_at),
                            "last_run": await runner.get_state(session, exits.LAST_RUN),
                        },
                    }
                )
        elif args.command in ("enable", "disable"):
            on = args.command == "enable"
            if on and args.confirm_policy != policy.DIGEST:
                raise operate.ActivationRefused(f"CONFIRM_POLICY: {policy.DIGEST}")
            _print(
                await operate.switch(
                    sessions,
                    args.part,
                    enabled=on,
                    operator=args.operator,
                    now=now,
                    reason=args.reason,
                    day_credits=args.day_credits if on else None,
                )
            )
        elif args.command == "exits-freeze":
            _print(await exits.freeze(sessions, operator=args.operator, now=now))
        elif args.command == "exits-run":
            report = await exits.run(
                sessions,
                now=now,
                max_mints=args.max_markets,
                time_budget_seconds=args.time_budget,
            )
            _print(report.as_dict())
        elif args.command == "readings":
            assert context.budget_engine is not None
            budget = async_sessionmaker(context.budget_engine, expire_on_commit=False)
            _print(await costmodel.billing_intervals(budget, now=now))
    except (operate.ActivationRefused, runner.ResearchRefused) as refused:
        _print({"refused": str(refused)})
        return 3
    finally:
        await live._close(context)
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


__all__ = ["main", "run"]
