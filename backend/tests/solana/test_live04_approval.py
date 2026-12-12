"""LIVE04's approval: exactly the order's limits, one run, bound and claimed once.

Nothing here reaches a provider or an operative database: the databases are
the test fixture's (SQLite file or a throwaway PostgreSQL schema), the git
repository is a temporary one, and the process list is given as text.
"""

import dataclasses
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

from src.solana.discovery.sql import launches, observer_runs
from src.solana.evidence import schema_v4
from src.solana.live.codeversion import CodeVersionRefused, code_version
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedRefused
from src.solana.live.costs import HELIUS_RESERVED_CREDITS, PeriodLimits, Provider
from src.solana.live.run import (
    CONSUMED_APPROVALS,
    DISCOVERY_APPROVALS,
    LIVE04,
    LIVE04_APPROVAL,
    Refused,
    approve_discovery,
    check_bound_database,
    check_exclusive,
    claim_approval,
    claim_in_database,
    database_identity,
    limits_digest,
    limits_document,
)
from src.solana.persistence import MIGRATIONS


def test_live04_is_consumed_and_keeps_exactly_the_ordered_limits():
    # Its one run took place (2026-12-12): consumed, never accepted again, and
    # its definition stays the record of what the run was allowed to do.
    assert LIVE04_APPROVAL not in DISCOVERY_APPROVALS
    assert LIVE04_APPROVAL in CONSUMED_APPROVALS
    environ = {
        "SOLANA_LIVE_OBSERVATION_APPROVAL": LIVE04_APPROVAL,
        "SOLANA_DISCOVERY_DATABASE_URL": (
            "postgresql+asyncpg://u@/solana_discovery_live04?host=/nonexistent"
        ),
        "SOLANA_RPC_HTTP_URL": "https://rpc.example.invalid/?api-key=secret",
    }
    with pytest.raises(Refused, match="consumed"):
        approve_discovery(environ)
    with pytest.raises(Refused, match="consumed"):  # even handed its own definition
        approve_discovery(environ, {LIVE04.key: LIVE04})
    assert LIVE04.database == "solana_discovery_live04"
    assert LIVE04.max_duration_seconds == 4_560  # provider window ≤ 4560 s
    assert dict(LIVE04.run_limits) == {
        Provider.HELIUS_FREE: PeriodLimits(credits=18_000, requests=6_000),
        Provider.PUMPPORTAL_FREE: PeriodLimits(
            credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
        ),
    }
    assert LIVE04.helius_credit_rate == (2_000, 300.0)
    assert LIVE04.helius_attempts_per_second == 5
    assert LIVE04.allowed_methods == {
        "getMultipleAccounts",
        "getSignatureStatuses",
        "getTokenLargestAccounts",
        "getTransaction",
        "getSignaturesForAddress",
    }
    assert LIVE04.schema_version == 4 == len(MIGRATIONS)
    assert LIVE04.fresh_database and LIVE04.stop_on_rate_limited
    assert LIVE04.exclusive and LIVE04.bind_claim and LIVE04.predecessor_key is None
    depth = LIVE04.depth
    assert depth is not None
    assert depth.max_followed == 60
    assert depth.discovery_seconds == 2_700  # discovery ≤ 45 min
    assert depth.follow_seconds == 1_800  # follow-up ≤ 30 min per launch
    assert depth.discovery_seconds + depth.follow_seconds <= LIVE04.max_duration_seconds
    assert depth.max_transactions == 10
    assert depth.max_queue == 400
    assert depth.creator_depth == 2
    assert depth.holder_offsets == (20, 60, 180, 420, 900)


def test_the_conservative_reservation_is_the_ordered_one():
    assert HELIUS_RESERVED_CREDITS["getMultipleAccounts"] == 1
    assert HELIUS_RESERVED_CREDITS["getTokenLargestAccounts"] == 1
    assert HELIUS_RESERVED_CREDITS["getTransaction"] == 10
    assert HELIUS_RESERVED_CREDITS["getSignaturesForAddress"] == 10


def test_the_limits_digest_names_every_limit():
    digest = limits_digest(LIVE04)
    assert len(digest) == 64 and digest == limits_digest(LIVE04)
    raised = dataclasses.replace(
        LIVE04,
        run_limits={
            **LIVE04.run_limits,
            Provider.HELIUS_FREE: PeriodLimits(credits=18_001, requests=6_000),
        },
    )
    assert limits_digest(raised) != digest
    document = limits_document(LIVE04)
    assert document["run_limits"]["HELIUS_FREE"]["credits"] == 18_000
    assert document["depth"]["max_followed"] == 60


def test_a_depth_collection_needs_its_own_scope_and_a_credit_cap():
    base = {
        "mode": CombinedMode.FIXTURE,
        "approval_key": "FIXTURE-X",
        "duration_seconds": 4_560,
        "depth": LIVE04.depth,
    }
    with pytest.raises(CombinedRefused, match="own run"):
        CombinedConfig(**base, run_limits=dict(LIVE04.run_limits))
    with pytest.raises(CombinedRefused, match="credit cap"):
        CombinedConfig(**base, run_limits={Provider.HELIUS_FREE: PeriodLimits()}, run_scope=True)
    with pytest.raises(CombinedRefused, match="within the provider window"):
        CombinedConfig(
            **{**base, "duration_seconds": 600},
            run_limits=dict(LIVE04.run_limits),
            run_scope=True,
        )


def _fixture_name() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    return make_url(url).database if url else "observation"


async def test_the_database_must_be_fresh_and_at_schema_4(live_sessions):
    spec = dataclasses.replace(LIVE04, database=_fixture_name())
    await check_bound_database(live_sessions, spec)  # fresh, at 4: accepted
    with pytest.raises(Refused, match="schema 5"):
        await check_bound_database(live_sessions, dataclasses.replace(spec, schema_version=5))
    async with live_sessions.begin() as session:
        await session.execute(
            observer_runs.insert().values(
                run_id=uuid4(),
                mode="FIXTURE",
                is_fixture=True,
                budget_key="FIXTURE-EARLIER",
                provider_host="fixture://x",
                program_id="x",
                commitment="processed",
                started_at=datetime.now(UTC),
                heartbeat_at=datetime.now(UTC),
                ws_state="DISCONNECTED",
                stats={},
            )
        )
    with pytest.raises(Refused, match="fresh database"):
        await check_bound_database(live_sessions, spec)
    with pytest.raises(Refused, match="connected to"):
        await check_bound_database(live_sessions, LIVE04)


async def test_the_approval_is_claimed_once_in_its_database(live_sessions):
    run_id = uuid4()
    record = {
        "run_id": str(run_id),
        "claimed_at": datetime.now(UTC).isoformat(),
        "code_version": "a" * 40,
        "database_identity": await database_identity(live_sessions),
        "provider_hosts": "wss://pumpportal.fun+https://mainnet.helius-rpc.com",
        "limits_digest": limits_digest(LIVE04),
        "limits": limits_document(LIVE04),
        "duration_seconds": 4_560,
    }
    await claim_in_database(live_sessions, LIVE04, record)
    with pytest.raises(Refused, match="already claimed"):
        await claim_in_database(live_sessions, LIVE04, record | {"run_id": str(uuid4())})
    async with live_sessions() as session:
        rows = list((await session.execute(select(schema_v4.approval_claims))).mappings())
    assert len(rows) == 1
    assert rows[0]["approval_key"] == LIVE04_APPROVAL and str(rows[0]["run_id"]) == str(run_id)
    assert rows[0]["limits_digest"] == limits_digest(LIVE04)
    async with live_sessions() as session:
        assert (await session.execute(select(launches))).first() is None  # nothing else written


def test_the_host_marker_is_single_use_and_names_the_run(tmp_path):
    record = {"approval_key": LIVE04_APPROVAL, "run_id": str(uuid4()), "code_version": "b" * 40}
    marker = claim_approval(tmp_path, LIVE04_APPROVAL, record)
    assert json.loads(marker.read_text()) == record
    assert marker.stat().st_mode & 0o777 == 0o600
    with pytest.raises(Refused, match="already used on this machine"):
        claim_approval(tmp_path, LIVE04_APPROVAL, record)


def test_exclusivity_refuses_another_consumer_and_an_unreadable_list():
    own = os.getpid()
    alone = f"{own} 1 python -m src.solana.live.run discovery-live\n"
    check_exclusive(own, listing=alone)
    other = alone + "4242 1 python -m src.solana.wallets.live run --manifest m\n"
    with pytest.raises(Refused, match="WALLET_PILOT"):
        check_exclusive(own, listing=other)
    observer = alone + "4343 1 uv run python -m src.solana.live.run discovery-live\n"
    with pytest.raises(Refused, match="OBSERVER"):
        check_exclusive(own, listing=observer)


def _repository(path: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    (path / "file.txt").write_text("one\n")
    git("add", "file.txt")
    git("commit", "-q", "-m", "one")
    return git("rev-parse", "HEAD")


def test_the_code_version_is_the_named_commit_unchanged(tmp_path):
    head = _repository(tmp_path)
    assert code_version({"SOLANA_LIVE_CODE_SHA": head}, repository=tmp_path) == head
    with pytest.raises(CodeVersionRefused, match="40 hex"):
        code_version({}, repository=tmp_path)
    with pytest.raises(CodeVersionRefused, match="not at the approved"):
        code_version({"SOLANA_LIVE_CODE_SHA": "f" * 40}, repository=tmp_path)
    (tmp_path / "file.txt").write_text("changed\n")
    with pytest.raises(CodeVersionRefused, match="tracked changes"):
        code_version({"SOLANA_LIVE_CODE_SHA": head}, repository=tmp_path)
