"""Solana `logsSubscribe` over WebSocket, with bounded reconnects.

One subscription: `{"mentions": [program]}` at one commitment. Every received
frame is counted against the budget before it is parsed. A frame is either
the subscription's confirmation, a `logsNotification` for this subscription,
or something else (counted as unexpected and dropped). The subscription is
re-established after a close, a transport error or an idle stream (no frame
for `idle_timeout`): each re-establishment is a counted reconnect after a
capped backoff, and the `on_connected` callback learns it was one, so the
observer can backfill the gap. A stop request ends the loop at the next frame
or poll; nothing here retries past the budget.
"""

import asyncio
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Protocol

from src.solana.live.budget import Budget, BudgetExhausted

POLL_SECONDS: Final = 0.5


class WsClosed(Exception):
    """The connection ended (closed by either side or broken)."""


class WsHandshakeRefused(WsClosed):
    """The server answered the opening handshake with an HTTP status other
    than 101 (a redirect is one: it is never followed)."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP_{status}")
        self.status = status

    @property
    def redirect(self) -> bool:
        return 300 <= self.status < 400


class WsConnection(Protocol):
    async def send(self, text: str) -> None: ...

    async def recv(self) -> str: ...

    async def close(self) -> None: ...


class WsPort(Protocol):
    async def connect(self, url: str, *, timeout_seconds: float) -> WsConnection: ...


class WsState(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    SUBSCRIBED = "SUBSCRIBED"
    STOPPED = "STOPPED"


OnConnected = Callable[[bool], Awaitable[None]]
OnNotification = Callable[[Mapping[str, Any], datetime], Awaitable[None]]


class LogsSubscriber:
    def __init__(
        self,
        port: WsPort,
        url: str,
        budget: Budget,
        *,
        program: str,
        commitment: str,
        idle_timeout: float = 90.0,
        subscribe_timeout: float = 15.0,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._port, self._url, self.budget = port, url, budget
        self._program, self._commitment = program, commitment
        self._idle, self._subscribe_timeout = idle_timeout, subscribe_timeout
        self._wall, self._monotonic, self._sleep = wall, monotonic, sleep
        self.state = WsState.DISCONNECTED
        self.events: Counter[str] = Counter()
        self.subscription: int | None = None
        self._ever_subscribed = False

    def _request(self) -> str:
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "logsSubscribe",
                "params": [{"mentions": [self._program]}, {"commitment": self._commitment}],
            },
            separators=(",", ":"),
        )

    async def run(
        self, stop: asyncio.Event, on_connected: OnConnected, on_notification: OnNotification
    ) -> None:
        """Subscribe and deliver until `stop` is set; BudgetExhausted propagates."""
        first, attempt = True, 0
        try:
            while not stop.is_set():
                if not first:
                    self.budget.reconnect()
                    self.events["reconnect"] += 1
                    await self._sleep(self.budget.backoff_seconds(attempt))
                    if stop.is_set():
                        break
                first = False
                self.state = WsState.CONNECTING
                try:
                    delivered = await self._session(stop, on_connected, on_notification)
                except (WsClosed, TimeoutError, OSError) as error:
                    self.events[f"disconnect:{type(error).__name__}"] += 1
                    delivered = self.subscription is not None  # it was subscribed, then dropped
                self.state = WsState.DISCONNECTED
                self.subscription = None
                attempt = 0 if delivered else attempt + 1
        finally:
            self.state = WsState.STOPPED

    async def _session(
        self,
        stop: asyncio.Event,
        on_connected: OnConnected,
        on_notification: OnNotification,
    ) -> bool:
        """One connection. True once it was subscribed (resets the backoff)."""
        self.budget.ws_connection()
        connection = await self._port.connect(self._url, timeout_seconds=self._subscribe_timeout)
        try:
            await connection.send(self._request())
            self.subscription = await self._confirmation(connection)
            self.state = WsState.SUBSCRIBED
            self.events["subscribed"] += 1
            reconnected, self._ever_subscribed = self._ever_subscribed, True
            await on_connected(reconnected)
            last = self._monotonic()
            delivered = True
            while not stop.is_set():
                try:
                    frame = await asyncio.wait_for(connection.recv(), POLL_SECONDS)
                except TimeoutError:
                    if self._monotonic() - last > self._idle:
                        self.events["idle_timeout"] += 1
                        return delivered
                    continue
                last = self._monotonic()
                message = self._frame(frame)
                if message is None:
                    continue
                if message.get("method") != "logsNotification":
                    self.events["unexpected_frame"] += 1
                    continue
                params = message.get("params")
                if not isinstance(params, dict) or params.get("subscription") != self.subscription:
                    self.events["foreign_subscription"] += 1
                    continue
                result = params.get("result")
                if not isinstance(result, dict):
                    self.events["malformed_notification"] += 1
                    continue
                self.events["notification"] += 1
                await on_notification(result, self._wall())
            return delivered
        finally:
            try:
                await connection.close()
            except (WsClosed, OSError):
                self.events["close_error"] += 1

    async def _confirmation(self, connection: WsConnection) -> int:
        deadline = self._monotonic() + self._subscribe_timeout
        while True:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise TimeoutError("no subscription confirmation")
            frame = await asyncio.wait_for(connection.recv(), remaining)
            message = self._frame(frame)
            if message is None or message.get("id") != 1:
                continue
            if "error" in message:
                self.budget.provider_error("WS_SUBSCRIBE_REFUSED")
                raise WsClosed("subscription refused")
            result = message.get("result")
            if isinstance(result, int) and not isinstance(result, bool):
                return result
            raise WsClosed("malformed subscription confirmation")

    def _frame(self, frame: str | bytes) -> dict[str, Any] | None:
        size = len(frame.encode() if isinstance(frame, str) else frame)
        self.budget.ws_message(size, self._monotonic())
        try:
            message = json.loads(frame)
        except ValueError:
            self.events["frame_not_json"] += 1
            return None
        if not isinstance(message, dict):
            self.events["frame_not_object"] += 1
            return None
        return message


__all__ = [
    "BudgetExhausted",
    "LogsSubscriber",
    "WsClosed",
    "WsConnection",
    "WsPort",
    "WsState",
]
