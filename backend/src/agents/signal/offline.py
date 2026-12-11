"""SIGNAL offline: social and on-chain flow evidence, honestly absent.

Live, SIGNAL reads a social source and asks a model for a reading. Neither ran
for the recorded Solana launches: no social observation was ever collected, and
the observer recorded no trades (`solana_trades` is empty), so on-chain flow is
not observed either. The capability therefore states both as missing, with the
reason, instead of producing NEUTRAL — an absent signal is not a calm one.
"""

from typing import Final

from src.offline.findings import AgentFinding
from src.offline.pointintime import CaseView

CAPABILITY: Final = "signal.solana-evidence-offline-v1"


def assess(view: CaseView) -> AgentFinding:
    score = view.latest("DISCOVERY_SCORE")
    flow_gaps: list[str] = ["SOCIAL_DATA_NOT_COLLECTED", "ONCHAIN_TRADE_FLOW_NOT_OBSERVED"]
    if score is not None:
        for dimension in score.facts.get("dimensions") or []:
            if (
                dimension.get("dimension") in {"SPEED", "WHALES", "PULSE"}
                and dimension.get("status") == "UNKNOWN"
            ):
                flow_gaps.append(f"SCORE_{dimension['dimension']}_{dimension.get('reason')}")
    return AgentFinding(
        role="SIGNAL",
        capability=CAPABILITY,
        verdict="UNKNOWN",
        data_gaps=tuple(dict.fromkeys(flow_gaps))[:12],
        in_workflow_path=True,
        model="NOT_RUN_OFFLINE",
        detail={"social_source": None, "trades_observed": 0},
    )
