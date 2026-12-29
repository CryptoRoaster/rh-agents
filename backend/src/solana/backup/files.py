"""A data set of files: collected, checked for secrets, packed with an index.

A file is read once, up to the size it had when it was opened: a journal that grows
meanwhile is kept as a prefix, and one replaced meanwhile is kept as it was.
"""

from __future__ import annotations

import fnmatch
import gzip
import hashlib
import json
import os
import stat
import tarfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from glob import glob
from pathlib import Path
from typing import Any, BinaryIO, Final

from src.solana.backup import sensitive
from src.solana.backup.config import Dataset, expand

SECRET: Final = "SKIPPED_SECRET"
DATA_DIRECTORY: Final = "SKIPPED_DATA_DIRECTORY"  # a server's own files: only a dump is consistent
LINK: Final = "SKIPPED_LINK"
SPECIAL: Final = "SKIPPED_NOT_A_FILE"


class FileFailed(RuntimeError):
    """A file could not be read as it was."""


@dataclass
class Collection:
    files: list[Path] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    bytes: int = 0


def shown(path: Path) -> str:
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def _refuse(error: OSError) -> None:
    raise error


def collect(dataset: Dataset) -> Collection:
    found = Collection()

    def excluded(path: Path) -> bool:
        return any(
            fnmatch.fnmatch(path.name, item) or fnmatch.fnmatch(str(path), str(Path(item)))
            for item in dataset.exclude
        )

    def add(path: Path) -> None:
        if excluded(path) or path in seen:
            return
        seen.add(path)
        facts = path.lstat()
        if stat.S_ISLNK(facts.st_mode):
            found.skipped.append({"name": shown(path), "state": LINK})
        elif not stat.S_ISREG(facts.st_mode):
            found.skipped.append({"name": shown(path), "state": SPECIAL})
        elif sensitive.named(path.name):
            found.skipped.append({"name": shown(path), "state": SECRET})
        else:
            found.files.append(path)
            found.bytes += facts.st_size

    seen: set[Path] = set()
    for item in dataset.paths:
        pattern = str(expand(item))
        matches = sorted(glob(pattern)) if any(c in pattern for c in "*?[") else [pattern]
        matches = [match for match in matches if os.path.lexists(match)]
        if not matches:
            found.missing.append(item)
        for match in matches:
            path = Path(match)
            if path.is_symlink() or not path.is_dir():
                add(path)
                continue
            for base, directories, names in os.walk(path, onerror=_refuse):
                here = Path(base)
                if "PG_VERSION" in names:
                    found.skipped.append({"name": shown(here), "state": DATA_DIRECTORY})
                    directories.clear()
                    continue
                links = [name for name in directories if (here / name).is_symlink()]
                directories[:] = sorted(
                    name for name in directories if name not in links and not excluded(here / name)
                )
                for name in sorted([*names, *links]):
                    add(here / name)
    return found


class _Reading:
    """Exactly `size` bytes of a file, hashed on the way."""

    def __init__(self, handle: BinaryIO, size: int, watch: Callable[[], None]) -> None:
        self.handle, self.rest, self.watch = handle, size, watch
        self.digest = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        self.watch()
        block = self.handle.read(self.rest if size < 0 else min(size, self.rest))
        self.rest -= len(block)
        self.digest.update(block)
        return block


def create(path: Path) -> BinaryIO:
    """A new file that only its owner can read; never an existing one."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def pack(found: Collection, archive: Path, index: Path, watch: Callable[[], None]) -> int:
    """Writes the archive and its index; the number of files it holds."""
    listed: list[dict[str, Any]] = []
    with (
        create(archive) as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, filename="", mtime=0) as packed,
        tarfile.open(fileobj=packed, mode="w|", format=tarfile.PAX_FORMAT) as tar,
    ):
        for path in found.files:
            try:
                handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")
            except FileNotFoundError:
                found.missing.append(shown(path))
                continue
            with handle:
                facts = os.fstat(handle.fileno())
                if sensitive.found_in(handle, facts.st_size, watch):
                    found.skipped.append({"name": shown(path), "state": SECRET})
                    continue
                handle.seek(0)
                member = tarfile.TarInfo(str(path).lstrip("/"))
                member.size, member.mtime = facts.st_size, int(facts.st_mtime)
                member.mode = facts.st_mode & 0o700
                reading = _Reading(handle, facts.st_size, watch)
                tar.addfile(member, reading)
                if reading.rest:
                    raise FileFailed(f"FILE_SHRANK: {shown(path)}")
                listed.append({
                    "path": member.name, "bytes": member.size, "sha256": reading.digest.hexdigest(),
                })  # fmt: skip
    with create(index) as out:
        out.write(json.dumps({"files": listed}, ensure_ascii=False, indent=1).encode())
    return len(listed)


def unpack(archive: Path, index: Path, into: Path, watch: Callable[[], None]) -> dict[str, Any]:
    """Extracts into an empty directory and compares every file with the index."""
    into.mkdir(mode=0o700, parents=True)
    listed = json.loads(index.read_text())["files"]
    with tarfile.open(archive, mode="r:gz") as tar:
        for member in tar:
            watch()
            tar.extract(member, into, filter="data")
    wrong = [item["path"] for item in listed if not _same(into / item["path"], item, watch)]
    there = sum(len(names) for _, _, names in os.walk(into))
    return {"files": len(listed), "extracted": there, "different": wrong[:20]}


def _same(path: Path, item: dict[str, Any], watch: Callable[[], None]) -> bool:
    return path.is_file() and digest(path, watch) == item["sha256"]


def digest(path: Path, watch: Callable[[], None] = lambda: None) -> str:
    found = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(4 * 1024 * 1024):
            watch()
            found.update(block)
    return found.hexdigest()


def empty(path: Path) -> bool:
    return path.stat().st_size == 0


def sync(paths: Sequence[Path]) -> None:
    """To the disk, files before the directories that name them."""
    for path in paths:
        handle = os.open(path, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)
