"""What one connection can receive beyond its limit, and what the ledger makes of it.

The frame limit is off by default; the running discovery is unchanged. SYNTHETIC frames; the
only sockets are on this machine's loopback.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from typing import Any

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import serve

from src.solana.efficiency.scenarios import Setup
from src.solana.live.net import MAX_FRAME_BYTES, WebsocketsPort
from src.solana.live.ws import WsClosed
from src.solana.providerbudget.ledger import BudgetRefused, Consumer, SharedBudget
from src.solana.wallets import discovery as dc
from src.solana.wallets import watchpolicy
from src.solana.wallets.watchpolicy import WatchPolicy
from tests.solana.test_provider_budget import (  # noqa: F401
    Clock,
    _active,
    _counter,
    _ledger,
    _reserve,
    ledger_db,
)
from tests.solana.test_wallet_discovery import MINT, FakeLedger, FakePort, candidate, watcher
from tests.solana.test_wallet_intelligence import wallet_sessions  # noqa: F401
from tests.solana.test_watch_proofs import QuietConnection

LIMIT = 32_768
HARD = WatchPolicy("HARD", "with a frame limit", frame_bytes=LIMIT, margin_bytes=16_000)


class Frames(QuietConnection):
    """Confirms, then sends frames of the given sizes, over and over."""

    def __init__(self, sizes: list[int]) -> None:
        super().__init__([0.0])
        self.sizes, self.place, self.taken = sizes, 0, 0

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        size = self.sizes[self.place % len(self.sizes)]
        self.place += 1
        head = '{"jsonrpc":"2.0","id":9999,"result":"'
        self.taken += size
        return head + "x" * (size - len(head) - 2) + '"}'


# --------------------------------------------------------------------------- the reserve


def test_without_a_frame_limit_everything_stays_as_it_runs() -> None:
    assert watchpolicy.reserve_of(None) == 0
    assert watchpolicy.reserve_of(WatchPolicy("X", "x")) == 0
    assert watchpolicy.reserve_of(WatchPolicy("X", "x", margin_bytes=16_000)) == 16_000
    assert WatchPolicy("X", "x").frame_bytes == 0 and Setup().policy is None


def test_the_reserve_holds_the_frame_that_passes_the_limit_and_all_read_behind_it() -> None:
    most = 2 * (LIMIT + watchpolicy.FRAME_HEAD) + watchpolicy.SOCKET_READ + watchpolicy.CONTROL
    assert watchpolicy.reserve_of(HARD) == most > 16_000


@pytest.mark.parametrize(
    "sizes", [[552], [3_363], [LIMIT], [552] * 40 + [LIMIT], [100, LIMIT, 100]]
)
async def test_a_last_frame_of_the_largest_size_stays_below_the_reserved_bytes(
    wallet_sessions,  # noqa: F811
    sizes: list[int],
) -> None:
    await candidate(wallet_sessions, MINT)
    gate, port = FakeLedger(allow=1), FakePort([Frames(sizes)])
    run = watcher(wallet_sessions, port, gate, asyncio.Event())
    run.policy = HARD
    assert await run.session() == "SESSION_BYTES"
    ((received, _),) = gate.settled
    left = run.session_bytes - received
    # One more frame may have been read ahead, and the event loop may hold its reads.
    assert left >= LIMIT + watchpolicy.FRAME_HEAD + watchpolicy.SOCKET_READ
    assert port.frame_limit == LIMIT


async def test_a_connection_too_small_for_its_reserve_is_never_paid_for(
    wallet_sessions,  # noqa: F811
) -> None:
    """Smaller than what runs today (2 MB): with TLS more than that can be read ahead."""
    await candidate(wallet_sessions, MINT)
    gate, port = FakeLedger(allow=1), FakePort([])
    run = watcher(wallet_sessions, port, gate, asyncio.Event())
    for size in (500_000, 1_048_576):
        run.policy, run.session_bytes = HARD, size
        # Named and waited out like a failed connection; it ends no controller.
        assert await run.session() == "FRAME_LIMIT_NEEDS_MORE_BYTES"
    assert (gate.allow, gate.settled, port.opened) == (1, [], 0)


async def test_a_limit_that_cannot_be_set_is_never_paid_for(
    wallet_sessions,  # noqa: F811
) -> None:
    class Port(FakePort):
        def limited(self, max_frame_bytes: int) -> Any:
            return WebsocketsPort().limited(max_frame_bytes)

    await candidate(wallet_sessions, MINT)
    gate, port = FakeLedger(allow=1), Port([])
    run = watcher(wallet_sessions, port, gate, asyncio.Event())
    run.policy = replace(HARD, frame_bytes=MAX_FRAME_BYTES + 1)
    run.session_bytes = 8_000_000
    assert await run.session() == "FRAME_LIMIT_NOT_POSSIBLE"
    assert (gate.allow, gate.settled, port.opened) == (1, [], 0)


async def test_the_running_rule_can_be_passed_by_one_large_frame(
    wallet_sessions,  # noqa: F811
) -> None:
    """Reproduces the open point: a margin for usual frames is no bound."""
    await candidate(wallet_sessions, MINT)
    gate = FakeLedger(allow=1)
    run = watcher(
        wallet_sessions, FakePort([Frames([1_000_000, 983_000, 200_000])]), gate, asyncio.Event()
    )
    run.policy = WatchPolicy("SOFT", "a margin only", margin_bytes=16_000)
    await run.session()
    assert gate.settled[0][0] > run.session_bytes  # and is settled as received, not hidden


# ------------------------------------------------------------------ a real socket, loopback


async def _received(port: WebsocketsPort, send: Any) -> list[int]:
    got: list[int] = []
    async with serve(send, "127.0.0.1", 0, compression=None) as server:
        number = next(iter(server.sockets)).getsockname()[1]
        connection = await port.connect(f"ws://127.0.0.1:{number}/", timeout_seconds=5)
        try:
            while True:
                got.append(len(await asyncio.wait_for(connection.recv(), 5)))
        except Exception:  # noqa: BLE001 - that it ended is what is asked
            got.append(-1)

        finally:
            await connection.close()
    return got


@pytest.mark.parametrize("fragments", [1, 8])
async def test_a_larger_message_ends_the_connection_whole_or_in_fragments(fragments: int) -> None:
    async def send(ws: Any) -> None:
        await ws.send("a" * LIMIT)
        part = "b" * ((LIMIT + 8) // fragments)
        await ws.send(part if fragments == 1 else [part] * fragments)
        await ws.send("never read")
        await ws.wait_closed()

    # The sum of the fragments counts, and nothing of the message is handed on.
    assert await _received(WebsocketsPort().limited(LIMIT), send) == [LIMIT, -1]


async def test_a_connection_cut_within_a_message_gives_only_what_was_whole() -> None:
    async def send(ws: Any) -> None:
        await ws.send("a" * 100)

        async def parts() -> Any:
            yield "b" * 100
            ws.transport.abort()
            yield "c"

        await ws.send(parts())

    assert await _received(WebsocketsPort().limited(LIMIT), send) == [100, -1]


async def test_a_reader_that_does_not_ask_makes_the_sender_wait() -> None:
    """At most a frame is read ahead; the rest waits in the sockets and is not ours yet."""
    sent = [0]

    async def send(ws: Any) -> None:
        for _ in range(4_000):
            await ws.send("x" * 8_000)
            sent[0] += 1

    async with serve(send, "127.0.0.1", 0, compression=None) as server:
        number = next(iter(server.sockets)).getsockname()[1]
        connection = (
            await WebsocketsPort()
            .limited(LIMIT)
            .connect(f"ws://127.0.0.1:{number}/", timeout_seconds=5)
        )
        await connection.recv()
        await asyncio.sleep(0.3)
        inner = connection._inner if hasattr(connection, "_inner") else connection
        queue = getattr(getattr(inner, "recv_messages", None), "frames", None)
        if queue is not None:
            held = 8_000 * len(queue)
            assert 65_536 < held  # more than the one frame asked for ...
            assert held <= watchpolicy.SOCKET_READ + LIMIT  # ... and never more than reserved
        assert sent[0] < 4_000
        await connection.close()


async def test_a_refused_message_is_neither_read_to_its_end_nor_left_uncounted() -> None:
    """`websockets` alone reads on and drops: 5 MB came in and 40 KB were counted."""

    async def send(ws: Any) -> None:
        await ws.send("a" * 1_000)
        with contextlib.suppress(Exception):
            await ws.send("b" * 5_000_000)
        await ws.wait_closed()

    async with serve(send, "127.0.0.1", 0, compression=None, max_size=None) as server:
        number = next(iter(server.sockets)).getsockname()[1]
        connection = (
            await WebsocketsPort()
            .limited(LIMIT)
            .connect(f"ws://127.0.0.1:{number}/", timeout_seconds=5)
        )
        assert len(await connection.recv()) == 1_000
        with pytest.raises(WsClosed):
            await connection.recv()
        await asyncio.sleep(0.3)
        taken = connection.taken_bytes
        await connection.close()
    assert taken is not None and 1_000 < taken <= watchpolicy.SOCKET_READ + LIMIT
    assert connection.taken_bytes == taken


async def test_closing_takes_nothing_more_from_a_sender_in_full_flood() -> None:
    async def send(ws: Any) -> None:
        with contextlib.suppress(Exception):
            while True:
                await ws.send("x" * 8_000)

    async with serve(send, "127.0.0.1", 0, compression=None) as server:
        number = next(iter(server.sockets)).getsockname()[1]
        url = f"ws://127.0.0.1:{number}/"
        connection = await WebsocketsPort().limited(LIMIT).connect(url, timeout_seconds=5)
        counted = len(await connection.recv())
        await asyncio.sleep(0.2)
        await asyncio.wait_for(connection.close(), 2)
        assert connection.taken_bytes is not None
        assert connection.taken_bytes - counted <= watchpolicy.SOCKET_READ + LIMIT
        ordinary = await WebsocketsPort().connect(url, timeout_seconds=5)
        assert ordinary.taken_bytes is None  # the running way is the library's own, uncounted
        assert type(ordinary._inner) is ClientConnection
        await ordinary.close()


async def test_what_was_refused_is_settled(wallet_sessions) -> None:  # noqa: F811
    class Counting(Frames):
        taken_bytes = 0

        async def recv(self) -> str:
            text = await super().recv()
            self.taken_bytes += len(text)
            if self.place > 3:
                self.taken_bytes += 200_000  # arrived, and nobody was given it
                raise ConnectionError("too big")
            return text

    await candidate(wallet_sessions, MINT)
    gate, connection = FakeLedger(allow=1), Counting([1_000])
    run = watcher(wallet_sessions, FakePort([connection]), gate, asyncio.Event())
    run.policy = HARD
    await run.session()
    assert gate.settled[0][0] == connection.taken_bytes > 200_000


def test_a_limited_port_never_allows_more_than_the_ordinary_one() -> None:
    assert WebsocketsPort().limited(LIMIT)._max_queue == 1
    assert WebsocketsPort()._max_queue == 16 and WebsocketsPort()._max_frame == MAX_FRAME_BYTES
    with pytest.raises(ValueError, match="max_frame_bytes"):
        WebsocketsPort().limited(MAX_FRAME_BYTES + 1)


# ------------------------------------------------------------------------------ the ledger


async def test_one_use_is_settled_once_however_often_it_is_told(ledger_db) -> None:  # noqa: F811
    sessions, budget = await _ledger(ledger_db, Clock())
    await _active(budget)
    held = await _reserve(budget, 11, consumer=Consumer.DISCOVERY)
    told = await asyncio.gather(
        *(budget.settle(held.id, sent=True, outcome="SESSION_BYTES", billed=9) for _ in range(5)),
        return_exceptions=True,
    )
    assert {str(x) for x in told if not isinstance(x, Exception)} == {"SETTLED"}
    assert await budget.settle(held.id, sent=False, outcome="NOT_SENT") == "SETTLED"
    day = await _counter(sessions, "DAY", "2026-12-08")
    assert (day.reserved_used, day.requests, day.released) == (11, 1, 0)


async def test_reserved_credits_are_nobody_elses_until_settled_and_after(
    ledger_db,  # noqa: F811
) -> None:
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, credit_limit=25)
    held = await _reserve(budget, 11)
    await _reserve(budget, 11)
    with pytest.raises(BudgetRefused):
        await _reserve(budget, 11)  # 33 of 25
    # Billed less than reserved: the rest is not given back, so no reconnect lives on it.
    await budget.settle(held.id, sent=True, outcome="DISCONNECTED", billed=2)
    with pytest.raises(BudgetRefused):
        await _reserve(budget, 11)
    restarted = SharedBudget(sessions, ledger_id=budget.ledger_id, clock_source=clock)
    with pytest.raises(BudgetRefused):  # nor a restart
        await _reserve(restarted, 11)


async def test_a_connection_over_midnight_counts_on_the_day_it_was_reserved(
    ledger_db,  # noqa: F811
) -> None:
    clock = Clock()
    sessions, budget = await _ledger(ledger_db, clock)
    await _active(budget, max_duration_seconds=86_400)
    held = await _reserve(budget, 11)
    first = clock().date()
    clock.move(hours=24 - clock().hour)
    assert clock().date() > first
    await budget.settle(held.id, sent=True, outcome="SESSION_BYTES", billed=11)
    await _reserve(budget, 7)
    assert (await _counter(sessions, "DAY", str(first))).reserved_used == 11
    # The new day begins with its own: nothing of the old one is carried into it.
    assert (await _counter(sessions, "DAY", str(clock().date()))).reserved_used == 7


def test_the_ledger_counts_whole_steps_of_the_price() -> None:
    """One per connection and two per started 0.1 MB, as measured: a byte more is a step."""
    for size in (0, 1, 99_999, 100_000, 100_001, 500_000):
        assert dc.estimated_credits(size) <= dc.estimated_credits(size + 1)
    assert dc.estimated_credits(500_000) == 11
