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
from tests.solana.test_trade_stream import _answers, _mint_of, _notification, signature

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

    def __init__(
        self,
        frames: list[str | None],
        sent: list[str],
        on_recv: Callable[[], None] | None = None,
    ) -> None:
        self.frames, self.sent, self.closed = list(frames), sent, False
        self.on_recv = on_recv

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if not self.frames:
            raise WsClosed("1000")
        if self.on_recv is not None:
            self.on_recv()
        frame = self.frames.pop(0)
        if frame is None:
            await asyncio.sleep(10)  # the caller's poll times out first
            raise AssertionError("unreachable")
        return frame

    async def close(self) -> None:
        self.closed = True


class FakeWs:
    def __init__(
        self,
        frames: list[str | None],
        *,
        refuse: bool = False,
        on_recv: Callable[[], None] | None = None,
    ) -> None:
        self.frames, self.refuse, self.on_recv = frames, refuse, on_recv
        self.urls: list[str] = []
        self.sent: list[str] = []
        self.connections: list[FakeConnection] = []

    async def connect(self, url: str, *, timeout_seconds: float) -> FakeConnection:
        self.urls.append(url)
        if self.refuse:
            raise WsClosed("handshake")
        connection = FakeConnection(self.frames, self.sent, self.on_recv)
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

    def __init__(
        self,
        clock: Callable[[], datetime],
        listings: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.clock = clock
        self.answers = {a["transaction"]["signatures"][0]: a for a in _answers()}
        self.listings = listings or {}
        self.sent: list[str] = []
        self.methods: list[str] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        self.methods.append(request["method"])
        date = email.utils.format_datetime(self.clock(), usegmt=True)
        if request["method"] == "getSignaturesForAddress":
            address, options = request["params"]
            assert options["commitment"] == "finalized"
            assert options["limit"] == sp.SIGNATURE_PAGE_LIMIT
            self.sent.append(f"listing:{address}")
            result: Any = self.listings.get((options["before"], options["until"]), [])
            data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            return HttpReply(200, data, {"date": date}, (("date", date),))
        signature, options = request["params"]
        assert options["commitment"] == "confirmed"
        assert options["maxSupportedTransactionVersion"] == 1
        self.sent.append(signature)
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
    # at most two of the six HTTP reads are listings of a break's interval
    assert limits["max_signature_reads"] == 2 and limits["signature_page_limit"] == 100
    assert limits["reorder_hold_seconds"] == 4.0 and limits["reorder_hold_slots"] == 10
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
    for ran_once in ("RH_SOLANA_STREAM_PROBE_01", "RH_SOLANA_STREAM_PROBE_02"):
        with pytest.raises(sp.ProbeRefused, match="APPROVAL_CONSUMED"):
            sp.approval_id_for(ran_once, simulated=False)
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
    assert sorted(checked["methods"]) == ["getSignaturesForAddress", "getTransaction", "websocket"]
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
    # every notification as received, in probe-wide receipt order
    assert [entry["status"] for entry in standard["journal"]] == ["TRADE"] * 3
    seqs = [[e["seq"] for e in stream["journal"]] for stream in outcome.streams]
    assert seqs == [[5, 7, 8], [6]]  # frames 1-4 were the confirmations
    # all breaks are younger than the finalized margin here: no listing; the
    # creation, decoder and order checks instead (SYNTHETIC creations: not found)
    assert [item["purpose"] for item in outcome.reads] == [
        "CREATION",
        "FIRST_TRADE",
        "CREATION",
        "FIRST_TRADE",
        "LAST_TRADE",
        "MIDDLE_TRADE",
    ]
    assert [item["outcome"] for item in outcome.reads].count("NOT_FOUND") == 2
    compared = [item for item in outcome.reads if item["purpose"] != "CREATION"]
    assert all(item["match"] and item["carriers_agree"] for item in compared)
    assert len(node.sent) == 6 and summary["reads_matched"] == 4
    assert node.methods == ["getTransaction"] * 6
    assert summary["reserved_credits"] == 21 + 6 * 10 == sp.MAX_RESERVED_CREDITS
    # the private result file is plain JSON (save_private: no default encoder)
    assert json.loads(json.dumps(summary, sort_keys=True))["streams"][0]["journal"]
    # quotes: indicative only; the gapped and the mayhem curve are refused
    # quote v2: a gap before the current section no longer refuses it; the state is stale
    assert outcome.quotes[0]["BUY"] == {"refused": "STATE_STALE"}
    assert outcome.quotes[1]["BUY"] == {"refused": "MAYHEM_NOT_MODELLED_RESERVE_ADJUSTMENT"}
    assert out["approval_state_after"] == ApprovalState.CONSUMED
    with pytest.raises(sp.ProbeRefused, match="APPROVAL_CONSUMED"):
        await _run(budget, plan, clock, tmp_path, _discovery(), FakeWs(_helius_frames()))
    assert len(node.sent) == 6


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


async def test_the_control_reads_aim_at_the_chain_breaks(ledger_db, tmp_path) -> None:  # noqa: F811
    """Frames 30 s apart: both real breaks are old enough for a finalized
    listing. The first listing shows a transaction the stream did not deliver
    (SYNTHETIC listing): it is read; the second shows none: the trade after
    the break is read instead. Six HTTP reads, two of them listings."""
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    same = sorted((a for a in _answers() if _mint_of(a) == STANDARD), key=lambda a: a["slot"])
    first, second, third = (a["transaction"]["signatures"][0] for a in same)
    missing = signature("never-streamed")
    listings = {
        (second, first): [
            {"signature": missing, "slot": same[0]["slot"] + 1, "err": None},
            {"signature": signature("failed-x"), "slot": same[0]["slot"] + 1, "err": {"x": 1}},
        ],
        (third, second): [],
    }
    node = FakeNode(clock, listings)
    noise = [json.dumps({"jsonrpc": "2.0", "method": "x", "params": {}})] * 3
    helius = FakeWs(_helius_frames(extra=noise), on_recv=lambda: clock.move(seconds=30))
    out = await _run(budget, plan, clock, tmp_path, _discovery(), helius, node)
    outcome: sp.ProbeOutcome = out["outcome"]
    reads = outcome.reads
    assert [(r["method"], r["purpose"]) for r in reads] == [
        ("getSignaturesForAddress", "BREAK_INTERVAL"),
        ("getTransaction", "MISSING_TRANSACTION"),
        ("getSignaturesForAddress", "BREAK_INTERVAL"),
        ("getTransaction", "BREAK_TRADE"),
        ("getTransaction", "CREATION"),
        ("getTransaction", "FIRST_TRADE"),
    ]
    assert reads[0]["missing"] == [missing, signature("failed-x")]
    assert reads[0]["missing_successful"] == [missing] and reads[0]["missing_failed"] == 1
    assert reads[1]["signature"] == missing and reads[1]["outcome"] == "NOT_FOUND"
    assert reads[2]["listed"] == 0 and reads[3]["signature"] == third
    assert reads[3]["match"] and "lamport_residual" in reads[3]
    assert node.methods.count("getSignaturesForAddress") == 2 and len(node.methods) == 6
    assert outcome.summary()["reserved_credits"] == sp.MAX_RESERVED_CREDITS == 81
    assert out["approval_state_after"] == ApprovalState.CONSUMED


def test_break_targets_prefer_a_missing_like_and_an_adjusted_break() -> None:
    from src.solana.live import tradestream as ts

    stream = ts.CurveTradeStream.__new__(ts.CurveTradeStream)
    old = NOW - timedelta(seconds=100)

    class _T:
        def __init__(self, sig: str) -> None:
            self.signature, self.received_at = sig, old

    def gap(n: int, agree: bool, **extra: Any) -> dict[str, Any]:
        return {
            "before_signature": f"b{n}",
            "after_signature": f"a{n}",
            "before_seq": n,
            "delta_virtual": [n, -n],
            "delta_real": [n, -n] if agree else [0, 0],
            **extra,
        }

    stream.received = [_T(f"b{n}") for n in range(6)]  # type: ignore[misc]
    stream.breaks = [
        gap(0, True, filled_late_by="x"),  # explained by a late arrival
        gap(1, True, after_signature=None),  # after an anchor: no listing bound
        gap(2, True),
        gap(3, True),
        gap(4, False),
        gap(5, False),
    ]
    picks = sp.break_targets({"m": stream}, cutoff=NOW - timedelta(seconds=40))
    assert [item["before_signature"] for _, item in picks] == ["b2", "b4"]
    stream.received = [_T("b2")]  # type: ignore[misc]
    stream.received[0].received_at = NOW  # too young for a finalized listing
    assert sp.break_targets({"m": stream}, cutoff=NOW - timedelta(seconds=40)) == []


def test_fallback_reads_rank_the_busiest_launch_first() -> None:
    from src.solana.live import tradestream as ts

    class _T:
        def __init__(self, sig: str) -> None:
            self.signature = sig

    streams: dict[str, Any] = {}
    for mint, count in (("quiet", 1), ("busy", 10)):
        stream = ts.CurveTradeStream.__new__(ts.CurveTradeStream)
        stream.received = [_T(f"{mint}{i}") for i in range(count)]  # type: ignore[misc]
        streams[mint] = stream
    launches = [sp.Launch(m, "c", f"create-{m}", NOW.isoformat()) for m in ("quiet", "busy")]
    picks = sp.fallback_reads(streams, {"quiet": ["fq"], "busy": []}, launches)
    assert [(p[1], p[2]) for p in picks] == [
        ("create-busy", "CREATION"),
        ("busy0", "FIRST_TRADE"),
        ("fq", "FAILED_TRANSACTION"),
        ("create-quiet", "CREATION"),
        ("quiet0", "FIRST_TRADE"),
        ("busy9", "LAST_TRADE"),
        ("busy5", "MIDDLE_TRADE"),
    ]


def test_missing_and_creation_analysis_on_real_transactions() -> None:
    from src.solana.live import tradestream as ts

    same = sorted((a for a in _answers() if _mint_of(a) == STANDARD), key=lambda a: a["slot"])
    stream = ts.CurveTradeStream(mint=STANDARD, curve=_curve(STANDARD), enabled=True)
    middle = stream.accept(_notification(same[1]), NOW)[0]
    pre, post = middle.link_pre.as_list(), middle.link_post.as_list()
    fills = sp.missing_analysis(
        same[1], mint=STANDARD, gap={"after_link": pre, "before_link": post}
    )
    assert fills["fills_break"] and len(fills["rpc_trades"]) == 1
    apart = sp.missing_analysis(
        same[1], mint=STANDARD, gap={"after_link": post, "before_link": pre}
    )
    assert not apart["fills_break"] and not apart["starts_at_break_head"]
    # creation: a transaction whose trade's post-state is the first streamed pre-state
    later = ts.CurveTradeStream(mint=STANDARD, curve=_curve(STANDARD), enabled=True)
    later.anchor(middle.post, source="TEST", link=middle.link_post)
    later.accept(_notification(same[2]), NOW)
    later.finish()
    created = sp.creation_analysis(same[1], mint=STANDARD, target=later)
    assert created["creation_post"] == [middle.post.virtual_sol, middle.post.virtual_token]
    assert created["first_section_starts_at_creation"] is (
        later.trades[0].link_pre == middle.link_post
    )
