"""The three phases of one approved observation run, fixed once at its start.

    started_at
      | observation: provider requests and subscriptions may start
    observation_end_at == provider_deadline_at
      | local drain: task drain + final database-only pass, no provider activity
    drain_deadline_at
      | grace: the observer should be gone; nobody signals it yet
    watchdog_term_at   -> the watchdog sends SIGTERM (once)
      | grace: a clean shutdown may still finish
    watchdog_kill_at   -> the watchdog sends SIGKILL

No provider request or subscription may start at or after
`provider_deadline_at`; one still in flight then is abandoned. The observer
(`src.solana.live.combined`) and the watchdog (`src.solana.live.watchdog`)
read their times from the same `RunDeadlines`, never from each other's guess.

This module imports nothing from the observer: the drain limit is passed in.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Final

DEFAULT_TERM_GRACE_SECONDS: Final = 60.0
DEFAULT_KILL_GRACE_SECONDS: Final = 90.0

_FIELDS: Final = (
    "started_at",
    "observation_end_at",
    "provider_deadline_at",
    "drain_deadline_at",
    "watchdog_term_at",
    "watchdog_kill_at",
)


def _positive(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} must be a number of seconds")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive, finite number of seconds")
    return float(value)


def _utc(name: str, value: object) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be an aware UTC datetime")
    return value


@dataclass(frozen=True)
class RunDeadlines:
    started_at: datetime
    observation_end_at: datetime
    provider_deadline_at: datetime
    drain_deadline_at: datetime
    watchdog_term_at: datetime
    watchdog_kill_at: datetime

    def __post_init__(self) -> None:
        moments = [_utc(name, getattr(self, name)) for name in _FIELDS]
        if self.provider_deadline_at != self.observation_end_at:
            raise ValueError("the provider deadline is the end of the observation window")
        ordered = [moments[0], moments[1], *moments[3:]]
        if any(later <= earlier for earlier, later in pairwise(ordered)):
            raise ValueError(
                "deadlines must be strictly ordered: started < observation end < drain "
                "deadline < watchdog TERM < watchdog KILL"
            )

    @classmethod
    def build(
        cls,
        started_at: datetime,
        *,
        approved_seconds: float,
        local_drain_limit_seconds: float,
        term_grace_seconds: float = DEFAULT_TERM_GRACE_SECONDS,
        kill_grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS,
    ) -> "RunDeadlines":
        started = _utc("started_at", started_at)
        observation_end = started + timedelta(
            seconds=_positive("approved_seconds", approved_seconds)
        )
        drain = observation_end + timedelta(
            seconds=_positive("local_drain_limit_seconds", local_drain_limit_seconds)
        )
        term = drain + timedelta(seconds=_positive("term_grace_seconds", term_grace_seconds))
        kill = term + timedelta(seconds=_positive("kill_grace_seconds", kill_grace_seconds))
        return cls(
            started_at=started,
            observation_end_at=observation_end,
            provider_deadline_at=observation_end,
            drain_deadline_at=drain,
            watchdog_term_at=term,
            watchdog_kill_at=kill,
        )

    def as_json(self) -> dict[str, str]:
        return {name: getattr(self, name).isoformat() for name in _FIELDS}

    @classmethod
    def from_json(cls, data: object) -> "RunDeadlines":
        """Parse `as_json()` output, or ValueError (fail closed)."""
        if not isinstance(data, dict) or set(data) != set(_FIELDS):
            raise ValueError(f"deadlines must hold exactly {', '.join(_FIELDS)}")
        parsed: dict[str, datetime] = {}
        for name in _FIELDS:
            value = data[name]
            if not isinstance(value, str):
                raise ValueError(f"{name} must be an ISO-8601 string")
            parsed[name] = datetime.fromisoformat(value)
        return cls(**parsed)


__all__ = ["DEFAULT_KILL_GRACE_SECONDS", "DEFAULT_TERM_GRACE_SECONDS", "RunDeadlines"]
