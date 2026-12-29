"""The expected value of comparable cases, with everything that could flatter it.

One market at one time is one opportunity: of several signals of one strategy
for one token within one interval only the first counts. An unproven exit is
never left out silently: its share is stated, and the result is repeated with
each of them as a total loss. Nothing qualifies that is positive only without
them. Uncertainty comes from clusters (tokens, days, wallet groups), because
positions of one cluster share their fate.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from math import ceil
from statistics import pstdev
from typing import Any, Final

from src.solana.signals import execution, rules
from src.solana.wallets.research import rules as research
from src.solana.wallets.research import stats

PRIMARY: Final = rules.PRIMARY
CLUSTERS: Final = ("token", "day", "group")


@dataclass(frozen=True)
class Case:
    key: str
    strategy: str
    mint: str
    signal_at: datetime
    base_at: datetime
    episode: str
    links: frozenset[str]  # its wallets and their presumed groups, all of them
    market_class: str
    phase: str
    security: str
    state: str
    supported: bool
    outcome: Mapping[str, Any]
    timely: bool = True
    qualified: bool = False  # every required check passed, and still valid at the entry


@dataclass
class Sample:
    positions: list[stats.Position]
    unresolved: list[Case]
    pending: int
    no_entry: Counter[str]
    repeated: int
    groups: dict[str, str]  # position key -> group
    signals: int
    size: int
    cost: str

    @property
    def entered(self) -> int:
        return len(self.positions) + len(self.unresolved)

    @property
    def unresolved_share(self) -> float | None:
        return round(len(self.unresolved) / self.entered, 4) if self.entered else None


def once(cases: Iterable[Case]) -> tuple[list[Case], int]:
    """The first signal of each opportunity."""
    seen: set[tuple[str, str]] = set()
    kept: list[Case] = []
    repeated = 0
    for case in sorted(cases, key=lambda c: (c.signal_at, c.key)):
        if (case.mint, case.episode) in seen:
            repeated += 1
            continue
        seen.add((case.mint, case.episode))
        kept.append(case)
    return kept, repeated


def joined(cases: Sequence[Case]) -> dict[str, str]:
    """Which cases share a wallet or a presumed group, also through a third one. Without
    any wallet a case stands for its market."""
    parent: dict[str, str] = {}

    def root(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for case in cases:
        first, *rest = sorted(case.links) or [case.mint]
        for other in rest:
            a, b = sorted((root(first), root(other)))
            parent[b] = a
    return {c.key: root(min(c.links, default=c.mint)) for c in cases}


def sample(
    cases: Iterable[Case], *, delay: int = PRIMARY["delay"], size: int = PRIMARY["size"],
    cost: str = PRIMARY["cost"], leave: str = PRIMARY["exit"],
) -> Sample:  # fmt: skip
    kept, repeated = once(cases)
    out = Sample([], [], 0, Counter(), repeated, {}, len(kept), size, cost)
    group = joined(kept)
    for case in kept:
        if not case.supported:
            out.no_entry["UNSUPPORTED_MARKET"] += 1
            continue
        found = execution.settle(case.outcome, delay=delay, size=size, cost=cost, leave=leave)
        if found.status == execution.PENDING:
            out.pending += 1
        elif found.status == execution.NO_ENTRY:
            out.no_entry[found.reason or "UNKNOWN"] += 1
        elif found.status == execution.UNRESOLVED:
            out.unresolved.append(case)
        else:
            assert found.parts is not None and found.entry_at and found.exit_at
            p = found.parts
            out.positions.append(
                stats.Position(
                    case.key,
                    case.mint,
                    f"{case.mint}:{case.episode}",
                    group[case.key] if case.links else None,
                    found.entry_at,
                    found.exit_at,
                    size,
                    p["gross"],
                    p["trading"],
                    p["impact"],
                    p["slippage"],
                    p["network"],
                    p["priority"] + p["tip"] + p["rent"],
                    p["net"],
                    found.impact_flag,
                )  # fmt: skip
            )
            out.groups[case.key] = group[case.key]
    return out


def clustered(found: Sample, by: str, seed: str) -> dict[str, Any]:
    """The interval of the mean with tokens, days or wallet groups drawn as a whole."""
    label: Callable[[stats.Position], str] = {
        "token": lambda p: p.mint,
        "day": lambda p: p.entry_at.date().isoformat(),
        "group": lambda p: found.groups[p.key],
    }[by]
    moved = [replace(p, mint=label(p)) for p in found.positions]
    result = stats.interval(moved, f"{seed}:{by}")
    return {"clusters": result.pop("tokens"), "by": by, **result}


def _share(values: Mapping[str, int]) -> float | None:
    good = [v for v in values.values() if v > 0]
    return round(max(good) / sum(good), 4) if good else None


def needed(positions: Sequence[stats.Position]) -> int | None:
    """How many independent positions show an edge of `EFFECT` of the stake (one-sided
    5 %, power 80 %) at the spread seen so far. Never below the fixed minimum."""
    if len(positions) < rules.MIN_CASES:
        return None
    returns = [p.net / p.size for p in positions]
    spread = pstdev(returns)
    found = ceil((sum(rules.POWER_Z) * spread / rules.EFFECT) ** 2)
    return max(found, rules.MINIMUMS["positions"])


def evaluate(found: Sample, *, seed: str) -> dict[str, Any]:
    """Every figure of one sample. Nothing is computed from an empty one."""
    facts = stats.figures(found.positions, seed=seed)
    wins = [p.net for p in found.positions if p.net > 0]
    losses = [p.net for p in found.positions if p.net < 0]
    tokens: dict[str, int] = defaultdict(int)
    groups: dict[str, int] = defaultdict(int)
    for p in found.positions:
        tokens[p.mint] += p.net
        groups[found.groups[p.key]] += p.net
    out: dict[str, Any] = {
        "signals": found.signals,
        "repeated": found.repeated,
        "entered": found.entered,
        "unresolved": len(found.unresolved),
        "unresolved_share": found.unresolved_share,
        "pending": found.pending,
        "no_entry": dict(found.no_entry),
        "figures": facts,
        "groups": len(groups),
        "average_win": round(sum(wins) / len(wins)) if wins else None,
        "average_loss": round(sum(losses) / len(losses)) if losses else None,
        "top_token_share": _share(tokens),
        "top_group_share": _share(groups),
        "needed": needed(found.positions),
        "expected": facts.get("mean"),
        "conservative": None,
        "intervals": {},
    }
    if found.entered:
        loss = execution.loss_if_unresolved(found.size, found.cost)
        total = sum(p.net for p in found.positions) + loss * len(found.unresolved)
        out["conservative"] = round(total / found.entered)
    if found.positions:
        out["intervals"] = {by: clustered(found, by, seed) for by in CLUSTERS}
    lows = [i["low"] for i in out["intervals"].values() if i["status"] == "COMPUTED"]
    out["low"] = min(lows) if len(lows) == len(CLUSTERS) else None
    out["status"] = "EVALUATED" if len(found.positions) >= rules.MIN_CASES else "INSUFFICIENT_DATA"
    return out


def under_costs(cases: Sequence[Case], *, seed: str) -> dict[str, Any]:
    """The primary case before costs, at standard, at raised and at adverse costs."""
    out: dict[str, Any] = {}
    for cost in rules.COSTS:
        found = sample(cases, cost=cost)
        n = len(found.positions)
        out[cost] = {
            "positions": n,
            "mean": round(sum(p.net for p in found.positions) / n) if n else None,
        }
    return out


# ------------------------------------------------------------------------ qualification


def enough(facts: Mapping[str, Any]) -> bool:
    f = facts["figures"]
    return bool(
        f.get("positions", 0) >= max(rules.MINIMUMS["positions"], facts["needed"] or 0)
        and f.get("tokens", 0) >= rules.MINIMUMS["tokens"]
        and f.get("days", 0) >= rules.MINIMUMS["days"]
    )


def positive(facts: Mapping[str, Any]) -> bool:
    """Positive with every way of clustering, with every open exit lost and
    without the best position."""
    low, conservative = facts["low"], facts["conservative"]
    share, rest = facts["unresolved_share"], facts["figures"].get("without_top1")
    return bool(
        low is not None and low > 0
        and conservative is not None and conservative > 0
        and share is not None and share <= rules.MAX_UNRESOLVED
        and rest is not None and rest > 0
    )  # fmt: skip


LAST_LOOK: Final = str(max(research.HORIZONS_HOURS))


def taken_back(looks: Mapping[str, str]) -> bool:
    """Whether a look after the confirmation contradicted it."""
    return looks.get(LAST_LOOK) == "SUPPORTED" and any(
        int(hours) > int(LAST_LOOK) and verdict in ("NOT_SUPPORTED", "CONTRADICTED")
        for hours, verdict in looks.items()
    )


def verdict(facts: Mapping[str, Any], against: Mapping[str, Any]) -> str:
    """What one planned look says: about the whole hypothesis, its comparison included."""
    if not enough(facts):
        return "INSUFFICIENT_EVIDENCE"
    if not positive(facts):
        high = (facts["figures"].get("interval") or {}).get("high")
        return "CONTRADICTED" if high is not None and high < 0 else "NOT_SUPPORTED"
    if against.get("status") != "COMPUTED":
        return "INSUFFICIENT_EVIDENCE"
    return "SUPPORTED" if against["low"] > 0 else "NOT_SUPPORTED"


def stage(
    development: Mapping[str, Any],
    verdicts: Mapping[str, str] | None = None,
    *,
    frozen: bool = False,
) -> str:
    """The level of a hypothesis. Only the last planned look at an independent forward
    sample confirms it, and a confirmation is a research result: it releases no trade."""
    if frozen:
        looks = verdicts or {}
        if taken_back(looks):
            return "DEGRADED"
        return {
            "SUPPORTED": "VALIDATED",
            "CONTRADICTED": "FAILED",
            "NOT_SUPPORTED": "FAILED",
            "INSUFFICIENT_EVIDENCE": "INSUFFICIENT_DATA",
        }.get(looks.get(LAST_LOOK, ""), "FORWARD_TESTING")
    if development["status"] != "EVALUATED":
        return "INSUFFICIENT_DATA"
    if enough(development) and positive(development):
        return "CANDIDATE"
    return "EXPLORATORY"


# ------------------------------------------------------------------------- comparisons


def grid(cases: Sequence[Case], *, seed: str) -> list[dict[str, Any]]:
    """One factor changed at a time from the frozen case, all marked exploratory, with
    the correction for looking at all of them."""
    base = dict(PRIMARY)
    variants: list[tuple[str, Any]] = [("delay", v) for v in rules.DELAYS]
    variants += [("size", v) for v in rules.SIZES]
    variants += [("cost", v) for v in rules.COSTS]
    variants += [("exit", v) for v in rules.EXITS]
    rows: list[dict[str, Any]] = []
    p_values: dict[str, float] = {}
    for factor, value in variants:
        chosen = {**base, factor: value}
        found = sample(
            cases, delay=chosen["delay"], size=chosen["size"], cost=chosen["cost"],
            leave=chosen["exit"],
        )  # fmt: skip
        facts = stats.figures(found.positions, seed=f"{seed}:{factor}:{value}")
        bounds = facts.get("interval") or {}
        name = f"{factor}:{value}"
        if bounds.get("status") == "COMPUTED":
            p_values[name] = bounds["p_not_positive"]
        loss = execution.loss_if_unresolved(found.size, found.cost)
        total = sum(p.net for p in found.positions) + loss * len(found.unresolved)
        rows.append(
            {
                "factor": factor,
                "value": value,
                "name": name,
                "primary": value == base[factor],
                "positions": len(found.positions),
                "unresolved": len(found.unresolved),
                "mean": facts.get("mean"),
                "median": facts.get("median"),
                "hit_rate": facts.get("hit_rate"),
                "low": bounds.get("low"),
                "high": bounds.get("high"),
                "p": bounds.get("p_not_positive"),
                "hold": facts.get("hold_mean"),
                "conservative": round(total / found.entered) if found.entered else None,
            }
        )
    passed = stats.benjamini_hochberg(p_values, rules.FDR_Q)
    for row in rows:
        row["survives_correction"] = row["name"] in passed
        row["tests"] = len(p_values)
    return rows


def compare(left: Sequence[Case], right: Sequence[Case], *, seed: str) -> dict[str, Any]:
    """The difference of two approaches under the same conditions: the same delay,
    size, costs and exit, and only market classes both of them traded."""
    shared = {c.market_class for c in left} & {c.market_class for c in right}
    a = sample([c for c in left if c.market_class in shared])
    b = sample([c for c in right if c.market_class in shared])
    out = {
        "positions": [len(a.positions), len(b.positions)],
        "classes": sorted(shared),
        **stats.difference(a.positions, b.positions, seed),
    }
    if a.positions and b.positions:
        out["observed"] = round(
            sum(p.net for p in a.positions) / len(a.positions)
            - sum(p.net for p in b.positions) / len(b.positions)
        )
    return out


def walk_forward(cases: Sequence[Case], *, seed: str) -> list[dict[str, Any]]:
    """The frozen case in consecutive parts of the time, each judged on its own."""
    ordered = sorted(cases, key=lambda c: (c.signal_at, c.key))
    out: list[dict[str, Any]] = []
    for number in range(rules.FOLDS):
        lo = number * len(ordered) // rules.FOLDS
        part = ordered[lo : (number + 1) * len(ordered) // rules.FOLDS]
        if not part:
            continue
        facts = stats.figures(sample(part).positions, seed=f"{seed}:fold{number}")
        out.append(
            {
                "fold": number + 1,
                "from": part[0].signal_at.isoformat(),
                "until": part[-1].signal_at.isoformat(),
                "positions": facts["positions"],
                "mean": facts.get("mean"),
                "low": (facts.get("interval") or {}).get("low"),
            }
        )
    return out
