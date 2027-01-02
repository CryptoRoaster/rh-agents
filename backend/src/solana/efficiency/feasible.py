"""What each strategy needs, what of it is there, and what one full case would cost. Pure.

The needs are those of the checks in force; nothing here loosens one.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Final

from src.solana.efficiency.study import Signal
from src.solana.hub.parts import share
from src.solana.signals import rules
from src.solana.wallets import discovery as dc

NEEDS: Final[dict[str, dict[str, Any]]] = {
    "A": {"sources": ["Trades", "Reservekette", "Sicherheitslesung", "Wallet-Historie"],
          "window": 300},
    "B": {"sources": ["Trades", "Reservekette", "Sicherheitslesung", "Wallet-Gruppen"],
          "window": 300},
    "C": {"sources": ["Trades", "Reservekette", "Sicherheitslesung"], "window": 300},
    "D": {"sources": ["Poolzustände", "Trades mit Wallets", "SOL/USD", "Wallet-Gruppen",
                      "Wallet-Historie", "Sicherheitslesung"], "window": 86_400},
    "E": {"sources": ["Poolzustände", "Trades mit Wallets", "SOL/USD", "Wallet-Gruppen",
                      "Sicherheitslesung"], "window": 86_400},
}  # fmt: skip
POOLS: Final = (5, 10, 20, 50)
SHARE: Final = 0.5  # of the day's credits, as in S8


def strategies(
    signals: Sequence[Signal], days: float, credits_per_market_hour: float | None,
    dollars: Mapping[str, Any],
) -> dict[str, Any]:  # fmt: skip
    rows = []
    for strategy, needs in NEEDS.items():
        own = [s for s in signals if s.strategy == strategy]
        unknown: Counter[str] = Counter()
        refused: Counter[str] = Counter()
        for s in own:
            unknown.update(k for k, v in s.checks.items() if v in ("UNKNOWN", "STALE"))
            refused.update(k for k, v in s.checks.items() if v == "REJECTED")
        hours = needs["window"] / 3_600
        rows.append(
            {
                "strategy": strategy, **needs, "validity": rules.VALID_SECONDS[strategy],
                "signals": len(own), "markets": len({s.mint for s in own}),
                "complete": sum(1 for s in own if s.answered),
                "refused": sum(1 for s in own if s.refused),
                "unknown_share": {k: share(v, len(own)) for k, v in unknown.most_common(6)},
                "refused_by": dict(refused.most_common(6)),
                "bottleneck": unknown.most_common(1)[0][0] if unknown else None,
                # One market watched through its whole window, at today's price of an hour.
                "credits_of_one_window": None if credits_per_market_hour is None
                else round(hours * credits_per_market_hour, 1),
                "state": "REPLAYED" if own else "NOT_DETERMINABLE",
            }
        )  # fmt: skip
    return {
        "days": round(days, 2), "rows": rows,
        "dollar_reference": dollars.get("state"),
        "note": "Zählt die nachgespielten Signale. Die Anteile sind je Prüfung, ein Signal "
        "kann mehrere offene haben.",
    }  # fmt: skip


def pools(bytes_per_hour: float | None, measured: int, day_credits: int) -> dict[str, Any]:
    """Account subscriptions of 5 to 50 established pools, priced at the measured flow of
    the few that were followed. A pool's account shows its price, never who traded."""
    if not bytes_per_hour:
        return {"state": "NOT_COMPUTABLE", "reason": "NO_MEASURED_POOL_OBSERVATION"}
    room = day_credits * SHARE

    def row(count: int, factor: float = 1.0) -> dict[str, Any]:
        flow = bytes_per_hour * factor * count  # bytes an hour, all together
        connection = dc.SESSION_BYTES / flow  # hours until its bytes are used up
        whole = 24 / connection * dc.SESSION_RESERVED
        connections = int(room // dc.SESSION_RESERVED)
        hours = min(24.0, connections * connection)
        return {
            "pools": count,
            "credits_for_24_hours": round(whole),
            "fits": whole <= room,
            "hours_each_in_the_budget": round(hours, 1),
            "market_hours": round(hours * count, 1),
            "credits": min(round(whole), connections * dc.SESSION_RESERVED),
        }

    most = int(room / (24 / (dc.SESSION_BYTES / bytes_per_hour) * dc.SESSION_RESERVED))
    return {
        "state": "ESTIMATED", "measured_pools": measured, "budget_credits": round(room),
        "bytes_per_pool_hour": round(bytes_per_hour),
        "rows": [row(n) for n in POOLS],
        "dynamic": {"pools_for_24_hours": most, **({"row": row(most)} if most else {})},
        "sensitivity": {str(f): [row(n, f) for n in POOLS] for f in (0.5, 2.0)},
        "wallets_visible": False,
        "note": "Ohne Trades mit Wallets bleiben Gruppen, Käuferzahl und Stundenaktivität "
        "offen: D und E werden dadurch nicht auswertbar.",
    }  # fmt: skip


__all__ = ["NEEDS", "POOLS", "pools", "strategies"]
