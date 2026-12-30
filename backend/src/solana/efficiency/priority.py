"""Which market's safety is read next, within the same day's credits. Pure.

The running order (`observe.policy.security_list`) reads the markets with recorded trades.
This order asks what a reading would decide: first a signal that lacks only this proof and
is about to expire, then other open signals, then markets that could still raise one. It
loosens nothing: a reading lasts as long as before, an unread market stays UNKNOWN, a
failed one is not asked again, and the day's credits are the caller's.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from src.solana.signals.gates import security_status
from src.solana.signals.rules import SECURITY_MAX_AGE
from src.solana.wallets.research.tape import Security

SECURITY_CHECKS: Final = frozenset({"security", "program", "limits"})
READ_SECONDS: Final = 3.0  # two requests; measured in the operation at about two
QUEUE_LIMIT: Final = 100


@dataclass(frozen=True)
class Want:
    """A market somebody would like to have read, and why."""

    mint: str
    open_checks: frozenset[str] = frozenset()  # of an undecided signal; empty: none yet
    refused: bool = False  # a check already refused it on its merits
    expires_at: datetime | None = None
    last_trade_at: datetime | None = None
    buyers: int = 0  # independent buyer groups lately; without groups: wallets, too many
    window_left: float | None = None  # seconds until its first full window
    known_wallets: int = 0  # of the buyers, known from before


OTHER: Final = 5
TIERS: Final[dict[str, str]] = {
    "0": "Signal, dem nur dieser Nachweis fehlt",
    "1": "anderes offenes Signal",
    "2": "mehrere unabhängige Käufer",
    "3": "Fenster fast vollständig",
    "4": "bekannte Wallets",
    "5": "anderer aktiver Markt",
}
MIN_BUYERS: Final = 3
NEAR_SECONDS: Final = 90.0


def rank(want: Want, now: datetime) -> tuple[int, float] | None:
    """Lower is sooner; None: a reading could decide nothing."""
    if want.refused:
        return None
    if want.open_checks:
        if want.expires_at is None or not want.open_checks & SECURITY_CHECKS:
            return None
        left = (want.expires_at - now).total_seconds()
        if left < READ_SECONDS:
            return None  # the answer would come after the end
        return (0 if want.open_checks <= SECURITY_CHECKS else 1), left
    quiet = 1e9 if want.last_trade_at is None else (now - want.last_trade_at).total_seconds()
    if want.buyers >= MIN_BUYERS:
        return 2, quiet
    if want.window_left is not None and 0 <= want.window_left <= NEAR_SECONDS:
        return 3, want.window_left
    return (4 if want.known_wallets else OTHER), quiet


def choose(
    wants: Sequence[Want], readings: Mapping[str, Sequence[Security]], now: datetime, *, room: int
) -> list[str]:
    """At most `room` markets to read. One asked for twice counts once; one with a reading
    that still holds is reused; a failed one stays failed."""
    best: dict[str, tuple[int, float, str]] = {}
    for want in wants:
        placed = rank(want, now)
        if placed is None:
            continue
        own = readings.get(want.mint, ())
        newest = max(own, key=lambda r: r.known_at, default=None)
        if newest is not None:
            if newest.verdict == "FAIL":
                continue
            status, _ = security_status(newest, now)
            fresh = now - newest.known_at <= timedelta(seconds=SECURITY_MAX_AGE)
            if status == "PASS" or fresh:
                continue  # it holds, or it was incomplete and just asked
        item = (*placed, want.mint)
        if want.mint not in best or item < best[want.mint]:
            best[want.mint] = item
    return [mint for _, _, mint in sorted(best.values())[: max(0, min(room, QUEUE_LIMIT))]]


__all__ = ["OTHER", "READ_SECONDS", "SECURITY_CHECKS", "TIERS", "Want", "choose", "rank"]
