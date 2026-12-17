"""The one-time market stream probe (RH-MARKET-STREAM-VALIDATION-02, v2 of -FEASIBILITY-01).

    uv run python -m src.solana.live.stream_probe plan --out FILE
    uv run python -m src.solana.live.stream_probe issue --plan FILE --approval-id ID \\
        --starts-at UTC --ends-at UTC --issued-by NAME
    uv run python -m src.solana.live.stream_probe activate --plan FILE --approval-id ID \\
        --confirm-approval-id ID --operator NAME
    uv run python -m src.solana.live.stream_probe run --plan FILE --approval-id ID \\
        --confirm-live-provider-calls ID --identity-file PATH --out FILE \\
        --stated-utc UTC --clock-source TEXT --operator NAME
    uv run python -m src.solana.live.stream_probe lock --approval-id ID --reason CODE
    uv run python -m src.solana.live.stream_probe stop

What it asks: whether a targeted Helius Standard WebSocket stream delivers a
followed pump.fun curve's trades (decoded from the logs alone, by
`tradestream`) as correctly as `getTransaction`, at what volume and cost, how
fresh, and with which gaps. Nothing else, once, within hard bounds:

1. **Discovery** (free, optional by the order): one PumpPortal connection,
   `subscribeNewToken` only, no key; the first `MAX_LAUNCHES` creations whose
   stated curve is the mint's pump.fun curve are chosen in arrival order, then
   the connection is closed. No Helius contact before that; if it fails, the
   approval is locked unused.
2. **Stream**: one Helius WebSocket connection, `logsSubscribe` with
   `mentions: [curve]` and `accountSubscribe` (base64) for each chosen curve:
   at most `MAX_SUBSCRIPTIONS` in all, `confirmed`. Every frame is counted
   before it is parsed; the stream ends at the run time, at
   `MAX_MESSAGES` frames, when the counted bytes reach the byte budget minus
   one frame (frames are capped at `MAX_FRAME_BYTES` by the connection, so the
   total stays under `MAX_BYTES`), at a close or error (never reopened), or on
   a stop.
3. **Control**: at most `MAX_TX_READS` HTTP reads, at most
   `MAX_SIGNATURE_READS` of them `getSignaturesForAddress`. First the chain
   breaks (`break_targets`): a listing of a break's interval set against
   every signature streamed, then the transaction it shows missing, or the
   trade after the break; then the busiest launch's creation transaction
   and decoder checks (`fallback_reads`), each compared with the stream.

Every received notification is kept as received (`tradestream` journal) and
written to the result file for `streamdiag`, the offline diagnosis.

Budget: one approval in the shared provider ledger, scope `SCOPE`, methods
`websocket`, `getTransaction` and `getSignaturesForAddress`. The connection reserves
`WS_RESERVED_CREDITS` first (1 credit per connection + 2 credits per started
0.1 MB of `MAX_BYTES`), each read 10: `MAX_RESERVED_CREDITS` in all, below the
order's 100. Nothing is retried or resumed; any halt locks the approval.

The results go to an owner-only file outside the repository (public chain
data and provider claims only).
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import signal
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

from src.solana import transactions as tx
from src.solana.live import calibration as cal
from src.solana.live import pumpportal
from src.solana.live import tradestream as ts
from src.solana.live.costs import HELIUS_WS_CONNECTION_CREDITS, helius_ws_credits
from src.solana.live.version_probe import approval_record, save_private
from src.solana.live.ws import WsClosed, WsConnection, WsPort
from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    RETIRED_APPROVALS,
    ApprovalSpec,
    ApprovalState,
    BudgetRefused,
    Consumer,
    SharedBudget,
)
from src.solana.wallets.analysis import ProviderHalt, ProviderUnavailable, RunStop

RULES: Final = "market-stream-probe-v2"
PLAN_SCHEMA: Final = "rh-market-stream-probe-plan/2"
SCOPE: Final = "MARKET_STREAM_FEASIBILITY"
ORDER: Final = "RH-MARKET-STREAM-VALIDATION-02"
APPROVAL_PATTERN: Final = re.compile(r"RH_SOLANA_STREAM_PROBE_[0-9]{2}")
FIXTURE_APPROVAL_PATTERN: Final = re.compile(r"FIXTURE_[A-Z0-9_]{1,60}")
COMMAND_MARKER: Final = "src.solana.live.stream_probe"
WS_METHOD: Final = "websocket"
TX_METHOD: Final = "getTransaction"
SIG_METHOD: Final = "getSignaturesForAddress"
METHODS: Final = (WS_METHOD, TX_METHOD, SIG_METHOD)
RUN_SECONDS: Final = 300
DISCOVERY_SECONDS: Final = 90
MAX_LAUNCHES: Final = 2
MAX_CONNECTIONS: Final = 1
MAX_SUBSCRIPTIONS: Final = 4
MAX_MESSAGES: Final = 500
MAX_BYTES: Final = 1_000_000
MAX_FRAME_BYTES: Final = 64 * 1024
# HTTP control reads in all: getTransaction, and at most MAX_SIGNATURE_READS
# of them as getSignaturesForAddress over a chain break's interval.
MAX_TX_READS: Final = 6
MAX_SIGNATURE_READS: Final = 2
SIGNATURE_PAGE_LIMIT: Final = 100
# A listing is read at `finalized`: a break younger than this at the stream's
# end is not chosen (its interval may not be finalized yet).
FINALIZED_MARGIN_SECONDS: Final = 40.0
TX_RESERVED_CREDITS: Final = 10  # also per getSignaturesForAddress (costs.py: 10)
WS_RESERVED_CREDITS: Final = HELIUS_WS_CONNECTION_CREDITS + helius_ws_credits(MAX_BYTES)
MAX_RESERVED_CREDITS: Final = WS_RESERVED_CREDITS + MAX_TX_READS * TX_RESERVED_CREDITS
ORDER_CREDIT_CAP: Final = 100
MAX_WINDOW_SECONDS: Final = 1_800
MIN_SPACING_SECONDS: Final = 1.0
SUBSCRIBE_TIMEOUT_SECONDS: Final = 15.0
POLL_SECONDS: Final = 0.5
COMMITMENT: Final = "confirmed"
MAX_SUPPORTED_VERSION: Final = 1
CONSUMER: Final = Consumer.MONITORING
LIVE_CONFIRM_ENV: Final = "SOLANA_STREAM_PROBE_APPROVAL"
STATE_DIR_ENV: Final = "SOLANA_STREAM_PROBE_STATE_DIR"
STOP_FILE: Final = "STOP"
REFUSED: Final = 2
STOPPED: Final = 3

assert MAX_RESERVED_CREDITS <= ORDER_CREDIT_CAP
assert MAX_LAUNCHES * 2 <= MAX_SUBSCRIPTIONS
assert MAX_SIGNATURE_READS <= MAX_TX_READS


class ProbeRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def run_token(run_id: str) -> str:
    return f"stream-probe:{run_id}"


def limits_document() -> dict[str, Any]:
    return {
        "run_seconds": RUN_SECONDS,
        "discovery_seconds": DISCOVERY_SECONDS,
        "max_launches": MAX_LAUNCHES,
        "max_connections": MAX_CONNECTIONS,
        "max_subscriptions": MAX_SUBSCRIPTIONS,
        "max_messages": MAX_MESSAGES,
        "max_bytes": MAX_BYTES,
        "max_frame_bytes": MAX_FRAME_BYTES,
        "max_tx_reads": MAX_TX_READS,
        "max_signature_reads": MAX_SIGNATURE_READS,
        "signature_page_limit": SIGNATURE_PAGE_LIMIT,
        "finalized_margin_seconds": FINALIZED_MARGIN_SECONDS,
        "reorder_hold_seconds": ts.REORDER_HOLD_SECONDS,
        "reorder_hold_slots": ts.REORDER_HOLD_SLOTS,
        "ws_reserved_credits": WS_RESERVED_CREDITS,
        "tx_reserved_credits": TX_RESERVED_CREDITS,
        "max_reserved_credits": MAX_RESERVED_CREDITS,
        "max_window_seconds": MAX_WINDOW_SECONDS,
        "min_spacing_seconds": MIN_SPACING_SECONDS,
        "commitment": COMMITMENT,
        "pumpportal_connections": 1,
        "retries": 0,
        "reconnects": 0,
    }


def build_plan(*, run_id: str | None = None, fixture: bool = False) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "rules": RULES,
        "order": ORDER,
        "run_id": run_id or str(uuid4()),
        "fixture": fixture,
        "provider": HELIUS_FREE,
        "consumer": CONSUMER.value,
        "methods": list(METHODS),
        "stream_rules": ts.RULES,
        "limits": limits_document(),
    }
    plan["digest"] = _digest(plan)
    verify_plan(plan, expect_fixture=fixture)
    return plan


def verify_plan(plan: Mapping[str, Any], *, expect_fixture: bool) -> dict[str, Any]:
    if not isinstance(plan, Mapping) or plan.get("schema") != PLAN_SCHEMA:
        raise ProbeRefused("PLAN_SCHEMA")
    body = {key: value for key, value in plan.items() if key != "digest"}
    if plan.get("digest") != _digest(body):
        raise ProbeRefused("PLAN_DIGEST_MISMATCH")
    if bool(plan.get("fixture")) != expect_fixture:
        raise ProbeRefused("PLAN_FIXTURE_MISMATCH")
    if plan.get("limits") != limits_document():
        raise ProbeRefused("PLAN_LIMITS_CHANGED")
    if plan.get("provider") != HELIUS_FREE or plan.get("consumer") != CONSUMER.value:
        raise ProbeRefused("PLAN_PROVIDER")
    if plan.get("methods") != list(METHODS) or plan.get("stream_rules") != ts.RULES:
        raise ProbeRefused("PLAN_METHOD")
    try:
        UUID(str(plan.get("run_id")))
    except ValueError:
        raise ProbeRefused("PLAN_RUN_ID") from None
    return {"run_id": plan["run_id"], "digest": plan["digest"]}


def load_plan(path: Path, *, expect_fixture: bool) -> dict[str, Any]:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ProbeRefused("PLAN_UNREADABLE") from None
    verify_plan(plan, expect_fixture=expect_fixture)
    return dict(plan)


def approval_id_for(value: str, *, simulated: bool) -> str:
    if value in RETIRED_APPROVALS:
        raise ProbeRefused("APPROVAL_CONSUMED")
    pattern = FIXTURE_APPROVAL_PATTERN if simulated else APPROVAL_PATTERN
    if not pattern.fullmatch(value):
        raise ProbeRefused("APPROVAL_ID_NOT_FOR_THIS_TRANSPORT")
    return value


def binding(plan: Mapping[str, Any], code_sha: str) -> dict[str, Any]:
    return {
        "order": ORDER,
        "rules": RULES,
        "code_sha": code_sha,
        "run_id": plan["run_id"],
        "plan_digest": plan["digest"],
        "consumer": CONSUMER.value,
        "limits": limits_document(),
    }


def probe_approval(
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    code_sha: str,
    starts_at: datetime,
    ends_at: datetime,
    issued_by: str,
) -> ApprovalSpec:
    verify_plan(plan, expect_fixture=bool(plan.get("fixture")))
    if not re.fullmatch(r"[0-9a-f]{40}", code_sha):
        raise ProbeRefused("CODE_SHA_INVALID")
    if not starts_at < ends_at:
        raise ProbeRefused("APPROVAL_WINDOW_INVALID")
    return ApprovalSpec(
        approval_id=approval_id,
        scope=SCOPE,
        provider=HELIUS_FREE,
        methods=METHODS,
        max_duration_seconds=MAX_WINDOW_SECONDS,
        wallet_limit=0,
        request_limit=MAX_CONNECTIONS + MAX_TX_READS,
        credit_limit=MAX_RESERVED_CREDITS,
        starts_at=starts_at,
        ends_at=ends_at,
        issued_by=issued_by,
        provenance=binding(plan, code_sha),
    )


def check_approval(
    info: Mapping[str, Any] | None,
    plan: Mapping[str, Any],
    *,
    code_sha: str,
    claim: str | None = None,
    expect_state: str = "ACTIVE",
) -> dict[str, Any]:
    """The ledger's approval is exactly the one bound to this code, run and plan."""
    if info is None:
        raise ProbeRefused("APPROVAL_UNKNOWN")
    if expect_state not in ("ACTIVE", "ISSUED"):
        raise ValueError("expect_state is ACTIVE or ISSUED")
    if info.get("approval_id") in RETIRED_APPROVALS:
        raise ProbeRefused("APPROVAL_RETIRED")
    if info["state"] != ApprovalState(expect_state):
        raise ProbeRefused(f"APPROVAL_{info['state']}")
    if info["scope"] != SCOPE:
        raise ProbeRefused("APPROVAL_SCOPE")
    if info["provider"] != HELIUS_FREE:
        raise ProbeRefused("APPROVAL_PROVIDER")
    if sorted(info["methods"]) != sorted(METHODS):
        raise ProbeRefused("APPROVAL_METHODS")
    if (
        info["request_limit"] != MAX_CONNECTIONS + MAX_TX_READS
        or info["credit_limit"] != MAX_RESERVED_CREDITS
        or info["credit_limit"] > ORDER_CREDIT_CAP
        or info["max_duration_seconds"] > MAX_WINDOW_SECONDS
        or info["wallet_limit"] != 0
    ):
        raise ProbeRefused("APPROVAL_LIMITS")
    if info.get("provenance") != binding(plan, code_sha):
        raise ProbeRefused("APPROVAL_BINDING_MISMATCH")
    if expect_state == "ISSUED":
        return dict(info)
    activated, end = info.get("activated_at"), info.get("effective_end")
    if activated is None or end is None:
        raise ProbeRefused("APPROVAL_NOT_ACTIVATED")
    if (cal._aware(end) - cal._aware(activated)).total_seconds() > MAX_WINDOW_SECONDS:
        raise ProbeRefused("APPROVAL_WINDOW_TOO_LONG")
    claimed = info.get("claimed_by")
    if claimed is not None and claimed != claim:
        raise ProbeRefused("APPROVAL_CLAIMED_BY_ANOTHER_RUN")
    if info.get("reserved_requests", 0):
        raise ProbeRefused("APPROVAL_ALREADY_USED")  # the run happens once
    return dict(info)


# -- the run -----------------------------------------------------------------------


@dataclass
class Launch:
    mint: str
    curve: str
    creation_signature: str
    detected_at: str
    creator: str | None = None  # PumpPortal's claim (PROVIDER_STATED)


@dataclass
class ProbeOutcome:
    started_at: str | None = None
    ended_at: str | None = None
    stop_reason: str | None = None
    halted: bool = False
    discovery: dict[str, Any] = field(default_factory=dict)
    launches: list[Launch] = field(default_factory=list)
    subscriptions: int = 0
    stream_end: str | None = None
    messages: int = 0
    bytes: int = 0
    frames: Counter[str] = field(default_factory=Counter)
    first_frame_at: str | None = None
    last_frame_at: str | None = None
    ws_reserved: bool = False
    ws_estimated_credits: int = 0
    streams: list[dict[str, Any]] = field(default_factory=list)
    reads: list[dict[str, Any]] = field(default_factory=list)
    reads_reserved: int = 0
    reads_sent: int = 0
    quotes: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "rules": RULES,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "stop_reason": self.stop_reason,
            "halted": self.halted,
            "discovery": self.discovery,
            "launches": [vars(item) for item in self.launches],
            "subscriptions": self.subscriptions,
            "stream_end": self.stream_end,
            "messages": self.messages,
            "bytes": self.bytes,
            "frames": dict(self.frames),
            "first_frame_at": self.first_frame_at,
            "last_frame_at": self.last_frame_at,
            "ws_estimated_credits": self.ws_estimated_credits,
            "reserved_credits": (WS_RESERVED_CREDITS if self.ws_reserved else 0)
            + self.reads_reserved * TX_RESERVED_CREDITS,
            "reads_reserved": self.reads_reserved,
            "reads_sent": self.reads_sent,
            "reads_matched": sum(1 for item in self.reads if item.get("match")),
            "streams": self.streams,
            "reads": self.reads,
            "quotes": self.quotes,
        }


Gate = Callable[[], str | None]


async def discover(
    port: WsPort,
    *,
    gate: Gate,
    deadline: float,
    clock: Callable[[], datetime],
    monotonic: Callable[[], float],
    url: str = pumpportal.PUMPPORTAL_URL,
) -> tuple[list[Launch], dict[str, Any]]:
    """One PumpPortal connection, `subscribeNewToken` only, closed when done."""
    counts: Counter[str] = Counter()
    launches: list[Launch] = []
    seen: set[str] = set()
    connection = await port.connect(
        pumpportal.checked_url(url), timeout_seconds=SUBSCRIBE_TIMEOUT_SECONDS
    )
    try:
        await connection.send(pumpportal.subscription_message("subscribeNewToken"))
        while len(launches) < MAX_LAUNCHES:
            if gate() is not None or monotonic() >= deadline:
                counts["ended_before_enough_launches"] += 1
                break
            try:
                frame = await asyncio.wait_for(connection.recv(), POLL_SECONDS)
            except TimeoutError:
                continue
            counts["frames"] += 1
            parsed = pumpportal.parse_message(frame, clock())
            claim = parsed.claim
            if claim is None:
                counts[parsed.event or "no_claim"] += 1
                continue
            if claim.kind is not pumpportal.ClaimKind.NEW_TOKEN or claim.curve_account is None:
                counts["not_a_new_curve"] += 1
                continue
            if claim.mint in seen:
                counts["duplicate"] += 1
                continue
            seen.add(claim.mint)
            creator = claim.facts.get("creator")
            launches.append(
                Launch(
                    mint=claim.mint,
                    curve=claim.curve_account,
                    creation_signature=claim.signature,
                    detected_at=claim.received_at.isoformat(),
                    creator=creator if isinstance(creator, str) else None,
                )
            )
    finally:
        with contextlib.suppress(WsClosed, OSError):
            await connection.close()
    return launches, {"provider": "PUMPPORTAL", "rule": "first-new-curves-v1", **counts}


def _subscribe_requests(launches: Sequence[Launch]) -> list[tuple[int, str, str, str]]:
    """(id, kind, mint, json): logsSubscribe then accountSubscribe per curve."""
    requests: list[tuple[int, str, str, str]] = []
    for launch in launches:
        for kind, method, params in (
            ("logs", "logsSubscribe", [{"mentions": [launch.curve]}, {"commitment": COMMITMENT}]),
            (
                "account",
                "accountSubscribe",
                [launch.curve, {"encoding": "base64", "commitment": COMMITMENT}],
            ),
        ):
            ident = len(requests) + 1
            body = {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}
            requests.append((ident, kind, launch.mint, json.dumps(body, separators=(",", ":"))))
    if len(requests) > MAX_SUBSCRIPTIONS:
        raise ProbeRefused("SUBSCRIPTIONS_EXCEED_LIMIT")
    return requests


class _Meter:
    """Every frame counted before it is parsed; the caps end the stream."""

    def __init__(self, outcome: ProbeOutcome, clock: Callable[[], datetime]) -> None:
        self.outcome, self.clock = outcome, clock

    def count(self, frame: str | bytes) -> int:
        size = len(frame.encode() if isinstance(frame, str) else frame)
        self.outcome.messages += 1
        self.outcome.bytes += size
        stamp = self.clock().isoformat()
        self.outcome.first_frame_at = self.outcome.first_frame_at or stamp
        self.outcome.last_frame_at = stamp
        return size

    def exhausted(self) -> str | None:
        if self.outcome.messages >= MAX_MESSAGES:
            return "MESSAGE_CAP"
        if self.outcome.bytes >= MAX_BYTES - MAX_FRAME_BYTES:
            return "BYTE_CAP"
        return None


async def stream(
    connection: WsConnection,
    launches: Sequence[Launch],
    streams: Mapping[str, ts.CurveTradeStream],
    outcome: ProbeOutcome,
    *,
    gate: Gate,
    deadline: float,
    clock: Callable[[], datetime],
    monotonic: Callable[[], float],
    failed: dict[str, list[str]],
) -> str:
    """Subscribe once and read until a bound; returns why the stream ended."""
    meter = _Meter(outcome, clock)
    requests = _subscribe_requests(launches)
    for _, _, _, body in requests:
        await connection.send(body)
    pending = {ident: (kind, mint) for ident, kind, mint, _ in requests}
    routes: dict[int, tuple[str, str]] = {}
    confirm_by = monotonic() + SUBSCRIBE_TIMEOUT_SECONDS
    while True:
        if (reason := gate()) is not None:
            return reason
        if monotonic() >= deadline:
            return "RUN_TIME_REACHED"
        if (reason := meter.exhausted()) is not None:
            return reason
        if pending and monotonic() >= confirm_by:
            return "SUBSCRIBE_TIMEOUT"
        try:
            frame = await asyncio.wait_for(connection.recv(), POLL_SECONDS)
        except TimeoutError:
            continue
        except WsClosed:
            return "WS_CLOSED"
        received = clock()
        size = meter.count(frame)
        seq = outcome.messages  # receipt order, probe-wide
        try:
            _route(
                message_of(frame), outcome, streams, routes, pending, size, received, seq, failed
            )
        except _SubscribeRefused:
            return "SUBSCRIBE_REFUSED"
        finally:
            for target in streams.values():
                target.tick(received)  # waiting trades may expire on any frame


class _SubscribeRefused(Exception):
    pass


def message_of(frame: str | bytes) -> Any:
    try:
        return json.loads(frame)
    except ValueError:
        return None


def _route(
    message: Any,
    outcome: ProbeOutcome,
    streams: Mapping[str, ts.CurveTradeStream],
    routes: dict[int, tuple[str, str]],
    pending: dict[int, tuple[str, str]],
    size: int,
    received: datetime,
    seq: int,
    failed: dict[str, list[str]],
) -> None:
    """One parsed frame to its curve's stream (every case counted)."""
    if message is None:
        outcome.frames["not_json"] += 1
        return
    if not isinstance(message, dict):
        outcome.frames["not_object"] += 1
        return
    ident = message.get("id")
    if isinstance(ident, int) and ident in pending:
        kind, mint = pending.pop(ident)
        result = message.get("result")
        if "error" in message or not isinstance(result, int) or isinstance(result, bool):
            outcome.frames["subscribe_refused"] += 1
            raise _SubscribeRefused
        routes[result] = (kind, mint)
        outcome.subscriptions += 1
        outcome.frames["confirmation"] += 1
        return
    method, params = message.get("method"), message.get("params")
    if not isinstance(params, dict) or params.get("subscription") not in routes:
        outcome.frames["unexpected"] += 1
        return
    kind, mint = routes[params["subscription"]]
    target = streams[mint]
    target.frame(size)
    result = params.get("result")
    if not isinstance(result, dict):
        outcome.frames["malformed"] += 1
        return
    if kind == "logs" and method == "logsNotification":
        outcome.frames["logs"] += 1
        target.accept(result, received, seq=seq)
        value = result.get("value")
        if isinstance(value, dict) and value.get("err") is not None:
            signature = value.get("signature")
            if isinstance(signature, str) and len(failed[mint]) < 8:
                failed[mint].append(signature)
    elif kind == "account" and method == "accountNotification":
        outcome.frames["account"] += 1
        value = result.get("value")
        context = result.get("context")
        data = value.get("data") if isinstance(value, dict) else None
        slot = context.get("slot") if isinstance(context, dict) else None
        lamports = value.get("lamports") if isinstance(value, dict) else None
        if (
            isinstance(data, list)
            and len(data) == 2
            and data[1] == "base64"
            and isinstance(data[0], str)
            and isinstance(slot, int)
        ):
            target.observe_account(
                data[0],
                slot,
                received,
                seq=seq,
                lamports=lamports if isinstance(lamports, int) else None,
            )
        else:
            outcome.frames["account_malformed"] += 1
    else:
        outcome.frames["unexpected_method"] += 1


def break_targets(
    streams: Mapping[str, ts.CurveTradeStream], *, cutoff: datetime
) -> list[tuple[str, dict[str, Any]]]:
    """Chain breaks whose interval a listing should show: unresolved (no late
    arrival filled them), with a streamed predecessor, received before
    `cutoff` (so the interval is finalized). The earliest whose virtual and
    real reserve deltas agree (what a missed trade leaves) first, then the
    earliest whose deltas differ (a reserve movement beyond a trade), then the
    rest in receipt order."""
    found: list[tuple[str, dict[str, Any]]] = []
    for mint, target in streams.items():
        received_at = {t.signature: t.received_at for t in target.received}
        for item in target.breaks:
            at = received_at.get(item["before_signature"])
            if item.get("filled_late_by") or item.get("after_signature") is None:
                continue
            if at is None or at > cutoff:
                continue
            found.append((mint, item))
    found.sort(key=lambda pair: int(pair[1]["before_seq"]))
    agree = [p for p in found if p[1]["delta_real"] == p[1]["delta_virtual"]]
    differ = [p for p in found if p[1]["delta_real"] != p[1]["delta_virtual"]]
    ordered: list[tuple[str, dict[str, Any]]] = []
    for group in (agree[:1], differ[:1], found):
        for pair in group:
            if all(pair[1] is not other[1] for other in ordered):
                ordered.append(pair)
    return ordered[:MAX_SIGNATURE_READS]


def fallback_reads(
    streams: Mapping[str, ts.CurveTradeStream],
    failed: Mapping[str, Sequence[str]],
    launches: Sequence[Launch],
) -> list[tuple[str, str, str]]:
    """(mint, signature, purpose) after the break reads, most useful first:
    the busiest launch's creation transaction (does its first section start at
    the creation state?), its first trade, a failed transaction, the other
    launch's creation and first trade, then the busiest launch's last and
    middle trades."""
    ranked = sorted(launches, key=lambda item: -len(streams[item.mint].received))
    picks: list[tuple[str, str, str]] = []

    def trades_of(mint: str) -> list[str]:
        return list(dict.fromkeys(t.signature for t in streams[mint].received))

    for position, launch in enumerate(ranked):
        signatures = trades_of(launch.mint)
        if signatures:
            picks.append((launch.mint, launch.creation_signature, "CREATION"))
            picks.append((launch.mint, signatures[0], "FIRST_TRADE"))
        if position == 0:
            failures = [(m, f[0]) for m, f in failed.items() if f]
            if failures:
                picks.append((failures[0][0], failures[0][1], "FAILED_TRANSACTION"))
    if ranked:
        busiest = trades_of(ranked[0].mint)
        if len(busiest) > 1:
            picks.append((ranked[0].mint, busiest[-1], "LAST_TRADE"))
        if len(busiest) > 2:
            picks.append((ranked[0].mint, busiest[len(busiest) // 2], "MIDDLE_TRADE"))
    unique: list[tuple[str, str, str]] = []
    for pick in picks:
        if all(pick[1] != other[1] for other in unique):
            unique.append(pick)
    return unique


def interval_listing(listing: Sequence[Any], target: ts.CurveTradeStream) -> dict[str, Any]:
    """A `getSignaturesForAddress` page of one break's interval against what
    the stream delivered for the curve (trades, failed and other notifications)."""
    streamed = {
        entry.get("signature")
        for entry in target.journal
        if entry.get("kind") == "logs" and isinstance(entry.get("signature"), str)
    }
    entries = [
        {
            "signature": item.get("signature"),
            "slot": item.get("slot"),
            "failed": item.get("err") is not None,
            "block_time": item.get("blockTime"),
        }
        for item in listing
        if isinstance(item, Mapping)
    ]
    missing = [entry for entry in entries if entry["signature"] not in streamed]
    return {
        "listed": len(entries),
        "page_full": len(entries) >= SIGNATURE_PAGE_LIMIT,
        "streamed_in_listing": len(entries) - len(missing),
        "missing": [entry["signature"] for entry in missing],
        "missing_successful": [entry["signature"] for entry in missing if not entry["failed"]],
        "missing_failed": sum(1 for entry in missing if entry["failed"]),
        "listing": entries,
    }


def missing_analysis(
    answer: Mapping[str, Any], *, mint: str, gap: Mapping[str, Any]
) -> dict[str, Any]:
    """A transaction the listing showed and the stream did not deliver: its
    trades of this mint, and whether they lead from the break's head to the
    trade after the break."""
    envelope = tx.from_get_transaction(answer, received_at=datetime.now(UTC), is_fixture=False)
    trades, gaps, foreign = ts.trades_in(envelope, mint=mint)
    starts = (
        bool(trades)
        and [trades[0].pre.virtual_sol, trades[0].pre.virtual_token] == gap["after_post"]
    )
    ends = (
        bool(trades)
        and [trades[-1].post.virtual_sol, trades[-1].post.virtual_token] == gap["before_pre"]
    )
    inner = all(a.post == b.pre for a, b in zip(trades, trades[1:], strict=False))
    return {
        "failed": envelope.failed,
        "slot": envelope.slot,
        "rpc_trades": [ts.trade_record(trade) for trade in trades],
        "gaps": [item.value for item in gaps],
        "foreign_events": foreign,
        "starts_at_break_head": starts,
        "ends_at_trade_after_break": ends,
        "fills_break": starts and ends and inner,
    }


def creation_analysis(
    answer: Mapping[str, Any], *, mint: str, target: ts.CurveTradeStream
) -> dict[str, Any]:
    """The creation transaction's own trade (the creator's first buy, if
    any): does the stream's first chained trade start at the state it left?"""
    envelope = tx.from_get_transaction(answer, received_at=datetime.now(UTC), is_fixture=False)
    trades, gaps, _ = ts.trades_in(envelope, mint=mint)
    first = target.trades[0] if target.trades else None
    post = trades[-1].post if trades else None
    return {
        "failed": envelope.failed,
        "slot": envelope.slot,
        "creation_trades": [ts.trade_record(trade) for trade in trades],
        "gaps": [item.value for item in gaps],
        "creation_post": None if post is None else [post.virtual_sol, post.virtual_token],
        "first_streamed_pre": None
        if first is None
        else [first.pre.virtual_sol, first.pre.virtual_token],
        "first_section_starts_at_creation": post is not None
        and first is not None
        and first.pre == post,
        "note": None if trades else "NO_TRADE_IN_CREATION_TRANSACTION: creation state not decoded",
    }


class _Stop(Exception):
    """The control reads end (a stop, the gate, a halt or the budget)."""


async def _control(
    outcome: ProbeOutcome,
    budget: SharedBudget,
    tx_port: Any,
    streams: Mapping[str, ts.CurveTradeStream],
    failed: Mapping[str, Sequence[str]],
    launches: Sequence[Launch],
    *,
    approval_id: str,
    claim: str,
    gate: Gate,
    cutoff: datetime,
    monotonic: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """At most MAX_TX_READS HTTP reads, at most MAX_SIGNATURE_READS of them
    listings: first the chain breaks (a listing of the interval, then the
    transaction it shows missing, or the trade after the break), then the
    creation and decoder checks. Each read is reserved, paced and settled."""
    last: list[float | None] = [None]

    async def read(item: dict[str, Any], method: str, send: Callable[[], Awaitable[Any]]) -> Any:
        item["method"] = method
        outcome.reads.append(item)
        if (reason := gate()) is not None:
            item["outcome"] = f"NOT_SENT:{reason}"[:60]
            outcome.stop_reason = reason
            raise _Stop
        if last[0] is not None:
            wait = MIN_SPACING_SECONDS - (monotonic() - last[0])
            if wait > 0:
                await sleep(wait)
        if (reason := await tx_port.pace(gate)) is not None:
            item["outcome"] = f"NOT_SENT:{reason}"[:60]
            outcome.stop_reason = reason
            raise _Stop
        try:
            reservation = await budget.reserve(
                consumer=CONSUMER,
                approval_id=approval_id,
                method=method,
                reserved=TX_RESERVED_CREDITS,
                expected=cal.expected_credits(method),
                claim=claim,
            )
        except BudgetRefused as refused:
            item["outcome"] = "NOT_SENT:BUDGET"
            outcome.stop_reason = f"BUDGET:{refused.code}"[:60]
            raise _Stop from None
        outcome.reads_reserved += 1
        before = tx_port.attempts
        halt: str | None = None
        answer: Any = None
        try:
            if (reason := gate()) is not None:
                raise RunStop(reason)
            tx_port.arm(method)
            last[0] = monotonic()
            item["outcome"], answer = await send()
        except ProviderHalt as error:
            item["outcome"] = str(getattr(error, "outcome", None) or error.reason)[:60]
            halt = error.reason
        except RunStop as error:
            item["outcome"] = f"NOT_SENT:{error.reason}"[:60]
            outcome.stop_reason = error.reason
        except ProviderUnavailable as error:
            item["outcome"] = str(getattr(error, "outcome", None) or error)[:60]
            item["fault"] = str(error)[:60]
        finally:
            tx_port.disarm()
        sent = tx_port.attempts != before
        item["sent"] = sent
        await budget.settle(reservation.id, sent=sent, outcome=str(item["outcome"])[:60])
        if sent:
            outcome.reads_sent += 1
        if halt is not None:
            outcome.stop_reason, outcome.halted = halt, True
            raise _Stop
        if outcome.stop_reason is not None:
            raise _Stop
        return answer if item["outcome"] == "ANSWERED" else None

    def transaction(signature: str) -> Callable[[], Awaitable[Any]]:
        async def send() -> tuple[str, Any]:
            result: tuple[str, Any] = await tx_port.versioned_transaction(
                signature, commitment=COMMITMENT, max_supported_version=MAX_SUPPORTED_VERSION
            )
            return result

        return send

    def listing(curve: str, before: str, until: str) -> Callable[[], Awaitable[Any]]:
        async def send() -> tuple[str, Any]:
            page = await tx_port.signatures(
                curve, before=before, until=until, limit=SIGNATURE_PAGE_LIMIT
            )
            return "ANSWERED", page

        return send

    def compare(item: dict[str, Any], answer: Any, mint: str) -> None:
        streamed = [t for t in streams[mint].received if t.signature == item["signature"]]
        try:
            item.update(
                ts.compare_with_transaction(streamed, answer, mint=mint, curve=streams[mint].curve)
            )
        except Exception as error:  # noqa: BLE001 - recorded, never guessed past
            item["compare_error"] = type(error).__name__

    sent = 0
    done: set[str] = set()
    try:
        for mint, gap in break_targets(streams, cutoff=cutoff):
            if sent + 2 > MAX_TX_READS:
                break
            target = streams[mint]
            interval: dict[str, Any] = {
                "mint": mint,
                "purpose": "BREAK_INTERVAL",
                "before": gap["before_signature"],
                "until": gap["after_signature"],
                "break_delta_virtual": gap["delta_virtual"],
                "break_delta_real": gap["delta_real"],
            }
            page = await read(
                interval,
                SIG_METHOD,
                listing(target.curve, gap["before_signature"], gap["after_signature"]),
            )
            sent += 1
            follow, purpose = gap["before_signature"], "BREAK_TRADE"
            if isinstance(page, list):
                interval.update(interval_listing(page, target))
                if interval["missing_successful"]:
                    # the oldest missing one: the listing runs newest first
                    follow, purpose = interval["missing_successful"][-1], "MISSING_TRANSACTION"
            item: dict[str, Any] = {
                "mint": mint,
                "signature": follow,
                "purpose": purpose,
                "break_before": gap["before_signature"],
            }
            answer = await read(item, TX_METHOD, transaction(follow))
            sent += 1
            done.add(follow)
            if isinstance(answer, Mapping):
                if purpose == "MISSING_TRANSACTION":
                    try:
                        item.update(missing_analysis(answer, mint=mint, gap=gap))
                    except Exception as error:  # noqa: BLE001 - recorded
                        item["compare_error"] = type(error).__name__
                else:
                    compare(item, answer, mint)
        for mint, signature, purpose in fallback_reads(streams, failed, launches):
            if sent >= MAX_TX_READS:
                break
            if signature in done:
                continue
            item = {"mint": mint, "signature": signature, "purpose": purpose}
            answer = await read(item, TX_METHOD, transaction(signature))
            sent += 1
            done.add(signature)
            if not isinstance(answer, Mapping):
                continue
            if purpose == "CREATION":
                try:
                    item.update(creation_analysis(answer, mint=mint, target=streams[mint]))
                except Exception as error:  # noqa: BLE001 - recorded
                    item["compare_error"] = type(error).__name__
            else:
                compare(item, answer, mint)
    except _Stop:
        return


async def run_probe(
    budget: SharedBudget,
    *,
    discovery_port: WsPort,
    helius_ws: WsPort,
    helius_ws_url: str,
    tx_port: Any,
    approval_id: str,
    claim: str,
    gate: Gate,
    run_seconds: float,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> ProbeOutcome:
    outcome = ProbeOutcome(started_at=clock().isoformat())
    end = monotonic() + min(float(RUN_SECONDS), run_seconds)
    try:
        await _run(
            outcome,
            budget,
            discovery_port=discovery_port,
            helius_ws=helius_ws,
            helius_ws_url=helius_ws_url,
            tx_port=tx_port,
            approval_id=approval_id,
            claim=claim,
            gate=gate,
            end=end,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
        )
    finally:
        outcome.ended_at = clock().isoformat()
    return outcome


async def _run(
    outcome: ProbeOutcome,
    budget: SharedBudget,
    *,
    discovery_port: WsPort,
    helius_ws: WsPort,
    helius_ws_url: str,
    tx_port: Any,
    approval_id: str,
    claim: str,
    gate: Gate,
    end: float,
    clock: Callable[[], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    # 1. discovery (free; no Helius contact yet)
    try:
        launches, outcome.discovery = await discover(
            discovery_port,
            gate=gate,
            deadline=min(end, monotonic() + DISCOVERY_SECONDS),
            clock=clock,
            monotonic=monotonic,
        )
    except (WsClosed, TimeoutError, OSError) as error:
        outcome.stop_reason = f"DISCOVERY_FAILED:{type(error).__name__}"[:60]
        return
    outcome.launches = launches
    if (reason := gate()) is not None:
        outcome.stop_reason = reason
        return
    if not launches:
        outcome.stop_reason = "DISCOVERY_NO_LAUNCH"
        return
    streams = {
        launch.mint: ts.CurveTradeStream(mint=launch.mint, curve=launch.curve, enabled=True)
        for launch in launches
    }
    # 2. one Helius connection, reserved first
    try:
        ws_reservation = await budget.reserve(
            consumer=CONSUMER,
            approval_id=approval_id,
            method=WS_METHOD,
            reserved=WS_RESERVED_CREDITS,
            expected=WS_RESERVED_CREDITS,
            claim=claim,
        )
    except BudgetRefused as refused:
        outcome.stop_reason = f"BUDGET:{refused.code}"[:60]
        return
    outcome.ws_reserved = True
    failed: dict[str, list[str]] = {launch.mint: [] for launch in launches}
    connected = attempted = False
    try:
        if (reason := gate()) is not None:
            outcome.stop_reason = reason
            return
        attempted = True
        connection = await helius_ws.connect(
            helius_ws_url, timeout_seconds=SUBSCRIBE_TIMEOUT_SECONDS
        )
        connected = True
        try:
            outcome.stream_end = await stream(
                connection,
                launches,
                streams,
                outcome,
                gate=gate,
                deadline=end,
                clock=clock,
                monotonic=monotonic,
                failed=failed,
            )
        finally:
            with contextlib.suppress(WsClosed, OSError):
                await connection.close()
    except (WsClosed, TimeoutError, OSError) as error:
        outcome.stream_end = f"CONNECT_FAILED:{type(error).__name__}"[:60]
    finally:
        outcome.ws_estimated_credits = (
            helius_ws_credits(outcome.bytes) + HELIUS_WS_CONNECTION_CREDITS if connected else 0
        )
        await budget.settle(
            ws_reservation.id,
            sent=attempted,  # a handshake attempt may already count: never given back
            outcome=(outcome.stream_end or outcome.stop_reason or "NOT_SENT")[:60],
        )
    now = clock()
    for target in streams.values():
        report = {
            **target.finish(),
            "detail": target.detail(),
            "quote_backtest": ts.quote_backtest(target.trades),
            "journal": target.journal,
        }
        quotes: dict[str, Any] = {}
        for side, amount in ((ts.Side.BUY, 100_000_000), (ts.Side.SELL, 1_000_000_000_000)):
            try:
                quotes[side.value] = ts.indicative_quote(target, side=side, amount=amount, now=now)
            except ts.QuoteRefused as refused:
                quotes[side.value] = {"refused": refused.code}
        outcome.streams.append(report)
        outcome.quotes.append({"mint": target.mint, **quotes})
    if outcome.stream_end in {"SUBSCRIBE_REFUSED", "SUBSCRIBE_TIMEOUT"} or (
        outcome.stream_end or ""
    ).startswith("CONNECT_FAILED"):
        outcome.stop_reason = outcome.stream_end
        return
    if outcome.stream_end not in {"RUN_TIME_REACHED", "MESSAGE_CAP", "BYTE_CAP", "WS_CLOSED"}:
        outcome.stop_reason = outcome.stream_end  # a stop or the gate: no reads after it
        return
    # 3. control reads, aimed at the chain breaks
    await _control(
        outcome,
        budget,
        tx_port,
        streams,
        failed,
        launches,
        approval_id=approval_id,
        claim=claim,
        gate=gate,
        cutoff=now - timedelta(seconds=FINALIZED_MARGIN_SECONDS),
        monotonic=monotonic,
        sleep=sleep,
    )


def _state_dir(environ: Mapping[str, str]) -> Path:
    value = environ.get(STATE_DIR_ENV, "").strip()
    if not value or not Path(value).is_absolute() or not Path(value).is_dir():
        raise ProbeRefused(f"{STATE_DIR_ENV} must name an existing absolute directory")
    path = Path(value)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProbeRefused("STATE_DIR_NOT_PRIVATE")
    return path


async def run_live(
    context: Any,
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    simulated: bool,
    environ: Mapping[str, str],
    identity_file: Path | None,
    inner: Any = None,
    ws_ports: tuple[WsPort, WsPort] | None = None,
    exclusivity_check: Callable[[], bool] | None = None,
    lock_factory: Callable[[Any, str], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
    clock_statement: Any = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> dict[str, Any]:
    """Everything before the first contact, then the probe, then lock or finish."""
    from src.solana.live.codeversion import code_version
    from src.solana.wallets.helius import (
        GuardedTransport,
        HeliusEndpoint,
        HeliusProviderPort,
        load_key,
    )
    from src.solana.wallets.live import Refused, advisory_lock, host_clock_evidence

    if not simulated and (
        inner is not None
        or ws_ports is not None
        or exclusivity_check is not None
        or lock_factory is not None
        or clock is not None
    ):
        raise ProbeRefused("SIMULATION_HOOKS_ON_A_REAL_RUN")
    wall = clock or (lambda: datetime.now(UTC))
    budget = context.budget
    code_sha = str(environ.get(cal.CODE_SHA_ENV, "")) if simulated else code_version(environ)
    token = run_token(str(plan["run_id"]))
    info = check_approval(
        await approval_record(budget, approval_id), plan, code_sha=code_sha, claim=token
    )
    key_file = cal._key_file(environ)
    if exclusivity_check is None:
        if simulated:
            raise ProbeRefused("SIMULATED_RUN_NEEDS_AN_EXCLUSIVITY_STUB")
        exclusivity_check = lambda: bool(cal.exclusive_now(key_file)["exclusive"])  # noqa: E731
    if not exclusivity_check():
        raise ProbeRefused("NOT_EXCLUSIVE")
    state = _state_dir(environ)
    if (state / STOP_FILE).exists():
        raise ProbeRefused("STOP_FILE_PRESENT")
    try:
        attestation = await host_clock_evidence(
            budget, required=not simulated, statement=clock_statement
        )
    except Refused as refused:
        raise ProbeRefused(str(refused).split(":", 1)[0]) from None
    take_lock = lock_factory or advisory_lock
    async with take_lock(context.engine, "LEDGER"):
        if info.get("claimed_by") is None:
            await budget.claim(approval_id, run_token=token, actor="stream-probe")
        now = wall()
        remaining = (cal._aware(info["effective_end"]) - now).total_seconds() - 30.0
        seconds = max(0.0, min(float(RUN_SECONDS), remaining))
        if seconds <= 0:
            raise ProbeRefused("APPROVAL_WINDOW_ENDING")
        started = time.monotonic()
        if identity_file is not None:
            from src.solana.live.deadlines import RunDeadlines
            from src.solana.live.watchdog import write_identity

            write_identity(
                identity_file,
                RunDeadlines.build(now, approved_seconds=seconds, local_drain_limit_seconds=30),
                approval_id,
                marker=COMMAND_MARKER,
            )
        elif not simulated:
            raise ProbeRefused("WATCHDOG_IDENTITY_REQUIRED")
        # The control reads come after the stream: the gate allows them 30 s more.
        gate = cal.Gate(started + seconds + 30.0, state, exclusivity_check)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, gate.stopped.set)
        if simulated:
            if inner is None or ws_ports is None:
                raise ProbeRefused("SIMULATED_RUN_NEEDS_A_TRANSPORT")
            endpoint = HeliusEndpoint("simulated-not-a-key-0000")
            discovery_port, helius_ws = ws_ports
        else:
            endpoint = load_key(key_file)
            from src.solana.wallets.live import _quiet_transport_logs

            _quiet_transport_logs()
            from src.solana.live import net  # the network, only past every check above

            inner = net.HttpxPort()
            discovery_port = net.WebsocketsPort(max_frame_bytes=MAX_FRAME_BYTES)
            helius_ws = net.WebsocketsPort(max_frame_bytes=MAX_FRAME_BYTES)
        transport = GuardedTransport(
            inner,
            endpoint,
            clock=wall,
            host_clock_attested=attestation is not None,
            attested_until=None if attestation is None else attestation["attested_until"],
        )
        port = HeliusProviderPort(
            transport,
            endpoint,
            max_requests=MAX_TX_READS,
            duration_seconds=max(1, int(seconds) + 30),
            window_closed=gate,
        )
        try:
            outcome = await run_probe(
                budget,
                discovery_port=discovery_port,
                helius_ws=helius_ws,
                helius_ws_url=endpoint.ws_url,
                tx_port=port,
                approval_id=approval_id,
                claim=token,
                gate=gate,
                run_seconds=seconds,
                clock=wall,
                sleep=sleep,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await cal.lock(budget, approval_id, actor="stream-probe-crash")
            raise
        finally:
            aclose = getattr(inner, "aclose", None)
            if callable(aclose):
                await aclose()
        if outcome.stop_reason is not None:
            state_after = await cal.lock(budget, approval_id, actor="stream-probe-stop")
        else:
            state_after = await cal.finish(budget, approval_id, actor="stream-probe-done")
    return {
        "outcome": outcome,
        "http_attempts": transport.attempts,
        "approval_state_after": state_after,
        "transport": "simulated" if simulated else "helius",
    }


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.stream_probe")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("plan")
    make.add_argument("--out", required=True, type=Path)
    issue = commands.add_parser("issue")
    issue.add_argument("--plan", required=True, type=Path)
    issue.add_argument("--approval-id", required=True)
    issue.add_argument("--starts-at", required=True)
    issue.add_argument("--ends-at", required=True)
    issue.add_argument("--issued-by", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("--plan", required=True, type=Path)
    activate.add_argument("--approval-id", required=True)
    activate.add_argument("--confirm-approval-id", required=True)
    activate.add_argument("--operator", required=True)
    go = commands.add_parser("run")
    go.add_argument("--plan", required=True, type=Path)
    go.add_argument("--approval-id", required=True)
    go.add_argument("--confirm-live-provider-calls", default=None)
    go.add_argument("--identity-file", required=True, type=Path)
    go.add_argument("--out", required=True, type=Path)
    go.add_argument("--stated-utc", required=True, help="time read from an independent source")
    go.add_argument("--clock-source", required=True)
    go.add_argument("--operator", required=True)
    locked = commands.add_parser("lock")
    locked.add_argument("--approval-id", required=True)
    locked.add_argument("--reason", required=True)
    commands.add_parser("stop")
    args = parser.parse_args(argv)
    from src.solana.live.codeversion import REPOSITORY, CodeVersionRefused, code_version
    from src.solana.providerbudget.persistence import BudgetIsolationError, LedgerUnavailable
    from src.solana.wallets.helius import KeyFileRefused

    context: Any = None
    try:
        if args.command == "stop":
            state_dir = _state_dir(environ)
            (state_dir / STOP_FILE).touch()
            _print({"stop_file": str(state_dir / STOP_FILE)})
            return 0
        if args.command == "plan":
            plan = build_plan()
            path = save_private(plan, args.out, repository=REPOSITORY)
            _print({"plan": str(path), **verify_plan(plan, expect_fixture=False)})
            return 0
        context = await cal._open_ledger(environ)
        budget = context.budget
        if args.command == "lock":
            approval_id_for(args.approval_id, simulated=False)
            state = await cal.lock(budget, args.approval_id, actor=f"lock:{args.reason}"[:60])
            _print({"approval_id": args.approval_id, "state": state})
            return 0
        approval_id = approval_id_for(args.approval_id, simulated=False)
        plan = load_plan(args.plan, expect_fixture=False)
        if args.command == "issue":
            spec = probe_approval(
                plan,
                approval_id=approval_id,
                code_sha=code_version(environ),
                starts_at=cal._utc(args.starts_at),
                ends_at=cal._utc(args.ends_at),
                issued_by=args.issued_by[:80],
            )
            await budget.issue(spec)
            _print({"issued": approval_id, "binding": dict(spec.provenance)})
            return 0
        if args.command == "activate":
            if args.confirm_approval_id != approval_id:
                raise ProbeRefused("APPROVAL_ID_NOT_CONFIRMED")
            check_approval(
                await approval_record(budget, approval_id),
                plan,
                code_sha=code_version(environ),
                expect_state="ISSUED",
            )
            end = await budget.activate(approval_id, actor=args.operator[:60])
            _print({"approval_id": approval_id, "state": "ACTIVE", "effective_end": end})
            return 0
        # run
        if (
            args.confirm_live_provider_calls != approval_id
            or environ.get(LIVE_CONFIRM_ENV, "") != approval_id
        ):
            raise ProbeRefused("LIVE_CALLS_NOT_CONFIRMED")
        out = args.out.resolve()
        if out.is_relative_to(REPOSITORY.resolve()) or out.exists():
            raise ProbeRefused("OUT_FILE_REFUSED")  # checked before anything is sent
        from src.solana.wallets.live import ClockStatement

        result = await run_live(
            context,
            plan,
            approval_id=approval_id,
            simulated=False,
            environ=environ,
            identity_file=args.identity_file,
            clock_statement=ClockStatement(
                stated=cal._utc(args.stated_utc),
                source=args.clock_source[:80],
                operator=args.operator[:60],
            ),
        )
        outcome: ProbeOutcome = result["outcome"]
        summary = outcome.summary()
        save_private({"plan_digest": plan["digest"], **summary}, out, repository=REPOSITORY)
        _print(
            {
                **{k: v for k, v in result.items() if k != "outcome"},
                **{k: v for k, v in summary.items() if k not in ("reads", "streams")},
            }
        )
        return STOPPED if outcome.stop_reason else 0
    except (
        ProbeRefused,
        cal.CalibrationRefused,
        BudgetRefused,
        LedgerUnavailable,
        BudgetIsolationError,
        CodeVersionRefused,
        KeyFileRefused,
    ) as error:
        code = getattr(error, "code", None) or str(error)
        sys.stderr.write(f"REFUSED: {code}\n")
        return REFUSED
    except OSError as error:
        sys.stderr.write(f"REFUSED: {type(error).__name__}\n")
        return REFUSED
    finally:
        if context is not None:
            await context.engine.dispose()


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()


__all__ = [
    "APPROVAL_PATTERN",
    "COMMAND_MARKER",
    "MAX_RESERVED_CREDITS",
    "ProbeOutcome",
    "ProbeRefused",
    "build_plan",
    "break_targets",
    "check_approval",
    "discover",
    "fallback_reads",
    "interval_listing",
    "probe_approval",
    "run_live",
    "run_probe",
    "stream",
    "verify_plan",
]
