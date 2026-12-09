"""Bounded JSON-RPC: every attempt counted, retries budgeted, no fallback."""

import pytest

from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
from src.solana.live.rpc import HttpReply, RpcClient, RpcError
from tests.solana.live_support import ManualClock, ScriptedHttp, transport_error

URL = "https://rpc.example.invalid/?api-key=secret"


def client(script: list, **limits: int) -> tuple[RpcClient, ScriptedHttp, ManualClock]:
    clock = ManualClock()
    port = ScriptedHttp(script)
    budget = Budget(BudgetLimits(**({"max_rpc_per_minute": 5} | limits)))
    return RpcClient(port, URL, budget, monotonic=clock.monotonic, sleep=clock.sleep), port, clock


async def test_a_result_is_returned_and_counted_once():
    rpc, port, _ = client([{"value": [None]}])
    assert await rpc.get_signature_statuses(["sig"]) == {"value": [None]}
    counters = rpc.budget.counters()
    assert (counters.rpc_requests, counters.http_attempts, counters.retries) == (1, 1, 0)
    assert port.requests[0]["method"] == "getSignatureStatuses"
    assert port.requests[0]["params"][1] == {"searchTransactionHistory": False}


async def test_429_honours_retry_after_and_counts_the_retry():
    rpc, _, clock = client([HttpReply(429, b"", {"Retry-After": "3"}), {"ok": True}])
    assert await rpc.call("getHealth", []) == {"ok": True}
    counters = rpc.budget.counters()
    assert (counters.rpc_requests, counters.http_attempts, counters.retries) == (1, 2, 1)
    assert counters.rate_limited == 1 and counters.provider_errors == {"HTTP_429": 1}
    assert clock.slept == [3.0]


async def test_transport_errors_and_5xx_back_off_exponentially():
    rpc, _, clock = client([transport_error(), HttpReply(503, b""), 42], max_retries=5)
    assert await rpc.call("getSlot", []) == 42
    assert clock.slept == [0.5, 1.0]
    assert rpc.budget.counters().provider_errors == {"HTTP_503": 1, "TRANSPORT_ERROR": 1}


async def test_the_retry_budget_stops_an_endless_failure():
    rpc, port, _ = client([transport_error()] * 10, max_retries=2)
    with pytest.raises(BudgetExhausted, match="RETRY_BUDGET_EXHAUSTED"):
        await rpc.call("getSlot", [])
    assert len(port.requests) == 3  # one attempt plus two retries, then stop
    assert rpc.budget.exhausted == "RETRY_BUDGET_EXHAUSTED"


async def test_a_retry_after_beyond_the_cap_stops_instead_of_waiting():
    rpc, _, clock = client([HttpReply(429, b"", {"retry-after": "900"})])
    with pytest.raises(BudgetExhausted, match="PROVIDER_RETRY_AFTER_TOO_LONG"):
        await rpc.call("getSlot", [])
    assert clock.slept == []


async def test_the_rolling_minute_makes_the_caller_wait():
    rpc, _, clock = client([1, 2, 3], max_rpc_per_minute=2)
    await rpc.call("getSlot", [])
    await rpc.call("getSlot", [])
    await rpc.call("getSlot", [])
    assert clock.slept == [60.0]


async def test_authentication_failures_are_fatal_and_not_retried():
    rpc, port, _ = client([HttpReply(401, b"")])
    with pytest.raises(RpcError) as raised:
        await rpc.call("getSlot", [])
    assert raised.value.fatal and raised.value.code == "HTTP_401"
    assert len(port.requests) == 1


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (HttpReply(200, b"not json"), "RESPONSE_NOT_JSON"),
        (HttpReply(200, b'{"jsonrpc":"2.0","id":999,"result":1}'), "RESPONSE_ID_MISMATCH"),
        (HttpReply(200, b'{"jsonrpc":"2.0","id":1}'), "RESPONSE_WITHOUT_RESULT"),
        (HttpReply(200, b"x" * (8 * 1024 * 1024 + 1)), "RESPONSE_TOO_LARGE"),
        (
            HttpReply(200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"bad"}}'),
            "RPC_-32602",
        ),
    ],
)
async def test_malformed_or_refused_answers_are_errors_not_results(reply, code):
    rpc, _, _ = client([reply])
    with pytest.raises(RpcError, match=code):
        await rpc.call("getSlot", [])


async def test_a_lagging_node_error_is_retried():
    lagging = HttpReply(200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32005,"message":"behind"}}')
    rpc, port, _ = client([lagging, 5])
    assert await rpc.call("getSlot", []) == 5
    assert rpc.budget.counters().provider_errors == {"RPC_-32005": 1}


async def test_get_transaction_asks_for_json_v0_at_a_commitment():
    rpc, port, _ = client([None])
    assert await rpc.get_transaction("sig", commitment="confirmed") is None
    assert port.requests[0]["params"] == [
        "sig",
        {"encoding": "json", "commitment": "confirmed", "maxSupportedTransactionVersion": 0},
    ]


async def test_signature_status_batches_are_bounded():
    rpc, _, _ = client([])
    with pytest.raises(ValueError):
        await rpc.get_signature_statuses(["s"] * 257)
    with pytest.raises(ValueError):
        await rpc.get_signature_statuses([])
