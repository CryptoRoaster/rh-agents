"""PULSE offline: watching an earlier analytical setup on later curve states.

PULSE watches a setup's trigger condition on fresh market observations. Since
v3 the setup it watches is VECTOR's analytical setup from an *earlier* decision
instant of the same case (`as_of` before this instant), and the condition is
checked only on curve states that held after `as_of` and were known by this
instant (`src.offline.market.points` on the point-in-time view). So no trigger
can rest on a price the setup's author had already seen, and none on a price
known later than the decision.

- no setup to watch: NOT_TRIGGERED (`NO_SETUP_TO_WATCH`), as before;
- the invalidation level is reached before the trigger level:
  NOT_TRIGGERED (`SETUP_INVALIDATED`);
- the trigger level (PRICE_GTE) is reached: TRIGGERED when the newest state is
  within PULSE's `max_observation_age`, else NOT_TRIGGERED
  (`TRIGGER_OBSERVATION_STALE`);
- neither, and the setup's validity has ended: NOT_TRIGGERED (`SETUP_EXPIRED`);
  neither and still valid: NOT_TRIGGERED (`TRIGGER_CONDITION_NOT_MET`).

Since v4 two point-in-time invalidations are checked first, on evidence that
held after the setup and was known by the instant: a sale by the creator
(`SETUP_INVALIDATED_CREATOR_SOLD`), and a curve that moved its reserves beyond
its trades (`SETUP_INVALIDATED_RESERVE_ADJUSTED`: the level was set on a path
that was not a path of trading).

TRIGGERED here is analytical: there is no trigger evidence in the workflow
(the setup was not filed), no quote and no order. It also states, as before,
the observation cadence and the outcome-window schedule (known in advance,
never a measured outcome).

Since v5 a fresh observation must also be a valid market state: a decoded read
of a completed (migrated) curve, or one without positive virtual reserves, is
recent but describes no market on the curve, so it is never reported fresh
(`CURVE_COMPLETED_NO_MARKET_STATE` / `NO_VALID_CURVE_STATE`). The 120 s age
limit is unchanged; the rule only gets stricter.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from src.agents.pulse.policy import PULSE_TRIGGER_V1
from src.offline import market
from src.offline.evidence import trade_events
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "pulse.trigger-window-offline-v5"
# The observer's outcome windows after first detection (seconds): a schedule.
WINDOWS: Final = (300, 900, 1800)


def _creator_sold_after(view: CaseView, as_of: datetime) -> datetime | None:
    creator = None if view.creator is None else view.creator.address
    if creator is None:
        return None
    events, _, _ = trade_events(view)
    times = [
        item.event_time or item.known_at
        for item in events
        if item.facts.get("side") == "SELL"
        and item.facts.get("trader") == creator
        and (item.event_time or item.known_at) > as_of
    ]
    return min(times) if times else None


def _adjusted_after(view: CaseView, as_of: datetime) -> bool:
    for row in market.trade_checks(view):
        if row["result"] != market.TRADE_ADJUSTED:
            continue
        for item in view.all("TRADE"):
            if item.facts.get("signature") == row["signature"]:
                if (item.event_time or item.known_at) > as_of:
                    return True
    return False


def _watch(view: CaseView, setup: dict[str, Any]) -> tuple[str, list[str], dict[str, Any]]:
    as_of = datetime.fromisoformat(setup["as_of"])
    valid_until = datetime.fromisoformat(setup["valid_until"])
    if as_of >= view.decision_at:
        raise ValueError("PULSE may only watch a setup made before the instant")
    level = Decimal(setup["level_raw"])
    invalidation = Decimal(setup["invalidation_raw"])
    later = [p for p in market.points(view) if as_of < p.at <= valid_until]
    crossing = next((p for p in later if p.price >= level), None)
    broken = next((p for p in later if p.price <= invalidation), None)
    states = market.points(view)
    newest = max((p.known_at for p in states), default=None)
    age = None if newest is None else view.decision_at - newest
    fresh = age is not None and age <= PULSE_TRIGGER_V1.max_observation_age
    detail: dict[str, Any] = {
        "watched_setup_as_of": setup["as_of"],
        "level_raw": setup["level_raw"],
        "invalidation_raw": setup["invalidation_raw"],
        "states_after_setup": len(later),
        "crossed_at": None if crossing is None else crossing.at.isoformat(),
        "invalidated_at": None if broken is None else broken.at.isoformat(),
        "label": "ANALYTICAL: no trigger evidence filed, no quote, no order",
    }
    sold = _creator_sold_after(view, as_of)
    if sold is not None and sold <= view.decision_at:
        detail["creator_sold_at"] = sold.isoformat()
        return "NOT_TRIGGERED", ["SETUP_INVALIDATED_CREATOR_SOLD"], detail
    if _adjusted_after(view, as_of):
        return "NOT_TRIGGERED", ["SETUP_INVALIDATED_RESERVE_ADJUSTED"], detail
    if broken is not None and (crossing is None or broken.at < crossing.at):
        return "NOT_TRIGGERED", ["SETUP_INVALIDATED"], detail
    if crossing is not None:
        if fresh:
            return "TRIGGERED", ["TRIGGER_PRICE_GTE_ANALYTICAL"], detail
        return "NOT_TRIGGERED", ["TRIGGER_OBSERVATION_STALE"], detail
    if view.decision_at > valid_until:
        return "NOT_TRIGGERED", ["SETUP_EXPIRED"], detail
    return "NOT_TRIGGERED", ["TRIGGER_CONDITION_NOT_MET"], detail


def _market_state(item: Any) -> bool:
    """A decoded read describes a market on the curve: positive virtual reserves, not completed.

    A read of a completed (migrated) curve is a recent *read*, but its market
    has left the curve: it is temporally fresh and still no valid market
    observation.
    """
    if item.facts.get("complete") is True:
        return False
    for key in ("virtual_quote_reserves", "virtual_token_reserves"):
        try:
            if Decimal(str(item.facts.get(key))) <= 0:
                return False
        except ArithmeticError:
            return False
    return True


def assess(view: CaseView, *, setup: dict[str, Any] | None) -> AgentFinding:
    reads = [item for item in view.all("CURVE_READ") if item.status == "DECODED"]
    newest = reads[-1] if reads else None
    states = [item for item in reads if _market_state(item)]
    newest_state = states[-1] if states else None
    gaps: list[str] = []
    fresh = False
    valid = False
    age: timedelta | None = None
    if newest is None:
        gaps.append("NO_MARKET_OBSERVATION")
    else:
        age = view.age(newest)
        valid = newest_state is newest
        if not valid:
            gaps.append(
                "CURVE_COMPLETED_NO_MARKET_STATE"
                if newest.facts.get("complete") is True
                else "NO_VALID_CURVE_STATE"
            )
        # Fresh needs both: read recently (time) and describing a live curve
        # market (validity). The age limit itself is unchanged.
        fresh = valid and age <= PULSE_TRIGGER_V1.max_observation_age
        if valid and not fresh:
            gaps.append("OBSERVATION_STALE")
    reasons: list[str] = []
    watch: dict[str, Any] | None = None
    verdict = "NOT_TRIGGERED"
    if setup is None:
        gaps.insert(0, "NO_SETUP_TO_WATCH")
    else:
        verdict, reasons, watch = _watch(view, setup)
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
        verdict=verdict,
        reason_codes=tuple(reasons),
        data_gaps=tuple(gaps),
        evidence=() if newest is None else (ref(newest),),
        in_workflow_path=setup is not None,
        model="NONE",
        detail={
            "policy": PULSE_TRIGGER_V1.version,
            "watch": watch,
            "observation_age_seconds": None if age is None else round(age.total_seconds(), 3),
            "max_observation_age_seconds": PULSE_TRIGGER_V1.max_observation_age.total_seconds(),
            "observation_fresh": fresh,
            "observation_market_valid": valid,
            "market_state_age_seconds": None
            if newest_state is None
            else round(view.age(newest_state).total_seconds(), 3),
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
