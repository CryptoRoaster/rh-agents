"""SENTINEL admission: the risk gate for requests the engine cannot even be asked.

`evaluate` needs a complete `TradeIntent` and a USD-priced `MarketSnapshot`.
A case that cannot supply them must still pass through SENTINEL rather than
around it, and must leave a reason a reader can compare with the engine's own.
`admit` therefore:

- calls the real `evaluate` whenever a snapshot and a `TradeIntent` exist, and
  returns its verdict unchanged (`engine_evaluated=True`). It never builds an
  intent itself: a size comes only from the services allowed to carry one
  (`tests/commander/test_sizing.py`), and the offline replay has none;
- otherwise refuses with the engine's own reason codes for every input it can
  judge, in the engine's order, plus `MARKET_SNAPSHOT_UNAVAILABLE` and/or
  `INTENT_SIZE_UNAVAILABLE` for what it could not be given.

It never approves on the fallback path: an incomplete request is a refusal,
whatever else it says (invariant 8, fail closed). The kill switch still pauses,
first, as in the engine. Limits are read, never changed. The holder-domain
reasons for a SELL are the subject of Issue #114 and are applied exactly as the
engine applies them today; `ISSUE_114_REASONS` only labels them for readers.
"""

from datetime import datetime
from decimal import Decimal
from typing import Final
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.core.models import (
    MarketSnapshot,
    RiskContext,
    RiskLimits,
    RiskOutcome,
    SafetyStatus,
    Side,
    TradeIntent,
    TradingMode,
)
from src.risk.engine import ORDER, evaluate

# Issue #114 (open): whether an unestablished holder domain should keep
# blocking a SELL. Unchanged until decided; reported, never relaxed.
ISSUE_114_REASONS: Final = frozenset({"HOLDERS_UNKNOWN", "HOLDER_METRICS_UNKNOWN", "TOKEN_UNKNOWN"})


class AdmissionRequest(BaseModel):
    """What the caller could establish. Every unknown stays explicitly unknown."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_id: str
    side: Side = Side.BUY
    mode: TradingMode
    detected_at: AwareDatetime
    decided_at: AwareDatetime
    market: MarketSnapshot | None = None
    # Built by a service allowed to carry a size; never constructed here.
    intent: TradeIntent | None = None
    # Used only on the fallback path, where no snapshot carries them.
    token: SafetyStatus = SafetyStatus.UNKNOWN
    routing: SafetyStatus = SafetyStatus.UNKNOWN
    holders: SafetyStatus = SafetyStatus.UNKNOWN
    holder_count: int | None = None
    top_ten_fraction: Decimal | None = None
    liquidity_usd: Decimal | None = None
    context: RiskContext = Field(default_factory=RiskContext)
    correlation_id: UUID


class Admission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: RiskOutcome
    reason_codes: tuple[str, ...] = Field(min_length=1)
    engine_evaluated: bool
    issue_114_reasons: tuple[str, ...] = ()
    limits: dict[str, str]


def _limits_view(limits: RiskLimits) -> dict[str, str]:
    return {
        "kill_switch": str(limits.kill_switch).lower(),
        "max_top_ten_holder_fraction": str(limits.max_top_ten_holder_fraction),
        "min_liquidity_usd": str(limits.min_liquidity_usd),
        "max_slippage_bps": str(limits.max_slippage_bps),
        "max_snapshot_age_seconds": str(limits.max_snapshot_age_seconds),
        "max_position_size_usd": str(limits.max_position_size_usd),
    }


def _admission(
    outcome: RiskOutcome, reasons: list[str], engine: bool, limits: RiskLimits
) -> Admission:
    unique = tuple(dict.fromkeys(reasons))
    return Admission(
        outcome=outcome,
        reason_codes=unique,
        engine_evaluated=engine,
        issue_114_reasons=tuple(code for code in unique if code in ISSUE_114_REASONS),
        limits=_limits_view(limits),
    )


def admit(request: AdmissionRequest, limits: RiskLimits, *, now: datetime) -> Admission:
    if request.market is not None and request.intent is not None:
        decision = evaluate(request.intent, request.market, request.context, limits, now=now)
        return _admission(decision.outcome, list(decision.reason_codes), True, limits)

    reasons: list[str] = []
    pause = False
    buying = request.side == Side.BUY
    if limits.kill_switch:
        reasons.append("KILL_SWITCH")
        pause = True
    if request.mode != TradingMode.PAPER:
        reasons.append("MODE_NOT_EXECUTABLE")
    if request.market is None:
        reasons.append("MARKET_SNAPSHOT_UNAVAILABLE")
    if request.intent is None:
        reasons.append("INTENT_SIZE_UNAVAILABLE")
    checks = {
        "TOKEN": request.token,
        "ROUTING": request.routing,
        "ACCOUNTING": request.context.accounting,
    }
    if buying or request.holders == SafetyStatus.UNKNOWN:
        checks["HOLDERS"] = request.holders
    for name, status in sorted(checks.items(), key=lambda item: ORDER[item[0]]):
        if status != SafetyStatus.PASS:
            reasons.append(f"{name}_{status.value}")
    if request.holder_count is None or request.top_ten_fraction is None:
        reasons.append("HOLDER_METRICS_UNKNOWN")
    elif buying and (
        request.holder_count == 0 or request.top_ten_fraction > limits.max_top_ten_holder_fraction
    ):
        reasons.append("HOLDER_CONCENTRATION_LIMIT")
    if request.liquidity_usd is None:
        reasons.append("LIQUIDITY_UNKNOWN")
    elif (
        (request.liquidity_usd < limits.min_liquidity_usd) if buying else request.liquidity_usd <= 0
    ):
        reasons.append("INSUFFICIENT_LIQUIDITY")
    if buying:
        reasons.append("FDV_UNKNOWN")
    reasons.extend(("SLIPPAGE_UNKNOWN", "FEES_UNKNOWN"))
    context = request.context
    if any(
        value is None
        for value in (
            context.cash_usd,
            context.exposure_usd,
            context.position_quantity,
            context.daily_loss_usd,
        )
    ):
        reasons.append("PORTFOLIO_DATA_UNKNOWN")
    return _admission(
        RiskOutcome.PAUSE_SYSTEM if pause else RiskOutcome.REJECT, reasons, False, limits
    )
