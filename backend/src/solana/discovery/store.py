"""Where discovered launches live: the record, the store port and its in-memory form.

The store is the duplicate reference. An event counts as seen when the store
holds its (network, signature, program, payload digest); a launch when it holds
its (network, source, curve account). A restart therefore neither forgets a
launch nor detects it a second time — with the PostgreSQL store
(`src.solana.discovery.sql`), which implements the same port.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Protocol
from uuid import UUID

from pydantic import AwareDatetime, Field

from src.core.models import Contract
from src.solana.discovery.models import (
    Code,
    CurveKind,
    Evidence,
    EvidenceBasis,
    LaunchPhase,
    RawAmount,
    RawPrice,
    TimeBasis,
    TradeObserved,
)
from src.solana.programs import LaunchSource, Network


class LaunchRecord(Contract):
    """One discovered launch: its creation facts and its latest observed state."""

    id: UUID
    network: Network
    source: LaunchSource
    curve_kind: CurveKind
    curve_account: str
    mint: str | None
    quote_mint: str | None
    creator: str | None
    token_program: str | None
    name: str | None
    symbol: str | None
    uri: str | None
    decimals: int | None
    supply_raw: RawAmount | None
    created_at: AwareDatetime | None
    created_at_basis: TimeBasis | None
    first_detected_at: AwareDatetime
    first_signature: str
    phase: LaunchPhase
    price: RawPrice | None
    liquidity_quote_raw: RawAmount | None
    latest_slot: int = Field(ge=0)
    latest_evidence_at: AwareDatetime
    latest_evidence_basis: EvidenceBasis
    missing_at_detection: tuple[str, ...]
    flags: tuple[Code, ...]
    is_fixture: bool = Field(strict=True)

    @property
    def detection_latency_ms(self) -> int | None:
        """First detection minus creation, in milliseconds; UNKNOWN when not provable.

        A negative difference means a clock disagreement between this host and
        the chain's time source, not an early detection: it is UNKNOWN.
        """
        if self.created_at is None:
            return None
        latency = self.first_detected_at - self.created_at
        milliseconds = latency.days * 86_400_000 + latency.seconds * 1000
        milliseconds += latency.microseconds // 1000
        return milliseconds if milliseconds >= 0 else None


class StoreTransaction(Protocol):
    async def record_event(self, evidence: Evidence, network: str) -> bool:
        """Record an event's evidence; False when it was recorded before."""
        ...

    async def add_launch(self, record: LaunchRecord) -> bool:
        """Insert a launch; False when its (network, source, curve) exists."""
        ...

    async def launch(
        self, network: str, source: str, curve_account: str
    ) -> LaunchRecord | None: ...

    async def launches_by_mint(
        self, network: str, source: str, mint: str
    ) -> Sequence[LaunchRecord]: ...

    async def other_launches_with_mint(
        self, network: str, mint: str, excluding: UUID
    ) -> Sequence[LaunchRecord]: ...

    async def update_launch(self, record: LaunchRecord) -> None: ...

    async def add_trade(self, launch_id: UUID, trade: TradeObserved) -> None: ...


class LaunchStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[StoreTransaction]: ...

    async def launches(self) -> Sequence[LaunchRecord]: ...

    async def trades(self, launch_id: UUID) -> Sequence[TradeObserved]: ...


class MemoryStore:
    """The store port in process memory, for offline runs and unit tests.

    Not durable: a restart forgets everything. It exists so that the same
    ingest logic can be shown without a database; PostgreSQL is the
    authoritative store.
    """

    def __init__(self) -> None:
        self.events: dict[tuple[str, str, str, str], Evidence] = {}
        self.records: dict[UUID, LaunchRecord] = {}
        self.trade_log: dict[UUID, list[TradeObserved]] = {}

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[StoreTransaction]:
        yield self

    def transaction(self) -> AbstractAsyncContextManager[StoreTransaction]:
        return self._transaction()

    async def record_event(self, evidence: Evidence, network: str) -> bool:
        key = (network, evidence.signature, evidence.program_id, evidence.payload_sha256)
        if key in self.events:
            return False
        self.events[key] = evidence
        return True

    async def add_launch(self, record: LaunchRecord) -> bool:
        if await self.launch(record.network, record.source, record.curve_account) is not None:
            return False
        self.records[record.id] = record
        self.trade_log[record.id] = []
        return True

    async def launch(self, network: str, source: str, curve_account: str) -> LaunchRecord | None:
        for record in self.records.values():
            if (record.network, record.source, record.curve_account) == (
                network,
                source,
                curve_account,
            ):
                return record
        return None

    async def launches_by_mint(
        self, network: str, source: str, mint: str
    ) -> Sequence[LaunchRecord]:
        return [
            record
            for record in self.records.values()
            if (record.network, record.source, record.mint) == (network, source, mint)
        ]

    async def other_launches_with_mint(
        self, network: str, mint: str, excluding: UUID
    ) -> Sequence[LaunchRecord]:
        return [
            record
            for record in self.records.values()
            if record.network == network and record.mint == mint and record.id != excluding
        ]

    async def update_launch(self, record: LaunchRecord) -> None:
        self.records[record.id] = record

    async def add_trade(self, launch_id: UUID, trade: TradeObserved) -> None:
        self.trade_log[launch_id].append(trade)

    async def launches(self) -> Sequence[LaunchRecord]:
        return sorted(self.records.values(), key=lambda item: (item.first_detected_at, item.id))

    async def trades(self, launch_id: UUID) -> Sequence[TradeObserved]:
        return list(self.trade_log.get(launch_id, []))


__all__ = [
    "LaunchRecord",
    "LaunchStore",
    "MemoryStore",
    "StoreTransaction",
]
