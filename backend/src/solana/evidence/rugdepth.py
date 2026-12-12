"""Rug intelligence V2: signals from trade-flow, holder, creator and funding evidence.

The same contract as rug-v1 (`src.solana.intelligence.rug`): a signal is an
observation worth a look, never a verdict. No rug label, no probability, no
score. Each signal carries

- `level`: CONTEXT, WATCH or REVIEW (orders review work only);
- `basis`: the basis of the evidence it rests on (MEASURED, PROVIDER_STATED,
  DERIVED) and, for statements about relations, `status` EVIDENCED or
  HYPOTHESIS;
- `provenance`: the rules version and the evidence references it was derived
  from;
- `limit`: what the signal cannot say.

Missing evidence is never a signal: an incomplete trade window yields
`limits`, not "no selling". Thresholds are fixed V2 parameters, listed with
every result.
"""

from decimal import Decimal
from typing import Any, Final

RULES_VERSION: Final = "rug-v2"
THRESHOLDS: Final[dict[str, Decimal]] = {
    "top10_rise_watch": Decimal("0.10"),
    "top10_share_review": Decimal("0.50"),
    "creator_sell_review": Decimal(1),
    "fast_repeat_seconds_watch": Decimal(600),
    "funded_before_launch_watch": Decimal(1),
    "price_drawdown_review": Decimal("-0.80"),
}


def _signal(
    code: str,
    level: str,
    basis: str,
    provenance: list[str],
    limit: str,
    *,
    status: str = "EVIDENCED",
    value: Any = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "level": level,
        "basis": basis,
        "status": status,
        "value": value,
        "provenance": {"rules": RULES_VERSION, "evidence": provenance[:12]},
        "limit": limit,
    }


def signals(
    *,
    trade_window: dict[str, Any] | None,
    holder_series: dict[str, Any] | None,
    creator_history: dict[str, Any] | None,
    funding: dict[str, Any] | None,
    funded_before_launch: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """All rug-v2 signals one launch's evidence supports, and what limited them."""
    found: list[dict[str, Any]] = []
    limits: list[str] = []

    if trade_window is None:
        limits.append("TRADE_FLOW_NOT_CAPTURED")
    else:
        ref = [f"trade_window:{trade_window['start']}..{trade_window['end']}"]
        if not trade_window["complete"]:
            limits.append("TRADE_WINDOW_INCOMPLETE")
        patterns = set(trade_window.get("patterns", ()))
        if trade_window.get("creator_sells", 0) >= THRESHOLDS["creator_sell_review"]:
            found.append(
                _signal(
                    "CREATOR_SOLD_EARLY",
                    "REVIEW",
                    "DERIVED",
                    ref,
                    "a sale by the creator address; other wallets of the creator are unknown",
                    value=trade_window["creator_sells"],
                )
            )
        if "ONE_SIDED_SELLING" in patterns:
            found.append(
                _signal(
                    "ONE_SIDED_SELLING",
                    "WATCH",
                    "DERIVED",
                    ref,
                    "sell share of observed volume; lower bound when the window is incomplete",
                )
            )
        if "DOMINANT_BUYER" in patterns:
            found.append(
                _signal(
                    "DOMINANT_BUYER",
                    "WATCH",
                    "DERIVED",
                    ref,
                    "one address; several addresses of one actor are not linked here",
                    value=trade_window.get("top_buyer_share"),
                )
            )
        if "SAME_TRADER_BOTH_SIDES" in patterns:
            found.append(
                _signal(
                    "SAME_TRADER_BOTH_SIDES",
                    "CONTEXT",
                    "DERIVED",
                    ref,
                    "buying and selling in one window is common; not wash trading by itself",
                )
            )
        drawdown = trade_window.get("max_drawdown")
        if drawdown is not None and Decimal(drawdown) <= THRESHOLDS["price_drawdown_review"]:
            found.append(
                _signal(
                    "DEEP_DRAWDOWN_IN_WINDOW",
                    "REVIEW",
                    "DERIVED",
                    ref,
                    "trade prices in the window; not a realisable exit price",
                    value=drawdown,
                )
            )

    if holder_series is None or not holder_series.get("reads"):
        limits.append("HOLDERS_NOT_READ")
    else:
        refs = list(holder_series.get("evidence", []))
        limits.extend(f"HOLDERS_{gap}" for gap in holder_series.get("gaps", []))
        change = holder_series.get("top10_change")
        if change is not None and Decimal(change) >= THRESHOLDS["top10_rise_watch"]:
            found.append(
                _signal(
                    "HOLDER_CONCENTRATION_RISING",
                    "WATCH",
                    "DERIVED",
                    refs,
                    "largest accounts only; holder count unknown",
                    value=change,
                )
            )
        latest = holder_series.get("latest_top10_share")
        if latest is not None and Decimal(latest) >= THRESHOLDS["top10_share_review"]:
            found.append(
                _signal(
                    "HOLDER_CONCENTRATION_HIGH",
                    "REVIEW",
                    "MEASURED",
                    refs,
                    "bonding curve excluded; owners partly unresolved possible",
                    value=latest,
                )
            )
        if holder_series.get("creator_among_top") == "ENTERED_TOP":
            found.append(
                _signal(
                    "CREATOR_ENTERED_TOP_HOLDERS",
                    "WATCH",
                    "MEASURED",
                    refs,
                    "creator address only",
                )
            )

    if creator_history is None:
        limits.append("CREATOR_NOT_KNOWN")
    else:
        gap = creator_history.get("min_seconds_between_launches")
        if gap is not None and Decimal(str(gap)) <= THRESHOLDS["fast_repeat_seconds_watch"]:
            found.append(
                _signal(
                    "FAST_REPEAT_CREATOR",
                    "WATCH",
                    "DERIVED",
                    [f"creator:{creator_history['creator']}"],
                    "launches seen by this observer only",
                    value=gap,
                )
            )

    if funding is None:
        limits.append("FUNDING_NOT_ANALYSED")
    else:
        if funding.get("coverage") != "COMPLETE":
            limits.append(f"FUNDING_HISTORY_{funding.get('coverage', 'UNKNOWN')}")
        for item in funding.get("hypotheses", []):
            found.append(
                _signal(
                    "SHARED_FUNDER",
                    "WATCH",
                    "DERIVED",
                    [f"funder:{item['funder']}"],
                    "a shared funder is not common control",
                    status="HYPOTHESIS",
                    value=item.get("other_creators_total"),
                )
            )
        if funding.get("truncated"):
            limits.append("FUNDING_EXPANSION_TRUNCATED")
    if funded_before_launch:
        found.append(
            _signal(
                "FUNDED_JUST_BEFORE_LAUNCH",
                "CONTEXT",
                "MEASURED",
                [f"funder:{item['funder']}" for item in funded_before_launch],
                "funding a launch wallet is normal; listed for review context",
                value=len(funded_before_launch),
            )
        )
    order = {"REVIEW": 0, "WATCH": 1, "CONTEXT": 2}
    found.sort(key=lambda item: (order[item["level"]], item["code"]))
    return {
        "rules": RULES_VERSION,
        "signals": found,
        "limits": sorted(set(limits)),
        "thresholds": {key: str(value) for key, value in THRESHOLDS.items()},
        "verdict": None,  # never: signals are for review, not a classification
    }


__all__ = ["RULES_VERSION", "THRESHOLDS", "signals"]
