"""The wallet funding pilot: selection manifest, launcher checks, offline end to end.

All creators here are SYNTHETIC (sha256 labels, flagged `is_fixture`) in a
fresh test memory; the provider is `SimulatedHelius`; the ledger is a fresh
test ledger. No socket, no key, no real wallet.
"""

import contextlib
import json
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from src.solana.providerbudget.ledger import (
    CONSUMED_APPROVALS,
    ApprovalSpec,
    ApprovalState,
    BillingPeriodSpec,
    SharedBudget,
    init_ledger,
)
from src.solana.providerbudget.sql import reservations
from src.solana.wallets import live
from src.solana.wallets.history import LEAN_PILOT, hard_maximum
from src.solana.wallets.pilot import (
    PILOT_LIMITS,
    PILOT_SEED,
    ManifestRefused,
    PilotLimits,
    build_manifest,
    manifest_digest,
    verify_against_memory,
    verify_against_queue,
    verify_manifest,
)
from src.solana.wallets.rules import EvidenceType, Verification, WalletRole
from src.solana.wallets.simulated import register_synthetic_creators, synthetic_key
from src.solana.wallets.sql import analysis_queue, analysis_runs, edges, provider_calls
from src.solana.wallets.store import (
    EvidenceSpec,
    RoleSpec,
    SourceSpec,
    add_evidence,
    add_role,
    ensure_source,
    refresh_wallets,
)

APPROVAL = "FIXTURE_WALLET_GRAPH_PILOT"
PILOT_CAPS = {
    "wallet_limit": 50,
    "request_limit": 450,
    "credit_limit": 5_000,
    "max_duration_seconds": 1_800,
}
METHODS = ("getMultipleAccounts", "getSignaturesForAddress", "getTransaction")


def _creators(count: int, prefix: str = "pilot-creator") -> list[str]:
    return [synthetic_key(f"{prefix}:{index}") for index in range(count)]


async def _register_non_fixture(sessions: Any, creators: list[str], now: datetime) -> None:
    """Creators registered from a non-fixture source, as a real import would
    (SYNTHETIC addresses all the same, in a disposable test memory)."""
    source = SourceSpec(
        source_key="test:non-fixture-import",
        kind="OBSERVATION_DB",
        label="test import (synthetic addresses, not flagged fixture)",
        fingerprint="1" * 64,
        provenance={"test": True},
    )
    async with sessions.begin() as session:
        await ensure_source(session, source, now)
        for index, creator in enumerate(creators):
            evidence_id, _ = await add_evidence(
                session,
                EvidenceSpec(
                    evidence_type=EvidenceType.ONCHAIN_ACCOUNT_READ,
                    source_key=source.source_key,
                    subject_kind="CURVE_ACCOUNT",
                    subject=synthetic_key(f"real-curve:{creator}"),
                    known_at=now,
                    content={"creator": creator, "index": index},
                    launch_mint=synthetic_key(f"real-mint:{creator}"),
                    observed_at=now,
                    slot=10 + index,
                ),
                now,
            )
            await add_role(
                session,
                RoleSpec(
                    address=creator,
                    role=WalletRole.CURVE_CREATOR,
                    evidence_id=evidence_id,
                    known_at=now,
                    verification=Verification.VERIFIED_ONCHAIN,
                    observed_at=now,
                    launch_mint=synthetic_key(f"real-mint:{creator}"),
                ),
            )
        await refresh_wallets(session, creators, now)


# --- limits and selection -----------------------------------------------------------


def test_the_pilot_limits_hold_the_profile_s_worst_case():
    worst = hard_maximum(LEAN_PILOT, 25)
    assert worst["requests"] == 450 == PILOT_LIMITS.max_requests
    assert worst["reserved_credits"] == 4_275 <= PILOT_LIMITS.max_reserved_credits
    assert worst["wallets"] <= PILOT_LIMITS.max_total_addresses == 50
    assert LEAN_PILOT.max_total_addresses == 50 and LEAN_PILOT.max_hops == 1
    assert LEAN_PILOT.max_funders_followed == 1
    with pytest.raises(ValueError):
        PilotLimits(priority=21)
    with pytest.raises(ValueError):
        PilotLimits(max_requests=449)
    with pytest.raises(ValueError):
        PilotLimits(max_total_addresses=49)


async def test_the_manifest_is_twenty_priority_plus_five_sampled_verified_creators(
    wallet_sessions,
):
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    await register_synthetic_creators(wallet_sessions, _creators(40), now=now)
    manifest = await build_manifest(wallet_sessions, now=now, fixture=True, database="test")
    assert manifest["counts"] == {
        "eligible": 40,
        "priority": 20,
        "comparison_sample": 5,
        "total": 25,
    }
    assert manifest["seed"] == PILOT_SEED == "wg01-pilot-sample"
    assert manifest["digest"] == manifest_digest(manifest)
    entries = manifest["entries"]
    assert [item["selection"] for item in entries] == ["PRIORITY"] * 20 + ["COMPARISON_SAMPLE"] * 5
    assert len({item["address"] for item in entries}) == 25
    assert {item["address_kind"] for item in entries} == {"SIGNING_KEY"}
    assert {item["verification"] for item in entries} == {"VERIFIED_ONCHAIN"}
    assert {item["history_status"] for item in entries} == {"ANALYSIS_PENDING"}
    assert verify_manifest(manifest, expect_fixture=True) == [item["address"] for item in entries]
    async with wallet_sessions() as session:
        queued = (
            await session.execute(
                select(func.count())
                .select_from(analysis_queue)
                .where(analysis_queue.c.note == "PILOT_MANIFEST")
            )
        ).scalar_one()
    assert queued == 25
    # The same memory and seed select the same creators: the digest is reproducible.
    again = await build_manifest(wallet_sessions, now=now, fixture=True, database="test")
    assert again["digest"] == manifest["digest"]
    assert again["queue_batch"] != manifest["queue_batch"]  # not part of the digest
    other = await build_manifest(
        wallet_sessions, now=now, fixture=True, database="test", seed="another-seed"
    )
    assert [item["address"] for item in other["entries"][:20]] == [
        item["address"] for item in entries[:20]
    ]
    assert other["digest"] != manifest["digest"]


async def test_a_real_selection_never_takes_a_synthetic_creator_and_never_pads(wallet_sessions):
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    await register_synthetic_creators(wallet_sessions, _creators(30), now=now)
    real = _creators(3, "non-fixture")
    await _register_non_fixture(wallet_sessions, real, now)
    manifest = await build_manifest(wallet_sessions, now=now, fixture=False, database="test")
    assert manifest["kind"] == "REAL"
    assert sorted(item["address"] for item in manifest["entries"]) == sorted(real)
    assert manifest["counts"]["total"] == 3  # no automatic extension to 25
    await verify_against_memory(
        wallet_sessions, [item["address"] for item in manifest["entries"]], fixture=False
    )
    with pytest.raises(ManifestRefused, match="MANIFEST_DOES_NOT_MATCH_THE_MEMORY"):
        await verify_against_memory(wallet_sessions, _creators(1), fixture=False)
    with pytest.raises(ManifestRefused, match="MANIFEST_DOES_NOT_MATCH_THE_MEMORY"):
        await verify_against_memory(wallet_sessions, [synthetic_key("unknown")], fixture=False)
    with pytest.raises(ManifestRefused, match="MANIFEST_KIND"):
        verify_manifest(manifest, expect_fixture=True)


async def test_a_memory_without_real_creators_gives_no_runnable_real_manifest(wallet_sessions):
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    await register_synthetic_creators(wallet_sessions, _creators(30), now=now)
    with pytest.raises(ManifestRefused, match="MANIFEST_SIZE"):
        await build_manifest(wallet_sessions, now=now, fixture=False, database="test")


def _resign(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["digest"] = manifest_digest(manifest)
    return manifest


async def test_a_changed_manifest_is_refused(wallet_sessions):
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    await register_synthetic_creators(wallet_sessions, _creators(30), now=now)
    good = await build_manifest(wallet_sessions, now=now, fixture=True, database="test")

    def copy() -> dict[str, Any]:
        return json.loads(json.dumps(good))

    unsigned = copy()
    unsigned["entries"][0]["address"] = synthetic_key("swapped")
    extra = copy()
    extra["entries"].append({**extra["entries"][-1], "address": synthetic_key("26th")})
    duplicate = copy()
    duplicate["entries"][1]["address"] = duplicate["entries"][0]["address"]
    wider = copy()
    wider["limits"]["max_total_addresses"] = 60
    order = copy()
    order["entries"][0], order["entries"][-1] = order["entries"][-1], order["entries"][0]
    unverified = copy()
    unverified["entries"][0]["verification"] = "PROVIDER_STATED"
    program = copy()
    program["entries"][0]["address_kind"] = "OFF_CURVE"
    cases = [
        (unsigned, "MANIFEST_DIGEST"),
        (_resign(extra), "MANIFEST_SIZE"),
        (_resign(duplicate), "MANIFEST_DUPLICATE"),
        (_resign(wider), "MANIFEST_LIMITS"),
        (_resign(order), "MANIFEST_ORDER"),
        (_resign(unverified), "MANIFEST_NOT_VERIFIED"),
        (_resign(program), "MANIFEST_NOT_A_SIGNING_KEY"),
        ({"manifest_version": "wallet-graph-pilot-v1"}, "MANIFEST_KIND"),
        ({}, "MANIFEST_VERSION"),
    ]
    for manifest, code in cases:
        with pytest.raises(ManifestRefused, match=code):
            verify_manifest(manifest, expect_fixture=True)


# --- launcher checks ------------------------------------------------------------------


def test_other_provider_consumers_are_found_but_not_this_process_or_its_parents():
    listing = "\n".join(
        [
            "   1     0 /sbin/launchd",
            " 500     1 -zsh",
            " 600   500 uv run python -m src.solana.wallets.live run --manifest m",
            " 601   600 python -m src.solana.wallets.live run --manifest m",
            " 700     1 python -m src.solana.live.run --approval X",
            " 701     1 /bin/bash scripts/run-live.sh",
            " 702     1 /bin/bash scripts/run-live-discovery.sh",
            " 703     1 python -m src.solana.wallets.live run --manifest other",
            " 704     1 uvicorn src.api.main:app --port 8100",
            " 705     1 next-server (v15)",
            " 706     1 python -m src.solana.wallets.live preflight --manifest m",
        ]
    )
    found = live.process_consumers(601, listing)
    assert found == [
        {"pid": 700, "kind": "OBSERVER"},
        {"pid": 701, "kind": "OBSERVER_LAUNCHER"},
        {"pid": 702, "kind": "OBSERVER_LAUNCHER"},
        {"pid": 703, "kind": "WALLET_PILOT"},
    ]
    assert all(set(item) == {"pid", "kind"} for item in found)  # never a command line
    assert live.exclusivity(None, listing=" 601   600 python x\n")["exclusive"] is True


def test_an_unverifiable_key_file_holder_means_no_exclusivity(tmp_path, monkeypatch):
    path = tmp_path / "key"
    path.write_text("x")
    monkeypatch.setattr(live, "key_file_openers", lambda *_: None)
    assert live.exclusivity(path, listing="")["exclusive"] is False
    monkeypatch.setattr(live, "key_file_openers", lambda *_: [4242])
    assert live.exclusivity(path, listing="")["exclusive"] is False


def test_approval_ids_are_bound_to_their_transport_and_never_reused():
    assert live._approval_id("RH_SOLANA_WALLET_GRAPH_LIVE_01", simulated=False)
    assert live._approval_id("FIXTURE_E2E", simulated=True)
    for value, simulated in (
        ("FIXTURE_E2E", False),
        ("RH_SOLANA_WALLET_GRAPH_LIVE_01", True),
        ("RH_SOLANA_WALLET_GRAPH_LIVE_1", False),
        ("anything", False),
        *((item, False) for item in CONSUMED_APPROVALS),
    ):
        with pytest.raises(live.Refused):
            live._approval_id(value, simulated=simulated)


def _info(**changes: Any) -> dict[str, Any]:
    values = {
        "state": ApprovalState.ACTIVE,
        "claimed": False,
        "scope": "WALLET_GRAPH_PILOT",
        "provider": "HELIUS_FREE",
        "methods": list(METHODS),
        **PILOT_CAPS,
    }
    values.update(changes)
    return values


def test_only_an_unclaimed_active_pilot_sized_approval_passes():
    assert live.check_approval(_info())
    for changes, code in (
        ({"state": ApprovalState.ISSUED}, "APPROVAL_ISSUED"),
        ({"state": ApprovalState.CONSUMED}, "APPROVAL_CONSUMED"),
        ({"claimed": True}, "APPROVAL_ALREADY_CLAIMED"),
        ({"scope": "WALLET_GRAPH_TEST"}, "APPROVAL_SCOPE"),
        ({"provider": "HELIUS_DEVELOPER"}, "APPROVAL_PROVIDER"),
        ({"methods": [*METHODS, "getBalance"]}, "APPROVAL_METHODS"),
        ({"wallet_limit": 51}, "APPROVAL_EXCEEDS_PILOT_LIMITS"),
        ({"request_limit": 451}, "APPROVAL_EXCEEDS_PILOT_LIMITS"),
        ({"credit_limit": 5_001}, "APPROVAL_EXCEEDS_PILOT_LIMITS"),
        ({"max_duration_seconds": 1_801}, "APPROVAL_EXCEEDS_PILOT_LIMITS"),
    ):
        with pytest.raises(live.Refused, match=code):
            live.check_approval(_info(**changes))
    with pytest.raises(live.Refused, match="APPROVAL_UNKNOWN"):
        live.check_approval(None)


def test_the_transport_logs_that_would_show_the_url_are_silenced():
    import logging

    live._quiet_transport_logs()
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        assert logger.level == logging.WARNING and logger.propagate is False


# --- offline end to end ------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _test_lock(engine: Any, name: str) -> AsyncIterator[None]:
    """The SQLite test memory has no advisory locks; PostgreSQL runs use the real ones."""
    del engine, name
    yield


class Pilot:
    def __init__(self, tmp_path: Path, wallet_sessions: Any, ledger_sessions: Any) -> None:
        self.tmp_path = tmp_path
        self.wallet_sessions, self.ledger_sessions = wallet_sessions, ledger_sessions
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.environ = {live.STATE_DIR_ENV: str(self.state)}
        self.manifest = tmp_path / "manifest.json"
        self.budget: SharedBudget | None = None
        self.context: live.Context | None = None

    async def setup(self, *, creators: int = 30, valid: timedelta = timedelta(hours=2)) -> None:
        now = datetime.now(UTC)
        await register_synthetic_creators(self.wallet_sessions, _creators(creators), now=now)
        manifest = await build_manifest(
            self.wallet_sessions, now=now, fixture=True, database="test"
        )
        self.manifest.write_text(json.dumps(manifest))
        ledger_id = await init_ledger(
            self.ledger_sessions,
            label="pilot-e2e",
            now=now,
            periods=[
                BillingPeriodSpec(
                    provider="HELIUS_FREE",
                    period_id="test-period",
                    starts_at=now - timedelta(days=2),
                    ends_at=now + timedelta(days=28),
                    provider_plan_credits=1_000_000,
                    reserved_limit=1_000_000,
                    provenance={"test": True},
                )
            ],
            statements=[],
        )
        self.budget = SharedBudget(self.ledger_sessions, ledger_id=ledger_id)
        await self.budget.issue(
            ApprovalSpec(
                approval_id=APPROVAL,
                scope="WALLET_GRAPH_PILOT",
                provider="HELIUS_FREE",
                methods=METHODS,
                starts_at=now - timedelta(minutes=1),
                ends_at=now + valid,
                issued_by="test",
                provenance={"test": True},
                **PILOT_CAPS,
            )
        )
        await self.budget.activate(APPROVAL, actor="test")
        wallet_engine = self.wallet_sessions.kw["bind"]
        self.context = live.Context(
            wallet_engine,
            self.wallet_sessions,
            self.ledger_sessions.kw["bind"],
            self.budget,
            "test",
        )

    async def run(self, **extra: Any) -> dict[str, Any]:
        assert self.context is not None
        return await live.run_pilot(
            self.context,
            self.manifest,
            APPROVAL,
            simulated=True,
            environ=self.environ,
            listing="",
            lock=_test_lock,
            **extra,
        )

    async def reservations(self) -> list[Any]:
        async with self.ledger_sessions() as session:
            return list((await session.execute(select(reservations))).all())


@pytest.fixture
async def pilot(tmp_path, wallet_sessions, ledger_db: Callable[[], Any]) -> Pilot:
    return Pilot(tmp_path, wallet_sessions, await ledger_db())


async def test_the_simulated_pilot_runs_within_every_cap_and_cannot_start_twice(pilot):
    await pilot.setup()
    assert pilot.context is not None and pilot.budget is not None
    checked = await live.preflight(
        pilot.context,
        pilot.manifest,
        APPROVAL,
        simulated=True,
        environ=pilot.environ,
        listing="",
    )
    assert checked["primaries"] == 25 and checked["key_file"] == "NOT_USED_SIMULATED"
    assert checked["effective_limits"]["hard_maximum"]["requests"] <= 450
    result = await pilot.run()
    summary = result["summary"]
    assert summary["stop_reason"] is None
    assert result["http_attempts"] == result["requests_audited"] <= 450
    assert 0 < result["reserved_credits"] <= 5_000
    assert summary["distinct_addresses"] <= 50 and summary["addresses_limit_hit"] == 0
    assert result["approval_state_after"] == "CONSUMED"
    rows = await pilot.reservations()
    assert {row.state for row in rows} == {"SETTLED"} and len(rows) == result["http_attempts"]
    async with pilot.wallet_sessions() as session:
        audited = (
            await session.execute(select(func.count()).select_from(provider_calls))
        ).scalar_one()
        run = (await session.execute(select(analysis_runs))).one()
        funding = (
            await session.execute(
                select(func.count(func.distinct(edges.c.target_address))).where(
                    edges.c.relation == "FUNDING_PROVEN"
                )
            )
        ).scalar_one()
    assert audited == result["http_attempts"] and run.status == "FINISHED"
    assert funding >= 25  # each synthetic creator was funded once from an empty balance
    # The approval is consumed: a second start is refused before anything is sent.
    with pytest.raises(live.Refused, match="APPROVAL_CONSUMED"):
        await pilot.run()
    assert len(await pilot.reservations()) == len(rows)


async def test_a_rate_limit_halts_the_pilot_and_consumes_the_approval(pilot):
    await pilot.setup()
    result = await pilot.run(simulated_faults={"getTransaction": ["rate_limit"]})
    assert result["summary"]["stop_reason"] == "PROVIDER_RATE_LIMITED"
    assert result["approval_state_after"] == "CONSUMED"
    # Halted at the first 429: no further request, no funder followed.
    assert result["http_attempts"] == result["requests_audited"]
    assert result["summary"]["distinct_addresses"] <= 2
    assert result["not_reached"] > 0  # nothing retried, nothing continued
    with pytest.raises(live.Refused, match="APPROVAL_CONSUMED"):
        await pilot.run()


async def test_a_stop_file_ends_the_run_in_a_controlled_way(pilot):
    await pilot.setup()
    sent: list[str] = []

    def on_send(method: str) -> None:
        sent.append(method)
        if len(sent) == 5:
            (pilot.state / live.STOP_FILE).touch()

    result = await pilot.run(simulated_on_send=on_send)
    assert result["summary"]["stop_reason"] == "STOP_REQUESTED"
    assert result["http_attempts"] == 5 and result["approval_state_after"] == "CONSUMED"
    # With the stop file still there, nothing starts again.
    with pytest.raises(live.Refused):
        await pilot.run()


async def test_another_consumer_appearing_during_the_run_stops_it(pilot, monkeypatch):
    await pilot.setup()
    scans = iter([True])  # the preflight sees exclusivity; the first re-scan does not

    def scan(key_file: Any, *, listing: str | None = None) -> dict[str, Any]:
        return {"exclusive": next(scans, False)}

    monkeypatch.setattr(live, "exclusivity", scan)
    monkeypatch.setattr(live, "RESCAN_SECONDS", 0.0)
    result = await pilot.run()
    assert result["summary"]["stop_reason"] == "EXCLUSIVITY_LOST"
    assert result["http_attempts"] == 0 and result["approval_state_after"] == "CONSUMED"


async def test_a_crashed_run_is_closed_without_releasing_what_may_have_been_sent(pilot):
    await pilot.setup()

    def crash(method: str) -> None:
        raise SystemExit("process killed while a request was on the wire")

    with pytest.raises(SystemExit):
        await pilot.run(simulated_on_send=crash)
    assert pilot.context is not None and pilot.budget is not None
    rows = await pilot.reservations()
    assert [row.state for row in rows] == ["RESERVED"]  # send status unknown: kept counted
    async with pilot.wallet_sessions() as session:
        run = (await session.execute(select(analysis_runs))).one()
    assert run.status == "RUNNING"
    info = await pilot.budget.approval(APPROVAL)
    assert info is not None and info["state"] == "ACTIVE" and info["claimed"]
    with pytest.raises(live.Refused, match="APPROVAL_ALREADY_CLAIMED"):
        await pilot.run()
    with pytest.raises(live.Refused, match="RUN_APPROVAL_MISMATCH"):
        await live.close_run(pilot.context, run.run_id, "FIXTURE_OTHER", lock=_test_lock)
    taken: list[str] = []

    @contextlib.asynccontextmanager
    async def recording(engine: Any, name: str) -> AsyncIterator[None]:
        taken.append(name)
        yield

    closed = await live.close_run(pilot.context, run.run_id, APPROVAL, lock=recording)
    assert taken == ["LEDGER", "WALLET_MEMORY"]  # never closed under a live run's locks
    assert closed["status"] == "FAILED" and closed["approval_state"] == "CONSUMED"
    with pytest.raises(live.Refused, match="RUN_NOT_RUNNING"):
        await live.close_run(pilot.context, run.run_id, APPROVAL, lock=_test_lock)
    async with pilot.wallet_sessions() as session:
        audit = [row.outcome for row in (await session.execute(select(provider_calls))).all()]
    assert audit == ["IN_FLIGHT"]  # the request on the wire is in the audit
    with pytest.raises(live.Refused, match="APPROVAL_CONSUMED"):
        await pilot.run()
    assert [row.state for row in await pilot.reservations()] == ["RESERVED"]


async def test_a_real_run_takes_no_simulation_hooks(pilot):
    await pilot.setup()
    assert pilot.context is not None
    with pytest.raises(live.Refused, match="SIMULATION_HOOKS_ON_A_REAL_RUN"):
        await live.run_pilot(
            pilot.context,
            pilot.manifest,
            APPROVAL,
            simulated=False,
            environ=pilot.environ,
            lock=_test_lock,
        )


def test_pilot_limits_are_fixed_values():
    assert replace(PILOT_LIMITS) == PilotLimits()


# --- controlled approval issuance (synthetic only) -------------------------------------


def test_only_a_pilot_approval_with_fixed_caps_can_be_issued_from_the_command_line():
    import asyncio

    from src.solana.providerbudget import cli
    from src.solana.providerbudget.ledger import BudgetRefused

    assert cli.PILOT_CAPS == PILOT_CAPS and cli.PILOT_METHODS == METHODS
    assert cli._checked_id("FIXTURE_X", "FIXTURE_X", {}) == "FIXTURE_X"
    live_id = "RH_SOLANA_WALLET_GRAPH_LIVE_01"
    operator = {cli.OPERATOR_APPROVAL_ENV: live_id}
    assert cli._checked_id(live_id, live_id, operator) == live_id
    for value, confirm, environ, code in (
        ("FIXTURE_X", "FIXTURE_Y", {}, "APPROVAL_ID_NOT_CONFIRMED"),
        (live_id, live_id, {}, "LIVE_APPROVAL_WITHOUT_OPERATOR_APPROVAL"),
        (live_id, live_id, {cli.OPERATOR_APPROVAL_ENV: "RH_SOLANA_WALLET_GRAPH_LIVE_02"}, None),
        ("RH_SOLANA_LIVE_OBSERVATION_02", "RH_SOLANA_LIVE_OBSERVATION_02", {}, "APPROVAL_CONSUMED"),
        ("ANYTHING_ELSE", "ANYTHING_ELSE", {}, "APPROVAL_ID_NOT_A_WALLET_GRAPH_PILOT"),
    ):
        with pytest.raises(BudgetRefused, match=code):
            cli._checked_id(value, confirm, environ)
    with pytest.raises(BudgetRefused, match="NAME_INVALID"):
        cli._name("x; rm -rf /")
    # No cap is a parameter: a wider approval cannot be asked for.
    for flag in ("--credit-limit", "--request-limit", "--wallet-limit", "--methods"):
        with pytest.raises(SystemExit):
            asyncio.run(
                cli.run(
                    [
                        "issue-wallet-pilot-approval",
                        "--approval-id",
                        "FIXTURE_X",
                        "--confirm-approval-id",
                        "FIXTURE_X",
                        "--operator",
                        "op",
                        "--order",
                        "o",
                        flag,
                        "1",
                    ],
                    {},
                )
            )


def test_the_pilot_command_refuses_without_its_databases_and_never_overwrites(tmp_path, capsys):
    import asyncio

    assert asyncio.run(live.run(["stop"], {})) == live.REFUSED
    state = tmp_path / "state"
    state.mkdir()
    environ = {live.STATE_DIR_ENV: str(state)}
    assert asyncio.run(live.run(["stop"], environ)) == 0 and (state / live.STOP_FILE).exists()
    for argv in (
        ["manifest", "--out", str(tmp_path / "m.json")],
        ["preflight", "--manifest", "m", "--approval-id", "FIXTURE_X"],
        ["run", "--manifest", "m", "--approval-id", "RH_SOLANA_WALLET_GRAPH_LIVE_01"],
    ):
        assert asyncio.run(live.run(argv, environ)) == live.REFUSED
    assert "REFUSED" in capsys.readouterr().err


async def test_a_manifest_edited_with_a_recomputed_digest_is_refused(pilot):
    await pilot.setup(creators=40)
    assert pilot.context is not None
    manifest = json.loads(pilot.manifest.read_text())
    chosen = {item["address"] for item in manifest["entries"]}
    other = next(item for item in _creators(40) if item not in chosen)
    manifest["entries"][0] = {**manifest["entries"][0], "address": other}
    manifest["digest"] = manifest_digest(manifest)  # a valid digest for the forgery
    verify_manifest(manifest, expect_fixture=True)  # it passes the file checks
    pilot.manifest.write_text(json.dumps(manifest))
    with pytest.raises(ManifestRefused, match="MANIFEST_DOES_NOT_MATCH_THE_QUEUE"):
        await pilot.run()
    async with pilot.ledger_sessions() as session:
        assert (
            await session.execute(select(func.count()).select_from(reservations))
        ).scalar_one() == 0


async def test_a_finished_run_whose_approval_could_not_be_consumed_is_closed_later(
    pilot, monkeypatch
):
    await pilot.setup()
    assert pilot.context is not None and pilot.budget is not None
    budget = pilot.budget

    async def broken_finish(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("ledger connection lost")

    monkeypatch.setattr(budget, "finish", broken_finish)
    with pytest.raises(RuntimeError):
        await pilot.run()
    monkeypatch.undo()
    info = await budget.approval(APPROVAL)
    assert info is not None and info["state"] == "ACTIVE" and info["claimed"]
    async with pilot.wallet_sessions() as session:
        run = (await session.execute(select(analysis_runs))).one()
    assert run.status == "FINISHED"
    closed = await live.close_run(pilot.context, run.run_id, APPROVAL, lock=_test_lock)
    assert closed == {"run_id": str(run.run_id), "status": "FINISHED", "approval_state": "CONSUMED"}


async def test_the_real_lock_refuses_a_second_holder():
    import os

    from sqlalchemy.ext.asyncio import create_async_engine

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL advisory locks need TEST_DATABASE_URL")
    engine = create_async_engine(url)
    try:
        async with live.advisory_lock(engine, "WALLET_MEMORY"):
            with pytest.raises(live.Refused, match="PILOT_ALREADY_RUNNING_ON_WALLET_MEMORY"):
                async with live.advisory_lock(engine, "WALLET_MEMORY"):
                    pass
        async with live.advisory_lock(engine, "WALLET_MEMORY"):
            pass  # released after the first holder left
    finally:
        await engine.dispose()


async def test_a_manifest_pointed_at_another_queue_batch_or_reordered_is_refused(pilot):
    """Found in review: any batch (e.g. from `build-queue`) was accepted."""
    from src.solana.wallets.priority import build_queue

    await pilot.setup(creators=40)
    assert pilot.context is not None
    genuine = json.loads(pilot.manifest.read_text())
    batch, chosen = await build_queue(
        pilot.wallet_sessions, now=datetime.now(UTC), limit=20, sample_size=5, seed="other"
    )
    forged = {
        **genuine,
        "queue_batch": str(batch),
        "seed": "other",
        "entries": [
            {
                **genuine["entries"][0],
                "rank": rank,
                "address": item.address,
                "selection": "COMPARISON_SAMPLE" if item.comparison_sample else "PRIORITY",
            }
            for rank, item in enumerate(chosen, start=1)
        ],
    }
    forged["digest"] = manifest_digest(forged)
    with pytest.raises(ManifestRefused, match="MANIFEST_DOES_NOT_MATCH_THE_QUEUE"):
        await verify_against_queue(pilot.wallet_sessions, forged)
    reordered = {**genuine, "entries": list(genuine["entries"])}
    first, second = reordered["entries"][0], reordered["entries"][1]
    reordered["entries"][0] = {**second, "rank": 1}
    reordered["entries"][1] = {**first, "rank": 2}
    reordered["digest"] = manifest_digest(reordered)
    with pytest.raises(ManifestRefused, match="MANIFEST_DOES_NOT_MATCH_THE_QUEUE"):
        await verify_against_queue(pilot.wallet_sessions, reordered)
    await verify_against_queue(pilot.wallet_sessions, genuine)  # the real one still passes


@pytest.mark.parametrize(
    ("flag", "env", "allowed"),
    [
        (None, None, False),
        ("RH_SOLANA_WALLET_GRAPH_LIVE_01", None, False),
        (None, "RH_SOLANA_WALLET_GRAPH_LIVE_01", False),
        ("RH_SOLANA_WALLET_GRAPH_LIVE_01", "RH_SOLANA_WALLET_GRAPH_LIVE_02", False),
        ("RH_SOLANA_WALLET_GRAPH_LIVE_02", "RH_SOLANA_WALLET_GRAPH_LIVE_01", False),
        ("RH_SOLANA_WALLET_GRAPH_LIVE_01", "RH_SOLANA_WALLET_GRAPH_LIVE_01", True),
    ],
)
async def test_a_real_run_needs_both_confirmations_naming_its_approval(
    tmp_path, monkeypatch, capsys, flag, env, allowed
):
    """Behaviour, not source order: the command line reaches `run_pilot` with
    `--transport helius` only when flag and environment both name the approval.
    `run_pilot` is a stub here; nothing is opened, read or sent."""
    reached: list[str] = []

    async def fake_open(environ: Any, *, ledger: bool = True) -> Any:
        return object()

    async def fake_close(context: Any) -> None:
        return None

    async def fake_run_pilot(context: Any, manifest: Any, approval_id: str, **kwargs: Any) -> Any:
        assert kwargs["simulated"] is False
        reached.append(approval_id)
        return {"stub": True, "summary": {"stop_reason": None}}

    monkeypatch.setattr(live, "_open", fake_open)
    monkeypatch.setattr(live, "_close", fake_close)
    monkeypatch.setattr(live, "run_pilot", fake_run_pilot)
    argv = [
        "run",
        "--manifest",
        str(tmp_path / "manifest.json"),
        "--approval-id",
        "RH_SOLANA_WALLET_GRAPH_LIVE_01",
        "--transport",
        "helius",
    ]
    if flag is not None:
        argv += ["--confirm-live-provider-calls", flag]
    environ = {} if env is None else {live.LIVE_CONFIRM_ENV: env}
    code = await live.run(argv, environ)
    if allowed:
        assert code == 0 and reached == ["RH_SOLANA_WALLET_GRAPH_LIVE_01"]
    else:
        assert code == live.REFUSED and reached == []
        assert "LIVE_CALLS_NOT_CONFIRMED" in capsys.readouterr().err


def test_a_process_list_without_this_process_is_not_exclusive(monkeypatch):
    """Found in review: `ps` exiting 0 with nothing usable counted as exclusive."""
    import subprocess

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: Done())
    monkeypatch.setattr(live, "_binary", lambda candidates: candidates[0])  # never vacuous
    assert live.process_consumers(os.getpid()) is None
    assert live.exclusivity(None)["exclusive"] is False


async def test_a_real_run_never_takes_an_injected_process_list(pilot):
    """Found in review: `listing` could replace the real scan on a real run."""
    await pilot.setup()
    assert pilot.context is not None
    for call in (live.preflight, live.run_pilot):
        with pytest.raises(live.Refused, match="SIMULATION_HOOKS_ON_A_REAL_RUN"):
            await call(
                pilot.context,
                pilot.manifest,
                "RH_SOLANA_WALLET_GRAPH_LIVE_01",
                simulated=False,
                environ=pilot.environ,
                listing="",
            )
    assert await pilot.reservations() == []
