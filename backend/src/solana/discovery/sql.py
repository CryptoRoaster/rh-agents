"""The launch store in PostgreSQL: its own schema, its own metadata.

**Deliberately outside the Robinhood migration chain.** These tables belong to
their own `MetaData` and PostgreSQL schema (`solana_discovery`), not to
`src.data.tables.Base`. The Alembic head the Robinhood runtime and its
preflight expect is therefore unchanged by this stage, and no Robinhood
deployment needs a migration for it. When Solana discovery becomes a runtime
component (a later, separately approved stage) its tables move into an Alembic
revision; until then `create_schema` creates them explicitly, on a database the
caller names, and nothing else ever does.

Uniqueness is the duplicate reference: an event per (network, signature,
program, payload digest), a launch per (network, source, curve account).
Inserts use ON CONFLICT DO NOTHING, so two concurrent ingesters of one event
record it once and the second learns it was a duplicate.
"""

import re
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from sqlalchemy.schema import CreateSchema

from src.solana.discovery.models import Evidence, RawPrice, TradeObserved
from src.solana.discovery.store import LaunchRecord, StoreTransaction
from src.solana.outcomes import OutcomeWindow
from src.solana.scoring import LaunchScore

SCHEMA: Final = "solana_discovery"
_IDENTIFIER: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}")
Json = JSON().with_variant(JSONB(), "postgresql")
Raw = Numeric(39, 0)  # a u64 or u128 base-unit amount, exact

metadata = MetaData(schema=SCHEMA)

launches = Table(
    "solana_launches",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("network", String(20), nullable=False),
    Column("source", String(40), nullable=False),
    Column("curve_kind", String(40), nullable=False),
    Column("curve_account", String(44), nullable=False),
    Column("mint", String(44)),
    Column("quote_mint", String(44)),
    Column("creator", String(44)),
    Column("token_program", String(44)),
    Column("name", String(512)),
    Column("symbol", String(512)),
    Column("uri", String(512)),
    Column("decimals", Integer),
    Column("supply_raw", Raw),
    Column("created_at", DateTime(timezone=True)),
    Column("created_at_basis", String(20)),
    Column("first_detected_at", DateTime(timezone=True), nullable=False),
    Column("first_signature", String(88), nullable=False),
    Column("detection_latency_ms", BigInteger),
    Column("phase", String(20), nullable=False),
    Column("price_quote_raw", Raw),
    Column("price_base_raw", Raw),
    Column("price_quote_mint", String(44)),
    Column("liquidity_quote_raw", Raw),
    Column("latest_slot", BigInteger, nullable=False),
    Column("latest_evidence_at", DateTime(timezone=True), nullable=False),
    Column("latest_evidence_basis", String(20), nullable=False),
    Column("missing_at_detection", Json, nullable=False),
    Column("flags", Json, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    UniqueConstraint("network", "source", "curve_account", name="uq_solana_launch_curve"),
    Index("ix_solana_launches_mint", "network", "mint"),
    Index("ix_solana_launches_detected", "first_detected_at"),
)

events = Table(
    "solana_discovery_events",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("network", String(20), nullable=False),
    Column("signature", String(88), nullable=False),
    Column("slot", BigInteger, nullable=False),
    Column("program_id", String(44), nullable=False),
    Column("carrier", String(20), nullable=False),
    Column("event_name", String(80), nullable=False),
    Column("payload_sha256", String(64), nullable=False),
    Column("block_time", DateTime(timezone=True)),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    UniqueConstraint(
        "network", "signature", "program_id", "payload_sha256", name="uq_solana_event"
    ),
)

trades = Table(
    "solana_trades",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("signature", String(88), nullable=False),
    Column("payload_sha256", String(64), nullable=False),
    Column("slot", BigInteger, nullable=False),
    Column("side", String(4), nullable=False),
    Column("trader", String(44)),
    Column("base_raw", Raw, nullable=False),
    Column("occurred_at", DateTime(timezone=True)),
    Column("payload", Json, nullable=False),
    Index("ix_solana_trades_launch", "launch_id", "slot"),
)

scores = Table(
    "solana_launch_scores",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("scored_at", DateTime(timezone=True), nullable=False),
    Column("config_version", String(60), nullable=False),
    Column("config_fingerprint", String(64), nullable=False),
    Column("total", Integer),
    Column("coverage", Numeric(6, 4), nullable=False),
    Column("priority", String(20), nullable=False),
    Column("dimensions", Json, nullable=False),
    # Stage 02: how current and how trustworthy the scored evidence was.
    Column("freshness_seconds", BigInteger),
    Column("evidence_quality", String(10)),
    Column("quality_reasons", Json),
    Column("unknown_reasons", Json),
    Index("ix_solana_scores_launch", "launch_id", "scored_at"),
)

outcome_windows = Table(
    "solana_outcome_windows",
    metadata,
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), primary_key=True),
    Column("window_seconds", Integer, primary_key=True),
    Column("due_at", DateTime(timezone=True), nullable=False),
    Column("status", String(30), nullable=False),
    # Stage 02: the measurement, where evidence exists. NULL is UNKNOWN.
    Column("measured_at", DateTime(timezone=True)),
    Column("measurement", Json),
)

# --- Stage 02: live observation state ----------------------------------------

schema_versions = Table(
    "solana_schema_version",
    metadata,
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("description", String(300), nullable=False),
    Column("applied_at", DateTime(timezone=True), nullable=False),
)

checkpoints = Table(
    "solana_checkpoints",
    metadata,
    Column("stream_key", String(120), primary_key=True),
    Column("network", String(20), nullable=False),
    Column("program_id", String(44), nullable=False),
    Column("commitment", String(20), nullable=False),
    Column("last_slot", BigInteger, nullable=False),
    Column("last_signature", String(88), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

budget_ledger = Table(
    "solana_budget_ledger",
    metadata,
    Column("budget_key", String(120), primary_key=True),
    Column("limits", Json, nullable=False),
    Column("counters", Json, nullable=False),
    Column("exhausted", String(60)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

observer_runs = Table(
    "solana_observer_runs",
    metadata,
    Column("run_id", Uuid, primary_key=True),
    Column("mode", String(20), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Column("budget_key", String(120), nullable=False),
    Column("provider_host", String(255), nullable=False),
    Column("program_id", String(44), nullable=False),
    Column("commitment", String(20), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("heartbeat_at", DateTime(timezone=True), nullable=False),
    Column("stopped_at", DateTime(timezone=True)),
    Column("stop_reason", String(80)),
    Column("ws_state", String(20), nullable=False),
    Column("stats", Json, nullable=False),
    Index("ix_solana_runs_started", "started_at"),
)

signature_finality = Table(
    "solana_signature_finality",
    metadata,
    Column("network", String(20), primary_key=True),
    Column("signature", String(88), primary_key=True),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("observed_commitment", String(20), nullable=False),
    Column("status", String(20), nullable=False),
    Column("first_seen_at", DateTime(timezone=True), nullable=False),
    Column("checked_at", DateTime(timezone=True)),
    Column("checks", Integer, nullable=False),
    Index("ix_solana_finality_status", "status", "first_seen_at"),
)


def _utc(value: datetime) -> datetime:
    # PostgreSQL returns aware values; the light SQLite suite drops the zone of
    # what was written as UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _aware(value: datetime | None) -> datetime | None:
    return None if value is None else _utc(value)


def _raw(value: Decimal | int | None) -> int | None:
    return None if value is None else int(value)


def _launch_values(record: LaunchRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "network": record.network,
        "source": record.source.value,
        "curve_kind": record.curve_kind.value,
        "curve_account": record.curve_account,
        "mint": record.mint,
        "quote_mint": record.quote_mint,
        "creator": record.creator,
        "token_program": record.token_program,
        "name": record.name,
        "symbol": record.symbol,
        "uri": record.uri,
        "decimals": record.decimals,
        "supply_raw": record.supply_raw,
        "created_at": record.created_at,
        "created_at_basis": record.created_at_basis.value if record.created_at_basis else None,
        "first_detected_at": record.first_detected_at,
        "first_signature": record.first_signature,
        "detection_latency_ms": record.detection_latency_ms,
        "phase": record.phase.value,
        "price_quote_raw": record.price.quote_raw if record.price else None,
        "price_base_raw": record.price.base_raw if record.price else None,
        "price_quote_mint": record.price.quote_mint if record.price else None,
        "liquidity_quote_raw": record.liquidity_quote_raw,
        "latest_slot": record.latest_slot,
        "latest_evidence_at": record.latest_evidence_at,
        "latest_evidence_basis": record.latest_evidence_basis.value,
        "missing_at_detection": list(record.missing_at_detection),
        "flags": list(record.flags),
        "is_fixture": record.is_fixture,
    }


def _record(row: Any) -> LaunchRecord:
    price = (
        RawPrice(
            quote_raw=int(row.price_quote_raw),
            base_raw=int(row.price_base_raw),
            quote_mint=row.price_quote_mint,
        )
        if row.price_base_raw is not None
        else None
    )
    return LaunchRecord(
        id=row.id,
        network=row.network,
        source=row.source,
        curve_kind=row.curve_kind,
        curve_account=row.curve_account,
        mint=row.mint,
        quote_mint=row.quote_mint,
        creator=row.creator,
        token_program=row.token_program,
        name=row.name,
        symbol=row.symbol,
        uri=row.uri,
        decimals=row.decimals,
        supply_raw=_raw(row.supply_raw),
        created_at=_aware(row.created_at),
        created_at_basis=row.created_at_basis,
        first_detected_at=_utc(row.first_detected_at),
        first_signature=row.first_signature,
        phase=row.phase,
        price=price,
        liquidity_quote_raw=_raw(row.liquidity_quote_raw),
        latest_slot=row.latest_slot,
        latest_evidence_at=_utc(row.latest_evidence_at),
        latest_evidence_basis=row.latest_evidence_basis,
        missing_at_detection=tuple(row.missing_at_detection),
        flags=tuple(row.flags),
        is_fixture=row.is_fixture,
    )


def _trade_payload(trade: TradeObserved) -> dict[str, Any]:
    payload: dict[str, Any] = trade.model_dump(mode="json", exclude={"missing"})
    return payload


class _Transaction:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _insert(self, table: Table) -> Any:
        dialect = self.session.get_bind().dialect.name
        return (pg_insert if dialect == "postgresql" else sqlite_insert)(table)

    async def record_event(self, evidence: Evidence, network: str) -> bool:
        statement = (
            self._insert(events)
            .values(
                id=uuid4(),
                network=network,
                signature=evidence.signature,
                slot=evidence.slot,
                program_id=evidence.program_id,
                carrier=evidence.carrier.value,
                event_name=evidence.event_name,
                payload_sha256=evidence.payload_sha256,
                block_time=evidence.block_time,
                received_at=evidence.received_at,
                is_fixture=evidence.is_fixture,
            )
            .on_conflict_do_nothing()
            .returning(events.c.id)
        )
        return (await self.session.execute(statement)).first() is not None

    async def add_launch(self, record: LaunchRecord) -> bool:
        statement = (
            self._insert(launches)
            .values(**_launch_values(record))
            .on_conflict_do_nothing()
            .returning(launches.c.id)
        )
        return (await self.session.execute(statement)).first() is not None

    async def _locked(self, *conditions: Any) -> list[LaunchRecord]:
        # Read for update: the row a caller changes stays locked until its
        # transaction ends, so two ingesters cannot overwrite each other's
        # phase or latest state (FOR UPDATE on PostgreSQL; SQLite ignores it).
        rows = await self.session.execute(
            select(launches).where(*conditions).order_by(launches.c.id).with_for_update()
        )
        return [_record(row) for row in rows]

    async def launch(self, network: str, source: str, curve_account: str) -> LaunchRecord | None:
        found = await self._locked(
            launches.c.network == network,
            launches.c.source == source,
            launches.c.curve_account == curve_account,
        )
        return found[0] if found else None

    async def launches_by_mint(
        self, network: str, source: str, mint: str
    ) -> Sequence[LaunchRecord]:
        return await self._locked(
            launches.c.network == network, launches.c.source == source, launches.c.mint == mint
        )

    async def other_launches_with_mint(
        self, network: str, mint: str, excluding: UUID
    ) -> Sequence[LaunchRecord]:
        rows = await self.session.execute(
            select(launches).where(
                launches.c.network == network, launches.c.mint == mint, launches.c.id != excluding
            )
        )
        return [_record(row) for row in rows]

    async def update_launch(self, record: LaunchRecord) -> None:
        values = _launch_values(record)
        values.pop("id")
        await self.session.execute(
            launches.update().where(launches.c.id == record.id).values(**values)
        )

    async def add_trade(self, launch_id: UUID, trade: TradeObserved) -> None:
        await self.session.execute(
            trades.insert().values(
                id=uuid4(),
                launch_id=launch_id,
                signature=trade.evidence.signature,
                payload_sha256=trade.evidence.payload_sha256,
                slot=trade.evidence.slot,
                side=trade.side.value,
                trader=trade.trader,
                base_raw=trade.base_raw,
                occurred_at=trade.occurred_at,
                payload=_trade_payload(trade),
            )
        )


class SqlLaunchStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[StoreTransaction]:
        async with self.sessions.begin() as session:
            yield _Transaction(session)

    def transaction(self) -> AbstractAsyncContextManager[StoreTransaction]:
        return self._transaction()

    async def launches(self) -> Sequence[LaunchRecord]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(launches).order_by(launches.c.first_detected_at, launches.c.id)
            )
            return [_record(row) for row in rows]

    async def trades(self, launch_id: UUID) -> Sequence[TradeObserved]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(trades.c.payload)
                .where(trades.c.launch_id == launch_id)
                .order_by(trades.c.slot, trades.c.id)
            )
            return [TradeObserved.model_validate(row.payload) for row in rows]

    async def save_scores(self, items: Sequence[LaunchScore]) -> None:
        async with self.sessions.begin() as session:
            for score in items:
                await session.execute(
                    scores.insert().values(
                        id=uuid4(),
                        launch_id=score.launch_id,
                        scored_at=score.scored_at,
                        config_version=score.config_version,
                        config_fingerprint=score.config_fingerprint,
                        total=score.total,
                        coverage=score.coverage,
                        priority=score.priority.value,
                        dimensions=[item.model_dump(mode="json") for item in score.dimensions],
                    )
                )

    async def save_outcome_windows(self, items: Sequence[OutcomeWindow]) -> int:
        """Plan windows once; a window planned before is left as it is."""
        saved = 0
        async with self.sessions.begin() as session:
            for window in items:
                statement = (
                    _Transaction(session)
                    ._insert(outcome_windows)
                    .values(
                        launch_id=window.launch_id,
                        window_seconds=window.window_seconds,
                        due_at=window.due_at,
                        status=window.status.value,
                    )
                    .on_conflict_do_nothing()
                    .returning(outcome_windows.c.launch_id)
                )
                saved += (await session.execute(statement)).first() is not None
        return saved

    async def outcome_windows(self) -> Sequence[OutcomeWindow]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(outcome_windows).order_by(
                    outcome_windows.c.due_at, outcome_windows.c.launch_id
                )
            )
            return [
                OutcomeWindow(
                    launch_id=row.launch_id,
                    window_seconds=row.window_seconds,
                    due_at=_utc(row.due_at),
                    status=row.status,
                    measured_at=_aware(row.measured_at),
                    measurement=row.measurement,
                )
                for row in rows
            ]

    async def save_outcome_measurements(self, items: Sequence[OutcomeWindow]) -> None:
        """Store each window's current reading (status, time and facts)."""
        async with self.sessions.begin() as session:
            for window in items:
                await session.execute(
                    outcome_windows.update()
                    .where(
                        outcome_windows.c.launch_id == window.launch_id,
                        outcome_windows.c.window_seconds == window.window_seconds,
                    )
                    .values(
                        status=window.status.value,
                        measured_at=window.measured_at,
                        measurement=(
                            window.measurement.model_dump(mode="json")
                            if window.measurement is not None
                            else None
                        ),
                    )
                )

    async def score_count(self) -> int:
        async with self.sessions() as session:
            return len((await session.execute(select(scores.c.id))).all())


async def create_schema(connection: AsyncConnection) -> None:
    """Create this stage's schema and tables on the connection the caller owns.

    Explicit and idempotent. The connection's `schema_translate_map` decides
    where the tables land (tests use a throwaway schema; SQLite maps the schema
    away). Never called implicitly.
    """

    def create(sync: Connection) -> None:
        translate = sync.get_execution_options().get("schema_translate_map") or {}
        target = translate.get(SCHEMA, SCHEMA)
        if sync.dialect.name == "postgresql" and target is not None:
            # An identifier cannot be a bound parameter: allow only a plain one.
            if not isinstance(target, str) or _IDENTIFIER.fullmatch(target) is None:
                raise ValueError("Schema name must be a plain lowercase identifier")
            sync.execute(CreateSchema(target, if_not_exists=True))
        metadata.create_all(sync)

    await connection.run_sync(create)


__all__ = [
    "SCHEMA",
    "SqlLaunchStore",
    "budget_ledger",
    "checkpoints",
    "create_schema",
    "events",
    "launches",
    "metadata",
    "observer_runs",
    "outcome_windows",
    "schema_versions",
    "scores",
    "signature_finality",
    "trades",
]
