"""What each check rests on, and what a rule that observes other markets does to it. Pure.

A simulated rule draws a watch that was really recorded. What that watch itself showed up to
the signal is the same under every rule: the rule only decides whether it was still open.
What came from elsewhere is not. Another choice of markets sees other wallets and other
trades of the same wallets, runs other relation passes and asks for other safety readings.
Nobody recorded what those would have said, so a check that rests on them has no answer in
such a scenario: neither the old PASS nor the old refusal is carried over.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Final

from src.solana.hub.quality import OPEN
from src.solana.signals import decide, rules

WATCH: Final = "WATCH"  # the drawn watch itself, up to the signal
MARKET: Final = "MARKET"  # the market's own nature and its launch, from the launch feed
WATCHES: Final = "WATCHES"  # earlier watches of the same market
WALLETS: Final = "WALLETS"  # trades of its wallets elsewhere, relations between them
READING: Final = "READING"  # a safety reading somebody asked for
OUTSIDE: Final = "OUTSIDE"  # a source nobody has; stays open under every rule
SOURCES: Final[dict[str, str]] = {
    WATCH: "die gezogene Beobachtung selbst, bis zum Signal: unverändert",
    MARKET: "Art und Start des Marktes, aus dem Startstrom: unverändert",
    WATCHES: "frühere Beobachtungen desselben Marktes: andere Auswahl, anderes Wissen",
    WALLETS: "Trades der Wallets in anderen Märkten und ihre Beziehungen",
    READING: "eine Sicherheitsprüfung, die jemand angefragt hat",
    OUTSIDE: "eine Quelle, die es hier nicht gibt",
}
ONE_GROUP: Final = "manipulation_groups"  # refused only because all buyers are one group
RESTS_ON: Final[Mapping[str, frozenset[str]]] = {
    "security": frozenset({READING}), "program": frozenset({READING}),
    "limits": frozenset({READING, WATCH}), "creator": frozenset({WATCH, WATCHES, READING}),
    "venue": frozenset({MARKET}), "liquidity": frozenset({WATCH}),
    "activity": frozenset({WATCH}), "data": frozenset({WATCH}),
    "manipulation": frozenset({WATCH}), ONE_GROUP: frozenset({WALLETS}),
    "entry": frozenset({WATCH}), "exit": frozenset({WATCH}), "costs": frozenset({WATCH}),
    "history": frozenset({WALLETS}), "positive": frozenset({WALLETS}),
    "groups": frozenset({WALLETS}), "age": frozenset({MARKET}),
    "liquidity_usd": frozenset({OUTSIDE}), "hours": frozenset({WATCHES}),
    "steps": frozenset({WATCHES}), "volume": frozenset({WATCH, WATCHES}),
}  # fmt: skip
SAFETY: Final = frozenset({"security", "program", "limits"})
# What the manipulation check says when the trades of the watch themselves refuse it.
_OWN_REASONS: Final = ("DOMINANT_BUYER", "ROUND_TRIPS")


@dataclass(frozen=True)
class Checks:
    """The answers a decision had, as it was made: the open and the refused ones."""

    open: frozenset[str] = field(default_factory=frozenset)
    refused: frozenset[str] = field(default_factory=frozenset)


def of(checks: Mapping[str, str], reasons: Mapping[str, str | None] | None = None) -> Checks | None:
    """None without any answer: nothing is known, which is not that everything passed."""
    if not checks:
        return None
    refused = {k for k, v in checks.items() if v == "REJECTED"}
    why = (reasons or {}).get("manipulation") or ""
    if "manipulation" in refused and why and not any(x in why for x in _OWN_REASONS):
        refused = refused - {"manipulation"} | {ONE_GROUP}
    return Checks(frozenset(k for k, v in checks.items() if v in OPEN), frozenset(refused))


@dataclass(frozen=True)
class Verdict:
    """None: what it rests on would have been different, and nobody recorded how."""

    decided: bool | None  # refused, or every check answered
    complete: bool | None  # every check answered
    qualified: bool | None
    safety: bool | None  # the safety reading was there and answered


UNKNOWN: Final = Verdict(None, None, None, None)


def reaching(offset: float, strategy: str) -> frozenset[str]:
    """The checks that read trades from before the drawn watch, for a signal whose block lies
    this many seconds into it. Those trades came from an earlier watch of the market or from
    the history of a wallet: other rules would have had others, or none.

    `data` waits for the last of all trades the decision uses, and one of them is always the
    trade before its window, however long ago that was."""
    found = {"data"} | ({"activity"} if offset < decide.RECENT else set())
    window = max(decide.WINDOWS.get(strategy, 0), rules.MANIPULATION_WINDOW)
    return frozenset(found | ({"manipulation"} if offset < window else set()))


@lru_cache(maxsize=8_192)
def judge(
    checks: Checks | None, changed: frozenset[str], before: frozenset[str] = frozenset()
) -> Verdict:
    """The verdict of a decision made under a rule that changed these sources. `before`: the
    checks that also read trades from before the watch (`reaching`)."""
    if checks is None:
        return UNKNOWN
    moved = frozenset(k for k, on in RESTS_ON.items() if on & changed)
    if changed & {WATCHES, WALLETS}:
        moved |= before
    if not moved:
        safe = not checks.open & {"security"}
        done = not checks.open
        return Verdict(bool(checks.refused) or done, done, done and not checks.refused, safe)
    refused, still_open = checks.refused - moved, checks.open - moved
    safety = None if "security" in moved else not checks.open & {"security"}
    if refused:
        # Refused by what the watch itself showed. Whether the rest had an answer is open.
        return Verdict(True, False if still_open else None, False, safety)
    if still_open:
        return Verdict(None, False, False, safety)
    return Verdict(None, None, None, safety)


__all__ = [
    "ONE_GROUP", "RESTS_ON", "SAFETY", "SOURCES", "Checks", "Verdict", "judge", "of", "reaching",
]  # fmt: skip
