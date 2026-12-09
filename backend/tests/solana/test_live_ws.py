"""logsSubscribe: subscription, delivery, counting, reconnect, idle, stop."""

import asyncio
import json

import pytest

from src.solana.live.budget import Budget, BudgetExhausted, BudgetLimits
from src.solana.live.ws import LogsSubscriber, WsClosed, WsState
from src.solana.programs import PUMP_FUN_PROGRAM
from tests.solana.live_support import ManualClock, ScriptedConnection, ScriptedWs

NOTE = {"context": {"slot": 5}, "value": {"signature": "s", "err": None, "logs": []}}


def subscriber(ws: ScriptedWs, **limits: int) -> tuple[LogsSubscriber, ManualClock]:
    clock = ManualClock()
    budget = Budget(BudgetLimits(**limits))
    return (
        LogsSubscriber(
            ws,
            "wss://ws.example.invalid/?api-key=secret",
            budget,
            program=PUMP_FUN_PROGRAM,
            commitment="confirmed",
            idle_timeout=1_000_000,
            wall=clock.wall,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        ),
        clock,
    )


class Recorder:
    def __init__(self, stop: asyncio.Event, after: int) -> None:
        self.stop, self.after = stop, after
        self.connected: list[bool] = []
        self.notes: list[dict] = []

    async def on_connected(self, reconnected: bool) -> None:
        self.connected.append(reconnected)

    async def on_notification(self, result, received_at) -> None:
        self.notes.append(result)
        if len(self.notes) >= self.after:
            self.stop.set()


async def test_subscribes_to_one_program_and_delivers_notifications():
    connection = ScriptedConnection(["SUBSCRIBED", NOTE, NOTE])
    sub, _ = subscriber(ScriptedWs([connection]))
    stop = asyncio.Event()
    recorder = Recorder(stop, after=2)
    await sub.run(stop, recorder.on_connected, recorder.on_notification)
    request = json.loads(connection.sent[0])
    assert request["method"] == "logsSubscribe"
    assert request["params"] == [{"mentions": [PUMP_FUN_PROGRAM]}, {"commitment": "confirmed"}]
    assert recorder.connected == [False] and len(recorder.notes) == 2
    assert sub.state == WsState.STOPPED and connection.closed
    counters = sub.budget.counters()
    assert counters.ws_messages == 3 and counters.ws_bytes > 0 and counters.ws_connections == 1


async def test_foreign_malformed_and_unexpected_frames_are_counted_and_dropped():
    foreign = {
        "jsonrpc": "2.0",
        "method": "logsNotification",
        "params": {"subscription": 99, "result": NOTE},
    }
    connection = ScriptedConnection(
        [
            "SUBSCRIBED",
            "{oops",
            "[1]",
            foreign,
            {"jsonrpc": "2.0", "method": "slotNotification"},
            NOTE,
        ]
    )
    sub, _ = subscriber(ScriptedWs([connection]))
    stop = asyncio.Event()
    recorder = Recorder(stop, after=1)
    await sub.run(stop, recorder.on_connected, recorder.on_notification)
    assert recorder.notes == [NOTE]
    assert sub.events["frame_not_json"] == 1 and sub.events["frame_not_object"] == 1
    assert sub.events["foreign_subscription"] == 1 and sub.events["unexpected_frame"] == 1


async def test_a_dropped_connection_reconnects_with_backoff_and_says_so():
    first = ScriptedConnection(["SUBSCRIBED", NOTE, WsClosed("reset")])
    second = ScriptedConnection(["SUBSCRIBED", NOTE], subscription=8)
    sub, clock = subscriber(ScriptedWs([first, OSError("refused"), second]))
    stop = asyncio.Event()
    recorder = Recorder(stop, after=2)
    await sub.run(stop, recorder.on_connected, recorder.on_notification)
    assert recorder.connected == [False, True]  # the second subscription is a reconnect
    assert sub.budget.counters().reconnects == 2
    assert clock.slept == [0.5, 1.0]  # backoff grows while connecting fails
    assert sub.events["disconnect:OSError"] == 1


async def test_reconnects_are_budgeted_and_the_budget_ends_the_loop():
    sub, _ = subscriber(ScriptedWs([OSError("down")] * 10), max_reconnects=2)
    stop = asyncio.Event()
    recorder = Recorder(stop, after=1)
    with pytest.raises(BudgetExhausted, match="RECONNECTS_EXHAUSTED"):
        await sub.run(stop, recorder.on_connected, recorder.on_notification)
    assert sub.state == WsState.STOPPED


async def test_a_refused_subscription_is_a_provider_error_and_a_reconnect():
    refused = ScriptedConnection([json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -1}})])
    sub, _ = subscriber(ScriptedWs([refused, ScriptedConnection(["SUBSCRIBED", NOTE])]))
    stop = asyncio.Event()
    recorder = Recorder(stop, after=1)
    await sub.run(stop, recorder.on_connected, recorder.on_notification)
    assert sub.budget.counters().provider_errors == {"WS_SUBSCRIBE_REFUSED": 1}
    assert recorder.connected == [False]


async def test_an_idle_stream_is_reconnected():
    class Silent(ScriptedConnection):
        async def recv(self) -> str:
            if self.frames:
                return await super().recv()
            await asyncio.sleep(3600)
            raise AssertionError

    clock = ManualClock()
    ticks = iter(range(10**6))  # every reading of the clock is one second later
    sub = LogsSubscriber(
        ScriptedWs([Silent(["SUBSCRIBED"]), ScriptedConnection(["SUBSCRIBED", NOTE])]),
        "wss://x.invalid",
        Budget(BudgetLimits()),
        program=PUMP_FUN_PROGRAM,
        commitment="confirmed",
        idle_timeout=0.5,
        wall=clock.wall,
        monotonic=lambda: float(next(ticks)),
        sleep=clock.sleep,
    )
    stop = asyncio.Event()
    recorder = Recorder(stop, after=1)
    await asyncio.wait_for(sub.run(stop, recorder.on_connected, recorder.on_notification), 10)
    assert sub.events["idle_timeout"] == 1 and recorder.connected == [False, True]


async def test_a_stop_request_ends_the_loop_without_another_connection():
    ws = ScriptedWs([ScriptedConnection(["SUBSCRIBED", NOTE, NOTE, NOTE])])
    sub, _ = subscriber(ws)
    stop = asyncio.Event()
    recorder = Recorder(stop, after=1)
    await sub.run(stop, recorder.on_connected, recorder.on_notification)
    assert len(recorder.notes) == 1 and sub.budget.counters().reconnects == 0
