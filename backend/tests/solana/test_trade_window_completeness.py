"""RH-TRADE-WINDOW-COMPLETENESS-01: few launches, read contiguously and completely.

Everything here is SYNTHETIC (no provider, no network). PILOT04 (2026-12-16)
completed 1 of its 26 trade windows: each window sampled 1–10 of up to 599
successful signatures, its windows were 10 minutes apart (VECTOR wants a flow
horizon at most 120 s old), and 3 of its 13 deep follows were promoted after
their follow-up had ended. These tests pin what depth-runner-v5 and
frugal-ladder-v3 do instead, and what stays exactly as it was: the budget,
the pace, the method reservations, SENTINEL and the execution field.
"""

import asyncio
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.agents.vector import offline as vector_offline
from src.offline import market
from src.offline.pipeline import ReplayConfig
from src.offline.pipeline import run as run_replay
from src.solana.discovery.sql import launches
from src.solana.evidence import schema_v4
from src.solana.intelligence.export import Rows, _window_reason, trade_observations
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import HELIUS_RESERVED_CREDITS, PeriodLimits, Provider
from src.solana.live.depth import (
    CONFIRMATION_MARGIN,
    FOCUS_DROPPED_BACKLOG,
    FOCUS_DROPPED_PAGE_TRUNCATED,
    OBSERVATION_COMPLETE,
    OBSERVATION_NET_ZERO,
    OBSERVATION_NO_ACTIVITY,
    OBSERVATION_PARTIAL,
    RUNNER_VERSION_V4,
    RUNNER_VERSION_V5,
    TRADE_SELECTION_CONTIGUOUS,
    DepthConfig,
    DepthRefused,
    SignatureInfo,
    contiguous_prefix,
    merge_backlog,
    proven_end,
)
from src.solana.live.ladder import (
    VERSION_V2,
    VERSION_V3,
    CurveRead,
    Ladder,
    LadderConfig,
    LadderRefused,
    Stage,
)
from src.solana.live.load_fixture import LoadHeliusFixturePort
from src.solana.live.pacing import PacedBudget
from src.solana.live.pilot import PilotOutput
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import PumpPortalFixturePort, build_scenario
from src.solana.live.rpc import HttpReply
from src.solana.live.run import (
    APPROVAL_ENV,
    APPROVED_RUN_DATABASES,
    DISCOVERY_APPROVALS,
    FIXTURE_PILOT03_OPTIONS,
    FIXTURE_PILOT04_DEPTH,
    FIXTURE_PILOT05_DEPTH,
    FIXTURE_PILOT05_LADDER,
    LIVE04,
    MAX_PILOT_DURATION,
    PILOT01_CAPS,
    PILOT03,
    PILOT04,
    PILOT05,
    Refused,
    approve_discovery,
    limits_digest,
    limits_document,
)
from src.solana.persistence import MIGRATIONS
from src.solana.wallets.simulated import synthetic_signature
from tests.offline import builder as b
from tests.offline.test_evidence_gaps import view, window
from tests.offline.test_trade_flow_agents import _records, market_flow
from tests.solana.live_support import SimulatedClock

T = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
PILOT05_DIGEST = "708ca928f20768b862e198e8a4049ae4677ec4e94e838a17abe93cacb0a11176"


def sig(name: str, slot: int, second: float | None, *, failed: bool = False) -> SignatureInfo:
    when = None if second is None else T + timedelta(seconds=second)
    return SignatureInfo(synthetic_signature(name), slot, failed, when)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# --- 1. the backlog: pagination, deduplication, slot boundaries ---------------------------


def test_a_page_joins_the_backlog_in_chain_order_without_repeats_or_failures():
    a, b_, c, d = sig("a", 10, 1), sig("b", 11, 2), sig("c", 12, 3), sig("d", 12, 3)
    failed = sig("f", 11, 2, failed=True)
    # Newest first, as the provider answers; `a` was read, `b` is listed already.
    page = [d, c, failed, b_, a]
    backlog, repeated = merge_backlog([b_], page, {a.signature})
    assert [entry.signature for entry in backlog] == [b_.signature, c.signature, d.signature]
    assert repeated == 2  # a (read) and b (listed): never read twice
    # Within a slot the page's own order is kept (c before d, as the chain had them).
    again, repeated = merge_backlog(backlog, page, {a.signature})
    assert again == backlog and repeated == 4


def test_the_read_part_ends_at_a_slot_boundary():
    backlog = [sig("a", 10, 1), sig("b", 11, 2), sig("c", 11, 2), sig("d", 12, 3)]
    assert contiguous_prefix(backlog, 10) == 4
    assert contiguous_prefix(backlog, 3) == 3
    # Reading 2 would split slot 11: only slot 10 is read.
    assert contiguous_prefix(backlog, 2) == 1
    assert contiguous_prefix(backlog, 0) == 0 and contiguous_prefix([], 5) == 0
    same = [sig("x", 7, 1), sig("y", 7, 1)]
    assert contiguous_prefix(same, 1) == 0  # one slot: all of it or nothing


def test_the_proven_end_is_the_first_unread_block_second_or_nothing():
    backlog = [sig("a", 10, 1), sig("b", 11, 2), sig("c", 12, 5)]
    assert proven_end(backlog, 2) == T + timedelta(seconds=5)
    assert proven_end(backlog, 1) == T + timedelta(seconds=2)
    assert proven_end(backlog, 0) is None  # nothing read: nothing proven
    assert proven_end(backlog, 3) is None  # all read: the page decides
    # No block time for the first unread one: the last read one's second bounds it.
    unknown = [sig("a", 10, 1), sig("b", 11, 2), sig("c", 12, None)]
    assert proven_end(unknown, 2) == T + timedelta(seconds=2)
    assert proven_end([sig("a", 10, None), sig("b", 11, None)], 1) is None


# --- 2. the configuration ---------------------------------------------------------------


def test_v5_is_its_own_runner_and_leaves_v1_to_v4_documents_alone():
    v5 = FIXTURE_PILOT05_DEPTH
    assert v5.runner == RUNNER_VERSION_V5 and v5.contiguous and not v5.market_first
    assert FIXTURE_PILOT04_DEPTH.runner == RUNNER_VERSION_V4
    for key in ("window_cadence_seconds", "focus_backlog_transactions"):
        assert key in v5.document() and key not in FIXTURE_PILOT04_DEPTH.document()
        assert key not in PILOT04.depth.document()  # type: ignore[union-attr]
    with pytest.raises(DepthRefused, match="cadence, not fixed offsets"):
        replace(v5, trade_offsets=(60,))
    with pytest.raises(DepthRefused, match="cadence within"):
        replace(v5, window_cadence_seconds=10)
    with pytest.raises(DepthRefused, match="backlog bound"):
        replace(v5, focus_backlog_transactions=0)
    with pytest.raises(DepthRefused, match="belong to depth-runner-v5"):
        replace(FIXTURE_PILOT04_DEPTH, window_cadence_seconds=60)
    with pytest.raises(DepthRefused, match="late plan"):
        DepthConfig(
            trade_selection=TRADE_SELECTION_CONTIGUOUS,
            trade_offsets=(),
            window_cadence_seconds=60,
            focus_backlog_transactions=5,
        )


def test_pilot05_keeps_pilot04s_budget_pace_and_reservations_and_stays_closed():
    assert PILOT05.depth is not None and PILOT04.depth is not None
    assert PILOT05.ladder is not None and PILOT04.ladder is not None
    # Only the follow changes: key, database, order, depth collection and ladder.
    changed = {"key", "database", "depth", "ladder", "order"}
    for name in PILOT04.__dataclass_fields__:
        if name not in changed:
            assert getattr(PILOT05, name) == getattr(PILOT04, name), name
    assert PILOT05.depth == replace(
        PILOT04.depth,
        trade_offsets=(),
        trade_selection=TRADE_SELECTION_CONTIGUOUS,
        window_cadence_seconds=60,
        focus_backlog_transactions=25,
        # Leaves the routine (probes, checks) 30 credits of the paced headroom:
        # with PILOT04's 5 the windows starved 44 probes in the simulation.
        task_floor_credits=30,
    )
    assert PILOT05.ladder == replace(
        PILOT04.ladder, max_concurrent_deep=3, min_follow_remaining_seconds=600
    )
    # The order's ceilings: 6 900 s, 1 500 Helius requests, 2 000 reserved credits.
    helius = PILOT05.run_limits[Provider.HELIUS_FREE]
    assert PILOT05.max_duration_seconds == MAX_PILOT_DURATION == 6_900
    assert (helius.credits, helius.requests) == (2_000, 1_500)
    assert PILOT05.run_limits == PILOT04.run_limits == PILOT03.run_limits
    # The day plan, burst and promotion floor are PILOT04's; so is every reservation.
    for field in (
        "pace_credits_per_day",
        "burst_credits",
        "budget_credits",
        "promote_floor_credits",
    ):
        assert getattr(PILOT05.ladder, field) == getattr(PILOT04.ladder, field), field
    assert PILOT05.pilot_options == PILOT04.pilot_options
    assert HELIUS_RESERVED_CREDITS["getTransaction"] == 10
    assert HELIUS_RESERVED_CREDITS["getSignaturesForAddress"] == 10
    assert PILOT05.depth.max_transactions == PILOT04.depth.max_transactions == 10
    # Frozen before any run, and not open: a separate order approves it.
    assert limits_digest(PILOT05) == PILOT05_DIGEST
    assert limits_document(PILOT05)["depth"]["runner"] == RUNNER_VERSION_V5
    assert limits_document(PILOT05)["ladder"]["version"] == VERSION_V3
    assert dict(DISCOVERY_APPROVALS) == {}
    assert PILOT05.database in APPROVED_RUN_DATABASES
    with pytest.raises(Refused):
        approve_discovery({APPROVAL_ENV: PILOT05.key})


# --- 3. the ladder: promoted in time, slots handed back ----------------------------------


def _ladder(**changes: Any) -> Ladder:
    config = LadderConfig(
        budget_credits=2_000,
        horizon_seconds=6_000,
        deep_follow_seconds=1_200,
        max_concurrent_deep=1,
        **changes,
    )
    return Ladder(config, started_at=T)


def _watching(ladder: Ladder, launch_id: Any, detected: datetime, now: datetime) -> None:
    ladder.claim(launch_id, detected, detected)
    track = ladder.tracks[launch_id]
    probe = CurveRead(launch_id, detected + timedelta(seconds=5), 100, 1_000, False)
    later = CurveRead(launch_id, now - timedelta(seconds=1), 150, 900, False)
    track.reads = [probe, later]
    track.probe = probe
    track.stage = Stage.WATCH


def test_v3_promotes_only_with_enough_follow_up_ahead():
    now = T + timedelta(seconds=1_000)
    late, early = uuid4(), uuid4()
    ladder = _ladder(min_follow_remaining_seconds=600)
    _watching(ladder, late, now - timedelta(seconds=700), now)  # 500 s ahead
    _watching(ladder, early, now - timedelta(seconds=300), now)  # 900 s ahead
    ladder._promote(now, 0)
    assert ladder.tracks[late].stage == Stage.WATCH
    assert ladder.tracks[late].waiting_reason == "DEEP_TOO_LATE"
    assert ladder.tracks[early].stage == Stage.DEEP_FOLLOW
    # v2 (no bound) would have promoted the late one first: it grew as much.
    legacy = _ladder()
    _watching(legacy, late, now - timedelta(seconds=700), now)
    legacy._promote(now, 0)
    assert legacy.tracks[late].stage == Stage.DEEP_FOLLOW
    assert legacy.config.version != VERSION_V3
    with pytest.raises(LadderRefused):
        _ladder(min_follow_remaining_seconds=1_200)


def test_a_released_focus_frees_its_slot_for_the_next_candidate():
    now = T + timedelta(seconds=400)
    first, second = uuid4(), uuid4()
    ladder = _ladder(min_follow_remaining_seconds=300)
    _watching(ladder, first, now - timedelta(seconds=200), now)
    _watching(ladder, second, now - timedelta(seconds=150), now)
    ladder._promote(now, 0)
    assert ladder.deep_active() == 1
    assert ladder.tracks[second].waiting_reason == "DEEP_SLOTS_FULL"
    promoted = next(k for k, t in ladder.tracks.items() if t.stage == Stage.DEEP_FOLLOW)
    assert ladder.release(promoted, FOCUS_DROPPED_BACKLOG, now)
    assert ladder.tracks[promoted].stage == Stage.RELEASED
    assert ladder.tracks[promoted].reason == FOCUS_DROPPED_BACKLOG
    assert not ladder.release(promoted, FOCUS_DROPPED_BACKLOG, now)  # once
    ladder._promote(now, 0)
    assert ladder.deep_active() == 1 and all(t.stage != Stage.WATCH for t in ladder.tracks.values())


def test_v2_ladder_documents_stay_as_pinned():
    assert PILOT04.ladder is not None and PILOT04.ladder.version == VERSION_V2
    assert "min_follow_remaining_seconds" not in PILOT04.ladder.document()


# --- 4. the windows on a synthetic stream -------------------------------------------------


def _observer(
    sessions: Any,
    clock: SimulatedClock,
    out: Path,
    depth: DepthConfig,
    http: Any,
    ws: Any,
) -> CombinedObserver:
    return CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key="FIXTURE-TRADE-WINDOW-COMPLETENESS",
            duration_seconds=260,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=2_000, requests=1_500),
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=1_000),
            },
            pass_seconds=5,
            heartbeat_seconds=1,
            min_reconnect_seconds=0.5,
            run_scope=True,
            allowed_methods=LIVE04.allowed_methods,
            helius_attempts_per_second=5,
            helius_credit_rate=(2_000, 300.0),
            stop_on_helius_exhausted=True,
            stop_on_rate_limited=True,
            single_run=True,
            depth=depth,
            ladder=FIXTURE_PILOT05_LADDER,
            caps=PILOT01_CAPS,
            **replace(FIXTURE_PILOT03_OPTIONS, snapshot_seconds=30).combined(),
        ),
        sessions=clock.track(sessions),
        pilot=PilotOutput.create(out),
        schema=len(MIGRATIONS),
        ws_port=ws,
        ws_url=PUMPPORTAL_URL,
        http_port=http,
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


class RecordingHelius(LoadHeliusFixturePort):
    """The load fixture's Helius, keeping every transaction it was asked for."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.transactions: list[str] = []

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        if request.get("method") == "getTransaction":
            self.transactions.append(request["params"][0])
        return await super().post(url, body, timeout_seconds=timeout_seconds)


async def _rows(sessions: Any, table: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(select(table))).mappings())


async def _run(sessions: Any, tmp_path: Path, depth: DepthConfig) -> tuple[Any, Any, Any]:
    clock = SimulatedClock()
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = RecordingHelius(scenario, ws, creation_trade=True)
    parent = tmp_path / "pilots"
    parent.mkdir(mode=0o700)
    run = _observer(sessions, clock, parent / "run", depth, http, ws)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 240)
    return run, result, (clock, scenario, http)


def _chain_time(http: Any, launch: Any, signature: str) -> datetime | None:
    if signature == launch.signature:
        return datetime.fromtimestamp(http._time(launch.offset) - 1, UTC)
    for trade in http.trades[launch.label]:
        if trade.signature == signature:
            return datetime.fromtimestamp(http._time(trade.offset), UTC)
    return None


async def test_every_complete_window_holds_every_trade_of_its_interval(live_sessions, tmp_path):
    run, result, (clock, scenario, http) = await _run(
        live_sessions, tmp_path, FIXTURE_PILOT05_DEPTH
    )
    assert result.stop_reason == "DURATION_REACHED"
    assert run.depth is not None and run.depth.report.runner == RUNNER_VERSION_V5
    windows = await _rows(live_sessions, schema_v4.trade_windows)
    trades = await _rows(live_sessions, schema_v4.trade_observations)
    rows = {row["id"]: row for row in await _rows(live_sessions, launches)}
    by_mint = {launch.mint: launch for launch in scenario.launches}
    stored = {row["signature"] for row in trades}
    complete = [w for w in windows if w["complete"]]
    assert complete, "the focused follow completes windows on the synthetic stream"
    for window_row in complete:
        launch = by_mint[rows[window_row["launch_id"]]["mint"]]
        start, end = _aware(window_row["window_start"]), _aware(window_row["window_end"])
        assert window_row["metrics"]["observation"] in {
            OBSERVATION_COMPLETE,
            OBSERVATION_NO_ACTIVITY,
        }
        # Ground truth: every trade of the chain inside [start, end) was read and stored.
        truth = [
            trade.signature
            for trade in http.trades[launch.label]
            if (when := _chain_time(http, launch, trade.signature)) is not None
            and start <= when < end
            and when <= _aware(window_row["known_at"])
        ]
        assert set(truth) <= stored, (launch.label, start, end)
        # Known only once proven: every trade it holds was received by then
        # (no look-ahead: the reads come after the proven end).
        known = _aware(window_row["known_at"])
        assert end <= known
        held = [
            _aware(t["received_at"])
            for t in trades
            if t["launch_id"] == window_row["launch_id"]
            and t["occurred_at"] is not None
            and start <= _aware(t["occurred_at"]) < end
        ]
        assert all(received <= known for received in held), (known, max(held))
    # Nothing read twice; every window says what it observed.
    # (A creation is also the oldest entry of its creator's history: the funding
    # search reads it once more, as it did before v5. No trade window does.)
    creations = {launch.signature for launch in scenario.launches}
    reads = Counter(http.transactions)
    assert reads and all(n == 1 or name in creations for name, n in reads.items())
    assert all(n <= 2 for n in reads.values())
    for window_row in windows:
        assert window_row["metrics"]["observation"] in {
            OBSERVATION_COMPLETE,
            OBSERVATION_NO_ACTIVITY,
            OBSERVATION_PARTIAL,
            OBSERVATION_NET_ZERO,
        }
        assert window_row["complete"] == (
            window_row["metrics"]["observation"] in {OBSERVATION_COMPLETE, OBSERVATION_NO_ACTIVITY}
        )
        if not window_row["complete"] and not window_row["metrics"].get("curve_unchanged"):
            assert window_row["metrics"]["incomplete_reasons"]  # a labelled gap
    # The budget: within the pace and the run's caps; the analysis never trades.
    assert run.budget is not None
    assert run.helius_reserved <= run.budget.paced(clock.wall()) <= 2_000
    status = run.pilot_status(final=True)
    assert status["trade_release"] == "NOT_GRANTED"


async def test_complete_windows_follow_each_other_without_a_gap(live_sessions, tmp_path):
    run, _, _ = await _run(live_sessions, tmp_path, FIXTURE_PILOT05_DEPTH)
    windows = await _rows(live_sessions, schema_v4.trade_windows)
    by_launch: dict[Any, list[Any]] = {}
    for row in windows:
        by_launch.setdefault(row["launch_id"], []).append(row)
    chained = 0
    for items in by_launch.values():
        read = sorted(
            (w for w in items if not w["metrics"].get("curve_unchanged")),
            key=lambda w: _aware(w["window_start"]),
        )
        for before, after in zip(read, read[1:], strict=False):
            # A read window starts where the proven coverage ended: at the end of
            # the last complete window, never later (no unread stretch between).
            if before["complete"]:
                assert _aware(after["window_start"]) <= _aware(before["window_end"])
                chained += _aware(after["window_start"]) == _aware(before["window_end"])
    assert chained > 0


async def test_a_backlog_beyond_its_bound_drops_the_focus_and_frees_the_slot(
    live_sessions, tmp_path
):
    depth = replace(FIXTURE_PILOT05_DEPTH, focus_backlog_transactions=1)
    run, result, _ = await _run(live_sessions, tmp_path, depth)
    assert result.stop_reason == "DURATION_REACHED"
    assert run.depth is not None and run.ladder is not None
    dropped = run.depth.report.focus[FOCUS_DROPPED_BACKLOG]
    assert dropped > 0
    windows = await _rows(live_sessions, schema_v4.trade_windows)
    tasks = await _rows(live_sessions, schema_v4.depth_tasks)
    focus_of = {item.launch_id: item.focus for item in run.depth.followed.values()}
    for launch_id, focus in focus_of.items():
        if focus is None:
            continue
        mine = sorted(
            (w for w in windows if w["launch_id"] == launch_id),
            key=lambda w: _aware(w["computed_at"]),
        )
        # The window that saw the backlog is a labelled gap, and the last one.
        assert mine[-1]["metrics"]["contiguous"]["focus"] == focus
        assert not mine[-1]["complete"]
        assert "GAP_BACKLOG" in mine[-1]["metrics"]["incomplete_reasons"]
        assert mine[-1]["metrics"]["transactions"]["fetched"] == 0  # nothing sampled
        # No trade window is planned for it afterwards.
        windows_tasks = [
            t for t in tasks if t["launch_id"] == launch_id and t["need"] == "TRADE_ACTIVITY"
        ]
        assert sum(1 for t in windows_tasks if t["state"] == "PLANNED") == 0
        assert run.ladder.tracks[launch_id].reason == FOCUS_DROPPED_BACKLOG
    reasons = Counter(t.reason for t in run.ladder.tracks.values())
    assert reasons[FOCUS_DROPPED_BACKLOG] == dropped


async def test_a_full_page_is_never_sampled_and_ends_the_focus(live_sessions, tmp_path):
    # A page of 2 is full as soon as a curve has two successful signatures.
    depth = replace(FIXTURE_PILOT05_DEPTH, signature_page=2)
    run, _, _ = await _run(live_sessions, tmp_path, depth)
    assert run.depth is not None
    windows = await _rows(live_sessions, schema_v4.trade_windows)
    truncated = [w for w in windows if (w["metrics"].get("signatures") or {}).get("page_truncated")]
    assert truncated and run.depth.report.focus[FOCUS_DROPPED_PAGE_TRUNCATED] > 0
    for window_row in truncated:
        assert not window_row["complete"]
        assert window_row["metrics"]["transactions"]["fetched"] == 0
        assert _window_reason(window_row) == "PAGE_TRUNCATED"


async def test_trades_after_the_selection_are_read_within_cadence_and_margin(
    live_sessions, tmp_path
):
    run, _, _ = await _run(live_sessions, tmp_path, FIXTURE_PILOT05_DEPTH)
    trades = await _rows(live_sessions, schema_v4.trade_observations)
    followed = {
        row["launch_id"]: row for row in await _rows(live_sessions, schema_v4.depth_followed)
    }
    fresh = [
        (_aware(t["received_at"]) - _aware(t["occurred_at"])).total_seconds()
        for t in trades
        if t["occurred_at"] is not None
        and _aware(t["occurred_at"]) >= _aware(followed[t["launch_id"]]["selected_at"])
    ]
    assert fresh
    # One cadence, the tick and the reused curve's age; budget waits can add to it,
    # so the bound is on the median, the maximum is reported by the simulation.
    cadence = FIXTURE_PILOT05_DEPTH.window_cadence_seconds
    fresh.sort()
    assert fresh[len(fresh) // 2] <= cadence + 2 * FIXTURE_PILOT05_DEPTH.tick_seconds + 10


# --- 5. export and agents: what a v5 window gives each role --------------------------------


def _window_row(start: float, end: float, complete: bool, reason: str | None = None) -> dict:
    metrics: dict[str, Any] = {"observation": "COMPLETE" if complete else "PARTIAL"}
    if reason:
        metrics["incomplete_reasons"] = [f"GAP_{reason}"]
    return {
        "launch_id": "L",
        "window_start": T + timedelta(seconds=start),
        "window_end": T + timedelta(seconds=end),
        "known_at": T + timedelta(seconds=end),
        "rules_version": "trade-flow-v1",
        "complete": complete,
        "metrics": metrics,
    }


def test_a_backlog_is_exported_as_a_gap_and_contiguous_windows_as_one_chain():
    rows = Rows(discovery_schema=4, runs=[], launches=[])
    rows.trade_windows = [
        _window_row(-60, 40, True),
        _window_row(40, 70, False, "BACKLOG"),
        _window_row(40, 100, True),
        _window_row(100, 160, True),
    ]
    found = trade_observations(rows)["L"]  # type: ignore[index]
    kinds = [(item["kind"], item["status"]) for item in found]
    assert ("TRADE_COVERAGE_GAP", "BACKLOG") in kinds
    covered = [item for item in found if item["kind"] == "TRADE_COVERAGE"]
    # The last window continues the chain started after the gap's row.
    assert covered[-1]["facts"]["start"] == (T + timedelta(seconds=40)).isoformat()


def _cadence_windows(every: float, until: float) -> list[dict[str, Any]]:
    out, start, end = [], -60.0, every
    while end <= until:
        out.append(window(end, start, end))
        start, end = end, end + every
    return out


def test_vector_needs_coverage_from_detection_and_a_recent_horizon():
    flow = market_flow().items
    # v5's cadence: windows every 60 s from before the detection.
    found = vector_offline._sufficiency  # the rule itself, unchanged
    every_minute = view([*flow, *_cadence_windows(60, 180)], 200)
    assert found(every_minute, market.history(every_minute), market.coverage(every_minute)) == []
    # PILOT04's offsets: the coverage horizon is minutes old at most instants.
    sparse = view([*flow, window(100, -60, 100)], 240)
    gaps = found(sparse, market.history(sparse), market.coverage(sparse))
    assert "MARKET_PATH_HORIZON_LAG" in gaps
    # A backlog left unread keeps every count a lower bound, whatever follows.
    backlog = view(
        [*flow, window(60, -60, 60), window(90, 60, 90, "BACKLOG"), window(180, 90, 180)], 200
    )
    assert market.coverage(backlog)["status"] == market.FLOW_PARTIAL
    # Coverage starting after the detection is partial too (a late catch-up).
    late = view([*flow, window(180, 30, 180)], 200)
    assert market.coverage(late)["status"] == market.FLOW_PARTIAL


def test_complete_contiguous_flow_gives_vector_a_verdict_and_anchor_no_quote():
    flow = market_flow().items
    records = _records([*flow, *_cadence_windows(60, 180), window(200, 180, 200)])
    assert records
    for record in records:
        agents = record["agents"]
        assert not any(gap.startswith("MARKET_PATH_") for gap in agents["VECTOR"]["data_gaps"]), (
            agents["VECTOR"]["data_gaps"]
        )
        # ANCHOR stays without a quote: no simulated price becomes executable.
        assert agents["ANCHOR"]["verdict"] == "QUOTE_UNKNOWN"
        assert "NO_EXECUTABLE_QUOTE_SOURCE" in agents["ANCHOR"]["data_gaps"]
        assert agents["ANCHOR"]["detail"]["analytical_assessment"].get("executable") is False
        # Analytical only: SENTINEL decides, nothing is forwarded.
        assert record["execution"] == "NOT_FORWARDED"
        assert record["risk_request"]["trade_intent"] is None
        assert "outcome" in record["sentinel"]


def test_the_confirmation_margin_and_reservations_are_stated_not_tuned():
    assert CONFIRMATION_MARGIN == timedelta(seconds=10)
    assert PILOT05.depth is not None
    document = PILOT05.depth.document()
    assert document["confirmation_margin_seconds"] == 10.0
    budget = PacedBudget(
        cap_credits=2_000, started_at=T, burst_credits=150, pace_credits_per_day=10_400
    )
    # The pace PILOT05 runs at is PILOT04's: at most 980 credits in 6 900 s.
    assert budget.paced(T + timedelta(seconds=6_900)) == 980
    assert Decimal(budget.rate_per_second * 3_600).quantize(Decimal("0.001")) == Decimal("433.333")


# --- 6. the stop label, the kill switch, SENTINEL --------------------------------------------


async def test_a_loop_that_wakes_at_the_window_end_records_the_duration(live_sessions, tmp_path):
    # PILOT02 and PILOT04 recorded STOPPED: the pilot loop returned at the window
    # end before the deadline task set DURATION_REACHED. The bounds are unchanged:
    # only the label of a stop that the window itself caused. (The depth loop
    # does the same; the fixture runs above end DURATION_REACHED with it.)
    clock = SimulatedClock()
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = LoadHeliusFixturePort(scenario, ws, creation_trade=True)
    run = _observer(live_sessions, clock, tmp_path / "run", FIXTURE_PILOT05_DEPTH, http, ws)
    run._window_end, run._wall_end = clock.monotonic(), clock.wall()
    assert run._remaining() == 0
    await run._pilot_loop()
    assert run._reason == "DURATION_REACHED"
    # An earlier reason is never relabelled: the first stop keeps its cause.
    other = _observer(live_sessions, clock, tmp_path / "other", FIXTURE_PILOT05_DEPTH, http, ws)
    other._window_end, other._wall_end = clock.monotonic(), clock.wall()
    other._stop("BUDGET_EXHAUSTED:HELIUS_RUN_CAP")
    await other._pilot_loop()
    assert other._reason == "BUDGET_EXHAUSTED:HELIUS_RUN_CAP"


def test_the_kill_switch_still_halts_every_decision_on_complete_flow():
    flow = market_flow().items
    launch = b.launch(
        "ks",
        observations=[
            b.claim(),
            b.mint(),
            b.finality(),
            b.score(),
            *flow,
            *_cadence_windows(60, 180),
        ],
    )
    config = ReplayConfig(
        evaluations=(timedelta(seconds=180), timedelta(seconds=200)),
        open_after=timedelta(seconds=60),
        kill_switch=True,
    )
    records = run_replay(b.bundle([launch]), config).records
    assert records
    for record in records:
        assert record["disposition"] == "HALTED_KILL_SWITCH"
        assert record["execution"] == "NOT_FORWARDED"
        assert "agents" not in record or record["risk_request"]["trade_intent"] is None


def test_sentinel_reads_the_same_with_complete_or_without_trade_flow():
    flow = market_flow().items
    complete = _records([*flow, *_cadence_windows(60, 180), window(200, 180, 200)])
    nothing = _records([b.curve(16)])
    assert len(complete) == len(nothing)
    for with_flow, without in zip(complete, nothing, strict=True):
        assert with_flow["sentinel"]["outcome"] == without["sentinel"]["outcome"]
        assert with_flow["sentinel"]["reason_codes"] == without["sentinel"]["reason_codes"]
        assert with_flow["execution"] == "NOT_FORWARDED"
