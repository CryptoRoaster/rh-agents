"""Outcome windows: measured from evidence only, every candidate kept."""

from datetime import timedelta
from decimal import Decimal

import pytest

from src.solana.discovery.models import LaunchPhase, RawPrice, Side
from src.solana.live.passes import EvidenceQuality, evidence_quality, snapshot
from src.solana.outcomes import (
    DEFAULT_WINDOWS_SECONDS,
    NOT_REALISABLE,
    OutcomeStatus,
    covered,
    measure_window,
    plan_outcome_windows,
)
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.scoring import ScoreConfig, score_launch
from tests.solana.test_scoring import SOL, T0, record, trade

DETECTED = T0 + timedelta(seconds=10)
FULL = [(T0, T0 + timedelta(days=4))]


def priced(trader: str, seconds: int, quote: int, base: int, side=Side.BUY, liquidity=None):
    item = trade(trader, base, seconds, side)
    return item.model_copy(
        update={
            "price": RawPrice(quote_raw=quote, base_raw=base, quote_mint=WRAPPED_SOL_MINT),
            "liquidity_quote_raw": liquidity,
        }
    )


def window(seconds: int = 300):
    windows = {w.window_seconds: w for w in plan_outcome_windows(record())}
    return windows[seconds]


def test_seven_windows_from_five_minutes_to_seventy_two_hours():
    assert DEFAULT_WINDOWS_SECONDS == (300, 900, 1800, 3600, 21600, 86400, 259200)
    planned = plan_outcome_windows(record())
    assert [w.due_at - DETECTED for w in planned] == [
        timedelta(seconds=s) for s in DEFAULT_WINDOWS_SECONDS
    ]
    assert {w.status for w in planned} == {OutcomeStatus.PENDING}


def test_a_window_is_pending_until_it_ends():
    result = measure_window(
        window(), record(), [], now=DETECTED + timedelta(seconds=299), runs=FULL
    )
    assert result.status == OutcomeStatus.PENDING and result.measurement is None


def test_price_change_rise_and_drawdown_are_exact_ratios_of_observed_prices():
    trades = [
        priced("a", 20, 100, 1_000, liquidity=5 * SOL),
        priced("b", 60, 150, 1_000, liquidity=6 * SOL),
        priced("c", 120, 80, 1_000, Side.SELL, liquidity=4 * SOL),
        priced("d", 200, 110, 1_000, liquidity=5 * SOL),
        priced("late", 400, 999, 1_000),  # after the window: not part of it
    ]
    result = measure_window(
        window(),
        record(),
        trades,
        now=DETECTED + timedelta(seconds=301),
        runs=FULL,
        score_start=40,
        score_end=73,
    )
    assert result.status == OutcomeStatus.MEASURED
    m = result.measurement
    assert m is not None
    assert (m.reference_price, m.end_price) == ("0.1", "0.11")
    assert Decimal(m.price_change) == Decimal("0.1")
    assert Decimal(m.max_rise) == Decimal("0.5")
    assert Decimal(m.max_drawdown) == Decimal("-0.2")
    assert (m.trades, m.buys, m.sells, m.distinct_traders) == (4, 3, 1, 4)
    assert (m.liquidity_start_quote_raw, m.liquidity_end_quote_raw) == (5 * SOL, 5 * SOL)
    assert (m.score_start, m.score_end) == (40, 73)
    assert m.note == NOT_REALISABLE and "not a realisable" in m.note


def test_an_illiquid_candidate_is_a_result_not_a_gap():
    result = measure_window(
        window(), record(), [], now=DETECTED + timedelta(seconds=400), runs=FULL
    )
    assert result.status == OutcomeStatus.NO_ACTIVITY
    assert result.measurement is not None and result.measurement.trades == 0
    assert result.measurement.reference_price is None  # UNKNOWN, not zero


def test_trades_without_prices_give_no_reference():
    result = measure_window(
        window(), record(), [trade("a", 10, 30)], now=DETECTED + timedelta(seconds=301), runs=FULL
    )
    assert result.status == OutcomeStatus.NO_REFERENCE
    assert result.measurement is not None and result.measurement.price_change is None


def test_a_closed_curve_does_not_report_its_last_price_as_the_end():
    migrated = record(phase=LaunchPhase.MIGRATED)
    trades = [priced("a", 20, 100, 1_000), priced("b", 60, 300, 1_000)]
    result = measure_window(
        window(), migrated, trades, now=DETECTED + timedelta(seconds=301), runs=FULL
    )
    assert result.status == OutcomeStatus.CURVE_CLOSED
    m = result.measurement
    assert m is not None and m.end_price is None and m.price_change is None
    assert Decimal(m.max_rise) == Decimal(2)  # what was observed before the close stays
    no_trades = measure_window(
        window(), migrated, [], now=DETECTED + timedelta(seconds=301), runs=FULL
    )
    assert no_trades.status == OutcomeStatus.CURVE_CLOSED


def test_a_window_without_full_observation_is_incomplete_never_quiet():
    gap = [
        (T0, DETECTED + timedelta(seconds=100)),
        (DETECTED + timedelta(seconds=200), T0 + timedelta(days=1)),
    ]
    result = measure_window(window(), record(), [], now=DETECTED + timedelta(seconds=301), runs=gap)
    assert result.status == OutcomeStatus.INCOMPLETE_OBSERVATION
    assert result.measurement is not None
    assert result.measurement.reasons == ("OBSERVER_NOT_RUNNING_FOR_WHOLE_WINDOW",)


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([(0, 100)], True),
        ([(0, 50), (60, 100)], True),  # a 10 s gap is within the heartbeat tolerance
        ([(0, 50), (90, 100)], False),
        ([(20, 100)], True),
        ([(40, 100)], False),
        ([], False),
    ],
)
def test_coverage_joins_runs_within_tolerance(runs, expected):
    at = lambda s: T0 + timedelta(seconds=s)  # noqa: E731
    assert covered(at(0), at(100), [(at(a), at(b)) for a, b in runs]) is expected


def test_evidence_quality_is_low_on_integrity_flags_or_a_dropped_signature():
    clean = record()
    assert evidence_quality(clean, "FINALIZED") == (EvidenceQuality.HIGH, ())
    assert evidence_quality(clean, "CONFIRMED")[0] == EvidenceQuality.MEDIUM
    assert evidence_quality(clean, None) == (EvidenceQuality.MEDIUM, ("FINALITY_UNCHECKED",))
    flagged = record(flags=("VIRTUAL_QUOTE_RESERVES_DISAGREE",))
    assert evidence_quality(flagged, "FINALIZED") == (
        EvidenceQuality.LOW,
        ("FLAG_VIRTUAL_QUOTE_RESERVES_DISAGREE",),
    )
    assert evidence_quality(clean, "DROPPED") == (
        EvidenceQuality.LOW,
        ("FIRST_SIGNATURE_DROPPED",),
    )


def test_a_snapshot_names_freshness_quality_completeness_and_unknown_reasons():
    item = record(liquidity_quote_raw=None, latest_evidence_at=T0 + timedelta(seconds=5))
    now = T0 + timedelta(seconds=65)
    score = score_launch(item, [], now=now, config=ScoreConfig())
    taken = snapshot(item, score, now=now, finality="FINALIZED")
    assert taken.freshness_seconds == 60
    assert taken.evidence_quality == EvidenceQuality.HIGH
    assert "LIQUIDITY" in taken.unknown_reasons and taken.unknown_reasons["LIQUIDITY"]
    assert set(taken.unknown_reasons) == {
        d.dimension.value for d in score.dimensions if d.band is None
    }
    assert score.coverage < 1  # completeness is visible, never filled in
