"""PumpSwap (pump_amm) trades in a fetched transaction (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02).

A pump.fun coin whose bonding curve completed trades on PumpSwap, the pump_amm
program. Its trades never show up as curve `TradeEvent`s, so the enrichment
used to set such a transaction aside as `TOKEN_MOVEMENT_BY_ANOTHER_PROGRAM`.

What is read, and from where (nothing guessed):

- Program id, event and instruction discriminators, field order and the
  instructions' account order: the official IDL
  (https://github.com/pump-fun/pump-public-docs, `idl/pump_amm.json`, commit
  e244b35ba70864c029411e81ed1bbd4dee4d2926, sha256 `b7d8c57a…`), the same
  commit the curve program is pinned to (`src.solana.programs`). A verbatim
  excerpt is checked by the tests (`tests/solana/idl/pump_amm_excerpt.json`),
  and every discriminator equals Anchor's `sha256("event:<Name>")[:8]` /
  `sha256("global:<name>")[:8]`.
- The program emits its events by self-CPI (`emit_cpi!`, the instruction data
  starts with `EVENT_IX_TAG_LE`), so an event is an inner instruction of the
  program, after the trade instruction it belongs to. Each `BuyEvent` /
  `SellEvent` is paired with the latest unpaired trade instruction of the
  program (outer, or inner when a router calls it) and must agree with it on
  pool, user and both user token accounts; the instruction names the base and
  the quote mint (accounts 3 and 4 of every trade variant).
- Only the event's fixed leading fields are read (`EVENT_PREFIX_BYTES`:
  timestamp, thirteen amounts, seven accounts, the coin creator's fee); a
  shorter event (an older layout) is not read.
- Amounts, as verified against 35 stored mainnet transactions (2026-12-27):
  a buy costs the wallet `quote_amount_in` (the native SOL change minus the
  network fee equals it exactly where nothing else moved), a sell pays it
  `user_quote_amount_out`; the difference to the pool-side amount is exactly
  the LP, protocol and coin creator fees. An event where that identity does
  not hold is not read (`PUMP_AMM_FEE_UNEXPLAINED`).

Stored like a curve trade (`wi_trades`, one row per event) so the FIFO books
read it unchanged: `quote_amount + fee + creator_fee` is what a buy cost,
`quote_amount - fee - creator_fee` what a sell returned. `quote_mint` is None
(SOL: the pool's quote is wrapped SOL, lamport for lamport), `curve_kind`
`PUMP_AMM`, `decoder` `DECODER`; the reserve columns hold the pool reserves as
the event states them. The event index is `AMM_INDEX_BASE` + the event's order
among the transaction's PumpSwap trade events, so it never collides with a
curve trade of the same transaction (a curve trade and a pool trade are two
different events, never the same trade twice).

Not read, named instead: a pool whose quote is not wrapped SOL, a reversed
pool (wrapped SOL as base), `multi_hop_swap` (other accounts), an event that
pairs with no instruction or disagrees with it. Deposits, withdrawals and pool
creations are recognised (`LIQUIDITY`), never counted as trades.
"""

import struct
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Final

from src.solana import transactions as tx
from src.solana.address import b58encode
from src.solana.programs import EVENT_IX_TAG_LE, WRAPPED_SOL_MINT
from src.solana.wallets.rules import CHAIN

PUMP_AMM_PROGRAM: Final = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
IDL_REPOSITORY: Final = "https://github.com/pump-fun/pump-public-docs"
IDL_PATH: Final = "idl/pump_amm.json"
IDL_COMMIT: Final = "e244b35ba70864c029411e81ed1bbd4dee4d2926"
IDL_SHA256: Final = "b7d8c57a4d9c4dd0109a9ab893052352333252d4eedced10ac091d4d66cab89b"
DECODER: Final = "pump-amm-v1"
VENUE: Final = "PUMP_AMM"
AMM_INDEX_BASE: Final = 1_000

BUY_EVENT: Final = bytes([103, 244, 82, 31, 44, 245, 119, 119])
SELL_EVENT: Final = bytes([62, 47, 55, 10, 165, 3, 220, 42])
DEPOSIT_EVENT: Final = bytes([120, 248, 61, 83, 31, 142, 107, 144])
WITHDRAW_EVENT: Final = bytes([22, 9, 133, 26, 160, 44, 71, 192])
CREATE_POOL_EVENT: Final = bytes([177, 49, 12, 210, 160, 118, 167, 116])
LIQUIDITY_EVENTS: Final = {
    DEPOSIT_EVENT: "DEPOSIT",
    WITHDRAW_EVENT: "WITHDRAW",
    CREATE_POOL_EVENT: "CREATE_POOL",
}

# Trade instructions: name and side. Every variant's accounts start with pool,
# user, global_config, base_mint, quote_mint, user_base_token_account,
# user_quote_token_account (the IDL's account order).
TRADE_INSTRUCTIONS: Final = {
    bytes([102, 6, 61, 18, 1, 218, 235, 234]): ("buy", "BUY"),
    bytes([184, 23, 238, 97, 103, 197, 211, 61]): ("buy_v2", "BUY"),
    bytes([198, 46, 21, 82, 180, 217, 232, 112]): ("buy_exact_quote_in", "BUY"),
    bytes([194, 171, 28, 70, 104, 77, 91, 47]): ("buy_exact_quote_in_v2", "BUY"),
    bytes([51, 230, 133, 164, 1, 127, 131, 173]): ("sell", "SELL"),
    bytes([93, 246, 130, 60, 231, 233, 64, 178]): ("sell_v2", "SELL"),
}
ACCOUNT_POOL: Final = 0
ACCOUNT_USER: Final = 1
ACCOUNT_BASE_MINT: Final = 3
ACCOUNT_QUOTE_MINT: Final = 4
ACCOUNT_USER_BASE: Final = 5
ACCOUNT_USER_QUOTE: Final = 6
MULTI_HOP_SWAP: Final = bytes([43, 100, 73, 19, 233, 246, 111, 148])

# timestamp (i64), 13 x u64, 7 x pubkey, coin_creator_fee_basis_points, coin_creator_fee
_AMOUNTS: Final = (
    "amount",  # base_amount_out (buy) / base_amount_in (sell)
    "limit",  # max_quote_amount_in / min_quote_amount_out
    "user_base_reserves",
    "user_quote_reserves",
    "pool_base_reserves",
    "pool_quote_reserves",
    "quote_amount",  # quote_amount_in (buy) / quote_amount_out (sell)
    "lp_fee_bps",
    "lp_fee",
    "protocol_fee_bps",
    "protocol_fee",
    "quote_with_lp_fee",  # quote_amount_in_with_lp_fee / quote_amount_out_without_lp_fee
    "user_quote_amount",  # user_quote_amount_in / user_quote_amount_out
)
_KEYS: Final = (
    "pool",
    "user",
    "user_base_token_account",
    "user_quote_token_account",
    "protocol_fee_recipient",
    "protocol_fee_recipient_token_account",
    "coin_creator",
)
EVENT_PREFIX_BYTES: Final = 8 + 8 * len(_AMOUNTS) + 32 * len(_KEYS) + 16

# Why a PumpSwap event was not read (named in the transaction's detail).
SHORT: Final = "PUMP_AMM_EVENT_SHORT"
UNPAIRED: Final = "PUMP_AMM_EVENT_UNPAIRED"
MISMATCH: Final = "PUMP_AMM_EVENT_MISMATCH"
QUOTE_NOT_SOL: Final = "PUMP_AMM_QUOTE_NOT_SOL"
REVERSED_POOL: Final = "PUMP_AMM_REVERSED_POOL_NOT_VERIFIED"
FEE_UNEXPLAINED: Final = "PUMP_AMM_FEE_UNEXPLAINED"
MULTI_HOP: Final = "PUMP_AMM_MULTI_HOP_NOT_READ"
PROBLEMS: Final = (
    SHORT,
    UNPAIRED,
    MISMATCH,
    QUOTE_NOT_SOL,
    REVERSED_POOL,
    FEE_UNEXPLAINED,
    MULTI_HOP,
)


@dataclass(frozen=True)
class AmmTrade:
    signature: str
    slot: int
    index: int  # AMM_INDEX_BASE + order among the transaction's PumpSwap trade events
    digest: str  # sha256 of the event payload (discriminator + body)
    side: str  # BUY / SELL
    wallet: str
    mint: str
    pool: str
    quote_amount: int
    token_amount: int
    fee: int
    fee_bps: int
    creator_fee: int
    creator_fee_bps: int
    pool_quote_reserves: int
    pool_base_reserves: int
    ix_name: str
    event_time: datetime

    @property
    def cost_or_proceeds(self) -> int:
        """What the wallet paid (buy) or received (sell), fees included."""
        if self.side == "BUY":
            return self.quote_amount + self.fee + self.creator_fee
        return self.quote_amount - self.fee - self.creator_fee


@dataclass(frozen=True)
class Liquidity:
    kind: str  # DEPOSIT / WITHDRAW / CREATE_POOL
    user: str


@dataclass(frozen=True)
class AmmReading:
    trades: tuple[AmmTrade, ...]
    liquidity: tuple[Liquidity, ...]
    problems: tuple[str, ...]
    present: bool  # the program ran in this transaction

    def of(self, wallet: str, mint: str) -> tuple[AmmTrade, ...]:
        return tuple(t for t in self.trades if t.wallet == wallet and t.mint == mint)


def _event_fields(body: bytes) -> dict[str, Any] | None:
    if len(body) < EVENT_PREFIX_BYTES - 8:
        return None
    fields: dict[str, Any] = {"timestamp": struct.unpack_from("<q", body, 0)[0]}
    offset = 8
    for name in _AMOUNTS:
        fields[name] = struct.unpack_from("<Q", body, offset)[0]
        offset += 8
    for name in _KEYS:
        fields[name] = b58encode(bytes(body[offset : offset + 32]))
        offset += 32
    fields["coin_creator_fee_bps"] = struct.unpack_from("<Q", body, offset)[0]
    fields["coin_creator_fee"] = struct.unpack_from("<Q", body, offset + 8)[0]
    return fields


def _user_of_liquidity(kind: str, body: bytes) -> str | None:
    """The user of a deposit or withdrawal (its 13th field, after eleven u64s and
    the pool) or the creator of a pool (its 3rd field, after timestamp and index)."""
    if kind == "CREATE_POOL":
        offset = 8 + 2
        return b58encode(bytes(body[offset : offset + 32])) if len(body) >= offset + 32 else None
    offset = 8 + 10 * 8 + 32
    return b58encode(bytes(body[offset : offset + 32])) if len(body) >= offset + 32 else None


def _trade(
    envelope: tx.TransactionEnvelope,
    order: int,
    side: str,
    payload: bytes,
    fields: Mapping[str, Any],
    name: str,
    accounts: tuple[str, ...],
) -> AmmTrade | str:
    if len(accounts) <= ACCOUNT_USER_QUOTE:
        return MISMATCH
    if (
        accounts[ACCOUNT_POOL] != fields["pool"]
        or accounts[ACCOUNT_USER] != fields["user"]
        or accounts[ACCOUNT_USER_BASE] != fields["user_base_token_account"]
        or accounts[ACCOUNT_USER_QUOTE] != fields["user_quote_token_account"]
    ):
        return MISMATCH
    base, quote = accounts[ACCOUNT_BASE_MINT], accounts[ACCOUNT_QUOTE_MINT]
    if base == WRAPPED_SOL_MINT:
        return REVERSED_POOL
    if quote != WRAPPED_SOL_MINT:
        return QUOTE_NOT_SOL
    lp, protocol = int(fields["lp_fee"]), int(fields["protocol_fee"])
    creator = int(fields["coin_creator_fee"])
    pool_side, user_side = int(fields["quote_amount"]), int(fields["user_quote_amount"])
    if side == "BUY":
        # The wallet pays `quote_amount_in`; the pool takes `user_quote_amount_in`.
        if pool_side != user_side + lp + protocol + creator:
            return FEE_UNEXPLAINED
        quote_amount = user_side
    else:
        # The pool pays `quote_amount_out`; the wallet gets `user_quote_amount_out`.
        if pool_side != user_side + lp + protocol + creator:
            return FEE_UNEXPLAINED
        quote_amount = pool_side
    return AmmTrade(
        signature=envelope.signature,
        slot=envelope.slot,
        index=AMM_INDEX_BASE + order,
        digest=sha256(payload).hexdigest(),
        side=side,
        wallet=str(fields["user"]),
        mint=base,
        pool=str(fields["pool"]),
        quote_amount=quote_amount,
        token_amount=int(fields["amount"]),
        fee=lp + protocol,
        fee_bps=int(fields["lp_fee_bps"]) + int(fields["protocol_fee_bps"]),
        creator_fee=creator,
        creator_fee_bps=int(fields["coin_creator_fee_bps"]),
        pool_quote_reserves=int(fields["pool_quote_reserves"]),
        pool_base_reserves=int(fields["pool_base_reserves"]),
        ix_name=name,
        event_time=datetime.fromtimestamp(int(fields["timestamp"]), UTC),
    )


def read_amm(envelope: tx.TransactionEnvelope) -> AmmReading:
    """Every PumpSwap trade and liquidity event of a successful transaction."""
    instructions = envelope.instructions or ()
    present = any(item.program_id == PUMP_AMM_PROGRAM for item in instructions)
    if envelope.failed or not present:
        return AmmReading((), (), (), present)
    trades: list[AmmTrade] = []
    liquidity: list[Liquidity] = []
    problems: list[str] = []
    open_trades: list[tuple[str, str, tuple[str, ...]]] = []
    order = 0
    for item in instructions:
        if item.program_id != PUMP_AMM_PROGRAM:
            continue
        head = item.data[:8]
        if head in TRADE_INSTRUCTIONS:
            name, side = TRADE_INSTRUCTIONS[head]
            open_trades.append((name, side, item.accounts))
            continue
        if head == MULTI_HOP_SWAP:
            problems.append(MULTI_HOP)
            continue
        if not (item.inner and head == EVENT_IX_TAG_LE and len(item.data) >= 16):
            continue
        payload = item.data[8:]
        discriminator, body = payload[:8], payload[8:]
        if discriminator in LIQUIDITY_EVENTS:
            kind = LIQUIDITY_EVENTS[discriminator]
            user = _user_of_liquidity(kind, body)
            if user is not None:
                liquidity.append(Liquidity(kind, user))
            continue
        if discriminator not in (BUY_EVENT, SELL_EVENT):
            continue
        side = "BUY" if discriminator == BUY_EVENT else "SELL"
        fields = _event_fields(body)
        if fields is None:
            problems.append(SHORT)
            continue
        if not open_trades:
            problems.append(UNPAIRED)
            continue
        name, ix_side, accounts = open_trades.pop()
        if ix_side != side:
            problems.append(MISMATCH)
            continue
        found = _trade(envelope, order, side, payload, fields, name, accounts)
        order += 1
        if isinstance(found, str):
            problems.append(found)
        else:
            trades.append(found)
    return AmmReading(tuple(trades), tuple(liquidity), tuple(dict.fromkeys(problems)), present)


def trade_row(
    trade: AmmTrade, *, source_key: str, known_at: datetime, imported_at: datetime, is_fixture: bool
) -> dict[str, Any]:
    """The `wi_trades` row of one PumpSwap trade (see the module docstring)."""
    return {
        "chain": CHAIN,
        "signature": trade.signature,
        "event_index": trade.index,
        "event_digest": trade.digest,
        "slot": trade.slot,
        "event_time": trade.event_time,
        "wallet": trade.wallet,
        "mint": trade.mint,
        "side": trade.side,
        "quote_mint": None,
        "quote_amount": trade.quote_amount,
        "token_amount": trade.token_amount,
        "fee": trade.fee,
        "fee_bps": trade.fee_bps,
        "creator_fee": trade.creator_fee,
        "creator_fee_bps": trade.creator_fee_bps,
        "virtual_quote_reserves": trade.pool_quote_reserves,
        "virtual_token_reserves": trade.pool_base_reserves,
        "real_quote_reserves": trade.pool_quote_reserves,
        "real_token_reserves": trade.pool_base_reserves,
        "curve_kind": VENUE,
        "ix_name": trade.ix_name[:40],
        "decoder": DECODER,
        "source_key": source_key,
        "known_at": known_at,
        "imported_at": imported_at,
        "is_fixture": is_fixture,
    }


__all__ = [
    "AMM_INDEX_BASE",
    "DECODER",
    "EVENT_PREFIX_BYTES",
    "PROBLEMS",
    "PUMP_AMM_PROGRAM",
    "VENUE",
    "AmmReading",
    "AmmTrade",
    "Liquidity",
    "read_amm",
    "trade_row",
]
