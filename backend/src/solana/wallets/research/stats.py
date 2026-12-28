"""Figures of a set of hypothetical positions. Every figure names its sample.

A position is one priced case. Uncertainty is a cluster bootstrap over tokens:
positions of one token share its market, so a token is one independent unit.
Nothing is reported as zero because it is missing: an empty set has no net
result, no hit rate and no interval.
"""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Any, Final

from src.solana.wallets.research import rules

INTERVAL: Final = 0.90
MIN_TOKENS: Final = 5  # fewer clusters give no usable interval
ROBUST_TOKENS: Final = 25
ROBUST_POSITIONS: Final = 60


@dataclass(frozen=True)
class Position:
    key: str
    mint: str
    case: str
    lead: str | None
    entry_at: datetime
    exit_at: datetime
    size: int
    gross: int
    trading: int
    impact: int
    slippage: int
    network: int
    priority: int
    net: int
    impact_flag: bool = False


def drawdown(values: Sequence[int]) -> int:
    level = peak = worst = 0
    for value in values:
        level += value
        peak = max(peak, level)
        worst = max(worst, peak - level)
    return worst


def losing_streak(values: Sequence[int]) -> int:
    longest = run = 0
    for value in values:
        run = run + 1 if value < 0 else 0
        longest = max(longest, run)
    return longest


def peak_capital(positions: Sequence[Position]) -> int:
    """The most stake bound at once by overlapping positions."""
    events = [(p.entry_at, p.size) for p in positions] + [(p.exit_at, -p.size) for p in positions]
    level = most = 0
    for _, change in sorted(events, key=lambda e: (e[0], e[1])):
        level += change
        most = max(most, level)
    return most


def _seed(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


def _units(positions: Iterable[Position]) -> dict[str, tuple[int, int]]:
    found: dict[str, list[int]] = defaultdict(list)
    for p in positions:
        found[p.mint].append(p.net)
    return {mint: (sum(v), len(v)) for mint, v in found.items()}


def interval(positions: Sequence[Position], seed: str) -> dict[str, Any]:
    """90 % interval of the mean result per position, and P(mean <= 0)."""
    units = list(_units(positions).values())
    if len(units) < MIN_TOKENS:
        return {
            "status": "NOT_COMPUTABLE",
            "reason": "TOO_FEW_TOKENS",
            "tokens": len(units),
        }
    rng = random.Random(_seed(seed))
    n = len(units)
    means = []
    for _ in range(rules.BOOTSTRAP_SAMPLES):
        picks = rng.choices(units, k=n)
        means.append(sum(p[0] for p in picks) / sum(p[1] for p in picks))
    return {**_bounds(means), "status": "COMPUTED", "tokens": n}


def _bounds(means: list[float]) -> dict[str, Any]:
    means.sort()
    count = len(means)
    tail = (1 - INTERVAL) / 2
    not_positive = sum(1 for m in means if m <= 0)
    return {
        "low": int(means[int(tail * count)]),
        "high": int(means[min(count - 1, int((1 - tail) * count))]),
        "p_not_positive": round((not_positive + 1) / (count + 1), 5),
    }


def difference(a: Sequence[Position], b: Sequence[Position], seed: str) -> dict[str, Any]:
    """Interval of mean(a) - mean(b), tokens drawn jointly (shared markets stay paired)."""
    left, right = _units(a), _units(b)
    if len(left) < MIN_TOKENS or len(right) < MIN_TOKENS:
        return {
            "status": "NOT_COMPUTABLE",
            "reason": "TOO_FEW_TOKENS_ON_ONE_SIDE",
        }
    tokens = sorted(set(left) | set(right))
    rng = random.Random(_seed(seed))
    means = []
    for _ in range(rules.BOOTSTRAP_SAMPLES):
        picks = rng.choices(tokens, k=len(tokens))
        la = [left[t] for t in picks if t in left]
        rb = [right[t] for t in picks if t in right]
        if not la or not rb:
            continue
        means.append(
            sum(x[0] for x in la) / sum(x[1] for x in la)
            - sum(x[0] for x in rb) / sum(x[1] for x in rb)
        )
    if len(means) < rules.BOOTSTRAP_SAMPLES // 2:
        return {"status": "NOT_COMPUTABLE", "reason": "NO_OVERLAP"}
    observed = sum(p.net for p in a) / len(a) - sum(p.net for p in b) / len(b)
    return {**_bounds(means), "status": "COMPUTED", "observed": int(observed)}


def robustness(positions: Sequence[Position], bounds: Mapping[str, Any]) -> str:
    """How far the sample carries, whatever its sign."""
    tokens = len({p.mint for p in positions})
    days = len({p.entry_at.date() for p in positions})
    if not positions or bounds.get("status") != "COMPUTED":
        return "NOT_ASSESSABLE"
    if tokens < ROBUST_TOKENS or len(positions) < ROBUST_POSITIONS or days < 5:
        return "WEAK"
    return "MODERATE" if days < 20 else "STRONG"


def figures(positions: Sequence[Position], *, seed: str) -> dict[str, Any]:
    ordered = sorted(positions, key=lambda p: (p.exit_at, p.key))
    n = len(ordered)
    if n == 0:
        return {"positions": 0, "status": "NO_EVALUATED_POSITION"}
    nets = [p.net for p in ordered]
    total = sum(nets)
    stake = sum(p.size for p in ordered)
    wins = [v for v in nets if v > 0]
    losses = -sum(v for v in nets if v < 0)
    best = sorted(nets, reverse=True)
    bounds = interval(ordered, seed)
    holds = [(p.exit_at - p.entry_at).total_seconds() for p in ordered]
    per_token = _units(ordered)
    share = None
    positive_tokens = [v for v, _ in per_token.values() if v > 0]
    if positive_tokens:
        share = round(max(positive_tokens) / sum(positive_tokens), 4)
    out: dict[str, Any] = {
        "positions": n,
        "status": "EVALUATED",
        "tokens": len(per_token),
        "days": len({p.entry_at.date() for p in ordered}),
        "net": total,
        "mean": round(total / n),
        "median": round(median(nets)),
        "hit_rate": round(len(wins) / n, 4),
        "roi": round(total / stake, 6),
        "profit_factor": round(sum(wins) / losses, 4) if losses else None,
        "max_drawdown": drawdown(nets),
        "losing_streak": losing_streak(nets),
        "hold_mean": round(sum(holds) / n, 1),
        "turnover": stake,
        "peak_capital": peak_capital(ordered),
        "without_top1": total - max(best[0], 0) if n > 1 else None,
        "without_top3": total - sum(max(v, 0) for v in best[:3]) if n > 3 else None,
        "best_token_share": share,
        "interval": bounds,
        "robustness": robustness(ordered, bounds),
        "impact_flagged": sum(1 for p in ordered if p.impact_flag),
    }
    for part in ("gross", "trading", "impact", "slippage", "network", "priority"):
        out[part] = sum(getattr(p, part) for p in ordered)
    return out


def curve(positions: Sequence[Position], limit: int = 400) -> list[dict[str, Any]]:
    """Cumulated net result, its drawdown and return, at each exit."""
    points: list[dict[str, Any]] = []
    level = peak = stake = 0
    for p in sorted(positions, key=lambda p: (p.exit_at, p.key)):
        level += p.net
        stake += p.size
        peak = max(peak, level)
        points.append(
            {
                "at": p.exit_at.isoformat(),
                "net": level,
                "drawdown": level - peak,
                "return": round(level / stake, 6),
                "n": len(points) + 1,
            }
        )
    if len(points) <= limit:
        return points
    step = len(points) / limit
    kept = {int(i * step) for i in range(limit)} | {len(points) - 1}
    return [p for i, p in enumerate(points) if i in kept]


def benjamini_hochberg(p_values: Mapping[str, float], q: float) -> set[str]:
    ordered = sorted(p_values.items(), key=lambda item: item[1])
    passed = 0
    for rank, (_, p) in enumerate(ordered, 1):
        if p <= q * rank / len(ordered):
            passed = rank
    return {name for name, _ in ordered[:passed]}


__all__ = [
    "Position",
    "benjamini_hochberg",
    "curve",
    "difference",
    "drawdown",
    "figures",
    "interval",
    "losing_streak",
    "peak_capital",
]
