"""A labelled synthetic Helius for the depth collection, in process.

**Everything here is made up** (`LABEL`): keys, signatures, trades and
fundings are hashes of labels; no chain was read to build them. It extends
the discovery fixture (`pumpportal_fixture.HeliusFixturePort`) with the two
history methods the depth collection uses:

- `getSignaturesForAddress` on a launch's curve: its creation and the trades
  visible so far (newest first, `until` and `limit` honoured); on a creator:
  the creation and one funding transfer; on a funder: one funding transfer
  from a root wallet; on the root: a full page (a truncated history).
- `getTransaction` of a trade: a pump.fun transaction whose logs carry the
  `TradeEvent` (`Program data:`), encoded with the pinned layout; of a
  funding: a System transfer into an empty account.

Each launch trades on its own deterministic schedule; the curve the fixture
serves moves with the trades that are visible, so a quiet curve stays
unchanged and a busy one does not. Launch `P8` trades more than a page holds
at the test page size, so its windows are truncated.
"""

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Final

from src.solana.layouts import PUMP_TRADE, anchor_event_discriminator
from src.solana.live.fixture import encode, key, signature
from src.solana.live.pumpportal_fixture import (
    BASE_SLOT,
    SOL,
    HeliusFixturePort,
    Launch,
    PumpPortalFixturePort,
    Scenario,
    curve_account,
)
from src.solana.live.rpc import HttpReply
from src.solana.programs import PUMP_FUN_PROGRAM
from src.solana.wallets.simulated import (
    synthetic_key,
    synthetic_signature,
    transfer_transaction,
)

LABEL: Final = "SYNTHETIC FIXTURE - made-up depth trades and fundings, never on any chain"
START_TOKENS: Final = 1_073_000_000_000_000
START_QUOTE: Final = 30 * SOL
# Wallet-like (on-curve) synthetic keys: funders are wallets, never PDAs.
ROOT: Final = synthetic_key("depth-root")
EXCHANGE: Final = synthetic_key("depth-exchange")


def funder_of(label: str) -> str:
    return synthetic_key(f"depth-funder:{label}")


@dataclass(frozen=True)
class Trade:
    launch: str
    index: int
    offset: float
    buy: bool
    trader: str
    sol: int
    tokens: int
    virtual_quote: int
    virtual_tokens: int

    @property
    def signature(self) -> str:
        return signature(f"depth-trade:{self.launch}:{self.index}")


def trades_of(launch: Launch) -> list[Trade]:
    """The launch's trades, in chain order, with the reserves after each."""
    seed = int(hashlib.sha256(launch.label.encode()).hexdigest(), 16)
    count = 30 if launch.label == "P8" else 4 + seed % 9
    quote, tokens = START_QUOTE, START_TOKENS
    out = []
    for index in range(count):
        buy = index % 4 != 3
        if buy:
            sol = SOL // 2 * (1 + index % 3)
            amount = tokens * sol // (quote + sol)
            quote, tokens = quote + sol, tokens - amount
        else:
            amount = (START_TOKENS - tokens) // 3
            sol = quote * amount // (tokens + amount)
            quote, tokens = quote - sol, tokens + amount
        out.append(
            Trade(
                launch=launch.label,
                index=index,
                offset=launch.offset + 4 + 7 * index,
                buy=buy,
                trader=key(f"depth-trader:{launch.label}:{index % 3}"),
                sol=sol,
                tokens=amount,
                virtual_quote=quote,
                virtual_tokens=tokens,
            )
        )
    return out


def trade_event(trade: Trade, launch: Launch, at: int) -> bytes:
    fields: dict[str, Any] = {
        "mint": launch.mint,
        "sol_amount": trade.sol,
        "token_amount": trade.tokens,
        "is_buy": trade.buy,
        "user": trade.trader,
        "timestamp": at,
        "virtual_sol_reserves": trade.virtual_quote,
        "virtual_token_reserves": trade.virtual_tokens,
        "real_sol_reserves": trade.virtual_quote - START_QUOTE,
        "real_token_reserves": trade.virtual_tokens - 279_900_000_000_000,
        "fee_recipient": key("depth-fee"),
        "fee_basis_points": 95,
        "fee": trade.sol // 100,
        "creator": launch.creator,
        "creator_fee_basis_points": 5,
        "creator_fee": trade.sol // 2000,
        "track_volume": False,
        "total_unclaimed_tokens": 0,
        "total_claimed_tokens": 0,
        "current_sol_volume": 0,
        "last_update_timestamp": at,
        "ix_name": "buy" if trade.buy else "sell",
        "mayhem_mode": False,
        "cashback_fee_basis_points": 0,
        "cashback": 0,
        "buyback_fee_basis_points": 0,
        "buyback_fee": 0,
        "shareholders": [],
        "quote_mint": "1" * 32,
        "quote_amount": trade.sol,
        "virtual_quote_reserves": trade.virtual_quote,
        "real_quote_reserves": trade.virtual_quote - START_QUOTE,
        "holder_rewards_bps": 0,
        "holder_rewards": 0,
        "creator_fee_unclaimed": 0,
        "quote_transfer_fee": 0,
        "block0_fee": 0,
    }
    return anchor_event_discriminator("TradeEvent") + encode(PUMP_TRADE, fields)


class DepthHeliusFixturePort(HeliusFixturePort):
    """The discovery fixture's Helius plus the depth collection's history reads."""

    def __init__(self, scenario: Scenario, ws: PumpPortalFixturePort) -> None:
        super().__init__(scenario, ws)
        self.trades = {launch.label: trades_of(launch) for launch in scenario.launches}
        self.history_calls: list[str] = []

    def _launch_of(self, address: str) -> Launch | None:
        for launch in self.scenario.launches:
            if self._visible(launch) and address in (launch.curve, launch.mint, launch.creator):
                return launch
        return None

    def _visible_trades(self, launch: Launch) -> list[Trade]:
        now = self.ws.elapsed()
        return [trade for trade in self.trades[launch.label] if trade.offset <= now]

    def _account(self, address: str) -> dict[str, Any] | None:
        for launch in self.scenario.launches:
            if self._visible(launch) and address == launch.curve:
                visible = self._visible_trades(launch)
                if not visible:
                    return super()._account(address)
                last = visible[-1]
                return curve_account(
                    launch,
                    complete=launch.completes,
                    overrides={
                        "virtual_quote_reserves": last.virtual_quote,
                        "virtual_token_reserves": last.virtual_tokens,
                    },
                )
        return super()._account(address)

    def _time(self, offset: float) -> int:
        return int(self.scenario.start.timestamp() + offset)

    def _history(self, address: str) -> list[dict[str, Any]] | None:
        """Newest-first signature entries of an address the fixture knows."""
        for launch in self.scenario.launches:
            if not self._visible(launch):
                continue
            if address == launch.curve:
                entries = [
                    (trade.signature, BASE_SLOT + int(trade.offset * 10), trade.offset)
                    for trade in reversed(self._visible_trades(launch))
                ]
                entries.append((launch.signature, launch.slot, launch.offset))
                return [self._entry(*item) for item in entries]
            if address == launch.creator:
                return [
                    self._entry(launch.signature, launch.slot, launch.offset),
                    self._entry(
                        synthetic_signature(f"depth-fund-creator:{launch.label}"),
                        launch.slot - 50,
                        launch.offset - 5,
                    ),
                ]
            if address == funder_of(launch.label):
                return [
                    self._entry(
                        synthetic_signature(f"depth-fund-funder:{launch.label}"),
                        launch.slot - 100,
                        launch.offset - 10,
                    )
                ]
        if address == ROOT:
            return [
                self._entry(signature(f"depth-root:{index}"), BASE_SLOT - index, -20 - index)
                for index in range(1_000)
            ]
        return []

    def _entry(self, value: str, slot: int, offset: float) -> dict[str, Any]:
        return {
            "signature": value,
            "slot": slot,
            "err": None,
            "memo": None,
            "blockTime": self._time(offset),
            "confirmationStatus": "finalized",
        }

    def _transaction(self, value: str) -> dict[str, Any] | None:
        for launch in self.scenario.launches:
            if not self._visible(launch):
                continue
            if value == launch.signature:
                return self._create_transaction(launch)
            for trade in self._visible_trades(launch):
                if trade.signature == value:
                    return self._trade_transaction(trade, launch)
            if value == synthetic_signature(f"depth-fund-creator:{launch.label}"):
                return transfer_transaction(
                    f"depth-fund-creator:{launch.label}",
                    funder_of(launch.label),
                    launch.creator,
                    2 * SOL,
                    slot=launch.slot - 50,
                    target_empty=True,
                )
            if value == synthetic_signature(f"depth-fund-funder:{launch.label}"):
                # P1's funder was funded by the root (whose history is a full
                # page); every other funder by an exchange-like wallet.
                return transfer_transaction(
                    f"depth-fund-funder:{launch.label}",
                    ROOT if launch.label == "P1" else EXCHANGE,
                    funder_of(launch.label),
                    5 * SOL,
                    slot=launch.slot - 100,
                    target_empty=True,
                )
        return None

    def _create_transaction(self, launch: Launch) -> dict[str, Any]:
        """The creation as a full `json` transaction (no trade event in its logs)."""
        return {
            "slot": launch.slot,
            "blockTime": self._time(launch.offset) - 1,
            "version": "legacy",
            "meta": {
                "err": None,
                "fee": 5_000,
                "preBalances": [10 * SOL, 0, 0, 0, 1],
                "postBalances": [9 * SOL, 1, 1, 1, 1],
                "innerInstructions": [],
                "loadedAddresses": {"writable": [], "readonly": []},
                "preTokenBalances": [],
                "postTokenBalances": [],
                "logMessages": [
                    f"Program {PUMP_FUN_PROGRAM} invoke [1]",
                    "Program log: Instruction: Create",
                    f"Program {PUMP_FUN_PROGRAM} success",
                ],
            },
            "transaction": {
                "signatures": [launch.signature],
                "message": {
                    "header": {"numRequiredSignatures": 1},
                    "accountKeys": [
                        launch.creator,
                        launch.mint,
                        key("pp-mint-authority"),
                        launch.curve,
                        PUMP_FUN_PROGRAM,
                    ],
                    "instructions": [{"programIdIndex": 4, "accounts": [1, 2, 3, 0], "data": "3"}],
                },
            },
        }

    def _trade_transaction(self, trade: Trade, launch: Launch) -> dict[str, Any]:
        at = self._time(trade.offset)
        payload = trade_event(trade, launch, at)
        return {
            "slot": BASE_SLOT + int(trade.offset * 10),
            "blockTime": at,
            "version": "legacy",
            "meta": {
                "err": None,
                "fee": 5_000,
                "preBalances": [10 * SOL, 0, 0, 1],
                "postBalances": [10 * SOL, 0, 0, 1],
                "innerInstructions": [],
                "loadedAddresses": {"writable": [], "readonly": []},
                "preTokenBalances": [],
                "postTokenBalances": [],
                "logMessages": [
                    f"Program {PUMP_FUN_PROGRAM} invoke [1]",
                    "Program log: Instruction: " + ("Buy" if trade.buy else "Sell"),
                    "Program data: " + base64.b64encode(payload).decode(),
                    f"Program {PUMP_FUN_PROGRAM} success",
                ],
            },
            "transaction": {
                "signatures": [trade.signature],
                "message": {
                    "header": {"numRequiredSignatures": 1},
                    "accountKeys": [trade.trader, launch.mint, launch.curve, PUMP_FUN_PROGRAM],
                    "instructions": [{"programIdIndex": 3, "accounts": [0, 1, 2], "data": "3"}],
                },
            },
        }

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        request = json.loads(body)
        method, params = request["method"], request["params"]
        if method == "getSignaturesForAddress":
            self.calls.append(method)
            self.history_calls.append(params[0])
            options = params[1] if len(params) > 1 else {}
            entries = self._history(params[0]) or []
            until = options.get("until")
            if until is not None:
                cut = (
                    [entry["signature"] for entry in entries].index(until)
                    if any(entry["signature"] == until for entry in entries)
                    else len(entries)
                )
                entries = entries[:cut]
            result: Any = entries[: int(options.get("limit", 1_000))]
        elif method == "getTransaction" and (found := self._transaction(params[0])) is not None:
            self.calls.append(method)
            result = found
        else:
            return await super().post(url, body, timeout_seconds=timeout_seconds)
        return HttpReply(
            200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
        )


__all__ = [
    "EXCHANGE",
    "funder_of",
    "LABEL",
    "ROOT",
    "DepthHeliusFixturePort",
    "Trade",
    "trade_event",
    "trades_of",
]
