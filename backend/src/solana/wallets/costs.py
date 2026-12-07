"""A cost model for later wallet analysis (RH_SOLANA_WALLET_GRAPH_01). Model only.

Nothing here calls a provider; this module prices a *plan*. Credit costs are
taken from Helius' public documentation (helius.dev/docs/billing/credits,
read 2026-12-07, undated pages): getSignaturesForAddress, getTransaction,
getMultipleAccounts and getAccountInfo are 1 credit each; standard
WebSockets (accountSubscribe) are billed by bandwidth, 2 credits per 0.1 MB.
The LIVE02 bill confirmed getTransaction at 1 credit billed, while this
system's ledger *reserves* 10 per call by decision (`src.solana.live.costs`);
both are shown, and budgets are enforced on the reservation.

Assumptions are explicit parameters, never facts: how many transactions a
wallet's history needs, how often a wallet is already known, the share of
service wallets, retries. A projection is not a guaranteed free capacity:
the provider plan, prices and limits can change, and real histories vary by
orders of magnitude (a bot wallet can have millions of transactions; the
transaction cap per wallet is what bounds the cost).
"""

import math
from dataclasses import asdict, dataclass
from typing import Any, Final

BILLED_CREDITS: Final = {
    "getSignaturesForAddress": 1,
    "getTransaction": 1,
    "getMultipleAccounts": 1,
    "getAccountInfo": 1,
}
RESERVED_CREDITS: Final = {
    "getSignaturesForAddress": 1,
    "getTransaction": 10,  # reserved by decision (src.solana.live.costs), billed 1
    "getMultipleAccounts": 1,
    "getAccountInfo": 1,
}
WS_CREDITS_PER_MB: Final = 20  # 2 credits per 0.1 MB, uncompressed
SIGNATURES_PER_PAGE: Final = 1000  # getSignaturesForAddress limit maximum
ACCOUNTS_PER_CALL: Final = 100  # getMultipleAccounts maximum
INTERNAL_DAY_LIMIT: Final = 20_000
INTERNAL_MONTH_LIMIT: Final = 600_000
PROVIDER_PLAN_MONTH: Final = 1_000_000  # confirmed LIVE02 plan; not a guarantee
DAYS_PER_MONTH: Final = 30


@dataclass(frozen=True)
class Assumptions:
    """One analysis plan. Every field is an assumption to be revisited."""

    name: str
    signatures_scanned: int  # signatures listed per newly analysed wallet (bounds pages)
    transactions_fetched: int  # full transactions fetched per newly analysed wallet (cap)
    depth: int  # funding hops followed (≤ 2)
    funders_per_wallet: int  # funders followed per hop (fan-out)
    reuse_rate: float  # share of reached wallets already in the memory (no new history)
    service_share: float  # share of reached funders that are known services (not expanded)
    reanalysis_per_day: float  # share of known wallets re-checked per day (incremental)
    incremental_transactions: int  # transactions fetched per incremental re-check
    retry_rate: float  # extra calls from retries, as a share
    subscriptions: int = 0  # accountSubscribe streams held (e.g. creator wallets watched)
    ws_mb_per_subscription_day: float = 0.0  # notification volume per stream per day

    def checked(self) -> "Assumptions":
        if not 0 <= self.depth <= 2:
            raise ValueError("depth is 0..2 (the graph's hard bound)")
        for name in ("reuse_rate", "service_share", "reanalysis_per_day", "retry_rate"):
            value = getattr(self, name)
            if not 0 <= value <= 1:
                raise ValueError(f"{name} is a share 0..1")
        if self.transactions_fetched < 0 or self.signatures_scanned < 0:
            raise ValueError("counts are not negative")
        return self


LEAN: Final = Assumptions(
    name="lean",
    signatures_scanned=1000,
    transactions_fetched=10,
    depth=1,
    funders_per_wallet=1,
    reuse_rate=0.5,
    service_share=0.5,
    reanalysis_per_day=0.02,
    incremental_transactions=2,
    retry_rate=0.05,
)
DEEP: Final = Assumptions(
    name="deep",
    signatures_scanned=2000,
    transactions_fetched=50,
    depth=2,
    funders_per_wallet=3,
    reuse_rate=0.3,
    service_share=0.3,
    reanalysis_per_day=0.05,
    incremental_transactions=5,
    retry_rate=0.1,
    subscriptions=100,
    ws_mb_per_subscription_day=0.5,
)


def _calls_per_new_history(plan: Assumptions) -> dict[str, float]:
    pages = max(1, math.ceil(plan.signatures_scanned / SIGNATURES_PER_PAGE))
    return {
        "getSignaturesForAddress": pages,
        "getTransaction": plan.transactions_fetched,
        "getMultipleAccounts": 1 / ACCOUNTS_PER_CALL,  # account type check, batched
    }


def histories_per_new_wallet(plan: Assumptions) -> float:
    """Histories fetched for one new wallet: itself plus new, non-service funders."""
    plan.checked()
    total = 1.0
    reached = 1.0
    for _ in range(plan.depth):
        reached = reached * plan.funders_per_wallet * (1 - plan.service_share)
        total += reached * (1 - plan.reuse_rate)
    return total


def project(
    plan: Assumptions, new_wallets_per_day: int, *, known_wallets: int = 0
) -> dict[str, Any]:
    """Daily and monthly credits (billed per docs; reserved per local ledger)."""
    plan.checked()
    if new_wallets_per_day < 0 or known_wallets < 0:
        raise ValueError("wallet counts are not negative")
    histories = new_wallets_per_day * histories_per_new_wallet(plan)
    per_history = _calls_per_new_history(plan)
    calls = {method: histories * count for method, count in per_history.items()}
    rechecks = known_wallets * plan.reanalysis_per_day
    calls["getSignaturesForAddress"] += rechecks  # one page with `until` = last seen signature
    calls["getTransaction"] += rechecks * plan.incremental_transactions
    calls = {method: count * (1 + plan.retry_rate) for method, count in calls.items()}
    billed = sum(BILLED_CREDITS[method] * count for method, count in calls.items())
    reserved = sum(RESERVED_CREDITS[method] * count for method, count in calls.items())
    ws = plan.subscriptions * plan.ws_mb_per_subscription_day * WS_CREDITS_PER_MB
    billed_day = math.ceil(billed + ws)
    reserved_day = math.ceil(reserved + ws)
    return {
        "plan": asdict(plan),
        "new_wallets_per_day": new_wallets_per_day,
        "known_wallets": known_wallets,
        "histories_per_day": round(histories, 1),
        "calls_per_day": {method: math.ceil(count) for method, count in calls.items()},
        "websocket_credits_per_day": math.ceil(ws),
        "billed_credits_per_day": billed_day,
        "reserved_credits_per_day": reserved_day,
        "billed_credits_per_month": billed_day * DAYS_PER_MONTH,
        "reserved_credits_per_month": reserved_day * DAYS_PER_MONTH,
        "fits_internal_day_limit": reserved_day <= INTERNAL_DAY_LIMIT,
        "fits_internal_month_limit": reserved_day * DAYS_PER_MONTH <= INTERNAL_MONTH_LIMIT,
        "within_provider_plan_month": billed_day * DAYS_PER_MONTH <= PROVIDER_PLAN_MONTH,
        "note": "Model, not a promise: assumptions above; no free capacity is guaranteed.",
    }


def scenarios(known_wallets: int = 0) -> list[dict[str, Any]]:
    return [
        project(plan, count, known_wallets=known_wallets)
        for plan in (LEAN, DEEP)
        for count in (100, 1000, 10000)
    ]


__all__ = [
    "BILLED_CREDITS",
    "DEEP",
    "INTERNAL_DAY_LIMIT",
    "INTERNAL_MONTH_LIMIT",
    "LEAN",
    "PROVIDER_PLAN_MONTH",
    "RESERVED_CREDITS",
    "Assumptions",
    "histories_per_new_wallet",
    "project",
    "scenarios",
]
