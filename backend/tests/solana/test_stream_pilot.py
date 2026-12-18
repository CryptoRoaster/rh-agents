"""The stream paper pilot's live run (`src.solana.live.stream_pilot`), simulated.

Discovery, the Helius WebSocket and the node are fakes on a virtual clock;
the curves are SYNTHETIC (`pilot_support`: made-up trades in the real
pump.fun layout). Nothing is sent anywhere. The run's result goes through
the replay and through the offline evaluation (all ten roles, the virtual
book) exactly as a real result file would.
"""

import asyncio
import email.utils
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.offline import streampaper
from src.solana.live import calibration as cal
from src.solana.live import pilotfeed as pf
from src.solana.live import stream_pilot as sp
from src.solana.live import watchdog
from src.solana.live.costs import helius_ws_credits
from src.solana.live.fixture import key
from src.solana.live.rpc import HttpReply
from src.solana.live.ws import WsClosed
from src.solana.providerbudget.ledger import RETIRED_APPROVALS, ApprovalState, SharedBudget
from src.solana.wallets.live import CONSUMER_PATTERNS, process_consumers
from tests.solana.pilot_support import (
    REAL_TOKEN_OFFSET,
    Curve,
    Trade,
    ata,
    mint_account,
)
from tests.solana.test_cost_calibration import _ledger, _no_lock  # noqa: F401
from tests.solana.test_provider_budget import Clock, ledger_db  # noqa: F401
from tests.solana.test_trade_stream import _account

SHA = "a" * 40
APPROVAL = "FIXTURE_STREAM_PAPER_PILOT"
NOW = datetime.now(UTC).replace(microsecond=0)


def _plan() -> dict[str, Any]:
    return sp.build_plan(run_id="00000000-0000-4000-8000-000000000101", fixture=True)


# -- limits, plan, approval ------------------------------------------------------------


def test_the_limits_are_the_orders() -> None:
    limits = sp.limits_document()
    assert limits["run_seconds"] == 1_800
    assert limits["max_concurrent_curves"] == 1 and limits["max_follows"] == 4
    assert limits["follow_seconds"] == 600
    assert limits["max_connections"] == 1 and limits["pumpportal_connections"] == 1
    assert limits["reconnects"] == 0 and limits["retries"] == 0
    assert limits["max_bytes"] == 10_000_000 and limits["max_messages"] == 10_000
    assert limits["max_http_reads"] == 12 and limits["max_signature_reads"] <= 12
    # 1 connection + 2 credits per started 0.1 MB of 10 MB; 12 reads at 10
    assert sp.WS_RESERVED_CREDITS == 1 + helius_ws_credits(10_000_000) == 201
    assert sp.MAX_RESERVED_CREDITS == 201 + 120 == 321 <= sp.ORDER_CREDIT_CAP == 350
    assert sp.MAX_BYTES - sp.MAX_FRAME_BYTES + sp.MAX_FRAME_BYTES <= 10_000_000
    # v2: every read of the selection comes out of the same twelve
    selection = limits["selection"]
    assert selection["max_screen_reads"] + selection["max_holder_reads"] <= 12
    assert limits["creation_join"] is False
    # four follows at their message share stay under the run's cap
    assert 4 * selection["follow_message_share"] <= sp.MAX_MESSAGES
    # the holder limit is the system's own (RiskLimits), not a new one
    from src.core.models import RiskLimits

    limit = RiskLimits.model_fields["max_top_ten_holder_fraction"].default
    assert str(limit) == selection["max_top10_share_excl_curve"] == "0.35"


# The configuration the operator approves (docs/market-stream-feasibility.md §12.5).
DOCUMENTED_CONFIG_DIGEST = "9d9e1d8a4e28124016256f724252c8939ba993f8d500bd115545bd63465b1624"


def test_the_configuration_is_the_documented_one() -> None:
    assert sp.config_digest() == DOCUMENTED_CONFIG_DIGEST
    document = Path(__file__).parents[3] / "docs" / "market-stream-feasibility.md"
    assert DOCUMENTED_CONFIG_DIGEST in document.read_text(encoding="utf-8")
    plan = _plan()
    assert {k: plan[k] for k in sp.config_document()} == sp.config_document()
    extra = {**{k: v for k, v in plan.items() if k != "digest"}, "leverage": 2}
    with pytest.raises(sp.PilotRefused, match="PLAN_CONFIG_CHANGED"):
        sp.verify_plan({**extra, "digest": sp._digest(extra)}, expect_fixture=True)


def test_the_paper_terms_are_fixed_and_bound_by_the_digest() -> None:
    plan = _plan()
    terms = plan["paper"]
    assert terms["mode"] == "PAPER" and terms["trade_release"] == "NOT_GRANTED"
    assert terms["virtual_capital_lamports"] == 1_000_000_000
    assert terms["entry_lamports"] == 100_000_000 and terms["max_entries"] == 4
    assert terms["curve_variants"] == ["STANDARD"] and terms["max_open_positions"] == 1
    # v2: security must be established; optional analysis never gates
    assert terms["security_required"]["atlas_verdict"] == "CLEAR"
    assert "creator_history" in terms["optional_analysis"]
    assert streampaper.Terms.of(terms).stop_loss < 0
    changed = json.loads(json.dumps(plan))
    changed["paper"]["entry_lamports"] = 500_000_000
    body = {k: v for k, v in changed.items() if k != "digest"}
    with pytest.raises(sp.PilotRefused, match="PLAN_PAPER_TERMS_CHANGED"):
        sp.verify_plan({**body, "digest": sp._digest(body)}, expect_fixture=True)
    with pytest.raises(sp.PilotRefused, match="PLAN_DIGEST_MISMATCH"):
        sp.verify_plan(changed, expect_fixture=True)


def test_only_the_third_pilot_approval_is_open() -> None:
    assert sp.OPEN_APPROVALS == frozenset({"RH_SOLANA_STREAM_PAPER_PILOT_03"})
    assert sp.approval_id_for("RH_SOLANA_STREAM_PAPER_PILOT_03", simulated=False)
    for used in ("RH_SOLANA_STREAM_PAPER_PILOT_01", "RH_SOLANA_STREAM_PAPER_PILOT_02"):
        assert used in RETIRED_APPROVALS
        with pytest.raises(sp.PilotRefused, match="APPROVAL_CONSUMED"):
            sp.approval_id_for(used, simulated=False)
    with pytest.raises(sp.PilotRefused, match="APPROVAL_NOT_OPEN_IN_CODE"):
        sp.approval_id_for("RH_SOLANA_STREAM_PAPER_PILOT_04", simulated=False)
    for other in ("RH_SOLANA_STREAM_PROBE_02", "FIXTURE_X", "RH_SOLANA_CONTINUOUS_PILOT_05"):
        with pytest.raises(sp.PilotRefused):
            sp.approval_id_for(other, simulated=False)
    for retired in RETIRED_APPROVALS:
        with pytest.raises(sp.PilotRefused):
            sp.approval_id_for(retired, simulated=False)
    assert sp.approval_id_for(APPROVAL, simulated=True) == APPROVAL


def test_the_run_is_a_provider_consumer_and_watched_by_the_watchdog() -> None:
    assert sp.COMMAND_MARKER in watchdog.COMMAND_MARKERS
    listing = (
        "100 1 /usr/bin/python -m src.solana.live.stream_pilot run --plan p\n"
        "200 1 /usr/bin/python -m src.solana.live.stream_pilot plan --out p\n"
    )
    assert process_consumers(300, listing) == [{"pid": 100, "kind": "STREAM_PILOT"}]
    assert "STREAM_PILOT" in CONSUMER_PATTERNS


async def test_the_approval_binds_the_plan_and_its_caps(ledger_db) -> None:  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    info = await sp.approval_record(budget, APPROVAL)
    checked = sp.check_approval(info, plan, code_sha=SHA)
    assert checked["request_limit"] == 13 and checked["credit_limit"] == 321
    assert sorted(checked["methods"]) == [
        "getMultipleAccounts",
        "getSignaturesForAddress",
        "getTokenLargestAccounts",
        "getTransaction",
        "websocket",
    ]
    assert checked["provenance"]["paper"] == plan["paper"]
    with pytest.raises(sp.PilotRefused, match="APPROVAL_BINDING_MISMATCH"):
        sp.check_approval(info, plan, code_sha="b" * 40)


# -- fakes on a virtual clock ----------------------------------------------------------


def _since(clock: Clock, start: datetime) -> float:
    return (clock() - start).total_seconds()


STEP_SECONDS = 0.5  # virtual seconds per real step: reads finish within one or two


async def _step(clock: Clock) -> None:
    await asyncio.sleep(0.004)
    clock.move(seconds=STEP_SECONDS)


class Discovery:
    """PumpPortal: the acknowledgement, then each claim once the clock reaches it."""

    def __init__(self, clock: Clock, start: datetime, claims: list[tuple[float, str]]) -> None:
        self.clock, self.start, self.claims = clock, start, list(claims)
        self.urls: list[str] = []
        self.sent: list[str] = []
        self.closed = False
        self.acked = False
        self.refuse = False

    async def connect(self, url: str, *, timeout_seconds: float) -> "Discovery":
        self.urls.append(url)
        if self.refuse:
            raise WsClosed("handshake")
        return self

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if not self.acked:
            self.acked = True
            return json.dumps({"message": "Successfully subscribed to token creation events."})
        if not self.claims:
            await asyncio.Event().wait()  # no further claim: silent until closed
        seconds, frame = self.claims.pop(0)
        for _ in range(1_000_000):  # the virtual clock reaches the claim's second
            if _since(self.clock, self.start) >= seconds:
                break
            await asyncio.sleep(0.002)
        return frame

    async def close(self) -> None:
        self.closed = True


class Helius:
    """The stream: answers every (un)subscription first, in order; then the
    scripted notifications at their virtual second (a notification for a
    curve without a confirmed subscription is never sent); then quiet ticks."""

    def __init__(
        self,
        clock: Clock,
        start: datetime,
        script: list[tuple[float, str, str, dict[str, Any]]],
        *,
        refuse_subscription: bool = False,
        tick_seconds: float = 10.0,
    ) -> None:
        self.clock, self.start, self.script = clock, start, list(script)
        self.refuse, self.tick = refuse_subscription, tick_seconds
        self.urls: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.answered = 0
        self.subs: dict[tuple[str, str], int] = {}
        self.curves: dict[str, str] = {}
        self.closed = False

    async def connect(self, url: str, *, timeout_seconds: float) -> "Helius":
        self.urls.append(url)
        return self

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    def _answer(self) -> str:
        request = self.sent[self.answered]
        self.answered += 1
        ident, method = request["id"], request["method"]
        if method.endswith("Unsubscribe"):
            return json.dumps({"jsonrpc": "2.0", "id": ident, "result": True})
        if self.refuse:
            return json.dumps({"jsonrpc": "2.0", "id": ident, "error": {"code": -1}})
        kind = "logs" if method == "logsSubscribe" else "account"
        target = request["params"][0]["mentions"][0] if kind == "logs" else request["params"][0]
        self.subs[(target, kind)] = 500 + ident
        return json.dumps({"jsonrpc": "2.0", "id": ident, "result": 500 + ident})

    async def recv(self) -> str:
        await asyncio.sleep(0.001)
        while True:
            if self.answered < len(self.sent):
                return self._answer()
            if not self.script:
                await _step(self.clock)
                if _since(self.clock, self.start) % self.tick < STEP_SECONDS:
                    return json.dumps({"jsonrpc": "2.0", "method": "tick", "params": {}})
                continue
            seconds, curve, kind, result = self.script[0]
            if _since(self.clock, self.start) < seconds:
                await _step(self.clock)
                continue
            self.script.pop(0)
            sub = self.subs.get((curve, kind))
            if sub is None:
                continue
            method = "logsNotification" if kind == "logs" else "accountNotification"
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": method,
                    "params": {"subscription": sub, "result": result},
                }
            )

    async def close(self) -> None:
        self.closed = True


class Node:
    """SYNTHETIC node: transactions by signature, listings by (before, until)."""

    def __init__(
        self,
        clock: Clock,
        answers: dict[str, dict[str, Any]],
        listings: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        market: "Market | None" = None,
    ) -> None:
        self.clock, self.answers, self.listings = clock, answers, listings or {}
        self.market = market
        self.methods: list[str] = []
        self.sent: list[str] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        self.methods.append(request["method"])
        date = email.utils.format_datetime(self.clock(), usegmt=True)
        if request["method"] in ("getMultipleAccounts", "getTokenLargestAccounts"):
            assert self.market is not None
            subject, options = request["params"]
            assert options["commitment"] == "confirmed"
            self.sent.append(request["method"])
            result = self.market.read(request["method"], subject, self.clock())
            data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            return HttpReply(200, data, {"date": date}, (("date", date),))
        if request["method"] == "getSignaturesForAddress":
            address, options = request["params"]
            assert options["commitment"] == "finalized" and options["limit"] == 100
            self.sent.append(f"listing:{address}")
            result: Any = self.listings.get((options.get("before"), options.get("until")), [])
        else:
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
    spec = sp.pilot_approval(
        plan,
        approval_id=APPROVAL,
        code_sha=SHA,
        starts_at=clock() - timedelta(minutes=5),
        ends_at=clock() + timedelta(minutes=40),
        issued_by="test",
    )
    await budget.issue(spec)
    await budget.activate(APPROVAL, actor="test")


def _claim(curve: Curve, creation: Trade) -> str:
    return json.dumps(
        {
            "txType": "create",
            "signature": creation.signature,
            "mint": curve.mint,
            "traderPublicKey": curve.launch(creation, NOW).creator,
            "bondingCurveKey": curve.curve,
            "pool": "pump",
            "name": "synthetic",
            "symbol": "SYN",
            "vSolInBondingCurve": creation.post[0] / 10**9,
        }
    )


async def _run(
    budget: SharedBudget,
    plan: dict[str, Any],
    clock: Clock,
    tmp_path: Path,
    discovery: Any,
    helius: Any,
    node: Node,
    *,
    run_seconds: float = 600,
) -> dict[str, Any]:
    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    return await sp.run_live(
        _Ctx(budget),
        plan,
        approval_id=APPROVAL,
        simulated=True,
        environ=_environ(tmp_path),
        identity_file=None,
        inner=node,
        ws_ports=(discovery, helius),
        exclusivity_check=lambda: True,
        lock_factory=_no_lock,
        clock=clock,
        monotonic=clock.monotonic,
        sleep=sleep,
        run_seconds=run_seconds,
    )


class Market:
    """v2, post-launch: A rises steadily from its launch on (standard, authority
    revoked, spread holders), B keeps its mint authority, C never trades (too
    little liquidity), H is a launch an earlier run detected (the plan's
    history; its accounts are gone). Nothing is subscribed at detection: the
    screen at A's age floor chooses A, a holder read confirms it, and only
    then is A followed, its history before that UNKNOWN."""

    def __init__(self, start: datetime) -> None:
        self.start = start
        self.a, self.b, self.c, self.h = (Curve(n) for n in ("run-a", "run-b", "run-c", "run-h"))
        t = lambda s: start + timedelta(seconds=s)  # noqa: E731
        self.creations = {
            "a": self.a.trade(t(0.5), trader="creator", label="run-a-create"),
            "b": self.b.trade(t(1.5), trader="creator", label="run-b-create"),
            "c": self.c.trade(t(2.5), trader="creator", label="run-c-create"),
            "h": self.h.trade(t(-900), trader="creator", label="run-h-create"),
        }
        self.claims = [
            (1.0, _claim(self.a, self.creations["a"])),
            (2.0, _claim(self.b, self.creations["b"])),
            (3.0, _claim(self.c, self.creations["c"])),
        ]
        self.history = [
            {
                **vars(self.h.launch(self.creations["h"], t(-899))),
                "v_sol_at_detection": "30.3",
            }
        ]
        self.states: dict[str, list[tuple[float, tuple[int, int]]]] = {
            curve.mint: [(-1e9, curve.state)] for curve in (self.a, self.b, self.c)
        }
        script: list[tuple[float, str, str, dict[str, Any]]] = []
        for i in range(110):  # A: buys from seven traders, one sell in six
            seconds = 4 + 5 * i
            buy = i % 6 != 5
            trade = self.a.trade(
                t(seconds - 0.4),
                trader=f"t{i % 7}",
                buy=buy,
                amount=200_000_000 + 7_000_000 * i if buy else 2_000_000_000_000,
            )
            self.states[self.a.mint].append((seconds - 0.4, trade.post))
            script.append((seconds, self.a.curve, "logs", trade.note()))
        for i in range(40):  # B: busy too, but its mint can still be inflated
            seconds = 5 + 6 * i
            trade = self.b.trade(t(seconds - 0.4), trader=f"b{i % 5}", amount=400_000_000)
            self.states[self.b.mint].append((seconds - 0.4, trade.post))
            script.append((seconds, self.b.curve, "logs", trade.note()))
        script.sort(key=lambda item: item[0])
        self.script = script
        self.answers: dict[str, dict[str, Any]] = {}  # v2: no creation reads

    def state(self, mint: str, now: datetime) -> tuple[int, int]:
        seconds = (now - self.start).total_seconds()
        return [state for at, state in self.states[mint] if at <= seconds][-1]

    def read(self, method: str, subject: Any, now: datetime) -> dict[str, Any]:
        slot = 5_000 + int((now - self.start).total_seconds())
        curves = {c.mint: c for c in (self.a, self.b, self.c)}
        if method == "getTokenLargestAccounts":
            curve = curves[subject]
            vault = self.state(subject, now)[1] - REAL_TOKEN_OFFSET
            rows = [{"address": ata(curve.curve, subject), "amount": str(vault)}]
            rows += [
                {"address": ata(key(f"holder-{i}"), subject), "amount": str(10**13)}
                for i in range(1, 10)
            ]
            return {"context": {"slot": slot}, "value": rows}
        value: list[Any] = []
        for address in subject:
            mint = next((c for c in curves.values() if address == c.mint), None)
            curve = next((c for c in curves.values() if address == c.curve), None)
            if mint is not None:
                owned = mint_account(authority=mint.mint if mint is self.b else None)
                value.append({**owned, "data": [owned["data"], "base64"]})
            elif curve is not None:
                data = _account(self.state(curve.mint, now))
                value.append(
                    {
                        "owner": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
                        "lamports": 1,
                        "data": [data, "base64"],
                    }
                )
            else:
                value.append(None)  # the history launch: its accounts are gone
        return {"context": {"slot": slot}, "value": value}


async def test_a_simulated_run_selects_after_launch_follows_and_feeds_the_agents(
    ledger_db,  # noqa: F811
    tmp_path,
) -> None:
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    market = Market(NOW)
    plan = sp.build_plan(
        run_id="00000000-0000-4000-8000-000000000101", fixture=True, history=market.history
    )
    await _approved(budget, plan, clock)
    discovery = Discovery(clock, NOW, market.claims)
    helius = Helius(clock, NOW, market.script)
    node = Node(clock, market.answers, market=market)
    out = await _run(budget, plan, clock, tmp_path, discovery, helius, node)
    outcome: sp.PilotOutcome = out["outcome"]
    feed: pf.PilotFeed = out["feed"]
    # discovery: one free connection, the new-token subscription only
    assert len(discovery.urls) == 1 and discovery.sent == ['{"method":"subscribeNewToken"}']
    assert outcome.discovery["detected:POOLED"] == 3
    # one Helius connection; nothing subscribed at detection, only the chosen curve
    assert len(helius.urls) == 1
    methods = [(r["method"], r["params"][0]) for r in helius.sent]
    a = market.a.curve
    assert methods[:2] == [("logsSubscribe", {"mentions": [a]}), ("accountSubscribe", a)]
    assert all(m.endswith("Unsubscribe") or p in ({"mentions": [a]}, a) for m, p in methods)
    # the reads: screens and one holder read, no creation or signature read
    assert set(node.methods) <= {"getMultipleAccounts", "getTokenLargestAccounts"}
    assert node.methods.count("getTokenLargestAccounts") == 1
    assert node.methods.count("getMultipleAccounts") <= pf.MAX_SCREEN_READS
    selection = feed.selection_report()
    states = {m: c.state for m, c in feed.pool.items()}
    assert states[market.a.mint] == "FOLLOWED"
    assert states[market.b.mint] == "REJECTED:MINT_AUTHORITY_PRESENT"
    assert selection["by_origin"] == {"HISTORY": 1, "RUN": 3}
    # v2: one paced first screen reads history and run launches together
    first = selection["screens"][0]
    assert feed.last_screen_requested is not None
    assert (feed.last_screen_requested - feed.started_at).total_seconds() >= pf.FIRST_SCREEN_SECONDS
    assert first["judged"][market.h.mint] == {"code": "MINT_NOT_FOUND"}  # history: gone
    assert states[market.h.mint] == "REJECTED:MINT_NOT_FOUND"
    chosen = next(s for s in selection["screens"] if s["chosen"])
    assert chosen["chosen"] == market.a.mint and chosen is first
    assert chosen["judged"][market.c.mint]["code"] == "LIQUIDITY_BELOW_MIN"
    assert chosen["judged"][market.a.mint]["baseline"]["basis"] == "PROVIDER_STATED"
    # the follow: post-launch, its history before the subscription UNKNOWN
    (follow,) = feed.follows.values()
    assert follow.launch.mint == market.a.mint
    assert follow.join["status"] == "POST_LAUNCH"
    assert follow.join["history_before_subscription"] == "UNKNOWN"
    assert follow.security["holders"]["status"] == "DECODED"
    assert outcome.summary()["reserved_credits"] <= sp.MAX_RESERVED_CREDITS
    assert outcome.messages <= sp.MAX_MESSAGES and outcome.bytes < sp.MAX_BYTES
    assert out["approval_state_after"] == ApprovalState.CONSUMED
    # the result: replayable, and through all ten roles and the virtual book
    document = json.loads(
        json.dumps(sp.result_document(plan, outcome, feed, approval_id=APPROVAL), default=str)
    )
    assert document["trade_release"] == "NOT_GRANTED" and document["executions"] == 0
    assert sp.replay_check(document)["equivalent"]
    evaluation = streampaper.evaluate(document)
    roles = evaluation["roles"]
    assert roles["present"] == sorted(streampaper.ROLES)
    assert roles["evaluated_instants"] == sum(1 for i in document["instants"] if i["eligible"])
    assert roles["evaluated_instants"] > 0
    assert evaluation["security"]["instants"]["verified"] > 0
    assert set(evaluation["hypotheses"]) == set(streampaper.HYPOTHESES)
    assert evaluation["executions_forwarded"] == 0
    assert evaluation["trade_release"] == "NOT_GRANTED"
    # the approval ran once
    with pytest.raises(sp.PilotRefused, match="APPROVAL_CONSUMED"):
        await _run(budget, plan, clock, tmp_path, Discovery(clock, NOW, []), helius, node)


async def test_a_failed_discovery_never_contacts_helius(ledger_db, tmp_path) -> None:  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    discovery = Discovery(clock, NOW, [])
    discovery.refuse = True
    helius, node = Helius(clock, NOW, []), Node(clock, {})
    out = await _run(budget, plan, clock, tmp_path, discovery, helius, node)
    outcome = out["outcome"]
    assert outcome.stop_reason == "DISCOVERY_FAILED:WsClosed"
    assert helius.urls == [] and node.methods == [] and not outcome.ws_reserved
    assert out["feed"] is None
    assert out["approval_state_after"] == ApprovalState.REVOKED


async def test_a_refused_subscription_stops_and_locks(ledger_db, tmp_path) -> None:  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    market = Market(NOW)
    helius = Helius(clock, NOW, market.script, refuse_subscription=True)
    node = Node(clock, market.answers, market=market)
    out = await _run(
        budget, plan, clock, tmp_path, Discovery(clock, NOW, market.claims), helius, node
    )
    outcome = out["outcome"]
    # v2: the refusal comes at the chosen curve's follow, after the selection reads
    assert outcome.stop_reason == "SUBSCRIBE_REFUSED"
    assert node.methods[-1] == "getTokenLargestAccounts"
    assert out["approval_state_after"] == ApprovalState.REVOKED
    assert outcome.summary()["reserved_credits"] == sp.WS_RESERVED_CREDITS + 10 * len(node.methods)


def test_the_message_and_byte_meter() -> None:
    outcome = sp.PilotOutcome()
    meter = sp._Meter(outcome)
    for _ in range(sp.MAX_MESSAGES - 1):
        meter.count("{}", NOW)
    assert meter.exhausted() is None
    meter.count("{}", NOW)
    assert meter.exhausted() == "MESSAGE_CAP"
    big = sp.PilotOutcome()
    meter = sp._Meter(big)
    meter.count("x" * (sp.MAX_BYTES - sp.MAX_FRAME_BYTES), NOW)
    assert meter.exhausted() == "BYTE_CAP"


def test_a_claim_outside_the_new_token_kind_is_not_followed() -> None:
    from collections import Counter

    counts: Counter[str] = Counter()
    curve = Curve("claims")
    creation = curve.trade(NOW, trader="creator", label="claims-create")
    launch = sp.launch_of(_claim(curve, creation), NOW, counts)
    assert launch is not None and launch.curve == curve.curve
    assert launch.creation_signature == creation.signature
    wrong = json.loads(_claim(curve, creation))
    wrong["bondingCurveKey"] = Curve("other").curve
    assert sp.launch_of(json.dumps(wrong), NOW, counts) is None
    assert sp.launch_of("not json", NOW, counts) is None


def test_the_cli_refuses_a_live_run_without_both_confirmations(tmp_path) -> None:
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(sp.build_plan()))
    code = asyncio.run(
        sp.run(
            [
                "run",
                "--plan",
                str(plan_path),
                "--approval-id",
                "RH_SOLANA_STREAM_PAPER_PILOT_01",
                "--identity-file",
                str(tmp_path / "id"),
                "--out",
                str(tmp_path / "out.json"),
                "--stated-utc",
                "2026-12-18T10:00:00Z",
                "--clock-source",
                "test",
                "--operator",
                "test",
            ],
            {"DATABASE_URL": "postgresql+asyncpg://nobody@localhost/none"},
        )
    )
    assert code == sp.REFUSED
