"""The frugal observation ladder: pacing, backpressure, release, promotion, no look-ahead."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from src.solana.live.ladder import (
    CurveRead,
    Ladder,
    LadderConfig,
    LadderRefused,
    Stage,
    Transition,
)

T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


def lid(n: int) -> UUID:
    return uuid5(NAMESPACE_URL, f"launch-{n}")


def config(**overrides: object) -> LadderConfig:
    values: dict[str, object] = {
        "budget_credits": 2_000,
        "horizon_seconds": 5_400,
        "deep_follow_seconds": 1_200,
        "explore_share": Decimal(0),
    }
    values.update(overrides)
    return LadderConfig(**values)  # type: ignore[arg-type]


def read(
    n: int, seconds: float, quote: int, token: int = 1_000_000, complete: bool = False
) -> CurveRead:
    return CurveRead(lid(n), T0 + timedelta(seconds=seconds), quote, token, complete)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def ladder(**overrides: object) -> tuple[Ladder, list[Transition]]:
    journal: list[Transition] = []
    return Ladder(config(**overrides), started_at=T0, journal=journal.append), journal


def test_bounds_are_refused() -> None:
    with pytest.raises(LadderRefused):
        config(max_concurrent_deep=11)
    with pytest.raises(LadderRefused):
        config(deep_follow_seconds=1_801)
    with pytest.raises(LadderRefused):
        config(watch_at_seconds=(300,))
    with pytest.raises(LadderRefused):
        config(explore_share=Decimal(1))


def test_a_claim_is_tracked_once_and_starts_claim_only() -> None:
    item, journal = ladder()
    item.claim(lid(1), T0, T0)
    item.claim(lid(1), T0, at(1))
    assert item.tracks[lid(1)].stage == Stage.CLAIM_ONLY
    assert item.duplicates["CLAIM"] == 1
    assert [t.to_stage for t in journal] == [Stage.CLAIM_ONLY]


def test_probes_are_paced_and_the_rest_stays_claim_only() -> None:
    item, _ = ladder(burst_credits=2, budget_credits=100, horizon_seconds=5_000)
    for n in range(5):
        item.claim(lid(n), T0, T0)
    item.step(T0, spent=0)
    stages = [item.tracks[lid(n)].stage for n in range(5)]
    assert stages.count(Stage.PROBE) == 2
    reasons = sorted(item.tracks[lid(n)].reason for n in range(5))
    assert reasons == ["ADMITTED", "ADMITTED", "PACED", "PACED", "PACED"]
    paced = next(n for n in range(5) if item.tracks[lid(n)].reason == "PACED")
    # Paced claims are never called inactive and may still be probed later.
    item.step(at(100), spent=2)
    assert item.tracks[lid(paced)].stage == Stage.PROBE


def test_backpressure_and_the_probe_window() -> None:
    item, _ = ladder(max_active=1)
    item.claim(lid(1), T0, T0)
    item.claim(lid(2), T0, T0)
    item.step(T0, spent=0)
    assert item.tracks[lid(2)].reason == "BACKPRESSURE"
    item.step(at(181), spent=0)
    assert item.tracks[lid(2)].stage == Stage.CLAIM_ONLY
    assert item.tracks[lid(2)].reason == "PROBE_WINDOW_PASSED"


def test_unchanged_at_the_check_is_released_and_a_move_is_watched() -> None:
    item, _ = ladder(deep_promote_growth=Decimal(10))
    for n in (1, 2):
        item.claim(lid(n), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(1, 20, 1_000), read(2, 20, 1_000)], at(30))
    item.observe([read(1, 300, 1_005), read(2, 300, 1_100)], at(310))
    item.step(at(310), spent=2)
    assert (item.tracks[lid(1)].stage, item.tracks[lid(1)].reason) == (
        Stage.RELEASED,
        "RELEASED_INACTIVE",
    )
    assert (item.tracks[lid(2)].stage, item.tracks[lid(2)].reason) == (
        Stage.WATCH,
        "ACTIVE_AT_CHECK",
    )


def test_exploration_keeps_some_unchanged_launches_watched() -> None:
    item, _ = ladder(explore_share=Decimal("0.5"))
    for n in range(40):
        item.claim(lid(n), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(n, 20, 1_000) for n in range(40)], at(30))
    item.observe([read(n, 300, 1_000) for n in range(40)], at(310))
    item.step(at(310), spent=0)
    reasons = {item.tracks[lid(n)].reason for n in range(40)}
    assert reasons == {"RELEASED_INACTIVE", "EXPLORE_UNCHANGED"}


def test_a_missing_read_is_state_unknown_never_inactive() -> None:
    item, _ = ladder()
    item.claim(lid(1), T0, T0)
    item.claim(lid(2), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(1, 20, 1_000)], at(30))
    item.step(at(300 + 121), spent=1)
    assert (item.tracks[lid(1)].stage, item.tracks[lid(1)].reason) == (
        Stage.STATE_UNKNOWN,
        "CHECK_NOT_READ",
    )
    assert (item.tracks[lid(2)].stage, item.tracks[lid(2)].reason) == (
        Stage.STATE_UNKNOWN,
        "PROBE_NOT_READ",
    )


def test_a_watch_ends_at_the_first_read_without_change() -> None:
    item, _ = ladder(deep_promote_growth=Decimal(10))
    item.claim(lid(1), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(1, 20, 1_000), read(1, 300, 1_200), read(1, 900, 1_200)], at(905))
    item.step(at(310), spent=0)
    assert item.tracks[lid(1)].stage == Stage.WATCH
    item.step(at(905), spent=0)
    assert (item.tracks[lid(1)].stage, item.tracks[lid(1)].reason) == (
        Stage.RELEASED,
        "RELEASED_INACTIVE",
    )


def test_deep_follows_are_bounded_by_slots_and_paced_budget() -> None:
    item, journal = ladder(max_concurrent_deep=2, deep_estimate_credits=100, burst_credits=250)
    for n in range(4):
        item.claim(lid(n), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(n, 20, 1_000) for n in range(4)], at(30))
    item.observe([read(n, 300, 1_500 + 100 * n) for n in range(4)], at(310))
    item.step(at(310), spent=4)
    deep = [n for n in range(4) if item.tracks[lid(n)].stage == Stage.DEEP_FOLLOW]
    assert sorted(deep) == [2, 3]  # strongest growth first
    assert item.deep_active() == 2
    waiting = {t.reason for t in journal if t.from_stage == t.to_stage == Stage.WATCH}
    assert waiting == {"DEEP_SLOTS_FULL"}
    # Handed to the depth collector once only.
    item2, _ = ladder(max_concurrent_deep=10, deep_estimate_credits=100, burst_credits=150)
    for n in range(3):
        item2.claim(lid(n), T0, T0)
    item2.step(T0, spent=0)
    item2.observe([read(n, 20, 1_000) for n in range(3)], at(30))
    item2.observe([read(n, 300, 2_000) for n in range(3)], at(310))
    item2.step(at(310), spent=3)
    # paced(310 s) = 150 + 2000 * 310 / 5400 = 264: two follows of 100 fit, a third not.
    assert item2.deep_active() == 2
    assert item2.tracks[lid(2)].waiting_reason == "DEEP_PACED"
    first = item2.to_follow()
    assert len(first) == 2 and item2.to_follow() == []


def test_a_deep_follow_is_released_after_its_follow_up() -> None:
    item, _ = ladder(deep_follow_seconds=600)
    item.claim(lid(1), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(1, 20, 1_000), read(1, 300, 2_000)], at(310))
    item.step(at(310), spent=1)
    assert item.tracks[lid(1)].stage == Stage.DEEP_FOLLOW
    item.step(at(910), spent=50)
    assert (item.tracks[lid(1)].stage, item.tracks[lid(1)].reason) == (
        Stage.RELEASED,
        "FOLLOW_COMPLETE",
    )


def test_a_complete_curve_is_released() -> None:
    item, _ = ladder()
    item.claim(lid(1), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(1, 20, 1_000, complete=True)], at(30))
    item.step(at(30), spent=1)
    assert (item.tracks[lid(1)].stage, item.tracks[lid(1)].reason) == (
        Stage.RELEASED,
        "CURVE_COMPLETE",
    )


def test_no_look_ahead_a_read_after_now_is_refused() -> None:
    item, _ = ladder()
    item.claim(lid(1), T0, T0)
    item.step(T0, spent=0)
    assert item.observe([read(1, 300, 1_000)], at(100)) == 0
    assert item.duplicates["FUTURE_READ_REFUSED"] == 1
    assert item.observe([read(1, 20, 1_000), read(1, 20, 1_000)], at(100)) == 1


def test_closing_marks_observed_launches_unknown_and_refuses_more() -> None:
    item, journal = ladder()
    item.claim(lid(1), T0, T0)
    item.claim(lid(2), at(200), at(200))
    item.step(T0, spent=0)
    item.close(at(400))
    assert (item.tracks[lid(1)].stage, item.tracks[lid(1)].reason) == (
        Stage.STATE_UNKNOWN,
        "RUN_ENDED",
    )
    assert item.tracks[lid(2)].stage == Stage.CLAIM_ONLY
    item.claim(lid(3), at(401), at(401))
    assert lid(3) not in item.tracks and item.duplicates["AFTER_CLOSE"] == 1
    assert [t.seq for t in journal] == list(range(1, len(journal) + 1))


def test_the_ladder_is_deterministic() -> None:
    def run() -> list[dict[str, object]]:
        item, journal = ladder(explore_share=Decimal("0.3"))
        for n in range(20):
            item.claim(lid(n), at(n), at(n))
        item.step(at(20), spent=0)
        item.observe([read(n, 30 + n, 1_000) for n in range(20)], at(60))
        item.observe([read(n, 300 + n, 1_000 + 37 * n) for n in range(20)], at(330))
        item.step(at(330), spent=20)
        item.close(at(400))
        return [t.as_json() for t in journal]

    assert run() == run()


def test_pacing_spreads_the_budget_over_the_horizon() -> None:
    item, _ = ladder(budget_credits=1_000, horizon_seconds=1_000, burst_credits=100)
    assert item.paced(T0) == 100
    assert item.paced(at(500)) == 600
    assert item.paced(at(5_000)) == 1_000


def test_promotions_in_all_never_exceed_what_depth_can_follow() -> None:
    item, journal = ladder(
        max_concurrent_deep=10, max_deep_total=1, deep_estimate_credits=100, burst_credits=900
    )
    for n in range(3):
        item.claim(lid(n), T0, T0)
    item.step(T0, spent=0)
    item.observe([read(n, 20, 1_000) for n in range(3)], at(30))
    item.observe([read(n, 300, 1_500 + 100 * n) for n in range(3)], at(310))
    item.step(at(310), spent=3)
    assert [n for n in range(3) if item.tracks[lid(n)].stage == Stage.DEEP_FOLLOW] == [2]
    waiting = {t.reason for t in journal if t.from_stage == t.to_stage == Stage.WATCH}
    assert waiting == {"DEEP_TOTAL_REACHED"}
