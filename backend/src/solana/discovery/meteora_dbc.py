"""Meteora Dynamic Bonding Curve events: virtual-pool creation and curve completion.

Status: PARTIAL. `EvtInitializePool` names pool, config, creator and base mint;
a full transaction adds the quote mint and token program from the creating
instruction (whose base mint must agree with the event's, or the event is
refused). Creation time is the block time; the event has none of its own
(`activation_point` is an activation threshold, not a creation time).

Not implemented in this stage, and documented as open: the swap events
(`EvtSwap`, `EvtSwap2`, `EvtSwap3` and their transfer-hook variants) and the
migration to DAMM. Without them no DBC trade activity, price or liquidity is
observed, and the score's activity dimensions stay UNKNOWN for DBC launches.
"""

from typing import Any

from src.solana.discovery.common import AdapterRefusal, EventContext, block_time, set_address
from src.solana.discovery.models import (
    CurveKind,
    Decoded,
    LaunchDetected,
    LaunchPhase,
    PhaseChanged,
)
from src.solana.programs import (
    DBC_ACCOUNT_BASE_MINT,
    DBC_ACCOUNT_POOL,
    DBC_ACCOUNT_QUOTE_MINT,
    DBC_INITIALIZE,
    METEORA_DBC_PROGRAM,
    NETWORK,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    LaunchSource,
)

QUOTE_UNRESOLVED_LOGS_ONLY = "QUOTE_MINT_UNRESOLVED_LOGS_ONLY"
QUOTE_UNRESOLVED_NO_INSTRUCTION = "QUOTE_MINT_UNRESOLVED_NO_INSTRUCTION"


def _create(fields: dict[str, Any], context: EventContext) -> LaunchDetected:
    flags: list[str] = []
    pool = set_address(fields["pool"])
    mint = set_address(fields["base_mint"])
    if pool is None or mint is None:
        raise AdapterRefusal("DBC_CREATE_WITHOUT_POOL_OR_MINT")
    quote_mint: str | None = None
    token_program: str | None = None
    instructions = context.envelope.instructions
    if instructions is None:
        flags.append(QUOTE_UNRESOLVED_LOGS_ONLY)
    else:
        creating = [
            item
            for item in instructions
            if item.program_id == METEORA_DBC_PROGRAM
            and item.data[:8] in DBC_INITIALIZE
            and len(item.accounts) > DBC_ACCOUNT_POOL
            and item.accounts[DBC_ACCOUNT_POOL] == pool
        ]
        if not creating:
            flags.append(QUOTE_UNRESOLVED_NO_INSTRUCTION)
        for item in creating:
            if item.accounts[DBC_ACCOUNT_BASE_MINT] != mint:
                raise AdapterRefusal("DBC_MINT_INSTRUCTION_MISMATCH")
        quotes = {item.accounts[DBC_ACCOUNT_QUOTE_MINT] for item in creating}
        programs = {
            SPL_TOKEN_PROGRAM
            if DBC_INITIALIZE[item.data[:8]] == "initialize_virtual_pool_with_spl_token"
            else TOKEN_2022_PROGRAM
            for item in creating
        }
        if len(quotes) == 1 and len(programs) == 1:
            quote_mint, token_program = set_address(quotes.pop()), programs.pop()
    created_at, basis = block_time(context.envelope)
    return LaunchDetected(
        network=NETWORK,
        source=LaunchSource.METEORA_DBC,
        curve_kind=CurveKind.DBC_VIRTUAL_POOL,
        curve_account=pool,
        mint=mint,
        quote_mint=quote_mint,
        creator=set_address(fields["creator"]),
        token_program=token_program,
        name=None,
        symbol=None,
        uri=None,
        decimals=None,
        supply_raw=None,
        price=None,
        liquidity_quote_raw=None,
        created_at=created_at,
        created_at_basis=basis,
        phase=LaunchPhase.BONDING_CURVE,
        flags=tuple(flags),
        evidence=context.evidence(),
    )


def _complete(fields: dict[str, Any], context: EventContext) -> PhaseChanged:
    pool = set_address(fields["pool"])
    if pool is None:
        raise AdapterRefusal("DBC_COMPLETE_WITHOUT_POOL")
    occurred_at, basis = block_time(context.envelope)
    return PhaseChanged(
        network=NETWORK,
        source=LaunchSource.METEORA_DBC,
        curve_account=pool,
        mint=None,
        phase=LaunchPhase.CURVE_COMPLETE,
        occurred_at=occurred_at,
        occurred_at_basis=basis,
        evidence=context.evidence(),
    )


def decode(fields: dict[str, Any], context: EventContext) -> Decoded | None:
    match context.event_name:
        case "EvtInitializePool" | "EvtInitializePoolWithTransferHook":
            return _create(fields, context)
        case "EvtCurveComplete" | "EvtCurveCompleteWithTransferHook":
            return _complete(fields, context)
    return None


__all__ = ["decode"]
