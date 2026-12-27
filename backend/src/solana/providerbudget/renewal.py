"""The billing period renewal policy (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02).

The ledger never opens a billing period from the clock: past the registered
period's end every reservation is refused (`BILLING_PERIOD_UNREGISTERED`), and
the permanent wallet operation pauses (`BUDGET:BILLING`) until someone
registers the next one. Done by hand, that is a monthly chore the operation
stops on.

What the provider lets us verify (read 2026-12-27): Helius documents that
credits "reset monthly" and that plans are "billed month-to-month"; it
documents neither the cycle's anchor nor any API that states the cycle or the
usage (only the dashboard's Usage page). So the next period **cannot be
verified automatically**; this module does not pretend to.

Instead the operator issues **one** revocable policy (an approval record of
scope `BILLING_RENEWAL_POLICY`, no end date, terms bound by digest like every
approval): register the next period of the same length rule, from the anchor
the operator stated once, with the same reserved cap. Why that cannot put the
provider's limit at risk, whatever the provider's true cycle is (the internal
conservative rule): the ledger's day cap (20,000 reserved credits, unchanged)
bounds any 31 days to 620,000 reserved credits, billed credits never exceed
reserved ones (the history methods reserve 10 and are billed 1, the others
reserve what they are billed), and the free plan has 1,000,000 a month. The
period cap only partitions that same budget; a misaligned period can never
add credits.

Rules of `renew` (each checked, none assumed):

- the policy is in force (ISSUED, not revoked or expired) and its terms are
  exactly what this code would write for them (`renewal_terms`);
- periods are the anchor's calendar months, UTC: [anchor + k months,
  anchor + k + 1 months), the day clipped to the month's length;
- only the period that follows the running one (when it ends within
  `lead_days`), or, when none is running, the aligned period that contains now;
- never an overlap (the ledger refuses one as well), never more than one
  period ahead, never a different cap than the policy's, never a different
  provider plan; each registration is an audited event on the policy record
  (`BILLING_PERIOD_REGISTERED`) and the period's provenance names the policy.

Revoking the policy (`revoke`) stops it at once; registered periods stay.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from src.solana.providerbudget.ledger import (
    ApprovalSpec,
    ApprovalState,
    BillingPeriodSpec,
    SharedBudget,
    aware,
    register_billing_period,
)
from src.solana.providerbudget.sql import approvals, billing_periods

POLICY_ID: Final = "RH_BILLING_RENEWAL_01"
POLICY_SCOPE: Final = "BILLING_RENEWAL_POLICY"
POLICY_METHOD: Final = "billing-renewal"
ORDER: Final = "RH-WALLET-INTELLIGENCE-OPTIMIZATION-02"
RULES: Final = "billing-renewal-v1"
EVENT: Final = "BILLING_PERIOD_REGISTERED"
NO_EXPIRY: Final = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
DEFAULT_LEAD_DAYS: Final = 3
MAX_LEAD_DAYS: Final = 7
LEDGER_DAY_CAP: Final = 20_000  # the ledger's plan (unchanged); stated in the terms
SAFETY_BOUND: Final = 31 * LEDGER_DAY_CAP
ACTOR: Final = "billing-renewal"


def _utc(value: datetime) -> datetime:
    """A stored time: SQLite gives naive UTC back, PostgreSQL aware values."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class RenewalRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def add_months(anchor: datetime, months: int) -> datetime:
    """`anchor` moved by whole calendar months, the day clipped to the month."""
    total = anchor.month - 1 + months
    year, month = anchor.year + total // 12, total % 12 + 1
    following = datetime(year + (month // 12), month % 12 + 1, 1, tzinfo=UTC)
    last_day = (following - timedelta(days=1)).day
    return anchor.replace(year=year, month=month, day=min(anchor.day, last_day))


def renewal_terms(
    *,
    provider: str,
    anchor: datetime,
    reserved_limit: int,
    provider_plan_credits: int,
    lead_days: int = DEFAULT_LEAD_DAYS,
) -> dict[str, Any]:
    anchor = aware(anchor)  # an operator's time: needs its zone
    if anchor.tzinfo != UTC and anchor.utcoffset() != timedelta(0):
        raise RenewalRefused("ANCHOR_NOT_UTC")
    if not 0 < reserved_limit <= provider_plan_credits:
        raise RenewalRefused("CAP_OUT_OF_RANGE")
    if SAFETY_BOUND >= provider_plan_credits:
        # The internal rule only holds while 31 ledger days stay below the plan.
        raise RenewalRefused("SAFETY_BOUND_NOT_MET")
    if not 1 <= lead_days <= MAX_LEAD_DAYS:
        raise RenewalRefused("LEAD_DAYS_OUT_OF_RANGE")
    return {
        "kind": POLICY_SCOPE,
        "order": ORDER,
        "rules": RULES,
        "provider": provider,
        "anchor": anchor.astimezone(UTC).isoformat(),
        "period": "calendar month from the anchor, UTC; the day clipped to the month",
        "reserved_limit": int(reserved_limit),
        "provider_plan_credits": int(provider_plan_credits),
        "lead_days": int(lead_days),
        "at_most_ahead": 1,
        "verification": "NOT_AVAILABLE: the provider documents no cycle anchor and no usage "
        "API (credits reset monthly, billed month-to-month); internal conservative rule",
        "safety": f"ledger day cap {LEDGER_DAY_CAP} x 31 = {SAFETY_BOUND} reserved credits in "
        f"any 31 days < {provider_plan_credits} plan credits; billed <= reserved",
        "no_purchase": "never a plan change, purchase or upgrade",
        "expires": "NEVER (revocable at any time; registered periods stay)",
        "trade_release": "NOT_GRANTED",
    }


def policy_spec(
    *,
    provider: str,
    anchor: datetime,
    reserved_limit: int,
    provider_plan_credits: int,
    issued_by: str,
    now: datetime,
    lead_days: int = DEFAULT_LEAD_DAYS,
) -> ApprovalSpec:
    return ApprovalSpec(
        approval_id=POLICY_ID,
        scope=POLICY_SCOPE,
        provider=provider,
        methods=(POLICY_METHOD,),
        max_duration_seconds=60,
        wallet_limit=0,
        request_limit=0,
        credit_limit=0,
        starts_at=now,
        ends_at=NO_EXPIRY,
        issued_by=issued_by,
        provenance=renewal_terms(
            provider=provider,
            anchor=anchor,
            reserved_limit=reserved_limit,
            provider_plan_credits=provider_plan_credits,
            lead_days=lead_days,
        ),
    )


def check_policy(info: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """The policy record is in force and its terms read the same under this code."""
    if info is None:
        raise RenewalRefused("POLICY_UNKNOWN")
    if info["scope"] != POLICY_SCOPE or list(info["methods"]) != [POLICY_METHOD]:
        raise RenewalRefused("POLICY_SCOPE")
    if info["credit_limit"] or info["request_limit"] or info["wallet_limit"]:
        raise RenewalRefused("POLICY_CAPS")
    if str(info["state"]) != ApprovalState.ISSUED:
        raise RenewalRefused(f"POLICY_{info['state']}")
    if now < _utc(info["starts_at"]) or now >= _utc(info["ends_at"]):
        raise RenewalRefused("POLICY_NOT_IN_FORCE")
    terms = dict(info.get("provenance") or {})
    try:
        expected = renewal_terms(
            provider=str(terms["provider"]),
            anchor=datetime.fromisoformat(str(terms["anchor"])),
            reserved_limit=int(terms["reserved_limit"]),
            provider_plan_credits=int(terms["provider_plan_credits"]),
            lead_days=int(terms["lead_days"]),
        )
    except (KeyError, TypeError, ValueError):
        raise RenewalRefused("POLICY_BINDING_MISMATCH") from None
    if terms != expected or terms["provider"] != info["provider"]:
        raise RenewalRefused("POLICY_BINDING_MISMATCH")
    return terms


def aligned_period(terms: Mapping[str, Any], at: datetime) -> tuple[datetime, datetime]:
    """The anchor's calendar-month period that contains `at`."""
    anchor = datetime.fromisoformat(str(terms["anchor"]))
    months = (at.year - anchor.year) * 12 + (at.month - anchor.month) + 1
    while add_months(anchor, months) > at:
        months -= 1
    return add_months(anchor, months), add_months(anchor, months + 1)


def next_period(
    terms: Mapping[str, Any], periods: Sequence[Mapping[str, Any]], now: datetime
) -> BillingPeriodSpec | None:
    """The one period the policy registers now, or None (nothing due)."""
    provider = str(terms["provider"])
    mine = [p for p in periods if str(p.get("provider", provider)) == provider]
    spans = sorted((_utc(p["starts_at"]), _utc(p["ends_at"])) for p in mine)
    running = [span for span in spans if span[0] <= now < span[1]]
    if running:
        start = running[0][1]
        if start - now > timedelta(days=int(terms["lead_days"])):
            return None
        if any(s >= start for s, _ in spans):  # already one ahead
            return None
        begin, end = aligned_period(terms, start)
        if begin != start:
            raise RenewalRefused("RUNNING_PERIOD_NOT_ALIGNED")
    else:
        begin, end = aligned_period(terms, now)
    if any(s < end and e > begin for s, e in spans):
        raise RenewalRefused("OVERLAP")
    return BillingPeriodSpec(
        provider=provider,
        period_id=f"{begin:%Y-%m-%d}/{end:%Y-%m-%d}",
        starts_at=begin,
        ends_at=end,
        provider_plan_credits=int(terms["provider_plan_credits"]),
        reserved_limit=int(terms["reserved_limit"]),
        provenance={
            "source": f"{POLICY_ID} ({RULES}): registered by the renewal policy",
            "policy": POLICY_ID,
            "anchor": terms["anchor"],
            "verification": "NOT_VERIFIED_BY_PROVIDER (internal conservative rule)",
        },
    )


async def policy_record(budget: SharedBudget, policy_id: str = POLICY_ID) -> dict[str, Any] | None:
    """The policy's approval record with its terms (read only)."""
    info = await budget.approval(policy_id)
    if info is None:
        return None
    async with budget.sessions() as session:
        provenance = (
            await session.execute(
                select(approvals.c.provenance).where(approvals.c.approval_id == policy_id)
            )
        ).scalar_one()
    return {**info, "provenance": dict(provenance or {})}


async def registered_periods(budget: SharedBudget) -> list[dict[str, Any]]:
    """Every registered billing period (read only), oldest first."""
    async with budget.sessions() as session:
        rows = (
            await session.execute(select(billing_periods).order_by(billing_periods.c.starts_at))
        ).all()
    return [
        {
            "provider": row.provider,
            "period_id": row.period_id,
            "starts_at": _utc(row.starts_at),
            "ends_at": _utc(row.ends_at),
            "reserved_limit": int(row.reserved_limit),
            "provider_plan_credits": int(row.provider_plan_credits),
            "provenance": dict(row.provenance or {}),
        }
        for row in rows
    ]


async def renew(
    budget: SharedBudget, *, now: datetime, policy_id: str = POLICY_ID
) -> dict[str, Any]:
    """Register the next billing period if the policy says one is due.
    Returns what happened (`registered`, or `reason` why not)."""
    info = await policy_record(budget, policy_id)
    if info is None:
        return {"policy": "NONE", "registered": None, "reason": "NO_POLICY"}
    try:
        terms = check_policy(info, now)
    except RenewalRefused as refused:
        return {"policy": str(info["state"]), "registered": None, "reason": refused.code}
    try:
        spec = next_period(terms, await registered_periods(budget), now)
    except RenewalRefused as refused:
        return {"policy": "IN_FORCE", "registered": None, "reason": refused.code}
    if spec is None:
        return {"policy": "IN_FORCE", "registered": None, "reason": "NOT_DUE"}
    try:
        await register_billing_period(budget.sessions, spec, now=now)
    except ValueError:
        return {"policy": "IN_FORCE", "registered": None, "reason": "OVERLAP"}
    await budget.record_event(policy_id, event=EVENT, actor=ACTOR, detail=spec.period_id)
    return {"policy": "IN_FORCE", "registered": spec.period_id, "reason": None}


def renewal_status(
    info: Mapping[str, Any] | None, periods: Sequence[Mapping[str, Any]], now: datetime
) -> dict[str, Any]:
    """What the dashboard shows: the policy, the running and the next period."""
    spans = sorted(periods, key=lambda p: _utc(p["starts_at"]))
    running = next((p for p in spans if _utc(p["starts_at"]) <= now < _utc(p["ends_at"])), None)
    ahead = [p for p in spans if _utc(p["starts_at"]) > now]
    state = "NONE"
    reason = None
    if info is not None:
        try:
            check_policy(info, now)
            state = "IN_FORCE"
        except RenewalRefused as refused:
            state, reason = "NOT_IN_FORCE", refused.code
    ends = None if running is None else _utc(running["ends_at"])
    return {
        "policy": state,
        "policy_reason": reason,
        "policy_id": POLICY_ID,
        "running": None if running is None else str(running["period_id"]),
        "running_ends_at": None if ends is None else ends.isoformat(),
        "days_left": None if ends is None else round((ends - now).total_seconds() / 86400, 1),
        "next_registered": ahead[0]["period_id"] if ahead else None,
        "verification": "NOT_VERIFIED_BY_PROVIDER",
    }


__all__ = [
    "EVENT",
    "POLICY_ID",
    "POLICY_SCOPE",
    "RenewalRefused",
    "add_months",
    "aligned_period",
    "check_policy",
    "next_period",
    "policy_record",
    "policy_spec",
    "registered_periods",
    "renew",
    "renewal_status",
    "renewal_terms",
]
