"""VECTOR offline: whether a setup could be derived from the evidence at the instant.

VECTOR's live sufficiency gate (`src/agents/vector/sufficiency.py`) requires a
USD-per-base-unit market history before a model may propose a setup. The
recorded Solana evidence is a handful of bonding-curve reads priced in SOL
(lamports per raw token), with no trades and no USD conversion, so the gate's
own verdict applies: the history is too short and in the wrong price basis.
The capability computes that deterministically from the admissible curve reads
and, like the live handler, produces no setup and no evidence when insufficient.

Since v2 it also analyses the price path it does have (`src.offline.evidence`):
change, drawdown, per-minute steps and acceleration over our own curve reads,
in their recorded basis. That is analysis, not a setup: the gate still decides.
"""

from decimal import Decimal, InvalidOperation
from typing import Final

from src.agents.vector.policy import VECTOR_SETUP_V1
from src.offline import evidence as depth
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "vector.setup-sufficiency-offline-v2"
REQUIRED_BASIS: Final = "USD_PER_BASE_UNIT"
RECORDED_BASIS: Final = "LAMPORTS_PER_RAW_TOKEN"
# The live gate's minimum: closed one-hour bars, not individual reads. A launch
# watched for minutes cannot meet it, whatever the read count.
MIN_CLOSED_BARS: Final = VECTOR_SETUP_V1.min_closed_bars


def curve_price(facts: dict[str, object]) -> Decimal | None:
    """Virtual quote over virtual token reserves: the curve's own marginal price."""
    try:
        quote = Decimal(str(facts.get("virtual_quote_reserves")))
        token = Decimal(str(facts.get("virtual_token_reserves")))
    except InvalidOperation:
        return None
    return quote / token if token > 0 and quote > 0 else None


def assess(view: CaseView) -> AgentFinding:
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    prices = [price for item in reads if (price := curve_price(item.facts)) is not None]
    span = (reads[-1].known_at - reads[0].known_at) if len(reads) > 1 else None
    hours = 0 if span is None else int(span.total_seconds() // 3600)
    gaps = ["MARKET_HISTORY_PRICE_BASIS_MISMATCH"]
    if hours < MIN_CLOSED_BARS:
        gaps.append("MARKET_HISTORY_TOO_SHORT")
    if not view.all("TRADE"):
        gaps.append("NO_TRADES_OBSERVED")
    path = depth.curve_path(view)
    gaps.extend(path.get("gaps", []))
    reasons = []
    if path.get("acceleration"):
        reasons.append(f"PRICE_PATH_{path['acceleration']}")
    return AgentFinding(
        role="VECTOR",
        capability=CAPABILITY,
        verdict="INSUFFICIENT_MARKET_HISTORY",
        reason_codes=tuple(reasons),
        data_gaps=tuple(dict.fromkeys(gaps)),
        evidence=tuple(ref(item) for item in reads[-4:]),
        in_workflow_path=True,
        model="NOT_RUN_OFFLINE",
        detail={
            "price_points": len(prices),
            "closed_hour_bars": hours,
            "required_closed_bars": MIN_CLOSED_BARS,
            "timeframe": VECTOR_SETUP_V1.history_timeframe,
            "recorded_basis": RECORDED_BASIS,
            "required_basis": REQUIRED_BASIS,
            "setup_proposed": False,
            "price_path": path,
        },
    )
