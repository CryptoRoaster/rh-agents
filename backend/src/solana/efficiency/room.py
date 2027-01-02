"""Whether there is room for a shadow run: on every place it touches, in bytes.

The reserve is not decided here. It is the one the backup keeps (`backup.config`), or what the
operator wrote for the backup where that is more: a run beside the capture must never be what
makes a backup fail or a database stop. Each place is asked by itself. They may lie on
different volumes, and much room on one says nothing about another.

What cannot be measured counts as no room. A path that is missing is not replaced by its
parent, which may be another volume. A share that hangs is not waited for: it is asked in a
thread of its own, and one that has not answered by the limit is unknown.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isnan
from pathlib import Path
from threading import Thread
from typing import Any, Final

from src.solana.backup.config import GIB, MIB, Config
from src.solana.backup.place import SETTINGS

# Every one has to be named. The first two are the data directories of PostgreSQL: of the
# databases that are read, and of the one that is written.
REQUIRED: Final = ("source", "store", "backup", "state", "logs", "temporary")
CLUSTERS: Final = ("source", "store")
# Beside the store itself: write-ahead log, indexes being built, the run's own log.
BESIDE_BYTES: Final = 1 * GIB
LIMIT_SECONDS: Final = 2.0  # for all places together
NEVER: Final = 2**62  # more than any place has


@dataclass(frozen=True)
class Reserve:
    """What stays free: the larger of the two."""

    at_least: int = Config.reserve_bytes
    percent: float = Config.reserve_percent

    def of(self, total: int) -> int:
        return max(self.at_least, int(total * self.percent / 100))


@dataclass(frozen=True)
class Place:
    name: str
    free: int | None  # bytes this user may still write; None: not known
    total: int | None
    problem: str | None = None

    def told(self, reserve: Reserve) -> dict[str, Any]:
        keep = None if self.total is None else reserve.of(self.total)
        return {
            "name": self.name, "problem": self.problem,
            "free_gib": None if self.free is None else round(self.free / GIB, 2),
            "reserve_gib": None if keep is None else round(keep / GIB, 2),
        }  # fmt: skip


def _more(own: float, value: object) -> float:
    """The stricter one. A value that is no number changes nothing; without end, none is
    enough."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or isnan(value):
        return own
    return max(own, min(value, NEVER))


def reserve(backup: Path | None) -> Reserve:
    """The backup's own, or the operator's for it where that is stricter; never a looser
    one. Without readable settings the built-in one holds."""
    own = Reserve()
    if backup is None:
        return own
    try:
        said = json.loads((backup / SETTINGS).read_text())
    except (OSError, ValueError):
        return own
    if not isinstance(said, dict):
        return own
    return Reserve(
        int(_more(own.at_least, said.get("reserve_bytes"))),
        float(_more(own.percent, said.get("reserve_percent"))),
    )


def measure(name: str, path: Path) -> Place:
    try:
        if name in CLUSTERS and not (path / "PG_VERSION").is_file():
            return Place(name, None, None, "NO_DATABASE_THERE" if path.is_dir() else "MISSING")
        facts = os.statvfs(path)
    except FileNotFoundError:
        return Place(name, None, None, "MISSING")
    except OSError:
        return Place(name, None, None, "UNREADABLE")
    return Place(name, facts.f_bavail * facts.f_frsize, facts.f_blocks * facts.f_frsize)


@dataclass(frozen=True)
class Room:
    """The places of one look. An empty one has none, and so refuses."""

    places: Sequence[Place] = ()
    reserve: Reserve = Reserve()

    def short(self, growth: int) -> str | None:
        """Why there is not enough: a place that is unknown, one below its reserve, or one
        that would be if the run still grew by `growth` bytes."""
        by_name = {p.name: p for p in self.places}
        for name in dict.fromkeys((*REQUIRED, *by_name)):
            place = by_name.get(name)
            if place is None or place.free is None or place.total is None:
                return f"ROOM_UNKNOWN:{name}"
        for what, more in (("FREE_DISK", 0), ("ROOM_FORECAST", growth)):
            for place in self.places:
                assert place.free is not None and place.total is not None
                if place.free - more < self.reserve.of(place.total):
                    return f"{what}:{place.name}"
        return None

    def told(self) -> list[dict[str, Any]]:
        return [p.told(self.reserve) for p in self.places]


_asking: dict[tuple[str, Path], Thread] = {}  # those that have not come back


def look(paths: Mapping[str, Path], limit: float = LIMIT_SECONDS) -> Room:
    """Never longer than the limit, and never a second thread for a place that hangs."""
    found: dict[str, tuple[Place, Reserve]] = {}

    def ask(name: str, path: Path) -> None:
        own = reserve(path) if name == "backup" else Reserve()
        found[name] = measure(name, path), own

    threads = {}
    for name, path in paths.items():
        before = _asking.get((name, path))
        if before is None or not before.is_alive():
            # Nothing waits for it at the end of the process either.
            threads[name] = _asking[name, path] = Thread(target=ask, args=(name, path), daemon=True)
            threads[name].start()
    until = time.monotonic() + limit
    for thread in threads.values():
        thread.join(max(0.0, until - time.monotonic()))
    told = {k: found.get(k, (Place(k, None, None, "NO_ANSWER"), Reserve())) for k in paths}
    return Room(
        tuple(place for place, _ in told.values()),
        told["backup"][1] if "backup" in told else Reserve(),
    )


__all__ = [
    "BESIDE_BYTES", "CLUSTERS", "GIB", "MIB", "REQUIRED", "Place", "Reserve", "Room", "look",
    "measure", "reserve",
]  # fmt: skip
