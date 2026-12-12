"""ANCHOR offline: what the curve held, and what cannot be said about execution.

ANCHOR live reads executable quotes. None were recorded for Solana and no quote
source exists, so this capability does not simulate one: it reports the bonding
curve's measured real quote reserves (SOL, from our own read) as a liquidity
fact, and states quote, slippage, fees and position size as UNKNOWN. In the
workflow ANCHOR runs only after a trigger, which no case reaches.

Since v2 it adds an analytical size check (`src.offline.evidence.size_check`):
what a constant-product curve with the read's virtual reserves would give for
fixed reference sizes. A model, labelled so: no quote, no proposed size, fees
and slippage beyond the curve stay UNKNOWN, and the verdict stays QUOTE_UNKNOWN.
"""

from decimal import Decimal, InvalidOperation
from typing import Final

from src.agents.anchor.policy import ANCHOR_EXECUTION_V1
from src.offline import evidence as depth
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "anchor.liquidity-offline-v2"
LAMPORTS_PER_SOL: Final = Decimal(1_000_000_000)


def assess(view: CaseView, *, triggered: bool) -> AgentFinding:
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    newest = reads[-1] if reads else None
    reserves: Decimal | None = None
    if newest is not None:
        try:
            reserves = Decimal(str(newest.facts.get("real_quote_reserves"))) / LAMPORTS_PER_SOL
        except InvalidOperation:
            reserves = None
    gaps = [
        "NO_EXECUTABLE_QUOTE_SOURCE",
        "SLIPPAGE_UNKNOWN",
        "FEES_UNKNOWN",
        "LIQUIDITY_USD_UNKNOWN",
    ]
    if newest is None:
        gaps.insert(0, "NO_CURVE_READ")
    return AgentFinding(
        role="ANCHOR",
        capability=CAPABILITY,
        verdict="QUOTE_UNKNOWN",
        data_gaps=tuple(gaps),
        evidence=() if newest is None else (ref(newest),),
        in_workflow_path=triggered,
        model="NONE",
        detail={
            "policy": ANCHOR_EXECUTION_V1.version,
            "curve_real_quote_reserves_sol": None if reserves is None else str(reserves),
            "curve_complete": None if newest is None else newest.facts.get("complete"),
            "read_age_seconds": None
            if newest is None
            else round(view.age(newest).total_seconds(), 3),
            "position_size": None,
            "analytical_size_check": depth.size_check(view),
        },
    )
