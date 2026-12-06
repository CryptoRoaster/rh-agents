"""Solana account addresses and transaction signatures.

A Solana address is the base58 text of 32 bytes. Unlike an EVM address it is
**case-sensitive**: the EVM contracts in this repository lowercase every
address they accept, which would silently turn a Solana address into a
different key or into no key at all. Solana identities therefore get their own
validated type and are never lowercased, trimmed or otherwise normalised.

Validation is strict: only the Bitcoin base58 alphabet, exactly 32 decoded
bytes, and the canonical encoding (re-encoding must give the same text, so two
spellings can never name one key). The all-zero key (the System Program's id)
is a valid address but never a mint, a pool or a curve.
"""

from typing import Annotated

from pydantic import AfterValidator, Field

ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_INDEX = {character: position for position, character in enumerate(ALPHABET)}
# Upper bound on accepted text before any arithmetic: a 64-byte signature
# encodes to at most 88 characters.
MAX_TEXT = 128
ZERO_ADDRESS = "1" * 32


class Base58Error(ValueError):
    """Text that is not canonical base58 of the expected length."""


def b58decode(text: str, *, max_text: int = MAX_TEXT) -> bytes:
    if not isinstance(text, str) or not text or len(text) > max_text:
        raise Base58Error("base58 text must be a non-empty string of bounded length")
    number = 0
    for character in text:
        digit = _INDEX.get(character)
        if digit is None:
            raise Base58Error("character outside the base58 alphabet")
        number = number * 58 + digit
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading = len(text) - len(text.lstrip("1"))
    return b"\x00" * leading + body


def b58encode(data: bytes) -> str:
    number = int.from_bytes(data, "big")
    digits: list[str] = []
    while number:
        number, remainder = divmod(number, 58)
        digits.append(ALPHABET[remainder])
    leading = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading + "".join(reversed(digits))


def decode_fixed(text: str, size: int) -> bytes:
    """The bytes of canonical base58 `text`, which must decode to `size` bytes."""
    data = b58decode(text)
    if len(data) != size:
        raise Base58Error(f"expected {size} bytes, decoded {len(data)}")
    if b58encode(data) != text:
        raise Base58Error("non-canonical base58 encoding")
    return data


def is_address(text: object) -> bool:
    if not isinstance(text, str):
        return False
    try:
        decode_fixed(text, 32)
    except Base58Error:
        return False
    return True


def _address(value: str) -> str:
    decode_fixed(value, 32)
    return value


def _nonzero_address(value: str) -> str:
    _address(value)
    if value == ZERO_ADDRESS:
        raise ValueError("The all-zero key is not a mint, pool or curve")
    return value


def _signature(value: str) -> str:
    data = decode_fixed(value, 64)
    if not any(data):
        raise ValueError("The all-zero signature names no transaction")
    return value


SolanaAddress = Annotated[
    str, Field(strict=True, min_length=32, max_length=44), AfterValidator(_address)
]
# An address that must name a real account: a mint, a pool, a curve.
AccountAddress = Annotated[
    str, Field(strict=True, min_length=32, max_length=44), AfterValidator(_nonzero_address)
]
TransactionSignature = Annotated[
    str, Field(strict=True, min_length=64, max_length=88), AfterValidator(_signature)
]

__all__ = [
    "ALPHABET",
    "ZERO_ADDRESS",
    "AccountAddress",
    "Base58Error",
    "SolanaAddress",
    "TransactionSignature",
    "b58decode",
    "b58encode",
    "decode_fixed",
    "is_address",
]
