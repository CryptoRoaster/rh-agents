"""Frugal continuous observation: a cheaper ladder of tiers, simulated offline and DISABLED.

    uv run python -m src.offline.frugal --bundle FILE --out DIR

Why. `continuous-observation-sim-v1` showed that observing every launch at the
BASE tier (discovery curve and mint read, finality, every outcome read: about
6.6 to 10.3 reserved credits per launch) fits the unchanged plan only up to
about 42 launches an hour, while up to 228 arrived. The answer here is better
prioritisation, not a higher limit: most launches go quiet within minutes, so
most reads of BASE are spent on launches nobody would follow.

The ladder (`frugal-observation-sim-v1`); every rule is fixed before any
outcome is read, and the outcome windows are read only by `evaluate`:

- CLAIM (0 Helius credits): the creation claim from the PumpPortal stream the
  observer already receives. Its own terms are not re-verified here; it is
  counted as 0 *Helius* credits, nothing more. Claim priority: a serial creator
  (>= 3 earlier launches known locally) or a creator with another launch in
  the last hour ranks last; otherwise arrival order.
- PROBE (1 credit): one discovery curve read, paced against the day plan: a
  probe needs the pace's room for its probe and check, a claim ranked last
  twice that (load control; the exploration share lifts the ranking, never the
  budget). The rest stays CLAIM_ONLY (never "inactive": not observed is not
  quiet).
- CHECK at 300 s (1 credit): one curve read. Unchanged price (below 1 %)
  since the probe: RELEASED_INACTIVE (early inactivity). A seeded hash share
  (`explore_share`) continues anyway, so what release misses can be estimated.
- WATCH (active): the deferred safety reads now (mint read and finality:
  2 credits), then reads at 900 and 1 800 s with doubling intervals; a read
  that shows no change ends the watch (adaptive interval).
- DEEP: the highest point-in-time priority among WATCH candidates
  (`src.offline.selection.priority` at the check instant), bounded in
  concurrent follows and paced against the plan; its cost is the recorded
  DEEP cost, less the creator-history share when the same creator was
  followed deeply within 24 h (evidence reuse).

Budget: the unchanged limits of `src.offline.continuous` (20 000 reserved per
day, 600 000 per month, the 13 000 discovery share and its 20 % reserve).
Reservations per method are unchanged; every read is counted unbatched
(conservative). A batched figure is given only as a sensitivity, with the
recorded LIVE05 ratio (5 202 observations in 1 733 requests) as its basis.

Outputs are SIMULATIONS on recorded arrivals: no provider was contacted,
nothing is enabled, and `FrugalConfig(enabled=True)` raises.
"""

import argparse
import hashlib
import json
import math
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from src.offline import continuous, protected, selection, store
from src.offline.boundary import network_locked
from src.offline.contract import Bundle, BundleRefused, Launch, load
from src.offline.pointintime import Index, KnowledgeMode

VERSION: Final = "frugal-observation-sim-v1"
LABEL: Final = "SIMULATION: recorded arrivals, no provider activity, continuous mode disabled"
CHECK_AT: Final = 300
WATCH_READS: Final = (900, 1_800)
UNCHANGED: Final = Decimal("0.01")
RECORDED_BATCH_RATIO: Final = Decimal(1_733) / Decimal(5_202)


class FrugalModeNotAuthorized(PermissionError):
    """The frugal mode is a simulation; running it would need its own approval."""


@dataclass(frozen=True)
class FrugalConfig:
    enabled: bool = False
    probe_credits: int = 1
    check_credits: int = 1
    watch_safety_credits: int = 2  # mint read + finality, deferred from BASE
    watch_read_credits: int = 1
    deep_credits: int = 222  # recorded DEEP cost (continuous-observation-sim-v1), rounded up
    creator_history_credits: int = 0  # share of DEEP reused for a creator followed within 24 h
    max_concurrent_deep: int = 10
    deep_promote_at: Decimal = Decimal("1.5")  # selection priority at the check instant
    explore_share: Decimal = Decimal("0.10")
    seed: str = VERSION

    def __post_init__(self) -> None:
        if self.enabled is not False:
            raise FrugalModeNotAuthorized("Frugal continuous observation is not approved")
        if not Decimal(0) <= self.explore_share < Decimal(1):
            raise ValueError("The exploration share lies in [0, 1)")


def plan_per_day() -> int:
    """The DISCOVERY share minus its safety reserve: the unchanged day plan."""
    reserve = math.ceil(continuous.DISCOVERY_DAY_SHARE * Decimal("0.20"))
    return continuous.DISCOVERY_DAY_SHARE - reserve


def _explore(config: FrugalConfig, launch: Launch) -> bool:
    value = hashlib.sha256(f"{config.seed}:{launch.launch_id}".encode()).digest()
    return Decimal(int.from_bytes(value[:4], "big")) / Decimal(2**32) < config.explore_share


def _creator(launch: Launch) -> str | None:
    for item in launch.observations:
        if item.kind == "NEW_TOKEN_CLAIM" and isinstance(item.facts.get("creator"), str):
            return str(item.facts["creator"])
    return None


def _price(reserves: Any) -> Decimal | None:
    quote, token = (selection._decimal(item) for item in reserves)
    return None if not quote or not token or quote <= 0 or token <= 0 else quote / token


def _probe_price(launch: Launch) -> Decimal | None:
    reads = sorted(
        (
            item
            for item in launch.observations
            if item.kind == "CURVE_READ"
            and item.status == "DECODED"
            and ":DISCOVERY:" in item.source
        ),
        key=lambda item: item.known_at,
    )
    for item in reads:
        price = _price(
            (item.facts.get("virtual_quote_reserves"), item.facts.get("virtual_token_reserves"))
        )
        if price is not None:
            return price
    return None


def _window_price(outcomes: dict[int, Any], window: int) -> Decimal | None:
    measurement = outcomes.get(window)
    return None if measurement is None else selection._decimal(measurement.get("end_price"))


def _changed(before: Decimal | None, after: Decimal | None) -> bool | None:
    if before is None or after is None or before <= 0:
        return None
    return abs(after / before - 1) >= UNCHANGED


@dataclass
class Track:
    launch: Launch
    tier: str = "CLAIM_ONLY"
    credits: int = 0
    reason: str = ""
    explored: bool = False
    # Why a watch stopped reading: UNCHANGED, or STATE_UNKNOWN (never quiet).
    watch_end: str | None = None


def simulate(
    bundle: Bundle, config: FrugalConfig, *, launches_per_hour: Decimal | None = None
) -> dict[str, Any]:
    """The ladder over the recorded arrival order, paced to the unchanged day plan."""
    launches = sorted(bundle.launches, key=lambda item: (item.first_detected_at, item.launch_id))
    if not launches:
        return {"label": LABEL, "launches": 0}
    index = Index(bundle)
    outcomes = selection._outcomes(bundle)
    span = (launches[-1].first_detected_at - launches[0].first_detected_at).total_seconds()
    rate = launches_per_hour or Decimal(len(launches)) / max(Decimal(span) / 3600, Decimal(1) / 60)
    # Pace: the plan's credits per hour, applied to the recorded stream at its rate.
    per_launch_budget = Decimal(plan_per_day()) / (24 * rate)
    tracks: list[Track] = []
    creators_recent: dict[str, list[datetime]] = {}
    prior: Counter[str] = Counter()
    deep_creators: dict[str, datetime] = {}
    spent = Decimal(0)
    deep_running: list[datetime] = []
    for number, launch in enumerate(launches, 1):
        track = Track(launch, explored=_explore(config, launch))
        tracks.append(track)
        creator = _creator(launch)
        now = launch.first_detected_at
        recent = [
            moment
            for moment in creators_recent.get(creator or "", [])
            if now - moment <= timedelta(hours=1)
        ]
        low_claim = creator is None or prior[creator] >= selection.SERIAL_CREATOR or bool(recent)
        if creator is not None:
            prior[creator] += 1
            creators_recent.setdefault(creator, []).append(now)
        allowance = per_launch_budget * number - spent
        # Load control: a probe needs the pace's room for its probe and check; a
        # claim that ranks last needs twice that. Exploration lifts only the
        # claim ranking, never the budget.
        # The most a launch can cost short of a deep follow: probe, check and a
        # full watch. Admitting only with that room keeps spend within the pace;
        # a deep follow is admitted against the remaining headroom.
        required = Decimal(
            config.probe_credits
            + config.check_credits
            + config.watch_safety_credits
            + config.watch_read_credits * len(WATCH_READS)
        )
        if allowance < required:
            track.reason = "PACE_SPENT_CLAIM_ONLY"
            continue
        if low_claim and allowance < 2 * required and not track.explored:
            track.reason = "LOW_CLAIM_PRIORITY"
            continue
        track.tier, track.credits = "PROBED", config.probe_credits
        probe = _probe_price(launch)
        if probe is None:
            track.reason = "PROBE_NO_CURVE_STATE"
            spent += track.credits
            continue
        track.credits += config.check_credits
        windows = outcomes.get(launch.launch_id, {})
        change = _changed(probe, _window_price(windows, CHECK_AT))
        if change is None:
            track.reason = "CHECK_STATE_UNKNOWN"
            spent += track.credits
            continue
        if not change and not track.explored:
            track.tier, track.reason = "RELEASED_INACTIVE", "UNCHANGED_AT_300S"
            spent += track.credits
            continue
        track.tier = "WATCH"
        track.reason = "ACTIVE_AT_300S" if change else "EXPLORATION_CONTINUES"
        track.credits += config.watch_safety_credits
        last = _window_price(windows, CHECK_AT)
        for window in WATCH_READS:
            track.credits += config.watch_read_credits
            current = _window_price(windows, window)
            moved = _changed(last, current)
            if moved is None:
                track.watch_end = "STATE_UNKNOWN"
                break
            if not moved:
                track.watch_end = "UNCHANGED"
                break
            last = current
        at = now + timedelta(seconds=CHECK_AT)
        deep_running = [moment for moment in deep_running if at - moment < timedelta(minutes=30)]
        score = selection.priority(index.view(launch, at, KnowledgeMode.STRICT))
        headroom = per_launch_budget * number - spent - track.credits
        if (
            change
            and not score["excluded"]
            and Decimal(score["priority"]) >= config.deep_promote_at
            and len(deep_running) < config.max_concurrent_deep
        ):
            reuse = creator is not None and creator in deep_creators
            cost = config.deep_credits - (config.creator_history_credits if reuse else 0)
            if headroom >= cost:
                track.tier = "DEEP"
                track.reason = "DEEP_PRIORITY" + ("_CREATOR_HISTORY_REUSED" if reuse else "")
                track.credits += cost
                deep_running.append(at)
                if creator is not None:
                    deep_creators[creator] = at
            else:
                track.reason = "DEEP_DEFERRED_BUDGET"
        spent += track.credits
    return _report(tracks, outcomes, rate, config)


def _report(
    tracks: list[Track], outcomes: dict[str, dict[int, Any]], rate: Decimal, config: FrugalConfig
) -> dict[str, Any]:
    n = len(tracks)
    credits = sum(item.credits for item in tracks)
    per_launch = Decimal(credits) / n
    plan = plan_per_day()
    batched = per_launch * RECORDED_BATCH_RATIO
    kept = {"WATCH", "DEEP"}

    def moved(track: Track) -> tuple[bool, bool] | None:
        windows = outcomes.get(track.launch.launch_id, {})
        first, last = _window_price(windows, CHECK_AT), _window_price(windows, 1_800)
        change = selection._decimal((windows.get(900) or {}).get("price_change"))
        if first is None or last is None or first <= 0:
            return None
        return (
            abs(last / first - 1) >= selection.LATE_MOVE,
            change is not None and abs(change) >= selection.BIG_MOVE,
        )

    measured = [(item, result) for item in tracks if (result := moved(item)) is not None]
    late = [item for item, result in measured if result[0]]
    big = [item for item, result in measured if result[1]]
    explored_released = [
        item
        for item, result in measured
        if item.explored and item.reason == "EXPLORATION_CONTINUES" and result[0]
    ]
    explored_inactive = [
        item for item, _ in measured if item.explored and item.reason == "EXPLORATION_CONTINUES"
    ]
    return {
        "label": LABEL,
        "version": VERSION,
        "launches": n,
        "recorded_launches_per_hour": str(rate.quantize(Decimal("0.1"))),
        "tiers": dict(sorted(Counter(item.tier for item in tracks).items())),
        "reasons": dict(sorted(Counter(item.reason for item in tracks).items())),
        "watch_ended": dict(
            sorted(Counter(item.watch_end for item in tracks if item.watch_end).items())
        ),
        "credits": credits,
        "credits_per_launch": str(per_launch.quantize(Decimal("0.01"))),
        "projected_day_at_recorded_rate": int(per_launch * rate * 24),
        # Launches that got at least one curve read, per hour at the simulated rate;
        # the rest stayed CLAIM_ONLY (not observed, never counted as quiet).
        "observed_launches_per_hour": str(
            (rate * sum(1 for item in tracks if item.tier != "CLAIM_ONLY") / n).quantize(
                Decimal("0.1")
            )
        ),
        "plan_per_day": plan,
        "max_launches_per_hour_within_plan": int(Decimal(plan) / (24 * per_launch)),
        "batched_sensitivity": {
            "basis": "recorded LIVE05 ratio of requests to observations (1 733 / 5 202)",
            "credits_per_launch": str(batched.quantize(Decimal("0.01"))),
            "max_launches_per_hour_within_plan": int(Decimal(plan) / (24 * batched)),
        },
        "coverage": {
            "basis": "outcome windows (300/1800 s curve samples), read after the simulation; "
            "launches without both windows measured are not counted",
            "with_measured_outcomes": len(measured),
            "moved_after_5_min": len(late),
            "moved_and_kept": sum(1 for item in late if item.tier in kept),
            "big_move_by_15_min": len(big),
            "big_move_and_kept": sum(1 for item in big if item.tier in kept),
            "deep_followed": sum(1 for item in tracks if item.tier == "DEEP"),
            "claim_only": sum(1 for item in tracks if item.tier == "CLAIM_ONLY"),
        },
        "release_audit": {
            "basis": "exploration share kept watching although unchanged at 300 s",
            "explored_unchanged_at_300s": len(explored_inactive),
            "of_which_moved_after_5_min": len(explored_released),
        },
        "config": {
            key: str(value)
            for key, value in config.__dict__.items()
            if key not in {"enabled", "seed"}
        },
    }


def baseline(bundle: Bundle, base_per_launch: Decimal) -> dict[str, Any]:
    """v1: BASE for every launch, as many as the plan carries; the rest is not observed."""
    plan = plan_per_day()
    return {
        "label": "continuous-observation-sim-v1 BASE for every launch",
        "credits_per_launch": str(base_per_launch),
        "max_launches_per_hour_within_plan": int(Decimal(plan) / (24 * base_per_launch)),
    }


def study(bundle: Bundle, config: FrugalConfig | None = None) -> dict[str, Any]:
    recorded = (
        continuous.LIVE05_RECORDED if [run.label for run in bundle.runs] == ["LIVE05"] else None
    )
    cost = continuous.profile(bundle, recorded)
    base = config or FrugalConfig()
    history = (
        len(bundle.wallet.checkpoints) * continuous.METHOD_RESERVATION["getSignaturesForAddress"]
        + len(bundle.wallet.funding_edges) * continuous.METHOD_RESERVATION["getTransaction"]
    )
    followed = max(int(cost["followed"]), 1)
    tuned = replace(
        base,
        deep_credits=max(math.ceil(Decimal(cost["deep_per_followed"])), 1),
        creator_history_credits=math.floor(Decimal(history) / followed),
    )
    base_cost = max(Decimal(cost["base_per_launch"]), Decimal(1))
    rates = {"recorded": None, "228_per_hour": Decimal(228), "100_per_hour": Decimal(100)}
    return {
        "label": LABEL,
        "version": VERSION,
        "bundle_sha256": bundle.content_sha256,
        "runs": [run.label for run in bundle.runs],
        "enabled": False,
        "limits": {
            "day": continuous.DAY_RESERVED_LIMIT,
            "month": continuous.MONTH_RESERVED_LIMIT,
            "discovery_day_share": continuous.DISCOVERY_DAY_SHARE,
            "plan_with_reserve": plan_per_day(),
            "method_reservations": continuous.METHOD_RESERVATION,
        },
        "before": baseline(bundle, base_cost),
        "after": {
            name: simulate(bundle, tuned, launches_per_hour=rate) for name, rate in rates.items()
        },
        "caveats": [
            "LIVE05 informed candidate selection v2; it is no untouched hold-out here",
            "outcome windows exist only where the recorded run measured them; launches "
            "without them are not counted, never as quiet",
            "CLAIM_ONLY launches were not observed: unknown, not inactive",
            "the 300 s check uses the recorded 300 s outcome sample as the read it would make",
            "no claim about launches or periods outside the recorded runs",
        ],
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
    parser = argparse.ArgumentParser(description="Frugal continuous observation: SIMULATION")
    parser.add_argument("--bundle", required=True, action="append")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        with network_locked():
            store.root(args.out)
            result = {
                "label": LABEL,
                "version": VERSION,
                "studies": [_plain(study(load(Path(path)))) for path in args.bundle],
            }
            path = protected.write(args.out, "frugal-sim", result)
    except (BundleRefused, store.StoreRefused, protected.OutputRefused) as error:
        print(f"FRUGAL_SIM_REFUSED: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"path": str(path), "label": LABEL}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["LABEL", "VERSION", "FrugalConfig", "FrugalModeNotAuthorized", "simulate", "study"]
