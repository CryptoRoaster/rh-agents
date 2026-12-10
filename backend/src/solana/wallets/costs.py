"""A cost model for later wallet analysis (RH_SOLANA_WALLET_GRAPH_01). Model only.

Nothing here calls a provider; this module prices a *plan*. Credit costs are
taken from Helius' public documentation (helius.dev/docs/billing/credits,
read 2026-12-07, undated pages): getSignaturesForAddress, getTransaction,
getMultipleAccounts and getAccountInfo are 1 credit each; standard
WebSockets (accountSubscribe) are billed by bandwidth, 2 credits per 0.1 MB.
The LIVE02 bill confirmed getTransaction at 1 credit billed, while this
system's ledger *reserves* 10 per call by decision (`src.solana.live.costs`);
getSignaturesForAddress is documented as 1 (credits page) and as 10 (method
reference) — reserved at 10, its expected cost is shown both ways. Budgets
are enforced on the reservation. Reservations come from the one table the
ledgers use (`HELIUS_RESERVED_CREDITS`); this module never has its own.

Assumptions are explicit parameters, never facts: how many transactions a
wallet's history needs, how often a wallet is already known, the share of
service wallets, retries. A projection is not a guaranteed free capacity:
the provider plan, prices and limits can change, and real histories vary by
orders of magnitude (a bot wallet can have millions of transactions; the
transaction cap per wallet is what bounds the cost).
"""

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Final

from src.solana.live.costs import HELIUS_RESERVED_CREDITS
from src.solana.providerbudget.ledger import (
    HELIUS_PERIOD_2026_12,
    OPERATOR_STATEMENT_2026_12,
    LedgerPlan,
)
from src.solana.wallets.history import LEAN as LEAN_PROFILE
from src.solana.wallets.history import LEAN_PILOT, AnalysisProfile, hard_maximum

BILLED_CREDITS: Final = {
    "getSignaturesForAddress": 1,
    "getTransaction": 1,
    "getMultipleAccounts": 1,
    "getAccountInfo": 1,
}
RESERVED_CREDITS: Final = {
    method: HELIUS_RESERVED_CREDITS[method]
    for method in (
        "getSignaturesForAddress",
        "getTransaction",
        "getMultipleAccounts",
        "getAccountInfo",
    )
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


# --- the wallet-graph pilot (RH_SOLANA_WALLET_GRAPH_LIVE_01) -------------------------

# Daily shares of the shared provider budget (src.solana.providerbudget).
CONSUMER_DAY_SHARES: Final = dict(LedgerPlan().consumer_day_limits)


@dataclass(frozen=True)
class PilotAssumptions:
    """Assumptions for one analysis run. Each is a guess to be measured, never a fact."""

    cache_hit_rate: float = 0.0  # first run: nothing cached yet
    funder_found_rate: float = 0.6  # share of primaries whose fetched txs name a funder
    funder_followable_rate: float = 0.5  # of those: not a service, not a hub, not analysed
    transactions_listed: int = 10  # successful transactions listed per wallet (capped)
    funder_transactions_listed: int = 5
    complete_share: float = 0.3  # share whose whole history fits the caps (UNVERIFIED)

    def checked(self) -> "PilotAssumptions":
        for name in (
            "cache_hit_rate",
            "funder_found_rate",
            "funder_followable_rate",
            "complete_share",
        ):
            if not 0 <= getattr(self, name) <= 1:
                raise ValueError(f"{name} is a share 0..1")
        return self


def _expected_credits(calls: dict[str, float], *, signatures_at: int) -> float:
    return sum(
        (signatures_at if method == "getSignaturesForAddress" else BILLED_CREDITS[method]) * count
        for method, count in calls.items()
    )


def pilot_projection(
    wallets: int,
    *,
    profile: AnalysisProfile | None = None,
    assume: PilotAssumptions | None = None,
    day_reserved_already: int = 0,
) -> dict[str, Any]:
    """Expected and reserved credits of one run over `wallets` primaries, and the
    hard maximum (every cap used, no cache hit). The maximum is what the ledger
    must allow; the expectation is what the bill is likely to show."""
    assume = (assume or PilotAssumptions()).checked()
    if wallets < 0:
        raise ValueError("wallet counts are not negative")
    chosen = profile or (LEAN_PILOT if wallets <= LEAN_PILOT.max_primary_wallets else LEAN_PROFILE)
    primaries = min(wallets, chosen.max_primary_wallets)
    tx_primary = min(chosen.max_transactions_per_wallet, assume.transactions_listed)
    tx_funder = min(chosen.max_funder_transactions, assume.funder_transactions_listed)
    found = primaries * assume.funder_found_rate if chosen.max_hops >= 1 else 0.0
    followed = min(found * assume.funder_followable_rate, primaries * chosen.max_funders_followed)
    miss = 1 - assume.cache_hit_rate
    calls = {
        "getSignaturesForAddress": primaries * chosen.max_signature_pages
        + followed * chosen.max_funder_signature_pages,
        "getTransaction": (primaries * tx_primary + followed * tx_funder) * miss,
        "getMultipleAccounts": found,  # one account check per primary with a candidate
    }
    reserved = sum(RESERVED_CREDITS[method] * count for method, count in calls.items())
    expected_low = _expected_credits(calls, signatures_at=1)
    expected_high = _expected_credits(calls, signatures_at=10)
    maximum = hard_maximum(chosen, primaries)
    day_room = INTERNAL_DAY_LIMIT - day_reserved_already
    others = CONSUMER_DAY_SHARES["ATLAS"] + CONSUMER_DAY_SHARES["MONITORING"]
    discovery_left = max(
        0, min(CONSUMER_DAY_SHARES["DISCOVERY"], day_room - maximum["reserved_credits"] - others)
    )
    return {
        "wallets_requested": wallets,
        "profile": chosen.name,
        "primaries": primaries,
        "not_in_this_run": wallets - primaries,
        "funders_expected": round(followed, 1),
        "requests_expected": math.ceil(sum(calls.values())),
        "calls_expected": {method: math.ceil(count) for method, count in calls.items()},
        "expected_credits": {
            "if_signatures_bill_1": math.ceil(expected_low),
            "if_signatures_bill_10": math.ceil(expected_high),
            "basis": "getTransaction/getMultipleAccounts billed 1 (LIVE02 confirmed); "
            "getSignaturesForAddress: documentation conflict 1 vs 10",
        },
        "reserved_credits_expected": math.ceil(reserved),
        "hard_maximum": maximum,
        "cache_hit_rate": assume.cache_hit_rate,
        "coverage_expected": {
            "HISTORY_COMPLETE": math.floor(primaries * assume.complete_share),
            "basis": "ASSUMPTION (UNVERIFIED): no creator history has been read yet",
        },
        "fits_wallet_intel_day_share": maximum["reserved_credits"]
        <= CONSUMER_DAY_SHARES["WALLET_INTEL"],
        "fits_internal_day_limit": maximum["reserved_credits"] <= day_room,
        "discovery_room_left_today": discovery_left,
        # Reserved and billed credits are different quantities: kept apart.
        "billing_period": {
            "period_id": HELIUS_PERIOD_2026_12.period_id,
            "internal_reserved_cap": HELIUS_PERIOD_2026_12.reserved_limit,
            "this_run_hard_maximum_reserved": maximum["reserved_credits"],
            "other_reservations": "UNKNOWN offline: read them from the ledger's BILLING counter",
            "provider_plan_credits": HELIUS_PERIOD_2026_12.provider_plan_credits,
            "billed_per_operator_statement": OPERATOR_STATEMENT_2026_12.credits_used,
            "billed_left_before_run": HELIUS_PERIOD_2026_12.provider_plan_credits
            - OPERATOR_STATEMENT_2026_12.credits_used,
            "this_run_expected_billed_at_most": math.ceil(expected_high),
        },
        "assumptions": asdict(assume),
        "note": "Hard maxima are enforced by the ledger; expectations are not promises.",
    }


def pilot_scenarios(counts: Sequence[int] = (10, 25, 50, 100)) -> list[dict[str, Any]]:
    return [pilot_projection(count) for count in counts]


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
    "CONSUMER_DAY_SHARES",
    "Assumptions",
    "PilotAssumptions",
    "histories_per_new_wallet",
    "pilot_projection",
    "pilot_scenarios",
    "project",
    "scenarios",
]
