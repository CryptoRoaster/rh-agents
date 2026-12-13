"""Provider cost models and the proposed free-tier budgets, with provenance.

Every number below was read from the provider's official documentation on
2026-12-06 (no provider was called to learn it). Where the documentation
contradicts itself, the higher cost is used, so a plan can only be too
cautious, never too optimistic.

Helius (https://www.helius.dev/docs/billing/credits, /plans, /rate-limits,
/rpc/websocket):

- Free plan: 1,000,000 credits per month, 10 RPC requests/s, DAS 2 req/s,
  5 concurrent WebSocket connections; no daily cap is documented, credits
  reset monthly. Autoscaling is not offered on Free (paid plans only).
- Standard RPC call: 1 credit. `getMultipleAccounts` (≤ 100 accounts),
  `getSignatureStatuses` (≤ 256 signatures, without history search),
  `getTokenLargestAccounts`, `getAccountInfo`: 1 credit each.
- `getTransaction` and `getSignaturesForAddress`: the credits page says 1,
  the RPC method reference says 10 — **reserved** as 10. LIVE02 showed the
  provider billing `getTransaction` at 1 (see `LIVE02_HELIUS_BILLING`); the
  reservation stays 10 by decision, and every view tells EXPECTED, RESERVED and
  BILLED apart. BILLED is shown only where a provider record confirms it.
- `getSignatureStatuses` with `searchTransactionHistory: true`: 10 (not used).
- Standard WebSocket: 2 credits per 0.1 MB streamed (uncompressed), 1 credit
  per connection opened.

PumpPortal (https://pumpportal.fun/data-api/real-time/, /fees/, /FAQ/):

- `subscribeNewToken` and `subscribeMigration`: "There is no charge for data
  received from the subscribeNewToken and subscribeMigration methods."
- `subscribeTokenTrade` / `subscribeAccountTrade`: metered (0.01 SOL per
  10,000 events) and need an API key with a funded wallet — never used here.
- One WebSocket connection; repeated connection attempts can be banned for an
  hour; data is at `processed` commitment.

The proposed budgets keep at least 20 % of Helius' monthly free credits as an
untouched reserve. The daily cap is the binding guarantee: whatever day the
provider's billing cycle starts, any cycle of at most 31 days can spend at
most 31 × the daily cap. A reserve is a planning margin, not a permission to
spend it.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class Provider(StrEnum):
    HELIUS_FREE = "HELIUS_FREE"
    PUMPPORTAL_FREE = "PUMPPORTAL_FREE"


# --- Helius Free ----------------------------------------------------------------

HELIUS_FREE_MONTHLY_CREDITS: Final = 1_000_000
HELIUS_FREE_RPS: Final = 10
RESERVE_SHARE: Final = 0.20

HELIUS_METHOD_CREDITS: Final = {
    "getAccountInfo": 1,
    "getMultipleAccounts": 1,
    "getSignatureStatuses": 1,
    "getTokenLargestAccounts": 1,
    "getTransaction": 10,  # documentation conflict (1 vs 10): the higher one
    "getSignaturesForAddress": 10,  # documentation conflict (1 vs 10): the higher one
}
HELIUS_WS_CONNECTION_CREDITS: Final = 1
# What the ledger charges *before* a request: a budget reservation, deliberately
# the higher documented cost. Kept after LIVE02 (decision of
# RH_SOLANA_DISCOVERY_DATA_QUALITY_FIX_01): a reservation, not a bill.
HELIUS_RESERVED_CREDITS: Final = HELIUS_METHOD_CREDITS


class CostBasis(StrEnum):
    PROVIDER_CONFIRMED = "PROVIDER_CONFIRMED"  # matched by a provider billing record
    DOCUMENTED = "DOCUMENTED"  # the provider's documentation, not yet confirmed
    DOCUMENTATION_CONFLICT = "DOCUMENTATION_CONFLICT"  # documents disagree: UNKNOWN


# The credits a call is *expected* to be billed. Not a blanket "1 per call":
# each method has its own basis. LIVE02 confirmed the four methods it used —
# the dashboard rose by exactly 359 for 359 calls; every billed call costs at
# least one credit, so each of the four was billed exactly one credit,
# getTransaction included (2 calls, 2 credits; the ledger reserved 20).
HELIUS_EXPECTED_CREDITS: Final[dict[str, tuple[int | None, CostBasis]]] = {
    "getMultipleAccounts": (1, CostBasis.PROVIDER_CONFIRMED),
    "getSignatureStatuses": (1, CostBasis.PROVIDER_CONFIRMED),
    "getTokenLargestAccounts": (1, CostBasis.PROVIDER_CONFIRMED),
    "getTransaction": (1, CostBasis.PROVIDER_CONFIRMED),
    "getAccountInfo": (1, CostBasis.DOCUMENTED),
    "getSignaturesForAddress": (None, CostBasis.DOCUMENTATION_CONFLICT),
}


@dataclass(frozen=True)
class BillingEvidence:
    """A provider-side reading of what a run was actually billed."""

    provider: "Provider"
    run_key: str
    source: str
    cycle: str
    dashboard_before: int
    dashboard_after: int
    requests: int
    reserved_credits: int
    by_method: tuple[tuple[str, int], ...]
    other_usage_between_readings: str

    @property
    def billed_credits(self) -> int:
        return self.dashboard_after - self.dashboard_before


HELIUS_WS_CREDITS_PER_100KB: Final = 2

# The cost model's version. A change of any reservation or expectation above
# is a new version; historical approvals and ledgers keep the figures they
# were reserved under and are never rewritten.
COST_MODEL_VERSION: Final = "helius-cost-model-v1"


def cost_calibration_status() -> dict[str, object]:
    """Where the per-method calibration stands (docs/helius-cost-calibration.md).

    Until a method's cost is VERIFIED by its own block, its reservation stays."""
    return {
        "rules": "helius-cost-calibration-v1",
        "status": "STOPPED_AFTER_FIRST_REQUEST",
        "approval": "RH_SOLANA_COST_CALIBRATION_01",
        "approval_state": "REVOKED",
        "requests_sent": 1,
        "stop_reason": "PROVIDER_DATE_MISSING",
        "methods": {
            "getTransaction": "NOT_VERIFIED",
            "getSignaturesForAddress": "NOT_RUN",
        },
        "reservations_changed": False,
        "note": "the block stopped on its first answer (no HTTP Date, no attested host "
        "clock); a single request proves no per-method cost, reservations stay at 10; "
        "a new measurement needs a new approval",
    }


MAX_MULTIPLE_ACCOUNTS: Final = 100
MAX_SIGNATURE_STATUSES: Final = 256


class UnknownMethodCost(ValueError):
    """A method without a documented cost is never called."""


def helius_credits(method: str) -> int:
    try:
        return HELIUS_METHOD_CREDITS[method]
    except KeyError:
        raise UnknownMethodCost(method) from None


def helius_ws_credits(byte_count: int) -> int:
    """Credits for streamed WebSocket data, rounded up per started 0.1 MB."""
    return -(-max(byte_count, 0) // 100_000) * HELIUS_WS_CREDITS_PER_100KB


# --- Budget plans ---------------------------------------------------------------


@dataclass(frozen=True)
class PeriodLimits:
    """One period's caps; None means that quantity is not capped."""

    credits: int | None = None
    requests: int | None = None
    ws_messages: int | None = None
    ws_bytes: int | None = None
    reconnects: int | None = None


@dataclass(frozen=True)
class ProviderPlan:
    provider: Provider
    day: PeriodLimits
    month: PeriodLimits


# Helius: 20,000 credits a day (31 days = 620,000 ≤ 800,000 = the free monthly
# credits minus a 20 % reserve) and 600,000 a calendar month (60 %).
HELIUS_DAILY_CREDITS: Final = 20_000
HELIUS_MONTHLY_CREDITS: Final = 600_000
HELIUS_PLAN: Final = ProviderPlan(
    Provider.HELIUS_FREE,
    day=PeriodLimits(credits=HELIUS_DAILY_CREDITS, requests=25_000),
    month=PeriodLimits(credits=HELIUS_MONTHLY_CREDITS, requests=700_000),
)
# PumpPortal costs nothing for the two free methods; its caps bound the
# stream (≈ 25 launches/min measured in LIVE01, plus migrations) and the
# reconnects a ban rule punishes.
PUMPPORTAL_PLAN: Final = ProviderPlan(
    Provider.PUMPPORTAL_FREE,
    day=PeriodLimits(credits=0, ws_messages=250_000, ws_bytes=500_000_000, reconnects=200),
    month=PeriodLimits(credits=0, ws_messages=6_000_000, ws_bytes=12_000_000_000, reconnects=3_000),
)
PLANS: Final = {plan.provider: plan for plan in (HELIUS_PLAN, PUMPPORTAL_PLAN)}


# Confirmed billings, by (provider, approval key). Only these count as BILLED.
LIVE02_HELIUS_BILLING: Final = BillingEvidence(
    provider=Provider.HELIUS_FREE,
    run_key="RH_SOLANA_LIVE_OBSERVATION_02",
    source="Helius dashboard (Usage), read by the operator before and after the run",
    cycle="2026-12-06..2027-01-06",
    dashboard_before=667,
    dashboard_after=1_026,
    requests=359,
    reserved_credits=377,
    by_method=(
        ("getMultipleAccounts", 231),
        ("getSignatureStatuses", 114),
        ("getTokenLargestAccounts", 12),
        ("getTransaction", 2),
    ),
    other_usage_between_readings="NONE (stated by the operator)",
)
# LIVE03: 322 HTTP attempts, 321 answered; the one unanswered attempt (a
# transport error, retried) was not billed. The dashboard rose by exactly 321.
# A second reconciliation, not a general price model: getTransaction was called
# once, so its reservation stays 10 (see `HELIUS_RESERVED_CREDITS`).
LIVE03_HELIUS_BILLING: Final = BillingEvidence(
    provider=Provider.HELIUS_FREE,
    run_key="RH_SOLANA_LIVE_OBSERVATION_03",
    source="Helius dashboard (Usage), read by the operator before and after the run",
    cycle="2026-12-06..2027-01-06",
    dashboard_before=1_063,
    dashboard_after=1_384,
    requests=321,
    reserved_credits=331,
    by_method=(
        ("getMultipleAccounts", 214),
        ("getSignatureStatuses", 101),
        ("getTokenLargestAccounts", 5),
        ("getTransaction", 1),
    ),
    other_usage_between_readings="NONE (stated by the operator; no provider process ran "
    "between the readings)",
)
CONFIRMED_BILLING: Final = {
    (item.provider, item.run_key): item for item in (LIVE02_HELIUS_BILLING, LIVE03_HELIUS_BILLING)
}


def expected_credits(by_method: dict[str, int]) -> tuple[int | None, str]:
    """Credits the calls are expected to be billed, or None when any method's
    cost is unknown (never filled in with a guess)."""
    total = 0
    bases: set[str] = set()
    for method, calls in by_method.items():
        cost, basis = HELIUS_EXPECTED_CREDITS.get(method, (None, CostBasis.DOCUMENTATION_CONFLICT))
        if cost is None:
            return None, f"UNKNOWN_COST:{method}"[:80]
        total += cost * int(calls)
        bases.add(basis.value)
    if not bases:
        return 0, "NO_CALLS"
    return total, "+".join(sorted(bases))


def credit_report(
    provider: str, period: str, period_start: str, reserved: int, by_method: dict[str, int]
) -> dict[str, object]:
    """EXPECTED (cost model), RESERVED (ledger, conservative), BILLED (provider record only)."""
    report: dict[str, object] = {"reserved": reserved, "reserved_basis": "LEDGER_RESERVATION"}
    if provider == Provider.HELIUS_FREE.value:
        expected, basis = expected_credits(by_method)
        report |= {"expected": expected, "expected_basis": basis}
    else:
        report |= {"expected": 0 if reserved == 0 else None, "expected_basis": "FREE_METHODS"}
    evidence = (
        CONFIRMED_BILLING.get((Provider(provider), period_start))
        if period == "RUN" and provider in Provider.__members__
        else None
    )
    if evidence is None:
        report |= {"billed": None, "billed_basis": "NOT_CONFIRMED_BY_PROVIDER"}
    else:
        report |= {
            "billed": evidence.billed_credits,
            "billed_basis": "PROVIDER_CONFIRMED",
            "billed_source": evidence.source,
            "billed_cycle": evidence.cycle,
            "dashboard_before": evidence.dashboard_before,
            "dashboard_after": evidence.dashboard_after,
            "other_usage_between_readings": evidence.other_usage_between_readings,
        }
    return report


def reserve_holds(plan: ProviderPlan = HELIUS_PLAN) -> bool:
    """Whether the plan keeps the reserve in any 31-day billing cycle."""
    allowed = int(HELIUS_FREE_MONTHLY_CREDITS * (1 - RESERVE_SHARE))
    day, month = plan.day.credits, plan.month.credits
    return day is not None and month is not None and day * 31 <= allowed and month <= allowed


__all__ = [
    "CONFIRMED_BILLING",
    "HELIUS_EXPECTED_CREDITS",
    "HELIUS_RESERVED_CREDITS",
    "LIVE02_HELIUS_BILLING",
    "LIVE03_HELIUS_BILLING",
    "BillingEvidence",
    "CostBasis",
    "credit_report",
    "expected_credits",
    "HELIUS_DAILY_CREDITS",
    "HELIUS_FREE_MONTHLY_CREDITS",
    "HELIUS_FREE_RPS",
    "HELIUS_METHOD_CREDITS",
    "HELIUS_MONTHLY_CREDITS",
    "HELIUS_PLAN",
    "HELIUS_WS_CONNECTION_CREDITS",
    "HELIUS_WS_CREDITS_PER_100KB",
    "MAX_MULTIPLE_ACCOUNTS",
    "MAX_SIGNATURE_STATUSES",
    "PLANS",
    "PUMPPORTAL_PLAN",
    "RESERVE_SHARE",
    "PeriodLimits",
    "Provider",
    "ProviderPlan",
    "UnknownMethodCost",
    "helius_credits",
    "helius_ws_credits",
    "reserve_holds",
]
