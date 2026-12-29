"""Operator commands of the local backups. None of them deletes or restarts anything.

check           whether a run could start: tools, access, place, space
run             one backup of what is due (or of --only)
verify          the checksums of one backup
restore-check   restores one backup into a new server in an empty directory
status          what the dashboard shows; ends with 1 unless the state is good
retention       what a retention rule would keep: a preview
announce        tells the display whether the schedule is installed
calendar        the schedule as launchd wants it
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

from src.solana.backup import config as settings
from src.solana.backup import files, forecast, place, restore, run, status, tools

# What a caller, launchd's log or a monitor, can tell apart.
DONE, FAILED, REFUSED, SUSPENDED, BUSY = 0, 1, 2, 3, 4
OUTCOME = {"OK": DONE, "NOTHING_DUE": DONE, run.SUSPENDED: SUSPENDED, "RUNNING": DONE}


def calendar(config: settings.Config) -> str:
    return "".join(
        f"<dict><key>Hour</key><integer>{hour}</integer>"
        f"<key>Minute</key><integer>{config.minute}</integer></dict>"
        for hour in config.hours
    )


async def _command(arguments: argparse.Namespace, config: settings.Config) -> tuple[Any, int]:
    if arguments.command == "check":
        found = await run.check(config)
        return found, DONE if found["ready"] else FAILED
    if arguments.command == "run":
        found = await run.backup(config, only=arguments.only)
        return found, OUTCOME.get(found["state"], FAILED)
    if arguments.command == "verify":
        found = await asyncio.to_thread(restore.verify, config.target, arguments.id)
        return found, DONE if found["valid"] else FAILED
    if arguments.command == "restore-check":
        found = await restore.restore_check(config, arguments.id, arguments.into)
        return found, DONE if found["state"] == restore.PASSED else FAILED
    if arguments.command == "announce":
        return await run.announce(config, run.Seams(), installed=arguments.installed == "yes"), DONE
    good, _, _ = await asyncio.to_thread(place.backups, config.target)
    return forecast.retention(good), DONE


async def _interruptible(arguments: argparse.Namespace, config: settings.Config) -> tuple[Any, int]:
    task = asyncio.ensure_future(_command(arguments, config))
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(name, task.cancel)
    return await task


def main(values: list[str]) -> int:
    arguments = parse(values)
    os.umask(0o077)
    try:
        config = settings.load(arguments.config)
        if arguments.command == "calendar":
            print(calendar(config))
            return DONE
        if arguments.command == "status":
            found: Any = status.read_status(config.target, datetime.now(UTC))
            print(json.dumps(found, ensure_ascii=False, indent=2))
            print(status.in_words(found), file=sys.stderr)
            return DONE if found["state"] in ("OK", "RUNNING") else FAILED
        found, code = asyncio.run(_interruptible(arguments, config))
    except place.Locked as error:
        print(json.dumps({"refused": str(error)}))
        return BUSY
    except (settings.ConfigRefused, tools.ToolFailed) as error:
        print(json.dumps({"refused": str(error)}, ensure_ascii=False))
        return REFUSED
    except (OSError, files.FileFailed) as error:
        print(json.dumps({"failed": run.error_text(error)}, ensure_ascii=False))
        return FAILED
    except asyncio.CancelledError:
        print(json.dumps({"failed": "INTERRUPTED"}))
        return FAILED
    print(json.dumps(found, ensure_ascii=False, indent=2))
    return code


def parse(values: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.solana.backup", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )  # fmt: skip
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "run", "verify", "restore-check", "status", "retention", "announce",
                 "calendar"):  # fmt: skip
        own = commands.add_parser(name)
        own.add_argument("--config", type=Path, required=True)
        if name == "run":
            own.add_argument("--only", action="append", default=[], metavar="DATASET")
        if name in ("verify", "restore-check"):
            own.add_argument("id")
        if name == "restore-check":
            own.add_argument("--into", type=Path, required=True)
        if name == "announce":
            own.add_argument("--installed", choices=("yes", "no"), required=True)
    return parser.parse_args(values)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
