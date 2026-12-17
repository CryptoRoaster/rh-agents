"""Offline diagnosis of a stream probe's recorded notifications (RH-MARKET-STREAM-VALIDATION-02).

    uv run python -m src.solana.live.streamdiag --result FILE --out FILE [--bundle FILE]

Reads the private result file `stream_probe` wrote (its `journal`: every logs
and account notification as received, public chain data only) and writes a
diagnosis. No network, no provider, no database.

Three replays of the same notifications through `tradestream`, apart only in
how long a trade may wait for its predecessor:

- **RECEIPT** (hold 0): every trade must follow the previously admitted one on
  arrival; what RH_SOLANA_STREAM_PROBE_01 counted;
- **LIVE** (the probe's own hold): what the stream knew *at each instant*,
  the causal evidence a running system has;
- **OFFLINE** (no hold, everything known): the reserve chain rebuilt from all
  notifications at once. This uses evidence no live system had in time; it
  separates "never delivered" from "delivered late".

Ordering is only ever by exact reserve equality (`tradestream`): a trade follows
another only when its pre-state equals the other's post-state, and never
before a lower slot. Whatever does not chain stays a break.

Each break that remains OFFLINE is classified from the evidence at hand,
never resolved by it:

- `MAYHEM_RESERVE_ADJUSTMENT`: a Mayhem trade on either side, virtual and real
  deltas differ;
- `VIRTUAL_RESERVE_ADJUSTMENT`: virtual and real deltas differ without Mayhem
  (an instruction variant moving reserves beyond its amounts);
- `LOG_GAP`: a notification of the curve in the interval had a truncated,
  inconsistent or undecodable log;
- `MISSING_TRANSACTION_CONFIRMED`: a listing of the interval showed a
  successful transaction the stream never delivered;
- `MISSING_TRANSACTION_LIKELY`: virtual and real deltas agree (what missed
  trades leave), no listing read;
- `NO_MISSING_TRANSACTION_LISTED`: a complete listing showed none: unexplained;
- `UNEXPLAINED`.

Account states are attributed to the chain: the state at the end of its slot
must be the post-state of the last chained trade with a slot not after it.
"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final
from uuid import NAMESPACE_URL, uuid5

from src.solana.live import tradestream as ts
from src.solana.live.costs import (
    HELIUS_DAILY_CREDITS,
    HELIUS_WS_CONNECTION_CREDITS,
    helius_ws_credits,
)

RULES: Final = "stream-chain-diagnosis-v1"
BUNDLE_FORMAT: Final = "rh-solana-evidence-v1"
NO_HOLD: Final = (0.0, 0)
OFFLINE_HOLD: Final = (1e12, 10**12)
GRID_SECONDS: Final = 15.0
# Freshness, by both clocks: the newest chained state's receipt and the
# program clock's second it carries (PULSE's 120 s observation age).
MAX_STATE_AGE_SECONDS: Final = 120.0
# The connection must have delivered a frame this recently for "no trade" to
# mean "no trade" (not a silent connection).
MAX_SILENCE_SECONDS: Final = 30.0
# The discovery plan (PILOT04/05 `paced-budget-v1`): what the daily cap keeps
# for discovery before any stream.
DISCOVERY_PACE_CREDITS_PER_HOUR: Final = 433
GAP_STATUSES: Final = {"GAP", "NOTIFICATION_MALFORMED"}


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _pct(values: Sequence[float], q: float) -> float | None:
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1) + 0.5))]


def _entries(result: Mapping[str, Any]) -> list[tuple[int, str, dict[str, Any]]]:
    rows = [
        (int(entry["seq"]), str(report["mint"]), entry)
        for report in result["streams"]
        for entry in report.get("journal", [])
    ]
    return sorted(rows, key=lambda row: row[0])


def _snapshot(
    stream: ts.CurveTradeStream, at: datetime, last_frame: datetime | None
) -> dict[str, Any]:
    section = stream.current_section
    newest = stream.trades[-1] if stream.trades else None
    pending = stream.pending
    accounts = [
        e for e in stream.journal if e.get("kind") == "account" and e.get("status") == "DECODED"
    ]
    return {
        "at": at.isoformat(),
        "coverage": stream.coverage.value,
        "pending": len(pending),
        "earliest_pending_received": min((t.received_at for t in pending), default=None),
        "section": None if section is None else section["index"],
        "section_opened_by": None if section is None else section["opened_by"],
        "section_anchor_source": stream.anchor_source
        if section is not None and section["anchored"]
        else None,
        "section_first_event_time": None if section is None else section["first_event_time"],
        "section_trades": 0 if section is None else section["trades"],
        "sections": len(stream.sections),
        "gaps": sum(stream.metrics.gaps.values()),
        "trades_admitted": len(stream.trades),
        "newest_event_time": None if newest is None else newest.event_time,
        "newest_received_at": None if newest is None else newest.received_at,
        "newest_account_received_at": None
        if not accounts
        else max(_at(str(e["received_at"])) for e in accounts),
        "last_frame_at": last_frame,
    }


def replay(
    result: Mapping[str, Any],
    *,
    hold: tuple[float, int],
    grid_seconds: float | None = None,
    anchors: Mapping[str, tuple[ts.Reserves, ts.Link]] | None = None,
) -> tuple[dict[str, ts.CurveTradeStream], list[dict[str, Any]]]:
    """The recorded notifications, in receipt order, through fresh streams.

    With `grid_seconds`, a snapshot of each stream's causal state is taken on
    a fixed grid (time passes between notifications: waiting trades expire
    as they would have). `anchors` (offline only) start a curve at a known
    state, e.g. the one its creation transaction left."""
    streams: dict[str, ts.CurveTradeStream] = {}
    for report in result["streams"]:
        stream = ts.CurveTradeStream(
            mint=str(report["mint"]),
            curve=str(report["curve"]),
            enabled=True,
            hold_seconds=hold[0],
            hold_slots=hold[1],
        )
        if anchors and report["mint"] in anchors:
            state, link = anchors[report["mint"]]
            stream.anchor(state, source="CREATION", link=link)
        streams[stream.mint] = stream
    snapshots: list[dict[str, Any]] = []
    rows = _entries(result)
    start = _at(str(result["first_frame_at"])) if result.get("first_frame_at") else None
    end = _at(str(result["last_frame_at"])) if result.get("last_frame_at") else None
    grid = start if grid_seconds is not None else None
    last_frame: datetime | None = None

    def snap(until: datetime) -> None:
        nonlocal grid
        while grid is not None and grid_seconds is not None and grid <= until:
            for stream in streams.values():
                stream.tick(grid)
                snapshots.append({"mint": stream.mint, **_snapshot(stream, grid, last_frame)})
            grid = grid + timedelta(seconds=grid_seconds)

    for seq, mint, entry in rows:
        received = entry.get("received_at")
        at = _at(str(received)) if received else None
        if at is not None:
            snap(at)
            last_frame = at
        stream = streams[mint]
        if entry["kind"] == "logs" and isinstance(entry.get("raw"), Mapping) and at is not None:
            stream.accept(entry["raw"], at, seq=seq)
        elif entry["kind"] == "account" and isinstance(entry.get("data"), str):
            stream.observe_account(
                entry["data"], int(entry["slot"]), at, seq=seq, lamports=entry.get("lamports")
            )
        if at is not None:
            for other in streams.values():
                other.tick(at)
    if end is not None:
        snap(end)
    for stream in streams.values():
        stream.finish()
    return streams, snapshots


# -- break classification ---------------------------------------------------------------


def _listings(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [r for r in result.get("reads", []) if r.get("purpose") == "BREAK_INTERVAL"]


def classify_break(
    gap: Mapping[str, Any], stream: ts.CurveTradeStream, listings: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """One OFFLINE break, classified from recorded evidence (never repaired)."""
    after_slot, before_slot = gap.get("after_slot"), gap["before_slot"]
    real, dv = gap["delta_real"], gap["delta_virtual"]
    # A missed trade moves real and virtual reserves alike; on a Mayhem curve
    # the virtual SOL reserve is reset within each trade, so only the token
    # side can agree there.
    if real is None:
        agree = False
    elif gap["mayhem"]:
        agree = real[1] == dv[1]
    else:
        agree = real == dv
    real_moved = real is not None and real != [0, 0]
    low = after_slot if isinstance(after_slot, int) else before_slot
    log_gaps = [
        e
        for e in stream.journal
        if e.get("kind") == "logs"
        and e.get("status") in GAP_STATUSES
        and (not isinstance(e.get("slot"), int) or low <= int(e["slot"]) <= before_slot)
    ]
    listing = next(
        (
            item
            for item in listings
            if item.get("before") == gap["before_signature"]
            and item.get("until") == gap.get("after_signature")
            and item.get("outcome") == "ANSWERED"
        ),
        None,
    )
    if real is not None and not real_moved:
        category = "MAYHEM_RESERVE_ADJUSTMENT" if gap["mayhem"] else "VIRTUAL_RESERVE_ADJUSTMENT"
    elif real is not None and not agree:
        category = "RESERVE_DELTAS_DISAGREE"
    elif log_gaps:
        category = "LOG_GAP"
    elif listing is not None and listing.get("missing_successful"):
        category = "MISSING_TRANSACTION_CONFIRMED"
    elif listing is not None and not listing.get("page_full"):
        category = "NO_MISSING_TRANSACTION_LISTED"
    elif agree:
        category = "MISSING_TRANSACTION_LIKELY"
    else:
        category = "UNEXPLAINED"
    implied = None
    if agree and real is not None and real_moved:
        implied = (
            "BUY_LIKE"
            if real[0] > 0 and real[1] < 0
            else "SELL_LIKE"
            if real[0] < 0 < real[1]
            else "MIXED"
        )
    return {
        "before_signature": gap["before_signature"],
        "after_signature": gap.get("after_signature"),
        "after_slot": after_slot,
        "before_slot": before_slot,
        "slots_apart": None if not isinstance(after_slot, int) else before_slot - after_slot,
        "same_slot": gap["same_slot"],
        "mayhem": gap["mayhem"],
        "ix": gap["ix"],
        "delta_virtual": dv,
        "delta_real": gap["delta_real"],
        "deltas_agree": agree,
        "implied_missing": implied,
        "log_gaps_in_interval": len(log_gaps),
        "listing": None
        if listing is None
        else {
            k: listing.get(k)
            for k in ("listed", "page_full", "missing", "missing_successful", "missing_failed")
        },
        "category": category,
    }


def attribute_accounts(stream: ts.CurveTradeStream) -> dict[str, Any]:
    """Each account state against the chain (OFFLINE order)."""
    chain = stream.trades
    posts = {t.link_post: t for t in chain}
    pres = {t.link_pre for t in chain}
    classes: Counter[str] = Counter()
    first_logs_seq: dict[int, int] = {}
    for entry in stream.journal:
        if entry.get("kind") == "logs" and isinstance(entry.get("slot"), int):
            first_logs_seq.setdefault(int(entry["slot"]), int(entry["seq"]))
    account_first = 0
    for entry in stream.journal:
        if entry.get("kind") != "account" or entry.get("status") != "DECODED":
            continue
        slot = int(entry["slot"])
        state = ts.link_of(
            ts.Reserves(*entry["state"]), *entry["real"], mayhem=bool(entry.get("mayhem"))
        )
        upto = [t for t in chain if t.slot <= slot]
        expected = upto[-1].link_post if upto else None
        if slot in first_logs_seq and int(entry["seq"]) < first_logs_seq[slot]:
            account_first += 1
        if expected is not None and state == expected:
            classes["MATCHES_CHAIN_STATE_AT_SLOT"] += 1
        elif state in posts:
            classes["MATCHES_ANOTHER_POST_STATE"] += 1
        elif state in pres:
            classes["MATCHES_A_PRE_STATE_ONLY"] += 1
        elif stream.anchored and expected is None:
            classes["BEFORE_FIRST_TRADE"] += 1
        else:
            classes["NO_STREAMED_TRADE_PRODUCED_IT"] += 1
    return {"classes": dict(classes), "received_before_its_slots_logs": account_first}


# -- data quality and resources ---------------------------------------------------------


def data_quality(stream: ts.CurveTradeStream) -> dict[str, Any]:
    logs = [e for e in stream.journal if e.get("kind") == "logs"]
    statuses = Counter(str(e.get("status")) for e in logs)
    failed_ix: Counter[str] = Counter()
    other_ix: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    for entry in logs:
        names = ",".join(entry.get("instructions") or [])[:120] or "-"
        if entry.get("status") == "FAILED":
            failed_ix[names] += 1
            errors[str(entry.get("err"))[:80]] += 1
        elif entry.get("status") in {"NO_TRADE", "FOREIGN_ONLY"}:
            other_ix[names] += 1
    return {
        "notifications": len(logs),
        "by_status": dict(statuses),
        "failed_share": round(statuses["FAILED"] / len(logs), 4) if logs else None,
        "failed_instructions_top": dict(failed_ix.most_common(5)),
        "failed_errors_top": dict(errors.most_common(5)),
        "successful_without_trade_instructions": dict(other_ix.most_common(5)),
        "account_notifications": sum(1 for e in stream.journal if e.get("kind") == "account"),
    }


def resources(
    result: Mapping[str, Any], streams: Mapping[str, ts.CurveTradeStream]
) -> dict[str, Any]:
    per: dict[str, Any] = {}
    for report in result["streams"]:
        stream = streams[report["mint"]]
        trades = stream.received
        events = [t.event_time for t in trades]
        receipts = [t.received_at for t in trades]
        span = (max(receipts) - min(receipts)).total_seconds() if len(receipts) > 1 else None
        event_span = (max(events) - min(events)).total_seconds() if len(events) > 1 else None
        nbytes = int(report.get("bytes") or 0)
        per_trade = nbytes / len(trades) if trades else None
        rate = len(trades) / span if span else None
        per[report["mint"]] = {
            "trades": len(trades),
            "receipt_span_seconds": span,
            "event_span_seconds": event_span,
            "trades_per_second": None if rate is None else round(rate, 3),
            "bytes": nbytes,
            "bytes_per_trade": None if per_trade is None else round(per_trade),
            "ws_credits_estimate": helius_ws_credits(nbytes),
            "credits_per_trade_estimate": None
            if not trades
            else round(helius_ws_credits(nbytes) / len(trades), 4),
            "credits_per_hour_at_this_rate": None
            if rate is None or per_trade is None
            else round(rate * 3600 * per_trade * 2 / 100_000, 1),
            "latency_seconds": {
                "p50": _pct([t.latency_seconds for t in trades], 0.5),
                "p90": _pct([t.latency_seconds for t in trades], 0.9),
                "max": _pct([t.latency_seconds for t in trades], 1.0),
            },
        }
    total_bytes = int(result.get("bytes") or 0)
    reads_sent = int(result.get("reads_sent") or 0)
    ws_credits = helius_ws_credits(total_bytes) + HELIUS_WS_CONNECTION_CREDITS
    busy = max(per.values(), key=lambda v: v["trades"], default=None)
    stream_budget = HELIUS_DAILY_CREDITS - DISCOVERY_PACE_CREDITS_PER_HOUR * 24
    hourly = None if busy is None else busy["credits_per_hour_at_this_rate"]
    return {
        "label": "ESTIMATE: 2 credits per started 0.1 MB + 1 per connection; not a billed figure",
        "per_curve": per,
        "bytes": total_bytes,
        "ws_credits_estimate": ws_credits,
        "rpc_reads_sent": reads_sent,
        "rpc_credits_billed_expected": reads_sent,  # ~1 per answered request
        "rpc_credits_reserved": int(result.get("reads_reserved") or 0) * 10,
        "total_credits_estimate": ws_credits + reads_sent,
        "daily_cap": HELIUS_DAILY_CREDITS,
        "discovery_credits_per_day": DISCOVERY_PACE_CREDITS_PER_HOUR * 24,
        "left_for_streams_per_day": stream_budget,
        "busiest_curve_credits_per_hour": hourly,
        "parallel_busy_curves_all_day": None
        if not hourly
        else round(stream_budget / 24 / hourly, 2),
    }


# -- agents' evidence --------------------------------------------------------------------


def eligibility(snapshot: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """May the agents read this curve at this instant? Only a proven-complete
    (no waiting trade, a section open) and fresh (by receipt and event time,
    a live connection) state."""
    reasons: list[str] = []
    at = _at(str(snapshot["at"]))
    if snapshot["section"] is None:
        reasons.append("NO_SECTION")
    if snapshot["pending"]:
        reasons.append("TRADE_WAITING_FOR_PREDECESSOR")
    newest_received, newest_event = snapshot["newest_received_at"], snapshot["newest_event_time"]
    if newest_received is None or (at - newest_received).total_seconds() > MAX_STATE_AGE_SECONDS:
        reasons.append("STATE_RECEIPT_STALE")
    if newest_event is None or (at - newest_event).total_seconds() > MAX_STATE_AGE_SECONDS:
        reasons.append("STATE_EVENT_TIME_STALE")
    last = snapshot["last_frame_at"]
    if last is None or (at - last).total_seconds() > MAX_SILENCE_SECONDS:
        reasons.append("CONNECTION_SILENT")
    return not reasons, reasons


def _observation(
    kind: str,
    known_at: datetime,
    *,
    status: str | None,
    basis: str,
    source: str,
    event_time: datetime | None = None,
    **facts: Any,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "event_time": None if event_time is None else event_time.isoformat(),
        "known_at": known_at.isoformat(),
        "basis": basis,
        "source": source,
        "status": status,
        "facts": facts,
    }


def evidence_bundle(
    result: Mapping[str, Any],
    streams: Mapping[str, ts.CurveTradeStream],
    snapshots: Sequence[Mapping[str, Any]],
    *,
    creation_anchored: Mapping[str, bool] | None = None,
    margin_seconds: float = ts.REORDER_HOLD_SECONDS,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """An `rh-solana-evidence-v1` bundle of the streamed launches (REAL public
    data), and the instants the agents may be evaluated at.

    Every chained trade is a TRADE observation known when the chain admitted
    it; every decoded account state a CURVE_READ known on receipt. Trade
    coverage is a window per grid instant while the current section is open
    and nothing waits: from the section's first second (or, when the section
    provably starts at the creation state, from detection) to the instant
    less the reorder hold. `creation_anchored` marks curves whose first
    section starts at the creation transaction's state (an OFFLINE read in
    the probe; a live system would read it at subscription)."""
    launches_raw: list[dict[str, Any]] = []
    instants: list[dict[str, Any]] = []
    launches = {item["mint"]: item for item in result["launches"]}
    for mint, stream in streams.items():
        launch = launches[mint]
        detected = _at(str(launch["detected_at"]))
        launch_id = str(uuid5(NAMESPACE_URL, f"stream-probe-launch:{mint}"))
        items: list[dict[str, Any]] = []
        if launch.get("creator"):
            items.append(
                _observation(
                    "NEW_TOKEN_CLAIM",
                    detected,
                    status="processed",
                    basis="PROVIDER_STATED",
                    source="pumpportal:subscribeNewToken",
                    creator=launch["creator"],
                )
            )
        for trade in stream.trades:
            admitted = stream.admitted_at.get(trade.key(), trade.received_at)
            items.append(
                _observation(
                    "TRADE",
                    max(admitted, detected),
                    status="confirmed",
                    basis="MEASURED",
                    source="helius:logsSubscribe",
                    event_time=trade.event_time,
                    signature=trade.signature,
                    event_index=trade.index,
                    slot=trade.slot,
                    side=trade.side.value,
                    trader=trade.trader,
                    base_raw=str(trade.token_amount),
                    quote_raw=str(trade.sol_amount),
                    virtual_quote_reserves=str(trade.post.virtual_sol),
                    virtual_token_reserves=str(trade.post.virtual_token),
                    real_quote_reserves=str(trade.real_sol_reserves),
                    real_token_reserves=str(trade.real_token_reserves),
                    payload_sha256=trade.digest,
                    mayhem_mode=trade.mayhem,
                )
            )
        for entry in stream.journal:
            if entry.get("kind") != "account" or entry.get("status") != "DECODED":
                continue
            received = _at(str(entry["received_at"]))
            items.append(
                _observation(
                    "CURVE_READ",
                    max(received, detected),
                    status="DECODED",
                    basis="MEASURED",
                    source="helius:accountSubscribe",
                    slot=entry["slot"],
                    virtual_quote_reserves=str(entry["state"][0]),
                    virtual_token_reserves=str(entry["state"][1]),
                    real_quote_reserves=str(entry["real"][0]),
                    real_token_reserves=str(entry["real"][1]),
                    complete=entry["complete"],
                    is_mayhem_mode=entry["mayhem"],
                )
            )
        anchored = bool(creation_anchored and creation_anchored.get(mint))
        for snap in (s for s in snapshots if s["mint"] == mint):
            at = _at(str(snap["at"]))
            if at < detected:
                continue
            ok, reasons = eligibility(snap)
            instants.append(
                {
                    "launch_id": launch_id,
                    "mint": mint,
                    "at": at.isoformat(),
                    "eligible": ok,
                    "reasons": reasons,
                }
            )
            if (
                snap["section"] is None
                or snap["pending"]
                or snap["section_first_event_time"] is None
            ):
                continue
            first_section = snap["section"] == 0
            start = (
                detected - timedelta(seconds=1)
                if anchored and first_section
                else _at(str(snap["section_first_event_time"])) + timedelta(seconds=1)
            )
            end = at - timedelta(seconds=margin_seconds)
            if end <= start:
                continue
            items.append(
                _observation(
                    "TRADE_COVERAGE",
                    at,
                    status="COVERED",
                    basis="DERIVED",
                    source="stream:reserve-chain",
                    start=start.isoformat(),
                    window_start=start.isoformat(),
                    end=end.isoformat(),
                    section=snap["section"],
                )
            )
        items.sort(key=lambda item: item["known_at"])
        launches_raw.append(
            {
                "launch_id": launch_id,
                "run_id": "stream-probe-02",
                "network": "mainnet-beta",
                "source": "PUMP_FUN",
                "curve_kind": "PUMP_BONDING_CURVE",
                "curve_account": stream.curve,
                "mint": mint,
                "name": None,
                "symbol": None,
                "first_detected_at": detected.isoformat(),
                "first_signature": launch["creation_signature"],
                "missing_at_detection": ["decimals", "supply"],
                "is_fixture": False,
                "observations": items,
            }
        )
    started = str(result["started_at"])
    content: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "source": {"discovery_schema": 3, "wallet_schema": None, "excluded": ["mint_reads"]},
        "runs": [
            {
                "run_id": "stream-probe-02",
                "label": "RH_SOLANA_STREAM_PROBE_02",
                "mode": "LIVE_OBSERVE",
                "is_fixture": False,
                "scope_start": started,
                "started_at": started,
                "stopped_at": result.get("ended_at"),
                "stop_reason": result.get("stream_end"),
            }
        ],
        "launches": launches_raw,
        "outcomes": [],
        "wallet": {"available": False},
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    exported = str(result.get("ended_at") or started)
    return {**content, "exported_at": exported, "content_sha256": digest}, instants


# -- the diagnosis ----------------------------------------------------------------------


def _variant(streams: Mapping[str, ts.CurveTradeStream]) -> dict[str, Any]:
    return {
        mint: {
            "breaks": stream.metrics.gaps.get("CHAIN_BREAK", 0),
            "gaps": dict(stream.metrics.gaps),
            "admissions": dict(stream.metrics.admissions),
            "sections": len(stream.sections),
            "section_trades": [section["trades"] for section in stream.sections],
            "longest_section": max((section["trades"] for section in stream.sections), default=0),
            "chained": len(stream.trades),
            "receipt_order_breaks": stream.metrics.receipt_order_breaks,
            "reorder_wait_seconds_max": max(stream.metrics.reorder_waits, default=None),
            "ambiguous": stream.metrics.gaps.get("ORDER_AMBIGUOUS", 0),
            "coverage": stream.coverage.value,
        }
        for mint, stream in streams.items()
    }


def creation_anchors(
    result: Mapping[str, Any],
) -> tuple[dict[str, tuple[ts.Reserves, ts.Link]], dict[str, bool]]:
    states: dict[str, tuple[ts.Reserves, ts.Link]] = {}
    proven: dict[str, bool] = {}
    for read in result.get("reads", []):
        if read.get("purpose") != "CREATION" or not read.get("creation_trades"):
            continue
        last = read["creation_trades"][-1]
        state = ts.Reserves(*last["post"])
        link = ts.link_of(state, *last["real_post"], mayhem=bool(last["mayhem"]))
        states[read["mint"]] = (state, link)
        proven[read["mint"]] = bool(read.get("first_section_starts_at_creation"))
    return states, proven


def diagnose(result: Mapping[str, Any]) -> dict[str, Any]:
    receipt, _ = replay(result, hold=NO_HOLD)
    live, snapshots = replay(
        result, hold=(ts.REORDER_HOLD_SECONDS, ts.REORDER_HOLD_SLOTS), grid_seconds=GRID_SECONDS
    )
    offline, _ = replay(result, hold=OFFLINE_HOLD)
    anchors, _ = creation_anchors(result)
    anchored_offline, _ = (
        replay(result, hold=OFFLINE_HOLD, anchors=anchors) if anchors else (None, None)
    )
    listings = _listings(result)
    per_curve: dict[str, Any] = {}
    for mint, stream in offline.items():
        breaks = [classify_break(gap, stream, listings) for gap in stream.breaks]
        per_curve[mint] = {
            "breaks": breaks,
            "categories": dict(Counter(item["category"] for item in breaks)),
            "unique_chain": stream.metrics.gaps.get("ORDER_AMBIGUOUS", 0) == 0,
            "accounts_offline": attribute_accounts(stream),
            "accounts_live": attribute_accounts(live[mint]),
            "data_quality": data_quality(stream),
            "quote_backtest": ts.quote_backtest(stream.trades),
            "live_sections": live[mint].sections,
            "creation_anchor_breaks": None
            if anchored_offline is None or mint not in anchors
            else anchored_offline[mint].metrics.gaps.get("CHAIN_BREAK", 0),
        }
    eligible = [s for s in snapshots if eligibility(s)[0]]
    freshness = {
        mint: {
            "instants": sum(1 for s in snapshots if s["mint"] == mint),
            "eligible": sum(1 for s in eligible if s["mint"] == mint),
            "reasons": dict(
                Counter(
                    reason for s in snapshots if s["mint"] == mint for reason in eligibility(s)[1]
                )
            ),
        }
        for mint in live
    }
    reads = [
        {
            k: r.get(k)
            for k in (
                "purpose",
                "method",
                "mint",
                "signature",
                "outcome",
                "sent",
                "match",
                "mismatches",
                "carriers_agree",
                "lamport_residual",
                "listed",
                "missing",
                "fills_break",
                "first_section_starts_at_creation",
                "receipt_after_block_seconds",
            )
            if k in r
        }
        for r in result.get("reads", [])
    ]
    return {
        "rules": RULES,
        "label": "OFFLINE diagnosis of recorded public notifications (REAL data)",
        "variants": {
            "RECEIPT": _variant(receipt),
            "LIVE": _variant(live),
            "OFFLINE": _variant(offline),
        },
        "per_curve": per_curve,
        "freshness": freshness,
        "resources": resources(result, live),
        "reads": reads,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.streamdiag")
    parser.add_argument("--result", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--bundle", type=Path, default=None)
    args = parser.parse_args(argv)
    result = json.loads(args.result.read_text(encoding="utf-8"))
    diagnosis = diagnose(result)
    args.out.write_text(json.dumps(diagnosis, indent=1, sort_keys=True, default=str))
    if args.bundle is not None:
        live, snapshots = replay(
            result,
            hold=(ts.REORDER_HOLD_SECONDS, ts.REORDER_HOLD_SLOTS),
            grid_seconds=GRID_SECONDS,
        )
        _, proven = creation_anchors(result)
        for name, anchored in (("stream-only", None), ("creation-anchored", proven)):
            bundle, instants = evidence_bundle(result, live, snapshots, creation_anchored=anchored)
            target = args.bundle.with_name(f"{args.bundle.stem}-{name}.json")
            target.write_text(json.dumps({"bundle": bundle, "instants": instants}, default=str))
    sys.stdout.write(json.dumps({"out": str(args.out)}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "RULES",
    "attribute_accounts",
    "classify_break",
    "creation_anchors",
    "data_quality",
    "diagnose",
    "eligibility",
    "evidence_bundle",
    "replay",
    "resources",
]
