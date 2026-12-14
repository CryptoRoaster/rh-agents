"""The continuous pilot's observer side: ladder driver, evidence snapshots, status file.

`src.solana` may not import the agents (tests/solana/test_isolation.py) and the
agents may not import `src.solana` (tests/offline/test_safety.py). The bridge
stays a file, as for every offline replay: while the run goes on, the observer
writes point-in-time evidence snapshots (the export format of
`src.solana.intelligence.export`) into its pilot directory, and the analyst
(`src.offline.liveanalyst`, network locked) analyses each one as it appears.
Nothing here decides on a trade; nothing here reads an outcome.

The pilot directory (owner-only, mode 0700) is created by the run and must not
exist before: no resume, no second run into the same directory.

    <pilot>/ladder.jsonl              every ladder transition, in order
    <pilot>/snapshots/bundle-NNNNN.json  point-in-time evidence (the newest kept)
    <pilot>/observer-status.json      run, ladder, queue, budget, guards (rewritten)
"""

import json
import os
import stat
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import account_snapshots, launches
from src.solana.intelligence import export
from src.solana.live.ladder import CurveRead, Ladder, Transition

STATUS_VERSION: Final = "continuous-pilot-status-v1"
SNAPSHOTS_KEPT: Final = 3
LOOKBACK: Final = timedelta(seconds=120)
REPOSITORY: Final = Path(__file__).resolve().parents[4]


class PilotRefused(RuntimeError):
    """The pilot directory is unsafe or already used."""


def _owner_only_directory(path: Path) -> None:
    status = path.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise PilotRefused(f"{path} must be a directory owned by this user with mode 0700")


@dataclass
class PilotOutput:
    root: Path
    snapshot_seq: int = 0
    snapshot_errors: dict[str, int] = field(default_factory=dict)
    journal_lines: int = 0
    # Status and snapshot writes run in worker threads that a cancelled task
    # cannot stop: one lock keeps a late write from racing the final one.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def create(cls, root: Path) -> "PilotOutput":
        root = root.expanduser().resolve()
        if root == REPOSITORY or REPOSITORY in root.parents:
            raise PilotRefused("pilot output holds operational data: outside the repository")
        if root.exists():
            raise PilotRefused(f"{root} exists: a pilot never resumes or reuses a directory")
        _owner_only_directory(root.parent)
        root.mkdir(mode=0o700)
        (root / "snapshots").mkdir(mode=0o700)
        _owner_only_directory(root)
        return cls(root)

    def _write_json(self, path: Path, content: Mapping[str, Any]) -> None:
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(content, handle, sort_keys=True, separators=(",", ":"), default=str)
        os.replace(temporary, path)

    def journal(self, item: Transition) -> None:
        """Append one transition (flushed at once: the journal survives a crash)."""
        path = self.root / "ladder.jsonl"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a") as handle:
            handle.write(json.dumps(item.as_json(), sort_keys=True) + "\n")
        self.journal_lines += 1

    def status(self, content: Mapping[str, Any]) -> None:
        with self.lock:
            self._write_json(self.root / "observer-status.json", content)

    def snapshot(self, bundle: Mapping[str, Any]) -> Path:
        with self.lock:
            return self._snapshot(bundle)

    def _snapshot(self, bundle: Mapping[str, Any]) -> Path:
        self.snapshot_seq += 1
        path = self.root / "snapshots" / f"bundle-{self.snapshot_seq:05d}.json"
        export.write(path, bundle)
        kept = sorted((self.root / "snapshots").glob("bundle-*.json"))
        for old in kept[:-SNAPSHOTS_KEPT]:
            old.unlink(missing_ok=True)
        return path


async def snapshot_bundle(
    sessions: async_sessionmaker[AsyncSession], version: int, now: Callable[[], datetime]
) -> dict[str, Any]:
    """The point-in-time export of everything this database holds (read only).

    The export instant is taken after the read: every row read was known by
    then, so the bundle holds nothing known after its own instant.
    """
    rows = await export.read_discovery(sessions, version)
    return export.build(rows, exported_at=now())


def _int(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


class LadderDriver:
    """Feeds the ladder the run's claims and decoded curve reads, then steps it."""

    def __init__(
        self,
        ladder: Ladder,
        sessions: async_sessionmaker[AsyncSession],
        *,
        scope_since: datetime,
        is_fixture: bool,
    ) -> None:
        self.ladder = ladder
        self.sessions = sessions
        self.scope_since = scope_since
        self.is_fixture = is_fixture
        self._read_watermark: datetime | None = None
        self.ticks = 0

    async def tick(self, now: datetime, spent: int) -> None:
        async with self.sessions() as session:
            claimed = await session.execute(
                select(launches.c.id, launches.c.first_detected_at, launches.c.is_fixture)
                .where(launches.c.first_detected_at >= self.scope_since)
                .where(launches.c.first_detected_at <= now)
                .order_by(launches.c.first_detected_at, launches.c.id)
            )
            for launch_id, detected, fixture in claimed:
                if fixture != self.is_fixture or launch_id in self.ladder.tracks:
                    continue
                self.ladder.claim(launch_id, _aware(detected), now)
            query = (
                select(
                    account_snapshots.c.launch_id,
                    account_snapshots.c.read_at,
                    account_snapshots.c.facts,
                )
                .where(account_snapshots.c.kind == "CURVE")
                .where(account_snapshots.c.status == "DECODED")
                .where(account_snapshots.c.read_at <= now)
                .order_by(account_snapshots.c.read_at)
            )
            if self._read_watermark is not None:
                # A read is stored a moment after its read time: look back, dedupe.
                query = query.where(account_snapshots.c.read_at > self._read_watermark - LOOKBACK)
            reads: list[CurveRead] = []
            for launch_id, read_at, facts in await session.execute(query):
                read_at = _aware(read_at)
                self._read_watermark = max(self._read_watermark or read_at, read_at)
                quote = _int((facts or {}).get("virtual_quote_reserves"))
                token = _int((facts or {}).get("virtual_token_reserves"))
                if (
                    quote is None
                    or token is None
                    or not isinstance(launch_id, UUID)
                    or (launch_id, read_at) in self.ladder.seen_reads
                ):
                    continue
                reads.append(
                    CurveRead(launch_id, read_at, quote, token, bool((facts or {}).get("complete")))
                )
        self.ladder.observe(reads, now)
        self.ladder.step(now, spent)
        self.ticks += 1


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
