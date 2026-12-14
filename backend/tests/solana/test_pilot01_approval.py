"""RH_SOLANA_CONTINUOUS_PILOT_01: defined to its order's limits, and not open."""

from datetime import UTC, datetime

import pytest

from src.solana.live.combined import LOCAL_DRAIN_LIMIT_SECONDS
from src.solana.live.costs import Provider
from src.solana.live.deadlines import RunDeadlines
from src.solana.live.ladder import LADDER_RULE
from src.solana.live.run import (
    APPROVAL_ENV,
    APPROVED_RUN_DATABASES,
    CONSUMED_APPROVALS,
    DISCOVERY_APPROVALS,
    HTTP_URL_ENV,
    LIVE04,
    LIVE05,
    MAX_DISCOVERY_LIVE_DURATION,
    MAX_PILOT_DURATION,
    PILOT01,
    PILOT01_APPROVAL,
    Refused,
    approve_discovery,
    check_discovery_duration,
    duration_ceiling,
    limits_digest,
    limits_document,
    main,
)

# Order RH-CONTINUOUS-OBSERVATION-PILOT-01: 120 min in all, shutdown included.
ORDER_TOTAL_SECONDS = 7_200


def test_the_pilot_approval_is_open_for_its_own_database_only():
    assert dict(DISCOVERY_APPROVALS) == {PILOT01_APPROVAL: PILOT01}
    assert PILOT01_APPROVAL not in CONSUMED_APPROVALS
    environ = {
        APPROVAL_ENV: PILOT01_APPROVAL,
        HTTP_URL_ENV: "https://rpc.invalid/?api-key=never-sent",
        "SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@/solana_continuous_pilot01",
    }
    url, approval = approve_discovery(environ)
    assert approval is PILOT01 and url.startswith("https://rpc.invalid/")
    for other in ("solana_discovery_live05", "solana_continuous_pilot02"):
        with pytest.raises(Refused, match="bound to the database"):
            approve_discovery(
                environ | {"SOLANA_DISCOVERY_DATABASE_URL": f"postgresql+asyncpg://u@/{other}"}
            )


def test_the_pilot_limits_are_the_orders():
    helius = PILOT01.run_limits[Provider.HELIUS_FREE]
    pump = PILOT01.run_limits[Provider.PUMPPORTAL_FREE]
    assert (helius.credits, helius.requests) == (2_000, 1_500)
    assert (pump.ws_messages, pump.ws_bytes, pump.reconnects) == (10_000, 20_000_000, 20)
    assert PILOT01.helius_attempts_per_second == 5
    assert PILOT01.helius_credit_rate == (2_000, 300.0)
    assert PILOT01.database == "solana_continuous_pilot01"
    assert PILOT01.fresh_database and PILOT01.exclusive and PILOT01.bind_claim
    assert PILOT01.shared_ledger and PILOT01.stop_on_rate_limited
    assert PILOT01.predecessor_key is None
    assert PILOT01.ladder is not None and PILOT01.depth is not None
    assert PILOT01.ladder.max_concurrent_deep == 10
    assert PILOT01.ladder.budget_credits <= helius.credits
    assert PILOT01.depth.selection == LADDER_RULE
    assert PILOT01.depth.max_mayhem_targeted == 0


def test_the_whole_pilot_ends_within_the_orders_two_hours():
    started = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    deadlines = RunDeadlines.build(
        started,
        approved_seconds=PILOT01.max_duration_seconds,
        local_drain_limit_seconds=LOCAL_DRAIN_LIMIT_SECONDS,
    )
    assert (deadlines.watchdog_kill_at - started).total_seconds() <= ORDER_TOTAL_SECONDS


def test_the_pilot_ceiling_applies_to_the_pilot_only():
    assert duration_ceiling(PILOT01) == MAX_PILOT_DURATION
    assert duration_ceiling(LIVE05) == MAX_DISCOVERY_LIVE_DURATION
    check_discovery_duration(6_900, PILOT01.max_duration_seconds, duration_ceiling(PILOT01))
    with pytest.raises(Refused):
        check_discovery_duration(6_901, PILOT01.max_duration_seconds, duration_ceiling(PILOT01))
    with pytest.raises(Refused):
        # A non-pilot approval never borrows the pilot's longer ceiling.
        check_discovery_duration(MAX_DISCOVERY_LIVE_DURATION + 1, 10_000, duration_ceiling(LIVE05))


def test_earlier_approvals_keep_their_recorded_limits_digest():
    # Digests of df13a59 (main before this change): adding the pilot changed nothing
    # an earlier run was bound to.
    assert limits_digest(LIVE04) == (
        "bb53bdf1d2083cc8b2db20bc42b783f4b5c44e410feee30e420a3762682cbf36"
    )
    assert limits_digest(LIVE05) == (
        "7ef0147149b5d213fac213bb40c2fe44464e24b68af383ab9b0dc037f5401228"
    )
    assert "ladder" not in limits_document(LIVE05)
    document = limits_document(PILOT01)
    assert document["order"] == "RH-CONTINUOUS-OBSERVATION-PILOT-01"
    assert document["ladder"]["max_concurrent_deep"] == 10


@pytest.mark.parametrize("name", sorted(APPROVED_RUN_DATABASES))
def test_the_fixture_pilot_never_writes_into_an_approved_runs_database(name, tmp_path, capsys):
    environ = {"SOLANA_DISCOVERY_DATABASE_URL": f"postgresql+asyncpg://u@/{name}"}
    args = ["pilot-fixture", "--duration", "60", "--pilot-dir", str(tmp_path / "p")]
    assert main(args, environ) == 2
    assert "never into an approved run" in capsys.readouterr().err
    assert not (tmp_path / "p").exists()
