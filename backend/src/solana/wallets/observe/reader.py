"""Single account reads for the observation: one reservation, one attempt, no retry."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

from src.solana.wallets.analysis import ProviderUnavailable
from src.solana.wallets.observe import policy
from src.solana.wallets.observe.budget import OPERATOR, DayGate

if TYPE_CHECKING:
    from src.solana.wallets.enrichseries import Controller

PORT_SECONDS: Final = 1_200  # then a new port with a fresh clock attestation
PORT_REQUESTS: Final = 100


class AccountPort(Protocol):
    @property
    def attempts(self) -> int: ...
    def arm(self, method: str) -> None: ...
    async def account_data(self, addresses: Sequence[str]) -> dict[str, Any]: ...
    async def token_largest_accounts(self, mint: str) -> dict[str, Any]: ...


class ReadFailed(RuntimeError):
    """A request was refused or not answered usably; the message is its code."""


class AnswerUnusable(ReadFailed):
    """The provider answered, but not with what was asked for. That says something
    about this request, not about the provider: whoever asked waits, nobody else."""


Closer = Callable[[], Awaitable[None]]


class Reader:
    """Every read goes through here. A failure pauses all reads (`RETRY_SECONDS`),
    except an `AnswerUnusable`: its caller has to put that request off."""

    def __init__(
        self,
        connect: Callable[[], Awaitable[tuple[AccountPort, Closer | None]]],
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._connect, self._monotonic = connect, monotonic
        self._port: AccountPort | None = None
        self._closer: Closer | None = None
        self._opened = 0.0
        self._requests = 0
        # The port takes one armed request at a time; both loops of the observation read.
        self._turn = asyncio.Lock()
        self.failures = 0
        self.paused_until = 0.0
        self.last_error: str | None = None

    def ready(self) -> bool:
        return self._monotonic() >= self.paused_until

    def _pause(self, code: str) -> None:
        wait = policy.RETRY_SECONDS[min(self.failures, len(policy.RETRY_SECONDS) - 1)]
        self.failures += 1
        self.last_error = code
        self.paused_until = self._monotonic() + wait
        self._port = None  # the next read opens a new one

    async def close(self) -> None:
        closer, self._closer, self._port = self._closer, None, None
        if closer is not None:
            with contextlib.suppress(Exception):
                await closer()

    async def _open(self) -> AccountPort:
        now = self._monotonic()
        if (
            self._port is None
            or now - self._opened >= PORT_SECONDS
            or self._requests >= PORT_REQUESTS
        ):
            await self.close()
            self._port, self._closer = await self._connect()
            self._opened, self._requests = now, 0
        return self._port

    async def _call(
        self,
        gate: DayGate,
        method: str,
        send: Callable[[AccountPort], Awaitable[Mapping[str, Any]]],
    ) -> Mapping[str, Any] | None:
        """The answer; None when the budget says not now; `ReadFailed` otherwise."""
        async with self._turn:
            if not self.ready():  # the read before this one failed
                raise ReadFailed(self.last_error or "PAUSED")
            return await self._send(gate, method, send)

    async def _send(
        self,
        gate: DayGate,
        method: str,
        send: Callable[[AccountPort], Awaitable[Mapping[str, Any]]],
    ) -> Mapping[str, Any] | None:
        try:
            port = await self._open()
        except Exception as error:  # noqa: BLE001 - nothing reserved, nothing sent
            self._pause(f"NOT_OPENED:{type(error).__name__}")
            raise ReadFailed(self.last_error) from None
        handle = await gate.reserve(method, 1)
        if handle is None:
            return None
        before = port.attempts
        self._requests += 1
        try:
            port.arm(method)
            answer = await send(port)
        except BaseException as error:
            sent = port.attempts != before
            code = str(getattr(error, "outcome", None) or type(error).__name__)
            await gate.settle(handle, sent=sent, outcome=code if sent else f"NOT_SENT:{code}")
            if not isinstance(error, Exception):
                raise
            if code == "SENT_ANSWER_REFUSED" and isinstance(error, ProviderUnavailable):
                self.last_error = str(error)[:60]
                raise AnswerUnusable(self.last_error) from None
            self._pause(code)
            raise ReadFailed(code) from None
        await gate.settle(handle, sent=True, outcome="OK")
        self.failures, self.last_error = 0, None
        return answer

    async def accounts(self, gate: DayGate, addresses: Sequence[str]) -> Mapping[str, Any] | None:
        """`{"slot", "by_address"}` of up to 100 accounts."""
        wanted = list(dict.fromkeys(addresses))
        answer = await self._call(gate, "getMultipleAccounts", lambda p: p.account_data(wanted))
        if answer is None:
            return None
        return {
            "slot": int(answer["slot"]),
            "by_address": dict(zip(wanted, answer["accounts"], strict=True)),
        }

    async def largest(self, gate: DayGate, mint: str) -> Mapping[str, Any] | None:
        return await self._call(
            gate, "getTokenLargestAccounts", lambda p: p.token_largest_accounts(mint)
        )


def helius_reader(controller: Controller, key_file: Path) -> Reader:
    """The live reader: the guarded transport, its own slow pace, an attested clock."""

    async def connect() -> tuple[AccountPort, Closer | None]:
        from src.solana.wallets import live
        from src.solana.wallets.helius import (
            STREAM_PILOT_METHODS,
            GuardedTransport,
            HeliusProviderPort,
            load_key,
        )
        from src.solana.wallets.pacing import Pace, SendPacer

        reading = await controller.read_clock()
        evidence = await live.host_clock_evidence(
            controller.budget_factory(),
            required=True,
            statement=live.ClockStatement(
                stated=reading.stated, source=reading.source, operator=OPERATOR
            ),
        )
        assert evidence is not None
        endpoint = load_key(key_file)
        live._quiet_transport_logs()
        from src.solana.live import net

        inner = net.HttpxPort()
        transport = GuardedTransport(
            inner,
            endpoint,
            host_clock_attested=True,
            attested_until=evidence["attested_until"],
            pacer=SendPacer(Pace(per_second=1, per_minute=30, min_interval=1.0)),
            methods=STREAM_PILOT_METHODS,
        )
        port = HeliusProviderPort(
            transport, endpoint, max_requests=PORT_REQUESTS, duration_seconds=PORT_SECONDS
        )
        return port, inner.aclose

    return Reader(connect)
