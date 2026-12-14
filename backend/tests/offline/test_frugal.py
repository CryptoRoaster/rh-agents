"""Frugal continuous observation: disabled, paced to the unchanged plan, never counting an
unobserved launch as quiet. SYNTHETIC bundles only (tests/offline/builder.py)."""

from decimal import Decimal
from typing import Any

import pytest

from src.offline import continuous, frugal
from tests.offline import builder as b


def read(seconds: float, quote: str) -> dict[str, Any]:
    item = b.curve(seconds)
    item["source"] = "solana_account_snapshots:DISCOVERY:HELIUS_FREE"
    item["facts"]["virtual_quote_reserves"] = quote
    return item


def stream(count: int, *, spacing: float = 15, creator_of=lambda n: f"Creator{n}"):
    launches, outcomes = [], []
    for number in range(count):
        detected = number * spacing
        launch = b.launch(
            f"f{number}",
            detected=detected,
            observations=[b.claim(creator=creator_of(number)), read(9, "30000000000")],
        )
        launches.append(launch)
        moving = number % 3 == 0
        for window, quote in (
            (300, "33000000000" if moving else "30000000000"),
            (900, None),
            (1800, None),
        ):
            end = Decimal(quote or ("36000000000" if moving else "30000000000")) / Decimal(
                1_073_000_000_000_000
            )
            entry = b.outcome(
                launch["launch_id"], window, detected=detected, change="0.3" if moving else "0"
            )
            entry["measurement"]["end_price"] = str(end)
            outcomes.append(entry)
    return b.bundle(launches, outcomes=outcomes)


def test_the_frugal_mode_is_disabled_and_cannot_be_enabled():
    with pytest.raises(frugal.FrugalModeNotAuthorized):
        frugal.FrugalConfig(enabled=True)


def test_limits_are_the_unchanged_plan():
    assert frugal.plan_per_day() == 10_400
    assert continuous.DAY_RESERVED_LIMIT == 20_000
    assert continuous.MONTH_RESERVED_LIMIT == 600_000
    assert continuous.METHOD_RESERVATION == {"getTransaction": 10, "getSignaturesForAddress": 10}


def test_quiet_launches_are_released_early_and_active_ones_watched():
    result = frugal.simulate(
        stream(30), frugal.FrugalConfig(explore_share=Decimal(0)), launches_per_hour=Decimal(10)
    )
    assert result["tiers"].get("CLAIM_ONLY", 0) == 0
    assert result["reasons"]["UNCHANGED_AT_300S"] == 20
    assert result["reasons"]["ACTIVE_AT_300S"] == 10
    # A released launch cost its probe and its check: 2 credits.
    assert result["credits"] == 20 * 2 + 10 * (2 + 2 + 2)


def test_past_the_pace_launches_stay_claim_only_and_spend_stays_within_the_plan():
    result = frugal.simulate(
        stream(200, spacing=1), frugal.FrugalConfig(), launches_per_hour=Decimal(3_000)
    )
    assert result["tiers"]["CLAIM_ONLY"] > 0
    # Admission reserves a launch's whole cost short of a deep follow: spend
    # never runs ahead of the pace.
    assert Decimal(result["credits"]) <= Decimal(frugal.plan_per_day()) / 24 / 3_000 * 200
    # Unobserved is never counted as inactive.
    assert result["coverage"]["claim_only"] == result["tiers"]["CLAIM_ONLY"]
    assert "UNCHANGED_AT_300S" not in {
        reason for reason in result["reasons"] if reason.startswith("PACE")
    }


def test_serial_creators_rank_last_when_the_pace_is_spent():
    bundle = stream(120, spacing=1, creator_of=lambda n: "Serial" if n % 2 else f"Creator{n}")
    result = frugal.simulate(
        bundle, frugal.FrugalConfig(explore_share=Decimal(0)), launches_per_hour=Decimal(3_000)
    )
    assert result["reasons"].get("LOW_CLAIM_PRIORITY", 0) > 0


def test_the_simulation_is_deterministic():
    bundle = stream(40)
    config = frugal.FrugalConfig()
    assert frugal.simulate(bundle, config) == frugal.simulate(bundle, config)


def test_study_reports_before_and_after_without_raising_a_limit():
    study = frugal.study(stream(30))
    assert study["enabled"] is False
    assert study["limits"]["plan_with_reserve"] == 10_400
    assert study["before"]["max_launches_per_hour_within_plan"] >= 1
    assert set(study["after"]) == {"recorded", "228_per_hour", "100_per_hour"}
    assert any("hold-out" in item for item in study["caveats"])


def test_a_watch_that_loses_its_reads_ends_as_unknown_not_quiet():
    bundle = stream(9)
    raw = [item for item in bundle.outcomes if item.window_seconds != 900]
    trimmed = bundle.model_copy(update={"outcomes": tuple(raw)})
    result = frugal.simulate(
        trimmed, frugal.FrugalConfig(explore_share=Decimal(0)), launches_per_hour=Decimal(10)
    )
    assert result["watch_ended"] == {"STATE_UNKNOWN": 3}
    assert result["tiers"]["WATCH"] == 3  # still watched, never released as quiet
