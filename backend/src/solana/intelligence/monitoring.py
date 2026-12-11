"""Monitoring: coverage of a finished run, and an offline adaptive-monitoring replay.

Two parts, both read-only and offline:

`coverage` reports what a run measured, what it left PENDING (and whether the
window was still measurable inside the run), its stop reason, its window and
drain timeline, and its diagnostics.

`replay` tries an adaptive monitoring policy (V1) against a recorded run: it
walks the run's passes over the launches the run actually discovered and
decides, per pass, which curves to read (tiers DUE, HOT, WARM, COLD), which
holder reads to take and what that costs under the expected-credit model,
within the run's credit rate cap. Nothing is sent to any provider; the result
is a SIMULATION next to the recorded numbers, never a measurement. Its purpose
is to show, before any future approved run, where the same budget would buy
more coverage (e.g. due outcome windows) and where it would buy less.
"""

from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from math import ceil
from typing import Any, Final
from uuid import UUID

from src.solana.discovery.store import LaunchRecord
from src.solana.intelligence.dataset import Dataset, QualityRow, Window
from src.solana.intelligence.runs import RunWindow, aware
from src.solana.live.costs import (
    HELIUS_EXPECTED_CREDITS,
    MAX_MULTIPLE_ACCOUNTS,
    MAX_SIGNATURE_STATUSES,
)

POLICY_VERSION: Final = "adaptive-v1"


@dataclass(frozen=True)
class Policy:
    pass_seconds: int = 30
    hot_age_seconds: int = 300
    warm_age_seconds: int = 1_800
    warm_every_passes: int = 4
    holders_at_age_seconds: int = 300
    max_holders_per_pass: int = 2
    credit_cap: int = 100
    credit_cap_seconds: int = 300

    def __post_init__(self) -> None:
        if min(asdict(self).values()) <= 0 or self.hot_age_seconds > self.warm_age_seconds:
            raise ValueError("Policy values must be positive and HOT must end before WARM")


def _credit(method: str) -> int:
    cost, _ = HELIUS_EXPECTED_CREDITS[method]
    assert cost is not None
    return cost


def window_class(
    stored: str, quality: dict[str, Any] | None, due_at: datetime, end: datetime
) -> str:
    """One display class per outcome window (German labels live in the UI).

    MEASURED_COMPARABLE / MEASURED_NOT_COMPARABLE need a stored quality row;
    a measured window without one (a historical run) is MEASURED_NO_DQ_RECORD.
    PENDING splits into DUE_AFTER_RUN (not measurable without a new run) and
    PENDING_OVERDUE (due inside the run, yet never measured: a coverage gap).
    """
    if stored == "MEASURED":
        if quality is None:
            return "MEASURED_NO_DQ_RECORD"
        return "MEASURED_COMPARABLE" if quality.get("comparable") else "MEASURED_NOT_COMPARABLE"
    if stored == "PENDING":
        return "DUE_AFTER_RUN" if due_at > end else "PENDING_OVERDUE"
    return stored  # CURVE_CLOSED, NO_REFERENCE, INCOMPLETE_OBSERVATION, …


def window_classes(
    windows: Sequence[Window],
    quality: Sequence[QualityRow],
    owner: dict[UUID, RunWindow | None],
) -> dict[str, dict[str, int]]:
    rows = {(q.launch_id, q.window_seconds): q.values for q in quality}
    result: dict[str, Counter[str]] = {}
    for item in windows:
        run = owner.get(item.launch_id)
        end = run.end if run is not None else item.due_at
        found = window_class(
            item.status, rows.get((item.launch_id, item.window_seconds)), item.due_at, end
        )
        result.setdefault(str(item.window_seconds), Counter())[found] += 1
    return {
        key: dict(sorted(value.items()))
        for key, value in sorted(result.items(), key=lambda i: int(i[0]))
    }


def run_timeline(run: RunWindow) -> dict[str, Any]:
    window = run.stats.get("window") or {}
    keys = (
        "started_at",
        "window_end_at",
        "provider_deadline_at",
        "last_helius_request_at",
        "last_pumpportal_frame_at",
        "halted_at",
        "drain_started_at",
        "socket_closed_at",
        "tasks_drained_at",
        "drain_deadline_at",
        "stopped_at",
    )
    return {
        "phases": {key: window.get(key) for key in keys if key in window},
        "approved_seconds": window.get("approved_seconds"),
        "local_drain_seconds": window.get("local_drain_seconds"),
        "local_drain_limit_seconds": window.get("local_drain_limit_seconds"),
        "helius_requests_after_window": window.get("helius_requests_after_window"),
        "helius_in_flight": window.get("helius_in_flight"),
        "recorded": bool(window),
        "note": None if window else "This run recorded no window timeline (older observer).",
    }


def coverage(dataset: Dataset, run: RunWindow, launches: Sequence[LaunchRecord]) -> dict[str, Any]:
    ids = {record.id for record in launches}
    stats = run.stats
    holders = {s.launch_id for s in dataset.snapshots if s.kind == "HOLDERS" and s.launch_id in ids}
    reads = [len(dataset.curve_reads.get(launch_id, [])) for launch_id in ids]
    finality = Counter(dataset.finality.get(launch_id, "UNCHECKED") for launch_id in ids)
    samples = stats.get("diagnostic_samples") or {}
    guard = stats.get("helius_guard") or stats.get("budget") or {}
    return {
        "run": run.as_json(),
        "stop_reason": run.stop_reason,
        "timeline": run_timeline(run),
        "launches": len(ids),
        "curve_reads": {
            "total": sum(reads),
            "launches_without_read": sum(1 for count in reads if count == 0),
            "max_per_launch": max(reads, default=0),
        },
        "holder_reads": {
            "launches_read": len(holders),
            "launches_not_read": len(ids) - len(holders),
        },
        "finality": dict(sorted(finality.items())),
        "creation_time_unknown": sum(1 for r in launches if r.created_at is None),
        "gaps": stats.get("gaps", []),
        "reconnects": (stats.get("discovery_guard") or stats.get("budget") or {}).get("reconnects"),
        "provider_errors": guard.get("provider_errors", {}),
        "passes": len(stats.get("passes", [])),
        "diagnostics": {
            "kept_by_class": samples.get("kept_by_class", {}),
            "dropped_by_class": samples.get("dropped_by_class", {}),
            "bounds": samples.get("bounds"),
            "recorded": bool(samples),
        },
        "coverage_note": stats.get("coverage_note"),
    }


@dataclass
class _Launch:
    record: LaunchRecord
    detected: datetime
    due: list[datetime]
    holders_taken: bool = False


def replay(
    run: RunWindow,
    launches: Sequence[LaunchRecord],
    windows: Sequence[Window],
    *,
    policy: Policy | None = None,
    review_ids: set[UUID] | None = None,
    recorded: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Walk the run's passes and apply the policy; see the module docstring."""
    policy = policy or Policy()
    start, end = run.scope_start, run.end
    by_launch: dict[UUID, list[datetime]] = {}
    for due_window in windows:
        if due_window.due_at <= end:
            by_launch.setdefault(due_window.launch_id, []).append(due_window.due_at)
    tracked = sorted(
        (_Launch(r, aware(r.first_detected_at), sorted(by_launch.get(r.id, []))) for r in launches),
        key=lambda item: item.detected,
    )
    step = timedelta(seconds=policy.pass_seconds)
    rate: deque[tuple[datetime, int]] = deque()
    totals: Counter[str] = Counter()
    timeline: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    due_total = sum(len(item.due) for item in tracked)
    due_covered = 0
    previous = start
    moment = start + step
    index = 0
    while moment <= end + step:
        if moment > end:
            moment = end
        active = [item for item in tracked if item.detected <= moment]
        new = [item for item in active if previous < item.detected <= moment]
        tiers: dict[str, list[_Launch]] = {"DUE": [], "HOT": [], "WARM": [], "COLD": []}
        for item in active:
            age = (moment - item.detected).total_seconds()
            if any(previous < due <= moment for due in item.due):
                tiers["DUE"].append(item)
            elif age <= policy.hot_age_seconds or (review_ids and item.record.id in review_ids):
                tiers["HOT"].append(item)
            elif age <= policy.warm_age_seconds:
                tiers["WARM"].append(item)
            else:
                tiers["COLD"].append(item)
        warm = [item for item in tiers["WARM"] if index % policy.warm_every_passes == 0]
        while rate and (moment - rate[0][0]).total_seconds() >= policy.credit_cap_seconds:
            rate.popleft()
        room = policy.credit_cap - sum(credits for _, credits in rate)

        def cost(accounts: int, statuses: int, holders: int) -> int:
            return (
                ceil(accounts / MAX_MULTIPLE_ACCOUNTS) * _credit("getMultipleAccounts")
                + ceil(statuses / MAX_SIGNATURE_STATUSES) * _credit("getSignatureStatuses")
                + holders * _credit("getTokenLargestAccounts")
            )

        due_now = tiers["DUE"]
        hot = tiers["HOT"]
        holders = [
            item
            for item in active
            if not item.holders_taken
            and (moment - item.detected).total_seconds() >= policy.holders_at_age_seconds
        ][: policy.max_holders_per_pass]
        degraded: list[str] = []
        planned = cost(len(due_now) + len(hot) + len(warm) + len(new), len(new), len(holders))
        if planned > room and warm:
            warm, degraded = [], [*degraded, "WARM_SKIPPED"]
            planned = cost(len(due_now) + len(hot) + len(new), len(new), len(holders))
        if planned > room and holders:
            holders, degraded = [], [*degraded, "HOLDERS_SKIPPED"]
            planned = cost(len(due_now) + len(hot) + len(new), len(new), 0)
        if planned > room and hot:
            hot, degraded = [], [*degraded, "HOT_SKIPPED"]
            planned = cost(len(due_now) + len(new), len(new), 0)
        if planned > room:
            degraded.append("RATE_CAP_PASS_SKIPPED")
            due_now, new, planned = [], [], 0
        for item in holders:
            item.holders_taken = True
        due_covered += sum(
            sum(1 for due in item.due if previous < due <= moment) for item in due_now
        )
        if planned:
            rate.append((moment, planned))
        totals["credits"] += planned
        totals["curve_reads"] += len(due_now) + len(hot) + len(warm)
        totals["holder_reads"] += len(holders)
        totals["passes"] += 1
        for name in degraded:
            totals[name] += 1
        timeline.append(
            {
                "at": moment.isoformat(),
                "credits": planned,
                "due": len(due_now),
                "hot": len(hot),
                "warm": len(warm),
                "cold": len(tiers["COLD"]),
                "holders": len(holders),
                "degraded": degraded,
            }
        )
        if (degraded or due_now) and len(decisions) < 25:
            decisions.append(
                {
                    "at": moment.isoformat(),
                    "read": {"due": len(due_now), "hot": len(hot), "warm": len(warm)},
                    "credits": planned,
                    "room": room,
                    "degraded": degraded,
                    "why": "Due outcome windows are read first; WARM, holder and HOT reads "
                    "give way, in this order, when the trailing credit window is full.",
                }
            )
        if moment == end:
            break
        previous, moment, index = moment, moment + step, index + 1
    hours = max((end - start).total_seconds() / 3600, 1e-9)
    return {
        "kind": "SIMULATION",
        "policy_version": POLICY_VERSION,
        "policy": asdict(policy),
        "run": run.as_json(),
        "launches": len(tracked),
        "simulated": {
            "credits": totals["credits"],
            "credits_per_hour": round(totals["credits"] / hours, 1),
            "curve_reads": totals["curve_reads"],
            "holder_reads": totals["holder_reads"],
            "passes": totals["passes"],
            "due_windows_in_run": due_total,
            "due_windows_read_on_time": due_covered,
            "degraded_passes": {
                name: totals[name]
                for name in (
                    "WARM_SKIPPED",
                    "HOLDERS_SKIPPED",
                    "HOT_SKIPPED",
                    "RATE_CAP_PASS_SKIPPED",
                )
            },
        },
        "recorded": recorded,
        "timeline": timeline,
        "decisions": decisions,
        "cost_basis": "EXPECTED credits per method (src.solana.live.costs); "
        "the ledger reserves getTransaction at 10, not used by this policy",
        "note": "Offline simulation over recorded launches; no provider was called and "
        "nothing was measured. Recorded values are shown next to it for comparison.",
    }


def recorded_numbers(
    dataset: Dataset, run: RunWindow, launches: Sequence[LaunchRecord], windows: Sequence[Window]
) -> dict[str, Any]:
    ids = {record.id for record in launches}
    run_row = next(
        (
            row
            for row in dataset.budgets
            if row["provider"] == "HELIUS_FREE"
            and row["period"] == "RUN"
            and row["period_start"] == run.approval_key
        ),
        None,
    )
    due_in_run = [w for w in windows if w.launch_id in ids and w.due_at <= run.end]
    holders = {s.launch_id for s in dataset.snapshots if s.kind == "HOLDERS" and s.launch_id in ids}
    return {
        "credits_reserved": run_row["credits_used"] if run_row else None,
        "requests": run_row["requests"] if run_row else None,
        "by_method": run_row["by_method"] if run_row else None,
        "curve_reads": sum(
            1
            for launch_id in ids
            for at in dataset.curve_reads.get(launch_id, [])
            if run.scope_start <= at <= run.end
        ),
        "holder_reads": len(holders),
        "due_windows_in_run": len(due_in_run),
        "due_windows_measured": sum(1 for w in due_in_run if w.status == "MEASURED"),
    }


__all__ = [
    "POLICY_VERSION",
    "Policy",
    "coverage",
    "recorded_numbers",
    "replay",
    "run_timeline",
    "window_class",
    "window_classes",
]
