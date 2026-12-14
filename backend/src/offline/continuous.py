"""Continuous observation: a frugal adaptive mode, implemented but DISABLED, and its budget fit.

Nothing here observes anything. `ContinuousConfig(enabled=True)` raises
`ContinuousModeNotAuthorized`: running the mode would need its own operator
approval, and there is none. What exists is

- the tiers: BASE (every launch: the discovery reads, finality, outcome reads),
  DEEP (a followed launch: depth curve and window curve reads, trade windows,
  holder reads, creator history) and RELEASED (no further reads);
- `allocate`, a pure, deterministic allocator that promotes the highest
  priorities to DEEP while the projected cost fits a paced day plan with a
  safety reserve, demotes on falling or unknown priority, releases on reported
  inactivity, and is bounded in concurrent DEEP follows and promotions per hour;
- `profile`, the request cost per launch derived from a recorded bundle
  (an ESTIMATE: observations mapped to the reservations they imply, never
  below the run's recorded total);
- `simulate` and `replay`: SIMULATIONS against the unchanged limits.

The limits are restated (the offline side may not import `src.solana`) and
pinned by tests/offline/test_continuous.py against `LedgerPlan` and
`helius-cost-model-v1`. Output: aggregates only, written owner-only outside
the repository through `src.offline.protected`.
"""

import argparse
import json
import math
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from src.offline import protected, store
from src.offline.boundary import network_locked
from src.offline.contract import Bundle, BundleRefused, Launch, Observation, load

VERSION: Final = "continuous-observation-sim-v1"
LABEL: Final = "SIMULATION: no provider activity; derived from recorded LIVE05 request profile"
# Unchanged limits, restated; pinned by a test against LedgerPlan and costs.py.
DAY_RESERVED_LIMIT: Final = 20_000
MONTH_RESERVED_LIMIT: Final = 600_000
DISCOVERY_DAY_SHARE: Final = 13_000
COST_MODEL: Final = "helius-cost-model-v1"
METHOD_RESERVATION: Final = {"getTransaction": 10, "getSignaturesForAddress": 10}
OTHER_METHOD_RESERVATION: Final = 1
MONTH_DAYS: Final = 30
# LIVE05's run record (docs/solana-live05-runner.md §5): aggregates only.
LIVE05_RECORDED: Final = {
    "helius_requests": 1_733,
    "reserved_credits": 6_791,
    "launches": 171,
    "followed": 40,
    "discovery_minutes": 45,
    "follow_up_minutes": 30,
}
TIERS: Final = {
    "BASE": "every launch: discovery curve and mint read, finality, outcome reads",
    "DEEP": "followed: depth and window curve reads, trade windows, holder reads, creator history",
    "RELEASED": "no further reads",
}


class ContinuousModeNotAuthorized(PermissionError):
    """Continuous observation needs its own operator approval; none exists."""


class Tier(StrEnum):
    BASE = "BASE"
    DEEP = "DEEP"
    RELEASED = "RELEASED"


@dataclass(frozen=True)
class ContinuousConfig:
    enabled: bool = False
    safety_reserve: Decimal = Decimal("0.20")  # of the DISCOVERY share, never planned
    max_concurrent_deep: int = 10
    max_promotions_per_hour: int = 20
    promote_at: Decimal = Decimal("0.5")  # on the caller's priority scale
    demote_below: Decimal = Decimal("0.25")
    promotion_window_seconds: int = 120
    deep_horizon_seconds: int = 1_800
    # Reserved credits per launch and tier: ESTIMATES from the LIVE05 profile, rounded up.
    base_credits: int = 11
    deep_credits: int = 222

    def __post_init__(self) -> None:
        guard(self)
        if not Decimal(0) <= self.safety_reserve < Decimal(1):
            raise ValueError("The safety reserve is a share in [0, 1)")
        if self.demote_below > self.promote_at:
            raise ValueError("Demotion must not start above promotion")
        if min(self.max_concurrent_deep, self.max_promotions_per_hour) < 0:
            raise ValueError("Bounds cannot be negative")
        if min(self.base_credits, self.deep_credits) <= 0 or self.deep_horizon_seconds <= 0:
            raise ValueError("Costs and the follow horizon must be positive")


def guard(config: ContinuousConfig) -> ContinuousConfig:
    if config.enabled is not False:
        raise ContinuousModeNotAuthorized("Continuous observation is not approved; it stays off")
    return config


@dataclass(frozen=True)
class Candidate:
    key: str  # pseudonymous
    priority: Decimal | float | None
    tier: Tier = Tier.BASE
    age_seconds: float = 0
    inactive: bool = False
    committed: int = 0  # projected, not yet reserved credits of a running DEEP follow


@dataclass(frozen=True)
class BudgetState:
    day_reserved: int
    discovery_day_reserved: int
    month_reserved: int
    expected_base_rest_of_day: int
    hours_into_day: Decimal = Decimal(0)
    promotions_last_hour: int = 0


@dataclass(frozen=True)
class Allocation:
    tiers: tuple[tuple[str, Tier, str], ...]  # (key, tier, reason), sorted by key
    available: int
    committed: int
    promoted: int


def _priority(value: Decimal | float | None) -> Decimal | None:
    try:
        number = None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number is not None and number.is_finite() else None


def available(budget: BudgetState, config: ContinuousConfig) -> int:
    """Credits DEEP may still commit today: caps minus reserve and the expected BASE."""
    numbers = (
        budget.day_reserved,
        budget.discovery_day_reserved,
        budget.month_reserved,
        budget.expected_base_rest_of_day,
        budget.promotions_last_hour,
    )
    if min(numbers) < 0 or not Decimal(0) <= budget.hours_into_day < 24:
        raise ValueError("A budget state is never negative and lies within one day")
    reserve = math.ceil(DISCOVERY_DAY_SHARE * config.safety_reserve)
    room = min(
        DAY_RESERVED_LIMIT - budget.day_reserved,
        DISCOVERY_DAY_SHARE - budget.discovery_day_reserved,
        MONTH_RESERVED_LIMIT - budget.month_reserved,
    )
    return room - reserve - budget.expected_base_rest_of_day


def allocate(
    candidates: Sequence[Candidate], budget: BudgetState, config: ContinuousConfig
) -> Allocation:
    """Pure and deterministic: the same input gives the same tiers, in key order."""
    guard(config)
    if len({item.key for item in candidates}) != len(candidates):
        raise ValueError("Candidate keys must be unique")
    hard = max(available(budget, config), 0)
    hours_left = max(math.ceil(24 - budget.hours_into_day), 1)
    paced = min(hard, hard // hours_left)
    ranked = sorted(
        candidates, key=lambda item: (-(_priority(item.priority) or Decimal(-1)), item.key)
    )
    result: dict[str, tuple[Tier, str]] = {}
    committed = 0
    deep = 0
    for item in ranked:  # running follows first: keep, demote or release
        score = _priority(item.priority)
        if item.tier is Tier.RELEASED or item.inactive:
            result[item.key] = (Tier.RELEASED, "RELEASED_INACTIVE" if item.inactive else "RELEASED")
        elif item.tier is not Tier.DEEP:
            continue
        elif score is None:
            result[item.key] = (Tier.BASE, "DEMOTED_PRIORITY_UNKNOWN")
        elif score < config.demote_below:
            result[item.key] = (Tier.BASE, "DEMOTED_PRIORITY")
        elif deep >= config.max_concurrent_deep or committed + item.committed > hard:
            result[item.key] = (Tier.BASE, "DEMOTED_BUDGET")
        else:
            committed += item.committed
            deep += 1
            result[item.key] = (Tier.DEEP, "KEPT")
    promoted = 0
    for item in ranked:
        if item.key in result:
            continue
        score = _priority(item.priority)
        if score is None:
            reason = "PRIORITY_UNKNOWN"
        elif score < config.promote_at:
            reason = "BELOW_PROMOTION"
        elif item.age_seconds > config.promotion_window_seconds:
            reason = "OUTSIDE_PROMOTION_WINDOW"
        elif deep >= config.max_concurrent_deep:
            reason = "CONCURRENCY_CAP"
        elif budget.promotions_last_hour + promoted >= config.max_promotions_per_hour:
            reason = "HOURLY_PROMOTION_CAP"
        elif committed + config.deep_credits > paced:
            reason = "DAY_PLAN"
        else:
            committed += config.deep_credits
            deep += 1
            promoted += 1
            result[item.key] = (Tier.DEEP, "PROMOTED")
            continue
        result[item.key] = (Tier.BASE, reason)
    tiers = tuple((key, *result[key]) for key in sorted(result))
    return Allocation(tiers=tiers, available=hard, committed=committed, promoted=promoted)


# ------------------------------------------------------------------ request profile


def _reservation(observation: Observation) -> tuple[str, int]:
    """The request an observation implies, and its reservation; unknown counts as 10."""
    source = observation.source
    if source.startswith("solana_trade_observations:"):
        return "getTransaction", METHOD_RESERVATION["getTransaction"]
    if source.startswith("solana_trade_windows:"):
        return "getSignaturesForAddress", METHOD_RESERVATION["getSignaturesForAddress"]
    if source.startswith("solana_account_snapshots:"):
        return "account_read", OTHER_METHOD_RESERVATION
    if source == "solana_signature_finality":
        return "getSignatureStatuses", OTHER_METHOD_RESERVATION
    if source.startswith(("solana_provider_claims:", "solana_launch_scores:")):
        return "free", 0  # PumpPortal claims and derived scores reach no Helius method
    return "unclassified", 10


def _deep(observation: Observation) -> bool:
    return ":DEPTH_" in observation.source or observation.source.startswith(
        ("solana_trade_observations:", "solana_trade_windows:")
    )


def _per(total: int | Decimal, count: int) -> Decimal:
    return (Decimal(total) / max(count, 1)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def profile(bundle: Bundle, recorded: dict[str, int] | None = None) -> dict[str, Any]:
    """Reserved credits per BASE launch and per DEEP follow: ESTIMATE, the larger figure."""
    followed = {
        item.launch_id
        for item in bundle.launches
        if any(":DEPTH_" in observation.source for observation in item.observations)
    }
    credits: Counter[str] = Counter()
    requests: Counter[str] = Counter()
    outcome_reads = 0
    for item in bundle.launches:
        for observation in item.observations:
            method, cost = _reservation(observation)
            tier = "deep" if _deep(observation) or method == "unclassified" else "base"
            tier = "deep" if tier == "deep" and item.launch_id in followed else "base"
            credits[tier] += cost
            if cost:
                requests[method] += 1
            outcome_reads += ":OUTCOME:" in observation.source
    # Continuous mode measures every scheduled outcome; the run ended with many pending.
    completion = max(len(bundle.outcomes) - outcome_reads, 0)
    credits["base"] += completion * OTHER_METHOD_RESERVATION
    requests["account_read"] += completion
    # Creator history (deep): one history page per checkpoint, one transaction per edge.
    history = len(bundle.wallet.checkpoints)
    edges = len(bundle.wallet.funding_edges)
    credits["deep"] += history * METHOD_RESERVATION["getSignaturesForAddress"]
    credits["deep"] += edges * METHOD_RESERVATION["getTransaction"]
    requests["getSignaturesForAddress"] += history
    requests["getTransaction"] += edges
    launches = len(bundle.launches)
    total = credits["base"] + credits["deep"]
    estimate = {
        "base_per_launch": _per(credits["base"], launches),
        "deep_per_followed": _per(credits["deep"], len(followed)),
        "total_credits": total,
        "requests": sum(requests.values()),
    }
    result: dict[str, Any] = {
        "basis": "ESTIMATE: observations mapped to the reservations they imply",
        "launches": launches,
        "followed": len(followed),
        "requests_by_kind": {key: value for key, value in sorted(requests.items()) if value},
        "outcome_reads_completed": completion,
        "bundle": estimate,
        "recorded": None,
        "base_per_launch": estimate["base_per_launch"],
        "deep_per_followed": estimate["deep_per_followed"],
    }
    first = min((item.first_detected_at for item in bundle.launches), default=None)
    last = max((item.first_detected_at for item in bundle.launches), default=None)
    span = Decimal((last - first).total_seconds()) if first and last else Decimal(0)
    hours = max(span / 3600, Decimal(1) / 60)
    if recorded is not None:
        hours = Decimal(recorded["discovery_minutes"]) / 60
        share = Decimal(credits["base"]) / total if total else Decimal(1)
        reserved = Decimal(recorded["reserved_credits"])
        result["recorded"] = {
            "reserved_credits": recorded["reserved_credits"],
            "helius_requests": recorded["helius_requests"],
            "base_per_launch": _per(reserved * share, recorded["launches"]),
            "deep_per_followed": _per(reserved * (1 - share), recorded["followed"]),
            "split": "recorded total split in the bundle estimate's base/deep proportion",
        }
        for key in ("base_per_launch", "deep_per_followed"):
            result[key] = max(estimate[key], result["recorded"][key])
    result["launches_per_hour"] = (Decimal(launches) / hours).quantize(Decimal("0.1"))
    result["deep_share"] = (Decimal(len(followed)) / max(launches, 1)).quantize(Decimal("0.0001"))
    return result


# ------------------------------------------------------------------ simulations


def simulate(
    cost: dict[str, Any],
    launches_per_hour: Decimal | float,
    deep_share: Decimal | float,
    hours: Decimal | float,
    config: ContinuousConfig,
) -> dict[str, Any]:
    """Projected reserved credits of continuous operation against the unchanged limits."""
    guard(config)
    rate, share, span = (Decimal(str(value)) for value in (launches_per_hour, deep_share, hours))
    base, deep = Decimal(cost["base_per_launch"]), Decimal(cost["deep_per_followed"])
    if rate < 0 or not Decimal(0) <= share <= 1 or span <= 0 or min(base, deep) <= 0:
        raise ValueError("Rates are non-negative, shares in [0, 1], horizon and costs positive")
    follows_cap = min(
        Decimal(config.max_promotions_per_hour) * 24,
        Decimal(config.max_concurrent_deep * 24 * 3600) / config.deep_horizon_seconds,
    )
    follows = min(rate * share * 24, follows_cap)
    day = (rate * 24 * base + follows * deep).quantize(Decimal(1), rounding=ROUND_CEILING)
    plan = DISCOVERY_DAY_SHARE - math.ceil(DISCOVERY_DAY_SHARE * config.safety_reserve)
    base_day = rate * 24 * base

    def follows_within(limit: int) -> int:
        room = Decimal(limit) - base_day
        return 0 if room <= 0 else int(min(room / deep, follows_cap))

    return {
        "label": LABEL,
        "version": VERSION,
        "inputs": {"launches_per_hour": rate, "deep_share": share, "hours": span},
        "deep_follows_per_day": follows.quantize(Decimal("0.1")),
        "follows_bound_by_config": follows < rate * share * 24,
        "credits_per_day": day,
        "credits_per_horizon": (day * span / 24).quantize(Decimal(1), rounding=ROUND_CEILING),
        "day": {"limit": DAY_RESERVED_LIMIT, "headroom": DAY_RESERVED_LIMIT - day},
        "discovery_share": {"limit": DISCOVERY_DAY_SHARE, "headroom": DISCOVERY_DAY_SHARE - day},
        "plan_with_reserve": {"limit": plan, "headroom": plan - day},
        "month_30_days": {
            "credits": day * MONTH_DAYS,
            "limit": MONTH_RESERVED_LIMIT,
            "headroom": MONTH_RESERVED_LIMIT - day * MONTH_DAYS,
        },
        "fits": day <= plan,
        "max_deep_follows_per_day": {
            "within_discovery_share": follows_within(DISCOVERY_DAY_SHARE),
            "within_plan_with_reserve": follows_within(plan),
        },
        "max_base_launches_per_hour_alone": int(Decimal(plan) / (24 * base)),
    }


Priority = Callable[[Launch, datetime], Decimal | float | None]


def quote_priority(launch: Launch, at: datetime) -> Decimal | None:
    """A simple point-in-time priority: real quote reserves of the newest discovery read
    known at `at`, scaled to [0, 1] at 5 SOL. Not a validated signal; UNKNOWN is None."""
    reads = [
        item
        for item in launch.observations
        if ":DISCOVERY:" in item.source and item.kind == "CURVE_READ" and item.known_at <= at
    ]
    if not reads:
        return None
    value = _priority(max(reads, key=lambda item: item.known_at).facts.get("real_quote_reserves"))
    return None if value is None else min(value / Decimal(5_000_000_000), Decimal(1))


def replay(
    bundle: Bundle,
    config: ContinuousConfig,
    priority: Priority,
    launches_per_hour: Decimal,
    recorded_credits: int | None = None,
) -> dict[str, Any]:
    """The allocator over the recorded arrival sequence; DEEP cost reserved in full at
    promotion (conservative). The day starts at the first arrival."""
    guard(config)
    launches = sorted(bundle.launches, key=lambda item: (item.first_detected_at, item.launch_id))
    if not launches:
        return {"label": LABEL, "launches": 0}
    start = launches[0].first_detected_at
    tiers: dict[str, Tier] = {}
    promoted_at: dict[str, datetime] = {}
    transitions: Counter[str] = Counter()
    last: dict[str, str] = {}
    used = day_used = day = peak = 0
    for arrival in launches:
        now = arrival.first_detected_at
        elapsed = Decimal((now - start).total_seconds()) / 3600
        if int(elapsed // 24) != day:
            day, day_used = int(elapsed // 24), 0
        hours = elapsed - 24 * day
        used += config.base_credits
        day_used += config.base_credits
        tiers[arrival.launch_id] = Tier.BASE
        known = [item for item in launches if item.first_detected_at <= now]
        pool = [
            Candidate(
                key=item.launch_id,
                priority=priority(item, now),
                tier=tiers[item.launch_id],
                age_seconds=(now - item.first_detected_at).total_seconds(),
                inactive=tiers[item.launch_id] is Tier.DEEP
                and now - promoted_at[item.launch_id]
                >= timedelta(seconds=config.deep_horizon_seconds),
            )
            for item in known
            if tiers[item.launch_id] is Tier.DEEP
            or (now - item.first_detected_at).total_seconds() <= config.promotion_window_seconds
        ]
        budget = BudgetState(
            day_reserved=day_used,
            discovery_day_reserved=day_used,
            month_reserved=used,
            expected_base_rest_of_day=math.ceil(
                launches_per_hour * (24 - hours) * config.base_credits
            ),
            hours_into_day=hours,
            promotions_last_hour=sum(
                1 for moment in promoted_at.values() if now - moment < timedelta(hours=1)
            ),
        )
        for key, tier, reason in allocate(pool, budget, config).tiers:
            if tier is Tier.DEEP and tiers[key] is not Tier.DEEP:
                used += config.deep_credits
                day_used += config.deep_credits
                promoted_at[key] = now
            if tier is not tiers[key] or reason == "PROMOTED":
                transitions[reason] += 1
            tiers[key], last[key] = tier, reason
        peak = max(peak, sum(1 for tier in tiers.values() if tier is Tier.DEEP))
    return {
        "label": LABEL,
        "launches": len(launches),
        "promoted": len(promoted_at),
        "peak_concurrent_deep": peak,
        "transitions": dict(sorted(transitions.items())),
        "final_reasons": dict(sorted(Counter(last.values()).items())),
        "credits_used": used,
        "recorded_reserved_credits": recorded_credits,
        "assumed_launches_per_hour": launches_per_hour,
        "priority": "quote_priority (real quote reserves at 5 SOL = 1; not validated)",
    }


def study(bundle: Bundle, config: ContinuousConfig | None = None) -> dict[str, Any]:
    recorded = LIVE05_RECORDED if [run.label for run in bundle.runs] == ["LIVE05"] else None
    cost = profile(bundle, recorded)
    base = config or ContinuousConfig()
    for key, default in (
        ("base_per_launch", base.base_credits),
        ("deep_per_followed", base.deep_credits),
    ):
        if cost[key] <= 0:  # nothing recorded for the tier: UNKNOWN, fall back to the default
            cost[key] = Decimal(default)
            cost.setdefault("fallback_to_default", []).append(key)
    tuned = replace(
        base,
        base_credits=math.ceil(cost["base_per_launch"]),
        deep_credits=math.ceil(cost["deep_per_followed"]),
    )
    rate, share = cost["launches_per_hour"], cost["deep_share"]
    grid = [
        simulate(cost, launches, deep, 24, tuned)
        for launches in (rate, Decimal(100), Decimal(50), Decimal(25), Decimal(10))
        for deep in (share, Decimal("0.05"))
    ]
    return {
        "label": LABEL,
        "version": VERSION,
        "bundle_sha256": bundle.content_sha256,
        "enabled": False,
        "limits": {
            "day": DAY_RESERVED_LIMIT,
            "month": MONTH_RESERVED_LIMIT,
            "discovery_day_share": DISCOVERY_DAY_SHARE,
            "cost_model": COST_MODEL,
            "safety_reserve": tuned.safety_reserve,
        },
        "tiers": TIERS,
        "profile": cost,
        "simulations": grid,
        "replay": replay(
            bundle,
            tuned,
            quote_priority,
            rate,
            None if recorded is None else recorded["reserved_credits"],
        ),
    }


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Continuous observation: budget SIMULATION")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        with network_locked():
            store.root(args.out)  # refuse an output inside the repository before any work
            result = _plain(study(load(Path(args.bundle))))
            path = protected.write(args.out, "continuous-sim", result)
    except (BundleRefused, store.StoreRefused, protected.OutputRefused) as error:
        print(f"CONTINUOUS_SIM_REFUSED: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"path": str(path), "label": LABEL}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
