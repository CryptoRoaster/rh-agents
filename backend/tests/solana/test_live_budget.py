"""The provider budget: hard caps, rolling windows, retries, fail closed."""

import pytest
from pydantic import ValidationError

from src.solana.live.budget import Budget, BudgetCounters, BudgetExhausted, BudgetLimits


def small(**changes: int) -> BudgetLimits:
    base = {
        "max_rpc_requests": 3,
        "max_http_attempts": 4,
        "max_retries": 1,
        "max_ws_messages": 5,
        "max_ws_bytes": 100,
        "max_reconnects": 1,
        "max_rpc_per_minute": 2,
        "max_ws_messages_per_minute": 4,
        "max_backfill_transactions": 1,
        "max_enrichments": 1,
    }
    return BudgetLimits(**(base | changes))


def test_the_request_cap_is_hard_and_stays_exhausted():
    budget = Budget(small(max_rpc_per_minute=10))
    for at in range(3):
        budget.rpc_request("getTransaction", float(at))
    with pytest.raises(BudgetExhausted) as raised:
        budget.rpc_request("getTransaction", 10.0)
    assert raised.value.code == "RPC_REQUESTS_EXHAUSTED"
    assert budget.exhausted == "RPC_REQUESTS_EXHAUSTED"
    # Once exhausted, nothing else is admitted either: fail closed.
    with pytest.raises(BudgetExhausted):
        budget.ws_message(1, 11.0)
    with pytest.raises(BudgetExhausted):
        budget.ensure_open()
    assert budget.counters().rpc_by_method == {"getTransaction": 3}


def test_the_rolling_minute_throttles_rpc_and_reopens():
    budget = Budget(small())
    budget.rpc_request("a", 0.0)
    budget.rpc_request("a", 10.0)
    assert budget.rpc_wait(20.0) == pytest.approx(40.0)
    with pytest.raises(BudgetExhausted):
        budget.rpc_request("a", 20.0)  # a caller that did not wait is stopped


def test_the_rolling_minute_admits_again_after_the_window():
    budget = Budget(small(max_rpc_requests=3))
    budget.rpc_request("a", 0.0)
    budget.rpc_request("a", 10.0)
    assert budget.rpc_wait(60.0) == 0.0
    budget.rpc_request("a", 60.0)
    assert budget["rpc_requests"] == 3


def test_ws_messages_bytes_and_rate_are_capped():
    by_count = Budget(small())
    for at in range(4):
        by_count.ws_message(1, at * 20.0)
    by_count.ws_message(1, 100.0)
    with pytest.raises(BudgetExhausted, match="WS_MESSAGES_EXHAUSTED"):
        by_count.ws_message(1, 200.0)
    by_bytes = Budget(small())
    by_bytes.ws_message(90, 0.0)
    with pytest.raises(BudgetExhausted, match="WS_BYTES_EXHAUSTED"):
        by_bytes.ws_message(11, 1.0)
    by_rate = Budget(small())
    for _ in range(4):
        by_rate.ws_message(1, 0.0)
    with pytest.raises(BudgetExhausted, match="WS_MESSAGE_RATE_EXCEEDED"):
        by_rate.ws_message(1, 0.5)


def test_retries_reconnects_and_attempts_each_have_a_budget():
    budget = Budget(small())
    budget.retry("HTTP_429")
    with pytest.raises(BudgetExhausted, match="RETRY_BUDGET_EXHAUSTED"):
        budget.retry("HTTP_429")
    assert Budget(small()).counters().provider_errors == {}
    reconnects = Budget(small())
    reconnects.reconnect()
    with pytest.raises(BudgetExhausted, match="RECONNECTS_EXHAUSTED"):
        reconnects.reconnect()
    attempts = Budget(small())
    for _ in range(4):
        attempts.http_attempt()
    with pytest.raises(BudgetExhausted, match="HTTP_ATTEMPTS_EXHAUSTED"):
        attempts.http_attempt()


def test_backfill_and_enrichment_caps_refuse_without_stopping():
    budget = Budget(small())
    assert budget.backfill_transaction() is True
    assert budget.backfill_transaction() is False
    assert budget.enrichment() is True
    assert budget.enrichment() is False
    assert budget.exhausted is None


def test_backoff_is_deterministic_and_capped():
    budget = Budget(small(backoff_base_ms=500, backoff_max_ms=4_000))
    assert [budget.backoff_seconds(n) for n in range(5)] == [0.5, 1.0, 2.0, 4.0, 4.0]
    assert budget.backoff_seconds(10_000) == 4.0


def test_retry_after_is_honoured_up_to_the_cap_only():
    budget = Budget(small(max_retry_after_seconds=60))
    assert budget.retry_after_seconds("2", 0) == 2.0
    assert budget.retry_after_seconds("0", 0) == 1.0
    assert budget.retry_after_seconds("soon", 1) == budget.backoff_seconds(1)
    with pytest.raises(BudgetExhausted, match="PROVIDER_RETRY_AFTER_TOO_LONG"):
        budget.retry_after_seconds("3600", 0)


def test_counters_resume_from_a_stored_state():
    budget = Budget(small(), BudgetCounters(rpc_requests=3, rpc_by_method={"x": 3}))
    with pytest.raises(BudgetExhausted):
        budget.rpc_request("x", 0.0)


@pytest.mark.parametrize(
    "changes",
    [
        {"max_rpc_requests": 10, "max_http_attempts": 5},
        {"backoff_base_ms": 10, "backoff_max_ms": 5},
        {"max_rpc_requests": 3, "max_backfill_transactions": 2, "max_enrichments": 2},
        {"max_concurrency": 0},
        {"max_rpc_requests": 0},
    ],
)
def test_incoherent_limits_are_refused(changes):
    with pytest.raises(ValidationError):
        small(**changes)
