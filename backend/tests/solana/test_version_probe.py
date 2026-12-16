"""The one-time transaction-version diagnostic: offline counter-tests only.

Every provider here is SYNTHETIC: an in-process JSON-RPC answerer behind the
real `GuardedTransport` → `RpcClient` → `HeliusProviderPort` path. No socket is
opened. The ledger is a throwaway SQLite file (or PostgreSQL schema).
"""

import email.utils
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.solana.address import b58encode
from src.solana.live import calibration as cal
from src.solana.live import version_probe as vp
from src.solana.live import watchdog
from src.solana.live.rpc import HttpReply
from src.solana.providerbudget.ledger import ApprovalState, SharedBudget
from src.solana.wallets.live import CONSUMER_PATTERNS, process_consumers
from tests.solana.test_cost_calibration import PLAN, _ledger, _no_lock  # noqa: F401
from tests.solana.test_provider_budget import Clock, ledger_db  # noqa: F401

SHA = "a" * 40
APPROVAL = "FIXTURE_VERSION_PROBE"
NOW = datetime.now(UTC).replace(microsecond=0)
REFUSAL_V1 = (
    "Transaction version (1) is not supported by the requesting client. Please try the "
    'request again with the following configuration parameter: "maxSupportedTransactionVersion": 1'
)


def _signature(label: str) -> str:
    return b58encode(hashlib.sha512(label.encode()).digest())


REFUSED_SIG = _signature("refused-in-pilot03")


def _trades(count: int = 10) -> list[dict[str, Any]]:
    return [
        {
            "signature": _signature(f"trade-{index}"),
            "side": "BUY",
            "trader": "T",
            "mint": "M",
            "base_raw": "1",
            "quote_raw": "2",
            "slot": index,
        }
        for index in range(count)
    ]


def _plan(**changes: Any) -> dict[str, Any]:
    return vp.build_plan(
        REFUSED_SIG,
        _trades(),
        run_id="00000000-0000-4000-8000-000000000002",
        fixture=True,
        **changes,
    )


class FakeNode:
    """SYNTHETIC node: transactions of the version given per signature; a
    request below that version is refused with -32015 as Agave words it."""

    def __init__(
        self,
        clock: Callable[[], datetime],
        versions: dict[str, Any],
        faults: list[str | None] | None = None,
    ) -> None:
        self.clock = clock
        self.versions = versions
        self.faults = list(faults or [])
        self.sent: list[tuple[str, int]] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        signature, options = request["params"]
        allowed = options["maxSupportedTransactionVersion"]
        self.sent.append((signature, allowed))
        date = email.utils.format_datetime(self.clock(), usegmt=True)
        headers = {"date": date, "content-type": "application/json"}
        fault = self.faults.pop(0) if self.faults else None
        if fault == "429":
            return HttpReply(429, b"{}", headers, (("date", date),))
        version = self.versions.get(signature, 0)
        number = -1 if version == "legacy" else version
        if number > allowed:
            message = REFUSAL_V1.replace("(1)", f"({number})").replace(": 1", f": {number}")
            answer: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32015, "message": message},
            }
        else:
            answer = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {
                    "slot": 7,
                    "version": version,
                    "transaction": {"signatures": [signature], "message": {"accountKeys": []}},
                    "meta": {"err": None},
                },
            }
        data = json.dumps(answer).encode()
        return HttpReply(200, data, headers, (("date", date), ("content-type", "application/json")))


class _Ctx:
    def __init__(self, budget: SharedBudget) -> None:
        self.budget, self.engine = budget, None


def _environ(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    return {cal.CODE_SHA_ENV: SHA, vp.STATE_DIR_ENV: str(state)}


async def _approved(budget: SharedBudget, plan: dict[str, Any], clock: Clock) -> None:
    spec = vp.probe_approval(
        plan,
        approval_id=APPROVAL,
        code_sha=SHA,
        starts_at=clock() - timedelta(minutes=5),
        ends_at=clock() + timedelta(hours=1),
        issued_by="test",
    )
    await budget.issue(spec)
    await budget.activate(APPROVAL, actor="test")


async def _run(budget, plan, inner, clock, tmp_path, slept=None):
    async def sleep(seconds: float) -> None:
        if slept is not None:
            slept.append(seconds)

    return await vp.run_live(
        _Ctx(budget),
        plan,
        approval_id=APPROVAL,
        simulated=True,
        environ=_environ(tmp_path),
        identity_file=None,
        inner=inner,
        exclusivity_check=lambda: True,
        lock_factory=_no_lock,
        clock=clock,
        sleep=sleep,
    )


# -- the plan ------------------------------------------------------------------------


def test_the_plan_asks_the_refused_signature_twice_then_four_logged_trades():
    plan = _plan()
    purposes = [(p["purpose"], p["max_supported_version"]) for p in plan["probes"]]
    assert purposes == [
        ("REPRODUCE_REFUSAL", 0),
        ("CAPTURE_FORMAT", 1),
        *[("TRADE_CROSS_CHECK", 1)] * 4,
    ]
    assert plan["probes"][0]["signature"] == plan["probes"][1]["signature"] == REFUSED_SIG
    assert vp.verify_plan(plan, expect_fixture=True)["requests"] == vp.MAX_REQUESTS == 6
    assert len(plan["probes"]) * vp.RESERVED_PER_REQUEST == vp.MAX_RESERVED_CREDITS == 60
    # seeded, not random: the same evidence gives the same plan
    assert _plan()["digest"] == plan["digest"]
    # every cross-check carries the values the logs recorded
    assert all("logged" in p for p in plan["probes"][2:])


def _resealed(plan: dict[str, Any]) -> dict[str, Any]:
    body = {key: value for key, value in plan.items() if key != "digest"}
    return {**body, "digest": vp._digest(body)}


@pytest.mark.parametrize(
    "change, code",
    [
        (
            lambda p: p["probes"].append(dict(p["probes"][2], signature=_signature("x"))),
            "PLAN_EXCEEDS_LIMITS",
        ),
        (lambda p: p["probes"][0].update(max_supported_version=1), "PLAN_PROBE_VERSION"),
        (lambda p: p["probes"][2].update(max_supported_version=2), "PLAN_PROBE_VERSION"),
        (
            lambda p: p["probes"][3].update(signature=p["probes"][2]["signature"]),
            "PLAN_PROBES_NOT_DISTINCT",
        ),
        (lambda p: p.update(method="getSignaturesForAddress"), "PLAN_METHOD"),
        (lambda p: p["limits"].update(retries=1), "PLAN_LIMITS_CHANGED"),
    ],
)
def test_a_plan_beyond_its_limits_is_refused_even_when_resealed(change, code):
    plan = _plan()
    change(plan)
    with pytest.raises(vp.ProbeRefused) as refused:
        vp.verify_plan(plan, expect_fixture=True)
    assert refused.value.code == "PLAN_DIGEST_MISMATCH"
    with pytest.raises(vp.ProbeRefused) as refused:
        vp.verify_plan(_resealed(plan), expect_fixture=True)
    assert refused.value.code == code


def test_too_few_logged_trades_refuse_the_plan_rather_than_discover_more():
    with pytest.raises(vp.ProbeRefused, match="PLAN_NOT_ENOUGH_KNOWN_TRADES"):
        vp.build_plan(REFUSED_SIG, _trades(3), fixture=True)


def test_the_approval_ids_are_pinned():
    assert vp.approval_id_for("RH_SOLANA_VERSION_PROBE_01", simulated=False)
    for bad in ("RH_SOLANA_COST_CALIBRATION_02", "FIXTURE_X", "RH_SOLANA_CONTINUOUS_PILOT_04"):
        with pytest.raises(vp.ProbeRefused):
            vp.approval_id_for(bad, simulated=False)


def test_the_run_is_a_provider_consumer_and_watched_by_the_watchdog():
    assert vp.COMMAND_MARKER in watchdog.COMMAND_MARKERS
    listing = (
        "100 1 /usr/bin/python -m src.solana.live.version_probe run --plan p\n"
        "200 1 /usr/bin/python -m src.solana.live.version_probe plan --out p\n"
        "300 1 zsh\n"
    )
    found = process_consumers(300, listing)
    assert found == [{"pid": 100, "kind": "VERSION_PROBE"}]
    assert "VERSION_PROBE" in CONSUMER_PATTERNS


# -- the approval and the run --------------------------------------------------------


async def test_the_approval_binds_the_plan_and_its_six_requests(ledger_db):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    info = await vp.approval_record(budget, APPROVAL)
    checked = vp.check_approval(info, plan, code_sha=SHA)
    assert checked["request_limit"] == 6 and checked["credit_limit"] == 60
    assert checked["methods"] == ["getTransaction"]
    assert checked["scope"] == vp.SCOPE
    with pytest.raises(vp.ProbeRefused, match="APPROVAL_BINDING_MISMATCH"):
        vp.check_approval(info, plan, code_sha="b" * 40)
    other = vp.build_plan(REFUSED_SIG, _trades(12)[2:], fixture=True)
    with pytest.raises(vp.ProbeRefused, match="APPROVAL_BINDING_MISMATCH"):
        vp.check_approval(info, other, code_sha=SHA)


async def test_the_run_names_the_refused_version_and_captures_the_answer(ledger_db, tmp_path):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    trades = [p["signature"] for p in plan["probes"][2:]]
    versions = {REFUSED_SIG: 1, trades[0]: 1, trades[1]: 0, trades[2]: "legacy", trades[3]: 1}
    inner = FakeNode(clock, versions)
    slept: list[float] = []
    out = await _run(budget, plan, inner, clock, tmp_path, slept)
    result = out["result"]
    assert result.stop_reason is None and result.sent == 6 and result.reserved == 6
    first, second, *rest = result.probes
    assert (first.outcome, first.refused_version) == ("REFUSED", 1)
    assert (second.outcome, second.answer_version) == ("ANSWERED", 1)
    assert [item.answer_version for item in rest] == [1, 0, "legacy", 1]
    assert inner.sent[0] == (REFUSED_SIG, 0) and inner.sent[1] == (REFUSED_SIG, 1)
    # at most one request per second: five waits between six requests
    assert len(slept) >= 5 and all(0 < wait <= vp.MIN_SPACING_SECONDS for wait in slept)
    assert out["approval_state_after"] == ApprovalState.CONSUMED
    assert result.summary()["reserved_credits"] == 60
    # the run happens once: the approval is consumed
    with pytest.raises(vp.ProbeRefused, match="APPROVAL_CONSUMED"):
        await _run(budget, plan, inner, clock, tmp_path)
    assert len(inner.sent) == 6


async def test_a_429_halts_and_locks_with_nothing_retried(ledger_db, tmp_path):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    inner = FakeNode(clock, {REFUSED_SIG: 1}, faults=[None, "429"])
    out = await _run(budget, plan, inner, clock, tmp_path)
    result = out["result"]
    assert result.halted and result.stop_reason == "PROVIDER_RATE_LIMITED"
    assert len(inner.sent) == 2 and result.sent == 2
    assert out["approval_state_after"] == ApprovalState.REVOKED


async def test_an_unexpected_answer_stops_and_locks(ledger_db, tmp_path):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    # a version-2 transaction at version 1 is a refusal the plan accepts and
    # records; a missing transaction is not expected and stops the run
    inner = FakeNode(clock, {REFUSED_SIG: 2})

    async def missing(url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        inner.sent.append((request["params"][0], 1))
        date = email.utils.format_datetime(clock(), usegmt=True)
        data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": None}).encode()
        return HttpReply(200, data, {"date": date}, (("date", date),))

    original = inner.post
    calls = [0]

    async def post(url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        calls[0] += 1
        if calls[0] == 3:
            return await missing(url, body, timeout_seconds=timeout_seconds)
        return await original(url, body, timeout_seconds=timeout_seconds)

    inner.post = post  # type: ignore[method-assign]
    out = await _run(budget, plan, inner, clock, tmp_path)
    result = out["result"]
    assert [item.outcome for item in result.probes] == ["REFUSED", "REFUSED", "NOT_FOUND"]
    assert result.probes[1].refused_version == 2
    assert result.stop_reason == "UNEXPECTED:NOT_FOUND"
    assert len(inner.sent) == 3
    assert out["approval_state_after"] == ApprovalState.REVOKED


async def test_a_real_run_needs_its_watchdog_and_no_simulation_hooks(ledger_db, tmp_path):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    with pytest.raises(vp.ProbeRefused, match="SIMULATION_HOOKS_ON_A_REAL_RUN"):
        await vp.run_live(
            _Ctx(budget),
            plan,
            approval_id=APPROVAL,
            simulated=False,
            environ=_environ(tmp_path),
            identity_file=None,
            inner=FakeNode(clock, {}),
        )
