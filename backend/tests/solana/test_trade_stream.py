"""The targeted curve trade stream (`src.solana.live.tradestream`), offline.

Real: the four pump.fun trades RH_SOLANA_VERSION_PROBE_01 recorded
(`fixtures/transaction_version_probe_01.json`, public chain data) are turned
into the `logsNotification` a `logsSubscribe` would deliver (signature, error
and logs only) and must decode to exactly what the full `getTransaction`
answer holds. Synthetic: hand-built TradeEvents (labelled) for chains, gaps,
duplicates, failures and the indicative quote. Nothing is sent.
"""

import base64
import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.solana.accounts import (
    BONDING_CURVE_DISCRIMINATOR,
    BONDING_CURVE_SEED,
    PDA_MARKER,
    is_bonding_curve_of,
)
from src.solana.address import b58decode, b58encode
from src.solana.layouts import PUMP_TRADE, anchor_event_discriminator
from src.solana.live import tradestream as ts
from src.solana.live.costs import helius_ws_credits
from src.solana.live.fixture import encode, key, signature
from src.solana.programs import PUMP_FUN_PROGRAM

FIXTURE = Path(__file__).parent / "fixtures" / "transaction_version_probe_01.json"
RECEIVED = datetime(2026, 12, 16, 12, 18, 47, tzinfo=UTC)


def _answers() -> list[dict[str, Any]]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert data["label"].startswith("REAL")
    return [p["answer"] for p in data["probes"] if p["purpose"] == "TRADE_CROSS_CHECK"]


def _notification(answer: dict[str, Any]) -> dict[str, Any]:
    """What logsSubscribe delivers for the same transaction: no accounts, no time."""
    return {
        "context": {"slot": answer["slot"]},
        "value": {
            "signature": answer["transaction"]["signatures"][0],
            "err": answer["meta"]["err"],
            "logs": list(answer["meta"]["logMessages"]),
        },
    }


def _curve_in(answer: dict[str, Any], mint: str) -> str:
    keys = answer["transaction"]["message"]["accountKeys"]
    found = [k for k in keys if is_bonding_curve_of(k, mint)]
    assert len(found) == 1
    return found[0]


def _stream_for(answer: dict[str, Any], mint: str) -> ts.CurveTradeStream:
    return ts.CurveTradeStream(mint=mint, curve=_curve_in(answer, mint), enabled=True)


def _mint_of(answer: dict[str, Any]) -> str:
    for line in answer["meta"]["logMessages"]:
        if line.startswith("Program data: "):
            payload = base64.b64decode(line.split(" ", 2)[2])
            if payload[:8] == anchor_event_discriminator("TradeEvent"):
                return b58encode(payload[8:40])
    raise AssertionError("no TradeEvent")


# -- real transactions -----------------------------------------------------------------


def test_disabled_by_default() -> None:
    answer = _answers()[0]
    mint = _mint_of(answer)
    assert ts.ENABLED_BY_DEFAULT is False
    with pytest.raises(ts.StreamDisabled):
        ts.CurveTradeStream(mint=mint, curve=_curve_in(answer, mint))


def test_curve_must_belong_to_the_mint() -> None:
    answer = _answers()[0]
    with pytest.raises(ValueError, match="bonding curve"):
        ts.CurveTradeStream(mint=_mint_of(answer), curve=key("not-the-curve"), enabled=True)


@pytest.mark.parametrize("index", range(4))
def test_logs_alone_hold_the_whole_trade_event_of_real_transactions(index: int) -> None:
    answer = _answers()[index]
    mint = _mint_of(answer)
    stream = _stream_for(answer, mint)
    trades = stream.accept(_notification(answer), RECEIVED)
    assert len(trades) == 1
    check = ts.compare_with_transaction(trades, answer, mint=mint)
    assert check["match"], check
    assert check["carriers_agree"]  # the log line equals the self-CPI copy
    assert check["mismatches"] == [] and check["gaps"] == []


def test_real_trades_decode_side_amounts_and_fees() -> None:
    by_sig = {}
    for answer in _answers():
        mint = _mint_of(answer)
        (trade,) = _stream_for(answer, mint).accept(_notification(answer), RECEIVED)
        by_sig[trade.signature[:10]] = trade
    buy = by_sig["34EuLVypgT"]
    assert (buy.side, buy.sol_amount, buy.token_amount) == (ts.Side.BUY, 683704804, 3292260023833)
    assert (buy.fee_bps, buy.creator_fee_bps, buy.ix_name) == (95, 30, "buy_exact_sol_in")
    mayhem = by_sig["3VVrS9w6Dc"]
    assert mayhem.mayhem and mayhem.side is ts.Side.SELL
    # Fees: rounded up from the event's own basis points (all four).
    for trade in by_sig.values():
        assert trade.fee == -(-trade.sol_amount * trade.fee_bps // 10_000)
        assert trade.creator_fee == -(-trade.sol_amount * trade.creator_fee_bps // 10_000)


def test_real_sales_obey_the_constant_product_exactly() -> None:
    for answer in _answers():
        mint = _mint_of(answer)
        (trade,) = _stream_for(answer, mint).accept(_notification(answer), RECEIVED)
        pre = trade.pre
        if trade.side is ts.Side.SELL:
            model = pre.virtual_sol * trade.token_amount // (pre.virtual_token + trade.token_amount)
            assert model == trade.sol_amount
        else:  # the one real buy: within one lamport of curve input
            s = trade.sol_amount
            assert pre.virtual_token * (s - 1) // (pre.virtual_sol + s - 1) == trade.token_amount


def test_failed_transaction_yields_nothing() -> None:
    answer = copy.deepcopy(_answers()[1])
    mint = _mint_of(answer)
    stream = _stream_for(answer, mint)
    note = _notification(answer)
    note["value"]["err"] = {"InstructionError": [3, {"Custom": 6003}]}
    assert stream.accept(note, RECEIVED) == []
    assert stream.metrics.failed == 1 and stream.coverage is ts.Coverage.NO_TRADE_YET


def test_truncated_log_is_a_gap_not_inactivity() -> None:
    answer = _answers()[1]
    mint = _mint_of(answer)
    stream = _stream_for(answer, mint)
    note = _notification(answer)
    logs = note["value"]["logs"]
    cut = next(i for i, line in enumerate(logs) if line.startswith("Program data: "))
    note["value"]["logs"] = logs[:cut] + ["Log truncated"]
    assert stream.accept(note, RECEIVED) == []
    assert stream.coverage is ts.Coverage.GAPPED
    assert stream.metrics.gaps["LOG_TRUNCATED"] == 1


def test_duplicate_notification_is_dropped() -> None:
    answer = _answers()[2]
    mint = _mint_of(answer)
    stream = _stream_for(answer, mint)
    assert len(stream.accept(_notification(answer), RECEIVED)) == 1
    assert stream.accept(_notification(answer), RECEIVED) == []
    assert stream.metrics.duplicates == 1 and stream.metrics.trades == 1


def test_real_trades_of_one_curve_far_apart_show_the_chain_break() -> None:
    """Three real trades of one mint, others in between: the chain proves it."""
    same = [a for a in _answers() if _mint_of(a) == "3dvngysxuPsTA3CYmWymQ5WP88U4hHWznchsAi4Bpump"]
    assert len(same) == 3
    same.sort(key=lambda a: a["slot"])
    stream = _stream_for(same[0], _mint_of(same[0]))
    for answer in same:
        stream.accept(_notification(answer), RECEIVED)
    assert stream.metrics.trades == 3
    assert stream.metrics.gaps["CHAIN_BREAK"] == 2
    assert stream.coverage is ts.Coverage.GAPPED


def test_notification_size_and_credits_of_real_trades() -> None:
    sizes = [len(json.dumps(_notification(a)).encode()) for a in _answers()]
    assert all(1_500 < size < 5_000 for size in sizes)
    # 2 credits per started 0.1 MB: 4 trades cost 2 credits, not 4.
    assert helius_ws_credits(sum(sizes)) == 2


# -- synthetic chains (SYNTHETIC: labelled, never on any chain) --------------------------


def _curve_of(mint: str) -> str:
    raw = BONDING_CURVE_SEED + b58decode(mint) + bytes([255]) + b58decode(PUMP_FUN_PROGRAM)
    return b58encode(hashlib.sha256(raw + PDA_MARKER).digest())


MINT = key("stream-mint")
CURVE = _curve_of(MINT)
START = (30_000_000_000, 1_073_000_000_000_000)


def _event(
    pre: tuple[int, int], *, buy: bool, sol: int, mint: str = MINT, mayhem: bool = False
) -> tuple[bytes, tuple[int, int]]:
    vs, vt = pre
    if buy:
        tokens = vt * (sol - 1) // (vs + sol - 1)
        post = (vs + sol, vt - tokens)
    else:
        tokens = sol
        sol = vs * tokens // (vt + tokens)
        post = (vs - sol, vt + tokens)
    fields = {
        "mint": mint,
        "sol_amount": sol,
        "token_amount": tokens,
        "is_buy": buy,
        "user": key("stream-trader"),
        "timestamp": int(RECEIVED.timestamp()) - 1,
        "virtual_sol_reserves": post[0],
        "virtual_token_reserves": post[1],
        "real_sol_reserves": post[0] - START[0],
        "real_token_reserves": post[1] - 279_900_000_000_000,
        "fee_recipient": key("stream-fee"),
        "fee_basis_points": 95,
        "fee": -(-sol * 95 // 10_000),
        "creator": key("stream-creator"),
        "creator_fee_basis_points": 30,
        "creator_fee": -(-sol * 30 // 10_000),
        "track_volume": False,
        "total_unclaimed_tokens": 0,
        "total_claimed_tokens": 0,
        "current_sol_volume": 0,
        "last_update_timestamp": 0,
        "ix_name": "buy" if buy else "sell",
        "mayhem_mode": mayhem,
        "cashback_fee_basis_points": 0,
        "cashback": 0,
        "buyback_fee_basis_points": 0,
        "buyback_fee": 0,
        "shareholders": [],
        "quote_mint": "1" * 32,
        "quote_amount": sol,
        "virtual_quote_reserves": post[0],
        "real_quote_reserves": post[0] - START[0],
        "holder_rewards_bps": 0,
        "holder_rewards": 0,
        "creator_fee_unclaimed": 0,
        "quote_transfer_fee": 0,
        "block0_fee": 0,
    }
    return anchor_event_discriminator("TradeEvent") + encode(PUMP_TRADE, fields), post


def _note(label: str, slot: int, payloads: list[bytes], *, err: Any = None) -> dict[str, Any]:
    logs = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Program log: Instruction: Buy"]
    logs += ["Program data: " + base64.b64encode(p).decode() for p in payloads]
    logs += [f"Program {PUMP_FUN_PROGRAM} success"]
    return {
        "context": {"slot": slot},
        "value": {"signature": signature(label), "err": err, "logs": logs},
    }


def _stream() -> ts.CurveTradeStream:
    return ts.CurveTradeStream(mint=MINT, curve=CURVE, enabled=True)


def test_contiguous_chain_is_continuous() -> None:
    stream, state = _stream(), START
    for i in range(6):
        payload, state = _event(state, buy=i % 3 != 2, sol=200_000_000 + i)
        assert len(stream.accept(_note(f"c{i}", 100 + i, [payload]), RECEIVED)) == 1
    report = stream.finish()
    assert report["coverage"] == "CONTINUOUS" and report["gaps"] == {}
    assert report["trades"] == 6 and report["buys"] == 4 and report["sells"] == 2
    assert stream.last_state == ts.Reserves(*state)


def test_missed_trade_breaks_the_chain() -> None:
    stream, state = _stream(), START
    first, state = _event(state, buy=True, sol=500_000_000)
    _missed, state = _event(state, buy=True, sol=300_000_000)
    third, state = _event(state, buy=False, sol=1_000_000_000)
    stream.accept(_note("m1", 10, [first]), RECEIVED)
    stream.accept(_note("m3", 12, [third]), RECEIVED)
    assert stream.coverage is ts.Coverage.GAPPED
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1}


def test_two_trades_in_one_transaction_chain_in_log_order() -> None:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=100_000_000)
    assert len(stream.accept(_note("two", 5, [a, b]), RECEIVED)) == 2
    assert stream.coverage is ts.Coverage.CONTINUOUS


def test_foreign_mint_event_is_not_ours() -> None:
    stream = _stream()
    other, _ = _event(START, buy=True, sol=100_000_000, mint=key("other-mint"))
    assert stream.accept(_note("foreign", 5, [other]), RECEIVED) == []
    assert stream.metrics.foreign_events == 1 and stream.coverage is ts.Coverage.NO_TRADE_YET


def test_malformed_event_is_a_gap() -> None:
    stream = _stream()
    bad = anchor_event_discriminator("TradeEvent") + b"\x00" * 20
    assert stream.accept(_note("bad", 5, [bad]), RECEIVED) == []
    assert stream.metrics.gaps["DECODE_FAILED"] == 1 and stream.coverage is ts.Coverage.GAPPED


def test_malformed_notification_is_a_gap() -> None:
    stream = _stream()
    assert stream.accept({"context": {}, "value": {}}, RECEIVED) == []
    assert stream.metrics.gaps["NOTIFICATION_MALFORMED"] == 1


def test_slot_regression_is_a_gap() -> None:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=100_000_000)
    stream.accept(_note("late", 50, [a]), RECEIVED)
    stream.accept(_note("early", 49, [b]), RECEIVED)
    assert stream.metrics.gaps["SLOT_REGRESSION"] == 1


def _account(state: tuple[int, int]) -> str:
    vs, vt = state
    body = (
        vt.to_bytes(8, "little")
        + vs.to_bytes(8, "little")
        + (vt - 279_900_000_000_000).to_bytes(8, "little")
        + (vs - START[0]).to_bytes(8, "little")
        + (10**15).to_bytes(8, "little")
        + b"\x00"
    )
    return base64.b64encode(BONDING_CURVE_DISCRIMINATOR + body).decode()


def test_account_state_anchors_the_chain_and_cross_checks() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 1)
    assert stream.anchored
    a, state = _event(state, buy=True, sol=100_000_000)
    stream.accept(_note("anchored", 2, [a]), RECEIVED)
    stream.observe_account(_account(state), 2)
    stream.observe_account(
        _account((START[0] + 7, START[1] + 7)), 3
    )  # a state no streamed trade produced
    report = stream.finish()
    assert report["coverage"] == "CONTINUOUS"
    assert (report["account_states"], report["account_states_matched"]) == (3, 2)


def test_anchor_mismatch_is_a_chain_break() -> None:
    stream = _stream()
    stream.observe_account(_account((START[0] + 5, START[1] - 5)), 1)
    a, _ = _event(START, buy=True, sol=100_000_000)
    stream.accept(_note("unanchored", 2, [a]), RECEIVED)
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1}


def test_frames_are_metered_by_volume() -> None:
    stream = _stream()
    for _ in range(3):
        stream.frame(40_000)
    assert stream.metrics.bytes == 120_000
    assert stream.metrics.credits() == 4 + 1  # two started 0.1 MB + one connection


# -- indicative quote -----------------------------------------------------------------


def _quoted_stream(mayhem: bool = False) -> ts.CurveTradeStream:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=1_000_000_000, mayhem=mayhem)
    stream.accept(_note("q", 7, [a]), RECEIVED)
    return stream


def test_indicative_buy_is_conservative_against_the_curve() -> None:
    stream = _quoted_stream()
    spend = 100_000_000
    quote = ts.indicative_quote(stream, side=ts.Side.BUY, amount=spend, now=RECEIVED)
    assert quote["executable"] is False and quote["guaranteed"] is False
    assert quote["label"].startswith("INDICATIVE") and quote["fee_bps_applied"] == 125
    # The exact next buy the curve would execute for that spend:
    curve_in = spend * 10_000 // 10_125
    state = stream.last_state
    assert state is not None
    exact = state.virtual_token * (curve_in - 1) // (state.virtual_sol + curve_in - 1)
    assert int(quote["minimum_out"]) < exact
    assert int(quote["minimum_out"]) >= exact * 9_890 // 10_000  # haircut 1 %, little else


def test_indicative_sell_is_net_of_fees_and_haircut() -> None:
    stream = _quoted_stream()
    state = stream.last_state
    assert state is not None
    tokens = 10_000_000_000_000
    quote = ts.indicative_quote(stream, side=ts.Side.SELL, amount=tokens, now=RECEIVED)
    gross = state.virtual_sol * tokens // (state.virtual_token + tokens)
    assert int(quote["minimum_out"]) < gross * (10_000 - 125) // 10_000
    assert quote["unit_out"] == "LAMPORT"


@pytest.mark.parametrize(
    ("build", "now", "code"),
    [
        (lambda: _quoted_stream(mayhem=True), RECEIVED, "MAYHEM_NOT_MODELLED_RESERVE_ADJUSTMENT"),
        (lambda: _quoted_stream(), RECEIVED + timedelta(seconds=121), "STATE_STALE"),
        (lambda: _stream(), RECEIVED, "FEES_UNKNOWN_NO_TRADE_OBSERVED"),
    ],
)
def test_indicative_quote_refuses(build: Any, now: datetime, code: str) -> None:
    with pytest.raises(ts.QuoteRefused) as refused:
        ts.indicative_quote(build(), side=ts.Side.BUY, amount=100_000_000, now=now)
    assert refused.value.code == code


def test_indicative_quote_refuses_a_gapped_stream() -> None:
    stream = _quoted_stream()
    bad = _note("t2", 9, [])
    bad["value"]["logs"] = ["Log truncated"]
    stream.accept(bad, RECEIVED)
    with pytest.raises(ts.QuoteRefused) as refused:
        ts.indicative_quote(stream, side=ts.Side.BUY, amount=100_000_000, now=RECEIVED)
    assert refused.value.code == "STREAM_GAPPED"


def test_chain_breaks_are_diagnosed_by_slot_mayhem_and_instruction() -> None:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=200_000_000)
    c, state = _event(state, buy=True, sol=300_000_000, mayhem=True)
    # same slot, delivered out of execution order: b before a
    stream.accept(_note("b", 7, [b]), RECEIVED)
    stream.accept(_note("a", 7, [a]), RECEIVED)
    stream.accept(_note("c", 9, [c]), RECEIVED)
    report = stream.finish()
    assert report["gaps"] == {"CHAIN_BREAK": 2}
    assert report["chain_breaks"] == {"same_slot": 1, "mayhem": 1, "by_ix": {"buy": 2}}
    assert report["mayhem_trades"] == 1 and report["ix_names"] == {"buy": 3}


def test_account_states_match_post_states_only() -> None:
    """A pre-trade state is what a missed trade would leave: it never counts."""
    stream, state = _stream(), START
    a, after = _event(state, buy=True, sol=100_000_000)
    stream.accept(_note("only", 3, [a]), RECEIVED)
    stream.observe_account(_account(state), 2)  # the pre-state, not anchored
    stream.observe_account(_account(after), 3)
    assert stream.finish()["account_states_matched"] == 1


def test_detail_exports_trades_and_states() -> None:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=10_000_000_000)
    stream.accept(_note("d", 4, [a]), RECEIVED)
    stream.observe_account(_account(state), 4)
    detail = stream.detail()
    (trade,) = detail["trades"]
    assert trade["side"] == "BUY" and trade["post"] == list(state) and trade["slot"] == 4
    assert detail["account_states"] == [{"slot": 4, "state": list(state)}]
