"""Offline commands of the wallet memory. No command calls a provider or a network.

    uv run python -m src.solana.wallets.cli migrate
    uv run python -m src.solana.wallets.cli import-observation --label LIVE02 [--dry-run]
    uv run python -m src.solana.wallets.cli import-external --dataset solrpds --file F --label L
    uv run python -m src.solana.wallets.cli summary
    uv run python -m src.solana.wallets.cli cost-model [--known-wallets N]
    uv run python -m src.solana.wallets.cli pilot-cost-model
    uv run python -m src.solana.wallets.cli build-queue --limit N --sample N --seed S
    uv run python -m src.solana.wallets.cli analysis
    uv run python -m src.solana.wallets.cli funding ADDRESS
    uv run python -m src.solana.wallets.cli external-summary
    uv run python -m src.solana.wallets.cli retract-external --source-key K --reason R --actor A

No command here runs a provider analysis: `WalletAnalyzer` needs a provider
port and a live approval, which only a separately authorised order supplies.

The wallet database comes from `SOLANA_WALLET_DATABASE_URL` (name must contain
`solana` and `wallet`); an observation copy to import from comes from
`SOLANA_WALLET_SOURCE_DATABASE_URL` (name must contain `copy` or `replay`) and
is read only through READ ONLY transactions. `--dry-run` reads the source and
reports what an import would contain without opening the wallet database.
Exit code 2: refused (isolation, limits, schema); 0: done.
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.solana.persistence import IsolationError
from src.solana.wallets.address import AddressError, canonical
from src.solana.wallets.external import (
    ExternalRefused,
    external_summary,
    import_external,
    retract_import,
)
from src.solana.wallets.importer import (
    ImportRefused,
    import_observation,
    read_source,
    source_identity,
)
from src.solana.wallets.persistence import (
    WalletIsolationError,
    WalletSchemaTooNew,
    assert_source_copy,
    assert_wallet_database,
    create_engine,
    migrate,
    read_only,
    schema_version,
    source_url,
    wallet_url,
)
from src.solana.wallets.priority import build_queue
from src.solana.wallets.views import WalletViews

REFUSED = 2
MAX_QUEUE = 1000


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


async def _wallet_sessions(environ: Mapping[str, str]) -> tuple[Any, async_sessionmaker[Any]]:
    engine = create_engine(wallet_url(environ))
    async with engine.begin() as connection:
        await assert_wallet_database(connection)
        await migrate(connection)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _source_sessions(environ: Mapping[str, str]) -> tuple[Any, async_sessionmaker[Any], str]:
    url = source_url(environ)
    engine = create_engine(url)
    read_only(engine)
    async with engine.connect() as connection:
        await connection.begin()
        await assert_source_copy(connection)
        from src.solana.persistence import assert_isolated

        await assert_isolated(connection)
        await connection.rollback()
    return engine, async_sessionmaker(engine, expire_on_commit=False), str(make_url(url).database)


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.wallets.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    observation = commands.add_parser("import-observation")
    observation.add_argument("--label", required=True)
    observation.add_argument("--dry-run", action="store_true")
    external = commands.add_parser("import-external")
    external.add_argument("--dataset", required=True, choices=["solrpds"])
    external.add_argument("--file", required=True, type=Path)
    external.add_argument("--label", required=True)
    external.add_argument("--max-rows", type=int, default=1000)
    external.add_argument(
        "--fixture", action="store_true", help="the file is a synthetic test fixture"
    )
    commands.add_parser("summary")
    imported = commands.add_parser(
        "import-trades", help="recorded stream journals -> wi_trades (offline, resumable)"
    )
    imported.add_argument("--root", type=Path, default=None)
    imported.add_argument("--journal", type=Path, action="append", default=[])
    imported.add_argument("--batch-lines", type=int, default=500)
    imported.add_argument("--max-batches", type=int, default=None)
    commands.add_parser("trade-summary")
    cost = commands.add_parser("cost-model")
    cost.add_argument("--known-wallets", type=int, default=0)
    commands.add_parser("pilot-cost-model")
    queue = commands.add_parser("build-queue")
    queue.add_argument("--limit", type=int, required=True)
    queue.add_argument("--sample", type=int, default=0)
    queue.add_argument("--seed", required=True)
    commands.add_parser("analysis")
    funding = commands.add_parser("funding")
    funding.add_argument("address")
    commands.add_parser("external-summary")
    retract = commands.add_parser("retract-external")
    retract.add_argument("--source-key", required=True)
    retract.add_argument("--reason", required=True)
    retract.add_argument("--actor", required=True)
    args = parser.parse_args(argv)
    if args.command == "cost-model":
        from src.solana.wallets.costs import scenarios

        _print(scenarios(known_wallets=args.known_wallets))
        return 0
    if args.command == "pilot-cost-model":
        from src.solana.wallets.costs import pilot_scenarios

        _print(pilot_scenarios())
        return 0
    now = datetime.now(UTC)
    engines: list[Any] = []
    try:
        if args.command == "migrate":
            engine, _ = await _wallet_sessions(environ)
            engines.append(engine)
            async with engine.connect() as connection:
                _print({"wallet_schema_version": await schema_version(connection)})
            return 0
        if args.command == "import-trades":
            from src.solana.wallets.trades import (
                find_journals,
                import_journals,
                report_document,
            )

            root = args.root or Path(
                environ.get("SOLANA_PAPER_PILOT_ROOT")
                or Path.home() / ".local/share/rh-solana-intelligence"
            )
            paths = [path.resolve() for path in args.journal] or find_journals(root)
            engine, sessions = await _wallet_sessions(environ)
            engines.append(engine)
            reports = await import_journals(
                sessions,
                paths,
                batch_lines=args.batch_lines,
                max_batches=args.max_batches,
            )
            _print(report_document(reports))
            return 0 if all(not r.status.startswith("REFUSED") for r in reports) else REFUSED
        if args.command == "trade-summary":
            engine, sessions = await _wallet_sessions(environ)
            engines.append(engine)
            _print(await WalletViews(sessions).trade_summary())
            return 0
        if args.command == "import-observation":
            source_engine, source_sessions, database = await _source_sessions(environ)
            engines.append(source_engine)
            if args.dry_run:
                source = await read_source(source_sessions, now=now, limits=_limits())
                spec = source_identity(source, args.label, database)
                _print(
                    {
                        "dry_run": True,
                        "source_key": spec.source_key,
                        "schema_version": source.version,
                        "launches": len(source.launches),
                        "trades": len(source.trades),
                        "claims": len(source.claims),
                        "snapshots": len(source.snapshots),
                        "windows": len(source.windows),
                    }
                )
                return 0
            engine, wallet_sessions = await _wallet_sessions(environ)
            engines.append(engine)
            report = await import_observation(
                source_sessions, wallet_sessions, label=args.label, now=now, database=database
            )
            _print(report.as_json())
            return 0
        if args.command == "import-external":
            engine, wallet_sessions = await _wallet_sessions(environ)
            engines.append(engine)
            result = await import_external(
                wallet_sessions,
                dataset=args.dataset,
                path=args.file,
                label=args.label,
                now=now,
                max_rows=args.max_rows,
                fixture=args.fixture,
            )
            _print(result)
            return 0
        if args.command == "build-queue":
            if not 0 <= args.limit <= MAX_QUEUE or not 0 <= args.sample <= MAX_QUEUE:
                raise ImportRefused(f"Queue sizes are 0..{MAX_QUEUE}")
            engine, wallet_sessions = await _wallet_sessions(environ)
            engines.append(engine)
            batch, chosen = await build_queue(
                wallet_sessions, now=now, limit=args.limit, sample_size=args.sample, seed=args.seed
            )
            _print(
                {
                    "batch_id": str(batch),
                    "queued": len(chosen),
                    "comparison_sample": sum(item.comparison_sample for item in chosen),
                    "entries": [
                        {
                            "address": item.address,
                            "priority": item.priority,
                            "reasons": item.reasons,
                        }
                        for item in chosen
                    ],
                }
            )
            return 0
        if args.command == "retract-external":
            engine, wallet_sessions = await _wallet_sessions(environ)
            engines.append(engine)
            count = await retract_import(
                wallet_sessions, args.source_key, reason=args.reason, actor=args.actor, at=now
            )
            _print({"source_key": args.source_key, "rows_retracted": count})
            return 0
        engine = create_engine(wallet_url(environ))
        read_only(engine)
        engines.append(engine)
        async with engine.connect() as connection:
            await assert_wallet_database(connection)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        views = WalletViews(sessions)
        if args.command == "analysis":
            _print(await views.analysis_summary())
        elif args.command == "funding":
            _print(await views.funding(canonical(args.address)))
        elif args.command == "external-summary":
            async with sessions() as session:
                _print(await external_summary(session))
        else:
            _print(await views.summary(now=now))
        return 0
    except (
        WalletIsolationError,
        WalletSchemaTooNew,
        IsolationError,
        ImportRefused,
        ExternalRefused,
        AddressError,
    ) as error:
        sys.stderr.write(f"REFUSED: {error}\n")
        return REFUSED
    finally:
        for engine in engines:
            await engine.dispose()


def _limits() -> Any:
    from src.solana.wallets.importer import ImportLimits

    return ImportLimits()


def main() -> None:
    import os

    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()
