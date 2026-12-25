"""What kind of account an address can be, as far as the address itself proves it.

A Solana address is 32 bytes. Whether those bytes are a point on the ed25519
curve is a property of the address alone:

- **ON_CURVE**: a public key a private key can exist for. It *may* be a user
  wallet, but a mint or a program deployed from a keypair is on the curve too,
  so on-curve is never "a wallet" by itself.
- **OFF_CURVE**: no private key exists for it, so it can never sign. Every
  program-derived address (PDA: a bonding curve, a token account owned by a
  program, a vault) is off the curve. An off-curve address is never a wallet
  that "made" or "funded" anything by its own signature.

Known identities from this repository's own pinned constants are named as
such (a launch program, a token program, wrapped SOL). Whether an address is
a token mint, a curve or a pool is known only from where it was observed
(`wi_launches`), never guessed from its bytes. Nothing here reads the chain.

The check mirrors curve25519-dalek's `CompressedEdwardsY::decompress` (what
Solana's `is_on_curve` uses): the y-coordinate is the low 255 bits reduced
modulo p, and the point exists iff (y² − 1) / (d·y² + 1) is a square mod p.
"""

import hashlib
from enum import StrEnum
from typing import Final

from src.solana.address import Base58Error, b58decode, b58encode, decode_fixed
from src.solana.programs import (
    METEORA_DBC_PROGRAM,
    PUMP_FUN_PROGRAM,
    RAYDIUM_LAUNCHLAB_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    WRAPPED_SOL_MINT,
)

_P: Final = 2**255 - 19
_D: Final = (-121665 * pow(121666, _P - 2, _P)) % _P

SYSTEM_PROGRAM: Final = "11111111111111111111111111111111"
# Program and mint identities this repository already pins (programs.py).
KNOWN_PROGRAMS: Final = frozenset(
    {
        SYSTEM_PROGRAM,
        PUMP_FUN_PROGRAM,
        RAYDIUM_LAUNCHLAB_PROGRAM,
        METEORA_DBC_PROGRAM,
        SPL_TOKEN_PROGRAM,
        TOKEN_2022_PROGRAM,
    }
)
KNOWN_MINTS: Final = frozenset({WRAPPED_SOL_MINT})


class AddressError(ValueError):
    """Not a canonical Solana address: refused, never normalised."""


class CurvePoint(StrEnum):
    ON_CURVE = "ON_CURVE"
    OFF_CURVE = "OFF_CURVE"


class AddressKind(StrEnum):
    """What the registry may say an address is. Most specific known kind wins."""

    PROGRAM = "PROGRAM"  # a pinned program id: never a wallet
    TOKEN_MINT = "TOKEN_MINT"  # observed as a launch's mint (or pinned)
    CURVE_ACCOUNT = "CURVE_ACCOUNT"  # observed as a launch's curve / pool
    PDA = "PDA"  # off the curve: cannot sign
    SIGNING_KEY = "SIGNING_KEY"  # on the curve, nothing else known: a possible wallet


def canonical(address: object) -> str:
    """The address itself if it is canonical base58 of 32 bytes; else AddressError.

    Solana addresses are case-sensitive: nothing is lowercased or trimmed.
    """
    if not isinstance(address, str):
        raise AddressError("A Solana address is a string")
    try:
        decode_fixed(address, 32)
    except Base58Error as error:
        raise AddressError(f"Not a canonical Solana address: {error}") from error
    return address


def curve_point(address: str) -> CurvePoint:
    data = decode_fixed(canonical(address), 32)
    y = (int.from_bytes(data, "little") & ((1 << 255) - 1)) % _P
    y2 = y * y % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1:
        return CurvePoint.ON_CURVE
    return CurvePoint.OFF_CURVE


ASSOCIATED_TOKEN_PROGRAM: Final = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
PDA_MARKER: Final = b"ProgramDerivedAddress"


def associated_token_address(owner: str, mint: str, token_program: str) -> str:
    """`owner`'s associated token account for `mint` under `token_program`.

    The program-derived address of the seeds (owner, token program, mint)
    under the associated token program with the canonical bump: the highest
    bump (255 downward) whose sha256 is **off** the curve, as Solana's
    `find_program_address` does. `accounts.is_associated_token_account_of`
    recognises exactly these seeds. Nothing here reads the chain."""
    seeds = (
        decode_fixed(canonical(owner), 32)
        + decode_fixed(canonical(token_program), 32)
        + decode_fixed(canonical(mint), 32)
    )
    suffix = b58decode(ASSOCIATED_TOKEN_PROGRAM) + PDA_MARKER
    for bump in range(255, -1, -1):
        candidate = b58encode(hashlib.sha256(seeds + bytes([bump]) + suffix).digest())
        if curve_point(candidate) is CurvePoint.OFF_CURVE:
            return candidate
    raise AddressError("No program address for these seeds")  # never for real seeds


def address_kind(
    address: str, *, mints: frozenset[str] = frozenset(), curves: frozenset[str] = frozenset()
) -> AddressKind:
    """The most specific kind the evidence supports (see module docstring)."""
    canonical(address)
    if address in KNOWN_PROGRAMS:
        return AddressKind.PROGRAM
    if address in KNOWN_MINTS or address in mints:
        return AddressKind.TOKEN_MINT
    if address in curves:
        return AddressKind.CURVE_ACCOUNT
    if curve_point(address) is CurvePoint.OFF_CURVE:
        return AddressKind.PDA
    return AddressKind.SIGNING_KEY


def can_hold_wallet_role(kind: AddressKind) -> bool:
    """Only a possible signing key can be a creator, signer, trader or funder."""
    return kind is AddressKind.SIGNING_KEY


__all__ = [
    "ASSOCIATED_TOKEN_PROGRAM",
    "KNOWN_MINTS",
    "KNOWN_PROGRAMS",
    "SYSTEM_PROGRAM",
    "AddressError",
    "AddressKind",
    "CurvePoint",
    "address_kind",
    "associated_token_address",
    "can_hold_wallet_role",
    "canonical",
    "curve_point",
]
