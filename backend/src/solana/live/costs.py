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
  the RPC method reference says 10 — counted as 10.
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
HELIUS_WS_CREDITS_PER_100KB: Final = 2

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


def reserve_holds(plan: ProviderPlan = HELIUS_PLAN) -> bool:
    """Whether the plan keeps the reserve in any 31-day billing cycle."""
    allowed = int(HELIUS_FREE_MONTHLY_CREDITS * (1 - RESERVE_SHARE))
    day, month = plan.day.credits, plan.month.credits
    return day is not None and month is not None and day * 31 <= allowed and month <= allowed


__all__ = [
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
