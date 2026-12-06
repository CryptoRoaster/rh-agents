"""What a launch adapter reports: a launch, a trade, or a change of launch phase.

UNKNOWN is `None`. Every field that may be unknown is listed in the model's
`OPTIONAL_FACTS`; the names of those that are `None` are derived into
`missing`, so "which fields were missing" is a property of the record and not
a second bookkeeping that could drift. Nothing is estimated to fill a gap.

Amounts are raw on-chain integers (base units of their mint). A price is the
exact ratio of two raw reserves — quote base units per token base unit — and is
never turned into a decimal or a USD figure here: neither the token's decimals
nor a SOL/USD price is evidence this stage holds for every source.

Token names, symbols and URIs are whatever the creator wrote. They are kept
bounded and only as labels; nothing reads meaning into them.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self

from pydantic import AwareDatetime, Field, computed_field, model_validator

from src.core.models import Contract
from src.solana.address import AccountAddress, SolanaAddress, TransactionSignature
from src.solana.programs import LaunchSource, Network
from src.solana.transactions import Carrier

RawAmount = Annotated[int, Field(strict=True, ge=0, lt=2**128)]
Label = Annotated[str, Field(strict=True, max_length=512)]
Code = Annotated[str, Field(strict=True, min_length=1, max_length=80, pattern=r"^[A-Z0-9_]+$")]


class LaunchPhase(StrEnum):
    """Where a launch stands. Order matters: a phase never moves backwards."""

    BONDING_CURVE = "BONDING_CURVE"
    CURVE_COMPLETE = "CURVE_COMPLETE"
    MIGRATED = "MIGRATED"

    @property
    def rank(self) -> int:
        return list(LaunchPhase).index(self)


class CurveKind(StrEnum):
    PUMP_BONDING_CURVE = "PUMP_BONDING_CURVE"
    LAUNCHLAB_POOL_STATE = "LAUNCHLAB_POOL_STATE"
    DBC_VIRTUAL_POOL = "DBC_VIRTUAL_POOL"


class TimeBasis(StrEnum):
    EVENT_TIMESTAMP = "EVENT_TIMESTAMP"  # the program's own Clock reading
    BLOCK_TIME = "BLOCK_TIME"  # the block's estimated production time


class EvidenceBasis(StrEnum):
    BLOCK_TIME = "BLOCK_TIME"
    RECEIVED_AT = "RECEIVED_AT"  # no block time in the payload: this host's receipt


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class RawPrice(Contract):
    """Quote base units per token base unit, as the exact ratio of two reserves."""

    quote_raw: RawAmount
    base_raw: Annotated[int, Field(strict=True, gt=0, lt=2**128)]
    quote_mint: SolanaAddress


class Evidence(Contract):
    """Exactly which event of which transaction a record rests on."""

    signature: TransactionSignature
    slot: Annotated[int, Field(strict=True, ge=0)]
    program_id: SolanaAddress
    carrier: Carrier
    event_name: Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9]+$", max_length=80)]
    payload_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    block_time: AwareDatetime | None
    received_at: AwareDatetime
    is_fixture: bool = Field(strict=True)

    @property
    def evidence_at(self) -> datetime:
        """When the evidence held: the block's time where known, else its receipt.

        Which of the two it is, is `evidence_basis`; it is stored beside it.
        """
        return self.block_time if self.block_time is not None else self.received_at

    @property
    def evidence_basis(self) -> "EvidenceBasis":
        return (
            EvidenceBasis.BLOCK_TIME if self.block_time is not None else EvidenceBasis.RECEIVED_AT
        )


class _Facts(Contract):
    OPTIONAL_FACTS: ClassVar[tuple[str, ...]] = ()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(name for name in self.OPTIONAL_FACTS if getattr(self, name) is None)


class LaunchDetected(_Facts):
    kind: Literal["LAUNCH"] = "LAUNCH"
    chain: Literal["solana"] = "solana"
    network: Network
    source: LaunchSource
    curve_kind: CurveKind
    curve_account: AccountAddress
    mint: AccountAddress | None
    quote_mint: SolanaAddress | None
    creator: SolanaAddress | None
    token_program: SolanaAddress | None
    name: Label | None
    symbol: Label | None
    uri: Label | None
    decimals: Annotated[int, Field(strict=True, ge=0, le=255)] | None
    supply_raw: RawAmount | None
    price: RawPrice | None
    liquidity_quote_raw: RawAmount | None
    created_at: AwareDatetime | None
    created_at_basis: TimeBasis | None
    phase: LaunchPhase
    flags: tuple[Code, ...] = ()
    evidence: Evidence

    OPTIONAL_FACTS: ClassVar[tuple[str, ...]] = (
        "mint",
        "quote_mint",
        "creator",
        "token_program",
        "decimals",
        "supply_raw",
        "price",
        "liquidity_quote_raw",
        "created_at",
    )

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.created_at is None) != (self.created_at_basis is None):
            raise ValueError("A creation time needs its basis, and only then")
        if self.price is not None and self.quote_mint != self.price.quote_mint:
            raise ValueError("A price is denominated in the launch's own quote mint")
        return self


class TradeObserved(_Facts):
    kind: Literal["TRADE"] = "TRADE"
    network: Network
    source: LaunchSource
    # pump.fun names the mint, LaunchLab the pool: at least one binds the trade.
    curve_account: AccountAddress | None
    mint: AccountAddress | None
    trader: SolanaAddress | None
    side: Side
    base_raw: RawAmount
    quote_raw: RawAmount | None
    occurred_at: AwareDatetime | None
    occurred_at_basis: TimeBasis | None
    price: RawPrice | None
    liquidity_quote_raw: RawAmount | None
    phase: LaunchPhase | None
    flags: tuple[Code, ...] = ()
    evidence: Evidence

    OPTIONAL_FACTS: ClassVar[tuple[str, ...]] = (
        "curve_account",
        "mint",
        "trader",
        "quote_raw",
        "occurred_at",
        "price",
        "liquidity_quote_raw",
    )

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.occurred_at is None) != (self.occurred_at_basis is None):
            raise ValueError("A trade time needs its basis, and only then")
        if self.curve_account is None and self.mint is None:
            raise ValueError("A trade must name its curve or its mint")
        return self


class PhaseChanged(_Facts):
    kind: Literal["PHASE"] = "PHASE"
    network: Network
    source: LaunchSource
    curve_account: AccountAddress
    mint: AccountAddress | None
    phase: LaunchPhase
    occurred_at: AwareDatetime | None
    occurred_at_basis: TimeBasis | None
    flags: tuple[Code, ...] = ()
    evidence: Evidence

    OPTIONAL_FACTS: ClassVar[tuple[str, ...]] = ("mint", "occurred_at")


Decoded = LaunchDetected | TradeObserved | PhaseChanged

__all__ = [
    "CurveKind",
    "Decoded",
    "Evidence",
    "EvidenceBasis",
    "LaunchDetected",
    "LaunchPhase",
    "PhaseChanged",
    "RawAmount",
    "RawPrice",
    "Side",
    "TimeBasis",
    "TradeObserved",
]
