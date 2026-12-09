"""Anchor event layouts and a strict Borsh reader for them.

Every layout below is a transcription of the program's official IDL (see
`src.solana.programs` for the pinned files). `tests/solana/test_layouts.py`
compares each one, field by field and type by type, with an excerpt of those
IDLs, so a transcription error cannot pass silently.

Decoding is exact or nothing: a payload that ends early, carries trailing
bytes, holds a bool other than 0/1, an unknown enum variant or invalid UTF-8 is
refused as a whole. A program upgrade that appends a field therefore stops
decoding of that event (counted as a decode error) instead of yielding a
half-understood record.
"""

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Final

from src.solana.address import b58encode
from src.solana.programs import (
    METEORA_DBC_PROGRAM,
    PUMP_FUN_PROGRAM,
    RAYDIUM_LAUNCHLAB_PROGRAM,
)

MAX_STRING_BYTES: Final = 4096
MAX_VEC_ITEMS: Final = 256

_SIZES: Final = {"u8": 1, "u16": 2, "u32": 4, "u64": 8, "i64": 8, "u128": 16}


class LayoutError(ValueError):
    """A payload that does not decode exactly under its declared layout."""


@dataclass(frozen=True)
class Prim:
    kind: str  # u8 u16 u32 u64 i64 u128 bool pubkey string


@dataclass(frozen=True)
class Vec:
    item: "Spec"


@dataclass(frozen=True)
class Struct:
    fields: tuple[tuple[str, "Spec"], ...]


@dataclass(frozen=True)
class Enum:
    # A unit variant has no fields (None); a variant with data has named fields.
    variants: tuple[tuple[str, Struct | None], ...]


Spec = Prim | Vec | Struct | Enum

U8, U16, U64, I64, U128 = Prim("u8"), Prim("u16"), Prim("u64"), Prim("i64"), Prim("u128")
BOOL, PUBKEY, STRING = Prim("bool"), Prim("pubkey"), Prim("string")


class Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0

    def take(self, size: int) -> bytes:
        end = self.offset + size
        if size < 0 or end > len(self.data):
            raise LayoutError("payload ends before its layout")
        chunk = self.data[self.offset : end]
        self.offset = end
        return chunk

    def done(self) -> None:
        if self.offset != len(self.data):
            raise LayoutError("trailing bytes after the declared layout")


def _decode(spec: Spec, reader: Reader) -> Any:
    if isinstance(spec, Prim):
        kind = spec.kind
        if kind in _SIZES:
            return int.from_bytes(reader.take(_SIZES[kind]), "little", signed=kind == "i64")
        if kind == "bool":
            flag = reader.take(1)[0]
            if flag > 1:
                raise LayoutError("bool must be 0 or 1")
            return flag == 1
        if kind == "pubkey":
            return b58encode(reader.take(32))
        if kind == "string":
            size = int.from_bytes(reader.take(4), "little")
            if size > MAX_STRING_BYTES:
                raise LayoutError("string longer than the accepted bound")
            try:
                return reader.take(size).decode("utf-8")
            except UnicodeDecodeError as error:
                raise LayoutError("string is not UTF-8") from error
        raise LayoutError(f"unsupported primitive {kind}")  # pragma: no cover
    if isinstance(spec, Vec):
        count = int.from_bytes(reader.take(4), "little")
        if count > MAX_VEC_ITEMS:
            raise LayoutError("vector longer than the accepted bound")
        return [_decode(spec.item, reader) for _ in range(count)]
    if isinstance(spec, Struct):
        return {name: _decode(field, reader) for name, field in spec.fields}
    index = reader.take(1)[0]
    if index >= len(spec.variants):
        raise LayoutError("unknown enum variant")
    name, fields = spec.variants[index]
    decoded: dict[str, Any] = {"variant": name}
    if fields is not None:
        decoded.update(_decode(fields, reader))
    return decoded


def decode_struct(layout: Struct, body: bytes) -> dict[str, Any]:
    reader = Reader(body)
    decoded: dict[str, Any] = _decode(layout, reader)
    reader.done()
    return decoded


def anchor_event_discriminator(name: str) -> bytes:
    return sha256(f"event:{name}".encode()).digest()[:8]


@dataclass(frozen=True)
class EventLayout:
    program_id: str
    name: str
    struct: Struct

    @property
    def discriminator(self) -> bytes:
        return anchor_event_discriminator(self.name)


# --- pump.fun (idl/pump.json) ------------------------------------------------

PUMP_CREATE = Struct(
    (
        ("name", STRING),
        ("symbol", STRING),
        ("uri", STRING),
        ("mint", PUBKEY),
        ("bonding_curve", PUBKEY),
        ("user", PUBKEY),
        ("creator", PUBKEY),
        ("timestamp", I64),
        ("virtual_token_reserves", U64),
        ("virtual_sol_reserves", U64),
        ("real_token_reserves", U64),
        ("token_total_supply", U64),
        ("token_program", PUBKEY),
        ("is_mayhem_mode", BOOL),
        ("is_cashback_enabled", BOOL),
        ("quote_mint", PUBKEY),
        ("virtual_quote_reserves", U64),
        ("creator_fee_bps", U64),
        ("is_holder_reward", BOOL),
        ("depth", U8),
    )
)
PUMP_SHAREHOLDER = Struct((("address", PUBKEY), ("share_bps", U16)))
PUMP_TRADE = Struct(
    (
        ("mint", PUBKEY),
        ("sol_amount", U64),
        ("token_amount", U64),
        ("is_buy", BOOL),
        ("user", PUBKEY),
        ("timestamp", I64),
        ("virtual_sol_reserves", U64),
        ("virtual_token_reserves", U64),
        ("real_sol_reserves", U64),
        ("real_token_reserves", U64),
        ("fee_recipient", PUBKEY),
        ("fee_basis_points", U64),
        ("fee", U64),
        ("creator", PUBKEY),
        ("creator_fee_basis_points", U64),
        ("creator_fee", U64),
        ("track_volume", BOOL),
        ("total_unclaimed_tokens", U64),
        ("total_claimed_tokens", U64),
        ("current_sol_volume", U64),
        ("last_update_timestamp", I64),
        ("ix_name", STRING),
        ("mayhem_mode", BOOL),
        ("cashback_fee_basis_points", U64),
        ("cashback", U64),
        ("buyback_fee_basis_points", U64),
        ("buyback_fee", U64),
        ("shareholders", Vec(PUMP_SHAREHOLDER)),
        ("quote_mint", PUBKEY),
        ("quote_amount", U64),
        ("virtual_quote_reserves", U64),
        ("real_quote_reserves", U64),
        ("holder_rewards_bps", U64),
        ("holder_rewards", U64),
        ("creator_fee_unclaimed", U64),
        ("quote_transfer_fee", U64),
        ("block0_fee", U64),
    )
)
PUMP_COMPLETE = Struct(
    (
        ("user", PUBKEY),
        ("mint", PUBKEY),
        ("bonding_curve", PUBKEY),
        ("timestamp", I64),
        ("quote_mint", PUBKEY),
    )
)
PUMP_AMM_MIGRATION = Struct(
    (
        ("user", PUBKEY),
        ("mint", PUBKEY),
        ("mint_amount", U64),
        ("sol_amount", U64),
        ("pool_migration_fee", U64),
        ("bonding_curve", PUBKEY),
        ("timestamp", I64),
        ("pool", PUBKEY),
        ("quote_mint", PUBKEY),
    )
)

# --- Raydium LaunchLab (raydium_launchpad/raydium_launchpad.json) -------------

LAUNCHLAB_MINT_PARAMS = Struct(
    (("decimals", U8), ("name", STRING), ("symbol", STRING), ("uri", STRING))
)
LAUNCHLAB_CONSTANT_CURVE = Struct(
    (
        ("supply", U64),
        ("total_base_sell", U64),
        ("total_quote_fund_raising", U64),
        ("migrate_type", U8),
    )
)
LAUNCHLAB_FIXED_CURVE = Struct(
    (("supply", U64), ("total_quote_fund_raising", U64), ("migrate_type", U8))
)
LAUNCHLAB_LINEAR_CURVE = Struct(
    (("supply", U64), ("total_quote_fund_raising", U64), ("migrate_type", U8))
)
LAUNCHLAB_CURVE_PARAMS = Enum(
    (
        ("Constant", Struct((("data", LAUNCHLAB_CONSTANT_CURVE),))),
        ("Fixed", Struct((("data", LAUNCHLAB_FIXED_CURVE),))),
        ("Linear", Struct((("data", LAUNCHLAB_LINEAR_CURVE),))),
    )
)
LAUNCHLAB_VESTING_PARAMS = Struct(
    (("total_locked_amount", U64), ("cliff_period", U64), ("unlock_period", U64))
)
LAUNCHLAB_AMM_CREATOR_FEE_ON = Enum((("QuoteToken", None), ("BothToken", None)))
LAUNCHLAB_POOL_CREATE = Struct(
    (
        ("pool_state", PUBKEY),
        ("creator", PUBKEY),
        ("config", PUBKEY),
        ("base_mint_param", LAUNCHLAB_MINT_PARAMS),
        ("curve_param", LAUNCHLAB_CURVE_PARAMS),
        ("vesting_param", LAUNCHLAB_VESTING_PARAMS),
        ("amm_fee_on", LAUNCHLAB_AMM_CREATOR_FEE_ON),
    )
)
LAUNCHLAB_TRADE_DIRECTION = Enum((("Buy", None), ("Sell", None)))
LAUNCHLAB_POOL_STATUS = Enum((("Fund", None), ("Migrate", None), ("Trade", None)))
LAUNCHLAB_TRADE = Struct(
    (
        ("pool_state", PUBKEY),
        ("total_base_sell", U64),
        ("virtual_base", U64),
        ("virtual_quote", U64),
        ("real_base_before", U64),
        ("real_quote_before", U64),
        ("real_base_after", U64),
        ("real_quote_after", U64),
        ("amount_in", U64),
        ("amount_out", U64),
        ("protocol_fee", U64),
        ("platform_fee", U64),
        ("creator_fee", U64),
        ("share_fee", U64),
        ("trade_direction", LAUNCHLAB_TRADE_DIRECTION),
        ("pool_status", LAUNCHLAB_POOL_STATUS),
        ("exact_in", BOOL),
    )
)

# --- Meteora DBC (dynamic-bonding-curve idl.json, SDK copy 0.2.2) -------------

DBC_INITIALIZE_POOL = Struct(
    (
        ("pool", PUBKEY),
        ("config", PUBKEY),
        ("creator", PUBKEY),
        ("base_mint", PUBKEY),
        ("pool_type", U8),
        ("activation_point", U64),
    )
)
DBC_CURVE_COMPLETE = Struct(
    (("pool", PUBKEY), ("config", PUBKEY), ("base_reserve", U64), ("quote_reserve", U64))
)

EVENTS: Final = (
    EventLayout(PUMP_FUN_PROGRAM, "CreateEvent", PUMP_CREATE),
    EventLayout(PUMP_FUN_PROGRAM, "TradeEvent", PUMP_TRADE),
    EventLayout(PUMP_FUN_PROGRAM, "CompleteEvent", PUMP_COMPLETE),
    EventLayout(PUMP_FUN_PROGRAM, "CompletePumpAmmMigrationEvent", PUMP_AMM_MIGRATION),
    EventLayout(RAYDIUM_LAUNCHLAB_PROGRAM, "PoolCreateEvent", LAUNCHLAB_POOL_CREATE),
    EventLayout(RAYDIUM_LAUNCHLAB_PROGRAM, "TradeEvent", LAUNCHLAB_TRADE),
    EventLayout(METEORA_DBC_PROGRAM, "EvtInitializePool", DBC_INITIALIZE_POOL),
    EventLayout(METEORA_DBC_PROGRAM, "EvtInitializePoolWithTransferHook", DBC_INITIALIZE_POOL),
    EventLayout(METEORA_DBC_PROGRAM, "EvtCurveComplete", DBC_CURVE_COMPLETE),
    EventLayout(METEORA_DBC_PROGRAM, "EvtCurveCompleteWithTransferHook", DBC_CURVE_COMPLETE),
)

# Lookup by (program, discriminator). The program is part of the key: pump.fun
# and LaunchLab both name an event `TradeEvent`, so they share a discriminator
# and differ only by the program that emitted them.
BY_PROGRAM: Final = {(event.program_id, event.discriminator): event for event in EVENTS}


def layout_for(program_id: str, discriminator: bytes) -> EventLayout | None:
    return BY_PROGRAM.get((program_id, discriminator))


# Every event the pinned pump.fun IDL declares (32), by name. Only the four
# above are decoded; the rest (fee, volume-accumulator, admin and quote-control
# events) carry nothing discovery uses. Naming them separates "a known event
# this stage ignores" from "an event no pinned IDL knows" (LIVE01: 141 pump.fun
# events were counted as undecoded without a name).
PUMP_FUN_EVENT_NAMES: Final = (
    "AddQuoteControlMintEvent",
    "AdminCtoEvent",
    "AdminSetIdlAuthorityEvent",
    "AdminUpdateTokenIncentivesEvent",
    "ClaimCashbackEvent",
    "ClaimTokenIncentivesEvent",
    "CloseUserVolumeAccumulatorEvent",
    "CollectCreatorFeeEvent",
    "CompleteEvent",
    "CompletePumpAmmMigrationEvent",
    "CreateEvent",
    "DistributeCreatorFeesEvent",
    "DistributeFeeToHoldersEvent",
    "ExtendAccountEvent",
    "InitUserVolumeAccumulatorEvent",
    "MigrateBondingCurveCreatorEvent",
    "MinimumDistributableFeeEvent",
    "PostCompleteBuyEvent",
    "RemoveQuoteControlMintEvent",
    "ReservedFeeRecipientsEvent",
    "SetCreatorEvent",
    "SetMetaplexCreatorEvent",
    "SetParamsEvent",
    "SetQuoteControlAdminEvent",
    "SetQuoteControlMintReservesEvent",
    "SetQuoteControlReservesAdminEvent",
    "SweepBondingCurveFeeEvent",
    "SyncUserVolumeAccumulatorEvent",
    "TradeEvent",
    "UpdateCreatorFeeConfigEvent",
    "UpdateGlobalAuthorityEvent",
    "UpdateMayhemVirtualParamsEvent",
)
KNOWN_EVENT_NAMES: Final = {
    (PUMP_FUN_PROGRAM, anchor_event_discriminator(name)): name for name in PUMP_FUN_EVENT_NAMES
}


def known_event_name(program_id: str, discriminator: bytes) -> str | None:
    """The IDL name of an event this stage does not decode, where the IDL has one."""
    return KNOWN_EVENT_NAMES.get((program_id, discriminator))


__all__ = [
    "BY_PROGRAM",
    "EVENTS",
    "Enum",
    "EventLayout",
    "KNOWN_EVENT_NAMES",
    "LayoutError",
    "PUMP_FUN_EVENT_NAMES",
    "Prim",
    "Struct",
    "Vec",
    "anchor_event_discriminator",
    "decode_struct",
    "known_event_name",
    "layout_for",
]
