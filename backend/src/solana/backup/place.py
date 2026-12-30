"""The target directory: its layout, its lock, and what in it counts as valid.

    <target>/<id>/manifest.json, *.dump, *.tar.gz   one complete backup
    <target>/<id>.incomplete/                       a run that did not finish
    <target>/settings.json                          schedule and reserve, for the display
    <target>/attempt.json, attempts.jsonl           the last run, all runs
    <target>/restore-checks.jsonl                   all restore checks

Files that are replaced are the small ones of this list. Nothing removes a backup.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from src.solana.backup.config import Config, ConfigRefused, expand
from src.solana.backup.tools import Mount, mount_of

FORMAT: Final = "rh-intelligence-backup/1"
MANIFEST: Final = "manifest.json"
SETTINGS: Final = "settings.json"
ATTEMPT: Final = "attempt.json"
ATTEMPTS: Final = "attempts.jsonl"
CHECKS: Final = "restore-checks.jsonl"
FAILURE: Final = "failure.json"
LOCK: Final = ".lock"
INCOMPLETE: Final = ".incomplete"
ID: Final = re.compile(r"\d{8}T\d{6}Z")


class Locked(RuntimeError):
    """A run or a restore check holds the lock."""


@dataclass(frozen=True)
class Space:
    free: int
    total: int


def space(path: Path) -> Space:
    """What this user may still write on the file system that will hold `path`."""
    while not path.exists():
        path = path.parent
    facts = os.statvfs(path)
    return Space(facts.f_bavail * facts.f_frsize, facts.f_blocks * facts.f_frsize)


def reserve(config: Config, total: int) -> int:
    return max(config.reserve_bytes, int(total * config.reserve_percent / 100))


def in_worktree(path: Path) -> bool:
    real = Path(os.path.realpath(path))
    return any((item / ".git").exists() for item in (real, *real.parents))


def check(config: Config, path: Path, mounts: Sequence[Mount]) -> None:
    """Refuses a place where a backup, or a restored copy, must not lie."""
    real = Path(os.path.realpath(path))
    if in_worktree(real):
        raise ConfigRefused(f"INSIDE_A_GIT_WORKTREE: {path}")
    mount = mount_of(real, mounts)
    if mount is None:
        raise ConfigRefused(f"FILE_SYSTEM_UNKNOWN: {path}")
    if not mount.local and not config.allow_network:
        raise ConfigRefused(f"NETWORK_FILE_SYSTEM: {path} ({mount.kind})")
    for item in config.datasets:
        named = [expand(p) for p in item.paths]
        if item.kind == "postgres":
            named.append(Path(str(item.database().query["host"])))
        for source in named:
            if real.is_relative_to(os.path.realpath(source)):
                raise ConfigRefused(f"INSIDE_A_SOURCE: {path} ({item.key})")


def private(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def prepare(target: Path) -> None:
    """The private directory; one that others can read is refused, not changed."""
    private(target)
    facts = target.stat()
    if stat.S_IMODE(facts.st_mode) & 0o077 or facts.st_uid != os.getuid():
        raise ConfigRefused(f"TARGET_NOT_PRIVATE: {target} (needs mode 700 and this owner)")


@contextlib.contextmanager
def locked(target: Path) -> Iterator[None]:
    """One run or restore check at a time. The kernel frees it if the process dies."""
    handle = os.open(target / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Locked("LOCKED: a backup or a restore check is running") from None
        yield
    finally:
        os.close(handle)


def write(path: Path, value: Any) -> None:
    """In one step: a reader sees the old or the new content, never a part."""
    fresh = path.with_name(f".{path.name}.{os.getpid()}")
    handle = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(fresh, path)


def append(path: Path, value: Any) -> None:
    line = (json.dumps(value, ensure_ascii=False) + "\n").encode()
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(handle, line)
        os.fsync(handle)
    finally:
        os.close(handle)


def read(path: Path) -> dict[str, Any] | None:
    """A JSON object, or None where there is none that can be read."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def lines(path: Path) -> list[dict[str, Any]]:
    try:
        said = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return []
    found = []
    for line in said:
        with contextlib.suppress(ValueError):
            value = json.loads(line)
            if isinstance(value, dict):
                found.append(value)
    return found


def moment(value: Any) -> datetime | None:
    try:
        found = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return found if found.tzinfo is not None else None


def identifier(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def valid(value: dict[str, Any] | None, name: str) -> bool:
    """A manifest this code understands, complete, and of the directory it lies in."""
    return (
        value is not None
        and value.get("format") == FORMAT
        and value.get("status") == "COMPLETE"
        and value.get("id") == name
        and moment(value.get("finished_at")) is not None
        and isinstance(value.get("datasets"), list)
        and all(isinstance(d, dict) and isinstance(d.get("key"), str) for d in value["datasets"])
    )


def backups(target: Path) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """The valid manifests by age, the unreadable ones and the incomplete runs."""
    good: list[dict[str, Any]] = []
    bad: list[str] = []
    incomplete: list[str] = []
    for path in sorted(target.iterdir()):
        name = path.name
        if name.endswith(INCOMPLETE) and ID.fullmatch(name.removesuffix(INCOMPLETE)):
            incomplete.append(name)
        elif ID.fullmatch(name) and path.is_dir():
            value = read(path / MANIFEST)
            if value is not None and valid(value, name):
                good.append(value)
            else:
                bad.append(name)
    return good, bad, incomplete


def holder(target: Path, entry: dict[str, Any]) -> Path | None:
    """The directory whose files an entry stands for, if they are still there."""
    if entry.get("status") not in ("SAVED", "REFERENCED"):
        return None
    base = target / str(entry.get("held_by"))
    for item in entry.get("files") or []:
        path = base / str(item.get("name"))
        if not path.is_file() or path.stat().st_size != item.get("bytes"):
            return None
    return base
