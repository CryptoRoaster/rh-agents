"""A labelled synthetic pump.fun stream behind in-process WS and HTTP ports.

**Everything here is made up.** Keys, signatures, names and amounts are
derived from hashes of labels, the program events are encoded with the real
layouts, and every record this produces is stored `is_fixture=True` under an
observer run of mode FIXTURE. It exists so that the live code path — the
subscription, reconnect, backfill, budget, finality checks, scoring, outcomes
and the cockpit — runs end to end without a provider.

The timeline (seconds after the start, divided by `speed`):

- six launches A–F; A trades heavily, B a little, C never (an illiquid
  candidate), D completes its curve and migrates, F's two quote fields
  disagree and its first signature is later unknown to the cluster (a
  reorganisation suspect);
- a duplicate notification, a failed transaction and a malformed frame;
- the connection drops at 30 s; frames until 36 s are lost, including E's
  creation, and are recovered by the backfill (`getSignaturesForAddress`,
  first answered with HTTP 429, then `getTransaction`).
"""

import asyncio
import base64
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256, sha512
from typing import Any, Final

from src.solana.address import b58encode
from src.solana.layouts import (
    PUMP_AMM_MIGRATION,
    PUMP_COMPLETE,
    PUMP_CREATE,
    PUMP_TRADE,
    Enum,
    Prim,
    Spec,
    Struct,
    Vec,
    anchor_event_discriminator,
)
from src.solana.live.rpc import HttpReply, HttpTransportError
from src.solana.live.ws import WsClosed
from src.solana.programs import PUMP_FUN_PROGRAM, TOKEN_2022_PROGRAM, WRAPPED_SOL_MINT

LABEL: Final = "SYNTHETIC FIXTURE - made-up Solana-shaped data, never on any chain"
SOL: Final = 1_000_000_000
V_TOKEN, V_SOL, R_TOKEN, SUPPLY = 1_073_000_000_000_000, 30 * SOL, 793_100_000_000_000, 10**15
DISCONNECT_AT: Final = 30.0
RECONNECT_AFTER: Final = 36.0
BASE_SLOT: Final = 300_000_000


def key(label: str) -> str:
    return b58encode(sha256(f"synthetic-key:{label}".encode()).digest())


def signature(label: str) -> str:
    return b58encode(sha512(f"synthetic-sig:{label}".encode()).digest())


def encode(spec: Spec, value: Any) -> bytes:
    """Borsh encoding: the inverse of `src.solana.layouts.decode_struct`."""
    if isinstance(spec, Prim):
        sizes = {"u8": 1, "u16": 2, "u32": 4, "u64": 8, "i64": 8, "u128": 16}
        if spec.kind in sizes:
            return int(value).to_bytes(sizes[spec.kind], "little", signed=spec.kind == "i64")
        if spec.kind == "bool":
            return b"\x01" if value else b"\x00"
        if spec.kind == "pubkey":
            from src.solana.address import b58decode

            decoded: bytes = b58decode(value)
            return decoded
        data: bytes = str(value).encode()
        return len(data).to_bytes(4, "little") + data
    if isinstance(spec, Vec):
        return len(value).to_bytes(4, "little") + b"".join(encode(spec.item, v) for v in value)
    if isinstance(spec, Struct):
        return b"".join(encode(part, value[name]) for name, part in spec.fields)
    assert isinstance(spec, Enum)
    names = [name for name, _ in spec.variants]
    index = names.index(value["variant"])
    fields = spec.variants[index][1]
    return bytes([index]) + (encode(fields, value) if fields is not None else b"")


def _event(name: str, spec: Struct, value: dict[str, Any]) -> bytes:
    return anchor_event_discriminator(name) + encode(spec, value)


def _create(token: str, at: int, *, disagree: bool = False) -> bytes:
    return _event(
        "CreateEvent",
        PUMP_CREATE,
        {
            "name": f"Fixture {token}",
            "symbol": f"FX{token}",
            "uri": f"https://fixture.invalid/{token}.json",
            "mint": key(f"mint-{token}"),
            "bonding_curve": key(f"curve-{token}"),
            "user": key(f"creator-{token}"),
            "creator": key(f"creator-{token}"),
            "timestamp": at,
            "virtual_token_reserves": V_TOKEN,
            "virtual_sol_reserves": V_SOL,
            "real_token_reserves": R_TOKEN,
            "token_total_supply": SUPPLY,
            "token_program": TOKEN_2022_PROGRAM,
            "is_mayhem_mode": False,
            "is_cashback_enabled": False,
            "quote_mint": WRAPPED_SOL_MINT,
            "virtual_quote_reserves": V_SOL + (1 if disagree else 0),
            "creator_fee_bps": 30,
            "is_holder_reward": False,
            "depth": 1,
        },
    )


@dataclass
class _Curve:
    token: str
    v_token: int = V_TOKEN
    v_sol: int = V_SOL
    real_sol: int = 0

    def trade(self, trader: str, sol: int, at: int, *, buy: bool = True) -> bytes:
        product = self.v_token * self.v_sol
        if buy:
            tokens = self.v_token - product // (self.v_sol + sol)
            self.v_sol, self.v_token, self.real_sol = (
                self.v_sol + sol,
                self.v_token - tokens,
                self.real_sol + sol,
            )
        else:
            tokens = product // (self.v_sol - sol) - self.v_token
            self.v_sol, self.v_token, self.real_sol = (
                self.v_sol - sol,
                self.v_token + tokens,
                self.real_sol - sol,
            )
        zero = dict.fromkeys(
            (
                "total_unclaimed_tokens",
                "total_claimed_tokens",
                "current_sol_volume",
                "cashback_fee_basis_points",
                "cashback",
                "buyback_fee_basis_points",
                "buyback_fee",
                "holder_rewards_bps",
                "holder_rewards",
                "creator_fee_unclaimed",
                "quote_transfer_fee",
                "block0_fee",
            ),
            0,
        )
        return _event(
            "TradeEvent",
            PUMP_TRADE,
            {
                **zero,
                "mint": key(f"mint-{self.token}"),
                "sol_amount": sol,
                "token_amount": tokens,
                "is_buy": buy,
                "user": key(f"wallet-{trader}"),
                "timestamp": at,
                "virtual_sol_reserves": self.v_sol,
                "virtual_token_reserves": self.v_token,
                "real_sol_reserves": self.real_sol,
                "real_token_reserves": R_TOKEN,
                "fee_recipient": key("fee-recipient"),
                "fee_basis_points": 95,
                "fee": sol * 95 // 10_000,
                "creator": key(f"creator-{self.token}"),
                "creator_fee_basis_points": 30,
                "creator_fee": sol * 30 // 10_000,
                "track_volume": True,
                "last_update_timestamp": at,
                "ix_name": "buy" if buy else "sell",
                "mayhem_mode": False,
                "shareholders": [],
                "quote_mint": WRAPPED_SOL_MINT,
                "quote_amount": sol,
                "virtual_quote_reserves": self.v_sol,
                "real_quote_reserves": self.real_sol,
            },
        )


def _complete(token: str, at: int) -> bytes:
    return _event(
        "CompleteEvent",
        PUMP_COMPLETE,
        {
            "user": key("last-buyer"),
            "mint": key(f"mint-{token}"),
            "bonding_curve": key(f"curve-{token}"),
            "timestamp": at,
            "quote_mint": WRAPPED_SOL_MINT,
        },
    )


def _migrate(token: str, at: int) -> bytes:
    return _event(
        "CompletePumpAmmMigrationEvent",
        PUMP_AMM_MIGRATION,
        {
            "user": key("migrator"),
            "mint": key(f"mint-{token}"),
            "mint_amount": 206_900_000_000_000,
            "sol_amount": 85 * SOL,
            "pool_migration_fee": 15_000_000,
            "bonding_curve": key(f"curve-{token}"),
            "timestamp": at,
            "pool": key(f"pumpswap-pool-{token}"),
            "quote_mint": WRAPPED_SOL_MINT,
        },
    )


def _logs(payloads: list[bytes], *, failed: bool = False) -> list[str]:
    lines = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Program log: Instruction: fixture"]
    lines += ["Program data: " + base64.b64encode(payload).decode() for payload in payloads]
    if failed:
        lines.append(f"Program {PUMP_FUN_PROGRAM} failed: custom program error: 0x1770")
    else:
        lines.append(f"Program {PUMP_FUN_PROGRAM} success")
    return lines


@dataclass(frozen=True)
class Item:
    offset: float  # seconds after the start, already divided by speed
    label: str
    slot: int
    payloads: tuple[bytes, ...]
    failed: bool = False

    @property
    def signature(self) -> str:
        return signature(self.label)

    def notification(self) -> dict[str, Any]:
        return {
            "context": {"slot": self.slot},
            "value": {
                "signature": self.signature,
                "err": {"InstructionError": [0, {"Custom": 6000}]} if self.failed else None,
                "logs": _logs(list(self.payloads), failed=self.failed),
            },
        }

    def transaction(self, block_time: int) -> dict[str, Any]:
        fee_payer, program = key("fee-payer"), PUMP_FUN_PROGRAM
        return {
            "slot": self.slot,
            "blockTime": block_time,
            "transaction": {
                "signatures": [self.signature],
                "message": {
                    "accountKeys": [fee_payer, program],
                    "instructions": [
                        {"programIdIndex": 1, "accounts": [0], "data": b58encode(b"fixture!")}
                    ],
                },
            },
            "meta": {
                "err": {"InstructionError": [0, {"Custom": 6000}]} if self.failed else None,
                "logMessages": _logs(list(self.payloads), failed=self.failed),
                "innerInstructions": [],
                "loadedAddresses": {"writable": [], "readonly": []},
            },
        }


@dataclass
class Scenario:
    start: datetime
    speed: float
    items: list[Item] = field(default_factory=list)
    duplicate_of: str | None = None
    dropped_signature: str | None = None

    def timestamp(self, item: Item) -> int:
        return int((self.start + timedelta(seconds=item.offset)).timestamp())

    def lost(self) -> list[Item]:
        return [
            item
            for item in self.items
            if DISCONNECT_AT / self.speed <= item.offset < RECONNECT_AFTER / self.speed
        ]


def build_scenario(start: datetime, *, speed: float = 1.0) -> Scenario:
    if not 0.5 <= speed <= 20:
        raise ValueError("speed must be between 0.5 and 20")
    scenario = Scenario(start=start, speed=speed)
    raw: list[tuple[float, str, list[bytes], bool]] = []

    def at(seconds: float) -> int:
        return int((start + timedelta(seconds=seconds / speed)).timestamp())

    curves = {token: _Curve(token) for token in "ABCDEF"}
    created = {"A": 2, "B": 8, "C": 15, "D": 20, "E": 32, "F": 50}
    for token, second in created.items():
        raw.append(
            (second, f"create-{token}", [_create(token, at(second), disagree=token == "F")], False)
        )
    for index in range(25):  # A: busy and broad
        second = 4 + index * 8
        raw.append(
            (
                second,
                f"trade-A-{index}",
                [curves["A"].trade(f"a{index % 17}", SOL // 2, at(second))],
                False,
            )
        )
    for index, second in enumerate((12, 60, 140)):  # B: thin
        raw.append(
            (second, f"trade-B-{index}", [curves["B"].trade("b-whale", 3 * SOL, at(second))], False)
        )
    for index in range(10):  # D: runs to completion and migrates
        second = 22 + index * 5
        raw.append(
            (
                second,
                f"trade-D-{index}",
                [curves["D"].trade(f"d{index}", 9 * SOL, at(second))],
                False,
            )
        )
    raw.append((75, "complete-D", [_complete("D", at(75))], False))
    raw.append((80, "migrate-D", [_migrate("D", at(80))], False))
    for index, second in enumerate((33, 34, 45)):  # E: first trades partly inside the outage
        raw.append(
            (second, f"trade-E-{index}", [curves["E"].trade(f"e{index}", SOL, at(second))], False)
        )
    for index in range(4):  # F: some trading, low-quality evidence
        second = 55 + index * 10
        raw.append(
            (second, f"trade-F-{index}", [curves["F"].trade(f"f{index}", SOL, at(second))], False)
        )
    for index in range(6):  # A sells late: a drawdown to measure
        second = 210 + index * 6
        raw.append(
            (
                second,
                f"sell-A-{index}",
                [curves["A"].trade(f"a{index}", SOL // 3, at(second), buy=False)],
                False,
            )
        )
    raw.append((35, "failed-G", [_create("G", at(35))], True))  # inside the outage: listed with err
    raw.append((40, "failed-H", [_create("H", at(40))], True))  # delivered: skipped as failed
    raw.sort(key=lambda entry: entry[0])
    for position, (moment, label, payloads, failed) in enumerate(raw):
        scenario.items.append(
            Item(
                moment / speed,
                label,
                BASE_SLOT + int(moment * 2.5) + position % 2,
                tuple(payloads),
                failed,
            )
        )
    scenario.duplicate_of = signature("create-B")
    scenario.dropped_signature = signature("create-F")
    return scenario


class FixtureConnection:
    def __init__(self, port: "FixtureWsPort") -> None:
        self._port = port
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._closed = False
        self._subscription = port.connections

    async def send(self, text: str) -> None:
        request = json.loads(text)
        if request.get("method") != "logsSubscribe":
            raise WsClosed("unexpected request")
        await self._queue.put(
            json.dumps({"jsonrpc": "2.0", "result": self._subscription, "id": request["id"]})
        )

    async def recv(self) -> str:
        if self._closed:
            raise WsClosed("closed")
        if not self._queue.empty():
            return self._queue.get_nowait()
        return await self._port.next_frame(self._subscription)

    async def close(self) -> None:
        self._closed = True


class FixtureWsPort:
    """Delivers the scenario's notifications at their offsets; drops once."""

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
        self._next = 0
        self.connections = 0
        self._dropped = False
        self._extras: list[str] = []

    def elapsed(self) -> float:
        return 0.0 if self._origin is None else self._monotonic() - self._origin

    _elapsed = elapsed

    async def connect(self, url: str, *, timeout_seconds: float) -> FixtureConnection:
        del url, timeout_seconds
        if self._origin is None:
            self._origin = self._monotonic()
        reconnect = RECONNECT_AFTER / self.scenario.speed
        if self._dropped and self._elapsed() < reconnect:
            raise WsClosed("fixture outage")
        self.connections += 1
        if self._dropped:  # frames of the outage were never delivered to anyone
            while (
                self._next < len(self.scenario.items)
                and self.scenario.items[self._next].offset < reconnect
            ):
                self._next += 1
        return FixtureConnection(self)

    def _frame(self, subscription: int, result: dict[str, Any]) -> str:
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "logsNotification",
                "params": {"result": result, "subscription": subscription},
            }
        )

    async def next_frame(self, subscription: int) -> str:
        if self._extras:
            return self._extras.pop(0)
        items = self.scenario.items
        if self._next >= len(items):
            await self._sleep(3600)  # the synthetic stream has ended: stay quiet
            raise WsClosed("fixture stream ended")
        item = items[self._next]
        drop_at = DISCONNECT_AT / self.scenario.speed
        if not self._dropped and item.offset >= drop_at:
            wait = drop_at - self._elapsed()
            if wait > 0:
                await self._sleep(wait)
            self._dropped = True
            raise WsClosed("fixture disconnect")
        wait = item.offset - self._elapsed()
        if wait > 0:
            await self._sleep(wait)
        self._next += 1
        frame = self._frame(subscription, item.notification())
        if item.signature == self.scenario.duplicate_of:
            self._extras.append(frame)  # delivered twice
            self._extras.append("{not json")  # and a malformed frame
        return frame


class FixtureHttpPort:
    """Answers the three RPC methods from the scenario; the first list is a 429."""

    def __init__(self, scenario: Scenario, ws: FixtureWsPort) -> None:
        self.scenario, self.ws = scenario, ws
        self.calls: list[str] = []
        self._rate_limited = False
        self._by_signature = {item.signature: item for item in scenario.items}

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        del url, timeout_seconds
        request = json.loads(body)
        method, params = request["method"], request["params"]
        self.calls.append(method)
        if method == "getSignaturesForAddress":
            if not self._rate_limited:
                self._rate_limited = True
                return HttpReply(429, b"", {"Retry-After": "1"})
            result: Any = [
                {
                    "signature": item.signature,
                    "slot": item.slot,
                    "err": {"InstructionError": [0, {"Custom": 6000}]} if item.failed else None,
                    "confirmationStatus": "confirmed",
                }
                for item in reversed(self.scenario.lost())
                if item.offset <= self.ws.elapsed()
            ][: params[1]["limit"]]
        elif method == "getTransaction":
            item = self._by_signature.get(params[0])
            result = item.transaction(self.scenario.timestamp(item)) if item else None
        elif method == "getSignatureStatuses":
            result = {
                "context": {"slot": BASE_SLOT + 10_000},
                "value": [
                    None
                    if sig == self.scenario.dropped_signature or sig not in self._by_signature
                    else {
                        "slot": self._by_signature[sig].slot,
                        "confirmations": None,
                        "err": None,
                        "confirmationStatus": "finalized",
                    }
                    for sig in params[0]
                ],
            }
        else:
            raise HttpTransportError(f"fixture does not serve {method}")
        return HttpReply(
            200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
        )


__all__ = [
    "LABEL",
    "FixtureHttpPort",
    "FixtureWsPort",
    "Scenario",
    "build_scenario",
    "encode",
    "key",
    "signature",
]
