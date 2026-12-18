"""Decoders for the few on-chain accounts selective enrichment reads.

Exact or nothing, like the event layouts: an account that does not match its
documented layout is refused (`AccountLayoutError`), never half-read.

- **SPL Token / Token-2022 mint** (base layout 82 bytes): mint authority
  (COption<Pubkey>), supply (u64), decimals (u8), is_initialized (bool),
  freeze authority (COption<Pubkey>). A Token-2022 mint with extensions is
  padded to `Account::LEN` (165), followed by the account type byte (1 = Mint)
  and TLV entries (u16 type, u16 length, value). Extension type numbers are
  the `ExtensionType` enum of the official `spl-token-2022-interface`
  (solana-program/token-2022, `interface/src/extension/mod.rs`, read on
  2026-12-06, sha256 d273a876…0f5a), in declaration order.
- **SPL token account** (165 bytes base): mint, owner, amount (the first 72
  bytes are all holder evidence needs).
- **pump.fun `BondingCurve`**: the pinned IDL's account layout (see
  `tests/solana/idl/excerpt.json`). The official program documentation says
  accounts written before a field existed are shorter and the missing
  trailing fields read as `0` / `false` / `Pubkey::default()`; exactly that is
  done, and the record names how many fields were present.

A mint's authorities are facts, not a safety verdict: an absent freeze
authority does not make a token safe, and safety stays NOT_ASSESSED.
"""

import hashlib
from dataclasses import dataclass
from typing import Final

from src.solana.address import b58decode, b58encode, decode_fixed
from src.solana.layouts import Reader
from src.solana.programs import PUMP_FUN_PROGRAM, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM

# Seeds of the pump.fun bonding-curve account in the official IDL:
# ["bonding-curve", mint]. Checked against all 25 real LIVE01 launches.
BONDING_CURVE_SEED: Final = b"bonding-curve"
PDA_MARKER: Final = b"ProgramDerivedAddress"
MINT_BASE_LENGTH: Final = 82
TOKEN_ACCOUNT_LENGTH: Final = 165
ACCOUNT_TYPE_MINT: Final = 1
ZERO_KEY: Final = b58encode(bytes(32))

# `spl_token_2022_interface::extension::ExtensionType`, declaration order (u16).
EXTENSION_TYPES: Final = (
    "Uninitialized",
    "TransferFeeConfig",
    "TransferFeeAmount",
    "MintCloseAuthority",
    "ConfidentialTransferMint",
    "ConfidentialTransferAccount",
    "DefaultAccountState",
    "ImmutableOwner",
    "MemoTransfer",
    "NonTransferable",
    "InterestBearingConfig",
    "CpiGuard",
    "PermanentDelegate",
    "NonTransferableAccount",
    "TransferHook",
    "TransferHookAccount",
    "ConfidentialTransferFeeConfig",
    "ConfidentialTransferFeeAmount",
    "MetadataPointer",
    "TokenMetadata",
    "GroupPointer",
    "TokenGroup",
    "GroupMemberPointer",
    "TokenGroupMember",
    "ConfidentialMintBurn",
    "ScaledUiAmount",
    "Pausable",
    "PausableAccount",
    "PermissionedBurn",
)
# Extensions that can restrict or tax a holder's transfer, or let someone else
# move or freeze holdings. Present ≠ abused; they are shown, not judged.
RESTRICTIVE_EXTENSIONS: Final = frozenset(
    {
        "TransferFeeConfig",
        "DefaultAccountState",
        "NonTransferable",
        "PermanentDelegate",
        "TransferHook",
        "Pausable",
        "PermissionedBurn",
        "ConfidentialTransferMint",
    }
)

# pump.fun `BondingCurve` (pinned IDL), in order.
BONDING_CURVE_DISCRIMINATOR: Final = bytes([23, 183, 248, 55, 96, 216, 172, 96])
BONDING_CURVE_FIELDS: Final = (
    ("virtual_token_reserves", "u64"),
    ("virtual_quote_reserves", "u64"),
    ("real_token_reserves", "u64"),
    ("real_quote_reserves", "u64"),
    ("token_total_supply", "u64"),
    ("complete", "bool"),
    ("creator", "pubkey"),
    ("is_mayhem_mode", "bool"),
    ("is_cashback_coin", "bool"),
    ("quote_mint", "pubkey"),
    ("creator_fee_bps", "u64"),
    ("can_edit_creator_fee", "bool"),
    ("is_holder_reward", "bool"),
    ("creator_fee", "u64"),
    ("protocol_fees", "u64"),
    ("depth", "u8"),
    ("initial_virtual_quote_reserves", "u64"),
    ("post_complete_base_out", "u64"),
    ("post_complete_quote_in", "u64"),
    ("created_at_slot", "u64"),
    ("tax_exempt_creator", "pubkey"),
)
_SIZE: Final = {"u64": 8, "u8": 1, "bool": 1, "pubkey": 32}
_DEFAULT: Final = {"u64": 0, "u8": 0, "bool": False, "pubkey": ZERO_KEY}
# The original five-field layout plus `complete`: the least a curve must carry.
_MINIMUM_FIELDS: Final = 6


class AccountLayoutError(ValueError):
    """Account data that does not match its documented layout."""


@dataclass(frozen=True)
class MintFacts:
    token_program: str
    supply_raw: int
    decimals: int
    mint_authority: str | None
    freeze_authority: str | None
    extensions: tuple[str, ...]
    unknown_extensions: tuple[int, ...]

    @property
    def restrictive_extensions(self) -> tuple[str, ...]:
        return tuple(name for name in self.extensions if name in RESTRICTIVE_EXTENSIONS)


@dataclass(frozen=True)
class CurveFacts:
    virtual_token_reserves: int
    virtual_quote_reserves: int
    real_token_reserves: int
    real_quote_reserves: int
    token_total_supply: int
    complete: bool
    creator: str | None
    quote_mint: str | None  # None: the documented default key (SOL-paired)
    is_mayhem_mode: bool
    created_at_slot: int | None
    fields_present: int
    # None: the account is older than the field (it was not written, so its
    # zero default is not evidence of anything).
    initial_virtual_quote_reserves: int | None = None
    # Whether the account carries `is_mayhem_mode` at all; a shorter, older
    # account reads `False` by the documented default, which proves nothing.
    mayhem_field_present: bool = True


@dataclass(frozen=True)
class TokenAccountFacts:
    mint: str
    owner: str
    amount: int


def _u(reader: Reader, size: int) -> int:
    return int.from_bytes(reader.take(size), "little")


def _bool(reader: Reader) -> bool:
    value = reader.take(1)[0]
    if value > 1:
        raise AccountLayoutError("bool other than 0/1")
    return value == 1


def _option_key(reader: Reader) -> str | None:
    tag = _u(reader, 4)
    key = reader.take(32)
    if tag == 0:
        return None
    if tag != 1:
        raise AccountLayoutError("COption tag other than 0/1")
    return b58encode(key)


def decode_mint(data: bytes, owner: str) -> MintFacts:
    if owner not in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        raise AccountLayoutError("not owned by a token program")
    if len(data) < MINT_BASE_LENGTH:
        raise AccountLayoutError("mint shorter than its base layout")
    reader = Reader(data[:MINT_BASE_LENGTH])
    try:
        mint_authority = _option_key(reader)
        supply = _u(reader, 8)
        decimals = reader.take(1)[0]
        initialized = _bool(reader)
        freeze_authority = _option_key(reader)
    except ValueError as error:
        raise AccountLayoutError(str(error)) from None
    if not initialized:
        raise AccountLayoutError("mint not initialized")
    extensions: list[str] = []
    unknown: list[int] = []
    if len(data) > MINT_BASE_LENGTH:
        if owner != TOKEN_2022_PROGRAM:
            raise AccountLayoutError("SPL Token mint with trailing data")
        if len(data) <= TOKEN_ACCOUNT_LENGTH or any(data[MINT_BASE_LENGTH:TOKEN_ACCOUNT_LENGTH]):
            raise AccountLayoutError("Token-2022 mint padding is not zero")
        if data[TOKEN_ACCOUNT_LENGTH] != ACCOUNT_TYPE_MINT:
            raise AccountLayoutError("Token-2022 account type is not Mint")
        offset = TOKEN_ACCOUNT_LENGTH + 1
        while offset + 4 <= len(data):
            kind = int.from_bytes(data[offset : offset + 2], "little")
            length = int.from_bytes(data[offset + 2 : offset + 4], "little")
            if kind == 0 and length == 0:
                break  # uninitialised tail
            if offset + 4 + length > len(data):
                raise AccountLayoutError("TLV entry runs past the account")
            if kind < len(EXTENSION_TYPES):
                extensions.append(EXTENSION_TYPES[kind])
            else:
                unknown.append(kind)
            offset += 4 + length
    return MintFacts(
        token_program=owner,
        supply_raw=supply,
        decimals=decimals,
        mint_authority=mint_authority,
        freeze_authority=freeze_authority,
        extensions=tuple(extensions),
        unknown_extensions=tuple(unknown),
    )


def decode_bonding_curve(data: bytes) -> CurveFacts:
    if data[:8] != BONDING_CURVE_DISCRIMINATOR:
        raise AccountLayoutError("not a pump.fun BondingCurve account")
    reader = Reader(data[8:])
    values: dict[str, object] = {}
    present = 0
    try:
        for name, kind in BONDING_CURVE_FIELDS:
            size = _SIZE[kind]
            if reader.offset + size > len(reader.data):
                break  # a shorter, older account: trailing fields default
            if kind == "bool":
                values[name] = _bool(reader)
            elif kind == "pubkey":
                values[name] = b58encode(reader.take(32))
            else:
                values[name] = _u(reader, size)
            present += 1
    except ValueError as error:
        raise AccountLayoutError(str(error)) from None
    if present < _MINIMUM_FIELDS:
        raise AccountLayoutError("BondingCurve shorter than its oldest layout")
    for name, kind in BONDING_CURVE_FIELDS[present:]:
        values[name] = _DEFAULT[kind]
    creator = str(values["creator"])
    quote = str(values["quote_mint"])
    names = [n for n, _ in BONDING_CURVE_FIELDS]
    has_slot = present >= names.index("created_at_slot") + 1
    has_initial = present >= names.index("initial_virtual_quote_reserves") + 1
    return CurveFacts(
        virtual_token_reserves=int(values["virtual_token_reserves"]),  # type: ignore[call-overload]
        virtual_quote_reserves=int(values["virtual_quote_reserves"]),  # type: ignore[call-overload]
        real_token_reserves=int(values["real_token_reserves"]),  # type: ignore[call-overload]
        real_quote_reserves=int(values["real_quote_reserves"]),  # type: ignore[call-overload]
        token_total_supply=int(values["token_total_supply"]),  # type: ignore[call-overload]
        complete=bool(values["complete"]),
        creator=None if creator == ZERO_KEY else creator,
        quote_mint=None if quote == ZERO_KEY else quote,
        is_mayhem_mode=bool(values["is_mayhem_mode"]),
        created_at_slot=int(values["created_at_slot"]) if has_slot else None,  # type: ignore[call-overload]
        fields_present=present,
        initial_virtual_quote_reserves=int(values["initial_virtual_quote_reserves"])  # type: ignore[call-overload]
        if has_initial
        else None,
        mayhem_field_present=present >= names.index("is_mayhem_mode") + 1,
    )


def decode_token_account(data: bytes, owner_program: str) -> TokenAccountFacts:
    if owner_program not in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        raise AccountLayoutError("not owned by a token program")
    if len(data) < TOKEN_ACCOUNT_LENGTH:
        raise AccountLayoutError("token account shorter than its base layout")
    return TokenAccountFacts(
        mint=b58encode(data[0:32]),
        owner=b58encode(data[32:64]),
        amount=int.from_bytes(data[64:72], "little"),
    )


def is_bonding_curve_of(curve: str | None, mint: str | None) -> bool:
    """Whether `curve` is the pump.fun bonding-curve address derived from `mint`.

    A program-derived address is sha256(seeds, bump, program, marker). A match
    for any bump is a sha256 preimage of these exact seeds, so it proves the
    curve belongs to this mint (the canonical-bump / off-curve rule only
    matters for creating an address, not for recognising one). Malformed
    input is simply not a match.
    """
    if curve is None or mint is None:
        return False
    try:
        target = decode_fixed(curve, 32)
        prefix = BONDING_CURVE_SEED + decode_fixed(mint, 32)
        suffix = b58decode(PUMP_FUN_PROGRAM) + PDA_MARKER
    except ValueError:
        return False
    return any(
        hashlib.sha256(prefix + bytes([bump]) + suffix).digest() == target
        for bump in range(255, -1, -1)
    )


ASSOCIATED_TOKEN_PROGRAM: Final = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"


def is_associated_token_account_of(
    address: str | None, owner: str | None, mint: str | None, token_program: str | None
) -> bool:
    """Whether `address` is `owner`'s associated token account for `mint`
    under `token_program` (seeds owner, token program, mint). Recognition
    only, as `is_bonding_curve_of`: any bump that reproduces the address is a
    sha256 preimage of exactly these seeds."""
    if address is None or owner is None or mint is None or token_program is None:
        return False
    try:
        target = decode_fixed(address, 32)
        prefix = decode_fixed(owner, 32) + decode_fixed(token_program, 32) + decode_fixed(mint, 32)
        suffix = b58decode(ASSOCIATED_TOKEN_PROGRAM) + PDA_MARKER
    except ValueError:
        return False
    return any(
        hashlib.sha256(prefix + bytes([bump]) + suffix).digest() == target
        for bump in range(255, -1, -1)
    )


__all__ = [
    "ASSOCIATED_TOKEN_PROGRAM",
    "is_associated_token_account_of",
    "is_bonding_curve_of",
    "BONDING_CURVE_DISCRIMINATOR",
    "BONDING_CURVE_FIELDS",
    "EXTENSION_TYPES",
    "RESTRICTIVE_EXTENSIONS",
    "AccountLayoutError",
    "CurveFacts",
    "MintFacts",
    "TokenAccountFacts",
    "decode_bonding_curve",
    "decode_mint",
    "decode_token_account",
]
