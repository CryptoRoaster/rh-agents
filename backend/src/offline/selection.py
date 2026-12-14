"""Evidence-based candidate selection for deep observation, replayed offline.

LIVE04 and LIVE05 followed launches first come (LIVE05 plus up to ten mayhem
curves on purpose), with nothing known about their early activity. Of the 40
LIVE05 follows, 6 never traded and 19 went quiet within two minutes. This
module states a selection policy on evidence a live selector would have had
at the selection instant, and replays it on the recorded discovery stream.

Point in time: every input comes from the STRICT view at `select_after`
(default 30 s) after detection: the creation claim (provider-stated initial
buy), our discovery curve read (measured real quote reserves, mayhem flag),
our mint read (authorities), the discovery score and finality, the creator's
earlier launches known by then and admissible funding. Nothing later.

Priority (`RULES`, fixed before any outcome was read):

- activity: SOL in the curve beyond the creator's initial buy at the first read
  (HIGH >= 1 SOL: +3, SOME >= 0.1 SOL: +1.5, else 0); unknown is 0 and flagged;
- liquidity band of the discovery score (HIGH +1, MEDIUM +0.5);
- risk: a mint or freeze authority present excludes the launch; a serial
  creator (>= 3 earlier launches) -1; a shared funder -0.5;
- data quality: no decoded curve or mint read -1 (`DATA_QUALITY_LOW`).

Mayhem curves are a separate category: their price path is not a trading
path, so they are not ranked with standard curves; up to `mayhem_quota`
follows go to them in arrival order, as LIVE05 did on purpose.

Budget: follow-minutes, as many as the recorded run used (`compare`). Each
follow costs its duration; a follow is reviewed at `review_after` on curve
reads known by then and released when the curve did not move for 120 s
(`INACTIVE`) or when it fell below the release priority, which returns its
remaining minutes to the budget. Admission is paced: tier A
(priority >= `tier_a`) is admitted while the admitted minutes stay below the
elapsed share of the window plus `burst`; others (priority > 0) only below
the elapsed share itself. A share of the
budget (`explore_share`) goes to otherwise rejected launches chosen by a seeded
hash: exploration, so the policy keeps learning about what it would not pick.

The evaluation (`compare`) reads the outcome windows (curve samples at 300,
900 and 1 800 s, measured for every launch) **after** the selection: the
selection never reads them. Launches the baseline did not follow have no
trade record; they are never treated as launches without trades. The outcome
basis is the curve samples alone, and that is stated in every output.
"""

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from src.offline import market, protected, store
from src.offline.boundary import network_locked
from src.offline.contract import Bundle, BundleRefused, Launch, load
from src.offline.pointintime import CaseView, Index, KnowledgeMode

RULES: Final = "candidate-priority-v1"
LAMPORTS: Final = Decimal(1_000_000_000)
INFLOW_HIGH: Final = Decimal(1)
INFLOW_SOME: Final = Decimal("0.1")
SERIAL_CREATOR: Final = 3
INACTIVE_AFTER: Final = timedelta(seconds=120)
LATE_MOVE: Final = Decimal("0.05")
BIG_MOVE: Final = Decimal("0.25")


@dataclass(frozen=True)
class Policy:
    select_after: timedelta = timedelta(seconds=30)
    follow: timedelta = timedelta(minutes=30)
    review_after: timedelta = timedelta(minutes=5)
    follows: int = 40  # the budget, in full follows (as LIVE05: <= 40)
    mayhem_quota: int = 10
    tier_a: Decimal = Decimal(3)
    release_below: Decimal = Decimal("0.5")
    explore_share: Decimal = Decimal("0.10")
    # Tier A may run ahead of the elapsed share of the window by this much; the
    # rest of the budget stays for launches still to come.
    burst: Decimal = Decimal("0.20")
    seed: str = "rh-selection-v1"

    def as_json(self) -> dict[str, Any]:
        return {
            "rules": RULES,
            "select_after_seconds": self.select_after.total_seconds(),
            "follow_seconds": self.follow.total_seconds(),
            "review_after_seconds": self.review_after.total_seconds(),
            "budget_follows": self.follows,
            "mayhem_quota": self.mayhem_quota,
            "tier_a": str(self.tier_a),
            "release_below": str(self.release_below),
            "explore_share": str(self.explore_share),
            "burst": str(self.burst),
        }


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except ArithmeticError:
        return None


def priority(view: CaseView) -> dict[str, Any]:
    """The candidate's priority from the point-in-time view only."""
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    mint = view.latest("MINT_READ")
    claim = view.latest("NEW_TOKEN_CLAIM")
    score = view.latest("DISCOVERY_SCORE")
    flags: list[str] = []
    points = Decimal(0)
    mayhem = any(item.facts.get("is_mayhem_mode") is True for item in reads)
    first = None if not reads else _decimal(reads[0].facts.get("real_quote_reserves"))
    initial = None if claim is None else _decimal(claim.facts.get("sol_amount"))
    inflow = None if first is None or initial is None else first / LAMPORTS - initial
    if inflow is None:
        flags.append("ACTIVITY_UNKNOWN")
        band = "UNKNOWN"
    else:
        band = "HIGH" if inflow >= INFLOW_HIGH else "SOME" if inflow >= INFLOW_SOME else "LOW"
        points += {"HIGH": Decimal(3), "SOME": Decimal("1.5"), "LOW": Decimal(0)}[band]
    liquidity = None
    if score is not None:
        for dimension in score.facts.get("dimensions") or []:
            if dimension.get("dimension") == "LIQUIDITY" and dimension.get("status") == "KNOWN":
                liquidity = dimension.get("band")
    points += {"HIGH": Decimal(1), "MEDIUM": Decimal("0.5")}.get(str(liquidity), Decimal(0))
    excluded = False
    if mint is None or mint.status != "DECODED":
        flags.append("MINT_NOT_READ")
    elif mint.facts.get("mint_authority") or mint.facts.get("freeze_authority"):
        excluded = True
        flags.append("AUTHORITY_PRESENT")
    if view.prior_creator_launches >= SERIAL_CREATOR:
        points -= 1
        flags.append("SERIAL_CREATOR")
    if view.funding.shared_funders:
        points -= Decimal("0.5")
        flags.append("SHARED_FUNDER")
    if not reads or mint is None or mint.status != "DECODED":
        points -= 1
        flags.append("DATA_QUALITY_LOW")
    return {
        "priority": points,
        "inflow_band": band,
        "liquidity_band": liquidity,
        "mayhem": mayhem,
        "excluded": excluded,
        "flags": flags,
    }


def _inactive(index: Index, launch: Launch, at: datetime) -> bool:
    view = index.view(launch, at, KnowledgeMode.STRICT)
    history = market.history(view)
    unchanged = _decimal(history.get("latest_state_age_seconds"))
    age = _decimal(history.get("latest_age_seconds"))
    return (
        unchanged is not None
        and age is not None
        and unchanged >= Decimal(INACTIVE_AFTER.total_seconds())
        and age <= Decimal(INACTIVE_AFTER.total_seconds())
    )


def _explore(policy: Policy, launch: Launch) -> bool:
    value = hashlib.sha256(f"{policy.seed}:{launch.launch_id}".encode()).digest()
    return Decimal(int.from_bytes(value[:4], "big")) / Decimal(2**32) < policy.explore_share


def select(bundle: Bundle, policy: Policy | None = None) -> dict[str, Any]:
    """Replay the policy on the discovery stream: who is followed, for how long, and why."""
    policy = policy or Policy()
    index = Index(bundle)
    launches = sorted(bundle.launches, key=lambda item: (item.first_detected_at, item.launch_id))
    if not launches:
        return {"selected": {}, "budget_minutes": 0, "used_minutes": 0}
    start = launches[0].first_detected_at
    end = launches[-1].first_detected_at
    window = max((end - start).total_seconds(), 1.0)
    budget = Decimal(policy.follows) * Decimal(policy.follow.total_seconds() / 60)
    explore_budget = budget * policy.explore_share
    spent = Decimal(0)
    explored = Decimal(0)
    mayhem_taken = 0
    selected: dict[str, dict[str, Any]] = {}
    reasons: dict[str, int] = {}
    full = Decimal(policy.follow.total_seconds() / 60)
    for launch in launches:
        at = launch.first_detected_at + policy.select_after
        view = index.view(launch, at, KnowledgeMode.STRICT)
        scored = priority(view)
        elapsed = Decimal((launch.first_detected_at - start).total_seconds() / window)
        why = None
        if scored["excluded"]:
            why = "EXCLUDED_RISK"
        elif spent + full > budget:
            why = "BUDGET_EXHAUSTED"
        elif scored["mayhem"]:
            if mayhem_taken < policy.mayhem_quota:
                mayhem_taken += 1
                why = "TAKEN_MAYHEM_QUOTA"
            else:
                why = "MAYHEM_QUOTA_FULL"
        elif scored["priority"] >= policy.tier_a and spent + full <= budget * min(
            Decimal(1), elapsed + policy.burst
        ):
            why = "TAKEN_TIER_A"
        elif spent + full <= budget * elapsed and scored["priority"] > 0:
            why = "TAKEN_PACED"
        elif explored + full <= explore_budget and _explore(policy, launch):
            explored += full
            why = "TAKEN_EXPLORATION"
        else:
            why = "NOT_PRIORITISED"
        reasons[why] = reasons.get(why, 0) + 1
        if not why.startswith("TAKEN"):
            continue
        minutes = full
        released = None
        review = launch.first_detected_at + policy.select_after + policy.review_after
        if why != "TAKEN_MAYHEM_QUOTA":
            later = priority(index.view(launch, review, KnowledgeMode.STRICT))
            if _inactive(index, launch, review):
                released = "INACTIVE"
            elif later["priority"] < policy.release_below and why != "TAKEN_EXPLORATION":
                released = "PRIORITY_FELL"
        if released is not None:
            minutes = Decimal(policy.review_after.total_seconds() / 60)
        spent += minutes
        selected[launch.launch_id] = {
            "how": why,
            "priority": str(scored["priority"]),
            "inflow_band": scored["inflow_band"],
            "mayhem": scored["mayhem"],
            "released": released,
            "minutes": str(minutes),
        }
    return {
        "selected": selected,
        "reasons": dict(sorted(reasons.items())),
        "budget_minutes": str(budget),
        "used_minutes": str(spent),
    }


def baseline(bundle: Bundle) -> set[str]:
    """The launches the recorded run actually followed (depth-runner observations)."""
    return {
        launch.launch_id
        for launch in bundle.launches
        if any(":DEPTH_" in item.source for item in launch.observations)
    }


def _outcomes(bundle: Bundle) -> dict[str, dict[int, Any]]:
    found: dict[str, dict[int, Any]] = {}
    for item in bundle.outcomes:
        if item.status == "MEASURED" and item.measurement is not None:
            found.setdefault(item.launch_id, {})[item.window_seconds] = item.measurement
    return found


def _describe(bundle: Bundle, chosen: set[str], mayhem: set[str]) -> dict[str, Any]:
    outcomes = _outcomes(bundle)
    late = big = measured = 0
    for launch_id in chosen:
        windows = outcomes.get(launch_id, {})
        first, last = windows.get(300), windows.get(1800)
        if first is None or last is None:
            continue
        a, b = _decimal(first.get("end_price")), _decimal(last.get("end_price"))
        change = _decimal((windows.get(900) or {}).get("price_change"))
        if a is None or b is None or a <= 0:
            continue
        measured += 1
        if abs(b / a - 1) >= LATE_MOVE:
            late += 1
        if change is not None and abs(change) >= BIG_MOVE:
            big += 1
    return {
        "followed": len(chosen),
        "mayhem_followed": len(chosen & mayhem),
        "with_measured_outcomes": measured,
        "curve_moved_after_5_min": late,
        "big_move_by_15_min": big,
        "share_moved_after_5_min": None if not measured else round(late / measured, 4),
    }


def compare(bundle: Bundle, policy: Policy | None = None) -> dict[str, Any]:
    """The policy against the recorded selection, on the same budget of follows."""
    recorded = baseline(bundle)
    policy = policy or Policy(follows=len(recorded) or Policy().follows)
    replayed = select(bundle, policy)
    chosen = set(replayed["selected"])
    index = Index(bundle)
    mayhem = {
        launch.launch_id
        for launch in bundle.launches
        if priority(
            index.view(launch, launch.first_detected_at + policy.select_after, KnowledgeMode.STRICT)
        )["mayhem"]
    }
    universe = {launch.launch_id for launch in bundle.launches}
    releases: dict[str, int] = {}
    for item in replayed["selected"].values():
        key = str(item["released"] or "FULL_FOLLOW")
        releases[key] = releases.get(key, 0) + 1
    return {
        "rules": RULES,
        "policy": policy.as_json(),
        "bundle": {"content_sha256": bundle.content_sha256, "launches": len(universe)},
        "recorded_selection": {
            "rule": "first come (+ mayhem targeting where the run did)",
            **_describe(bundle, recorded, mayhem),
            "follow_minutes": len(recorded) * policy.follow.total_seconds() / 60,
        },
        "evidence_selection": {
            **_describe(bundle, chosen, mayhem),
            "follow_minutes": replayed["used_minutes"],
            "budget_minutes": replayed["budget_minutes"],
            "decisions": replayed["reasons"],
            "releases": dict(sorted(releases.items())),
        },
        "all_launches": _describe(bundle, universe, mayhem),
        "overlap_with_recorded": len(chosen & recorded),
        "censoring": {
            "outcome_basis": "curve samples at 300/900/1800 s, measured for every launch",
            "trade_flow_known_for": len(recorded),
            "note": "launches the recorded run did not follow have no trade record; they are "
            "not treated as launches without trades",
            "selection_bias": "both selections see only launches the discovery stream "
            "delivered; outcomes describe curve prices, not realisable results",
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Candidate selection replay")
    parser.add_argument("--bundle", required=True, action="append")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        with network_locked():
            results = {}
            for name in args.bundle:
                bundle = load(Path(name))
                results[bundle.content_sha256[:12]] = compare(bundle)
        path = protected.write(
            store.root(args.out), "selection", {"rules": RULES, "bundles": results}
        )
    except (BundleRefused, store.StoreRefused, protected.OutputRefused, ValueError) as error:
        print(f"SELECTION_REFUSED: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"path": str(path)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
