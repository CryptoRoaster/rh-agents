"""Builds the Stage 01 offline fixtures: SYNTHETIC transactions, not chain data.

Every address, signature, amount and time below is made up and derived
deterministically from a label (sha256 / sha512), so the fixtures reproduce
byte for byte. They follow the real JSON-RPC shapes (`getTransaction` with
`encoding: "json"`, `logsNotification`) and the real event layouts, so they
exercise the decoder exactly as live data would — but nothing here was ever
on a chain, and nothing in them may be read as a market observation.

Run `uv run python -m tests.solana.fixture_builder` to rewrite
`tests/solana/fixtures/stage01_stream.json`; `test_fixtures_are_reproducible`
fails when the committed file and this builder disagree.
"""

import base64
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256, sha512
from pathlib import Path
from typing import Any

from src.solana.address import b58decode, b58encode
from src.solana.layouts import (
    DBC_CURVE_COMPLETE,
    DBC_INITIALIZE_POOL,
    LAUNCHLAB_POOL_CREATE,
    LAUNCHLAB_TRADE,
    PUMP_AMM_MIGRATION,
    PUMP_COMPLETE,
    PUMP_CREATE,
    PUMP_TRADE,
    Enum,
    Prim,
    Spec,
    Struct,
    Vec,
    anchor_event_discriminator,
)
from src.solana.programs import (
    EVENT_IX_TAG_LE,
    METEORA_DBC_PROGRAM,
    PUMP_FUN_PROGRAM,
    RAYDIUM_LAUNCHLAB_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    WRAPPED_SOL_MINT,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "stage01_stream.json"
T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
NOW = T0 + timedelta(seconds=420)
LABEL = "SYNTHETIC FIXTURE - made-up Solana-shaped data, never on any chain"
SOL = 1_000_000_000


def key(label: str) -> str:
    return b58encode(sha256(f"fixture-key:{label}".encode()).digest())


def signature(label: str) -> str:
    return b58encode(sha512(f"fixture-sig:{label}".encode()).digest())


# --- Borsh encoding, the inverse of src.solana.layouts' decoder ---------------


def encode(spec: Spec, value: Any) -> bytes:
    if isinstance(spec, Prim):
        sizes = {"u8": 1, "u16": 2, "u32": 4, "u64": 8, "i64": 8, "u128": 16}
        if spec.kind in sizes:
            return int(value).to_bytes(sizes[spec.kind], "little", signed=spec.kind == "i64")
        if spec.kind == "bool":
            return b"\x01" if value else b"\x00"
        if spec.kind == "pubkey":
            return b58decode(value)
        data = value.encode()
        return len(data).to_bytes(4, "little") + data
    if isinstance(spec, Vec):
        return len(value).to_bytes(4, "little") + b"".join(encode(spec.item, v) for v in value)
    if isinstance(spec, Struct):
        return b"".join(encode(field, value[name]) for name, field in spec.fields)
    assert isinstance(spec, Enum)
    names = [name for name, _ in spec.variants]
    index = names.index(value["variant"])
    fields = spec.variants[index][1]
    return bytes([index]) + (encode(fields, value) if fields is not None else b"")


def event(name: str, spec: Struct, value: dict[str, Any]) -> bytes:
    return anchor_event_discriminator(name) + encode(spec, value)


# --- Transaction shapes --------------------------------------------------------

FEE_PAYER = key("fee-payer")
EVENT_AUTHORITY = {
    PUMP_FUN_PROGRAM: key("pump-event-authority"),
    RAYDIUM_LAUNCHLAB_PROGRAM: key("launchlab-event-authority"),
    METEORA_DBC_PROGRAM: key("dbc-event-authority"),
}


def _logs(
    program: str, payloads: list[bytes], *, log_carrier: bool, cpi_carrier: bool
) -> list[str]:
    lines = [f"Program {program} invoke [1]", "Program log: Instruction: fixture"]
    for payload in payloads:
        if log_carrier:
            lines.append("Program data: " + base64.b64encode(payload).decode())
        if cpi_carrier:
            lines += [f"Program {program} invoke [2]", f"Program {program} success"]
    lines += [
        f"Program {program} consumed 50000 of 200000 compute units",
        f"Program {program} success",
    ]
    return lines


def get_transaction(
    label: str,
    *,
    slot: int,
    block_time: datetime | None,
    program: str,
    outer_data: bytes,
    outer_accounts: list[str],
    payloads: list[bytes],
    log_carrier: bool = True,
    cpi_carrier: bool = True,
    err: object = None,
) -> dict[str, Any]:
    keys: list[str] = []
    for item in [FEE_PAYER, *outer_accounts, program, EVENT_AUTHORITY[program]]:
        if item not in keys:
            keys.append(item)
    # The last two keys travel as v0 lookup-table addresses, so the decoder
    # must resolve indexes past the static keys.
    static, loaded = keys[:-2], keys[-2:]
    index = {item: position for position, item in enumerate(keys)}
    inner = [
        {
            "programIdIndex": index[program],
            "accounts": [index[EVENT_AUTHORITY[program]]],
            "data": b58encode(EVENT_IX_TAG_LE + payload),
            "stackHeight": 2,
        }
        for payload in payloads
        if cpi_carrier
    ]
    return {
        "slot": slot,
        "blockTime": int(block_time.timestamp()) if block_time is not None else None,
        "transaction": {
            "signatures": [signature(label)],
            "message": {
                "accountKeys": static,
                "instructions": [
                    {
                        "programIdIndex": index[program],
                        "accounts": [index[item] for item in outer_accounts],
                        "data": b58encode(outer_data),
                        "stackHeight": None,
                    }
                ],
            },
        },
        "meta": {
            "err": err,
            "logMessages": _logs(
                program, payloads, log_carrier=log_carrier, cpi_carrier=cpi_carrier
            ),
            "innerInstructions": [{"index": 0, "instructions": inner}] if inner else [],
            "loadedAddresses": {"writable": [], "readonly": loaded},
        },
    }


def logs_notification(
    label: str, *, slot: int, program: str, payloads: list[bytes]
) -> dict[str, Any]:
    return {
        "context": {"slot": slot},
        "value": {
            "signature": signature(label),
            "err": None,
            "logs": _logs(program, payloads, log_carrier=True, cpi_carrier=False),
        },
    }


# --- Events ----------------------------------------------------------------------

PUMP_CREATE_V2 = bytes([214, 144, 76, 236, 95, 139, 49, 180])
PUMP_BUY = bytes([102, 6, 61, 18, 1, 218, 235, 234])
LAUNCHLAB_INITIALIZE_V2 = bytes([67, 153, 175, 39, 218, 16, 38, 32])
LAUNCHLAB_BUY_EXACT_IN = bytes([250, 234, 13, 123, 213, 156, 19, 236])
DBC_INIT_SPL = bytes([140, 85, 215, 176, 102, 54, 104, 79])

# Documented pump.fun Global defaults (PUMP_PROGRAM_README, mainnet snapshot).
V_TOKEN, V_SOL, R_TOKEN, SUPPLY = 1_073_000_000_000_000, 30 * SOL, 793_100_000_000_000, 10**15


def pump_create(
    token: str,
    at: datetime,
    *,
    quote_disagrees: bool = False,
    quote_mint: str = WRAPPED_SOL_MINT,
    virtual_quote: int | None = None,
) -> bytes:
    return event(
        "CreateEvent",
        PUMP_CREATE,
        {
            "name": f"Fixture {token}",
            "symbol": f"FX{token}",
            "uri": f"https://fixture.invalid/{token}.json",
            "mint": key(f"mint-{token}"),
            "bonding_curve": key(f"curve-{token}"),
            "user": key(f"creator-{token}"),
            "creator": key(f"creator-{token}"),
            "timestamp": int(at.timestamp()),
            "virtual_token_reserves": V_TOKEN,
            "virtual_sol_reserves": V_SOL,
            "real_token_reserves": R_TOKEN,
            "token_total_supply": SUPPLY,
            "token_program": TOKEN_2022_PROGRAM,
            "is_mayhem_mode": False,
            "is_cashback_enabled": False,
            "quote_mint": quote_mint,
            "virtual_quote_reserves": virtual_quote
            if virtual_quote is not None
            else V_SOL + (1 if quote_disagrees else 0),
            "creator_fee_bps": 30,
            "is_holder_reward": False,
            "depth": 1,
        },
    )


class PumpCurve:
    """A constant-product walk over the fixture curve, to keep reserves coherent."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.v_token, self.v_sol, self.real_sol = V_TOKEN, V_SOL, 0

    def trade(self, trader: str, sol: int, at: datetime, *, buy: bool = True) -> bytes:
        product = self.v_token * self.v_sol
        if buy:
            tokens = self.v_token - product // (self.v_sol + sol)
            self.v_sol += sol
            self.v_token -= tokens
            self.real_sol += sol
        else:
            tokens = product // (self.v_sol - sol) - self.v_token
            self.v_sol -= sol
            self.v_token += tokens
            self.real_sol -= sol
        return event(
            "TradeEvent",
            PUMP_TRADE,
            {
                "mint": key(f"mint-{self.token}"),
                "sol_amount": sol,
                "token_amount": tokens,
                "is_buy": buy,
                "user": key(f"wallet-{trader}"),
                "timestamp": int(at.timestamp()),
                "virtual_sol_reserves": self.v_sol,
                "virtual_token_reserves": self.v_token,
                "real_sol_reserves": self.real_sol,
                "real_token_reserves": R_TOKEN,
                "fee_recipient": key("fee-recipient"),
                "fee_basis_points": 95,
                "fee": sol * 95 // 10_000,
                "creator": key(f"creator-{self.token}"),
                "creator_fee_basis_points": 30,
                "creator_fee": sol * 30 // 10_000,
                "track_volume": True,
                "total_unclaimed_tokens": 0,
                "total_claimed_tokens": 0,
                "current_sol_volume": 0,
                "last_update_timestamp": int(at.timestamp()),
                "ix_name": "buy" if buy else "sell",
                "mayhem_mode": False,
                "cashback_fee_basis_points": 0,
                "cashback": 0,
                "buyback_fee_basis_points": 0,
                "buyback_fee": 0,
                "shareholders": [],
                "quote_mint": WRAPPED_SOL_MINT,
                "quote_amount": sol,
                "virtual_quote_reserves": self.v_sol,
                "real_quote_reserves": self.real_sol,
                "holder_rewards_bps": 0,
                "holder_rewards": 0,
                "creator_fee_unclaimed": 0,
                "quote_transfer_fee": 0,
                "block0_fee": 0,
            },
        )


def pump_phase(token: str, at: datetime, *, migrated: bool) -> bytes:
    if migrated:
        return event(
            "CompletePumpAmmMigrationEvent",
            PUMP_AMM_MIGRATION,
            {
                "user": key("migrator"),
                "mint": key(f"mint-{token}"),
                "mint_amount": 206_900_000_000_000,
                "sol_amount": 85 * SOL,
                "pool_migration_fee": 15_000_000,
                "bonding_curve": key(f"curve-{token}"),
                "timestamp": int(at.timestamp()),
                "pool": key(f"pumpswap-pool-{token}"),
                "quote_mint": WRAPPED_SOL_MINT,
            },
        )
    return event(
        "CompleteEvent",
        PUMP_COMPLETE,
        {
            "user": key("last-buyer"),
            "mint": key(f"mint-{token}"),
            "bonding_curve": key(f"curve-{token}"),
            "timestamp": int(at.timestamp()),
            "quote_mint": WRAPPED_SOL_MINT,
        },
    )


def launchlab_accounts(token: str) -> list[str]:
    names = (
        "payer creator global_config platform_config authority pool_state base_mint quote_mint "
        "base_vault quote_vault metadata_account base_token_program quote_token_program "
        "metadata_program system_program rent_program event_authority program"
    ).split()
    fixed = {
        "pool_state": key(f"launchlab-pool-{token}"),
        "base_mint": key(f"mint-{token}"),
        "quote_mint": WRAPPED_SOL_MINT,
        "base_token_program": SPL_TOKEN_PROGRAM,
        "quote_token_program": SPL_TOKEN_PROGRAM,
        "event_authority": EVENT_AUTHORITY[RAYDIUM_LAUNCHLAB_PROGRAM],
        "program": RAYDIUM_LAUNCHLAB_PROGRAM,
        "payer": FEE_PAYER,
    }
    return [fixed.get(name, key(f"launchlab-{name}-{token}")) for name in names]


def launchlab_create(token: str) -> bytes:
    return event(
        "PoolCreateEvent",
        LAUNCHLAB_POOL_CREATE,
        {
            "pool_state": key(f"launchlab-pool-{token}"),
            "creator": key(f"launchlab-creator-{token}"),
            "config": key("launchlab-config"),
            "base_mint_param": {
                "decimals": 6,
                "name": f"Fixture {token}",
                "symbol": f"FX{token}",
                "uri": f"https://fixture.invalid/{token}.json",
            },
            "curve_param": {
                "variant": "Constant",
                "data": {
                    "supply": SUPPLY,
                    "total_base_sell": 793_100_000_000_000,
                    "total_quote_fund_raising": 85 * SOL,
                    "migrate_type": 1,
                },
            },
            "vesting_param": {"total_locked_amount": 0, "cliff_period": 0, "unlock_period": 0},
            "amm_fee_on": {"variant": "QuoteToken"},
        },
    )


def launchlab_trade(token: str, quote_in: int, base_out: int, real_quote_after: int) -> bytes:
    return event(
        "TradeEvent",
        LAUNCHLAB_TRADE,
        {
            "pool_state": key(f"launchlab-pool-{token}"),
            "total_base_sell": 793_100_000_000_000,
            "virtual_base": V_TOKEN,
            "virtual_quote": V_SOL,
            "real_base_before": 0,
            "real_quote_before": real_quote_after - quote_in,
            "real_base_after": base_out,
            "real_quote_after": real_quote_after,
            "amount_in": quote_in,
            "amount_out": base_out,
            "protocol_fee": 0,
            "platform_fee": 0,
            "creator_fee": 0,
            "share_fee": 0,
            "trade_direction": {"variant": "Buy"},
            "pool_status": {"variant": "Fund"},
            "exact_in": True,
        },
    )


def dbc_accounts(token: str, *, base_mint: str | None = None) -> list[str]:
    names = (
        "config pool_authority creator base_mint quote_mint pool base_vault quote_vault "
        "mint_metadata metadata_program payer token_quote_program token_program system_program "
        "event_authority program"
    ).split()
    fixed = {
        "config": key("dbc-config"),
        "creator": key(f"dbc-creator-{token}"),
        "base_mint": base_mint or key(f"mint-{token}"),
        "quote_mint": WRAPPED_SOL_MINT,
        "pool": key(f"dbc-pool-{token}"),
        "token_quote_program": SPL_TOKEN_PROGRAM,
        "token_program": SPL_TOKEN_PROGRAM,
        "event_authority": EVENT_AUTHORITY[METEORA_DBC_PROGRAM],
        "program": METEORA_DBC_PROGRAM,
        "payer": FEE_PAYER,
    }
    return [fixed.get(name, key(f"dbc-{name}-{token}")) for name in names]


def dbc_create(token: str) -> bytes:
    return event(
        "EvtInitializePool",
        DBC_INITIALIZE_POOL,
        {
            "pool": key(f"dbc-pool-{token}"),
            "config": key("dbc-config"),
            "creator": key(f"dbc-creator-{token}"),
            "base_mint": key(f"mint-{token}"),
            "pool_type": 0,
            "activation_point": 0,
        },
    )


def dbc_complete(token: str) -> bytes:
    return event(
        "EvtCurveComplete",
        DBC_CURVE_COMPLETE,
        {
            "pool": key(f"dbc-pool-{token}"),
            "config": key("dbc-config"),
            "base_reserve": 200_000_000_000_000,
            "quote_reserve": 85 * SOL,
        },
    )


# --- The stream ------------------------------------------------------------------


def _item(kind: str, received: datetime, payload: dict[str, Any], note: str) -> dict[str, Any]:
    return {"kind": kind, "received_at": received.isoformat(), "note": note, "payload": payload}


def _at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def build() -> dict[str, Any]:
    items: list[tuple[datetime, dict[str, Any]]] = []
    slot = 380_000_000

    def tx(label: str, seconds: int, received: int, **kwargs: Any) -> dict[str, Any]:
        return get_transaction(label, slot=slot + seconds * 2, block_time=_at(seconds), **kwargs)

    pump_accounts = lambda token: [key(f"mint-{token}"), key(f"curve-{token}")]  # noqa: E731

    # A: pump.fun launch found 12 s after creation, by both carriers.
    create_a = tx(
        "create-A",
        0,
        12,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=pump_accounts("A"),
        payloads=[pump_create("A", _at(0))],
    )
    items.append((_at(12), _item("GET_TRANSACTION", _at(12), create_a, "pump.fun create A")))
    curve = PumpCurve("A")
    plan = [
        ("creator-A", 2 * SOL, 20),
        ("w1", 1 * SOL, 60),
        ("w2", SOL // 2, 130),
        ("w3", SOL, 170),
        ("w4", 3 * SOL // 2, 200),
        ("w5", SOL // 2, 240),
        ("w6", SOL, 280),
        ("w1", SOL // 2, 320, False),
        ("w7", 2 * SOL, 360),
        ("w2", SOL, 400),
    ]
    for number, (trader, sol, seconds, *side) in enumerate(plan):
        payload = tx(
            f"trade-A-{number}",
            seconds,
            seconds + 2,
            program=PUMP_FUN_PROGRAM,
            outer_data=PUMP_BUY,
            outer_accounts=pump_accounts("A"),
            payloads=[curve.trade(trader, sol, _at(seconds), buy=not side or side[0])],
        )
        received = _at(seconds + 2)
        items.append(
            (received, _item("GET_TRANSACTION", received, payload, f"pump.fun trade A#{number}"))
        )
    # The same creation delivered again (a provider replay).
    items.append((_at(40), _item("GET_TRANSACTION", _at(40), create_a, "replay of create A")))

    # B: pump.fun launch seen in logs only, 45 s after its program clock.
    b = logs_notification(
        "create-B", slot=slot + 120, program=PUMP_FUN_PROGRAM, payloads=[pump_create("B", _at(60))]
    )
    items.append(
        (_at(105), _item("LOGS_NOTIFICATION", _at(105), b, "pump.fun create B, logs only"))
    )

    # C: found late (120 s), then completes its curve and migrates.
    create_c = tx(
        "create-C",
        90,
        210,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=pump_accounts("C"),
        payloads=[pump_create("C", _at(90))],
    )
    items.append((_at(210), _item("GET_TRANSACTION", _at(210), create_c, "pump.fun create C")))
    for label, seconds, migrated in (("complete-C", 300, False), ("migrate-C", 310, True)):
        payload = tx(
            label,
            seconds,
            seconds + 1,
            program=PUMP_FUN_PROGRAM,
            outer_data=PUMP_BUY,
            outer_accounts=pump_accounts("C"),
            payloads=[pump_phase("C", _at(seconds), migrated=migrated)],
        )
        items.append((_at(seconds + 1), _item("GET_TRANSACTION", _at(seconds + 1), payload, label)))

    # D: pump.fun launch whose two quote-reserve fields disagree: no price.
    create_d = tx(
        "create-D",
        125,
        130,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=pump_accounts("D"),
        payloads=[pump_create("D", _at(125), quote_disagrees=True)],
    )
    items.append((_at(130), _item("GET_TRANSACTION", _at(130), create_d, "pump.fun create D")))

    # E: LaunchLab pool, mint resolved from initialize_v2's accounts (CPI carrier only).
    create_e = tx(
        "create-E",
        148,
        150,
        program=RAYDIUM_LAUNCHLAB_PROGRAM,
        outer_data=LAUNCHLAB_INITIALIZE_V2,
        outer_accounts=launchlab_accounts("E"),
        payloads=[launchlab_create("E")],
        log_carrier=False,
    )
    items.append((_at(150), _item("GET_TRANSACTION", _at(150), create_e, "LaunchLab create E")))
    raised = 0
    for number, (quote_in, seconds) in enumerate(((2 * SOL, 180), (SOL, 230), (4 * SOL, 290))):
        raised += quote_in
        payload = tx(
            f"trade-E-{number}",
            seconds,
            seconds + 3,
            program=RAYDIUM_LAUNCHLAB_PROGRAM,
            outer_data=LAUNCHLAB_BUY_EXACT_IN,
            outer_accounts=launchlab_accounts("E"),
            payloads=[launchlab_trade("E", quote_in, quote_in * 20_000, raised)],
            log_carrier=False,
        )
        items.append(
            (
                _at(seconds + 3),
                _item("GET_TRANSACTION", _at(seconds + 3), payload, f"LaunchLab trade E#{number}"),
            )
        )

    # F: LaunchLab pool seen in logs only: no mint, no creation time.
    f = logs_notification(
        "create-F",
        slot=slot + 330,
        program=RAYDIUM_LAUNCHLAB_PROGRAM,
        payloads=[launchlab_create("F")],
    )
    items.append(
        (_at(166), _item("LOGS_NOTIFICATION", _at(166), f, "LaunchLab create F, logs only"))
    )

    # G: Meteora DBC pool, created 10 s before detection, later completes.
    create_g = tx(
        "create-G",
        160,
        170,
        program=METEORA_DBC_PROGRAM,
        outer_data=DBC_INIT_SPL,
        outer_accounts=dbc_accounts("G"),
        payloads=[dbc_create("G")],
        log_carrier=False,
    )
    items.append((_at(170), _item("GET_TRANSACTION", _at(170), create_g, "Meteora DBC create G")))
    complete_g = tx(
        "complete-G",
        395,
        400,
        program=METEORA_DBC_PROGRAM,
        outer_data=DBC_INIT_SPL[:4] + b"swap",
        outer_accounts=dbc_accounts("G"),
        payloads=[dbc_complete("G")],
        log_carrier=False,
    )
    items.append(
        (_at(400), _item("GET_TRANSACTION", _at(400), complete_g, "Meteora DBC curve complete G"))
    )

    # Faults, each of which must be counted and must create nothing.
    failed = tx(
        "create-H-failed",
        175,
        176,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=pump_accounts("H"),
        payloads=[pump_create("H", _at(175))],
        err={"InstructionError": [0, {"Custom": 6000}]},
    )
    items.append(
        (_at(176), _item("GET_TRANSACTION", _at(176), failed, "failed transaction (reverted)"))
    )
    truncated = logs_notification(
        "malformed-I",
        slot=slot + 360,
        program=PUMP_FUN_PROGRAM,
        payloads=[pump_create("I", _at(178))[:-7]],
    )
    items.append(
        (_at(181), _item("LOGS_NOTIFICATION", _at(181), truncated, "truncated CreateEvent"))
    )
    unknown = logs_notification(
        "unknown-event",
        slot=slot + 370,
        program=PUMP_FUN_PROGRAM,
        payloads=[anchor_event_discriminator("SetParamsEvent") + b"\x00" * 16],
    )
    items.append(
        (
            _at(186),
            _item(
                "LOGS_NOTIFICATION", _at(186), unknown, "pump.fun event this stage does not decode"
            ),
        )
    )
    orphan = tx(
        "trade-orphan",
        188,
        190,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_BUY,
        outer_accounts=pump_accounts("Z"),
        payloads=[PumpCurve("Z").trade("w9", SOL, _at(188))],
    )
    items.append(
        (
            _at(190),
            _item("GET_TRANSACTION", _at(190), orphan, "trade of a launch never seen created"),
        )
    )
    items.append(
        (
            _at(192),
            _item(
                "GET_TRANSACTION", _at(192), {"slot": 1, "meta": None}, "malformed provider payload"
            ),
        )
    )
    mismatch = tx(
        "create-J-mismatch",
        193,
        195,
        program=METEORA_DBC_PROGRAM,
        outer_data=DBC_INIT_SPL,
        outer_accounts=dbc_accounts("J", base_mint=key("mint-not-J")),
        payloads=[dbc_create("J")],
        log_carrier=False,
    )
    items.append(
        (
            _at(195),
            _item("GET_TRANSACTION", _at(195), mismatch, "DBC event contradicting its instruction"),
        )
    )

    items.sort(key=lambda pair: pair[0])
    return {
        "fixture": LABEL,
        "t0": T0.isoformat(),
        "now": NOW.isoformat(),
        "items": [item for _, item in items],
    }


def render() -> str:
    return json.dumps(build(), indent=1, sort_keys=True) + "\n"


if __name__ == "__main__":
    FIXTURE_PATH.write_text(render())
