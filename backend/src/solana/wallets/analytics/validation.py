"""Ranking snapshots and their later, independent validation.

A snapshot freezes, at one moment, which wallets the ranking put on top and
which comparison wallets were drawn *before* any later result is known:

- TOP: up to `TOP_SIZE` wallets in the best watch states, ordered by the
  interval's lower bound (exploratory when no wallet is qualified yet);
- ACTIVE_CONTROL: wallets that traded in the 24 h before, not in TOP;
- RANDOM_CONTROL: wallets with at least one closed position, not in TOP;
- QUALITY_CONTROL: for each TOP wallet the not-yet-drawn wallet nearest in
  closed positions and data quality;
- PHASE_CONTROL: wallets whose most frequent entry phase is TOP's.

Random draws are deterministic: sha256(snapshot id, address) orders the pool.
A snapshot is written once and never changed.

Validation looks only at what happened *after* the snapshot: positions the
wallet opened after the snapshot and closed within the horizon (24 h, 7 d,
30 d), and only trades from market-wide stream recordings (`stream:` and
`journal:` sources). Trades the wallet enrichment fetched are left out: the
enrichment works through wallets by priority, so its data would favour the
wallets the ranking picked. A horizon is evaluated once it has passed (plus a
settling hour); until then it is VALIDATION_PENDING, and a horizon is never
shortened. Historical (in-sample) figures and this forward check are kept
apart.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Final

from src.solana.wallets.analytics.metrics import closed_of
from src.solana.wallets.performance import wallet_books

RULES_VERSION: Final = "wi-validation-v1"
TOP_SIZE: Final = 25
HORIZONS_HOURS: Final = (24, 7 * 24, 30 * 24)
SETTLE: Final = timedelta(hours=1)
MIN_GROUP_WALLETS: Final = 5
MARKET_SOURCES: Final = ("stream:", "journal:")
TOP_STATES: Final = ("VALIDATED", "VALIDATION_PENDING", "QUALIFIED", "WATCHLIST")
EXPLORATORY_STATES: Final = ("DEEP_ANALYSIS", "PRELIMINARY")


def draw_key(snapshot_id: str, address: str) -> str:
    return hashlib.sha256(f"{snapshot_id}|{address}".encode()).hexdigest()


def select_groups(
    snapshot_id: str, rows: Sequence[Mapping[Any, Any]], *, now: datetime
) -> tuple[dict[str, list[Mapping[Any, Any]]], bool]:
    """The snapshot's groups from the current analytics rows; True when TOP is
    exploratory (no wallet in a qualified or watch-list state)."""
    ranked = sorted(
        rows,
        key=lambda r: (
            -(r.get("ci_low") or -(10**18)),
            r["address"],
        ),
    )
    top = [r for r in ranked if r.get("watch_state") in TOP_STATES][:TOP_SIZE]
    exploratory = not top
    if exploratory:
        top = [r for r in ranked if r.get("watch_state") in EXPLORATORY_STATES][:TOP_SIZE]
    chosen = {r["address"] for r in top}
    size = max(len(top), MIN_GROUP_WALLETS)

    def draw(pool: Sequence[Mapping[Any, Any]], count: int) -> list[Mapping[Any, Any]]:
        candidates = [r for r in pool if r["address"] not in chosen]
        candidates.sort(key=lambda r: draw_key(snapshot_id, r["address"]))
        return candidates[:count]

    active = draw(
        [
            r
            for r in rows
            if r.get("last_trade_at") is not None
            and now - r["last_trade_at"] <= timedelta(hours=24)
        ],
        size,
    )
    random_pool = draw([r for r in rows if (r.get("positions_closed") or 0) >= 1], size)
    used = {r["address"] for r in (*active, *random_pool)} | chosen
    quality: list[Mapping[Any, Any]] = []
    for target in top:
        pool = [
            r
            for r in rows
            if r["address"] not in used and r.get("quality_level") == target.get("quality_level")
        ]
        if not pool:
            continue
        nearest = min(
            pool,
            key=lambda r: (
                abs((r.get("positions_closed") or 0) - (target.get("positions_closed") or 0)),
                draw_key(snapshot_id, r["address"]),
            ),
        )
        quality.append(nearest)
        used.add(nearest["address"])
    phases = [r.get("main_phase") for r in top if r.get("main_phase")]
    phase = max(set(phases), key=phases.count) if phases else None
    phase_pool = draw([r for r in rows if phase is not None and r.get("main_phase") == phase], size)
    return (
        {
            "TOP": top,
            "ACTIVE_CONTROL": active,
            "RANDOM_CONTROL": random_pool,
            "QUALITY_CONTROL": quality,
            "PHASE_CONTROL": phase_pool,
        },
        exploratory,
    )


def market_rows(rows: Sequence[Mapping[Any, Any]]) -> list[Mapping[Any, Any]]:
    return [r for r in rows if str(r.get("source_key") or "").startswith(MARKET_SOURCES)]


def forward_result(
    trade_rows: Sequence[Mapping[Any, Any]], *, start: datetime, end: datetime
) -> dict[str, Any]:
    """Positions opened after `start` and closed by `end`, market recordings only."""
    rows = [r for r in market_rows(trade_rows) if start < r["event_time"] <= end]
    books = wallet_books(sorted(rows, key=lambda r: (r["slot"], r["signature"], r["event_index"])))
    closed = [
        p
        for p in closed_of([p for b in books for p in b.positions])
        if p.opened_at is not None and p.opened_at > start
    ]
    results = [int(p.pnl or 0) for p in closed]
    return {
        "trades": len(rows),
        "closed": len(results),
        "net_lamports": sum(results) if results else None,
    }


def evaluate_group(members: Sequence[Mapping[Any, Any]]) -> dict[str, Any]:
    active = [m for m in members if m["closed"] > 0]
    nets = [int(m["net_lamports"]) for m in active]
    return {
        "wallets": len(members),
        "wallets_with_forward_positions": len(active),
        "net_lamports": sum(nets) if nets else None,
        "median_net_lamports": int(median(nets)) if nets else None,
        "positive_share": round(sum(1 for n in nets if n > 0) / len(nets), 4) if nets else None,
        "status": "EVALUATED" if len(active) >= MIN_GROUP_WALLETS else "INSUFFICIENT_FORWARD_DATA",
    }


def compare(groups: Mapping[str, Mapping[Any, Any]]) -> dict[str, Any]:
    top = groups.get("TOP") or {}
    out: dict[str, Any] = {}
    for name, figures in groups.items():
        if name == "TOP":
            continue
        if top.get("status") != "EVALUATED" or figures.get("status") != "EVALUATED":
            out[name] = {"status": "NOT_COMPARABLE"}
            continue
        out[name] = {
            "status": "COMPARED",
            "median_difference_lamports": int(top["median_net_lamports"])
            - int(figures["median_net_lamports"]),
            "positive_share_difference": round(
                float(top["positive_share"]) - float(figures["positive_share"]), 4
            ),
        }
    return out


def due(taken_at: datetime, horizon_hours: int, now: datetime) -> bool:
    return now >= taken_at + timedelta(hours=horizon_hours) + SETTLE


def group_members(rows: Sequence[Mapping[Any, Any]]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        found[str(row["group_name"])].append(str(row["address"]))
    return found


__all__ = [
    "HORIZONS_HOURS",
    "MARKET_SOURCES",
    "RULES_VERSION",
    "TOP_SIZE",
    "compare",
    "draw_key",
    "due",
    "evaluate_group",
    "forward_result",
    "group_members",
    "select_groups",
]
