"""Offline replay of a recorded observation database: data quality before and after.

Runs on a **copy** of a recorded database (never on the recording itself),
opens no network connection and calls no provider. It re-assesses every launch
and outcome window with `src.solana.quality`, optionally stores the result in
the schema-v3 quality tables of the copy, and reports what the cockpit said
before (no quality assessment) next to what it says after. Historical gaps
stay gaps: a fact the recording does not hold is reported UNKNOWN, never
reconstructed.
"""

from collections import Counter
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import outcome_windows, scores
from src.solana.live.quality_store import assess, persist, window_from_row
from src.solana.outcomes import NOT_REALISABLE, OutcomeStatus
from src.solana.quality import (
    RULES_VERSION,
    LiquidityQuality,
    PriceQuality,
    distribution,
    outcome_statistics,
    ranking,
    summarise_launches,
)
from src.solana.scoring import Dimension


async def _database_name(sessions: async_sessionmaker[AsyncSession]) -> str | None:
    async with sessions() as session:
        if session.get_bind().dialect.name != "postgresql":
            return None
        return str((await session.execute(text("SELECT current_database()"))).scalar_one())


async def _before(sessions: async_sessionmaker[AsyncSession], records: Any) -> dict[str, Any]:
    async with sessions() as session:
        windows = [window_from_row(row) for row in (await session.execute(select(outcome_windows)))]
        latest: dict[Any, Any] = {}
        for row in await session.execute(select(scores).order_by(scores.c.scored_at)):
            latest[row.launch_id] = row
    by_window: dict[int, Counter[str]] = {}
    changes: dict[int, list[str | None]] = {}
    for window in windows:
        by_window.setdefault(window.window_seconds, Counter())[window.status.value] += 1
        if window.status == OutcomeStatus.MEASURED and window.measurement is not None:
            changes.setdefault(window.window_seconds, []).append(window.measurement.price_change)
    known: Counter[str] = Counter()
    for row in latest.values():
        for part in row.dimensions:
            if part.get("band") is not None:
                known[part["dimension"]] += 1
    return {
        "launches": len(records),
        "price_known": sum(1 for record in records if record.price is not None),
        "liquidity_known": sum(1 for record in records if record.liquidity_quote_raw is not None),
        "outcomes_by_status": {
            str(seconds): dict(sorted(counts.items()))
            for seconds, counts in sorted(by_window.items())
        },
        "price_change_all_measured": {
            str(seconds): distribution(values) for seconds, values in sorted(changes.items())
        },
        "score_dimensions_known": {
            dimension.value: known.get(dimension.value, 0) for dimension in Dimension
        },
        "ranking_basis": "every MEASURED window, mode and price evidence not distinguished",
    }


async def replay_report(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, store: bool
) -> dict[str, Any]:
    assessment = await assess(sessions, now=now)
    records = list(assessment.records.values())
    before = await _before(sessions, records)
    stored = await persist(sessions, assessment, now=now) if store else None
    launches = list(assessment.launches.values())
    windows = sorted({item.window_seconds for item in assessment.outcomes})
    after = {
        "launch_quality": summarise_launches(launches),
        "price_verified": sum(1 for item in launches if item.price == PriceQuality.VERIFIED),
        "liquidity_real_reserves": sum(
            1 for item in launches if item.liquidity == LiquidityQuality.REAL_RESERVES
        ),
        "outcomes": outcome_statistics(assessment.outcomes),
        "excluded_ranking_entries": {
            str(seconds): sum(
                1
                for item in assessment.outcomes
                if item.window_seconds == seconds
                and item.status == OutcomeStatus.MEASURED.value
                and not item.comparable
            )
            for seconds in windows
        },
        "ranking_top10": {
            str(seconds): ranking(assessment.outcomes, seconds, limit=10) for seconds in windows
        },
        "score_dimensions_known": before["score_dimensions_known"],
        "score_note": "This order does not change the 5D score; its coverage is unchanged.",
    }
    return {
        "database": await _database_name(sessions),
        "assessed_at": now.isoformat(),
        "rules_version": RULES_VERSION,
        "stored": stored,
        "unreadable_snapshots": assessment.unreadable_snapshots,
        "before": before,
        "after": after,
        "note": NOT_REALISABLE,
    }


__all__ = ["replay_report"]
