"""Free discovery between segments (RH-EVENT-DRIVEN-PAPER-TRADING-01).

The event-driven paper operation (`paperevent`) keeps looking for new pump.fun
curves while no segment runs: one PumpPortal connection, `subscribeNewToken`
only, no key. PumpPortal states that this data is free; it asks for one
connection at a time and bans clients that reconnect too often
(`pumpportal`, docs/solana-discovery-cost-optimization.md). This watcher stays
within the limits the repository adopted for that stream: per UTC day at most
`DAY_MESSAGES` messages, `DAY_BYTES` bytes and `DAY_RECONNECTS` reconnects,
never faster than one reconnect per `RECONNECT_SECONDS`. When one is reached it
pauses until the next UTC day (fail closed).

Nothing here costs a credit or touches Helius. What it writes is the
provider's claim, labelled so: a new curve with PumpPortal's `vSolInBondingCurve`
at detection (PROVIDER_STATED), from which the real SOL the provider implies is
derived with the documented initial virtual reserve. The segment's own screen
measures every candidate before anything is chosen; this file only says which
curves to screen first.

The controller starts this process between segments and ends it (SIGTERM,
then waits for its exit) before a segment opens its own PumpPortal connection,
so two connections never coexist. The kill switch (the series' STOP file) ends
it too.

    uv run python -m src.solana.live.eventwatch run --dir SERIES_DIR

PAPER only: no key, no wallet, no order, no paid subscription
(`pumpportal.ALLOWED_METHODS`).
"""

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from src.solana.live import pumpportal
from src.solana.live import stream_pilot as sp
from src.solana.live.ws import WsClosed, WsPort
from src.solana.quality import DOCUMENTED_INITIAL_VIRTUAL_SOL

DISCOVERY_DIR: Final = "discovery"
STATUS_FILE: Final = "watch.json"
DAY_MESSAGES: Final = 250_000
DAY_BYTES: Final = 500_000_000
DAY_RECONNECTS: Final = 200
RECONNECT_SECONDS: Final = 30.0
CONNECT_TIMEOUT_SECONDS: Final = 15.0
# No frame for this long: the connection is treated as lost (counted).
SILENCE_SECONDS: Final = 120.0
STATUS_SECONDS: Final = 5.0
MAX_FRAME_BYTES: Final = 256 * 1024
LAMPORTS_PER_SOL: Final = 1_000_000_000


def provider_real_sol(v_sol_text: str | None) -> int | None:
    """The real SOL PumpPortal's stated virtual SOL implies (lamports), or None."""
    if v_sol_text is None:
        return None
    try:
        stated = Decimal(str(v_sol_text)) * LAMPORTS_PER_SOL
    except (InvalidOperation, ValueError):
        return None
    if not stated.is_finite() or stated <= 0:
        return None
    real = int(stated) - DOCUMENTED_INITIAL_VIRTUAL_SOL
    return real if real >= 0 else None


def candidate_row(launch: Any) -> dict[str, Any]:
    row = {key: getattr(launch, key) for key in sorted(sp.HISTORY_KEYS)}
    row["provider_real_sol_lamports"] = provider_real_sol(launch.v_sol_at_detection)
    row["basis"] = "PROVIDER_STATED"
    return row


def candidates_file(directory: Path, day: date) -> Path:
    return directory / DISCOVERY_DIR / f"candidates-{day.isoformat()}.jsonl"


def usage_file(directory: Path, day: date) -> Path:
    return directory / DISCOVERY_DIR / f"usage-{day.isoformat()}.json"


@dataclass
class Usage:
    day: str
    messages: int = 0
    bytes: int = 0
    reconnects: int = 0
    connections: int = 0
    claims: int = 0

    def exhausted(self) -> str | None:
        if self.messages >= DAY_MESSAGES:
            return "DAY_MESSAGES"
        if self.bytes >= DAY_BYTES:
            return "DAY_BYTES"
        if self.reconnects >= DAY_RECONNECTS:
            return "DAY_RECONNECTS"
        return None


def load_usage(directory: Path, day: date) -> Usage:
    path = usage_file(directory, day)
    with contextlib.suppress(OSError, ValueError, TypeError):
        found = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(found, dict) and found.get("day") == day.isoformat():
            return Usage(**{k: found[k] for k in asdict(Usage(day=""))})
    return Usage(day=day.isoformat())


def _write(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(document, sort_keys=True, default=str) + "\n")
    os.replace(tmp, path)


def _append(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def _next_midnight(now: datetime) -> datetime:
    return datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)


@dataclass
class Watcher:
    """One free connection at a time; every limit counted before it is used."""

    directory: Path
    port: WsPort
    url: str = pumpportal.PUMPPORTAL_URL
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def __post_init__(self) -> None:
        self.stop = asyncio.Event()
        self.usage = load_usage(self.directory, self.now().date())
        self.state = "STARTING"
        self.reason: str | None = None
        self.connected_since: datetime | None = None
        self.last_claim_at: str | None = None
        self.counts: Counter[str] = Counter()
        self._status_at = datetime.min.replace(tzinfo=UTC)

    @property
    def stop_file(self) -> Path:
        return self.directory / "state" / sp.STOP_FILE

    def _roll(self) -> None:
        today = self.now().date().isoformat()
        if self.usage.day != today:
            self._save()
            self.usage = Usage(day=today)

    def _save(self) -> None:
        _write(usage_file(self.directory, date.fromisoformat(self.usage.day)), asdict(self.usage))

    def status(self, *, force: bool = False) -> None:
        now = self.now()
        if not force and (now - self._status_at).total_seconds() < STATUS_SECONDS:
            return
        self._status_at = now
        self._save()
        _write(
            self.directory / DISCOVERY_DIR / STATUS_FILE,
            {
                "view": "paper-event-discovery-v1",
                "state": self.state,
                "reason": self.reason,
                "pid": os.getpid(),
                "updated_at": now.isoformat(),
                "connected_since": None
                if self.connected_since is None
                else self.connected_since.isoformat(),
                "last_claim_at": self.last_claim_at,
                "usage": asdict(self.usage),
                "limits": {
                    "day_messages": DAY_MESSAGES,
                    "day_bytes": DAY_BYTES,
                    "day_reconnects": DAY_RECONNECTS,
                    "reconnect_seconds": RECONNECT_SECONDS,
                },
                "provider": pumpportal.PROVIDER,
                "methods": ["subscribeNewToken"],
                "credits": 0,
            },
        )

    async def _pause(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), timeout=max(0.0, seconds))

    def _ended(self) -> str | None:
        if self.stop.is_set():
            return "STOPPED"
        if self.stop_file.exists():
            return "KILL_SWITCH"
        return None

    async def run(self) -> str:
        first = True
        try:
            while (ended := self._ended()) is None:
                self._roll()
                if (limit := self.usage.exhausted()) is not None:
                    self.state, self.reason = "PAUSED_LIMIT", limit
                    self.status(force=True)
                    await self._pause(
                        min(300.0, (_next_midnight(self.now()) - self.now()).total_seconds())
                    )
                    continue
                if not first:
                    self.usage.reconnects += 1
                first = False
                await self._session()
                if self._ended() is None:
                    self.state, self.reason = "RECONNECTING", self.reason
                    self.status(force=True)
                    await self._pause(RECONNECT_SECONDS)
            self.state, self.reason = "ENDED", ended
            return ended
        finally:
            self.connected_since = None
            self.status(force=True)

    async def _session(self) -> None:
        connection: Any = None
        try:
            connection = await self.port.connect(
                pumpportal.checked_url(self.url), timeout_seconds=CONNECT_TIMEOUT_SECONDS
            )
            self.usage.connections += 1
            await connection.send(pumpportal.subscription_message("subscribeNewToken"))
            self.state, self.reason = "DISCOVERY", None
            self.connected_since = self.now()
            self.status(force=True)
            while self._ended() is None:
                receive = asyncio.ensure_future(connection.recv())
                stopper = asyncio.ensure_future(self.stop.wait())
                done, _ = await asyncio.wait(
                    {receive, stopper},
                    timeout=SILENCE_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                stopper.cancel()
                if receive not in done:
                    receive.cancel()
                    with contextlib.suppress(asyncio.CancelledError, WsClosed, OSError):
                        await receive
                    if not self.stop.is_set():
                        self.reason = "SILENCE"
                    return
                frame = receive.result()
                self.handle(frame)
                self.status()
                if self.usage.exhausted() is not None:
                    return
        except (WsClosed, OSError, TimeoutError, ValueError) as error:
            self.reason = f"CONNECTION:{type(error).__name__}"[:60]
        finally:
            self.connected_since = None
            if connection is not None:
                with contextlib.suppress(WsClosed, OSError):
                    await connection.close()

    def handle(self, frame: str | bytes) -> None:
        """One frame: counted first, then parsed; a new curve becomes a candidate row."""
        size = len(frame.encode("utf-8") if isinstance(frame, str) else frame)
        self.usage.messages += 1
        self.usage.bytes += size
        received = self.now()
        launch = sp.launch_of(frame, received, self.counts)
        if launch is None:
            return
        self.usage.claims += 1
        self.last_claim_at = received.isoformat()
        _append(candidates_file(self.directory, received.date()), candidate_row(launch))


def fresh_candidates(
    directory: Path, *, now: datetime, max_age_seconds: float, min_real_lamports: int
) -> list[dict[str, Any]]:
    """The discovery's recent claims the operation screens first: detected within
    `max_age_seconds`, the provider-implied real SOL at least `min_real_lamports`;
    most liquid first, then newest. Each mint once."""
    rows: dict[str, dict[str, Any]] = {}
    for day in sorted({now.date() - timedelta(days=1), now.date()}):
        path = candidates_file(directory, day)
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError, TypeError):
                row = json.loads(line)
                detected = datetime.fromisoformat(str(row["detected_at"]))
                age = (now - detected).total_seconds()
                real = row.get("provider_real_sol_lamports")
                if 0 <= age <= max_age_seconds and isinstance(real, int):
                    if real >= min_real_lamports:
                        rows.setdefault(str(row["mint"]), row)
    return sorted(
        rows.values(),
        key=lambda r: (int(r["provider_real_sol_lamports"]), str(r["detected_at"])),
        reverse=True,
    )


def read_status(directory: Path) -> dict[str, Any] | None:
    with contextlib.suppress(OSError, ValueError):
        found = json.loads((directory / DISCOVERY_DIR / STATUS_FILE).read_text(encoding="utf-8"))
        return found if isinstance(found, dict) else None
    return None


async def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.eventwatch")
    commands = parser.add_subparsers(dest="command", required=True)
    watch = commands.add_parser("run")
    watch.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args(argv)
    directory: Path = args.dir
    if not (directory / "state").is_dir():
        sys.stderr.write("REFUSED: SERIES_DIR_MISSING\n")
        return 2
    if (directory / "state" / sp.STOP_FILE).exists():
        sys.stderr.write("REFUSED: STOP_FILE_PRESENT\n")
        return 2
    # Every check above passed: only now the one network module.
    from src.solana.live import net

    watcher = Watcher(directory, net.WebsocketsPort(max_frame_bytes=MAX_FRAME_BYTES))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, watcher.stop.set)
    ended = await watcher.run()
    sys.stdout.write(json.dumps({"ended": ended, "usage": asdict(watcher.usage)}) + "\n")
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:])))


if __name__ == "__main__":
    main()


__all__ = [
    "DAY_BYTES",
    "DAY_MESSAGES",
    "DAY_RECONNECTS",
    "Usage",
    "Watcher",
    "candidate_row",
    "fresh_candidates",
    "provider_real_sol",
    "read_status",
]
