"""One read of everything the intelligence views need, as plain values.

Read once per request inside READ ONLY transactions (the API's engine makes
every PostgreSQL transaction read-only); the analysis functions then work on
these values only, so they are testable without a database. Tables a schema
version does not have yet are not read: their part of the dataset is empty and
`schema_version` says why.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import (
    SqlLaunchStore,
    account_snapshots,
    budget_ledger,
    diagnostic_samples,
    launch_quality,
    outcome_quality,
    outcome_windows,
    provider_budgets,
    provider_claims,
    schema_findings,
    signature_finality,
)
from src.solana.discovery.store import LaunchRecord
from src.solana.intelligence.runs import RunWindow, aware, windows
from src.solana.live.state import ObserverState

CLAIMS_SCHEMA = 2
DIAGNOSTICS_SCHEMA = 3
# Account reads whose facts the intelligence views use (curve reads are only
# counted and timed: their decoded reserves are assessed by `src.solana.quality`).
FACT_KINDS = frozenset({"HOLDERS", "MINT", "TX_TIME"})


@dataclass(frozen=True)
class Snapshot:
    launch_id: UUID
    kind: str
    purpose: str
    status: str
    read_at: datetime
    facts: dict[str, Any]


@dataclass(frozen=True)
class Window:
    launch_id: UUID
    window_seconds: int
    due_at: datetime
    status: str


@dataclass(frozen=True)
class QualityRow:
    launch_id: UUID
    window_seconds: int | None
    values: dict[str, Any]


@dataclass(frozen=True)
class ClaimRow:
    kind: str
    launch_id: UUID | None
    mint: str | None
    received_at: datetime
    facts: dict[str, Any]


@dataclass(frozen=True)
class SampleRow:
    run_id: UUID
    event_class: str
    received_at: datetime
    sample: dict[str, Any]
    diagnosis: dict[str, Any]


@dataclass(frozen=True)
class FindingRow:
    run_id: UUID
    provider: str
    finding: str
    subject: str
    count: int


@dataclass
class Dataset:
    schema_version: int
    runs: list[RunWindow]
    launches: list[LaunchRecord]
    windows: list[Window] = field(default_factory=list)
    snapshots: list[Snapshot] = field(default_factory=list)
    curve_reads: dict[UUID, list[datetime]] = field(default_factory=dict)
    claims: list[ClaimRow] = field(default_factory=list)
    finality: dict[UUID, str] = field(default_factory=dict)
    launch_quality: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    outcome_quality: list[QualityRow] = field(default_factory=list)
    samples: list[SampleRow] = field(default_factory=list)
    findings: list[FindingRow] = field(default_factory=list)
    budgets: list[dict[str, Any]] = field(default_factory=list)
    guards: dict[str, dict[str, Any]] = field(default_factory=dict)

    def launch_ids(self, selected: Sequence[LaunchRecord]) -> set[UUID]:
        return {record.id for record in selected}


async def load(sessions: async_sessionmaker[AsyncSession], schema_version: int) -> Dataset:
    state = ObserverState(sessions)
    runs = windows(await state.runs(limit=10_000))
    launches = list(await SqlLaunchStore(sessions).launches())
    found = Dataset(schema_version=schema_version, runs=runs, launches=launches)
    async with sessions() as session:
        found.windows = [
            Window(row.launch_id, int(row.window_seconds), aware(row.due_at), str(row.status))
            for row in await session.execute(
                select(
                    outcome_windows.c.launch_id,
                    outcome_windows.c.window_seconds,
                    outcome_windows.c.due_at,
                    outcome_windows.c.status,
                )
            )
        ]
        found.finality = {
            row.launch_id: str(row.status)
            for row in await session.execute(
                select(signature_finality.c.launch_id, signature_finality.c.status)
            )
            if row.launch_id is not None
        }
        found.guards = {
            str(row.budget_key): {
                "limits": dict(row.limits or {}),
                "counters": dict(row.counters or {}),
                "exhausted": row.exhausted,
            }
            for row in await session.execute(select(budget_ledger))
        }
        if schema_version >= CLAIMS_SCHEMA:
            await _claims_and_reads(session, found)
        if schema_version >= DIAGNOSTICS_SCHEMA:
            await _quality_and_diagnostics(session, found)
    return found


async def _claims_and_reads(session: AsyncSession, found: Dataset) -> None:
    for row in await session.execute(
        select(
            account_snapshots.c.launch_id,
            account_snapshots.c.kind,
            account_snapshots.c.purpose,
            account_snapshots.c.status,
            account_snapshots.c.read_at,
            account_snapshots.c.facts,
        )
    ):
        if row.kind in FACT_KINDS:
            found.snapshots.append(
                Snapshot(
                    row.launch_id,
                    str(row.kind),
                    str(row.purpose),
                    str(row.status),
                    aware(row.read_at),
                    dict(row.facts or {}),
                )
            )
        elif row.kind == "CURVE":
            found.curve_reads.setdefault(row.launch_id, []).append(aware(row.read_at))
    for reads in found.curve_reads.values():
        reads.sort()
    found.claims = [
        ClaimRow(
            str(row.kind),
            row.launch_id,
            row.mint,
            aware(row.received_at),
            dict(row.facts or {}),
        )
        for row in await session.execute(
            select(
                provider_claims.c.kind,
                provider_claims.c.launch_id,
                provider_claims.c.mint,
                provider_claims.c.received_at,
                provider_claims.c.facts,
            )
        )
    ]
    found.budgets = [
        {
            "provider": str(row.provider),
            "period": str(row.period),
            "period_start": str(row.period_start),
            "credits_used": int(row.credits_used),
            "credits_limit": row.credits_limit,
            "requests": int(row.requests),
            "requests_limit": row.requests_limit,
            "http_attempts": int(row.http_attempts),
            "ws_messages": int(row.ws_messages),
            "ws_messages_limit": row.ws_messages_limit,
            "ws_bytes": int(row.ws_bytes),
            "ws_bytes_limit": row.ws_bytes_limit,
            "reconnects": int(row.reconnects),
            "reconnects_limit": row.reconnects_limit,
            "by_method": {str(k): int(v) for k, v in sorted((row.by_method or {}).items())},
            "exhausted": row.exhausted,
        }
        for row in await session.execute(select(provider_budgets))
    ]


async def _quality_and_diagnostics(session: AsyncSession, found: Dataset) -> None:
    for row in await session.execute(select(launch_quality)):
        values = dict(row._mapping)
        found.launch_quality[values.pop("launch_id")] = values
    for row in await session.execute(select(outcome_quality)):
        values = dict(row._mapping)
        found.outcome_quality.append(
            QualityRow(values.pop("launch_id"), int(values.pop("window_seconds")), values)
        )
    found.samples = [
        SampleRow(
            row.run_id,
            str(row.event_class),
            aware(row.received_at),
            dict(row.sample or {}),
            dict(row.diagnosis or {}),
        )
        for row in await session.execute(
            select(
                diagnostic_samples.c.run_id,
                diagnostic_samples.c.event_class,
                diagnostic_samples.c.received_at,
                diagnostic_samples.c.sample,
                diagnostic_samples.c.diagnosis,
            ).order_by(diagnostic_samples.c.received_at)
        )
    ]
    found.findings = [
        FindingRow(
            row.run_id,
            str(row.provider),
            str(row.finding),
            str(row.subject),
            int(row._mapping["count"]),
        )
        for row in await session.execute(select(schema_findings))
    ]


__all__ = [
    "ClaimRow",
    "Dataset",
    "FindingRow",
    "QualityRow",
    "SampleRow",
    "Snapshot",
    "Window",
    "load",
]
