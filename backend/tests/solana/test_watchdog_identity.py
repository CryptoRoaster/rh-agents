"""The watchdog's identity v2: what `lstart` and a bare `kill` could not tell apart.

Counter-checks, each with zero signals sent:

- a pid reused within the same second by a program with the same marker
  (same `lstart`, same command, different kernel start record);
- the observer exits, or execs another image, between the poll and the signal
  (the guard armed before verification sees it);
- no kernel-bound guard on this platform;
- a second watchdog, or a replay, on an already claimed identity;
- a leftover identity long past its kill deadline;
- version-1, incomplete or malformed identity files.

Real processes: the kernel start record is stable for one process and differs
between two processes started within the same second; a guard refuses to
signal a process that has exited.
"""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from src.solana.live import procid
from src.solana.live.procid import GuardUnavailable, platform_guard, precise_start, resolution
from src.solana.live.watchdog import (
    EXIT_GONE,
    EXIT_REFUSED,
    IdentityError,
    ProcessRow,
    Watchdog,
    load_identity,
    read_process,
    write_identity,
)
from tests.solana.test_watchdog import (
    COMMAND_MARKER,
    KEY,
    LSTART,
    PID,
    PRECISE,
    START,
    FakeClock,
    FakeTable,
    deadlines,
    identity_file,
    watchdog,
)


class FakeGuard:
    """A guard whose observations the test sets; records every signal."""

    def __init__(self, table: FakeTable, pid: int) -> None:
        self.table, self.pid = table, pid
        self.seen: str | None = None
        self.closed = False

    def changed(self) -> str | None:
        return self.seen

    def send(self, number: int) -> None:
        if self.seen is not None:
            raise ProcessLookupError(self.pid)
        self.table.kill(self.pid, number)

    def close(self) -> None:
        self.closed = True


def guarded(path: Path, table: FakeTable, clock: FakeClock) -> tuple[Watchdog, list[FakeGuard]]:
    guards: list[FakeGuard] = []

    def factory(pid: int) -> FakeGuard:
        guards.append(FakeGuard(table, pid))
        return guards[-1]

    log: list[dict[str, Any]] = []
    dog = Watchdog(
        path,
        poll_seconds=1.0,
        clock=clock,
        sleep=clock.sleep,
        read=table.read,
        guard=factory,
        log=log.append,
        own_pid=1234,
    )
    dog.log = log  # type: ignore[attr-defined]
    return dog, guards


# -- the same second ----------------------------------------------------------------------


def test_a_pid_reused_in_the_same_second_with_the_same_marker_is_refused(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock, ignore_term=True)
    path = identity_file(tmp_path, table, plan)
    original = table.read
    # Same pid, same lstart (one-second resolution), same command marker:
    # only the kernel start record tells the successor apart.
    twin = ProcessRow(
        PID, "S", LSTART, f"python -m {COMMAND_MARKER} discovery-live", "test:1797000917.750000"
    )

    def read(pid: int) -> ProcessRow | None:
        if clock.now >= plan.watchdog_term_at:
            table.rows[pid] = twin
        return original(pid)

    table.read = read  # type: ignore[method-assign]
    dog = watchdog(path, table, clock)
    assert dog.run() == EXIT_REFUSED
    assert table.signals == []
    assert dog.log[-1]["reason"] == "precise_start_mismatch"  # type: ignore[attr-defined]


def test_an_identity_is_only_written_with_a_kernel_start_record(tmp_path):
    clock = FakeClock(START)
    table = FakeTable(clock)
    table.rows[PID] = ProcessRow(PID, "S", LSTART, f"python -m {COMMAND_MARKER}", None)
    with pytest.raises(IdentityError, match="kernel start record"):
        write_identity(tmp_path / "id.json", deadlines(), KEY, pid=PID, read=table.read)
    assert not (tmp_path / "id.json").exists()


# -- between check and signal -------------------------------------------------------------


def test_an_exit_seen_by_the_guard_before_the_signal_means_no_signal(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table, plan)
    dog, guards = guarded(path, table, clock)
    original = table.read

    def read(pid: int) -> ProcessRow | None:
        # The table still shows the observer (a stale read), but the kernel
        # already reported its exit to the guard.
        if clock.now >= plan.watchdog_term_at:
            guards[0].seen = "exited"
        return original(pid)

    table.read = read  # type: ignore[method-assign]
    dog._read = read  # type: ignore[attr-defined]
    assert dog.run() == EXIT_GONE
    assert table.signals == []
    assert guards[0].closed


def test_an_exec_seen_by_the_guard_means_no_signal(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table, plan)
    dog, guards = guarded(path, table, clock)
    original = table.read

    def read(pid: int) -> ProcessRow | None:
        if clock.now >= plan.watchdog_term_at:
            guards[0].seen = "replaced"
        return original(pid)

    dog._read = read  # type: ignore[attr-defined]
    assert dog.run() == EXIT_REFUSED
    assert table.signals == []
    assert dog.log[-1]["reason"] == "process_image_changed"  # type: ignore[attr-defined]


def test_the_guard_is_armed_before_the_identity_is_verified(tmp_path):
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)
    order: list[str] = []
    original = table.read

    def read(pid: int) -> ProcessRow | None:
        order.append("verify")
        return original(pid)

    def factory(pid: int) -> FakeGuard:
        order.append("arm")
        return FakeGuard(table, pid)

    dog = Watchdog(
        path,
        clock=clock,
        sleep=clock.sleep,
        read=read,
        guard=factory,
        log=lambda _: None,
        own_pid=1,
    )
    assert dog.run() == EXIT_GONE
    assert order[0] == "arm" and order[1] == "verify"


def test_without_a_kernel_bound_guard_nothing_is_signalled(tmp_path):
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)

    def unavailable(pid: int) -> FakeGuard:
        raise GuardUnavailable("none here")

    log: list[dict[str, Any]] = []
    dog = Watchdog(
        path,
        clock=clock,
        sleep=clock.sleep,
        read=table.read,
        guard=unavailable,
        log=log.append,
        own_pid=1,
    )
    assert dog.run() == EXIT_REFUSED
    assert log[-1]["reason"] == "no_process_guard"
    assert table.signals == []


# -- replay and leftovers -----------------------------------------------------------------


def test_an_identity_is_claimed_once(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table, plan)
    first = watchdog(path, table, clock)
    assert first.run() == EXIT_GONE  # TERM at the term time ends the fake observer
    claim = path.with_name(path.name + ".claim")
    assert json.loads(claim.read_text())["run_nonce"] == load_identity(path).run_nonce
    assert oct(claim.stat().st_mode & 0o777) == "0o600"
    # The same file again (a second watchdog, or a replay after a restart of
    # the observer under the same pid): refused before anything is signalled.
    table.rows[PID] = ProcessRow(PID, "S", LSTART, f"python -m {COMMAND_MARKER}", PRECISE)
    clock.now = START
    sent = len(table.signals)
    second = watchdog(path, table, clock)
    assert second.run() == EXIT_REFUSED
    assert second.log[-1]["reason"] == "identity_claim"  # type: ignore[attr-defined]
    assert len(table.signals) == sent


def test_a_leftover_identity_long_after_its_kill_time_is_refused(tmp_path):
    plan = deadlines()
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table, plan)
    clock.now = plan.watchdog_kill_at + timedelta(hours=2)
    dog = watchdog(path, table, clock)
    assert dog.run() == EXIT_REFUSED
    assert dog.log[-1]["reason"] == "identity_expired"  # type: ignore[attr-defined]
    assert table.signals == []


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "rh-solana-observer-identity/1"},
        {"process_start_precise": None},
        {"process_start_precise": ""},
        {"run_nonce": None},
        {"run_nonce": "ABC"},
        {"run_nonce": "z" * 32},
    ],
    ids=["v1", "precise-null", "precise-empty", "nonce-null", "nonce-short", "nonce-not-hex"],
)
def test_old_or_incomplete_identity_files_are_refused(tmp_path, change):
    clock = FakeClock(START)
    table = FakeTable(clock)
    path = identity_file(tmp_path, table)
    data = json.loads(path.read_text())
    data.update(change)
    path.chmod(0o600)
    path.write_text(json.dumps(data))
    with pytest.raises(IdentityError):
        load_identity(path)
    dog = watchdog(path, table, clock)
    assert dog.run() == EXIT_REFUSED
    assert table.signals == []


def test_each_identity_carries_its_own_nonce(tmp_path):
    clock = FakeClock(START)
    table = FakeTable(clock)
    one = write_identity(tmp_path / "a.json", deadlines(), KEY, pid=PID, read=table.read)
    two = write_identity(tmp_path / "b.json", deadlines(), KEY, pid=PID, read=table.read)
    assert load_identity(one).run_nonce != load_identity(two).run_nonce
    assert load_identity(one).process_start_precise == PRECISE


# -- real processes -------------------------------------------------------------------------

REAL = pytest.mark.skipif(
    not (sys.platform == "darwin" or sys.platform.startswith("linux")),
    reason="kernel start records are read on macOS and Linux only",
)


@REAL
def test_the_kernel_start_record_is_stable_and_read_with_the_process_table():
    first = precise_start(os.getpid())
    assert first is not None and first == precise_start(os.getpid())
    row = read_process(os.getpid())
    assert row is not None and row.precise == first


@REAL
def test_two_processes_started_in_the_same_second_have_different_start_records():
    # The record is only as fine as the platform keeps it (1 us on macOS, one
    # clock tick on Linux): start the second child three units after the first,
    # still well inside one second, which `lstart` could not tell apart.
    unit = resolution()
    assert unit is not None and unit <= 0.01
    children = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])]
    first = read_process(children[0].pid)
    time.sleep(3 * unit)
    children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"]))
    try:
        rows = [first, read_process(children[1].pid)]
        assert all(row is not None and row.precise for row in rows)
        assert rows[0].precise != rows[1].precise  # type: ignore[union-attr]
    finally:
        for child in children:
            child.kill()
            child.wait()


@REAL
def test_a_finished_process_has_no_start_record():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert precise_start(child.pid) is None


@REAL
def test_a_guard_never_signals_a_process_that_has_exited():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    guard = platform_guard(child.pid)
    try:
        assert guard.changed() is None
        child.terminate()
        child.wait()
        for _ in range(50):
            if guard.changed() == "exited":
                break
            time.sleep(0.02)
        assert guard.changed() == "exited"
        with pytest.raises(ProcessLookupError):
            guard.send(signal.SIGTERM)
    finally:
        guard.close()


@REAL
def test_a_guard_on_a_finished_pid_cannot_be_armed():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    with pytest.raises(ProcessLookupError):
        platform_guard(child.pid)


@pytest.mark.skipif(sys.platform != "darwin", reason="exec is observed by the macOS kqueue guard")
def test_the_macos_guard_sees_an_exec():
    child = subprocess.Popen(["/bin/sh", "-c", "sleep 0.3; exec /bin/sleep 5"])
    guard = platform_guard(child.pid)
    try:
        for _ in range(100):
            if guard.changed() is not None:
                break
            time.sleep(0.02)
        assert guard.changed() == "replaced"
        with pytest.raises(ProcessLookupError):
            guard.send(signal.SIGTERM)
        assert child.poll() is None  # not signalled
    finally:
        guard.close()
        child.kill()
        child.wait()


def test_unknown_platforms_have_no_start_record():
    assert procid.precise_start(os.getpid(), platform="sunos5") is None
    assert procid.precise_start(1) is None


def test_the_resolution_is_stated_per_platform_and_unknown_elsewhere():
    assert resolution(platform="darwin") == 1e-6
    assert resolution(platform="linux") == 1 / os.sysconf("SC_CLK_TCK")
    assert resolution(platform="win32") is None
