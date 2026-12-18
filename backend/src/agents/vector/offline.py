"""VECTOR offline: a market history on one price basis, and an analytical setup when it holds.

VECTOR's live sufficiency gate (`src/agents/vector/sufficiency.py`) needs a
USD-per-base-unit history of closed one-hour bars. A Solana bonding curve is
quoted in SOL and no SOL/USD rate was recorded, so that gate cannot be met and
is not pretended to be: it is recorded as not applied (`live_gate`).

Up to v2 this capability stopped there, with `MARKET_HISTORY_PRICE_BASIS_MISMATCH`
on every case. The cause was the comparison with the USD gate, not the data:
trades and curve reads both carry the curve's virtual reserves, so both give the
curve's marginal price in one basis (`src.offline.market`). Since v3 VECTOR
builds the point-in-time history from both and judges it by its own SOL-basis
rules (`SETUP_RULES`), fixed before any outcome was read:

Sufficiency, all required:

- at least one curve state, observed over at least `MIN_SPAN` (from the first
  state to the newest read or trade confirming the current one): a market that
  did not move over that span is evidence of no setup, not of missing data;
- the newest state known at most `MAX_LATEST_AGE` before the instant (PULSE's
  own freshness bound: a setup on an older price describes no current market);
- trade coverage COMPLETE or NET_FLOW_ONLY, with its horizon at most
  `MAX_FLOW_LAG` behind the instant: between curve reads the path is otherwise
  unknown, and a crash between two reads would be invisible. Since v5 also
  SECTION_COMPLETE (a complete observation section that began after
  detection, `market.FLOW_SECTION_COMPLETE`): the setup is then judged on the
  section alone, its flow counts are the section's, and the history before
  it stays UNKNOWN (`history_before_observation`), never assumed.

An analytical BREAKOUT_LONG setup, all required on a sufficient history:

- at least `MIN_PRICE_STATES` distinct states, so a "move" is more than one or
  two prints;
- rise first to last state of at least `MIN_RISE`;
- last state at least `NEAR_HIGH` of the history's high;
- deepest drawdown no worse than `MAX_DRAWDOWN`;
- net SOL into the curve positive, at least `MIN_BUYERS` distinct buyers, no
  creator sale seen, and the curve not complete.

Its trigger level is the history's high (PRICE_GTE), its invalidation the
lowest of the last five states, valid for `SETUP_VALIDITY`. The setup is
analytical: it is not filed as TRADE_SETUP evidence, because the workflow's
setup contract prices in USD, and it carries no size and no order. Anything
short of sufficiency is INSUFFICIENT_MARKET_HISTORY; a sufficient history that
fails a setup rule is NO_SETUP, with every failed rule named.

v2 of the setup rules (curve model v2) adds one rule: on a curve that moves
its virtual reserves beyond its trades (`is_mayhem_mode` read, or a reserve
adjustment observed on a trade) the price path is not a path of trading, so a
rise on it is no breakout (`SETUP_PRICE_PATH_RESERVE_ADJUSTED`). The other
thresholds are unchanged.
"""

from datetime import timedelta
from decimal import Decimal
from typing import Any, Final

from src.agents.pulse.policy import PULSE_TRIGGER_V1
from src.agents.vector.policy import VECTOR_SETUP_V1
from src.offline import evidence as depth
from src.offline import flowscore, market
from src.offline.evidence import trade_events
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "vector.solana-setup-offline-v5"
SETUP_RULES: Final = "vector-solana-curve-setup-v2"
LIVE_GATE_BASIS: Final = "USD_PER_BASE_UNIT"
MIN_PRICE_STATES: Final = 5
MIN_SPAN: Final = timedelta(seconds=120)
MAX_LATEST_AGE: Final = PULSE_TRIGGER_V1.max_observation_age
MAX_FLOW_LAG: Final = timedelta(seconds=120)
MIN_RISE: Final = Decimal("0.10")
NEAR_HIGH: Final = Decimal("0.90")
MAX_DRAWDOWN: Final = Decimal("-0.30")
MIN_BUYERS: Final = 3
INVALIDATION_STATES: Final = 5
SETUP_VALIDITY: Final = timedelta(seconds=300)
SETUP_LABEL: Final = (
    "ANALYTICAL setup in SOL per token: not filed as TRADE_SETUP evidence (the "
    "workflow's setup contract prices in USD and no SOL/USD rate exists); no size, "
    "no order, never executable"
)


def _sufficiency(view: CaseView, history: dict[str, Any], cover: dict[str, Any]) -> list[str]:
    gaps: list[str] = []
    if int(history.get("states") or 0) < 1:
        gaps.append("MARKET_HISTORY_NO_STATE")
    if float(history.get("observed_span_seconds") or 0) < MIN_SPAN.total_seconds():
        gaps.append("MARKET_HISTORY_TOO_SHORT")
    age = history.get("latest_age_seconds")
    if age is None or float(age) > MAX_LATEST_AGE.total_seconds():
        gaps.append("MARKET_HISTORY_STALE")
    status = cover["status"]
    if status not in {market.FLOW_COMPLETE, market.FLOW_NET_ONLY, market.FLOW_SECTION_COMPLETE}:
        gaps.append(f"MARKET_PATH_COVERAGE_{status}")
    elif float(cover.get("horizon_lag_seconds") or 0) > MAX_FLOW_LAG.total_seconds():
        gaps.append("MARKET_PATH_HORIZON_LAG")
    return gaps


def _setup(view: CaseView, history: dict[str, Any], flow: dict[str, Any]) -> tuple[list[str], Any]:
    failed: list[str] = []
    if int(history["states"]) < MIN_PRICE_STATES:
        failed.append("SETUP_TOO_FEW_STATES")
    if Decimal(str(history["price_change"])) < MIN_RISE:
        failed.append("SETUP_RISE_BELOW_MIN")
    if Decimal(str(history["last_to_high"])) < NEAR_HIGH:
        failed.append("SETUP_NOT_NEAR_HIGH")
    if Decimal(str(history["max_drawdown"])) < MAX_DRAWDOWN:
        failed.append("SETUP_DRAWDOWN_TOO_DEEP")
    components = flow["components"]
    if components["net_flow"].get("band") != "POSITIVE":
        failed.append("SETUP_NET_FLOW_NOT_POSITIVE")
    events, _, _ = trade_events(view)
    buyers = {
        e.facts.get("trader")
        for e in events
        if e.facts.get("side") == "BUY" and isinstance(e.facts.get("trader"), str)
    }
    if len(buyers) < MIN_BUYERS:
        failed.append("SETUP_FEW_BUYERS")
    if components["creator"].get("band") == "CREATOR_SOLD":
        failed.append("SETUP_CREATOR_SOLD")
    curve = view.latest("CURVE_READ")
    if curve is not None and curve.facts.get("complete") is True:
        failed.append("SETUP_CURVE_COMPLETE")
    model = market.curve_model_check(view)
    if (
        model.get("status") == market.MODEL_ADJUSTED
        or model.get("curve_variant") == market.VARIANT_MAYHEM
    ):
        failed.append("SETUP_PRICE_PATH_RESERVE_ADJUSTED")
    if failed:
        return failed, None
    states = market.points(view)
    level = max(p.price for p in states)
    invalidation = min(p.price for p in states[-INVALIDATION_STATES:])
    places = market.decimals(view)

    def shown(price: Decimal) -> str | None:
        return None if places is None else str(market.sol_per_token(price, places))

    return [], {
        "rules": SETUP_RULES,
        "kind": "BREAKOUT_LONG",
        "trigger": "PRICE_GTE",
        "level_raw": str(level),
        "invalidation_raw": str(invalidation),
        "level": shown(level),
        "invalidation": shown(invalidation),
        "price_unit": market.RAW_UNIT,
        "normalized_unit": None if places is None else market.SOL_UNIT,
        "as_of": view.decision_at.isoformat(),
        "valid_until": (view.decision_at + SETUP_VALIDITY).isoformat(),
        "buyers": len(buyers),
        "filed_as_trade_setup": False,
        "size": None,
        "label": SETUP_LABEL,
    }


def assess(view: CaseView) -> AgentFinding:
    history = market.history(view)
    cover = market.coverage(view)
    creator = None if view.creator is None else view.creator.address
    flow = flowscore.assess(view, creator=creator)
    path = depth.curve_path(view)
    gaps = _sufficiency(view, history, cover)
    reasons: list[str] = []
    setup = None
    if not gaps:
        failed, setup = _setup(view, history, flow)
        reasons.extend(failed)
        verdict = "ANALYTICAL_SETUP" if setup is not None else "NO_SETUP"
        if setup is not None:
            reasons.append("SETUP_BREAKOUT_LONG_ANALYTICAL")
    else:
        verdict = "INSUFFICIENT_MARKET_HISTORY"
    if not view.all("TRADE"):
        gaps.append("NO_TRADES_OBSERVED")
    gaps.extend(history.get("gaps", []))
    gaps.extend(path.get("gaps", []))
    if path.get("acceleration"):
        reasons.append(f"PRICE_PATH_{path['acceleration']}")
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    trades = list(view.all("TRADE"))
    refs = sorted([*reads[-4:], *trades[-4:]], key=lambda item: item.known_at)
    return AgentFinding(
        role="VECTOR",
        capability=CAPABILITY,
        verdict=verdict,
        reason_codes=tuple(dict.fromkeys(reasons)),
        data_gaps=tuple(dict.fromkeys(gaps)),
        evidence=tuple(ref(item) for item in refs),
        in_workflow_path=True,
        model="NOT_RUN_OFFLINE",
        detail={
            "setup_rules": SETUP_RULES,
            "curve_variant": market.curve_variant(view)["variant"],
            "market_history": history,
            "flow_coverage": cover,
            "setup": setup,
            "setup_proposed": False,
            "analytical_setup": setup is not None,
            "live_gate": {
                "required_basis": LIVE_GATE_BASIS,
                "min_closed_bars": VECTOR_SETUP_V1.min_closed_bars,
                "timeframe": VECTOR_SETUP_V1.history_timeframe,
                "status": "NOT_APPLIED",
                "reason": "a SOL-quoted curve with no recorded SOL/USD rate; "
                "the offline Solana rules work in SOL per token",
            },
            "price_path": path,
        },
    )
