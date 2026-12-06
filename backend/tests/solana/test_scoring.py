"""SCORE_5D: banded, exact, configurable, UNKNOWN where evidence is missing."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha512
from uuid import UUID

import pytest
from pydantic import ValidationError

from src.solana.address import b58encode
from src.solana.discovery.models import (
    CurveKind,
    Evidence,
    EvidenceBasis,
    LaunchPhase,
    Side,
    TimeBasis,
    TradeObserved,
)
from src.solana.discovery.store import LaunchRecord
from src.solana.programs import PUMP_FUN_PROGRAM, WRAPPED_SOL_MINT, LaunchSource
from src.solana.scoring import (
    Band,
    Dimension,
    LaunchScore,
    Priority,
    ScoreConfig,
    score_launch,
)
from src.solana.transactions import Carrier
from tests.solana.fixture_builder import key

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
SOL = 1_000_000_000


def record(**changes):
    base = dict(
        id=UUID(int=1),
        network="mainnet-beta",
        source=LaunchSource.PUMP_FUN,
        curve_kind=CurveKind.PUMP_BONDING_CURVE,
        curve_account=key("curve"),
        mint=key("mint"),
        quote_mint=WRAPPED_SOL_MINT,
        creator=key("creator"),
        token_program=None,
        name=None,
        symbol=None,
        uri=None,
        decimals=None,
        supply_raw=None,
        created_at=T0,
        created_at_basis=TimeBasis.EVENT_TIMESTAMP,
        first_detected_at=T0 + timedelta(seconds=10),
        first_signature=b58encode(sha512(b"s").digest()),
        phase=LaunchPhase.BONDING_CURVE,
        price=None,
        liquidity_quote_raw=8 * SOL,
        latest_slot=1,
        latest_evidence_at=T0,
        latest_evidence_basis=EvidenceBasis.BLOCK_TIME,
        missing_at_detection=(),
        flags=(),
        is_fixture=True,
    )
    base.update(changes)
    return LaunchRecord(**base)


def trade(trader, base_raw, seconds, side=Side.BUY):
    evidence = Evidence(
        signature=b58encode(sha512(f"{trader}{seconds}{base_raw}".encode()).digest()),
        slot=seconds,
        program_id=PUMP_FUN_PROGRAM,
        carrier=Carrier.CPI_EVENT,
        event_name="TradeEvent",
        payload_sha256="0" * 64,
        block_time=None,
        received_at=T0 + timedelta(seconds=seconds),
        is_fixture=True,
    )
    return TradeObserved(
        network="mainnet-beta",
        source=LaunchSource.PUMP_FUN,
        curve_account=key("curve"),
        mint=key("mint"),
        trader=key(trader),
        side=side,
        base_raw=base_raw,
        quote_raw=SOL,
        occurred_at=T0 + timedelta(seconds=seconds),
        occurred_at_basis=TimeBasis.EVENT_TIMESTAMP,
        price=None,
        liquidity_quote_raw=None,
        phase=None,
        evidence=evidence,
    )


def dimension(score: LaunchScore, which: Dimension):
    return next(item for item in score.dimensions if item.dimension == which)


NOW = T0 + timedelta(seconds=300)
BROAD = [trade(f"w{n}", 100, 60 + n * 8) for n in range(25)]


def test_a_fully_evidenced_launch_gets_every_dimension_and_a_total():
    score = score_launch(record(), BROAD, now=NOW, config=ScoreConfig())
    bands = {item.dimension: item.band for item in score.dimensions}
    assert bands == {
        Dimension.GAP: Band.HIGH,  # 10 s
        Dimension.LIQUIDITY: Band.MEDIUM,  # 8 SOL
        Dimension.SPEED: Band.HIGH,  # 25 trades in 290 s: 5.17 a minute
        Dimension.WHALES: Band.HIGH,  # top 3 of 25 equal buyers: 12 %
        Dimension.PULSE: Band.HIGH,  # 25 traders
    }
    assert score.coverage == Decimal("1.0000")
    assert score.total == 90 and score.priority == Priority.HIGH
    assert score.unknown == ()


def test_missing_evidence_is_unknown_never_low():
    bare = record(created_at=None, created_at_basis=None, liquidity_quote_raw=None)
    score = score_launch(bare, [], now=T0 + timedelta(seconds=30), config=ScoreConfig())
    assert all(item.band is None and item.status == "UNKNOWN" for item in score.dimensions)
    assert all(item.points is None for item in score.dimensions)
    reasons = {item.dimension: item.reason for item in score.dimensions}
    assert reasons[Dimension.GAP] == "CREATION_TIME_UNKNOWN"
    assert reasons[Dimension.LIQUIDITY] == "LIQUIDITY_UNKNOWN"
    assert reasons[Dimension.SPEED] == "OBSERVATION_TOO_SHORT"
    assert score.total is None and score.priority == Priority.UNSCORED
    assert score.coverage == 0


def test_below_the_coverage_floor_there_is_no_total():
    # GAP and LIQUIDITY known (40 % of weight), activity too young to judge.
    score = score_launch(record(), [], now=T0 + timedelta(seconds=20), config=ScoreConfig())
    assert score.coverage == Decimal("0.4000") and score.total is None
    assert score.priority == Priority.UNSCORED


def test_the_total_is_formed_over_known_dimensions_only():
    config = ScoreConfig(min_coverage=Decimal("0.4"))
    score = score_launch(record(), [], now=T0 + timedelta(seconds=20), config=config)
    assert score.total == 75  # (100 + 50) / 2, not diluted by UNKNOWN zeros


def test_weights_are_configurable_and_change_the_total():
    heavy_gap = ScoreConfig(
        weights={
            Dimension.GAP: Decimal(3),
            Dimension.LIQUIDITY: Decimal(1),
            Dimension.SPEED: Decimal(0),
            Dimension.WHALES: Decimal(0),
            Dimension.PULSE: Decimal(0),
        }
    )
    score = score_launch(record(), [], now=T0 + timedelta(seconds=20), config=heavy_gap)
    assert score.coverage == 1 and score.total == 88  # (3*100 + 50) / 4 = 87.5 → 88 (half-even)


@pytest.mark.parametrize(
    ("latency", "band"), [(30, Band.HIGH), (31, Band.MEDIUM), (60, Band.MEDIUM), (61, Band.LOW)]
)
def test_gap_bands_at_30_and_60_seconds(latency, band):
    late = record(first_detected_at=T0 + timedelta(seconds=latency))
    assert (
        dimension(score_launch(late, [], now=NOW, config=ScoreConfig()), Dimension.GAP).band == band
    )


def test_gap_is_low_once_past_the_bonding_curve_and_unknown_on_clock_skew():
    migrated = record(phase=LaunchPhase.MIGRATED)
    assert (
        dimension(score_launch(migrated, [], now=NOW, config=ScoreConfig()), Dimension.GAP).band
        == Band.LOW
    )
    skewed = record(first_detected_at=T0 - timedelta(seconds=2))
    gap = dimension(score_launch(skewed, [], now=NOW, config=ScoreConfig()), Dimension.GAP)
    assert gap.band is None and gap.reason == "LATENCY_CLOCK_SKEW"


def test_liquidity_needs_bands_for_its_quote_mint():
    other = record(quote_mint=key("usdc-like"))
    liquidity = dimension(
        score_launch(other, [], now=NOW, config=ScoreConfig()), Dimension.LIQUIDITY
    )
    assert liquidity.band is None and liquidity.reason == "QUOTE_MINT_WITHOUT_BANDS"


def test_whales_judges_concentration_of_observed_buying():
    concentrated = [trade("big", 10_000, 70), *[trade(f"s{n}", 10, 80 + n) for n in range(5)]]
    whales = dimension(
        score_launch(record(), concentrated, now=NOW, config=ScoreConfig()), Dimension.WHALES
    )
    assert whales.band == Band.LOW
    few = [trade(f"s{n}", 10, 80 + n) for n in range(4)]
    whales = dimension(score_launch(record(), few, now=NOW, config=ScoreConfig()), Dimension.WHALES)
    assert whales.band is None and whales.reason == "TOO_FEW_BUYERS"


def test_activity_of_sources_without_decoded_trades_is_unknown():
    dbc = record(source=LaunchSource.METEORA_DBC, curve_kind=CurveKind.DBC_VIRTUAL_POOL)
    score = score_launch(dbc, [], now=NOW, config=ScoreConfig())
    for which in (Dimension.SPEED, Dimension.WHALES, Dimension.PULSE):
        assert dimension(score, which).reason == "ACTIVITY_NOT_DECODED_FOR_SOURCE"
    launchlab = record(
        source=LaunchSource.RAYDIUM_LAUNCHLAB, curve_kind=CurveKind.LAUNCHLAB_POOL_STATE
    )
    score = score_launch(launchlab, [], now=NOW, config=ScoreConfig())
    assert dimension(score, Dimension.SPEED).band == Band.LOW
    assert dimension(score, Dimension.PULSE).reason == "TRADER_NOT_IN_EVENTS"


def test_scoring_is_deterministic_and_pinned_to_its_config():
    first = score_launch(record(), BROAD, now=NOW, config=ScoreConfig())
    second = score_launch(record(), list(reversed(BROAD)), now=NOW, config=ScoreConfig())
    assert first == second
    assert first.config_fingerprint == ScoreConfig().fingerprint()
    assert ScoreConfig(min_coverage=Decimal("0.8")).fingerprint() != first.config_fingerprint


@pytest.mark.parametrize(
    "bad",
    [
        {"weights": {Dimension.GAP: Decimal(1)}},
        {"weights": {item: Decimal(0) for item in Dimension}},
        {"gap_high_latency_ms": 60_000, "gap_medium_latency_ms": 30_000},
        {"min_coverage": Decimal(0)},
        {"weights": {item: Decimal(-1) for item in Dimension}},
    ],
)
def test_incoherent_configs_are_refused(bad):
    with pytest.raises(ValidationError):
        ScoreConfig(**bad)


def test_a_score_carries_no_trade_decision():
    """It is an observation priority: no side, size, price limit or approval exists on it."""
    fields = set(LaunchScore.model_fields)
    forbidden = {
        "side",
        "quantity",
        "notional",
        "approve",
        "approved",
        "intent",
        "order",
        "max_slippage_bps",
    }
    assert not fields & forbidden
    assert {item.value for item in Priority} == {"HIGH", "MEDIUM", "LOW", "UNSCORED"}
