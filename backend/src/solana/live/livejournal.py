"""The stream paper pilot's local interim state (RH-LIVE-PAPER-TRADING-01).

While a run lasts, the runner appends what its feed has taken in so far to a
private journal next to its result file and, every `INTERVAL_SECONDS`, writes
a compact `progress.json` that names how far the journal reaches. Nothing
here contacts a provider, decides anything or changes the run: the rows are
the very inputs the feed already journals for the result file
(`pilotfeed._inputs`), copied as they arrive. A writing problem only stops the
interim state (the run goes on, the result file stays authoritative).

The cockpit reads `progress.json` first and then exactly the journal bytes it
names, so it never sees half a flush. It rebuilds the feed from those rows
(`pilotfeed.replay`, the same code that checks a finished run) up to the
progress instant and evaluates that with the unchanged offline code: an
interim figure uses only what had arrived by then.

    <run dir>/live/journal.jsonl   one JSON row per input: {"seq", "source", "entry"}
    <run dir>/live/progress.json   {"format", "phase", "at", "rows", "journal_bytes", ...}
"""

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

FORMAT: Final = "rh-stream-paper-live/1"
DIR_NAME: Final = "live"
JOURNAL: Final = "journal.jsonl"
PROGRESS: Final = "progress.json"
INTERVAL_SECONDS: Final = 5.0
# A reader never takes more than this (a full run's journal is a few MB).
MAX_JOURNAL_BYTES: Final = 64 * 1024 * 1024
MAX_PROGRESS_BYTES: Final = 1024 * 1024
PHASES: Final = frozenset({"RUNNING", "ENDED"})


class LiveJournal:
    """Appends the feed's new inputs and rewrites the progress, at most every
    `interval` seconds (monotonic), never raising into the run."""

    def __init__(
        self,
        directory: Path,
        *,
        header: Mapping[str, Any],
        clock: Callable[[], datetime],
        monotonic: Callable[[], float],
        interval: float = INTERVAL_SECONDS,
    ) -> None:
        self.directory = directory
        self.header = dict(header)
        self.clock, self.monotonic, self.interval = clock, monotonic, interval
        self.problem: str | None = None
        self.rows = 0
        self.size = 0
        self.flushes = 0
        self._events = 0
        self._journals: dict[str, int] = {}
        self._last: float | None = None
        self._handle: Any = None

    @property
    def active(self) -> bool:
        return self._handle is not None and self.problem is None

    def start(self) -> None:
        try:
            self.directory.mkdir(mode=0o700, parents=False, exist_ok=True)
            descriptor = os.open(
                self.directory / JOURNAL, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600
            )
            self._handle = os.fdopen(descriptor, "a", encoding="utf-8")
        except OSError as error:
            self.problem = f"START:{type(error).__name__}"[:60]

    def tick(
        self,
        feed: Any,
        state: Mapping[str, Any],
        *,
        phase: str = "RUNNING",
        force: bool = False,
    ) -> None:
        if not self.active or feed is None:
            return
        now = self.monotonic()
        if not force and self._last is not None and now - self._last < self.interval:
            return
        self._last = now
        try:
            self._flush(feed, state, phase)
        except Exception as error:  # display only: never into the run
            self.problem = f"WRITE:{type(error).__name__}"[:60]
            self.close()

    def _new_rows(self, feed: Any) -> list[str]:
        lines: list[str] = []
        events = feed.events
        for entry in events[self._events :]:
            lines.append(_row(int(entry["seq"]), "event", entry))
        self._events = len(events)
        for follow in sorted(feed.follows.values(), key=lambda f: f.number):
            mint = str(follow.launch.mint)
            journal = follow.stream.journal
            done = self._journals.get(mint, 0)
            for entry in journal[done:]:
                lines.append(_row(int(entry["seq"]), mint, entry))
            self._journals[mint] = len(journal)
        return lines

    def _flush(self, feed: Any, state: Mapping[str, Any], phase: str) -> None:
        lines = self._new_rows(feed)
        if lines:
            text = "".join(lines)
            self._handle.write(text)
            self._handle.flush()
            self.size += len(text.encode())
            self.rows += len(lines)
        dropped = sum(int(f.stream.journal_dropped) for f in feed.follows.values())
        self.flushes += 1
        at = self.clock()
        progress = {
            "format": FORMAT,
            **self.header,
            "phase": phase,
            "at": at.isoformat(),
            "written_at": at.isoformat(),
            "interval_seconds": self.interval,
            "flushes": self.flushes,
            "rows": self.rows,
            "journal_bytes": self.size,
            "journal_dropped": dropped,
            "feed_started_at": feed.started_at.isoformat(),
            "feed_run_seconds": None
            if feed.run_end is None
            else (feed.run_end - feed.started_at).total_seconds(),
            "state": dict(state),
        }
        write_progress(self.directory, progress)
        if phase == "ENDED":
            self.close()

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None


def _row(seq: int, source: str, entry: Mapping[str, Any]) -> str:
    return json.dumps({"seq": seq, "source": source, "entry": entry}, sort_keys=True) + "\n"


def write_progress(directory: Path, progress: Mapping[str, Any]) -> None:
    """Atomically: a reader sees the previous or this progress, never a part."""
    temporary = directory / f".{PROGRESS}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(progress, handle, sort_keys=True)
    os.replace(temporary, directory / PROGRESS)


# -- reading ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Interim:
    """One consistent reading: the progress and the journal rows it names."""

    progress: dict[str, Any] | None
    rows: list[tuple[int, str, dict[str, Any]]]
    problem: str | None


def read(directory: Path) -> Interim:
    progress_path = directory / PROGRESS
    if not progress_path.is_file():
        return Interim(None, [], "NO_PROGRESS")
    try:
        if progress_path.stat().st_size > MAX_PROGRESS_BYTES:
            return Interim(None, [], "PROGRESS_TOO_LARGE")
        progress = json.loads(progress_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Interim(None, [], "PROGRESS_UNREADABLE")
    if not isinstance(progress, dict) or progress.get("format") != FORMAT:
        return Interim(None, [], "PROGRESS_FORMAT_UNKNOWN")
    if progress.get("phase") not in PHASES:
        return Interim(None, [], "PROGRESS_PHASE_UNKNOWN")
    size = progress.get("journal_bytes")
    if not isinstance(size, int) or size < 0 or size > MAX_JOURNAL_BYTES:
        return Interim(progress, [], "JOURNAL_SIZE_INVALID")
    try:
        with (directory / JOURNAL).open("rb") as handle:
            data = handle.read(size)
    except OSError:
        return Interim(progress, [], "JOURNAL_UNREADABLE")
    if len(data) != size:
        return Interim(progress, [], "JOURNAL_SHORTER_THAN_PROGRESS")
    rows: list[tuple[int, str, dict[str, Any]]] = []
    try:
        for line in data.decode("utf-8").splitlines():
            row = json.loads(line)
            rows.append((int(row["seq"]), str(row["source"]), dict(row["entry"])))
    except (ValueError, KeyError, TypeError):
        return Interim(progress, [], "JOURNAL_UNREADABLE")
    if len(rows) != progress.get("rows"):
        return Interim(progress, [], "JOURNAL_ROWS_DIFFER")
    rows.sort(key=lambda item: item[0])
    return Interim(progress, rows, None)


def result_inputs(
    plan: Mapping[str, Any],
    progress: Mapping[str, Any],
    rows: list[tuple[int, str, dict[str, Any]]],
) -> dict[str, Any]:
    """The rows in the shape `pilotfeed.replay` reads from a result file."""
    events: list[dict[str, Any]] = []
    journals: dict[str, list[dict[str, Any]]] = {}
    for _, source, entry in rows:
        if source == "event":
            events.append(entry)
        else:
            journals.setdefault(source, []).append(entry)
    return {
        "plan": dict(plan),
        "feed_started_at": progress["feed_started_at"],
        "feed_run_seconds": progress.get("feed_run_seconds"),
        "events": events,
        "follows": [
            {"launch": {"mint": mint}, "journal": journal} for mint, journal in journals.items()
        ],
    }


__all__ = [
    "DIR_NAME",
    "FORMAT",
    "INTERVAL_SECONDS",
    "Interim",
    "LiveJournal",
    "read",
    "result_inputs",
    "write_progress",
]
