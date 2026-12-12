# Solana observer: deadlines and the watchdog

An approved live discovery run (`python -m src.solana.live.run discovery-live`)
has one fixed observation window. The observer ends that window itself. An
external watchdog is only the backstop for an observer that does not end. This
document covers the run's three phases, why the watchdog trusts only the
observer's own report of who it is, and how to run the watchdog.

No approval is open for `discovery-live` today. Every live approval is consumed
(`src/solana/live/run.py`), so the command refuses before it touches anything,
and `--identity-file` does not change that.

## 1. Three phases, one source

`src/solana/live/deadlines.py` holds `RunDeadlines`. It is built once, at the
start of `CombinedObserver.run`, from the same instant that starts the window
(`began`), the approved duration and `LOCAL_DRAIN_LIMIT_SECONDS`.

| Time | Value | Meaning |
| --- | --- | --- |
| `started_at` | run start (aware UTC) | The window opens. |
| `observation_end_at` = `provider_deadline_at` | `started_at + approved_seconds` | No provider request or subscription may **start** at or after this time. One still in flight is abandoned. |
| `drain_deadline_at` | `+ LOCAL_DRAIN_LIMIT_SECONDS` (30 s) | The local close (task drain plus the final database-only pass) must be done. No provider activity happens in this phase. |
| `watchdog_term_at` | `+ 60 s` | The watchdog sends SIGTERM, once. |
| `watchdog_kill_at` | `+ 90 s` | The watchdog sends SIGKILL. |

The constructor fails closed with `ValueError` on naive or non-UTC times, on a
non-positive duration and on any ordering other than strictly increasing.

The observer copies these times into its `timeline`, which becomes the stored
window report (`stats.window`): `provider_deadline_at`, `drain_deadline_at`,
`watchdog_term_at` and `watchdog_kill_at` sit next to `window_end_at`. After the
stop, `drain_within_deadline` records whether `stopped_at <= drain_deadline_at`.
No existing guard, limit or counter changed. `helius_requests_after_window`
still counts requests sent after the monotonic window end, and it must stay 0.

## 2. The finding: a launcher cannot say which pid is the observer

In the last live run, the local shell watchdog (it is not in this repository)
was given the pid of the wrong process. The observer was started as
`caffeinate -i <observer>`. On macOS, caffeinate runs `<observer>` in its own
process, the parent, and its power-assertion helper is the **child**. The
launcher took the child pid (`$!`, or "the wrapper's child") to be the
observer, so for 34 s the watchdog was watching the helper.

No rule about launcher topology fixes this. `caffeinate`, `uv run`, `nohup`,
`env`, a shell script or a future systemd unit each put the observer at a
different place in the process tree.

**The fix: the observer reports itself.** With `--identity-file PATH`, the
observer writes its identity as soon as its deadlines are fixed, before it
opens the database or sends anything:

- its own `os.getpid()`;
- its start time from the process table (`ps -o lstart=`, C locale, UTC);
- its kernel start record below one second (`process_start_precise`, see §3a);
- the command marker `src.solana.live.run`;
- its approval key and its `RunDeadlines`;
- a random `run_nonce` (16 bytes, hex) that makes every identity file unique.

The schema is `rh-solana-observer-identity/2`. A version-1 file, or one
without a precise start or a valid nonce, is refused. An observer whose kernel
start record cannot be read writes no identity, so its run is refused before
the approval is claimed.

The file is written atomically: a temporary file in the same directory, mode
0600, then a hard link to `PATH`. A link never replaces a file, so an existing
`PATH` is refused (fail closed). It is also refused before the approval is
claimed when `PATH` exists, its directory is missing, or the process's own
command lacks the marker. A watchdog could never verify such a process.

## 3. What the watchdog checks

`src/solana/live/watchdog.py` reads the identity file. The file must be a
regular file owned by the user and writable by no one else. The watchdog then
checks the pid against the process table
(`ps -o pid= -o stat= -o lstart= -o command= -p <pid>`):

- the pid exists and is not a zombie;
- its `lstart` equals the recorded start time, so a reused pid has a different
  start;
- its command contains `src.solana.live.run`.

Any mismatch means it sends no signal and exits 2. So does an unreadable
process table. It runs the same check again **immediately before every
signal**. A pid that gets reused between two polls therefore never gets the
signal.

### 3a. Same second, and between check and signal (identity v2)

`lstart` has one-second resolution, and a check is followed by a separate
`kill(2)`. Two residual cases remained: a pid reused within the same second by
a program with the same marker, and a pid reused between the last check and
the signal. `src/solana/live/procid.py` closes both:

- **Kernel start record.** `precise_start(pid)` reads the start time the
  kernel keeps for the process: on macOS `sysctl(KERN_PROC_PID)` →
  `kinfo_proc.p_starttime` (microseconds); on Linux field 22 of
  `/proc/<pid>/stat` (clock ticks since boot, 1/`SC_CLK_TCK` s, usually
  10 ms) bound to the boot id. The watchdog compares it as well; a mismatch is
  `precise_start_mismatch`. `resolution()` states the granularity: two
  processes started within one tick on Linux share a record, so there the
  pidfd guard, which is bound to the process itself, is what separates them.
  Unreadable means unknown, and unknown is never signalled.
- **A guard armed before verification.** Before the first check the watchdog
  arms a `SignalGuard` on the pid: on Linux a pidfd (`os.pidfd_open`), signalled
  through `signal.pidfd_send_signal`, which can only ever reach the process it
  was opened on; on macOS a kqueue `EVFILT_PROC` watch for `NOTE_EXIT` and
  `NOTE_EXEC`, read without waiting before every signal. An observed exit ends
  the watchdog with exit 0 and no signal; an observed exec is refused
  (`process_image_changed`). On macOS the remaining window is the few
  microseconds between that read and `kill(2)`, in which the observer would
  have to exit and the kernel hand its pid, allocated sequentially up to
  99 999, to a new process. Without either mechanism the watchdog refuses
  (`no_process_guard`) instead of signalling a bare pid.
- **Replay protection.** The watchdog claims the identity once, by creating
  `<identity>.claim` exclusively (mode 0600, with the nonce and its own pid).
  A second watchdog on the same file, or a replay of an old file, is refused
  (`identity_claim`) before any signal. An identity whose `watchdog_kill_at`
  lies more than an hour in the past is refused as a leftover
  (`identity_expired`).

Signals:

- nothing before `watchdog_term_at`;
- SIGTERM once at or after `watchdog_term_at`;
- SIGKILL at or after `watchdog_kill_at`, only while the process is still the
  verified observer.

It signals only the recorded pid: never another pid, never a process group,
never itself. A pid of 1 or lower is refused.

## 4. Running it

Start the observer with an identity file in a directory only you can write.
Use a fresh path for each run:

```zsh
cd backend
umask 077; mkdir -p $STATE/observer
uv run python -m src.solana.live.run discovery-live --duration <s> \
  --identity-file $STATE/observer/<run>.identity.json
```

Start the watchdog once the file exists. It can sit under any wrapper, for
example `caffeinate -i`, because it never looks at launchers:

```zsh
cd backend
uv run python -m src.solana.live.watchdog \
  --identity-file $STATE/observer/<run>.identity.json [--poll-seconds 1]
```

It writes one JSON line per step to stdout: `watching`, `signal_sent`,
`observer_gone`, `refused` (with a `reason`) and `still_running_after_kill`.

| Exit | Meaning |
| --- | --- |
| 0 | The observer is gone, whether it stopped on its own, after SIGTERM or after SIGKILL. |
| 2 | Refused, and no signal sent from then on. Causes: the identity file is missing, invalid, already claimed or expired; the process was missing at start; the pid is not (or no longer) the observer, by `lstart`, kernel start record, command or an observed exec; no kernel-bound guard; the process table is unreadable; or the signal was not permitted. |
| 3 | The observer was still present 30 s after SIGKILL. |

The identity file and its `.claim` stay after the run as a record. Use a new
path for the next run; a claimed identity is never watched again.

## 5. Tests

`backend/tests/solana/test_watchdog.py`:

- `RunDeadlines` ordering, validation and JSON round trip.
- A fake process table checks four things: no signal before the TERM time;
  TERM once; KILL at the KILL time when TERM is ignored; and refusal with zero
  signals when the start time is different (a reused pid), the command is
  wrong, the pid is missing or the table is unreadable. Each signal is checked
  to come directly after a fresh read.
- Real processes on Linux and macOS. A stand-in observer writes its own
  identity in two topologies:
  - A, caffeinate-like: the wrapper forks a helper child and then execs the
    observer in its own process.
  - B: the observer is the wrapper's child.

  In both topologies only the self-reported pid is signalled, and the helper
  or wrapper survives. A stand-in that ignores TERM is killed at the KILL time.
- `backend/tests/solana/test_watchdog_identity.py`, counter-tests with zero
  signals: a pid reused in the same second with the same marker (same
  `lstart`, different kernel start record); an exit or an exec observed by the
  guard between poll and signal; the guard armed before verification; no
  guard available; a second claim or replay; an identity long past its kill
  time; version-1 and incomplete files. On real processes: the kernel start
  record is stable, differs for two processes started a few resolution units
  apart within the same second and
  is absent for a finished one; a guard never signals an exited process and,
  on macOS, sees an exec.
- The combined observer offline: the timeline carries the deadlines,
  `provider_deadline_at == window_end_at`, and no Helius request, PumpPortal
  connection or subscription starts at or after the provider deadline.
  `test_data_quality.py` checks `drain_within_deadline` on the real clock.
