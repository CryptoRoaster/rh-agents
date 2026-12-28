"""A purely analytical, historical delay simulation: could we have followed this wallet?

No order, no signature, no TradeIntent: this module only prices recorded
moments. For each closed bonding-curve position of the wallet and each delay
d, a hypothetical follower buys a fixed SOL amount at (the wallet's first buy +
d) and sells, at each of the wallet's sales + d, the same share of its tokens
the wallet sold then (the last sale sells the rest). d is the whole time from
the wallet's transaction to the follower's fill: detection, processing, the
required safety checks and landing. Delays shorter than `MIN_FEASIBLE_SECONDS`
are not modelled (no entry before the checks are done).

A fill is priced only on a PROVEN curve state (`market.MintMarket.state_at`):
the recorded trades must prove that nothing traded between the state's trade
and the moment. Where the state is not proven, the position counts as
UNKNOWN for that delay with the reason; no interpolated or later price is
used. Curve math: constant product on the virtual reserves, the fee tier of
the newest fee-paying trade, the real token reserve as the cap. The follower's
own fill is not fed back into the later states (second order for sizes far
below the curve's SOL; a fill above `IMPACT_SHARE` of the curve's SOL is
flagged).

Costs: per transaction a network fee estimated from the recorded fees of the
fetched transactions (ESTIMATED, `network_fee_lamports`); no tips. Execution
failures: the recorded failed share of the fetched transactions is reported
and applied as a sensitivity only (`failure_adjusted_*`).

A wallet's result for a delay is EVALUATED when at least `MIN_POSITIONS`
positions and at least half of its closed curve positions could be priced;
otherwise REPRODUCIBILITY_UNKNOWN.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from src.solana.wallets.analytics.market import (
    AMM_KIND,
    TIME_RULE,
    MintMarket,
    buy_fill,
    sell_fill,
)
from src.solana.wallets.analytics.metrics import closed_of, ratio, sol
from src.solana.wallets.performance import Position

RULES_VERSION: Final = "wi-replication-v1"
DELAYS: Final = (5, 15, 30, 60, 120)
SIZES_LAMPORTS: Final = (10_000_000, 50_000_000, 100_000_000, 250_000_000, 500_000_000)
DETECTION_SECONDS: Final = 1.0  # logsSubscribe receipt, measured (market stream probe 01)
CHECK_SECONDS: Final = 2.0  # safety checks before an entry (ESTIMATED)
LANDING_SECONDS: Final = 1.0  # sending and landing (ESTIMATED)
MIN_FEASIBLE_SECONDS: Final = DETECTION_SECONDS + CHECK_SECONDS + LANDING_SECONDS
MIN_POSITIONS: Final = 5
MIN_PRICED_SHARE: Final = 0.5
IMPACT_SHARE: Final = 0.01
DEFAULT_NETWORK_FEE: Final = 205_036  # median recorded fee (2026-12-27 snapshot), ESTIMATED
UNKNOWN: Final = "REPRODUCIBILITY_UNKNOWN"


@dataclass(frozen=True)
class Assumptions:
    network_fee_lamports: int = DEFAULT_NETWORK_FEE
    network_fee_basis: str = "median network fee of the fetched transactions (ESTIMATED)"
    failure_rate: float = 0.0
    failure_basis: str = "share of failed fetched transactions (ESTIMATED)"

    def as_dict(self) -> dict[str, Any]:
        return {
            "network_fee_lamports": self.network_fee_lamports,
            "network_fee_basis": self.network_fee_basis,
            "failure_rate": self.failure_rate,
            "failure_basis": self.failure_basis,
            "detection_seconds": DETECTION_SECONDS,
            "check_seconds": CHECK_SECONDS,
            "landing_seconds": LANDING_SECONDS,
            "min_feasible_seconds": MIN_FEASIBLE_SECONDS,
            "own_impact": (
                "the follower's fill is not fed back into later states; fills above "
                f"{IMPACT_SHARE:.0%} of the curve's SOL are flagged"
            ),
            "time_rule": TIME_RULE,
            "tips": "none modelled",
        }


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _follow(
    position: Position, market: MintMarket, delay: int, size: int, assumptions: Assumptions
) -> tuple[int | None, str, bool]:
    """The follower's net result (lamports) for one position, or None with why."""
    if any(e.curve_kind == AMM_KIND for e in position.events):
        return None, "AMM_LEG_NOT_PRICED", False
    buys = [e for e in position.events if e.side == "BUY"]
    sells = [e for e in position.events if e.side == "SELL"]
    if not buys or not sells:
        return None, "NO_ENTRY_OR_EXIT", False
    entry_at = _utc(buys[0].at) + timedelta(seconds=delay)
    state, why = market.state_at(entry_at)
    if state is None:
        return None, f"ENTRY_{why}", False
    filled = buy_fill(state, size)
    if filled is None:
        return None, "ENTRY_CURVE_LIMIT", False
    tokens, net_in = filled
    impact = net_in > IMPACT_SHARE * max(state.rq, 1)
    held = tokens
    proceeds = 0
    wallet_held = 0
    events = sorted(position.events, key=lambda e: (_utc(e.at), e.slot, e.event_index))
    for event in events:
        if event.side == "BUY":
            wallet_held += event.tokens
            continue
        share_num, share_den = event.tokens, max(wallet_held, event.tokens)
        wallet_held = max(wallet_held - event.tokens, 0)
        is_last = event is sells[-1]
        part = held if is_last else held * share_num // share_den
        if part <= 0:
            continue
        exit_at = _utc(event.at) + timedelta(seconds=delay)
        exit_state, exit_why = market.state_at(exit_at)
        if exit_state is None:
            return None, f"EXIT_{exit_why}", impact
        got = sell_fill(exit_state, part)
        if got is None:
            return None, "EXIT_CURVE_LIMIT", impact
        proceeds += got - assumptions.network_fee_lamports
        held -= part
    result = proceeds - size - assumptions.network_fee_lamports
    return result, "PRICED", impact


def replication(
    positions: Sequence[Position],
    markets: Mapping[str, MintMarket],
    assumptions: Assumptions,
) -> dict[str, Any]:
    closed = [
        p for p in closed_of(positions) if not any(e.curve_kind == AMM_KIND for e in p.events)
    ]
    amm_closed = len(closed_of(positions)) - len(closed)
    by_delay: dict[str, Any] = {}
    for delay in DELAYS:
        feasible = delay >= MIN_FEASIBLE_SECONDS
        reasons: Counter[str] = Counter()
        sizes: dict[str, Any] = {}
        priced_positions: set[int] = set()
        flagged = 0
        for size in SIZES_LAMPORTS:
            results: list[int] = []
            wallet_same: list[int] = []
            for index, position in enumerate(closed):
                market = markets.get(position.mint)
                if market is None:
                    reasons["NO_MARKET_RECORD"] += 1 if size == SIZES_LAMPORTS[0] else 0
                    continue
                value, why, impact = _follow(position, market, delay, size, assumptions)
                if value is None:
                    if size == SIZES_LAMPORTS[0]:
                        reasons[why] += 1
                    continue
                if impact:
                    flagged += 1
                priced_positions.add(index)
                results.append(value)
                wallet_same.append(int(position.pnl or 0))
            n = len(results)
            net = sum(results)
            fee = assumptions.network_fee_lamports
            failure = assumptions.failure_rate
            sizes[sol(size) or str(size)] = {
                "priced_positions": n,
                "net_lamports": net if n else None,
                "net_sol": sol(net) if n else None,
                "roi": ratio(net, size * n) if n else None,
                "hit_rate": ratio(sum(1 for r in results if r > 0), n) if n else None,
                "wallet_net_same_positions_lamports": sum(wallet_same) if n else None,
                "failure_adjusted_net_lamports": (
                    int(net * (1 - failure) - n * failure * fee) if n else None
                ),
            }
        priced = len(priced_positions)
        evaluated = (
            feasible
            and priced >= MIN_POSITIONS
            and closed
            and priced / len(closed) >= MIN_PRICED_SHARE
        )
        by_delay[str(delay)] = {
            "delay_seconds": delay,
            "feasible": feasible,
            "status": "EVALUATED" if evaluated else UNKNOWN,
            "closed_curve_positions": len(closed),
            "priced_positions": priced,
            "unpriced_reasons": dict(reasons.most_common()),
            "impact_flagged_fills": flagged,
            "by_size": sizes,
        }
    return {
        "rules_version": RULES_VERSION,
        "kind": "RECONSTRUCTED (proven curve states) with ESTIMATED costs; HYPOTHETICAL",
        "rule": (
            "enter at the wallet's first buy + d, sell the wallet's share at each of its sales "
            "+ d; priced only on proven curve states"
        ),
        "assumptions": assumptions.as_dict(),
        "amm_positions_not_priced": amm_closed,
        "min_positions": MIN_POSITIONS,
        "min_priced_share": MIN_PRICED_SHARE,
        "delays": by_delay,
    }


def headline(result: Mapping[str, Any], delay: int, size: int = 100_000_000) -> dict[str, Any]:
    """The follower's figure for one delay and size (status and net)."""
    item = result["delays"].get(str(delay)) or {}
    figure = (item.get("by_size") or {}).get(sol(size) or "", {})
    return {
        "status": item.get("status", UNKNOWN),
        "net_lamports": figure.get("net_lamports") if item.get("status") == "EVALUATED" else None,
        "priced": item.get("priced_positions", 0),
        "wallet_net_same_positions_lamports": figure.get("wallet_net_same_positions_lamports"),
    }


__all__ = [
    "Assumptions",
    "DELAYS",
    "MIN_FEASIBLE_SECONDS",
    "RULES_VERSION",
    "SIZES_LAMPORTS",
    "UNKNOWN",
    "headline",
    "replication",
]
