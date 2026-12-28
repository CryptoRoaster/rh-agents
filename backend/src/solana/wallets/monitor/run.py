"""The monitor's passes, its state file, its outbox and its command.

    python -m src.solana.wallets.monitor.run once   --series-id ID [--print]
    python -m src.solana.wallets.monitor.run run    --series-id ID [--every 60]
    python -m src.solana.wallets.monitor.run status --series-id ID
    python -m src.solana.wallets.monitor.run preview

State lives in `<root>/wallet-monitor/<series>/`: `state.json` (every part, the
incident; read by the dashboard), `outbox.jsonl` (every text with what became of
it) and, optional, `alert.json`: the operator's approval of a transport.
Without it nothing is sent. The same approval may name a `heartbeat_command`: it
gets one line every five minutes, so a host elsewhere can report this one missing
(this monitor cannot: it is off when the machine is). `MAINTENANCE` (an ISO time)
announces planned work: incidents are recorded, not reported, until then.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from src.solana.providerbudget.persistence import BUDGET_URL_ENV
from src.solana.wallets.monitor import checks, incident, messages
from src.solana.wallets.monitor.checks import Part, Readings, moment
from src.solana.wallets.monitor.collect import collect, read_json
from src.solana.wallets.persistence import WALLET_URL_ENV

ROOT_ENV: Final = "SOLANA_WALLET_ENRICHMENT_ROOT"
OPERATION: Final = "RH_WALLET_OPERATION_01"
STATE_FILE: Final = "state.json"
OUTBOX_FILE: Final = "outbox.jsonl"
ALERT_FILE: Final = "alert.json"
MAINTENANCE_FILE: Final = "MAINTENANCE"
MAINTENANCE_MAX: Final = timedelta(hours=2)
OUTBOX_LINES: Final = 500
EVERY: Final = 60
SEND_SECONDS: Final = 30
HEARTBEAT_EVERY: Final = timedelta(minutes=5)
CAPTURE: Final = frozenset(
    ("controller", "wallet_db", "discovery", "launches", "trades", "persistence")
)


class Transport(Protocol):
    name: str

    def send(self, text: str) -> str | None:
        """None when delivered, else a code."""


class Outbox:
    """The default: nothing leaves this host."""

    name = "OUTBOX"

    def send(self, text: str) -> str | None:
        return None


class Command:
    """An approved local command that takes the text on its standard input."""

    name = "COMMAND"

    def __init__(self, argv: Sequence[str]) -> None:
        self.argv = [str(a) for a in argv]

    def send(self, text: str) -> str | None:
        try:
            done = subprocess.run(
                self.argv,
                input=text,
                capture_output=True,
                text=True,
                timeout=SEND_SECONDS,
                check=False,
                # The database settings of this process stay here.
                env={k: v for k, v in os.environ.items() if k in ("HOME", "PATH", "LANG")},
            )
        except subprocess.TimeoutExpired:
            return "SEND_TIMEOUT"
        except OSError:
            return "SEND_COMMAND_MISSING"
        return None if done.returncode == 0 else f"SEND_EXIT_{done.returncode}"


def transport_of(document: Mapping[str, Any] | None) -> tuple[Transport, str | None]:
    """The approved transport, or the outbox and why.

    An approval names who gave it, when, and the recipient it holds for."""
    if not document or not document.get("enabled"):
        return Outbox(), "NOT_APPROVED"
    if not all(str(document.get(k) or "").strip() for k in ("approved_by", "approved_at",
                                                            "recipient")):  # fmt: skip
        return Outbox(), "APPROVAL_INCOMPLETE"
    kind = document.get("transport")
    if kind == "command":
        argv = document.get("command")
        if isinstance(argv, list) and argv and Path(str(argv[0])).is_absolute():
            return Command(argv), None
        return Outbox(), "COMMAND_INVALID"
    return Outbox(), "TRANSPORT_UNKNOWN"


def heartbeat_of(document: Mapping[str, Any] | None) -> Command | None:
    """The approved heartbeat to another host, if there is one."""
    if transport_of(document)[1] is not None:
        return None
    argv = (document or {}).get("heartbeat_command")
    if isinstance(argv, list) and argv and Path(str(argv[0])).is_absolute():
        return Command(argv)
    return None


def _beat(document: Mapping[str, Any] | None, last: Any, now: datetime, overall: str) -> Any:
    """When the last heartbeat went out; a failed one is tried with the next pass."""
    command, before = heartbeat_of(document), moment(last)
    if command is None or (before is not None and now - before < HEARTBEAT_EVERY):
        return last
    line = json.dumps({"at": now.isoformat(), "overall": overall}) + "\n"
    return now.isoformat() if command.send(line) is None else last


def series_directory(root: Path, series: str) -> Path:
    return root / "wallet-enrichment" / series


def monitor_directory(root: Path, series: str) -> Path:
    return root / "wallet-monitor" / series


def default_root(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    configured = env.get(ROOT_ENV, "").strip()
    return Path(configured or "~/.local/share/rh-solana-intelligence").expanduser()


def _write(path: Path, text: str) -> None:
    fresh = path.with_name(f".{path.name}.new")
    descriptor = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(fresh, path)


def _record(directory: Path, entry: Mapping[str, Any]) -> None:
    """Appends to the outbox and keeps its newest lines; a full disk costs the line only."""
    path = directory / OUTBOX_FILE
    with contextlib.suppress(OSError):
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        kept = [*lines, json.dumps(entry, ensure_ascii=False)][-OUTBOX_LINES:]
        _write(path, "\n".join(kept) + "\n")


def _maintenance(directory: Path, now: datetime) -> datetime | None:
    try:
        until = moment((directory / MAINTENANCE_FILE).read_text(encoding="utf-8").strip())
    except OSError:
        return None
    # A forgotten file never silences the monitor for long.
    return None if until is None or until > now + MAINTENANCE_MAX else until


def _facts(item: Mapping[str, Any], parts: Sequence[Part], r: Readings) -> dict[str, Any]:
    by_key = {p.key: p for p in parts}
    words = {
        checks.HEALTHY: "läuft",
        checks.WAITING_FOR_BUDGET: "wartet auf Budget",
        checks.WAITING_FOR_DATA: "läuft",
    }
    return {
        "discovery": words.get(by_key["discovery"].state, "gestört"),
        "database": "erreichbar" if by_key["wallet_db"].state == checks.HEALTHY else "gestört",
        "capture_affected": bool(CAPTURE & set(item["parts"])),
        "trades_since": "ja" if _trades_since(item, r) else "noch keine",
    }


def _trades_since(item: Mapping[str, Any], r: Readings) -> bool:
    last, ended = moment((r.wallet_db or {}).get("last_trade")), moment(item.get("ended_at"))
    return last is not None and ended is not None and last >= ended - timedelta(minutes=5)


# The newest state of this process: on a full disk the file stays behind, and a
# message that went out must not go out again a minute later.
_LATEST: dict[Path, dict[str, Any]] = {}


def _state(directory: Path) -> dict[str, Any]:
    stored = read_json(directory / STATE_FILE) or {}
    latest = _LATEST.get(directory)
    if latest is not None and latest.get("unwritten"):
        return latest
    return stored


def one_pass(directory: Path, r: Readings, *, transport: Transport | None = None) -> dict[str, Any]:
    """Judges the readings, moves the incident, writes state and outbox."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    approval = read_json(directory / ALERT_FILE)
    reason: str | None = None
    if transport is None:
        transport, reason = transport_of(approval)
    before = _state(directory)
    alerts: dict[str, Any] = {**dict(before.get("alerts") or {}), "reason": reason}
    r.alerts = alerts
    parts = checks.assess(r)
    until = _maintenance(directory, r.now)
    # The transport is shown, but no incident: it could not report itself, and its
    # own failure would hold back the all-clear it failed to deliver.
    tracked, notice = incident.step(
        incident.readdress(before.get("incidents") or {}, transport.name),
        [p for p in parts if p.key != "alerts"],
        r.now,
        maintenance_until=until,
    )
    if notice is not None:
        text = messages.text(notice, r.now, _facts(notice.incident, parts, r))
        failure = transport.send(text)
        alerts["failure"] = failure
        if failure is None and transport.name != Outbox.name:
            alerts["delivered_at"] = r.now.isoformat()
        _record(
            directory,
            {
                "at": r.now.isoformat(),
                "kind": notice.kind,
                "transport": transport.name,
                "delivered": transport.name != Outbox.name and failure is None,
                "failure": failure or reason,
                "text": text,
            },
        )
        if failure is None:
            tracked = incident.sent(tracked, notice, r.now, transport.name)
        else:
            tracked = incident.undelivered(tracked, notice)
    overall = checks.overall(parts)
    day = r.now.astimezone(messages.BERLIN).date().isoformat()
    reported = before.get("daily")
    if (approval or {}).get("daily_report") is True and reported != day:
        text = messages.daily(_daily(r, overall, tracked), r.now)
        failure = transport.send(text)
        _record(directory, {"at": r.now.isoformat(), "kind": "DAILY", "transport": transport.name,
                            "delivered": transport.name != Outbox.name and failure is None,
                            "failure": failure or reason, "text": text})  # fmt: skip
        reported = day if failure is None else reported
    document = {
        "at": r.now.isoformat(),
        "overall": overall,
        "parts": [p.as_dict() for p in parts],
        "incidents": tracked,
        "transport": transport.name,
        "transport_reason": reason,
        "alerts": alerts,
        "facts": _figures(r),
        "maintenance_until": None if until is None else until.isoformat(),
        "daily": reported,
        "heartbeat": _beat(approval, before.get("heartbeat"), r.now, overall),
        "every_seconds": EVERY,
    }
    try:
        _write(directory / STATE_FILE, json.dumps(document, ensure_ascii=False, indent=1))
    except OSError as error:
        document["unwritten"] = type(error).__name__
    _LATEST[directory] = document
    return document


def _figures(r: Readings) -> dict[str, Any]:
    """What was captured last and what the operation uses, for the dashboard."""
    db, budget = r.wallet_db or {}, r.budget_db or {}
    times = {k: moment(db.get(k)) for k in ("last_trade", "last_wallet", "last_write")}
    ends = moment(budget.get("period_ends"))
    return {
        **{k: None if v is None else v.isoformat() for k, v in times.items()},
        "trades_day": db.get("trades_day"),
        "wallets_day": db.get("wallets_day"),
        "database_bytes": db.get("bytes"),
        "disk_free": r.disk_free,
        "process": None if r.process is None else dict(r.process),
        "credits_today": budget.get("day_used"),
        "credits_limit": budget.get("day_limit"),
        "period_ends": None if ends is None else ends.isoformat(),
    }


def _daily(r: Readings, overall: str, tracked: Mapping[str, Any]) -> dict[str, Any]:
    db, budget = r.wallet_db or {}, r.budget_db or {}
    last = moment((tracked.get("last_incident") or {}).get("began_at"))
    recent = last is not None and r.now - last < timedelta(hours=24)
    return {
        "overall": overall,
        "trades_day": db.get("trades_day", "unbekannt"),
        "wallets_day": db.get("wallets_day", "unbekannt"),
        "credits_day": budget.get("day_used", "unbekannt"),
        "incidents_day": int(recent) + int(bool(tracked.get("incident"))),
    }


@contextlib.contextmanager
def _single(directory: Path) -> Iterator[bool]:
    """One monitor per series: a second one ends without a word sent."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "monitor.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


async def pass_now(
    root: Path, series: str, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> dict[str, Any]:
    r = await collect(
        series_directory(root, series),
        now=clock(),
        wallet_url=os.environ.get(WALLET_URL_ENV, "").strip() or None,
        budget_url=os.environ.get(BUDGET_URL_ENV, "").strip() or None,
    )
    return await asyncio.to_thread(one_pass, monitor_directory(root, series), r)


async def loop(root: Path, series: str, every: int) -> int:
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    while not stop.is_set():
        try:
            await pass_now(root, series)
        except Exception as error:  # noqa: BLE001 - the watch goes on
            print(f"PASS_FAILED {type(error).__name__}", file=sys.stderr, flush=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), every)
    return 0


def preview() -> str:
    """Both texts with invented values, for the operator to read before an approval."""
    now = datetime(2026, 1, 15, 11, 40, tzinfo=UTC)
    began = now - timedelta(minutes=33)
    part = Part("controller", "Controller", checks.ERROR, "Prozess läuft nicht mehr", began,
                "PROCESS_GONE").as_dict()  # fmt: skip
    item = {
        "began_at": began.isoformat(),
        "last_good_at": (began - timedelta(minutes=1)).isoformat(),
        "parts": {"controller": part},
        "ended_at": now.isoformat(),
    }
    facts = {"discovery": "läuft", "database": "erreichbar", "capture_affected": True,
             "trades_since": "ja"}  # fmt: skip
    return "\n\n---\n\n".join(
        messages.text(incident.Notice(kind, item), now, facts)
        for kind in (incident.BEGIN, incident.CLEARED)
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="monitor", description=__doc__)
    parser.add_argument("command", choices=("once", "run", "status", "preview"))
    parser.add_argument("--series-id", default=OPERATION)
    parser.add_argument("--every", type=int, default=EVERY)
    parser.add_argument("--print", action="store_true", dest="show")
    arguments = parser.parse_args(argv)
    if arguments.command == "preview":
        print(preview())
        return 0
    root, series = default_root(), arguments.series_id
    directory = monitor_directory(root, series)
    if arguments.command == "status":
        document = read_json(directory / STATE_FILE)
        print(json.dumps(document or {"overall": "NEVER_RAN"}, ensure_ascii=False, indent=1))
        return 0 if document else 1
    if not 10 <= arguments.every <= 3_600:
        parser.error("--every: 10..3600")
    with _single(directory) as alone:
        if not alone:
            print("REFUSED: another monitor of this series runs", file=sys.stderr)
            return 0
        if arguments.command == "once":
            document = asyncio.run(pass_now(root, series))
            if arguments.show:
                print(json.dumps(document, ensure_ascii=False, indent=1))
            return 0
        return asyncio.run(loop(root, series, arguments.every))


if __name__ == "__main__":
    raise SystemExit(main())
