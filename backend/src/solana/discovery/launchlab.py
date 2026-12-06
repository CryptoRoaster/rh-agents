"""Raydium LaunchLab events: pool creation and trades.

Status: PARTIAL. `PoolCreateEvent` names the pool, creator, config and the
token's decimals, name, symbol, URI and curve supply — but **not the mint**.
The mint and quote mint are read from the creating instruction's accounts
(`initialize_v2` / `initialize_with_token_2022`, IDL account order), which only
a full transaction carries. A creation seen in logs alone keeps its mint
UNKNOWN and says so (`MINT_UNRESOLVED_LOGS_ONLY`).

`TradeEvent` names the pool, not the trader: early-buyer concentration stays
UNKNOWN for LaunchLab. Its `pool_status` gives the launch phase; its
`real_quote_after` the quote the pool holds. No price is derived: the curve
formula is not part of the IDL, and a price computed from an assumed formula
would be an estimate.
"""

from typing import Any

from src.solana.discovery.common import (
    AdapterRefusal,
    EventContext,
    block_time,
    label,
    set_address,
)
from src.solana.discovery.models import (
    CurveKind,
    Decoded,
    LaunchDetected,
    LaunchPhase,
    Side,
    TradeObserved,
)
from src.solana.programs import (
    LAUNCHLAB_ACCOUNT_BASE_MINT,
    LAUNCHLAB_ACCOUNT_POOL_STATE,
    LAUNCHLAB_ACCOUNT_QUOTE_MINT,
    LAUNCHLAB_INITIALIZE,
    NETWORK,
    RAYDIUM_LAUNCHLAB_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    LaunchSource,
)
from src.solana.transactions import TransactionEnvelope

MINT_UNRESOLVED_LOGS_ONLY = "MINT_UNRESOLVED_LOGS_ONLY"
MINT_UNRESOLVED_NO_INSTRUCTION = "MINT_UNRESOLVED_NO_INSTRUCTION"
MINT_UNRESOLVED_AMBIGUOUS = "MINT_UNRESOLVED_AMBIGUOUS"

_TOKEN_PROGRAM = {
    "initialize_v2": SPL_TOKEN_PROGRAM,
    "initialize_with_token_2022": TOKEN_2022_PROGRAM,
}
# The IDL's own words for `PoolStatus`: "Fund - Initial state where pool is
# accepting funds", "Migrate - Pool funding has ended and waiting for
# migration", "Trade - Pool migration is complete and amm trading is enabled".
_PHASE = {
    "Fund": LaunchPhase.BONDING_CURVE,
    "Migrate": LaunchPhase.CURVE_COMPLETE,
    "Trade": LaunchPhase.MIGRATED,
}


def _creating_instruction(
    envelope: TransactionEnvelope, pool_state: str, flags: list[str]
) -> tuple[str | None, str | None, str | None]:
    """(mint, quote mint, token program) from the instruction that made this pool."""
    if envelope.instructions is None:
        flags.append(MINT_UNRESOLVED_LOGS_ONLY)
        return None, None, None
    found = {
        (
            item.accounts[LAUNCHLAB_ACCOUNT_BASE_MINT],
            item.accounts[LAUNCHLAB_ACCOUNT_QUOTE_MINT],
            _TOKEN_PROGRAM[LAUNCHLAB_INITIALIZE[item.data[:8]]],
        )
        for item in envelope.instructions
        if item.program_id == RAYDIUM_LAUNCHLAB_PROGRAM
        and item.data[:8] in LAUNCHLAB_INITIALIZE
        and len(item.accounts) > LAUNCHLAB_ACCOUNT_QUOTE_MINT
        and item.accounts[LAUNCHLAB_ACCOUNT_POOL_STATE] == pool_state
    }
    if not found:
        flags.append(MINT_UNRESOLVED_NO_INSTRUCTION)
        return None, None, None
    if len(found) > 1:
        flags.append(MINT_UNRESOLVED_AMBIGUOUS)
        return None, None, None
    mint, quote, program = found.pop()
    return set_address(mint), set_address(quote), program


def _create(fields: dict[str, Any], context: EventContext) -> LaunchDetected:
    flags: list[str] = []
    pool = set_address(fields["pool_state"])
    if pool is None:
        raise AdapterRefusal("LAUNCHLAB_CREATE_WITHOUT_POOL")
    mint, quote_mint, token_program = _creating_instruction(context.envelope, pool, flags)
    params = fields["base_mint_param"]
    supply = fields["curve_param"]["data"]["supply"]
    created_at, basis = block_time(context.envelope)
    return LaunchDetected(
        network=NETWORK,
        source=LaunchSource.RAYDIUM_LAUNCHLAB,
        curve_kind=CurveKind.LAUNCHLAB_POOL_STATE,
        curve_account=pool,
        mint=mint,
        quote_mint=quote_mint,
        creator=set_address(fields["creator"]),
        token_program=token_program,
        name=label(params["name"], flags),
        symbol=label(params["symbol"], flags),
        uri=label(params["uri"], flags),
        decimals=params["decimals"],
        supply_raw=supply if supply > 0 else None,
        price=None,
        liquidity_quote_raw=None,
        created_at=created_at,
        created_at_basis=basis,
        phase=LaunchPhase.BONDING_CURVE,
        flags=tuple(flags),
        evidence=context.evidence(),
    )


def _trade(fields: dict[str, Any], context: EventContext) -> TradeObserved:
    pool = set_address(fields["pool_state"])
    if pool is None:
        raise AdapterRefusal("LAUNCHLAB_TRADE_WITHOUT_POOL")
    buy = fields["trade_direction"]["variant"] == "Buy"
    occurred_at, basis = block_time(context.envelope)
    return TradeObserved(
        network=NETWORK,
        source=LaunchSource.RAYDIUM_LAUNCHLAB,
        curve_account=pool,
        mint=None,
        trader=None,
        side=Side.BUY if buy else Side.SELL,
        base_raw=fields["amount_out"] if buy else fields["amount_in"],
        quote_raw=fields["amount_in"] if buy else fields["amount_out"],
        occurred_at=occurred_at,
        occurred_at_basis=basis,
        price=None,
        liquidity_quote_raw=fields["real_quote_after"],
        phase=_PHASE[fields["pool_status"]["variant"]],
        evidence=context.evidence(),
    )


def decode(fields: dict[str, Any], context: EventContext) -> Decoded | None:
    match context.event_name:
        case "PoolCreateEvent":
            return _create(fields, context)
        case "TradeEvent":
            return _trade(fields, context)
    return None


__all__ = ["decode"]
