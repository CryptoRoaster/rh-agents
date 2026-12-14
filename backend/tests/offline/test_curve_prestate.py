"""Curve model v3: cost-free pre-state evidence, kept apart from observed states.

SYNTHETIC bundles only: every number is made up to exercise one rule.
"""

from decimal import Decimal

from src.offline import curvevalidation, market
from src.solana.quality import INITIAL_VIRTUAL_TOKEN_RESERVES
from tests.offline.test_curve_model import mayhem
from tests.offline.test_evidence_gaps import Curve, view


def test_the_invariant_constant_is_one_and_pinned():
    assert market.INITIAL_VIRTUAL_TOKEN == INITIAL_VIRTUAL_TOKEN_RESERVES
    assert curvevalidation.INITIAL_VIRTUAL_TOKEN is market.INITIAL_VIRTUAL_TOKEN


def _no_pre_read() -> Curve:
    """A read long before, then two trades whose pre-states were never read."""
    curve = Curve().read(5)
    curve.trade(20, "BUY", "B1", 1_000_000_000)
    # the first trade's post-state is dropped: the second trade has no observed pre-state
    curve.items.pop()
    curve.trade(40, "BUY", "B2", 1_000_000_000)
    return curve


def test_a_standard_curve_reconstructs_the_pre_state_from_the_validated_invariant():
    seen = view(mayhem(_no_pre_read().items, False), 60)
    rows = market.trade_checks(seen)
    assert [row["result"] for row in rows] == [market.TRADE_RECONSTRUCTED]
    assert rows[0]["pre_state"] == "RECONSTRUCTED_STANDARD_INVARIANT"
    check = market.curve_model_check(seen)
    assert check["pre_state_observed"] == 0  # reconstructed is never counted as observed
    assert check["pre_state_reconstructed"] == 1
    assert check["status"] == market.MODEL_CONSISTENT


def test_a_mayhem_or_unknown_curve_is_never_reconstructed():
    for items in (mayhem(_no_pre_read().items, True), _no_pre_read().items):
        rows = market.trade_checks(view(items, 60))
        assert rows[0]["result"] == market.TRADE_OWN_FIELDS
        assert "reconstruction" not in rows[0]


def test_a_standard_trade_off_the_invariant_is_not_reconstructed():
    curve = _no_pre_read()
    trade = curve.items[-1]["facts"]
    # shift both sides of the trade by the same amount: own fields still hold,
    # the absolute state no longer lies on the initial product
    trade["virtual_quote_reserves"] = str(Decimal(trade["virtual_quote_reserves"]) * 2)
    trade["virtual_token_reserves"] = str(Decimal(trade["virtual_token_reserves"]) / 2)
    rows = market.trade_checks(view(mayhem(curve.items, False), 60))
    assert rows[0]["reconstruction"] == "STANDARD_INVARIANT_MISMATCH"
    assert rows[0]["result"] != market.TRADE_RECONSTRUCTED


def test_a_same_slot_trade_supplies_the_pre_state_only_when_unambiguous():
    curve = Curve().read(5).trade(20, "BUY", "B1", 1_000_000_000).trade(21, "BUY", "B2", 7_000)
    first, second = curve.items[-2], curve.items[-1]
    second["facts"]["slot"] = first["facts"]["slot"]
    # list the later trade first (same slot, unknown order inside the slot)
    first["facts"]["event_index"], second["facts"]["event_index"] = 1, 0
    rows = {row["signature"]: row for row in market.trade_checks(view(curve.items, 60))}
    assert rows[second["facts"]["signature"]]["pre_state"] == "TRADE_SAME_SLOT"
    assert rows[second["facts"]["signature"]]["result"] == market.TRADE_CONSISTENT


def test_an_exact_sell_back_in_the_same_slot_prefers_the_earlier_state():
    curve = Curve().read(5).trade(20, "BUY", "B1", 1_000_000_000)
    buy = curve.items[-1]["facts"]
    back = Curve().read(5)  # the state before the buy, restated by a sell-back
    sell = dict(buy)
    sell.update(
        signature="sigback",
        side="SELL",
        payload_sha256="f" * 64,
        virtual_quote_reserves=back.items[0]["facts"]["virtual_quote_reserves"],
        virtual_token_reserves=back.items[0]["facts"]["virtual_token_reserves"],
    )
    item = dict(curve.items[-1], facts=sell)
    rows = {row["signature"]: row for row in market.trade_checks(view([*curve.items, item], 60))}
    assert rows[buy["signature"]]["pre_state"] == "CURVE_READ"
