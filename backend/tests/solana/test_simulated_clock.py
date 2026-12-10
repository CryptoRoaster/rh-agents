"""The simulated clock the observer tests run on: its own guarantees."""

import asyncio

from tests.solana.live_support import SimulatedClock


async def test_sleepers_wake_in_time_order_and_equal_times_keep_their_order():
    clock = SimulatedClock()
    woke: list[tuple[str, float]] = []

    async def sleeper(name: str, seconds: float) -> None:
        await clock.sleep(seconds)
        woke.append((name, clock.now))

    await asyncio.wait_for(
        asyncio.gather(sleeper("c", 30), sleeper("a", 10), sleeper("b1", 20), sleeper("b2", 20)),
        5,
    )
    assert woke == [("a", 10), ("b1", 20), ("b2", 20), ("c", 30)]


async def test_time_stands_still_while_a_session_is_open():
    clock = SimulatedClock()

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    class Factory:
        def __call__(self):
            return Session()

        def begin(self):
            return Session()

    sessions = clock.track(Factory())
    seen: list[float] = []

    async def worker() -> None:
        async with sessions.begin():
            for _ in range(20):
                await asyncio.sleep(0.001)  # real I/O stand-in: time must not move
                seen.append(clock.now)

    async def ticker() -> None:
        await clock.sleep(5)

    await asyncio.wait_for(asyncio.gather(worker(), ticker()), 5)
    assert set(seen) == {0.0} and clock.now == 5


async def test_two_clocks_in_one_loop_never_wait_for_each_other():
    first, second = SimulatedClock(), SimulatedClock()
    await asyncio.wait_for(asyncio.gather(first.sleep(3600), second.sleep(7200)), 5)
    assert (first.now, second.now) == (3600, 7200)


async def test_a_parked_clock_holds_time_until_resumed():
    clock = SimulatedClock()
    task = asyncio.create_task(clock.sleep(50))
    await asyncio.wait_for(clock.park_at(10), 5)
    assert clock.now == 0 and clock.pending == 1 and not task.done()
    other = SimulatedClock()  # a parked clock does not hold another one
    await asyncio.wait_for(other.sleep(1), 5)
    clock.resume()
    await asyncio.wait_for(task, 5)
    assert clock.now == 50 and clock.pending == 0
