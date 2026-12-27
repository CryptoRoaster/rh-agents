"""Economic figures of one wallet from its FIFO positions (`performance.wallet_books`).

Only positions that closed by a sale of observed cost basis carry a result
(status CLOSED). Open positions are never valued; positions opened by tokens
received by transfer have an unknown basis and no result. Every figure is in
lamports (exact integers) and states its denominator:

- ROI = realized net result / cost basis of the closed positions' sold tokens.
- Hit rate = winning closed positions / closed positions.
- Profit factor = sum of winning results / |sum of losing results| (None
  without a loss: not computable, never infinite).
- Expectancy = realized net result / closed positions.
- Drawdown: on the cumulative realized result, closed positions in close
  order; absolute and relative to the cost basis of the closed positions.

Luck versus repetition: the shares of the largest and the three largest
results, the result without them, profitable distinct mints, independent
close days, the two halves of the close sequence. Uncertainty: a cluster
bootstrap over mints (positions of one mint are dependent, so a mint is one
resampling unit), deterministic per wallet and rules version.

Windows (24 h, 7 d, 30 d, 90 d, all) count positions closed in the window and
say how much of the window the wallet's recorded trades cover.
"""

from __future__ import annotations

import hashlib
import random
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Any, Final

from src.solana.wallets.performance import MintBook, Position

RULES_VERSION: Final = "wi-metrics-v2"  # v2: PARTIAL_BASIS is no round trip
WINDOWS: Final = (
    ("24h", timedelta(hours=24)),
    ("7d", timedelta(days=7)),
    ("30d", timedelta(days=30)),
    ("90d", timedelta(days=90)),
)
BOOTSTRAP_SAMPLES: Final = 2000
BOOTSTRAP_MIN_MINTS: Final = 3
INTERVAL: Final = (0.05, 0.95)  # a two-sided 90 % interval
QUIET_HOURS_DEAD: Final = 24  # no recorded trade of the mint for this long: maybe untradeable
LAMPORTS: Final = Decimal(1_000_000_000)


def sol(lamports: int | None) -> str | None:
    if lamports is None:
        return None
    return str((Decimal(lamports) / LAMPORTS).quantize(Decimal("0.000000001")))


def ratio(numerator: int | float | Decimal, denominator: int | float | Decimal) -> str | None:
    if not denominator:
        return None
    return str((Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.0001")))


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def positions_of(books: Iterable[MintBook]) -> list[Position]:
    return [position for book in books for position in book.positions]


def closed_of(positions: Iterable[Position]) -> list[Position]:
    found = [p for p in positions if p.status == "CLOSED" and p.pnl is not None]
    return sorted(found, key=lambda p: (_utc(p.closed_at or datetime.min), p.mint))


def _streaks(results: Sequence[int]) -> tuple[int, int]:
    best_win = best_loss = win = loss = 0
    for value in results:
        if value > 0:
            win, loss = win + 1, 0
        else:
            win, loss = 0, loss + 1
        best_win, best_loss = max(best_win, win), max(best_loss, loss)
    return best_win, best_loss


def drawdown(results: Sequence[int]) -> tuple[int, list[int]]:
    """Largest fall of the cumulative realized result from its running peak
    (the peak starts at 0), and the cumulative curve."""
    peak = level = worst = 0
    curve: list[int] = []
    for value in results:
        level += value
        curve.append(level)
        peak = max(peak, level)
        worst = max(worst, peak - level)
    return worst, curve


def _seed(address: str) -> int:
    digest = hashlib.sha256(f"{RULES_VERSION}|{address}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def bootstrap(address: str, closed: Sequence[Position]) -> dict[str, Any]:
    """Cluster bootstrap over mints of the realized net result and of the mean
    result per position. p_one_sided: the share of resampled totals <= 0."""
    by_mint: dict[str, list[int]] = defaultdict(list)
    for position in closed:
        by_mint[position.mint].append(int(position.pnl or 0))
    units = list(by_mint.values())
    if len(units) < BOOTSTRAP_MIN_MINTS:
        return {
            "method": "cluster bootstrap over mints",
            "status": "NOT_COMPUTABLE",
            "reason": f"fewer than {BOOTSTRAP_MIN_MINTS} mints with closed positions",
            "mints": len(units),
        }
    sums = [sum(unit) for unit in units]
    counts = [len(unit) for unit in units]
    rng = random.Random(_seed(address))
    n = len(units)
    totals: list[int] = []
    means: list[float] = []
    for _ in range(BOOTSTRAP_SAMPLES):
        picks = [rng.randrange(n) for _ in range(n)]
        total = sum(sums[i] for i in picks)
        positions = sum(counts[i] for i in picks)
        totals.append(total)
        means.append(total / positions)
    totals.sort()
    means.sort()
    lo = int(INTERVAL[0] * BOOTSTRAP_SAMPLES)
    hi = int(INTERVAL[1] * BOOTSTRAP_SAMPLES) - 1
    not_positive = sum(1 for value in totals if value <= 0)
    return {
        "method": "cluster bootstrap over mints",
        "status": "COMPUTED",
        "samples": BOOTSTRAP_SAMPLES,
        "interval": "90%",
        "mints": n,
        "net_low_lamports": totals[lo],
        "net_high_lamports": totals[hi],
        "net_low_sol": sol(totals[lo]),
        "net_high_sol": sol(totals[hi]),
        "mean_low_lamports": int(means[lo]),
        "mean_high_lamports": int(means[hi]),
        "p_one_sided": round((not_positive + 1) / (BOOTSTRAP_SAMPLES + 1), 6),
    }


def _window(
    closed: Sequence[Position], start: datetime, first_trade: datetime | None, now: datetime
) -> dict[str, Any]:
    inside = [p for p in closed if p.closed_at is not None and _utc(p.closed_at) >= start]
    results = [int(p.pnl or 0) for p in inside]
    cost = sum(p.cost for p in inside)
    span = (now - start).total_seconds()
    if first_trade is None:
        covered, coverage = 0.0, "NO_RECORDED_TRADE"
    else:
        covered = max(0.0, min(span, (now - max(start, first_trade)).total_seconds()))
        coverage = "FULL" if first_trade <= start else "PARTIAL"
    return {
        "closed_positions": len(inside),
        "net_lamports": sum(results) if inside else None,
        "net_sol": sol(sum(results)) if inside else None,
        "roi": ratio(sum(results), cost) if inside else None,
        "hit_rate": ratio(sum(1 for r in results if r > 0), len(results)) if inside else None,
        "coverage": coverage,
        "covered_share": round(covered / span, 4) if span else None,
        "missing_before": (
            first_trade.isoformat() if first_trade is not None and coverage == "PARTIAL" else None
        ),
    }


def phase_of(position: Position) -> str:
    """The market phase at entry, by the SOL in the curve after the first buy
    (descriptive buckets, `PHASES`)."""
    first = next((e for e in position.events if e.side == "BUY"), None)
    if first is None:
        return "UNKNOWN"
    if first.curve_kind == "PUMP_AMM":
        return "AMM"
    if first.reserves is None:
        return "UNKNOWN"
    real_sol = first.reserves[2] / 1e9
    for name, upper in PHASES:
        if real_sol < upper:
            return name
    return "LATE_CURVE"


PHASES: Final = (("EARLY_CURVE", 5.0), ("MID_CURVE", 30.0), ("LATE_CURVE", float("inf")))
PHASE_RULE: Final = (
    "SOL in the bonding curve after the first buy: EARLY_CURVE < 5, MID_CURVE < 30, "
    "LATE_CURVE >= 30 (a curve completes near 85); AMM: entry on the PumpSwap pool"
)


def _liquidity(position: Position, side: str, last: bool) -> float | None:
    events = [e for e in position.events if e.side == side and e.reserves is not None]
    if not events:
        return None
    event = events[-1] if last else events[0]
    assert event.reserves is not None
    return round(event.reserves[2] / 1e9, 3)


def wallet_metrics(
    address: str,
    books: Sequence[MintBook],
    *,
    now: datetime,
    first_trade: datetime | None,
    last_trade: datetime | None,
    trade_days: int,
    mint_last_trade: Mapping[str, datetime] | None = None,
) -> dict[str, Any]:
    positions = positions_of(books)
    closed = closed_of(positions)
    results = [int(p.pnl or 0) for p in closed]
    wins = [r for r in results if r > 0]
    losses = [r for r in results if r <= 0]
    net = sum(results)
    cost = sum(p.cost for p in closed)
    gains = sum(wins)
    loss_sum = sum(losses)
    worst, curve = drawdown(results)
    best_win, best_loss = _streaks(results)
    holds = [h for p in closed if (h := p.hold_seconds) is not None]
    sells = [e.pnl for p in positions for e in p.events if e.side == "SELL" and e.pnl is not None]
    status = Counter(p.status for p in positions)
    open_positions = [p for p in positions if p.status in ("OPEN",)]
    open_cost = sum(p.open_cost for p in open_positions)
    first_trade = _utc(first_trade) if first_trade else None
    last_trade = _utc(last_trade) if last_trade else None

    # luck versus repetition
    ordered = sorted(results, reverse=True)
    top1 = ordered[0] if ordered and ordered[0] > 0 else 0
    top3 = sum(r for r in ordered[:3] if r > 0)
    by_mint: dict[str, int] = defaultdict(int)
    for p in closed:
        by_mint[p.mint] += int(p.pnl or 0)
    close_days: dict[str, int] = defaultdict(int)
    weeks: dict[str, int] = defaultdict(int)
    for p in closed:
        assert p.closed_at is not None
        at = _utc(p.closed_at)
        close_days[at.date().isoformat()] += int(p.pnl or 0)
        iso = at.isocalendar()
        weeks[f"{iso.year}-W{iso.week:02d}"] += int(p.pnl or 0)
    half = len(results) // 2
    halves = (sum(results[:half]), sum(results[half:])) if len(results) >= 4 else None
    phases: dict[str, list[int]] = defaultdict(list)
    for p in closed:
        phases[phase_of(p)].append(int(p.pnl or 0))
    best_phase_share = None
    if net > 0 and phases:
        best = max(sum(v) for v in phases.values())
        best_phase_share = ratio(best, net)

    # positions possibly no longer tradeable: still held, no recorded trade of the mint lately
    quiet: list[str] = []
    if mint_last_trade:
        limit = now - timedelta(hours=QUIET_HOURS_DEAD)
        for p in open_positions:
            seen = mint_last_trade.get(p.mint)
            if seen is not None and _utc(seen) < limit:
                quiet.append(p.mint)
    unknown_proceeds = sum(b.proceeds_unknown_basis for b in books)
    matched_any = any(b.matched_tokens for b in books)
    realized_all = sum(b.realized for b in books)
    cost_all = sum(b.cost_matched for b in books)

    windows = {name: _window(closed, now - span, first_trade, now) for name, span in WINDOWS}
    windows["all"] = _window(closed, first_trade or now, first_trade, now)
    observed_days = (
        round((last_trade - first_trade).total_seconds() / 86400, 2)
        if first_trade and last_trade
        else 0.0
    )
    trades = sum(b.trades for b in books)
    return {
        "rules_version": RULES_VERSION,
        "kind": "MEASURED",
        "scope": (
            "recorded trades of this wallet in the mints the discovery watched; not the "
            "wallet's whole portfolio"
        ),
        "counts": {
            "trades": trades,
            "buys": sum(b.buys for b in books),
            "sells": sum(b.sells for b in books),
            "mints": len(books),
            "positions": len(positions),
            "closed": len(closed),
            "open": status.get("OPEN", 0),
            "unknown_basis": status.get("UNKNOWN_BASIS", 0),
            "transferred_out": status.get("TRANSFERRED_OUT", 0),
            "closed_mints": len(by_mint),
        },
        "capital": {
            "invested_lamports": cost + open_cost,
            "invested_sol": sol(cost + open_cost),
            "closed_cost_basis_lamports": cost,
            "open_cost_basis_lamports": open_cost,
            "basis": "observed cost of closed positions' sold tokens plus open lots",
        },
        "realized": {
            "gains_lamports": gains,
            "losses_lamports": loss_sum,
            # every sale matched to observed buys, also partial sales of positions still
            # open (= the FIFO's `realized_observed` of the trader table)
            "net_lamports": realized_all if matched_any else None,
            "net_sol": sol(realized_all) if matched_any else None,
            "roi": ratio(realized_all, cost_all) if matched_any else None,
            "roi_basis": "realized net / cost basis of every sold token matched to observed buys",
            # completed round trips only: the base of every position figure below
            "closed_net_lamports": net if closed else None,
            "closed_net_sol": sol(net) if closed else None,
            "closed_roi": ratio(net, cost) if closed else None,
            "closed_roi_basis": "closed positions' net / their sold tokens' cost basis",
            "partial_sales_of_open_positions_lamports": (
                realized_all - net if matched_any else None
            ),
            "hit_rate": ratio(len(wins), len(results)) if results else None,
            "average_win_lamports": gains // len(wins) if wins else None,
            "average_loss_lamports": loss_sum // len(losses) if losses else None,
            "median_position_lamports": int(median(results)) if results else None,
            "median_sell_lamports": int(median(sells)) if sells else None,
            "profit_factor": ratio(gains, -loss_sum) if loss_sum < 0 else None,
            "profit_factor_note": None if loss_sum < 0 else "NO_LOSS: not computable",
            "expectancy_lamports": net // len(results) if results else None,
        },
        "unrealized": {
            "status": "NOT_VALUED",
            "reason": "no executable price for held tokens is proven; open lots stay at cost",
            "open_positions": len(open_positions),
            "open_cost_basis_lamports": open_cost,
        },
        "risk": {
            "max_drawdown_lamports": worst,
            "max_drawdown_sol": sol(worst),
            "max_drawdown_of_cost": ratio(worst, cost) if cost else None,
            "longest_win_streak": best_win,
            "longest_loss_streak": best_loss,
            "equity_curve_lamports": curve[-200:],
        },
        "holding": {
            "median_seconds": median(holds) if holds else None,
            "p25_seconds": sorted(holds)[len(holds) // 4] if holds else None,
            "p75_seconds": sorted(holds)[(3 * len(holds)) // 4] if holds else None,
        },
        "activity": {
            "first_trade_at": first_trade.isoformat() if first_trade else None,
            "last_trade_at": last_trade.isoformat() if last_trade else None,
            "observed_days": observed_days,
            "trade_days": trade_days,
            "trades_per_trade_day": round(trades / trade_days, 2) if trade_days else None,
        },
        "periods": {
            "daily_lamports": dict(sorted(close_days.items())),
            "weekly_lamports": dict(sorted(weeks.items())),
        },
        "phases": {
            "rule": PHASE_RULE,
            "by_phase": {
                name: {
                    "closed": len(values),
                    "net_lamports": sum(values),
                    "hit_rate": ratio(sum(1 for v in values if v > 0), len(values)),
                }
                for name, values in sorted(phases.items())
            },
            "best_phase_share_of_net": best_phase_share,
        },
        "liquidity": {
            "entry_median_sol_in_curve": _median(
                [x for p in closed if (x := _liquidity(p, "BUY", last=False)) is not None]
            ),
            "exit_median_sol_in_curve": _median(
                [x for p in closed if (x := _liquidity(p, "SELL", last=True)) is not None]
            ),
            "basis": "real SOL reserve of the curve after the first buy / last sell",
        },
        "windows": windows,
        "concentration": {
            "top1_share_of_net": ratio(top1, net) if net > 0 else None,
            "top3_share_of_net": ratio(top3, net) if net > 0 else None,
            "net_without_top1_lamports": net - top1 if closed else None,
            "net_without_top3_lamports": net - top3 if closed else None,
            "profitable_mints": sum(1 for v in by_mint.values() if v > 0),
            "losing_mints": sum(1 for v in by_mint.values() if v <= 0),
            "largest_mint_share_of_net": (
                ratio(max(by_mint.values()), net) if net > 0 and by_mint else None
            ),
            "close_days": len(close_days),
            "positive_close_days": sum(1 for v in close_days.values() if v > 0),
            "halves_lamports": list(halves) if halves else None,
        },
        "missing_data": {
            "proceeds_unknown_basis_lamports": unknown_proceeds,
            "possibly_untradeable_open_positions": len(quiet),
            "possibly_untradeable_rule": (
                f"still held and no recorded trade of the mint for {QUIET_HOURS_DEAD} h "
                "(a hint, not a valuation)"
            ),
            "net_range_lamports": {
                "if_open_lots_worthless": (net - open_cost) if closed else None,
                "realized_observed": net if closed else None,
                "if_unknown_basis_sales_were_free": (net + unknown_proceeds) if closed else None,
                "kind": "SCENARIOS, not measurements",
            },
        },
        "uncertainty": bootstrap(address, closed),
        "positions": [
            _position_row(p)
            for p in sorted(
                positions, key=lambda p: _utc(p.opened_at or p.closed_at or now), reverse=True
            )[:300]
        ],
    }


def _median(values: list[float]) -> float | None:
    return round(median(values), 3) if values else None


def _position_row(p: Position) -> dict[str, Any]:
    first_buy = next((e for e in p.events if e.side == "BUY"), None)
    return {
        "mint": p.mint,
        "status": p.status,
        "opened_at": _utc(p.opened_at).isoformat() if p.opened_at else None,
        "closed_at": _utc(p.closed_at).isoformat() if p.closed_at else None,
        "buys": p.buys,
        "sells": p.sells,
        "cost_lamports": p.cost,
        "proceeds_lamports": p.proceeds,
        "pnl_lamports": p.pnl,
        "roi": ratio(p.pnl, p.cost) if p.pnl is not None and p.cost else None,
        "open_cost_lamports": p.open_cost,
        "hold_seconds": p.hold_seconds,
        "phase": phase_of(p),
        "entry_sol_in_curve": (
            round(first_buy.reserves[2] / 1e9, 3)
            if first_buy is not None and first_buy.reserves is not None
            else None
        ),
    }


__all__ = [
    "BOOTSTRAP_SAMPLES",
    "PHASE_RULE",
    "RULES_VERSION",
    "bootstrap",
    "closed_of",
    "drawdown",
    "phase_of",
    "positions_of",
    "ratio",
    "sol",
    "wallet_metrics",
]
