"""One run's deadlines, the observer's self-reported identity, and the watchdog.

- `RunDeadlines`: three explicit phases, strictly ordered, fail closed.
- The watchdog with a fake process table: nothing before the TERM time, TERM
  once, KILL at the KILL time when TERM is ignored, and no signal at all once
  the pid is not (or no longer) the observer; identity is re-read before
  every signal.
- Real processes: the observer writes its identity itself, so the watchdog
  signals exactly that pid whether a caffeinate-like wrapper exec'd it in its
  own process (and forked a helper child) or started it as a child.
- The combined observer: its timeline carries the same deadlines, and no
  provider request or subscription starts at or after the provider deadline.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from src.solana.live.combined import LOCAL_DRAIN_LIMIT_SECONDS
from src.solana.live.deadlines import RunDeadlines
from src.solana.live.watchdog import (
    COMMAND_MARKER,
    EXIT_GONE,
    EXIT_REFUSED,
    EXIT_STILL_RUNNING,
    IdentityError,
    ProcessRow,
    ProcessTableError,
    Watchdog,
    load_identity,
    read_process,
    write_identity,
)
from src.solana.live.watchdog import main as watchdog_main
from tests.solana.live_support import START, SimulatedClock

BACKEND = Path(__file__).resolve().parents[2]
KEY = "FIXTURE-WATCHDOG"
PID = 4242
LSTART = "Fri Dec 11 11:15:17 2026"
# The kernel start record of the fake observer (`procid.precise_start` in production).
PRECISE = "test:1797000917.250000"


def deadlines(start: datetime = START, **overrides: float) -> RunDeadlines:
    arguments: dict[str, float] = {"approved_seconds": 600, "local_drain_limit_seconds": 30}
    arguments.update(overrides)
    return RunDeadlines.build(start, **arguments)  # type: ignore[arg-type]


# -- RunDeadlines ----------------------------------------------------------------------


def test_the_three_phases_follow_from_one_start():
    plan = deadlines()
    assert plan.started_at == START
    assert plan.observation_end_at == plan.provider_deadline_at == START + timedelta(seconds=600)
    assert plan.drain_deadline_at == plan.observation_end_at + timedelta(seconds=30)
    assert plan.watchdog_term_at == plan.drain_deadline_at + timedelta(seconds=60)  # default
    assert plan.watchdog_kill_at == plan.watchdog_term_at + timedelta(seconds=90)  # default
    custom = deadlines(term_grace_seconds=5, kill_grace_seconds=7)
    assert custom.watchdog_kill_at - custom.drain_deadline_at == timedelta(seconds=12)


def test_deadlines_round_trip_through_json():
    plan = deadlines()
    data = plan.as_json()
    assert data == {
        "started_at": "2026-12-06T12:00:00+00:00",
        "observation_end_at": "2026-12-06T12:10:00+00:00",
        "provider_deadline_at": "2026-12-06T12:10:00+00:00",
        "drain_deadline_at": "2026-12-06T12:10:30+00:00",
        "watchdog_term_at": "2026-12-06T12:11:30+00:00",
        "watchdog_kill_at": "2026-12-06T12:13:00+00:00",
    }
    assert RunDeadlines.from_json(json.loads(json.dumps(data))) == plan


@pytest.mark.parametrize(
    "start",
    [
        datetime(2026, 12, 6, 12, 0),
        datetime(2026, 12, 6, 13, 0, tzinfo=timezone(timedelta(hours=1))),
    ],
)
def test_deadlines_need_an_aware_utc_start(start):
    with pytest.raises(ValueError, match="aware UTC"):
        deadlines(start)


@pytest.mark.parametrize(
    "field",
    ["approved_seconds", "local_drain_limit_seconds", "term_grace_seconds", "kill_grace_seconds"],
)
@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True])
def test_every_duration_is_positive_and_finite(field, value):
    with pytest.raises(ValueError):
        deadlines(**{field: value})


def test_constructed_deadlines_must_be_strictly_ordered():
    plan = deadlines()
    fields = plan.as_json().keys()
    values = {name: getattr(plan, name) for name in fields}
    with pytest.raises(ValueError, match="provider deadline"):
        RunDeadlines(**values | {"provider_deadline_at": plan.drain_deadline_at})
    with pytest.raises(ValueError, match="strictly ordered"):
        RunDeadlines(**values | {"watchdog_kill_at": plan.watchdog_term_at})
    with pytest.raises(ValueError, match="strictly ordered"):
        RunDeadlines(**values | {"drain_deadline_at": plan.watchdog_kill_at})
    with pytest.raises(ValueError, match="strictly ordered"):
        RunDeadlines(
            **values
            | {"observation_end_at": plan.started_at, "provider_deadline_at": plan.started_at}
        )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data.pop("watchdog_kill_at"),
        lambda data: data.update(extra="x"),
        lambda data: data.update(watchdog_term_at=12),
        lambda data: data.update(started_at="2026-12-06T12:00:00"),  # naive
        lambda data: data.update(watchdog_term_at="not a time"),
    ],
)
def test_malformed_json_deadlines_are_refused(mutate):
    data: dict[str, Any] = dict(deadlines().as_json())
    mutate(data)
    with pytest.raises(ValueError):
        RunDeadlines.from_json(data)


# -- a fake process table and clock -----------------------------------------------------


class FakeTable:
    """One observer process that reacts to signals as configured."""

    def __init__(self, clock: "FakeClock", *, ignore_term: bool = False) -> None:
        self.clock = clock
        self.rows: dict[int, ProcessRow] = {
            PID: ProcessRow(PID, "S", LSTART, f"python -m {COMMAND_MARKER} discovery-live", PRECISE)
        }
        self.ignore_term = ignore_term
        self.events: list[tuple[Any, ...]] = []
        self.ignore_kill = False

    def read(self, pid: int) -> ProcessRow | None:
        self.events.append(("read", pid))
        return self.rows.get(pid)

    def kill(self, pid: int, number: int) -> None:
        self.events.append(("kill", pid, number, self.clock.now))
        if number == signal.SIGKILL and not self.ignore_kill:
            self.rows.pop(pid, None)
        elif number == signal.SIGTERM and not self.ignore_term:
            self.rows.pop(pid, None)

    @property
    def signals(self) -> list[tuple[int, int, datetime]]:
        return [(item[1], item[2], item[3]) for item in self.events if item[0] == "kill"]


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
        assert len(self.sleeps) < 100_000, "the watchdog never finished"


def identity_file(tmp_path: Path, table: FakeTable, plan: RunDeadlines | None = None) -> Path:
    path = tmp_path / "observer.identity.json"
    write_identity(path, plan or deadlines(), KEY, pid=PID, read=table.read)
    return path


def watchdog(path: Path, table: FakeTable, clock: FakeClock, **kwargs: Any) -> Watchdog:
    log: list[dict[str, Any]] = []
    dog = Watchdog(
        path,
        poll_seconds=1.0,
        clock=clock,
        sleep=clock.sleep,
        read=table.read,
        kill=table.kill,
        log=log.append,
        own_pid=1234,
        **kwargs,
    )
    dog.log = log  # type: ignore[attr-defined]
    return dog


# -- identity file ----------------------------------------------------------------------


def test_the_identity_file_is_the_observers_own_and_never_overwritten(tmp_path):
    table = FakeTable(FakeClock(START))
    path = identity_file(tmp_path, table)
    assert path.stat().st_mode & 0o777 == 0o600
    data = json.loads(path.read_text())
    assert data["pid"] == PID and data["process_start"] == LSTART
    assert data["command_marker"] == COMMAND_MARKER and data["approval_key"] == KEY
    assert data["deadlines"] == deadlines().as_json()
    assert sorted(item.name for item in tmp_path.iterdir()) == [path.name]  # no temp left
    before = path.read_bytes()
    with pytest.raises(IdentityError, match="never overwritten"):
        write_identity(path, deadlines(), "OTHER", pid=PID, read=table.read)
    assert path.read_bytes() == before
    identity = load_identity(path)
    assert (identity.pid, identity.deadlines) == (PID, deadlines())


def test_a_process_without_the_marker_writes_no_identity(tmp_path):
    table = FakeTable(FakeClock(START))
    table.rows[PID] = ProcessRow(PID, "S", LSTART, "python other.py")
    with pytest.raises(IdentityError, match="does not contain"):
        write_identity(tmp_path / "x.json", deadlines(), KEY, pid=PID, read=table.read)
    with pytest.raises(IdentityError, match="not in the process table"):
        write_identity(tmp_path / "x.json", deadlines(), KEY, pid=99, read=table.read)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "change",
    [
        {"pid": 1},
        {"pid": 0},
        {"pid": -5},
        {"pid": True},
        {"command_marker": "python"},
        {"process_start": ""},
        {"approval_key": ""},
        {"schema": "other"},
        {"deadlines": {"started_at": "2026-12-06T12:00:00+00:00"}},
    ],
)
def test_an_invalid_identity_file_is_refused_without_a_signal(tmp_path, change):
    clock = FakeClock(START + timedelta(hours=1))  # long past every deadline
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)
    path.chmod(0o600)
    data = json.loads(path.read_text()) | change
    path.write_text(json.dumps(data))
    dog = watchdog(path, table, clock)
    assert dog.run() == EXIT_REFUSED
    assert table.signals == [] and dog.signals == []
    assert dog.log[-1]["event"] == "refused"  # type: ignore[attr-defined]


def test_an_identity_file_others_can_write_is_refused(tmp_path):
    clock = FakeClock(START + timedelta(hours=1))
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)
    path.chmod(0o666)
    assert watchdog(path, table, clock).run() == EXIT_REFUSED
    assert table.signals == []


def test_a_missing_identity_file_is_refused(tmp_path, capsys):
    assert watchdog_main(["--identity-file", str(tmp_path / "none.json")]) == EXIT_REFUSED
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["event"] == "refused" and line["reason"] == "identity_file"


def test_the_watchdog_never_signals_itself(tmp_path):
    clock = FakeClock(START + timedelta(hours=1))
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)
    dog = Watchdog(path, read=table.read, kill=table.kill, log=lambda _: None, own_pid=PID)
    assert dog.run() == EXIT_REFUSED and table.signals == []


# -- signalling -------------------------------------------------------------------------


def test_nothing_before_the_term_time_then_term_once(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock)
    dog = watchdog(identity_file(tmp_path, table, plan), table, clock)
    assert dog.run() == EXIT_GONE
    assert [(pid, number) for pid, number, _ in table.signals] == [(PID, signal.SIGTERM)]
    sent_at = table.signals[0][2]
    assert plan.watchdog_term_at <= sent_at < plan.watchdog_term_at + timedelta(seconds=1)
    assert dog.log[-1]["event"] == "observer_gone"  # type: ignore[attr-defined]


def test_a_term_ignoring_observer_is_killed_at_the_kill_time(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock, ignore_term=True)
    dog = watchdog(identity_file(tmp_path, table, plan), table, clock)
    assert dog.run() == EXIT_GONE
    assert [(pid, number) for pid, number, _ in table.signals] == [
        (PID, signal.SIGTERM),
        (PID, signal.SIGKILL),
    ]
    term_at, kill_at = table.signals[0][2], table.signals[1][2]
    assert plan.watchdog_term_at <= term_at < plan.watchdog_term_at + timedelta(seconds=1)
    assert plan.watchdog_kill_at <= kill_at < plan.watchdog_kill_at + timedelta(seconds=1)
    assert dog.signals == [(PID, signal.SIGTERM), (PID, signal.SIGKILL)]


def test_an_observer_that_ends_on_its_own_gets_no_signal(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock)
    original = table.read

    def read(pid: int) -> ProcessRow | None:
        if clock.now >= plan.drain_deadline_at:
            table.rows.pop(pid, None)  # a clean stop within the drain deadline
        return original(pid)

    table.read = read  # type: ignore[method-assign]
    assert watchdog(identity_file(tmp_path, table, plan), table, clock).run() == EXIT_GONE
    assert table.signals == []


def test_still_running_after_kill_is_reported(tmp_path):
    clock = FakeClock(START)
    table = FakeTable(clock, ignore_term=True)
    table.ignore_kill = True
    dog = watchdog(identity_file(tmp_path, table), table, clock, kill_confirm_seconds=5)
    assert dog.run() == EXIT_STILL_RUNNING
    assert [number for _, number, _ in table.signals] == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (ProcessRow(PID, "S", "Sat Dec 12 01:00:00 2026", f"python -m {COMMAND_MARKER}"), "start"),
        (ProcessRow(PID, "S", LSTART, "/usr/bin/caffeinate -i", PRECISE), "command"),
        (None, "process_missing"),
        (ProcessRow(PID, "Z", LSTART, f"python -m {COMMAND_MARKER}"), "process_missing"),
    ],
)
def test_a_pid_that_is_not_the_observer_at_start_is_refused(tmp_path, row, reason):
    clock = FakeClock(START + timedelta(hours=1))  # due for TERM and KILL at once
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)
    if row is None:
        table.rows.clear()
    else:
        table.rows[PID] = row
    dog = watchdog(path, table, clock)
    assert dog.run() == EXIT_REFUSED
    assert table.signals == []
    assert reason in dog.log[-1]["reason"]  # type: ignore[attr-defined]


def test_an_unreadable_process_table_means_no_signal(tmp_path):
    clock = FakeClock(START + timedelta(hours=1))
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)

    def broken(pid: int) -> ProcessRow | None:
        raise ProcessTableError("ps exited 9")

    table.read = broken  # type: ignore[method-assign]
    assert watchdog(path, table, clock).run() == EXIT_REFUSED
    assert table.signals == []


def test_identity_is_read_again_immediately_before_every_signal(tmp_path):
    clock = FakeClock(START)
    table = FakeTable(clock, ignore_term=True)
    dog = watchdog(identity_file(tmp_path, table), table, clock)
    table.events.clear()
    assert dog.run() == EXIT_GONE
    kills = [index for index, item in enumerate(table.events) if item[0] == "kill"]
    assert len(kills) == 2
    for index in kills:
        assert table.events[index - 1] == ("read", PID)


@pytest.mark.parametrize("reused_before", ["TERM", "KILL"])
def test_a_reused_pid_never_gets_the_signal(tmp_path, reused_before):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock, ignore_term=True)
    path = identity_file(tmp_path, table, plan)
    due = plan.watchdog_term_at if reused_before == "TERM" else plan.watchdog_kill_at
    original = table.read
    stranger = ProcessRow(PID, "S", "Sat Dec 12 01:00:00 2026", f"python -m {COMMAND_MARKER}")

    def read(pid: int) -> ProcessRow | None:
        # The observer died and another process got its pid right at `due`.
        if clock.now >= due:
            table.rows[pid] = stranger
        return original(pid)

    table.read = read  # type: ignore[method-assign]
    dog = watchdog(path, table, clock)
    assert dog.run() == EXIT_REFUSED
    expected = [] if reused_before == "TERM" else [signal.SIGTERM]
    assert [number for _, number, _ in table.signals] == expected
    assert dog.log[-1]["reason"] == "start_mismatch"  # type: ignore[attr-defined]


def test_a_pid_reused_between_the_poll_and_the_signal_is_spared(tmp_path):
    # Only the read inside the signal step sees the stranger: still no signal.
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table, plan)
    original = table.read
    reads_at_term: list[int] = []

    def read(pid: int) -> ProcessRow | None:
        if clock.now >= plan.watchdog_term_at:
            reads_at_term.append(pid)
            if len(reads_at_term) == 2:
                table.rows[pid] = ProcessRow(pid, "S", LSTART, "/usr/bin/caffeinate -i", PRECISE)
        return original(pid)

    table.read = read  # type: ignore[method-assign]
    dog = watchdog(path, table, clock)
    assert dog.run() == EXIT_REFUSED
    assert table.signals == []


# -- the process table ------------------------------------------------------------------


def test_the_process_table_reports_this_process():
    row = read_process(os.getpid())
    assert row is not None and row.pid == os.getpid() and not row.zombie
    assert len(row.started.split()) == 5  # e.g. "Fri Dec 11 11:15:17 2026"
    assert read_process(os.getpid()) == row  # stable across reads


def test_the_process_table_has_no_row_for_a_finished_process():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert read_process(child.pid) is None


# -- real processes ---------------------------------------------------------------------

STANDIN = """
    # A stand-in observer: it writes its identity itself, like `discovery-live`.
    import signal, sys, time
    from datetime import UTC, datetime
    from pathlib import Path

    from src.solana.live.deadlines import RunDeadlines
    from src.solana.live.watchdog import write_identity

    _, marker, identity, ignore_term = sys.argv
    assert marker == "src.solana.live.run"
    if ignore_term == "1":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    plan = RunDeadlines.build(
        datetime.now(UTC),
        approved_seconds=0.5,
        local_drain_limit_seconds=0.5,
        term_grace_seconds=0.5,
        kill_grace_seconds=1.5,
    )
    write_identity(Path(identity), plan, "FIXTURE-WATCHDOG")
    time.sleep(120)
"""
# Topology A, like macOS `caffeinate -i <cmd>`: the wrapper forks a helper
# child, then runs the observer in its own (parent) process. A launcher's
# child-pid guess would point at the helper.
CAFFEINATE_LIKE = """
    import os, sys, time
    from pathlib import Path

    _, helper_file, *observer = sys.argv
    helper = os.fork()
    if helper == 0:
        time.sleep(120)
        os._exit(0)
    Path(helper_file).write_text(str(helper))
    os.execv(sys.executable, [sys.executable, *observer])
"""
# Topology B: the observer is the wrapper's child; the wrapper outlives it.
PARENT_WRAPPER = """
    import subprocess, sys, time
    from pathlib import Path

    _, result_file, *observer = sys.argv
    child = subprocess.Popen([sys.executable, *observer])
    Path(result_file).write_text(str(child.wait()))
    time.sleep(120)
"""


def _script(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(textwrap.dedent(body))
    return path


def _wait_for(path: Path, timeout: float = 20.0) -> None:
    ends = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < ends, f"{path.name} never appeared"
        time.sleep(0.02)


def _alive(pid: int, script: Path) -> bool:
    row = read_process(pid)
    return row is not None and not row.zombie and str(script) in row.command


def _reap(process: subprocess.Popen[Any] | None) -> None:
    if process is None:
        return
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def _kill_if_ours(pid: int | None, script: Path) -> None:
    # Only a process still running one of this test's scripts is killed.
    if pid is not None and _alive(pid, script):
        os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("ignore_term", [False, True])
@pytest.mark.parametrize("topology", ["caffeinate_like", "parent_wrapper"])
def test_the_watchdog_signals_the_self_reported_observer_only(tmp_path, topology, ignore_term):
    standin = _script(tmp_path, "observer_standin.py", STANDIN)
    identity = tmp_path / "observer.identity.json"
    side_file = tmp_path / "side"
    observer_argv = [str(standin), COMMAND_MARKER, str(identity), "1" if ignore_term else "0"]
    environ = os.environ | {"PYTHONPATH": str(BACKEND)}
    if topology == "caffeinate_like":
        wrapper = _script(tmp_path, "caffeinate_like.py", CAFFEINATE_LIKE)
    else:
        wrapper = _script(tmp_path, "parent_wrapper.py", PARENT_WRAPPER)
    launched: subprocess.Popen[Any] | None = None
    dog: subprocess.Popen[str] | None = None
    observer_pid = helper_pid = None
    try:
        launched = subprocess.Popen(
            [sys.executable, str(wrapper), str(side_file), *observer_argv],
            cwd=BACKEND,
            env=environ,
        )
        _wait_for(identity)
        data = json.loads(identity.read_text())
        observer_pid = data["pid"]
        if topology == "caffeinate_like":
            _wait_for(side_file)
            helper_pid = int(side_file.read_text())
            # exec kept the wrapper's pid: the observer *is* the wrapper's
            # process, and the guessable child is only the helper.
            assert observer_pid == launched.pid != helper_pid
        else:
            assert observer_pid != launched.pid
        plan = RunDeadlines.from_json(data["deadlines"])
        dog = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "src.solana.live.watchdog",
                "--identity-file",
                str(identity),
                "--poll-seconds",
                "0.05",
            ],
            cwd=BACKEND,
            env=environ,
            stdout=subprocess.PIPE,
            text=True,
        )
        out, _ = dog.communicate(timeout=60)
        assert dog.returncode == EXIT_GONE, out
        lines = [json.loads(line) for line in out.splitlines()]
        sent = [line for line in lines if line["event"] == "signal_sent"]
        expected = ["SIGTERM", "SIGKILL"] if ignore_term else ["SIGTERM"]
        assert [line["signal"] for line in sent] == expected
        assert {line["pid"] for line in sent} == {observer_pid}  # never any other pid
        assert datetime.fromisoformat(sent[0]["at"]) >= plan.watchdog_term_at
        if ignore_term:
            assert datetime.fromisoformat(sent[1]["at"]) >= plan.watchdog_kill_at
        expected_code = -signal.SIGKILL if ignore_term else -signal.SIGTERM
        if topology == "caffeinate_like":
            assert launched.wait(timeout=10) == expected_code
            assert helper_pid is not None and _alive(helper_pid, wrapper)  # untouched
        else:
            _wait_for(side_file)
            assert int(side_file.read_text()) == expected_code
            assert launched.poll() is None  # the wrapper is untouched
    finally:
        if dog is not None and dog.poll() is None:
            dog.kill()
            dog.wait(timeout=10)
        _kill_if_ours(helper_pid, wrapper)
        _kill_if_ours(observer_pid, standin)
        _reap(launched)


# -- the combined observer --------------------------------------------------------------


class _TimedHttp:
    def __init__(self, port: Any, clock: SimulatedClock) -> None:
        self.port, self.clock = port, clock
        self.sent_at: list[datetime] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> Any:
        self.sent_at.append(self.clock.wall())
        return await self.port.post(url, body, timeout_seconds=timeout_seconds)


class _TimedConnection:
    def __init__(self, connection: Any, sent_at: list[datetime], clock: SimulatedClock) -> None:
        self._connection, self._sent_at, self._clock = connection, sent_at, clock

    async def send(self, text: str) -> None:
        self._sent_at.append(self._clock.wall())
        await self._connection.send(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


class _TimedWs:
    def __init__(self, port: Any, clock: SimulatedClock) -> None:
        self.port, self.clock = port, clock
        self.connected_at: list[datetime] = []
        self.sent_at: list[datetime] = []

    async def connect(self, url: str, *, timeout_seconds: float) -> Any:
        self.connected_at.append(self.clock.wall())
        connection = await self.port.connect(url, timeout_seconds=timeout_seconds)
        return _TimedConnection(connection, self.sent_at, self.clock)


async def test_the_run_records_its_deadlines_and_sends_nothing_after_the_provider_deadline(
    live_sessions,
):
    from tests.solana.test_live03_guards import guarded

    clock = SimulatedClock()
    run, ws, http = guarded(live_sessions, clock, duration=40)
    timed_http, timed_ws = _TimedHttp(http, clock), _TimedWs(ws, clock)
    run._http = (timed_http, run._http[1])
    run._ws = (timed_ws, run._ws[1])
    handed: list[tuple[RunDeadlines, int, float]] = []
    run._on_deadlines = lambda plan: handed.append((plan, len(http.calls), clock.now))
    result = await asyncio.wait_for(run.run(asyncio.Event()), 30)

    assert result.stop_reason == "DURATION_REACHED"
    plan = run.deadlines
    assert plan is not None and handed == [(plan, 0, 0.0)]  # before anything was sent
    assert plan.started_at == START
    assert plan.provider_deadline_at == START + timedelta(seconds=40)
    window = result.stats["window"]
    assert (
        window["provider_deadline_at"]
        == window["window_end_at"]
        == plan.as_json()["observation_end_at"]
    )
    assert datetime.fromisoformat(window["drain_deadline_at"]) == datetime.fromisoformat(
        window["window_end_at"]
    ) + timedelta(seconds=LOCAL_DRAIN_LIMIT_SECONDS)
    assert window["watchdog_term_at"] == plan.as_json()["watchdog_term_at"]
    assert window["watchdog_kill_at"] == plan.as_json()["watchdog_kill_at"]
    # Simulated time jumps through the task drain (its timeout is real time), so
    # only the record's consistency is checked here; test_data_quality checks
    # the real-clock drain against the deadline.
    stopped = datetime.fromisoformat(window["stopped_at"])
    assert window["drain_within_deadline"] is (stopped <= plan.drain_deadline_at)
    # Provider activity happened, and none of it started at or after the deadline.
    assert timed_http.sent_at and timed_ws.connected_at and timed_ws.sent_at
    for moment in (*timed_http.sent_at, *timed_ws.connected_at, *timed_ws.sent_at):
        assert moment < plan.provider_deadline_at
    assert window["helius_requests_after_window"] == 0


async def test_the_identity_hook_writes_the_runs_own_deadlines(live_sessions, tmp_path):
    from src.solana.live.run import Refused, identity_hook
    from tests.solana.test_live03_guards import guarded

    clock = SimulatedClock()
    run, _, _ = guarded(live_sessions, clock, duration=10)
    path = tmp_path / "identity.json"

    def own(pid: int) -> ProcessRow:
        return ProcessRow(pid, "S", LSTART, f"python -m {COMMAND_MARKER} discovery-live", PRECISE)

    run._on_deadlines = identity_hook(path, KEY, read=own)
    await asyncio.wait_for(run.run(asyncio.Event()), 30)
    identity = load_identity(path)
    assert identity.pid == os.getpid() and identity.approval_key == KEY
    assert run.deadlines is not None and identity.deadlines == run.deadlines
    # A second run on the same path is refused before it opens anything.
    again, _, http = guarded(live_sessions, SimulatedClock(), duration=10, key=KEY + "-2")
    again._on_deadlines = identity_hook(path, KEY, read=own)
    with pytest.raises(Refused, match="never overwritten"):
        await asyncio.wait_for(again.run(asyncio.Event()), 30)
    assert http.calls == []


# -- the command line (`discovery-live --identity-file`) -----------------------------


def test_discovery_live_takes_an_identity_file():
    from src.solana.live.run import parser

    args = parser().parse_args(["discovery-live", "--identity-file", "/x/identity.json"])
    assert args.identity_file == Path("/x/identity.json")
    assert parser().parse_args(["discovery-live"]).identity_file is None


def test_an_identity_file_never_opens_a_consumed_approval(tmp_path, capsys):
    from src.solana.live.run import LIVE03_APPROVAL, main

    path = tmp_path / "identity.json"
    environ = {
        "SOLANA_DISCOVERY_DATABASE_URL": (
            "postgresql+asyncpg://u@/solana_discovery_live02?host=/nonexistent"
        ),
        "SOLANA_LIVE_OBSERVATION_APPROVAL": LIVE03_APPROVAL,
        "SOLANA_RPC_HTTP_URL": "https://rpc.example.invalid/?api-key=secret",
    }
    sys.modules.pop("src.solana.live.net", None)
    assert main(["discovery-live", "--identity-file", str(path)], environ) == 2
    assert "consumed" in capsys.readouterr().err
    assert not path.exists() and "src.solana.live.net" not in sys.modules


def test_the_identity_target_is_checked_before_the_approval_is_claimed(tmp_path):
    from src.solana.live.run import Refused, check_identity_file

    def own(pid: int) -> ProcessRow:
        return ProcessRow(pid, "S", LSTART, f"python -m {COMMAND_MARKER} discovery-live", PRECISE)

    check_identity_file(tmp_path / "new.json", read=own)  # fine: nothing is written
    assert list(tmp_path.iterdir()) == []
    (tmp_path / "old.json").write_text("{}")
    with pytest.raises(Refused, match="never overwritten"):
        check_identity_file(tmp_path / "old.json", read=own)
    with pytest.raises(Refused, match="not a directory"):
        check_identity_file(tmp_path / "missing" / "new.json", read=own)
    # This test process's real command lacks the marker: a watchdog could
    # never verify it, so the observer would refuse before claiming anything.
    with pytest.raises(Refused, match="does not contain"):
        check_identity_file(tmp_path / "new.json")


def test_discovery_live_wires_the_identity_file_into_its_own_run():
    import inspect

    from src.solana.live import run

    source = inspect.getsource(run.command)
    early = source[: source.index('if args.command == "quality-replay"')]
    assert early.index("approve_discovery(environ)") < early.index(
        "check_identity_file(args.identity_file)"
    )
    branch = source[source.index('if args.command == "discovery-live":\n        helius_url') :]
    branch = branch[: branch.index("return await _discovery_live(")]
    helper = inspect.getsource(run._discovery_live)  # the run after its checks
    branch += helper[: helper.index("    finally:")]
    assert "identity_hook(args.identity_file, approval.key)" in branch
