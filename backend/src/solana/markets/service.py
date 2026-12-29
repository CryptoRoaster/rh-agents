"""The continuous Market Intelligence: its own process, beside the wallet controller.

It holds no reservation, no subscription and no lock any capture uses, and the
controller does not know it. If it dies, the capture goes on; if the database
is away, it waits with a bounded pause and resumes from its checkpoints. It ends
by itself when the operator revokes the activation or a STOP file appears.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, TimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import directory, integration, operate, runner, segments, store

KEY: Final = "service"
LOCK_KEY: Final = runner.LOCK_KEY + 1  # one service at a time, held for its whole life
BACKOFF: Final = (5, 15, 60, 300)
SEGMENTS_EVERY: Final = timedelta(hours=1)
HEARTBEAT_STALE: Final = timedelta(minutes=5)
# What passes by itself. Anything else is a fault of this code: named, counted, retried slowly.
TRANSIENT: Final = (OperationalError, InterfaceError, DBAPIError, TimeoutError, OSError)

STATES: Final[dict[str, str]] = {
    "RUNNING": "Auswertung läuft",
    "RECOVERING": "Wiederherstellung nach einer Störung",
    "NOT_ACTIVATED": "Nicht freigegeben",
    "POLICY_CHANGED": "Freigabe gilt für ein anderes Regelwerk",
    "STOPPED": "Angehalten",
}


def classify(error: BaseException) -> str:
    return "TRANSIENT" if isinstance(error, TRANSIENT) else "DEFECT"


class Service:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        stop: asyncio.Event,
        clock: Callable[[], datetime],
        port_factory: directory.PortFactory | None = None,
        stop_file: Path | None = None,
        interval: float = operate.INTERVAL_SECONDS,
        backoff: tuple[float, ...] = BACKOFF,
    ) -> None:
        self.sessions, self.stop, self.clock = sessions, stop, clock
        self.port_factory, self.stop_file = port_factory, stop_file
        self.interval, self.backoff = interval, backoff
        self.failures = 0
        self.started_at = clock()
        self.last_ok: datetime | None = None
        self.last_error: str | None = None

    async def _beat(self, state: str, **more: Any) -> None:
        now = self.clock()
        async with self.sessions.begin() as session:
            await store.set_state(
                session,
                KEY,
                {
                    "state": state,
                    "heartbeat_at": now.isoformat(),
                    "started_at": self.started_at.isoformat(),
                    "pid": os.getpid(),
                    "last_ok_at": None if self.last_ok is None else self.last_ok.isoformat(),
                    "failures": self.failures,
                    "last_error": self.last_error,
                    "policy": operate.POLICY,
                    **more,
                },
                now,
            )

    async def _permitted(self) -> str:
        async with self.sessions() as session:
            return operate.state_of(await operate.activation(session), "service")

    async def cycle(self) -> dict[str, Any]:
        """One round. The directory comes first and fails alone; what it stored is
        evaluated in the same round."""
        found = await directory.cycle(
            self.sessions, self.port_factory, clock=self.clock, halted=self._halted
        )
        now = self.clock()
        report = await runner.run(
            self.sessions,
            now=now,
            max_markets=operate.CYCLE_MARKETS,
            time_budget_seconds=operate.CYCLE_SECONDS,
            trigger="SERVICE",
        )
        async with self.sessions() as session:
            known = await store.get_state(session, segments.KEY)
        if known is None or now - datetime.fromisoformat(known["at"]) >= SEGMENTS_EVERY:
            result = await segments.compute(self.sessions, now=now)
            async with self.sessions.begin() as session:
                await store.set_state(session, segments.KEY, result, now)
            await integration.note_wallets(self.sessions, now=now)
        return {"directory": found, "run": report.as_dict()}

    def _halted(self) -> bool:
        return self.stop.is_set() or (self.stop_file is not None and self.stop_file.exists())

    async def _wait(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stop.wait(), seconds)

    async def run(self) -> str:
        """Until stopped or revoked; returns why it ended. The lock comes first: a second
        service sends no request and evaluates nothing. Losing its connection loses the
        lock, so it is taken again before anything else happens."""
        while True:
            try:
                async with runner.single(self.sessions, LOCK_KEY) as held:
                    end = await self._serve(held)
            except runner.AlreadyRunning:
                return "DUPLICATE"  # the other one keeps its own heartbeat
            except Exception as error:
                await self._wait(await self._failed(error))
                end = None
            if end is not None:
                return end
            if self._halted():
                return "STOPPED"

    async def _failed(self, error: Exception) -> float:
        self.failures += 1
        self.last_error = f"{classify(error)}:{type(error).__name__}"
        wait = self.backoff[min(self.failures, len(self.backoff)) - 1]
        with contextlib.suppress(Exception):
            await self._beat("RECOVERING", retry_in_seconds=wait)
        return wait

    async def _serve(self, held: Callable[[], Awaitable[None]]) -> str:
        end = "STOPPED"
        while not self._halted():
            await held()  # outside the try: without the lock this loop ends
            try:
                permitted = await self._permitted()
                if permitted != "ACTIVE":
                    end = permitted
                    break
                report = await self.cycle()
                self.failures, self.last_error = 0, None
                self.last_ok = self.clock()
                await self._beat("RUNNING", last_cycle=report)
                wait = self.interval
            except runner.AlreadyRunning:
                wait = self.backoff[0]  # an operator's `sync` is at work: next round
            except Exception as error:
                wait = await self._failed(error)
            await self._wait(wait)
        with contextlib.suppress(Exception):
            await self._beat(end if end in STATES else "STOPPED")
        return end
