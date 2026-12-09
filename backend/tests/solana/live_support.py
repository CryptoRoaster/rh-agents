"""Shared helpers for the Stage 02 live-path tests: clocks and scripted ports."""

import asyncio
import json
import time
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


class ScaledClock:
    """Real time sped up `factor` times, for multi-task observer runs."""

    def __init__(self, factor: float, start: datetime = START) -> None:
        self.factor, self.start = factor, start
        self._origin = time.monotonic()

    def monotonic(self) -> float:
        return (time.monotonic() - self._origin) * self.factor

    def wall(self) -> datetime:
        return self.start + timedelta(seconds=self.monotonic())

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds) / self.factor)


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
