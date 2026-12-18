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
import dataclasses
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
    # Slots far apart: the hold of the first two has ended, the last still waits.
    assert stream.metrics.gaps["CHAIN_BREAK"] == 1
    assert stream.coverage is ts.Coverage.GAPPED
    stream.finish()
    assert stream.metrics.gaps["CHAIN_BREAK"] == 2
    assert [section["opened_by"] for section in stream.sections] == [
        "STREAM_START",
        "CHAIN_BREAK",
        "CHAIN_BREAK",
    ]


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
    pre: tuple[int, int],
    *,
    buy: bool,
    sol: int,
    mint: str = MINT,
    mayhem: bool = False,
    at: datetime | None = None,
    reset: int = 0,
    real_offset: int = 0,
    fee_free: bool = False,
) -> tuple[bytes, tuple[int, int]]:
    """`reset` moves this trade's reported virtual SOL reserve after the swap
    (a Mayhem curve does); `real_offset` is the sum of earlier resets, so the
    real SOL reserve stays amount-exact."""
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
        "timestamp": int((at or RECEIVED - timedelta(seconds=1)).timestamp()),
        "virtual_sol_reserves": post[0] + reset,
        "virtual_token_reserves": post[1],
        "real_sol_reserves": post[0] - START[0] - real_offset,
        "real_token_reserves": post[1] - 279_900_000_000_000,
        "fee_recipient": key("stream-fee"),
        "fee_basis_points": 0 if fee_free else 95,
        "fee": 0 if fee_free else -(-sol * 95 // 10_000),
        "creator": key("stream-creator"),
        "creator_fee_basis_points": 0 if fee_free else 30,
        "creator_fee": 0 if fee_free else -(-sol * 30 // 10_000),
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
        "virtual_quote_reserves": post[0] + reset,
        "real_quote_reserves": post[0] - START[0] - real_offset,
        "holder_rewards_bps": 0,
        "holder_rewards": 0,
        "creator_fee_unclaimed": 0,
        "quote_transfer_fee": 0,
        "block0_fee": 0,
    }
    return anchor_event_discriminator("TradeEvent") + encode(PUMP_TRADE, fields), (
        post[0] + reset,
        post[1],
    )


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
    # Within the hold the missing predecessor may still arrive: not proven either way.
    assert stream.coverage is ts.Coverage.PENDING and stream.metrics.gaps == {}
    stream.tick(RECEIVED + timedelta(seconds=ts.REORDER_HOLD_SECONDS))
    assert stream.coverage is ts.Coverage.GAPPED
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1}
    (gap,) = stream.breaks
    assert gap["before_slot"] == 12 and gap["after_slot"] == 10
    # A missed trade moves virtual and real reserves alike.
    assert gap["delta_virtual"] == gap["delta_real"] != [0, 0]


def test_two_trades_in_one_transaction_chain_in_log_order() -> None:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=100_000_000)
    assert len(stream.accept(_note("two", 5, [a, b]), RECEIVED)) == 2
    assert stream.coverage is ts.Coverage.PENDING  # the stream's first trade waits
    stream.finish()
    assert stream.coverage is ts.Coverage.CONTINUOUS and len(stream.trades) == 2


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
    assert stream.metrics.slot_regressions == 1  # received late: the chain decides
    stream.finish()
    # b's reserves follow a, its slot precedes a: a contradiction, never chained.
    assert stream.metrics.gaps["SLOT_REGRESSION"] == 1
    assert [t.signature for t in stream.trades] == [signature("late")]


def _account(state: tuple[int, int], *, mayhem: bool = False) -> str:
    vs, vt = state
    body = (
        vt.to_bytes(8, "little")
        + vs.to_bytes(8, "little")
        + (vt - 279_900_000_000_000).to_bytes(8, "little")
        + (vs - START[0]).to_bytes(8, "little")
        + (10**15).to_bytes(8, "little")
        + b"\x00"
    )
    if mayhem:  # creator, then is_mayhem_mode
        body += bytes(32) + b"\x01"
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


def test_an_account_state_received_before_its_slots_logs_is_no_anchor() -> None:
    """The account notification of slot 7 arrives first: it is the state
    *after* slot 7's trade, so that trade must not break against it."""
    stream, state = _stream(), START
    a, after = _event(state, buy=True, sol=100_000_000)
    stream.observe_account(_account(after), 7, RECEIVED)
    assert stream.anchored
    stream.accept(_note("same-slot", 7, [a]), RECEIVED)
    assert not stream.anchored
    report = stream.finish()
    assert report["gaps"] == {} and report["coverage"] == "CONTINUOUS"
    assert report["admissions"]["ANCHOR_WITHDRAWN"] == 1
    assert report["account_states_matched"] == 1  # still a checkpoint


def test_anchor_mismatch_is_a_chain_break() -> None:
    stream = _stream()
    stream.observe_account(_account((START[0] + 5, START[1] - 5)), 1)
    a, _ = _event(START, buy=True, sol=100_000_000)
    stream.accept(_note("unanchored", 2, [a]), RECEIVED)
    stream.finish()
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1}


def test_frames_are_metered_by_volume() -> None:
    stream = _stream()
    for _ in range(3):
        stream.frame(40_000)
    assert stream.metrics.bytes == 120_000
    assert stream.metrics.credits() == 4 + 1  # two started 0.1 MB + one connection


# -- indicative quote -----------------------------------------------------------------


def _quoted_stream(mayhem: bool = False) -> ts.CurveTradeStream:
    """Anchored by an account state, so the trade chains on arrival."""
    stream, state = _stream(), START
    stream.observe_account(_account(state, mayhem=mayhem), 6, RECEIVED)
    a, state = _event(state, buy=True, sol=1_000_000_000, mayhem=mayhem)
    stream.accept(_note("q", 7, [a]), RECEIVED)
    assert stream.coverage is ts.Coverage.CONTINUOUS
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
    assert refused.value.code == "STREAM_GAP_IN_SECTION"


def test_chain_breaks_are_diagnosed_by_slot_mayhem_and_instruction() -> None:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=100_000_000)
    _x, state = _event(state, buy=True, sol=150_000_000)  # never delivered
    b, state = _event(state, buy=True, sol=200_000_000)
    _y, state = _event(state, buy=False, sol=10_000_000_000)  # never delivered
    c, state = _event(state, buy=True, sol=300_000_000, mayhem=True)
    stream.accept(_note("a", 7, [a]), RECEIVED)
    stream.accept(_note("b", 7, [b]), RECEIVED)
    stream.accept(_note("c", 9, [c]), RECEIVED)
    report = stream.finish()
    assert report["gaps"] == {"CHAIN_BREAK": 2}
    assert report["chain_breaks"] == {"same_slot": 1, "mayhem": 1, "by_ix": {"buy": 2}}
    assert report["mayhem_trades"] == 1 and report["ix_names"] == {"buy": 3}
    assert [len(s["opened_by"]) > 0 and s["trades"] for s in report["sections"]] == [1, 1, 1]


def test_same_slot_delivery_order_is_restored_by_the_reserves() -> None:
    """b delivered before a in one slot: the reserves order them, no gap."""
    stream, state = _stream(), START
    stream.observe_account(_account(state), 6, RECEIVED)
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=200_000_000)
    c, state = _event(state, buy=False, sol=3_000_000_000)
    stream.accept(_note("b", 7, [b]), RECEIVED)
    assert stream.coverage is ts.Coverage.PENDING and stream.trades == []
    stream.accept(_note("a", 7, [a]), RECEIVED + timedelta(milliseconds=40))
    stream.accept(_note("c", 8, [c]), RECEIVED + timedelta(milliseconds=500))
    report = stream.finish()
    assert report["coverage"] == "CONTINUOUS" and report["gaps"] == {}
    assert [t.signature for t in stream.trades] == [signature(x) for x in ("a", "b", "c")]
    assert report["admissions"] == {"IN_ORDER": 2, "REORDERED_SAME_SLOT": 1}
    assert report["receipt_order_breaks"] == 2  # what PROBE_01 counted as breaks
    assert report["reorder_wait_seconds"]["max"] == 0.04


def test_a_late_predecessor_from_an_earlier_slot_is_chained_within_the_hold() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 9, RECEIVED)
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=200_000_000)
    stream.accept(_note("b", 11, [b]), RECEIVED)
    stream.accept(_note("a", 10, [a]), RECEIVED + timedelta(seconds=2))
    assert stream.coverage is ts.Coverage.CONTINUOUS
    assert stream.metrics.admissions["REORDERED_LATE"] == 1
    assert stream.metrics.slot_regressions == 1 and stream.metrics.gaps == {}


def test_a_predecessor_past_the_hold_stays_a_gap_and_names_the_break() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 9, RECEIVED)
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=200_000_000)
    c, state = _event(state, buy=True, sol=300_000_000)
    stream.accept(_note("a", 10, [a]), RECEIVED)
    stream.accept(_note("c", 12, [c]), RECEIVED)
    stream.tick(RECEIVED + timedelta(seconds=ts.REORDER_HOLD_SECONDS))
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1}
    # b arrives after the hold: never spliced in, its lateness is a gap too
    stream.accept(_note("b", 11, [b]), RECEIVED + timedelta(seconds=9))
    stream.finish()
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1, "LATE_DELIVERY": 1}
    assert stream.breaks[0]["filled_late_by"] == signature("b")
    assert [t.signature for t in stream.trades] == [signature("a"), signature("c")]
    assert stream.coverage is ts.Coverage.GAPPED


def test_a_quiet_curve_expires_its_wait_on_other_frames() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 9, RECEIVED)
    _a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=200_000_000)
    stream.accept(_note("b", 11, [b]), RECEIVED)
    stream.tick(RECEIVED + timedelta(seconds=1))
    assert stream.coverage is ts.Coverage.PENDING
    stream.tick(RECEIVED + timedelta(seconds=1), slot=11 + ts.REORDER_HOLD_SLOTS + 1)
    assert stream.coverage is ts.Coverage.GAPPED


def test_two_waiting_trades_from_one_state_are_ambiguous() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 9, RECEIVED)
    a, after = _event(state, buy=True, sol=100_000_000)
    x, _ = _event(after, buy=True, sol=200_000_000)
    y, _ = _event(after, buy=False, sol=1_000_000_000_000)
    stream.accept(_note("x", 11, [x]), RECEIVED)
    stream.accept(_note("y", 11, [y]), RECEIVED)
    # a arrives: x and y both start from its post-state; reserves cannot order them
    stream.accept(_note("a", 10, [a]), RECEIVED)
    assert stream.metrics.gaps["ORDER_AMBIGUOUS"] == 1
    assert stream.coverage is ts.Coverage.GAPPED


def test_journal_keeps_every_notification_as_received() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 6, RECEIVED, seq=1, lamports=1_234)
    a, state = _event(state, buy=True, sol=100_000_000)
    stream.accept(_note("t", 7, [a]), RECEIVED, seq=2)
    stream.accept(
        _note("f", 7, [], err={"InstructionError": [2, {"Custom": 6003}]}), RECEIVED, seq=3
    )
    plain = _note("n", 8, [])
    stream.accept(plain, RECEIVED, seq=4)
    stream.accept({"context": {}, "value": {}}, RECEIVED, seq=5)
    stream.observe_account("not base64!", 9, RECEIVED, seq=6)
    kinds = [(e["seq"], e["kind"], e["status"]) for e in stream.journal]
    assert kinds == [
        (1, "account", "DECODED"),
        (2, "logs", "TRADE"),
        (3, "logs", "FAILED"),
        (4, "logs", "NO_TRADE"),
        (5, "logs", "NOTIFICATION_MALFORMED"),
        (6, "account", "DECODE_FAILED"),
    ]
    trade_entry = stream.journal[1]
    assert trade_entry["raw"]["value"]["signature"] == signature("t")  # replayable
    assert trade_entry["instructions"] == ["Buy"]
    (record,) = trade_entry["trades"]
    assert record["pre"] == list(START) and record["post"] == list(state)
    assert record["real_post"][0] - record["real_pre"][0] == 100_000_000
    assert stream.journal[2]["err"] == '{"InstructionError":[2,{"Custom":6003}]}'
    assert stream.journal[0]["state"] == list(START) and stream.journal[0]["lamports"] == 1_234
    text = json.dumps(stream.journal)
    assert "api-key" not in text and "http" not in text


def test_journal_is_bounded() -> None:
    stream = ts.CurveTradeStream(mint=MINT, curve=CURVE, enabled=True, journal_limit=2)
    for i in range(4):
        stream.accept(_note(f"n{i}", 8 + i, []), RECEIVED)
    assert len(stream.journal) == 2 and stream.journal_dropped == 2


def test_quote_refuses_a_pending_stream_and_an_old_event() -> None:
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=100_000_000)
    stream.accept(_note("p", 7, [a]), RECEIVED)
    stream.tick(RECEIVED + timedelta(seconds=ts.REORDER_HOLD_SECONDS))
    assert stream.coverage is ts.Coverage.CONTINUOUS
    b, state = _event((START[0] + 1, START[1]), buy=True, sol=100_000_000)
    stream.accept(_note("w", 8, [b]), RECEIVED + timedelta(seconds=5))
    with pytest.raises(ts.QuoteRefused) as refused:
        ts.indicative_quote(
            stream, side=ts.Side.BUY, amount=10**8, now=RECEIVED + timedelta(seconds=5)
        )
    assert refused.value.code == "STREAM_PENDING"


def test_quote_needs_a_fresh_event_time_too() -> None:
    stream = _quoted_stream()
    newest = stream.trades[-1]
    # received just now, but the program clock's second is 130 s old
    old = dataclasses.replace(newest, event_time=newest.event_time - timedelta(seconds=130))
    stream.trades[-1] = old
    with pytest.raises(ts.QuoteRefused) as refused:
        ts.indicative_quote(stream, side=ts.Side.BUY, amount=10**8, now=RECEIVED)
    assert refused.value.code == "STATE_STALE"


def test_quote_backtest_reproduces_chained_trades() -> None:
    """SYNTHETIC chain built with the real trades' arithmetic: the quote's
    expectation equals each next trade, and the minimum stays below it."""
    trades, state = [], START
    for i, (buy, sol) in enumerate(
        [(True, 900_000_000), (True, 300_000_001), (False, 20_000_000_000_000), (True, 77)]
    ):
        payload, state = _event(state, buy=buy, sol=sol)
        stream = _stream()
        trades.extend(stream.accept(_note(f"bt{i}", 20 + i, [payload]), RECEIVED))
    result = ts.quote_backtest(trades)
    counts = result["counts"]
    assert counts["BUY:buy:n"] == 2 and counts["BUY:buy:expected_exact"] == 2
    assert counts["SELL:sell:n"] == 1 and counts["SELL:sell:expected_exact"] == 1
    assert counts["BUY:buy:conservative"] == 2 and counts["SELL:sell:conservative"] == 1
    assert "BUY:buy:minimum_above_actual" not in counts
    assert result["max_abs_expected_error"] == {"BUY:buy": 0, "SELL:sell": 0}


def test_quote_backtest_skips_unchained_and_groups_mayhem_pairs() -> None:
    trades, state = [], START
    for i in range(3):
        payload, state = _event(state, buy=True, sol=100_000_000, mayhem=True)
        trades.extend(_stream().accept(_note(f"mh{i}", 30 + i, [payload]), RECEIVED))
    gap_payload, _ = _event((START[0] + 9, START[1]), buy=True, sol=100_000_000, mayhem=True)
    trades.extend(_stream().accept(_note("gapped", 40, [gap_payload]), RECEIVED))
    counts = ts.quote_backtest(trades)["counts"]
    assert counts["not_chained"] == 1
    assert counts["MAYHEM:BUY:buy:n"] == 2 and "BUY:buy:n" not in counts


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
    stream.finish()
    detail = stream.detail()
    (trade,) = detail["trades"]
    assert trade["side"] == "BUY" and trade["post"] == list(state) and trade["slot"] == 4
    assert detail["account_states"] == [{"slot": 4, "state": list(state)}]


def test_a_predecessor_after_the_deadline_never_rescues_its_successor() -> None:
    """No frame in between: the deadline still passed before the late arrival."""
    stream, state = _stream(), START
    stream.observe_account(_account(state), 9, RECEIVED)
    a, state = _event(state, buy=True, sol=100_000_000)
    b, state = _event(state, buy=True, sol=200_000_000)
    stream.accept(_note("b", 11, [b]), RECEIVED)
    stream.accept(_note("a", 10, [a]), RECEIVED + timedelta(seconds=ts.REORDER_HOLD_SECONDS + 1))
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1}  # b's break, before a arrived
    stream.finish()
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1, "LATE_DELIVERY": 1}
    assert stream.breaks[0]["filled_late_by"] == signature("a")


# -- Mayhem: the virtual SOL reserve is reset within each trade (PROBE_02) --------------

RESET = 380_600_690  # PROBE_02's first observed reset, in lamports


def _mayhem_run(*, mayhem: bool, skip: bool = False) -> ts.CurveTradeStream:
    """Three trades; the second one's reported virtual SOL reserve was reset
    after its swap. The third prices on that reset state; real reserves stay
    amount-exact throughout. With `skip`, a fourth trade is never delivered."""
    stream, state = _stream(), START
    a, state = _event(state, buy=True, sol=500_000_000, mayhem=mayhem)
    b, state = _event(state, buy=True, sol=700_000_000, mayhem=mayhem, reset=RESET)
    c, state = _event(state, buy=False, sol=9_000_000_000, mayhem=mayhem, real_offset=RESET)
    lost, state = _event(state, buy=True, sol=300_000_000, mayhem=mayhem, real_offset=RESET)
    d, state = _event(state, buy=True, sol=200_000_000, mayhem=mayhem, real_offset=RESET)
    notes = [("a", 10, a), ("b", 11, b), ("c", 12, c)]
    if skip:
        notes.append(("d", 14, d))
    for label, slot, payload in notes:
        stream.accept(_note(label, slot, [payload]), RECEIVED)
    stream.finish()
    return stream


def test_a_mayhem_reset_of_the_virtual_sol_reserve_is_no_chain_break() -> None:
    stream = _mayhem_run(mayhem=True)
    assert stream.coverage is ts.Coverage.CONTINUOUS
    assert stream.metrics.gaps == {} and stream.breaks == []
    assert stream.metrics.virtual_resets == 1
    # the real reserves and the virtual token reserve chain exactly
    first, second, third = stream.trades
    assert second.link_pre == first.link_post and third.link_pre == second.link_post
    assert second.link_pre.virtual_sol is None
    # what PROBE_01/02's virtual-only chain saw: a break at the reset
    assert second.pre != first.post


def test_the_same_reset_outside_mayhem_mode_stays_a_chain_break() -> None:
    stream = _mayhem_run(mayhem=False)
    assert stream.metrics.gaps["CHAIN_BREAK"] == 1
    (gap,) = stream.breaks
    assert gap["delta_real"] == [0, 0] and gap["delta_virtual"] == [RESET, 0]
    assert stream.coverage is ts.Coverage.GAPPED


def test_a_missed_mayhem_trade_still_breaks_the_chain() -> None:
    stream = _mayhem_run(mayhem=True, skip=True)
    assert stream.metrics.gaps == {"CHAIN_BREAK": 1}
    (gap,) = stream.breaks
    assert gap["delta_real"][0] > 0 > gap["delta_real"][1]  # the lost buy's amounts
    assert gap["delta_real"][1] == gap["delta_virtual"][1]


def test_the_quote_takes_the_fee_tier_of_the_newest_fee_paying_trade() -> None:
    """A fee-free trade (PROBE_02: one account, 0 bps) is not the tier a
    paper trade pays: applying it would overstate what the buyer gets."""
    stream, state = _stream(), START
    stream.observe_account(_account(state), 6, RECEIVED)
    a, state = _event(state, buy=True, sol=1_000_000_000)
    b, state = _event(state, buy=True, sol=2_000_000_000, fee_free=True)
    stream.accept(_note("paid", 7, [a]), RECEIVED)
    stream.accept(_note("free", 8, [b]), RECEIVED)
    quote = ts.indicative_quote(stream, side=ts.Side.BUY, amount=10**8, now=RECEIVED)
    assert quote["fee_bps_applied"] == 125
    assert quote["fee_source"] == f"TradeEvent {signature('paid')}"


def test_the_quote_refuses_without_a_fee_paying_trade() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 6, RECEIVED)
    a, state = _event(state, buy=True, sol=1_000_000_000, fee_free=True)
    stream.accept(_note("free", 7, [a]), RECEIVED)
    with pytest.raises(ts.QuoteRefused, match="FEES_UNKNOWN_NO_FEE_BEARING_TRADE"):
        ts.indicative_quote(stream, side=ts.Side.BUY, amount=10**8, now=RECEIVED)


def test_the_backtest_compares_only_trades_of_the_quoted_fee_tier() -> None:
    stream, state = _stream(), START
    plan = [(True, False), (True, True), (False, True), (True, False), (False, False)]
    for i, (buy, free) in enumerate(plan):
        payload, state = _event(
            state, buy=buy, sol=600_000_000 if buy else 5_000_000_000_000, fee_free=free
        )
        stream.accept(_note(f"tier{i}", 20 + i, [payload]), RECEIVED)
    stream.finish()
    counts = ts.quote_backtest(stream.trades)["counts"]
    assert counts["BUY:buy:other_fee_tier"] == 1 and counts["SELL:sell:other_fee_tier"] == 1
    assert counts["BUY:buy:n"] == 1 and counts["SELL:sell:n"] == 1
    assert counts.get("BUY:buy:minimum_above_actual", 0) == 0
    assert counts.get("SELL:sell:minimum_above_actual", 0) == 0


# -- v4: non-SOL quote trades (the 413-byte TradeEvent) and closed notice gaps --------

QUOTE_TOKEN = key("stream-quote-token")


def _quoted(pre: tuple[int, int], *, mint: str, amount: int) -> bytes:
    """A buy quoted in another token, as pump.fun now logs it: `sol_*` fields
    zero, the amounts in `quote_*` (the shape PILOT_01's 413-byte events had)."""
    vs, vt = pre
    tokens = vt * (amount - 1) // (vs + amount - 1)
    fields = {
        "mint": mint,
        "sol_amount": 0,
        "token_amount": tokens,
        "is_buy": True,
        "user": key("stream-trader"),
        "timestamp": int((RECEIVED - timedelta(seconds=1)).timestamp()),
        "virtual_sol_reserves": 0,
        "virtual_token_reserves": vt - tokens,
        "real_sol_reserves": 0,
        "real_token_reserves": vt - tokens - 279_900_000_000_000,
        "fee_recipient": key("stream-fee"),
        "fee_basis_points": 95,
        "fee": -(-amount * 95 // 10_000),
        "creator": key("stream-creator"),
        "creator_fee_basis_points": 30,
        "creator_fee": -(-amount * 30 // 10_000),
        "track_volume": False,
        "total_unclaimed_tokens": 0,
        "total_claimed_tokens": 0,
        "current_sol_volume": 0,
        "last_update_timestamp": 0,
        "ix_name": "buy_exact_quote_in",
        "mayhem_mode": False,
        "cashback_fee_basis_points": 0,
        "cashback": 0,
        "buyback_fee_basis_points": 0,
        "buyback_fee": 0,
        "shareholders": [],
        "quote_mint": QUOTE_TOKEN,
        "quote_amount": amount,
        "virtual_quote_reserves": vs + amount,
        "real_quote_reserves": vs + amount - START[0],
        "holder_rewards_bps": 0,
        "holder_rewards": 0,
        "creator_fee_unclaimed": 0,
        "quote_transfer_fee": 0,
        "block0_fee": 0,
    }
    return anchor_event_discriminator("TradeEvent") + encode(PUMP_TRADE, fields)


def test_another_mints_non_sol_quote_trade_is_foreign_not_a_gap() -> None:
    """PILOT_01: such events (zero `sol_amount`) failed the reserve check
    before the mint check and every one became a DECODE_FAILED gap."""
    stream, state = _stream(), START
    ours, state = _event(state, buy=True, sol=300_000_000)
    other = _quoted(START, mint=key("other-mint"), amount=5_000_000)
    assert len(other) == 413  # the length PILOT_01 saw
    stream.accept(_note("mixed", 10, [other, ours]), RECEIVED)
    report = stream.finish()
    assert report["gaps"] == {} and report["foreign_events"] == 1
    assert report["trades"] == 1 and report["non_sol_quote_trades"] == 0


def test_our_own_non_sol_quote_trade_is_decoded_and_never_quoted() -> None:
    stream = _stream()
    stream.accept(_note("quoted", 10, [_quoted(START, mint=MINT, amount=5_000_000)]), RECEIVED)
    stream.tick(RECEIVED + timedelta(seconds=ts.REORDER_HOLD_SECONDS + 1))
    (trade,) = stream.trades
    assert trade.quote_mint == QUOTE_TOKEN and ts.trade_record(trade)["quote_mint"] == QUOTE_TOKEN
    assert stream.finish()["non_sol_quote_trades"] == 1
    with pytest.raises(ts.QuoteRefused, match="NON_SOL_QUOTE_NOT_MODELLED"):
        ts.indicative_quote(
            stream, side=ts.Side.BUY, amount=10_000_000, now=RECEIVED + timedelta(seconds=5)
        )


def _truncated(label: str, slot: int) -> dict[str, Any]:
    note = _note(label, slot, [])
    note["value"]["logs"] = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Log truncated"]
    return note


def test_a_notice_gap_between_two_chained_trades_is_closed_by_the_chain() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 9)  # the anchor: trades chain at once
    a, state = _event(state, buy=True, sol=200_000_000)
    stream.accept(_note("before", 10, [a]), RECEIVED)
    stream.accept(_truncated("hidden", 11), RECEIVED)
    assert stream.section_gaps() == 1  # open until a later trade chains
    with pytest.raises(ts.QuoteRefused, match="STREAM_GAP_IN_SECTION"):
        ts.indicative_quote(stream, side=ts.Side.BUY, amount=10_000_000, now=RECEIVED)
    b, state = _event(state, buy=True, sol=210_000_000)
    stream.accept(_note("after", 12, [b]), RECEIVED)
    assert stream.section_gaps() == 0
    assert [g["status"] for g in stream.notice_gaps] == ["CLOSED_BY_CHAIN"]
    report = stream.finish()
    assert report["gaps_closed_by_chain"] == 1 and report["gaps"] == {"LOG_TRUNCATED": 1}
    quote = ts.indicative_quote(stream, side=ts.Side.BUY, amount=10_000_000, now=RECEIVED)
    assert int(quote["minimum_out"]) > 0


def test_a_notice_gap_in_the_newest_trades_slot_stays_open() -> None:
    stream, state = _stream(), START
    stream.observe_account(_account(state), 9)
    a, state = _event(state, buy=True, sol=200_000_000)
    stream.accept(_note("first", 10, [a]), RECEIVED)
    stream.accept(_truncated("same-slot", 12), RECEIVED)
    b, state = _event(state, buy=True, sol=210_000_000)
    stream.accept(_note("same", 12, [b]), RECEIVED)
    # same slot: the order within it is unknown, so the chain proves nothing
    assert stream.section_gaps() == 1
    assert [g["status"] for g in stream.notice_gaps] == ["OPEN"]
