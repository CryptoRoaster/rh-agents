"""The one-time market stream probe (`src.solana.live.stream_probe`), simulated.

The stream replays REAL public chain data: the four pump.fun trades
RH_SOLANA_VERSION_PROBE_01 recorded, delivered as the `logsNotification`s a
`logsSubscribe` on their curves would carry, and the same answers served to
the control reads. Discovery, WebSocket and node are fakes (SYNTHETIC frames
around the real payloads); nothing is sent anywhere.
"""

import asyncio
import email.utils
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.solana.accounts import is_bonding_curve_of
from src.solana.live import calibration as cal
from src.solana.live import stream_probe as sp
from src.solana.live import watchdog
from src.solana.live.costs import helius_ws_credits
from src.solana.live.rpc import HttpReply
from src.solana.live.ws import WsClosed
from src.solana.providerbudget.ledger import ApprovalState, SharedBudget
from src.solana.wallets.live import CONSUMER_PATTERNS, process_consumers
from tests.solana.test_cost_calibration import _ledger, _no_lock  # noqa: F401
from tests.solana.test_provider_budget import Clock, ledger_db  # noqa: F401
from tests.solana.test_trade_stream import _answers, _mint_of, _notification

SHA = "a" * 40
APPROVAL = "FIXTURE_STREAM_PROBE"
NOW = datetime.now(UTC).replace(microsecond=0)
STANDARD = "3dvngysxuPsTA3CYmWymQ5WP88U4hHWznchsAi4Bpump"
MAYHEM = "HQ8GC97hSt9MKa9TBKbS8idqE36UaggjUxoTDEHkpump"


def _curve(mint: str) -> str:
    for answer in _answers():
        for key in answer["transaction"]["message"]["accountKeys"]:
            if is_bonding_curve_of(key, mint):
                return str(key)
    raise AssertionError(mint)


def _plan() -> dict[str, Any]:
    return sp.build_plan(run_id="00000000-0000-4000-8000-000000000005", fixture=True)


class FakeConnection:
    """Scripted frames; `None` in the script is a quiet poll; the end closes."""

    def __init__(self, frames: list[str | None], sent: list[str]) -> None:
        self.frames, self.sent, self.closed = list(frames), sent, False

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if not self.frames:
            raise WsClosed("1000")
        frame = self.frames.pop(0)
        if frame is None:
            await asyncio.sleep(10)  # the caller's poll times out first
            raise AssertionError("unreachable")
        return frame

    async def close(self) -> None:
        self.closed = True


class FakeWs:
    def __init__(self, frames: list[str | None], *, refuse: bool = False) -> None:
        self.frames, self.refuse = frames, refuse
        self.urls: list[str] = []
        self.sent: list[str] = []
        self.connections: list[FakeConnection] = []

    async def connect(self, url: str, *, timeout_seconds: float) -> FakeConnection:
        self.urls.append(url)
        if self.refuse:
            raise WsClosed("handshake")
        connection = FakeConnection(self.frames, self.sent)
        self.connections.append(connection)
        return connection


def _creation(mint: str, label: str) -> str:
    from tests.solana.test_trade_stream import signature

    return json.dumps(
        {
            "txType": "create",
            "signature": signature(f"create-{label}"),
            "mint": mint,
            "bondingCurveKey": _curve(mint),
            "pool": "pump",
            "name": "synthetic",
            "symbol": "SYN",
        }
    )


def _discovery() -> FakeWs:
    return FakeWs(
        [json.dumps({"message": "Successfully subscribed"}), _creation(STANDARD, "a")]
        + [_creation(STANDARD, "dup"), _creation(MAYHEM, "b")]
    )


def _helius_frames(*, extra: list[str | None] | None = None) -> list[str | None]:
    """Four confirmations (ids 1..4 -> subscriptions 11..14), then the real trades."""
    frames: list[str | None] = [
        json.dumps({"jsonrpc": "2.0", "id": ident, "result": 10 + ident}) for ident in range(1, 5)
    ]
    routes = {STANDARD: 11, MAYHEM: 13}
    for answer in sorted(_answers(), key=lambda a: a["slot"]):
        mint = _mint_of(answer)
        frames.append(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "logsNotification",
                    "params": {"subscription": routes[mint], "result": _notification(answer)},
                }
            )
        )
    return frames + (extra or [])


class FakeNode:
    """SYNTHETIC node serving the REAL recorded answers by signature."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock
        self.answers = {a["transaction"]["signatures"][0]: a for a in _answers()}
        self.sent: list[str] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        signature, options = request["params"]
        assert options["commitment"] == "confirmed"
        assert options["maxSupportedTransactionVersion"] == 1
        self.sent.append(signature)
        date = email.utils.format_datetime(self.clock(), usegmt=True)
        result = self.answers.get(signature)
        data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
        return HttpReply(200, data, {"date": date}, (("date", date),))


class _Ctx:
    def __init__(self, budget: SharedBudget) -> None:
        self.budget, self.engine = budget, None


def _environ(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    return {cal.CODE_SHA_ENV: SHA, sp.STATE_DIR_ENV: str(state)}


async def _approved(budget: SharedBudget, plan: dict[str, Any], clock: Clock) -> None:
    spec = sp.probe_approval(
        plan,
        approval_id=APPROVAL,
        code_sha=SHA,
        starts_at=clock() - timedelta(minutes=5),
        ends_at=clock() + timedelta(minutes=20),
        issued_by="test",
    )
    await budget.issue(spec)
    await budget.activate(APPROVAL, actor="test")


async def _run(budget, plan, clock, tmp_path, discovery, helius, node=None):
    async def sleep(seconds: float) -> None:
        return None

    return await sp.run_live(
        _Ctx(budget),
        plan,
        approval_id=APPROVAL,
        simulated=True,
        environ=_environ(tmp_path),
        identity_file=None,
        inner=node or FakeNode(clock),
        ws_ports=(discovery, helius),
        exclusivity_check=lambda: True,
        lock_factory=_no_lock,
        clock=clock,
        sleep=sleep,
    )


# -- limits and approval -------------------------------------------------------------


def test_the_limits_stay_within_the_order() -> None:
    limits = sp.limits_document()
    assert limits["run_seconds"] == 300 and limits["max_launches"] == 2
    assert limits["max_connections"] == 1 and limits["max_subscriptions"] == 4
    assert limits["max_messages"] == 500 and limits["max_bytes"] == 1_000_000
    assert limits["max_tx_reads"] == 6 and limits["retries"] == 0 and limits["reconnects"] == 0
    # 1 connection + 2 credits per 0.1 MB of 1 MB, then 6 reads at 10: below 100.
    assert sp.WS_RESERVED_CREDITS == 1 + helius_ws_credits(1_000_000) == 21
    assert sp.MAX_RESERVED_CREDITS == 81 <= 100
    # the last frame can never carry the bytes past the cap
    assert sp.MAX_BYTES - sp.MAX_FRAME_BYTES + sp.MAX_FRAME_BYTES <= 1_000_000


def test_a_resealed_plan_with_other_limits_is_refused() -> None:
    plan = _plan()
    plan["limits"]["max_bytes"] = 2_000_000
    body = {k: v for k, v in plan.items() if k != "digest"}
    with pytest.raises(sp.ProbeRefused, match="PLAN_LIMITS_CHANGED"):
        sp.verify_plan({**body, "digest": sp._digest(body)}, expect_fixture=True)


def test_the_approval_ids_are_pinned() -> None:
    assert sp.approval_id_for("RH_SOLANA_STREAM_PROBE_02", simulated=False)
    with pytest.raises(sp.ProbeRefused, match="APPROVAL_CONSUMED"):
        sp.approval_id_for("RH_SOLANA_STREAM_PROBE_01", simulated=False)  # ran once
    for bad in ("RH_SOLANA_VERSION_PROBE_01", "FIXTURE_X", "RH_SOLANA_CONTINUOUS_PILOT_05"):
        with pytest.raises(sp.ProbeRefused):
            sp.approval_id_for(bad, simulated=False)


def test_the_run_is_a_provider_consumer_and_watched_by_the_watchdog() -> None:
    assert sp.COMMAND_MARKER in watchdog.COMMAND_MARKERS
    listing = (
        "100 1 /usr/bin/python -m src.solana.live.stream_probe run --plan p\n"
        "200 1 /usr/bin/python -m src.solana.live.stream_probe plan --out p\n"
    )
    assert process_consumers(300, listing) == [{"pid": 100, "kind": "STREAM_PROBE"}]
    assert "STREAM_PROBE" in CONSUMER_PATTERNS


async def test_the_approval_binds_the_plan_and_its_caps(ledger_db) -> None:  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    info = await sp.approval_record(budget, APPROVAL)
    checked = sp.check_approval(info, plan, code_sha=SHA)
    assert checked["request_limit"] == 7 and checked["credit_limit"] == 81
    assert sorted(checked["methods"]) == ["getTransaction", "websocket"]
    with pytest.raises(sp.ProbeRefused, match="APPROVAL_BINDING_MISMATCH"):
        sp.check_approval(info, plan, code_sha="b" * 40)


# -- the run ---------------------------------------------------------------------------


async def test_the_run_streams_real_trades_and_verifies_them(ledger_db, tmp_path) -> None:  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    discovery, helius, node = _discovery(), FakeWs(_helius_frames()), FakeNode(clock)
    out = await _run(budget, plan, clock, tmp_path, discovery, helius, node)
    outcome: sp.ProbeOutcome = out["outcome"]
    summary = outcome.summary()
    # discovery: one connection, the free subscription only, duplicates skipped
    assert len(discovery.urls) == 1 and discovery.sent == ['{"method":"subscribeNewToken"}']
    assert [launch.mint for launch in outcome.launches] == [STANDARD, MAYHEM]
    assert discovery.connections[0].closed
    # stream: one connection, four subscriptions, never reopened
    assert len(helius.urls) == 1 and len(helius.sent) == 4
    methods = [json.loads(body)["method"] for body in helius.sent]
    assert methods == ["logsSubscribe", "accountSubscribe"] * 2
    assert all(json.loads(b)["params"][-1]["commitment"] == "confirmed" for b in helius.sent)
    assert outcome.stream_end == "WS_CLOSED" and outcome.subscriptions == 4
    assert outcome.messages == 8 and outcome.bytes > 0
    standard, mayhem = outcome.streams
    assert (standard["trades"], standard["gaps"]) == (3, {"CHAIN_BREAK": 2})
    assert standard["coverage"] == "GAPPED"  # real trades in between were not streamed
    assert (mayhem["trades"], mayhem["coverage"]) == (1, "CONTINUOUS")
    assert standard["chain_breaks"]["same_slot"] == 0 and mayhem["mayhem_trades"] == 1
    assert len(standard["detail"]["trades"]) == 3  # kept for offline analysis
    # control: first, last, middle of the standard curve; first of the mayhem one
    assert [item["purpose"] for item in outcome.reads] == [
        "FIRST_TRADE",
        "LAST_TRADE",
        "MIDDLE_TRADE",
        "FIRST_TRADE",
    ]
    assert all(item["match"] and item["carriers_agree"] for item in outcome.reads)
    assert len(node.sent) == 4 and summary["reads_matched"] == 4
    assert summary["reserved_credits"] == 21 + 4 * 10
    # quotes: indicative only; the gapped and the mayhem curve are refused
    assert outcome.quotes[0]["BUY"] == {"refused": "STREAM_GAPPED"}
    assert outcome.quotes[1]["BUY"] == {"refused": "MAYHEM_NOT_MODELLED_RESERVE_ADJUSTMENT"}
    assert out["approval_state_after"] == ApprovalState.CONSUMED
    with pytest.raises(sp.ProbeRefused, match="APPROVAL_CONSUMED"):
        await _run(budget, plan, clock, tmp_path, _discovery(), FakeWs(_helius_frames()))
    assert len(node.sent) == 4


async def test_a_failed_discovery_never_contacts_helius(ledger_db, tmp_path) -> None:  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    helius, node = FakeWs(_helius_frames()), FakeNode(clock)
    out = await _run(budget, plan, clock, tmp_path, FakeWs([], refuse=True), helius, node)
    outcome = out["outcome"]
    assert outcome.stop_reason == "DISCOVERY_FAILED:WsClosed"
    assert helius.urls == [] and node.sent == [] and not outcome.ws_reserved
    assert out["approval_state_after"] == ApprovalState.REVOKED


async def test_a_refused_subscription_stops_without_reads(ledger_db, tmp_path) -> None:  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    frames: list[str | None] = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "no"}})
    ]
    node = FakeNode(clock)
    out = await _run(budget, plan, clock, tmp_path, _discovery(), FakeWs(frames), node)
    outcome = out["outcome"]
    assert outcome.stop_reason == "SUBSCRIBE_REFUSED" and node.sent == []
    assert out["approval_state_after"] == ApprovalState.REVOKED


async def test_the_message_cap_ends_the_stream() -> None:
    noise = [json.dumps({"jsonrpc": "2.0", "method": "x", "params": {}})] * (sp.MAX_MESSAGES + 5)
    outcome = sp.ProbeOutcome()
    ws = FakeWs(_helius_frames(extra=noise))
    connection = await ws.connect("wss://x", timeout_seconds=1)
    launches = [sp.Launch(mint, _curve(mint), "s", NOW.isoformat()) for mint in (STANDARD, MAYHEM)]
    from src.solana.live import tradestream as ts

    streams = {
        m.mint: ts.CurveTradeStream(mint=m.mint, curve=m.curve, enabled=True) for m in launches
    }
    end = await sp.stream(
        connection,
        launches,
        streams,
        outcome,
        gate=lambda: None,
        deadline=float("inf"),
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        failed={m.mint: [] for m in launches},
    )
    assert end == "MESSAGE_CAP" and outcome.messages == sp.MAX_MESSAGES


async def test_the_byte_cap_ends_the_stream_below_one_megabyte() -> None:
    big = json.dumps({"jsonrpc": "2.0", "method": "x", "pad": "p" * 60_000})
    outcome = sp.ProbeOutcome()
    ws = FakeWs(_helius_frames(extra=[big] * 40))
    connection = await ws.connect("wss://x", timeout_seconds=1)
    launches = [sp.Launch(STANDARD, _curve(STANDARD), "s", NOW.isoformat())]
    from src.solana.live import tradestream as ts

    streams = {STANDARD: ts.CurveTradeStream(mint=STANDARD, curve=_curve(STANDARD), enabled=True)}
    end = await sp.stream(
        connection,
        launches,
        streams,
        outcome,
        gate=lambda: None,
        deadline=float("inf"),
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        failed={STANDARD: []},
    )
    assert end == "BYTE_CAP"
    assert sp.MAX_BYTES - sp.MAX_FRAME_BYTES <= outcome.bytes < sp.MAX_BYTES


def test_control_reads_never_exceed_six() -> None:
    from src.solana.live import tradestream as ts

    class _T:
        def __init__(self, sig: str) -> None:
            self.signature = sig

    streams: dict[str, Any] = {}
    for mint in ("a", "b"):
        stream = ts.CurveTradeStream.__new__(ts.CurveTradeStream)
        stream.trades = [_T(f"{mint}{i}") for i in range(10)]  # type: ignore[misc]
        streams[mint] = stream
    picks = sp.control_signatures(streams, {"a": ["fa"], "b": []})
    assert len(picks) == 6
    assert [p[2] for p in picks] == ["FIRST_TRADE", "LAST_TRADE", "FAILED_TRANSACTION"] + [
        "FIRST_TRADE",
        "LAST_TRADE",
        "MIDDLE_TRADE",
    ]
