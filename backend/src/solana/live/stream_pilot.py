"""The stream paper pilot (RH-STREAM-PAPER-PILOT-01, RH-POST-LAUNCH-PAPER-PILOT-02,
RH-LIQUID-MARKET-PAPER-PILOT-03).

v2 (PILOT_02) follows curves **after** their launch: detections (and an
earlier run's detections, `--history-result`, bound by the plan) wait in a
pool; a batched screen of mint and curve state chooses at most one curve at a
time by `pilotfeed.SELECTION_RULES` (security first: mint and freeze
authority revoked, no restrictive extension, holders within the limit, real
SOL liquidity, positive net inflow), and only that curve is subscribed. No
creation join: what happened before the subscription is UNKNOWN and labelled
so; the coverage is the observed section.

v3 (PILOT_03) keeps every cap, check and paper term of v2 and paces the
selection (`pilotfeed` selection v2): screens spread over the run with a
follow's time kept free at its end, liquid curves first, illiquid, inactive
and illiquid history candidates read once and dropped, and a launch found
liquid below the age floor re-checked as soon as it crosses it. A plan's
history keeps only earlier detections whose newest recorded screen showed a
standard SOL curve with at least one entry's real SOL that was still moving
(`history_from_results`). `reproduce` shows offline what the pacing changes
on a recorded run, without inventing a market answer.

While it runs (RH-LIVE-PAPER-TRADING-01) the runner also writes a local
interim state beside its result, `live/journal.jsonl` and `live/progress.json`
(`livejournal`): every 5 s the rows it has taken in since the last write, and
its counters. Nothing is asked of a provider for it and a writing problem never
reaches the run. `live_document` plays those rows back through the same feed,
cut at the state's own time, so the cockpit can show a provisional evaluation
that uses only what had arrived by then; the run's final result and its offline
evaluation are unchanged. `livereplay` plays a recorded run back step by step
into a scratch directory, for the cockpit without a live run.

    uv run python -m src.solana.live.stream_pilot plan --out FILE [--history-result FILE ...]
    uv run python -m src.solana.live.stream_pilot issue --plan FILE --approval-id ID \\
        --starts-at UTC --ends-at UTC --issued-by NAME
    uv run python -m src.solana.live.stream_pilot activate --plan FILE --approval-id ID \\
        --confirm-approval-id ID --operator NAME
    uv run python -m src.solana.live.stream_pilot run --plan FILE --approval-id ID \\
        --confirm-live-provider-calls ID --identity-file PATH --out FILE \\
        --stated-utc UTC --clock-source TEXT --operator NAME
    uv run python -m src.solana.live.stream_pilot replay --result FILE
    uv run python -m src.solana.live.stream_pilot reproduce --result FILE
    uv run python -m src.solana.live.stream_pilot lock --approval-id ID --reason CODE
    uv run python -m src.solana.live.stream_pilot stop

**PAPER only.** Nothing here signs, holds a key to a wallet, builds a
transaction or an order, or reaches the risk engine, an executor or the
ledger of positions (`tests/solana/test_isolation.py`). The run collects
evidence; the paper decisions are made afterwards, offline and under the
network lock, by `src.offline.streampaper` on point-in-time views of exactly
that evidence. `trade_release` stays NOT_GRANTED; SENTINEL is unchanged.

What one run does, within hard bounds (`limits_document`, pinned by the plan
digest and the ledger approval, scope `SCOPE`, consumer MONITORING):

1. **Discovery**, free: one PumpPortal connection, `subscribeNewToken` only,
   no key. Its first frame must arrive within `SUBSCRIBE_TIMEOUT_SECONDS`;
   otherwise Helius is never contacted and the approval is locked unused.
2. **Stream**: one Helius Standard WebSocket, opened once discovery answers,
   never reopened. A new curve is followed while fewer than
   `MAX_CONCURRENT_CURVES` are followed and fewer than `MAX_FOLLOWS` were:
   `logsSubscribe` (mentions the curve) and `accountSubscribe` (base64) are
   sent at once, before anything else is done with the claim. A follow ends
   after `pilotfeed.FOLLOW_SECONDS`, or earlier on Mayhem mode, a completed
   curve or `pilotfeed.QUIET_RELEASE_SECONDS` without a trade
   (unsubscribed). Every frame is counted before it is parsed; the stream ends
   at the run time, `MAX_MESSAGES`, the byte budget less one frame, a close
   or error, a refused or unconfirmed subscription, a halt or a stop.
3. **Control reads**, at most `MAX_HTTP_READS` in all and
   `MAX_SIGNATURE_READS` of them listings: per followed curve its creation
   transaction, and only to close a proven gap (the creation join, a chain
   break) a `finalized` listing and at most two transactions it shows
   missing (`pilotfeed`). Reserved, paced and settled one by one.

Budget: the connection reserves `WS_RESERVED_CREDITS` first (1 per
connection + 2 per started 0.1 MB of `MAX_BYTES`), each read 10:
`MAX_RESERVED_CREDITS` in all, under the order's 350. Nothing is retried or
resumed; any halt locks the approval, a clean end consumes it.

The approval is opened in code only by its own activation commit
(`OPEN_APPROVALS`) and retired after its one run. A window of a paper series
(`paperseries`, `<series>_W<NNN>`) is the same one-time approval with the same
caps; its series is opened in code (`paperseries.OPEN_SERIES`) and in force
in the ledger, and the window is issued only as that series' next one.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import signal
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

from src.solana.accounts import is_bonding_curve_of
from src.solana.live import calibration as cal
from src.solana.live import livejournal as lj
from src.solana.live import pilotfeed as pf
from src.solana.live import pumpportal
from src.solana.live import tradestream as ts
from src.solana.live.costs import HELIUS_WS_CONNECTION_CREDITS, helius_ws_credits
from src.solana.live.version_probe import approval_record, save_private
from src.solana.live.ws import WsClosed, WsConnection, WsPort
from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    RETIRED_APPROVALS,
    ApprovalSpec,
    ApprovalState,
    BudgetRefused,
    Consumer,
    SharedBudget,
)
from src.solana.wallets.analysis import ProviderHalt, ProviderUnavailable, RunStop

RULES: Final = "stream-paper-pilot-v3"
# The evaluation's books (`src.offline.streampaper`, pinned by a test).
RULE_NAMES: Final = frozenset({"AGENTS", "FLOW_MOMENTUM", "FIRST_SECURE_INSTANT"})
PLAN_SCHEMA: Final = "rh-stream-paper-pilot-plan/3"
SCOPE: Final = "STREAM_PAPER_PILOT"
ORDER: Final = "RH-LIQUID-MARKET-PAPER-PILOT-03"
APPROVAL_PATTERN: Final = re.compile(r"RH_SOLANA_STREAM_PAPER_PILOT_[0-9]{2}")
FIXTURE_APPROVAL_PATTERN: Final = re.compile(r"FIXTURE_[A-Z0-9_]{1,60}")
# Opened only by an activation commit after the operator's concrete start
# approval, and closed again (RETIRED_APPROVALS) after its one run.
# RH_SOLANA_STREAM_PAPER_PILOT_01 ran once (2026-12-18) and is retired.
# RH_SOLANA_STREAM_PAPER_PILOT_02 ran once (2026-12-18) and is retired.
# RH_SOLANA_STREAM_PAPER_PILOT_03 ran once (2026-12-18) and is retired.
OPEN_APPROVALS: Final[frozenset[str]] = frozenset()
COMMAND_MARKER: Final = "src.solana.live.stream_pilot"
WS_METHOD: Final = "websocket"
TX_METHOD: Final = "getTransaction"
SIG_METHOD: Final = "getSignaturesForAddress"
ACCOUNTS_METHOD: Final = "getMultipleAccounts"
HOLDERS_METHOD: Final = "getTokenLargestAccounts"
METHODS: Final = (WS_METHOD, TX_METHOD, SIG_METHOD, ACCOUNTS_METHOD, HOLDERS_METHOD)
RUN_SECONDS: Final = 1_800
MAX_CONCURRENT_CURVES: Final = 1
MAX_FOLLOWS: Final = 4
# A curve detected with less than this left of the run is not followed: it
# could not reach VECTOR's 120 s history and a join before the end.
MIN_REMAINING_TO_FOLLOW_SECONDS: Final = 240
MAX_CONNECTIONS: Final = 1
PUMPPORTAL_CONNECTIONS: Final = 1
MAX_SUBSCRIPTIONS: Final = 2 * MAX_FOLLOWS
MAX_MESSAGES: Final = 10_000
MAX_BYTES: Final = 10_000_000
MAX_FRAME_BYTES: Final = 64 * 1024
MAX_HTTP_READS: Final = 12
MAX_SIGNATURE_READS: Final = 4
# Reserved per read whatever its method (getSignaturesForAddress costs 10; a
# screen or a holder read 1, reserved at 10 like the rest: the cap stays 321).
TX_RESERVED_CREDITS: Final = 10
WS_RESERVED_CREDITS: Final = HELIUS_WS_CONNECTION_CREDITS + helius_ws_credits(MAX_BYTES)
MAX_RESERVED_CREDITS: Final = WS_RESERVED_CREDITS + MAX_HTTP_READS * TX_RESERVED_CREDITS
ORDER_CREDIT_CAP: Final = 350
MAX_WINDOW_SECONDS: Final = 2_400
MIN_SPACING_SECONDS: Final = 1.0
SUBSCRIBE_TIMEOUT_SECONDS: Final = 15.0
POLL_SECONDS: Final = 0.5
DRAIN_SECONDS: Final = 30.0
COMMITMENT: Final = "confirmed"
MAX_SUPPORTED_VERSION: Final = 1
CONSUMER: Final = Consumer.MONITORING
LIVE_CONFIRM_ENV: Final = "SOLANA_STREAM_PILOT_APPROVAL"
STATE_DIR_ENV: Final = "SOLANA_STREAM_PILOT_STATE_DIR"
STOP_FILE: Final = "STOP"
REFUSED: Final = 2
STOPPED: Final = 3
# Fixed before the run and bound by the plan digest: what the offline paper
# evaluation (`src.offline.streampaper`) may do with the evidence. Virtual
# money only; amounts in lamports.
PAPER_TERMS: Final[Mapping[str, Any]] = {
    "rules": "paper-stream-pilot-v2",
    "mode": "PAPER",
    "trade_release": "NOT_GRANTED",
    "virtual_capital_lamports": 1_000_000_000,
    "entry_lamports": pf.ENTRY_QUOTE_LAMPORTS,
    "max_open_positions": 1,
    "max_entries_per_curve": 1,
    "max_entries": 4,
    "max_realized_loss_lamports": 200_000_000,
    "fill_delay_seconds": pf.FILL_DELAY_SECONDS,
    "take_profit": "0.25",
    "stop_loss": "-0.20",
    "max_hold_seconds": 300,
    "haircut_bps": ts.QUOTE_HAIRCUT_BPS,
    "network_fee_lamports_per_side": 105_000,
    "token_account_rent_lamports": 2_039_280,
    "curve_variants": ["STANDARD"],
    # v2: what must be *established* (not merely "not blocked") before an
    # entry. Optional analysis (creator history, funders, sentiment) never
    # gates and never substitutes for these.
    "security_required": {
        "atlas_verdict": "CLEAR",
        "domains_pass": ["contract_integrity", "holder_integrity"],
        "max_top10_share_excl_curve": str(pf.MAX_TOP10_SHARE),
        "min_real_sol_lamports": pf.MIN_LIQUIDITY_LAMPORTS,
    },
    "optional_analysis": ["creator_history", "creator_funding", "sentiment"],
}

assert MAX_RESERVED_CREDITS <= ORDER_CREDIT_CAP
assert MAX_SIGNATURE_READS <= MAX_HTTP_READS
assert MAX_CONCURRENT_CURVES <= MAX_FOLLOWS


class PilotRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def run_token(run_id: str) -> str:
    return f"stream-pilot:{run_id}"


def limits_document() -> dict[str, Any]:
    return {
        "run_seconds": RUN_SECONDS,
        "max_concurrent_curves": MAX_CONCURRENT_CURVES,
        "max_follows": MAX_FOLLOWS,
        "follow_seconds": pf.FOLLOW_SECONDS,
        "quiet_release_seconds": pf.QUIET_RELEASE_SECONDS,
        "min_remaining_to_follow_seconds": MIN_REMAINING_TO_FOLLOW_SECONDS,
        "skip_mayhem_curves": True,
        "max_connections": MAX_CONNECTIONS,
        "pumpportal_connections": PUMPPORTAL_CONNECTIONS,
        "max_subscriptions": MAX_SUBSCRIPTIONS,
        "max_messages": MAX_MESSAGES,
        "max_bytes": MAX_BYTES,
        "max_frame_bytes": MAX_FRAME_BYTES,
        "max_http_reads": MAX_HTTP_READS,
        "max_signature_reads": MAX_SIGNATURE_READS,
        "max_fetch_per_gap": pf.MAX_FETCH_PER_GAP,
        "signature_page_limit": pf.SIGNATURE_PAGE_LIMIT,
        "join_delay_seconds": pf.JOIN_DELAY_SECONDS,
        "finalized_margin_seconds": pf.FINALIZED_MARGIN_SECONDS,
        "pre_window_margin_seconds": pf.PRE_WINDOW_MARGIN_SECONDS,
        "reorder_hold_seconds": ts.REORDER_HOLD_SECONDS,
        "reorder_hold_slots": ts.REORDER_HOLD_SLOTS,
        "grid_seconds": pf.GRID_SECONDS,
        "fill_delay_seconds": pf.FILL_DELAY_SECONDS,
        "ws_reserved_credits": WS_RESERVED_CREDITS,
        "tx_reserved_credits": TX_RESERVED_CREDITS,
        "max_reserved_credits": MAX_RESERVED_CREDITS,
        "order_credit_cap": ORDER_CREDIT_CAP,
        "max_window_seconds": MAX_WINDOW_SECONDS,
        "min_spacing_seconds": MIN_SPACING_SECONDS,
        "commitment": COMMITMENT,
        "retries": 0,
        "reconnects": 0,
        "creation_join": False,
        "selection": {
            "rules": pf.SELECTION_RULES,
            "min_candidate_age_seconds": pf.MIN_CANDIDATE_AGE_SECONDS,
            "screen_interval_seconds": pf.SCREEN_INTERVAL_SECONDS,
            "first_screen_seconds": pf.FIRST_SCREEN_SECONDS,
            "observation_reserve_seconds": pf.OBSERVATION_RESERVE_SECONDS,
            "young_screen_min_age_seconds": pf.YOUNG_SCREEN_MIN_AGE_SECONDS,
            "rescreen_min_liquidity_lamports": pf.RESCREEN_MIN_LIQUIDITY_LAMPORTS,
            "inactive_seconds": pf.INACTIVE_SECONDS,
            "early_recheck_min_screens_left": pf.EARLY_RECHECK_MIN_SCREENS_LEFT,
            "min_baseline_seconds": pf.MIN_BASELINE_SECONDS,
            "max_baseline_seconds": pf.MAX_BASELINE_SECONDS,
            "screen_max_candidates": pf.SCREEN_MAX_CANDIDATES,
            "max_screen_reads": pf.MAX_SCREEN_READS,
            "max_holder_reads": pf.MAX_HOLDER_READS,
            "history_limit": pf.HISTORY_LIMIT,
            "min_liquidity_lamports": pf.MIN_LIQUIDITY_LAMPORTS,
            "min_net_inflow_lamports": pf.MIN_NET_INFLOW_LAMPORTS,
            "max_top10_share_excl_curve": str(pf.MAX_TOP10_SHARE),
            "follow_message_share": pf.FOLLOW_MESSAGE_SHARE,
        },
    }


def config_document() -> dict[str, Any]:
    """Everything a plan fixes besides its run id: the configuration the
    operator approves (`config_digest`, documented before the approval)."""
    return {
        "schema": PLAN_SCHEMA,
        "rules": RULES,
        "order": ORDER,
        "mode": "PAPER",
        "trade_release": "NOT_GRANTED",
        "provider": HELIUS_FREE,
        "consumer": CONSUMER.value,
        "methods": list(METHODS),
        "stream_rules": ts.RULES,
        "quote_rules": ts.QUOTE_RULES,
        "feed_rules": pf.RULES,
        "limits": limits_document(),
        "paper": dict(PAPER_TERMS),
    }


def config_digest() -> str:
    return _digest(config_document())


HISTORY_KEYS: Final = frozenset(
    {"mint", "curve", "creation_signature", "detected_at", "creator", "v_sol_at_detection"}
)


def check_history(history: Any) -> list[dict[str, Any]]:
    """Earlier runs' detections a plan may carry into the pool: bounded,
    each a pump.fun curve of its own mint, nothing else."""
    if not isinstance(history, list) or len(history) > pf.HISTORY_LIMIT:
        raise PilotRefused("PLAN_HISTORY")
    seen: set[str] = set()
    for item in history:
        if not isinstance(item, Mapping) or set(item) != HISTORY_KEYS:
            raise PilotRefused("PLAN_HISTORY")
        if item["mint"] in seen or not is_bonding_curve_of(item["curve"], item["mint"]):
            raise PilotRefused("PLAN_HISTORY")
        seen.add(str(item["mint"]))
        try:
            datetime.fromisoformat(str(item["detected_at"]))
        except ValueError:
            raise PilotRefused("PLAN_HISTORY") from None
    return [dict(item) for item in history]


CARRY_POSITION_KEYS: Final = frozenset(
    {
        "rule",
        "origin_run_id",
        "origin_follow",
        "decision_at",
        "fill_at",
        "lamports_in",
        "tokens_minimum",
        "tokens_expected",
        "entry_mid",
        "invalidation",
    }
)


def check_carry(carry: Any) -> list[dict[str, Any]]:
    """A segment's carried open paper positions (RH-EVENT-DRIVEN-PAPER-TRADING-01):
    at most `pf.MAX_CARRY` curves, each a pump.fun curve of its own mint with the
    positions an earlier segment of the same operation left open on it."""
    if not isinstance(carry, list) or len(carry) > pf.MAX_CARRY:
        raise PilotRefused("PLAN_CARRY")
    seen: set[str] = set()
    for item in carry:
        if not isinstance(item, Mapping) or set(item) != {"launch", "positions"}:
            raise PilotRefused("PLAN_CARRY")
        check_history([dict(item["launch"])])
        mint = str(item["launch"]["mint"])
        positions = item["positions"]
        if mint in seen or not isinstance(positions, list) or not positions:
            raise PilotRefused("PLAN_CARRY")
        seen.add(mint)
        for position in positions:
            if not isinstance(position, Mapping) or set(position) != CARRY_POSITION_KEYS:
                raise PilotRefused("PLAN_CARRY")
            if position["rule"] not in RULE_NAMES:
                raise PilotRefused("PLAN_CARRY")
            for key in ("lamports_in", "tokens_minimum", "tokens_expected", "origin_follow"):
                if not isinstance(position[key], int) or position[key] < 0:
                    raise PilotRefused("PLAN_CARRY")
            try:
                for key in ("decision_at", "fill_at"):
                    datetime.fromisoformat(str(position[key]))
                Decimal(str(position["entry_mid"]))
                if position["invalidation"] is not None:
                    Decimal(str(position["invalidation"]))
            except (ValueError, ArithmeticError):
                raise PilotRefused("PLAN_CARRY") from None
    return [dict(item) for item in carry]


def merge_candidates(
    candidates: Sequence[Mapping[str, Any]], history: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The free discovery's candidates first (already ranked), then the earlier
    runs' history; each mint once, at most `pf.HISTORY_LIMIT`."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in [*candidates, *history]:
        values = {key: item.get(key) for key in HISTORY_KEYS}
        mint = str(values["mint"])
        if mint in seen or not is_bonding_curve_of(values["curve"], values["mint"]):
            continue
        seen.add(mint)
        merged.append(values)
    return check_history(merged[: pf.HISTORY_LIMIT])


def _as_launch(item: Mapping[str, Any]) -> pf.Launch:
    values: dict[str, Any] = {key: item.get(key) for key in HISTORY_KEYS}
    return pf.Launch(**values)


def _recorded_screens(document: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Every screen answer a result recorded, decoded per candidate (MEASURED at its receipt)."""
    launches: dict[str, pf.Launch] = {}
    for item in (document.get("plan") or {}).get("history") or []:
        if isinstance(item, Mapping) and isinstance(item.get("mint"), str):
            launches[str(item["mint"])] = _as_launch(item)
    for event in document.get("events", []):
        launch = event.get("launch") if event.get("kind") == "detect" else None
        if isinstance(launch, Mapping) and isinstance(launch.get("mint"), str):
            launches[str(launch["mint"])] = _as_launch(launch)
    found: dict[str, list[dict[str, Any]]] = {}
    for event in document.get("events", []):
        request = event.get("request") if event.get("kind") == "read_done" else None
        answer = event.get("answer")
        if not isinstance(request, Mapping) or request.get("purpose") != pf.SCREEN:
            continue
        values = answer.get("accounts") if isinstance(answer, Mapping) else None
        accounts = list(request.get("accounts") or [])
        if event.get("outcome") != "ANSWERED" or not isinstance(values, list):
            continue
        if len(values) != len(accounts):
            continue
        for index in range(0, len(accounts), 2):
            launch = launches.get(str(accounts[index]))
            if launch is None:
                continue
            facts = pf.screen_facts(launch, values[index], values[index + 1])
            found.setdefault(launch.mint, []).append({"at": event["at"], **facts})
    return found


def _history_worth_screening(screens: Sequence[Mapping[str, Any]]) -> int | None:
    """v3: the newest recorded real SOL of a candidate worth one more screen,
    or None: a standard SOL curve, not complete, both authorities revoked, at
    least one entry's real SOL and still moving."""
    newest = screens[-1]
    curve, mint = newest.get("curve"), newest.get("mint")
    if not isinstance(curve, Mapping) or not isinstance(mint, Mapping):
        return None
    if not newest.get("curve_derived_from_mint"):
        return None
    quote = curve.get("quote_mint")
    if (quote is not None and quote not in ts.SOL_QUOTE_MINTS) or curve["mayhem"]:
        return None
    if curve["complete"] or mint["mint_authority"] is not None:
        return None
    if mint["freeze_authority"] is not None or mint["restrictive_extensions"]:
        return None
    if mint["unknown_extensions"] or int(curve["real_sol"]) < pf.RESCREEN_MIN_LIQUIDITY_LAMPORTS:
        return None
    if pf._unchanged(screens, pf.INACTIVE_SECONDS):
        return None
    return int(curve["real_sol"])


def history_from_results(paths: Sequence[Path]) -> list[dict[str, Any]]:
    """Earlier detections worth one screen in this run (v3): only those whose
    newest recorded screen showed a standard SOL curve with at least one
    entry's real SOL that was still moving; most liquid first. Detections no
    screen ever measured are old launches of UNKNOWN liquidity: not carried
    (PILOT_02: none of PILOT_01's launches held 0.6 SOL after four hours)."""
    found: dict[str, dict[str, Any]] = {}
    screens: dict[str, list[dict[str, Any]]] = {}
    for path in paths:
        document = json.loads(path.read_text(encoding="utf-8"))
        launches = [
            event.get("launch")
            for event in document.get("events", [])
            if event.get("kind") == "detect"
        ]
        launches += list((document.get("plan") or {}).get("history") or [])
        for launch in launches:
            if not isinstance(launch, Mapping) or not isinstance(launch.get("mint"), str):
                continue
            item = {key: launch.get(key) for key in HISTORY_KEYS}
            if is_bonding_curve_of(item["curve"], item["mint"]):
                found.setdefault(str(item["mint"]), item)
        for mint, recorded in _recorded_screens(document).items():
            screens.setdefault(mint, []).extend(recorded)
    ranked: list[tuple[int, str, dict[str, Any]]] = []
    for mint, item in found.items():
        recorded = sorted(screens.get(mint, []), key=lambda s: str(s["at"]))
        real = _history_worth_screening(recorded) if recorded else None
        if real is not None:
            ranked.append((real, str(item["detected_at"]), item))
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return check_history([item for _, _, item in ranked[: pf.HISTORY_LIMIT]])


def build_plan(
    *,
    run_id: str | None = None,
    fixture: bool = False,
    history: Sequence[Mapping[str, Any]] = (),
    carry: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    plan: dict[str, Any] = {
        **config_document(),
        "run_id": run_id or str(uuid4()),
        "fixture": fixture,
        "history": check_history([dict(item) for item in history]),
    }
    # A segment of the event-driven operation always names its carry (maybe
    # none): its stream end is a technical boundary, not a follow's end.
    if carry is not None:
        plan["carry"] = check_carry([dict(item) for item in carry])
    plan["digest"] = _digest(plan)
    verify_plan(plan, expect_fixture=fixture)
    return plan


def verify_plan(plan: Mapping[str, Any], *, expect_fixture: bool) -> dict[str, Any]:
    if not isinstance(plan, Mapping) or plan.get("schema") != PLAN_SCHEMA:
        raise PilotRefused("PLAN_SCHEMA")
    body = {key: value for key, value in plan.items() if key != "digest"}
    if plan.get("digest") != _digest(body):
        raise PilotRefused("PLAN_DIGEST_MISMATCH")
    if bool(plan.get("fixture")) != expect_fixture:
        raise PilotRefused("PLAN_FIXTURE_MISMATCH")
    if plan.get("limits") != limits_document():
        raise PilotRefused("PLAN_LIMITS_CHANGED")
    if plan.get("paper") != dict(PAPER_TERMS):
        raise PilotRefused("PLAN_PAPER_TERMS_CHANGED")
    if plan.get("mode") != "PAPER" or plan.get("trade_release") != "NOT_GRANTED":
        raise PilotRefused("PLAN_NOT_PAPER")
    if plan.get("provider") != HELIUS_FREE or plan.get("consumer") != CONSUMER.value:
        raise PilotRefused("PLAN_PROVIDER")
    if (
        plan.get("methods") != list(METHODS)
        or plan.get("stream_rules") != ts.RULES
        or plan.get("quote_rules") != ts.QUOTE_RULES
        or plan.get("feed_rules") != pf.RULES
    ):
        raise PilotRefused("PLAN_METHOD")
    config = config_document()
    keys = {*config, "run_id", "fixture", "digest", "history"}
    if set(plan) not in (keys, {*keys, "carry"}) or any(
        plan[key] != value for key, value in config.items()
    ):
        raise PilotRefused("PLAN_CONFIG_CHANGED")
    check_history(plan["history"])
    if "carry" in plan:
        check_carry(plan["carry"])
    try:
        UUID(str(plan.get("run_id")))
    except ValueError:
        raise PilotRefused("PLAN_RUN_ID") from None
    return {"run_id": plan["run_id"], "digest": plan["digest"]}


def load_plan(path: Path, *, expect_fixture: bool) -> dict[str, Any]:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PilotRefused("PLAN_UNREADABLE") from None
    verify_plan(plan, expect_fixture=expect_fixture)
    return dict(plan)


def series_window(value: str) -> tuple[str, int] | None:
    """A paper series window id (`<series>_W<NNN>`): its series and number, else None."""
    from src.solana.live.paperseries import WINDOW_PATTERN

    match = WINDOW_PATTERN.fullmatch(value)
    return None if match is None else (match.group(1), int(match.group(2)))


def approval_id_for(value: str, *, simulated: bool) -> str:
    if value in RETIRED_APPROVALS:
        raise PilotRefused("APPROVAL_CONSUMED")
    window = None if simulated else series_window(value)
    if window is not None:
        from src.solana.live.paperseries import OPEN_SERIES

        # A window of a series opened in code; whether the series is in force
        # and this is its next window is the ledger's to say (`paperseries`).
        if window[0] not in OPEN_SERIES:
            raise PilotRefused("APPROVAL_NOT_OPEN_IN_CODE")
        return value
    pattern = FIXTURE_APPROVAL_PATTERN if simulated else APPROVAL_PATTERN
    if not pattern.fullmatch(value):
        raise PilotRefused("APPROVAL_ID_NOT_FOR_THIS_TRANSPORT")
    if not simulated and value not in OPEN_APPROVALS:
        raise PilotRefused("APPROVAL_NOT_OPEN_IN_CODE")
    return value


def binding(
    plan: Mapping[str, Any], code_sha: str, approval_id: str | None = None
) -> dict[str, Any]:
    window = None if approval_id is None else series_window(approval_id)
    series = {} if window is None else {"series": window[0], "series_window": window[1]}
    return {
        **series,
        "order": ORDER,
        "rules": RULES,
        "code_sha": code_sha,
        "run_id": plan["run_id"],
        "plan_digest": plan["digest"],
        "consumer": CONSUMER.value,
        "limits": limits_document(),
        "paper": dict(PAPER_TERMS),
        "history": len(plan["history"]),
    }


def pilot_approval(
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    code_sha: str,
    starts_at: datetime,
    ends_at: datetime,
    issued_by: str,
) -> ApprovalSpec:
    verify_plan(plan, expect_fixture=bool(plan.get("fixture")))
    if not re.fullmatch(r"[0-9a-f]{40}", code_sha):
        raise PilotRefused("CODE_SHA_INVALID")
    if not starts_at < ends_at:
        raise PilotRefused("APPROVAL_WINDOW_INVALID")
    return ApprovalSpec(
        approval_id=approval_id,
        scope=SCOPE,
        provider=HELIUS_FREE,
        methods=METHODS,
        max_duration_seconds=MAX_WINDOW_SECONDS,
        wallet_limit=0,
        request_limit=MAX_CONNECTIONS + MAX_HTTP_READS,
        credit_limit=MAX_RESERVED_CREDITS,
        starts_at=starts_at,
        ends_at=ends_at,
        issued_by=issued_by,
        provenance=binding(plan, code_sha, approval_id),
    )


def check_approval(
    info: Mapping[str, Any] | None,
    plan: Mapping[str, Any],
    *,
    code_sha: str,
    claim: str | None = None,
    expect_state: str = "ACTIVE",
) -> dict[str, Any]:
    """The ledger's approval is exactly the one bound to this code, run and plan."""
    if info is None:
        raise PilotRefused("APPROVAL_UNKNOWN")
    if expect_state not in ("ACTIVE", "ISSUED"):
        raise ValueError("expect_state is ACTIVE or ISSUED")
    if info.get("approval_id") in RETIRED_APPROVALS:
        raise PilotRefused("APPROVAL_RETIRED")
    if info["state"] != ApprovalState(expect_state):
        raise PilotRefused(f"APPROVAL_{info['state']}")
    if info["scope"] != SCOPE:
        raise PilotRefused("APPROVAL_SCOPE")
    if info["provider"] != HELIUS_FREE:
        raise PilotRefused("APPROVAL_PROVIDER")
    if sorted(info["methods"]) != sorted(METHODS):
        raise PilotRefused("APPROVAL_METHODS")
    if (
        info["request_limit"] != MAX_CONNECTIONS + MAX_HTTP_READS
        or info["credit_limit"] != MAX_RESERVED_CREDITS
        or info["credit_limit"] > ORDER_CREDIT_CAP
        or info["max_duration_seconds"] > MAX_WINDOW_SECONDS
        or info["wallet_limit"] != 0
    ):
        raise PilotRefused("APPROVAL_LIMITS")
    if info.get("provenance") != binding(plan, code_sha, str(info.get("approval_id"))):
        raise PilotRefused("APPROVAL_BINDING_MISMATCH")
    if expect_state == "ISSUED":
        return dict(info)
    activated, end = info.get("activated_at"), info.get("effective_end")
    if activated is None or end is None:
        raise PilotRefused("APPROVAL_NOT_ACTIVATED")
    if (cal._aware(end) - cal._aware(activated)).total_seconds() > MAX_WINDOW_SECONDS:
        raise PilotRefused("APPROVAL_WINDOW_TOO_LONG")
    claimed = info.get("claimed_by")
    if claimed is not None and claimed != claim:
        raise PilotRefused("APPROVAL_CLAIMED_BY_ANOTHER_RUN")
    if info.get("reserved_requests", 0):
        raise PilotRefused("APPROVAL_ALREADY_USED")  # the run happens once
    return dict(info)


# -- the run -----------------------------------------------------------------------


@dataclass
class PilotOutcome:
    started_at: str | None = None
    ended_at: str | None = None
    stop_reason: str | None = None
    halted: bool = False
    discovery: Counter[str] = field(default_factory=Counter)
    stream_end: str | None = None
    subscriptions: int = 0
    unsubscriptions: int = 0
    messages: int = 0
    bytes: int = 0
    frames: Counter[str] = field(default_factory=Counter)
    first_frame_at: str | None = None
    last_frame_at: str | None = None
    ws_reserved: bool = False
    ws_estimated_credits: int = 0
    reads: list[dict[str, Any]] = field(default_factory=list)
    reads_reserved: int = 0
    reads_sent: int = 0
    listings_issued: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "rules": RULES,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "stop_reason": self.stop_reason,
            "halted": self.halted,
            "discovery": dict(self.discovery),
            "stream_end": self.stream_end,
            "subscriptions": self.subscriptions,
            "unsubscriptions": self.unsubscriptions,
            "messages": self.messages,
            "bytes": self.bytes,
            "frames": dict(self.frames),
            "first_frame_at": self.first_frame_at,
            "last_frame_at": self.last_frame_at,
            "ws_estimated_credits": self.ws_estimated_credits,
            "reserved_credits": (WS_RESERVED_CREDITS if self.ws_reserved else 0)
            + self.reads_reserved * TX_RESERVED_CREDITS,
            "reads_reserved": self.reads_reserved,
            "reads_sent": self.reads_sent,
            "listings_issued": self.listings_issued,
            "reads": self.reads,
        }


Gate = Callable[[], str | None]
_CLOSED: Final = "__closed__"
# Stream ends that consume the approval; every other end locks it.
CLEAN_ENDS: Final = frozenset(
    {"RUN_TIME_REACHED", "FOLLOWS_COMPLETE", "SELECTION_EXHAUSTED", "MESSAGE_CAP", "BYTE_CAP"}
)


class _Meter:
    """Every Helius frame counted before it is parsed; the caps end the stream."""

    def __init__(self, outcome: PilotOutcome) -> None:
        self.outcome = outcome

    def count(self, frame: str | bytes, at: datetime) -> int:
        size = len(frame.encode() if isinstance(frame, str) else frame)
        self.outcome.messages += 1
        self.outcome.bytes += size
        self.outcome.first_frame_at = self.outcome.first_frame_at or at.isoformat()
        self.outcome.last_frame_at = at.isoformat()
        return size

    def exhausted(self) -> str | None:
        if self.outcome.messages >= MAX_MESSAGES:
            return "MESSAGE_CAP"
        if self.outcome.bytes >= MAX_BYTES - MAX_FRAME_BYTES:
            return "BYTE_CAP"
        return None


def message_of(frame: str | bytes) -> Any:
    try:
        return json.loads(frame)
    except ValueError:
        return None


def launch_of(frame: str | bytes, received: datetime, counts: Counter[str]) -> pf.Launch | None:
    """A PumpPortal frame: a new pump.fun curve, or None (every case counted)."""
    raw = frame if isinstance(frame, str) else frame.decode("utf-8", "replace")
    parsed = pumpportal.parse_message(raw, received)
    claim = parsed.claim
    if claim is None:
        counts[parsed.event or "no_claim"] += 1
        return None
    if claim.kind is not pumpportal.ClaimKind.NEW_TOKEN or claim.curve_account is None:
        counts["not_a_new_curve"] += 1
        return None
    counts["new_curves"] += 1
    creator = claim.facts.get("creator")
    v_sol = claim.facts.get("v_sol_in_bonding_curve")
    return pf.Launch(
        mint=claim.mint,
        curve=claim.curve_account,
        creation_signature=claim.signature,
        detected_at=claim.received_at.isoformat(),
        creator=creator if isinstance(creator, str) else None,
        v_sol_at_detection=v_sol if isinstance(v_sol, str) else None,
    )


class _Run:
    """The live loop: one place that changes the feed, in receipt order."""

    def __init__(
        self,
        outcome: PilotOutcome,
        budget: SharedBudget,
        *,
        tx_port: Any,
        approval_id: str,
        claim: str,
        gate: Gate,
        end: float,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float],
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self.outcome, self.budget, self.tx_port = outcome, budget, tx_port
        self.approval_id, self.claim, self.gate, self.end = approval_id, claim, gate, end
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.meter = _Meter(outcome)
        self.queue: asyncio.Queue[tuple[str, Any, datetime]] = asyncio.Queue()
        self.requests: asyncio.Queue[pf.ReadRequest | None] = asyncio.Queue()
        self.feed: pf.PilotFeed | None = None
        self.helius: WsConnection | None = None
        self.discovery: WsConnection | None = None
        self.next_id = 0
        self.pending: dict[int, tuple[str, str, float]] = {}  # id -> (kind, mint, deadline)
        self.unsubscribing: set[int] = set()
        self.routes: dict[int, tuple[str, str]] = {}
        self.subs: dict[str, list[tuple[str, int]]] = {}
        self.late: list[tuple[str, int]] = []
        self.reads_issued = 0
        self.halt: str | None = None
        self.stop_reads = False
        self.last_sent: float | None = None
        self.in_flight = 0
        self.history: list[pf.Launch] = []
        self.carry: list[pf.Launch] = []
        self.run_seconds: float = float(RUN_SECONDS)
        # The local interim state for the cockpit (display only, never decides).
        self.live: lj.LiveJournal | None = None

    def tick_live(self, *, phase: str = "RUNNING", force: bool = False) -> None:
        if self.live is not None:
            self.live.tick(self.feed, live_state(self.outcome), phase=phase, force=force)

    # -- reads (one worker, sequential) ------------------------------------------------

    async def read(self, request: pf.ReadRequest) -> tuple[str, Any]:
        item: dict[str, Any] = {**request.as_json()}
        self.outcome.reads.append(item)
        if self.stop_reads:  # queued before the stream ended: never sent after it
            item["outcome"] = "NOT_SENT:STREAM_ENDED"
            return item["outcome"], None
        if (reason := self.gate()) is not None:
            item["outcome"] = f"NOT_SENT:{reason}"[:60]
            return item["outcome"], None
        if self.last_sent is not None:
            wait = MIN_SPACING_SECONDS - (self.monotonic() - self.last_sent)
            if wait > 0:
                await self.sleep(wait)
        if (reason := await self.tx_port.pace(self.gate)) is not None:
            item["outcome"] = f"NOT_SENT:{reason}"[:60]
            return item["outcome"], None
        try:
            reservation = await self.budget.reserve(
                consumer=CONSUMER,
                approval_id=self.approval_id,
                method=request.method,
                reserved=TX_RESERVED_CREDITS,
                expected=cal.expected_credits(request.method),
                claim=self.claim,
            )
        except BudgetRefused as refused:
            item["outcome"] = "NOT_SENT:BUDGET"
            self.halt = f"BUDGET:{refused.code}"[:60]
            return item["outcome"], None
        self.outcome.reads_reserved += 1
        before = self.tx_port.attempts
        answer: Any = None
        try:
            if (reason := self.gate()) is not None:
                raise RunStop(reason)
            self.tx_port.arm(request.method)
            self.last_sent = self.monotonic()
            if request.method == SIG_METHOD:
                follow = self.feed.follows[request.mint] if self.feed else None
                assert follow is not None
                page = await self.tx_port.signatures(
                    follow.launch.curve,
                    before=request.before,
                    until=request.until,
                    limit=pf.SIGNATURE_PAGE_LIMIT,
                )
                item["outcome"], answer = "ANSWERED", page
            elif request.method == ACCOUNTS_METHOD:
                answer = await self.tx_port.account_data(list(request.accounts or ()))
                item["outcome"] = "ANSWERED"
            elif request.method == HOLDERS_METHOD:
                answer = await self.tx_port.token_largest_accounts(request.mint)
                item["outcome"] = "ANSWERED"
            else:
                item["outcome"], answer = await self.tx_port.versioned_transaction(
                    request.signature,
                    commitment=COMMITMENT,
                    max_supported_version=MAX_SUPPORTED_VERSION,
                )
        except ProviderHalt as error:
            item["outcome"] = str(getattr(error, "outcome", None) or error.reason)[:60]
            self.halt = error.reason
            self.outcome.halted = True
        except RunStop as error:
            item["outcome"] = f"NOT_SENT:{error.reason}"[:60]
        except ProviderUnavailable as error:
            item["outcome"] = str(getattr(error, "outcome", None) or error)[:60]
            item["fault"] = str(error)[:60]
        finally:
            self.tx_port.disarm()
        sent = self.tx_port.attempts != before
        item["sent"] = sent
        await self.budget.settle(reservation.id, sent=sent, outcome=str(item["outcome"])[:60])
        if sent:
            self.outcome.reads_sent += 1
        if item["outcome"] != "ANSWERED":
            answer = None
        return str(item["outcome"]), answer

    async def reader_http(self) -> None:
        while True:
            request = await self.requests.get()
            if request is None:
                return
            try:
                outcome, answer = await self.read(request)
            except Exception as error:  # noqa: BLE001 - recorded, the gap stays unproven
                outcome, answer = f"ERROR:{type(error).__name__}"[:60], None
            await self.queue.put(("read", (request, outcome, answer), self.clock()))

    async def reader_ws(self, source: str, connection: WsConnection) -> None:
        try:
            while True:
                frame = await connection.recv()
                await self.queue.put((source, frame, self.clock()))
        except WsClosed:
            await self.queue.put((source, _CLOSED, self.clock()))
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - the stream ends, never resumed
            await self.queue.put((source, f"{_CLOSED}:{type(error).__name__}", self.clock()))

    # -- subscriptions -----------------------------------------------------------------

    async def _send(self, method: str, params: list[Any]) -> int:
        assert self.helius is not None
        self.next_id += 1
        body = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        await self.helius.send(json.dumps(body, separators=(",", ":")))
        return self.next_id

    async def subscribe(self, launch: pf.Launch) -> None:
        if self.outcome.subscriptions + len(self.pending) + 2 > MAX_SUBSCRIPTIONS:
            raise PilotRefused("SUBSCRIPTIONS_EXCEED_LIMIT")
        deadline = self.monotonic() + SUBSCRIBE_TIMEOUT_SECONDS
        for kind, method, params in (
            ("logs", "logsSubscribe", [{"mentions": [launch.curve]}, {"commitment": COMMITMENT}]),
            (
                "account",
                "accountSubscribe",
                [launch.curve, {"encoding": "base64", "commitment": COMMITMENT}],
            ),
        ):
            ident = await self._send(method, params)
            self.pending[ident] = (kind, launch.mint, deadline)

    async def unsubscribe(self, subscriptions: Sequence[tuple[str, int]]) -> None:
        for kind, sub in subscriptions:
            method = "logsUnsubscribe" if kind == "logs" else "accountUnsubscribe"
            self.unsubscribing.add(await self._send(method, [sub]))
            self.outcome.unsubscriptions += 1

    # -- frames ------------------------------------------------------------------------

    def can_follow(self) -> str | None:
        assert self.feed is not None
        if len(self.feed.follows) >= MAX_FOLLOWS:
            return "FOLLOWS_EXHAUSTED"
        if len(self.feed.active()) >= MAX_CONCURRENT_CURVES:
            return "CONCURRENCY_FULL"
        if self.end - self.monotonic() < MIN_REMAINING_TO_FOLLOW_SECONDS:
            return "RUN_ENDING"
        return None

    async def on_discovery(self, frame: str | bytes, received: datetime) -> None:
        assert self.feed is not None
        self.outcome.discovery["frames"] += 1
        launch = launch_of(frame, received, self.outcome.discovery)
        if launch is None:
            return
        if launch.mint in self.feed.pool:
            self.outcome.discovery["duplicate"] += 1
            return
        # v2: never followed at detection; pooled for a later screen.
        self.feed.detect(launch, received, follow=False, reason="POOLED")
        self.outcome.discovery["detected:POOLED"] += 1
        if len(self.feed.follows) >= MAX_FOLLOWS and self.discovery is not None:
            with contextlib.suppress(WsClosed, OSError):
                await self.discovery.close()
            self.discovery = None
            self.outcome.discovery["closed_after_last_follow"] += 1

    def on_helius(self, frame: str | bytes, received: datetime) -> str | None:
        """One Helius frame into the feed; returns a reason to end the stream."""
        assert self.feed is not None
        self.meter.count(frame, received)
        message = message_of(frame)
        if not isinstance(message, dict):
            self.outcome.frames["not_json_object"] += 1
            return None
        ident = message.get("id")
        if isinstance(ident, int) and ident in self.pending:
            kind, mint, _ = self.pending.pop(ident)
            result = message.get("result")
            if "error" in message or not isinstance(result, int) or isinstance(result, bool):
                self.outcome.frames["subscribe_refused"] += 1
                return "SUBSCRIBE_REFUSED"
            self.routes[result] = (kind, mint)
            self.outcome.subscriptions += 1
            self.outcome.frames["confirmation"] += 1
            if self.feed.follows[mint].released_at is None:
                self.subs.setdefault(mint, []).append((kind, result))
            else:
                self.late.append((kind, result))  # released before it was confirmed
            return None
        if isinstance(ident, int) and ident in self.unsubscribing:
            self.unsubscribing.discard(ident)
            self.outcome.frames["unsubscribe_ack"] += 1
            return None
        method, params = message.get("method"), message.get("params")
        if not isinstance(params, dict) or params.get("subscription") not in self.routes:
            self.outcome.frames["unexpected"] += 1
            return None
        kind, mint = self.routes[params["subscription"]]
        follow = self.feed.follows[mint]
        if follow.released_at is not None:
            self.outcome.frames["after_release"] += 1
            return None
        result = params.get("result")
        if not isinstance(result, dict):
            self.outcome.frames["malformed"] += 1
            return None
        if kind == "logs" and method == "logsNotification":
            self.outcome.frames["logs"] += 1
            self.feed.logs(mint, result, received, seq=self.feed.next_seq())
        elif kind == "account" and method == "accountNotification":
            value, context = result.get("value"), result.get("context")
            data = value.get("data") if isinstance(value, dict) else None
            slot = context.get("slot") if isinstance(context, dict) else None
            lamports = value.get("lamports") if isinstance(value, dict) else None
            if (
                isinstance(data, list)
                and len(data) == 2
                and data[1] == "base64"
                and isinstance(data[0], str)
                and isinstance(slot, int)
            ):
                self.outcome.frames["account"] += 1
                self.feed.account(
                    mint,
                    data[0],
                    slot,
                    received,
                    seq=self.feed.next_seq(),
                    lamports=lamports if isinstance(lamports, int) else None,
                )
            else:
                self.outcome.frames["account_malformed"] += 1
        else:
            self.outcome.frames["unexpected_method"] += 1
        return None

    # -- policy ------------------------------------------------------------------------

    async def policy(self, now: datetime) -> None:
        assert self.feed is not None
        # Snapshots up to `now` first: what the policy journals at `now` comes
        # after them, live and in the replay alike.
        self.feed.advance(now)
        for mint, reason in self.feed.due_releases(now):
            self.feed.release(mint, reason, now)
            await self.unsubscribe(self.subs.pop(mint, []))
        if self.late:
            late, self.late = self.late, []
            await self.unsubscribe(late)
        for launch in self.feed.due_follows():
            refusal = self.can_follow()
            if refusal is not None or self.stop_reads or self.halt is not None:
                self.feed.unchoose(launch.mint, now, refusal or "STOPPED")
                continue
            await self.subscribe(launch)  # the subscription first, then the journal
            self.feed.start_follow(launch.mint, now)
            self.outcome.discovery["followed"] += 1
        for request in self.feed.wanted_reads(now):
            listing = request.method == SIG_METHOD
            if self.stop_reads or self.halt is not None:
                self.feed.skipped(request, now, "STOPPED")
            elif self.reads_issued >= MAX_HTTP_READS:
                self.feed.skipped(request, now, "READ_CAP")
            elif listing and self.outcome.listings_issued >= MAX_SIGNATURE_READS:
                self.feed.skipped(request, now, "LISTING_CAP")
            else:
                self.feed.requested(request, now)
                self.reads_issued += 1
                self.outcome.listings_issued += listing
                self.in_flight += 1
                await self.requests.put(request)

    def finished(self) -> str | None:
        assert self.feed is not None
        if self.halt is not None:
            return self.halt
        if (reason := self.gate()) is not None:
            return reason
        if self.monotonic() >= self.end:
            return "RUN_TIME_REACHED"
        if (reason := self.meter.exhausted()) is not None:
            return reason
        if any(deadline <= self.monotonic() for _, _, deadline in self.pending.values()):
            return "SUBSCRIBE_TIMEOUT"
        if len(self.feed.follows) >= MAX_FOLLOWS and not self.feed.active() and not self.in_flight:
            return "FOLLOWS_COMPLETE"
        if (
            self.feed.screens_requested >= pf.MAX_SCREEN_READS
            and not self.feed.active()
            and not self.in_flight
            and not any(c.state in ("SELECTED", "CHOSEN") for c in self.feed.pool.values())
        ):
            return "SELECTION_EXHAUSTED"
        return None

    async def loop(self) -> str:
        assert self.feed is not None
        while True:
            self.tick_live()
            if (reason := self.finished()) is not None:
                return reason
            try:
                source, payload, received = await asyncio.wait_for(self.queue.get(), POLL_SECONDS)
            except TimeoutError:
                now = self.clock()
                self.feed.advance(now)
                await self.policy(now)
                continue
            self.feed.advance(received)
            if source == "read":
                request, outcome, answer = payload
                self.in_flight -= 1
                self.feed.read_done(request, outcome, answer, received)
            elif source == "discovery":
                if isinstance(payload, str) and payload.startswith(_CLOSED):
                    self.outcome.discovery["closed"] += 1
                    self.discovery = None
                elif self.discovery is not None:
                    await self.on_discovery(payload, received)
            elif isinstance(payload, str) and payload.startswith(_CLOSED):
                return "WS_CLOSED"
            else:
                reason = self.on_helius(payload, received)
                if reason is not None:
                    return reason
            await self.policy(self.clock())


async def run_pilot(
    budget: SharedBudget,
    *,
    discovery_port: WsPort,
    helius_ws: WsPort,
    helius_ws_url: str,
    tx_port: Any,
    approval_id: str,
    claim: str,
    gate: Gate,
    run_seconds: float,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    discovery_url: str = pumpportal.PUMPPORTAL_URL,
    history: Sequence[Mapping[str, Any]] = (),
    live: lj.LiveJournal | None = None,
    carry: Sequence[pf.Launch] = (),
) -> tuple[PilotOutcome, pf.PilotFeed | None]:
    outcome = PilotOutcome(started_at=clock().isoformat())
    run = _Run(
        outcome,
        budget,
        tx_port=tx_port,
        approval_id=approval_id,
        claim=claim,
        gate=gate,
        end=monotonic() + min(float(RUN_SECONDS), run_seconds),
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
    )
    run.history = [pf.Launch(**dict(item)) for item in history]
    run.carry = list(carry)
    run.run_seconds = min(float(RUN_SECONDS), run_seconds)
    run.live = live
    try:
        await _run(run, discovery_port, helius_ws, helius_ws_url, discovery_url)
    finally:
        outcome.ended_at = clock().isoformat()
        # the last interim state is the whole journal: it rebuilds the result's feed
        run.tick_live(phase="ENDED", force=True)
    return outcome, run.feed


async def _run(
    run: _Run,
    discovery_port: WsPort,
    helius_ws: WsPort,
    helius_ws_url: str,
    discovery_url: str,
) -> None:
    outcome = run.outcome
    # 1. discovery answers first (free; no Helius contact before)
    try:
        run.discovery = await discovery_port.connect(
            pumpportal.checked_url(discovery_url), timeout_seconds=SUBSCRIBE_TIMEOUT_SECONDS
        )
        await run.discovery.send(pumpportal.subscription_message("subscribeNewToken"))
        first = await asyncio.wait_for(run.discovery.recv(), SUBSCRIBE_TIMEOUT_SECONDS)
    except (WsClosed, TimeoutError, OSError) as error:
        outcome.stop_reason = f"DISCOVERY_FAILED:{type(error).__name__}"[:60]
        if run.discovery is not None:
            with contextlib.suppress(WsClosed, OSError):
                await run.discovery.close()
        return
    outcome.discovery["first_frame"] += 1
    del first  # an acknowledgement or a claim from before the stream: not followed
    if (reason := run.gate()) is not None:
        outcome.stop_reason = reason
        with contextlib.suppress(WsClosed, OSError):
            await run.discovery.close()
        return
    # 2. one Helius connection, reserved first
    try:
        ws_reservation = await run.budget.reserve(
            consumer=CONSUMER,
            approval_id=run.approval_id,
            method=WS_METHOD,
            reserved=WS_RESERVED_CREDITS,
            expected=WS_RESERVED_CREDITS,
            claim=run.claim,
        )
    except BudgetRefused as refused:
        outcome.stop_reason = f"BUDGET:{refused.code}"[:60]
        with contextlib.suppress(WsClosed, OSError):
            await run.discovery.close()
        return
    outcome.ws_reserved = True
    connected = attempted = False
    tasks: list[asyncio.Task[None]] = []
    try:
        if (reason := run.gate()) is not None:
            outcome.stop_reason = reason
            return
        attempted = True
        run.helius = await helius_ws.connect(
            helius_ws_url, timeout_seconds=SUBSCRIBE_TIMEOUT_SECONDS
        )
        connected = True
        run.feed = pf.PilotFeed(
            started_at=run.clock(),
            entry_quote_lamports=int(PAPER_TERMS["entry_lamports"]),
            history=run.history,
            carry=run.carry,
            creation_join=False,
            run_seconds=run.run_seconds,
            max_follows=MAX_FOLLOWS,
            min_remaining_seconds=MIN_REMAINING_TO_FOLLOW_SECONDS,
            selection_rules=pf.SELECTION_RULES,
        )
        if run.live is not None:
            run.live.start()
        tasks = [
            asyncio.create_task(run.reader_ws("discovery", run.discovery)),
            asyncio.create_task(run.reader_ws("helius", run.helius)),
            asyncio.create_task(run.reader_http()),
        ]
        outcome.stream_end = await run.loop()
    except (WsClosed, TimeoutError, OSError) as error:
        outcome.stream_end = f"CONNECT_FAILED:{type(error).__name__}"[:60]
    finally:
        await _wind_down(run, tasks)
        outcome.ws_estimated_credits = (
            helius_ws_credits(outcome.bytes) + HELIUS_WS_CONNECTION_CREDITS if connected else 0
        )
        await run.budget.settle(
            ws_reservation.id,
            sent=attempted,  # a handshake attempt may already count: never given back
            outcome=(outcome.stream_end or outcome.stop_reason or "NOT_SENT")[:60],
        )
    if outcome.stream_end not in CLEAN_ENDS:
        outcome.stop_reason = outcome.stop_reason or outcome.stream_end


async def _wind_down(run: _Run, tasks: list[asyncio.Task[None]]) -> None:
    """Close the stream: release every follow, let an in-flight read finish
    (bounded), journal what it brought, then close both connections."""
    feed = run.feed
    run.stop_reads = True  # a read already sent finishes; none queued is sent
    for task in tasks[:2]:
        task.cancel()
    if tasks:
        await run.requests.put(None)
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(tasks[2]), DRAIN_SECONDS)
        tasks[2].cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    if feed is not None:
        now = run.clock()
        feed.advance(now)
        for follow in sorted(feed.active(), key=lambda f: f.number):
            feed.release(follow.launch.mint, "STREAM_END", now)
        while not run.queue.empty():
            source, payload, received = run.queue.get_nowait()
            if source == "read":
                request, outcome, answer = payload
                at = max(received, now)
                feed.advance(at)
                feed.read_done(request, outcome, answer, at)
        feed.finish(run.clock(), run.outcome.stream_end or "STOPPED")
    for connection in (run.helius, run.discovery):
        if connection is not None:
            with contextlib.suppress(WsClosed, OSError):
                await connection.close()


# -- the result --------------------------------------------------------------------------


def result_document(
    plan: Mapping[str, Any],
    outcome: PilotOutcome,
    feed: pf.PilotFeed | None,
    *,
    approval_id: str,
) -> dict[str, Any]:
    """The private result file: every input as received, and what the feed made of it."""
    document: dict[str, Any] = {
        "plan": dict(plan),
        "plan_digest": plan["digest"],
        "approval_id": approval_id,
        "label": approval_id,
        **outcome.summary(),
        "trade_release": "NOT_GRANTED",
        "executions": 0,
    }
    if feed is None:
        return document
    follows = sorted(feed.follows.values(), key=lambda f: f.number)
    bundle, instants = pf.evidence_bundle(
        feed,
        run_id=str(plan["run_id"]),
        label=approval_id,
        started_at=feed.started_at.isoformat(),
        ended_at=None if feed.ended_at is None else feed.ended_at.isoformat(),
        stop_reason=outcome.stream_end,
    )
    document.update(
        feed_started_at=feed.started_at.isoformat(),
        feed_run_seconds=None
        if feed.run_end is None
        else (feed.run_end - feed.started_at).total_seconds(),
        selection=feed.selection_report(),
        events=feed.events,
        follows=[feed.follow_report(f) for f in follows],
        snapshots=feed.snapshots,
        feed_digest=feed.digest(),
        bundle=bundle,
        instants=instants,
        resources=resources(outcome, feed),
    )
    return document


_OUTCOME_FIELDS: Final = (
    "started_at",
    "ended_at",
    "stop_reason",
    "halted",
    "discovery",
    "stream_end",
    "subscriptions",
    "unsubscriptions",
    "messages",
    "bytes",
    "frames",
    "first_frame_at",
    "last_frame_at",
    "ws_reserved",
    "ws_estimated_credits",
    "reads",
    "reads_reserved",
    "reads_sent",
    "listings_issued",
)


def live_state(outcome: PilotOutcome) -> dict[str, Any]:
    """The outcome's counters as they stand (for the interim progress file)."""
    found = {name: getattr(outcome, name) for name in _OUTCOME_FIELDS}
    found["discovery"] = dict(outcome.discovery)
    found["frames"] = dict(outcome.frames)
    found["reads"] = [dict(item) for item in outcome.reads]
    return found


def live_document(
    plan: Mapping[str, Any],
    progress: Mapping[str, Any],
    rows: list[tuple[int, str, dict[str, Any]]],
) -> dict[str, Any]:
    """A result document from an interim state: the journal rows rebuilt by
    the same replay that checks a finished run, up to the progress instant,
    with the counters as they stood. Nothing after that instant is in it."""
    if progress.get("plan_digest") != plan.get("digest"):
        raise PilotRefused("LIVE_PLAN_MISMATCH")
    inputs = lj.result_inputs(plan, progress, rows)
    feed = pf.replay(inputs, entry_quote_lamports=int(plan["paper"]["entry_lamports"]))
    if feed.ended_at is None:
        feed.advance(datetime.fromisoformat(str(progress["at"])))
    state = dict(progress.get("state") or {})
    outcome = PilotOutcome(
        **{name: state[name] for name in _OUTCOME_FIELDS if name in state},
    )
    outcome.discovery = Counter(outcome.discovery)
    outcome.frames = Counter(outcome.frames)
    document = result_document(plan, outcome, feed, approval_id=str(progress["approval_id"]))
    loaded: dict[str, Any] = json.loads(json.dumps(document, sort_keys=True))
    return loaded


def resources(outcome: PilotOutcome, feed: pf.PilotFeed) -> dict[str, Any]:
    trades = sum(len(f.stream.received) for f in feed.follows.values())
    credits = outcome.ws_estimated_credits
    return {
        "label": "ESTIMATE: 2 credits per started 0.1 MB + 1 per connection; reads billed "
        "1 each, reserved 10 each (helius-credit-billing); not a billed figure",
        "messages": outcome.messages,
        "bytes": outcome.bytes,
        "trades_received": trades,
        "bytes_per_trade": None if not trades else round(outcome.bytes / trades, 1),
        "ws_credits_estimate": credits,
        "ws_credits_per_trade": None if not trades else round(credits / trades, 4),
        "reads_sent": outcome.reads_sent,
        "reads_billed_estimate": outcome.reads_sent,
        "reserved_credits": outcome.summary()["reserved_credits"],
        "estimated_credits": credits + outcome.reads_sent,
    }


def replay_check(result: Mapping[str, Any]) -> dict[str, Any]:
    """The journal through a fresh feed: the same snapshots, joins and bundle?"""
    feed = pf.replay(result, entry_quote_lamports=int(result["plan"]["paper"]["entry_lamports"]))
    bundle, instants = pf.evidence_bundle(
        feed,
        run_id=str(result["plan"]["run_id"]),
        label=str(result["label"]),
        started_at=feed.started_at.isoformat(),
        ended_at=None if feed.ended_at is None else feed.ended_at.isoformat(),
        stop_reason=result.get("stream_end"),
    )
    same_feed = feed.digest() == result.get("feed_digest")
    same_bundle = bundle["content_sha256"] == result.get("bundle", {}).get("content_sha256")
    same_instants = instants == result.get("instants")
    return {
        "feed_digest": feed.digest(),
        "feed_equal": same_feed,
        "bundle_sha256": bundle["content_sha256"],
        "bundle_equal": same_bundle,
        "instants_equal": same_instants,
        "equivalent": same_feed and same_bundle and same_instants,
    }


def reproduction(result: Mapping[str, Any]) -> dict[str, Any]:
    """Offline, no provider: a recorded run under its own and this code's
    selection. The recorded journal must still replay to the recorded feed;
    the pacing is traced on the recorded detections without market answers,
    and the recorded screen answers are judged at their recorded instants."""
    plan = result["plan"]
    if plan.get("digest") != _digest({k: v for k, v in plan.items() if k != "digest"}):
        raise PilotRefused("PLAN_DIGEST_MISMATCH")
    recorded = (plan.get("limits", {}).get("selection") or {}).get("rules", pf.SELECTION_RULES_V1)
    return {
        "recorded_rules": recorded,
        "replay": replay_check(result),
        "pacing": {
            rules: pf.pacing_trace(result, selection_rules=rules)
            for rules in sorted({str(recorded), pf.SELECTION_RULES})
        },
        "judgement": {
            rules: pf.judgement_trace(result, selection_rules=rules)
            for rules in sorted({str(recorded), pf.SELECTION_RULES})
        },
        "claim": "pacing and judgement only: what later screens would have found is UNKNOWN",
    }


# -- operator wrapper --------------------------------------------------------------------


def _state_dir(environ: Mapping[str, str]) -> Path:
    value = environ.get(STATE_DIR_ENV, "").strip()
    if not value or not Path(value).is_absolute() or not Path(value).is_dir():
        raise PilotRefused(f"{STATE_DIR_ENV} must name an existing absolute directory")
    path = Path(value)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PilotRefused("STATE_DIR_NOT_PRIVATE")
    return path


async def run_live(
    context: Any,
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    simulated: bool,
    environ: Mapping[str, str],
    identity_file: Path | None,
    inner: Any = None,
    ws_ports: tuple[WsPort, WsPort] | None = None,
    exclusivity_check: Callable[[], bool] | None = None,
    lock_factory: Callable[[Any, str], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
    clock_statement: Any = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
    run_seconds: float | None = None,
    monotonic: Callable[[], float] | None = None,
    live_dir: Path | None = None,
) -> dict[str, Any]:
    """Everything before the first contact, then the pilot, then lock or finish."""
    from src.solana.live.codeversion import code_version
    from src.solana.wallets.helius import (
        STREAM_PILOT_METHODS,
        GuardedTransport,
        HeliusEndpoint,
        HeliusProviderPort,
        load_key,
    )
    from src.solana.wallets.live import Refused, advisory_lock, host_clock_evidence

    if not simulated and (
        inner is not None
        or ws_ports is not None
        or exclusivity_check is not None
        or lock_factory is not None
        or clock is not None
        or run_seconds is not None
        or monotonic is not None
    ):
        raise PilotRefused("SIMULATION_HOOKS_ON_A_REAL_RUN")
    wall = clock or (lambda: datetime.now(UTC))
    budget = context.budget
    code_sha = str(environ.get(cal.CODE_SHA_ENV, "")) if simulated else code_version(environ)
    token = run_token(str(plan["run_id"]))
    info = check_approval(
        await approval_record(budget, approval_id), plan, code_sha=code_sha, claim=token
    )
    key_file = cal._key_file(environ)
    if exclusivity_check is None:
        if simulated:
            raise PilotRefused("SIMULATED_RUN_NEEDS_AN_EXCLUSIVITY_STUB")
        exclusivity_check = lambda: bool(cal.exclusive_now(key_file)["exclusive"])  # noqa: E731
    if not exclusivity_check():
        raise PilotRefused("NOT_EXCLUSIVE")
    state = _state_dir(environ)
    if (state / STOP_FILE).exists():
        raise PilotRefused("STOP_FILE_PRESENT")
    try:
        attestation = await host_clock_evidence(
            budget, required=not simulated, statement=clock_statement
        )
    except Refused as refused:
        raise PilotRefused(str(refused).split(":", 1)[0]) from None
    take_lock = lock_factory or advisory_lock
    async with take_lock(context.engine, "LEDGER"):
        if info.get("claimed_by") is None:
            await budget.claim(approval_id, run_token=token, actor="stream-pilot")
        now = wall()
        remaining = (cal._aware(info["effective_end"]) - now).total_seconds() - DRAIN_SECONDS
        seconds = max(0.0, min(float(RUN_SECONDS), remaining, run_seconds or RUN_SECONDS))
        if seconds <= 0:
            raise PilotRefused("APPROVAL_WINDOW_ENDING")
        started = time.monotonic()
        if identity_file is not None:
            from src.solana.live.deadlines import RunDeadlines
            from src.solana.live.watchdog import write_identity

            write_identity(
                identity_file,
                RunDeadlines.build(
                    now, approved_seconds=seconds, local_drain_limit_seconds=int(DRAIN_SECONDS)
                ),
                approval_id,
                marker=COMMAND_MARKER,
            )
        elif not simulated:
            raise PilotRefused("WATCHDOG_IDENTITY_REQUIRED")
        # Reads in flight at the stream's end may finish within the drain.
        gate = cal.Gate(started + seconds + DRAIN_SECONDS, state, exclusivity_check)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, gate.stopped.set)
        if simulated:
            if inner is None or ws_ports is None:
                raise PilotRefused("SIMULATED_RUN_NEEDS_A_TRANSPORT")
            endpoint = HeliusEndpoint("simulated-not-a-key-0000")
            discovery_port, helius_ws = ws_ports
        else:
            endpoint = load_key(key_file)
            from src.solana.wallets.live import _quiet_transport_logs

            _quiet_transport_logs()
            from src.solana.live import net  # the network, only past every check above

            inner = net.HttpxPort()
            discovery_port = net.WebsocketsPort(max_frame_bytes=MAX_FRAME_BYTES)
            helius_ws = net.WebsocketsPort(max_frame_bytes=MAX_FRAME_BYTES)
        transport = GuardedTransport(
            inner,
            endpoint,
            clock=wall,
            host_clock_attested=attestation is not None,
            attested_until=None if attestation is None else attestation["attested_until"],
            methods=STREAM_PILOT_METHODS,
        )
        port = HeliusProviderPort(
            transport,
            endpoint,
            max_requests=MAX_HTTP_READS,
            duration_seconds=max(1, int(seconds + DRAIN_SECONDS)),
            window_closed=gate,
        )
        try:
            outcome, feed = await run_pilot(
                budget,
                discovery_port=discovery_port,
                helius_ws=helius_ws,
                helius_ws_url=endpoint.ws_url,
                tx_port=port,
                approval_id=approval_id,
                claim=token,
                gate=gate,
                run_seconds=seconds,
                clock=wall,
                monotonic=monotonic or time.monotonic,
                sleep=sleep,
                history=plan["history"],
                carry=pf.carried_launches(plan),
                live=None
                if live_dir is None
                else lj.LiveJournal(
                    live_dir,
                    header={
                        "approval_id": approval_id,
                        "run_id": str(plan["run_id"]),
                        "plan_digest": plan["digest"],
                        "rules": RULES,
                    },
                    clock=wall,
                    monotonic=monotonic or time.monotonic,
                ),
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await cal.lock(budget, approval_id, actor="stream-pilot-crash")
            raise
        finally:
            aclose = getattr(inner, "aclose", None)
            if callable(aclose):
                await aclose()
        if outcome.stop_reason is not None:
            state_after = await cal.lock(budget, approval_id, actor="stream-pilot-stop")
        else:
            state_after = await cal.finish(budget, approval_id, actor="stream-pilot-done")
    return {
        "outcome": outcome,
        "feed": feed,
        "http_attempts": transport.attempts,
        "approval_state_after": state_after,
        "transport": "simulated" if simulated else "helius",
    }


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


def _brief(document: Mapping[str, Any]) -> dict[str, Any]:
    keep = (
        "started_at",
        "ended_at",
        "stop_reason",
        "halted",
        "stream_end",
        "discovery",
        "subscriptions",
        "unsubscriptions",
        "messages",
        "bytes",
        "frames",
        "ws_estimated_credits",
        "reserved_credits",
        "reads_reserved",
        "reads_sent",
        "listings_issued",
        "feed_digest",
        "resources",
    )
    brief = {key: document.get(key) for key in keep}
    brief["follows"] = [
        {
            "number": f["number"],
            "mint": f["launch"]["mint"],
            "release_reason": f["release_reason"],
            "mayhem": f["mayhem"],
            "join": f["join"].get("status"),
            "trades": f["stream"]["trades"],
            "coverage": f["stream"]["coverage"],
        }
        for f in document.get("follows", [])
    ]
    selection = document.get("selection") or {}
    brief["selection"] = {
        key: selection.get(key)
        for key in ("pool", "by_origin", "states", "screens_requested", "holders_requested")
    }
    brief["bundle_sha256"] = document.get("bundle", {}).get("content_sha256")
    brief["eligible_instants"] = sum(1 for i in document.get("instants", []) if i["eligible"])
    return brief


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.stream_pilot")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("plan")
    make.add_argument("--out", required=True, type=Path)
    make.add_argument("--history-result", action="append", default=[], type=Path)
    # The event-driven operation's segments: the free discovery's ranked
    # candidates and the open paper positions an earlier segment left.
    make.add_argument("--candidates", type=Path)
    make.add_argument("--carry", type=Path)
    issue = commands.add_parser("issue")
    issue.add_argument("--plan", required=True, type=Path)
    issue.add_argument("--approval-id", required=True)
    issue.add_argument("--starts-at", required=True)
    issue.add_argument("--ends-at", required=True)
    issue.add_argument("--issued-by", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("--plan", required=True, type=Path)
    activate.add_argument("--approval-id", required=True)
    activate.add_argument("--confirm-approval-id", required=True)
    activate.add_argument("--operator", required=True)
    go = commands.add_parser("run")
    go.add_argument("--plan", required=True, type=Path)
    go.add_argument("--approval-id", required=True)
    go.add_argument("--confirm-live-provider-calls", default=None)
    go.add_argument("--identity-file", required=True, type=Path)
    go.add_argument("--out", required=True, type=Path)
    go.add_argument("--stated-utc", required=True, help="time read from an independent source")
    go.add_argument("--clock-source", required=True)
    go.add_argument("--operator", required=True)
    again = commands.add_parser("replay")
    again.add_argument("--result", required=True, type=Path)
    reproduce = commands.add_parser("reproduce")
    reproduce.add_argument("--result", required=True, type=Path)
    locked = commands.add_parser("lock")
    locked.add_argument("--approval-id", required=True)
    locked.add_argument("--reason", required=True)
    commands.add_parser("stop")
    args = parser.parse_args(argv)
    from src.solana.live.codeversion import REPOSITORY, CodeVersionRefused, code_version
    from src.solana.providerbudget.persistence import BudgetIsolationError, LedgerUnavailable
    from src.solana.wallets.helius import KeyFileRefused

    context: Any = None
    try:
        if args.command == "stop":
            state_dir = _state_dir(environ)
            (state_dir / STOP_FILE).touch()
            _print({"stop_file": str(state_dir / STOP_FILE)})
            return 0
        if args.command == "plan":
            history = history_from_results(args.history_result)
            if args.candidates is not None:
                found = json.loads(args.candidates.read_text(encoding="utf-8"))
                history = merge_candidates(found if isinstance(found, list) else [], history)
            carry = None
            if args.carry is not None:
                carry = json.loads(args.carry.read_text(encoding="utf-8"))
            plan = build_plan(history=history, carry=carry)
            path = save_private(plan, args.out, repository=REPOSITORY)
            _print({"plan": str(path), **verify_plan(plan, expect_fixture=False)})
            return 0
        if args.command == "replay":
            result = json.loads(args.result.read_text(encoding="utf-8"))
            verify_plan(result["plan"], expect_fixture=bool(result["plan"].get("fixture")))
            check = replay_check(result)
            _print(check)
            return 0 if check["equivalent"] else 1
        if args.command == "reproduce":
            result = json.loads(args.result.read_text(encoding="utf-8"))
            _print(reproduction(result))
            return 0
        if args.command == "lock":
            if not (
                APPROVAL_PATTERN.fullmatch(args.approval_id) or series_window(args.approval_id)
            ):
                raise PilotRefused("APPROVAL_ID_NOT_FOR_THIS_TRANSPORT")
            context = await cal._open_ledger(environ)
            state = await cal.lock(
                context.budget, args.approval_id, actor=f"lock:{args.reason}"[:60]
            )
            _print({"approval_id": args.approval_id, "state": state})
            return 0
        # Refused before the ledger is opened: an id this code does not open.
        approval_id = approval_id_for(args.approval_id, simulated=False)
        plan = load_plan(args.plan, expect_fixture=False)
        context = await cal._open_ledger(environ)
        budget = context.budget
        if series_window(approval_id) is not None:
            from src.solana.live import paperseries as ps

            # Issue: the series' next window, within its caps. Activate and
            # run: its series still in force (not revoked, not expired).
            in_series = ps.authorize_window if args.command == "issue" else ps.series_in_force
            try:
                await in_series(
                    budget, approval_id, code_sha=code_version(environ), now=datetime.now(UTC)
                )
            except ps.SeriesRefused as refused:
                raise PilotRefused(refused.code) from None
        if args.command == "issue":
            spec = pilot_approval(
                plan,
                approval_id=approval_id,
                code_sha=code_version(environ),
                starts_at=cal._utc(args.starts_at),
                ends_at=cal._utc(args.ends_at),
                issued_by=args.issued_by[:80],
            )
            await budget.issue(spec)
            _print({"issued": approval_id, "binding": dict(spec.provenance)})
            return 0
        if args.command == "activate":
            if args.confirm_approval_id != approval_id:
                raise PilotRefused("APPROVAL_ID_NOT_CONFIRMED")
            check_approval(
                await approval_record(budget, approval_id),
                plan,
                code_sha=code_version(environ),
                expect_state="ISSUED",
            )
            end = await budget.activate(approval_id, actor=args.operator[:60])
            _print({"approval_id": approval_id, "state": "ACTIVE", "effective_end": end})
            return 0
        # run
        if (
            args.confirm_live_provider_calls != approval_id
            or environ.get(LIVE_CONFIRM_ENV, "") != approval_id
        ):
            raise PilotRefused("LIVE_CALLS_NOT_CONFIRMED")
        out = args.out.resolve()
        if out.is_relative_to(REPOSITORY.resolve()) or out.exists():
            raise PilotRefused("OUT_FILE_REFUSED")  # checked before anything is sent
        from src.solana.wallets.live import ClockStatement

        result = await run_live(
            context,
            plan,
            approval_id=approval_id,
            simulated=False,
            environ=environ,
            identity_file=args.identity_file,
            live_dir=out.parent / lj.DIR_NAME,
            clock_statement=ClockStatement(
                stated=cal._utc(args.stated_utc),
                source=args.clock_source[:80],
                operator=args.operator[:60],
            ),
        )
        outcome: PilotOutcome = result["outcome"]
        document = result_document(plan, outcome, result["feed"], approval_id=approval_id)
        save_private(document, out, repository=REPOSITORY)
        _print(
            {
                **{k: v for k, v in result.items() if k not in ("outcome", "feed")},
                **_brief(document),
            }
        )
        return STOPPED if outcome.stop_reason else 0
    except (
        PilotRefused,
        cal.CalibrationRefused,
        BudgetRefused,
        LedgerUnavailable,
        BudgetIsolationError,
        CodeVersionRefused,
        KeyFileRefused,
    ) as error:
        code = getattr(error, "code", None) or str(error)
        sys.stderr.write(f"REFUSED: {code}\n")
        return REFUSED
    except OSError as error:
        sys.stderr.write(f"REFUSED: {type(error).__name__}\n")
        return REFUSED
    finally:
        if context is not None:
            await context.engine.dispose()


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()


__all__ = [
    "APPROVAL_PATTERN",
    "COMMAND_MARKER",
    "MAX_RESERVED_CREDITS",
    "OPEN_APPROVALS",
    "PAPER_TERMS",
    "PilotOutcome",
    "PilotRefused",
    "build_plan",
    "check_approval",
    "config_digest",
    "config_document",
    "pilot_approval",
    "replay_check",
    "reproduction",
    "result_document",
    "run_live",
    "run_pilot",
    "verify_plan",
]
