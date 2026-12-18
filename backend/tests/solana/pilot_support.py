"""SYNTHETIC curves for the stream paper pilot tests: made-up, labelled, never on any chain.

A `Curve` emits pump.fun TradeEvents (the real layout) that chain on their
reserves, as the `logsNotification` a `logsSubscribe` delivers and as the
`getTransaction` answer a control read returns, both for the same signature.
"""

import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from src.solana.layouts import PUMP_TRADE, anchor_event_discriminator
from src.solana.live import pilotfeed as pf
from src.solana.live.fixture import encode, key, signature
from src.solana.programs import PUMP_FUN_PROGRAM
from tests.solana.fixture_builder import get_transaction
from tests.solana.test_trade_stream import START, _account, _curve_of

T0 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC)
LABEL = "SYNTHETIC - made-up pump.fun-shaped data, never on any chain"
REAL_TOKEN_OFFSET = 279_900_000_000_000


def trade_payload(
    pre: tuple[int, int],
    *,
    mint: str,
    buy: bool,
    amount: int,
    trader: str,
    at: datetime,
    mayhem: bool = False,
) -> tuple[bytes, tuple[int, int]]:
    """One TradeEvent on `pre` (virtual SOL, virtual token): BUY spends
    `amount` lamports into the curve, SELL sells `amount` raw tokens."""
    vs, vt = pre
    if buy:
        sol = amount
        tokens = vt * (sol - 1) // (vs + sol - 1)
        post = (vs + sol, vt - tokens)
    else:
        tokens = amount
        sol = vs * tokens // (vt + tokens)
        post = (vs - sol, vt + tokens)
    fields = {
        "mint": mint,
        "sol_amount": sol,
        "token_amount": tokens,
        "is_buy": buy,
        "user": key(trader),
        "timestamp": int(at.timestamp()),
        "virtual_sol_reserves": post[0],
        "virtual_token_reserves": post[1],
        "real_sol_reserves": post[0] - START[0],
        "real_token_reserves": post[1] - REAL_TOKEN_OFFSET,
        "fee_recipient": key("pilot-fee"),
        "fee_basis_points": 95,
        "fee": -(-sol * 95 // 10_000),
        "creator": key("pilot-creator"),
        "creator_fee_basis_points": 30,
        "creator_fee": -(-sol * 30 // 10_000),
        "track_volume": False,
        "total_unclaimed_tokens": 0,
        "total_claimed_tokens": 0,
        "current_sol_volume": 0,
        "last_update_timestamp": 0,
        "ix_name": "buy" if buy else "sell",
        "mayhem_mode": mayhem,
        "cashback_fee_basis_points": 0,
        "cashback": 0,
        "buyback_fee_basis_points": 0,
        "buyback_fee": 0,
        "shareholders": [],
        "quote_mint": "1" * 32,
        "quote_amount": sol,
        "virtual_quote_reserves": post[0],
        "real_quote_reserves": post[0] - START[0],
        "holder_rewards_bps": 0,
        "holder_rewards": 0,
        "creator_fee_unclaimed": 0,
        "quote_transfer_fee": 0,
        "block0_fee": 0,
    }
    return anchor_event_discriminator("TradeEvent") + encode(PUMP_TRADE, fields), post


def note(label: str, slot: int, payloads: list[bytes]) -> dict[str, Any]:
    logs = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Program log: Instruction: Buy"]
    logs += ["Program data: " + base64.b64encode(p).decode() for p in payloads]
    logs += [f"Program {PUMP_FUN_PROGRAM} success"]
    return {
        "context": {"slot": slot},
        "value": {"signature": signature(label), "err": None, "logs": logs},
    }


def transaction(
    label: str, slot: int, payloads: list[bytes], *, curve: str, at: datetime
) -> dict[str, Any]:
    answer = get_transaction(
        label,
        slot=slot,
        block_time=at,
        program=PUMP_FUN_PROGRAM,
        outer_data=bytes(8),
        outer_accounts=[curve],
        payloads=payloads,
        cpi_carrier=False,
    )
    answer["transaction"]["signatures"] = [signature(label)]
    return answer


@dataclass
class Trade:
    label: str
    slot: int
    at: datetime
    payload: bytes
    pre: tuple[int, int]
    post: tuple[int, int]

    @property
    def signature(self) -> str:
        return signature(self.label)

    def note(self) -> dict[str, Any]:
        return note(self.label, self.slot, [self.payload])


@dataclass
class Curve:
    """One synthetic curve: the creation (the creator's first buy), then trades."""

    name: str
    state: tuple[int, int] = START
    slot: int = 1_000
    trades: list[Trade] = field(default_factory=list)

    @property
    def mint(self) -> str:
        return key(f"pilot-mint-{self.name}")

    @property
    def curve(self) -> str:
        return _curve_of(self.mint)

    def trade(
        self,
        at: datetime,
        *,
        buy: bool = True,
        amount: int = 300_000_000,
        trader: str = "a",
        mayhem: bool = False,
        label: str | None = None,
    ) -> Trade:
        payload, post = trade_payload(
            self.state,
            mint=self.mint,
            buy=buy,
            amount=amount,
            trader=f"{self.name}-{trader}",
            at=at,
            mayhem=mayhem,
        )
        self.slot += 3
        made = Trade(
            label or f"{self.name}-t{len(self.trades)}", self.slot, at, payload, self.state, post
        )
        self.state = post
        self.trades.append(made)
        return made

    def creation_answer(self, creation: Trade) -> dict[str, Any]:
        return transaction(
            creation.label, creation.slot, [creation.payload], curve=self.curve, at=creation.at
        )

    def answer(self, trade: Trade) -> dict[str, Any]:
        return transaction(trade.label, trade.slot, [trade.payload], curve=self.curve, at=trade.at)

    def account(self, *, mayhem: bool = False) -> str:
        return _account(self.state, mayhem=mayhem)

    def launch(self, creation: Trade, detected: datetime) -> pf.Launch:
        return pf.Launch(
            mint=self.mint,
            curve=self.curve,
            creation_signature=creation.signature,
            detected_at=detected.isoformat(),
            creator=key(f"{self.name}-creator"),
        )


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)
