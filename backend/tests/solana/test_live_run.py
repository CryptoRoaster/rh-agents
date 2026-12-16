"""The command line refuses a live run without approval, before any connection."""

import sys

import pytest

from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.run import (
    APPROVED_ORDER,
    CONSUMED_APPROVALS,
    DISCOVERY_APPROVALS,
    DISCOVERY_APPROVED_ORDER,
    LIVE03,
    LIVE03_APPROVAL,
    DiscoveryApproval,
    Refused,
    approve_discovery,
    check_bound_database,
    check_discovery_duration,
    claim_approval,
    main,
    provider_host,
)

DB = {
    "SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@/solana_never_reached?host=/nonexistent"
}
# LIVE03's own database name, on a socket that does not exist: never reached.
LIVE03_DB = {
    "SOLANA_DISCOVERY_DATABASE_URL": (
        "postgresql+asyncpg://u@/solana_discovery_live02?host=/nonexistent"
    )
}
LIVE03_KEY = {"SOLANA_LIVE_OBSERVATION_APPROVAL": LIVE03_APPROVAL}
LIVE04_DB = {
    "SOLANA_DISCOVERY_DATABASE_URL": (
        "postgresql+asyncpg://u@/solana_discovery_live04?host=/nonexistent"
    )
}
LIVE04_KEY = {"SOLANA_LIVE_OBSERVATION_APPROVAL": "RH_SOLANA_LIVE_OBSERVATION_04"}
URLS = {
    "SOLANA_RPC_HTTP_URL": "https://rpc.example.invalid/?api-key=secret",
    "SOLANA_RPC_WS_URL": "wss://rpc.example.invalid/?api-key=secret",
}


@pytest.mark.parametrize(
    ("environ", "argv", "message"),
    [
        (DB | URLS, ["live"], "not approved"),
        (DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": "yes"}, ["live"], "not approved"),
        # Approval 01 is consumed (LIVE01): no run starts under it again, on
        # any database, whatever its URLs or duration.
        (DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER}, ["live"], "consumed"),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER},
            ["live", "--duration", "60"],
            "consumed",
        ),
        # discovery-live: approval 02 is consumed (LIVE02) and no other is open.
        (DB | URLS, ["discovery-live"], "not approved"),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER},
            ["discovery-live"],
            "consumed",
        ),
        # LIVE04 is consumed (2026-12-12): its own database, duration, code
        # version and URLs no longer open it, and neither does anything else.
        (DB | URLS | LIVE04_KEY, ["discovery-live"], "consumed"),
        (LIVE04_DB | URLS | LIVE04_KEY, ["discovery-live", "--duration", "60"], "consumed"),
        (LIVE04_DB | URLS | LIVE04_KEY, ["discovery-live"], "consumed"),
        (
            LIVE04_DB | URLS | LIVE04_KEY | {"SOLANA_LIVE_CODE_SHA": "0" * 40},
            ["discovery-live"],
            "consumed",
        ),
        # LIVE05 is consumed (2026-12-14): its own database no longer opens it.
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": "RH_SOLANA_LIVE_OBSERVATION_05"},
            ["discovery-live"],
            "consumed",
        ),
        (
            URLS
            | {
                "SOLANA_LIVE_OBSERVATION_APPROVAL": "RH_SOLANA_LIVE_OBSERVATION_05",
                "SOLANA_DISCOVERY_DATABASE_URL": (
                    "postgresql+asyncpg://u@/solana_discovery_live05?host=/nonexistent"
                ),
            },
            ["discovery-live"],
            "consumed",
        ),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": "RH_SOLANA_LIVE_OBSERVATION_06"},
            ["discovery-live"],
            "not approved",
        ),
        # LIVE03 is consumed (2026-12-11): its own database, duration and URL
        # no longer open it, and neither does anything else.
        (LIVE03_DB | URLS | LIVE03_KEY, ["discovery-live"], "consumed"),
        (LIVE03_DB | URLS | LIVE03_KEY, ["discovery-live", "--duration", "60"], "consumed"),
        (DB | URLS | LIVE03_KEY, ["discovery-live"], "consumed"),
        (
            LIVE03_DB | LIVE03_KEY | {"SOLANA_RPC_HTTP_URL": "http://rpc.example.invalid"},
            ["discovery-live"],
            "consumed",
        ),
        # Consumed whatever else the call carries: a fresh database, a shorter
        # run or other URLs never reopen its budget.
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": DISCOVERY_APPROVED_ORDER},
            ["discovery-live"],
            "consumed",
        ),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": DISCOVERY_APPROVED_ORDER},
            ["discovery-live", "--duration", "60"],
            "consumed",
        ),
        (
            DB
            | {
                "SOLANA_LIVE_OBSERVATION_APPROVAL": DISCOVERY_APPROVED_ORDER,
                "SOLANA_RPC_HTTP_URL": "http://x",
            },
            ["discovery-live"],
            "consumed",
        ),
        # The synthetic depth run is bounded like a live one.
        (DB, ["depth-fixture", "--duration", "30"], "depth-fixture lasts"),
        (DB, ["depth-fixture", "--duration", "4561"], "depth-fixture lasts"),
        ({"SOLANA_RPC_HTTP_URL": "x"}, ["status"], "not set"),
        (
            {"SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@h/rh_agents"},
            ["migrate"],
            "solana",
        ),
    ],
)
def test_refusals_happen_before_any_connection(environ, argv, message, capsys):
    sys.modules.pop("src.solana.live.net", None)
    assert main(argv, environ) == 2
    assert message in capsys.readouterr().err
    assert "src.solana.live.net" not in sys.modules  # the network module was never loaded


def test_provider_urls_are_reduced_to_scheme_and_host():
    assert provider_host(URLS["SOLANA_RPC_WS_URL"]) == "wss://rpc.example.invalid"


def test_a_future_discovery_approval_still_needs_https_and_the_duration_cap():
    # The guards a new, separately approved order would pass through.
    spec = DiscoveryApproval(
        key="RH_SOLANA_FUTURE_ORDER",
        database="solana_future",
        max_duration_seconds=600,
        run_limits={},
        allowed_methods=frozenset({"getMultipleAccounts"}),
        helius_attempts_per_second=1,
        helius_credit_rate=(10, 60.0),
    )
    future = {spec.key: spec}
    environ = {
        "SOLANA_LIVE_OBSERVATION_APPROVAL": spec.key,
        "SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@/solana_future?host=/x",
    }
    with pytest.raises(Refused, match="https"):
        approve_discovery(environ | {"SOLANA_RPC_HTTP_URL": "http://x"}, future)
    with pytest.raises(Refused, match="bound to the database solana_future"):
        approve_discovery(environ | URLS | DB, future)
    with pytest.raises(Refused, match="not database"):  # a parameter that connects elsewhere
        approve_discovery(
            environ
            | URLS
            | {
                "SOLANA_DISCOVERY_DATABASE_URL": (
                    "postgresql+asyncpg://u@/solana_future?host=/x&database=solana_x"
                )
            },
            future,
        )
    assert approve_discovery(environ | URLS, future) == (URLS["SOLANA_RPC_HTTP_URL"], spec)
    for duration in (0, -1, 4561):
        with pytest.raises(Refused, match="at most 4560"):
            check_discovery_duration(duration)
    check_discovery_duration(4560)
    with pytest.raises(Refused, match="at most 600"):
        check_discovery_duration(601, spec.max_duration_seconds)
    check_discovery_duration(600, spec.max_duration_seconds)


def test_live03_is_consumed_and_its_limits_stay_on_record():
    # LIVE03 is not open (no approval is, since the continuous pilot); it keeps the
    # order RH-SOLANA-LIVE-OBSERVATION-03 word for word, as the record of what
    # its one run was allowed to do.
    assert LIVE03_APPROVAL not in DISCOVERY_APPROVALS
    assert set(DISCOVERY_APPROVALS) == set()
    assert LIVE03_APPROVAL in CONSUMED_APPROVALS
    assert LIVE03.database == "solana_discovery_live02"
    assert LIVE03.max_duration_seconds == 3600
    assert dict(LIVE03.run_limits) == {
        Provider.HELIUS_FREE: PeriodLimits(credits=1500, requests=1500),
        Provider.PUMPPORTAL_FREE: PeriodLimits(
            credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
        ),
    }
    assert LIVE03.allowed_methods == {
        "getMultipleAccounts",
        "getSignatureStatuses",
        "getTokenLargestAccounts",
        "getTransaction",
    }
    assert LIVE03.helius_attempts_per_second == 5
    assert LIVE03.helius_credit_rate == (100, 300.0)  # > 20 credits/min over 5 min
    environ = LIVE03_DB | URLS | LIVE03_KEY
    with pytest.raises(Refused, match="consumed"):
        approve_discovery(environ)
    with pytest.raises(Refused, match="consumed"):  # even handed its own definition
        approve_discovery(environ, {LIVE03.key: LIVE03})


def test_discovery_live_hands_every_guard_of_its_approval_to_the_observer():
    # The live branch builds its config from the approval alone, guards on.
    import inspect

    from src.solana.live import run

    source = inspect.getsource(run.command)
    branch = source[source.index('if args.command == "discovery-live":\n        helius_url') :]
    branch = branch[: branch.index("return await _discovery_live(")]
    # The run after its checks lives in one helper; read in sequence it is the
    # same branch (checks first, then claim, then the network).
    helper = inspect.getsource(run._discovery_live)
    branch += helper[: helper.index("    finally:")]
    for item in (
        "approval_key=approval.key",
        "run_limits=dict(approval.run_limits)",
        "stop_on_helius_exhausted=True",
        "allowed_methods=approval.allowed_methods",
        "helius_attempts_per_second=approval.helius_attempts_per_second",
        "helius_credit_rate=approval.helius_credit_rate",
        "single_run=True",
        "run_scope=True",
        "ceiling = duration_ceiling(approval)",
        "check_discovery_duration(args.duration, approval.max_duration_seconds, ceiling)",
        "ladder=approval.ladder",
        "caps=approval.caps or EnrichmentCaps()",
        "stop_on_rate_limited=approval.stop_on_rate_limited",
        "depth=approval.depth",
        "run_id=run_id",
    ):
        assert item in branch, item
    # Everything that proves and claims happens before the network module is
    # imported, in this order: code, database, exclusivity, host, database claim.
    order = [
        "code_version(environ)",
        "await check_bound_database(sessions, approval)",
        "check_exclusive(os.getpid())",
        "claim_approval(",
        "await claim_in_database(sessions, approval, record)",
        "await shared.budget.claim(",
        "from src.solana.live import net",
    ]
    positions = [branch.index(item) for item in order]
    assert positions == sorted(positions)


def test_every_used_live_approval_is_consumed_and_never_accepted_again():
    used = {
        APPROVED_ORDER,
        DISCOVERY_APPROVED_ORDER,
        LIVE03_APPROVAL,
        "RH_SOLANA_LIVE_OBSERVATION_04",
        "RH_SOLANA_LIVE_OBSERVATION_05",
        "RH_SOLANA_CONTINUOUS_PILOT_01",
        "RH_SOLANA_CONTINUOUS_PILOT_02",
        "RH_SOLANA_CONTINUOUS_PILOT_03",
        "RH_SOLANA_CONTINUOUS_PILOT_04",
    }
    assert used == CONSUMED_APPROVALS
    for key in sorted(used):
        with pytest.raises(Refused, match="consumed"):
            approve_discovery({"SOLANA_LIVE_OBSERVATION_APPROVAL": key} | URLS, frozenset({key}))


def test_an_approval_is_marked_used_on_this_machine_once(tmp_path):
    marker = claim_approval(tmp_path, LIVE03_APPROVAL)
    assert marker.stat().st_mode & 0o777 == 0o600
    assert marker.parent.stat().st_mode & 0o777 == 0o700
    with pytest.raises(Refused, match="already used on this machine"):
        claim_approval(tmp_path, LIVE03_APPROVAL)
    claim_approval(tmp_path, "RH_SOLANA_OTHER")  # another key is another marker


def test_a_marker_directory_others_can_write_is_refused(tmp_path):
    directory = tmp_path / ".local/state/rh-solana-observer/approvals"
    directory.mkdir(parents=True)
    directory.chmod(0o777)
    with pytest.raises(Refused, match="mode 0700"):
        claim_approval(tmp_path, LIVE03_APPROVAL)


async def test_the_connected_database_must_be_the_approved_one(live_sessions):
    import os
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy.engine import make_url

    from src.solana.discovery.sql import observer_runs

    url = os.environ.get("TEST_DATABASE_URL")
    name = make_url(url).database if url else "observation"  # the fixture's database
    spec = DiscoveryApproval(
        key="RH_SOLANA_FUTURE_ORDER",
        database=name,
        max_duration_seconds=60,
        run_limits={},
        allowed_methods=frozenset({"getMultipleAccounts"}),
        helius_attempts_per_second=1,
        helius_credit_rate=(10, 60.0),
        predecessor_key="RH_SOLANA_EARLIER_ORDER",
    )
    other = DiscoveryApproval(**{**spec.__dict__, "database": "solana_discovery_live02"})
    with pytest.raises(Refused, match="connected to"):
        await check_bound_database(live_sessions, other)
    with pytest.raises(Refused, match="holds the stopped run of RH_SOLANA_EARLIER_ORDER"):
        await check_bound_database(live_sessions, spec)
    now = datetime.now(UTC)
    async with live_sessions.begin() as session:
        await session.execute(
            observer_runs.insert().values(
                run_id=uuid4(),
                mode="LIVE_OBSERVE",
                is_fixture=False,
                budget_key="RH_SOLANA_EARLIER_ORDER",
                provider_host="fixture://x",
                program_id="x",
                commitment="processed",
                started_at=now,
                heartbeat_at=now,
                stopped_at=None,  # still running (or crashed): not a finished predecessor
                stop_reason=None,
                ws_state="DISCONNECTED",
                stats={},
            )
        )
    with pytest.raises(Refused, match="holds the stopped run"):
        await check_bound_database(live_sessions, spec)
    async with live_sessions.begin() as session:
        await session.execute(observer_runs.update().values(stopped_at=now, stop_reason="X"))
    await check_bound_database(live_sessions, spec)  # the approved database: accepted
