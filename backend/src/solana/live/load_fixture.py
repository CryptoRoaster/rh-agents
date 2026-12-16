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
- **Creation and versions** (optional, `pilot-load-fixture-v2`,
  RH-TRADE-FLOW-RECOVERY-01): the creation transaction carries the creator's
  first buy as a `TradeEvent` (`creation_trade`; PILOT03 decoded one in each
  of its 8 creation transactions), and a stated share of the market
  transactions is refused with JSON-RPC -32015 (`refused_share`, picked by a
  hash of the signature; PILOT03 got 14 of 27, LIVE05 150 of 413, LIVE04 69
  of 534). The refusal's message is Agave's wording for version 1. Both are
  ASSUMPTIONS for comparing rules, never a measurement. A request that asks
  for version 1 (`maxSupportedTransactionVersion: 1`, depth-runner-v4 since
  RH-TRANSACTION-VERSION-RECOVERY-01) gets those transactions as version-1
  answers instead (`served_v1`), shaped as RH_SOLANA_VERSION_PROBE_01 recorded
  them.

Nothing here is evidence about pump.fun. It exists to compare scheduler and
budget rules on one identical stream (SIMULATED), before any live run.
"""

import base64
import hashlib
import json
import math
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Final

from src.solana.live.depth_fixture import (
    START_QUOTE,
    START_TOKENS,
    DepthHeliusFixturePort,
    Trade,
    trade_event,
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
VERSION_V2: Final = "pilot-load-fixture-v2"
# Agave's message for JSON-RPC -32015 (`UnsupportedTransactionVersion(1)`).
REFUSED_V1_MESSAGE: Final = (
    "Transaction version (1) is not supported by the requesting client. Please try the "
    'request again with the following configuration parameter: "maxSupportedTransactionVersion": 1'
)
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
        creation_trade: bool = False,
        refused_share: float = 0.0,
    ) -> None:
        super().__init__(scenario, ws)
        if not 0.0 <= refused_share <= 1.0:
            raise ValueError("a refused share lies within 0..1")
        self.seed, self.creation_trade, self.refused_share = seed, creation_trade, refused_share
        self.refused: list[str] = []
        self.served_v1: list[str] = []
        self.trades = {launch.label: load_trades(launch, seed) for launch in scenario.launches}
        self._market = {trade.signature for trades in self.trades.values() for trade in trades}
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

    def creator_buy(self, launch: Launch) -> Trade:
        """The creator's first buy inside the creation (v2 only): 1 SOL at the start."""
        sol = SOL
        amount = START_TOKENS * sol // (START_QUOTE + sol)
        return Trade(
            launch=launch.label,
            index=-1,
            offset=launch.offset,
            buy=True,
            trader=launch.creator,
            sol=sol,
            tokens=amount,
            virtual_quote=START_QUOTE + sol,
            virtual_tokens=START_TOKENS - amount,
        )

    def _create_transaction(self, launch: Launch) -> dict[str, Any]:
        found = super()._create_transaction(launch)
        if not self.creation_trade:
            return found
        payload = trade_event(self.creator_buy(launch), launch, self._time(launch.offset) - 1)
        logs = found["meta"]["logMessages"]
        found["meta"]["logMessages"] = [
            *logs[:-1],
            "Program data: " + base64.b64encode(payload).decode(),
            logs[-1],
        ]
        return found

    def is_refused(self, value: str) -> bool:
        """A market transaction the fixture answers with -32015 (v2 only)."""
        return (
            self.refused_share > 0
            and value in self._market
            and _unit(self.seed, "version", value) < self.refused_share
        )

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        if self.delay_seconds and self._sleep is not None:
            await self._sleep(self.delay_seconds)
        request = json.loads(body)
        if request.get("method") == "getTransaction" and self.is_refused(request["params"][0]):
            options = request["params"][1] if len(request["params"]) > 1 else {}
            if int(options.get("maxSupportedTransactionVersion", -1)) >= 1:
                # Asked for version 1: the same transaction, as a version-1 answer
                # (no lookup tables, nothing loaded), as the probe recorded them.
                reply = await super().post(url, body, timeout_seconds=timeout_seconds)
                return self._as_version_one(reply, request["params"][0])
            self.calls.append("getTransaction")
            self.refused.append(request["params"][0])
            error = {"code": -32015, "message": REFUSED_V1_MESSAGE}
            return HttpReply(
                200,
                json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": error}).encode(),
            )
        return await super().post(url, body, timeout_seconds=timeout_seconds)

    def _as_version_one(self, reply: HttpReply, signature: str) -> HttpReply:
        answer = json.loads(reply.body)
        result = answer.get("result")
        if not isinstance(result, dict):
            return reply
        loaded = (result.get("meta") or {}).get("loadedAddresses") or {}
        if any(loaded.get(key) for key in loaded):
            return reply  # loads through a lookup table: not a version-1 transaction
        result["version"] = 1
        result.get("transaction", {}).get("message", {}).pop("addressTableLookups", None)
        self.served_v1.append(signature)
        return HttpReply(reply.status, json.dumps(answer).encode(), reply.headers)


__all__ = [
    "LABEL",
    "REFUSED_V1_MESSAGE",
    "VERSION_V2",
    "PILOT02_DISCOVERY_SECONDS",
    "PILOT02_LAUNCHES",
    "VERSION",
    "LoadHeliusFixturePort",
    "LoadPumpPortalPort",
    "activity",
    "build_load_scenario",
    "load_trades",
]
