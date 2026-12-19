"""The stream paper pilot's interim state (`src.solana.live.livejournal`).

A simulated run (SYNTHETIC curves, fakes on a virtual clock, nothing sent
anywhere) writes its journal and progress; the cockpit's reading of them must
(1) at the end rebuild exactly the result file's feed, bundle, instants and
offline evaluation, (2) at any earlier instant use only rows that had arrived
by then, and (3) never let a writing problem reach the run.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.offline import streampaper
from src.solana.live import livejournal as lj
from src.solana.live import pilotfeed as pf
from src.solana.live import stream_pilot as sp
from src.solana.live.livejournal import LiveJournal
from src.solana.providerbudget.ledger import ApprovalState
from tests.solana.test_cost_calibration import _ledger, _no_lock  # noqa: F401
from tests.solana.test_provider_budget import Clock, ledger_db  # noqa: F401
from tests.solana.test_stream_pilot import (
    APPROVAL,
    NOW,
    Discovery,
    Helius,
    Market,
    Node,
    _approved,
    _Ctx,
    _environ,
)


async def _simulated(
    ledger_db: Any,  # noqa: F811
    tmp_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    clock = Clock(NOW)
    budget = await _ledger(ledger_db, clock)
    market = Market(NOW)
    plan = sp.build_plan(
        run_id="00000000-0000-4000-8000-000000000101", fixture=True, history=market.history
    )
    await _approved(budget, plan, clock)
    live = tmp_path / "run" / lj.DIR_NAME
    live.parent.mkdir()

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    out = await sp.run_live(
        _Ctx(budget),
        plan,
        approval_id=APPROVAL,
        simulated=True,
        environ=_environ(tmp_path),
        identity_file=None,
        inner=Node(clock, market.answers, market=market),
        ws_ports=(Discovery(clock, NOW, market.claims), Helius(clock, NOW, market.script)),
        exclusivity_check=lambda: True,
        lock_factory=_no_lock,
        clock=clock,
        monotonic=clock.monotonic,
        sleep=sleep,
        run_seconds=600,
        live_dir=live,
    )
    assert out["approval_state_after"] == ApprovalState.CONSUMED
    document = json.loads(
        json.dumps(
            sp.result_document(plan, out["outcome"], out["feed"], approval_id=APPROVAL),
            default=str,
        )
    )
    return plan, document, live


def _time(row: tuple[int, str, dict[str, Any]]) -> str | None:
    _, source, entry = row
    return entry.get("at") if source == "event" else entry.get("received_at")


async def test_the_last_interim_state_is_the_result(ledger_db, tmp_path) -> None:  # noqa: F811
    plan, document, live = await _simulated(ledger_db, tmp_path)
    interim = lj.read(live)
    assert interim.problem is None and interim.progress is not None
    progress = interim.progress
    assert progress["phase"] == "ENDED" and progress["flushes"] > 2
    assert progress["approval_id"] == APPROVAL and progress["plan_digest"] == plan["digest"]
    assert progress["journal_dropped"] == 0
    assert oct((live / lj.JOURNAL).stat().st_mode & 0o777) == "0o600"
    assert oct(live.stat().st_mode & 0o777) == "0o700"
    rebuilt = sp.live_document(plan, progress, interim.rows)
    for key in ("feed_digest", "bundle", "instants", "snapshots", "selection", "follows"):
        assert rebuilt[key] == document[key], key
    assert rebuilt["reserved_credits"] == document["reserved_credits"]
    assert rebuilt["stream_end"] == document["stream_end"]
    # the final evaluation is reproduced unchanged from the interim journal
    assert streampaper.evaluate(rebuilt) == streampaper.evaluate(document)


async def test_an_interim_state_uses_only_rows_that_had_arrived(ledger_db, tmp_path) -> None:  # noqa: F811
    plan, document, live = await _simulated(ledger_db, tmp_path)
    interim = lj.read(live)
    assert interim.progress is not None
    start = pf._at(interim.progress["feed_started_at"])
    final = streampaper.evaluate(document)
    seen_instants = []
    for seconds in (120, 240, 360, 480):
        cut = start + timedelta(seconds=seconds)
        rows, last = [], start
        for row in interim.rows:
            text = _time(row)
            at = last if text is None else pf._at(text)
            if at > cut:
                break
            rows.append(row)
            last = at
        progress = {**interim.progress, "phase": "RUNNING", "at": cut.isoformat()}
        partial = sp.live_document(plan, progress, rows)
        assert partial["stream_end"] == document["stream_end"]  # counters as written
        assert all(pf._at(s["at"]) <= cut for s in partial["snapshots"])
        assert all(pf._at(i["at"]) <= cut for i in partial["instants"])
        assert all(pf._at(e["at"]) <= cut for e in partial["events"])
        study = streampaper.evaluate(partial)
        for name, book in streampaper.books(partial).items():
            for entry in book["ledger"]["entries"]:
                for key in ("decision_at", "fill_at"):
                    if entry.get(key):
                        assert pf._at(entry[key]) <= cut, (name, entry)
        seen_instants.append(sum(1 for i in partial["instants"] if i["eligible"]))
        assert study["trade_release"] == "NOT_GRANTED"
    # the evidence only grows, and the last cut is still short of the end
    assert seen_instants == sorted(seen_instants)
    assert seen_instants[-1] <= sum(1 for i in document["instants"] if i["eligible"])
    assert final["trade_release"] == "NOT_GRANTED"


def test_a_writing_problem_never_reaches_the_run(tmp_path) -> None:
    class Feed:
        events = [{"seq": 1, "kind": "detect", "at": NOW.isoformat()}]
        follows: dict[str, Any] = {}
        started_at = NOW
        run_end = None

    blocked = tmp_path / "file"
    blocked.write_text("x")
    journal = LiveJournal(
        blocked / lj.DIR_NAME,  # a directory under a file: cannot be made
        header={"approval_id": APPROVAL},
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
    )
    journal.start()
    assert journal.problem is not None and not journal.active
    journal.tick(Feed(), {}, force=True)  # nothing raised, nothing written
    ok = LiveJournal(
        tmp_path / lj.DIR_NAME,
        header={"approval_id": APPROVAL},
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
    )
    ok.start()
    ok.tick(Feed(), {"unserialisable": object()}, force=True)
    assert ok.problem == "WRITE:TypeError" and not ok.active
    # a second journal in the same place is refused, never appended to
    again = LiveJournal(
        tmp_path / lj.DIR_NAME,
        header={},
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
    )
    again.start()
    assert again.problem == "START:FileExistsError"


def test_the_interval_bounds_the_writes(tmp_path) -> None:
    class Feed:
        events: list[dict[str, Any]] = []
        follows: dict[str, Any] = {}
        started_at = NOW
        run_end = NOW + timedelta(seconds=600)

    ticks = iter([0.0, 1.0, 4.9, 5.0, 7.0, 10.5])
    journal = LiveJournal(
        tmp_path / lj.DIR_NAME,
        header={"approval_id": APPROVAL, "plan_digest": "d"},
        clock=lambda: NOW,
        monotonic=lambda: next(ticks),
    )
    journal.start()
    for _ in range(6):
        Feed.events.append({"seq": len(Feed.events) + 1, "kind": "detect", "at": NOW.isoformat()})
        journal.tick(Feed(), {"messages": len(Feed.events)})
    assert journal.flushes == 3  # at 0.0, 5.0 and 10.5
    interim = lj.read(tmp_path / lj.DIR_NAME)
    assert interim.problem is None and interim.progress is not None
    assert len(interim.rows) == 6 and interim.progress["state"] == {"messages": 6}
    assert interim.progress["feed_run_seconds"] == 600


@pytest.mark.parametrize(
    ("mutate", "problem"),
    [
        (lambda d: (d / lj.PROGRESS).unlink(), "NO_PROGRESS"),
        (lambda d: (d / lj.PROGRESS).write_text("{"), "PROGRESS_UNREADABLE"),
        (
            lambda d: (d / lj.PROGRESS).write_text(json.dumps({"format": "other"})),
            "PROGRESS_FORMAT_UNKNOWN",
        ),
        (lambda d: (d / lj.JOURNAL).write_text(""), "JOURNAL_SHORTER_THAN_PROGRESS"),
    ],
)
def test_an_unreadable_interim_state_is_named_not_guessed(tmp_path, mutate, problem) -> None:
    class Feed:
        events = [{"seq": 1, "kind": "detect", "at": NOW.isoformat()}]
        follows: dict[str, Any] = {}
        started_at = NOW
        run_end = None

    journal = LiveJournal(
        tmp_path / lj.DIR_NAME,
        header={"approval_id": APPROVAL},
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
    )
    journal.start()
    journal.tick(Feed(), {}, force=True)
    assert lj.read(tmp_path / lj.DIR_NAME).problem is None
    mutate(tmp_path / lj.DIR_NAME)
    found = lj.read(tmp_path / lj.DIR_NAME)
    assert found.problem == problem and found.rows == []


def test_an_interim_state_of_another_plan_is_refused() -> None:
    plan = sp.build_plan(run_id="00000000-0000-4000-8000-000000000101", fixture=True)
    with pytest.raises(sp.PilotRefused, match="LIVE_PLAN_MISMATCH"):
        sp.live_document(plan, {"plan_digest": "other"}, [])


# -- the cockpit's view of a running pilot ------------------------------------------------


def _running_dir(tmp_path: Path, plan: dict[str, Any], live: Path) -> Path:
    from src.solana.live import livereplay as lr

    run = tmp_path / "pilots" / "stream-paper-pilot-07"
    run.mkdir(parents=True)
    (run / "plan.json").write_text(json.dumps(plan))
    now = datetime.now(UTC)
    (run / "identity.json").write_text(
        json.dumps(
            {
                "deadlines": {
                    "started_at": (now - timedelta(seconds=60)).isoformat(),
                    "observation_end_at": (now + timedelta(seconds=600)).isoformat(),
                    "watchdog_kill_at": (now + timedelta(seconds=700)).isoformat(),
                }
            }
        )
    )
    (run / lj.DIR_NAME).mkdir()
    for name in (lj.JOURNAL, lj.PROGRESS):
        (run / lj.DIR_NAME / name).write_bytes((live / name).read_bytes())
    del lr
    return run


def _restamp(run: Path, **changes: Any) -> None:
    path = run / lj.DIR_NAME / lj.PROGRESS
    progress = json.loads(path.read_text())
    progress.update(changes)
    path.write_text(json.dumps(progress))


async def test_the_cockpit_shows_a_running_pilot_from_its_interim_state(
    ledger_db,  # noqa: F811
    tmp_path,
) -> None:
    from src.solana import papertrading as pt

    plan, document, live = await _simulated(ledger_db, tmp_path)
    run = _running_dir(tmp_path, plan, live)
    now = datetime.now(UTC)
    _restamp(run, phase="RUNNING", written_at=now.isoformat())
    view = pt.pilot(run, now=now)
    assert view["status"]["phase"] == "RUNNING"
    assert view["live"]["problem"] is None and view["live"]["stale"] is False
    assert view["live"]["counters"] == "AS_WRITTEN_BY_THE_RUNNER"
    assert view["recompute"]["status"] == "LIVE" and view["study"]["interim"] is True
    assert "REPLAY_NOT_CHECKED" not in view["warnings"]
    final = streampaper.evaluate(document)
    for book in view["books"]:
        recorded = final["hypotheses"][book["rule"]]
        assert book["entries"] == recorded["entries"]
        assert book["pnl_after_all_costs_lamports"] == recorded["pnl_after_all_costs_lamports"]
    resources = view["activity"]["resources"]
    assert resources["reserved_credits"]["used"] == document["reserved_credits"]
    assert resources["messages"]["used"] == document["messages"]
    assert view["activity"]["eligible_instants"] == sum(
        1 for i in document["instants"] if i["eligible"]
    )
    assert view["trade_release"] == "NOT_GRANTED"
    # an old progress is named stale, not shown as current
    _restamp(run, written_at=(now - timedelta(seconds=120)).isoformat())
    stale = pt.pilot(run, now=now)
    assert stale["live"]["stale"] is True and "LIVE_STATE_STALE" in stale["warnings"]
    # a broken journal shows no books at all, and says why
    (run / lj.DIR_NAME / lj.JOURNAL).write_text("")
    broken = pt.pilot(run, now=now)
    assert "LIVE_STATE_NOT_SHOWN:JOURNAL_SHORTER_THAN_PROGRESS" in broken["warnings"]
    assert all(not b.get("positions") for b in broken["books"])


async def test_a_recorded_run_played_back_step_by_step(ledger_db, tmp_path) -> None:  # noqa: F811
    from src.solana import papertrading as pt
    from src.solana.live import livereplay as lr

    plan, document, _ = await _simulated(ledger_db, tmp_path)
    sleeps: list[float] = []
    steps = lr.play(
        document,
        tmp_path / "scratch" / "stream-paper-pilot-08",
        step_seconds=120,
        pace_seconds=2,
        until_seconds=None,
        sleep=sleeps.append,
    )
    assert steps[-1]["phase"] == "ENDED" and all(s["phase"] == "RUNNING" for s in steps[:-1])
    assert sleeps == [2] * (len(steps) - 1)
    assert [s["rows"] for s in steps] == sorted(s["rows"] for s in steps)
    run = tmp_path / "scratch" / "stream-paper-pilot-08"
    view = pt.pilot(run, now=datetime.now(UTC))
    assert view["recompute"]["status"] == "LIVE"
    final = streampaper.evaluate(document)
    for book in view["books"]:
        assert book["entries"] == final["hypotheses"][book["rule"]]["entries"]
    # an earlier step: the counters were not recorded yet, and none are invented
    lr.write_step(document, run, 120, written_at=datetime.now(UTC), interval=2, flushes=1)
    early = pt.pilot(run, now=datetime.now(UTC))
    assert early["live"]["counters"] == "NOT_RECORDED_BEFORE_THE_END"
    assert early["activity"]["resources"]["reserved_credits"]["used"] is None
    assert early["activity"]["resources"]["messages"]["used"] is None
    # never into the pilots' own directory, never over an existing run
    with pytest.raises(lr.ReplayRefused, match="INTO_THE_PILOTS_OWN_ROOT"):
        lr.prepare(document, lr.DEFAULT_PILOT_ROOT / "x", now=datetime.now(UTC), total_seconds=1)
    with pytest.raises(lr.ReplayRefused, match="INTO_NOT_EMPTY"):
        lr.prepare(document, run, now=datetime.now(UTC), total_seconds=1)


# -- the operational dashboard's reading (RH-OPERATIONAL-DASHBOARD-01) ------------------


async def test_the_roles_feed_and_network_come_from_the_run(ledger_db, tmp_path) -> None:  # noqa: F811
    from src.solana import operations
    from src.solana import papertrading as pt

    plan, document, live = await _simulated(ledger_db, tmp_path)
    run = _running_dir(tmp_path, plan, live)
    now = datetime.now(UTC)
    _restamp(run, phase="RUNNING", written_at=now.isoformat())
    view = pt.pilot(run, now=now)
    study = streampaper.evaluate(document)
    agents = view["agents"]
    assert [r["name"] for r in agents["roles"]] == list(operations.ROLES)
    assert agents["state"] == "INTERIM" and "not ten processes" in agents["note"]
    instants = study["roles"]["evaluated_instants"]
    assert instants > 0 and agents["instants"] == instants
    by_name = {r["name"]: r for r in agents["roles"]}
    for name in ("ORBIT", "ATLAS", "VECTOR", "PULSE", "FUSE"):
        top = by_name[name]["verdicts"][0]
        assert study["roles"]["operational_verdicts"][name][top[0]] == top[1]
        assert by_name[name]["decisions"] == instants
    refusals = study["paper"]["entry_refusals"]
    assert by_name["PULSE"]["blocked_entries"] == refusals.get(
        "PULSE_TRIGGERED_ON_EARLIER_VECTOR_SETUP", 0
    )
    # the feed: recorded events only, newest first
    events = view["timeline"]["events"]
    times = [pf._at(e["at"]) for e in events]
    assert times == sorted(times, reverse=True)
    detected = sum(1 for e in document["events"] if e["kind"] == "detect")
    assert view["timeline"]["counts"]["TOKEN_DISCOVERED"] == detected
    assert view["timeline"]["counts"].get("AGENT_VERDICT") == len(study["paper"]["decisions"])
    assert {e["actor"] for e in events} <= {*operations.ROLES, "RUNNER", "PAPER"}
    # the network flows only while the run's interim state is fresh
    assert view["network"]["active"] is True
    assert all(edge["instants"] == instants for edge in view["network"]["edges"])
    _restamp(run, written_at=(now - timedelta(seconds=300)).isoformat())
    assert pt.pilot(run, now=now)["network"]["active"] is False
    # nor once the runner wrote the stream's end (result and evaluation follow)
    _restamp(run, phase="ENDED", written_at=now.isoformat())
    ended = pt.pilot(run, now=now)
    assert ended["status"]["phase"] == "RUNNING" and ended["live"]["stale"] is False
    assert ended["network"]["active"] is False


def test_nothing_recorded_shows_no_roles_and_no_events() -> None:
    from src.solana import operations

    empty = operations.agents(None, [], interim=False)
    assert empty["state"] == "NOT_EVALUATED"
    assert {r["state"] for r in empty["roles"]} == {"NO_DATA"} and len(empty["roles"]) == 10
    feed = operations.timeline(None, None, [])
    assert feed["events"] == [] and feed["total"] == 0 and feed["last_at"] is None
    assert all(e["instants"] == 0 for e in operations.network(empty)["edges"])
