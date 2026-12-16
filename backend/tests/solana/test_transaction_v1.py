"""Version-1 transactions (SIMD-0385) against the answers RH_SOLANA_VERSION_PROBE_01
recorded (`fixtures/transaction_version_probe_01.json`, REAL public chain data).

Offline: the recorded answers are read from the file; nothing is sent.
"""

import copy
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from src.solana.live.budget import Budget, BudgetLimits
from src.solana.live.depth import (
    DECODABLE_TRANSACTION_VERSIONS,
    VERIFIED_TRANSACTION_VERSIONS,
    DepthConfig,
    DepthRefused,
    decodable_versions,
    event_details_from_transaction,
    funding_from_transaction,
    trades_from_transaction,
)
from src.solana.live.load_fixture import REFUSED_V1_MESSAGE
from src.solana.live.rpc import HttpReply, RpcClient, refused_version
from src.solana.live.run import PILOT01, PILOT02, PILOT03, PILOT04, limits_document

FIXTURE = Path(__file__).parent / "fixtures" / "transaction_version_probe_01.json"
RECEIVED = datetime(2026, 12, 16, 12, 18, 47, tzinfo=UTC)
SIGNATURE_LIKE = "1" * 64


def _recorded() -> dict[str, Any]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert data["label"].startswith("REAL")
    return data


def _probe(purpose: str, version: Any = None) -> dict[str, Any]:
    found = [
        item
        for item in _recorded()["probes"]
        if item["purpose"] == purpose
        and (version is None or (item["answer"] or {}).get("version") == version)
    ]
    assert found, (purpose, version)
    return found[0]


def _logged(item: dict[str, Any]) -> tuple[Any, ...]:
    trade = item["logged_trade"]
    return (trade["side"], trade["trader"], trade["base_raw"], trade["quote_raw"], trade["slot"])


def _decoded(events: list[Any]) -> list[tuple[Any, ...]]:
    return [(e.side, e.trader, str(e.base_raw), str(e.quote_raw), e.slot) for e in events]


# -- what the probe recorded -----------------------------------------------------------


def test_the_refused_version_is_one_and_the_same_signature_answers_at_version_one():
    data = _recorded()
    first, second = data["probes"][:2]
    assert first["purpose"] == "REPRODUCE_REFUSAL" and first["max_supported_version"] == 0
    assert (first["outcome"], first["refused_version"]) == ("REFUSED", 1)
    assert second["signature"] == first["signature"]
    assert second["outcome"] == "ANSWERED" and second["answer"]["version"] == 1
    # every request was answered once: six requests, 60 reserved credits
    assert len(data["probes"]) == 6
    assert Counter(item["outcome"] for item in data["probes"]) == {"REFUSED": 1, "ANSWERED": 5}


def test_a_version_one_answer_has_the_shape_the_decoder_relies_on():
    for item in _recorded()["probes"]:
        answer = item["answer"]
        if not answer or answer.get("version") != 1:
            continue
        message = answer["transaction"]["message"]
        assert {"accountKeys", "header", "instructions", "recentBlockhash"} <= set(message)
        assert "addressTableLookups" not in message  # version 1 has no lookup tables
        assert "transactionConfig" in message  # its compute budget, in the header
        assert answer["meta"]["loadedAddresses"] == {"readonly": [], "writable": []}
        assert all(isinstance(key, str) for key in message["accountKeys"])


# -- the decoder ------------------------------------------------------------------------


def test_a_real_version_one_trade_decodes_to_exactly_what_its_log_recorded():
    item = _probe("TRADE_CROSS_CHECK", version=1)
    mint = item["logged_trade"]["mint"]
    events, notes = trades_from_transaction(
        item["answer"], mint=mint, received_at=RECEIVED, is_fixture=True, max_version=1
    )
    assert _decoded(events) == [_logged(item)]
    assert notes["TX_VERSION_1"] == 1 and notes["TRADES"] == 1
    assert events[0].signature == item["signature"]
    # the event details read it too (same envelope)
    details = event_details_from_transaction(item["answer"], mint=mint)
    assert [(d["name"], d["side"]) for d in details] == [("TradeEvent", events[0].side)]


def test_asked_at_version_zero_a_version_one_answer_is_never_decoded():
    item = _probe("TRADE_CROSS_CHECK", version=1)
    events, notes = trades_from_transaction(
        item["answer"],
        mint=item["logged_trade"]["mint"],
        received_at=RECEIVED,
        is_fixture=True,
    )
    assert events == [] and notes == Counter({"UNSUPPORTED_VERSION_IN_ANSWER": 1})


@pytest.mark.parametrize("version", ["legacy", 0])
def test_legacy_and_version_zero_trades_decode_alike_at_either_request(version):
    item = _probe("TRADE_CROSS_CHECK", version=version)
    mint = item["logged_trade"]["mint"]
    for asked in (0, 1):
        events, notes = trades_from_transaction(
            item["answer"], mint=mint, received_at=RECEIVED, is_fixture=True, max_version=asked
        )
        assert _decoded(events) == [_logged(item)], asked
        assert notes[f"TX_VERSION_{str(version).upper()}"] == 1


def test_every_recorded_trade_matches_its_log_and_the_v0_one_used_a_lookup_table():
    seen = Counter()
    for item in _recorded()["probes"]:
        if item["purpose"] != "TRADE_CROSS_CHECK":
            continue
        events, _ = trades_from_transaction(
            item["answer"],
            mint=item["logged_trade"]["mint"],
            received_at=RECEIVED,
            is_fixture=True,
            max_version=1,
        )
        assert _decoded(events) == [_logged(item)]
        seen[str(item["answer"]["version"])] += 1
    assert seen == {"1": 1, "0": 2, "legacy": 1}
    lookups = [
        item
        for item in _recorded()["probes"]
        if item["answer"] and item["answer"]["transaction"]["message"].get("addressTableLookups")
    ]
    assert lookups and all(item["answer"]["version"] == 0 for item in lookups)


@pytest.mark.parametrize(
    "change",
    [
        lambda a: a["transaction"]["message"].update(addressTableLookups=[]),
        lambda a: a["meta"]["loadedAddresses"]["writable"].append(SIGNATURE_LIKE[:44]),
        lambda a: a["meta"].update(loadedAddresses=[]),
        lambda a: a.update(version=2),
        lambda a: a.update(version="1"),
        lambda a: a.update(version=True),
    ],
)
def test_an_answer_that_is_not_a_verified_version_one_is_not_decoded(change):
    item = _probe("TRADE_CROSS_CHECK", version=1)
    answer = copy.deepcopy(item["answer"])
    change(answer)
    events, notes = trades_from_transaction(
        answer,
        mint=item["logged_trade"]["mint"],
        received_at=RECEIVED,
        is_fixture=True,
        max_version=1,
    )
    assert events == [] and notes == Counter({"UNSUPPORTED_VERSION_IN_ANSWER": 1})


def test_the_wallet_decoder_is_not_verified_for_version_one_so_funding_stays_unread():
    item = _probe("CAPTURE_FORMAT")
    signer = item["answer"]["transaction"]["message"]["accountKeys"][0]
    # A version-1 answer gives no funding edge (the funding search keeps asking
    # at version 0 and records the refusal as FUNDING_UNREADABLE).
    assert (
        funding_from_transaction(
            item["answer"], wallet=signer, received_at=RECEIVED, is_fixture=True
        )
        is None
    )


# -- where version 1 is asked for -------------------------------------------------------


def test_only_depth_runner_v4_asks_for_version_one():
    assert decodable_versions(0) == DECODABLE_TRANSACTION_VERSIONS == ("legacy", 0)
    assert decodable_versions(1) == VERIFIED_TRANSACTION_VERSIONS == ("legacy", 0, 1)
    for bad in (2, -1, True):
        with pytest.raises(DepthRefused):
            decodable_versions(bad)
    with pytest.raises(DepthRefused, match="depth-runner-v4"):
        DepthConfig(max_transaction_version=1)
    with pytest.raises(DepthRefused, match="0 or 1"):
        DepthConfig(max_transaction_version=2)
    assert PILOT04.depth is not None and PILOT04.depth.max_transaction_version == 1
    for earlier in (PILOT01, PILOT02, PILOT03):
        assert earlier.depth is not None and earlier.depth.max_transaction_version == 0
        # their pinned limit documents do not name it: their digests are unchanged
        assert "max_transaction_version" not in limits_document(earlier)["depth"]
    assert limits_document(PILOT04)["depth"]["max_transaction_version"] == 1


class _Answering:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        self.bodies.append(request)
        return HttpReply(
            200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": None}).encode()
        )


async def test_the_request_names_the_version_asked_for_and_nothing_else():
    http = _Answering()
    rpc = RpcClient(http, "https://x.invalid", Budget(BudgetLimits()), retry=False)
    await rpc.get_transaction("sig", commitment="confirmed")
    await rpc.get_transaction("sig", commitment="confirmed", max_supported_version=1)
    asked = [body["params"][1]["maxSupportedTransactionVersion"] for body in http.bodies]
    assert asked == [0, 1]
    for bad in (2, True, "1"):
        with pytest.raises(ValueError):
            await rpc.get_transaction("sig", commitment="confirmed", max_supported_version=bad)
    assert len(http.bodies) == 2
    assert refused_version({"code": -32015, "message": REFUSED_V1_MESSAGE}) == 1
