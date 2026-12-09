"""The 5D observation score: which discovered launches to watch first.

**A score is an observation priority and nothing else.** It is not a trade
signal, it does not size anything and it is not an input to SENTINEL: this
module imports nothing from risk, execution, ledger, orchestration or runner,
and `LaunchScore` carries no side, quantity, price limit or approval. A BUY of
anything, however it scores, still needs the full deterministic risk path.

Five dimensions, each judged on its own evidence:

* GAP — how early: launch phase and discovery latency.
* LIQUIDITY — quote held by the curve, by configured bands per quote mint.
* SPEED — trade rate in the recent window.
* WHALES — concentration of observed early buying among the top buyers.
  This is flow concentration of the trades seen, not holder concentration,
  which needs account reads this stage does not make.
* PULSE — breadth of trading: distinct traders in the recent window.

No false precision: a dimension lands in one of three bands (LOW, MEDIUM,
HIGH = 0, 50, 100 points). A dimension without its evidence is UNKNOWN —
never LOW, never a default. The weighted total is formed over the known
dimensions only, and only when their weight reaches the configured coverage;
otherwise the launch is UNSCORED. All arithmetic is exact (integers and
fractions); the total is an integer.

The thresholds are initial, uncalibrated values. Calibrating them needs the
outcome data Stage 02 collects; until then they rank, they do not predict.
"""

import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from fractions import Fraction
from hashlib import sha256
from typing import Annotated, Final, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, computed_field, model_validator

from src.core.models import Contract
from src.solana.discovery.models import Code, LaunchPhase, Side, TradeObserved
from src.solana.discovery.store import LaunchRecord
from src.solana.programs import WRAPPED_SOL_MINT, LaunchSource

LAMPORTS_PER_SOL = 1_000_000_000


class Dimension(StrEnum):
    GAP = "GAP"
    LIQUIDITY = "LIQUIDITY"
    SPEED = "SPEED"
    WHALES = "WHALES"
    PULSE = "PULSE"


class Band(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


POINTS = {Band.LOW: 0, Band.MEDIUM: 50, Band.HIGH: 100}


class Priority(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    UNSCORED = "UNSCORED"


Weight = Annotated[Decimal, Field(ge=0, le=100, allow_inf_nan=False)]
Share = Annotated[Decimal, Field(gt=0, le=1, allow_inf_nan=False)]
Count = Annotated[int, Field(strict=True, ge=1)]


class LiquidityBands(Contract):
    medium_quote_raw: Annotated[int, Field(strict=True, gt=0)]
    high_quote_raw: Annotated[int, Field(strict=True, gt=0)]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.high_quote_raw <= self.medium_quote_raw:
            raise ValueError("The HIGH band must start above the MEDIUM band")
        return self


class ScoreConfig(Contract):
    version: Annotated[str, Field(min_length=1, max_length=60)] = "solana-5d-v1"
    weights: dict[Dimension, Weight] = Field(
        default_factory=lambda: {dimension: Decimal(1) for dimension in Dimension}
    )
    min_coverage: Share = Decimal("0.6")
    gap_high_latency_ms: Count = 30_000
    gap_medium_latency_ms: Count = 60_000
    liquidity_bands: dict[str, LiquidityBands] = Field(
        default_factory=lambda: {
            WRAPPED_SOL_MINT: LiquidityBands(
                medium_quote_raw=5 * LAMPORTS_PER_SOL, high_quote_raw=20 * LAMPORTS_PER_SOL
            )
        }
    )
    # Sources whose trade events this stage decodes. For any other source a
    # missing trade is not evidence of no trading.
    activity_sources: frozenset[LaunchSource] = frozenset(
        {LaunchSource.PUMP_FUN, LaunchSource.RAYDIUM_LAUNCHLAB}
    )
    trader_sources: frozenset[LaunchSource] = frozenset({LaunchSource.PUMP_FUN})
    min_observed_seconds: Count = 60
    activity_window_seconds: Count = 300
    speed_medium_trades_per_minute: Annotated[Decimal, Field(gt=0)] = Decimal(1)
    speed_high_trades_per_minute: Annotated[Decimal, Field(gt=0)] = Decimal(5)
    whales_min_buyers: Count = 5
    whales_top_n: Count = 3
    whales_high_max_share: Share = Decimal("0.4")
    whales_medium_max_share: Share = Decimal("0.7")
    pulse_medium_traders: Count = 5
    pulse_high_traders: Count = 15
    priority_high_min: Annotated[int, Field(ge=0, le=100)] = 67
    priority_medium_min: Annotated[int, Field(ge=0, le=100)] = 34

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if set(self.weights) != set(Dimension):
            raise ValueError("Every dimension needs a weight")
        if sum(self.weights.values()) <= 0:
            raise ValueError("At least one dimension must carry weight")
        pairs = (
            (self.gap_high_latency_ms, self.gap_medium_latency_ms),
            (self.speed_medium_trades_per_minute, self.speed_high_trades_per_minute),
            (self.whales_high_max_share, self.whales_medium_max_share),
            (self.pulse_medium_traders, self.pulse_high_traders),
            (self.priority_medium_min, self.priority_high_min),
        )
        if any(not first < second for first, second in pairs):
            raise ValueError("Band thresholds must be strictly ordered")
        return self

    def fingerprint(self) -> str:
        dumped = self.model_dump(mode="json")
        # Sets serialise in hash order, which differs between processes.
        for key in ("activity_sources", "trader_sources"):
            dumped[key] = sorted(dumped[key])
        canonical = json.dumps(dumped, sort_keys=True)
        return sha256(canonical.encode()).hexdigest()


class DimensionScore(Contract):
    dimension: Dimension
    band: Band | None
    reason: Code
    inputs: dict[str, str] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> str:
        return "UNKNOWN" if self.band is None else "KNOWN"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def points(self) -> int | None:
        return None if self.band is None else POINTS[self.band]


class LaunchScore(Contract):
    """An observation priority. Carries no trade decision of any kind."""

    launch_id: UUID
    scored_at: AwareDatetime
    config_version: str
    config_fingerprint: str
    dimensions: tuple[DimensionScore, ...]
    coverage: Annotated[Decimal, Field(ge=0, le=1)]
    total: Annotated[int, Field(ge=0, le=100)] | None
    priority: Priority

    @property
    def unknown(self) -> tuple[Dimension, ...]:
        return tuple(item.dimension for item in self.dimensions if item.band is None)


def _unknown(dimension: Dimension, reason: str, **inputs: object) -> DimensionScore:
    return DimensionScore(
        dimension=dimension, band=None, reason=reason, inputs={k: str(v) for k, v in inputs.items()}
    )


def _known(dimension: Dimension, band: Band, reason: str, **inputs: object) -> DimensionScore:
    return DimensionScore(
        dimension=dimension, band=band, reason=reason, inputs={k: str(v) for k, v in inputs.items()}
    )


def _gap(record: LaunchRecord, config: ScoreConfig) -> DimensionScore:
    if record.phase != LaunchPhase.BONDING_CURVE:
        return _known(Dimension.GAP, Band.LOW, "PHASE_PAST_BONDING_CURVE", phase=record.phase)
    latency = record.detection_latency_ms
    if latency is None:
        reason = "CREATION_TIME_UNKNOWN" if record.created_at is None else "LATENCY_CLOCK_SKEW"
        return _unknown(Dimension.GAP, reason, phase=record.phase)
    if latency <= config.gap_high_latency_ms:
        band = Band.HIGH
    elif latency <= config.gap_medium_latency_ms:
        band = Band.MEDIUM
    else:
        band = Band.LOW
    return _known(Dimension.GAP, band, "LATENCY_BANDED", latency_ms=latency, phase=record.phase)


def _liquidity(record: LaunchRecord, config: ScoreConfig) -> DimensionScore:
    if record.liquidity_quote_raw is None:
        return _unknown(Dimension.LIQUIDITY, "LIQUIDITY_UNKNOWN")
    bands = config.liquidity_bands.get(record.quote_mint) if record.quote_mint else None
    if bands is None:
        return _unknown(
            Dimension.LIQUIDITY, "QUOTE_MINT_WITHOUT_BANDS", quote_mint=record.quote_mint
        )
    held = record.liquidity_quote_raw
    if held >= bands.high_quote_raw:
        band = Band.HIGH
    elif held >= bands.medium_quote_raw:
        band = Band.MEDIUM
    else:
        band = Band.LOW
    return _known(Dimension.LIQUIDITY, band, "QUOTE_RESERVES_BANDED", quote_raw=held)


def _observed_seconds(record: LaunchRecord, now: datetime) -> int:
    return int((now - record.first_detected_at) // timedelta(seconds=1))


# A launch discovered from a PumpPortal claim has no trade stream unless one
# was attached to it (a later stage); its activity dimensions stay UNKNOWN.
CLAIM_FLAG: Final = "PROVIDER_CLAIM_PUMPPORTAL"
TRADE_STREAM_FLAG: Final = "TRADE_STREAM_OBSERVED"


def _activity_gate(
    dimension: Dimension, record: LaunchRecord, now: datetime, config: ScoreConfig
) -> DimensionScore | None:
    if record.source not in config.activity_sources:
        return _unknown(dimension, "ACTIVITY_NOT_DECODED_FOR_SOURCE", source=record.source)
    if CLAIM_FLAG in record.flags and TRADE_STREAM_FLAG not in record.flags:
        # Discovered from a provider claim with no trade stream: no observed
        # trade is "not observed", never "no activity" (that would be a LOW band).
        return _unknown(dimension, "TRADES_NOT_OBSERVED_FOR_CLAIM_DISCOVERY")
    observed = _observed_seconds(record, now)
    if observed < config.min_observed_seconds:
        return _unknown(dimension, "OBSERVATION_TOO_SHORT", observed_seconds=observed)
    return None


def _recent(
    trades: Sequence[TradeObserved], now: datetime, config: ScoreConfig
) -> tuple[list[TradeObserved], int]:
    start = now - timedelta(seconds=config.activity_window_seconds)
    timed = [trade for trade in trades if trade.occurred_at is not None]
    recent = [
        trade
        for trade in timed
        if trade.occurred_at is not None and start < trade.occurred_at <= now
    ]
    return recent, len(trades) - len(timed)


def _speed(
    record: LaunchRecord, trades: Sequence[TradeObserved], now: datetime, config: ScoreConfig
) -> DimensionScore:
    gated = _activity_gate(Dimension.SPEED, record, now, config)
    if gated is not None:
        return gated
    if trades and all(trade.occurred_at is None for trade in trades):
        return _unknown(Dimension.SPEED, "TRADE_TIMES_UNKNOWN", trades=len(trades))
    recent, untimed = _recent(trades, now, config)
    seconds = min(config.activity_window_seconds, _observed_seconds(record, now))
    rate = Fraction(len(recent) * 60, seconds)
    if rate >= Fraction(config.speed_high_trades_per_minute):
        band = Band.HIGH
    elif rate >= Fraction(config.speed_medium_trades_per_minute):
        band = Band.MEDIUM
    else:
        band = Band.LOW
    return _known(
        Dimension.SPEED,
        band,
        "TRADE_RATE_BANDED",
        trades_in_window=len(recent),
        window_seconds=seconds,
        untimed_trades=untimed,
    )


def _pulse(
    record: LaunchRecord, trades: Sequence[TradeObserved], now: datetime, config: ScoreConfig
) -> DimensionScore:
    gated = _activity_gate(Dimension.PULSE, record, now, config)
    if gated is not None:
        return gated
    if record.source not in config.trader_sources:
        return _unknown(Dimension.PULSE, "TRADER_NOT_IN_EVENTS", source=record.source)
    recent, _ = _recent(trades, now, config)
    traders = {trade.trader for trade in recent if trade.trader is not None}
    buys = sum(1 for trade in recent if trade.side == Side.BUY)
    if len(traders) >= config.pulse_high_traders:
        band = Band.HIGH
    elif len(traders) >= config.pulse_medium_traders:
        band = Band.MEDIUM
    else:
        band = Band.LOW
    return _known(
        Dimension.PULSE,
        band,
        "DISTINCT_TRADERS_BANDED",
        distinct_traders=len(traders),
        trades_in_window=len(recent),
        buys_in_window=buys,
    )


def _whales(
    record: LaunchRecord, trades: Sequence[TradeObserved], now: datetime, config: ScoreConfig
) -> DimensionScore:
    gated = _activity_gate(Dimension.WHALES, record, now, config)
    if gated is not None:
        return gated
    if record.source not in config.trader_sources:
        return _unknown(Dimension.WHALES, "TRADER_NOT_IN_EVENTS", source=record.source)
    bought: dict[str, int] = defaultdict(int)
    for trade in trades:
        if trade.side == Side.BUY and trade.trader is not None:
            bought[trade.trader] += trade.base_raw
    total = sum(bought.values())
    if len(bought) < config.whales_min_buyers or total == 0:
        return _unknown(Dimension.WHALES, "TOO_FEW_BUYERS", buyers=len(bought))
    top = sum(sorted(bought.values(), reverse=True)[: config.whales_top_n])
    share = Fraction(top, total)
    if share <= Fraction(config.whales_high_max_share):
        band = Band.HIGH
    elif share <= Fraction(config.whales_medium_max_share):
        band = Band.MEDIUM
    else:
        band = Band.LOW
    return _known(
        Dimension.WHALES,
        band,
        "TOP_BUYER_SHARE_BANDED",
        buyers=len(bought),
        top_n=config.whales_top_n,
        top_share=f"{share.numerator}/{share.denominator}",
    )


def score_launch(
    record: LaunchRecord,
    trades: Sequence[TradeObserved],
    *,
    now: datetime,
    config: ScoreConfig,
) -> LaunchScore:
    """Score one launch at `now`. Pure: same inputs, same score."""
    if now.utcoffset() is None:
        raise ValueError("Scoring time must be timezone-aware")
    dimensions = (
        _gap(record, config),
        _liquidity(record, config),
        _speed(record, trades, now, config),
        _whales(record, trades, now, config),
        _pulse(record, trades, now, config),
    )
    weights = {key: Fraction(value) for key, value in config.weights.items()}
    known = [item for item in dimensions if item.band is not None]
    known_weight = sum((weights[item.dimension] for item in known), Fraction(0))
    coverage = known_weight / sum(weights.values(), Fraction(0))
    total: int | None = None
    priority = Priority.UNSCORED
    if known_weight > 0 and coverage >= Fraction(config.min_coverage):
        weighted = sum(
            (weights[item.dimension] * POINTS[item.band] for item in known if item.band),
            Fraction(0),
        )
        exact = weighted / known_weight
        total = int(
            (Decimal(exact.numerator) / Decimal(exact.denominator)).quantize(
                Decimal(1), rounding=ROUND_HALF_EVEN
            )
        )
        if total >= config.priority_high_min:
            priority = Priority.HIGH
        elif total >= config.priority_medium_min:
            priority = Priority.MEDIUM
        else:
            priority = Priority.LOW
    return LaunchScore(
        launch_id=record.id,
        scored_at=now,
        config_version=config.version,
        config_fingerprint=config.fingerprint(),
        dimensions=dimensions,
        coverage=(Decimal(coverage.numerator) / Decimal(coverage.denominator)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_EVEN
        ),
        total=total,
        priority=priority,
    )


__all__ = [
    "POINTS",
    "Band",
    "Dimension",
    "DimensionScore",
    "LaunchScore",
    "LiquidityBands",
    "Priority",
    "ScoreConfig",
    "score_launch",
]
