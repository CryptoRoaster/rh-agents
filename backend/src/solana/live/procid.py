"""A process's identity below one second, and a signal bound to that process.

Two gaps the `ps` check alone leaves, closed here:

* **The same second.** `ps -o lstart=` has one-second resolution. A pid that
  is reused by another program within the same second, with the same command
  marker, would pass a check on `lstart` and command alone. `precise_start`
  reads the kernel's own start record instead:

  - macOS: `sysctl(CTL_KERN, KERN_PROC, KERN_PROC_PID, pid)` → `kinfo_proc`,
    whose first field is `p_starttime` (`struct timeval`, microseconds);
  - Linux: field 22 of `/proc/<pid>/stat` (start in clock ticks since boot,
    1/`SC_CLK_TCK` seconds, usually 10 ms), bound to
    `/proc/sys/kernel/random/boot_id` so a reboot cannot repeat it.

  `resolution()` states the platform's granularity. Two processes started
  within one unit of it have the same record; on Linux that case is left to
  the pidfd guard below, which is bound to the process, not to its start time.

  Anything else, or any read that does not parse, is `None`: unknown, and an
  unknown identity is never signalled (fail closed).

* **Check, then signal.** Between reading the process table and `kill(2)` the
  process could exit and its pid be reused. `SignalGuard` is armed on the pid
  *before* the identity is verified and stays bound to that process:

  - Linux: a pidfd (`os.pidfd_open`), signalled through
    `signal.pidfd_send_signal`. The descriptor refers to the process it was
    opened on; once that process is gone a signal through it fails instead of
    reaching a successor. No window remains.
  - macOS: a kqueue `EVFILT_PROC` watch for `NOTE_EXIT | NOTE_EXEC` on the
    process it was registered on. Before every signal the queue is read
    without waiting; an exit means the observer is gone, an exec means it is
    no longer the program that was verified, and either means no signal. The
    remaining window is the few microseconds between that read and `kill(2)`,
    in which the observer would have to exit *and* the kernel hand its pid to
    a new process; macOS allocates pids in sequence up to 99 999 before it
    wraps, so that would need tens of thousands of process creations inside
    the window.

  Where neither mechanism exists `platform_guard` raises `GuardUnavailable`
  and the watchdog refuses: it never falls back to a plain `kill` on a pid.
"""

import ctypes
import ctypes.util
import os
import select
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final, Protocol

# macOS <sys/sysctl.h>
_CTL_KERN: Final = 1
_KERN_PROC: Final = 14
_KERN_PROC_PID: Final = 1
# sizeof(struct kinfo_proc) on 64-bit macOS (x86_64 and arm64).
_KINFO_PROC_SIZE: Final = 648
# struct extern_proc: union p_un {timeval p_starttime} @0, p_vmspace @16,
# p_sigacts @24, p_flag @32, p_stat @36, p_pid @40.
_P_PID_OFFSET: Final = 40


class GuardUnavailable(RuntimeError):
    """No kernel-bound way to signal exactly the verified process on this platform."""


def _darwin_start(pid: int) -> str | None:
    library = ctypes.util.find_library("c")
    if library is None:
        return None
    libc = ctypes.CDLL(library, use_errno=True)
    mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
    buffer = ctypes.create_string_buffer(_KINFO_PROC_SIZE)
    size = ctypes.c_size_t(_KINFO_PROC_SIZE)
    if libc.sysctl(mib, 4, buffer, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        return None
    if size.value != _KINFO_PROC_SIZE:
        return None  # no such process (size 0) or an unknown layout
    raw = buffer.raw
    if int.from_bytes(raw[_P_PID_OFFSET : _P_PID_OFFSET + 4], sys.byteorder, signed=True) != pid:
        return None
    seconds = int.from_bytes(raw[0:8], sys.byteorder, signed=True)
    micros = int.from_bytes(raw[8:12], sys.byteorder, signed=True)
    if seconds <= 0 or not 0 <= micros < 1_000_000:
        return None
    return f"darwin:{seconds}.{micros:06d}"


def _linux_start(pid: int, proc: Path = Path("/proc")) -> str | None:
    try:
        stat_line = (proc / str(pid) / "stat").read_text()
        boot_id = (proc / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
    except OSError:
        return None
    # `comm` (field 2) is in parentheses and may contain spaces or ')'.
    head, _, rest = stat_line.rpartition(")")
    if not head or not head.split("(", 1)[0].strip().isdigit():
        return None
    if int(head.split("(", 1)[0].strip()) != pid:
        return None
    fields = rest.split()
    # rest starts at field 3 (state); starttime is field 22 → index 19.
    if len(fields) < 20 or not fields[19].isdigit() or not boot_id:
        return None
    return f"linux:{boot_id}:{fields[19]}"


def resolution(*, platform: str = sys.platform) -> float | None:
    """Seconds between two distinguishable start records on this platform."""
    if platform == "darwin":
        return 1e-6
    if platform.startswith("linux"):
        ticks = os.sysconf("SC_CLK_TCK")
        return 1 / ticks if ticks > 0 else None
    return None


def precise_start(pid: int, *, platform: str = sys.platform) -> str | None:
    """The kernel's start record of `pid`, or None when it cannot be read."""
    if pid <= 1:
        return None
    if platform == "darwin":
        return _darwin_start(pid)
    if platform.startswith("linux"):
        return _linux_start(pid)
    return None


class SignalGuard(Protocol):
    """A handle on one process, armed before that process is verified."""

    def changed(self) -> str | None:
        """`exited` or `replaced` once observed since arming, else None."""

    def send(self, number: int) -> None:
        """Signal the armed process; ProcessLookupError when it is gone."""

    def close(self) -> None: ...


# Each mechanism exists only on its platform; type-checked there (CI runs Linux).
if sys.platform == "linux":

    class _PidfdGuard:
        def __init__(self, pid: int) -> None:
            self._fd = os.pidfd_open(pid)  # ProcessLookupError when already gone

        def changed(self) -> str | None:
            readable, _, _ = select.select([self._fd], [], [], 0)
            return "exited" if readable else None  # a pidfd turns readable on exit

        def send(self, number: int) -> None:
            signal.pidfd_send_signal(self._fd, number)

        def close(self) -> None:
            os.close(self._fd)


if sys.platform == "darwin":

    class _KqueueGuard:
        def __init__(self, pid: int, *, kill: Callable[[int, int], None] = os.kill) -> None:
            self._pid = pid
            self._kill = kill
            self._queue = select.kqueue()
            event = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_EXIT | select.KQ_NOTE_EXEC,
            )
            try:
                self._queue.control([event], 0, 0)
            except OSError as error:
                self._queue.close()
                if error.errno == 3:  # ESRCH: the process is already gone
                    raise ProcessLookupError(pid) from None
                raise
            self._seen: str | None = None

        def changed(self) -> str | None:
            if self._seen is None:
                for item in self._queue.control(None, 8, 0):
                    if item.fflags & select.KQ_NOTE_EXIT:
                        self._seen = "exited"
                        break
                    if item.fflags & select.KQ_NOTE_EXEC:
                        self._seen = "replaced"
            return self._seen

        def send(self, number: int) -> None:
            if self.changed() is not None:
                raise ProcessLookupError(self._pid)
            self._kill(self._pid, number)

        def close(self) -> None:
            self._queue.close()


def platform_guard(pid: int) -> SignalGuard:
    """Arm a guard on `pid`; GuardUnavailable where the kernel offers none."""
    if sys.platform == "linux":
        if not hasattr(os, "pidfd_open"):
            raise GuardUnavailable("this kernel or Python has no pidfd")
        return _PidfdGuard(pid)
    if sys.platform == "darwin":
        return _KqueueGuard(pid)
    raise GuardUnavailable(f"no pidfd or kqueue process watch on {sys.platform}")


__all__ = ["GuardUnavailable", "SignalGuard", "platform_guard", "precise_start", "resolution"]
