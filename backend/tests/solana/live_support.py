"""Shared helpers for the Stage 02 live-path tests: clocks and scripted ports."""

import asyncio
import heapq
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from src.solana.live.rpc import HttpReply, HttpTransportError
from src.solana.live.ws import WsClosed

START = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


class ManualClock:
    """Virtual time that only moves when a sleep is awaited (single-task tests)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> datetime:
        return START + timedelta(seconds=self.now)

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)


class SimulatedClock:
    """Virtual time for multi-task observer runs, independent of machine speed.

    Time stands still while anything can still run: a task on the event loop's
    ready queue, or a database session that is open (its I/O is in flight).
    Only when every task waits on this clock or on an event does time jump to
    the earliest pending `sleep`, and that one sleeper wakes; equal wake times
    keep their order. A run therefore processes exactly the same frames before
    its deadline on a fast laptop and on a loaded CI runner.

    Wrap the session factory the code under test uses with `track()`, so that
    database work holds the clock. Reading the ready queue (`loop._ready`)
    relies on CPython's asyncio event loop, which these tests run on.

    One real-time timer remains in the code under test: the subscriber polls
    `recv` with a 0.5 s real timeout. If a step holds the clock longer than
    that, the poll cancels and repeats the pending sleep. No frame is lost
    (the fixtures only advance after a sleep returns), but two wake-ups due at
    the same virtual moment may then swap order. The assertions here depend
    on counts and stored rows, not on that order.
    """

    def __init__(self, start: datetime = START) -> None:
        self.start, self.now = start, 0.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = 0
        self._busy = 0
        self._scheduled = False
        self._limit: float | None = None
        self._parked: asyncio.Event | None = None

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> datetime:
        return self.start + timedelta(seconds=self.now)

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        wake: asyncio.Future[None] = loop.create_future()
        self._order += 1
        heapq.heappush(self._sleepers, (self.now + seconds, self._order, wake))
        self._schedule(loop)
        try:
            await wake
        except BaseException:
            wake.cancel()  # a cancelled sleeper never moves time
            self._schedule(loop)
            raise

    async def park_at(self, moment: float) -> None:
        """Run until every task waits and the next wake-up lies after `moment`.

        Time then stays parked: no session is open and nothing is runnable, so
        a task cancelled now dies between two steps, like a killed process.
        """
        self._limit = moment
        self._parked = asyncio.Event()
        self._schedule(asyncio.get_running_loop())
        await self._parked.wait()

    def resume(self) -> None:
        """Let time run on after `park_at`."""
        self._limit = self._parked = None
        self._schedule(asyncio.get_running_loop())

    def track(self, sessions: Any) -> "_TrackedSessions":
        return _TrackedSessions(self, sessions)

    def _hold(self) -> None:
        self._busy += 1

    def _release(self) -> None:
        self._busy -= 1
        self._schedule(asyncio.get_running_loop())

    def _schedule(self, loop: asyncio.AbstractEventLoop) -> None:
        if not self._scheduled:
            self._scheduled = True
            loop.call_soon(self._advance, loop)

    def _advance(self, loop: asyncio.AbstractEventLoop) -> None:
        self._scheduled = False
        while self._sleepers and self._sleepers[0][2].done():
            heapq.heappop(self._sleepers)  # cancelled while waiting
        if self._busy:
            return  # the session's close calls again
        if _runnable(loop):
            self._schedule(loop)  # let everything runnable run first
            return
        if self._limit is not None and (not self._sleepers or self._sleepers[0][0] > self._limit):
            assert self._parked is not None
            self._parked.set()  # stays parked: time never passes the limit
            return
        if not self._sleepers:
            return  # the next sleep calls again
        moment, _, wake = heapq.heappop(self._sleepers)
        self.now = max(self.now, moment)
        wake.set_result(None)
        self._schedule(loop)

    @property
    def pending(self) -> int:
        """Sleeps still waiting on this clock (a finished run leaves none)."""
        return sum(not wake.done() for _, _, wake in self._sleepers)


def _runnable(loop: asyncio.AbstractEventLoop) -> bool:
    """Is anything but a clock's own advance step ready to run?

    Two clocks in one loop (a test running several observers one after the
    other) must not see each other's advance step as work, or both would wait
    for the other forever.
    """
    for handle in loop._ready:  # type: ignore[attr-defined]
        callback = getattr(handle, "_callback", None)
        if handle.cancelled() or getattr(callback, "__func__", None) is SimulatedClock._advance:
            continue
        return True
    return False


class _TrackedSessions:
    """An `async_sessionmaker` whose sessions hold a SimulatedClock while open."""

    def __init__(self, clock: SimulatedClock, sessions: Any) -> None:
        self._clock, self._sessions = clock, sessions

    def __call__(self) -> "_Held":
        return _Held(self._clock, self._sessions())

    def begin(self) -> "_Held":
        return _Held(self._clock, self._sessions.begin())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sessions, name)


class _Held:
    def __init__(self, clock: SimulatedClock, context: Any) -> None:
        self._clock, self._context = clock, context

    async def __aenter__(self) -> Any:
        self._clock._hold()
        try:
            return await self._context.__aenter__()
        except BaseException:
            self._clock._release()
            raise

    async def __aexit__(self, *exc: Any) -> Any:
        try:
            return await self._context.__aexit__(*exc)
        finally:
            self._clock._release()


@dataclass
class ScriptedHttp:
    """Answers in order: an HttpReply, an exception, or a JSON-RPC result."""

    script: list[Any]
    requests: list[dict[str, Any]] = field(default_factory=list)

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        self.requests.append(request)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, HttpReply):
            return step
        return HttpReply(
            200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": step}).encode()
        )


def transport_error() -> HttpTransportError:
    return HttpTransportError("ConnectError")


class ScriptedConnection:
    def __init__(self, frames: Iterable[Any], subscription: int = 7) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []
        self.closed = False
        self.subscription = subscription

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if not self.frames:
            raise WsClosed("script ended")
        frame = self.frames.pop(0)
        if isinstance(frame, BaseException):
            raise frame
        if frame == "SUBSCRIBED":
            return json.dumps({"jsonrpc": "2.0", "result": self.subscription, "id": 1})
        if isinstance(frame, dict) and "method" not in frame:
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "logsNotification",
                    "params": {"result": frame, "subscription": self.subscription},
                }
            )
        return frame if isinstance(frame, str) else json.dumps(frame)

    async def close(self) -> None:
        self.closed = True


class ScriptedWs:
    def __init__(self, connections: list[Any]) -> None:
        self.connections = connections
        self.opened: list[ScriptedConnection] = []

    async def connect(self, url: str, *, timeout_seconds: float) -> ScriptedConnection:
        if not self.connections:
            raise WsClosed("no more connections")
        item = self.connections.pop(0)
        if isinstance(item, BaseException):
            raise item
        self.opened.append(item)
        return item  # type: ignore[no-any-return]
