"""Every decoded layout is the official IDL's, field by field; decoding is exact or nothing."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from src.solana.layouts import (
    BY_PROGRAM,
    EVENTS,
    PUMP_CREATE,
    Enum,
    LayoutError,
    Prim,
    Spec,
    Struct,
    Vec,
    anchor_event_discriminator,
    decode_struct,
    layout_for,
)
from src.solana.programs import (
    DBC_ACCOUNT_BASE_MINT,
    DBC_ACCOUNT_POOL,
    DBC_ACCOUNT_QUOTE_MINT,
    DBC_INITIALIZE,
    EVENT_IX_TAG_LE,
    LAUNCHLAB_ACCOUNT_BASE_MINT,
    LAUNCHLAB_ACCOUNT_POOL_STATE,
    LAUNCHLAB_ACCOUNT_QUOTE_MINT,
    LAUNCHLAB_INITIALIZE,
    METEORA_DBC_PROGRAM,
    PROGRAMS,
    PUMP_FUN_PROGRAM,
    RAYDIUM_LAUNCHLAB_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
)
from tests.solana.fixture_builder import encode, pump_create

EXCERPT = json.loads((Path(__file__).parent / "idl" / "excerpt.json").read_text())["programs"]


def _from_idl(idl_type: Any, types: dict[str, Any]) -> Spec:
    if isinstance(idl_type, str):
        return Prim(idl_type)
    if "vec" in idl_type:
        return Vec(_from_idl(idl_type["vec"], types))
    definition = types[idl_type["defined"]["name"]]["type"]
    return _definition(definition, types)


def _definition(definition: dict[str, Any], types: dict[str, Any]) -> Spec:
    if definition["kind"] == "struct":
        return Struct(tuple((f["name"], _from_idl(f["type"], types)) for f in definition["fields"]))
    return Enum(
        tuple(
            (
                variant["name"],
                Struct(tuple((f["name"], _from_idl(f["type"], types)) for f in variant["fields"]))
                if variant.get("fields")
                else None,
            )
            for variant in definition["variants"]
        )
    )


@pytest.mark.parametrize("layout", EVENTS, ids=lambda item: f"{item.program_id[:4]}-{item.name}")
def test_layout_equals_the_official_idl(layout):
    program = EXCERPT[layout.program_id]
    expected = _definition(program["types"][layout.name]["type"], program["types"])
    assert layout.struct == expected


@pytest.mark.parametrize("layout", EVENTS, ids=lambda item: f"{item.program_id[:4]}-{item.name}")
def test_discriminator_is_anchors_and_the_idls(layout):
    program = EXCERPT[layout.program_id]
    assert list(layout.discriminator) == program["events"][layout.name]
    assert layout.discriminator == anchor_event_discriminator(layout.name)


def test_excerpt_is_pinned_to_the_same_files_as_the_code():
    for program_id, program in PROGRAMS.items():
        assert EXCERPT[program_id]["commit"] == program.idl_commit
        assert EXCERPT[program_id]["sha256"] == program.idl_sha256
        assert EXCERPT[program_id]["version"] == program.idl_version


def test_creation_instruction_accounts_match_the_idl():
    launchlab = EXCERPT[RAYDIUM_LAUNCHLAB_PROGRAM]["instructions"]
    for discriminator, name in LAUNCHLAB_INITIALIZE.items():
        accounts = launchlab[name]["accounts"]
        assert list(discriminator) == launchlab[name]["discriminator"]
        assert accounts[LAUNCHLAB_ACCOUNT_POOL_STATE] == "pool_state"
        assert accounts[LAUNCHLAB_ACCOUNT_BASE_MINT] == "base_mint"
        assert accounts[LAUNCHLAB_ACCOUNT_QUOTE_MINT] == "quote_mint"
    assert launchlab["initialize_v2"]["fixed_addresses"]["base_token_program"] == SPL_TOKEN_PROGRAM
    assert (
        launchlab["initialize_with_token_2022"]["fixed_addresses"]["base_token_program"]
        == TOKEN_2022_PROGRAM
    )
    dbc = EXCERPT[METEORA_DBC_PROGRAM]["instructions"]
    for discriminator, name in DBC_INITIALIZE.items():
        accounts = dbc[name]["accounts"]
        assert list(discriminator) == dbc[name]["discriminator"]
        assert accounts[DBC_ACCOUNT_BASE_MINT] == "base_mint"
        assert accounts[DBC_ACCOUNT_QUOTE_MINT] == "quote_mint"
        assert accounts[DBC_ACCOUNT_POOL] == "pool"
        assert "event_authority" in accounts
    pump = EXCERPT[PUMP_FUN_PROGRAM]["instructions"]
    assert pump["create_v2"]["fixed_addresses"]["token_program"] == TOKEN_2022_PROGRAM
    assert "event_authority" in pump["create"]["accounts"]


def test_event_ix_tag_is_anchors():
    assert EVENT_IX_TAG_LE == sha256(b"anchor:event").digest()[:8][::-1]


def test_same_named_events_are_told_apart_by_program():
    """pump.fun and LaunchLab both emit `TradeEvent`: same discriminator, other layouts."""
    tag = anchor_event_discriminator("TradeEvent")
    pump = layout_for(PUMP_FUN_PROGRAM, tag)
    launchlab = layout_for(RAYDIUM_LAUNCHLAB_PROGRAM, tag)
    assert pump is not None and launchlab is not None and pump.struct != launchlab.struct
    assert layout_for(METEORA_DBC_PROGRAM, tag) is None
    assert len(BY_PROGRAM) == len(EVENTS)


def _create_body() -> bytes:
    return pump_create("L", datetime(2026, 12, 1, tzinfo=UTC))[8:]


def test_exact_payload_decodes():
    decoded = decode_struct(PUMP_CREATE, _create_body())
    assert decoded["symbol"] == "FXL" and decoded["depth"] == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body[:-1],  # ends early (an older, shorter layout)
        lambda body: body + b"\x00",  # trailing bytes (a newer, longer layout)
        lambda body: b"",
    ],
)
def test_inexact_payloads_are_refused(mutate):
    with pytest.raises(LayoutError):
        decode_struct(PUMP_CREATE, mutate(_create_body()))


def test_invalid_bool_enum_and_utf8_are_refused():
    flag = Struct((("flag", Prim("bool")),))
    with pytest.raises(LayoutError):
        decode_struct(flag, b"\x02")
    choice = Enum((("A", None), ("B", None)))
    with pytest.raises(LayoutError):
        decode_struct(Struct((("choice", choice),)), b"\x02")
    text = Struct((("text", Prim("string")),))
    with pytest.raises(LayoutError):
        decode_struct(text, (2).to_bytes(4, "little") + b"\xff\xfe")


def test_oversized_lengths_are_refused_before_reading():
    text = Struct((("text", Prim("string")),))
    with pytest.raises(LayoutError):
        decode_struct(text, (10**6).to_bytes(4, "little"))
    items = Struct((("items", Vec(Prim("u8"))),))
    with pytest.raises(LayoutError):
        decode_struct(items, (10**6).to_bytes(4, "little"))


def test_encoder_and_decoder_agree_on_signed_and_wide_integers():
    spec = Struct((("a", Prim("i64")), ("b", Prim("u128")), ("c", Prim("u16"))))
    value = {"a": -5, "b": 2**127 + 3, "c": 65535}
    assert decode_struct(spec, encode(spec, value)) == value
