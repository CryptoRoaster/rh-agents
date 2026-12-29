"""The continuous signal observation: its own process, beside every capture.

It holds no subscription, no reservation and no lock a capture uses, and no
capture knows it. If it dies, they go on; if a database is away, it waits with a
bounded pause and resumes from its checkpoints. It ends when the activation is
revoked, a STOP file appears or it is asked to.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy.exc import DBAPIError, TimeoutError

from src.solana.signals import operate, runner

KEY: Final = "service"
LOCK_KEY: Final = runner.LOCK_KEY  # the same one: a pass by hand and the service never overlap
BACKOFF: Final = (5.0, 15.0, 60.0, 300.0)
HEARTBEAT_STALE: Final = timedelta(minutes=5)
BEAT_SECONDS: Final = 30.0
# What passes by itself. Anything else is a fault of this code: named and retried slowly.
TRANSIENT: Final = (DBAPIError, TimeoutError, OSError)

STATES: Final[dict[str, str]] = {
    "RUNNING": "Beobachtung läuft",
    "RECOVERING": "Wiederherstellung nach einer Störung",
    "NOT_ACTIVATED": "Nicht freigegeben",
    "POLICY_CHANGED": "Freigabe gilt für ein anderes Regelwerk",
    "STOPPED": "Angehalten",
    "NOT_RESPONDING": "Kein aktuelles Lebenszeichen",
}


def health(value: dict[str, Any] | None, activation: str, now: datetime) -> str:
    """What the display may claim: a running service has a recent heartbeat."""
    if not value:
        return "NOT_ACTIVATED" if activation != "ACTIVE" else "NOT_RESPONDING"
    state = str(value.get("state"))
    beat = value.get("heartbeat_at")
    alive = beat is not None and now - datetime.fromisoformat(beat) <= HEARTBEAT_STALE
    if state in ("RUNNING", "RECOVERING"):
        return state if alive else "NOT_RESPONDING"
    return state if activation == "ACTIVE" else activation


class Service:
    def __init__(
        self,
        store: runner.Sessions,
        source: runner.Sessions,
        *,
        stop: asyncio.Event,
        clock: Callable[[], datetime],
        stop_file: Path | None = None,
        interval: float = operate.INTERVAL_SECONDS,
        backoff: tuple[float, ...] = BACKOFF,
    ) -> None:
        self.store, self.source, self.stop, self.clock = store, source, stop, clock
        self.stop_file, self.interval, self.backoff = stop_file, interval, backoff
        self.failures = 0
        self.started_at = clock()
        self.last_ok: datetime | None = None
        self.last_error: str | None = None

    async def _beat(self, state: str, **more: Any) -> None:
        now = self.clock()
        value = {
            "state": state,
            "heartbeat_at": now,
            "started_at": self.started_at,
            "pid": os.getpid(),
            "last_ok_at": self.last_ok,
            "failures": self.failures,
            "last_error": self.last_error,
            "policy": operate.POLICY,
            **more,
        }
        async with self.store.begin() as session:
            await runner.set_state(session, KEY, value, now)

    def _halted(self) -> bool:
        return self.stop.is_set() or (self.stop_file is not None and self.stop_file.exists())

    async def _wait(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stop.wait(), seconds)

    async def _beating(self) -> None:
        """A long pass is alive too."""
        while True:
            await asyncio.sleep(BEAT_SECONDS)
            with contextlib.suppress(Exception):
                await self._beat("RUNNING")

    async def cycle(self, held: Callable[[], Awaitable[None]]) -> runner.Report:
        beating = asyncio.create_task(self._beating())
        try:
            return await runner.run(
                self.store,
                self.source,
                now=self.clock(),
                max_mints=operate.CYCLE_MARKETS,
                budget_seconds=operate.CYCLE_SECONDS,
                alive=held,
            )
        finally:
            beating.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beating

    async def run(self) -> str:
        """Until stopped or revoked; returns why it ended. The lock comes first, and it is
        taken again whenever its connection was lost."""
        while True:
            try:
                async with runner.single(self.store, LOCK_KEY) as held:
                    end = await self._serve(held)
            except runner.Refused as error:
                if str(error) == "ALREADY_RUNNING":
                    return "DUPLICATE"  # the other one keeps its own heartbeat
                return str(error)
            except Exception as error:
                await self._wait(await self._failed(error))
                end = None
            if end is not None:
                return end
            if self._halted():
                with contextlib.suppress(Exception):
                    await self._beat("STOPPED")
                return "STOPPED"

    async def _failed(self, error: Exception) -> float:
        self.failures += 1
        kind = "TRANSIENT" if isinstance(error, TRANSIENT) else "DEFECT"
        self.last_error = f"{kind}:{type(error).__name__}"
        wait = self.backoff[min(self.failures, len(self.backoff)) - 1]
        if kind == "DEFECT":
            wait = self.backoff[-1]
        with contextlib.suppress(Exception):  # the store may be what is away
            await self._beat("RECOVERING", next_attempt_in=wait)
        return wait

    async def _serve(self, held: Callable[[], Awaitable[None]]) -> str:
        while True:
            if self._halted():
                await self._beat("STOPPED")
                return "STOPPED"
            async with self.store() as session:
                permitted = operate.state_of(await operate.activation(session))
            if permitted != "ACTIVE":
                await self._beat(permitted)
                return permitted
            await held()
            await self._beat("RUNNING")
            report = await self.cycle(held)
            self.failures, self.last_error, self.last_ok = 0, None, self.clock()
            await self._beat("RUNNING", last_run=report.as_dict())
            if report.state != "TIME_BUDGET":  # with work left, go on at once
                await self._wait(self.interval)
