"""Trade flow: normalisation, coverage and window metrics (SYNTHETIC events only).

Every event here is made up to exercise one rule; none describes a real trade.
"""

import itertools
from datetime import UTC, datetime, timedelta

import pytest

from src.offline.contract import Observation
from src.solana.evidence import tradeflow
from src.solana.evidence.tradeflow import CoverageGap, TradeEvent, normalize, window_metrics

T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def event(
    sig: str,
    seconds: float,
    *,
    side: str = "BUY",
    trader: str | None = "BuyerA",
    quote: int | None = 1_000_000,
    base: int = 10_000,
    basis: str = "MEASURED",
    received: float | None = None,
    slot: int | None = None,
    index: int = 0,
    digest: str = "a",
    vq: int | None = None,
    vt: int | None = None,
) -> TradeEvent:
    return TradeEvent(
        launch_key="MintX",
        signature=sig,
        event_index=index,
        slot=slot if slot is not None else int(seconds * 10),
        side=side,  # type: ignore[arg-type]
        trader=trader,
        base_raw=base,
        quote_raw=quote,
        occurred_at=at(seconds),
        received_at=at(received if received is not None else seconds + 1),
        source="synthetic",
        basis=basis,  # type: ignore[arg-type]
        commitment="confirmed" if basis == "MEASURED" else "processed",
        payload_sha256=digest * 64,
        virtual_quote_reserves=vq,
        virtual_token_reserves=vt,
    )


def covered(events, gaps=()):
    return normalize(events, covered_from=at(-10), covered_to=at(600), gaps=gaps)


# -- normalisation ------------------------------------------------------------------------


def test_exact_repeats_are_dropped_and_counted():
    flow = covered([event("s1", 1), event("s1", 1), event("s2", 2)])
    assert [item.signature for item in flow.events] == ["s1", "s2"]
    assert flow.duplicates_dropped == 1


def test_a_confirmation_replaces_the_stream_claim_of_the_same_trade():
    claim = event("s1", 1, basis="PROVIDER_STATED", received=1.2, digest="b")
    confirmed = event("s1", 1, basis="MEASURED", received=5, digest="a")
    flow = covered([claim, confirmed])
    assert len(flow.events) == 1 and flow.events[0].basis == "MEASURED"
    assert flow.confirmed_replaced_claims == 1
    # Before the confirmation arrived, the claim was what was known.
    assert [item.basis for item in flow.as_known_at(at(2))] == ["PROVIDER_STATED"]
    assert [item.basis for item in flow.as_known_at(at(6))] == ["MEASURED"]
    assert flow.as_known_at(at(1)) == []


def test_conflicting_copies_of_one_trade_are_excluded_and_reported():
    flow = covered([event("s1", 1, digest="a"), event("s1", 1, digest="b"), event("s2", 2)])
    assert [item.signature for item in flow.events] == ["s2"]
    assert flow.conflicts == (("s1", 0),)
    metrics = window_metrics(flow, at(0), at(60), known_at=at(100))
    assert "CONFLICTING_EVENTS_EXCLUDED" in metrics["incomplete_reasons"]


def test_normalisation_is_independent_of_arrival_order():
    events = [
        event("s1", 1, basis="PROVIDER_STATED", digest="b"),
        event("s1", 1, basis="PROVIDER_STATED", digest="c"),
        event("s1", 1, basis="MEASURED", digest="a"),
        event("s2", 3),
        event("s3", 2, side="SELL", trader="SellerA"),
        event("s2", 3),
    ]
    results = set()
    for order in itertools.permutations(events):
        flow = covered(list(order))
        results.add(
            (
                tuple((item.signature, item.basis) for item in flow.events),
                flow.duplicates_dropped,
                flow.conflicts,
            )
        )
    assert len(results) == 1
    (events_seen, _, conflicts) = results.pop()
    # The MEASURED copy settles the claim conflict; chain order by slot.
    assert events_seen == (("s1", "MEASURED"), ("s3", "MEASURED"), ("s2", "MEASURED"))
    assert conflicts == ()


def test_arrivals_out_of_chain_order_are_counted_and_reordered():
    flow = covered([event("late", 1, received=9), event("early", 2, received=3)])
    assert [item.signature for item in flow.events] == ["late", "early"]
    assert flow.out_of_order_arrivals == 1


def test_events_without_a_slot_are_ordered_by_time_and_flagged():
    a = event("a", 5)
    b = event("b", 1)
    flow = covered(
        [
            TradeEvent(**{**a.__dict__, "slot": None}),
            TradeEvent(**{**b.__dict__, "slot": None}),
        ]
    )
    assert [item.signature for item in flow.events] == ["b", "a"]
    assert flow.ordered_by_time == 2


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"side": "HOLD"}, "UNKNOWN"),
        ({"base_raw": -1}, "NEGATIVE"),
        ({"received_at": datetime(2026, 12, 12, 9, 0)}, "RECEIVED_AT"),
        ({"payload_sha256": "short"}, "SIGNATURE"),
    ],
)
def test_malformed_events_are_refused_not_repaired(change, reason):
    bad = TradeEvent(**{**event("x", 1).__dict__, **change})
    flow = covered([bad, event("ok", 2)])
    assert [item.signature for item in flow.events] == ["ok"]
    assert flow.refused == {reason: 1}


# -- windows and coverage -------------------------------------------------------------------


def test_a_window_inside_coverage_without_gaps_is_complete():
    flow = covered([event("s1", 10), event("s2", 20, side="SELL", trader="SellerA", quote=400_000)])
    metrics = window_metrics(flow, at(0), at(60), known_at=at(120))
    assert metrics["complete"] and not metrics["counts_are_lower_bounds"]
    assert (metrics["buys"], metrics["sells"]) == (1, 1)
    assert metrics["net_quote_raw"] == "600000"
    assert metrics["basis"] == "DERIVED" and metrics["inputs_by_basis"] == {"MEASURED": 2}


@pytest.mark.parametrize(
    "gaps,start,expected",
    [
        ((CoverageGap(at(30), at(40), "DISCONNECTED"),), 0, "GAP_DISCONNECTED"),
        ((CoverageGap(at(5), at(8), "RATE_LIMITED"),), 0, "GAP_RATE_LIMITED"),
        ((), -60, "STARTS_BEFORE_COVERAGE"),
    ],
)
def test_gaps_and_uncovered_time_make_counts_lower_bounds(gaps, start, expected):
    flow = covered([event("s1", 10)], gaps=gaps)
    metrics = window_metrics(flow, at(start), at(60), known_at=at(120))
    assert not metrics["complete"] and metrics["counts_are_lower_bounds"]
    assert expected in metrics["incomplete_reasons"]


def test_a_flow_without_coverage_record_is_never_complete():
    flow = normalize([event("s1", 10)], covered_from=None, covered_to=None)
    metrics = window_metrics(flow, at(0), at(60), known_at=at(120))
    assert metrics["incomplete_reasons"][0] == "NOT_COVERED"


def test_trades_received_after_the_instant_are_not_counted():
    flow = covered([event("s1", 10, received=11), event("s2", 20, received=200)])
    metrics = window_metrics(flow, at(0), at(60), known_at=at(100))
    assert metrics["trades"] == 1
    assert metrics["complete"]  # the window ended before the instant
    early = window_metrics(flow, at(0), at(60), known_at=at(30))
    assert "WINDOW_NOT_ELAPSED" in early["incomplete_reasons"]


def test_concentration_price_path_and_creator_selling():
    events = [
        event("b1", 1, trader="Whale", quote=8_000_000, vq=100, vt=1000),
        event("b2", 2, trader="Small", quote=1_000_000, vq=110, vt=900),
        event("s1", 3, side="SELL", trader="Creator", quote=2_000_000, vq=50, vt=1100),
    ]
    metrics = window_metrics(covered(events), at(0), at(60), known_at=at(100), creator="Creator")
    assert metrics["top_buyer_share"] == "0.8889"
    assert metrics["unique_buyers"] == 2 and metrics["unique_sellers"] == 1
    assert metrics["creator_sells"] == 1 and "CREATOR_SELLING" in metrics["patterns"]
    assert "DOMINANT_BUYER" in metrics["patterns"]
    assert metrics["first_price"] == "0.1" and metrics["max_drawdown"] is not None
    assert metrics["price_change"] == str((((50 / 1100) / 0.1) - 1).__round__(4))


def test_bursts_one_sided_selling_and_acceleration_are_named():
    early = [event("e1", 5, trader="E1"), event("e2", 10, trader="E2")]
    burst = [event(f"b{i}", 31 + i * 0.5, trader=f"T{i}") for i in range(8)]
    sells = [
        event(f"s{i}", 32 + i, side="SELL", trader=f"S{i}", quote=20_000_000) for i in range(3)
    ]
    metrics = window_metrics(covered(early + burst + sells), at(0), at(60), known_at=at(100))
    assert {"BURST", "ONE_SIDED_SELLING", "ACCELERATING"} <= set(metrics["patterns"])


def test_the_same_trader_on_both_sides_is_an_observation_only():
    events = [event("b", 1, trader="X"), event("s", 2, side="SELL", trader="X")]
    metrics = window_metrics(covered(events), at(0), at(60), known_at=at(100))
    assert "SAME_TRADER_BOTH_SIDES" in metrics["patterns"]
    assert "verdict" not in metrics


def test_bundle_forms_validate_against_the_offline_contract():
    item = event("s1", 1, vq=100, vt=1000)
    for raw in (
        tradeflow.as_observation(item),
        tradeflow.coverage_observation(at(-5), None, known_at=at(0), source="synthetic"),
        tradeflow.gap_observation(
            CoverageGap(at(1), at(2), "DISCONNECTED"), known_at=at(3), source="synthetic"
        ),
    ):
        parsed = Observation.model_validate(raw)
        assert parsed.known_at.utcoffset() is not None
    assert tradeflow.as_observation(item)["known_at"] == item.received_at.isoformat()


def test_a_window_must_end_after_it_starts():
    with pytest.raises(ValueError):
        window_metrics(covered([]), at(10), at(10), known_at=at(20))
