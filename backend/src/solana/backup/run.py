"""One backup run: checked first, complete or not at all, never deleting anything."""

from __future__ import annotations

import asyncio
import os
import platform
import threading
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from src.solana.backup import database, files, place, tools
from src.solana.backup.config import MIB, Config, ConfigRefused, Dataset, expand

CONSISTENCY: Final = (
    "Each database has its own snapshot; there is no common moment across databases.",
    "Files are read one after the other, each up to its size when opened; the last line "
    "of a growing journal may be incomplete.",
    "Roles, their rights and the server configuration are not part of a database dump.",
)
REDUNDANCY: Final = {
    True: "Same physical disk as the sources: protects against mistakes and damaged "
    "databases, not against the loss of the disk or the machine.",
    False: "Another physical disk than the sources.",
}
OK: Final = "OK"
FAILED: Final = "FAILED"
SUSPENDED: Final = "SUSPENDED_LOW_SPACE"
RUNNING: Final = "RUNNING"
FAULTS: Final = (
    database.DatabaseFailed, files.FileFailed, tools.ToolFailed, ConfigRefused, OSError,
)  # fmt: skip


class LowSpace(RuntimeError):
    """Going on would leave less than the reserve."""


class Interrupted(RuntimeError):
    """The run took too long or was told to end."""


Dump = Callable[[Dataset, Config, Path, Callable[[], None]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Seams:
    """What touches the machine: replaced in the tests, and only there."""

    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    space: Callable[[Path], place.Space] = place.space
    mounts: Callable[[], Awaitable[list[tools.Mount]]] = tools.mounts
    physical: Callable[[tools.Mount | None], Awaitable[frozenset[str]]] = tools.physical
    commit: Callable[[], Awaitable[dict[str, object]]] = tools.commit
    versions: Callable[[Config], Awaitable[dict[str, str]]] = lambda config: tools.postgres(
        config.tools, config.postgres_major, "pg_dump", "pg_restore"
    )
    size: Callable[[Dataset, Config], Awaitable[int]] = database.size_of
    dump: Dump = database.dump


def error_text(error: BaseException) -> str:
    if isinstance(error, PermissionError):
        return f"NOT_PERMITTED: {files.shown(Path(str(error.filename)))}"
    if isinstance(error, OSError):
        return f"FILE_SYSTEM: {type(error).__name__}: {error.strerror}"
    return str(error) or type(error).__name__


async def same_disk(config: Config, mounts: Sequence[tools.Mount], seams: Seams) -> bool:
    """True unless every source is proven to lie on another physical disk."""
    target = await seams.physical(tools.mount_of(config.target, mounts))
    if not target:
        return True
    for item in config.datasets:
        places = [expand(p) for p in item.paths]
        if item.kind == "postgres":
            places = [Path(str(item.database().query["host"]))]
        for path in places:
            disks = await seams.physical(tools.mount_of(path, mounts))
            if not disks or disks & target:
                return True
    return False


def settings(config: Config, *, shared: bool, installed: bool | None = None) -> dict[str, Any]:
    """What the display needs without the configuration."""
    before = place.read(config.target / place.SETTINGS) or {}
    return {
        "format": place.FORMAT,
        "hours": list(config.hours),
        "minute": config.minute,
        "overdue_hours": config.overdue_hours,
        "reserve_bytes": config.reserve_bytes,
        "reserve_percent": config.reserve_percent,
        "same_disk": shared,
        "installed": bool(before.get("installed")) if installed is None else installed,
    }


async def announce(config: Config, seams: Seams, *, installed: bool) -> dict[str, Any]:
    """Tells the display that the schedule is, or is no longer, installed."""
    mounts = await seams.mounts()
    place.check(config, config.target, mounts)
    place.prepare(config.target)
    shared = await same_disk(config, mounts, seams)
    value = settings(config, shared=shared, installed=installed)
    place.write(config.target / place.SETTINGS, value)
    return value


def plan(
    config: Config, only: Sequence[str], now: datetime
) -> tuple[list[Dataset], list[dict[str, Any]]]:
    """What is to be saved now, and for the rest the newest valid backup that holds it."""
    good, _, _ = place.backups(config.target)
    held: dict[str, dict[str, Any]] = {}
    for value in good:
        for entry in value["datasets"]:
            if place.holder(config.target, entry) is not None:
                held[entry["key"]] = entry
    due, rest = [], []
    for item in config.datasets:
        entry = held.get(item.key)
        taken = None if entry is None else place.moment(entry.get("taken_at"))
        # A daily run starts at the same hour, not at the same second.
        slack = min(item.every_hours / 10, 3)
        old = taken is None or (
            item.every_hours > 0 and now - taken >= timedelta(hours=item.every_hours - slack)
        )
        if item.key in only if only else old:
            due.append(item)
        elif entry is not None:
            rest.append({**entry, **_about(item), "status": "REFERENCED"})
        else:
            rest.append({**_about(item), "status": "NOT_HELD"})
    return due, rest


def _about(item: Dataset) -> dict[str, Any]:
    return {
        "key": item.key, "name": item.name, "kind": item.kind, "modules": list(item.modules),
        "every_hours": item.every_hours, "depends_on": list(item.depends_on),
    }  # fmt: skip


async def _estimate(due: Sequence[Dataset], config: Config, seams: Seams) -> int:
    """An upper bound of what will be written: the sizes before compression."""
    total = 16 * MIB
    for item in due:
        if item.kind == "postgres":
            total += await seams.size(item, config)
        else:
            total += (await asyncio.to_thread(files.collect, item)).bytes
    return total


async def _save_files(
    item: Dataset, directory: Path, watch: Callable[[], None], now: datetime
) -> dict[str, Any]:
    found = await asyncio.to_thread(files.collect, item)
    names = [f"{item.key}.tar.gz", f"{item.key}.index.json"]
    count = await asyncio.to_thread(
        files.pack, found, directory / names[0], directory / names[1], watch
    )
    if not count:
        raise files.FileFailed(f"NO_FILES: {item.key}")
    return {
        "taken_at": now.isoformat(), "rows": count, "raw_bytes": found.bytes,
        "skipped": found.skipped, "missing": found.missing, "files": names,
        "database": None, "schema_versions": {},
    }  # fmt: skip


async def backup(
    config: Config, *, only: Sequence[str] = (), seams: Seams | None = None
) -> dict[str, Any]:
    seams = seams or Seams()
    if unknown := set(only) - {item.key for item in config.datasets}:
        raise ConfigRefused(f"UNKNOWN_DATASET: {', '.join(sorted(unknown))}")
    mounts = await seams.mounts()
    place.check(config, config.target, mounts)
    place.prepare(config.target)
    waited = 0.0
    while True:
        try:
            with place.locked(config.target):
                return await _locked(config, only, seams, mounts)
        except place.Locked:
            if waited >= config.lock_wait_seconds:
                raise
            await asyncio.sleep(5)
            waited += 5


async def _locked(
    config: Config, only: Sequence[str], seams: Seams, mounts: Sequence[tools.Mount]
) -> dict[str, Any]:
    started = seams.clock()
    name = place.identifier(started)
    due, entries = plan(config, only, started)
    if not due:
        return {"state": "NOTHING_DUE", "id": None}
    attempt: dict[str, Any] = {
        "id": name, "started_at": started.isoformat(), "finished_at": None, "state": RUNNING,
        "error": None, "pid": os.getpid(),
        "deadline_at": (started + timedelta(seconds=config.run_seconds + 60)).isoformat(),
    }  # fmt: skip
    place.write(config.target / place.ATTEMPT, attempt)
    directory = config.target / f"{name}{place.INCOMPLETE}"
    stopped = threading.Event()
    done: list[str] = []

    def watch() -> None:
        if stopped.is_set():
            raise Interrupted("INTERRUPTED: the run was told to end")
        if seams.clock() - started > timedelta(seconds=config.run_seconds):
            raise Interrupted(f"RUN_TIMEOUT: more than {config.run_seconds:.0f} s")
        now = seams.space(config.target)
        if now.free < place.reserve(config, now.total):
            raise LowSpace("LOW_SPACE: the reserve was reached during the run")

    def finish(state: str, error: str | None, **more: Any) -> dict[str, Any]:
        attempt.update(
            state=state, error=error, finished_at=seams.clock().isoformat(), pid=None, **more
        )
        if state != OK and directory.is_dir():
            place.write(directory / place.FAILURE, {**attempt, "saved": done})
        place.write(config.target / place.ATTEMPT, attempt)
        place.append(config.target / place.ATTEMPTS, attempt)
        return attempt

    try:
        shared = await same_disk(config, mounts, seams)
        place.write(config.target / place.SETTINGS, settings(config, shared=shared))
        needs_tools = any(item.kind == "postgres" for item in due)
        versions = await seams.versions(config) if needs_tools else {}
        estimate = await _estimate(due, config, seams)
        there = seams.space(config.target)
        keep = place.reserve(config, there.total)
        if there.free - estimate < keep:
            raise LowSpace(
                f"LOW_SPACE: {there.free // MIB} MiB free, up to {estimate // MIB} MiB needed, "
                f"{keep // MIB} MiB stay reserved"
            )
        directory.mkdir(mode=0o700)
        for item in due:
            watch()
            begun = seams.clock()
            if item.kind == "postgres":
                facts = await seams.dump(item, config, directory, watch)
            else:
                facts = await _save_files(item, directory, watch, begun)
            saved = await asyncio.to_thread(database.hashed, directory, facts["files"], watch)
            entries.append({
                **_about(item), "status": "SAVED", "held_by": name, **facts, "files": saved,
                "bytes": sum(entry["bytes"] for entry in saved),
                "seconds": round((seams.clock() - begun).total_seconds(), 1),
            })  # fmt: skip
            done.append(item.key)
        order = [item.key for item in config.datasets]
        entries.sort(key=lambda entry: order.index(entry["key"]))
        manifest = {
            "format": place.FORMAT,
            "id": name,
            "status": "COMPLETE",
            "started_at": started.isoformat(),
            "finished_at": seams.clock().isoformat(),
            "code": await seams.commit(),
            "runtime": {"python": platform.python_version(), "system": platform.platform()},
            "tools": versions,
            "bytes": sum(e["bytes"] for e in entries if e["status"] == "SAVED"),
            "datasets": entries,
            "consistency": list(CONSISTENCY),
            "redundancy": {"same_disk": shared, "text": REDUNDANCY[shared]},
            "restore_check": {"state": "NOT_CHECKED_WHEN_WRITTEN", "recorded_in": place.CHECKS},
        }
        place.write(directory / place.MANIFEST, manifest)
        files.sync([directory])
        final = config.target / name
        if final.exists():
            raise ConfigRefused(f"BACKUP_EXISTS: {name}")
        os.rename(directory, final)
        files.sync([config.target])
    except LowSpace as error:
        return finish(SUSPENDED, str(error))
    except (*FAULTS, Interrupted) as error:
        return finish(FAILED, error_text(error))
    except asyncio.CancelledError:
        stopped.set()
        finish(FAILED, "INTERRUPTED: the run was told to end")
        raise
    except BaseException as error:
        stopped.set()
        finish(FAILED, f"UNEXPECTED: {type(error).__name__}")
        raise
    return finish(OK, None, bytes=manifest["bytes"], saved=done)


async def check(config: Config, seams: Seams | None = None) -> dict[str, Any]:
    """Whether a run could start now. Reads only, and creates nothing."""
    seams = seams or Seams()
    problems: list[str] = []
    found: dict[str, Any] = {}
    mounts = await seams.mounts()
    try:
        place.check(config, config.target, mounts)
        if config.target.exists():
            place.prepare(config.target)
        found["same_disk"] = await same_disk(config, mounts, seams)
        found["tools"] = await seams.versions(config)
    except FAULTS as error:
        problems.append(error_text(error))
    estimate = 16 * MIB
    for item in config.datasets:
        try:
            size = await _estimate([item], config, seams) - 16 * MIB
        except FAULTS as error:
            problems.append(error_text(error))
            continue
        found.setdefault("datasets", {})[item.key] = size
        estimate += size
    there = seams.space(config.target)
    keep = place.reserve(config, there.total)
    if there.free - estimate < keep:
        problems.append("LOW_SPACE: a full run would reach the reserve")
    return {
        "ready": not problems, "problems": problems, "target": str(config.target), **found,
        "estimate_bytes": estimate, "free_bytes": there.free, "reserve_bytes": keep,
    }  # fmt: skip


def without_waiting(config: Config) -> Config:
    return replace(config, lock_wait_seconds=0.0)
