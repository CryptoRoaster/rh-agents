"""PumpPortal claims into the observation database: stored apart, flagged, unverified.

A `NEW_TOKEN` claim becomes a launch row so that discovery is visible (and
scored, outcome-tracked and enriched) even while Helius is exhausted, but
everything the provider said stays a claim:

- the launch carries `PROVIDER_CLAIM_PUMPPORTAL`, `UNVERIFIED_ON_CHAIN` and
  `SLOT_UNKNOWN` until an account read or a signature status proves facts;
- no slot is known from the stream: `latest_slot` stores 0 together with
  `SLOT_UNKNOWN`, and every view shows it as UNKNOWN (never as slot 0);
- the creator, quote mint, decimals, supply, price and liquidity are left
  UNKNOWN — the provider's UI-unit numbers stay in the claim's facts and are
  never converted into raw on-chain amounts; the quote mint is **not**
  defaulted to SOL;
- creation time is UNKNOWN (the stream carries none), so detection latency is
  UNKNOWN unless a sampled `getTransaction` proves the block time.

A `MIGRATION` claim only adds `MIGRATION_CLAIMED` to a known launch (and makes
its curve a priority read): a phase moves only on on-chain evidence. With
`scope_since` set (a run scoped to its own launches), a launch first detected
before it is never changed: its migration claim is stored as a claim and
counted as `migrations_out_of_scope`.

Duplicates: one claim row per (provider, kind, signature); one launch per
curve account. A replayed or reconnected stream therefore adds nothing twice.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.models import CurveKind, EvidenceBasis, LaunchPhase
from src.solana.discovery.sql import SqlLaunchStore, launches, provider_claims
from src.solana.discovery.store import LaunchRecord
from src.solana.live.pumpportal import PROVIDER, STATED_COMMITMENT, Claim, ClaimKind
from src.solana.programs import NETWORK, LaunchSource

CLAIM_FLAGS: Final = ("PROVIDER_CLAIM_PUMPPORTAL", "UNVERIFIED_ON_CHAIN", "SLOT_UNKNOWN")
MIGRATION_CLAIMED: Final = "MIGRATION_CLAIMED"
UNKNOWN_AT_CLAIM: Final = (
    "created_at",
    "creator",
    "decimals",
    "liquidity",
    "price",
    "quote_mint",
    "slot",
    "supply",
    "token_program",
)


@dataclass
class ClaimStats:
    claims: int = 0
    duplicate_claims: int = 0
    launches_created: int = 0
    migrations_matched: int = 0
    migrations_unmatched: int = 0
    migrations_out_of_scope: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


def _insert(session: AsyncSession, table: Any) -> Any:
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    dialect = session.get_bind().dialect.name
    return (pg_insert if dialect == "postgresql" else sqlite_insert)(table)


def launch_from_claim(claim: Claim, *, is_fixture: bool) -> LaunchRecord:
    if claim.kind != ClaimKind.NEW_TOKEN or claim.curve_account is None:
        raise ValueError("Only a new-token claim with a curve account makes a launch")
    return LaunchRecord(
        id=uuid4(),
        network=NETWORK,
        source=LaunchSource.PUMP_FUN,
        curve_kind=CurveKind.PUMP_BONDING_CURVE,
        curve_account=claim.curve_account,
        mint=claim.mint,
        quote_mint=None,
        creator=None,
        token_program=None,
        name=claim.facts.get("name"),
        symbol=claim.facts.get("symbol"),
        uri=claim.facts.get("uri"),
        decimals=None,
        supply_raw=None,
        created_at=None,
        created_at_basis=None,
        first_detected_at=claim.received_at,
        first_signature=claim.signature,
        phase=LaunchPhase.BONDING_CURVE,
        price=None,
        liquidity_quote_raw=None,
        latest_slot=0,  # with SLOT_UNKNOWN: no slot is known, shown as UNKNOWN
        latest_evidence_at=claim.received_at,
        latest_evidence_basis=EvidenceBasis.RECEIVED_AT,
        missing_at_detection=UNKNOWN_AT_CLAIM,
        flags=tuple(dict.fromkeys((*CLAIM_FLAGS, *claim.flags))),
        is_fixture=is_fixture,
    )


class ClaimSink:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, is_fixture: bool) -> None:
        self.sessions, self.is_fixture = sessions, is_fixture
        self.store = SqlLaunchStore(sessions)
        self.stats = ClaimStats()
        self.scope_since: datetime | None = None

    async def accept(self, claim: Claim) -> UUID | None:
        """Store the claim (once); create or mark its launch. Returns the launch id."""
        self.stats.by_kind[claim.kind.value] = self.stats.by_kind.get(claim.kind.value, 0) + 1
        async with self.sessions.begin() as session:
            launch_id = await self._launch_for(session, claim)
            stored = (
                await session.execute(
                    _insert(session, provider_claims)
                    .values(
                        id=uuid4(),
                        provider=PROVIDER,
                        kind=claim.kind.value,
                        signature=claim.signature,
                        mint=claim.mint,
                        curve_account=claim.curve_account,
                        pool=claim.pool,
                        launch_id=launch_id,
                        stated_commitment=STATED_COMMITMENT,
                        received_at=claim.received_at,
                        payload_sha256=claim.payload_sha256,
                        facts=claim.facts,
                        is_fixture=self.is_fixture,
                    )
                    .on_conflict_do_nothing()
                    .returning(provider_claims.c.id)
                )
            ).first()
        if stored is None:
            self.stats.duplicate_claims += 1
            return launch_id
        self.stats.claims += 1
        if claim.kind == ClaimKind.MIGRATION:
            if launch_id is None:
                self.stats.migrations_unmatched += 1
            elif await self._mark_migration(launch_id):
                self.stats.migrations_matched += 1
            else:
                self.stats.migrations_out_of_scope += 1
            return launch_id
        if launch_id is None:
            record = launch_from_claim(claim, is_fixture=self.is_fixture)
            async with self.store.transaction() as transaction:
                if await transaction.add_launch(record):
                    self.stats.launches_created += 1
                    launch_id = record.id
            if launch_id is not None:
                async with self.sessions.begin() as session:
                    await session.execute(
                        update(provider_claims)
                        .where(
                            provider_claims.c.provider == PROVIDER,
                            provider_claims.c.kind == claim.kind.value,
                            provider_claims.c.signature == claim.signature,
                        )
                        .values(launch_id=launch_id)
                    )
        return launch_id

    async def _launch_for(self, session: AsyncSession, claim: Claim) -> UUID | None:
        if claim.curve_account is not None:
            row = (
                await session.execute(
                    select(launches.c.id).where(
                        launches.c.network == NETWORK,
                        launches.c.curve_account == claim.curve_account,
                    )
                )
            ).first()
            if row is not None:
                return row.id  # type: ignore[no-any-return]
        rows = (
            await session.execute(
                select(launches.c.id).where(
                    launches.c.network == NETWORK, launches.c.mint == claim.mint
                )
            )
        ).all()
        return rows[0].id if len(rows) == 1 else None

    async def _mark_migration(self, launch_id: UUID) -> bool:
        """Flag the launch; False when it lies before `scope_since` (left as it is)."""
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(launches.c.network, launches.c.source, launches.c.curve_account).where(
                        launches.c.id == launch_id
                    )
                )
            ).one()
        async with self.store.transaction() as transaction:
            record = await transaction.launch(row.network, row.source, row.curve_account)
            if record is not None and self.scope_since is not None:
                if _aware(record.first_detected_at) < self.scope_since:
                    return False
            if record is None or MIGRATION_CLAIMED in record.flags:
                return True
            await transaction.update_launch(
                record.model_copy(update={"flags": (*record.flags, MIGRATION_CLAIMED)})
            )
            return True


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def slot_known(flags: Sequence[str]) -> bool:
    return "SLOT_UNKNOWN" not in flags


__all__ = [
    "CLAIM_FLAGS",
    "MIGRATION_CLAIMED",
    "UNKNOWN_AT_CLAIM",
    "ClaimSink",
    "ClaimStats",
    "launch_from_claim",
    "slot_known",
]
