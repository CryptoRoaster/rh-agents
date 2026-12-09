"""Outcome tracking: what followed a discovery, measured only from evidence.

Every launch is owed a reading at fixed windows after its first detection
(5 min … 72 h). A window is PENDING until it ends; then it is measured from
the curve trades this system itself observed, or it says why it cannot be:

- `MEASURED`: a reference price and trades inside the window exist.
- `NO_ACTIVITY`: the window passed under full observation and the launch
  traded not once — an illiquid or abandoned token is a result, not a gap.
- `NO_REFERENCE`: trades exist but none states a price.
- `CURVE_CLOSED`: the bonding curve completed or migrated inside the window;
  later trading happens elsewhere (e.g. an AMM pool) and is not observed, so
  the window's end is UNKNOWN rather than the curve's last price.
- `INCOMPLETE_OBSERVATION`: no observer run covered the whole window; a
  missing reading is not "nothing happened".

No launch is ever left out (no survivorship bias): a window that cannot be
measured keeps its status and reason. Price ratios are exact fractions of the
observed curve price, rounded once for storage. **A price change is not a
realisable trading result**: fees, slippage, the price impact of one's own
trade, latency and exit liquidity are not part of it.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from enum import StrEnum
from fractions import Fraction
from typing import Final
from uuid import UUID

from pydantic import AwareDatetime, Field

from src.core.models import Contract
from src.solana.discovery.models import LaunchPhase, Side, TradeObserved
from src.solana.discovery.store import LaunchRecord

DEFAULT_WINDOWS_SECONDS: Final = (300, 900, 1_800, 3_600, 21_600, 86_400, 259_200)
# Gaps between an observer's heartbeats up to this long still count as observed.
COVERAGE_TOLERANCE: Final = timedelta(seconds=30)
_RATIO = Decimal("0.000001")
NOT_REALISABLE: Final = (
    "Observed curve price change; not a realisable trading result "
    "(fees, slippage, own price impact, latency and exit liquidity excluded)."
)


class OutcomeStatus(StrEnum):
    PENDING = "PENDING"
    MEASURED = "MEASURED"
    NO_ACTIVITY = "NO_ACTIVITY"
    NO_REFERENCE = "NO_REFERENCE"
    CURVE_CLOSED = "CURVE_CLOSED"
    INCOMPLETE_OBSERVATION = "INCOMPLETE_OBSERVATION"


class OutcomeMeasurement(Contract):
    """One window's facts. `None` is UNKNOWN, never zero."""

    reference_price: str | None = None  # quote base units per token base unit
    end_price: str | None = None
    price_change: str | None = None  # end / reference - 1
    max_rise: str | None = None  # highest observed / reference - 1
    max_drawdown: str | None = None  # lowest observed / reference - 1
    liquidity_start_quote_raw: int | None = None
    liquidity_end_quote_raw: int | None = None
    # None: the trades were not observed at all (point-sample outcomes).
    trades: int | None = 0
    buys: int | None = 0
    sells: int | None = 0
    distinct_traders: int | None = None
    score_start: int | None = None
    score_end: int | None = None
    last_trade_at: AwareDatetime | None = None
    reasons: tuple[str, ...] = ()
    note: str = NOT_REALISABLE


class OutcomeWindow(Contract):
    launch_id: UUID
    window_seconds: int = Field(strict=True, gt=0)
    due_at: AwareDatetime
    status: OutcomeStatus = OutcomeStatus.PENDING
    measured_at: AwareDatetime | None = None
    measurement: OutcomeMeasurement | None = None


def plan_outcome_windows(
    record: LaunchRecord, windows: tuple[int, ...] = DEFAULT_WINDOWS_SECONDS
) -> tuple[OutcomeWindow, ...]:
    if not windows or len(set(windows)) != len(windows) or min(windows) <= 0:
        raise ValueError("Outcome windows must be distinct positive durations")
    return tuple(
        OutcomeWindow(
            launch_id=record.id,
            window_seconds=seconds,
            due_at=record.first_detected_at + timedelta(seconds=seconds),
        )
        for seconds in sorted(windows)
    )


def covered(start: datetime, end: datetime, runs: Sequence[tuple[datetime, datetime]]) -> bool:
    """Whether observer runs, joined, cover [start, end] without a longer gap."""
    reached = start
    for run_start, run_end in sorted(runs):
        if run_start - reached > COVERAGE_TOLERANCE:
            break
        reached = max(reached, run_end)
        if reached + COVERAGE_TOLERANCE >= end:
            return True
    return reached + COVERAGE_TOLERANCE >= end


def _when(trade: TradeObserved) -> datetime:
    return trade.occurred_at if trade.occurred_at is not None else trade.evidence.received_at


def _price(trade: TradeObserved) -> Fraction | None:
    if trade.price is None:
        return None
    return Fraction(trade.price.quote_raw, trade.price.base_raw)


def _decimal(value: Fraction, quantum: Decimal = Decimal("1E-30")) -> str:
    """A rational as a plain decimal string, rounded once (half even)."""
    places = -quantum.as_tuple().exponent  # type: ignore[operator]
    digits = len(str(abs(value.numerator) // value.denominator)) + int(places) + 10
    with localcontext(prec=max(100, digits)):
        exact = Decimal(value.numerator) / Decimal(value.denominator)
        return format(exact.quantize(quantum, rounding=ROUND_HALF_EVEN).normalize(), "f")


def _ratio(value: Fraction) -> str:
    return _decimal(value, _RATIO)


def measure_window(
    window: OutcomeWindow,
    record: LaunchRecord,
    trades: Sequence[TradeObserved],
    *,
    now: datetime,
    runs: Sequence[tuple[datetime, datetime]],
    score_start: int | None = None,
    score_end: int | None = None,
) -> OutcomeWindow:
    """The window's reading at `now`, from observed trades only."""
    if now < window.due_at:
        return window.model_copy(update={"status": OutcomeStatus.PENDING})
    start, end = record.first_detected_at, window.due_at
    inside = sorted(
        (trade for trade in trades if start <= _when(trade) <= end),
        key=lambda trade: (_when(trade), trade.evidence.slot),
    )
    reasons: list[str] = []
    traders = {trade.trader for trade in inside}
    facts: dict[str, object] = {
        "trades": len(inside),
        "buys": sum(trade.side == Side.BUY for trade in inside),
        "sells": sum(trade.side == Side.SELL for trade in inside),
        "distinct_traders": None if None in traders else len(traders),
        "score_start": score_start,
        "score_end": score_end,
        "last_trade_at": _when(inside[-1]) if inside else None,
    }
    if not covered(start, end, runs):
        reasons.append("OBSERVER_NOT_RUNNING_FOR_WHOLE_WINDOW")
        return _done(window, OutcomeStatus.INCOMPLETE_OBSERVATION, now, facts, reasons)
    # The phase at measurement time, which is at most one pass after the window
    # ends (an unobserved end is INCOMPLETE_OBSERVATION above).
    closed = record.phase in (LaunchPhase.CURVE_COMPLETE, LaunchPhase.MIGRATED)
    if not inside:
        if record.phase != LaunchPhase.BONDING_CURVE:
            reasons.append(f"PHASE_{record.phase.value}")
            return _done(window, OutcomeStatus.CURVE_CLOSED, now, facts, reasons)
        reasons.append("NO_TRADE_OBSERVED_IN_WINDOW")
        return _done(window, OutcomeStatus.NO_ACTIVITY, now, facts, reasons)
    priced = [(trade, price) for trade in inside if (price := _price(trade)) is not None]
    liquid = [
        trade.liquidity_quote_raw for trade in inside if trade.liquidity_quote_raw is not None
    ]
    facts["liquidity_start_quote_raw"] = liquid[0] if liquid else None
    facts["liquidity_end_quote_raw"] = liquid[-1] if liquid and not closed else None
    if not priced:
        reasons.append("NO_PRICED_TRADE")
        return _done(window, OutcomeStatus.NO_REFERENCE, now, facts, reasons)
    reference = priced[0][1]
    prices = [price for _, price in priced]
    facts["reference_price"] = _decimal(reference)
    if reference > 0:
        facts["max_rise"] = _ratio(max(prices) / reference - 1)
        facts["max_drawdown"] = _ratio(min(prices) / reference - 1)
    else:
        reasons.append("REFERENCE_PRICE_ZERO")
    if closed:
        # The curve's last price is not the token's price at the window's end.
        reasons.append("CURVE_CLOSED_INSIDE_WINDOW")
        return _done(window, OutcomeStatus.CURVE_CLOSED, now, facts, reasons)
    facts["end_price"] = _decimal(prices[-1])
    if reference > 0:
        facts["price_change"] = _ratio(prices[-1] / reference - 1)
    if len(priced) == 1:
        reasons.append("SINGLE_PRICED_TRADE")
    return _done(window, OutcomeStatus.MEASURED, now, facts, reasons)


# --- point-sample outcomes (curve account reads, no trade stream) ---------------

# A curve read this close to a window's due time stands for its end.
SNAPSHOT_TOLERANCE: Final = timedelta(seconds=90)
SNAPSHOT_EARLY: Final = timedelta(seconds=15)


@dataclass(frozen=True)
class CurveSample:
    """One curve account read: the price and reserves the chain held at `slot`.

    `price` is the curve's computed price (virtual quote / virtual token
    reserves); `liquidity_quote_raw` is the **real** quote reserve. The other
    reserve fields, where a read stored them, let `src.solana.quality` decide
    whether the computed price is explained by real reserves at all.
    """

    read_at: datetime
    slot: int | None
    price: Fraction | None
    liquidity_quote_raw: int | None
    complete: bool
    virtual_quote_raw: int | None = None
    virtual_token_raw: int | None = None
    real_token_raw: int | None = None
    initial_virtual_quote_raw: int | None = None
    is_mayhem_mode: bool | None = None
    quote_mint: str | None = None
    quote_basis: str | None = None
    fields_present: int | None = None


def select_samples(
    window: OutcomeWindow, record: LaunchRecord, samples: Sequence[CurveSample]
) -> tuple[CurveSample | None, CurveSample | None]:
    """(reference, end) as `measure_from_samples` chooses them; None where absent.

    The end is the read nearest the due time (from `SNAPSHOT_EARLY` before to
    `SNAPSHOT_TOLERANCE` after); the reference the first priced read after
    detection, and only if it is not later than the end.
    """
    ordered = sorted(samples, key=lambda sample: sample.read_at)
    ends = [
        sample
        for sample in ordered
        if window.due_at - SNAPSHOT_EARLY <= sample.read_at <= window.due_at + SNAPSHOT_TOLERANCE
    ]
    if not ends:
        return None, None
    end = min(ends, key=lambda sample: abs((sample.read_at - window.due_at).total_seconds()))
    priced = [
        sample
        for sample in ordered
        if sample.price is not None and sample.read_at >= record.first_detected_at
    ]
    reference = priced[0] if priced and priced[0].read_at <= end.read_at else None
    return reference, end


def measure_from_samples(
    window: OutcomeWindow,
    record: LaunchRecord,
    samples: Sequence[CurveSample],
    *,
    now: datetime,
    score_start: int | None = None,
    score_end: int | None = None,
) -> OutcomeWindow:
    """The window's reading from curve reads alone (discovery without a trade stream).

    The reference is the first priced read after detection, the end the read
    nearest the due time (from `SNAPSHOT_EARLY` before to `SNAPSHOT_TOLERANCE`
    after). Trade counts and intra-window extremes are UNKNOWN — point samples
    cannot see what happened between them — and say so in the reasons.
    """
    if now < window.due_at:
        return window.model_copy(update={"status": OutcomeStatus.PENDING})
    if now < window.due_at + SNAPSHOT_TOLERANCE and not any(
        window.due_at - SNAPSHOT_EARLY <= sample.read_at for sample in samples
    ):
        return window.model_copy(update={"status": OutcomeStatus.PENDING})  # read may follow
    ordered = sorted(samples, key=lambda sample: sample.read_at)
    reasons = ["CURVE_POINT_SAMPLES", "TRADES_NOT_OBSERVED"]
    facts: dict[str, object] = {
        "trades": None,
        "buys": None,
        "sells": None,
        "distinct_traders": None,
        "score_start": score_start,
        "score_end": score_end,
        "last_trade_at": None,
    }
    reference, end = select_samples(window, record, samples)
    if end is None:
        reasons.append("NO_CURVE_READ_AT_DUE_TIME")
        return _done(window, OutcomeStatus.INCOMPLETE_OBSERVATION, now, facts, reasons)
    if reference is None:
        reasons.append("NO_PRICED_CURVE_READ_BEFORE_END")
        return _done(window, OutcomeStatus.NO_REFERENCE, now, facts, reasons)
    assert reference.price is not None
    facts["reference_price"] = _decimal(reference.price)
    facts["liquidity_start_quote_raw"] = reference.liquidity_quote_raw
    reasons.append("EXTREMES_UNKNOWN_BETWEEN_SAMPLES")
    if end.complete or any(s.complete for s in ordered if s.read_at <= end.read_at):
        reasons.append("CURVE_COMPLETE_AT_SAMPLE")
        return _done(window, OutcomeStatus.CURVE_CLOSED, now, facts, reasons)
    if end.price is None:
        reasons.append("END_READ_WITHOUT_PRICE")
        return _done(window, OutcomeStatus.NO_REFERENCE, now, facts, reasons)
    facts["end_price"] = _decimal(end.price)
    facts["liquidity_end_quote_raw"] = end.liquidity_quote_raw
    if reference.price > 0:
        facts["price_change"] = _ratio(end.price / reference.price - 1)
    else:
        reasons.append("REFERENCE_PRICE_ZERO")
    return _done(window, OutcomeStatus.MEASURED, now, facts, reasons)


# An observer measures due windows every pass (30 s); a window still PENDING
# this long after its due time was not measured by any pass.
SETTLE_GRACE: Final = timedelta(seconds=120)
DERIVED_REASON_STOPPED: Final = "OBSERVER_NOT_RUNNING_AT_DUE_TIME"


def displayed_status(
    stored: str, due_at: datetime, *, now: datetime, observer_running: bool
) -> dict[str, object]:
    """How a stored window reads at `now`, without writing anything.

    A window stays PENDING in the database until an observer pass measures it.
    When no observer is running and the window is overdue, it can no longer be
    measured from a complete observation: it is shown as
    INCOMPLETE_OBSERVATION, marked `derived` (no measurement, no invented
    value). The next observer pass persists that status the same way
    `measure_window` would. With an observer running, an overdue window stays
    PENDING but is flagged `overdue`, because the next pass will settle it.
    """
    if stored != OutcomeStatus.PENDING or now <= due_at + SETTLE_GRACE:
        return {"status": stored, "derived": False, "overdue": False, "derived_reasons": []}
    if observer_running:
        return {"status": stored, "derived": False, "overdue": True, "derived_reasons": []}
    return {
        "status": OutcomeStatus.INCOMPLETE_OBSERVATION.value,
        "derived": True,
        "overdue": True,
        "derived_reasons": [DERIVED_REASON_STOPPED],
    }


def _done(
    window: OutcomeWindow,
    status: OutcomeStatus,
    now: datetime,
    facts: dict[str, object],
    reasons: list[str],
) -> OutcomeWindow:
    measurement = OutcomeMeasurement.model_validate({**facts, "reasons": tuple(reasons)})
    return window.model_copy(
        update={"status": status, "measured_at": now, "measurement": measurement}
    )


__all__ = [
    "COVERAGE_TOLERANCE",
    "DERIVED_REASON_STOPPED",
    "SNAPSHOT_TOLERANCE",
    "CurveSample",
    "measure_from_samples",
    "select_samples",
    "SETTLE_GRACE",
    "displayed_status",
    "DEFAULT_WINDOWS_SECONDS",
    "NOT_REALISABLE",
    "OutcomeMeasurement",
    "OutcomeStatus",
    "OutcomeWindow",
    "covered",
    "measure_window",
    "plan_outcome_windows",
]
