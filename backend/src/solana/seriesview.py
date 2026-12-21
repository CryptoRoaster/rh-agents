"""The continuous paper series as the cockpit reads it (RH-CONTINUOUS-PAPER-TRADING-01).

Read-only: the controller's status file and window journal
(`<root>/paper-series/<series>/`) and the windows' own pilot directories,
each read by the same `papertrading.pilot` view as a single pilot. No
database, no provider, nothing written.

Across windows (`aggregate`):

- only *evidenced* windows count: COMPLETED, evaluated, and per book only
  when its positions are shown (the study's AGENTS book, the other two only on
  a recompute MATCH) and add up to the book's own total; a running window is
  shown apart as provisional and never added;
- each run counts once (by run id) and each position once (book, mint, entry
  fill): a position an event-driven segment handed on open is counted in the
  newest window that shows it (where it closed, or is still open), never twice;
- a position without a proven exit stays unresolved: it is counted, never
  valued, never closed at the window's end;
- drawdown is over the realized results in exit order across windows.

The controller's liveness (RH-PAPER-OPERATION-RECOVERY-01): a controller that
stopped reporting is an ERROR, its free discovery is then not shown as
connected (`live` false), and the cause its log ends with is named
(`crash`). A RECOVERING controller is alive and must keep reporting.
"""

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from src.solana import papertrading as pt

VIEW: Final = "paper-series-view-v1"
SERIES_DIR: Final = "paper-series"
STALE_MIN_SECONDS: Final = 180.0
WAITING_OR_RUNNING: Final = (
    "RUNNING",
    "WAITING_FOR_BUDGET",
    "WAITING_FOR_NEXT_WINDOW",
    "DISCOVERY",
    "SEGMENT_RUNNING",
    "PAPER_POSITION_OPEN",
    "RECOVERING",
)
# What the event-driven controller reports beside its state (passed through).
EVENT_KEYS: Final = (
    "operation",
    "open_positions",
    "credits",
    "discovery",
    "trigger",
    "pacing_ready_at",
    "supersedes",
    "segments_per_day",
    "recovery",
    "failure",
)
CONTROLLER_LOG: Final = "controller.log"
LOG_TAIL_BYTES: Final = 16_384
LOG_START: Final = re.compile(r"^=== start ")
LOG_ERROR: Final = re.compile(r"^([A-Za-z_][\w.]*): (.*)$")
LOG_REFUSED: Final = re.compile(r"^REFUSED: (\S+)")
CLAIM: Final = (
    "Paper only: virtual books on recorded market states, summed over the series' "
    "evidenced windows. No order, no fill on any chain, no wallet. A small sample "
    "proves no profitability."
)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _journal(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    if not path.exists():
        return [], None
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    except (OSError, ValueError):
        return rows, "JOURNAL_UNREADABLE"
    return rows, None


def _at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def effective_state(status: Mapping[str, Any], now: datetime) -> tuple[str, str]:
    """The controller's state, or ERROR when a waiting or running one stopped reporting."""
    state, reason = str(status.get("state")), str(status.get("reason"))
    if state in WAITING_OR_RUNNING:
        updated = _at(status.get("updated_at"))
        beat = float(status.get("heartbeat_seconds") or 30.0)
        limit = max(STALE_MIN_SECONDS, 6 * beat)
        if updated is None or (now - updated).total_seconds() > limit:
            return "ERROR", "CONTROLLER_NOT_REPORTING"
    return state, reason


def last_crash(directory: Path) -> dict[str, Any] | None:
    """The fault the controller's log ends with since its last start: an
    uncaught exception's last line or a refusal; nothing when there is none."""
    path = directory / CONTROLLER_LOG
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, path.stat().st_size - LOG_TAIL_BYTES))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    starts = [i for i, line in enumerate(lines) if LOG_START.match(line)]
    lines = lines[starts[-1] + 1 :] if starts else lines
    traceback = False
    crash: dict[str, Any] | None = None
    for line in lines:
        if line.startswith("Traceback (most recent call last):"):
            traceback = True
            continue
        refused = LOG_REFUSED.match(line)
        if refused:
            crash, traceback = {"error": "REFUSED", "detail": refused.group(1)}, False
            continue
        found = LOG_ERROR.match(line) if traceback else None
        if found:
            crash = {"error": found.group(1).rsplit(".", 1)[-1], "detail": found.group(2)[:200]}
            traceback = False
    return crash


def _discovery(status: Mapping[str, Any] | None, state: str) -> dict[str, Any] | None:
    """The free discovery as reported, `live` only while its controller is."""
    found = None if status is None else status.get("discovery")
    if not isinstance(found, Mapping):
        return None
    alive = state not in ("ERROR", "STOPPED")
    return {**found, "live": alive and found.get("state") == "DISCOVERY"}


def _position_key(position: Mapping[str, Any]) -> tuple[Any, ...]:
    entry = position.get("entry") or {}
    return (position.get("rule"), position.get("mint"), entry.get("fill_at"))


def _newest_windows(views: Sequence[Mapping[str, Any]]) -> dict[tuple[Any, ...], int]:
    """Per position, the newest evidenced window that shows it."""
    newest: dict[tuple[Any, ...], int] = {}
    runs: set[str] = set()
    for index, view in enumerate(views):
        if (view.get("status") or {}).get("phase") != "COMPLETED" or view.get("study") is None:
            continue
        if str(view.get("run_id")) in runs:
            continue  # a run seen again is not counted (RUN_COUNTED_ALREADY)
        runs.add(str(view.get("run_id")))
        for book in view.get("books") or []:
            for position in book.get("positions") or []:
                newest[_position_key(position)] = index
    return newest


def aggregate(views: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The series' books over its evidenced windows (see the module text)."""
    seen_runs: set[str] = set()
    seen_positions: set[tuple[Any, ...]] = set()
    excluded: list[dict[str, Any]] = []
    closed: dict[str, list[dict[str, Any]]] = {rule: [] for rule in pt.RULES}
    books: dict[str, dict[str, Any]] = {
        rule: {
            "rule": rule,
            "windows_counted": 0,
            "entries": 0,
            "closed_trades": 0,
            "wins": 0,
            "losses": 0,
            "unresolved_positions": 0,
            "pnl_after_all_costs_lamports": 0,
            "costs_lamports": 0,
        }
        for rule in pt.RULES
    }
    totals = {
        "windows_evidenced": 0,
        "candidates_pool": 0,
        "screened_curves": 0,
        "follows": 0,
        "decision_instants": 0,
        "reserved_credits": 0,
        "http_reads": 0,
        "messages": 0,
        "bytes": 0,
        "run_seconds": 0,
    }
    verdicts: dict[str, dict[str, int]] = {}
    newest = _newest_windows(views)
    for index, view in enumerate(views):
        pilot = str(view.get("id"))
        phase = (view.get("status") or {}).get("phase")
        run_id = str(view.get("run_id"))
        if phase != "COMPLETED" or view.get("study") is None:
            excluded.append({"pilot": pilot, "reason": f"NOT_EVIDENCED_{phase}"})
            continue
        if run_id in seen_runs:
            excluded.append({"pilot": pilot, "reason": "RUN_COUNTED_ALREADY"})
            continue
        seen_runs.add(run_id)
        totals["windows_evidenced"] += 1
        activity = view.get("activity") or {}
        selection = activity.get("selection") or {}
        candidates = activity.get("candidates") or {}
        totals["candidates_pool"] += int(selection.get("pool") or 0)
        totals["screened_curves"] += int(candidates.get("screened_curves") or 0)
        totals["follows"] += len(activity.get("follows") or [])
        totals["decision_instants"] += int(activity.get("eligible_instants") or 0)
        resources = activity.get("resources") or {}
        for key, name in (
            ("reserved_credits", "reserved_credits"),
            ("http_reads", "http_reads"),
            ("messages", "messages"),
            ("bytes", "bytes"),
        ):
            totals[name] += int((resources.get(key) or {}).get("used") or 0)
        totals["run_seconds"] += int(resources.get("run_seconds") or 0)
        for role, counts in ((activity.get("agents") or {}).get("verdicts") or {}).items():
            into = verdicts.setdefault(str(role), {})
            for verdict, count in counts.items():
                into[str(verdict)] = into.get(str(verdict), 0) + int(count)
        for book in view.get("books") or []:
            rule = str(book.get("rule"))
            if rule not in books:
                continue
            positions = book.get("positions")
            if not book.get("available") or positions is None:
                excluded.append(
                    {"pilot": pilot, "rule": rule, "reason": "BOOK_POSITIONS_NOT_SHOWN"}
                )
                continue
            every = [p for p in positions if p.get("status") == "CLOSED"]
            total = sum(
                int((p.get("result") or {}).get("pnl_after_all_costs_lamports") or 0) for p in every
            )
            if total != int(book.get("pnl_after_all_costs_lamports") or 0):
                excluded.append({"pilot": pilot, "rule": rule, "reason": "BOOK_TOTAL_DIFFERS"})
                continue
            keys = [_position_key(p) for p in positions]
            if len(set(keys)) != len(keys) or seen_positions & set(keys):
                excluded.append({"pilot": pilot, "rule": rule, "reason": "POSITION_TWICE"})
                continue
            # A position handed on open is counted where it shows last.
            positions = [p for p in positions if newest.get(_position_key(p)) == index]
            keys = [_position_key(p) for p in positions]
            seen_positions.update(keys)
            done = [p for p in positions if p.get("status") == "CLOSED"]
            into = books[rule]
            into["windows_counted"] += 1
            into["entries"] += len(positions)
            into["unresolved_positions"] += len(positions) - len(done)
            for p in done:
                net = int((p.get("result") or {}).get("pnl_after_all_costs_lamports") or 0)
                into["closed_trades"] += 1
                into["wins" if net > 0 else "losses"] += 1
                into["pnl_after_all_costs_lamports"] += net
                into["costs_lamports"] += int((p.get("costs") or {}).get("total_lamports") or 0)
                closed[rule].append(
                    {
                        "pilot": pilot,
                        "mint": p.get("mint"),
                        "exit_at": (p.get("exit") or {}).get("fill_at"),
                        "net_lamports": net,
                    }
                )
    for rule, book in books.items():
        trades = sorted(closed[rule], key=lambda t: str(t["exit_at"]))
        running = peak = drawdown = 0
        curve = []
        for trade in trades:
            running += trade["net_lamports"]
            peak = max(peak, running)
            drawdown = max(drawdown, peak - running)
            curve.append({**trade, "cumulative_lamports": running})
        book["hit_rate"] = (
            None if not book["closed_trades"] else round(book["wins"] / book["closed_trades"], 4)
        )
        book["max_drawdown_lamports"] = drawdown if trades else None
        book["best_trade_lamports"] = max((t["net_lamports"] for t in trades), default=None)
        book["worst_trade_lamports"] = min((t["net_lamports"] for t in trades), default=None)
        book["equity"] = curve[-200:]
    return {
        "books": [books[rule] for rule in pt.RULES],
        "totals": totals,
        "agent_verdicts": verdicts,
        "excluded": excluded,
        "basis": "evidenced windows only; a running window is provisional and not added; "
        "unresolved positions are counted, never valued",
    }


def series_dirs(base: Path) -> list[Path]:
    from src.solana.live.paperseries import SERIES_PATTERN

    folder = base / SERIES_DIR
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_dir() and SERIES_PATTERN.fullmatch(p.name))


def series_chain(base: Path, directory: Path, status: Any) -> list[Path]:
    """The newest series and the event-driven operations it replaced, oldest
    first (RH-PAPER-BUDGET-OPTIMIZATION-01): a succession keeps its windows and
    books in one view. Followed only along operations that say they are
    event-driven and name, by a valid id, a series directory that exists."""
    from src.solana.live.paperseries import SERIES_PATTERN

    chain, seen, current = [directory], {directory.name}, status
    while isinstance(current, Mapping) and current.get("operation") == "EVENT":
        previous = current.get("supersedes")
        if not isinstance(previous, str) or not SERIES_PATTERN.fullmatch(previous):
            break
        folder = base / SERIES_DIR / previous
        if previous in seen or not folder.is_dir():
            break
        earlier = _read_json(folder / "status.json")
        if not isinstance(earlier, Mapping) or earlier.get("operation") != "EVENT":
            break
        chain.insert(0, folder)
        seen.add(previous)
        current = earlier
    return chain


def series(base: Path, *, now: datetime) -> dict[str, Any]:
    """The newest series: its controller state, its windows, its books across them,
    with the windows of the event-driven operations it replaced."""
    found = series_dirs(base)
    if not found:
        return {
            "view": VIEW,
            "available": False,
            "reason": "NO_SERIES",
            "read_at": now.isoformat(),
            "trade_release": "NOT_GRANTED",
        }
    directory = found[-1]
    status = _read_json(directory / "status.json")
    chain = series_chain(base, directory, status)
    journal: list[dict[str, Any]] = []
    problem = None
    for folder in chain:
        rows, found_problem = _journal(folder / "windows.jsonl")
        journal.extend({**row, "series_id": folder.name} for row in rows)
        problem = problem or found_problem
    if status is None:
        state, reason = "ERROR", "STATUS_UNREADABLE"
    else:
        state, reason = effective_state(status, now)
    crash = last_crash(directory) if reason == "CONTROLLER_NOT_REPORTING" else None
    names = []
    outcomes: dict[str, Mapping[str, Any]] = {}
    for row in journal:
        if row.get("event") == "WINDOW_STARTED" and row.get("pilot") not in names:
            names.append(str(row.get("pilot")))
        if row.get("event") == "WINDOW_ENDED":
            outcomes[str(row.get("pilot"))] = row
    pilots = {d.name: d for d in pt.pilot_dirs(base)}
    windows: list[dict[str, Any]] = []
    views: list[dict[str, Any]] = []
    current = None
    for name in names:
        directory_of = pilots.get(name)
        ended = outcomes.get(name)
        item: dict[str, Any] = {
            "pilot": name,
            "window_id": None,
            "outcome": None if ended is None else ended.get("kind"),
            "code": None if ended is None else ended.get("code"),
        }
        start = next(
            (r for r in journal if r.get("event") == "WINDOW_STARTED" and r.get("pilot") == name),
            {},
        )
        item["window_id"] = start.get("window_id")
        item["series_id"] = start.get("series_id")
        item["slot"] = start.get("slot")
        if directory_of is None:
            item["phase"] = "NO_DIRECTORY"
            windows.append(item)
            continue
        view = pt.pilot(directory_of, now=now)
        item["phase"] = view["status"]["phase"]
        item["number"] = view["number"]
        item["started_at"] = view["status"]["started_at"]
        item["ended_at"] = view["status"]["ended_at"]
        item["books"] = pt._summary(view)["books"]
        windows.append(item)
        if view["status"]["phase"] == "RUNNING":
            follows = (view.get("activity") or {}).get("follows") or []
            current = {
                "pilot": name,
                "provisional": True,
                "live": view.get("live"),
                "following": any(f.get("release_reason") is None for f in follows),
            }
        views.append(view)
    if state == "SEGMENT_RUNNING":
        state = "FOLLOWING" if current is not None and current.get("following") else "SCANNING"
    skipped = [
        {"slot": r.get("slot"), "reason": r.get("reason"), "at": r.get("at")}
        for r in journal
        if r.get("event") == "SLOT_SKIPPED"
    ]
    return {
        "view": VIEW,
        "available": True,
        "series_id": directory.name,
        "chain": [folder.name for folder in chain],
        "state": state,
        "reason": reason,
        "reported_state": None if status is None else status.get("state"),
        "updated_at": None if status is None else status.get("updated_at"),
        "next_window_at": None if status is None else status.get("next_window_at"),
        "series": None if status is None else status.get("series"),
        "budget": None if status is None else status.get("budget"),
        "current": current,
        "windows": list(reversed(windows)),
        "skipped_slots": skipped[-20:],
        "journal_problem": problem,
        "cumulative": aggregate(views),
        **{key: None if status is None else status.get(key) for key in EVENT_KEYS},
        "discovery": _discovery(status, state),
        "crash": crash,
        "label": pt.LABEL,
        "claim": CLAIM,
        "trade_release": "NOT_GRANTED",
        "read_at": now.isoformat(),
    }


__all__ = ["aggregate", "effective_state", "last_crash", "series", "series_dirs"]
