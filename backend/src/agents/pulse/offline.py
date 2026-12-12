"""PULSE offline: trigger readiness and the measurement window on recorded traces.

PULSE watches a setup's trigger condition on fresh market observations. Offline
it checks, on the recorded curve-read trace, the two things its live policy
(`PULSE_TRIGGER_V1`) decides on: whether a setup exists to watch (it does not,
see VECTOR), and whether the newest observation would be fresh enough to be read
at all (`max_observation_age`). It never fires a trigger without a setup.

Since v2 it also states the time windows it would watch: the observation
cadence of the trace so far and the next outcome-window due times after the
instant (a schedule known in advance, never a measured outcome).
"""

from datetime import timedelta
from typing import Final

from src.agents.pulse.policy import PULSE_TRIGGER_V1
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "pulse.trigger-window-offline-v2"
# The observer's outcome windows after first detection (seconds): a schedule.
WINDOWS: Final = (300, 900, 1800)


def assess(view: CaseView, *, setup_available: bool) -> AgentFinding:
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    newest = reads[-1] if reads else None
    gaps: list[str] = []
    fresh = False
    age = None
    if newest is None:
        gaps.append("NO_MARKET_OBSERVATION")
    else:
        age = view.age(newest)
        fresh = age <= PULSE_TRIGGER_V1.max_observation_age
        if not fresh:
            gaps.append("OBSERVATION_STALE")
    if not setup_available:
        gaps.insert(0, "NO_SETUP_TO_WATCH")
    intervals = [
        (later.known_at - earlier.known_at).total_seconds()
        for earlier, later in zip(reads, reads[1:], strict=False)
    ]
    detected = view.launch.first_detected_at
    upcoming = [
        window for window in WINDOWS if detected + timedelta(seconds=window) > view.decision_at
    ]
    if len(reads) < 2:
        gaps.append("CADENCE_UNKNOWN")
    return AgentFinding(
        role="PULSE",
        capability=CAPABILITY,
        verdict="NOT_TRIGGERED",
        data_gaps=tuple(gaps),
        evidence=() if newest is None else (ref(newest),),
        in_workflow_path=setup_available,
        model="NONE",
        detail={
            "policy": PULSE_TRIGGER_V1.version,
            "observation_age_seconds": None if age is None else round(age.total_seconds(), 3),
            "max_observation_age_seconds": PULSE_TRIGGER_V1.max_observation_age.total_seconds(),
            "observation_fresh": fresh,
            "observations_in_trace": len(reads),
            "cadence_seconds_median": None
            if not intervals
            else sorted(intervals)[len(intervals) // 2],
            "next_windows_seconds": upcoming,
            "next_window_due_in_seconds": None
            if not upcoming
            else round(
                (detected + timedelta(seconds=upcoming[0]) - view.decision_at).total_seconds(), 3
            ),
        },
    )
