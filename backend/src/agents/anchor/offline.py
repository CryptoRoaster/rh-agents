"""ANCHOR offline: an analytical price-impact assessment, never a quote.

ANCHOR live reads executable quotes. None were recorded for Solana and no quote
source exists, so the verdict stays QUOTE_UNKNOWN and every execution input
(fees, slippage beyond the curve, routing, latency, USD value) stays UNKNOWN.

What can be said analytically, with each assumption named (v3):

- **curve model**: a pump.fun bonding curve trades on the constant product of
  its *virtual* reserves. Whether the observed trades obey it is checked from
  their own reserves and amounts (`market.curve_model_check`); when they do,
  the quote amount moved the reserves in full and fees are charged outside the
  reserves. When some do not, the model is reported as not validated for this
  case and the scenarios below are labelled accordingly.
- **liquidity limits**: the *real* reserves bound what exists. A buy can take
  at most the real token reserves; a sale can return at most the real quote
  reserves. Virtual reserves set the price, real reserves set the limit.
- **scenarios**: for the reference sizes, from the newest admitted curve state
  (a trade's post-trade state or our read, whichever is later): tokens out,
  average and post-trade marginal price, impact against the current marginal
  price, and the round trip back to SOL on the post-trade curve, all gross of
  fees, in SOL per token when the mint's decimals are known.
- **units**: lamports, raw token units and SOL per token are named on every
  value; there is no USD.

No size is proposed, no TradeIntent, order or fill exists, and
`executable` is always False.
"""

from decimal import Decimal, InvalidOperation
from typing import Any, Final

from src.agents.anchor.policy import ANCHOR_EXECUTION_V1
from src.offline import evidence as depth
from src.offline import market
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "anchor.liquidity-offline-v3"
ASSESSMENT_RULES: Final = "anchor-analytical-impact-v1"
LAMPORTS_PER_SOL: Final = Decimal(1_000_000_000)
UNKNOWN_INPUTS: Final = (
    "FEES",
    "PRIORITY_FEES",
    "SLIPPAGE_BEYOND_CURVE",
    "ROUTING",
    "OTHER_TRADES_IN_BETWEEN",
    "LATENCY",
    "USD_VALUE",
)


def _decimal(value: object) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def _q(value: Decimal, places: str = "0.0001") -> str:
    return str(value.quantize(Decimal(places)))


def assessment(view: CaseView) -> dict[str, Any]:
    states = market.points(view)
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    if not states:
        return {"rules": ASSESSMENT_RULES, "available": False, "gaps": ["NO_CURVE_STATE"]}
    state = states[-1]
    read = reads[-1] if reads else None
    real_token = None if read is None else _decimal(read.facts.get("real_token_reserves"))
    real_quote = None if read is None else _decimal(read.facts.get("real_quote_reserves"))
    places = market.decimals(view)
    model = market.curve_model_check(view)
    quote, token = state.virtual_quote, state.virtual_token
    price = state.price

    def shown(value: Decimal) -> str:
        return str(value if places is None else market.sol_per_token(value, places))

    rows = []
    for size in depth.REFERENCE_SIZES_SOL:
        amount_in = size * LAMPORTS_PER_SOL
        out = token - (quote * token) / (quote + amount_in)
        capped = real_token is not None and out > real_token
        if capped and real_token is not None:
            out = real_token
        after_q, after_t = quote + amount_in, token - out
        average = amount_in / out if out > 0 else None
        back = after_q - (after_q * after_t) / (after_t + out) if out > 0 else Decimal(0)
        back_capped = real_quote is not None and back > real_quote + amount_in
        rows.append(
            {
                "size_sol": str(size),
                "tokens_out_raw": str(out.quantize(Decimal(1))),
                "limited_by_real_token_reserves": capped,
                "average_price": None if average is None else shown(average),
                "marginal_price_after": shown(after_q / after_t),
                "impact_vs_marginal": None if average is None else _q(average / price - 1),
                "round_trip_sol_back": str((back / LAMPORTS_PER_SOL).quantize(Decimal("0.000001"))),
                "round_trip_loss_gross_of_fees": _q(1 - back / amount_in) if amount_in else None,
                "round_trip_limited_by_real_quote_reserves": back_capped,
            }
        )
    return {
        "rules": ASSESSMENT_RULES,
        "available": True,
        "basis": "DERIVED",
        "executable": False,
        "label": "analytical curve model, not a quote; no order, intent or size",
        "model": "CONSTANT_PRODUCT_ON_VIRTUAL_RESERVES",
        "model_check": model,
        "model_validated_for_case": model.get("status") == "CONSISTENT",
        "state_source": state.source,
        "state_age_seconds": round((view.decision_at - state.known_at).total_seconds(), 3),
        "price_unit": market.RAW_UNIT if places is None else market.SOL_UNIT,
        "marginal_price": shown(price),
        "virtual_quote_reserves_lamports": str(quote),
        "virtual_token_reserves_raw": str(token),
        "real_quote_reserves_sol": None
        if real_quote is None
        else str(real_quote / LAMPORTS_PER_SOL),
        "real_token_reserves_raw": None if real_token is None else str(real_token),
        "real_reserves_source": None if read is None else "our newest curve read",
        "assumptions": [
            "fees outside the reserves and UNKNOWN (amounts gross of fees)",
            "no other trade between the read and the scenario",
            "virtual reserves set the price, real reserves bound the amounts",
        ],
        "unknown": list(UNKNOWN_INPUTS),
        "reference_sizes": rows,
    }


def assess(view: CaseView, *, triggered: bool) -> AgentFinding:
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    newest = reads[-1] if reads else None
    reserves: Decimal | None = None
    if newest is not None:
        value = _decimal(newest.facts.get("real_quote_reserves"))
        reserves = None if value is None else value / LAMPORTS_PER_SOL
    gaps = [
        "NO_EXECUTABLE_QUOTE_SOURCE",
        "SLIPPAGE_UNKNOWN",
        "FEES_UNKNOWN",
        "LIQUIDITY_USD_UNKNOWN",
    ]
    if newest is None:
        gaps.insert(0, "NO_CURVE_READ")
    analytical = assessment(view)
    reasons: list[str] = []
    check = (analytical.get("model_check") or {}).get("status")
    if check == "CONSISTENT":
        reasons.append("CURVE_MODEL_CONSISTENT_WITH_OBSERVED_TRADES")
    elif check == "INCONSISTENT":
        gaps.append("CURVE_MODEL_NOT_VALIDATED_FOR_CASE")
    if any(row["limited_by_real_token_reserves"] for row in analytical.get("reference_sizes", [])):
        reasons.append("REFERENCE_SIZE_EXCEEDS_REAL_TOKEN_RESERVES")
    return AgentFinding(
        role="ANCHOR",
        capability=CAPABILITY,
        verdict="QUOTE_UNKNOWN",
        reason_codes=tuple(reasons),
        data_gaps=tuple(gaps),
        evidence=() if newest is None else (ref(newest),),
        in_workflow_path=triggered,
        model="NONE",
        detail={
            "policy": ANCHOR_EXECUTION_V1.version,
            "curve_real_quote_reserves_sol": None if reserves is None else str(reserves),
            "curve_complete": None if newest is None else newest.facts.get("complete"),
            "read_age_seconds": None
            if newest is None
            else round(view.age(newest).total_seconds(), 3),
            "position_size": None,
            "analytical_size_check": depth.size_check(view),
            "analytical_assessment": analytical,
        },
    )
