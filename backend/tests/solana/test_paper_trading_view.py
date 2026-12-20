"""The cockpit's paper trading view (`src.solana.papertrading`) on SYNTHETIC pilots.

Each test builds run directories as the pilot's launch script leaves them
(plan, issue, run brief, result, study, replay check, watchdog journal) from
the made-up curves of `test_stream_paper_eval`; nothing here is a market
observation. The view reads, it never writes, starts or asks a provider.
"""

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.offline import streampaper
from src.solana import papertrading as pt
from src.solana.api import create_app
from src.solana.live import stream_pilot as sp
from tests.solana.pilot_support import Curve
from tests.solana.test_stream_paper_eval import Drive, _document, _rising

NOW = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def rising() -> dict[str, Any]:
    drive = Drive(Curve("view-rising"))
    _rising(drive)
    document = _document(drive)
    # the run's own frame of time, as the live run records it beside the feed
    document["started_at"] = document["feed_started_at"]
    document["ended_at"] = "2026-12-18T10:30:00+00:00"
    document["stream_end"] = "RUN_TIME_REACHED"
    return document


def _json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, default=str), encoding="utf-8")


def _deadlines(start: datetime) -> dict[str, str]:
    return {
        "started_at": start.isoformat(),
        "observation_end_at": (start + timedelta(minutes=30)).isoformat(),
        "provider_deadline_at": (start + timedelta(minutes=30)).isoformat(),
        "drain_deadline_at": (start + timedelta(minutes=30, seconds=30)).isoformat(),
        "watchdog_term_at": (start + timedelta(minutes=32)).isoformat(),
        "watchdog_kill_at": (start + timedelta(minutes=33)).isoformat(),
    }


def completed(
    base: Path, number: int, document: dict[str, Any], *, study: dict[str, Any] | None = None
) -> Path:
    """A pilot that ran and was evaluated, as launch.zsh and the evaluation leave it."""
    directory = base / f"stream-paper-pilot-{number:02d}"
    approval = f"RH_SOLANA_STREAM_PAPER_PILOT_{number:02d}"
    _json(directory / "plan.json", document["plan"])
    _json(directory / "plan.out", {"run_id": document["plan"]["run_id"]})
    _json(directory / "issue.json", {"issued": approval, "binding": {"code_sha": "f" * 40}})
    _json(directory / "result.json", document)
    _json(directory / "run.out", {**sp._brief(document), "approval_state_after": "CONSUMED"})
    (directory / "exit-code").write_text("0\n")
    start = datetime.fromisoformat(document["started_at"])
    (directory / "watchdog.out").write_text(
        json.dumps({"event": "watching", "deadlines": _deadlines(start)})
        + "\n"
        + json.dumps({"event": "observer_gone", "at": document["ended_at"]})
        + "\n"
    )
    _json(directory / "replay.json", {"equivalent": True})
    evaluated = (
        study
        if study is not None
        else json.loads(json.dumps(streampaper.evaluate(document), default=str))
    )
    name = "stream-paper-000000000001.json"
    _json(directory / "eval" / "studies" / name, evaluated)
    _json(directory / "eval.out", {"written": f"/elsewhere/eval/studies/{name}"})
    return directory


def _book(view: dict[str, Any], rule: str) -> dict[str, Any]:
    return next(b for b in view["books"] if b["rule"] == rule)


def test_a_completed_pilot_shows_three_separate_books(tmp_path, rising) -> None:
    directory = completed(tmp_path, 3, rising)
    view = pt.pilot(directory, now=NOW)
    study = streampaper.evaluate(rising)
    assert view["status"]["phase"] == "COMPLETED"
    assert view["recompute"]["status"] == "MATCH"
    assert view["trade_release"] == "NOT_GRANTED"
    assert [b["rule"] for b in view["books"]] == list(pt.RULES)
    for book in view["books"]:
        recorded = study["hypotheses"][book["rule"]]
        assert book["available"] is True
        assert book["entries"] == recorded["entries"]
        assert book["pnl_after_all_costs_lamports"] == recorded["pnl_after_all_costs_lamports"]
        assert book["costs_lamports"] == recorded["costs_lamports"]
        assert book["capital_lamports"] == 1_000_000_000
        # a book holds its own rule's positions only
        assert all(p["rule"] == book["rule"] for p in book["positions"])
        assert book["sample"]["sufficient"] is False


def test_pnl_and_costs_add_up_per_position(tmp_path, rising) -> None:
    view = pt.pilot(completed(tmp_path, 3, rising), now=NOW)
    agents = _book(view, "AGENTS")
    (position,) = agents["positions"]
    assert position["status"] == "CLOSED"
    result, costs = position["result"], position["costs"]
    assert result["pnl_after_all_costs_lamports"] == (
        result["pnl_before_costs_lamports"] - costs["total_lamports"]
    )
    assert costs["total_lamports"] == (
        costs["curve_fees_and_impact_lamports"] + costs["haircut_network_and_rent_lamports"]
    )
    assert costs["haircut_network_and_rent_lamports"] == (
        costs["haircut_lamports"] + costs["network_fees_lamports"] + costs["rent_lamports"]
    )
    terms = rising["plan"]["paper"]
    assert costs["network_fees_lamports"] == 2 * terms["network_fee_lamports_per_side"]
    assert costs["rent_lamports"] == terms["token_account_rent_lamports"]
    assert position["mint"] == rising["follows"][0]["launch"]["mint"]
    assert position["agents_at_entry"]["commander_paper"] == "HYPOTHETICAL_ENTER"
    assert position["security"]["verified_at_entry"] is True
    # all closed: the portfolio value is the capital plus the realized result
    assert agents["portfolio_value_lamports"] == 1_000_000_000 + agents["realized_pnl_lamports"]
    assert agents["unrealized_pnl_lamports"] == 0
    points = agents["equity"]["points"]
    assert [p["event"] for p in points] == ["START", "EXIT", "END"]
    assert points[-1]["lamports"] == agents["portfolio_value_lamports"]


def test_a_position_without_a_proven_exit_stays_unresolved(tmp_path, rising) -> None:
    entry = streampaper.evaluate(rising)["paper"]["positions"][0]
    document = json.loads(json.dumps(rising))
    document["snapshots"] = [
        s for s in document["snapshots"] if s["grid"] == "DECISION" or s["at"] <= entry["fill_at"]
    ]
    view = pt.pilot(completed(tmp_path, 4, document), now=NOW)
    agents = _book(view, "AGENTS")
    (position,) = agents["positions"]
    assert position["status"] == "UNRESOLVED"
    assert position["exit"] is None and position["result"] is None and position["costs"] is None
    assert position["unresolved"]["reason"] == "UNEVIDENCED_NO_PROVEN_EXIT_STATE"
    # no sale, no result, no value made up
    assert agents["closed_trades"] == 0 and agents["unresolved_positions"] == 1
    assert agents["portfolio_value_lamports"] is None
    assert agents["portfolio_basis"] == "NOT_PROVABLE_OPEN_POSITION_WITHOUT_EXIT"
    assert agents["unrealized_pnl_lamports"] is None
    assert agents["equity"]["complete"] is False
    assert agents["equity"]["unresolved_from"] == position["entry"]["fill_at"]
    assert [p["event"] for p in agents["equity"]["points"]] == ["START"]


def test_books_read_again_must_match_the_study(tmp_path, rising) -> None:
    study = json.loads(json.dumps(streampaper.evaluate(rising), default=str))
    study["hypotheses"]["FLOW_MOMENTUM"]["pnl_after_all_costs_lamports"] += 1
    view = pt.pilot(completed(tmp_path, 5, rising, study=study), now=NOW)
    assert view["recompute"] == {
        "status": "MISMATCH",
        "differs": {"FLOW_MOMENTUM": ["pnl_after_all_costs_lamports"]},
    }
    assert "BOOKS_READ_AGAIN_DIFFER_FROM_STUDY" in view["warnings"]
    for rule in ("FLOW_MOMENTUM", "FIRST_SECURE_INSTANT"):
        book = _book(view, rule)
        if book["entries"]:
            assert book["positions"] is None
            assert book["positions_reason"] == "READ_AGAIN_DIFFERS_FROM_STUDY"
    # the agents' book is whole in the study itself
    assert _book(view, "AGENTS")["positions"] is not None


def test_a_run_without_trades_says_why(tmp_path) -> None:
    directory = tmp_path / "stream-paper-pilot-02"
    _json(
        directory / "run.out",
        {
            "started_at": "2026-12-18T11:30:50+00:00",
            "ended_at": "2026-12-18T11:34:53+00:00",
            "stream_end": "SELECTION_EXHAUSTED",
            "follows": [],
            "eligible_instants": 0,
            "selection": {"pool": 46, "states": {"POOLED": 30, "REJECTED:MAYHEM_CURVE": 15}},
            "reserved_credits": 251,
        },
    )
    (directory / "exit-code").write_text("0")
    zero = {
        "entries": 0,
        "exits_evidenced": 0,
        "exits_unevidenced": 0,
        "pnl_after_all_costs_lamports": 0,
        "entry_refusals": {},
    }
    _json(
        directory / "eval" / "studies" / "stream-paper-000000000002.json",
        {
            "study": "stream-paper-evaluation-v2",
            "hypotheses": {rule: dict(zero) for rule in pt.RULES},
            "paper": {**zero, "virtual_capital_lamports": 1_000_000_000, "positions": []},
        },
    )
    view = pt.pilot(directory, now=NOW)
    assert view["status"]["phase"] == "COMPLETED"
    assert view["recompute"]["status"] == "NOT_NEEDED"
    assert all(b["entries"] == 0 and b["positions"] == [] for b in view["books"])
    codes = [c["code"] for c in view["no_trade_causes"]]
    assert codes == [
        "STREAM_END:SELECTION_EXHAUSTED",
        "NO_CURVE_FOLLOWED",
        "NO_ELIGIBLE_DECISION_INSTANT",
    ]
    # no trade is no measurement: no hit rate, no drawdown, never a zero
    assert all(b["hit_rate"] is None and b["max_drawdown_lamports"] is None for b in view["books"])


def test_missing_files_are_named_never_filled_in(tmp_path) -> None:
    directory = tmp_path / "stream-paper-pilot-06"
    _json(directory / "run.out", {"stream_end": "RUN_TIME_REACHED", "follows": []})
    (directory / "exit-code").write_text("0")
    view = pt.pilot(directory, now=NOW)
    assert view["study"] is None
    assert all(
        b == {"rule": b["rule"], "available": False, "reason": "NOT_EVALUATED"}
        for b in view["books"]
    )
    assert "RUN_NOT_EVALUATED" in view["warnings"]
    assert "REPLAY_NOT_CHECKED" in view["warnings"]
    assert view["files"]["study"] == "MISSING"
    assert view["files"]["plan.json"] == "MISSING"
    assert {"code": "NOT_EVALUATED", "detail": None} in view["no_trade_causes"]


def test_a_running_pilot_shows_its_progress_and_turns_stale(tmp_path) -> None:
    """Live progress offline: a run directory as it looks mid-run (identity and
    watchdog written, no result and no exit code yet)."""
    directory = tmp_path / "stream-paper-pilot-07"
    start = NOW - timedelta(minutes=10)
    _json(directory / "plan.json", {"digest": "d", "limits": {"run_seconds": 1800}})
    _json(directory / "identity.json", {"deadlines": _deadlines(start), "pid": 1})
    (directory / "watchdog.out").write_text(
        json.dumps({"event": "watching", "deadlines": _deadlines(start)}) + "\n"
    )
    view = pt.pilot(directory, now=NOW)
    assert view["status"]["phase"] == "RUNNING"
    progress = view["status"]["progress"]
    assert progress["elapsed_seconds"] == 600.0
    assert progress["remaining_seconds"] == 1200.0
    assert progress["fraction"] == pytest.approx(1 / 3, abs=1e-4)
    assert view["activity"] is None  # counts arrive with the result, none are invented
    late = pt.pilot(directory, now=start + timedelta(hours=1))
    assert late["status"]["phase"] == "STALE"
    assert late["status"]["progress"] is None
    assert "RUN_STATE_STALE_NO_END_RECORDED" in late["warnings"]
    (directory / "watchdog.out").write_text(
        json.dumps({"event": "watching", "deadlines": _deadlines(start)})
        + "\n"
        + json.dumps({"event": "observer_gone", "at": NOW.isoformat()})
        + "\n"
    )
    assert pt.pilot(directory, now=NOW)["status"]["phase"] == "STALE"


def test_prepared_and_failed_runs(tmp_path) -> None:
    prepared = tmp_path / "stream-paper-pilot-08"
    _json(prepared / "plan.json", {"digest": "d"})
    assert pt.pilot(prepared, now=NOW)["status"]["phase"] == "PREPARED"
    failed = tmp_path / "stream-paper-pilot-09"
    (failed).mkdir()
    (failed / "exit-code").write_text("2")
    assert pt.pilot(failed, now=NOW)["status"]["phase"] == "FAILED"


def test_the_catalog_lists_pilots_newest_first_and_never_adds_them_up(tmp_path, rising) -> None:
    completed(tmp_path, 1, rising)
    completed(tmp_path, 3, rising)
    (tmp_path / "stream-paper-pilot-x").mkdir()  # not a pilot directory
    (tmp_path / "unrelated").mkdir()
    found = pt.catalog(tmp_path, now=NOW)
    assert [p["id"] for p in found["pilots"]] == ["stream-paper-pilot-03", "stream-paper-pilot-01"]
    assert found["default_pilot"] == "stream-paper-pilot-03"
    assert found["latest_completed"] == "stream-paper-pilot-03"
    assert found["open_approvals"] == []
    assert "books" not in found and "total" not in json.dumps(found)
    assert pt.catalog(tmp_path / "absent", now=NOW)["root_found"] is False


def test_retired_pilot_approvals_are_shown_retired(tmp_path, rising) -> None:
    view = pt.pilot(completed(tmp_path, 3, rising), now=NOW)
    assert view["status"]["approval_id"] == "RH_SOLANA_STREAM_PAPER_PILOT_03"
    assert view["status"]["approval"] == "RETIRED"


def _snapshot(base: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(base)): (p.stat().st_mtime_ns, p.stat().st_size) for p in base.rglob("*")
    }


@pytest.fixture
async def api(tmp_path, rising) -> AsyncIterator[httpx.AsyncClient]:
    completed(tmp_path, 3, rising)
    app = create_app(None, paper_root=tmp_path, clock=lambda: NOW)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_the_api_serves_the_view_read_only(api, tmp_path) -> None:
    before = _snapshot(tmp_path)
    found = await api.get("/api/solana/paper-trading")
    assert found.status_code == 200
    assert found.json()["pilots"][0]["id"] == "stream-paper-pilot-03"
    one = await api.get("/api/solana/paper-trading/stream-paper-pilot-03")
    assert one.status_code == 200
    assert one.json()["recompute"]["status"] == "MATCH"
    assert (await api.get("/api/solana/paper-trading/stream-paper-pilot-04")).status_code == 404
    assert (await api.get("/api/solana/paper-trading/..%2Fetc")).status_code in (404, 422)
    assert (await api.get("/api/solana/paper-trading/stream-paper-pilot-3")).status_code == 422
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = await api.request(method, "/api/solana/paper-trading/stream-paper-pilot-03")
        assert response.status_code == 405
    assert _snapshot(tmp_path) == before  # nothing written


def test_the_view_imports_nothing_that_could_act() -> None:
    source = Path(pt.__file__).read_text(encoding="utf-8")
    for forbidden in ("httpx", "websockets", "socket", "requests", "subprocess", "sqlalchemy"):
        assert f"import {forbidden}" not in source and f"from {forbidden}" not in source
    assert ".write_text(" not in source and ".write_bytes(" not in source
    assert "open(" not in source


def test_the_root_comes_from_the_environment(tmp_path) -> None:
    assert pt.root({pt.ROOT_ENV: str(tmp_path)}) == tmp_path
    assert pt.root({}) == pt.DEFAULT_ROOT
    assert os.fspath(pt.DEFAULT_ROOT).endswith(".local/share/rh-solana-intelligence")


async def test_the_api_serves_the_series_across_its_windows_read_only(api, tmp_path) -> None:
    """RH-CONTINUOUS-PAPER-TRADING-01: a series window is an ordinary pilot directory."""
    assert (await api.get("/api/solana/paper-series")).json()["reason"] == "NO_SERIES"
    series = tmp_path / "paper-series" / "RH_SOLANA_STREAM_PAPER_SERIES_01"
    series.mkdir(parents=True, mode=0o700)
    (series / "status.json").write_text(
        json.dumps(
            {
                "state": "WAITING_FOR_NEXT_WINDOW",
                "reason": "NEXT_SLOT",
                "updated_at": NOW.isoformat(),
                "heartbeat_seconds": 30,
                "next_window_at": "2026-12-21T13:00:00+00:00",
                "budget": {"available": 679, "needed": 321, "enough": True},
            }
        )
    )
    rows = [
        {
            "event": "WINDOW_STARTED",
            "window_id": "RH_SOLANA_STREAM_PAPER_SERIES_01_W001",
            "pilot": "stream-paper-pilot-03",
            "slot": "2026-12-21T05:00Z",
        },
        {
            "event": "WINDOW_ENDED",
            "window_id": "RH_SOLANA_STREAM_PAPER_SERIES_01_W001",
            "pilot": "stream-paper-pilot-03",
            "kind": "COMPLETED",
            "code": "RUN_COMPLETED",
        },
    ]
    (series / "windows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    before = _snapshot(tmp_path)
    found = (await api.get("/api/solana/paper-series")).json()
    assert found["state"] == "WAITING_FOR_NEXT_WINDOW"
    assert found["next_window_at"] == "2026-12-21T13:00:00+00:00"
    assert found["windows"][0]["phase"] == "COMPLETED"
    totals = found["cumulative"]["totals"]
    assert totals["windows_evidenced"] == 1
    one = (await api.get("/api/solana/paper-trading/stream-paper-pilot-03")).json()
    for summed, book in zip(found["cumulative"]["books"], one["books"], strict=True):
        assert summed["pnl_after_all_costs_lamports"] == book["pnl_after_all_costs_lamports"]
        assert summed["closed_trades"] == book["closed_trades"]
        assert summed["unresolved_positions"] == book["unresolved_positions"]
    assert found["trade_release"] == "NOT_GRANTED"
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert (await api.request(method, "/api/solana/paper-series")).status_code == 405
    assert _snapshot(tmp_path) == before
