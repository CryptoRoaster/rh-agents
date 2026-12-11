"""An external watchdog for one observer run, bound to the observer's own identity.

    uv run python -m src.solana.live.watchdog --identity-file PATH [--poll-seconds N]

The observer writes the identity file itself (`write_identity`, from
`discovery-live --identity-file PATH`): its own `os.getpid()`, its start time
as the process table reports it, the command marker, its approval key and its
`RunDeadlines`. The watchdog never derives the observer's pid from how it was
launched (`$!`, a wrapper's child, a process group): on macOS `caffeinate -i
<cmd>` runs `<cmd>` in caffeinate's own process and its assertion helper is
the child, so a launcher's guess pointed at the wrong process.

Before it starts and before **every** signal, the watchdog checks the process
table (`ps -o pid= -o stat= -o lstart= -o command= -p <pid>`, C locale, UTC):
the pid exists, its start time equals the recorded one and its command
contains the marker. A mismatch (a reused pid, another program) or an unreadable table means no
signal, ever. It sends SIGTERM once at/after `watchdog_term_at`, SIGKILL
at/after `watchdog_kill_at`, nothing before and nothing to any other pid.

Exit codes: 0 the observer is gone; 2 refused (identity file invalid, process
missing at start, identity mismatch, process table unreadable, signal not
permitted), no signal sent from then on; 3 the observer is still there
`KILL_CONFIRM_SECONDS` after SIGKILL. Every step is one JSON line on stdout.
"""

import argparse
import json
import math
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from src.solana.live.deadlines import RunDeadlines

COMMAND_MARKER: Final = "src.solana.live.run"
# Fixed absolute paths, never looked up in PATH (like the wallet pilot's scan).
PS_BINARIES: Final = ("/bin/ps", "/usr/bin/ps")
IDENTITY_SCHEMA: Final = "rh-solana-observer-identity/1"
KILL_CONFIRM_SECONDS: Final = 30.0
EXIT_GONE: Final = 0
EXIT_REFUSED: Final = 2
EXIT_STILL_RUNNING: Final = 3
# `ps` output must not depend on the caller's locale or time zone: the
# observer and the watchdog read the same start marker.
_PS_ENV: Final = {"LC_ALL": "C", "TZ": "UTC"}


class IdentityError(ValueError):
    """The identity file cannot be written or trusted (fail closed)."""


class ProcessTableError(RuntimeError):
    """The process table could not be read."""


@dataclass(frozen=True)
class ProcessRow:
    pid: int
    state: str
    started: str  # `lstart`, whitespace normalised
    command: str

    @property
    def zombie(self) -> bool:
        return self.state.startswith("Z")


def read_process(pid: int) -> ProcessRow | None:
    """The process table's row for `pid`, None when there is none."""
    ps_binary = next((item for item in PS_BINARIES if os.path.isfile(item)), None)
    if ps_binary is None:
        raise ProcessTableError("ps not found")
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                ps_binary,
                "-o",
                "pid=",
                "-o",
                "stat=",
                "-o",
                "lstart=",
                "-o",
                "command=",
                "-p",
                str(pid),
            ],
            capture_output=True,
            text=True,
            env=dict(_PS_ENV),
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ProcessTableError(type(error).__name__) from None
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        if result.returncode == 1:  # ps: no such process
            return None
        raise ProcessTableError(f"ps exited {result.returncode}")
    parts = lines[0].split(None, 7)  # pid, stat, five lstart fields, command
    if len(lines) != 1 or len(parts) < 7 or not parts[0].isdigit() or int(parts[0]) != pid:
        raise ProcessTableError("unexpected ps output")
    return ProcessRow(
        pid=pid,
        state=parts[1],
        started=" ".join(parts[2:7]),
        command=parts[7] if len(parts) == 8 else "",
    )


ProcessReader = Callable[[int], ProcessRow | None]


# -- the identity file -----------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    pid: int
    process_start: str
    command_marker: str
    approval_key: str
    deadlines: RunDeadlines


def check_identity_target(path: Path, *, read: ProcessReader = read_process) -> None:
    """Refuse early what `write_identity` would refuse later."""
    if not path.parent.is_dir():
        raise IdentityError(f"{path.parent} is not a directory")
    if path.exists() or path.is_symlink():
        raise IdentityError(f"{path} exists: an identity file is never overwritten")
    _own_row(os.getpid(), read)


def _own_row(pid: int, read: ProcessReader) -> ProcessRow:
    try:
        row = read(pid)
    except ProcessTableError as error:
        raise IdentityError(f"process table unreadable: {error}") from None
    if row is None or row.zombie:
        raise IdentityError(f"pid {pid} is not in the process table")
    if COMMAND_MARKER not in row.command:
        raise IdentityError(
            f"this process's command does not contain {COMMAND_MARKER}: "
            "a watchdog could never verify it"
        )
    return row


def write_identity(
    path: Path,
    deadlines: RunDeadlines,
    approval_key: str,
    *,
    pid: int | None = None,
    read: ProcessReader = read_process,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Path:
    """Write the observer's own identity, atomically, mode 0600, never over a file."""
    if not approval_key:
        raise IdentityError("an identity names its approval key")
    pid = os.getpid() if pid is None else pid
    row = _own_row(pid, read)
    payload = {
        "schema": IDENTITY_SCHEMA,
        "pid": pid,
        "process_start": row.started,
        "command_marker": COMMAND_MARKER,
        "approval_key": approval_key,
        "deadlines": deadlines.as_json(),
        "written_at": now().isoformat(),
    }
    path = Path(path)
    if path.exists() or path.is_symlink():
        raise IdentityError(f"{path} exists: an identity file is never overwritten")
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # A hard link appears atomically and, unlike a rename, never replaces
        # a file that appeared meanwhile.
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise IdentityError(f"{path} exists: an identity file is never overwritten") from None
        except OSError as error:
            raise IdentityError(f"cannot place {path}: {type(error).__name__}") from None
    finally:
        Path(temporary).unlink(missing_ok=True)
    return path


def load_identity(path: Path) -> Identity:
    """Read and validate the identity file, or IdentityError."""
    try:
        status = path.lstat()
    except OSError as error:
        raise IdentityError(f"{path} unreadable: {type(error).__name__}") from None
    if not stat.S_ISREG(status.st_mode):
        raise IdentityError(f"{path} is not a regular file")
    if status.st_uid != os.getuid() or status.st_mode & 0o022:
        raise IdentityError(f"{path} must belong to this user and be writable by no one else")
    try:
        data: Any = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise IdentityError(f"{path} is not valid JSON: {type(error).__name__}") from None
    if not isinstance(data, dict) or data.get("schema") != IDENTITY_SCHEMA:
        raise IdentityError(f"{path} is not an identity file ({IDENTITY_SCHEMA})")
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        raise IdentityError("pid must be an integer above 1")
    start, marker, key = (data.get(k) for k in ("process_start", "command_marker", "approval_key"))
    if not isinstance(start, str) or not start.strip():
        raise IdentityError("process_start is missing")
    if marker != COMMAND_MARKER:
        raise IdentityError(f"command_marker must be {COMMAND_MARKER}")
    if not isinstance(key, str) or not key:
        raise IdentityError("approval_key is missing")
    try:
        deadlines = RunDeadlines.from_json(data.get("deadlines"))
    except ValueError as error:
        raise IdentityError(f"deadlines: {error}") from None
    return Identity(pid, " ".join(start.split()), marker, key, deadlines)


# -- the watchdog ------------------------------------------------------------------------


def _print_line(record: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(record, sort_keys=True) + "\n")
    sys.stdout.flush()


class Watchdog:
    def __init__(
        self,
        identity_file: Path,
        *,
        poll_seconds: float = 1.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        read: ProcessReader = read_process,
        kill: Callable[[int, int], None] = os.kill,
        log: Callable[[dict[str, Any]], None] = _print_line,
        kill_confirm_seconds: float = KILL_CONFIRM_SECONDS,
        own_pid: int | None = None,
    ) -> None:
        if not (math.isfinite(poll_seconds) and poll_seconds > 0):
            raise ValueError("poll_seconds must be positive")
        self.identity_file = Path(identity_file)
        self.poll_seconds = poll_seconds
        self._clock, self._sleep, self._read, self._kill = clock, sleep, read, kill
        self._log = log
        self.kill_confirm_seconds = kill_confirm_seconds
        self.own_pid = os.getpid() if own_pid is None else own_pid
        self.signals: list[tuple[int, int]] = []  # (pid, signal) actually sent

    def _emit(self, event: str, **fields: Any) -> None:
        self._log({"at": self._clock().isoformat(), "event": event, **fields})

    def _check(self, identity: Identity) -> str:
        """`ok`, `gone`, or why the pid is not (or no longer) the observer."""
        try:
            row = self._read(identity.pid)
        except ProcessTableError as error:
            return f"process_table_unreadable:{error}"
        if row is None or row.zombie:
            return "gone"
        if row.started != identity.process_start:
            return "start_mismatch"
        if identity.command_marker not in row.command:
            return "command_mismatch"
        return "ok"

    def _signal(self, identity: Identity, number: signal.Signals) -> int | None:
        """Re-verify, then signal; an exit code when the watchdog is done."""
        verdict = self._check(identity)
        if verdict == "gone":
            self._emit("observer_gone", pid=identity.pid)
            return EXIT_GONE
        if verdict != "ok":
            self._emit("refused", reason=verdict, pid=identity.pid, signal=number.name)
            return EXIT_REFUSED
        try:
            self._kill(identity.pid, number)
        except ProcessLookupError:
            self._emit("observer_gone", pid=identity.pid)
            return EXIT_GONE
        except PermissionError:
            self._emit("refused", reason="signal_not_permitted", pid=identity.pid)
            return EXIT_REFUSED
        self.signals.append((identity.pid, int(number)))
        self._emit("signal_sent", pid=identity.pid, signal=number.name)
        return None

    def run(self) -> int:
        try:
            identity = load_identity(self.identity_file)
        except IdentityError as error:
            self._emit("refused", reason="identity_file", detail=str(error))
            return EXIT_REFUSED
        if identity.pid == self.own_pid:
            self._emit("refused", reason="own_pid", pid=identity.pid)
            return EXIT_REFUSED
        verdict = self._check(identity)
        if verdict != "ok":
            reason = "process_missing" if verdict == "gone" else verdict
            self._emit("refused", reason=reason, pid=identity.pid)
            return EXIT_REFUSED
        deadlines = identity.deadlines
        self._emit(
            "watching",
            pid=identity.pid,
            approval_key=identity.approval_key,
            deadlines=deadlines.as_json(),
        )
        term_sent: datetime | None = None
        kill_sent: datetime | None = None
        while True:
            verdict = self._check(identity)
            if verdict == "gone":
                self._emit("observer_gone", pid=identity.pid)
                return EXIT_GONE
            if verdict != "ok":
                self._emit("refused", reason=verdict, pid=identity.pid)
                return EXIT_REFUSED
            now = self._clock()
            if term_sent is None and now >= deadlines.watchdog_term_at:
                if (code := self._signal(identity, signal.SIGTERM)) is not None:
                    return code
                term_sent = now
                continue
            if kill_sent is None and now >= deadlines.watchdog_kill_at:
                if (code := self._signal(identity, signal.SIGKILL)) is not None:
                    return code
                kill_sent = now
                continue
            if kill_sent is not None:
                if (now - kill_sent).total_seconds() >= self.kill_confirm_seconds:
                    self._emit("still_running_after_kill", pid=identity.pid)
                    return EXIT_STILL_RUNNING
                wait = self.poll_seconds
            else:
                due = (
                    deadlines.watchdog_term_at if term_sent is None else deadlines.watchdog_kill_at
                )
                wait = min(self.poll_seconds, max(0.0, (due - now).total_seconds()))
            self._sleep(wait)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.solana.live.watchdog")
    parser.add_argument("--identity-file", type=Path, required=True)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args(argv)
    if not (math.isfinite(args.poll_seconds) and 0 < args.poll_seconds <= 60):
        parser.error("--poll-seconds must be within (0, 60]")
    return Watchdog(args.identity_file, poll_seconds=args.poll_seconds).run()


__all__ = [
    "COMMAND_MARKER",
    "EXIT_GONE",
    "EXIT_REFUSED",
    "EXIT_STILL_RUNNING",
    "Identity",
    "IdentityError",
    "ProcessReader",
    "ProcessRow",
    "ProcessTableError",
    "Watchdog",
    "check_identity_target",
    "load_identity",
    "read_process",
    "write_identity",
]


if __name__ == "__main__":
    raise SystemExit(main())
