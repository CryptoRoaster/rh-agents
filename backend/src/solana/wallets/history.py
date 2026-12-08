"""A wallet's history as far as it was read: pages, coverage, profiles. No RPC.

`getSignaturesForAddress` lists a wallet's transactions **newest first**, a
page at a time (`before` walks back, `until` stops at a known signature). One
page is therefore never "the history": its oldest entry is only the oldest
*read*, not the wallet's first transaction. The start of a history is reached
only when a page walking back returns fewer entries than asked for.

Coverage, per wallet:

- HISTORY_COMPLETE: walked back to the start, no known gap, every listed
  successful transaction decoded. Only then may a first funding be named.
- HISTORY_TRUNCATED: older history exists that was not read (page limit).
- HISTORY_PARTIAL: a known gap between newer and older pages, or listed
  transactions whose details are still pending.
- HISTORY_UNAVAILABLE: the history could not be read (an error, attempts used).
- ANALYSIS_PENDING: not analysed yet.
- ANALYSIS_BUDGET_EXHAUSTED: stopped by the shared budget or the approval.

Profiles bound the provider work per run. The effective limit is always the
smallest of approval, budget, profile, wallet, transaction and time limits;
nothing escalates a profile, and DEEP is defined but disabled.
"""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from src.solana.address import Base58Error, decode_fixed
from src.solana.live.costs import HELIUS_RESERVED_CREDITS

MAX_PAGE_SIZE: Final = 1000  # the RPC method's own maximum


class Coverage(StrEnum):
    HISTORY_COMPLETE = "HISTORY_COMPLETE"
    HISTORY_PARTIAL = "HISTORY_PARTIAL"
    HISTORY_TRUNCATED = "HISTORY_TRUNCATED"
    HISTORY_UNAVAILABLE = "HISTORY_UNAVAILABLE"
    ANALYSIS_PENDING = "ANALYSIS_PENDING"
    ANALYSIS_BUDGET_EXHAUSTED = "ANALYSIS_BUDGET_EXHAUSTED"


class HistoryError(ValueError):
    """A signature page that is not a well-formed, newest-first list."""


def checked_signature(value: object) -> str:
    if not isinstance(value, str):
        raise HistoryError("a signature is text")
    try:
        if not any(decode_fixed(value, 64)):
            raise HistoryError("a signature is not all zero")
    except Base58Error as error:
        raise HistoryError("a signature is a 64-byte base58 value") from error
    return value


@dataclass(frozen=True)
class SignatureInfo:
    signature: str
    slot: int
    block_time: datetime | None
    failed: bool
    confirmation: str | None


def parse_page(raw: object, *, limit: int) -> list[SignatureInfo]:
    """A `getSignaturesForAddress` result: bounded, newest first, no duplicates."""
    if not isinstance(raw, list) or len(raw) > limit:
        raise HistoryError("a signature page is a list within its limit")
    page: list[SignatureInfo] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise HistoryError("a signature entry is an object")
        signature = checked_signature(item.get("signature"))
        slot = item.get("slot")
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            raise HistoryError("a signature entry needs its slot")
        if page and slot > page[-1].slot:
            raise HistoryError("a signature page is newest first")
        if signature in seen:
            raise HistoryError("a signature listed twice in one page")
        seen.add(signature)
        when = item.get("blockTime")
        confirmation = item.get("confirmationStatus")
        page.append(
            SignatureInfo(
                signature=signature,
                slot=slot,
                block_time=(
                    datetime.fromtimestamp(when, UTC)
                    if isinstance(when, int) and not isinstance(when, bool) and when >= 0
                    else None
                ),
                failed=item.get("err") is not None,
                confirmation=confirmation.upper() if isinstance(confirmation, str) else None,
            )
        )
    return page


@dataclass(frozen=True)
class AnalysisProfile:
    name: str
    enabled: bool
    max_primary_wallets: int
    max_hops: int  # provider investigation depth (not the graph query depth)
    max_signature_pages: int
    page_size: int
    max_transactions_per_wallet: int
    max_funders_followed: int  # per primary wallet
    max_funder_signature_pages: int
    max_funder_transactions: int
    max_duration_seconds: int
    max_attempts_per_wallet: int
    # Distinct addresses one run may investigate, funders included (None: no
    # cap beyond primaries x (1 + funders)).
    max_total_addresses: int | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.page_size <= MAX_PAGE_SIZE:
            raise ValueError("A page holds 1..1000 signatures")
        if not 0 <= self.max_hops <= 2:
            raise ValueError("At most two hops are ever investigated")
        if self.max_funders_followed and self.max_hops < 1:
            raise ValueError("Following a funder is a hop")
        if self.max_total_addresses is not None and self.max_total_addresses < 1:
            raise ValueError("An address cap is positive")


LEAN_PILOT: Final = AnalysisProfile(
    name="LEAN_PILOT",
    enabled=True,
    max_primary_wallets=25,
    max_hops=1,
    max_signature_pages=1,
    page_size=1000,
    max_transactions_per_wallet=10,
    max_funders_followed=1,
    max_funder_signature_pages=1,
    max_funder_transactions=5,
    max_duration_seconds=1800,
    max_attempts_per_wallet=2,
    max_total_addresses=50,
)
LEAN: Final = AnalysisProfile(
    name="LEAN",
    enabled=True,
    max_primary_wallets=100,
    max_hops=1,
    max_signature_pages=1,
    page_size=1000,
    max_transactions_per_wallet=10,
    max_funders_followed=1,
    max_funder_signature_pages=1,
    max_funder_transactions=5,
    max_duration_seconds=3600,
    max_attempts_per_wallet=2,
    max_total_addresses=200,
)
# Defined for planning only: refused by every run (`enabled=False`).
DEEP: Final = AnalysisProfile(
    name="DEEP",
    enabled=False,
    max_primary_wallets=1000,
    max_hops=2,
    max_signature_pages=5,
    page_size=1000,
    max_transactions_per_wallet=50,
    max_funders_followed=3,
    max_funder_signature_pages=2,
    max_funder_transactions=20,
    max_duration_seconds=7200,
    max_attempts_per_wallet=3,
    max_total_addresses=4000,
)
PROFILES: Final = {item.name: item for item in (LEAN_PILOT, LEAN, DEEP)}


@dataclass(frozen=True)
class ApprovalCaps:
    """What one approval allows (the ledger enforces it again per request)."""

    wallet_limit: int
    request_limit: int
    credit_limit: int
    max_duration_seconds: int


# Per-request reservations: the one table every ledger uses (conservative), and
# what a call is expected to bill. getSignaturesForAddress is documented as both
# 1 and 10 credits: expected at the lower, reserved at the higher.
METHODS: Final = ("getSignaturesForAddress", "getTransaction", "getMultipleAccounts")
RESERVED: Final = {method: HELIUS_RESERVED_CREDITS[method] for method in METHODS}
EXPECTED: Final = {"getSignaturesForAddress": 1, "getTransaction": 1, "getMultipleAccounts": 1}


def hard_maximum(profile: AnalysisProfile, primaries: int) -> dict[str, int]:
    """The most a run can reserve: every limit used, no cache hit, no early stop.

    Every request path of a run is in here: per primary its signature pages
    (older, newer and gap pages share one page budget), its transactions and
    one `getMultipleAccounts` check of its chosen funders; per funder its
    pages and transactions. A request is one HTTP attempt: the live port does
    not retry (a retry would be a new, separately reserved request, and none
    is made), so attempts = requests. A funder that is also a primary is
    counted in both roles, which only over-counts."""
    per_primary_requests = (
        profile.max_signature_pages + profile.max_transactions_per_wallet + 1
    )  # + one getMultipleAccounts check of the chosen funder
    per_funder_requests = profile.max_funder_signature_pages + profile.max_funder_transactions
    funders = profile.max_funders_followed if profile.max_hops >= 1 else 0
    credits_primary = (
        profile.max_signature_pages * RESERVED["getSignaturesForAddress"]
        + profile.max_transactions_per_wallet * RESERVED["getTransaction"]
        + RESERVED["getMultipleAccounts"]
    )
    credits_funder = (
        profile.max_funder_signature_pages * RESERVED["getSignaturesForAddress"]
        + profile.max_funder_transactions * RESERVED["getTransaction"]
    )
    return {
        "primaries": primaries,
        "funders": primaries * funders,
        "wallets": primaries * (1 + funders),
        "requests": primaries * (per_primary_requests + funders * per_funder_requests),
        "reserved_credits": primaries * (credits_primary + funders * credits_funder),
    }


def effective_limits(
    profile: AnalysisProfile,
    approval: ApprovalCaps,
    *,
    requested_wallets: int,
    budget_remaining: int | None,
) -> dict[str, Any]:
    """The smallest of every limit, and which one binds. Never more than asked."""
    if not profile.enabled:
        raise ValueError(f"Profile {profile.name} is not enabled")
    funders = profile.max_funders_followed if profile.max_hops >= 1 else 0
    candidates = {
        "requested": requested_wallets,
        "profile": profile.max_primary_wallets,
        "approval_wallets": approval.wallet_limit // (1 + funders),
    }
    primaries = max(0, min(candidates.values()))
    binding = min(candidates, key=lambda name: candidates[name])
    credit_cap = approval.credit_limit
    if budget_remaining is not None:
        credit_cap = min(credit_cap, budget_remaining)
    while primaries and (
        hard_maximum(profile, primaries)["reserved_credits"] > credit_cap
        or hard_maximum(profile, primaries)["requests"] > approval.request_limit
    ):
        primaries -= 1
        binding = "credits_or_requests"
    return {
        "primaries": primaries,
        "binding": binding,
        "duration_seconds": min(profile.max_duration_seconds, approval.max_duration_seconds),
        "hard_maximum": hard_maximum(profile, primaries),
        "credit_cap": credit_cap,
        "request_cap": approval.request_limit,
        "profile": asdict(profile),
    }


def coverage_of(
    *,
    pages_read: int,
    reached_start: bool,
    gaps: Sequence[Mapping[str, Any]],
    pending: int,
    error: str | None,
    budget_stopped: bool,
) -> Coverage:
    if budget_stopped:
        return Coverage.ANALYSIS_BUDGET_EXHAUSTED
    if pages_read == 0:
        return Coverage.HISTORY_UNAVAILABLE if error else Coverage.ANALYSIS_PENDING
    if gaps or pending:
        return Coverage.HISTORY_PARTIAL
    if not reached_start:
        return Coverage.HISTORY_TRUNCATED
    return Coverage.HISTORY_COMPLETE


def choose_transactions(open_signatures: Sequence[SignatureInfo], limit: int) -> list[str]:
    """Which listed transactions to decode first: oldest (funding) and newest
    (where proceeds went), alternately; failed ones never (they moved nothing)."""
    usable = sorted(
        (item for item in open_signatures if not item.failed),
        key=lambda item: (item.slot, item.signature),
    )
    chosen: list[str] = []
    low, high = 0, len(usable) - 1
    take_oldest = True
    while low <= high and len(chosen) < limit:
        if take_oldest:
            chosen.append(usable[low].signature)
            low += 1
        else:
            chosen.append(usable[high].signature)
            high -= 1
        take_oldest = not take_oldest
    return chosen


__all__ = [
    "DEEP",
    "EXPECTED",
    "LEAN",
    "LEAN_PILOT",
    "MAX_PAGE_SIZE",
    "PROFILES",
    "RESERVED",
    "AnalysisProfile",
    "ApprovalCaps",
    "Coverage",
    "HistoryError",
    "SignatureInfo",
    "checked_signature",
    "choose_transactions",
    "coverage_of",
    "effective_limits",
    "hard_maximum",
    "parse_page",
]
