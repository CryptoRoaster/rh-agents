"""A labelled synthetic PumpPortal stream and a synthetic Helius, in process.

**Everything here is made up.** Keys, signatures, names and amounts are
hashes of labels; the account data is encoded with the documented layouts
(SPL mint, Token-2022 TLV, pump.fun `BondingCurve`, SPL token account). It
exists so that the cost-optimised discovery path — the two free PumpPortal
subscriptions, claims, reconnect, selective Helius enrichment, the provider
ledger, finality, scoring, point-sample outcomes and the cockpit — runs end
to end without any provider. Every record is stored `is_fixture=True`.

The timeline (seconds after the start, divided by `speed`):

- launches P1–P8 arrive one by one; P2 is delivered twice (a duplicate);
  P3's mint is Token-2022 with a TransferHook extension; P4's curve is a
  custom-quote curve; P5's signature is unknown to the cluster (a dropped
  `processed` claim) and its accounts are never found; P6 completes its curve;
- a migration claim for P6, an acknowledgement, a non-JSON frame, an
  unexpected `buy` message (only metered subscriptions send trades: counted,
  never stored), a foreign-pool creation and an oversized label;
- the connection drops at 20 s and comes back after the reconnect pause; the
  launch sent during the outage (P7) is lost — recorded as a gap, never
  recovered (PumpPortal has no replay), which is the honest coverage limit.

The synthetic Helius answers `getMultipleAccounts`, `getSignatureStatuses`,
`getTokenLargestAccounts` and `getTransaction`; any other method fails.
"""

import asyncio
import base64
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from src.solana.accounts import (
    BONDING_CURVE_DISCRIMINATOR,
    BONDING_CURVE_FIELDS,
    BONDING_CURVE_SEED,
    PDA_MARKER,
)
from src.solana.address import b58decode, b58encode
from src.solana.live.fixture import key, signature
from src.solana.live.pumpportal import ALLOWED_METHODS
from src.solana.live.rpc import HttpReply, HttpTransportError
from src.solana.live.ws import WsClosed
from src.solana.programs import PUMP_FUN_PROGRAM, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM

LABEL: Final = "SYNTHETIC FIXTURE - made-up PumpPortal/Helius-shaped data, never on any chain"
SOL: Final = 1_000_000_000
SUPPLY: Final = 10**15
DISCONNECT_AT: Final = 20.0
BASE_SLOT: Final = 310_000_000
CUSTOM_QUOTE: Final = key("pp-custom-quote")


def curve_of(mint: str) -> str:
    """A curve address derived from `mint` with the pump.fun seeds (bump 255).

    Synthetic: no canonical-bump search, which recognition does not need.
    Real claims must name the curve derived from their mint, so the fixture
    does too.
    """
    return b58encode(
        hashlib.sha256(
            BONDING_CURVE_SEED
            + b58decode(mint)
            + bytes([255])
            + b58decode(PUMP_FUN_PROGRAM)
            + PDA_MARKER
        ).digest()
    )


@dataclass(frozen=True)
class Launch:
    label: str
    offset: float
    token_2022: bool = False
    custom_quote: bool = False
    dropped: bool = False
    completes: bool = False

    @property
    def mint(self) -> str:
        return key(f"pp-mint:{self.label}")

    @property
    def curve(self) -> str:
        return curve_of(self.mint)

    @property
    def creator(self) -> str:
        return key(f"pp-creator:{self.label}")

    @property
    def signature(self) -> str:
        return signature(f"pp-create:{self.label}")

    @property
    def slot(self) -> int:
        return BASE_SLOT + int(self.offset * 10)


@dataclass
class Scenario:
    start: datetime
    speed: float
    launches: tuple[Launch, ...]

    def by_signature(self, value: str) -> Launch | None:
        return next((item for item in self.launches if item.signature == value), None)


def build_scenario(start: datetime, *, speed: float = 1.0) -> Scenario:
    if speed <= 0:
        raise ValueError("speed must be positive")
    plain = (
        Launch("P1", 2),
        Launch("P2", 5),
        Launch("P3", 8, token_2022=True),
        Launch("P4", 11, custom_quote=True),
        Launch("P5", 14, dropped=True),
        Launch("P6", 17, completes=True),
        Launch("P7", 21),  # during the outage: lost
        Launch("P8", 30),
    )
    return Scenario(
        start,
        speed,
        tuple(
            Launch(i.label, i.offset / speed, i.token_2022, i.custom_quote, i.dropped, i.completes)
            for i in plain
        ),
    )


def new_token_message(launch: Launch) -> dict[str, Any]:
    return {
        "signature": launch.signature,
        "mint": launch.mint,
        "traderPublicKey": launch.creator,
        "txType": "create",
        "initialBuy": 35_000_000.5,
        "solAmount": 1.0,
        "bondingCurveKey": launch.curve,
        "vTokensInBondingCurve": 1_038_000_000,
        "vSolInBondingCurve": 31.0,
        "marketCapSol": 29.86,
        "name": f"Synthetic {launch.label}",
        "symbol": launch.label,
        "uri": f"https://fixture.invalid/{launch.label}.json",
        "pool": "pump",
    }


class PumpPortalFixtureConnection:
    def __init__(self, port: "PumpPortalFixturePort") -> None:
        self._port = port
        self._closed = False
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        request = json.loads(text)
        method = request.get("method")
        self._port.sent.append(str(method))
        if method not in ALLOWED_METHODS:
            raise WsClosed(f"fixture refuses {method}")  # the real ban is worse

    async def recv(self) -> str:
        if self._closed:
            raise WsClosed("closed")
        return await self._port.next_frame()

    async def close(self) -> None:
        self._closed = True


class PumpPortalFixturePort:
    """Delivers the scenario's messages at their offsets; drops the line once."""

    def __init__(
        self,
        scenario: Scenario,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.scenario = scenario
        self._monotonic, self._sleep = monotonic, sleep
        self._origin: float | None = None
        self.connections = 0
        self.sent: list[str] = []
        self.urls: list[str] = []
        self._dropped = False
        self._queue = self._frames()

    def elapsed(self) -> float:
        return 0.0 if self._origin is None else self._monotonic() - self._origin

    def _frames(self) -> list[tuple[float, str]]:
        speed = self.scenario.speed
        frames: list[tuple[float, str]] = [
            (
                0.1 / speed,
                json.dumps({"message": "Successfully subscribed to token creation events."}),
            )
        ]
        for launch in self.scenario.launches:
            frames.append((launch.offset, json.dumps(new_token_message(launch))))
            if launch.label == "P2":
                frames.append((launch.offset + 0.1 / speed, json.dumps(new_token_message(launch))))
        p6 = next(item for item in self.scenario.launches if item.label == "P6")
        frames += [
            (
                18.0 / speed,
                json.dumps(
                    {
                        "signature": signature("pp-migrate:P6"),
                        "mint": p6.mint,
                        "txType": "migrate",
                        "pool": "pump-amm",
                    }
                ),
            ),
            (18.5 / speed, "{not json"),
            (
                19.0 / speed,
                json.dumps(
                    {
                        "signature": signature("pp-buy"),
                        "mint": p6.mint,
                        "txType": "buy",
                        "solAmount": 0.5,
                    }
                ),
            ),
            (
                19.5 / speed,
                json.dumps(
                    {
                        **new_token_message(p6),
                        "signature": signature("pp-foreign"),
                        "mint": key("pp-foreign-mint"),
                        "pool": "bonk",
                    }
                ),
            ),
            (
                31.0 / speed,
                json.dumps(
                    {
                        **new_token_message(p6),
                        "symbol": "PLONG",
                        "signature": signature("pp-long"),
                        "mint": key("pp-long-mint"),
                        "bondingCurveKey": curve_of(key("pp-long-mint")),
                        "name": "x" * 600,
                    }
                ),
            ),
        ]
        frames.sort(key=lambda frame: frame[0])
        return frames

    async def connect(self, url: str, *, timeout_seconds: float) -> PumpPortalFixtureConnection:
        del timeout_seconds
        self.urls.append(url)
        if self._origin is None:
            self._origin = self._monotonic()
        self.connections += 1
        if self._dropped:
            outage_end = self.elapsed()
            # frames of the outage were never delivered to anyone: PumpPortal has no replay
            while self._queue and self._queue[0][0] < outage_end:
                self._queue.pop(0)
        return PumpPortalFixtureConnection(self)

    async def next_frame(self) -> str:
        if not self._queue:
            await self._sleep(3600)
            raise WsClosed("fixture stream ended")
        offset, frame = self._queue[0]
        drop_at = DISCONNECT_AT / self.scenario.speed
        if not self._dropped and offset >= drop_at:
            wait = drop_at - self.elapsed()
            if wait > 0:
                await self._sleep(wait)
            self._dropped = True
            raise WsClosed("fixture disconnect")
        wait = offset - self.elapsed()
        if wait > 0:
            await self._sleep(wait)
        self._queue.pop(0)
        return frame


# --- synthetic Helius --------------------------------------------------------------


def mint_account(launch: Launch) -> dict[str, Any]:
    base = (
        (0).to_bytes(4, "little")
        + bytes(32)
        + SUPPLY.to_bytes(8, "little")
        + bytes([6, 1])
        + (0).to_bytes(4, "little")
        + bytes(32)
    )
    owner = SPL_TOKEN_PROGRAM
    if launch.token_2022:
        owner = TOKEN_2022_PROGRAM
        hook = (14).to_bytes(2, "little") + (64).to_bytes(2, "little") + bytes(64)
        pointer = (18).to_bytes(2, "little") + (64).to_bytes(2, "little") + bytes(64)
        base = base + bytes(165 - len(base)) + bytes([1]) + pointer + hook
    return _account(base, owner)


def curve_account(
    launch: Launch, *, complete: bool, overrides: dict[str, Any] | None = None
) -> dict[str, Any]:
    values: dict[str, Any] = {
        "virtual_token_reserves": 1_038_000_000_000_000,
        "virtual_quote_reserves": 31 * SOL,
        "real_token_reserves": 758_100_000_000_000,
        "real_quote_reserves": 1 * SOL,
        "token_total_supply": SUPPLY,
        "complete": complete,
        "creator": launch.creator,
        "quote_mint": CUSTOM_QUOTE if launch.custom_quote else "1" * 32,
        "created_at_slot": launch.slot,
        **(overrides or {}),
    }
    data = bytearray(BONDING_CURVE_DISCRIMINATOR)
    for name, kind in BONDING_CURVE_FIELDS:
        value = values.get(name, 0 if kind != "pubkey" else "1" * 32)
        if kind == "u64":
            data += int(value).to_bytes(8, "little")
        elif kind == "u8":
            data += int(value).to_bytes(1, "little")
        elif kind == "bool":
            data += b"\x01" if value else b"\x00"
        else:
            data += b58decode(str(value))
    return _account(bytes(data), PUMP_FUN_PROGRAM)


def token_account(mint: str, owner: str, amount: int) -> dict[str, Any]:
    data = b58decode(mint) + b58decode(owner) + amount.to_bytes(8, "little") + bytes(165 - 72)
    return _account(data, SPL_TOKEN_PROGRAM)


def _account(data: bytes, owner: str) -> dict[str, Any]:
    return {
        "data": [base64.b64encode(data).decode(), "base64"],
        "owner": owner,
        "lamports": 1_461_600,
        "executable": False,
        "rentEpoch": 18446744073709551615,
    }


class HeliusFixturePort:
    """Answers the four enrichment methods from the scenario."""

    def __init__(self, scenario: Scenario, ws: PumpPortalFixturePort) -> None:
        self.scenario, self.ws = scenario, ws
        self.calls: list[str] = []
        self._holders: dict[str, tuple[str, str, int]] = {}

    def _visible(self, launch: Launch) -> bool:
        return not launch.dropped and launch.offset <= self.ws.elapsed()

    def _account(self, address: str) -> dict[str, Any] | None:
        for launch in self.scenario.launches:
            if not self._visible(launch):
                continue
            if address == launch.mint:
                return mint_account(launch)
            if address == launch.curve:
                return curve_account(launch, complete=launch.completes)
        held = self._holders.get(address)
        if held is not None:
            return token_account(*held)
        return None

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        del url, timeout_seconds
        request = json.loads(body)
        method, params = request["method"], request["params"]
        self.calls.append(method)
        context = {"slot": BASE_SLOT + 1_000 + int(self.ws.elapsed() * 10)}
        if method == "getMultipleAccounts":
            result: Any = {"context": context, "value": [self._account(a) for a in params[0]]}
        elif method == "getSignatureStatuses":
            values = []
            for value in params[0]:
                launch = self.scenario.by_signature(value)
                values.append(
                    None
                    if launch is None or not self._visible(launch)
                    else {
                        "slot": launch.slot,
                        "confirmations": None,
                        "err": None,
                        "confirmationStatus": "finalized",
                    }
                )
            result = {"context": context, "value": values}
        elif method == "getTokenLargestAccounts":
            mint = params[0]
            launch = next((i for i in self.scenario.launches if i.mint == mint), None)
            if launch is None:
                result = {"context": context, "value": []}
            else:
                rows = [
                    (key(f"pp-ata:{launch.label}:curve"), launch.curve, 758_100_000_000_000),
                    (key(f"pp-ata:{launch.label}:creator"), launch.creator, 35_000_000_000_000),
                    (key(f"pp-ata:{launch.label}:w1"), key("pp-wallet-1"), 20_000_000_000_000),
                ]
                for address, owner, amount in rows:
                    self._holders[address] = (mint, owner, amount)
                result = {
                    "context": context,
                    "value": [
                        {
                            "address": address,
                            "amount": str(amount),
                            "decimals": 6,
                            "uiAmountString": str(amount / 10**6),
                        }
                        for address, _, amount in rows
                    ],
                }
        elif method == "getTransaction":
            launch = self.scenario.by_signature(params[0])
            result = (
                None
                if launch is None or not self._visible(launch)
                else {
                    "slot": launch.slot,
                    "blockTime": int(self.scenario.start.timestamp() + launch.offset) - 1,
                    "meta": {"err": None},
                    "transaction": {
                        "message": {
                            "accountKeys": [
                                key("pp-creator"),
                                launch.mint,
                                key("pp-mint-authority"),
                                launch.curve,
                                PUMP_FUN_PROGRAM,
                            ],
                            # create_v2 (Token-2022) or create: mint, mint
                            # authority, bonding curve as its first accounts.
                            "instructions": [
                                {
                                    "programIdIndex": 4,
                                    "accounts": [1, 2, 3, 0],
                                    "data": b58encode(
                                        bytes([214, 144, 76, 236, 95, 139, 49, 180])
                                        if launch.token_2022
                                        else bytes([24, 30, 200, 40, 5, 28, 7, 119])
                                    ),
                                }
                            ],
                        }
                    },
                }
            )
        else:
            raise HttpTransportError(f"fixture does not serve {method}")
        return HttpReply(
            200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
        )


__all__ = [
    "LABEL",
    "HeliusFixturePort",
    "Launch",
    "PumpPortalFixturePort",
    "Scenario",
    "build_scenario",
    "curve_account",
    "curve_of",
    "mint_account",
    "new_token_message",
    "token_account",
]
