"""Continuous observation: disabled, bounded, deterministic, and only ever SIMULATED.

Every bundle here is SYNTHETIC (tests/offline/builder.py). The real-data run is
the CLI on the LIVE05 bundle, written owner-only outside the repository.
"""

import json
import math
import random
import socket
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from src.offline import continuous
from src.offline.continuous import (
    DISCOVERY_DAY_SHARE,
    BudgetState,
    Candidate,
    ContinuousConfig,
    ContinuousModeNotAuthorized,
    Tier,
    allocate,
)
from src.offline.contract import parse
from src.solana.live.costs import (
    COST_MODEL_VERSION,
    HELIUS_DAILY_CREDITS,
    HELIUS_MONTHLY_CREDITS,
    HELIUS_RESERVED_CREDITS,
)
from src.solana.providerbudget.ledger import Consumer, LedgerPlan
from tests.offline import builder

AMPLE = BudgetState(
    day_reserved=0, discovery_day_reserved=0, month_reserved=0, expected_base_rest_of_day=0
)


def _source(item: dict[str, Any], source: str) -> dict[str, Any]:
    return {**item, "source": source}


def _forced_on() -> ContinuousConfig:
    config = ContinuousConfig()
    object.__setattr__(config, "enabled", True)
    return config


# ------------------------------------------------------------------ disabled


def test_the_mode_is_disabled_by_default_and_cannot_be_enabled():
    assert ContinuousConfig().enabled is False
    assert continuous.guard(ContinuousConfig()) == ContinuousConfig()
    with pytest.raises(ContinuousModeNotAuthorized):
        ContinuousConfig(enabled=True)
    with pytest.raises(ContinuousModeNotAuthorized):
        replace(ContinuousConfig(), enabled=True)


def test_a_config_forced_on_is_refused_everywhere():
    config = _forced_on()
    with pytest.raises(ContinuousModeNotAuthorized):
        continuous.guard(config)
    with pytest.raises(ContinuousModeNotAuthorized):
        allocate([], AMPLE, config)
    with pytest.raises(ContinuousModeNotAuthorized):
        continuous.simulate(
            {"base_per_launch": 1, "deep_per_followed": 1}, 1, Decimal("0.1"), 1, config
        )
    with pytest.raises(ContinuousModeNotAuthorized):
        continuous.replay(builder.bundle([]), config, continuous.quote_priority, Decimal(1))


# ------------------------------------------------------------------ limits


def test_the_limits_are_pinned_to_the_ledger_plan_and_the_cost_model():
    plan = LedgerPlan()
    assert continuous.DAY_RESERVED_LIMIT == plan.day_reserved_limit == HELIUS_DAILY_CREDITS
    assert continuous.MONTH_RESERVED_LIMIT == plan.month_reserved_limit == HELIUS_MONTHLY_CREDITS
    assert DISCOVERY_DAY_SHARE == plan.consumer_day_limits[Consumer.DISCOVERY.value]
    assert continuous.COST_MODEL == COST_MODEL_VERSION
    for method, credits in HELIUS_RESERVED_CREDITS.items():
        expected = continuous.METHOD_RESERVATION.get(method, continuous.OTHER_METHOD_RESERVATION)
        assert credits == expected, method
    assert set(continuous.METHOD_RESERVATION) <= set(HELIUS_RESERVED_CREDITS)


# ------------------------------------------------------------------ allocator


def _random_case(rng: random.Random) -> tuple[list[Candidate], BudgetState, ContinuousConfig]:
    priorities: list[Any] = [None, float("nan"), float("inf"), "x"]
    candidates = [
        Candidate(
            key=f"k{index}",
            priority=rng.choice(
                [Decimal(rng.randint(0, 100)) / 100, rng.random(), rng.choice(priorities)]
            ),
            tier=rng.choice(list(Tier)),
            age_seconds=rng.uniform(0, 300),
            inactive=rng.random() < 0.1,
            committed=rng.randint(0, 400),
        )
        for index in range(rng.randint(0, 25))
    ]
    day = rng.randint(0, 21_000)
    budget = BudgetState(
        day_reserved=day,
        discovery_day_reserved=rng.randint(0, min(day, 14_000)),
        month_reserved=rng.randint(day, 610_000),
        expected_base_rest_of_day=rng.randint(0, 15_000),
        hours_into_day=Decimal(rng.randint(0, 239)) / 10,
        promotions_last_hour=rng.randint(0, 25),
    )
    config = ContinuousConfig(
        max_concurrent_deep=rng.randint(0, 12),
        max_promotions_per_hour=rng.randint(0, 25),
        deep_credits=rng.randint(50, 400),
    )
    return candidates, budget, config


@pytest.mark.parametrize("seed", range(400))
def test_the_allocator_never_exceeds_a_cap(seed):
    candidates, budget, config = _random_case(random.Random(seed))
    result = allocate(candidates, budget, config)
    given = {item.key: item for item in candidates}
    assert [key for key, _, _ in result.tiers] == sorted(given)
    deep = [key for key, tier, _ in result.tiers if tier is Tier.DEEP]
    assert len(deep) <= config.max_concurrent_deep
    kept = sum(given[key].committed for key, _, reason in result.tiers if reason == "KEPT")
    assert result.committed == kept + result.promoted * config.deep_credits
    assert result.committed <= result.available
    if result.committed:
        reserve = math.ceil(DISCOVERY_DAY_SHARE * config.safety_reserve)
        planned = budget.expected_base_rest_of_day + result.committed + reserve
        assert budget.discovery_day_reserved + planned <= DISCOVERY_DAY_SHARE
        assert budget.day_reserved + planned <= continuous.DAY_RESERVED_LIMIT
        assert budget.month_reserved + planned <= continuous.MONTH_RESERVED_LIMIT
    if result.promoted:
        assert budget.promotions_last_hour + result.promoted <= config.max_promotions_per_hour
    for key, tier, reason in result.tiers:
        item = given[key]
        if item.inactive or item.tier is Tier.RELEASED:
            assert tier is Tier.RELEASED
        if reason == "PROMOTED":
            assert item.tier is Tier.BASE
            assert item.age_seconds <= config.promotion_window_seconds
            assert Decimal(str(item.priority)) >= config.promote_at


def test_falling_or_unknown_priority_demotes_and_inactivity_releases():
    result = allocate(
        [
            Candidate("low", Decimal("0.1"), Tier.DEEP, committed=10),
            Candidate("nan", float("nan"), Tier.DEEP, committed=10),
            Candidate("none", None, Tier.DEEP, committed=10),
            Candidate("quiet", Decimal("0.9"), Tier.DEEP, inactive=True, committed=10),
            Candidate("gone", Decimal("1"), Tier.RELEASED),
            Candidate("hyst", Decimal("0.3"), Tier.DEEP, committed=10),
        ],
        AMPLE,
        ContinuousConfig(),
    )
    assert {key: (tier, reason) for key, tier, reason in result.tiers} == {
        "low": (Tier.BASE, "DEMOTED_PRIORITY"),
        "nan": (Tier.BASE, "DEMOTED_PRIORITY_UNKNOWN"),
        "none": (Tier.BASE, "DEMOTED_PRIORITY_UNKNOWN"),
        "quiet": (Tier.RELEASED, "RELEASED_INACTIVE"),
        "gone": (Tier.RELEASED, "RELEASED"),
        "hyst": (Tier.DEEP, "KEPT"),  # between demotion and promotion: kept
    }


def test_a_shrinking_budget_demotes_the_lowest_priority_first():
    config = ContinuousConfig()
    tight = BudgetState(
        day_reserved=0,
        discovery_day_reserved=13_000 - 2_600 - 500,
        month_reserved=0,
        expected_base_rest_of_day=0,
    )
    result = allocate(
        [
            Candidate("a", Decimal("0.9"), Tier.DEEP, committed=300),
            Candidate("b", Decimal("0.8"), Tier.DEEP, committed=300),
        ],
        tight,
        config,
    )
    assert result.tiers == (("a", Tier.DEEP, "KEPT"), ("b", Tier.BASE, "DEMOTED_BUDGET"))
    assert result.available == 500 and result.committed == 300


def test_concurrency_and_hourly_promotions_are_bounded():
    config = ContinuousConfig(deep_credits=1)
    crowd = [Candidate(f"c{index:02}", Decimal("0.9")) for index in range(30)]
    result = allocate(crowd, AMPLE, config)
    assert result.promoted == config.max_concurrent_deep
    reasons = {reason for _, tier, reason in result.tiers if tier is Tier.BASE}
    assert reasons == {"CONCURRENCY_CAP"}
    late = replace(AMPLE, promotions_last_hour=config.max_promotions_per_hour - 1)
    assert allocate(crowd, late, config).promoted == 1
    assert allocate([Candidate("old", 1, age_seconds=121)], AMPLE, config).promoted == 0


def test_no_promotion_when_the_expected_base_eats_the_plan():
    full = replace(AMPLE, expected_base_rest_of_day=DISCOVERY_DAY_SHARE)
    result = allocate([Candidate("a", 1)], full, ContinuousConfig())
    assert result.available == 0 and result.tiers == (("a", Tier.BASE, "DAY_PLAN"),)


def test_the_allocator_is_idempotent_and_order_independent():
    for seed in range(50):
        candidates, budget, config = _random_case(random.Random(seed))
        first = allocate(candidates, budget, config)
        assert allocate(list(candidates), budget, config) == first
        shuffled = list(candidates)
        random.Random(seed + 1).shuffle(shuffled)
        assert allocate(shuffled, budget, config) == first


def test_invalid_inputs_fail_closed():
    with pytest.raises(ValueError):
        allocate([Candidate("a", 1), Candidate("a", 1)], AMPLE, ContinuousConfig())
    with pytest.raises(ValueError):
        allocate([], replace(AMPLE, day_reserved=-1), ContinuousConfig())
    with pytest.raises(ValueError):
        allocate([], replace(AMPLE, hours_into_day=Decimal(24)), ContinuousConfig())
    with pytest.raises(ValueError):
        ContinuousConfig(promote_at=Decimal("0.1"), demote_below=Decimal("0.2"))


# ------------------------------------------------------------------ profile


def _profile_bundle():
    followed = builder.launch(
        "f",
        observations=[
            _source(builder.curve(5), "solana_account_snapshots:DISCOVERY:SYNTHETIC"),
            builder.finality(),
            _source(builder.curve(60), "solana_account_snapshots:DEPTH_CURVE:SYNTHETIC"),
            _source(builder.holders(120), "solana_account_snapshots:DEPTH_HOLDERS:SYNTHETIC"),
            _source(builder.observation("TRADE", 70), "solana_trade_observations:SYNTHETIC"),
            _source(builder.observation("TRADE_COVERAGE", 80), "solana_trade_windows:SYNTHETIC"),
        ],
    )
    plain = builder.launch(
        "p",
        detected=1800,
        observations=[
            _source(builder.curve(5), "solana_account_snapshots:DISCOVERY:SYNTHETIC"),
            builder.finality(),
            _source(builder.curve(300), "solana_account_snapshots:OUTCOME:SYNTHETIC"),
        ],
    )
    for item in (followed, plain):
        for observation in item["observations"]:
            if observation["kind"] == "FINALITY_CHECK":
                observation["source"] = "solana_signature_finality"
    outcomes = [builder.outcome(plain["launch_id"], window, detected=1800) for window in (60, 300)]
    return builder.bundle([followed, plain], outcomes=outcomes)


RECORDED = {
    "helius_requests": 10,
    "reserved_credits": 100,
    "launches": 2,
    "followed": 1,
    "discovery_minutes": 60,
    "follow_up_minutes": 30,
}


def test_the_profile_maps_observations_to_their_reservations():
    result = continuous.profile(_profile_bundle())
    # base: 2 discovery reads, 2 finality, 1 outcome read + 1 scheduled outcome completed
    assert result["bundle"]["base_per_launch"] == Decimal("3.00")
    # deep: depth curve 1 + holders 1 + getTransaction 10 + getSignaturesForAddress 10
    assert result["bundle"]["deep_per_followed"] == Decimal("22.00")
    assert result["outcome_reads_completed"] == 1
    assert result["followed"] == 1 and result["recorded"] is None
    assert result["requests_by_kind"]["getTransaction"] == 1


def test_the_profile_takes_the_larger_figure_and_counts_unknown_sources_high():
    larger = continuous.profile(_profile_bundle(), RECORDED)
    assert larger["recorded"]["base_per_launch"] == Decimal("10.72")  # 100 * 6/28 / 2
    assert larger["base_per_launch"] == larger["recorded"]["base_per_launch"]
    assert larger["deep_per_followed"] == Decimal("78.58")
    smaller = continuous.profile(_profile_bundle(), {**RECORDED, "reserved_credits": 1})
    assert smaller["base_per_launch"] == smaller["bundle"]["base_per_launch"]
    assert smaller["deep_per_followed"] == smaller["bundle"]["deep_per_followed"]
    unknown = continuous.profile(builder.bundle([builder.launch("u")]))
    assert unknown["requests_by_kind"] == {"unclassified": 5}
    assert unknown["bundle"]["base_per_launch"] == Decimal("50.00")


# ------------------------------------------------------------------ simulation


def test_the_simulation_is_labelled_and_projects_against_the_limits():
    cost = {"base_per_launch": Decimal(10), "deep_per_followed": Decimal(100)}
    result = continuous.simulate(cost, 10, Decimal("0.1"), 24, ContinuousConfig())
    assert result["label"].startswith("SIMULATION: no provider activity")
    assert result["credits_per_day"] == 4_800  # 240 * 10 + 24 * 100
    assert result["fits"] is True
    assert result["month_30_days"]["credits"] == 144_000
    assert result["max_deep_follows_per_day"] == {
        "within_discovery_share": 106,
        "within_plan_with_reserve": 80,
    }
    crowded = continuous.simulate(cost, 100, Decimal("0.1"), 24, ContinuousConfig())
    assert crowded["fits"] is False
    assert crowded["max_deep_follows_per_day"]["within_plan_with_reserve"] == 0
    assert crowded["max_base_launches_per_hour_alone"] == 43


def _replay_launches(count: int = 12) -> list[dict[str, Any]]:
    quote = "5000000000"
    return [
        builder.launch(
            f"r{index}",
            detected=index * 20,
            observations=[
                _source(
                    builder.curve(3, quote=quote), "solana_account_snapshots:DISCOVERY:SYNTHETIC"
                )
            ],
        )
        for index in range(count)
    ]


def _replay_bundle():
    return builder.bundle(_replay_launches())


def test_the_replay_promotes_within_bounds_and_counts_its_credits():
    config = ContinuousConfig(max_concurrent_deep=3)
    result = continuous.replay(_replay_bundle(), config, continuous.quote_priority, Decimal(1))
    assert result["label"] == continuous.LABEL
    assert 0 < result["promoted"] <= 3 and result["peak_concurrent_deep"] <= 3
    assert result["credits_used"] == 12 * config.base_credits + result["promoted"] * 222
    again = continuous.replay(_replay_bundle(), config, continuous.quote_priority, Decimal(1))
    assert again == result
    starved = continuous.replay(_replay_bundle(), config, continuous.quote_priority, Decimal(500))
    assert starved["promoted"] == 0


# ------------------------------------------------------------------ CLI


def test_the_cli_writes_aggregates_only_under_the_network_lock(tmp_path, monkeypatch):
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(builder.raw(_replay_launches())))
    seen: list[str] = []
    study = continuous.study

    def watched(bundle, config=None):
        seen.append(socket.getaddrinfo.__name__)
        return study(bundle, config)

    monkeypatch.setattr(continuous, "study", watched)
    assert continuous.main(["--bundle", str(path), "--out", str(tmp_path / "out")]) == 0
    assert seen == ["_refuse"]
    [written] = (tmp_path / "out" / "studies").glob("continuous-sim-*.json")
    assert written.stat().st_mode & 0o777 == 0o600
    text = written.read_text()
    assert "SIMULATION" in text and '"enabled": false' in text
    for leak in ("Mint", "Curve", "sig-", "CreatorA"):
        assert leak not in text
    parse(json.loads(path.read_text()))  # the input stays untouched and valid


def test_the_cli_refuses_an_output_inside_the_repository(tmp_path):
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(builder.raw([])))
    inside = Path(__file__).parent / "out"
    assert continuous.main(["--bundle", str(path), "--out", str(inside)]) == 2
    assert not inside.exists()
