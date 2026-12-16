"""The analytical layer: what each of the ten roles can judge, apart from any trade release.

The operational findings (`src/agents/*/offline.py`) answer the workflow's
questions: may a setup be filed, is a trigger evidence, is the case clear.
Their "usable" counts (`pipeline.USABLE`) stayed low on LIVE04/LIVE05 mostly
because those questions need evidence that does not exist offline (a USD
setup contract, an executable quote, social data). Many narrower questions
*can* be answered from the evidence that does exist: who traded, how the
curve moved, which risks are evidenced and which are only unknown.

This module answers those, per role, in one shape:

- `status`: ASSESSED or ABSTAINED. An abstention names what is missing; it
  is the correct answer when evidence is missing, never a failure.
- `judgement`: a code from a fixed vocabulary; `basis` says how complete the
  evidence was (TOTAL, LOWER_BOUND, CURVE_MEASURED, PARTIAL, ...).
- `risks` (evidenced) and `uncertainties` (unknown) are kept apart.
- `direction`: SUPPORTIVE, ADVERSE or NEUTRAL, for FUSE's weighing only.
- `trade_release`: always NOT_GRANTED. An analytical judgement is not an
  approval; nothing here is filed as workflow evidence, so the workflow,
  COMMANDER's operational decision and SENTINEL see exactly what they saw
  before (pinned by tests and by the cohort comparison).

All rules are fixed in code before any outcome is read; thresholds reuse the
operational ones where one exists. Freshness: a judgement about the *current*
market (VECTOR, PULSE, ANCHOR) needs the newest state within PULSE's
`max_observation_age`, the rule VECTOR's setups already follow; it is not
relaxed here. Mayhem-mode curves move their reserves beyond their trades:
their price path is not a trading path, so VECTOR abstains on it and ANCHOR
gives the entry side only.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from src.agents.pulse.policy import PULSE_TRIGGER_V1
from src.offline import market
from src.offline.contract import Observation
from src.offline.evidence import trade_events
from src.offline.findings import AgentFinding
from src.offline.pointintime import CaseView
from src.offline.protected import digest

# v3 (RH-TRADE-FLOW-RECOVERY-01): SIGNAL's CREATOR_ONLY_ACTIVITY only on
# complete or net-zero coverage; on partial coverage it abstains.
ANALYSIS_VERSION: Final = "agent-analysis-v3"
ROLES: Final = (
    "ORBIT",
    "ATLAS",
    "SIGNAL",
    "VECTOR",
    "PULSE",
    "ANCHOR",
    "FUSE",
    "COMMANDER",
    "SENTINEL",
    "LEDGER",
)
# Roles whose ASSESSED share is an analytical capability (SENTINEL and LEDGER
# record gates and provenance; they do not judge).
JUDGING: Final = ROLES[:8]
FRESH: Final = PULSE_TRIGGER_V1.max_observation_age
MIN_OBSERVED: Final = timedelta(seconds=120)
BROAD_BUYERS: Final = 5
RISE: Final = Decimal("0.10")
NEAR_HIGH: Final = Decimal("0.90")
FADED: Final = Decimal("0.70")
ROUND_TRIP_WITHIN: Final = timedelta(seconds=30)
DOMINANT_SHARE: Final = Decimal("0.5")
DOMINANT_MIN_TRADES: Final = 4
IDENTICAL_AMOUNT_WALLETS: Final = 3
ORGANIC_SPREAD: Final = timedelta(seconds=60)
BASIS_WEIGHT: Final = {
    "TOTAL": Decimal(1),
    "MEASURED": Decimal(1),
    "CURVE_MEASURED": Decimal("0.75"),
    "LOWER_BOUND": Decimal("0.5"),
    "PARTIAL": Decimal("0.5"),
    "STATES_ONLY": Decimal("0.5"),
}
NOT_GRANTED: Final = "NOT_GRANTED"
LAMPORTS: Final = Decimal(1_000_000_000)


def _out(
    role: str,
    status: str,
    judgement: str,
    *,
    basis: str | None = None,
    direction: str = "NEUTRAL",
    available: list[str] | None = None,
    missing: list[str] | None = None,
    risks: list[str] | None = None,
    uncertainties: list[str] | None = None,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "role": role,
        "status": status,
        "judgement": judgement,
        "basis": basis,
        "direction": direction if status == "ASSESSED" else "NONE",
        "evidence_available": sorted(set(available or [])),
        "evidence_missing": sorted(set(missing or [])),
        "risks": list(dict.fromkeys(risks or [])),
        "uncertainties": list(dict.fromkeys(uncertainties or [])),
        "facts": facts or {},
        "trade_release": NOT_GRANTED,
    }


def _abstain(role: str, reason: str, **kwargs: Any) -> dict[str, Any]:
    return _out(role, "ABSTAINED", reason, **kwargs)


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except ArithmeticError:
        return None


def _reads(view: CaseView) -> list[Any]:
    return [item for item in view.all("CURVE_READ") if item.status == "DECODED"]


def _when(item: Any) -> datetime:
    value: datetime = item.event_time or item.known_at
    return value


# ------------------------------------------------------------------ ORBIT


def orbit(view: CaseView) -> dict[str, Any]:
    """Candidate activity from trade flow and from the curve's real reserves."""
    events, _, _ = trade_events(view)
    cover = market.coverage(view)
    status = cover["status"]
    reads = _reads(view)
    creator = None if view.creator is None else view.creator.address
    if not reads and not events:
        return _abstain("ORBIT", "NO_MARKET_EVIDENCE", missing=["CURVE_READ", "TRADE_FLOW"])
    available = ["CURVE_READ"] if reads else []
    missing: list[str] = []
    if events:
        available.append("TRADE_FLOW")
    if status not in {market.FLOW_COMPLETE, market.FLOW_NET_ONLY}:
        missing.append(f"TRADE_FLOW_{status}")
    buyers = {
        e.facts.get("trader")
        for e in events
        if e.facts.get("side") == "BUY" and e.facts.get("trader") != creator
    }
    first_real = None if not reads else _decimal(reads[0].facts.get("real_quote_reserves"))
    last_real = None if not reads else _decimal(reads[-1].facts.get("real_quote_reserves"))
    span = timedelta(0) if len(reads) < 2 else reads[-1].known_at - reads[0].known_at
    net = None if first_real is None or last_real is None else last_real - first_real
    history = market.history(view)
    unchanged_for = _decimal(history.get("latest_state_age_seconds"))
    latest_age = _decimal(history.get("latest_age_seconds"))
    claim = view.latest("NEW_TOKEN_CLAIM")
    initial = None if claim is None else _decimal(claim.facts.get("sol_amount"))
    early = (
        None
        if initial is None or first_real is None
        else (first_real - initial * LAMPORTS) / LAMPORTS
    )
    facts = {
        "non_creator_buyers_seen": len(buyers),
        "trades_seen": len(events),
        "flow_coverage": status,
        "curve_net_inflow_sol": None if net is None else str(net / LAMPORTS),
        "curve_observed_seconds": span.total_seconds(),
        "inflow_beyond_initial_buy_at_first_read_sol": None if early is None else str(early),
        "inflow_basis": "MEASURED real reserves; initial buy PROVIDER_STATED",
    }
    complete = status in {market.FLOW_COMPLETE, market.FLOW_NET_ONLY}
    if events and complete and not buyers and all(e.facts.get("trader") == creator for e in events):
        return _out(
            "ORBIT",
            "ASSESSED",
            "CREATOR_ONLY_ACTIVITY",
            basis="TOTAL",
            direction="ADVERSE",
            available=available,
            missing=missing,
            facts=facts,
        )
    if len(buyers) >= BROAD_BUYERS:
        return _out(
            "ORBIT",
            "ASSESSED",
            "BROAD_PARTICIPATION",
            basis="TOTAL" if status == market.FLOW_COMPLETE else "LOWER_BOUND",
            direction="SUPPORTIVE",
            available=available,
            missing=missing,
            facts=facts,
        )
    if net is not None and net < 0 and span >= MIN_OBSERVED:
        return _out(
            "ORBIT",
            "ASSESSED",
            "NET_OUTFLOW",
            basis="CURVE_MEASURED",
            direction="ADVERSE",
            available=available,
            missing=missing,
            facts=facts,
        )
    if (
        unchanged_for is not None
        and latest_age is not None
        and unchanged_for >= Decimal(MIN_OBSERVED.total_seconds())
        and latest_age <= Decimal(FRESH.total_seconds())
    ):
        return _out(
            "ORBIT",
            "ASSESSED",
            "INACTIVE",
            basis="CURVE_MEASURED",
            direction="ADVERSE",
            available=available,
            missing=missing,
            facts=facts,
        )
    if status == market.FLOW_COMPLETE and buyers:
        return _out(
            "ORBIT",
            "ASSESSED",
            "NARROW_PARTICIPATION",
            basis="TOTAL",
            direction="NEUTRAL",
            available=available,
            missing=missing,
            facts=facts,
        )
    if net is not None and net > 0 and span >= MIN_OBSERVED:
        return _out(
            "ORBIT",
            "ASSESSED",
            "NET_INFLOW",
            basis="CURVE_MEASURED",
            direction="NEUTRAL",
            available=available,
            missing=missing,
            uncertainties=["INFLOW_NOT_ATTRIBUTED_TO_TRADERS"] if not complete else [],
            facts=facts,
        )
    return _abstain(
        "ORBIT",
        "INSUFFICIENT_ACTIVITY_EVIDENCE",
        available=available,
        missing=[*missing, "OBSERVATION_SHORTER_THAN_120S"] if span < MIN_OBSERVED else missing,
        facts=facts,
    )


# ------------------------------------------------------------------ SIGNAL


def signal(view: CaseView) -> dict[str, Any]:
    """On-chain behaviour: organic and bot indicators; social data stays absent."""
    events, _, _ = trade_events(view)
    cover = market.coverage(view)
    status = cover["status"]
    creator = None if view.creator is None else view.creator.address
    missing = ["SOCIAL_DATA_NOT_COLLECTED"]
    complete = status in {market.FLOW_COMPLETE, market.FLOW_NET_ONLY}
    if not events:
        observed = _decimal(cover.get("observed_to_after_detection_seconds")) or Decimal(0)
        if complete and observed >= Decimal(MIN_OBSERVED.total_seconds()):
            return _out(
                "SIGNAL",
                "ASSESSED",
                "NO_ONCHAIN_ACTIVITY_SEEN",
                basis="TOTAL",
                direction="ADVERSE",
                available=["TRADE_FLOW"],
                missing=missing,
            )
        return _abstain("SIGNAL", "TRADE_FLOW_NOT_CAPTURED", missing=[*missing, "TRADE_FLOW"])
    others = [e for e in events if e.facts.get("trader") != creator]
    if not others:
        # "Only the creator traded" is a claim about the trades NOT seen: it
        # holds only on complete (or net-zero) coverage. On partial coverage it
        # was a selection artefact (v2, PILOT03: 226 such judgements, all from
        # a catch-up window that read the creation and nothing else).
        if not complete:
            return _abstain(
                "SIGNAL",
                "CREATOR_ONLY_SEEN_COVERAGE_PARTIAL",
                missing=[*missing, "TRADE_FLOW_COMPLETE"],
            )
        return _out(
            "SIGNAL",
            "ASSESSED",
            "CREATOR_ONLY_ACTIVITY",
            basis="TOTAL",
            direction="ADVERSE",
            available=["TRADE_FLOW"],
            missing=missing,
        )
    created = None
    for read in _reads(view):
        if isinstance(read.facts.get("created_at_slot"), int):
            created = read.facts["created_at_slot"]
            break
    bots: list[str] = []
    if created is not None and any(
        e.facts.get("slot") == created and e.facts.get("side") == "BUY" for e in others
    ):
        bots.append("BUY_IN_CREATION_SLOT")
    by_wallet: dict[str, list[Any]] = {}
    for e in others:
        by_wallet.setdefault(str(e.facts.get("trader")), []).append(e)
    for trades in by_wallet.values():
        buys = [_when(e) for e in trades if e.facts.get("side") == "BUY"]
        sells = [_when(e) for e in trades if e.facts.get("side") == "SELL"]
        if any(timedelta(0) <= s - b <= ROUND_TRIP_WITHIN for b in buys for s in sells):
            bots.append("FAST_ROUND_TRIP")
            break
    top = max(len(trades) for trades in by_wallet.values())
    if len(others) >= DOMINANT_MIN_TRADES and Decimal(top) / len(others) >= DOMINANT_SHARE:
        bots.append("SINGLE_WALLET_DOMINANT")
    amounts: dict[str, set[str]] = {}
    for e in others:
        if e.facts.get("side") == "BUY":
            amounts.setdefault(str(e.facts.get("quote_raw")), set()).add(str(e.facts.get("trader")))
    if any(len(wallets) >= IDENTICAL_AMOUNT_WALLETS for wallets in amounts.values()):
        bots.append("IDENTICAL_AMOUNTS_ACROSS_WALLETS")
    buyers = {str(e.facts.get("trader")) for e in others if e.facts.get("side") == "BUY"}
    spread = max(_when(e) for e in others) - min(_when(e) for e in others)
    organic = (
        len(buyers) >= BROAD_BUYERS
        and spread >= ORGANIC_SPREAD
        and "SINGLE_WALLET_DOMINANT" not in bots
    )
    facts = {
        "non_creator_trades": len(others),
        "non_creator_buyers": len(buyers),
        "activity_spread_seconds": spread.total_seconds(),
        "bot_indicators": bots,
        "flow_coverage": status,
        "sentiment": "UNKNOWN: no social source was collected",
    }
    basis = "TOTAL" if status == market.FLOW_COMPLETE else "LOWER_BOUND"
    if bots and organic:
        judgement, direction = "MIXED_INDICATORS", "NEUTRAL"
    elif bots:
        judgement, direction = "BOT_INDICATORS", "ADVERSE"
    elif organic:
        judgement, direction = "ORGANIC_INDICATORS", "SUPPORTIVE"
    else:
        judgement, direction = "LIMITED_ACTIVITY", "NEUTRAL"
    return _out(
        "SIGNAL",
        "ASSESSED",
        judgement,
        basis=basis,
        direction=direction,
        available=["TRADE_FLOW"],
        missing=missing,
        risks=bots,
        uncertainties=[] if basis == "TOTAL" else ["TRADES_OUTSIDE_COVERAGE_UNKNOWN"],
        facts=facts,
    )


# ------------------------------------------------------------------ VECTOR


def _migrated(view: CaseView) -> bool:
    """The newest decoded curve read says the curve completed: its market left the curve."""
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    return bool(reads) and reads[-1].facts.get("complete") is True


def vector(view: CaseView) -> dict[str, Any]:
    """The market phase on the known price states, fresh only, never on an adjusted path."""
    if _migrated(view):
        return _abstain("VECTOR", "CURVE_COMPLETED", missing=["POST_MIGRATION_MARKET"])
    history = market.history(view)
    states = int(history.get("states") or 0)
    if states == 0:
        return _abstain("VECTOR", "NO_PRICE_STATE", missing=["CURVE_STATE"])
    age = _decimal(history.get("latest_age_seconds"))
    if age is None or age > Decimal(FRESH.total_seconds()):
        return _abstain(
            "VECTOR",
            "STALE_MARKET_STATE",
            available=["CURVE_STATE"],
            missing=["FRESH_CURVE_STATE"],
            facts={"latest_age_seconds": history.get("latest_age_seconds")},
        )
    model = market.curve_model_check(view)
    if (
        model.get("curve_variant") == market.VARIANT_MAYHEM
        or model.get("status") == market.MODEL_ADJUSTED
    ):
        return _abstain(
            "VECTOR",
            "PRICE_PATH_RESERVE_ADJUSTED",
            available=["CURVE_STATE"],
            uncertainties=["MAYHEM_ADJUSTMENT_RULE_UNKNOWN"],
        )
    if model.get("status") == market.MODEL_INCONSISTENT:
        return _abstain("VECTOR", "CURVE_MODEL_INCONSISTENT", available=["CURVE_STATE"])
    observed = _decimal(history.get("observed_span_seconds")) or Decimal(0)
    unchanged = _decimal(history.get("latest_state_age_seconds")) or Decimal(0)
    cover = market.coverage(view)
    lag = _decimal(cover.get("horizon_lag_seconds"))
    path_known = (
        cover["status"] in {market.FLOW_COMPLETE, market.FLOW_NET_ONLY}
        and lag is not None
        and lag <= Decimal(FRESH.total_seconds())
    )
    basis = "TOTAL" if path_known else "STATES_ONLY"
    uncertainties = [] if path_known else ["EXTREMES_BETWEEN_STATES_UNKNOWN"]
    facts = {
        "states": states,
        "observed_span_seconds": history.get("observed_span_seconds"),
        "unchanged_for_seconds": history.get("latest_state_age_seconds"),
        "price_change": history.get("price_change"),
        "last_to_high": history.get("last_to_high"),
        "max_drawdown": history.get("max_drawdown"),
        "path_coverage": cover["status"],
    }
    two_minutes = Decimal(MIN_OBSERVED.total_seconds())
    if observed < two_minutes:
        return _abstain("VECTOR", "HISTORY_SHORTER_THAN_120S", available=["CURVE_STATE"])
    if unchanged >= two_minutes:
        judgement, direction = "DORMANT", "ADVERSE"
    elif states < 2:
        return _abstain("VECTOR", "SINGLE_PRICE_STATE", available=["CURVE_STATE"])
    else:
        change = Decimal(str(history["price_change"]))
        to_high = Decimal(str(history["last_to_high"]))
        if to_high <= FADED:
            judgement, direction = "FADING", "ADVERSE"
        elif change >= RISE and to_high >= NEAR_HIGH:
            judgement, direction = "RISING", "SUPPORTIVE"
        elif change <= -RISE:
            judgement, direction = "DECLINING", "ADVERSE"
        else:
            judgement, direction = "RANGE", "NEUTRAL"
    return _out(
        "VECTOR",
        "ASSESSED",
        judgement,
        basis=basis,
        direction=direction,
        available=["CURVE_STATE"],
        uncertainties=uncertainties,
        facts=facts,
    )


# ------------------------------------------------------------------ PULSE

WATCH_JUDGEMENTS: Final = {
    "TRIGGER_PRICE_GTE_ANALYTICAL": ("SETUP_TRIGGERED_ANALYTICAL", "SUPPORTIVE"),
    "SETUP_INVALIDATED": ("SETUP_INVALIDATED", "ADVERSE"),
    "SETUP_INVALIDATED_CREATOR_SOLD": ("SETUP_INVALIDATED_CREATOR_SOLD", "ADVERSE"),
    "SETUP_INVALIDATED_RESERVE_ADJUSTED": ("SETUP_INVALIDATED_RESERVE_ADJUSTED", "ADVERSE"),
    "SETUP_EXPIRED": ("SETUP_EXPIRED", "NEUTRAL"),
    "TRIGGER_CONDITION_NOT_MET": ("TRIGGER_CONDITION_NOT_MET", "NEUTRAL"),
}


def pulse(
    view: CaseView, operational: AgentFinding, phase: dict[str, Any], earlier: dict[str, Any] | None
) -> dict[str, Any]:
    """A watched setup's state, else the transition between two assessed market phases."""
    if operational.detail.get("watch") is not None:
        code = operational.reason_codes[0] if operational.reason_codes else ""
        if code in WATCH_JUDGEMENTS:
            judgement, direction = WATCH_JUDGEMENTS[code]
            return _out(
                "PULSE",
                "ASSESSED",
                judgement,
                basis="MEASURED",
                direction=direction,
                available=["SETUP", "CURVE_STATE"],
                facts={"watch": code},
            )
        return _abstain("PULSE", code or "WATCH_NOT_DECIDABLE", available=["SETUP"])
    if phase["status"] != "ASSESSED":
        return _abstain(
            "PULSE",
            "NO_CURRENT_MARKET_PHASE",
            missing=["ASSESSED_MARKET_PHASE"],
            facts={"vector": phase["judgement"]},
        )
    if earlier is None:
        return _abstain(
            "PULSE",
            "NO_EARLIER_MARKET_PHASE",
            available=["ASSESSED_MARKET_PHASE"],
            missing=["EARLIER_ASSESSED_MARKET_PHASE"],
        )
    before, now = earlier["judgement"], phase["judgement"]
    adverse = now in {"FADING", "DECLINING", "DORMANT"}
    return _out(
        "PULSE",
        "ASSESSED",
        f"STATE_HELD_{now}" if before == now else f"TRANSITION_{before}_TO_{now}",
        basis="MEASURED",
        direction="ADVERSE" if adverse else "SUPPORTIVE" if now == "RISING" else "NEUTRAL",
        available=["ASSESSED_MARKET_PHASE", "EARLIER_ASSESSED_MARKET_PHASE"],
        facts={
            "from": before,
            "from_as_of": earlier["as_of"],
            "to": now,
            "to_as_of": view.decision_at.isoformat(),
        },
    )


# ------------------------------------------------------------------ ATLAS


SALE_COVER_SLACK: Final = timedelta(seconds=120)


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # An instant without an offset cannot be placed: unknown, never assumed UTC.
    return moment if moment.tzinfo is not None else None


def _slot(item: Observation) -> int | None:
    value = item.facts.get("slot")
    try:
        return None if value is None or isinstance(value, bool) else int(str(value))
    except ValueError:
        return None


def _last_trade_before(trades: list[Observation], read: Observation) -> Observation | None:
    """The newest trade the read can reflect: by slot (at most the read's), then
    by its index in the slot; block times tie within a second."""
    limit = _slot(read)
    eligible = [
        item for item in trades if limit is None or (slot := _slot(item)) is None or slot <= limit
    ]
    if not eligible:
        return None
    return max(
        eligible,
        key=lambda item: (
            _slot(item) if _slot(item) is not None else -1,
            _when(item),
            int(str(item.facts.get("event_index") or 0)),
        ),
    )


def _reaches(trade: Observation, read: Observation) -> bool | None:
    pairs = (
        (trade.facts.get("virtual_quote_reserves"), read.facts.get("virtual_quote_reserves")),
        (trade.facts.get("virtual_token_reserves"), read.facts.get("virtual_token_reserves")),
    )
    checked: list[bool] = []
    for left_value, right_value in pairs:
        left, right = _decimal(left_value), _decimal(right_value)
        if left is None or right is None or right <= 0:
            return None
        checked.append(abs(left - right) / right <= CLAIM_TOLERANCE)
    return all(checked)


def _sale_contradicted(view: CaseView, creator: str) -> str | None:
    """Evidence that contradicts 'no creator sale' despite trade coverage."""
    claim = view.latest("NEW_TOKEN_CLAIM")
    stated = None if claim is None else claim.facts.get("creator")
    if isinstance(stated, str) and stated and stated != creator:
        return "CREATOR_CONFLICT_CLAIM_VS_READ"
    bought = None if claim is None else _decimal(claim.facts.get("initial_buy_tokens"))
    # The creator's holding per read: its share where the read states it, else
    # its listed account amount (reads before the share was recorded). Only
    # like with like is compared.
    held: list[tuple[str, Decimal]] = []
    for item in view.all("HOLDER_READ"):
        if item.status != "DECODED":
            continue
        share = _decimal(item.facts.get("creator_held_share"))
        if item.facts.get("creator_holding") == "AMONG_LARGEST" and share is not None:
            held.append(("SHARE", share))
            continue
        owners = item.facts.get("owners")
        for owner in owners if isinstance(owners, list) else []:
            if isinstance(owner, dict) and owner.get("owner") == creator:
                amount = _decimal(owner.get("amount_raw"))
                if amount is not None:
                    held.append(("RAW", amount))
                break
    if bought is not None and bought > 0 and any(value == 0 for _, value in held):
        return "CREATOR_HOLDING_FELL_TO_ZERO"
    highest: dict[str, Decimal] = {}
    for kind, value in held:
        if kind in highest and value < highest[kind]:
            return "CREATOR_HOLDING_DECREASED"
        highest[kind] = max(value, highest.get(kind, value))
    return None


def creator_sale(view: CaseView) -> dict[str, Any]:
    """Did the creator sell by the instant: observed, not observed under coverage, or unknown.

    Not observed is never "excluded": a NOT_OBSERVED needs trade coverage that
    is continuous from detection to 120 s before the instant with no gap inside,
    and even then a sale after the covered span (or outside what the stream
    captures) stays possible, so it carries that uncertainty. Everything short
    of continuous coverage is UNKNOWN with its reason.
    """
    creator = None if view.creator is None else view.creator.address
    if not creator:
        return {"status": "UNKNOWN_CREATOR"}
    events, _, _ = trade_events(view)
    sells = [
        item
        for item in events
        if item.facts.get("side") == "SELL" and item.facts.get("trader") == creator
    ]
    if sells:
        first = min(_when(item) for item in sells)
        return {"status": "OBSERVED", "sales": len(sells), "first_at": first.isoformat()}
    windows = []
    for item in view.all("TRADE_COVERAGE"):
        start = _instant(item.facts.get("window_start")) or _instant(item.facts.get("start"))
        end = _instant(item.facts.get("end"))
        if item.status == "COVERED" and start is not None and end is not None and end > start:
            windows.append((start, end))
    if not windows and not events:
        return {"status": "UNKNOWN_FLOW_NOT_CAPTURED"}
    need_from = view.launch.first_detected_at
    need_to = max(need_from, view.decision_at - SALE_COVER_SLACK)
    for item in view.all("TRADE_COVERAGE_GAP"):
        start, end = _instant(item.facts.get("start")), _instant(item.facts.get("end"))
        if start is None or end is None or (start < need_to and end > need_from):
            return {"status": "UNKNOWN_COVERAGE_GAP"}
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    span = next(((lo, hi) for lo, hi in merged if lo <= need_from and hi >= need_to), None)
    if span is None:
        return {"status": "UNKNOWN_COVERAGE_NOT_CONTINUOUS"}
    # Coverage without a recorded sale is no answer when the balances or the
    # creator identity say otherwise (sale and transfer are not told apart).
    if (contradiction := _sale_contradicted(view, creator)) is not None:
        return {"status": "UNKNOWN_COVERAGE_CONTRADICTED", "evidence": contradiction}
    return {
        "status": "NOT_OBSERVED_CONTINUOUS_COVERAGE",
        "covered_until": span[1].isoformat(),
        "not_excluded": "a sale after the covered span or outside the captured stream",
    }


def atlas(view: CaseView, operational: AgentFinding) -> dict[str, Any]:
    """Integrity: evidenced risks apart from unknowns; CLEAR never means safe."""
    risks = [code for code in operational.reason_codes]
    sale = creator_sale(view)
    hard = [code for code in risks if code.endswith("_PRESENT")]
    uncertainties = list(operational.data_gaps)
    mint = view.latest("MINT_READ")
    holder = view.latest("HOLDER_READ")
    available = [
        name
        for name, item in (("MINT_READ", mint), ("HOLDER_READ", holder))
        if item is not None and item.status == "DECODED"
    ]
    if view.creator is not None:
        available.append("CREATOR")
    if view.funding.checkpoint is not None or view.funding.incoming:
        available.append("CREATOR_FUNDING")
    missing = [
        name
        for name in ("MINT_READ", "HOLDER_READ", "CREATOR", "CREATOR_FUNDING")
        if name not in available
    ]
    facts = {
        "hard_risks": hard,
        "operational_verdict": operational.verdict,
        "creator_sale": sale,
    }
    # Claim and our own read naming different creators: whose history and
    # holding were checked is uncertain, so nothing can be "found" in full.
    claim = view.latest("NEW_TOKEN_CLAIM")
    stated = None if claim is None else claim.facts.get("creator")
    creator_conflict = (
        isinstance(stated, str)
        and bool(stated)
        and view.creator is not None
        and stated != view.creator.address
    )
    if creator_conflict:
        uncertainties.append("CREATOR_CONFLICT_CLAIM_VS_READ")
    if sale["status"] == "NOT_OBSERVED_CONTINUOUS_COVERAGE":
        available.append("CREATOR_SALE_COVERAGE")
        uncertainties.append("CREATOR_SALE_AFTER_COVERAGE_NOT_EXCLUDED")
    elif sale["status"] != "OBSERVED":
        uncertainties.append(f"CREATOR_SALE_{sale['status']}")
    if risks:
        return _out(
            "ATLAS",
            "ASSESSED",
            "RISK_EVIDENCED_HARD" if hard else "RISK_EVIDENCED_CAUTION",
            basis="MEASURED",
            direction="ADVERSE",
            available=available,
            missing=missing,
            risks=risks,
            uncertainties=uncertainties,
            facts=facts,
        )
    if {"MINT_READ", "HOLDER_READ", "CREATOR"} <= set(available) and not creator_conflict:
        return _out(
            "ATLAS",
            "ASSESSED",
            "NO_RISK_FOUND_IN_EVIDENCE_READ",
            basis="TOTAL" if "CREATOR_FUNDING" in available else "PARTIAL",
            available=available,
            missing=missing,
            uncertainties=uncertainties,
            facts=facts,
        )
    if "MINT_READ" in available and "CREATOR" in available:
        return _out(
            "ATLAS",
            "ASSESSED",
            "NO_RISK_FOUND_PARTIAL",
            basis="PARTIAL",
            available=available,
            missing=missing,
            uncertainties=uncertainties,
            facts=facts,
        )
    return _abstain(
        "ATLAS",
        "INTEGRITY_EVIDENCE_INSUFFICIENT",
        available=available,
        missing=missing,
        uncertainties=uncertainties,
    )


# ------------------------------------------------------------------ ANCHOR


def anchor(view: CaseView, operational: AgentFinding) -> dict[str, Any]:
    """Analytical liquidity and impact on the newest state: never a quote."""
    assessment = operational.detail.get("analytical_assessment") or {}
    if _migrated(view):
        return _abstain("ANCHOR", "CURVE_COMPLETED", missing=["POST_MIGRATION_MARKET"])
    if not assessment.get("available"):
        return _abstain("ANCHOR", "NO_CURVE_STATE", missing=["CURVE_STATE"])
    age = _decimal(assessment.get("state_age_seconds"))
    if age is None or age > Decimal(FRESH.total_seconds()):
        return _abstain(
            "ANCHOR", "STATE_STALE", available=["CURVE_STATE"], missing=["FRESH_CURVE_STATE"]
        )
    model = (assessment.get("model_check") or {}).get("status")
    variant = assessment.get("curve_variant")
    if model == market.MODEL_INCONSISTENT:
        return _abstain("ANCHOR", "CURVE_MODEL_INCONSISTENT", available=["CURVE_STATE"])
    facts = {
        "marginal_price": assessment.get("marginal_price"),
        "price_unit": assessment.get("price_unit"),
        "real_quote_reserves_sol": assessment.get("real_quote_reserves_sol"),
        "size_for_impact": assessment.get("size_for_impact"),
        "state_age_seconds": assessment.get("state_age_seconds"),
        "executable": False,
        "label": "analytical curve bound, gross of fees; not a quote, not a size proposal",
    }
    missing = ["EXECUTABLE_QUOTE", "FEES", "LATENCY", "SOL_USD_RATE"]
    if variant == market.VARIANT_STANDARD:
        return _out(
            "ANCHOR",
            "ASSESSED",
            "LIQUIDITY_BOUNDS_STANDARD_CURVE",
            basis="MEASURED",
            available=["CURVE_STATE", "VALIDATED_STANDARD_INVARIANT"],
            missing=missing,
            uncertainties=["OTHER_TRADES_BEFORE_ENTRY_UNKNOWN"],
            facts=facts,
        )
    if variant == market.VARIANT_MAYHEM:
        return _out(
            "ANCHOR",
            "ASSESSED",
            "ENTRY_BOUNDS_ONLY_RESERVE_ADJUSTED",
            basis="PARTIAL",
            available=["CURVE_STATE"],
            missing=[*missing, "MAYHEM_ADJUSTMENT_RULE"],
            uncertainties=["ROUND_TRIP_NOT_MODELLED", "POST_TRADE_PRICE_NOT_MODELLED"],
            # The constant product does not hold across a reserve adjustment, so
            # no impact size is stated: only the entry state itself.
            facts={
                **facts,
                "size_for_impact": None,
                "impact": "NOT_MODELLED_RESERVE_ADJUSTMENT",
                "round_trip": "NOT_MODELLED_RESERVE_ADJUSTMENT",
            },
        )
    return _abstain("ANCHOR", "CURVE_VARIANT_UNKNOWN", available=["CURVE_STATE"])


# ------------------------------------------------------------------ FUSE

RESOLVABLE: Final = {"WINDOW_MISMATCH", "TIME_OFFSET"}


CLAIM_TOLERANCE: Final = Decimal("0.01")
TOKEN_UNITS: Final = Decimal(1_000_000)  # pump.fun tokens carry 6 decimals


def _provider(source: str) -> str:
    """The provider part of an observation source (`table:STAGE:PROVIDER`)."""
    return source.rsplit(":", 1)[-1] if ":" in source else source


def provider_claim_check(view: CaseView) -> dict[str, Any]:
    """The provider's creation claim against our own first decoded curve read.

    Fields compared: virtual SOL (claim, in SOL) against virtual quote reserves
    (read, in lamports), virtual tokens against virtual token reserves, and the
    creator. A difference above 1 % is a CONFLICT and stays one: no conflict is
    resolved here. `explanation` only names what the evidence allows and never
    removes the conflict: trades known between claim and read, a reserve-adjusted
    (mayhem) curve, or nothing that would explain it.
    """
    claim = next(
        (
            item
            for item in view.all("NEW_TOKEN_CLAIM")
            if (_decimal(item.facts.get("v_sol_in_bonding_curve")) or 0) > 0
        ),
        None,
    )
    read = next(
        (
            item
            for item in _reads(view)
            if (_decimal(item.facts.get("virtual_quote_reserves")) or 0) > 0
        ),
        None,
    )
    if claim is None or read is None:
        return {
            "status": "NOT_COMPARABLE",
            "missing": [
                name
                for name, item in (("PROVIDER_CLAIM", claim), ("MEASURED_CURVE_READ", read))
                if item is None
            ],
        }
    claim_source, read_source = _provider(claim.source), _provider(read.source)
    fields: dict[str, Any] = {}
    pairs = (
        ("virtual_quote", "v_sol_in_bonding_curve", LAMPORTS, "virtual_quote_reserves"),
        ("virtual_token", "v_tokens_in_bonding_curve", TOKEN_UNITS, "virtual_token_reserves"),
    )
    for name, stated_key, scale, measured_key in pairs:
        stated = _decimal(claim.facts.get(stated_key))
        measured = _decimal(read.facts.get(measured_key))
        if stated is None or measured is None or measured <= 0:
            fields[name] = {"result": "NOT_COMPARABLE"}
            continue
        difference = abs(stated * scale - measured) / measured
        fields[name] = {
            "relative_difference": str(difference.quantize(Decimal("0.0001"))),
            "result": "CONFLICT" if difference > CLAIM_TOLERANCE else "CONSISTENT",
        }
    stated_creator, read_creator = claim.facts.get("creator"), read.facts.get("creator")
    fields["creator"] = {
        "result": "NOT_COMPARABLE"
        if not stated_creator or not read_creator
        else "CONSISTENT"
        if stated_creator == read_creator
        else "CONFLICT"
    }
    conflicts = sorted(name for name, item in fields.items() if item["result"] == "CONFLICT")
    explanation = None
    reach: bool | None = None
    if conflicts:
        events, _, _ = trade_events(view)
        between = [item for item in events if claim.known_at <= _when(item) <= read.known_at]
        # Known trades first: on a reserve-adjusting curve the program's
        # adjustment is part of each trade's post-state, so trades that reach
        # the read explain the gap better than the variant alone could.
        mayhem = read.facts.get("is_mayhem_mode") is True
        if between:
            last = _last_trade_before(between, read)
            reach = None if last is None else _reaches(last, read)
        # On a reserve-adjusting curve only trades that reach the read explain
        # the gap; otherwise the variant stays the better-founded explanation.
        if between and (reach is True or not mayhem):
            explanation = "TRADES_KNOWN_BETWEEN_CLAIM_AND_READ"
        elif mayhem:
            explanation = "RESERVE_ADJUSTED_CURVE_POSSIBLE"
        else:
            explanation = "NOT_EXPLAINED_BY_EVIDENCE"
    return {
        "status": "COMPARED",
        "result": "CONFLICT" if conflicts else "CONSISTENT",
        "conflicting_fields": conflicts,
        "fields": fields,
        "claim_source": claim_source,
        "read_source": read_source,
        # A claim checked against a read from the same provider is no cross-check.
        "independence": "INDEPENDENT_SOURCES" if claim_source != read_source else "SAME_SOURCE",
        "read_after_claim_seconds": round((read.known_at - claim.known_at).total_seconds(), 3),
        "explanation": explanation,
        # Whether the newest known trade's post-state equals the read: evidence
        # for the explanation, never a resolution (the claim's own state before
        # the first trade is not proven).
        "known_trades_reach_read": reach,
        "resolution": "UNRESOLVED" if conflicts else None,
    }


def fuse(
    roles: dict[str, dict[str, Any]],
    checked: dict[str, Any],
    claim_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Weigh the specialists' analytical judgements; resolve only provable conflicts."""
    weights = {"SUPPORTIVE": Decimal(0), "ADVERSE": Decimal(0), "NEUTRAL": Decimal(0)}
    provenance = []
    for name in ("ORBIT", "ATLAS", "SIGNAL", "VECTOR", "PULSE", "ANCHOR"):
        item = roles[name]
        if item["status"] != "ASSESSED":
            continue
        weight = BASIS_WEIGHT.get(str(item["basis"]), Decimal("0.5"))
        weights[item["direction"]] += weight
        provenance.append(
            {
                "role": name,
                "judgement": item["judgement"],
                "basis": item["basis"],
                "direction": item["direction"],
                "weight": str(weight),
            }
        )
    conflicts = []
    for item in checked.get("conflict_analysis", []):
        cause, origin = item.get("cause"), item.get("origin")
        # WINDOW_MISMATCH: consistent once both are read on the aligned interval;
        # TIME_OFFSET: the readings are of different instants. Both are proven
        # by the consistency check itself; every other cause stays open.
        resolution = (
            "EXPLAINED_MODEL_VARIANT"
            if origin == "MODEL"
            else f"RESOLVED_{cause}"
            if cause in RESOLVABLE and origin == "MEASUREMENT"
            else "UNRESOLVED"
        )
        conflicts.append({"cause": cause, "origin": origin, "resolution": resolution})
    facts = {
        "weights": {key: str(value) for key, value in weights.items()},
        "provenance": provenance,
        "conflicts": conflicts,
        "provider_claim": claim_check or {"status": "NOT_COMPARABLE", "missing": ["VIEW"]},
    }
    claim_conflict = (claim_check or {}).get("result") == "CONFLICT"
    assessed = len(provenance)
    if assessed < 2:
        return _abstain("FUSE", "FEWER_THAN_TWO_ANALYSES", facts=facts)
    supportive, adverse = weights["SUPPORTIVE"], weights["ADVERSE"]
    unresolved = sum(1 for item in conflicts if item["resolution"] == "UNRESOLVED")
    # Convergence needs two independent roles pointing the same way, with at
    # least one full weight between them; one role alone is a single source.
    voices = {
        side: sum(1 for item in provenance if item["direction"] == side)
        for side in ("SUPPORTIVE", "ADVERSE")
    }
    if supportive and adverse:
        judgement, direction = "DIVERGENT", "NEUTRAL"
    elif voices["ADVERSE"] >= 2 and adverse >= 1:
        judgement, direction = "CONVERGENT_ADVERSE", "ADVERSE"
    elif voices["SUPPORTIVE"] >= 2 and supportive >= 1:
        judgement, direction = "CONVERGENT_SUPPORTIVE", "SUPPORTIVE"
    elif adverse:
        judgement, direction = "SINGLE_SOURCE_ADVERSE", "ADVERSE"
    elif supportive:
        judgement, direction = "SINGLE_SOURCE_SUPPORTIVE", "NEUTRAL"
    else:
        judgement, direction = "NO_DIRECTION", "NEUTRAL"
    return _out(
        "FUSE",
        "ASSESSED",
        judgement,
        basis="TOTAL" if not unresolved else "PARTIAL",
        direction=direction,
        available=[item["role"] for item in provenance],
        uncertainties=[
            *(["UNRESOLVED_CONFLICT"] if unresolved else []),
            *(["PROVIDER_CLAIM_CONFLICT_UNRESOLVED"] if claim_conflict else []),
        ],
        facts=facts,
    )


# ------------------------------------------------------------------ COMMANDER


def commander(roles: dict[str, dict[str, Any]], operational: str) -> dict[str, Any]:
    """An analytical decision (watch, defer, reject, release), never an execution."""
    atlas_item, fused = roles["ATLAS"], roles["FUSE"]
    orbit_item, vector_item = roles["ORBIT"], roles["VECTOR"]
    facts = {"operational_decision": operational, "fuse": fused["judgement"]}
    if atlas_item["judgement"] == "RISK_EVIDENCED_HARD":
        return _out(
            "COMMANDER",
            "ASSESSED",
            "REJECT_ANALYTICAL",
            basis="MEASURED",
            direction="ADVERSE",
            risks=atlas_item["risks"],
            facts=facts,
        )
    quiet = (
        orbit_item["judgement"] in {"INACTIVE", "CREATOR_ONLY_ACTIVITY"}
        or vector_item["judgement"] == "DORMANT"
    )
    if quiet:
        return _out(
            "COMMANDER",
            "ASSESSED",
            "RELEASE_FROM_INTENSIVE_WATCH",
            basis="MEASURED",
            direction="ADVERSE",
            facts=facts,
        )
    if fused["judgement"] == "CONVERGENT_ADVERSE":
        return _out(
            "COMMANDER",
            "ASSESSED",
            "REJECT_ANALYTICAL",
            basis=fused["basis"],
            direction="ADVERSE",
            facts=facts,
        )
    if fused["judgement"] == "CONVERGENT_SUPPORTIVE" and not atlas_item["risks"]:
        return _out(
            "COMMANDER",
            "ASSESSED",
            "WATCH_HYPOTHESIS",
            basis=fused["basis"],
            direction="SUPPORTIVE",
            facts={
                **facts,
                "hypothesis": "activity and price path support continued "
                "observation; untested, not a trade",
            },
        )
    if fused["status"] == "ASSESSED":
        return _out("COMMANDER", "ASSESSED", "WATCH", basis=fused["basis"], facts=facts)
    missing = [role for role, item in roles.items() if item["status"] == "ABSTAINED"]
    return _abstain("COMMANDER", "DEFER_INSUFFICIENT_ANALYSIS", missing=missing, facts=facts)


# ------------------------------------------------------------------ entry point


def analyse(
    view: CaseView,
    found: dict[str, AgentFinding],
    checked: dict[str, Any],
    *,
    admission: tuple[str, ...],
    operational: str,
    earlier: dict[str, Any] | None,
    reuse: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Every role's analytical record for one decision; `earlier` is the case's previous phase.

    `reuse` (event replay only) holds specialist records from the case's
    previous decision for roles no event since then affected; FUSE and every
    role after it are always recomputed.
    """
    kept = reuse or {}
    compute: dict[str, Callable[[], dict[str, Any]]] = {
        "ORBIT": lambda: orbit(view),
        "ATLAS": lambda: atlas(view, found["ATLAS"]),
        "SIGNAL": lambda: signal(view),
        "VECTOR": lambda: vector(view),
        "ANCHOR": lambda: anchor(view, found["ANCHOR"]),
    }
    roles: dict[str, dict[str, Any]] = {
        name: kept[name] if name in kept else make() for name, make in compute.items()
    }
    # PULSE's transition is relative to the case's previous decision, so it is
    # always re-read (from the carried or fresh phase): cheap, and a carried
    # "transition" would otherwise outlive the decision it described.
    roles["PULSE"] = pulse(view, found["PULSE"], roles["VECTOR"], earlier)
    roles["FUSE"] = fuse(roles, checked, provider_claim_check(view))
    roles["COMMANDER"] = commander(roles, operational)
    roles["SENTINEL"] = _out(
        "SENTINEL",
        "GATE_RECORDED",
        "HARD_GATES_UNCHANGED",
        facts={"reason_codes": list(admission[:12]), "analysis_can_override": False},
    )
    payload_digest = digest({"roles": roles, "at": view.decision_at.isoformat()})
    roles["LEDGER"] = _out(
        "LEDGER",
        "RECORDED",
        "ANALYSIS_RECORDED",
        facts={
            "analysis_digest": payload_digest,
            "provider_calls": 0,
            "model_calls": 0,
            "reserved_credits": 0,
        },
    )
    return {
        "version": ANALYSIS_VERSION,
        "as_of": view.decision_at.isoformat(),
        "trade_release": NOT_GRANTED,
        "roles": roles,
    }


def next_phase(analysis: dict[str, Any], earlier: dict[str, Any] | None) -> dict[str, Any] | None:
    """The case's newest assessed market phase, carried to the next decision."""
    phase = analysis["roles"]["VECTOR"]
    if phase["status"] == "ASSESSED":
        return {"judgement": phase["judgement"], "as_of": analysis["as_of"]}
    return earlier


# What each role can judge offline today, what it needs, and what is missing by
# construction (not by chance): shown on the agent cards beside the counts.
CAPABILITIES: Final[dict[str, dict[str, list[str]]]] = {
    "ORBIT": {
        "analyses": ["participation", "creator-only activity", "net curve flow", "inactivity"],
        "needs": ["CURVE_READ", "TRADE_FLOW"],
        "missing_by_design": ["trade flow of launches never followed"],
    },
    "ATLAS": {
        "analyses": [
            "evidenced risks",
            "unknowns kept apart",
            "partial integrity reading",
            "creator sale: observed / not observed under continuous coverage / unknown",
        ],
        "needs": ["MINT_READ", "HOLDER_READ", "CREATOR", "CREATOR_FUNDING"],
        "missing_by_design": ["holders beyond the largest accounts", "common control"],
    },
    "SIGNAL": {
        "analyses": ["bot indicators", "organic indicators", "creator-only activity"],
        "needs": ["TRADE_FLOW"],
        "missing_by_design": ["social data (never collected; no sentiment is invented)"],
    },
    "VECTOR": {
        "analyses": ["market phase on fresh states", "analytical setup (operational rules)"],
        "needs": ["FRESH_CURVE_STATE"],
        "missing_by_design": ["SOL/USD rate", "mayhem adjustment rule"],
    },
    "PULSE": {
        "analyses": ["phase transitions", "setup trigger and invalidation"],
        "needs": ["ASSESSED_MARKET_PHASE", "EARLIER_ASSESSED_MARKET_PHASE"],
        "missing_by_design": ["filed setups (no USD setup contract)"],
    },
    "ANCHOR": {
        "analyses": ["impact sizes on the curve", "entry bounds on mayhem curves"],
        "needs": ["FRESH_CURVE_STATE", "CURVE_VARIANT"],
        "missing_by_design": ["executable quote", "fees", "latency"],
    },
    "FUSE": {
        "analyses": [
            "weighted directions with provenance",
            "provable conflict resolution",
            "provider claim against our own curve read (independent sources)",
        ],
        "needs": ["two assessed specialist analyses", "PROVIDER_CLAIM", "CURVE_READ"],
        "missing_by_design": [],
    },
    "COMMANDER": {
        "analyses": ["watch / defer / reject / release, stated as hypotheses"],
        "needs": ["FUSE analysis", "ATLAS analysis"],
        "missing_by_design": ["trade release (never granted by analysis)"],
    },
    "SENTINEL": {
        "analyses": ["hard gates recorded unchanged"],
        "needs": [],
        "missing_by_design": ["override by analysis (impossible)"],
    },
    "LEDGER": {
        "analyses": ["analysis digest, calls and credits per decision"],
        "needs": [],
        "missing_by_design": [],
    },
}
MODEL_STATUS: Final = {
    "state": "ADAPTER_DISABLED",
    "reason": "no model takes part in any decision: a local model is validated offline only "
    "(src.localmodel.adapter, loopback, disabled by default); no external model is called",
    "model_calls": 0,
}


def summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts per role: assessed, abstained and by judgement; never a quality score."""
    out: dict[str, Any] = {}
    for role in ROLES:
        status: dict[str, int] = {}
        judgements: dict[str, int] = {}
        directions: dict[str, int] = {}
        abstentions: dict[str, int] = {}
        latest: dict[str, Any] | None = None
        for record in records:
            analysis = record.get("analysis") or {}
            item = analysis.get("roles", {}).get(role)
            if item is None:
                continue
            status[item["status"]] = status.get(item["status"], 0) + 1
            key = f"{item['status']}:{item['judgement']}"
            judgements[key] = judgements.get(key, 0) + 1
            directions[item["direction"]] = directions.get(item["direction"], 0) + 1
            if item["status"] == "ABSTAINED":
                abstentions[item["judgement"]] = abstentions.get(item["judgement"], 0) + 1
            if item["status"] == "ASSESSED" and (
                latest is None or analysis["as_of"] >= latest["as_of"]
            ):
                latest = {
                    "as_of": analysis["as_of"],
                    "judgement": item["judgement"],
                    "basis": item["basis"],
                    "evidence_available": item["evidence_available"],
                    "evidence_missing": item["evidence_missing"],
                }
        out[role] = {
            "assessed": status.get("ASSESSED", 0),
            "evaluated": sum(status.values()),
            "status": dict(sorted(status.items())),
            "judgements": dict(sorted(judgements.items())),
            "directions": dict(sorted(directions.items())),
            "abstentions": dict(sorted(abstentions.items(), key=lambda kv: (-kv[1], kv[0]))),
            "latest_assessed": latest,
            "capabilities": CAPABILITIES[role],
            "judging": role in JUDGING,
        }
    return {
        "version": ANALYSIS_VERSION,
        "label": "analytical judgements: coverage of what could be judged, not correctness, "
        "not a trade release",
        "trade_release": NOT_GRANTED,
        "model": MODEL_STATUS,
        "resources": {"provider_calls": 0, "model_calls": 0, "reserved_credits": 0},
        "roles": out,
    }


__all__ = [
    "ANALYSIS_VERSION",
    "CAPABILITIES",
    "JUDGING",
    "MODEL_STATUS",
    "ROLES",
    "analyse",
    "next_phase",
    "summary",
]
