"""The LIVE04 cost review changes nothing, and its arithmetic matches the code.

`docs/helius-cost-review-live04.md` reviews the cost model against the LIVE04
billing reading. These tests pin the model it reviewed, so a later change to a
reservation, an expected cost or a cap is a visible decision, not a side
effect, and they recompute the memo's figures from the cost module itself.
"""

from src.solana.live import costs

# The memo's inputs: the operator's dashboard readings and the run's ledger.
DASHBOARD_BEFORE, DASHBOARD_AFTER = 1_384, 3_277
REQUESTS = 1_894
BY_METHOD = {
    "getTransaction": 534,
    "getSignaturesForAddress": 232,
    "getMultipleAccounts": 731,
    "getSignatureStatuses": 89,
    "getTokenLargestAccounts": 308,
}
RESERVED = 8_788
MINUTES = 76


def test_the_reservations_and_caps_are_unchanged() -> None:
    assert costs.HELIUS_RESERVED_CREDITS == {
        "getAccountInfo": 1,
        "getMultipleAccounts": 1,
        "getSignatureStatuses": 1,
        "getTokenLargestAccounts": 1,
        "getTransaction": 10,
        "getSignaturesForAddress": 10,
    }
    assert costs.HELIUS_DAILY_CREDITS == 20_000
    assert costs.HELIUS_MONTHLY_CREDITS == 600_000
    assert costs.HELIUS_FREE_MONTHLY_CREDITS == 1_000_000
    assert costs.RESERVE_SHARE == 0.20
    assert costs.HELIUS_PLAN.day.requests == 25_000
    assert costs.HELIUS_PLAN.month.requests == 700_000


def test_the_expected_costs_are_unchanged_and_gsfa_stays_unknown() -> None:
    expected = costs.HELIUS_EXPECTED_CREDITS
    assert expected["getSignaturesForAddress"] == (None, costs.CostBasis.DOCUMENTATION_CONFLICT)
    assert expected["getTransaction"] == (1, costs.CostBasis.PROVIDER_CONFIRMED)
    # LIVE04 is not recorded as a confirmed billing: the review is a memo.
    assert {key for _, key in costs.CONFIRMED_BILLING} == {
        "RH_SOLANA_LIVE_OBSERVATION_02",
        "RH_SOLANA_LIVE_OBSERVATION_03",
    }
    assert costs.expected_credits(BY_METHOD) == (None, "UNKNOWN_COST:getSignaturesForAddress")


def test_the_memo_arithmetic_follows_from_the_cost_module() -> None:
    assert sum(BY_METHOD.values()) == REQUESTS
    reserved = sum(costs.helius_credits(method) * calls for method, calls in BY_METHOD.items())
    assert reserved == RESERVED
    billed = DASHBOARD_AFTER - DASHBOARD_BEFORE
    assert billed == REQUESTS - 1  # the one-credit difference the memo explains
    # Unbilled u and ten-credit m cancel when u = 9m + 1; at most 189 such calls.
    bound = max(m for m in range(REQUESTS) if 10 * m <= billed)
    assert bound == 189
    # Hypothetical reservations in the memo's table.
    others = REQUESTS - BY_METHOD["getTransaction"] - BY_METHOD["getSignaturesForAddress"]
    table = {
        (gtx, gsfa): BY_METHOD["getTransaction"] * gtx
        + BY_METHOD["getSignaturesForAddress"] * gsfa
        + others
        for gtx, gsfa in ((10, 10), (10, 1), (1, 10), (1, 1))
    }
    assert table == {(10, 10): 8_788, (10, 1): 6_700, (1, 10): 3_982, (1, 1): 1_894}
    minutes = {
        key: round(costs.HELIUS_DAILY_CREDITS / (value / MINUTES)) for key, value in table.items()
    }
    assert minutes == {(10, 10): 173, (10, 1): 227, (1, 10): 382, (1, 1): 803}
    assert 31 * costs.HELIUS_DAILY_CREDITS <= costs.HELIUS_FREE_MONTHLY_CREDITS * (
        1 - costs.RESERVE_SHARE
    )
