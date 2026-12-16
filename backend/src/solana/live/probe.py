"""A bounded PumpPortal connection probe: one authorised diagnosis series.

PILOT01 never connected (21 opening handshakes timed out) and its approval
was spent on a stream that never delivered. This probe answers one question
before a pilot is started: does a protocol-conformant connection to the free
discovery stream come up from this machine now?

It is not an observation run and writes no observer database:

- each authorisation (`PROBE_AUTHORIZATIONS`) allows one series, ever, on
  this machine (an O_EXCL marker beside the run approvals);
- at most 3 connection attempts, 300 s in all, one subscription
  (`subscribeNewToken`, free) per connection and 10 received messages in all;
- a protocol-conformant event (a parsed `create` claim) is the only proof of
  a working subscription: PumpPortal documents no acknowledgement, so one is
  counted but never taken as proof;
- an HTTP 401, 403 or 429 answer or any redirect ends the series at once
  (redirects are never followed); so does the first event;
- no Helius request, no paid subscription (the frame allowlist of
  `GuardedConnection` holds here too), and nothing of a message is kept but
  its kind, size and digest.

The report (mode 0600) holds the handshake trace of every attempt (request and
status lines and headers: the URL carries no key) so a failure can be told
apart: no TCP/TLS, no answer to the upgrade request, or a refusal.
"""

import argparse
import asyncio
import hashlib
import json
import os
import stat
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from src.solana.live.pumpportal import (
    PUMPPORTAL_URL,
    GuardedConnection,
    handshake_stop,
    parse_message,
    subscription_message,
)
from src.solana.live.ws import WsClosed, WsHandshakeRefused, WsPort

PROBE_VERSION: Final = "pumpportal-probe-v1"
PROBE_METHOD: Final = "subscribeNewToken"
REPOSITORY: Final = Path(__file__).resolve().parents[4]


class ProbeRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class ProbeLimits:
    max_attempts: int = 3
    total_seconds: float = 300.0
    max_messages: int = 10
    open_timeout_seconds: float = 20.0
    event_wait_seconds: float = 90.0
    min_gap_seconds: float = 5.0  # PumpPortal times out clients that reconnect quickly

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 3:
            raise ValueError("a probe makes 1..3 connection attempts")
        if not 0 < self.total_seconds <= 300:
            raise ValueError("a probe lasts at most 300 s")
        if not 1 <= self.max_messages <= 10:
            raise ValueError("a probe receives at most 10 messages")
        if not 0 < self.open_timeout_seconds <= 60 or not 0 < self.event_wait_seconds <= 240:
            raise ValueError("probe timeouts out of range")
        if self.min_gap_seconds < 5:
            raise ValueError("connections at least 5 s apart")


# One series per authorisation, ever (the order names it and its limits).
PROBE_AUTHORIZATIONS: Final[Mapping[str, ProbeLimits]] = {
    "RH_PUMPPORTAL_DIAGNOSIS_PILOT02": ProbeLimits(),
    # RH-CONTINUOUS-OBSERVATION-PILOT-04: the bounded WebSocket reachability
    # pre-check before PILOT04's ledger activation (operator approval C of
    # 2026-12-16), with the same limits.
    "RH_PUMPPORTAL_PRECHECK_PILOT04": ProbeLimits(),
}
# Series already made: refused by code too, not only by this machine's marker.
# RH_PUMPPORTAL_DIAGNOSIS_PILOT02 ran on 2026-12-15 (06:04:59Z): one connection,
# HTTP 101 after 0.28 s, the first `create` event 34.7 s after the subscription.
# RH_PUMPPORTAL_PRECHECK_PILOT04 ran on 2026-12-16 (15:58Z): one connection,
# SUBSCRIPTION_PROVEN after 1.7 s, no Helius request.
CONSUMED_PROBES: Final = frozenset(
    {"RH_PUMPPORTAL_DIAGNOSIS_PILOT02", "RH_PUMPPORTAL_PRECHECK_PILOT04"}
)


def _now() -> datetime:
    return datetime.now(UTC)


async def run_probe(
    port: WsPort,
    limits: ProbeLimits,
    *,
    url: str = PUMPPORTAL_URL,
    trace: list[str] | None = None,
    wall: Callable[[], datetime] = _now,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Connect at most `max_attempts` times; stop at the first event or refusal."""
    started = monotonic()
    attempts: list[dict[str, Any]] = []
    messages = 0
    stop_reason: str | None = None
    frame = subscription_message(PROBE_METHOD)

    def left() -> float:
        return limits.total_seconds - (monotonic() - started)

    for number in range(1, limits.max_attempts + 1):
        if number > 1:
            if left() <= limits.min_gap_seconds + 1:
                stop_reason = "TOTAL_TIME_SPENT"
                break
            await sleep(limits.min_gap_seconds)
        if left() <= 1:
            stop_reason = "TOTAL_TIME_SPENT"
            break
        mark = 0 if trace is None else len(trace)
        attempt: dict[str, Any] = {
            "attempt": number,
            "started_at": wall().isoformat(),
            "subscriptions_sent": 0,
            "messages": 0,
            "acknowledgements": [],
            "events": [],
            "other": {},
        }
        attempts.append(attempt)
        opened = monotonic()
        try:
            timeout = min(limits.open_timeout_seconds, left())
            inner = await port.connect(url, timeout_seconds=timeout)
        except WsHandshakeRefused as error:
            attempt["outcome"] = f"HTTP_{error.status}"
            attempt["open_seconds"] = round(monotonic() - opened, 3)
            fatal = handshake_stop(error)
            if fatal is not None:
                stop_reason = fatal.reason
                break
            continue
        except TimeoutError:
            attempt["outcome"] = "HANDSHAKE_TIMEOUT"
            attempt["open_seconds"] = round(monotonic() - opened, 3)
            continue
        except (WsClosed, OSError) as error:
            attempt["outcome"] = f"CONNECT_ERROR:{type(error).__name__}"
            attempt["open_seconds"] = round(monotonic() - opened, 3)
            continue
        finally:
            if trace is not None:
                attempt["handshake_trace"] = [
                    line for line in trace[mark:] if "cookie" not in line.lower()
                ]
        attempt["open_seconds"] = round(monotonic() - opened, 3)
        attempt["outcome"] = "CONNECTED"
        connection = GuardedConnection(inner)
        try:
            await connection.send(frame)
            attempt["subscriptions_sent"] = 1
            waited_from = monotonic()
            while messages < limits.max_messages:
                budget = min(limits.event_wait_seconds - (monotonic() - waited_from), left())
                if budget <= 0:
                    attempt["outcome"] = "CONNECTED_NO_EVENT"
                    break
                try:
                    received = await asyncio.wait_for(connection.recv(), budget)
                except TimeoutError:
                    attempt["outcome"] = "CONNECTED_NO_EVENT"
                    break
                messages += 1
                attempt["messages"] += 1
                raw = received.encode() if isinstance(received, str) else received
                at = wall()
                outcome = parse_message(raw, at)
                if outcome.claim is not None:
                    attempt["events"].append(
                        {
                            "kind": outcome.claim.kind.value,
                            "bytes": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                            "seconds_after_subscribe": round(monotonic() - waited_from, 3),
                            "received_at": at.isoformat(),
                        }
                    )
                    attempt["outcome"] = "EVENT_RECEIVED"
                    stop_reason = "SUBSCRIPTION_PROVEN"
                    break
                if outcome.event == "acknowledgement":
                    attempt["acknowledgements"].append(_acknowledgement(raw))
                else:
                    key = outcome.event or "unparsed"
                    attempt["other"][key] = attempt["other"].get(key, 0) + 1
            else:
                attempt["outcome"] = "MESSAGE_CAP_REACHED"
        except (WsClosed, OSError) as error:
            attempt["outcome"] = f"CLOSED:{type(error).__name__}"
        finally:
            try:
                await connection.close()
            except (WsClosed, OSError):
                attempt["close_error"] = True
        if stop_reason is not None or messages >= limits.max_messages:
            stop_reason = stop_reason or "MESSAGE_CAP_REACHED"
            break
    proven = any(item.get("outcome") == "EVENT_RECEIVED" for item in attempts)
    return {
        "version": PROBE_VERSION,
        "url": url,
        "method": PROBE_METHOD,
        "limits": asdict(limits),
        "attempts": attempts,
        "connection_attempts": len(attempts),
        "messages_received": messages,
        "stop_reason": stop_reason or "ATTEMPTS_SPENT",
        "verdict": _verdict(attempts, proven),
        "seconds": round(monotonic() - started, 3),
        "helius_requests": 0,
        "paid_subscriptions": 0,
    }


def _acknowledgement(raw: bytes) -> str:
    try:
        value = json.loads(raw).get("message")
    except (ValueError, AttributeError):
        return "?"
    text = value if isinstance(value, str) else "?"
    return "".join(c for c in text[:120] if c.isprintable())


def _verdict(attempts: Sequence[Mapping[str, Any]], proven: bool) -> str:
    if proven:
        return "SUBSCRIPTION_PROVEN"
    outcomes = {str(item.get("outcome")) for item in attempts}
    if any(item.startswith("HTTP_") for item in outcomes):
        return "HANDSHAKE_REFUSED"
    if outcomes and outcomes <= {"HANDSHAKE_TIMEOUT"}:
        return "HANDSHAKE_TIMEOUT"
    if outcomes & {"CONNECTED_NO_EVENT", "MESSAGE_CAP_REACHED"}:
        return "CONNECTED_NO_EVENT"
    return "NOT_PROVEN"


# -- the one authorised series ---------------------------------------------------------


def report_directory(path: Path) -> Path:
    root = path.expanduser().resolve()
    if root == REPOSITORY or REPOSITORY in root.parents:
        raise ProbeRefused("the probe report is operational evidence: outside the repository")
    status = root.lstat() if root.exists() else None
    if (
        status is None
        or not stat.S_ISDIR(status.st_mode)
        or status.st_uid != os.getuid()
        or status.st_mode & 0o077
    ):
        raise ProbeRefused(f"{root} must be an existing directory of this user, mode 0700")
    return root


async def series(args: argparse.Namespace, *, home: Path) -> dict[str, Any]:
    """Every check first, the network module last (and only then)."""
    from src.solana.live.run import Refused, check_exclusive, claim_approval

    if args.authorization in CONSUMED_PROBES:
        raise ProbeRefused(f"{args.authorization} was used: a probe series never repeats")
    limits = PROBE_AUTHORIZATIONS.get(args.authorization)
    if limits is None:
        raise ProbeRefused(f"{args.authorization} is no probe authorisation")
    if args.confirm_authorization != args.authorization:
        raise ProbeRefused("--confirm-authorization must repeat the authorisation")
    if not args.operator:
        raise ProbeRefused("--operator is required")
    directory = report_directory(args.report_dir)
    target = directory / f"{args.authorization}.json"
    if target.exists():
        raise ProbeRefused(f"{target} exists: a probe series never repeats")
    try:
        check_exclusive(os.getpid())  # one PumpPortal connection per machine
        claim_approval(
            home,
            args.authorization,
            {"probe": PROBE_VERSION, "operator": args.operator, "at": _now().isoformat()},
        )
    except Refused as error:
        raise ProbeRefused(str(error)) from None
    from src.solana.live import net

    trace: list[str] = []
    report = await run_probe(net.WebsocketsPort(trace=trace), limits, trace=trace)
    report |= {
        "authorization": args.authorization,
        "operator": args.operator,
        "pid": os.getpid(),
        "finished_at": _now().isoformat(),
        "label": "DIAGNOSIS: not an observation run, nothing stored in any observer database",
    }
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(report, handle, indent=1, sort_keys=True)
    return report


def main(argv: Sequence[str] | None = None, *, home: Path | None = None) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.probe", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    probe = commands.add_parser("pumpportal", help="the one authorised connection probe")
    probe.add_argument("--authorization", required=True)
    probe.add_argument("--confirm-authorization", required=True)
    probe.add_argument("--operator", required=True)
    probe.add_argument("--report-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(series(args, home=home or Path.home()))
    except ProbeRefused as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    summary = {
        key: report[key]
        for key in ("verdict", "stop_reason", "connection_attempts", "messages_received")
    }
    print(json.dumps(summary, sort_keys=True))
    return 0 if report["verdict"] == "SUBSCRIPTION_PROVEN" else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CONSUMED_PROBES",
    "PROBE_AUTHORIZATIONS",
    "ProbeLimits",
    "ProbeRefused",
    "main",
    "run_probe",
]
