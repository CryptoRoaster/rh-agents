"""The provider transport after RH_SOLANA_WALLET_GRAPH_LIVE_01 (offline).

LIVE01 stopped after its first request with PROVIDER_DATE_MISSING: the
transport judged the provider's `Date` before the HTTP status, folded a
missing, an unparseable and a zoneless `Date` into one code, and kept no
trace of the answer. These tests hold the corrected behaviour on the real
reading path: `httpx.MockTransport` → `live.net.HttpxPort` → `GuardedTransport`
→ `RpcClient` → `HeliusProviderPort` → `BudgetedPort` → the shared ledger →
the analysis → the cockpit view. Every header constellation below is
SYNTHETIC (`wallets.simulated`); none is a recording of a real Helius answer.
No socket is opened and the only "key" is a dummy string.
"""

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from src.solana.live.net import HttpxPort
from src.solana.providerbudget.ledger import (
    ApprovalSpec,
    BudgetRefused,
    SharedBudget,
    init_ledger,
)
from src.solana.providerbudget.sql import reservations
from src.solana.wallets import live
from src.solana.wallets.analysis import (
    BudgetedPort,
    ProviderHalt,
    ProviderUnavailable,
    WalletAnalyzer,
)
from src.solana.wallets.helius import (
    DATE_AMBIGUOUS,
    DATE_MALFORMED,
    DATE_MISSING,
    DATE_VALID,
    GuardedTransport,
    HeliusEndpoint,
    HeliusProviderPort,
    evaluate_date,
)
from src.solana.wallets.history import LEAN_PILOT
from src.solana.wallets.pilot import ManifestRefused, build_manifest
from src.solana.wallets.priority import candidates
from src.solana.wallets.simulated import (
    SimulatedHelius,
    SimulatedScenario,
    pilot_scenario,
    register_synthetic_creators,
    synthetic_key,
)
from src.solana.wallets.sql import (
    analysis_checkpoints,
    analysis_queue,
    analysis_runs,
    provider_calls,
    transport_diagnostics,
)
from src.solana.wallets.store import SourceSpec
from src.solana.wallets.views import WalletViews, run_summary
from tests.solana.test_provider_budget import PERIOD, PLAN, Clock, _approval
from tests.solana.test_wallet_pilot import APPROVAL, METHODS, PILOT_CAPS, Pilot, _test_lock

DUMMY_KEY = "dummy-secret-0123456789abcdef"  # never a real key
PORT_APPROVAL = "FIXTURE_TRANSPORT"
SOURCE = SourceSpec(
    source_key="fixture:transport",
    kind="FIXTURE",
    label="SYNTHETIC transport fixtures",
    fingerprint="1" * 64,
    provenance={"note": "synthetic"},
    is_fixture=True,
)


def _mock(sim: SimulatedHelius, *, override: Any = None) -> httpx.MockTransport:
    """httpx answers built from the simulator's reply; header lines kept as lines."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if override is not None:
            return override(request)
        reply = await sim.post(str(request.url), request.content, timeout_seconds=1)
        lines = list(reply.header_items or reply.headers.items())
        return httpx.Response(reply.status, content=reply.body, headers=lines)

    return httpx.MockTransport(handler)


class Chain:
    """The whole reading path over a mock HTTP transport, with a ledger."""

    def __init__(
        self, budget: SharedBudget, clock: Clock, sim: SimulatedHelius, *, attested: bool
    ) -> None:
        self.budget, self.clock, self.sim = budget, clock, sim
        self.endpoint = HeliusEndpoint(DUMMY_KEY)
        self.http = HttpxPort(transport=_mock(sim))
        self.transport = GuardedTransport(
            self.http, self.endpoint, clock=clock, host_clock_attested=attested
        )
        self.port = HeliusProviderPort(
            self.transport, self.endpoint, max_requests=450, duration_seconds=1800
        )
        self.budgeted = BudgetedPort(self.port, budget, approval_id=PORT_APPROVAL, clock=clock)
        self.budgeted.claim = "run-token"

    async def states(self) -> list[tuple[str, bool, int]]:
        async with self.budget.sessions() as session:
            rows = (await session.execute(select(reservations))).all()
        return [(row.state, bool(row.request_sent), int(row.reserved)) for row in rows]


async def _ledger(
    ledger_db: Callable[[], Any], clock: Clock, *, claim: bool = True, **caps: Any
) -> SharedBudget:
    sessions = await ledger_db()
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=PLAN, periods=[PERIOD], statements=[]
    )
    budget = SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )
    values = {"wallet_limit": 50, "request_limit": 50, "credit_limit": 40, **caps}
    await budget.issue(_approval(PORT_APPROVAL, **values))
    await budget.activate(PORT_APPROVAL, actor="test")
    if claim:  # a port test claims; an analyzer run claims with its own run token
        await budget.claim(PORT_APPROVAL, run_token="run-token", actor="test")
    return budget


@contextlib.asynccontextmanager
async def _chain(
    ledger_db: Callable[[], Any], fault: str | None, *, attested: bool
) -> AsyncIterator[Chain]:
    clock = Clock()
    scenario = SimulatedScenario()
    sim = SimulatedHelius(scenario, clock=clock)
    if fault is not None:
        sim.queue_fault("getSignaturesForAddress", fault)
    chain = Chain(await _ledger(ledger_db, clock), clock, sim, attested=attested)
    try:
        yield chain
    finally:
        await chain.http.aclose()


# --- the Date header, read ---------------------------------------------------------------


def test_date_values_read_as_valid_missing_malformed_or_ambiguous():
    good = "Tue, 08 Dec 2026 10:00:00 GMT"
    assert evaluate_date([good]) == (DATE_VALID, datetime(2026, 12, 8, 10, tzinfo=UTC))
    assert evaluate_date([good, good])[0] == DATE_VALID  # the same reading twice
    assert evaluate_date([]) == (DATE_MISSING, None)
    for bad in ("garbage", "", "Tue, 08 Dec 2026 10:00:00 -0000", "x" * 100, "Tue\n08"):
        assert evaluate_date([bad]) == (DATE_MALFORMED, None), bad
    later = "Tue, 08 Dec 2026 10:00:30 GMT"
    assert evaluate_date([good, later]) == (DATE_AMBIGUOUS, None)
    assert evaluate_date([good, "garbage"]) == (DATE_AMBIGUOUS, None)
    # A port that joined repeated headers into one value: two readings, not one.
    assert evaluate_date([f"{good}, {later}"]) == (DATE_AMBIGUOUS, None)


# --- the HTTP status first, through the real httpx reading path ---------------------------

# fault, attested, error type, error code, http status, category, date status, clock
MATRIX: list[tuple[str | None, bool, type[Exception] | None, str | None, int, str, str, str]] = [
    (None, False, None, None, 200, "ANSWERED", "VALID", "VERIFIED"),
    (None, True, None, None, 200, "ANSWERED", "VALID", "VERIFIED"),  # a Date is still checked
    ("no_date", False, ProviderHalt, "PROVIDER_DATE_MISSING", 200,
     "PROVIDER_DATE_MISSING", "MISSING", "UNTRUSTED"),
    ("no_date", True, None, None, 200, "ANSWERED", "MISSING", "UNKNOWN"),
    ("malformed_date", True, ProviderHalt, "PROVIDER_DATE_MALFORMED", 200,
     "PROVIDER_DATE_MALFORMED", "MALFORMED", "UNTRUSTED"),
    ("zoneless_date", True, ProviderHalt, "PROVIDER_DATE_MALFORMED", 200,
     "PROVIDER_DATE_MALFORMED", "MALFORMED", "UNTRUSTED"),
    ("conflicting_date", True, ProviderHalt, "PROVIDER_DATE_AMBIGUOUS", 200,
     "PROVIDER_DATE_AMBIGUOUS", "AMBIGUOUS", "UNTRUSTED"),
    ("duplicate_date", False, None, None, 200, "ANSWERED", "VALID", "VERIFIED"),
    ("clock_skew", True, ProviderHalt, "PROVIDER_CLOCK_SKEW", 200,
     "PROVIDER_CLOCK_SKEW", "VALID", "SKEWED"),
    ("auth_no_date", False, ProviderHalt, "PROVIDER_AUTH_REFUSED", 401,
     "PROVIDER_AUTH_REFUSED", "MISSING", "NOT_CHECKED"),
    ("forbidden_no_date", False, ProviderHalt, "PROVIDER_AUTH_REFUSED", 403,
     "PROVIDER_AUTH_REFUSED", "MISSING", "NOT_CHECKED"),
    ("rate_limit_no_date", False, ProviderHalt, "PROVIDER_RATE_LIMITED", 429,
     "PROVIDER_RATE_LIMITED", "MISSING", "NOT_CHECKED"),
    ("server_error_no_date", False, ProviderUnavailable, "getSignaturesForAddress failed", 503,
     "PROVIDER_SERVER_ERROR", "MISSING", "NOT_CHECKED"),
    ("redirect_no_date", False, ProviderHalt, "PROVIDER_REDIRECT_REFUSED", 302,
     "PROVIDER_REDIRECT_REFUSED", "MISSING", "NOT_CHECKED"),
    ("wrong_id", False, ProviderHalt, "RESPONSE_ID_MISMATCH", 200, "RESPONSE_ID_MISMATCH",
     "VALID", "VERIFIED"),  # let through, then refused by the client: categorised so
    ("oversized", False, ProviderUnavailable, "getSignaturesForAddress failed", 200,
     "RESPONSE_TOO_LARGE", "MISSING", "NOT_CHECKED"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("fault", "attested", "kind", "code", "status", "category", "date", "clock"), MATRIX
)
async def test_the_status_decides_first_and_every_attempt_leaves_a_diagnostic(
    ledger_db, fault, attested, kind, code, status, category, date, clock
):
    async with _chain(ledger_db, fault, attested=attested) as chain:
        address = synthetic_key("transport:wallet")
        if kind is None:
            await chain.budgeted.signatures(address, before=None, until=None, limit=10)
        else:
            with pytest.raises(kind, match=code):
                await chain.budgeted.signatures(address, before=None, until=None, limit=10)
        # One reservation, one HTTP attempt, nothing sent again (no retry, no redirect).
        assert chain.transport.attempts == 1 and len(chain.sim.requests) == 1
        assert await chain.states() == [("SETTLED", True, 10)]  # sent: its credits stay
        [record] = chain.budgeted.calls
        diagnostic = record.transport
        assert diagnostic is not None
        assert diagnostic["http_status"] == status
        assert diagnostic["category"] == category
        assert diagnostic["provider_clock"] == clock
        assert diagnostic["host_clock_attested"] is attested
        assert diagnostic["method"] == "getSignaturesForAddress"
        assert diagnostic["request_id"] == 1 and diagnostic["elapsed_ms"] >= 0
        if fault != "oversized":  # the oversized answer is refused before its dates are read
            assert diagnostic["date_status"] == date
        assert diagnostic["response_bytes"] >= 0
        assert DUMMY_KEY not in json.dumps(diagnostic)
        if clock == "VERIFIED":
            assert diagnostic["clock_skew_seconds"] == 0.0
        else:
            assert diagnostic["clock_skew_seconds"] in (None, 600.0)


async def test_an_answer_that_is_not_json_is_refused_with_its_status_kept(ledger_db):
    def not_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>", headers=[("date", _http_date())])

    async with _chain(ledger_db, None, attested=False) as chain:
        chain.http = HttpxPort(transport=_mock(chain.sim, override=not_json))
        chain.transport._inner = chain.http  # the same guard over the replaced mock
        with pytest.raises(ProviderUnavailable):
            await chain.budgeted.signatures(
                synthetic_key("transport:json"), before=None, until=None, limit=10
            )
        diagnostic = chain.budgeted.calls[0].transport
        assert diagnostic is not None and diagnostic["http_status"] == 200
        assert chain.budgeted.calls[0].outcome == "RESPONSE_NOT_JSON"
        assert diagnostic["category"] == "RESPONSE_NOT_JSON"
        await chain.http.aclose()


def _http_date() -> str:
    import email.utils

    return email.utils.format_datetime(Clock()(), usegmt=True)


async def test_header_names_are_validated_and_no_value_or_key_is_kept(ledger_db):
    secret_value = "session=" + DUMMY_KEY

    def noisy(request: httpx.Request) -> httpx.Response:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": []}).encode()
        return httpx.Response(
            200,
            content=body,
            headers=[
                ("date", _http_date()),
                ("set-cookie", secret_value),
                ("authorization", "Bearer " + DUMMY_KEY),
                (f"x-{DUMMY_KEY}", "1"),  # a name that carries the key: dropped
                ("x-weird_name", "1"),  # not a token: dropped
                ("x-echo", request.url.query.decode()),  # the key in a value: never kept
            ],
        )

    async with _chain(ledger_db, None, attested=False) as chain:
        chain.http = HttpxPort(transport=_mock(chain.sim, override=noisy))
        chain.transport._inner = chain.http
        await chain.budgeted.signatures(
            synthetic_key("transport:names"), before=None, until=None, limit=10
        )
        diagnostic = chain.budgeted.calls[0].transport
        assert diagnostic is not None
        text = json.dumps(diagnostic)
        assert DUMMY_KEY not in text and "session=" not in text and "Bearer" not in text
        assert {"date", "set-cookie", "authorization", "x-echo"} <= set(diagnostic["header_names"])
        assert diagnostic["header_names_dropped"] == 2
        assert all(len(name) <= 40 for name in diagnostic["header_names"])
        assert DUMMY_KEY not in repr(chain.port) and DUMMY_KEY not in repr(chain.transport.__dict__)
        await chain.http.aclose()


# --- the run: audit, diagnostics, counting, checkpoints -------------------------------------


async def _memory_run(
    wallet_sessions: Any,
    ledger_db: Callable[[], Any],
    *,
    fault: str | None,
    attested: bool,
    empty: bool = False,
) -> tuple[Any, Any, str]:
    clock = Clock()
    creator = synthetic_key("transport:creator")
    await register_synthetic_creators(wallet_sessions, [creator], now=clock())
    scenario = SimulatedScenario() if empty else pilot_scenario([creator], prefix="transport")
    sim = SimulatedHelius(scenario, clock=clock)
    if fault is not None:
        sim.queue_fault("getSignaturesForAddress", fault)
    budget = await _ledger(ledger_db, clock, claim=False, credit_limit=400, request_limit=100)
    chain = Chain(budget, clock, sim, attested=attested)
    analyzer = WalletAnalyzer(
        wallet_sessions,
        chain.budgeted,
        profile=LEAN_PILOT,
        source=SOURCE,
        ledger_id=budget.ledger_id,
        clock=clock,
        monotonic=clock.monotonic,
    )
    try:
        report = await analyzer.run([creator])
    finally:
        await chain.http.aclose()
    return report, chain, creator


async def test_a_refused_answer_is_audited_with_its_diagnostic_and_counts_as_an_attempt(
    wallet_sessions, ledger_db
):
    report, chain, creator = await _memory_run(
        wallet_sessions, ledger_db, fault="no_date", attested=False
    )
    summary = report.summary()
    assert summary["stop_reason"] == "PROVIDER_DATE_MISSING"
    assert summary["summary_version"] == 3
    assert (summary["planned"], summary["attempted"], summary["analysed"]) == (1, 1, 0)
    assert summary["stopped"] == 1 and summary["provider_clock"] == {"UNTRUSTED": 1}
    async with wallet_sessions() as session:
        [call] = (await session.execute(select(provider_calls))).all()
        [row] = (await session.execute(select(transport_diagnostics))).all()
        [checkpoint] = (await session.execute(select(analysis_checkpoints))).all()
        found = await candidates(session, Clock()())
    assert call.outcome == "SENT_ANSWER_REFUSED" and row.call_id == call.id
    assert (row.http_status, row.date_status, row.provider_clock, row.category) == (
        200,
        "MISSING",
        "UNTRUSTED",
        "PROVIDER_DATE_MISSING",
    )
    assert row.date_headers == 0 and row.host_clock_attested is False and row.is_fixture
    assert checkpoint.coverage == "ANALYSIS_PENDING"
    assert checkpoint.stop_reason == "PROVIDER_DATE_MISSING" and checkpoint.requests == 1
    # A stopped attempt is no analysis: the creator keeps its NOT_ANALYSED priority.
    [entry] = [item for item in found if item.address == creator]
    assert "NOT_ANALYSED" in entry.reasons
    view = await WalletViews(wallet_sessions).analysis_summary()
    # SYNTHETIC run: counted apart from real coverage, with the same meaning.
    assert (view["fixture"]["attempted"], view["fixture"]["analysed"]) == (1, 0)
    assert view["progress"]["attempted"] == 0 and view["progress"]["analysed"] == 0
    # The same checkpoint as a real one (as LIVE01 left it): an attempt, no analysis.
    async with wallet_sessions.begin() as session:
        await session.execute(analysis_checkpoints.update().values(is_fixture=False))
    view = await WalletViews(wallet_sessions).analysis_summary()
    assert view["coverage"] == {"ANALYSIS_PENDING": 1}
    assert (view["progress"]["attempted"], view["progress"]["analysed"]) == (1, 0)
    assert view["analysed"] == 0  # the cockpit no longer says "analysed 1"


async def test_an_attested_run_accepts_answers_without_date_as_provider_clock_unknown(
    wallet_sessions, ledger_db
):
    report, chain, _ = await _memory_run_without_dates(wallet_sessions, ledger_db)
    summary = report.summary()
    assert summary["stop_reason"] is None and summary["analysed"] == 1
    assert summary["provider_clock"] == {"UNKNOWN": 1}
    assert chain.transport.attempts == 1
    async with wallet_sessions() as session:
        rows = (await session.execute(select(transport_diagnostics))).all()
    assert rows and {row.provider_clock for row in rows} >= {"UNKNOWN"}
    assert all(row.host_clock_attested for row in rows if row.provider_clock == "UNKNOWN")


async def _memory_run_without_dates(wallet_sessions: Any, ledger_db: Any) -> tuple[Any, Any, str]:
    clock = Clock()
    creator = synthetic_key("transport:creator-2")
    await register_synthetic_creators(wallet_sessions, [creator], now=clock())
    # An empty history: one listing, read completely, answered without a Date.
    sim = SimulatedHelius(SimulatedScenario(), clock=clock)
    for method in ("getSignaturesForAddress", "getTransaction", "getMultipleAccounts"):
        for _ in range(40):
            sim.queue_fault(method, "no_date")
    budget = await _ledger(ledger_db, clock, claim=False, credit_limit=400, request_limit=100)
    chain = Chain(budget, clock, sim, attested=True)
    analyzer = WalletAnalyzer(
        wallet_sessions,
        chain.budgeted,
        profile=LEAN_PILOT,
        source=SOURCE,
        ledger_id=budget.ledger_id,
        clock=clock,
        monotonic=clock.monotonic,
    )
    try:
        return await analyzer.run([creator]), chain, creator
    finally:
        await chain.http.aclose()


async def test_an_empty_history_read_completely_is_an_analysis_and_said_so(
    wallet_sessions, ledger_db
):
    report, _, _ = await _memory_run(
        wallet_sessions, ledger_db, fault=None, attested=False, empty=True
    )
    summary = report.summary()
    assert (summary["attempted"], summary["analysed"], summary["analysed_empty_history"]) == (
        1,
        1,
        1,
    )
    fixture = (await WalletViews(wallet_sessions).analysis_summary())["fixture"]
    assert fixture["analysed"] == 1 and fixture["analysed_empty_history"] == 1


def test_the_live01_summary_is_shown_as_an_attempt_without_rewriting_it():
    # The summary RH_SOLANA_WALLET_GRAPH_LIVE_01 stored (version 1, verbatim).
    stored = {
        "planned": 25,
        "analysed": 1,
        "coverage": {"ANALYSIS_PENDING": 1},
        "cache_hits": 0,
        "edges_added": 0,
        "not_reached": 24,
        "stop_reason": "PROVIDER_DATE_MISSING",
        "cache_collisions": 0,
        "distinct_addresses": 1,
        "addresses_limit_hit": 0,
        "transactions_fetched": 0,
    }
    before = json.dumps(stored, sort_keys=True)
    shown = run_summary(stored)
    assert json.dumps(stored, sort_keys=True) == before  # the stored dict is not touched
    assert (shown["planned"], shown["attempted"], shown["analysed"]) == (25, 1, 0)
    assert shown["summary_version"] == 1
    assert "before summary version 2" in shown["legacy_note"]
    assert (shown["partially_analysed"], shown["recounted_from"]) == (0, 1)
    current = {"summary_version": 3, "planned": 25, "attempted": 1, "analysed": 0}
    assert run_summary(current) is current
    # The summary RH_SOLANA_WALLET_GRAPH_LIVE_02 stored (version 2, verbatim): its
    # "analysed" 5 were partial histories, none complete.
    live02 = {
        "addresses_limit_hit": 0,
        "analysed": 5,
        "analysed_complete": 0,
        "analysed_empty_history": 0,
        "attempted": 5,
        "cache_collisions": 0,
        "cache_hits": 0,
        "coverage": {"HISTORY_PARTIAL": 5},
        "distinct_addresses": 5,
        "edges_added": 21,
        "failed": 2,
        "not_reached": 21,
        "partially_analysed": 5,
        "planned": 25,
        "provider_clock": {"UNKNOWN": 36},
        "reached": 5,
        "skipped": 0,
        "stop_reason": "PROVIDER_RATE_LIMITED",
        "stopped": 1,
        "summary_version": 2,
        "transactions_fetched": 27,
    }
    before = json.dumps(live02, sort_keys=True)
    shown = run_summary(live02)
    assert json.dumps(live02, sort_keys=True) == before
    assert (shown["attempted"], shown["analysed"], shown["partially_analysed"]) == (5, 0, 5)
    assert (shown["summary_version"], shown["recounted_from"]) == (2, 2)
    assert shown["not_reached"] == 21 and "partial histories" in shown["legacy_note"]
    running: dict[str, Any] = {}  # a running run, or one closed by close-run
    assert run_summary(running) == {} and "legacy_note" not in run_summary(running)


# --- independent host clock evidence (the ledger's attestation) ----------------------------


async def _plain_ledger(ledger_db: Callable[[], Any], clock: Clock) -> SharedBudget:
    sessions = await ledger_db()
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=PLAN, periods=[PERIOD], statements=[]
    )
    return SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )


async def test_a_host_clock_attestation_is_checked_recorded_and_only_fresh_counts(ledger_db):
    clock = Clock()
    budget = await _plain_ledger(ledger_db, clock)
    with pytest.raises(BudgetRefused, match="HOST_CLOCK_NOT_ATTESTED"):
        await budget.fresh_clock_attestation()
    with pytest.raises(BudgetRefused, match="CLOCK_ATTESTATION_SOURCE_INVALID"):
        await budget.attest_clock(actor="op", stated=clock(), source="x")
    with pytest.raises(BudgetRefused, match="CLOCK_ATTESTATION_MISMATCH"):
        await budget.attest_clock(
            actor="op", stated=clock() + timedelta(seconds=61), source="phone (carrier time)"
        )
    with pytest.raises(BudgetRefused, match="HOST_CLOCK_NOT_ATTESTED"):
        await budget.fresh_clock_attestation()  # a refused attestation is none
    done = await budget.attest_clock(
        actor="op", stated=clock() + timedelta(seconds=2), source="phone (carrier time)"
    )
    assert done["offset_seconds"] == 2.0
    fresh = await budget.fresh_clock_attestation()
    assert fresh["age_seconds"] == 0.0 and "source=phone (carrier time)" in fresh["detail"]
    assert "offset=+2.0s" in fresh["detail"]
    clock.move(minutes=29)
    await budget.fresh_clock_attestation()
    clock.move(minutes=2)
    with pytest.raises(BudgetRefused, match="HOST_CLOCK_ATTESTATION_STALE"):
        await budget.fresh_clock_attestation()


async def test_an_attestation_never_hides_a_clock_set_back_forward_or_a_host_sleep(ledger_db):
    clock = Clock()
    budget = await _plain_ledger(ledger_db, clock)
    await budget.attest_clock(actor="op", stated=clock(), source="radio clock")
    # Set back after the attestation: the attestation lies in the future now.
    clock.jump(minutes=-10)
    with pytest.raises(BudgetRefused, match="HOST_CLOCK_ATTESTATION_IN_THE_FUTURE"):
        await budget.fresh_clock_attestation()
    # ... and the ledger refuses a reading before its watermark, attested or not.
    with pytest.raises(BudgetRefused, match="CLOCK_REGRESSION"):
        await budget.attest_clock(actor="op", stated=clock(), source="radio clock")
    clock.jump(minutes=10)
    # Set forward by more than the threshold: refused, unvouched.
    other = SharedBudget(
        budget.sessions, ledger_id=budget.ledger_id, clock_source=clock, monotonic=clock.monotonic
    )
    clock.jump(hours=7)
    with pytest.raises(BudgetRefused, match="CLOCK_FORWARD_JUMP"):
        await other.attest_clock(actor="op", stated=clock(), source="radio clock")
    clock.jump(hours=-7)
    # A host that slept: the wall clock went on, this process's monotonic clock did not.
    sleeper_clock = Clock(clock())
    sleeper = SharedBudget(
        budget.sessions,
        ledger_id=budget.ledger_id,
        clock_source=sleeper_clock,
        monotonic=sleeper_clock.monotonic,
    )
    await sleeper.attest_clock(actor="op", stated=sleeper_clock(), source="radio clock")
    sleeper_clock.jump(minutes=5)  # wall only: the monotonic clock stood still
    with pytest.raises(BudgetRefused, match="CLOCK_DRIFT"):
        await sleeper.attest_clock(actor="op", stated=sleeper_clock(), source="radio clock")


async def test_a_real_run_attests_the_host_clock_itself_and_bounds_it_monotonically(
    ledger_db,
):
    clock = Clock()
    budget = await _plain_ledger(ledger_db, clock)
    with pytest.raises(live.Refused, match="HOST_CLOCK_NOT_ATTESTED"):
        await live.host_clock_evidence(budget, required=True)
    assert await live.host_clock_evidence(budget, required=False) is None
    # An attestation made by another process is not enough for a real run.
    await budget.attest_clock(actor="op", stated=clock(), source="phone (carrier time)")
    with pytest.raises(live.Refused, match="HOST_CLOCK_NOT_ATTESTED"):
        await live.host_clock_evidence(budget, required=True)
    wrong = live.ClockStatement(
        stated=clock() + timedelta(minutes=5), source="phone (carrier time)", operator="op"
    )
    with pytest.raises(live.Refused, match="CLOCK_ATTESTATION_MISMATCH"):
        await live.host_clock_evidence(budget, required=True, statement=wrong)
    right = live.ClockStatement(stated=clock(), source="phone (carrier time)", operator="op")
    evidence = await live.host_clock_evidence(
        budget, required=True, statement=right, monotonic=lambda: 500.0
    )
    assert evidence is not None and evidence["age_seconds"] == 0.0
    assert evidence["attested_until"] == 500.0 + live.ATTESTATION_RUN_LIFETIME_SECONDS
    assert evidence["attested_until"] - 500.0 >= 1800 + 300  # the whole run and its start
    # Its own event, even when another process attests later.
    clock.move(seconds=5)
    await budget.attest_clock(actor="other", stated=clock(), source="radio clock")
    mine = await budget.fresh_clock_attestation(event_id=evidence["event_id"])
    assert "actor=op " in mine["detail"]


async def test_an_expired_attestation_no_longer_accepts_answers_without_date(ledger_db):
    async with _chain(ledger_db, None, attested=True) as chain:
        mono = [100.0]
        chain.transport._monotonic = lambda: mono[0]
        chain.transport._attested_until = 150.0
        address = synthetic_key("transport:expiry")
        chain.sim.queue_fault("getSignaturesForAddress", "no_date")
        await chain.budgeted.signatures(address, before=None, until=None, limit=10)
        assert chain.budgeted.calls[-1].transport["provider_clock"] == "UNKNOWN"
        mono[0] = 150.0  # the attestation's lifetime is over (this process's clock)
        chain.sim.queue_fault("getSignaturesForAddress", "no_date")
        with pytest.raises(ProviderHalt, match="PROVIDER_DATE_MISSING"):
            await chain.budgeted.signatures(address, before=None, until=None, limit=10)
        assert chain.budgeted.calls[-1].transport["provider_clock"] == "UNTRUSTED"


def test_the_command_line_clock_statement_is_complete_zoned_and_named():
    assert live._statement(None, None, None) is None
    made = live._statement("2026-12-09T10:15:30Z", "phone (carrier time)", "Kai")
    assert made is not None and made.stated == datetime(2026, 12, 9, 10, 15, 30, tzinfo=UTC)
    for args, code in (
        (("2026-12-09T10:15:30Z", None, "Kai"), "CLOCK_STATEMENT_INCOMPLETE"),
        (("2026-12-09T10:15:30", "phone", "Kai"), "STATED_TIME_NEEDS_A_TIME_ZONE"),
        (("yesterday", "phone", "Kai"), "STATED_TIME_INVALID"),
        (("2026-12-09T10:15:30Z", "phone", "Kai;rm"), "OPERATOR_NAME_INVALID"),
    ):
        with pytest.raises(live.Refused, match=code):
            live._statement(*args)


def test_an_unexpected_parse_failure_reads_as_malformed(monkeypatch):
    import email.utils

    def explode(_: str) -> datetime:
        raise OverflowError("synthetic")

    monkeypatch.setattr(email.utils, "parsedate_to_datetime", explode)
    assert evaluate_date(["Tue, 08 Dec 2026 10:00:00 GMT"]) == (DATE_MALFORMED, None)


# --- the pilot: stop, consumption, and the next approval on the same memory --------------------


@pytest.fixture
async def pilot(tmp_path: Path, wallet_sessions: Any, ledger_db: Callable[[], Any]) -> Pilot:
    return Pilot(tmp_path, wallet_sessions, await ledger_db())


async def _second_approval(budget: SharedBudget, approval_id: str) -> None:
    now = datetime.now(UTC)
    await budget.issue(
        ApprovalSpec(
            approval_id=approval_id,
            scope="WALLET_GRAPH_PILOT",
            provider="HELIUS_FREE",
            methods=METHODS,
            starts_at=now - timedelta(minutes=1),
            ends_at=now + timedelta(hours=2),
            issued_by="test",
            provenance={"test": True},
            **PILOT_CAPS,
        )
    )
    await budget.activate(approval_id, actor="test")


async def test_a_stopped_pilot_is_resumed_under_a_new_approval_with_the_same_selection(pilot):
    await pilot.setup()
    assert pilot.context is not None and pilot.budget is not None
    first = json.loads(pilot.manifest.read_text())
    checked = await live.preflight(
        pilot.context, pilot.manifest, APPROVAL, simulated=True, environ=pilot.environ, listing=""
    )
    assert checked["host_clock"]["attested"] is False
    assert checked["host_clock"]["missing_provider_date"] == "STOPS_THE_RUN"
    # LIVE01's course, simulated: the first answer has no Date, nothing attested.
    stopped = await pilot.run(simulated_faults={"getSignaturesForAddress": ["no_date"]})
    assert stopped["summary"]["stop_reason"] == "PROVIDER_DATE_MISSING"
    assert stopped["http_attempts"] == 1 and stopped["approval_state_after"] == "CONSUMED"
    assert stopped["summary"]["attempted"] == 1 and stopped["summary"]["analysed"] == 0
    assert stopped["provider_clock"] == {"UNTRUSTED": 1}
    with pytest.raises(live.Refused, match="APPROVAL_CONSUMED"):
        await pilot.run()  # the consumed approval never runs again
    async with pilot.wallet_sessions() as session:
        audit_before = sorted(
            (str(row.id), row.outcome)
            for row in (await session.execute(select(provider_calls))).all()
        )
        runs_before = [
            (str(row.run_id), row.status, row.stop_reason)
            for row in (await session.execute(select(analysis_runs))).all()
        ]
    # The next manifest on the same memory: the same selection, the same digest.
    second = await build_manifest(
        pilot.wallet_sessions, now=datetime.now(UTC), fixture=True, database="test"
    )
    assert second["digest"] == first["digest"]
    assert [item["address"] for item in second["entries"]] == [
        item["address"] for item in first["entries"]
    ]
    async with pilot.wallet_sessions() as session:
        rows = (await session.execute(select(analysis_queue))).all()
    old = [row for row in rows if str(row.batch_id) == first["queue_batch"]]
    new = [row for row in rows if str(row.batch_id) == second["queue_batch"]]
    assert {row.state for row in new} == {"QUEUED"} and len(new) == 25
    assert sorted(row.state for row in old) == ["STOPPED"] + ["SUPERSEDED"] * 24
    [kept] = [row for row in old if row.state == "STOPPED"]
    assert kept.note == "PROVIDER_DATE_MISSING"  # the stopped run's evidence stays
    progress = (await WalletViews(pilot.wallet_sessions).analysis_summary())["progress"]
    assert progress["selected"] == 25  # the stopped wallet selected again is one wallet
    await _second_approval(pilot.budget, "FIXTURE_WALLET_GRAPH_PILOT_02")
    with pytest.raises(ManifestRefused, match="MANIFEST_SUPERSEDED"):
        await live.preflight(
            pilot.context,
            pilot.manifest,  # still the first manifest
            "FIXTURE_WALLET_GRAPH_PILOT_02",
            simulated=True,
            environ=pilot.environ,
            listing="",
        )
    pilot.manifest.write_text(json.dumps(second))
    resumed = await live.run_pilot(
        pilot.context,
        pilot.manifest,
        "FIXTURE_WALLET_GRAPH_PILOT_02",
        simulated=True,
        environ=pilot.environ,
        listing="",
        lock=_test_lock,
        simulated_faults={"getSignaturesForAddress": ["no_date"] * 5},
        # The run attests the host clock itself (here: the test's own reading).
        statement=live.ClockStatement(
            stated=datetime.now(UTC), source="test clock (synthetic)", operator="test"
        ),
    )
    assert resumed["host_clock_attested"] is True
    assert resumed["summary"]["stop_reason"] is None
    assert resumed["summary"]["analysed"] >= 1 and resumed["provider_clock"]["UNKNOWN"] == 5
    assert resumed["approval_state_after"] == "CONSUMED"
    async with pilot.wallet_sessions() as session:
        audit_after = {
            str(row.id): row.outcome
            for row in (await session.execute(select(provider_calls))).all()
        }
        runs_after = {
            str(row.run_id): (row.status, row.stop_reason)
            for row in (await session.execute(select(analysis_runs))).all()
        }
    # The first run's audit and record are unchanged.
    assert all(audit_after[key] == outcome for key, outcome in audit_before)
    assert all(runs_after[run_id] == (status, reason) for run_id, status, reason in runs_before)
    states = [row.state for row in await pilot.reservations()]
    assert "RESERVED" not in states
    async with pilot.wallet_sessions() as session:
        rows = (await session.execute(select(analysis_queue))).all()
    old = [row.state for row in rows if str(row.batch_id) == first["queue_batch"]]
    assert sorted(old) == ["STOPPED"] + ["SUPERSEDED"] * 24  # the resumed run revived none
    progress = (await WalletViews(pilot.wallet_sessions).analysis_summary())["progress"]
    assert progress["stopped"] == 0  # selected again and analysed: no longer stopped
    assert progress["selected"] == 25


async def test_the_consumed_approval_cannot_be_issued_again(pilot):
    await pilot.setup()
    assert pilot.budget is not None
    await pilot.run(simulated_faults={"getSignaturesForAddress": ["no_date"]})
    with pytest.raises(BudgetRefused):
        await _second_approval(pilot.budget, APPROVAL)
    info = await pilot.budget.approval(APPROVAL)
    assert info is not None and info["state"] == "CONSUMED"


async def test_the_live01_wallet_approval_is_refused_by_name_even_in_a_fresh_ledger(ledger_db):
    from src.solana.providerbudget import cli

    live01 = "RH_SOLANA_WALLET_GRAPH_LIVE_01"
    with pytest.raises(live.Refused, match="APPROVAL_CONSUMED"):
        live._approval_id(live01, simulated=False)
    with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
        cli._checked_id(live01, live01, {cli.OPERATOR_APPROVAL_ENV: live01})
    clock = Clock()
    budget = await _plain_ledger(ledger_db, clock)  # a ledger that never saw LIVE01
    with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
        await budget.issue(_approval(live01))
    for refused in (
        budget.activate(live01, actor="test"),
        budget.claim(live01, run_token="t", actor="test"),
    ):
        with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
            await refused
    # The next pilot's id is a valid live id (issued only with the operator's approval).
    live02 = "RH_SOLANA_WALLET_GRAPH_LIVE_02"
    assert live._approval_id(live02, simulated=False) == live02
    with pytest.raises(BudgetRefused, match="LIVE_APPROVAL_WITHOUT_OPERATOR_APPROVAL"):
        cli._checked_id(live02, live02, {})


async def test_a_manifest_superseded_after_the_preflight_never_runs(pilot):
    await pilot.setup()
    assert pilot.context is not None

    @contextlib.asynccontextmanager
    async def racing(engine: Any, name: str) -> AsyncIterator[None]:
        # Another manifest is made between the preflight and the run's locks.
        if name == "WALLET_MEMORY":
            await build_manifest(
                pilot.wallet_sessions, now=datetime.now(UTC), fixture=True, database="test"
            )
        yield

    with pytest.raises(ManifestRefused, match="MANIFEST_SUPERSEDED"):
        await live.run_pilot(
            pilot.context,
            pilot.manifest,
            APPROVAL,
            simulated=True,
            environ=pilot.environ,
            listing="",
            lock=racing,
        )
    async with pilot.wallet_sessions() as session:
        sent = (await session.execute(select(provider_calls))).all()
    assert sent == []  # nothing was sent for the superseded selection
