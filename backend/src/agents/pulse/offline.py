"""PULSE offline: trigger readiness and the measurement window on recorded traces.

PULSE watches a setup's trigger condition on fresh market observations. Offline
it checks, on the recorded curve-read trace, the two things its live policy
(`PULSE_TRIGGER_V1`) decides on: whether a setup exists to watch (it does not,
see VECTOR), and whether the newest observation would be fresh enough to be read
at all (`max_observation_age`). It never fires a trigger without a setup.
"""

from typing import Final

from src.agents.pulse.policy import PULSE_TRIGGER_V1
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "pulse.trigger-window-offline-v1"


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
        },
    )
