"""Commands of the shared provider budget ledger. No command calls a provider.

    uv run python -m src.solana.providerbudget.cli migrate
    uv run python -m src.solana.providerbudget.cli init --label L --confirm-new-ledger
    uv run python -m src.solana.providerbudget.cli status

The ledger database comes from `SOLANA_BUDGET_DATABASE_URL` (PostgreSQL; its
name must contain `solana` and `budget`, and never `wallet`, `copy` or
`replay`); `status` also needs `SOLANA_BUDGET_LEDGER_ID`, the id `init`
printed, and refuses when the database holds a different ledger.

There is deliberately **no** command to issue or activate an approval: an
approval is a decision recorded by the order that grants it, not by this
tool. `init` creates the ledger once; a second `init` on the same database is
refused (a ledger is never re-created or reset).
Exit code 2: refused; 0: done.
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.providerbudget.ledger import BudgetRefused, SharedBudget, init_ledger
from src.solana.providerbudget.persistence import (
    BudgetIsolationError,
    LedgerUnavailable,
    assert_budget_database,
    budget_url,
    migrate,
    pinned_ledger,
    schema_version,
)

REFUSED = 2


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.providerbudget.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    init = commands.add_parser("init")
    init.add_argument("--label", required=True)
    init.add_argument("--confirm-new-ledger", action="store_true", required=True)
    commands.add_parser("status")
    args = parser.parse_args(argv)
    engine = None
    try:
        engine = create_async_engine(budget_url(environ), pool_pre_ping=True)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await assert_budget_database(connection)
            if args.command == "migrate":
                await migrate(connection)
                _print({"budget_schema_version": await schema_version(connection)})
                return 0
            if await schema_version(connection) is None:
                raise LedgerUnavailable("The ledger schema is missing: run `migrate` first")
        if args.command == "init":
            ledger_id = await init_ledger(sessions, label=args.label, now=datetime.now(UTC))
            _print({"ledger_id": str(ledger_id), "pin_with": "SOLANA_BUDGET_LEDGER_ID"})
            return 0
        budget = SharedBudget(sessions, ledger_id=pinned_ledger(environ))
        _print(await budget.status())
        return 0
    except (BudgetIsolationError, LedgerUnavailable, BudgetRefused, ValueError) as error:
        sys.stderr.write(f"REFUSED: {error}\n")
        return REFUSED
    finally:
        if engine is not None:
            await engine.dispose()


def main() -> None:
    import os

    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()
