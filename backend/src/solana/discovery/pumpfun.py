"""pump.fun bonding-curve events: creation, trades, curve completion, migration.

Status: implemented in full for this stage (offline). The program reports a
creation with mint, bonding curve, creator, its own clock, the curve's virtual
reserves and the token's total supply; each trade with trader, side, amounts,
its clock and the reserves after it.

Not in any event, and so UNKNOWN: the token's decimals, and the curve's real
quote reserves at creation (the first trade reports them).

Quote asset (LIVE01 finding, 18 of 25 launches flagged `QUOTE_MINT_UNSET`): the
official IDL documentation states for `BondingCurve.quote_mint` "the coin's
quote asset; `Pubkey::default()` for SOL-paired coins" (pump-public-docs,
`docs/PUMP_PROGRAM_README.md`, IDL commit pinned in `src.solana.programs`). The
default key is therefore read as SOL by that documented rule, and every record
says so (`QUOTE_MINT_SOL_BY_IDL_DEFAULT`); it is never assumed for any other
value.

Quote amounts (LIVE01 finding, 7 launches on a custom quote): events carry each
quote quantity twice, as `sol_*` and `quote_*`. For a SOL-paired coin both
name the same SOL amount and must agree (otherwise UNKNOWN). For a coin quoted
in another mint the curve's own state is held in quote units: the IDL's
`BondingCurve` account has only `virtual_quote_reserves` /
`real_quote_reserves`. The `quote_*` fields are taken, and a differing `sol_*`
value is flagged (`SOL_FIELDS_DIFFER_FROM_QUOTE_FIELDS`), never used.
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
from src.solana.programs import NETWORK, WRAPPED_SOL_MINT, LaunchSource

SOL_BY_IDL_DEFAULT = "QUOTE_MINT_SOL_BY_IDL_DEFAULT"
SOL_FIELDS_DIFFER = "SOL_FIELDS_DIFFER_FROM_QUOTE_FIELDS"
VIRTUAL_QUOTE_DISAGREES = "VIRTUAL_QUOTE_RESERVES_DISAGREE"
REAL_QUOTE_DISAGREES = "REAL_QUOTE_RESERVES_DISAGREE"
QUOTE_AMOUNT_DISAGREES = "QUOTE_AMOUNT_DISAGREE"
NO_TOKEN_RESERVES = "VIRTUAL_TOKEN_RESERVES_ZERO"


def _price(
    virtual_quote: int | None, virtual_token: int, quote_mint: str, flags: list[str]
) -> RawPrice | None:
    if virtual_quote is None:
        return None
    if virtual_token == 0:
        flags.append(NO_TOKEN_RESERVES)
        return None
    return RawPrice(quote_raw=virtual_quote, base_raw=virtual_token, quote_mint=quote_mint)


def _quote_mint(fields: dict[str, Any], flags: list[str]) -> str:
    quote = set_address(fields["quote_mint"])
    if quote is None:
        # Documented: `Pubkey::default()` for SOL-paired coins (see module doc).
        flags.append(SOL_BY_IDL_DEFAULT)
        return WRAPPED_SOL_MINT
    return quote


def _quote_amount(
    sol_value: int, quote_value: int, quote_mint: str, flag: str, flags: list[str]
) -> int | None:
    """One quote quantity from its `sol_*` / `quote_*` pair (see module doc)."""
    if quote_mint == WRAPPED_SOL_MINT:
        return agreeing(sol_value, quote_value, flag, flags)
    if sol_value != quote_value and SOL_FIELDS_DIFFER not in flags:
        flags.append(SOL_FIELDS_DIFFER)
    return quote_value


def _create(fields: dict[str, Any], context: EventContext) -> LaunchDetected:
    flags: list[str] = []
    mint = set_address(fields["mint"])
    curve = set_address(fields["bonding_curve"])
    if mint is None or curve is None:
        raise AdapterRefusal("PUMP_CREATE_WITHOUT_MINT_OR_CURVE")
    quote_mint = _quote_mint(fields, flags)
    virtual_quote = _quote_amount(
        fields["virtual_sol_reserves"],
        fields["virtual_quote_reserves"],
        quote_mint,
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
    virtual_quote = _quote_amount(
        fields["virtual_sol_reserves"],
        fields["virtual_quote_reserves"],
        quote_mint,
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
        quote_raw=_quote_amount(
            fields["sol_amount"], fields["quote_amount"], quote_mint, QUOTE_AMOUNT_DISAGREES, flags
        ),
        occurred_at=occurred_at,
        occurred_at_basis=basis,
        price=_price(virtual_quote, fields["virtual_token_reserves"], quote_mint, flags),
        liquidity_quote_raw=_quote_amount(
            fields["real_sol_reserves"],
            fields["real_quote_reserves"],
            quote_mint,
            REAL_QUOTE_DISAGREES,
            flags,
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
