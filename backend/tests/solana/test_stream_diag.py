"""Offline stream diagnosis and the agents' causal view of a stream (SYNTHETIC).

Every trade here is made up (tests/solana/test_trade_stream: the real
trades' arithmetic on a synthetic curve). One recorded run is built with each
delivery fault the diagnosis must tell apart: two trades of one slot in
reverse order, a predecessor from an earlier slot within the hold, one past
the hold, one trade never delivered, an account state before its slot's logs,
a failed and a non-trade transaction.
"""

from datetime import timedelta
from typing import Any

from src.offline.contract import parse
from src.solana.live import streamdiag as sd
from src.solana.live import tradestream as ts
from tests.solana.stream_agent_eval import evaluate
from tests.solana.test_trade_stream import (
    CURVE,
    MINT,
    RECEIVED,
    START,
    _account,
    _event,
    _note,
    signature,
)

T = RECEIVED
SWAP, LATE_IN_HOLD, LATE_PAST_HOLD, MISSING, LAST = 3, 8, 26, 28, 30


def _recorded() -> dict[str, Any]:
    creation, state = _event(START, buy=True, sol=2_000_000_000, at=T - timedelta(seconds=6))
    del creation  # the creation transaction's own buy: read by a control read, not streamed
    creation_post = list(state)
    trades: list[tuple[int, int, bytes, Any]] = []  # (i, slot, payload, event second)
    for i in range(LAST + 1):
        # SWAP and SWAP+1 share a slot (and a second)
        at = T + timedelta(seconds=5 * (i - 1 if i == SWAP + 1 else i))
        slot = 1_000 + 12 * i - (12 if i == SWAP + 1 else 0)
        payload, state = _event(state, buy=i % 4 != 3, sol=300_000_000 + i, at=at)
        trades.append((i, slot, payload, at))
    deliveries: list[tuple[Any, str, Any]] = []  # (received_at, kind, args)
    for i, slot, payload, at in trades:
        received = at + timedelta(seconds=1)
        if i == SWAP:
            received += timedelta(milliseconds=40)  # its successor (same slot) came first
        if i == LATE_IN_HOLD:
            received = at + timedelta(seconds=6.5)  # after its successor, within the hold
        if i == LATE_PAST_HOLD:
            received = at + timedelta(seconds=12)  # past the hold
        if i == MISSING:
            continue  # never delivered
        deliveries.append((received, "logs", (_note(f"t{i}", slot, [payload]), slot)))
    # the first slot's account state arrives before its logs; then every third trade's
    first_slot = trades[0][1]
    after_first = (trades[0][2], first_slot)
    del after_first
    states = []
    replay_state = START
    for i in range(LAST + 1):
        _, replay_state = _event(
            tuple(creation_post) if i == 0 else replay_state,
            buy=i % 4 != 3,
            sol=300_000_000 + i,
            at=trades[i][3],
        )
        states.append(replay_state)
    deliveries.append((T + timedelta(seconds=0.5), "account", (_account(states[0]), first_slot)))
    for i in range(3, LAST, 3):
        if i in (SWAP, MISSING - 1, MISSING):
            continue
        deliveries.append(
            (trades[i][3] + timedelta(seconds=1.2), "account", (_account(states[i]), trades[i][1]))
        )
    failed = _note("failed", trades[5][1], [], err={"InstructionError": [3, {"Custom": 6003}]})
    plain = _note("plain", trades[6][1], [])
    deliveries.append((trades[5][3] + timedelta(seconds=1.1), "logs", (failed, trades[5][1])))
    deliveries.append((trades[6][3] + timedelta(seconds=1.1), "logs", (plain, trades[6][1])))
    deliveries.sort(key=lambda item: item[0])
    stream = ts.CurveTradeStream(mint=MINT, curve=CURVE, enabled=True)
    for seq, (received, kind, args) in enumerate(deliveries, start=5):
        if kind == "logs":
            stream.accept(args[0], received, seq=seq)
        else:
            stream.observe_account(args[0], args[1], received, seq=seq)
    last = deliveries[-1][0]
    return {
        "started_at": (T - timedelta(seconds=2)).isoformat(),
        "ended_at": (last + timedelta(seconds=1)).isoformat(),
        "first_frame_at": deliveries[0][0].isoformat(),
        "last_frame_at": last.isoformat(),
        "stream_end": "RUN_TIME_REACHED",
        "bytes": 80_000,
        "reads_sent": 2,
        "reads_reserved": 2,
        "launches": [
            {
                "mint": MINT,
                "curve": CURVE,
                "creation_signature": signature("creation"),
                "detected_at": (T - timedelta(seconds=5)).isoformat(),
                "creator": None,
            }
        ],
        "streams": [{"mint": MINT, "curve": CURVE, "bytes": 80_000, "journal": stream.journal}],
        "reads": [
            {
                "purpose": "BREAK_INTERVAL",
                "method": "getSignaturesForAddress",
                "mint": MINT,
                "before": signature(f"t{MISSING + 1}"),
                "until": signature(f"t{MISSING - 1}"),
                "outcome": "ANSWERED",
                "listed": 1,
                "page_full": False,
                "missing": [signature(f"t{MISSING}")],
                "missing_successful": [signature(f"t{MISSING}")],
                "missing_failed": 0,
            },
            {
                "purpose": "CREATION",
                "method": "getTransaction",
                "mint": MINT,
                "signature": signature("creation"),
                "outcome": "ANSWERED",
                "creation_post": creation_post,
                "creation_trades": [
                    {
                        "post": creation_post,
                        "real_post": [
                            creation_post[0] - START[0],
                            creation_post[1] - 279_900_000_000_000,
                        ],
                        "mayhem": False,
                    }
                ],
                "first_section_starts_at_creation": True,
            },
        ],
    }


def test_three_replays_separate_delivery_order_lateness_and_loss() -> None:
    diagnosis = sd.diagnose(_recorded())
    receipt, live, offline = (
        diagnosis["variants"][k][MINT] for k in ("RECEIPT", "LIVE", "OFFLINE")
    )
    # What PROBE_01 counted: every out-of-order delivery is a break on arrival.
    assert receipt["breaks"] == 4 and receipt["receipt_order_breaks"] >= 3
    # Live (bounded hold): the slot swap and the late-within-hold predecessor
    # are restored; the one past the hold and the lost trade stay breaks.
    assert live["breaks"] == 2
    assert live["admissions"]["REORDERED_SAME_SLOT"] == 1
    assert live["admissions"]["REORDERED_LATE"] == 1
    assert live["gaps"]["LATE_DELIVERY"] == 1 and live["coverage"] == "GAPPED"
    # Offline (all evidence): only the transaction that never arrived remains.
    assert offline["breaks"] == 1 and offline["ambiguous"] == 0
    curve = diagnosis["per_curve"][MINT]
    (gap,) = curve["breaks"]
    assert gap["category"] == "MISSING_TRANSACTION_CONFIRMED"
    assert gap["deltas_agree"] and gap["implied_missing"] == "BUY_LIKE"
    assert gap["before_signature"] == signature(f"t{MISSING + 1}")
    assert curve["unique_chain"] is True
    assert curve["creation_anchor_breaks"] == 1  # the creation state chains to the first trade


def test_account_states_are_attributed_to_the_chain_not_to_receipt() -> None:
    curve = sd.diagnose(_recorded())["per_curve"][MINT]
    offline = curve["accounts_offline"]
    assert offline["received_before_its_slots_logs"] == 1
    assert set(offline["classes"]) == {"MATCHES_CHAIN_STATE_AT_SLOT"}
    quality = curve["data_quality"]
    assert quality["by_status"]["FAILED"] == 1 and quality["by_status"]["NO_TRADE"] == 1
    assert quality["failed_instructions_top"] == {"Buy": 1}


def test_quote_backtest_runs_on_the_offline_chain() -> None:
    backtest = sd.diagnose(_recorded())["per_curve"][MINT]["quote_backtest"]
    counts = backtest["counts"]
    assert counts["not_chained"] == 1  # across the lost trade
    assert counts.get("BUY:buy:minimum_above_actual", 0) == 0
    assert counts["BUY:buy:expected_exact"] == counts["BUY:buy:n"] > 10


def test_only_complete_and_fresh_instants_are_eligible() -> None:
    recorded = _recorded()
    live, snapshots = sd.replay(recorded, hold=(4.0, 10), grid_seconds=15.0)
    verdicts = [sd.eligibility(s) for s in snapshots]
    assert any(ok for ok, _ in verdicts)
    late = [s for s in snapshots if s["pending"]]
    assert all(not sd.eligibility(s)[0] for s in late)
    # silence and stale states are refused by both clocks
    quiet = dict(snapshots[-1])
    quiet["at"] = (sd._at(quiet["at"]) + timedelta(seconds=200)).isoformat()
    ok, reasons = sd.eligibility(quiet)
    assert not ok and {"STATE_RECEIPT_STALE", "STATE_EVENT_TIME_STALE", "CONNECTION_SILENT"} <= set(
        reasons
    )


def test_agents_read_only_what_the_stream_proved_by_then() -> None:
    recorded = _recorded()
    live, snapshots = sd.replay(recorded, hold=(4.0, 10), grid_seconds=15.0)
    plain, instants = sd.evidence_bundle(recorded, live, snapshots)
    parse(plain)  # a valid, untampered rh-solana-evidence-v1 bundle
    stream_only = evaluate({"bundle": plain, "instants": instants})
    # The stream began after detection: without the creation state the flow
    # coverage is partial and VECTOR abstains (A), never guessed complete.
    assert stream_only["evaluated"] > 0
    assert set(stream_only["vector_flow_coverage"]) == {"PARTIAL"}
    assert stream_only["classes"]["VECTOR"] == {"A": stream_only["evaluated"]}
    anchored_bundle, anchored_instants = sd.evidence_bundle(
        recorded, live, snapshots, creation_anchored={MINT: True}
    )
    anchored = evaluate({"bundle": anchored_bundle, "instants": anchored_instants})
    # Anchored at creation, complete up to the first live break: VECTOR decides
    # once two minutes are observed; after the break the coverage is partial.
    assert anchored["vector_flow_coverage"].get("COMPLETE", 0) > 0
    assert anchored["classes"]["VECTOR"].get("C", 0) > 0
    decided = [d for d in anchored["decisions"] if d["vector"] != "INSUFFICIENT_MARKET_HISTORY"]
    assert all(d["flow"] == "COMPLETE" for d in decided)
    # PULSE sees the account states as fresh observations
    assert anchored["pulse_observation_fresh"] > 0
    # ineligible instants never reach the roles
    assert anchored["evaluated"] == sum(1 for i in anchored_instants if i["eligible"])


def test_trade_evidence_is_known_only_once_chained() -> None:
    recorded = _recorded()
    live, snapshots = sd.replay(recorded, hold=(4.0, 10), grid_seconds=15.0)
    bundle, _ = sd.evidence_bundle(recorded, live, snapshots)
    (launch,) = bundle["launches"]
    trades = [o for o in launch["observations"] if o["kind"] == "TRADE"]
    received = {t.signature: t.received_at for t in live[MINT].received}
    for item in trades:
        assert sd._at(item["known_at"]) >= received[item["facts"]["signature"]]
    # the trade that waited for its same-slot predecessor is known when chained
    waited = next(t for t in trades if t["facts"]["signature"] == signature(f"t{SWAP + 1}"))
    assert sd._at(waited["known_at"]) > received[signature(f"t{SWAP + 1}")]
    assert signature(f"t{MISSING}") not in {t["facts"]["signature"] for t in trades}


def test_resources_label_the_estimate() -> None:
    resources = sd.diagnose(_recorded())["resources"]
    assert resources["label"].startswith("ESTIMATE")
    per = resources["per_curve"][MINT]
    assert per["trades"] == LAST and per["trades_per_second"] > 0
    assert resources["left_for_streams_per_day"] == 20_000 - 433 * 24
    assert resources["total_credits_estimate"] == resources["ws_credits_estimate"] + 2
