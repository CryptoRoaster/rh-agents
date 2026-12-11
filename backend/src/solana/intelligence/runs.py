"""Which observation run a launch belongs to, and which run the cockpit shows.

Launches carry no run id: a run's launches are the ones first detected inside
its window (from its scope start, never later than its recorded start, to its
stop, or its last heartbeat while it has not stopped). Windows of distinct
runs never overlap in practice; if they did, the earlier-started run wins and
the overlap is reported, never silently merged. A launch detected outside
every run is UNATTRIBUTED and only appears in the explicit all-runs view.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from src.solana.live.state import RunRecord

ALL_RUNS: Final = "all"
_LIVE_KEY = re.compile(r"_LIVE_OBSERVATION_(\d+)$")


def aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def run_label(budget_key: str) -> str:
    """`RH_SOLANA_LIVE_OBSERVATION_03` → `LIVE03`; any other key stays as it is."""
    found = _LIVE_KEY.search(budget_key)
    return f"LIVE{found.group(1)}" if found else budget_key


@dataclass(frozen=True)
class RunWindow:
    run_id: UUID
    approval_key: str
    label: str
    mode: str
    is_fixture: bool
    started_at: datetime
    scope_start: datetime
    stopped_at: datetime | None
    heartbeat_at: datetime
    stop_reason: str | None
    stats: dict[str, Any]

    @property
    def end(self) -> datetime:
        return self.stopped_at or self.heartbeat_at

    @property
    def finished(self) -> bool:
        return self.stopped_at is not None

    def contains(self, at: datetime) -> bool:
        moment = aware(at)
        return self.scope_start <= moment <= self.end

    def as_json(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "label": self.label,
            "approval_key": self.approval_key,
            "mode": self.mode,
            "is_fixture": self.is_fixture,
            "started_at": self.started_at.isoformat(),
            "scope_start": self.scope_start.isoformat(),
            "stopped_at": self.stopped_at.isoformat() if self.stopped_at else None,
            "stop_reason": self.stop_reason,
            "duration_seconds": round((self.end - self.started_at).total_seconds(), 3),
            "finished": self.finished,
        }


def window(run: RunRecord) -> RunWindow:
    started = aware(run.started_at)
    stats = run.stats or {}
    # The observer's own scope start (LIVE03 records it a few ms before the
    # run row's start): a launch detected in that gap belongs to the run.
    candidates = [
        started,
        *(
            found
            for found in (
                _parse((stats.get("window") or {}).get("started_at")),
                _parse((stats.get("guards") or {}).get("scope_since")),
            )
            if found is not None and found <= started
        ),
    ]
    return RunWindow(
        run_id=run.run_id,
        approval_key=run.budget_key,
        label=run_label(run.budget_key),
        mode=run.mode,
        is_fixture=run.is_fixture,
        started_at=started,
        scope_start=min(candidates),
        stopped_at=aware(run.stopped_at) if run.stopped_at else None,
        heartbeat_at=aware(run.heartbeat_at),
        stop_reason=run.stop_reason,
        stats=stats,
    )


def windows(runs: Iterable[RunRecord]) -> list[RunWindow]:
    """Oldest first."""
    return sorted((window(run) for run in runs), key=lambda item: item.started_at)


def attribute(at: datetime, found: Sequence[RunWindow]) -> RunWindow | None:
    for item in found:  # oldest first: an overlap goes to the earlier run
        if item.contains(at):
            return item
    return None


def overlaps(found: Sequence[RunWindow]) -> list[tuple[str, str]]:
    pairs = []
    for index, first in enumerate(found):
        for second in found[index + 1 :]:
            if second.scope_start <= first.end and first.scope_start <= second.end:
                pairs.append((str(first.run_id), str(second.run_id)))
    return pairs


class UnknownRun(LookupError):
    """The requested run is not in this database."""


@dataclass(frozen=True)
class Selection:
    """The run the cockpit shows (`run`), or every run at once (`run is None`)."""

    run: RunWindow | None
    runs: tuple[RunWindow, ...]

    @property
    def mixed(self) -> bool:
        return self.run is None and len(self.runs) > 1

    def includes(self, at: datetime) -> bool:
        if self.run is None:
            return True
        return attribute(at, self.runs) == self.run

    def as_json(self) -> dict[str, Any]:
        return {
            "scope": "ALL" if self.run is None else "RUN",
            "run_id": str(self.run.run_id) if self.run else None,
            "label": self.run.label if self.run else "ALL_RUNS",
            "mixed": self.mixed,
            "note": "ALL_RUNS: values of different runs are combined" if self.mixed else None,
        }


def select_run(requested: str | None, found: Sequence[RunWindow]) -> Selection:
    """No request: the latest run (never a silent mix). `all`: every run."""
    runs = tuple(found)
    if requested == ALL_RUNS or not runs:
        return Selection(None, runs)
    if requested is None:
        return Selection(runs[-1], runs)
    try:
        wanted = UUID(requested)
    except ValueError as error:
        raise UnknownRun(requested) from error
    for item in runs:
        if item.run_id == wanted:
            return Selection(item, runs)
    raise UnknownRun(requested)


__all__ = [
    "ALL_RUNS",
    "RunWindow",
    "Selection",
    "UnknownRun",
    "attribute",
    "aware",
    "overlaps",
    "run_label",
    "select_run",
    "window",
    "windows",
]
