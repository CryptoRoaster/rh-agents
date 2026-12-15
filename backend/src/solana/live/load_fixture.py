"""A labelled synthetic stream at a pilot's launch rate (`pilot-load-fixture-v1`).

**Everything here is made up** (`LABEL`): launches, curves and trades are
hashes of labels and a fixed seed; no chain and no provider was read to build
them. It reuses the depth fixture's encoders (`depth_fixture`), so every trade
is a pump.fun transaction the real decoder reads, and every curve moves only
with the trades visible so far.

What it imitates, and from where (stated, not fitted to any outcome):

- **Arrival**: PILOT02 (2026-12-15) detected 391 launches in its 5 400 s
  discovery window, about one every 14 s. Arrivals here are exponential
  gaps with that mean, from the seed.
- **Activity**: most launches trade little; a few trade a lot, early. Three
  classes by a hash of the label: QUIET (70 %: 0–3 trades in the first
  minute), ACTIVE (22 %: 10–40 trades over ten minutes) and HOT (8 %: 60–240
  trades over twenty minutes, front-loaded). The shares are the order's
  premise, "do not examine every launch": they are a stress profile, never
  a claim about the market.
- **Delays** (optional): every Helius answer can be held back by a fixed
  number of seconds (`delay_seconds`), to see that time-critical work still
  meets its windows when answers are slow.

Nothing here is evidence about pump.fun. It exists to compare scheduler and
budget rules on one identical stream (SIMULATED), before any live run.
"""

import hashlib
import json
import math
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Final

from src.solana.live.depth_fixture import (
    START_QUOTE,
    START_TOKENS,
    DepthHeliusFixturePort,
    Trade,
)
from src.solana.live.fixture import key
from src.solana.live.pumpportal_fixture import (
    SOL,
    Launch,
    PumpPortalFixturePort,
    Scenario,
    new_token_message,
)
from src.solana.live.rpc import HttpReply

VERSION: Final = "pilot-load-fixture-v1"
LABEL: Final = "SYNTHETIC LOAD FIXTURE - made-up launches and trades, never on any chain"
PILOT02_LAUNCHES: Final = 391
PILOT02_DISCOVERY_SECONDS: Final = 5_400.0
SHARES: Final = (("QUIET", 70), ("ACTIVE", 22), ("HOT", 8))


def _unit(seed: str, *parts: object) -> float:
    digest = hashlib.sha256(":".join([seed, *map(str, parts)]).encode()).digest()
    return (int.from_bytes(digest[:8], "big") + 0.5) / 2**64


def activity(label: str, seed: str) -> str:
    point = _unit(seed, "class", label) * 100
    for name, share in SHARES:
        if point < share:
            return name
        point -= share
    return SHARES[-1][0]


def build_load_scenario(
    start: datetime,
    *,
    launches: int = PILOT02_LAUNCHES,
    discovery_seconds: float = PILOT02_DISCOVERY_SECONDS,
    seed: str = VERSION,
) -> Scenario:
    """`launches` arrivals with exponential gaps averaging the given rate."""
    mean = discovery_seconds / launches
    offset, out = 2.0, []
    for index in range(launches):
        out.append(Launch(f"L{index:04d}", round(offset, 3)))
        offset += -mean * math.log(_unit(seed, "gap", index))
        if offset >= discovery_seconds:
            break
    return Scenario(start, 1.0, tuple(out))


def load_trades(launch: Launch, seed: str = VERSION) -> list[Trade]:
    """The launch's trades in chain order, with the reserves after each."""
    kind = activity(launch.label, seed)
    pick = _unit(seed, "count", launch.label)
    if kind == "QUIET":
        count, span, power = int(pick * 4), 60.0, 1.0
    elif kind == "ACTIVE":
        count, span, power = 10 + int(pick * 31), 600.0, 1.5
    else:
        count, span, power = 60 + int(pick * 181), 1_200.0, 2.0
    quote, tokens = START_QUOTE, START_TOKENS
    out: list[Trade] = []
    for index in range(count):
        # Front-loaded: the k-th trade at span * (k/count)^power.
        at = launch.offset + 3 + span * ((index + 1) / (count + 1)) ** power
        buy = _unit(seed, "side", launch.label, index) < (0.7 if kind != "QUIET" else 0.5)
        if buy or tokens >= START_TOKENS:
            sol = SOL // 10 * (1 + int(_unit(seed, "size", launch.label, index) * 20))
            amount = tokens * sol // (quote + sol)
            quote, tokens = quote + sol, tokens - amount
            buy = True
        else:
            amount = (START_TOKENS - tokens) // 4
            sol = quote * amount // (tokens + amount)
            quote, tokens = quote - sol, tokens + amount
        out.append(
            Trade(
                launch=launch.label,
                index=index,
                offset=at,
                buy=buy,
                trader=key(f"load-trader:{launch.label}:{index % 17}"),
                sol=sol,
                tokens=amount,
                virtual_quote=quote,
                virtual_tokens=tokens,
            )
        )
    return out


class LoadPumpPortalPort(PumpPortalFixturePort):
    """The load scenario's creations only (one subscription ack, one drop at 20 s)."""

    def _frames(self) -> list[tuple[float, str]]:
        frames = [
            (0.1, json.dumps({"message": "Successfully subscribed to token creation events."}))
        ]
        frames += [
            (launch.offset, json.dumps(new_token_message(launch)))
            for launch in self.scenario.launches
        ]
        return sorted(frames, key=lambda frame: frame[0])


class LoadHeliusFixturePort(DepthHeliusFixturePort):
    """The depth fixture's Helius over the load scenario's trades, optionally slow."""

    def __init__(
        self,
        scenario: Scenario,
        ws: PumpPortalFixturePort,
        *,
        seed: str = VERSION,
        delay_seconds: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(scenario, ws)
        self.trades = {launch.label: load_trades(launch, seed) for launch in scenario.launches}
        self.by_label = {launch.label: launch for launch in scenario.launches}
        self._address = {
            address: launch
            for launch in scenario.launches
            for address in (launch.curve, launch.mint, launch.creator)
        }
        if delay_seconds and sleep is None:
            raise ValueError("a delay needs the run's sleep")
        self.delay_seconds, self._sleep = delay_seconds, sleep

    def _launch_of(self, address: str) -> Launch | None:
        launch = self._address.get(address)
        return launch if launch is not None and self._visible(launch) else None

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        if self.delay_seconds and self._sleep is not None:
            await self._sleep(self.delay_seconds)
        return await super().post(url, body, timeout_seconds=timeout_seconds)


__all__ = [
    "LABEL",
    "PILOT02_DISCOVERY_SECONDS",
    "PILOT02_LAUNCHES",
    "VERSION",
    "LoadHeliusFixturePort",
    "LoadPumpPortalPort",
    "activity",
    "build_load_scenario",
    "load_trades",
]
