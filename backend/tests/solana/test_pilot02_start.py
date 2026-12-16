"""PILOT02's corrected start (order RH-CONTINUOUS-OBSERVATION-PILOT-02).

PILOT01 spent its approval on 21 handshake timeouts. Covered here, without a
provider: the bounded connection probe, the start gate (3 consecutive
connections before the first protocol-conformant event), a refused or
redirected handshake ending a run at once, the main-CI start condition, the
activation-age bound on the shared-ledger approval, and that PILOT02 is
defined but not open.
"""

import asyncio
import contextlib
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from src.solana.live.budget import Budget, BudgetLimits
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.probe import (
    CONSUMED_PROBES,
    PROBE_AUTHORIZATIONS,
    ProbeLimits,
    main,
    run_probe,
)
from src.solana.live.pumpportal import (
    FREE_FRAMES,
    PUMPPORTAL_URL,
    PumpPortalStop,
    PumpPortalSubscriber,
    subscription_message,
)
from src.solana.live.pumpportal_fixture import (
    HeliusFixturePort,
    build_scenario,
    new_token_message,
)
from src.solana.live.run import (
    APPROVED_RUN_DATABASES,
    CONSUMED_APPROVALS,
    DISCOVERY_APPROVALS,
    MAIN_CI_JOBS,
    PILOT01,
    PILOT02,
    PILOT02_APPROVAL,
    Refused,
    approve_discovery,
    check_ledger_approval,
    check_main_ci,
    limits_digest,
)
from src.solana.live.ws import WsClosed, WsHandshakeRefused

SHA = "a" * 40


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class Conn:
    def __init__(self, frames: list[Any], clock: Clock | None = None) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []
        self.closed = False
        self.clock = clock

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if not self.frames:
            await asyncio.sleep(3600)  # silent: the caller's timeout ends it
        frame = self.frames.pop(0)
        if isinstance(frame, BaseException):
            raise frame
        return frame if isinstance(frame, str) else json.dumps(frame)

    async def close(self) -> None:
        self.closed = True


class Port:
    """Each step: a Conn to return, or an exception to raise on connect."""

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.urls: list[str] = []
        self.opened: list[Conn] = []

    async def connect(self, url: str, *, timeout_seconds: float) -> Conn:
        self.urls.append(url)
        if not self.steps:
            await asyncio.sleep(3600)  # the script is over: the caller stops the run
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        self.opened.append(step)
        return step  # type: ignore[no-any-return]


def _event() -> dict[str, Any]:
    scenario = build_scenario(datetime.now(UTC))
    return new_token_message(scenario.launches[0])


ACK = {"message": "Successfully subscribed to token creation events."}
FAST = ProbeLimits(open_timeout_seconds=1, event_wait_seconds=0.2)


# -- the probe ------------------------------------------------------------------------


async def test_a_protocol_event_proves_the_subscription_and_ends_the_probe():
    connection = Conn([ACK, _event(), _event()])
    port = Port([connection])
    clock = Clock()
    report = await run_probe(port, FAST, sleep=clock.sleep)
    assert report["verdict"] == "SUBSCRIPTION_PROVEN"
    assert report["stop_reason"] == "SUBSCRIPTION_PROVEN"
    assert report["connection_attempts"] == 1 and report["messages_received"] == 2
    attempt = report["attempts"][0]
    assert attempt["acknowledgements"] == [ACK["message"]]
    assert attempt["events"][0]["kind"] == "NEW_TOKEN"
    # One free subscription, the exact allowlisted frame; nothing of the message kept.
    assert connection.sent == [subscription_message("subscribeNewToken")]
    assert connection.sent[0] in FREE_FRAMES and connection.closed
    assert "mint" not in json.dumps(attempt["events"])
    assert report["helius_requests"] == 0 and port.urls == [PUMPPORTAL_URL]


async def test_an_acknowledgement_alone_is_no_proof():
    clock = Clock()
    port = Port([Conn([ACK]), Conn([ACK]), Conn([])])
    report = await run_probe(port, FAST, sleep=clock.sleep)
    assert report["verdict"] == "CONNECTED_NO_EVENT"
    assert report["connection_attempts"] == 3
    assert [item["outcome"] for item in report["attempts"]] == ["CONNECTED_NO_EVENT"] * 3


async def test_three_handshake_timeouts_end_the_series_with_gaps_between():
    clock = Clock()
    port = Port([TimeoutError(), TimeoutError(), TimeoutError(), Conn([_event()])])
    report = await run_probe(port, FAST, sleep=clock.sleep, monotonic=clock.monotonic)
    assert report["verdict"] == "HANDSHAKE_TIMEOUT"
    assert report["connection_attempts"] == 3 and len(port.urls) == 3
    assert clock.slept == [5.0, 5.0]  # never faster than PumpPortal tolerates


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (429, "PROVIDER_FATAL:PUMPPORTAL_HTTP_429"),
        (401, "PROVIDER_FATAL:PUMPPORTAL_HTTP_401"),
        (403, "PROVIDER_FATAL:PUMPPORTAL_HTTP_403"),
        (301, "PROVIDER_FATAL:PUMPPORTAL_REDIRECT_301"),
        (308, "PROVIDER_FATAL:PUMPPORTAL_REDIRECT_308"),
    ],
)
async def test_a_refusal_or_redirect_stops_the_probe_at_once(status, reason):
    port = Port([WsHandshakeRefused(status), Conn([_event()])])
    report = await run_probe(port, FAST, sleep=Clock().sleep)
    assert report["stop_reason"] == reason
    assert report["verdict"] == "HANDSHAKE_REFUSED"
    assert len(port.urls) == 1  # no second connection


async def test_other_handshake_answers_are_counted_and_retried_within_the_limit():
    port = Port([WsHandshakeRefused(502), Conn([_event()])])
    report = await run_probe(port, FAST, sleep=Clock().sleep)
    assert [item["outcome"] for item in report["attempts"]] == ["HTTP_502", "EVENT_RECEIVED"]


async def test_the_probe_receives_at_most_ten_messages_in_all():
    port = Port([Conn([ACK] * 20)])
    report = await run_probe(port, ProbeLimits(event_wait_seconds=5), sleep=Clock().sleep)
    assert report["messages_received"] == 10
    assert report["stop_reason"] == "MESSAGE_CAP_REACHED"
    assert report["connection_attempts"] == 1


async def test_a_closed_connection_is_an_attempt():
    port = Port([Conn([WsClosed("x")]), Conn([_event()])])
    report = await run_probe(port, FAST, sleep=Clock().sleep)
    assert [item["outcome"] for item in report["attempts"]] == [
        "CLOSED:WsClosed",
        "EVENT_RECEIVED",
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 4},
        {"max_attempts": 0},
        {"total_seconds": 301},
        {"max_messages": 11},
        {"min_gap_seconds": 1},
    ],
)
def test_probe_limits_never_exceed_the_order(kwargs):
    with pytest.raises(ValueError):
        ProbeLimits(**kwargs)


def test_the_one_probe_authorisation_carries_the_orders_limits():
    limits = PROBE_AUTHORIZATIONS["RH_PUMPPORTAL_DIAGNOSIS_PILOT02"]
    assert (limits.max_attempts, limits.total_seconds, limits.max_messages) == (3, 300, 10)


def test_the_pilot04_precheck_had_the_same_limits_and_is_consumed():
    assert set(PROBE_AUTHORIZATIONS) == {
        "RH_PUMPPORTAL_DIAGNOSIS_PILOT02",
        "RH_PUMPPORTAL_PRECHECK_PILOT04",
    }
    assert PROBE_AUTHORIZATIONS["RH_PUMPPORTAL_PRECHECK_PILOT04"] == ProbeLimits()
    # Used once before PILOT04's start (2026-12-16): refused by code from now on.
    assert "RH_PUMPPORTAL_PRECHECK_PILOT04" in CONSUMED_PROBES


def _probe_args(tmp_path: Path, authorization: str = "RH_PUMPPORTAL_DIAGNOSIS_PILOT02"):
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700)
    return [
        "pumpportal",
        "--authorization",
        authorization,
        "--confirm-authorization",
        authorization,
        "--operator",
        "test",
        "--report-dir",
        str(reports),
    ]


def test_the_diagnosis_series_was_made_and_is_refused_by_code():
    assert "RH_PUMPPORTAL_DIAGNOSIS_PILOT02" in CONSUMED_PROBES


@pytest.mark.parametrize(
    "change",
    ["consumed", "unknown", "confirm", "marker", "repository"],
)
def test_the_probe_series_refuses_before_the_network_module(tmp_path, monkeypatch, change):
    sys.modules.pop("src.solana.live.net", None)
    args = _probe_args(tmp_path)
    if change == "consumed":
        pass  # the one authorisation there is: already used (CONSUMED_PROBES)
    elif change == "unknown":
        args[2] = args[4] = "RH_PUMPPORTAL_OTHER"
    elif change == "confirm":
        args[4] = "RH_PUMPPORTAL_OTHER"
    elif change == "marker":  # one series, ever: the marker already exists
        monkeypatch.setattr("src.solana.live.probe.CONSUMED_PROBES", frozenset())
        markers = tmp_path / ".local/state/rh-solana-observer/approvals"
        markers.mkdir(parents=True, mode=0o700)
        (markers / "RH_PUMPPORTAL_DIAGNOSIS_PILOT02").write_text("used\n")
    else:
        args[-1] = str(Path(__file__).resolve().parent)
    monkeypatch.setattr("src.solana.live.run.check_exclusive", lambda pid: None)
    assert main(args, home=tmp_path) == 2
    assert "src.solana.live.net" not in sys.modules


# -- the start gate in a run ----------------------------------------------------------


async def _run_subscriber(steps: list[Any], **kwargs: Any) -> tuple[PumpPortalSubscriber, Port]:
    port = Port(steps)
    claims: list[Any] = []

    async def on_claim(claim: Any) -> None:
        claims.append(claim)

    async def nothing(*_: Any) -> None:
        return None

    subscriber = PumpPortalSubscriber(
        port,
        PUMPPORTAL_URL,
        Budget(BudgetLimits()),
        on_frame=nothing,
        idle_timeout=0.2,
        min_reconnect_seconds=5.0,
        sleep=Clock().sleep,
        **kwargs,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(subscriber.run(stop, on_claim, nothing))
    try:
        await asyncio.wait_for(asyncio.shield(task), 5)
    except TimeoutError:
        stop.set()
        task.cancel()  # a script that is over blocks in connect: end it here
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return subscriber, port


async def test_three_failed_starts_stop_the_run_instead_of_twenty_one():
    with pytest.raises(PumpPortalStop) as stopped:
        await _run_subscriber([TimeoutError()] * 21, start_attempts=3)
    assert stopped.value.reason == "START_CONNECTION_FAILED"


async def test_the_start_gate_counts_connections_until_the_first_event_only():
    steps: list[Any] = [TimeoutError(), Conn([_event()]), TimeoutError(), TimeoutError()]
    steps += [TimeoutError(), Conn([_event()])]
    subscriber, port = await _run_subscriber(steps, start_attempts=3)
    # After the first event, three failures in a row are ordinary reconnects:
    # no stop; all six scripted connections were made (the 7th waits forever).
    assert subscriber.started_at is not None
    assert not port.steps and len(port.urls) == 7
    assert subscriber.failed_starts == 1


async def test_an_acknowledgement_does_not_start_the_stream():
    with pytest.raises(PumpPortalStop) as stopped:
        await _run_subscriber([Conn([ACK]), Conn([ACK]), Conn([ACK])], start_attempts=3)
    assert stopped.value.reason == "START_CONNECTION_FAILED"


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (403, "PROVIDER_FATAL:PUMPPORTAL_HTTP_403"),
        (429, "PROVIDER_FATAL:PUMPPORTAL_HTTP_429"),
        (302, "PROVIDER_FATAL:PUMPPORTAL_REDIRECT_302"),
    ],
)
async def test_a_refused_handshake_ends_a_run_without_a_reconnect(status, reason):
    with pytest.raises(PumpPortalStop) as stopped:
        await _run_subscriber([WsHandshakeRefused(status), Conn([_event()])])
    assert stopped.value.reason == reason


async def test_the_combined_run_records_the_start_failure_as_its_stop_reason(live_sessions):
    start = datetime.now(UTC)
    scenario = build_scenario(start, speed=4)
    port = Port([TimeoutError()] * 5)
    observer = CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key=f"FIXTURE-{uuid4().hex[:8]}",
            duration_seconds=60.0,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=100),
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=100),
            },
            min_reconnect_seconds=0.01,
            start_attempts=3,
        ),
        sessions=live_sessions,
        ws_port=port,
        ws_url=PUMPPORTAL_URL,
        http_port=HeliusFixturePort(scenario, None),  # type: ignore[arg-type]
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
    )
    result = await asyncio.wait_for(observer.run(asyncio.Event()), 30)
    assert result.stop_reason == "START_CONNECTION_FAILED"
    assert len(port.urls) == 3


def test_the_websocket_handshake_never_follows_a_redirect():
    from src.solana.live import net

    error = WsHandshakeRefused(301)
    assert net._NoRedirect("wss://pumpportal.fun/api/data").process_redirect(error) is error


# -- the start conditions in code -----------------------------------------------------


def _ci(**changes: Any) -> dict[str, Any]:
    run = {
        "databaseId": 4242,
        "headSha": SHA,
        "headBranch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "jobs": [{"name": name, "conclusion": "success"} for name in sorted(MAIN_CI_JOBS)],
    }
    return run | changes


def _write(tmp_path: Path, content: Any) -> Path:
    path = tmp_path / "main-ci.json"
    path.write_text(json.dumps(content))
    return path


def test_a_green_main_ci_run_of_exactly_this_code_is_accepted(tmp_path):
    assert check_main_ci(_write(tmp_path, _ci()), SHA)["run_id"] == 4242


@pytest.mark.parametrize(
    "changes",
    [
        {"headSha": "b" * 40},  # identical trees on another commit do not count
        {"headBranch": "feat/x"},
        {"event": "pull_request"},
        {"status": "in_progress"},
        {"conclusion": "failure"},
        {"jobs": [{"name": "frontend", "conclusion": "success"}]},
        {
            "jobs": [
                {"name": name, "conclusion": "success" if name != "frontend" else "skipped"}
                for name in MAIN_CI_JOBS
            ]
        },
    ],
)
def test_anything_but_a_green_main_ci_run_of_this_code_is_refused(tmp_path, changes):
    with pytest.raises(Refused, match="main CI evidence"):
        check_main_ci(_write(tmp_path, _ci(**changes)), SHA)


def test_no_main_ci_evidence_is_refused(tmp_path):
    with pytest.raises(Refused, match="green main CI"):
        check_main_ci(None, SHA)
    with pytest.raises(Refused, match="cannot be read"):
        check_main_ci(tmp_path / "missing.json", SHA)


def _ledger_info(activated: datetime | None, now: datetime) -> dict[str, Any]:
    limits = PILOT02.run_limits[Provider.HELIUS_FREE]
    return {
        "state": "ACTIVE",
        "scope": "DISCOVERY_LIVE_OBSERVATION",
        "methods": sorted(PILOT02.allowed_methods),
        "request_limit": limits.requests,
        "credit_limit": limits.credits,
        "wallet_limit": 0,
        "claimed": False,
        "effective_end": now + timedelta(hours=3),
        "activated_at": activated,
    }


def test_the_ledger_approval_must_be_activated_right_before_the_run():
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    check_ledger_approval(
        _ledger_info(now - timedelta(seconds=120), now), PILOT02, now=now, duration=6_900
    )
    for activated in (now - timedelta(seconds=301), None):
        with pytest.raises(Refused, match="not activated within 300 s"):
            check_ledger_approval(_ledger_info(activated, now), PILOT02, now=now, duration=6_900)
    # PILOT01 carried no such bound (its record stays as it ran).
    check_ledger_approval(
        _ledger_info(now - timedelta(hours=1), now), PILOT01, now=now, duration=6_900
    )


def test_pilot02_is_consumed_after_its_one_run_and_keeps_pilot01s_limits():
    # It ran once (2026-12-15): no database reopens it, in code or in a ledger.
    from src.solana.providerbudget.ledger import CONSUMED_APPROVALS as LEDGER_CONSUMED
    from src.solana.providerbudget.ledger import RETIRED_APPROVALS

    assert PILOT02_APPROVAL not in DISCOVERY_APPROVALS
    assert PILOT02_APPROVAL in CONSUMED_APPROVALS
    assert PILOT02_APPROVAL in LEDGER_CONSUMED and PILOT02_APPROVAL in RETIRED_APPROVALS
    environ = {
        "SOLANA_LIVE_OBSERVATION_APPROVAL": PILOT02_APPROVAL,
        "SOLANA_RPC_HTTP_URL": "https://rpc.invalid/?api-key=never-sent",
    }
    for database in ("solana_continuous_pilot02", "solana_continuous_pilot03"):
        with pytest.raises(Refused, match="is consumed"):
            approve_discovery(
                environ | {"SOLANA_DISCOVERY_DATABASE_URL": f"postgresql+asyncpg://u@/{database}"}
            )
    assert PILOT02.database == "solana_continuous_pilot02" in APPROVED_RUN_DATABASES
    assert PILOT02.run_limits == PILOT01.run_limits
    assert PILOT02.ladder == PILOT01.ladder and PILOT02.depth == PILOT01.depth
    assert (PILOT02.start_attempts, PILOT02.max_activation_age_seconds) == (3, 300)
    assert PILOT02.require_main_ci
    assert replace(PILOT02, key=PILOT01.key) != PILOT01  # the start rules differ
    # PILOT01's record (and the digest its ledger approval carries) is unchanged.
    assert limits_digest(PILOT01) == (
        "b5c6d76db364d882c04df5a54fe336fae1efae5696a614d64bb74d005c3d1c5a"
    )
    assert limits_digest(PILOT02) != limits_digest(PILOT01)
