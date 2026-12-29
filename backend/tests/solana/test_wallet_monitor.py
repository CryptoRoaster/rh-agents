"""The independent monitor: each fault, one incident, few messages, one all-clear.

Every failure here is SIMULATED in readings or temporary files; the operation is
never touched and nothing leaves the host: messages go to the outbox or to a
local receiver script written by the test.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert

from src.solana.wallets import sql as t
from src.solana.wallets.exits import runner as exit_runner
from src.solana.wallets.monitor import checks, collect, incident, messages, run
from src.solana.wallets.monitor.checks import Readings
from src.solana.wallets.research import runner as research_runner
from tests.solana.test_wallet_intelligence import wallet_sessions  # noqa: F401

NOW = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
OPS = Path(__file__).resolve().parents[3] / "ops" / "wallet-enrichment"
MINUTE = timedelta(minutes=1)


def ago(**kw: float) -> str:
    return (NOW - timedelta(**kw)).isoformat()


def healthy(now: datetime = NOW, **change: Any) -> Readings:
    def before(**kw: float) -> str:
        return (now - timedelta(**kw)).isoformat()

    values: dict[str, Any] = {
        "status": {
            "state": "RUNNING",
            "pid": 1,
            "heartbeat_at": before(seconds=20),
            "started_at": before(days=1),
            "detail": {
                "discovery": {
                    "state": "WATCHING",
                    "watching": ["a", "b"],
                    "last_launch_at": before(seconds=40),
                    "last_trade_at": before(seconds=70),
                }
            },
        },
        "process_alive": True,
        "wallet_db": {
            "last_trade": before(minutes=2),
            "last_write": before(minutes=1),
            "cycles": {
                "analytics": {"enabled": True, "interval": 900, "last": before(minutes=9)},
                "research": {"enabled": True, "interval": 900, "last": before(minutes=9)},
                "exits": {"enabled": False},
            },
            "validation_due": [],
            "validation_next": (now + timedelta(hours=5)).isoformat(),
        },
        "budget_db": {
            "period_ends": (now + timedelta(days=9)).isoformat(),
            "renewal": True,
            "day_used": 100,
            "day_limit": 20_000,
        },
        "disk_free": 90 * 10**9,
    }
    return Readings(now=now, **{**values, **change})


def states(r: Readings) -> dict[str, str]:
    return {p.key: p.state for p in checks.assess(r)}


def with_status(**change: Any) -> dict[str, Any]:
    return {**dict(healthy().status or {}), **change}


def discovery(**change: Any) -> dict[str, Any]:
    base = dict(healthy().status or {})
    found = {**base["detail"]["discovery"], **change}
    return {**base, "detail": {"discovery": found}}


def test_a_healthy_operation_is_healthy_and_what_is_off_is_not_counted():
    parts = checks.assess(healthy())
    assert checks.overall(parts) == checks.HEALTHY
    found = {p.key: p.state for p in parts}
    assert found["security"] == found["observation"] == found["exits"] == checks.DISABLED


@pytest.mark.parametrize(
    ("change", "key", "state", "code"),
    [
        ({"process_alive": False}, "controller", "ERROR", "PROCESS_GONE"),
        ({"hold": "HOLD"}, "controller", "ERROR", "CRASH_LOOP"),
        ({"status": None}, "controller", "ERROR", "STATUS_UNREADABLE"),
        (
            {"status": with_status(heartbeat_at=ago(minutes=11))},
            "controller", "STALE", "HEARTBEAT_STALE",
        ),
        ({"status": with_status(state="STOPPED")}, "controller", "STOPPED", "STOPPED"),
        (
            {"status": with_status(state="ERROR", reason="RUN_EXIT_3")},
            "controller", "ERROR", "RUN_EXIT_3",
        ),
        (
            {"wallet_db": None, "wallet_db_error": "UNREACHABLE:X"},
            "wallet_db", "ERROR", "UNREACHABLE:X",
        ),
        ({"budget_db": None, "budget_db_error": "TIMEOUT"}, "budget_db", "ERROR", "TIMEOUT"),
        (
            {"status": discovery(last_launch_at=ago(minutes=16))},
            "launches", "STALE", "LAUNCH_FEED_SILENT",
        ),
        ({"status": discovery(state="RECONNECTING")}, "discovery", "RECOVERING", "RECONNECTING"),
        ({"disk_free": 4 * 10**9}, "disk", "ERROR", "DISK_FULL"),
        ({"disk_free": 14 * 10**9}, "disk", "DEGRADED", "DISK_LOW"),
    ],
)  # fmt: skip
def test_each_fault_is_seen_at_the_part_that_has_it(change, key, state, code):
    part = next(p for p in checks.assess(healthy(**change)) if p.key == key)
    assert (part.state, part.code) == (state, code)


def test_waiting_for_budget_is_normal_and_a_stopped_analysis_is_not():
    paused = healthy(status=discovery(state="WAITING_FOR_BUDGET", last_trade_at=ago(hours=9)))
    paused.wallet_db = {**dict(paused.wallet_db or {}), "last_trade": ago(hours=9)}
    assert checks.overall(checks.assess(paused)) == checks.WAITING_FOR_BUDGET
    silent = healthy()
    silent.wallet_db = {**dict(silent.wallet_db or {}), "last_trade": ago(hours=4)}
    assert states(silent)["trades"] == checks.STALE  # connected, yet nothing arrives
    stuck = healthy()
    cycles = {"analytics": {"enabled": True, "interval": 900, "last": ago(hours=2)}}
    stuck.wallet_db = {**dict(stuck.wallet_db or {}), "cycles": cycles}
    assert states(stuck)["analytics"] == checks.STALE


@pytest.mark.parametrize("key", ["analytics", "research", "exits"])
def test_a_side_task_whose_last_run_broke_off_is_not_healthy(key):
    """Its runs start on time and end in an error: being recent is not enough."""
    broken = healthy()
    cycles = {key: {"enabled": True, "interval": 900, "last": ago(minutes=2), "broken": True}}
    broken.wallet_db = {**dict(broken.wallet_db or {}), "cycles": cycles}
    part = next(p for p in checks.assess(broken) if p.key == key)
    assert (part.state, part.code) == (checks.DEGRADED, "RUN_FAILED")


def test_paused_enrichment_is_planned_and_an_unusable_transport_is_a_fault(tmp_path):
    paused = healthy(status=with_status(state="WAITING_FOR_BUDGET"))
    assert states(paused)["enrichment"] == checks.WAITING_FOR_BUDGET
    assert states(healthy())["alerts"] == checks.DISABLED
    (tmp_path / run.ALERT_FILE).write_text(json.dumps({**APPROVAL, "transport": "pigeon"}))
    found = run.one_pass(tmp_path, healthy())
    part = next(p for p in found["parts"] if p["key"] == "alerts")
    assert (part["state"], part["code"]) == ("DEGRADED", "TRANSPORT_UNKNOWN")
    assert found["facts"]["last_trade"] and found["facts"]["credits_today"] == 100


def test_a_period_without_a_successor_and_a_missed_validation_are_seen_in_time():
    ending = healthy()
    ending.budget_db = {
        "period_ends": (NOW + timedelta(hours=20)).isoformat(),
        "renewal": False,
        "day_used": 1,
        "day_limit": 2,
    }
    assert states(ending)["budget"] == checks.DEGRADED
    ending.budget_db = {**ending.budget_db, "renewal": True}
    assert states(ending)["budget"] == checks.HEALTHY
    late = healthy()
    late.wallet_db = {**dict(late.wallet_db or {}), "validation_due": [ago(hours=4)]}
    assert states(late)["validation"] == checks.DEGRADED


# --- one incident -----------------------------------------------------------------------


class Receiver:
    """A local receiver in place of Telegram."""

    name = "TEST"

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.failure: str | None = None

    def send(self, text: str) -> str | None:
        if self.failure is None:
            self.texts.append(text)
        return self.failure


def play(
    directory: Path, receiver: Receiver, minutes: range, start: datetime = NOW, **change: Any
) -> None:
    for minute in minutes:
        now = start + minute * MINUTE
        run.one_pass(directory, healthy(now, **change), transport=receiver)


def test_a_dead_controller_is_reported_once_reminded_rarely_and_cleared_once(tmp_path):
    receiver = Receiver()
    play(tmp_path, receiver, range(3))
    assert receiver.texts == []
    play(tmp_path, receiver, range(3, 4), process_alive=False)
    assert receiver.texts == []  # one bad pass is no incident
    play(tmp_path, receiver, range(4, 30), process_alive=False)
    assert len(receiver.texts) == 1
    first = receiver.texts[0]
    assert first.startswith("RH AGENTS – ERFASSUNG GESTÖRT")
    assert "Ursache: Controller-Prozess beendet" in first
    assert "Beginn: 28.12.2026, 11:03 Uhr" in first
    play(tmp_path, receiver, range(30, 24 * 60), process_alive=False)
    # announced at 4; again after 30 min, 2 h, 6 h, then every 24 h
    assert len(receiver.texts) == 4
    assert "Handlungsbedarf: ja" in receiver.texts[1]
    play(tmp_path, receiver, range(24 * 60, 24 * 60 + 60))
    assert len(receiver.texts) == 5
    assert receiver.texts[-1].startswith("RH AGENTS – BETRIEB WIEDERHERGESTELLT")
    assert "Ausfallzeit: 23 Stunden 57 Minuten" in receiver.texts[-1]
    history = run.read_json(tmp_path / run.STATE_FILE)["incidents"]["history"]
    assert len(history) == 1 and history[0]["ended_at"] > history[0]["began_at"]


def test_a_short_reconnect_stays_silent_and_a_long_one_does_not(tmp_path):
    receiver = Receiver()
    status = discovery(state="RECONNECTING", last_launch_at=(NOW + timedelta(hours=9)).isoformat())
    status["heartbeat_at"] = (NOW + timedelta(hours=9)).isoformat()
    play(tmp_path, receiver, range(20), status=status)
    play(tmp_path, receiver, range(20, 25))
    assert receiver.texts == []
    play(tmp_path, receiver, range(25, 60), status=status)
    assert len(receiver.texts) == 1


def test_further_faults_join_the_incident_instead_of_opening_another(tmp_path):
    receiver = Receiver()
    play(tmp_path, receiver, range(2), process_alive=False)
    play(tmp_path, receiver, range(2, 20), process_alive=False, wallet_db=None)
    assert len(receiver.texts) == 1
    play(tmp_path, receiver, range(20, 40), process_alive=False, wallet_db=None)
    assert len(receiver.texts) == 2 and "Wallet-Datenbank" in receiver.texts[1]
    play(tmp_path, receiver, range(40, 50), wallet_db=None)  # the controller is back alone
    assert len(receiver.texts) == 2
    play(tmp_path, receiver, range(50, 60))
    assert len(receiver.texts) == 3


def test_a_flapping_part_gives_no_all_clear_between(tmp_path):
    receiver = Receiver()
    play(tmp_path, receiver, range(3), process_alive=False)
    for minute in range(3, 23, 2):
        play(tmp_path, receiver, range(minute, minute + 1))
        play(tmp_path, receiver, range(minute + 1, minute + 2), process_alive=False)
    assert len(receiver.texts) == 1


def test_an_undelivered_message_is_tried_again_and_never_lost(tmp_path):
    receiver = Receiver()
    receiver.failure = "SEND_EXIT_1"
    play(tmp_path, receiver, range(5), process_alive=False)
    receiver.failure = None
    play(tmp_path, receiver, range(5, 6), process_alive=False)
    assert len(receiver.texts) == 1
    receiver.failure = "SEND_EXIT_1"
    play(tmp_path, receiver, range(6, 12))
    receiver.failure = None
    play(tmp_path, receiver, range(12, 20))
    assert len(receiver.texts) == 2
    lines = [json.loads(x) for x in (tmp_path / run.OUTBOX_FILE).read_text().splitlines()]
    assert {x["failure"] for x in lines if not x["delivered"]} == {"SEND_EXIT_1"}


def test_a_full_disk_repeats_no_message(tmp_path, monkeypatch):
    receiver = Receiver()
    play(tmp_path, receiver, range(1), process_alive=False)

    def full(path: Path, text: str) -> None:
        raise OSError(28, "No space left on device")

    write = run._write
    monkeypatch.setattr(run, "_write", full)
    play(tmp_path, receiver, range(1, 10), process_alive=False)
    assert len(receiver.texts) == 1
    play(tmp_path, receiver, range(10, 20))
    assert len(receiver.texts) == 2 and "WIEDERHERGESTELLT" in receiver.texts[1]
    monkeypatch.setattr(run, "_write", write)
    play(tmp_path, receiver, range(20, 25))
    assert len(receiver.texts) == 2
    assert run.read_json(tmp_path / run.STATE_FILE)["incidents"]["incident"] is None


def test_a_recipient_approved_during_an_incident_hears_its_begin_first(tmp_path):
    receiver = Receiver()
    for minute in range(5):  # nobody is approved yet
        run.one_pass(tmp_path, healthy(NOW + minute * MINUTE, process_alive=False))
    play(tmp_path, receiver, range(5, 8), process_alive=False)
    assert len(receiver.texts) == 1 and "GESTÖRT" in receiver.texts[0]
    play(tmp_path, receiver, range(8, 14))
    assert len(receiver.texts) == 2 and "WIEDERHERGESTELLT" in receiver.texts[1]
    other = tmp_path / "other"
    for minute in range(5):
        run.one_pass(other, healthy(NOW + minute * MINUTE, process_alive=False))
    play(other, receiver, range(5, 12))  # already over: no all-clear for the unheard
    assert len(receiver.texts) == 2


def test_planned_work_is_recorded_not_reported_and_never_for_long(tmp_path):
    receiver = Receiver()
    (tmp_path / run.MAINTENANCE_FILE).write_text((NOW + timedelta(minutes=30)).isoformat())
    play(tmp_path, receiver, range(10), process_alive=False)
    play(tmp_path, receiver, range(10, 20))
    assert receiver.texts == []
    assert run.read_json(tmp_path / run.STATE_FILE)["incidents"]["last_incident"]
    play(tmp_path, receiver, range(40, 45), process_alive=False)
    assert len(receiver.texts) == 1  # the announced window is over
    other = tmp_path / "other"
    other.mkdir()
    (other / run.MAINTENANCE_FILE).write_text((NOW + timedelta(days=30)).isoformat())
    play(other, receiver, range(5), process_alive=False)
    assert len(receiver.texts) == 2  # a month of silence is not accepted


# --- where a message may go ------------------------------------------------------------


APPROVAL = {"enabled": True, "approved_by": "op", "approved_at": "2026-12-28", "recipient": "r"}


def test_without_a_complete_approval_nothing_leaves_the_host(tmp_path):
    command = {"transport": "command", "command": ["/usr/bin/true"]}
    for document, reason in (
        (None, "NOT_APPROVED"),
        ({**APPROVAL, **command, "enabled": False}, "NOT_APPROVED"),
        ({**APPROVAL, **command, "recipient": " "}, "APPROVAL_INCOMPLETE"),
        ({**APPROVAL, "transport": "command", "command": ["true"]}, "COMMAND_INVALID"),
        ({**APPROVAL, "transport": "pigeon"}, "TRANSPORT_UNKNOWN"),
    ):
        transport, why = run.transport_of(document)
        assert (transport.name, why) == ("OUTBOX", reason)
        assert run.heartbeat_of(document) is None
    for minute in range(3):
        run.one_pass(tmp_path, healthy(NOW + minute * MINUTE, process_alive=False))
    (line,) = [json.loads(x) for x in (tmp_path / run.OUTBOX_FILE).read_text().splitlines()]
    assert line["delivered"] is False and line["failure"] == "NOT_APPROVED"


def test_an_approved_command_gets_the_text_and_no_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLANA_WALLET_DATABASE_URL", "postgresql+asyncpg://secret@host/db")
    received, beats = tmp_path / "received", tmp_path / "beats"
    script = tmp_path / "receive.py"
    script.write_text(
        "import os,sys\n"
        "open(sys.argv[1],'a').write(sys.stdin.read()+'\\n'+' '.join(sorted(os.environ))+'\\n')\n"
    )
    (tmp_path / run.ALERT_FILE).write_text(
        json.dumps(
            {
                **APPROVAL,
                "transport": "command",
                "command": [sys.executable, "-I", str(script), str(received)],
                "heartbeat_command": [sys.executable, "-I", str(script), str(beats)],
            }
        )
    )
    for minute in range(7):
        run.one_pass(tmp_path, healthy(NOW + minute * MINUTE, process_alive=False))
    text = received.read_text()
    assert text.count("ERFASSUNG GESTÖRT") == 1 and "DATABASE_URL" not in text
    assert beats.read_text().count('"overall": "ERROR"') == 2  # at 0 and 5 minutes


def test_the_texts_carry_no_path_host_or_identifier():
    text = run.preview()
    assert "BETRIEB WIEDERHERGESTELLT" in text and "ERFASSUNG GESTÖRT" in text
    for word in ("/", "@", "postgres", "RH_WALLET", str(Path.home())):
        assert word not in text
    daily = messages.daily({"overall": "HEALTHY", "trades_day": 5}, NOW)
    assert "Neue Trades (24 h): 5" in daily


def test_the_daily_report_is_off_unless_asked_for(tmp_path):
    receiver = Receiver()
    play(tmp_path, receiver, range(3))
    assert receiver.texts == []
    (tmp_path / run.ALERT_FILE).write_text(json.dumps({"daily_report": True}))
    play(tmp_path, receiver, range(3, 60))
    assert len(receiver.texts) == 1  # one a day


# --- the readings ------------------------------------------------------------------------


def test_only_the_controllers_own_process_counts():
    assert collect.process_alive(None) is None
    assert collect.process_alive(os.getpid()) is False  # alive, but another program
    dead = subprocess.Popen(["/usr/bin/true"])
    dead.wait()
    assert collect.process_alive(dead.pid) is False


async def test_a_dead_database_costs_one_part_and_names_no_address(tmp_path):
    url = "postgresql+asyncpg://name:hidden@127.0.0.1:1/solana_wallet_x"
    r = await collect.collect(tmp_path, now=NOW, wallet_url=url, budget_url=None)
    assert r.wallet_db is None and str(r.wallet_db_error).startswith("UNREACHABLE:")
    assert "hidden" not in str(r.wallet_db_error) and "127" not in str(r.wallet_db_error)
    assert r.budget_db_error == "NOT_CONFIGURED" and r.status is None


async def test_the_database_readings_come_from_what_was_stored(wallet_sessions):  # noqa: F811
    async with wallet_sessions() as session:
        found = await collect.wallet_facts(session, NOW)
    assert found["last_trade"] is None and found["cycles"]["exits"]["enabled"] is False
    assert found["validation_due"] == []


async def test_the_outcome_of_the_last_run_is_read_for_every_side_task(wallet_sessions):  # noqa: F811
    async def broken() -> dict[str, Any]:
        async with wallet_sessions() as session:
            found = (await collect.wallet_facts(session, NOW))["cycles"]
        return {k: v.get("broken") for k, v in found.items()}

    assert await broken() == {"analytics": False, "research": False, "exits": False}
    async with wallet_sessions.begin() as session:
        for n, state in enumerate(("COMPLETED", "FAILED")):
            when = NOW - timedelta(minutes=30 - 15 * n)
            await session.execute(insert(t.analytics_runs).values(
                run_id=uuid.uuid4(), started_at=when, finished_at=when, state=state,
                trigger="TEST", marked_stale=0, computed=0, failed=0, remaining_stale=0,
                notes={}, rules_version="x"))  # fmt: skip
            await session.execute(insert(t.research_runs).values(
                run_id=uuid.uuid4(), started_at=when, finished_at=when, state=state,
                trigger="TEST", protocol="x", marked_stale=0, mints_done=0,
                mints_failed=0, remaining=0, signals_new=0, signals_updated=0,
                notes={}))  # fmt: skip
        await research_runner.set_state(session, exit_runner.LAST_RUN, {"state": "FAILED"}, NOW)
    assert await broken() == {"analytics": True, "research": True, "exits": True}


def test_a_pool_that_stays_unread_is_reported():
    base = healthy()
    status = dict(base.status or {})
    seen = {"enabled": True, "day_credits": 400, "reserved_today": 3, "reads": {}}
    status["detail"] = {**status["detail"], "observation": {"observation": seen, "security": {}}}
    for unread, state in ((0, checks.HEALTHY), (1, checks.DEGRADED)):
        db = {**dict(base.wallet_db or {}), "pools": {"verified": 0, "unread": unread}}
        assert states(healthy(status=status, wallet_db=db))["pumpswap"] == state


def test_a_second_monitor_ends_quietly(tmp_path):
    with run._single(tmp_path) as first, run._single(tmp_path) as second:
        assert first and not second


def test_the_launchd_agent_renders_and_the_runner_passes_no_provider_key(tmp_path):
    done = subprocess.run(
        [str(OPS / "monitor.sh"), "render", "/repo", "RH_X", "/env/pilot.env", str(tmp_path)],
        capture_output=True, text=True, check=False,
        env={**os.environ, "LOG_DIR": str(tmp_path / "logs")},
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    text = (tmp_path / "com.rh-agents.wallet-monitor.plist").read_text()
    assert "monitor-run.sh" in text and "__" not in text
    runner = (OPS / "monitor-run.sh").read_text()
    assert "HELIUS" not in runner and "env -i" in runner


def test_incident_steps_are_pure():
    state: dict[str, Any] = {}
    parts = checks.assess(healthy(process_alive=False))
    one, notice = incident.step(state, parts, NOW)
    assert state == {} and notice is None and one["bad"] == 1
