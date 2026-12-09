"""Outcome tracking, prepared: which later readings each launch is owed.

A discovery is only worth its score if what followed can be measured. This
module plans, per launch, the windows after first detection at which a later
stage will read the launch again (phase, price, liquidity) and records them as
PENDING. Nothing here measures, fetches or fills a result; a window stays
PENDING until a reading exists, and no performance figure is ever derived
from a window that has none.
"""

from datetime import timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from pydantic import AwareDatetime, Field

from src.core.models import Contract
from src.solana.discovery.store import LaunchRecord

DEFAULT_WINDOWS_SECONDS: Final = (300, 900, 3_600, 14_400)


class OutcomeStatus(StrEnum):
    PENDING = "PENDING"


class OutcomeWindow(Contract):
    launch_id: UUID
    window_seconds: int = Field(strict=True, gt=0)
    due_at: AwareDatetime
    status: OutcomeStatus = OutcomeStatus.PENDING


def plan_outcome_windows(
    record: LaunchRecord, windows: tuple[int, ...] = DEFAULT_WINDOWS_SECONDS
) -> tuple[OutcomeWindow, ...]:
    if not windows or len(set(windows)) != len(windows) or min(windows) <= 0:
        raise ValueError("Outcome windows must be distinct positive durations")
    return tuple(
        OutcomeWindow(
            launch_id=record.id,
            window_seconds=seconds,
            due_at=record.first_detected_at + timedelta(seconds=seconds),
        )
        for seconds in sorted(windows)
    )


__all__ = ["DEFAULT_WINDOWS_SECONDS", "OutcomeStatus", "OutcomeWindow", "plan_outcome_windows"]
