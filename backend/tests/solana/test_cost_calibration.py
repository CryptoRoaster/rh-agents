"""The one-time cost calibration: isolated counter-tests, offline only.

Every provider here is SYNTHETIC: an in-process JSON-RPC answerer behind the
real `GuardedTransport` → `RpcClient` → `HeliusProviderPort` path. No socket is
opened and `src.solana.live.net` is never imported. The ledger is a throwaway
SQLite file (or a throwaway PostgreSQL schema with TEST_DATABASE_URL).
"""

import contextlib
import email.utils
import hashlib
import json
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.solana.address import b58encode
from src.solana.live import calibration as cal
from src.solana.live import watchdog
from src.solana.live.costs import HELIUS_RESERVED_CREDITS
from src.solana.live.deadlines import RunDeadlines
from src.solana.live.rpc import HttpReply
from src.solana.providerbudget.ledger import (
    RETIRED_APPROVALS,
    ApprovalState,
    BillingPeriodSpec,
    LedgerPlan,
    SharedBudget,
    init_ledger,
)
from src.solana.wallets.helius import GuardedTransport, HeliusEndpoint, HeliusProviderPort
from src.solana.wallets.live import CONSUMER_PATTERNS, process_consumers
from tests.solana.test_provider_budget import Clock, ledger_db  # noqa: F401

SHA = "a" * 40
APPROVAL = "FIXTURE_COST_CALIBRATION"
NOW = datetime.now(UTC).replace(microsecond=0)
PLAN = LedgerPlan(
    day_reserved_limit=5_000,
    month_reserved_limit=20_000,
    consumer_day_limits={"DISCOVERY": 2_000, "MONITORING": 1_000},
)


def _period(now: datetime) -> BillingPeriodSpec:
    return BillingPeriodSpec(
        provider="HELIUS_FREE",
        period_id="test-period",
        starts_at=now - timedelta(days=5),
        ends_at=now + timedelta(days=25),
        provider_plan_credits=1_000_000,
        reserved_limit=20_000,
        provenance={"test": True},
    )


def _signature(label: str) -> str:
    return b58encode(hashlib.sha512(label.encode()).digest())


def _address(label: str) -> str:
    return b58encode(hashlib.sha256(label.encode()).digest())


def _plan(per_method: int = 3, **changes: Any) -> dict[str, Any]:
    signatures = [_signature(f"sig-{index}") for index in range(60)]
    addresses = [_address(f"curve-{index}") for index in range(60)]
    return cal.build_plan(
        signatures,
        addresses,
        per_method=per_method,
        run_id="00000000-0000-4000-8000-000000000001",
        fixture=True,
        **changes,
    )


class FakeHelius:
    """SYNTHETIC JSON-RPC answers; faults queued per method (429, 500, -32015, null, nodate)."""

    def __init__(
        self, clock: Callable[[], datetime], faults: dict[str, list[str | None]] | None = None
    ):
        self.clock = clock
        self.faults = {key: list(value) for key, value in (faults or {}).items()}
        self.sent: list[str] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        method, params = request["method"], request["params"]
        self.sent.append(method)
        date = email.utils.format_datetime(self.clock(), usegmt=True)
        headers = {"date": date, "content-type": "application/json"}
        fault = self.faults.get(method, []).pop(0) if self.faults.get(method) else None
        if fault == "429":
            return HttpReply(429, b"{}", headers, (("date", date),))
        if fault == "500":
            return HttpReply(500, b"{}", headers, (("date", date),))
        if fault == "-32015":
            answer: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32015, "message": "SYNTHETIC unsupported version"},
            }
        elif fault == "null":
            answer = {"jsonrpc": "2.0", "id": request["id"], "result": None}
        elif method == "getTransaction":
            answer = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {
                    "slot": 1,
                    "transaction": {"signatures": [params[0]], "message": {}},
                    "meta": {},
                },
            }
        else:
            answer = {"jsonrpc": "2.0", "id": request["id"], "result": []}
        data = json.dumps(answer).encode()
        if fault == "nodate":  # SYNTHETIC: an answer without an HTTP Date, as Helius sent one
            plain = {"content-type": "application/json"}
            return HttpReply(200, data, plain, (("content-type", "application/json"),))
        return HttpReply(200, data, headers, (("date", date), ("content-type", "application/json")))


async def _ledger(create: Callable[[], Any], clock: Clock) -> SharedBudget:
    sessions = await create()
    ledger_id = await init_ledger(
        sessions, label="calibration-test", now=clock(), plan=PLAN, periods=[_period(clock())]
    )
    return SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )


async def _approved(
    budget: SharedBudget, plan: dict[str, Any], clock: Clock, **changes: Any
) -> None:
    spec = cal.calibration_approval(
        plan,
        approval_id=APPROVAL,
        code_sha=SHA,
        starts_at=clock() - timedelta(minutes=5),
        ends_at=clock() + timedelta(hours=3),
        issued_by="test",
    )
    if changes:
        spec = replace(spec, **changes)
    await budget.issue(spec)
    await budget.activate(APPROVAL, actor="test")


def _port(inner: Any, clock: Clock, gate: Callable[[], str | None], requests: int) -> Any:
    endpoint = HeliusEndpoint("simulated-not-a-key-0000")
    offset = [0.0]

    async def sleep(seconds: float) -> None:
        offset[0] += seconds

    transport = GuardedTransport(inner, endpoint, clock=clock)
    return HeliusProviderPort(
        transport,
        endpoint,
        max_requests=requests,
        duration_seconds=900,
        window_closed=gate,
        sleep=sleep,
        monotonic=lambda: clock.monotonic() + offset[0],
    )


async def _readings(budget: SharedBudget, phase: str, values: list[tuple[int, datetime]]) -> None:
    for credits, at in values:
        await cal.record_reading(
            budget.sessions,
            period_id="test-period",
            approval_id=APPROVAL,
            phase=phase,
            credits=credits,
            as_of=at,
            reader="test-operator",
            source="SYNTHETIC test reading",
            now=at + timedelta(seconds=1),
        )


@contextlib.asynccontextmanager
async def _no_lock(engine: Any, name: str) -> AsyncIterator[None]:
    yield


class _Ctx:
    def __init__(self, budget: SharedBudget) -> None:
        self.budget, self.engine = budget, None


def _environ(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    return {cal.CODE_SHA_ENV: SHA, cal.STATE_DIR_ENV: str(state)}


# -- the plan ------------------------------------------------------------------------


def test_the_plan_holds_both_methods_in_order_within_the_limits():
    plan = _plan(per_method=40)
    assert [block["method"] for block in plan["blocks"]] == list(cal.METHODS)
    assert cal.plan_requests(plan) == 80
    assert cal.verify_plan(plan, expect_fixture=True)["requests"] == 80
    # the same known values give the same plan (seeded order, nothing random)
    assert _plan(per_method=40)["digest"] == plan["digest"]
    # the plan's reservations are the cost model's
    assert all(HELIUS_RESERVED_CREDITS[method] == 10 for method in cal.METHODS)


@pytest.mark.parametrize(
    "change, code",
    [
        (lambda p: p["blocks"][0]["targets"].append(_signature("extra")), "PLAN_DIGEST_MISMATCH"),
        (lambda p: p["blocks"].reverse(), "PLAN_DIGEST_MISMATCH"),
        (lambda p: p["limits"].update(max_requests=200), "PLAN_DIGEST_MISMATCH"),
    ],
)
def test_a_changed_plan_is_refused(change, code):
    plan = _plan()
    change(plan)
    with pytest.raises(cal.CalibrationRefused) as refused:
        cal.verify_plan(plan, expect_fixture=True)
    assert refused.value.code == code


def _resealed(plan: dict[str, Any]) -> dict[str, Any]:
    body = {key: value for key, value in plan.items() if key != "digest"}
    return {**body, "digest": cal._digest(body)}


def test_a_plan_beyond_the_method_or_total_limits_is_refused_even_when_resealed():
    with pytest.raises(cal.CalibrationRefused) as refused:
        _plan(per_method=51)
    assert refused.value.code == "PLAN_EXCEEDS_METHOD_LIMIT"
    plan = _plan(per_method=3)
    plan["blocks"][0]["targets"] = [_signature(f"x{index}") for index in range(51)]
    plan["blocks"][0]["requests"] = 51
    with pytest.raises(cal.CalibrationRefused) as refused:
        cal.verify_plan(_resealed(plan), expect_fixture=True)
    assert refused.value.code == "PLAN_EXCEEDS_METHOD_LIMIT"
    plan = _plan(per_method=3)
    plan["blocks"].reverse()
    with pytest.raises(cal.CalibrationRefused) as refused:
        cal.verify_plan(_resealed(plan), expect_fixture=True)
    assert refused.value.code == "PLAN_BLOCK_ORDER"
    plan = _plan(per_method=3)
    plan["blocks"][1]["targets"][1] = plan["blocks"][1]["targets"][0]
    with pytest.raises(cal.CalibrationRefused) as refused:
        cal.verify_plan(_resealed(plan), expect_fixture=True)
    assert refused.value.code == "PLAN_TARGETS_NOT_DISTINCT"
    with pytest.raises(cal.CalibrationRefused) as refused:
        cal.verify_plan(_plan(), expect_fixture=False)
    assert refused.value.code == "PLAN_FIXTURE_MISMATCH"


def test_too_few_known_targets_refuse_the_plan_rather_than_discover_more():
    with pytest.raises(cal.CalibrationRefused) as refused:
        cal.build_plan([_signature("one")], [_address("one")], per_method=3, fixture=True)
    assert refused.value.code == "PLAN_NOT_ENOUGH_KNOWN_TARGETS"


def test_the_plan_file_is_owner_only_never_in_the_repository_never_overwritten(tmp_path):
    plan = _plan()
    path = cal.save_plan(plan, tmp_path / "plan.json", repository=tmp_path / "repo")
    assert path.stat().st_mode & 0o777 == 0o600
    assert cal.load_plan(path, expect_fixture=True)["digest"] == plan["digest"]
    with pytest.raises(cal.CalibrationRefused, match="PLAN_FILE_EXISTS"):
        cal.save_plan(plan, path)
    (tmp_path / "repo").mkdir()
    with pytest.raises(cal.CalibrationRefused, match="PLAN_FILE_INSIDE_REPOSITORY"):
        cal.save_plan(plan, tmp_path / "repo" / "plan.json", repository=tmp_path / "repo")
    os.chmod(path, 0o644)
    with pytest.raises(cal.CalibrationRefused, match="PLAN_FILE_NOT_PRIVATE"):
        cal.load_plan(path, expect_fixture=True)


# -- the approval --------------------------------------------------------------------


def test_the_approval_ids_are_pinned_and_the_retired_ones_refused():
    assert cal.approval_id_for("RH_SOLANA_COST_CALIBRATION_02", simulated=False)
    for bad in (
        "RH_SOLANA_LIVE_OBSERVATION_05",
        "FIXTURE_X",
        "RH_SOLANA_LIVE_OBSERVATION_04",
        "RH_SOLANA_COST_CALIBRATION_01",  # stopped after its first request, retired
    ):
        with pytest.raises(cal.CalibrationRefused):
            cal.approval_id_for(bad, simulated=False)
    with pytest.raises(cal.CalibrationRefused):
        cal.approval_id_for("RH_SOLANA_COST_CALIBRATION_01", simulated=True)


async def test_one_approval_binds_code_run_plan_methods_and_limits(ledger_db):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock)
    info = await cal.approval_record(budget, APPROVAL)
    checked = cal.check_approval(info, plan, code_sha=SHA)
    assert checked["request_limit"] == 6 and checked["credit_limit"] == 60
    assert checked["max_duration_seconds"] == 3600
    assert checked["provenance"]["run_id"] == plan["run_id"]
    with pytest.raises(cal.CalibrationRefused, match="APPROVAL_BINDING_MISMATCH"):
        cal.check_approval(info, plan, code_sha="b" * 40)
    other = _plan(seed="another-seed")
    with pytest.raises(cal.CalibrationRefused, match="APPROVAL_BINDING_MISMATCH"):
        cal.check_approval(info, other, code_sha=SHA)
    with pytest.raises(cal.CalibrationRefused, match="APPROVAL_LIMITS"):
        cal.check_approval(info, _plan(per_method=4), code_sha=SHA)
    await budget.claim(APPROVAL, run_token="someone-else-token", actor="test")
    info = await cal.approval_record(budget, APPROVAL)
    with pytest.raises(cal.CalibrationRefused, match="APPROVAL_CLAIMED_BY_ANOTHER_RUN"):
        cal.check_approval(info, plan, code_sha=SHA, claim=cal.run_token(plan["run_id"]))


async def test_an_approval_wider_than_the_plan_is_refused(ledger_db):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan()
    await _approved(budget, plan, clock, credit_limit=1_000)
    with pytest.raises(cal.CalibrationRefused, match="APPROVAL_LIMITS"):
        cal.check_approval(await cal.approval_record(budget, APPROVAL), plan, code_sha=SHA)


# -- the block runner ------------------------------------------------------------------


async def _ready(
    create: Any, *, faults: dict[str, list[str | None]] | None = None, per_method: int = 3
):
    clock = Clock(NOW)
    budget = await _ledger(create, clock)
    plan = _plan(per_method=per_method)
    await _approved(budget, plan, clock)
    await budget.claim(APPROVAL, run_token=cal.run_token(plan["run_id"]), actor="test")
    inner = FakeHelius(clock, faults)
    return clock, budget, plan, inner


async def test_a_block_sends_only_its_method_each_request_reserved_first(ledger_db):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db)
    port = _port(inner, clock, lambda: None, 3)
    result = await cal.run_block(
        budget,
        port,
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    assert inner.sent == ["getTransaction"] * 3
    assert (result.reserved, result.sent, result.answered, result.stop_reason) == (3, 3, 3, None)
    blocks = await cal.ledger_blocks(budget.sessions, APPROVAL)
    assert blocks["getTransaction"].sent == 3 and blocks["getTransaction"].open == 0
    assert blocks["getSignaturesForAddress"].reservations == 0
    status = await budget.status()
    consumer = [c for c in status["counters"] if c["kind"] == "CONSUMER_DAY"]
    assert consumer and consumer[0]["key"].endswith(":MONITORING")
    assert consumer[0]["reserved_used"] == 30


async def test_without_the_run_token_nothing_is_reserved_or_sent(ledger_db):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db)
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim="cost-calibration:not-the-run",
        gate=lambda: None,
        clock=clock,
    )
    assert result.stop_reason == "BUDGET:APPROVAL_CLAIMED_BY_ANOTHER_RUN"
    assert inner.sent == [] and result.reserved == 0


async def test_the_first_429_halts_at_once_without_retry(ledger_db):  # noqa: F811
    # the first answered, the second 429
    clock, budget, plan, inner = await _ready(ledger_db, faults={"getTransaction": [None, "429"]})
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    assert inner.sent == ["getTransaction", "getTransaction"]  # the third never
    assert result.halted and result.stop_reason == "PROVIDER_RATE_LIMITED"
    assert result.http_status == {"200": 1, "429": 1}
    blocks = await cal.ledger_blocks(budget.sessions, APPROVAL)
    # the 429 was sent: its reservation stays counted
    assert blocks["getTransaction"].sent == 2 and blocks["getTransaction"].released == 0


async def test_a_429_in_a_live_block_locks_the_approval_for_good(ledger_db, tmp_path):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db, faults={"getTransaction": ["429"]})
    await _readings(
        budget,
        "BEFORE_getTransaction",
        [(100, clock() - timedelta(minutes=10)), (100, clock() - timedelta(minutes=5))],
    )
    out = await cal.run_live_block(
        _Ctx(budget),  # type: ignore[arg-type]
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        simulated=True,
        environ=_environ(tmp_path),
        identity_file=None,
        inner=inner,
        exclusivity_check=lambda: True,
        lock_factory=_no_lock,
        clock=clock,
    )
    assert out["block"]["stop_reason"] == "PROVIDER_RATE_LIMITED"
    assert out["approval_state_after"] == ApprovalState.REVOKED
    assert inner.sent == ["getTransaction"]
    # no resumption: the next block is refused before anything is reserved
    with pytest.raises(cal.CalibrationRefused, match="APPROVAL_REVOKED"):
        await cal.run_live_block(
            _Ctx(budget),  # type: ignore[arg-type]
            plan,
            approval_id=APPROVAL,
            method="getSignaturesForAddress",
            simulated=True,
            environ=_environ(tmp_path),
            identity_file=None,
            inner=inner,
            exclusivity_check=lambda: True,
            lock_factory=_no_lock,
            clock=clock,
        )
    assert inner.sent == ["getTransaction"]


async def test_the_request_limit_holds_before_the_transport(ledger_db):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan(per_method=3)
    # an approval (wrongly) narrower than the plan: the ledger stops the 3rd request
    await _approved(budget, plan, clock, request_limit=2)
    await budget.claim(APPROVAL, run_token=cal.run_token(plan["run_id"]), actor="test")
    inner = FakeHelius(clock)
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    assert result.stop_reason == "BUDGET:APPROVAL_EXHAUSTED"
    assert inner.sent == ["getTransaction"] * 2 and result.reserved == 2


async def test_the_credit_limit_holds_before_the_transport(ledger_db):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    plan = _plan(per_method=3)
    await _approved(budget, plan, clock, credit_limit=25)
    await budget.claim(APPROVAL, run_token=cal.run_token(plan["run_id"]), actor="test")
    inner = FakeHelius(clock)
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    assert result.stop_reason == "BUDGET:APPROVAL_EXHAUSTED"
    assert inner.sent == ["getTransaction"] * 2


async def test_a_closed_gate_reserves_and_sends_nothing(ledger_db):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db)
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: "TIME_LIMIT", 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: "TIME_LIMIT",
        clock=clock,
    )
    assert result.stop_reason == "TIME_LIMIT" and result.reserved == 0 and inner.sent == []


async def test_past_the_approvals_effective_end_the_ledger_refuses(ledger_db):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db)
    clock.move(minutes=61)
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    assert result.stop_reason == "BUDGET:APPROVAL_EXPIRED" and inner.sent == []


def test_the_gate_stops_on_time_stop_file_and_lost_exclusivity(tmp_path):
    mono = [100.0]
    gate = cal.Gate(110.0, tmp_path, lambda: True, rescan_seconds=1.0, monotonic=lambda: mono[0])
    assert gate() is None
    mono[0] = 110.0
    assert gate() == "TIME_LIMIT"
    gate = cal.Gate(200.0, tmp_path, lambda: False, rescan_seconds=1.0, monotonic=lambda: mono[0])
    assert gate() == "EXCLUSIVITY_LOST"
    gate = cal.Gate(200.0, tmp_path, None, monotonic=lambda: mono[0])
    (tmp_path / cal.STOP_FILE).touch()
    assert gate() == "STOP_REQUESTED"
    assert cal.block_deadline(NOW + timedelta(minutes=60), NOW) == cal.BLOCK_SECONDS
    assert cal.block_deadline(NOW + timedelta(seconds=100), NOW) == 70.0
    assert cal.block_deadline(NOW + timedelta(seconds=10), NOW) == 0.0


async def test_failed_requests_count_and_stop_the_block(ledger_db):  # noqa: F811
    clock, budget, plan, inner = await _ready(
        ledger_db, faults={"getSignaturesForAddress": ["500"] * 10}, per_method=10
    )
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 10),
        plan,
        approval_id=APPROVAL,
        method="getSignaturesForAddress",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    assert result.failed == cal.MAX_FAILED_REQUESTS
    assert result.stop_reason == "TOO_MANY_FAILED_REQUESTS"
    assert len(inner.sent) == cal.MAX_FAILED_REQUESTS
    blocks = await cal.ledger_blocks(budget.sessions, APPROVAL)
    assert blocks["getSignaturesForAddress"].sent == cal.MAX_FAILED_REQUESTS  # counted


async def test_unsupported_version_and_null_answers_are_recorded_as_variants(ledger_db):  # noqa: F811
    clock, budget, plan, inner = await _ready(
        ledger_db, faults={"getTransaction": ["-32015", "null"]}
    )
    result = await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    assert (result.unsupported_version, result.not_found, result.answered) == (1, 1, 1)
    assert result.stop_reason is None


# -- order, attribution and the cost decision ----------------------------------------------


async def test_blocks_run_once_in_order_and_only_after_a_clear_attribution(ledger_db, tmp_path):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db)

    def live(method: str) -> Any:
        return cal.run_live_block(
            _Ctx(budget),  # type: ignore[arg-type]
            plan,
            approval_id=APPROVAL,
            method=method,
            simulated=True,
            environ=_environ(tmp_path),
            identity_file=None,
            inner=inner,
            exclusivity_check=lambda: True,
            lock_factory=_no_lock,
            clock=clock,
        )

    with pytest.raises(cal.CalibrationRefused, match="BASELINE_NOT_SETTLED"):
        await live("getTransaction")
    await _readings(
        budget,
        "BEFORE_getTransaction",
        [(100, clock() - timedelta(minutes=10)), (100, clock() - timedelta(minutes=5))],
    )
    with pytest.raises(cal.CalibrationRefused, match="PREVIOUS_BLOCK_NOT_ATTRIBUTED"):
        await live("getSignaturesForAddress")
    out = await live("getTransaction")
    assert out["block"]["sent"] == 3 and out["approval_state_after"] == ApprovalState.ACTIVE
    with pytest.raises(cal.CalibrationRefused, match="BLOCK_ALREADY_RUN"):
        await live("getTransaction")
    # elapsed time alone proves nothing: one reading after the block is not settled
    clock.move(minutes=11)
    await _readings(budget, "AFTER_getTransaction", [(103, clock())])
    with pytest.raises(cal.CalibrationRefused, match="READINGS_NOT_SETTLED"):
        await live("getSignaturesForAddress")
    clock.move(minutes=4)
    await _readings(budget, "AFTER_getTransaction", [(103, clock())])
    out = await live("getSignaturesForAddress")
    assert out["allowed"]["previous"]["cost"] == "VERIFIED"
    assert out["allowed"]["previous"]["verified_credits"] == 1
    assert inner.sent == ["getTransaction"] * 3 + ["getSignaturesForAddress"] * 3
    clock.move(minutes=11)
    await _readings(budget, "AFTER_getSignaturesForAddress", [(133, clock())])
    clock.move(minutes=4)
    await _readings(budget, "AFTER_getSignaturesForAddress", [(133, clock())])
    outcome = await cal.report(budget, APPROVAL, exclusive=True)
    sfa = outcome["attribution"]["getSignaturesForAddress"]
    assert (sfa["status"], sfa["cost"], sfa["verified_credits"]) == ("ATTRIBUTED", "VERIFIED", 10)
    decision = outcome["cost_decision"]
    assert decision["getSignaturesForAddress"]["reserved"] == 10
    assert decision["getTransaction"] == {
        "reserved": 2,
        "decision": "LOWER",
        "basis": "VERIFIED 1 per request over 3",
        "variant": "answered requests, plan parameters only",
    }
    assert await cal.finish(budget, APPROVAL, actor="test") == ApprovalState.CONSUMED


def _block(**changes: Any) -> cal.LedgerBlock:
    values: dict[str, Any] = {
        "method": "getTransaction",
        "reservations": 40,
        "open": 0,
        "sent": 40,
        "released": 0,
        "first_at": NOW,
        "last_at": NOW + timedelta(minutes=1),
        "outcomes": {"OK": 40},
    }
    values.update(changes)
    return cal.LedgerBlock(**values)


def _series(phase: str, *values: tuple[int, float]) -> list[cal.Reading]:
    return [
        cal.Reading(credits, NOW + timedelta(minutes=minute), phase) for credits, minute in values
    ]


BEFORE = _series("BEFORE_getTransaction", (500, -10), (500, -5))
AFTER = _series("AFTER_getTransaction", (540, 12), (540, 16))


@pytest.mark.parametrize(
    "block, before, after, exclusive, status, reason, cost",
    [
        (_block(), BEFORE, AFTER, True, "ATTRIBUTED", None, "VERIFIED"),
        (_block(), BEFORE, AFTER, False, "UNCLEAR", "KEY_NOT_EXCLUSIVE", "NOT_DETERMINED"),
        (_block(open=1), BEFORE, AFTER, True, "UNCLEAR", "RESERVATIONS_OPEN", "NOT_DETERMINED"),
        (
            _block(),
            BEFORE,
            _series("AFTER_getTransaction", (530, 12), (540, 16)),
            True,
            "INSUFFICIENT_READINGS",
            "READINGS_NOT_SETTLED",
            "NOT_DETERMINED",
        ),
        (
            _block(),
            BEFORE,
            _series("AFTER_getTransaction", (540, 5), (540, 16)),
            True,
            "INSUFFICIENT_READINGS",
            "BILLING_GAP_TOO_SHORT",
            "NOT_DETERMINED",
        ),
        (
            _block(),
            _series("BEFORE_getTransaction", (500, -10), (500, 0.5)),
            AFTER,
            True,
            "UNCLEAR",
            "BEFORE_READING_AFTER_BLOCK_START",
            "NOT_DETERMINED",
        ),
        (
            _block(),
            BEFORE,
            _series("AFTER_getTransaction", (490, 12), (490, 16)),
            True,
            "UNCLEAR",
            "DASHBOARD_WENT_BACK",
            "NOT_DETERMINED",
        ),
        (
            _block(),
            BEFORE,
            _series("AFTER_getTransaction", (901, 12), (901, 16)),
            True,
            "UNCLEAR",
            "DELTA_ABOVE_RESERVED",
            "NOT_DETERMINED",
        ),
        (
            _block(),
            BEFORE,
            _series("AFTER_getTransaction", (541, 12), (541, 16)),
            True,
            "ATTRIBUTED",
            None,
            "BOUNDED",
        ),
        (
            _block(outcomes={"OK": 39, "RPC_-32015": 1}),
            BEFORE,
            AFTER,
            True,
            "ATTRIBUTED",
            None,
            "BOUNDED",
        ),
    ],
)
def test_attribution_needs_settled_readings_and_proves_a_cost_only_when_exact(
    block, before, after, exclusive, status, reason, cost
):
    result = cal.attribute("getTransaction", block, before, after, exclusive=exclusive)
    assert (result.status, result.reason, result.cost) == (status, reason, cost)


def test_the_cost_decision_keeps_ten_unless_a_cost_is_verified():
    unclear = cal.Attribution("getTransaction", "UNCLEAR", reason="KEY_NOT_EXCLUSIVE")
    bounded = cal.Attribution("getSignaturesForAddress", "ATTRIBUTED", cost="BOUNDED", sent=40)
    decision = cal.cost_decision({"getTransaction": unclear, "getSignaturesForAddress": bounded})
    assert {method: item["reserved"] for method, item in decision.items()} == {
        "getTransaction": 10,
        "getSignaturesForAddress": 10,
    }
    assert cal.cost_decision({})["getTransaction"]["decision"] == "KEEP"
    verified = cal.Attribution(
        "getTransaction", "ATTRIBUTED", cost="VERIFIED", verified_credits=6, sent=40
    )
    # never above ten: a cost of six keeps ten
    assert cal.cost_decision({"getTransaction": verified})["getTransaction"]["reserved"] == 10


async def test_a_reading_is_a_stated_value_with_provenance(ledger_db):  # noqa: F811
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    for phase, credits, as_of, code in (
        ("SOMETHING", 1, NOW, "READING_PHASE_UNKNOWN"),
        ("BEFORE_getTransaction", -1, NOW, "READING_NEGATIVE"),
        ("BEFORE_getTransaction", 1, NOW + timedelta(hours=1), "READING_IN_THE_FUTURE"),
    ):
        with pytest.raises(cal.CalibrationRefused, match=code):
            await cal.record_reading(
                budget.sessions,
                period_id="test-period",
                approval_id=APPROVAL,
                phase=phase,
                credits=credits,
                as_of=as_of,
                reader="op",
                source="dashboard",
                now=NOW,
            )
    with pytest.raises(cal.CalibrationRefused, match="READING_PROVENANCE_MISSING"):
        await cal.record_reading(
            budget.sessions,
            period_id="test-period",
            approval_id=APPROVAL,
            phase="BEFORE_getTransaction",
            credits=1,
            as_of=NOW,
            reader=" ",
            source="dashboard",
            now=NOW,
        )


async def test_lock_leaves_every_reservation_as_it_is(ledger_db):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db)
    await cal.run_block(
        budget,
        _port(inner, clock, lambda: None, 3),
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        claim=cal.run_token(plan["run_id"]),
        gate=lambda: None,
        clock=clock,
    )
    before = await cal.ledger_blocks(budget.sessions, APPROVAL)
    assert await cal.lock(budget, APPROVAL, actor="test") == ApprovalState.REVOKED
    assert await cal.lock(budget, APPROVAL, actor="test") == ApprovalState.REVOKED
    assert await cal.ledger_blocks(budget.sessions, APPROVAL) == before


# -- isolation: no real run with test hooks, exclusivity, watchdog ---------------------------


async def test_a_real_run_refuses_every_simulation_hook(ledger_db, tmp_path):  # noqa: F811
    clock, budget, plan, inner = await _ready(ledger_db)
    with pytest.raises(cal.CalibrationRefused, match="SIMULATION_HOOKS_ON_A_REAL_RUN"):
        await cal.run_live_block(
            _Ctx(budget),  # type: ignore[arg-type]
            plan,
            approval_id=APPROVAL,
            method="getTransaction",
            simulated=False,
            environ=_environ(tmp_path),
            identity_file=None,
            inner=inner,
        )
    assert inner.sent == []


def test_a_calibration_block_is_another_consumer_for_the_pilot_and_vice_versa():
    listing = (
        "10 1 /usr/bin/python -m src.solana.live.calibration block --method getTransaction\n"
        "11 1 /usr/bin/python -m src.solana.live.calibration report --approval-id X\n"
        "12 1 /usr/bin/python -m src.solana.wallets.live run --manifest m\n"
        "99 1 python self\n"
    )
    found = process_consumers(99, listing)
    assert found == [
        {"pid": 10, "kind": "COST_CALIBRATION"},
        {"pid": 12, "kind": "WALLET_PILOT"},
    ]
    assert "COST_CALIBRATION" in CONSUMER_PATTERNS


def test_the_watchdog_accepts_the_calibration_marker_and_nothing_else(tmp_path):
    row = watchdog.ProcessRow(
        4242, "S", "Sun Dec 13 15:00:00 2026", f"python -m {cal.COMMAND_MARKER} block", "t:1.0"
    )
    deadlines = RunDeadlines.build(NOW, approved_seconds=900, local_drain_limit_seconds=30)
    path = watchdog.write_identity(
        tmp_path / "identity.json",
        deadlines,
        APPROVAL,
        pid=4242,
        read=lambda pid: row,
        marker=cal.COMMAND_MARKER,
    )
    identity = watchdog.load_identity(path)
    assert identity.command_marker == cal.COMMAND_MARKER == watchdog.CALIBRATION_MARKER
    with pytest.raises(watchdog.IdentityError):
        watchdog.write_identity(
            tmp_path / "other.json",
            deadlines,
            APPROVAL,
            pid=4242,
            read=lambda pid: row,
            marker="src.solana.wallets.live",
        )
    with pytest.raises(watchdog.IdentityError):
        # the observer's marker is not in this process's command
        watchdog.write_identity(
            tmp_path / "third.json", deadlines, APPROVAL, pid=4242, read=lambda pid: row
        )


async def test_an_unexpected_failure_in_a_block_locks_the_approval(
    ledger_db,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    clock, budget, plan, inner = await _ready(ledger_db)
    await _readings(
        budget,
        "BEFORE_getTransaction",
        [(100, clock() - timedelta(minutes=10)), (100, clock() - timedelta(minutes=5))],
    )

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("SYNTHETIC failure")

    monkeypatch.setattr(cal, "run_block", broken)
    with pytest.raises(RuntimeError):
        await cal.run_live_block(
            _Ctx(budget),  # type: ignore[arg-type]
            plan,
            approval_id=APPROVAL,
            method="getTransaction",
            simulated=True,
            environ=_environ(tmp_path),
            identity_file=None,
            inner=inner,
            exclusivity_check=lambda: True,
            lock_factory=_no_lock,
            clock=clock,
        )
    assert (await budget.approval(APPROVAL))["state"] == ApprovalState.REVOKED


async def _block_with(
    budget: SharedBudget,
    plan: dict[str, Any],
    inner: FakeHelius,
    clock: Any,
    tmp_path: Path,
    statement: Any = None,
) -> dict[str, Any]:
    await _readings(
        budget,
        "BEFORE_getTransaction",
        [(100, clock() - timedelta(minutes=10)), (100, clock() - timedelta(minutes=5))],
    )
    return await cal.run_live_block(
        _Ctx(budget),  # type: ignore[arg-type]
        plan,
        approval_id=APPROVAL,
        method="getTransaction",
        simulated=True,
        environ=_environ(tmp_path),
        identity_file=None,
        inner=inner,
        exclusivity_check=lambda: True,
        lock_factory=_no_lock,
        clock=clock,
        clock_statement=statement,
    )


async def test_an_answer_without_a_date_stops_an_unattested_block(
    ledger_db,  # noqa: F811
    tmp_path: Path,
) -> None:
    """What ended RH_SOLANA_COST_CALIBRATION_01: one answer, no Date, no attestation."""
    clock, budget, plan, inner = await _ready(ledger_db, faults={"getTransaction": ["nodate"]})
    result = await _block_with(budget, plan, inner, clock, tmp_path)
    assert result["block"]["stop_reason"] == "PROVIDER_DATE_MISSING"
    assert result["block"]["sent"] == 1
    assert (await budget.approval(APPROVAL))["state"] == ApprovalState.REVOKED


async def test_an_attested_host_clock_carries_an_answer_without_a_date(
    ledger_db,  # noqa: F811
    tmp_path: Path,
) -> None:
    from src.solana.wallets.live import ClockStatement

    clock, budget, plan, inner = await _ready(ledger_db, faults={"getTransaction": ["nodate"]})
    statement = ClockStatement(stated=clock(), source="SYNTHETIC test clock", operator="test")
    result = await _block_with(budget, plan, inner, clock, tmp_path, statement)
    assert result["block"]["stop_reason"] is None
    assert result["block"]["answered"] == result["block"]["planned"]
    assert (await budget.approval(APPROVAL))["state"] == ApprovalState.ACTIVE


def test_the_first_calibration_approval_is_retired() -> None:
    assert "RH_SOLANA_COST_CALIBRATION_01" in RETIRED_APPROVALS
    plan = _plan()
    with pytest.raises(cal.CalibrationRefused, match="APPROVAL_RETIRED"):
        cal.check_approval(
            {"approval_id": "RH_SOLANA_COST_CALIBRATION_01", "state": ApprovalState.ISSUED},
            plan,
            code_sha=SHA,
            expect_state="ISSUED",
        )
