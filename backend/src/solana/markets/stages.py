"""The stage of a market in the observation funnel, and when it moves. Pure.

    INDEXED      known, never looked at
    SCREENED     looked at once or more, nothing that asks for more
    WATCHLIST    holds liquidity and trades, or scores well: worth a slot
    DEEP_WATCH   under observation right now
    COOLDOWN     its last observation ended in a proven pause; it waits
    REDISCOVERY  traded again after at least six hours without a known trade
    ARCHIVED     repeatedly observed without a trade; it returns on new activity

A stage never follows from missing data: an unobserved market stays where it is
known to be, and only proven silence leads to COOLDOWN or ARCHIVED.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

STAGES: Final[dict[str, str]] = {
    "INDEXED": "Erfasst",
    "SCREENED": "Vorgeprüft",
    "WATCHLIST": "Beobachtungswürdig",
    "DEEP_WATCH": "In Beobachtung",
    "COOLDOWN": "Pausiert",
    "REDISCOVERY": "Wiederentdeckt",
    "ARCHIVED": "Archiviert",
}
REASONS: Final[dict[str, str]] = {
    "KNOWN_ONLY": "bekannt, noch nicht angesehen",
    "LOOKED_AT": "angesehen, kein Anlass für mehr",
    "LIQUID_AND_TRADED": "Liquidität und Handel belegt",
    "GOOD_SCORE": "hohe Beobachtungspriorität",
    "SLOT_IN_USE": "belegt gerade einen Beobachtungsplatz",
    "PROVEN_PAUSE": "letzte Beobachtung endete ohne Handel",
    "ACTIVE_AGAIN": "nach langer Pause wieder gehandelt",
    "REPEATEDLY_SILENT": "mehrfach beobachtet, ohne Handel",
}
QUIET_SECONDS: Final = 150  # as the discovery releases a slot
ARCHIVE_LOOKS: Final = 3
ARCHIVE_SECONDS: Final = 86_400
WATCHLIST_SCORE: Final = 40.0
MIN_QUOTE: Final = 1.0  # SOL: the floor every existing entry rule has


@dataclass(frozen=True)
class Seen:
    watching: bool
    looks: int  # observation periods and point readings
    silent_looks: int  # observation periods since the last trade, each without one
    seconds_since_trade: float | None
    seconds_since_first_look: float | None
    ended_silent_seconds: float | None  # proven silence at the end of the last period
    liquidity_quote: float | None
    active_steps: int  # in the last observed hour
    rediscovered: bool | None
    score: float


def stage(seen: Seen) -> tuple[str, str]:
    if seen.watching:
        return "DEEP_WATCH", "SLOT_IN_USE"
    if seen.looks == 0:
        return "INDEXED", "KNOWN_ONLY"
    if seen.rediscovered:
        return "REDISCOVERY", "ACTIVE_AGAIN"
    quiet_for = (
        seen.seconds_since_trade
        if seen.seconds_since_trade is not None
        else seen.seconds_since_first_look
    )
    if (
        seen.silent_looks >= ARCHIVE_LOOKS
        and quiet_for is not None
        and quiet_for >= ARCHIVE_SECONDS
    ):
        return "ARCHIVED", "REPEATEDLY_SILENT"
    if seen.ended_silent_seconds is not None and seen.ended_silent_seconds >= QUIET_SECONDS:
        return "COOLDOWN", "PROVEN_PAUSE"
    if (seen.liquidity_quote or 0) >= MIN_QUOTE and seen.active_steps > 0:
        return "WATCHLIST", "LIQUID_AND_TRADED"
    if seen.score >= WATCHLIST_SCORE:
        return "WATCHLIST", "GOOD_SCORE"
    return "SCREENED", "LOOKED_AT"
