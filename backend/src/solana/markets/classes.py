"""Which class a market belongs to: True, False, or None when that is not proven. Pure."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from src.solana.markets import rules
from src.solana.markets.activity import Tally


def all_of(items: Iterable[bool | None]) -> bool | None:
    """Kleene conjunction: one proven False decides, else any unknown stays unknown."""
    found = list(items)
    if any(item is False for item in found):
        return False
    return None if any(item is None for item in found) else True


@dataclass(frozen=True)
class Figures:
    """What the classes look at. `age_min` is a proven lower bound of the age,
    `age` the age itself when the creation is known."""

    age: float | None
    age_min: float | None
    liquidity_usd: float | None
    volume_1h_usd: float | None
    volume_1h_complete: bool
    traders_1h: int
    steps: Tally  # the last 12 completed intervals
    hours: Tally  # the last 24 hours
    days: Tally  # the last 7 days
    rediscovered: bool | None = None


def age_at_least(figures: Figures, seconds: int) -> bool | None:
    if figures.age is not None:
        return figures.age >= seconds
    if figures.age_min is not None and figures.age_min >= seconds:
        return True
    return None


def liquidity_at_least(figures: Figures, usd: int) -> bool | None:
    return None if figures.liquidity_usd is None else figures.liquidity_usd >= usd


def volume_at_least(figures: Figures, usd: int) -> bool | None:
    """A recorded volume is a lower bound unless the whole hour was observed."""
    if figures.volume_1h_usd is None:
        return None
    if figures.volume_1h_usd >= usd:
        return True
    return False if figures.volume_1h_complete else None


def classify(figures: Figures) -> dict[str, bool | None]:
    steady = figures.steps.at_least(rules.STEADY_MIN_STEPS)
    traders: bool | None = figures.traders_1h >= rules.STRICT_MIN_TRADERS
    if not traders and not figures.volume_1h_complete:
        traders = None
    older = all_of(
        (
            age_at_least(figures, rules.OLDER_MIN_AGE),
            liquidity_at_least(figures, rules.OLDER_MIN_LIQUIDITY),
        )
    )
    return {
        "OLDER_LIQUID": older,
        "STEADY": steady,
        "STEADY_STRICT": all_of(
            (steady, volume_at_least(figures, rules.STRICT_MIN_VOLUME), traders)
        ),
        "PERSISTENT": all_of((older, figures.hours.at_least(rules.PERSISTENT_MIN_HOURS), steady)),
        "ESTABLISHED": all_of(
            (
                age_at_least(figures, rules.ESTABLISHED_MIN_AGE),
                liquidity_at_least(figures, rules.ESTABLISHED_MIN_LIQUIDITY),
                figures.days.at_least(rules.ESTABLISHED_MIN_DAYS),
                figures.steps.at_least(1),
            )
        ),
        "VOLUME_SPIKE": all_of(
            (
                volume_at_least(figures, rules.SPIKE_MIN_VOLUME),
                figures.steps.at_most(rules.SPIKE_MAX_STEPS),
            )
        ),
        "REDISCOVERED": figures.rediscovered,
    }


PATTERNS: dict[str, str] = {
    "SUSTAINED": "Anhaltender Handel",
    "SPIKE": "Kurzer Ausschlag",
    "ARTIFICIAL_HINT": "Gleichmäßig, aber mit künstlichen Mustern",
    "FADING": "Handel lässt nach",
    "UNKNOWN": "Nicht beurteilbar",
}


def pattern(
    figures: Figures, *, top3_share: float | None, hints: Mapping[str, Any], ratio: float | None
) -> str:
    """Sustained trading, a short burst, or regularity that looks produced."""
    steady = figures.steps.at_least(rules.STEADY_MIN_STEPS)
    if steady is None and figures.steps.active == 0:
        return "UNKNOWN"
    if steady and hints.get("strong"):
        return "ARTIFICIAL_HINT"
    if top3_share is not None and top3_share >= 0.8 and not steady:
        return "SPIKE" if figures.steps.at_most(rules.SPIKE_MAX_STEPS) else "UNKNOWN"
    if steady:
        return "SUSTAINED"
    if ratio is not None and ratio < rules.VOLUME_ZERO_BELOW:
        return "FADING"
    return "UNKNOWN"
