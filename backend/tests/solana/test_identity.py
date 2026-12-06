"""SOLANA_IDENTITY: addresses and signatures are validated strictly and never normalised."""

from hashlib import sha256, sha512

import pytest
from pydantic import TypeAdapter, ValidationError

from src.markets.models import PoolLocatorIdentity, PoolLocatorKind
from src.solana.address import (
    ZERO_ADDRESS,
    AccountAddress,
    Base58Error,
    SolanaAddress,
    TransactionSignature,
    b58decode,
    b58encode,
    decode_fixed,
    is_address,
)
from src.solana.programs import (
    METEORA_DBC_PROGRAM,
    PROGRAMS,
    PUMP_FUN_PROGRAM,
    RAYDIUM_LAUNCHLAB_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    WRAPPED_SOL_MINT,
)

ADDRESS = TypeAdapter(SolanaAddress)
ACCOUNT = TypeAdapter(AccountAddress)
SIGNATURE = TypeAdapter(TransactionSignature)


@pytest.mark.parametrize(
    "address",
    [
        PUMP_FUN_PROGRAM,
        RAYDIUM_LAUNCHLAB_PROGRAM,
        METEORA_DBC_PROGRAM,
        SPL_TOKEN_PROGRAM,
        TOKEN_2022_PROGRAM,
        WRAPPED_SOL_MINT,
    ],
)
def test_documented_program_ids_are_canonical_32_byte_keys(address):
    assert len(decode_fixed(address, 32)) == 32
    assert ADDRESS.validate_python(address) == address


def test_round_trip_keeps_leading_zero_bytes():
    for data in (b"\x00" * 32, b"\x00\x00" + bytes(range(30)), bytes(range(32))):
        assert b58decode(b58encode(data)) == data


def test_an_address_is_case_sensitive_and_never_lowercased():
    """The EVM contracts lowercase addresses; doing so here names another key or none."""
    lowered = WRAPPED_SOL_MINT.lower()
    assert ADDRESS.validate_python(WRAPPED_SOL_MINT) == WRAPPED_SOL_MINT
    assert not is_address(lowered) or decode_fixed(lowered, 32) != decode_fixed(
        WRAPPED_SOL_MINT, 32
    )
    upper = PUMP_FUN_PROGRAM.upper()
    assert not is_address(upper) or upper == PUMP_FUN_PROGRAM


@pytest.mark.parametrize(
    "text",
    [
        "0x" + "ab" * 20,  # an EVM address
        "0" * 32,  # outside the alphabet
        "O" * 32,
        "I" * 32,
        "l" * 32,
        b58encode(b"\x07" * 33),  # 33 bytes
        b58encode(b"\x07" * 31),  # 31 bytes
        " " + PUMP_FUN_PROGRAM,
        PUMP_FUN_PROGRAM + "\n",
        "",
    ],
)
def test_malformed_addresses_are_refused(text):
    assert not is_address(text)
    with pytest.raises(ValidationError):
        ADDRESS.validate_python(text)


def test_a_leading_one_is_a_zero_byte_and_part_of_the_key():
    """Dropping or adding a leading "1" changes the length: never the same key."""
    body = sha256(b"x").digest()[1:]
    key = "1" + b58encode(body)
    assert decode_fixed(key, 32) == b"\x00" + body
    with pytest.raises(Base58Error):
        decode_fixed(key[1:], 32)
    with pytest.raises(Base58Error):
        decode_fixed("1" + key, 32)


def test_strict_types_refuse_non_text():
    for value in (None, 123, b"abc", [PUMP_FUN_PROGRAM]):
        with pytest.raises(ValidationError):
            ADDRESS.validate_python(value)


def test_the_zero_key_is_an_address_but_never_a_mint_pool_or_curve():
    assert ADDRESS.validate_python(ZERO_ADDRESS) == ZERO_ADDRESS
    with pytest.raises(ValidationError):
        ACCOUNT.validate_python(ZERO_ADDRESS)


def test_signatures_are_64_byte_base58_and_never_zero():
    good = b58encode(sha512(b"sig").digest())
    assert SIGNATURE.validate_python(good) == good
    for bad in (
        PUMP_FUN_PROGRAM,
        b58encode(b"\x00" * 64),
        b58encode(b"\x09" * 63),
        b58encode(b"\x09" * 65),
    ):
        with pytest.raises(ValidationError):
            SIGNATURE.validate_python(bad)


def test_decoder_bounds_its_input_before_any_arithmetic():
    with pytest.raises(Base58Error):
        b58decode("2" * 10_000)


def test_every_program_has_pinned_provenance():
    assert set(PROGRAMS) == {PUMP_FUN_PROGRAM, RAYDIUM_LAUNCHLAB_PROGRAM, METEORA_DBC_PROGRAM}
    for program_id, program in PROGRAMS.items():
        assert program.program_id == program_id
        assert len(program.idl_commit) == 40 and len(program.idl_sha256) == 64
        assert program.idl_repository.startswith("https://github.com/")


def test_evm_pool_locators_still_refuse_solana_addresses():
    """Robinhood's EVM contract is unchanged: a Solana key is not an EVM locator."""
    with pytest.raises(ValidationError):
        PoolLocatorIdentity(
            kind=PoolLocatorKind.CONTRACT_ADDRESS, value=PUMP_FUN_PROGRAM, venue="pumpfun"
        )
