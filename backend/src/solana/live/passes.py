"""Periodic passes over stored launches: score snapshots and outcome windows.

**Score snapshots** extend the Stage 01 score with how current and how
trustworthy its evidence is: `freshness_seconds` (now − latest evidence),
`evidence_quality` (LOW on any integrity flag or a dropped/failed first
signature; MEDIUM until the first signature is finalized; HIGH otherwise, with
reasons), completeness (the score's coverage) and the reason for every UNKNOWN
dimension. A snapshot is stored when the score, its priority, a band or the
quality changed, so the stored series is the score's evolution, not noise.

A score is an observation priority. It is never a BUY approval, and UNKNOWN is
never a safety PASS: nothing here is read by any risk, approval or execution
path.

**Outcome windows** are planned for every launch and measured once due, from
the launch's own observed trades and the observer's run coverage — or, for a
launch discovered from a provider claim (no trade stream), from the curve
account reads taken at its due times (`outcomes.measure_from_samples`).
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import select

from src.solana.discovery.sql import SqlLaunchStore, account_snapshots, outcome_windows, scores
from src.solana.discovery.store import LaunchRecord
from src.solana.live.state import FinalityStatus, ObserverState
from src.solana.outcomes import (
    CurveSample,
    OutcomeStatus,
    OutcomeWindow,
    measure_from_samples,
    measure_window,
    plan_outcome_windows,
)
from src.solana.scoring import LaunchScore, ScoreConfig, score_launch

# Substrings of Stage 01 flags that mean two facts contradicted each other or a
# fact could not be resolved: evidence then counts as LOW quality.
INTEGRITY_MARKERS: Final = (
    "DISAGREE",
    "UNRESOLVED",
    "CONFLICT",
    "MINT_SEEN_IN_OTHER_LAUNCH",
    "OVERSIZED",
    "RESERVES_ZERO",
    "REORG",
)
RESCORE_WHILE_YOUNGER_THAN_SECONDS: Final = 900
# A launch whose evidence changed this recently is rescored even when old.
EVIDENCE_LOOKBACK_SECONDS: Final = 300
# Windows are planned for launches detected within this horizon (a stopped
# observer that restarts later plans the missed ones it can still see).
PLAN_LOOKBACK_SECONDS: Final = 4 * 86_400
# Launches discovered from a provider claim carry no trade stream.
POINT_SAMPLE_FLAG: Final = "PROVIDER_CLAIM_PUMPPORTAL"
UNVERIFIED_CLAIM: Final = "UNVERIFIED_ON_CHAIN"
MAX_SCORED_PER_PASS: Final = 2_000


class EvidenceQuality(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


def evidence_quality(
    record: LaunchRecord, finality: str | None
) -> tuple[EvidenceQuality, tuple[str, ...]]:
    reasons = [
        f"FLAG_{flag}"
        for flag in record.flags
        if any(marker in flag for marker in INTEGRITY_MARKERS)
    ]
    if finality in (FinalityStatus.DROPPED, FinalityStatus.FAILED):
        reasons.insert(0, f"FIRST_SIGNATURE_{finality}")
    if UNVERIFIED_CLAIM in record.flags:
        # A provider's statement that no chain read has confirmed yet.
        reasons.insert(0, "PROVIDER_CLAIM_NOT_VERIFIED_ON_CHAIN")
    if reasons:
        return EvidenceQuality.LOW, tuple(reasons)
    if finality != FinalityStatus.FINALIZED:
        reasons.append("FIRST_SIGNATURE_NOT_FINALIZED" if finality else "FINALITY_UNCHECKED")
    return (EvidenceQuality.MEDIUM if reasons else EvidenceQuality.HIGH), tuple(reasons)


@dataclass(frozen=True)
class ScoreSnapshot:
    score: LaunchScore
    freshness_seconds: int
    evidence_quality: EvidenceQuality
    quality_reasons: tuple[str, ...]
    unknown_reasons: dict[str, str]

    def signature(self) -> tuple[object, ...]:
        return (
            self.score.total,
            self.score.priority,
            tuple(item.band for item in self.score.dimensions),
            self.evidence_quality,
        )


def snapshot(
    record: LaunchRecord,
    score: LaunchScore,
    *,
    now: datetime,
    finality: str | None,
) -> ScoreSnapshot:
    quality, reasons = evidence_quality(record, finality)
    return ScoreSnapshot(
        score=score,
        freshness_seconds=max(0, int((now - record.latest_evidence_at).total_seconds())),
        evidence_quality=quality,
        quality_reasons=reasons,
        unknown_reasons={
            item.dimension.value: item.reason for item in score.dimensions if item.band is None
        },
    )


@dataclass
class PassReport:
    scored: int = 0
    snapshots_saved: int = 0
    windows_planned: int = 0
    windows_measured: dict[str, int] = field(default_factory=dict)


class Passes:
    def __init__(
        self, store: SqlLaunchStore, state: ObserverState, config: ScoreConfig | None = None
    ) -> None:
        self.store, self.state = store, state
        self.config = config or ScoreConfig()
        self._last: dict[UUID, tuple[tuple[object, ...], int]] = {}
        self._quality_since: datetime | None = None
        self.scope_since: datetime | None = None

    def limit_to(self, since: datetime) -> None:
        """Score, measure and assess only launches first detected at or after
        `since` (a run's own): an earlier run's rows are left exactly as they are."""
        self.scope_since = since
        self._quality_since = since

    def _in_scope(self, record: LaunchRecord) -> bool:
        return self.scope_since is None or _aware(record.first_detected_at) >= self.scope_since

    async def score(self, now: datetime) -> PassReport:
        report = PassReport()
        finality = await self.state.finality_by_launch()
        due: list[LaunchRecord] = []
        active = await self.store.active_launches(
            detected_after=now - timedelta(seconds=RESCORE_WHILE_YOUNGER_THAN_SECONDS),
            evidence_after=now - timedelta(seconds=EVIDENCE_LOOKBACK_SECONDS),
        )
        for record in active:
            if not self._in_scope(record):
                continue
            last = self._last.get(record.id)
            young = (now - record.first_detected_at).total_seconds() < (
                RESCORE_WHILE_YOUNGER_THAN_SECONDS
            )
            if last is None or young or last[1] != record.latest_slot:
                due.append(record)
        for record in due[-MAX_SCORED_PER_PASS:]:
            trades = await self.store.trades(record.id)
            item = snapshot(
                record,
                score_launch(record, trades, now=now, config=self.config),
                now=now,
                finality=finality.get(record.id),
            )
            report.scored += 1
            previous = self._last.get(record.id)
            if previous is None or previous[0] != item.signature():
                await self._save(item)
                report.snapshots_saved += 1
            self._last[record.id] = (item.signature(), record.latest_slot)
        return report

    async def _save(self, item: ScoreSnapshot) -> None:
        score = item.score
        async with self.store.sessions.begin() as session:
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
                    dimensions=[part.model_dump(mode="json") for part in score.dimensions],
                    freshness_seconds=item.freshness_seconds,
                    evidence_quality=item.evidence_quality.value,
                    quality_reasons=list(item.quality_reasons),
                    unknown_reasons=item.unknown_reasons,
                )
            )

    async def _score_history(self, launch_id: UUID) -> list[tuple[datetime, int | None]]:
        async with self.store.sessions() as session:
            rows = await session.execute(
                select(scores.c.scored_at, scores.c.total)
                .where(scores.c.launch_id == launch_id)
                .order_by(scores.c.scored_at)
            )
            return [(_aware(row.scored_at), row.total) for row in rows]

    async def _curve_samples(self, launch_id: UUID) -> list[CurveSample]:
        from src.solana.live.enrichment import sample_from_snapshot

        async with self.store.sessions() as session:
            rows = await session.execute(
                select(
                    account_snapshots.c.read_at,
                    account_snapshots.c.slot,
                    account_snapshots.c.facts,
                ).where(
                    account_snapshots.c.launch_id == launch_id,
                    account_snapshots.c.kind == "CURVE",
                    account_snapshots.c.status == "DECODED",
                )
            )
            return [sample_from_snapshot(_aware(r.read_at), r.slot, r.facts) for r in rows]

    async def quality(self, now: datetime) -> int:
        """Re-assess the data quality of launches whose evidence changed since the
        last pass (schema v3); the evidence rows themselves are never touched."""
        from src.solana.live.quality_store import assess, changed_launches, persist

        ids = await changed_launches(self.store.sessions, self._quality_since)
        if ids:
            assessment = await assess(self.store.sessions, now=now, launch_ids=ids)
            await persist(self.store.sessions, assessment, now=now)
        # Advanced only once stored: a failed pass is assessed again next time.
        self._quality_since = now
        return len(ids)

    async def outcomes(self, now: datetime) -> PassReport:
        report = PassReport()
        # Windows are planned once, for launches new since the planning horizon.
        horizon = now - timedelta(seconds=PLAN_LOOKBACK_SECONDS)
        if self.scope_since is not None:
            horizon = max(horizon, self.scope_since)
        fresh = await self.store.active_launches(detected_after=horizon)
        planned = [window for record in fresh for window in plan_outcome_windows(record)]
        report.windows_planned = await self.store.save_outcome_windows(planned)
        async with self.store.sessions() as session:
            rows = await session.execute(
                select(outcome_windows).where(
                    outcome_windows.c.status == OutcomeStatus.PENDING.value,
                    outcome_windows.c.due_at <= now,
                )
            )
            due = [
                OutcomeWindow(
                    launch_id=row.launch_id,
                    window_seconds=row.window_seconds,
                    due_at=_aware(row.due_at),
                    status=row.status,
                )
                for row in rows
            ]
        if not due:
            return report
        records = {
            record.id: record
            for record in await self.store.active_launches(
                ids=sorted({window.launch_id for window in due}, key=str)
            )
            if self._in_scope(record)
        }
        runs = await self.state.coverage()
        measured: list[OutcomeWindow] = []
        for window in due:
            record = records.get(window.launch_id)
            if record is None:  # out of scope (or, never, without its launch)
                continue
            history = await self._score_history(record.id)
            start = history[0][1] if history else None
            ends = [total for at, total in history if at <= window.due_at]
            if POINT_SAMPLE_FLAG in record.flags:
                result = measure_from_samples(
                    window,
                    record,
                    await self._curve_samples(record.id),
                    now=now,
                    score_start=start,
                    score_end=ends[-1] if ends else None,
                )
                if result.status == OutcomeStatus.PENDING:
                    continue  # its read may still come within the tolerance
            else:
                result = measure_window(
                    window,
                    record,
                    await self.store.trades(record.id),
                    now=now,
                    runs=runs,
                    score_start=start,
                    score_end=ends[-1] if ends else None,
                )
            measured.append(result)
            report.windows_measured[result.status.value] = (
                report.windows_measured.get(result.status.value, 0) + 1
            )
        await self.store.save_outcome_measurements(measured)
        return report


def _aware(value: datetime) -> datetime:
    from datetime import UTC

    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


__all__ = [
    "EvidenceQuality",
    "PassReport",
    "Passes",
    "ScoreSnapshot",
    "evidence_quality",
    "snapshot",
]
