"""PumpSwap pools: which pool a migrated coin has, its state, and what a fill costs.

Sources (the pinned commit of https://github.com/pump-fun/pump-public-docs,
`pumpamm.IDL_COMMIT`): `idl/pump_amm.json` for the `Pool` and `FeeConfig`
layouts, `docs/PUMP_SWAP_README.md` for the addresses and the quoting rule,
`docs/VIRTUAL_QUOTE_RESERVES_FEE_ADJUSTMENT.md` and
`docs/NEGATIVE_VIRTUAL_QUOTE_RESERVES.md` for the signed virtual reserve,
`docs/FEE_PROGRAM_README.md` for the fee tiers.

    token -> bonding curve [bonding-curve, mint]
          -> migration     (the curve account reads `complete`)
          -> pool          [pool, index 0, pool-authority(mint), mint, wSOL]
          -> vaults        (named in the pool account, each the pool's own ATA)

A price needs three accounts at one slot: the pool (its signed
`virtual_quote_reserves`), the base vault and the quote vault. The quote vault
alone is not the liquidity: v2 trades leave their fees in it and boosted pools
carry an extra virtual amount, so a price from the raw vault balance is wrong
(2026-12-28: by up to a third, in 63 of 63 stored swaps). With

    effective quote = quote vault + virtual_quote_reserves (signed)

all 63 stored swaps are reproduced: sales exactly, exact-quote-in purchases to
one lamport. What is missing stays unknown; nothing is estimated.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from src.solana.accounts import (
    ASSOCIATED_TOKEN_PROGRAM,
    PDA_MARKER,
    AccountLayoutError,
    decode_token_account,
)
from src.solana.address import b58decode, b58encode, decode_fixed
from src.solana.programs import (
    PUMP_FUN_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    WRAPPED_SOL_MINT,
)
from src.solana.wallets.address import AddressError, CurvePoint, curve_point
from src.solana.wallets.analytics.market import CurveState
from src.solana.wallets.pumpamm import PUMP_AMM_PROGRAM

VERIFIED: Final = "POOL_STATE_VERIFIED"
PARTIAL: Final = "POOL_STATE_PARTIAL"
STALE: Final = "POOL_STATE_STALE"
UNKNOWN: Final = "POOL_STATE_UNKNOWN"
UNSUPPORTED: Final = "POOL_LAYOUT_UNSUPPORTED"
STATUSES: Final = (VERIFIED, PARTIAL, STALE, UNKNOWN, UNSUPPORTED)

FEE_PROGRAM: Final = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
POOL_DISCRIMINATOR: Final = bytes([241, 154, 109, 4, 17, 177, 109, 188])
FEE_CONFIG_DISCRIMINATOR: Final = bytes([143, 52, 146, 187, 219, 123, 76, 155])
CANONICAL_INDEX: Final = 0
BPS: Final = 10_000
# bump u8, index u16, creator, base mint, quote mint, lp mint, base vault, quote
# vault, lp supply u64, coin creator: the least a pool must carry. Then, appended
# over time (a shorter pool reads them as 0 / false, says the documentation):
_FIXED: Final = 1 + 2 + 32 * 6 + 8
MAX_TIERS: Final = 64


class PoolUnsupported(ValueError):
    """A pool this code does not price; the message is the reason code."""


def program_address(seeds: Sequence[bytes], program: str) -> str:
    """The canonical program-derived address of `seeds`."""
    suffix = b58decode(program) + PDA_MARKER
    head = b"".join(seeds)
    for bump in range(255, -1, -1):
        candidate = b58encode(hashlib.sha256(head + bytes([bump]) + suffix).digest())
        if curve_point(candidate) is CurvePoint.OFF_CURVE:
            return candidate
    raise AddressError("No program address for these seeds")


def _key(address: str) -> bytes:
    return decode_fixed(address, 32)


def pool_authority(mint: str) -> str:
    return program_address((b"pool-authority", _key(mint)), PUMP_FUN_PROGRAM)


def canonical_pool(mint: str) -> str:
    """The pool a pump.fun coin migrates to (quote: wrapped SOL)."""
    return program_address(
        (
            b"pool",
            struct.pack("<H", CANONICAL_INDEX),
            _key(pool_authority(mint)),
            _key(mint),
            _key(WRAPPED_SOL_MINT),
        ),
        PUMP_AMM_PROGRAM,
    )


def token_account(owner: str, mint: str, token_program: str) -> str:
    """The associated token account of `owner` for `mint`."""
    return program_address((_key(owner), _key(token_program), _key(mint)), ASSOCIATED_TOKEN_PROGRAM)


FEE_CONFIG: Final = program_address((b"fee_config", _key(PUMP_AMM_PROGRAM)), FEE_PROGRAM)


@dataclass(frozen=True)
class Pool:
    address: str
    creator: str
    base_mint: str
    quote_mint: str
    base_vault: str
    quote_vault: str
    coin_creator: str
    mayhem: bool
    virtual_quote: int  # signed
    custom_fee_bps: int

    @property
    def canonical(self) -> bool:
        return self.creator == pool_authority(self.base_mint)


def decode_pool(address: str, data: bytes) -> Pool:
    if data[:8] != POOL_DISCRIMINATOR or len(data) < 8 + _FIXED:
        raise PoolUnsupported("NOT_A_POOL_ACCOUNT")
    body = data[8:]
    keys = [b58encode(body[3 + 32 * i : 35 + 32 * i]) for i in range(6)]
    rest = body[_FIXED:]

    def tail(offset: int, size: int) -> bytes:
        part = rest[offset : offset + size]
        return part if len(part) == size else bytes(size)

    flag = tail(32, 1)[0]
    if flag > 1:
        raise PoolUnsupported("POOL_FLAG_MALFORMED")
    creator_key = tail(0, 32)
    return Pool(
        address=address,
        creator=keys[0],
        base_mint=keys[1],
        quote_mint=keys[2],
        base_vault=keys[4],
        quote_vault=keys[5],
        coin_creator=b58encode(creator_key),
        mayhem=flag == 1,
        virtual_quote=int.from_bytes(tail(34, 16), "little", signed=True),
        custom_fee_bps=int.from_bytes(tail(50, 8), "little"),
    )


def supported(pool: Pool, mint: str) -> str | None:
    """Why this pool is not priced here, or None."""
    if pool.base_mint != mint:
        return "POOL_OF_ANOTHER_TOKEN"
    if pool.quote_mint != WRAPPED_SOL_MINT:
        return "QUOTE_NOT_WRAPPED_SOL"
    if not pool.canonical:
        return "NOT_THE_CANONICAL_POOL"
    if pool.mayhem:
        return "MAYHEM_POOL"
    if pool.custom_fee_bps:
        return "CUSTOM_FEE_POOL"
    return None


@dataclass(frozen=True)
class FeeTier:
    threshold: int  # market cap in lamports from which it applies
    lp_bps: int
    protocol_bps: int
    creator_bps: int

    def as_list(self) -> list[int]:
        return [self.threshold, self.lp_bps, self.protocol_bps, self.creator_bps]


def decode_fee_tiers(data: bytes) -> tuple[FeeTier, ...]:
    """`FeeConfig.fee_tiers`: the market-cap tiers of canonical pools."""
    if data[:8] != FEE_CONFIG_DISCRIMINATOR:
        raise PoolUnsupported("NOT_A_FEE_CONFIG")
    offset = 8 + 1 + 32 + 24  # bump, admin, flat fees
    if len(data) < offset + 4:
        raise PoolUnsupported("FEE_CONFIG_SHORT")
    count = struct.unpack_from("<I", data, offset)[0]
    offset += 4
    if not 1 <= count <= MAX_TIERS or len(data) < offset + 40 * count:
        raise PoolUnsupported("FEE_CONFIG_MALFORMED")
    tiers = []
    for _ in range(count):
        threshold = int.from_bytes(data[offset : offset + 16], "little")
        lp, protocol, creator = struct.unpack_from("<3Q", data, offset + 16)
        if lp + protocol + creator >= BPS:
            raise PoolUnsupported("FEE_CONFIG_MALFORMED")
        tiers.append(FeeTier(threshold, lp, protocol, creator))
        offset += 40
    if [x.threshold for x in tiers] != sorted(x.threshold for x in tiers):
        raise PoolUnsupported("FEE_TIERS_NOT_ORDERED")
    return tuple(tiers)


def tier_for(tiers: Sequence[FeeTier], quote: int, base: int, supply: int) -> FeeTier | None:
    """The documented rule: the highest tier whose threshold the market cap reached."""
    if not tiers or base <= 0:
        return None
    market_cap = quote * supply // base
    found = tiers[0]
    for tier in tiers:
        if market_cap >= tier.threshold:
            found = tier
    return found


@dataclass(frozen=True)
class PoolState:
    slot: int
    quote_vault: int
    base: int
    virtual_quote: int

    @property
    def quote(self) -> int:
        return self.quote_vault + self.virtual_quote


def pool_state(
    pool: Pool,
    *,
    slot: int,
    base_vault: tuple[bytes, str] | None,
    quote_vault: tuple[bytes, str] | None,
) -> tuple[PoolState | None, str]:
    """The state of one read; both vaults must be the pool's own accounts."""
    if base_vault is None or quote_vault is None:
        return None, PARTIAL
    try:
        base = decode_token_account(*base_vault)
        quote = decode_token_account(*quote_vault)
    except (AccountLayoutError, ValueError):
        return None, UNSUPPORTED
    if (base.owner, base.mint) != (pool.address, pool.base_mint) or (quote.owner, quote.mint) != (
        pool.address,
        pool.quote_mint,
    ):
        return None, UNSUPPORTED
    state = PoolState(slot, quote.amount, base.amount, pool.virtual_quote)
    if state.quote <= 0 or state.base <= 0:
        return None, UNSUPPORTED
    return state, VERIFIED


def sell_quote(state: PoolState, tokens: int) -> int:
    """Lamports the pool side pays for `tokens`, before fees (rounded down)."""
    return state.quote * tokens // (state.base + tokens)


def buy_quote(state: PoolState, tokens: int) -> int | None:
    """Lamports the pool side takes for exactly `tokens` out, before fees (rounded up)."""
    if not 0 < tokens < state.base:
        return None
    return -(-state.quote * tokens // (state.base - tokens))


def as_curve_state(state: PoolState, fee_bps: int, creator_bps: int, basis: str) -> CurveState:
    """A pool state in the form the cost model prices (`research.costs`): the same
    constant product, the pool's fees, and a sale never above the quote vault."""
    return CurveState(
        state.quote, state.base, state.quote_vault, state.base, fee_bps, creator_bps, basis
    )


def vault_programs(base_program: str) -> tuple[str, str]:
    if base_program not in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        raise PoolUnsupported("TOKEN_PROGRAM")
    return base_program, SPL_TOKEN_PROGRAM


def facts(pool: Pool, tiers: Sequence[FeeTier], supply: int | None) -> dict[str, Any]:
    return {
        "creator": pool.creator,
        "coin_creator": pool.coin_creator,
        "canonical": pool.canonical,
        "virtual_quote": str(pool.virtual_quote),
        "tiers": [x.as_list() for x in tiers],
        "supply": None if supply is None else str(supply),
    }
