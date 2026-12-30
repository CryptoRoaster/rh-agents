"""The programs a backup starts: fixed paths, no shell, a time limit, low priority.

PostgreSQL's own (`pg_dump`, `pg_restore`, and for a restore check `initdb` and
`pg_ctl`) come from the configured directory and must have the configured major
version. Besides them only `mount`, `diskutil` and `git` are asked, read-only.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import plistlib
import re
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from src.solana.backup import sensitive
from src.solana.live.codeversion import GIT_BINARIES, REPOSITORY

MOUNT_BINARIES: Final = ("/sbin/mount", "/usr/bin/mount", "/bin/mount")
DISKUTIL: Final = "/usr/sbin/diskutil"
GENTLE: Final = (
    ("/usr/sbin/taskpolicy", "-d", "throttle"),  # macOS: disk access yields to everyone
    ("/usr/bin/ionice", "-c", "3"),  # Linux: likewise
    ("/usr/bin/nice", "-n", "10"),
)
NETWORK_TYPES: Final = re.compile(r"smb|cifs|nfs|afp|webdav|sshfs|fuse|ftp|9p", re.I)
POLL_SECONDS: Final = 1.0
_MOUNT: Final = re.compile(
    r"^(?P<device>.+?) on (?P<at>.+?)(?: type (?P<type>\S+))? \((?P<o>.*)\)$"
)


class ToolFailed(RuntimeError):
    """A program is missing, has another version, failed or took too long."""


@dataclass(frozen=True)
class Mount:
    device: str
    at: str
    kind: str
    local: bool


def environment(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """No variable of this process reaches a program: no PG* setting, no key."""
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C", **(extra or {})}


def _there(*programs: str) -> str | None:
    return next((item for item in programs if Path(item).is_file()), None)


async def _end(process: asyncio.subprocess.Process) -> None:
    for name in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, name)
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
            return
        except TimeoutError:
            continue


async def call(
    argv: Sequence[str],
    *,
    seconds: float,
    watch: Callable[[], None] | None = None,
    gentle: bool = False,
    extra: Mapping[str, str] | None = None,
) -> str:
    """The program's output. `watch` is asked every second and ends it by raising."""
    first = [part for item in GENTLE if gentle and _there(item[0]) for part in item]
    name = Path(argv[0]).name
    try:
        process = await asyncio.create_subprocess_exec(
            *first, *argv,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=environment(extra),
            start_new_session=True, umask=0o077,
        )  # fmt: skip
    except OSError as error:
        raise ToolFailed(f"TOOL_NOT_STARTED: {name}: {type(error).__name__}") from None
    talk = asyncio.create_task(process.communicate())
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    try:
        while not talk.done():
            await asyncio.wait({talk}, timeout=min(POLL_SECONDS, max(0.0, end - loop.time())))
            if watch is not None:
                watch()
            if not talk.done() and loop.time() >= end:
                raise ToolFailed(f"TOOL_TIMEOUT: {name} after {seconds:.0f} s")
    except BaseException:
        await _end(process)
        talk.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await talk
        raise
    out, err = talk.result()
    if process.returncode != 0:
        said = sensitive.redacted(" ".join(err.decode("utf-8", "replace").split()))
        raise ToolFailed(f"TOOL_FAILED: {name} ended with {process.returncode}: {said[:300]}")
    return out.decode("utf-8", "replace")


async def postgres(directory: Path, major: int, *names: str) -> dict[str, str]:
    """The versions of the named tools; refused unless each has the major version."""
    found = {}
    for name in names:
        program = directory / name
        if not program.is_file():
            raise ToolFailed(f"TOOL_MISSING: {program}")
        said = await call([str(program), "--version"], seconds=20)
        match = re.search(r"\(PostgreSQL\) (\d+)(\S*)", said)
        if match is None or int(match[1]) != major:
            raise ToolFailed(f"TOOL_VERSION: {program} is not PostgreSQL {major}")
        found[name] = match[1] + match[2]
    return found


def parse_mounts(said: str, platform: str = sys.platform) -> list[Mount]:
    found = []
    for line in said.splitlines():
        match = _MOUNT.match(line)
        if match is None:
            continue
        options = [item.strip() for item in match["o"].split(",")]
        kind = match["type"] or options[0]
        local = NETWORK_TYPES.search(kind) is None
        if platform == "darwin":
            local = local and "local" in options
        found.append(Mount(match["device"], match["at"], kind, local))
    return found


async def mounts() -> list[Mount]:
    program = _there(*MOUNT_BINARIES)
    return [] if program is None else parse_mounts(await call([program], seconds=20))


def mount_of(path: Path, known: Sequence[Mount]) -> Mount | None:
    """The file system that holds `path` (or will, once it exists)."""
    real = Path(os.path.realpath(path))
    holding = [item for item in known if real.is_relative_to(item.at)]
    return max(holding, key=lambda item: len(item.at), default=None)


async def physical(mount: Mount | None) -> frozenset[str]:
    """The physical disks behind a file system; empty when that is not provable."""
    match = re.match(r"/dev/(disk\d+)", mount.device) if mount is not None else None
    if match is None or _there(DISKUTIL) is None:
        return frozenset()
    try:
        said = await call([DISKUTIL, "info", "-plist", f"/dev/{match[1]}"], seconds=30)
        facts = plistlib.loads(said.encode())
        stores = facts.get("APFSPhysicalStores") or [{"APFSPhysicalStore": match[1]}]
        names = [re.match(r"disk\d+", str(item["APFSPhysicalStore"])) for item in stores]
    except (ToolFailed, plistlib.InvalidFileException, ValueError, KeyError, TypeError):
        return frozenset()
    return frozenset(item[0] for item in names if item is not None)


async def commit() -> dict[str, object]:
    """The commit this code is at, and whether tracked files differ from it."""
    git = _there(*GIT_BINARIES)
    if git is None:
        return {"commit": None, "changed": None}
    base = [git, "-C", str(REPOSITORY)]
    quiet = {"GIT_OPTIONAL_LOCKS": "0"}
    try:
        head = await call([*base, "rev-parse", "HEAD"], seconds=20, extra=quiet)
        rest = [*base, "status", "--porcelain", "--untracked-files=no"]
        changed = await call(rest, seconds=60, extra=quiet)
    except ToolFailed:
        return {"commit": None, "changed": None}
    return {"commit": head.strip(), "changed": bool(changed.strip())}
