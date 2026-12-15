"""LIVE05's approval: the order's limits, one run, the shared ledger and the clock.

Nothing here reaches a provider or an operative database: the shared ledger
is a throwaway SQLite file (or a throwaway PostgreSQL schema with
TEST_DATABASE_URL), every provider answer is SYNTHETIC, and
`src.solana.live.net` is never imported.
"""

import argparse
import dataclasses
import email.utils
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from src.solana.live import calibration, run
from src.solana.live.budget import BudgetExhausted
from src.solana.live.costs import HELIUS_RESERVED_CREDITS, PeriodLimits, Provider
from src.solana.live.rpc import HttpReply, HttpTransportError, RpcError
from src.solana.live.sharedguard import SharedLedgerPort, claim_token, expected_credits
from src.solana.persistence import MIGRATIONS
from src.solana.providerbudget.ledger import (
    RETIRED_APPROVALS,
    ApprovalState,
    BillingPeriodSpec,
    LedgerPlan,
    SharedBudget,
    init_ledger,
)
from tests.solana.test_provider_budget import Clock, ledger_db  # noqa: F401

LIVE05 = run.LIVE05_APPROVAL
# LIVE05 had its one run (2026-12-14, run 39c9cd7c-3d51-4af0-b6ca-18c21ddf8d0c)
# and is consumed: code and every ledger refuse its id. The shared-ledger paths
# it ran stay under test with a test-only approval of the same shape, defined
# here and nowhere in code (so `discovery-live` can never run under it).
SHAPE = "RH_SOLANA_TEST_SHARED_LEDGER_RUN"
SHAPED = dataclasses.replace(run.LIVE05, key=SHAPE)
SHA = "b" * 40
PLAN = LedgerPlan(
    day_reserved_limit=20_000,
    month_reserved_limit=600_000,
    consumer_day_limits={"DISCOVERY": 13_000, "WALLET_INTEL": 5_000, "MONITORING": 1_000},
)
DB05 = "postgresql+asyncpg://u@/solana_discovery_live05?host=/nonexistent"
URLS = {
    "SOLANA_LIVE_OBSERVATION_APPROVAL": LIVE05,
    "SOLANA_RPC_HTTP_URL": "https://rpc.example.invalid/?api-key=SYNTHETIC",
}


def _period(now: datetime) -> BillingPeriodSpec:
    return BillingPeriodSpec(
        provider="HELIUS_FREE",
        period_id="test-period",
        starts_at=now - timedelta(days=5),
        ends_at=now + timedelta(days=25),
        provider_plan_credits=1_000_000,
        reserved_limit=600_000,
        provenance={"test": True},
    )


async def _budget(create: Callable[[], Any], clock: Clock) -> SharedBudget:
    sessions = await create()
    ledger_id = await init_ledger(
        sessions, label="live05-test", now=clock(), plan=PLAN, periods=[_period(clock())]
    )
    return SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )


async def _active(create: Callable[[], Any], clock: Clock, *, claim: str | None = None) -> Any:
    budget = await _budget(create, clock)
    spec = run.ledger_spec(
        SHAPED,
        code=SHA,
        starts_at=clock() - timedelta(minutes=1),
        ends_at=clock() + timedelta(hours=3),
        operator="test",
    )
    await budget.issue(spec)
    await budget.activate(SHAPE, actor="test")
    if claim is not None:
        await budget.claim(SHAPE, run_token=claim, actor="test")
    return budget


class Synthetic:
    """SYNTHETIC answers: a Date header (or none), a status, a body."""

    def __init__(self, clock: Callable[[], datetime], *, faults: list[str] | None = None):
        self.clock, self.faults, self.sent = clock, list(faults or []), 0

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        self.sent += 1
        request = json.loads(body)
        fault = self.faults.pop(0) if self.faults else None
        if fault == "transport":
            raise HttpTransportError("SYNTHETIC")
        data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": []}).encode()
        date = email.utils.format_datetime(self.clock(), usegmt=True)
        if fault == "skew":
            date = email.utils.format_datetime(self.clock() + timedelta(minutes=10), usegmt=True)
        status = {"429": 429, "403": 403, "302": 302}.get(fault or "", 200)
        if fault == "nodate":
            return HttpReply(status, data, {}, ())
        return HttpReply(status, data, {"date": date}, (("date", date),))


def _body(method: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": []}).encode()


# -- the approval in code --------------------------------------------------------------


def test_live05_is_consumed_and_its_ordered_limits_stay_on_record():
    assert dict(run.DISCOVERY_APPROVALS) == {run.PILOT03_APPROVAL: run.PILOT03}
    assert LIVE05 in run.CONSUMED_APPROVALS and LIVE05 in RETIRED_APPROVALS
    with pytest.raises(run.Refused, match="is consumed"):
        run.approve_discovery(URLS | {"SOLANA_DISCOVERY_DATABASE_URL": DB05})
    assert SHAPE not in run.DISCOVERY_APPROVALS and SHAPE not in run.CONSUMED_APPROVALS
    approval = run.LIVE05
    assert approval.database == "solana_discovery_live05"
    assert approval.max_duration_seconds == 4_560
    assert dict(approval.run_limits) == {
        Provider.HELIUS_FREE: PeriodLimits(credits=12_500, requests=3_500),
        Provider.PUMPPORTAL_FREE: PeriodLimits(
            credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
        ),
    }
    assert approval.helius_attempts_per_second == 5
    assert approval.helius_credit_rate == (2_000, 300.0)
    assert approval.allowed_methods == run.LIVE04.allowed_methods
    assert approval.schema_version == 4 == len(MIGRATIONS)
    assert approval.fresh_database and approval.stop_on_rate_limited
    assert approval.exclusive and approval.bind_claim and approval.shared_ledger
    depth = approval.depth
    assert depth is not None and depth.v2
    assert depth.max_followed == 40 and depth.max_mayhem_targeted == 10
    assert depth.discovery_seconds == 2_700 and depth.follow_seconds == 1_800
    assert depth.discovery_seconds + depth.follow_seconds + 60 == approval.max_duration_seconds
    assert depth.trade_offsets == (60, 120, 180, 300, 600, 900, 1_200, 1_800)
    assert depth.holder_offsets == (30, 120, 300, 900, 1_800)
    assert depth.creator_due_seconds == 30
    assert depth.window_curve_reads and depth.event_details
    assert depth.max_transactions == 10 and depth.max_queue == 400 and depth.creator_depth == 2
    # The reservations are the cost model's, unchanged (no new calibration).
    assert HELIUS_RESERVED_CREDITS["getTransaction"] == 10
    assert HELIUS_RESERVED_CREDITS["getSignaturesForAddress"] == 10


def test_the_live05_limits_stay_inside_the_ledger_shares():
    limits = run.LIVE05.run_limits[Provider.HELIUS_FREE]
    assert limits.credits is not None and limits.credits <= 13_000  # DISCOVERY day share
    assert 13_000 <= LedgerPlan().consumer_day_limits["DISCOVERY"]
    assert LedgerPlan().day_reserved_limit == 20_000
    assert LedgerPlan().month_reserved_limit == 600_000


def test_the_live04_definition_and_digest_are_unchanged():
    # The digest the LIVE04 claim recorded (2026-12-12).
    assert (
        run.limits_digest(run.LIVE04)
        == "bb53bdf1d2083cc8b2db20bc42b783f4b5c44e410feee30e420a3762682cbf36"
    )
    document = run.limits_document(run.LIVE05)
    assert document["shared_ledger"] == "discovery-shared-ledger-v1"
    assert document["depth"]["runner"] == "depth-runner-v2"
    assert run.limits_digest(run.LIVE05) != run.limits_digest(run.LIVE04)


def test_the_earlier_runs_stay_refused():
    for index in range(1, 6):
        key = f"RH_SOLANA_LIVE_OBSERVATION_0{index}"
        assert key in RETIRED_APPROVALS and key in run.CONSUMED_APPROVALS


def test_the_calibration_approval_cannot_stand_in_for_a_live_run():
    with pytest.raises(calibration.CalibrationRefused):
        calibration.approval_id_for(LIVE05, simulated=False)
    assert not calibration.APPROVAL_PATTERN.fullmatch(LIVE05)


@pytest.mark.parametrize(
    ("database", "message"),
    [
        ("solana_discovery_live04", "bound to the database solana_discovery_live05"),
        ("solana_discovery_live05?dbname=other", "its URL takes only"),
    ],
)
def test_live05_runs_on_its_own_database_only(database: str, message: str):
    environ = URLS | {
        "SOLANA_LIVE_OBSERVATION_APPROVAL": SHAPE,
        "SOLANA_DISCOVERY_DATABASE_URL": f"postgresql+asyncpg://u@/{database}"
        + ("" if "?" in database else "?host=/nonexistent"),
    }
    with pytest.raises(run.Refused, match=message):
        run.approve_discovery(environ, {SHAPE: SHAPED})
    environ["SOLANA_DISCOVERY_DATABASE_URL"] = DB05
    assert run.approve_discovery(environ, {SHAPE: SHAPED})[1] is SHAPED


def test_a_run_on_the_shared_ledger_states_the_time_from_an_independent_source():
    blank = argparse.Namespace(stated_utc=None, clock_source=None, operator=None)
    with pytest.raises(run.Refused, match="HOST_CLOCK_NOT_ATTESTED"):
        run.clock_statement(blank)
    naive = argparse.Namespace(stated_utc="2026-12-14T06:00:00", clock_source="x", operator="k")
    with pytest.raises(run.Refused, match="time zone"):
        run.clock_statement(naive)
    bad = argparse.Namespace(stated_utc="2026-12-14T06:00:00Z", clock_source="x", operator="$$")
    with pytest.raises(run.Refused, match="--operator"):
        run.clock_statement(bad)
    good = argparse.Namespace(
        stated_utc="2026-12-14T06:00:00+00:00", clock_source="sntp time.apple.com", operator="kai"
    )
    statement = run.clock_statement(good)
    assert statement.stated == datetime(2026, 12, 14, 6, tzinfo=UTC)


def test_discovery_live_refuses_without_a_clock_statement_before_anything_is_touched(
    capsys, monkeypatch
):
    import functools
    import sys

    sys.modules.pop("src.solana.live.net", None)
    open_shape = functools.partial(run.approve_discovery, approvals={SHAPE: SHAPED})
    monkeypatch.setattr(run, "approve_discovery", open_shape)
    monkeypatch.setattr(run, "code_version", lambda environ: environ["SOLANA_LIVE_CODE_SHA"])
    environ = URLS | {
        "SOLANA_LIVE_OBSERVATION_APPROVAL": SHAPE,
        "SOLANA_DISCOVERY_DATABASE_URL": DB05,
        "SOLANA_LIVE_CODE_SHA": "0" * 40,
    }
    assert run.main(["discovery-live", "--duration", "4560"], environ) == 2
    assert "HOST_CLOCK_NOT_ATTESTED" in capsys.readouterr().err
    assert "src.solana.live.net" not in sys.modules


def test_discovery_live_under_the_consumed_live05_refuses_before_anything_is_touched(capsys):
    import sys

    sys.modules.pop("src.solana.live.net", None)
    environ = URLS | {"SOLANA_DISCOVERY_DATABASE_URL": DB05, "SOLANA_LIVE_CODE_SHA": "0" * 40}
    assert run.main(["discovery-live", "--duration", "4560"], environ) == 2
    assert "is consumed" in capsys.readouterr().err
    assert "src.solana.live.net" not in sys.modules


# -- the shared-ledger approval ---------------------------------------------------------


def test_the_ledger_approval_carries_the_code_approval_exactly():
    now = datetime(2026, 12, 14, 6, tzinfo=UTC)
    spec = run.ledger_spec(
        run.LIVE05, code=SHA, starts_at=now, ends_at=now + timedelta(hours=3), operator="kai"
    )
    assert spec.approval_id == LIVE05 and spec.scope == "DISCOVERY_LIVE_OBSERVATION"
    assert spec.request_limit == 3_500 and spec.credit_limit == 12_500 and spec.wallet_limit == 0
    assert spec.max_duration_seconds == 4_560 + run.LEDGER_START_MARGIN_SECONDS
    assert set(spec.methods) == set(run.LIVE05.allowed_methods)
    assert spec.provenance["code_version"] == SHA
    assert spec.provenance["limits_digest"] == run.limits_digest(run.LIVE05)
    assert spec.provenance["database"] == "solana_discovery_live05"


def _info(**changes: Any) -> dict[str, Any]:
    now = datetime(2026, 12, 14, 6, tzinfo=UTC)
    return {
        "approval_id": LIVE05,
        "scope": "DISCOVERY_LIVE_OBSERVATION",
        "state": "ACTIVE",
        "methods": sorted(run.LIVE05.allowed_methods),
        "request_limit": 3_500,
        "credit_limit": 12_500,
        "wallet_limit": 0,
        "claimed": False,
        "effective_end": now + timedelta(seconds=5_400),
    } | changes


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"state": "ISSUED"}, "not ACTIVE"),
        ({"state": "CONSUMED"}, "not ACTIVE"),
        ({"credit_limit": 12_501}, "limits"),
        ({"request_limit": 3_501}, "limits"),
        ({"methods": ["getTransaction"]}, "limits"),
        ({"scope": "WALLET_GRAPH_PILOT"}, "limits"),
        ({"claimed": True}, "already claimed"),
        ({"effective_end": datetime(2026, 12, 14, 6, 30, tzinfo=UTC)}, "ends before"),
    ],
)
def test_a_ledger_approval_that_does_not_match_refuses(changes: dict[str, Any], message: str):
    now = datetime(2026, 12, 14, 6, tzinfo=UTC)
    with pytest.raises(run.Refused, match=message):
        run.check_ledger_approval(_info(**changes), run.LIVE05, now=now, duration=4_560)
    run.check_ledger_approval(_info(), run.LIVE05, now=now, duration=4_560)
    with pytest.raises(run.Refused, match="not issued"):
        run.check_ledger_approval(None, run.LIVE05, now=now, duration=4_560)


async def test_the_ledger_approval_lives_once_issued_activated_claimed_consumed(
    ledger_db,  # noqa: F811
):
    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    budget = await _active(ledger_db, clock, claim=claim_token(run.uuid4()))
    info = await budget.approval(SHAPE)
    assert info is not None and info["state"] == ApprovalState.ACTIVE and info["claimed"]
    with pytest.raises(Exception, match="APPROVAL_ALREADY_CLAIMED"):
        await budget.claim(SHAPE, run_token="another-run-0000", actor="test")
    shared = run.SharedLedger(budget=budget, engine=None)
    assert await run.close_shared_run(shared, SHAPE, crashed=False) == ApprovalState.CONSUMED
    with pytest.raises(Exception, match="APPROVAL_CONSUMED|APPROVAL_EXISTS"):
        await budget.issue(
            run.ledger_spec(
                SHAPED,
                code=SHA,
                starts_at=clock(),
                ends_at=clock() + timedelta(hours=1),
                operator="test",
            )
        )


async def test_a_crashed_run_locks_its_ledger_approval(ledger_db):  # noqa: F811
    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    budget = await _active(ledger_db, clock)
    shared = run.SharedLedger(budget=budget, engine=None)
    assert await run.close_shared_run(shared, SHAPE, crashed=True) == ApprovalState.REVOKED


# -- the shared-ledger port --------------------------------------------------------------


async def _port(
    create: Callable[[], Any],
    *,
    faults: list[str] | None = None,
    attested: bool = False,
) -> tuple[Clock, SharedBudget, SharedLedgerPort, Synthetic]:
    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    token = "discovery-run:test-0001"
    budget = await _active(create, clock, claim=token)
    inner = Synthetic(clock, faults=faults)
    port = SharedLedgerPort(
        inner,
        budget,
        approval_id=SHAPE,
        claim=token,
        allowed_methods=SHAPED.allowed_methods,
        attested_until=clock.monotonic() + 600 if attested else None,
        clock=clock,
        monotonic=clock.monotonic,
    )
    return clock, budget, port, inner


async def _counter(budget: SharedBudget, kind: str) -> tuple[int, int]:
    from sqlalchemy import select

    from src.solana.providerbudget.sql import counters

    async with budget.sessions() as session:
        row = (
            await session.execute(
                select(counters.c.reserved_used, counters.c.requests).where(counters.c.kind == kind)
            )
        ).one()
    return int(row.reserved_used), int(row.requests)


async def test_every_attempt_is_reserved_in_the_shared_ledger_before_it_is_sent(
    ledger_db,  # noqa: F811
):
    _, budget, port, inner = await _port(ledger_db)
    for method in ("getTransaction", "getMultipleAccounts", "getSignaturesForAddress"):
        reply = await port.post("https://x", _body(method), timeout_seconds=1)
        assert reply.status == 200
    assert inner.sent == 3
    assert await _counter(budget, "CONSUMER_DAY") == (21, 3)
    assert await _counter(budget, "APPROVAL") == (21, 3)
    assert port.stats()["settled"] == {"ANSWERED": 3}
    assert port.stats()["provider_clock"] == {"VERIFIED": 3}
    assert expected_credits("getTransaction") == 1
    assert expected_credits("getSignaturesForAddress") == 10  # no confirmed bill: reserved


async def test_a_method_outside_the_approval_is_never_reserved_or_sent(ledger_db):  # noqa: F811
    _, budget, port, inner = await _port(ledger_db)
    with pytest.raises(RpcError, match="UNEXPECTED_METHOD"):
        await port.post("https://x", _body("getProgramAccounts"), timeout_seconds=1)
    assert inner.sent == 0


async def test_a_ledger_refusal_ends_the_run_before_anything_is_sent(ledger_db):  # noqa: F811
    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    budget = await _active(ledger_db, clock)  # never claimed by this run
    inner = Synthetic(clock)
    port = SharedLedgerPort(
        inner,
        budget,
        approval_id=SHAPE,
        claim="discovery-run:test-0001",
        allowed_methods=SHAPED.allowed_methods,
        attested_until=None,
        clock=clock,
        monotonic=clock.monotonic,
    )
    with pytest.raises(BudgetExhausted, match="SHARED_LEDGER:APPROVAL_NOT_CLAIMED"):
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert inner.sent == 0 and port.refused == "APPROVAL_NOT_CLAIMED"


async def test_the_approval_credit_cap_is_a_hard_stop(ledger_db):  # noqa: F811
    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    budget = await _budget(ledger_db, clock)
    tight = dataclasses.replace(
        SHAPED,
        run_limits={**SHAPED.run_limits, Provider.HELIUS_FREE: PeriodLimits(30, requests=10)},
    )
    spec = run.ledger_spec(
        tight,
        code=SHA,
        starts_at=clock() - timedelta(minutes=1),
        ends_at=clock() + timedelta(hours=2),
        operator="test",
    )
    await budget.issue(spec)
    await budget.activate(SHAPE, actor="test")
    await budget.claim(SHAPE, run_token="discovery-run:test-0001", actor="test")
    inner = Synthetic(clock)
    port = SharedLedgerPort(
        inner,
        budget,
        approval_id=SHAPE,
        claim="discovery-run:test-0001",
        allowed_methods=SHAPED.allowed_methods,
        attested_until=None,
        clock=clock,
        monotonic=clock.monotonic,
    )
    for _ in range(3):
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    with pytest.raises(BudgetExhausted, match="APPROVAL_EXHAUSTED"):
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert inner.sent == 3


async def test_an_answer_without_a_date_stops_an_unattested_run(ledger_db):  # noqa: F811
    _, budget, port, inner = await _port(ledger_db, faults=["nodate"])
    with pytest.raises(RpcError, match="PROVIDER_DATE_MISSING") as raised:
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert raised.value.fatal
    assert port.stats()["settled"] == {"ANSWERED": 1}  # sent and settled before the halt
    with pytest.raises(RpcError, match="PROVIDER_DATE_MISSING"):  # halted for good
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert inner.sent == 1


async def test_an_attested_host_clock_carries_an_answer_without_a_date(ledger_db):  # noqa: F811
    clock, _, port, _ = await _port(ledger_db, faults=["nodate"], attested=True)
    reply = await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert reply.status == 200
    assert port.stats()["provider_clock"] == {"UNKNOWN": 1}
    clock.move(seconds=601)  # the attestation ran out: the next one stops the run
    port._inner.faults.append("nodate")  # type: ignore[attr-defined]
    with pytest.raises(RpcError, match="PROVIDER_DATE_MISSING"):
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)


async def test_a_skewed_provider_clock_stops_the_run(ledger_db):  # noqa: F811
    _, _, port, _ = await _port(ledger_db, faults=["skew"], attested=True)
    with pytest.raises(RpcError, match="PROVIDER_CLOCK_SKEW"):
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)


@pytest.mark.parametrize("status", ["429", "403", "302"])
async def test_a_refusing_answer_is_settled_as_sent_and_left_to_the_client(
    ledger_db,  # noqa: F811
    status: str,
):
    _, budget, port, _ = await _port(ledger_db, faults=[status])
    reply = await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert reply.status == int(status)  # the RpcClient (strict, stop on 429) ends the run
    assert sum(port.stats()["settled"].values()) == 1
    assert await _counter(budget, "APPROVAL") == (10, 1)


async def test_a_transport_failure_is_settled_as_sent(ledger_db):  # noqa: F811
    _, budget, port, _ = await _port(ledger_db, faults=["transport"])
    with pytest.raises(HttpTransportError):
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert port.stats()["settled"] == {"TRANSPORT_ERROR": 1}
    assert await _counter(budget, "APPROVAL") == (10, 1)  # never given back


async def test_the_run_client_stops_on_the_first_429_through_the_port(ledger_db):  # noqa: F811
    from src.solana.live.budget import Budget, BudgetLimits
    from src.solana.live.rpc import RpcClient

    _, _, port, inner = await _port(ledger_db, faults=["429"])
    client = RpcClient(
        port, "https://x", Budget(BudgetLimits()), strict=True, stop_on_rate_limited=True
    )
    with pytest.raises(RpcError, match="HTTP_429") as raised:
        await client.call("getTransaction", [])
    assert raised.value.fatal and inner.sent == 1


async def test_a_window_that_closed_meanwhile_sends_nothing_and_releases(ledger_db):  # noqa: F811
    from src.solana.live.rpc import ProviderWindowClosed

    _, budget, port, inner = await _port(ledger_db)
    port.closed = lambda: True
    with pytest.raises(ProviderWindowClosed):
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert inner.sent == 0 and port.released_after_close == 1
    assert await _counter(budget, "APPROVAL") == (0, 0)  # proven unsent: given back


async def test_an_exchange_timeout_after_the_answer_never_sends_again(ledger_db):  # noqa: F811
    # The client's exchange timeout fires while the answer is being settled:
    # the settlement still completes, and the port refuses the client's retry
    # (the answer was received and billed) instead of sending a second request.
    import asyncio

    from sqlalchemy import select

    from src.solana.providerbudget.sql import reservations

    _, budget, port, inner = await _port(ledger_db)
    settle = budget.settle

    async def slow_settle(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.3)
        return await settle(*args, **kwargs)

    budget.settle = slow_settle  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert port.halted == "SHARED_LEDGER_EXCHANGE_INTERRUPTED"
    with pytest.raises(RpcError, match="SHARED_LEDGER_EXCHANGE_INTERRUPTED") as stopped:
        await port.post("https://x", _body("getTransaction"), timeout_seconds=1)
    assert stopped.value.fatal and inner.sent == 1
    await asyncio.sleep(0.5)  # the shielded settlement finishes on its own
    async with budget.sessions() as session:
        states = (await session.execute(select(reservations.c.state))).scalars().all()
    assert states == ["SETTLED"]


async def test_a_crash_after_the_claim_locks_the_approval(ledger_db, monkeypatch):  # noqa: F811
    # Anything that fails once the approval is claimed (here: opening the
    # provider port) ends it locked, never left claimed and active.
    from types import SimpleNamespace

    from src.solana.live import net
    from src.solana.providerbudget.ledger import ApprovalState as State

    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    budget = await _active(ledger_db, clock)
    monkeypatch.setattr(run, "claim_approval", lambda *args, **kwargs: None)

    def broken() -> Any:
        raise RuntimeError("SYNTHETIC: port setup failed")

    monkeypatch.setattr(net, "HttpxPort", broken)
    approval = dataclasses.replace(SHAPED, bind_claim=False)
    shared = run.SharedLedger(budget=budget, engine=None, attestation={"attested_until": 1e12})
    with pytest.raises(RuntimeError, match="port setup failed"):
        await run._discovery_live(
            SimpleNamespace(duration=60, identity_file=None),
            None,  # type: ignore[arg-type]
            approval,
            helius_url="https://synthetic.invalid",
            code=SHA,
            shared=shared,
        )
    info = await budget.approval(SHAPE)
    assert info is not None and info["state"] == State.REVOKED
