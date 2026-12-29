"""Operator commands of the Signal Intelligence. None of them asks a provider.

migrate            create the signal store's schema
status             what is there, what is active
run                one pass over what is new
evaluate           one pass, with the evaluation in any case
freeze             freeze the hypotheses D and E: their forward sample begins
activate / revoke  the permanent passive observation
serve              the service itself; it ends unless it is activated
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from src.solana.signals import operate, persistence, runner, service
from src.solana.signals.contracts import plain
from src.solana.wallets.persistence import wallet_url


def _now() -> datetime:
    return datetime.now(UTC)


async def _status(store: runner.Sessions) -> dict[str, Any]:
    async with store() as session:
        why = await persistence.usable(session)
        if why is not None:
            return {"state": why}
        active = operate.state_of(await operate.activation(session))
        beat = await runner.get_state(session, service.KEY)
        return {
            "state": service.health(beat, active, _now()),
            "activation": active,
            "policy": operate.POLICY,
            "digest": operate.DIGEST,
            "service": beat,
            "last_run": await runner.get_state(session, runner.LAST),
            "hypotheses": await runner.frozen(session),
        }


async def _serve(store: runner.Sessions, source: runner.Sessions, stop_file: str | None) -> str:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(name, stop.set)
    path = None if stop_file is None else Path(stop_file)
    return await service.Service(store, source, stop=stop, clock=_now, stop_file=path).run()


async def main(arguments: argparse.Namespace) -> int:
    engine = persistence.create_engine(persistence.database_url())
    reading = None
    try:
        if arguments.command == "migrate":
            async with engine.begin() as connection:
                found: Any = {"schema": await persistence.migrate(connection)}
        else:
            async with engine.connect() as connection:
                await persistence.assert_signal_database(connection)
            store = async_sessionmaker(engine, expire_on_commit=False)
            if arguments.command in ("run", "evaluate", "serve"):
                reading = persistence.source_engine(wallet_url())
                source = async_sessionmaker(reading, expire_on_commit=False)
                if arguments.command == "serve":
                    found = {"ended": await _serve(store, source, arguments.stop_file)}
                else:
                    async with runner.single(store) as held:
                        report = await runner.run(
                            store, source, now=_now(), max_mints=arguments.markets,
                            evaluate=True if arguments.command == "evaluate" else None,
                            alive=held,
                        )  # fmt: skip
                    found = report.as_dict()
            elif arguments.command == "freeze":
                found = await runner.freeze(store, operator=arguments.operator, now=_now())
            elif arguments.command in ("activate", "revoke"):
                found = await operate.switch(
                    store, enabled=arguments.command == "activate", operator=arguments.operator,
                    now=_now(), confirm=arguments.confirm, reason=arguments.reason,
                )  # fmt: skip
            else:
                found = await _status(store)
    except (runner.Refused, operate.ActivationRefused, persistence.SignalIsolationError) as error:
        print(json.dumps({"refused": str(error)}, ensure_ascii=False))
        return 2
    finally:
        await engine.dispose()
        if reading is not None:
            await reading.dispose()
    print(json.dumps(plain(found), ensure_ascii=False, indent=2))
    # A service kept out by a pass by hand is to be started again, not to stay away.
    return 3 if isinstance(found, dict) and found.get("ended") == "DUPLICATE" else 0


def parse(values: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m src.solana.signals")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("migrate", "status", "run", "evaluate", "freeze", "activate", "revoke", "serve"):
        own = commands.add_parser(name)
        if name in ("run", "evaluate"):
            own.add_argument("--markets", type=int, default=runner.MAX_MINTS)
        if name in ("freeze", "activate", "revoke"):
            own.add_argument("--operator", required=True)
        if name in ("activate", "revoke"):
            own.add_argument("--confirm", default="")
            own.add_argument("--reason", default="")
        if name == "serve":
            own.add_argument("--stop-file", default=os.environ.get("SOLANA_SIGNAL_STOP_FILE"))
    return parser.parse_args(values)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(parse(sys.argv[1:]))))
