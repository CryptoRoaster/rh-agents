"""PILOT03's rules one by one: paced budget, ladder v2, late plan, merged reads, approval.

Pure units (no database, no provider). The end-to-end run on the synthetic
stream is `test_pilot03_flow`.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest

from src.solana.live.depth import CATCH_UP, DepthCollector, DepthConfig, DepthRefused
from src.solana.live.enrichment import Plan, ReadItem, merge_plan, merged_calls
from src.solana.live.ladder import LADDER_RULE, Ladder, LadderConfig, LadderRefused, Stage
from src.solana.live.pacing import PacedBudget, PacingRefused, Priority
from src.solana.live.run import (
    APPROVED_RUN_DATABASES,
    CONSUMED_APPROVALS,
    DISCOVERY_APPROVALS,
    LIVE04,
    LIVE05,
    PILOT01,
    PILOT02,
    PILOT03,
    Refused,
    approve_discovery,
    limits_digest,
    limits_document,
)
from tests.solana.test_ladder import at, lid, read

T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


def budget(**overrides: Any) -> PacedBudget:
    spent = overrides.pop("spent_value", 0)
    values: dict[str, Any] = {
        "cap_credits": 2_000,
        "started_at": T0,
        "burst_credits": 150,
        "pace_credits_per_day": 10_400,
        "cap_requests": 1_500,
        "spent": lambda: spent,
    }
    values.update(overrides)
    return PacedBudget(**values)


# -- paced budget -------------------------------------------------------------------


def test_the_day_plan_paces_the_run_not_the_run_cap() -> None:
    item = budget()
    assert item.paced(T0) == 150
    # 10 400 a day is 433 an hour: PILOT02's ladder allowed 1 200 an hour.
    assert item.paced(T0 + timedelta(hours=1)) == 150 + 433
    assert item.paced(T0 + timedelta(seconds=6_900)) == 150 + 830
    assert item.paced(T0 + timedelta(days=2)) == 2_000  # never above the run cap


def test_exactly_one_pace_and_sane_bounds() -> None:
    with pytest.raises(PacingRefused):
        budget(horizon_seconds=6_000)  # both
    with pytest.raises(PacingRefused):
        budget(pace_credits_per_day=None)  # neither
    with pytest.raises(PacingRefused):
        budget(routine_floor=-1)
    with pytest.raises(PacingRefused):
        budget().reserve("x", T0, -1)


def test_a_reservation_keeps_its_credits_for_its_due_time() -> None:
    item = budget(burst_credits=50)
    now = T0
    assert item.headroom(now) == 50
    # A window due in 10 min needs 21 credits: the pace adds 72 by then, so the
    # spend now is not limited by it.
    item.reserve("w1", now + timedelta(minutes=10), 21)
    assert item.headroom(now) == 50
    # A large one due soon is held back from what may be spent now.
    item.reserve("w2", now + timedelta(seconds=60), 60)
    assert item.headroom(now) == 50 + 7 - 60  # paced(60 s) = 57; 57 - 60 < 0
    assert not item.admits(now, 1, reason="TEST")
    assert item.refusals == {"TEST": 1}
    item.release("w2")
    assert item.admits(now, 50)


def test_a_due_reservation_counts_now_and_the_baseline_keeps_its_share() -> None:
    item = budget(burst_credits=100, baseline_per_second=0.05)
    item.reserve("due", T0 - timedelta(seconds=1), 30)
    assert item.headroom(T0) == 70
    item.reserve("later", T0 + timedelta(seconds=600), 60)
    # By 600 s: paced 172, the baseline's 30, both reservations 90 → 52.
    assert item.headroom(T0) == min(70, 172 - 90 - 30)


def test_routine_work_leaves_a_floor_critical_work_may_use() -> None:
    item = budget(burst_credits=20, routine_floor=10)
    assert item.admits(T0, 15, priority=Priority.CRITICAL)
    assert not item.admits(T0, 15, priority=Priority.ROUTINE)


def test_the_request_cap_bounds_the_headroom() -> None:
    item = budget(cap_requests=10, spent_requests=lambda: 8)
    item.reserve("r", T0 + timedelta(minutes=5), 0, requests=1)
    assert item.headroom(T0) == 1


# -- ladder v2 ----------------------------------------------------------------------


def v2_ladder(item: PacedBudget | None = None, **overrides: Any) -> Ladder:
    values: dict[str, Any] = {
        "budget_credits": 2_000,
        "horizon_seconds": 6_000,
        "deep_follow_seconds": 1_200,
        "explore_share": Decimal(0),
        "pace_credits_per_day": 10_400,
        "early_check_at_seconds": 90,
    }
    values.update(overrides)
    config = LadderConfig(**values)
    plan = (
        None
        if item is None
        else (lambda detected, now: ((now, 20), (now + timedelta(seconds=600), 21)))
    )
    return Ladder(config, started_at=T0, journal=lambda _: None, budget=item, deep_plan=plan)


def test_v1_digests_stay_as_they_ran() -> None:
    v1 = LadderConfig(budget_credits=2_000, horizon_seconds=6_000, deep_follow_seconds=1_200)
    assert "pace_credits_per_day" not in v1.document()
    assert v1.version == LADDER_RULE == "frugal-ladder-v1"
    assert PILOT03.ladder is not None and PILOT03.ladder.version == "frugal-ladder-v2"
    with pytest.raises(LadderRefused):
        LadderConfig(
            budget_credits=2_000,
            horizon_seconds=6_000,
            deep_follow_seconds=1_200,
            early_check_at_seconds=300,  # not before the check
        )


def test_the_v2_ladder_paces_by_the_day_plan() -> None:
    item = v2_ladder()
    assert item.paced(T0 + timedelta(hours=1)) == 150 + 433


def test_an_early_move_is_watched_and_a_quiet_early_read_releases_nothing() -> None:
    item = v2_ladder(deep_promote_growth=Decimal(10))
    for n in (1, 2):
        item.claim(lid(n), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(1, 10, 1_000), read(2, 10, 1_000)], at(20))
    item.observe([read(1, 90, 1_200), read(2, 90, 1_000)], at(95))
    item.step(at(95), spent=4)
    assert (item.tracks[lid(1)].stage, item.tracks[lid(1)].reason) == (
        Stage.WATCH,
        "ACTIVE_EARLY",
    )
    assert item.tracks[lid(2)].stage == Stage.PROBE  # judged at the regular check


def test_a_promotion_waits_when_its_plan_does_not_fit_the_pace() -> None:
    used = [0]
    tight = budget(burst_credits=25, spent=lambda: used[0])
    item = v2_ladder(tight, deep_promote_growth=Decimal("0.0001"))
    item.claim(lid(1), T0, T0)
    item.step(T0, spent=0)
    used[0] = 30  # the probe and the run's other reads: the pace is nearly spent
    item.observe([read(1, 10, 1_000)], at(20))
    item.observe([read(1, 90, 1_500)], at(95))
    item.step(at(95), spent=30)
    # paced(95 s) = 25 + 11 = 36; spent 30; the plan's 20 due now do not fit.
    track = item.tracks[lid(1)]
    assert track.stage == Stage.WATCH and track.waiting_reason == "DEEP_PACED"
    # It waits, it is not dropped: once the pace has caught up it is promoted.
    item.observe([read(1, 300, 2_000)], at(305))
    item.step(at(305), spent=30)
    assert track.stage == Stage.DEEP_FOLLOW


# -- depth v3: the late plan --------------------------------------------------------


def late(config: DepthConfig, detected: datetime, now: datetime) -> tuple[list[Any], list[Any]]:
    holder = SimpleNamespace(config=config)
    return DepthCollector.late_plan(holder, detected, now, now + timedelta(seconds=1_200))  # type: ignore[arg-type]


def test_a_launch_promoted_late_gets_what_is_still_reachable_and_a_catch_up() -> None:
    assert PILOT03.depth is not None
    detected = T0
    selected = T0 + timedelta(seconds=330)  # PILOT02's average selection
    planned, dropped = late(PILOT03.depth, detected, selected)
    # The early observation is out of reach: recorded closed, never planned or missed.
    assert ("EARLY_OBSERVATION", None, "WINDOW_PASSED_BEFORE_SELECTION") in dropped
    assert not any(need == "EARLY_OBSERVATION" for need, *_ in planned)
    # A trade window at once, reaching back to the creation.
    catch_up = [p for p in planned if p[0] == "TRADE_ACTIVITY" and p[4] == CATCH_UP]
    assert len(catch_up) == 1 and catch_up[0][1] == selected
    # Later windows at their offsets; the passed holder offset (300) becomes one capture now.
    trade_dues = sorted(p[1] for p in planned if p[0] == "TRADE_ACTIVITY")
    assert trade_dues == [
        selected,
        detected + timedelta(seconds=600),
        detected + timedelta(seconds=1_200),
    ]
    holders = sorted((p[1], p[4]) for p in planned if p[0] == "HOLDER_CAPTURE")
    assert holders == [(selected, CATCH_UP), (detected + timedelta(seconds=900), None)]


def test_an_early_promotion_keeps_the_early_observation() -> None:
    assert PILOT03.depth is not None
    planned, dropped = late(PILOT03.depth, T0, T0 + timedelta(seconds=20))
    assert any(p[0] == "EARLY_OBSERVATION" for p in planned)
    assert not any(d[0] == "EARLY_OBSERVATION" for d in dropped)


def test_the_late_plan_is_pure() -> None:
    assert PILOT03.depth is not None
    first = late(PILOT03.depth, T0, T0 + timedelta(seconds=400))
    assert first == late(PILOT03.depth, T0, T0 + timedelta(seconds=400))


def test_v3_bounds() -> None:
    assert PILOT03.depth is not None
    with pytest.raises(DepthRefused):
        DepthConfig(late_plan=True)  # without the ladder rule
    with pytest.raises(DepthRefused):
        DepthConfig(selection=LADDER_RULE, curve_in_pass=True)  # without the late plan
    assert PILOT03.depth.runner == "depth-runner-v3"
    assert PILOT02.depth is not None and PILOT02.depth.runner != "depth-runner-v3"


# -- merged reads -------------------------------------------------------------------


def record(n: int) -> Any:
    return SimpleNamespace(id=uuid5(NAMESPACE_URL, f"r-{n}"), mint=f"mint-{n}")


def test_a_launch_due_twice_is_read_once_and_a_mint_rides_only_for_free() -> None:
    a, b, c = record(1), record(2), record(3)
    plan = Plan(accounts=[c], snapshots=[a])
    items = merge_plan(plan, [(a, "LADDER_CHECK"), (b, "DEPTH_CURVE")], stale_mints={a.id, b.id})
    assert [(i.record.id, i.purpose) for i in items] == [
        (a.id, "OUTCOME"),
        (b.id, "DEPTH_CURVE"),
        (c.id, "DISCOVERY"),
    ]
    # Five keys fit one call: both stale mints ride along.
    assert merged_calls(items) == 1
    assert [i.mint for i in items] == [True, True, True]


def test_a_mint_refresh_never_adds_a_call() -> None:
    records = [record(n) for n in range(100)]
    plan = Plan(snapshots=records)
    items = merge_plan(plan, [], stale_mints={r.id for r in records})
    assert merged_calls(items) == 1  # 100 curves fill the call: no mint fits
    assert not any(item.mint for item in items)
    small = merge_plan(Plan(snapshots=records[:60]), [], stale_mints={r.id for r in records})
    assert merged_calls(small) == 1 and sum(i.mint for i in small) == 40


def test_merged_calls_counts_keys_in_hundreds() -> None:
    items = [ReadItem(record(n), "OUTCOME", n % 2 == 0) for n in range(80)]
    assert merged_calls(items) == 2  # 120 keys


# -- the approval -------------------------------------------------------------------


def test_pilot03_is_consumed_after_its_one_run_and_keeps_its_limits() -> None:
    # It ran once (2026-12-15, run 649a1dfb): no database reopens it, in code
    # or in a ledger.
    from src.solana.providerbudget.ledger import CONSUMED_APPROVALS as LEDGER_CONSUMED
    from src.solana.providerbudget.ledger import RETIRED_APPROVALS

    assert PILOT03.key == "RH_SOLANA_CONTINUOUS_PILOT_03"
    assert PILOT03.database == "solana_continuous_pilot03"
    assert PILOT03.key not in DISCOVERY_APPROVALS
    assert PILOT03.key in CONSUMED_APPROVALS
    assert PILOT03.key in LEDGER_CONSUMED and PILOT03.key in RETIRED_APPROVALS
    environ = {
        "SOLANA_LIVE_OBSERVATION_APPROVAL": PILOT03.key,
        "SOLANA_RPC_HTTP_URL": "https://rpc.invalid/?api-key=never-sent",
    }
    for database in ("solana_continuous_pilot03", "solana_continuous_pilot02"):
        with pytest.raises(Refused, match="is consumed"):
            approve_discovery(
                environ | {"SOLANA_DISCOVERY_DATABASE_URL": f"postgresql+asyncpg://u@/{database}"}
            )
    # The rules frozen before any outcome: the digest the start approval names.
    assert limits_digest(PILOT03) == (
        "0cd774c9e20b17dea7354041c65de5236e3389e6416cb4cf5d82e31382e4e553"
    )
    assert PILOT03.database in APPROVED_RUN_DATABASES
    # The limits of PILOT02, unchanged.
    assert PILOT03.run_limits == PILOT02.run_limits
    assert PILOT03.max_duration_seconds == PILOT02.max_duration_seconds
    assert PILOT03.helius_attempts_per_second == PILOT02.helius_attempts_per_second == 5
    assert PILOT03.helius_credit_rate == PILOT02.helius_credit_rate
    assert PILOT03.start_attempts == PILOT02.start_attempts
    assert PILOT03.require_main_ci and PILOT03.max_activation_age_seconds == 300
    assert PILOT03.allowed_methods == PILOT02.allowed_methods
    assert PILOT03.ladder is not None and PILOT03.depth is not None
    assert PILOT03.ladder.max_concurrent_deep == 10 and PILOT03.ladder.max_deep_total == 30
    assert PILOT03.ladder.pace_credits_per_day == 10_400
    assert limits_document(PILOT03)["pilot_options"]["merged_reads"] is True


def test_earlier_approvals_keep_their_digests() -> None:
    # As they ran (pinned elsewhere too): the new options add nothing to them.
    pinned = (
        (LIVE04, "bb53bdf1d208"),
        (LIVE05, "7ef0147149b5"),
        (PILOT01, "b5c6d76db364"),
        (PILOT02, "86e061cb9771"),
    )
    for approval, prefix in pinned:
        assert limits_digest(approval).startswith(prefix), approval.key
        assert "pilot_options" not in limits_document(approval)
