"""SIGNAL offline: social and on-chain flow evidence, honestly absent.

Live, SIGNAL reads a social source and asks a model for a reading. Neither ran
for the recorded Solana launches: no social observation was ever collected, and
the observer recorded no trades (`solana_trades` is empty), so on-chain flow is
not observed either. The capability therefore states both as missing, with the
reason, instead of producing NEUTRAL — an absent signal is not a calm one.

Since v2 the on-chain side reads what exists at the instant: captured trades
(when a future collection records them) and otherwise the DERIVED net SOL flow
into the curve between our own reads. That is flow evidence, not sentiment;
without a social source the verdict stays UNKNOWN.
"""

from typing import Final

from src.offline import evidence as depth
from src.offline.findings import AgentFinding
from src.offline.pointintime import CaseView

CAPABILITY: Final = "signal.solana-evidence-offline-v2"


def assess(view: CaseView) -> AgentFinding:
    score = view.latest("DISCOVERY_SCORE")
    flow = depth.trade_flow(view, creator=None if view.creator is None else view.creator.address)
    path = depth.curve_path(view)
    flow_gaps: list[str] = ["SOCIAL_DATA_NOT_COLLECTED"]
    if not flow.get("available"):
        flow_gaps.append("ONCHAIN_TRADE_FLOW_NOT_OBSERVED")
    elif not flow.get("complete"):
        flow_gaps.append("ONCHAIN_TRADE_FLOW_INCOMPLETE")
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
        detail={
            "social_source": None,
            "trades_observed": flow.get("trades", 0),
            "trade_flow": flow,
            "curve_net_inflow_sol": path.get("net_quote_inflow_sol"),
            "curve_flow_basis": path.get("net_inflow_basis"),
        },
    )
