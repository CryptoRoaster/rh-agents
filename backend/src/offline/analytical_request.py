"""The complete analytical risk request of one case: every input SENTINEL would need.

For isolated, purely analytical evaluation. It lists, field by field, what the
case could establish at the decision instant, with value, basis, age and the
engine reason code its absence produces, and computes how complete the
request is. It is never executable: there is no `TradeIntent`, no order, no
size and no fill, and `executable` is always False. SENTINEL itself is asked
through `src.risk.admission.admit`, unchanged; this record sits beside that
answer so a reader can see exactly which inputs were missing and why.
"""

from datetime import datetime
from typing import Any, Final

from src.offline.evidence import size_check
from src.offline.findings import AgentFinding
from src.offline.pointintime import CaseView

VERSION: Final = "analytical-risk-request-v1"
# Engine inputs in the engine's own vocabulary, and the reason code each one's
# absence produces (src/risk/engine.py, src/risk/admission.py).
FIELDS: Final[dict[str, str]] = {
    "size": "INTENT_SIZE_UNAVAILABLE",
    "price_usd": "MARKET_SNAPSHOT_UNAVAILABLE",
    "liquidity_usd": "LIQUIDITY_UNKNOWN",
    "holder_domain": "HOLDERS_UNKNOWN",
    "holder_metrics": "HOLDER_METRICS_UNKNOWN",
    "fees": "FEES_UNKNOWN",
    "slippage": "SLIPPAGE_UNKNOWN",
    "tradability": "TOKEN_UNKNOWN",
    "routing": "ROUTING_UNKNOWN",
    "fdv": "FDV_UNKNOWN",
    "portfolio": "PORTFOLIO_DATA_UNKNOWN",
    "data_age": "STALE_OR_FUTURE_SAFETY_DATA",
}


def _field(
    value: Any, *, basis: str | None, age: float | None = None, note: str | None = None
) -> dict[str, Any]:
    return {
        "known": value is not None,
        "value": value,
        "basis": basis,
        "age_seconds": age,
        "note": note,
    }


def build(view: CaseView, atlas: AgentFinding, *, decided_at: datetime) -> dict[str, Any]:
    """Every engine input for this case at its instant, known or not, and why."""
    detail = atlas.detail
    curve = view.latest("CURVE_READ")
    curve_age = None if curve is None else round(view.age(curve).total_seconds(), 3)
    reserves = None if curve is None else curve.facts.get("real_quote_reserves")
    holder = view.latest("HOLDER_READ")
    holder_age = None if holder is None else round(view.age(holder).total_seconds(), 3)
    mint = view.latest("MINT_READ")
    analytical = size_check(view)
    fields = {
        "size": _field(
            None,
            basis=None,
            note="no component of this replay may propose a size; reference sizes "
            "below are analytical only",
        ),
        "price_usd": _field(None, basis=None, note="prices exist in SOL only; no USD conversion"),
        "liquidity_usd": _field(
            None,
            basis=None,
            note=None
            if reserves is None
            else f"curve real quote reserves {reserves} lamports (MEASURED), USD unknown",
            age=curve_age,
        ),
        "holder_domain": _field(
            None, basis=None, note="holder counts were never measured; the domain stays UNKNOWN"
        ),
        "holder_metrics": _field(
            detail.get("top10_share_excl_curve"),
            basis="MEASURED" if detail.get("top10_share_excl_curve") else None,
            age=holder_age,
            note="top-ten share known, holder count unknown"
            if detail.get("top10_share_excl_curve")
            else None,
        ),
        "fees": _field(None, basis=None, note="no fee record; pump.fun fees not modelled"),
        "slippage": _field(
            None,
            basis=None,
            note="curve impact for reference sizes is analytical, not a slippage estimate",
        ),
        "tradability": _field(
            detail.get("contract_integrity")
            if detail.get("contract_integrity") != "UNKNOWN"
            else None,
            basis="MEASURED" if mint is not None else None,
            age=None if mint is None else round(view.age(mint).total_seconds(), 3),
            note="contract check (authorities, extensions); transfer not simulated",
        ),
        "routing": _field(None, basis=None, note="no route source for the bonding curve"),
        "fdv": _field(None, basis=None, note="needs a USD price"),
        "portfolio": _field(None, basis=None, note="offline replay has no account"),
        "data_age": _field(
            max((age for age in (curve_age, holder_age) if age is not None), default=None),
            basis="DERIVED",
            note="oldest safety-relevant read used",
        ),
    }
    missing = [name for name, item in fields.items() if not item["known"]]
    return {
        "version": VERSION,
        "decided_at": decided_at.isoformat(),
        "executable": False,
        "trade_intent": None,
        "order": None,
        "fields": fields,
        "known": len(fields) - len(missing),
        "required": len(fields),
        "completeness": round((len(fields) - len(missing)) / len(fields), 4),
        "missing": missing,
        "missing_reason_codes": [FIELDS[name] for name in missing],
        "analytical_reference_sizes": analytical.get("reference_sizes"),
        "label": "analytical only: never an order, an intent or a size",
    }


__all__ = ["FIELDS", "VERSION", "build"]
