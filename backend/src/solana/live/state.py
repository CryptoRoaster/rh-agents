"""Persistent observer state: checkpoints, budget ledger, runs, finality.

All writes go to the Solana observation database only. A checkpoint moves
forward only (a lower slot never replaces a higher one). The budget ledger
refuses a key whose limits changed or which was exhausted before.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import (
    budget_ledger,
    checkpoints,
    events,
    launches,
    observer_runs,
    signature_finality,
)
from src.solana.live.budget import Budget, BudgetCounters, BudgetLimits


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


LEASE_SECONDS: Final = timedelta(seconds=30)


class LedgerRefused(RuntimeError):
    """The budget key cannot be opened: exhausted before, or limits changed."""


class FinalityStatus(StrEnum):
    PROCESSED = "PROCESSED"  # a provider reported it at `processed`; not yet checked
    CONFIRMED = "CONFIRMED"  # seen (or checked) at `confirmed`; not yet finalized
    FINALIZED = "FINALIZED"
    FAILED = "FAILED"  # finalized with an error
    DROPPED = "DROPPED"  # unknown to the cluster after the grace period: reorg suspect
    # First checked only after the cluster's recent-status cache had passed it:
    # without a (more expensive) history search its finality stays UNKNOWN.
    UNVERIFIED = "UNVERIFIED"


OPEN_FINALITY: Final = (FinalityStatus.PROCESSED.value, FinalityStatus.CONFIRMED.value)


@dataclass(frozen=True)
class Checkpoint:
    stream_key: str
    last_slot: int
    last_signature: str
    updated_at: datetime


@dataclass(frozen=True)
class RunRecord:
    run_id: UUID
    mode: str
    is_fixture: bool
    budget_key: str
    provider_host: str
    program_id: str
    commitment: str
    started_at: datetime
    heartbeat_at: datetime
    stopped_at: datetime | None
    stop_reason: str | None
    ws_state: str
    stats: dict[str, Any]


def _insert(session: AsyncSession, table: Any) -> Any:
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    dialect = session.get_bind().dialect.name
    return (pg_insert if dialect == "postgresql" else sqlite_insert)(table)


class ObserverState:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    # -- checkpoints -----------------------------------------------------------

    async def checkpoint(self, stream_key: str) -> Checkpoint | None:
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(checkpoints).where(checkpoints.c.stream_key == stream_key)
                )
            ).first()
        if row is None:
            return None
        return Checkpoint(row.stream_key, row.last_slot, row.last_signature, _utc(row.updated_at))  # type: ignore[arg-type]

    async def save_checkpoint(
        self,
        stream_key: str,
        *,
        network: str,
        program_id: str,
        commitment: str,
        slot: int,
        signature: str,
        now: datetime,
    ) -> bool:
        """Move the checkpoint forward; False when a later slot is already stored."""
        async with self.sessions.begin() as session:
            inserted = (
                await session.execute(
                    _insert(session, checkpoints)
                    .values(
                        stream_key=stream_key,
                        network=network,
                        program_id=program_id,
                        commitment=commitment,
                        last_slot=slot,
                        last_signature=signature,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing()
                    .returning(checkpoints.c.stream_key)
                )
            ).first()
            if inserted is not None:
                return True
            moved = await session.execute(
                update(checkpoints)
                .where(checkpoints.c.stream_key == stream_key, checkpoints.c.last_slot <= slot)
                .values(last_slot=slot, last_signature=signature, updated_at=now)
            )
            return bool(moved.rowcount)  # type: ignore[attr-defined]

    # -- budget ledger ---------------------------------------------------------

    async def open_budget(
        self,
        key: str,
        limits: BudgetLimits,
        *,
        now: datetime,
        run: "RunRecord | None" = None,
        single_run: bool = False,
    ) -> Budget:
        """Open (or resume) the budget `key`; with `run`, also take its lease.

        In one transaction, with the ledger row locked: the limits must match,
        the key must not be exhausted, and no other run may hold the key (a run
        holds it until it stops or its heartbeat is older than `LEASE_SECONDS`).
        Two observers therefore never spend one budget side by side.

        `single_run`: the key allows one run in this database, ever. Any run
        recorded under it (stopped, crashed or still running) refuses the
        start: no resume, no extension, no repetition.
        """
        stored_limits = limits.model_dump(mode="json")
        async with self.sessions.begin() as session:
            locked = select(budget_ledger).where(budget_ledger.c.budget_key == key)
            row = (await session.execute(locked.with_for_update())).first()
            if row is None:
                await session.execute(
                    budget_ledger.insert().values(
                        budget_key=key,
                        limits=stored_limits,
                        counters=BudgetCounters().model_dump(mode="json"),
                        exhausted=None,
                        updated_at=now,
                    )
                )
                row = (await session.execute(locked.with_for_update())).first()
            assert row is not None
            if row.limits != stored_limits:
                raise LedgerRefused(f"Budget {key!r} was opened with other limits")
            if row.exhausted is not None:
                raise LedgerRefused(f"Budget {key!r} is exhausted ({row.exhausted})")
            if run is not None and single_run:
                earlier = (
                    await session.execute(
                        select(observer_runs.c.run_id)
                        .where(observer_runs.c.budget_key == key)
                        .limit(1)
                    )
                ).first()
                if earlier is not None:
                    raise LedgerRefused(
                        f"Budget {key!r} allows a single run and already had it "
                        f"(run {earlier.run_id}): no resume, extension or repetition"
                    )
            if run is not None:
                holder = (
                    await session.execute(
                        select(observer_runs.c.run_id).where(
                            observer_runs.c.budget_key == key,
                            observer_runs.c.stopped_at.is_(None),
                            observer_runs.c.heartbeat_at > now - LEASE_SECONDS,
                        )
                    )
                ).first()
                if holder is not None:
                    raise LedgerRefused(f"Budget {key!r} is in use by run {holder.run_id}")
                await self._insert_run(session, run)
        return Budget(limits, BudgetCounters.model_validate(row.counters))

    async def save_budget(self, key: str, budget: Budget, *, now: datetime) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                update(budget_ledger)
                .where(budget_ledger.c.budget_key == key)
                .values(
                    counters=budget.counters().model_dump(mode="json"),
                    exhausted=budget.exhausted,
                    updated_at=now,
                )
            )

    async def budget_row(self, key: str) -> dict[str, Any] | None:
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(budget_ledger).where(budget_ledger.c.budget_key == key)
                )
            ).first()
        return dict(row._mapping) if row is not None else None

    # -- runs ------------------------------------------------------------------

    async def start_run(self, run: RunRecord) -> None:
        async with self.sessions.begin() as session:
            await self._insert_run(session, run)

    @staticmethod
    async def _insert_run(session: AsyncSession, run: RunRecord) -> None:
        await session.execute(
            observer_runs.insert().values(
                run_id=run.run_id,
                mode=run.mode,
                is_fixture=run.is_fixture,
                budget_key=run.budget_key,
                provider_host=run.provider_host,
                program_id=run.program_id,
                commitment=run.commitment,
                started_at=run.started_at,
                heartbeat_at=run.heartbeat_at,
                stopped_at=None,
                stop_reason=None,
                ws_state=run.ws_state,
                stats=run.stats,
            )
        )

    async def heartbeat(
        self,
        run_id: UUID,
        *,
        now: datetime,
        ws_state: str,
        stats: dict[str, Any],
        stop_reason: str | None = None,
        stopped: bool = False,
    ) -> None:
        values: dict[str, Any] = {"heartbeat_at": now, "ws_state": ws_state, "stats": stats}
        if stopped:
            values |= {"stopped_at": now, "stop_reason": stop_reason}
        async with self.sessions.begin() as session:
            await session.execute(
                update(observer_runs).where(observer_runs.c.run_id == run_id).values(**values)
            )

    async def runs(self, limit: int = 50) -> list[RunRecord]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(observer_runs).order_by(observer_runs.c.started_at.desc()).limit(limit)
            )
            return [
                RunRecord(
                    run_id=row.run_id,
                    mode=row.mode,
                    is_fixture=row.is_fixture,
                    budget_key=row.budget_key,
                    provider_host=row.provider_host,
                    program_id=row.program_id,
                    commitment=row.commitment,
                    started_at=_utc(row.started_at),  # type: ignore[arg-type]
                    heartbeat_at=_utc(row.heartbeat_at),  # type: ignore[arg-type]
                    stopped_at=_utc(row.stopped_at),
                    stop_reason=row.stop_reason,
                    ws_state=row.ws_state,
                    stats=row.stats,
                )
                for row in rows
            ]

    async def coverage(self) -> list[tuple[datetime, datetime]]:
        """Observed intervals: each run from start to its last heartbeat."""
        return [(run.started_at, run.heartbeat_at) for run in await self.runs(limit=10_000)]

    # -- data provenance ---------------------------------------------------------

    async def has_launches(self, *, is_fixture: bool) -> bool:
        async with self.sessions() as session:
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(launches)
                    .where(launches.c.is_fixture == is_fixture)
                )
            ).scalar_one()
        return bool(count)

    async def seen_signatures(self, network: str, candidates: Sequence[str]) -> set[str]:
        if not candidates:
            return set()
        async with self.sessions() as session:
            rows = await session.execute(
                select(events.c.signature).where(
                    events.c.network == network, events.c.signature.in_(list(candidates))
                )
            )
            return {row.signature for row in rows}

    # -- finality ----------------------------------------------------------------

    async def track_new_launches(
        self, *, commitment: str, now: datetime, since: datetime | None = None
    ) -> int:
        """Start tracking the first signature of every launch not tracked yet.

        `first_seen_at` is when the launch was first detected, not when this
        pass ran (LIVE01: tracking at pass time made the first check wait a
        second pass, and a 60 s run made no finality request at all).
        `since`: only launches first detected at or after it (a run's own).
        """
        observed = (
            FinalityStatus.PROCESSED if commitment == "processed" else FinalityStatus.CONFIRMED
        )
        async with self.sessions.begin() as session:
            rows = (
                await session.execute(
                    select(
                        launches.c.id,
                        launches.c.network,
                        launches.c.first_signature,
                        launches.c.first_detected_at,
                    )
                    .outerjoin(
                        signature_finality,
                        and_(
                            signature_finality.c.network == launches.c.network,
                            signature_finality.c.signature == launches.c.first_signature,
                        ),
                    )
                    .where(
                        signature_finality.c.signature.is_(None),
                        *([launches.c.first_detected_at >= since] if since is not None else []),
                    )
                )
            ).all()
            for row in rows:
                await session.execute(
                    _insert(session, signature_finality)
                    .values(
                        network=row.network,
                        signature=row.first_signature,
                        launch_id=row.id,
                        observed_commitment=commitment,
                        status=observed.value,
                        first_seen_at=_utc(row.first_detected_at) or now,
                        checked_at=None,
                        checks=0,
                    )
                    .on_conflict_do_nothing()
                )
        return len(rows)

    async def unfinalized(
        self, *, older_than: datetime, limit: int, since: datetime | None = None
    ) -> list[tuple[str, str, datetime, int]]:
        """Open signatures (network, signature, first seen, checks so far), oldest
        first; with `since`, only those first seen at or after it."""
        async with self.sessions() as session:
            rows = await session.execute(
                select(
                    signature_finality.c.network,
                    signature_finality.c.signature,
                    signature_finality.c.first_seen_at,
                    signature_finality.c.checks,
                )
                .where(
                    signature_finality.c.status.in_(OPEN_FINALITY),
                    signature_finality.c.first_seen_at <= older_than,
                    *([signature_finality.c.first_seen_at >= since] if since is not None else []),
                )
                .order_by(signature_finality.c.first_seen_at)
                .limit(limit)
            )
            return [
                (row.network, row.signature, _utc(row.first_seen_at), int(row.checks))  # type: ignore[misc]
                for row in rows
            ]

    async def finality_counts(self) -> dict[str, int]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(signature_finality.c.status, func.count()).group_by(
                    signature_finality.c.status
                )
            )
            return {str(row[0]): int(row[1]) for row in rows}

    async def set_finality(
        self, network: str, signature: str, status: FinalityStatus, *, now: datetime
    ) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                update(signature_finality)
                .where(
                    signature_finality.c.network == network,
                    signature_finality.c.signature == signature,
                )
                .values(
                    status=status.value,
                    checked_at=now,
                    checks=signature_finality.c.checks + 1,
                )
            )

    async def mark_checked(self, network: str, signature: str, *, now: datetime) -> None:
        """A check that left the status open (still unknown or not yet final)."""
        async with self.sessions.begin() as session:
            await session.execute(
                update(signature_finality)
                .where(
                    signature_finality.c.network == network,
                    signature_finality.c.signature == signature,
                )
                .values(checked_at=now, checks=signature_finality.c.checks + 1)
            )

    async def finality_by_launch(self) -> dict[UUID, str]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(signature_finality.c.launch_id, signature_finality.c.status)
            )
            return {row.launch_id: row.status for row in rows}


__all__ = [
    "Checkpoint",
    "FinalityStatus",
    "LedgerRefused",
    "ObserverState",
    "RunRecord",
]
