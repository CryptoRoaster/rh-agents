"""The event-driven paper operation (RH-EVENT-DRIVEN-PAPER-TRADING-01). Offline only.

Ledgers, clock and the fake window runner come from the slot series' tests;
the free discovery is a fake connection or a fake process; curves are the
evaluation tests' SYNTHETIC curves. Nothing is contacted.
"""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from src.offline import streampaper
from src.solana import seriesview
from src.solana.live import eventwatch as ew
from src.solana.live import paperevent as pe
from src.solana.live import paperseries as ps
from src.solana.live import pilotfeed as pf
from src.solana.live import stream_pilot as sp
from src.solana.live.ws import WsClosed
from src.solana.providerbudget.ledger import ApprovalState
from tests.solana.pilot_support import Curve, PostDrive, at
from tests.solana.test_paper_series import SHA, Clock, FakeRunner
from tests.solana.test_stream_paper_eval import RUN_ID, _rising

EVENT = "RH_SOLANA_STREAM_PAPER_SERIES_02"
OLD = "RH_SOLANA_STREAM_PAPER_SERIES_01"


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ps, "HEARTBEAT_SECONDS", 1_800.0)
    monkeypatch.setattr(ps, "RECHECK_SECONDS", 3_600.0)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    return root


def _dir(root: Path) -> Path:
    return ps._private_dir(ps.series_dir(root, EVENT))


async def _operation(budget: Any, clock: Clock, *, days: int = 7, ceiling: int = 6_741) -> None:
    await budget.issue(
        ps.series_spec(
            EVENT,
            code_sha=SHA,
            starts_at=clock(),
            days=days,
            issued_by="paper-series",
            credit_ceiling=ceiling,
            supersedes=OLD,
        )
    )


def _candidate(clock: Clock, name: str, real_sol: float, *, age: float = 30.0) -> dict[str, Any]:
    curve = Curve(name)
    launch = curve.launch(curve.trade(at(-1), trader="creator"), clock() - timedelta(seconds=age))
    row = {key: getattr(launch, key) for key in sorted(sp.HISTORY_KEYS)}
    row["detected_at"] = (clock() - timedelta(seconds=age)).isoformat()
    row["v_sol_at_detection"] = str(30 + real_sol)
    row["provider_real_sol_lamports"] = ew.provider_real_sol(row["v_sol_at_detection"])
    row["basis"] = "PROVIDER_STATED"
    return row


def _discover(root: Path, clock: Clock, *rows: dict[str, Any]) -> None:
    for row in rows:
        ew._append(ew.candidates_file(_dir(root), clock().date()), row)


class FakeWatcher:
    """The free discovery's process, as the controller sees it."""

    def __init__(self, log: list[str]) -> None:
        self.log, self.running = log, False

    async def start(self) -> None:
        if not self.running:
            self.log.append("watch:start")
        self.running = True

    async def stop(self) -> None:
        if self.running:
            self.log.append("watch:stop")
        self.running = False


def _controller(
    budget: Any, clock: Clock, root: Path, runner: Any, *, steps: int = 400, **changes: Any
) -> pe.EventController:
    calls = {"n": 0}

    async def sleep(seconds: float) -> None:
        clock.move(seconds)
        calls["n"] += 1
        if calls["n"] >= steps:
            (ps._private_dir(_dir(root) / "state") / sp.STOP_FILE).touch()

    async def reading() -> ps.ClockReading:
        return ps.ClockReading(offset_seconds=0.01, source="test", read_at=clock())

    values: dict[str, Any] = {
        "budget": budget,
        "series_id": EVENT,
        "root": root,
        "code_sha": SHA,
        "executor": runner,
        "clock_reader": reading,
        "now": clock,
        "sleep": sleep,
        "watcher": FakeWatcher([]),
    }
    values.update(changes)
    return pe.EventController(**values)


def _journal(root: Path) -> list[dict[str, Any]]:
    return ps.read_journal(_dir(root) / ps.JOURNAL_FILE)


def _status(root: Path) -> dict[str, Any]:
    return dict(json.loads((_dir(root) / ps.STATUS_FILE).read_text()))


# -- the operation's ledger record --------------------------------------------------


async def test_the_operation_is_bound_time_and_credit_limited(ledger: Any) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _operation(budget, clock, days=7, ceiling=6_420)
    info = await ps.series_record(budget, EVENT)
    assert info is not None and info["credit_limit"] == 0 and info["state"] == ApprovalState.ISSUED
    terms = info["provenance"]
    assert terms["mode"] == "EVENT" and terms["credit_ceiling"] == 6_420
    assert terms["supersedes"] == OLD and terms["trade_release"] == "NOT_GRANTED"
    assert "slots_utc" not in terms and terms["trigger"] == json.loads(
        json.dumps(pe.trigger_document())
    )
    assert terms["limits"] == json.loads(json.dumps(sp.limits_document()))
    ps.check_series(info, code_sha=SHA, now=clock())
    assert ps.EVENT_DAY_CREDIT_EQUIVALENT == ps.MAX_WINDOWS_PER_DAY * sp.MAX_RESERVED_CREDITS
    # the ceiling: at most every segment of every day at its 321 credits
    assert terms["max_windows_per_day"] == ps.EVENT_DEFAULT_SEGMENTS_PER_DAY == 8
    with pytest.raises(ps.SeriesRefused, match="SERIES_CREDIT_CEILING_OUT_OF_RANGE"):
        ps.event_terms(SHA, days=7, credit_ceiling=7 * 8 * 321 + 1, supersedes=OLD)
    with pytest.raises(ps.SeriesRefused, match="SERIES_SUPERSEDES_INVALID"):
        ps.event_terms(SHA, days=7, credit_ceiling=100, supersedes="RH_SOLANA_X")
    with pytest.raises(ps.SeriesRefused, match="SERIES_SUPERSEDES_INVALID"):
        ps.series_spec(
            EVENT,
            code_sha=SHA,
            starts_at=clock(),
            days=1,
            issued_by="paper-series",
            credit_ceiling=100,
            supersedes=EVENT,
        )
    assert pe.ceiling_for(7, 321) == 7 * 963 - 321 and pe.ceiling_for(1, 5_000) == 0
    assert sp.RULE_NAMES == set(streampaper.HYPOTHESES)


# -- the free discovery -----------------------------------------------------------------


class FakeConnection:
    def __init__(self, frames: list[str], *, then_close: bool = True) -> None:
        self.frames, self.sent, self.closed, self.then_close = list(frames), [], False, then_close

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if self.frames:
            return self.frames.pop(0)
        if self.then_close:
            raise WsClosed("closed")
        await asyncio.sleep(3600)
        return ""

    async def close(self) -> None:
        self.closed = True


class FakePort:
    def __init__(self, sessions: list[FakeConnection]) -> None:
        self.sessions, self.urls = sessions, []

    async def connect(self, url: str, *, timeout_seconds: float) -> FakeConnection:
        self.urls.append(url)
        if not self.sessions:
            raise OSError("refused")
        return self.sessions.pop(0)


def _frame(label: str, v_sol: float) -> str:
    from src.solana.live import pumpportal_fixture as ppf

    launch = ppf.Launch(label, 1.0)
    return json.dumps({**ppf.new_token_message(launch), "vSolInBondingCurve": v_sol})


async def test_the_watcher_subscribes_only_new_tokens_and_counts_every_frame(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    directory = _dir(root)
    (directory / "state").mkdir()
    clock = Clock()
    port = FakePort([FakeConnection([_frame("W1", 31.5), "not json"])])
    watcher = ew.Watcher(directory, port, now=clock)

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        watcher.stop.set()

    ended, _ = await asyncio.gather(watcher.run(), stop_soon())
    assert ended == "STOPPED"
    assert port.urls == ["wss://pumpportal.fun/api/data"]
    usage = ew.load_usage(directory, clock().date())
    assert usage.messages == 2 and usage.claims == 1 and usage.connections == 1
    rows = ew.fresh_candidates(
        directory, now=clock(), max_age_seconds=600, min_real_lamports=1_000_000_000
    )
    assert len(rows) == 1 and rows[0]["provider_real_sol_lamports"] == 1_500_000_000
    assert rows[0]["basis"] == "PROVIDER_STATED"
    status = ew.read_status(directory)
    assert status is not None and status["credits"] == 0
    assert status["methods"] == ["subscribeNewToken"]


async def test_the_watcher_pauses_at_its_free_limits_and_honours_the_kill_switch(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    directory = _dir(root)
    (directory / "state").mkdir()
    clock = Clock()
    ew._write(
        ew.usage_file(directory, clock().date()),
        {**vars(ew.Usage(day=clock().date().isoformat())), "reconnects": ew.DAY_RECONNECTS},
    )
    port = FakePort([FakeConnection([])])
    watcher = ew.Watcher(directory, port, now=clock)

    async def kill() -> None:
        await asyncio.sleep(0.05)
        (directory / "state" / sp.STOP_FILE).touch()
        watcher.stop.set()

    ended, _ = await asyncio.gather(watcher.run(), kill())
    assert port.urls == []  # a reached limit opens no connection
    assert ended in ("STOPPED", "KILL_SWITCH")
    assert ew.Usage(day="d", messages=ew.DAY_MESSAGES).exhausted() == "DAY_MESSAGES"
    assert ew.Usage(day="d", bytes=ew.DAY_BYTES).exhausted() == "DAY_BYTES"


def test_candidates_are_fresh_liquid_first_and_each_mint_once(tmp_path: Path) -> None:
    root = _root(tmp_path)
    clock = Clock()
    rich = _candidate(clock, "c-rich", 3.0)
    poor = _candidate(clock, "c-poor", 0.2)
    old = _candidate(clock, "c-old", 5.0, age=700)
    mid = _candidate(clock, "c-mid", 1.2)
    _discover(root, clock, rich, poor, old, mid, rich)
    found = ew.fresh_candidates(
        _dir(root),
        now=clock(),
        max_age_seconds=pe.CANDIDATE_MAX_AGE_SECONDS,
        min_real_lamports=pe.CANDIDATE_MIN_REAL_LAMPORTS,
    )
    assert [r["mint"] for r in found] == [rich["mint"], mid["mint"]]
    assert ew.provider_real_sol("29") is None and ew.provider_real_sol("x") is None


# -- the runner's plan and feed ----------------------------------------------------------


def _carry_item(curve: Curve, **changes: Any) -> dict[str, Any]:
    launch = curve.launch(curve.trade(at(-1), trader="creator"), at(0))
    position = {
        "rule": "AGENTS",
        "origin_run_id": "00000000-0000-4000-8000-000000000999",
        "origin_follow": 2,
        "decision_at": at(-30).isoformat(),
        "fill_at": at(-25).isoformat(),
        "lamports_in": 100_000_000,
        "tokens_minimum": 1_000_000_000_000,
        "tokens_expected": 1_010_000_000_000,
        "entry_mid": "0.0001",
        "invalidation": None,
        **changes,
    }
    return {
        "launch": {key: getattr(launch, key) for key in sp.HISTORY_KEYS},
        "positions": [position],
    }


def test_a_segment_plan_names_its_carry_and_candidates_come_first() -> None:
    item = _carry_item(Curve("p-carry"))
    plan = sp.build_plan(fixture=True, carry=[item])
    assert sp.verify_plan(plan, expect_fixture=True)
    assert "carry" not in sp.build_plan(fixture=True)
    with pytest.raises(sp.PilotRefused, match="PLAN_CARRY"):
        sp.check_carry([_carry_item(Curve("p-bad"), rule="INVENTED")])
    with pytest.raises(sp.PilotRefused, match="PLAN_CARRY"):
        sp.check_carry([item] * 2)
    clock = Clock()
    a, b = _candidate(clock, "p-a", 2.0), _candidate(clock, "p-b", 1.0)
    merged = sp.merge_candidates([a, b], [{k: a[k] for k in sp.HISTORY_KEYS}])
    assert [m["mint"] for m in merged] == [a["mint"], b["mint"]]
    assert set(merged[0]) == set(sp.HISTORY_KEYS)
    feed = pf.PilotFeed(
        started_at=at(0), carry=pf.carried_launches(plan), history=[pf.Launch(**merged[0])]
    )
    # the open position's curve is chosen at once, never judged for an entry
    assert [launch.mint for launch in feed.due_follows()] == [item["launch"]["mint"]]
    assert feed.pool[item["launch"]["mint"]].origin == "CARRY"


# -- no fictive exit at a segment's end, and the position goes on -------------------------


def _segment_document(
    drive: PostDrive, *, end: float, carry: list[dict[str, Any]] | None
) -> dict[str, Any]:
    drive.feed.release(drive.curve.mint, "STREAM_END", at(end))
    drive.feed.finish(at(end + 1), "RUN_TIME")
    plan = sp.build_plan(run_id=RUN_ID, fixture=True, carry=carry)
    document = sp.result_document(plan, sp.PilotOutcome(), drive.feed, approval_id="FIXTURE_EVAL")
    return json.loads(json.dumps(document, default=str))


@pytest.fixture(scope="module")
def entry_end() -> float:
    """The first entry's fill on the rising curve, in seconds after the start."""
    drive = PostDrive(Curve("seg-probe"))
    _rising(drive)
    drive.feed.finish(drive.feed.now + timedelta(seconds=1), "TEST_END")
    plan = sp.build_plan(run_id=RUN_ID, fixture=True)
    document = json.loads(
        json.dumps(
            sp.result_document(plan, sp.PilotOutcome(), drive.feed, approval_id="X"), default=str
        )
    )
    (position,) = streampaper.evaluate(document)["paper"]["positions"]
    from datetime import datetime

    return (datetime.fromisoformat(position["fill_at"]) - at(0)).total_seconds()


def _cut(name: str, end: float, *, carry: list[dict[str, Any]] | None) -> dict[str, Any]:
    drive = PostDrive(Curve(name))
    count = int((end - 2.0) / 5) + 2
    _rising(drive, count, end=end)
    return _segment_document(drive, end=end + 1, carry=carry)


def test_a_position_open_at_a_segment_end_is_carried_not_closed(entry_end: float) -> None:
    end = entry_end + 6
    segment = streampaper.evaluate(_cut("seg-a", end, carry=[]))["paper"]
    (position,) = segment["positions"]
    assert position["exit"]["reason"] == "OPEN_AT_SEGMENT_END"
    assert position["exit"]["carried"] and not position["exit"]["evidenced"]
    assert segment["exits_evidenced"] == 0 and segment["pnl_after_all_costs_lamports"] == 0
    assert position["mint"] and position["origin"]["run_id"] == RUN_ID
    # the same cut in a single pilot (no carry) closed at the follow's end
    single = streampaper.evaluate(_cut("seg-a", end, carry=None))["paper"]
    (closed,) = single["positions"]
    assert closed["exit"]["reason"] in ("FOLLOW_END", "UNEVIDENCED_NO_PROVEN_EXIT_STATE")


def test_the_next_segment_closes_a_carried_position_on_a_proven_state() -> None:
    drive = PostDrive(Curve("seg-next"))
    _rising(drive)
    mint = drive.curve.mint
    launch = {key: getattr(drive.launch, key) for key in sp.HISTORY_KEYS}
    held = _carry_item(Curve("seg-next"))["positions"][0]
    held = {**held, "entry_mid": "0.00000001"}  # far below: the first proven state takes profit
    end = (drive.feed.now - at(0)).total_seconds() + 1
    document = _segment_document(drive, end=end, carry=[{"launch": launch, "positions": [held]}])
    paper = streampaper.evaluate(document)["paper"]
    carried = [p for p in paper["positions"] if p["origin"]["run_id"] == held["origin_run_id"]]
    assert len(carried) == 1 and carried[0]["mint"] == mint
    assert carried[0]["exit"]["evidenced"] and carried[0]["exit"]["reason"] in (
        "TAKE_PROFIT",
        "MAX_HOLD",
    )
    assert carried[0]["fill_at"] == held["fill_at"]
    # no second entry on the curve while the carried position was held there
    assert paper["entries"] == 0


# -- cross-window: each position once -----------------------------------------------------


def _view(pilot: str, run_id: str, positions: list[dict[str, Any]]) -> dict[str, Any]:
    closed = [p for p in positions if p["status"] == "CLOSED"]
    return {
        "id": pilot,
        "run_id": run_id,
        "status": {"phase": "COMPLETED"},
        "study": {},
        "books": [
            {
                "rule": "AGENTS",
                "available": True,
                "positions": positions,
                "pnl_after_all_costs_lamports": sum(
                    p["result"]["pnl_after_all_costs_lamports"] for p in closed
                ),
            }
        ],
        "activity": {},
    }


def _pos(status: str, net: int | None = None) -> dict[str, Any]:
    return {
        "rule": "AGENTS",
        "mint": "m-carried",
        "status": status,
        "entry": {"fill_at": "2026-12-21T05:20:00+00:00"},
        "exit": None if net is None else {"fill_at": "2026-12-21T06:00:00+00:00"},
        "result": None if net is None else {"pnl_after_all_costs_lamports": net},
        "costs": None if net is None else {"total_lamports": 1},
    }


def test_a_carried_position_counts_once_where_it_shows_last() -> None:
    first = _view("stream-paper-pilot-05", "run-1", [_pos("UNRESOLVED")])
    second = _view("stream-paper-pilot-06", "run-2", [_pos("CLOSED", 7_000_000)])
    (agents, _, _) = seriesview.aggregate([first, second])["books"]
    assert agents["entries"] == 1 and agents["closed_trades"] == 1
    assert agents["unresolved_positions"] == 0
    assert agents["pnl_after_all_costs_lamports"] == 7_000_000
    still = seriesview.aggregate([first])["books"][0]
    assert still["unresolved_positions"] == 1 and still["closed_trades"] == 0


# -- the controller ----------------------------------------------------------------------


class ObservedRunner(FakeRunner):
    """The fake window runner, and proof that no free connection was open meanwhile."""

    def __init__(self, budget: Any, clock: Clock, watcher: FakeWatcher) -> None:
        super().__init__(budget, clock)
        self.watcher = watcher

    async def __call__(self, request: ps.WindowRequest, heartbeat: Any) -> ps.WindowOutcome:
        assert not self.watcher.running, "free discovery and a segment at once"
        self.watcher.log.append(f"segment:{request.window_id}")
        return await super().__call__(request, heartbeat)


async def test_no_candidate_no_segment_and_discovery_goes_on(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _operation(budget, clock)
    root = _root(tmp_path)
    log: list[str] = []
    watcher = FakeWatcher(log)
    runner = ObservedRunner(budget, clock, watcher)
    code = await _controller(budget, clock, root, runner, steps=30, watcher=watcher).run()
    assert code == ps.STOPPED_EXIT and runner.requests == []
    assert log == ["watch:start", "watch:stop"]
    assert _status(root)["state"] == "STOPPED" and _status(root)["reason"] == "KILL_SWITCH"
    assert _status(root)["next_window_at"] is None


async def test_a_candidate_triggers_a_segment_and_the_discovery_yields_first(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _operation(budget, clock)
    root = _root(tmp_path)
    log: list[str] = []
    watcher = FakeWatcher(log)
    runner = ObservedRunner(budget, clock, watcher)
    best = _candidate(clock, "t-best", 2.5)
    _discover(root, clock, _candidate(clock, "t-small", 1.1), best)
    code = await _controller(budget, clock, root, runner, steps=3, watcher=watcher).run()
    assert code == ps.STOPPED_EXIT
    (request,) = runner.requests
    assert request.window_id == f"{EVENT}_W001" and request.slot == "EVENT:CANDIDATES"
    assert log[:3] == ["watch:start", "watch:stop", f"segment:{EVENT}_W001"]
    assert request.candidates is not None and request.carry is not None
    planned = json.loads(request.candidates.read_text())
    assert planned[0]["mint"] == best["mint"] and set(planned[0]) == set(sp.HISTORY_KEYS)
    assert json.loads(request.carry.read_text()) == []
    started = next(r for r in _journal(root) if r["event"] == "WINDOW_STARTED")
    assert started["trigger"]["reason"] == "CANDIDATES" and started["trigger"]["count"] == 2


async def test_budget_is_spread_held_back_for_positions_and_resumes_next_day(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock(Clock().now.replace(hour=12, minute=0))
    budget = await ledger(clock, monitoring=1_000)
    await _operation(budget, clock)
    root = _root(tmp_path)
    runner = FakeRunner(budget, clock)

    def discover_now() -> None:
        _discover(root, clock, _candidate(clock, f"d-{clock().isoformat()}", 2.0, age=1))

    async def sleep(seconds: float) -> None:
        clock.move(seconds)
        discover_now()
        if clock() > Clock().now.replace(hour=12) + timedelta(days=1, hours=2):
            (_dir(root) / "state" / sp.STOP_FILE).touch()

    discover_now()
    controller = _controller(budget, clock, root, runner, sleep=sleep)
    assert await controller.run() == ps.STOPPED_EXIT
    started = [r for r in _journal(root) if r["event"] == "WINDOW_STARTED"]
    first_day = [r for r in started if r["at"][:10] == clock().date().isoformat()]
    previous_day = [r for r in started if r not in first_day]
    # 1000 a day: two segments of 321 fit with one held back for open positions
    assert len(previous_day) == 2
    gap = (
        ps.datetime.fromisoformat(previous_day[1]["at"])
        - ps.datetime.fromisoformat(previous_day[0]["at"])
    ).total_seconds()
    assert gap >= 3 * 3_600  # spread over the rest of the day, not back to back
    assert len(first_day) >= 1  # the next UTC day resumed by itself
    midnight = (pe._next_midnight(clock()) - clock()).total_seconds()
    assert pe.pacing_gap(321, 321, clock()) == midnight


async def test_an_open_position_is_watched_first_and_waits_for_budget(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=500)
    await _operation(budget, clock)
    root = _root(tmp_path)
    directory = _dir(root)
    item = _carry_item(Curve("o-open"))
    ps.write_status(directory / pe.CARRY_FILE, {"carry": [item], "at": clock().isoformat()})
    runner = FakeRunner(budget, clock)
    code = await _controller(budget, clock, root, runner, steps=3).run()
    assert code == ps.STOPPED_EXIT
    (request,) = runner.requests
    assert request.slot == "EVENT:OPEN_POSITIONS"  # no trigger, no reserve needed
    assert json.loads(request.carry.read_text()) == [item]
    # the fake segment left no evaluation: nothing is guessed, the carry is empty
    assert json.loads((directory / pe.CARRY_FILE).read_text())["carry"] == []


async def test_short_budget_waits_without_a_segment(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock, monitoring=500)  # below one segment plus the reserve
    await _operation(budget, clock)
    root = _root(tmp_path)
    _discover(root, clock, _candidate(clock, "s-1", 3.0, age=1))
    runner = FakeRunner(budget, clock)
    code = await _controller(budget, clock, root, runner, steps=1).run()
    assert code == ps.STOPPED_EXIT and runner.requests == []
    waits = [r for r in _journal(root) if r["event"] == "WINDOW_STARTED"]
    assert waits == []


async def test_revocation_and_the_ceiling_stop_the_operation(ledger: Any, tmp_path: Path) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _operation(budget, clock, ceiling=500)
    root = _root(tmp_path)
    _discover(root, clock, _candidate(clock, "r-1", 3.0, age=1))
    runner = FakeRunner(budget, clock)
    # one segment (321) fits under 500, a second would not
    code = await _controller(budget, clock, root, runner).run()
    assert code == ps.STOPPED_EXIT and len(runner.requests) == 1
    assert _status(root)["reason"] == "CREDIT_CEILING_REACHED"
    assert _status(root)["credits"] == {"spent_reserved": 321, "ceiling": 500}
    (tmp_path / "x").mkdir()
    other = _root(tmp_path / "x")
    await budget.finish(EVENT, actor="kai", state=ApprovalState.REVOKED)
    code = await _controller(budget, clock, other, FakeRunner(budget, clock)).run()
    assert code == ps.STOPPED_EXIT and _status(other)["reason"] == "SERIES_REVOKED"


async def test_a_lost_clock_answer_is_asked_again_and_discovery_keeps_running(
    ledger: Any, tmp_path: Path
) -> None:
    clock = Clock()
    budget = await ledger(clock)
    await _operation(budget, clock)
    root = _root(tmp_path)
    _discover(root, clock, _candidate(clock, "k-1", 3.0, age=1))
    log: list[str] = []
    watcher = FakeWatcher(log)
    answers = iter([False, False, False, False, True])

    async def flaky() -> ps.ClockReading:
        if not next(answers, True):
            raise ps.ClockUnavailable("NO_VALID_ANSWER")
        assert watcher.running, "discovery was stopped for the time query"
        return ps.ClockReading(offset_seconds=0.01, source="test", read_at=clock())

    runner = ObservedRunner(budget, clock, watcher)
    controller = _controller(
        budget, clock, root, runner, steps=12, watcher=watcher, clock_reader=flaky
    )
    assert await controller.run() == ps.STOPPED_EXIT
    skipped = [r for r in _journal(root) if r["event"] == "SEGMENT_SKIPPED"]
    assert len(skipped) == 1 and skipped[0]["attempts"] == pe.CLOCK_ATTEMPTS
    assert skipped[0]["reason"] == "CLOCK_SOURCE_UNAVAILABLE:NO_VALID_ANSWER"
    (request,) = runner.requests  # the second check found the clock and ran the segment
    assert request.slot == "EVENT:CANDIDATES"


async def test_another_series_controller_blocks_the_start(tmp_path: Path) -> None:
    root = _root(tmp_path)
    old = ps._private_dir(ps.series_dir(root, OLD))
    with ps.single_controller(old):
        assert ps.other_controllers(root, EVENT) == [OLD]
    assert ps.other_controllers(root, EVENT) == []


# -- the dashboard's states -----------------------------------------------------------------


def test_the_view_names_scanning_following_discovery_and_a_silent_controller(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    clock = Clock()
    directory = _dir(root)
    for state, expected in (
        ("DISCOVERY", "DISCOVERY"),
        ("SEGMENT_RUNNING", "SCANNING"),
        ("PAPER_POSITION_OPEN", "PAPER_POSITION_OPEN"),
        ("WAITING_FOR_BUDGET", "WAITING_FOR_BUDGET"),
    ):
        ps.write_status(
            directory / ps.STATUS_FILE,
            {
                "state": state,
                "reason": "R",
                "updated_at": clock().isoformat(),
                "heartbeat_seconds": 30,
                "operation": "EVENT",
                "open_positions": {"positions": 0, "by_rule": {}, "curves": []},
                "credits": {"spent_reserved": 0, "ceiling": 6_741},
                "next_window_at": None,
            },
        )
        view = seriesview.series(root, now=clock())
        assert view["state"] == expected and view["operation"] == "EVENT"
        assert view["next_window_at"] is None and view["credits"]["ceiling"] == 6_741
    late = seriesview.series(root, now=clock() + timedelta(minutes=10))
    assert late["state"] == "ERROR" and late["reason"] == "CONTROLLER_NOT_REPORTING"


def test_a_segment_refuses_to_run_beside_the_free_discovery() -> None:
    from src.solana.wallets.live import CONSUMER_PATTERNS, process_consumers

    listing = "\n".join(
        [
            "100 1 /usr/bin/python -m src.solana.live.paperseries start --series-id " + EVENT,
            "200 100 /usr/bin/python -m src.solana.live.eventwatch run --dir /x",
            "300 100 /usr/bin/python -m src.solana.live.stream_pilot run --plan p",
        ]
    )
    assert "EVENT_DISCOVERY" in CONSUMER_PATTERNS
    assert process_consumers(300, listing) == [{"pid": 200, "kind": "EVENT_DISCOVERY"}]
    # the controller itself is no provider consumer
    assert process_consumers(300, listing.replace("eventwatch run", "eventwatch x")) == []
