"""Measures and simulates; prints or writes one JSON file. No store is written.

    verify   the digests of the protocols in force, and the proposed ones
    report   baseline, replay of the arrivals, S0 to S13, causal comparison, always from the
             recording up to `holdout.SEEN_UNTIL`: what came later is kept for one look

It reads `SOLANA_WALLET_DATABASE_URL`, `SOLANA_SIGNAL_DATABASE_URL` and, for connections
and credits, `SOLANA_BUDGET_DATABASE_URL`, each in read-only transactions.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from src.solana.efficiency import export, holdout, protocols, report
from src.solana.providerbudget.persistence import budget_url
from src.solana.signals.persistence import database_url
from src.solana.wallets.persistence import read_only, wallet_url

STATEMENT_MS: Final = "20000"


def engine(url: str) -> AsyncEngine:
    """Read only twice: by the session's default and by every transaction."""
    options = {"default_transaction_read_only": "on", "statement_timeout": STATEMENT_MS}
    found = create_async_engine(url, connect_args={"server_settings": options}, pool_size=1)
    read_only(found)
    return found


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="efficiency", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("verify")
    whole = commands.add_parser("report")
    whole.add_argument("--hours", type=int, default=168)
    whole.add_argument("--days", type=int, default=40, help="simulated days per scenario")
    whole.add_argument("--workers", type=int, default=4)
    whole.add_argument("--out", type=Path)
    whole.add_argument("--csv", type=Path, help="the scenarios as a table")
    args = parser.parse_args(argv)
    if args.command == "verify":
        same = protocols.unchanged()
        proposed = {k: {"id": v["id"], "state": v["state"]} for k, v in
                    protocols.proposals().items()}  # fmt: skip
        print(json.dumps({"unchanged": same, "proposed": proposed}, indent=2))
        return 0 if all(same.values()) else 1
    engines = [engine(wallet_url(environ)), engine(database_url(environ))]
    with_budget = bool(environ.get("SOLANA_BUDGET_DATABASE_URL", "").strip())
    if with_budget:
        engines.append(engine(budget_url(environ)))
    makers = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
    try:
        found = await report.everything(
            makers[0], makers[1], makers[2] if with_budget else None,
            now=holdout.SEEN_UNTIL, hours=args.hours, days=args.days,
            workers=max(1, min(args.workers, 4)),
            say=lambda text: print(text, file=sys.stderr),
        )  # fmt: skip
    finally:
        for one in engines:
            await one.dispose()
    text = json.dumps(found, indent=1, default=str, ensure_ascii=False)
    if args.out is None:
        print(text)
    else:
        with args.out.open("x") as file:  # never over an earlier one
            file.write(text)
    if args.csv is not None:
        with args.csv.open("x") as file:
            file.write(export.table(found["simulation"]))
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()
