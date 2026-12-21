"""The event-driven operation recovers from temporary faults (RH-PAPER-OPERATION-RECOVERY-01).

SERIES_03's controller ended on 2026-12-21 12:46 UTC on one lost SNTP answer:
the command module ran as `__main__`, so the `ClockUnavailable` its clock reader
raised was another class than the one the controller retries. Offline only:
ledgers, clock, runner and discovery are the event tests' fakes.
"""

import json
import runpy
import warnings
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from src.solana import seriesview
from src.solana.live import paperevent as pe
from src.solana.live import paperseries as ps
from src.solana.live import stream_pilot as sp
from src.solana.providerbudget.ledger import ApprovalState
from src.solana.providerbudget.persistence import LedgerUnavailable
from tests.solana.test_paper_event import (
    EVENT,
    FakeWatcher,
    ObservedRunner,
    _candidate,
    _dir,
    _discover,
    _journal,
    _operation,
    _root,
    _status,
)
from tests.solana.test_paper_series import SHA, Clock, FakeRunner


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ps, "HEARTBEAT_SECONDS", 1_800.0)
    monkeypatch.setattr(ps, "RECHECK_SECONDS", 3_600.0)


class Recorder:
    """The controller's sleep: moves the clock, notes the reported state, can
    act at a given call (a new candidate, a kill switch, a revocation) and
    stops the controller after `steps` calls."""

    def __init__(self, clock: Clock, root: Path, steps: int) -> None:
        self.clock, self.root, self.steps = clock, root, steps
        self.calls = 0
        self.states: list[tuple[str, str]] = []
        self.waits: list[float] = []
        self.actions: dict[int, Callable[[], Any]] = {}
        self.each: Callable[[], None] | None = None

    async def __call__(self, seconds: float) -> None:
        self.calls += 1
        if (_dir(self.root) / ps.STATUS_FILE).exists():
            status = _status(self.root)
            self.states.append((status["state"], status["reason"]))
        self.waits.append(seconds)
        self.clock.move(seconds)
        if self.each is not None:
            self.each()
        action = self.actions.get(self.calls)
        if action is not None:
            result = action()
            if hasattr(result, "__await__"):
                await result
        if self.calls >= self.steps:
            self.stop()

    def stop(self) -> None:
        (ps._private_dir(_dir(self.root) / "state") / sp.STOP_FILE).touch()


def _controller(
    budget: Any, clock: Clock, root: Path, runner: Any, sleep: Recorder, **changes: Any
) -> pe.EventController:
    async def reading() -> ps.ClockReading:
        return ps.ClockReading(offset_seconds=0.01, source="test", read_at=clock())

    values: dict[str, Any] = {
        "budget": budget,
        "series_id": EVENT,
        "root": root,
        "code_sha": SHA,
        "executor": runner,
        "clock_reader": reading,
        "now": clock,
        "sleep": sleep,
        "watcher": FakeWatcher([]),
    }
    values.update(changes)
    return pe.EventController(**values)


def _flaky_status(budget: Any, faults: list[BaseException | None]) -> list[int]:
    """The ledger's status read fails with the given faults, in order (None:
    it answers); then it answers. Returns the count of reads."""
    original, reads = budget.status, [0]

    async def status(*args: Any, **kwargs: Any) -> Any:
        reads[0] += 1
        fault = faults.pop(0) if faults else None
        if fault is not None:
            raise fault
        return await original(*args, **kwargs)

    budget.status = status
    return reads


def _events(root: Path, name: str) -> list[dict[str, Any]]:
    return [row for row in _journal(root) if row["event"] == name]


# -- the cause: the command module runs as itself ------------------------------------------


def test_the_command_module_runs_in_the_one_imported_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`python -m src.solana.live.paperseries` hands over to the imported module,
    so the controller catches the very classes its clock reader raises."""
    called: list[str] = []
    monkeypatch.setattr(ps, "main", lambda: called.append("imported"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # runpy: module already imported
        copy = runpy.run_module("src.solana.live.paperseries", run_name="__main__")
    assert called == ["imported"]
    # The copy's classes differ: had it run, its reader's fault would have escaped.
    assert copy["ClockUnavailable"] is not ps.ClockUnavailable


async def test_a_lost_clock_answer_waits_and_the_segment_follows(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    _discover(root, clock, _candidate(clock, "c-1", 3.0, age=1))
    answers = iter([False] * pe.CLOCK_ATTEMPTS)

    async def flaky() -> ps.ClockReading:
        if not next(answers, True):
            raise ps.ClockUnavailable("NO_VALID_ANSWER")  # what SERIES_03 got
        return ps.ClockReading(offset_seconds=0.01, source="test", read_at=clock())

    runner = FakeRunner(budget, clock)
    sleep = Recorder(clock, root, steps=12)
    sleep.each = lambda: _discover(root, clock, _candidate(clock, f"c-{sleep.calls}", 3.0, age=1))
    code = await _controller(budget, clock, root, runner, sleep, clock_reader=flaky).run()
    assert code == ps.STOPPED_EXIT and _status(root)["reason"] == "KILL_SWITCH"
    assert ("DISCOVERY", "CLOCK_SOURCE_UNAVAILABLE") in sleep.states
    assert runner.requests and runner.requests[0].window_id == f"{EVENT}_W001"


# -- bounded recovery between segments --------------------------------------------------------


async def test_a_ledger_fault_is_waited_out_and_the_full_check_runs_again(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    reads = _flaky_status(
        budget,
        [
            LedgerUnavailable("The budget ledger is not migrated or not reachable"),
            OperationalError("SELECT 1", {}, ConnectionRefusedError("refused")),
        ],
    )
    log: list[str] = []
    watcher = FakeWatcher(log)
    runner = ObservedRunner(budget, clock, watcher)
    sleep = Recorder(clock, root, steps=40)
    sleep.each = lambda: _discover(root, clock, _candidate(clock, f"l-{sleep.calls}", 3.0, age=1))
    code = await _controller(budget, clock, root, runner, sleep, watcher=watcher).run()
    assert code == ps.STOPPED_EXIT
    recovery = _events(root, "RECOVERY")
    assert [r["attempt"] for r in recovery] == [1, 2]
    assert [r["error"] for r in recovery] == ["LedgerUnavailable", "OperationalError"]
    assert sleep.states[0] == ("RECOVERING", "TRANSIENT:LedgerUnavailable")
    assert ("RECOVERING", "TRANSIENT:OperationalError") in sleep.states
    (recovered,) = _events(root, "RECOVERED")
    assert recovered["after"] == 2
    # After the faults the budget is read again before the segment (every cap checked).
    assert reads[0] >= 3 and runner.requests
    assert len({r.window_id for r in runner.requests}) == len(runner.requests)
    assert _status(root).get("recovery") is None


async def test_faults_in_a_row_beyond_the_bound_end_as_an_error(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    _flaky_status(budget, [TimeoutError("ledger")] * 50)
    runner = FakeRunner(budget, clock)
    sleep = Recorder(clock, root, steps=500)
    code = await _controller(budget, clock, root, runner, sleep).run()
    assert code == ps.ERROR_EXIT and runner.requests == []
    status = _status(root)
    assert status["state"] == "ERROR"
    assert status["reason"] == "RECOVERY_EXHAUSTED:TimeoutError"
    assert status["failure"] == {"error": "TimeoutError", "detail": "ledger"}
    assert len(_events(root, "RECOVERY")) == len(pe.RECOVERY_BACKOFF_SECONDS)
    assert sum(sleep.waits) == pytest.approx(sum(pe.RECOVERY_BACKOFF_SECONDS))


async def test_the_day_limit_bounds_recoveries_that_each_succeed(
    ledger: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pe, "RECOVERY_DAY_LIMIT", 2)
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    fault = OSError("network unreachable")
    _flaky_status(budget, [fault, None, fault, None, fault])
    sleep = Recorder(clock, root, steps=500)
    code = await _controller(budget, clock, root, FakeRunner(budget, clock), sleep).run()
    assert code == ps.ERROR_EXIT
    assert _status(root)["reason"] == "RECOVERY_EXHAUSTED:OSError"
    assert len(_events(root, "RECOVERED")) == 2


@pytest.mark.parametrize(
    "fault",
    [
        ValueError("carry inconsistent"),
        IntegrityError("INSERT", {}, Exception("duplicate")),
        ps.SeriesRefused("SOMETHING"),
    ],
)
async def test_any_other_fault_stops_at_once_naming_its_cause(
    ledger: Any, tmp_path: Path, fault: Exception
) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    _flaky_status(budget, [fault])
    sleep = Recorder(clock, root, steps=50)
    code = await _controller(budget, clock, root, FakeRunner(budget, clock), sleep).run()
    assert code == ps.ERROR_EXIT and _events(root, "RECOVERY") == []
    status = _status(root)
    name = type(fault).__name__
    assert status["reason"] == f"CONTROLLER_FAILED:{name}"
    assert status["failure"]["error"] == name


async def test_a_fault_with_a_segment_in_hand_is_never_retried(
    ledger: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The segment ended but its open positions are not saved yet: going on
    would lose them, so the operation stops."""
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    _discover(root, clock, _candidate(clock, "s-1", 3.0, age=1))

    def unreadable(pilot_dir: Path) -> list[dict[str, Any]]:
        raise OSError("result.json unreadable")

    monkeypatch.setattr(pe, "carry_from_pilot", unreadable)
    runner = FakeRunner(budget, clock)
    sleep = Recorder(clock, root, steps=50)
    code = await _controller(budget, clock, root, runner, sleep).run()
    assert code == ps.ERROR_EXIT and len(runner.requests) == 1
    assert _status(root)["reason"] == "SEGMENT_FAILED:OSError"
    assert _events(root, "RECOVERY") == []


async def test_kill_switch_and_revocation_end_a_recovery(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    _flaky_status(budget, [OSError("down")] * 3)
    sleep = Recorder(clock, root, steps=500)
    sleep.actions[1] = sleep.stop
    code = await _controller(budget, clock, root, FakeRunner(budget, clock), sleep).run()
    assert code == ps.STOPPED_EXIT and _status(root)["reason"] == "KILL_SWITCH"

    (tmp_path / "r").mkdir()
    other = _root(tmp_path / "r")
    _flaky_status(budget, [OSError("down")])
    revoke = Recorder(clock, other, steps=500)
    revoke.actions[1] = lambda: budget.finish(EVENT, actor="kai", state=ApprovalState.REVOKED)
    runner = FakeRunner(budget, clock)
    code = await _controller(budget, clock, other, runner, revoke).run()
    assert code == ps.STOPPED_EXIT and runner.requests == []
    assert json.loads((ps.series_dir(other, EVENT) / ps.STATUS_FILE).read_text())["reason"] == (
        "SERIES_REVOKED"
    )


async def test_a_recovery_never_passes_the_budget(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=500)  # less than a segment and its reserve
    await _operation(budget, clock)
    root = _root(tmp_path)
    _discover(root, clock, _candidate(clock, "b-1", 3.0, age=1))
    _flaky_status(budget, [OSError("down")])
    runner = FakeRunner(budget, clock)
    sleep = Recorder(clock, root, steps=8)
    code = await _controller(budget, clock, root, runner, sleep).run()
    assert code == ps.STOPPED_EXIT and runner.requests == []
    assert ("WAITING_FOR_BUDGET", "RESERVE_FOR_OPEN_POSITIONS") in sleep.states


# -- regular segment ends: the operation goes on by itself -----------------------------------


async def test_after_a_regular_end_discovery_resumes_and_the_next_candidate_runs(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=7_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    log: list[str] = []
    watcher = FakeWatcher(log)
    runner = ObservedRunner(budget, clock, watcher)
    sleep = Recorder(clock, root, steps=400)
    sleep.each = lambda: _discover(root, clock, _candidate(clock, f"n-{sleep.calls}", 3.0, age=1))
    _discover(root, clock, _candidate(clock, "n-0", 3.0, age=1))
    code = await _controller(budget, clock, root, runner, sleep, watcher=watcher).run()
    assert code == ps.STOPPED_EXIT and len(runner.requests) >= 2
    first, second = (f"segment:{r.window_id}" for r in runner.requests[:2])
    between = log[log.index(first) + 1 : log.index(second)]
    assert between[0] == "watch:start" and between[-1] == "watch:stop"
    ended = _events(root, "WINDOW_ENDED")
    assert [r["code"] for r in ended[:2]] == ["RUN_COMPLETED", "RUN_COMPLETED"]
    windows = await budget.approvals_with_prefix(f"{EVENT}_W")
    assert len({w["approval_id"] for w in windows}) == len(windows) == len(runner.requests)
    assert all(w["state"] == ApprovalState.CONSUMED for w in windows)


# -- restart, duplicates --------------------------------------------------------------------------


def test_a_silent_controller_restarts_only_without_an_open_window(tmp_path: Path) -> None:
    root = _root(tmp_path)
    directory = _dir(root)
    ps.write_status(directory / ps.STATUS_FILE, {"state": "DISCOVERY", "reason": "BUDGET_PACING"})
    ps.append_journal(
        directory / ps.JOURNAL_FILE, {"event": "WINDOW_STARTED", "window_id": "W", "pilot": "p"}
    )
    ps.append_journal(
        directory / ps.JOURNAL_FILE,
        {"event": "WINDOW_ENDED", "window_id": "W", "pilot": "p", "kind": "COMPLETED"},
    )
    assert ps.start_check(directory, acknowledge_error=False) == []
    ps.append_journal(
        directory / ps.JOURNAL_FILE, {"event": "WINDOW_STARTED", "window_id": "W2", "pilot": "q"}
    )
    with pytest.raises(ps.SeriesRefused, match="UNFINISHED_WINDOW"):
        ps.start_check(directory, acknowledge_error=False)
    ps.write_status(directory / ps.STATUS_FILE, {"state": "ERROR", "reason": "X"})
    with pytest.raises(ps.SeriesRefused):
        ps.start_check(directory, acknowledge_error=False)


def test_a_second_controller_of_the_same_series_is_refused(tmp_path: Path) -> None:
    directory = _dir(_root(tmp_path))
    with ps.single_controller(directory):
        with pytest.raises(ps.SeriesRefused, match="CONTROLLER_ALREADY_RUNNING"):
            with ps.single_controller(directory):
                pass


def test_series_04_succeeds_03_without_outlasting_it() -> None:
    """The fixed code runs as SERIES_03's successor: same end, its open positions
    taken over, the credits it reserved off the ceiling (RECOVERY-01)."""
    start = Clock()()
    old = ps.series_spec(
        "RH_SOLANA_STREAM_PAPER_SERIES_03",
        code_sha="f" * 40,
        starts_at=start,
        days=6,
        issued_by="paper-series",
        credit_ceiling=89_238,
        supersedes="RH_SOLANA_STREAM_PAPER_SERIES_02",
        segments_per_day=48,
    )
    record = {
        "approval_id": old.approval_id,
        "state": ApprovalState.ISSUED,
        "ends_at": old.ends_at,
        "provenance": old.provenance,
    }

    def successor(days: int) -> Any:
        return ps.series_spec(
            "RH_SOLANA_STREAM_PAPER_SERIES_04",
            code_sha=SHA,
            starts_at=start,
            days=days,
            issued_by="paper-series",
            credit_ceiling=89_238 - 1_997,
            supersedes="RH_SOLANA_STREAM_PAPER_SERIES_03",
            segments_per_day=48,
        )

    assert ps.is_event_series("RH_SOLANA_STREAM_PAPER_SERIES_04")
    ps.check_succession(record, successor(6))
    with pytest.raises(ps.SeriesRefused, match="SERIES_OUTLASTS_SUPERSEDED"):
        ps.check_succession(record, successor(7))


# -- the dashboard ---------------------------------------------------------------------------------

CRASH_LOG = """=== start RH_SOLANA_STREAM_PAPER_SERIES_02 head=f44dd38 2026-12-21T10:19:17Z ===
Traceback (most recent call last):
  File "paperseries.py", line 704, in read_sntp
    offset_seconds=sntp_offset_of(out.decode("utf-8", errors="replace")),
                   ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "paperseries.py", line 509, in sntp_offset_of
    raise ClockUnavailable("NO_VALID_ANSWER") from None
ClockUnavailable: NO_VALID_ANSWER
"""


def _event_status(clock: Clock, state: str, **extra: Any) -> dict[str, Any]:
    return {
        "state": state,
        "reason": "R",
        "updated_at": clock().isoformat(),
        "heartbeat_seconds": 30,
        "operation": "EVENT",
        "open_positions": {"positions": 0, "by_rule": {}, "curves": []},
        "credits": {"spent_reserved": 1_997, "ceiling": 89_238},
        "discovery": {"state": "DISCOVERY", "connected_since": clock().isoformat()},
        **extra,
    }


def test_the_view_shows_a_silent_controller_its_cause_and_no_live_discovery(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    clock = Clock()
    directory = _dir(root)
    ps.write_status(directory / ps.STATUS_FILE, _event_status(clock, "DISCOVERY"))
    (directory / seriesview.CONTROLLER_LOG).write_text(CRASH_LOG)
    fresh = seriesview.series(root, now=clock())
    assert fresh["state"] == "DISCOVERY" and fresh["discovery"]["live"] is True
    assert fresh["crash"] is None
    late = seriesview.series(root, now=clock() + timedelta(minutes=10))
    assert (late["state"], late["reason"]) == ("ERROR", "CONTROLLER_NOT_REPORTING")
    assert late["discovery"]["live"] is False
    assert late["crash"] == {"error": "ClockUnavailable", "detail": "NO_VALID_ANSWER"}
    # A new start clears the old cause: only what follows the last start counts.
    with (directory / seriesview.CONTROLLER_LOG).open("a") as log:
        log.write("=== start again ===\n")
    assert seriesview.series(root, now=clock() + timedelta(minutes=10))["crash"] is None


def test_the_view_shows_a_recovery_and_an_error_with_its_failure(tmp_path: Path) -> None:
    root = _root(tmp_path)
    clock = Clock()
    directory = _dir(root)
    recovery = {
        "error": "OSError",
        "detail": "down",
        "attempt": 2,
        "max_attempts": 5,
        "today": 2,
        "day_limit": 24,
        "retry_at": clock().isoformat(),
    }
    ps.write_status(
        directory / ps.STATUS_FILE,
        _event_status(clock, "RECOVERING", reason="TRANSIENT:OSError", recovery=recovery),
    )
    view = seriesview.series(root, now=clock())
    assert view["state"] == "RECOVERING" and view["recovery"] == recovery
    assert view["discovery"]["live"] is True
    late = seriesview.series(root, now=clock() + timedelta(minutes=10))
    assert late["state"] == "ERROR" and late["reason"] == "CONTROLLER_NOT_REPORTING"
    failure = {"error": "TimeoutError", "detail": "ledger"}
    ps.write_status(
        directory / ps.STATUS_FILE,
        _event_status(clock, "ERROR", reason="RECOVERY_EXHAUSTED:TimeoutError", failure=failure),
    )
    ended = seriesview.series(root, now=clock())
    assert ended["state"] == "ERROR" and ended["failure"] == failure
    assert ended["discovery"]["live"] is False
