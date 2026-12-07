"""Write a run's bounded diagnostic samples and schema-finding counts (schema v3)."""

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import diagnostic_samples, schema_findings
from src.solana.live.diagnostics import DiagnosticSampler, SchemaTracker


async def flush(
    sessions: async_sessionmaker[AsyncSession],
    run_id: UUID,
    provider: str,
    tracker: SchemaTracker,
    sampler: DiagnosticSampler,
) -> dict[str, int]:
    """Insert pending samples; upsert the counts that changed since the last flush."""
    samples = sampler.take()
    dirty = sorted(tracker.dirty)
    tracker.dirty = set()
    try:
        await _write(sessions, run_id, provider, tracker, samples, dirty)
    except BaseException:
        # Nothing is lost on a failed write: kept for the next flush.
        sampler.pending[:0] = samples
        tracker.dirty |= set(dirty)
        raise
    return {"samples": len(samples), "findings": len(dirty)}


async def _write(
    sessions: async_sessionmaker[AsyncSession],
    run_id: UUID,
    provider: str,
    tracker: SchemaTracker,
    samples: list[Any],
    dirty: list[tuple[str, str]],
) -> None:
    async with sessions.begin() as session:
        for item in samples:
            await session.execute(
                diagnostic_samples.insert().values(
                    id=uuid4(),
                    run_id=run_id,
                    provider=provider,
                    event_class=item.event_class,
                    received_at=item.received_at,
                    payload_sha256=item.payload_sha256,
                    frame_bytes=item.frame_bytes,
                    sample_bytes=item.size,
                    sample=item.sample,
                    diagnosis=item.diagnosis,
                )
            )
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        for finding, name in dirty:
            count = tracker.counts[(finding, name)]
            statement = insert(schema_findings).values(
                run_id=run_id,
                provider=provider,
                finding=finding,
                subject=name,
                count=count.count,
                first_seen_at=count.first_seen_at,
                last_seen_at=count.last_seen_at,
                example_type=count.example_type,
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["run_id", "provider", "finding", "subject"],
                    set_={
                        "count": statement.excluded.count,
                        "last_seen_at": statement.excluded.last_seen_at,
                    },
                )
            )


LATEST_SAMPLES = 50
MAX_FINDING_ROWS = 500  # subjects are bounded per run; this bounds them across runs


async def stored(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    """Every stored sample (projected) and finding count, for the cockpit."""
    async with sessions() as session:
        rows = list(
            reversed(
                (
                    await session.execute(
                        select(diagnostic_samples)
                        .order_by(diagnostic_samples.c.received_at.desc())
                        .limit(LATEST_SAMPLES)
                    )
                ).all()
            )
        )
        classes = (
            await session.execute(
                select(diagnostic_samples.c.event_class, func.count()).group_by(
                    diagnostic_samples.c.event_class
                )
            )
        ).all()
        counts = (
            await session.execute(
                select(
                    schema_findings.c.finding,
                    schema_findings.c.subject,
                    func.sum(schema_findings.c.count),
                )
                .group_by(schema_findings.c.finding, schema_findings.c.subject)
                .order_by(
                    func.sum(schema_findings.c.count).desc(),
                    schema_findings.c.finding,
                    schema_findings.c.subject,
                )
                .limit(MAX_FINDING_ROWS + 1)
            )
        ).all()
    truncated = len(counts) > MAX_FINDING_ROWS
    counts = counts[:MAX_FINDING_ROWS]
    by_class = {str(name): int(total) for name, total in classes}
    findings: dict[str, dict[str, int]] = {}
    for finding, name, total in counts:
        findings.setdefault(str(finding), {})[str(name)] = int(total)
    return {
        "scope": "all runs stored in this database",
        "findings_truncated": truncated,
        "samples_by_class": dict(sorted(by_class.items())),
        "samples": [
            {
                "event_class": row.event_class,
                "received_at": row.received_at.isoformat() if row.received_at else None,
                "payload_sha256": row.payload_sha256,
                "frame_bytes": row.frame_bytes,
                "sample": row.sample,
                "diagnosis": row.diagnosis,
            }
            for row in rows
        ],
        "findings": {name: dict(sorted(value.items())) for name, value in sorted(findings.items())},
    }


__all__ = ["flush", "stored"]
