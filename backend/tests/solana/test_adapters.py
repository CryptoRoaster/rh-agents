"""SOLANA_DISCOVERY: each adapter reports what its event states, and nothing it does not."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from src.solana.discovery import launchlab, meteora_dbc, pumpfun
from src.solana.discovery.common import AdapterRefusal, EventContext
from src.solana.discovery.models import (
    CurveKind,
    LaunchDetected,
    LaunchPhase,
    PhaseChanged,
    Side,
    TimeBasis,
    TradeObserved,
)
from src.solana.layouts import decode_struct, layout_for
from src.solana.programs import (
    METEORA_DBC_PROGRAM,
    PUMP_FUN_PROGRAM,
    RAYDIUM_LAUNCHLAB_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    WRAPPED_SOL_MINT,
    LaunchSource,
)
from src.solana.transactions import extract_events, from_get_transaction, from_logs_notification
from tests.solana.fixture_builder import (
    DBC_INIT_SPL,
    LAUNCHLAB_INITIALIZE_V2,
    PUMP_CREATE_V2,
    SOL,
    SUPPLY,
    V_SOL,
    V_TOKEN,
    PumpCurve,
    dbc_accounts,
    dbc_complete,
    dbc_create,
    get_transaction,
    key,
    launchlab_accounts,
    launchlab_create,
    launchlab_trade,
    logs_notification,
    pump_create,
    pump_phase,
)

CREATED = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
RECEIVED = CREATED + timedelta(seconds=9)
ADAPTERS = {
    PUMP_FUN_PROGRAM: pumpfun.decode,
    RAYDIUM_LAUNCHLAB_PROGRAM: launchlab.decode,
    METEORA_DBC_PROGRAM: meteora_dbc.decode,
}


def decode_all(envelope):
    results = []
    for raw in extract_events(envelope).events:
        layout = layout_for(raw.program_id, raw.payload[:8])
        assert layout is not None
        fields = decode_struct(layout.struct, raw.payload[8:])
        results.append(ADAPTERS[raw.program_id](fields, EventContext(envelope, raw, layout.name)))
    return results


def full(program, outer_data, accounts, payload, *, block_time=CREATED, cpi_only=True):
    return from_get_transaction(
        get_transaction(
            "adapter",
            slot=99,
            block_time=block_time,
            program=program,
            outer_data=outer_data,
            outer_accounts=accounts,
            payloads=[payload],
            log_carrier=not cpi_only,
        ),
        received_at=RECEIVED,
        is_fixture=True,
    )


def logs_only(program, payload):
    return from_logs_notification(
        logs_notification("adapter-logs", slot=5, program=program, payloads=[payload]),
        received_at=RECEIVED,
        is_fixture=True,
    )


PUMP_ACCOUNTS = [key("mint-P"), key("curve-P")]


def test_pump_creation_records_identity_phase_supply_price_and_clock():
    (launch,) = decode_all(
        full(PUMP_FUN_PROGRAM, PUMP_CREATE_V2, PUMP_ACCOUNTS, pump_create("P", CREATED))
    )
    assert isinstance(launch, LaunchDetected)
    assert launch.chain == "solana" and launch.network == "mainnet-beta"
    assert (
        launch.source == LaunchSource.PUMP_FUN and launch.curve_kind == CurveKind.PUMP_BONDING_CURVE
    )
    assert launch.mint == key("mint-P") and launch.curve_account == key("curve-P")
    assert launch.phase == LaunchPhase.BONDING_CURVE
    assert launch.created_at == CREATED and launch.created_at_basis == TimeBasis.EVENT_TIMESTAMP
    assert launch.supply_raw == SUPPLY and launch.token_program == TOKEN_2022_PROGRAM
    assert launch.price is not None
    assert (launch.price.quote_raw, launch.price.base_raw) == (V_SOL, V_TOKEN)
    assert launch.price.quote_mint == WRAPPED_SOL_MINT
    # Not in the event, so UNKNOWN — never assumed (pump tokens are not given 6 decimals).
    assert launch.decimals is None and launch.liquidity_quote_raw is None
    assert launch.missing == ("decimals", "liquidity_quote_raw")
    assert launch.evidence.payload_sha256 and launch.evidence.block_time == CREATED


def test_pump_price_is_unknown_when_its_two_quote_fields_disagree():
    (launch,) = decode_all(
        full(
            PUMP_FUN_PROGRAM,
            PUMP_CREATE_V2,
            PUMP_ACCOUNTS,
            pump_create("P", CREATED, quote_disagrees=True),
        )
    )
    assert launch.price is None and "price" in launch.missing
    assert launch.flags == (pumpfun.VIRTUAL_QUOTE_DISAGREES,)


def test_pump_creation_time_falls_back_to_block_time_then_unknown():
    bogus = pump_create("P", datetime(1999, 1, 1, tzinfo=UTC))
    (launch,) = decode_all(full(PUMP_FUN_PROGRAM, PUMP_CREATE_V2, PUMP_ACCOUNTS, bogus))
    assert launch.created_at == CREATED and launch.created_at_basis == TimeBasis.BLOCK_TIME
    (launch,) = decode_all(logs_only(PUMP_FUN_PROGRAM, bogus))
    assert launch.created_at is None and launch.created_at_basis is None
    assert "created_at" in launch.missing


def test_pump_trade_records_trader_side_amounts_and_reserves():
    curve = PumpCurve("P")
    curve.trade("w0", 2 * SOL, CREATED)
    payload = curve.trade("w1", SOL, CREATED + timedelta(seconds=5))
    (trade,) = decode_all(full(PUMP_FUN_PROGRAM, b"\x00" * 8, PUMP_ACCOUNTS, payload))
    assert isinstance(trade, TradeObserved)
    assert trade.side == Side.BUY and trade.trader == key("wallet-w1")
    assert trade.quote_raw == SOL and trade.base_raw > 0
    assert trade.liquidity_quote_raw == 3 * SOL
    assert trade.curve_account is None and trade.mint == key("mint-P")
    sell = curve.trade("w1", SOL // 2, CREATED + timedelta(seconds=9), buy=False)
    (trade,) = decode_all(full(PUMP_FUN_PROGRAM, b"\x00" * 8, PUMP_ACCOUNTS, sell))
    assert trade.side == Side.SELL and trade.liquidity_quote_raw == 5 * SOL // 2


@pytest.mark.parametrize(
    ("migrated", "phase"), [(False, LaunchPhase.CURVE_COMPLETE), (True, LaunchPhase.MIGRATED)]
)
def test_pump_phase_events(migrated, phase):
    (change,) = decode_all(
        full(
            PUMP_FUN_PROGRAM,
            b"\x00" * 8,
            PUMP_ACCOUNTS,
            pump_phase("P", CREATED, migrated=migrated),
        )
    )
    assert isinstance(change, PhaseChanged) and change.phase == phase
    assert change.curve_account == key("curve-P")


def test_launchlab_mint_comes_from_the_creating_instruction():
    envelope = full(
        RAYDIUM_LAUNCHLAB_PROGRAM,
        LAUNCHLAB_INITIALIZE_V2,
        launchlab_accounts("Q"),
        launchlab_create("Q"),
    )
    (launch,) = decode_all(envelope)
    assert launch.source == LaunchSource.RAYDIUM_LAUNCHLAB
    assert launch.curve_account == key("launchlab-pool-Q") and launch.mint == key("mint-Q")
    assert launch.quote_mint == WRAPPED_SOL_MINT and launch.token_program == SPL_TOKEN_PROGRAM
    assert launch.decimals == 6 and launch.supply_raw == SUPPLY
    assert launch.created_at_basis == TimeBasis.BLOCK_TIME
    assert launch.price is None  # the curve formula is not in the IDL: no estimate


def test_launchlab_mint_stays_unknown_in_logs_only_or_without_its_instruction():
    (launch,) = decode_all(logs_only(RAYDIUM_LAUNCHLAB_PROGRAM, launchlab_create("Q")))
    assert launch.mint is None and launch.flags == (launchlab.MINT_UNRESOLVED_LOGS_ONLY,)
    other_pool = launchlab_accounts("R")  # an initialize for another pool
    (launch,) = decode_all(
        full(RAYDIUM_LAUNCHLAB_PROGRAM, LAUNCHLAB_INITIALIZE_V2, other_pool, launchlab_create("Q"))
    )
    assert launch.mint is None and launch.flags == (launchlab.MINT_UNRESOLVED_NO_INSTRUCTION,)


def test_launchlab_trade_has_phase_and_liquidity_but_no_trader():
    (trade,) = decode_all(
        full(
            RAYDIUM_LAUNCHLAB_PROGRAM,
            b"\x00" * 8,
            launchlab_accounts("Q"),
            launchlab_trade("Q", SOL, 5, 3 * SOL),
        )
    )
    assert trade.trader is None and trade.phase == LaunchPhase.BONDING_CURVE
    assert (trade.side, trade.quote_raw, trade.base_raw, trade.liquidity_quote_raw) == (
        Side.BUY,
        SOL,
        5,
        3 * SOL,
    )
    assert trade.curve_account == key("launchlab-pool-Q")


def test_dbc_creation_and_completion():
    (launch,) = decode_all(
        full(METEORA_DBC_PROGRAM, DBC_INIT_SPL, dbc_accounts("S"), dbc_create("S"))
    )
    assert (
        launch.source == LaunchSource.METEORA_DBC
        and launch.curve_kind == CurveKind.DBC_VIRTUAL_POOL
    )
    assert launch.mint == key("mint-S") and launch.quote_mint == WRAPPED_SOL_MINT
    assert launch.token_program == SPL_TOKEN_PROGRAM and launch.supply_raw is None
    (change,) = decode_all(
        full(METEORA_DBC_PROGRAM, b"\x00" * 8, dbc_accounts("S"), dbc_complete("S"))
    )
    assert change.phase == LaunchPhase.CURVE_COMPLETE and change.mint is None


def test_dbc_event_contradicting_its_instruction_is_refused():
    envelope = full(
        METEORA_DBC_PROGRAM,
        DBC_INIT_SPL,
        dbc_accounts("S", base_mint=key("mint-X")),
        dbc_create("S"),
    )
    with pytest.raises(AdapterRefusal) as refusal:
        decode_all(envelope)
    assert refusal.value.code == "DBC_MINT_INSTRUCTION_MISMATCH"


def test_records_refuse_inconsistent_facts():
    (launch,) = decode_all(
        full(PUMP_FUN_PROGRAM, PUMP_CREATE_V2, PUMP_ACCOUNTS, pump_create("P", CREATED))
    )
    with pytest.raises(ValidationError):
        LaunchDetected.model_validate(
            {**launch.model_dump(exclude={"missing"}), "created_at_basis": None}
        )
    with pytest.raises(ValidationError):
        LaunchDetected.model_validate({**launch.model_dump(exclude={"missing"}), "mint": "1" * 32})
    with pytest.raises(ValidationError):
        LaunchDetected.model_validate(
            {**launch.model_dump(exclude={"missing"}), "mint": launch.mint.lower()}
        )
