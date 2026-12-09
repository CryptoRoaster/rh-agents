"""Assess stored evidence (`src.solana.quality`) and keep the result apart from it.

`assess` reads launches, their decoded curve snapshots and their outcome
windows, and returns the launch and window quality. `persist` upserts them
into the schema-v3 tables `solana_launch_quality` and
`solana_outcome_quality`; the evidence itself (launch rows, snapshots, stored
measurements) is never changed. Both are used by the observer's passes (for
launches whose evidence changed) and by the offline replay of a recorded
database copy (for all launches).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import (
    SqlLaunchStore,
    account_snapshots,
    launch_quality,
    outcome_quality,
    outcome_windows,
)
from src.solana.discovery.store import LaunchRecord
from src.solana.outcomes import CurveSample, OutcomeWindow
from src.solana.quality import (
    RULES_VERSION,
    LaunchMode,
    LaunchQuality,
    OutcomeQuality,
    assess_launch,
    assess_outcome,
    samples_by_launch,
)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return _utc(value)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


@dataclass
class Assessment:
    launches: dict[UUID, LaunchQuality] = field(default_factory=dict)
    outcomes: list[OutcomeQuality] = field(default_factory=list)
    records: dict[UUID, LaunchRecord] = field(default_factory=dict)
    unreadable_snapshots: int = 0


async def curve_samples(
    sessions: async_sessionmaker[AsyncSession], launch_ids: Sequence[UUID] | None = None
) -> tuple[dict[UUID, list[CurveSample]], int]:
    from src.solana.live.enrichment import sample_from_snapshot

    query = select(
        account_snapshots.c.launch_id,
        account_snapshots.c.read_at,
        account_snapshots.c.slot,
        account_snapshots.c.facts,
    ).where(account_snapshots.c.kind == "CURVE", account_snapshots.c.status == "DECODED")
    if launch_ids is not None:
        query = query.where(account_snapshots.c.launch_id.in_(list(launch_ids)))
    async with sessions() as session:
        rows = (await session.execute(query)).all()
    return samples_by_launch(
        ((row.launch_id, _utc(row.read_at), row.slot, row.facts) for row in rows),
        sample_from_snapshot,
    )


def window_from_row(row: Any) -> OutcomeWindow:
    return OutcomeWindow.model_validate(
        {
            "launch_id": row.launch_id,
            "window_seconds": row.window_seconds,
            "due_at": _aware(row.due_at),
            "status": row.status,
            "measured_at": _aware(row.measured_at),
            "measurement": row.measurement,
        }
    )


async def assess(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    launch_ids: Sequence[UUID] | None = None,
) -> Assessment:
    if launch_ids is not None and not launch_ids:
        return Assessment()
    store = SqlLaunchStore(sessions)
    records = (
        await store.launches()
        if launch_ids is None
        else await store.active_launches(ids=list(launch_ids))
    )
    ids = [record.id for record in records]
    grouped, unreadable = await curve_samples(sessions, None if launch_ids is None else ids)
    query = select(outcome_windows)
    if launch_ids is not None:
        query = query.where(outcome_windows.c.launch_id.in_(ids))
    async with sessions() as session:
        windows = [window_from_row(row) for row in (await session.execute(query)).all()]
    result = Assessment(unreadable_snapshots=unreadable)
    for record in records:
        result.records[record.id] = record
        result.launches[record.id] = assess_launch(record.id, grouped.get(record.id, []), now=now)
    for window in windows:
        owner = result.records.get(window.launch_id)
        if owner is None:  # pragma: no cover - windows reference launches by FK
            continue
        result.outcomes.append(
            assess_outcome(window, owner, grouped.get(owner.id, []), result.launches[owner.id])
        )
    return result


def _upsert(session: AsyncSession, table: Any, keys: Sequence[str], values: dict[str, Any]) -> Any:
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(table).values(**values)
    return statement.on_conflict_do_update(
        index_elements=list(keys),
        set_={name: statement.excluded[name] for name in values if name not in keys},
    )


async def persist(
    sessions: async_sessionmaker[AsyncSession], assessment: Assessment, *, now: datetime
) -> dict[str, int]:
    """Upsert every assessed launch and window; the evidence rows stay untouched."""
    async with sessions.begin() as session:
        for item in assessment.launches.values():
            latest = item.latest
            await session.execute(
                _upsert(
                    session,
                    launch_quality,
                    ("launch_id",),
                    {
                        "launch_id": item.launch_id,
                        "rules_version": RULES_VERSION,
                        "assessed_at": now,
                        "launch_mode": item.mode.value,
                        "mode_basis": item.mode_basis,
                        "mode_evidence_at": item.mode_evidence_at,
                        "mode_evidence_slot": item.mode_evidence_slot,
                        "mode_reads": item.mode_reads,
                        "real_quote_raw": latest.liquidity_quote_raw if latest else None,
                        "real_token_raw": latest.real_token_raw if latest else None,
                        "virtual_quote_raw": latest.virtual_quote_raw if latest else None,
                        "virtual_token_raw": latest.virtual_token_raw if latest else None,
                        "quote_basis": latest.quote_basis if latest else None,
                        "reserve_evidence_at": latest.read_at if latest else None,
                        "reserve_evidence_slot": latest.slot if latest else None,
                        "price_quality": item.price.value,
                        "liquidity_quality": item.liquidity.value,
                        "reasons": list(item.reasons),
                    },
                )
            )
        for window in assessment.outcomes:
            await session.execute(
                _upsert(
                    session,
                    outcome_quality,
                    ("launch_id", "window_seconds"),
                    {
                        "launch_id": window.launch_id,
                        "window_seconds": window.window_seconds,
                        "rules_version": RULES_VERSION,
                        "assessed_at": now,
                        "stored_status": window.status,
                        "launch_mode": window.mode.value,
                        "price_evidence": window.price_evidence.value,
                        "comparable": window.comparable,
                        "reasons": list(window.reasons),
                        "reference_price_quality": window.reference_price.value
                        if window.reference_price
                        else None,
                        "end_price_quality": window.end_price.value if window.end_price else None,
                        "reference_real_quote_raw": window.reference_real_quote_raw,
                        "end_real_quote_raw": window.end_real_quote_raw,
                        "price_change": window.price_change,
                    },
                )
            )
    return {"launches": len(assessment.launches), "windows": len(assessment.outcomes)}


async def changed_launches(
    sessions: async_sessionmaker[AsyncSession], since: datetime | None
) -> list[UUID]:
    """Launches with a curve read or a window measurement after `since`."""
    async with sessions() as session:
        reads = select(account_snapshots.c.launch_id).where(account_snapshots.c.kind == "CURVE")
        windows = select(outcome_windows.c.launch_id).where(
            outcome_windows.c.measured_at.is_not(None)
        )
        if since is not None:
            reads = reads.where(account_snapshots.c.read_at > since)
            windows = windows.where(outcome_windows.c.measured_at > since)
        found = {row[0] for row in await session.execute(reads.distinct())}
        found |= {row[0] for row in await session.execute(windows.distinct())}
    return sorted(found, key=str)


def mode_counts(assessment: Assessment) -> dict[str, int]:
    counts = {mode.value: 0 for mode in LaunchMode}
    for item in assessment.launches.values():
        counts[item.mode.value] += 1
    return counts


__all__ = [
    "Assessment",
    "assess",
    "changed_launches",
    "curve_samples",
    "mode_counts",
    "persist",
    "window_from_row",
]
