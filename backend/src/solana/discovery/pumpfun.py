"""pump.fun bonding-curve events: creation, trades, curve completion, migration.

Status: implemented in full for this stage (offline). The program reports a
creation with mint, bonding curve, creator, its own clock, the curve's virtual
reserves and the token's total supply; each trade with trader, side, amounts,
its clock and the reserves after it.

Not in any event, and so UNKNOWN: the token's decimals, and the curve's real
quote reserves at creation (the first trade reports them).
"""

from typing import Any

from src.solana.discovery.common import (
    AdapterRefusal,
    EventContext,
    agreeing,
    label,
    program_time,
    set_address,
)
from src.solana.discovery.models import (
    CurveKind,
    Decoded,
    LaunchDetected,
    LaunchPhase,
    PhaseChanged,
    RawPrice,
    Side,
    TradeObserved,
)
from src.solana.programs import NETWORK, LaunchSource

QUOTE_MINT_UNSET = "QUOTE_MINT_UNSET"
VIRTUAL_QUOTE_DISAGREES = "VIRTUAL_QUOTE_RESERVES_DISAGREE"
REAL_QUOTE_DISAGREES = "REAL_QUOTE_RESERVES_DISAGREE"
QUOTE_AMOUNT_DISAGREES = "QUOTE_AMOUNT_DISAGREE"
NO_TOKEN_RESERVES = "VIRTUAL_TOKEN_RESERVES_ZERO"


def _price(
    virtual_quote: int | None, virtual_token: int, quote_mint: str | None, flags: list[str]
) -> RawPrice | None:
    if virtual_quote is None or quote_mint is None:
        return None
    if virtual_token == 0:
        flags.append(NO_TOKEN_RESERVES)
        return None
    return RawPrice(quote_raw=virtual_quote, base_raw=virtual_token, quote_mint=quote_mint)


def _quote_mint(fields: dict[str, Any], flags: list[str]) -> str | None:
    quote = set_address(fields["quote_mint"])
    if quote is None:
        flags.append(QUOTE_MINT_UNSET)
    return quote


def _create(fields: dict[str, Any], context: EventContext) -> LaunchDetected:
    flags: list[str] = []
    mint = set_address(fields["mint"])
    curve = set_address(fields["bonding_curve"])
    if mint is None or curve is None:
        raise AdapterRefusal("PUMP_CREATE_WITHOUT_MINT_OR_CURVE")
    quote_mint = _quote_mint(fields, flags)
    virtual_quote = agreeing(
        fields["virtual_sol_reserves"],
        fields["virtual_quote_reserves"],
        VIRTUAL_QUOTE_DISAGREES,
        flags,
    )
    created_at, basis = program_time(fields["timestamp"], context.envelope)
    supply = fields["token_total_supply"]
    return LaunchDetected(
        network=NETWORK,
        source=LaunchSource.PUMP_FUN,
        curve_kind=CurveKind.PUMP_BONDING_CURVE,
        curve_account=curve,
        mint=mint,
        quote_mint=quote_mint,
        creator=set_address(fields["creator"]),
        token_program=set_address(fields["token_program"]),
        name=label(fields["name"], flags),
        symbol=label(fields["symbol"], flags),
        uri=label(fields["uri"], flags),
        decimals=None,
        supply_raw=supply if supply > 0 else None,
        price=_price(virtual_quote, fields["virtual_token_reserves"], quote_mint, flags),
        liquidity_quote_raw=None,
        created_at=created_at,
        created_at_basis=basis,
        phase=LaunchPhase.BONDING_CURVE,
        flags=tuple(flags),
        evidence=context.evidence(),
    )


def _trade(fields: dict[str, Any], context: EventContext) -> TradeObserved:
    flags: list[str] = []
    mint = set_address(fields["mint"])
    if mint is None:
        raise AdapterRefusal("PUMP_TRADE_WITHOUT_MINT")
    quote_mint = _quote_mint(fields, flags)
    virtual_quote = agreeing(
        fields["virtual_sol_reserves"],
        fields["virtual_quote_reserves"],
        VIRTUAL_QUOTE_DISAGREES,
        flags,
    )
    occurred_at, basis = program_time(fields["timestamp"], context.envelope)
    return TradeObserved(
        network=NETWORK,
        source=LaunchSource.PUMP_FUN,
        # The trade event names the mint, not the curve: the ingest service
        # binds it to the curve its creation recorded, or leaves it orphaned.
        curve_account=None,
        mint=mint,
        trader=set_address(fields["user"]),
        side=Side.BUY if fields["is_buy"] else Side.SELL,
        base_raw=fields["token_amount"],
        quote_raw=agreeing(
            fields["sol_amount"], fields["quote_amount"], QUOTE_AMOUNT_DISAGREES, flags
        ),
        occurred_at=occurred_at,
        occurred_at_basis=basis,
        price=_price(virtual_quote, fields["virtual_token_reserves"], quote_mint, flags),
        liquidity_quote_raw=agreeing(
            fields["real_sol_reserves"], fields["real_quote_reserves"], REAL_QUOTE_DISAGREES, flags
        ),
        phase=None,
        flags=tuple(dict.fromkeys(flags)),
        evidence=context.evidence(),
    )


def _phase(fields: dict[str, Any], context: EventContext, phase: LaunchPhase) -> PhaseChanged:
    mint = set_address(fields["mint"])
    curve = set_address(fields["bonding_curve"])
    if mint is None or curve is None:
        raise AdapterRefusal("PUMP_PHASE_WITHOUT_MINT_OR_CURVE")
    occurred_at, basis = program_time(fields["timestamp"], context.envelope)
    return PhaseChanged(
        network=NETWORK,
        source=LaunchSource.PUMP_FUN,
        curve_account=curve,
        mint=mint,
        phase=phase,
        occurred_at=occurred_at,
        occurred_at_basis=basis,
        evidence=context.evidence(),
    )


def decode(fields: dict[str, Any], context: EventContext) -> Decoded | None:
    match context.event_name:
        case "CreateEvent":
            return _create(fields, context)
        case "TradeEvent":
            return _trade(fields, context)
        case "CompleteEvent":
            return _phase(fields, context, LaunchPhase.CURVE_COMPLETE)
        case "CompletePumpAmmMigrationEvent":
            return _phase(fields, context, LaunchPhase.MIGRATED)
    return None


__all__ = ["decode"]
