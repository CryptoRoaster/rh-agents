"""A recorded pilot played back as a running one, offline (RH-LIVE-PAPER-TRADING-01).

Writes, into a scratch run directory, what a running pilot's runner would have
written: the plan, the run's deadlines and, step by step, its interim journal
and progress (`livejournal`), cut at the recorded instants. The cockpit then
shows the pilot as running and every step's books from what had arrived by
then. Nothing is contacted; nothing in the pilots' own directory is touched.

    uv run python -m src.solana.live.livereplay --result RESULT.json --into DIR \\
        [--step-seconds 60] [--pace-seconds 5] [--until-seconds N]
"""

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from src.solana.live import livejournal as lj
from src.solana.live import pilotfeed as pf

DEFAULT_PILOT_ROOT: Final = Path.home() / ".local" / "share" / "rh-solana-intelligence"
WATCHDOG_GRACE_SECONDS: Final = 120.0
COUNTERS: Final = (
    "ended_at",
    "stop_reason",
    "halted",
    "discovery",
    "stream_end",
    "subscriptions",
    "unsubscriptions",
    "messages",
    "bytes",
    "frames",
    "first_frame_at",
    "last_frame_at",
    "ws_estimated_credits",
    "reads",
    "reads_reserved",
    "reads_sent",
    "listings_issued",
)


class ReplayRefused(RuntimeError):
    pass


def _row_time(source: str, entry: Mapping[str, Any]) -> str | None:
    value = entry.get("at") if source == "event" else entry.get("received_at")
    return None if value is None else str(value)


def cut(
    result: Mapping[str, Any], seconds: float
) -> tuple[list[tuple[int, str, dict[str, Any]]], datetime]:
    """The journal rows that had arrived `seconds` after the feed started."""
    start = pf._at(result["feed_started_at"])
    until = start + timedelta(seconds=seconds)
    rows: list[tuple[int, str, dict[str, Any]]] = []
    last = start
    for seq, source, entry in pf._inputs(result):
        text = _row_time(source, entry)
        at = last if text is None else pf._at(text)
        if at > until:
            break
        rows.append((seq, source, entry))
        last = at
    return rows, until


def _private_json(path: Path, value: Any) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=1, sort_keys=True)


def prepare(result: Mapping[str, Any], into: Path, *, now: datetime, total_seconds: float) -> Path:
    """A scratch run directory: the plan and the deadlines of a run started now."""
    resolved = into.resolve()
    if resolved == DEFAULT_PILOT_ROOT.resolve() or resolved.is_relative_to(
        DEFAULT_PILOT_ROOT.resolve()
    ):
        raise ReplayRefused("INTO_THE_PILOTS_OWN_ROOT")
    if resolved.exists() and any(resolved.iterdir()):
        raise ReplayRefused("INTO_NOT_EMPTY")
    resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    (resolved / lj.DIR_NAME).mkdir(mode=0o700)
    _private_json(resolved / "plan.json", result["plan"])
    end = now + timedelta(seconds=total_seconds)
    _private_json(
        resolved / "identity.json",
        {
            "label": "OFFLINE_REPLAY of a recorded run (not a live process)",
            "deadlines": {
                "started_at": now.isoformat(),
                "observation_end_at": end.isoformat(),
                "watchdog_kill_at": (end + timedelta(seconds=WATCHDOG_GRACE_SECONDS)).isoformat(),
            },
        },
    )
    return resolved


def write_step(
    result: Mapping[str, Any],
    run_dir: Path,
    seconds: float,
    *,
    written_at: datetime,
    interval: float,
    flushes: int,
) -> dict[str, Any]:
    """The interim state `seconds` into the recorded run (journal rewritten whole)."""
    rows, until = cut(result, seconds)
    ended = any(source == "event" and entry.get("kind") == "end" for _, source, entry in rows)
    text = "".join(lj._row(seq, source, entry) for seq, source, entry in rows)
    live = run_dir / lj.DIR_NAME
    temporary = live / f".{lj.JOURNAL}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, live / lj.JOURNAL)
    # A recorded result holds its counters only as they stood at the end: the
    # steps before it carry none of them (shown as not recorded, never guessed).
    state: dict[str, Any] = {"started_at": result.get("started_at")}
    if ended:
        state.update({key: result.get(key) for key in COUNTERS})
        state["ws_reserved"] = bool(result.get("reserved_credits"))
    progress = {
        "format": lj.FORMAT,
        "approval_id": result["approval_id"],
        "run_id": result["plan"]["run_id"],
        "plan_digest": result["plan"]["digest"],
        "rules": result.get("rules"),
        "phase": "ENDED" if ended else "RUNNING",
        "at": until.isoformat(),
        "written_at": written_at.isoformat(),
        "interval_seconds": interval,
        "flushes": flushes,
        "rows": len(rows),
        "journal_bytes": len(text.encode()),
        "journal_dropped": 0,
        "feed_started_at": result["feed_started_at"],
        "feed_run_seconds": result.get("feed_run_seconds"),
        "state": state,
        "replayed_from": "RECORDED_RESULT (offline replay, not a live run)",
    }
    lj.write_progress(live, progress)
    return progress


def play(
    result: Mapping[str, Any],
    into: Path,
    *,
    step_seconds: float,
    pace_seconds: float,
    until_seconds: float | None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    total = float(result.get("feed_run_seconds") or 0.0)
    last_row = max(
        (
            (pf._at(t) - pf._at(result["feed_started_at"])).total_seconds()
            for _, source, entry in pf._inputs(result)
            if (t := _row_time(source, entry)) is not None
        ),
        default=total,
    )
    end = max(total, last_row) if until_seconds is None else until_seconds
    steps = max(1, int(-(-end // step_seconds)))
    run_dir = prepare(result, into, now=clock(), total_seconds=steps * pace_seconds)
    written = []
    for index in range(1, steps + 1):
        seconds = min(end, index * step_seconds)
        written.append(
            write_step(
                result,
                run_dir,
                seconds,
                written_at=clock(),
                interval=pace_seconds,
                flushes=index,
            )
        )
        if index < steps:
            sleep(pace_seconds)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.livereplay")
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--into", type=Path, required=True)
    parser.add_argument("--step-seconds", type=float, default=60.0)
    parser.add_argument("--pace-seconds", type=float, default=5.0)
    parser.add_argument("--until-seconds", type=float, default=None)
    args = parser.parse_args(argv)
    result = json.loads(args.result.read_text(encoding="utf-8"))
    try:
        steps = play(
            result,
            args.into,
            step_seconds=args.step_seconds,
            pace_seconds=args.pace_seconds,
            until_seconds=args.until_seconds,
        )
    except ReplayRefused as refused:
        sys.stderr.write(f"REFUSED: {refused}\n")
        return 2
    sys.stdout.write(
        json.dumps({"steps": len(steps), "last": steps[-1]["phase"], "into": str(args.into)}) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
