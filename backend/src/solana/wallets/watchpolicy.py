"""Which market keeps its slot, and which makes room. Pure, and off by default.

The running discovery (`discovery.watch_due_end`, `discovery.pick`) is unchanged while no
policy is given. A policy adds rules that use only what the connection itself has shown
so far: silence, messages, trades. Nothing looks at what a market did later.

The storm rule: a notification is paid for by its bytes whether or not it holds a trade.
Markets flooded by failed transactions send hundreds of messages per trade and use up
half of a connection. They make room once enough messages have shown it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol


class Watched(Protocol):
    """What a rule may see of a watch."""

    @property
    def started_at(self) -> datetime: ...
    @property
    def last_trade_at(self) -> datetime | None: ...
    @property
    def messages(self) -> int: ...
    @property
    def trades(self) -> int: ...


@dataclass(frozen=True)
class WatchPolicy:
    key: str
    name: str
    # Seconds of a silent connection, then new markets. It is a rule of the connection, not
    # of a watch: every slot is given up, also those of `spares` and `hold_seconds`, because
    # a socket that says nothing at all observes none of them. The simulation does the same,
    # and the rule written down for the holdout means this. Only a held position stays.
    refill_after: float | None = None
    max_refills: int = 1  # in a row without any frame: then the socket counts as dead
    probe_seconds: int = 0  # a market without a single message by then makes room
    yield_messages: int = 0  # from so many messages on ...
    yield_share: float = 0.0  # ... a smaller share of trades ends the watch
    extend_trades: int = 0  # so many trades, the last one recent, earn a longer first look
    extend_recent: int = 60
    slots: int | None = None  # markets at once; never more than the caller's own limit
    rotation: tuple[str, ...] | None = None
    margin_bytes: int = 0  # end this far below the reserved bytes, for one last usual frame
    # The largest frame a connection accepts; a larger one ends it. With it the margin is the
    # most that can still arrive, not what usually does (`reserve_of`). 0: as it runs today.
    frame_bytes: int = 0
    hold_seconds: int = 0  # a market keeps its slot at least so long ...
    hold_trades: int = 0  # ... once it has shown so many trades
    near_seconds: int = 0  # a window this close to being full is not cut off
    slots_low: int | None = None  # fewer markets at once ...
    low_share: float = 0.0  # ... while less than this share of the reserved bytes is left
    # Reasons of a watch this policy leaves to the ordinary rules. The draw by chance is the
    # sample other choices are judged against: ended by what it showed, it would be none.
    spares: tuple[str, ...] = ("COMPARISON",)


FRAME_HEAD: Final = 14  # the longest head of one WebSocket frame
READ_AHEAD: Final = 2  # frames: the one that passes the limit and the one read behind it
# What the event loop takes from the socket before a slow reader makes it wait. asyncio reads
# up to 256 KiB at a time, over TLS with its overhead. There are two places to hold it, the
# reader's queue and the TLS buffer; each can be just below its mark when one more read comes.
SOCKET_READ: Final = 4 * 262_144
CONTROL: Final = 256  # the handshake's rest, answers to pings, the closing frame


def reserve_of(policy: WatchPolicy | None) -> int:
    """Bytes kept free below the reserved ones. With a frame limit: what this side can still
    take in after its limit was passed. It is more than a connection of 0.5 or 1 MB holds, so
    such a one has no hard bound at all. What the provider had sent and this side never read
    is not in it either: nothing here can bound that."""
    if policy is None:
        return 0
    if not policy.frame_bytes:
        return policy.margin_bytes
    most = READ_AHEAD * (policy.frame_bytes + FRAME_HEAD) + SOCKET_READ + CONTROL
    return max(policy.margin_bytes, most)


def rules_for(policy: WatchPolicy | None, reason: str) -> WatchPolicy | None:
    """The policy of one watch: none for the reasons it spares."""
    return None if policy is None or reason in policy.spares else policy


def ends_early(policy: WatchPolicy, watch: Watched, now: datetime) -> str | None:
    """A reason to free the slot before the ordinary rules would, or None."""
    if (
        policy.yield_messages
        and watch.messages >= policy.yield_messages
        and watch.trades < policy.yield_share * watch.messages
    ):
        return "LOW_YIELD"
    age = (now - watch.started_at).total_seconds()
    if policy.probe_seconds and age >= policy.probe_seconds and watch.messages == 0:
        return "QUIET"
    return None


def goes_on(policy: WatchPolicy, watch: Watched, now: datetime, end: str) -> bool:
    """Whether a market that would end after its first look earns more time."""
    if end != "FIRST_LOOK_DONE" or not policy.extend_trades or watch.last_trade_at is None:
        return False
    recent = (now - watch.last_trade_at).total_seconds() <= policy.extend_recent
    return recent and watch.trades >= policy.extend_trades


WINDOWS: Final = (300, 600, 900)  # seconds; what a full window means to the checks
# A window is proven only by a frame that comes this much after its end: what
# `watchproof.ARRIVAL` keeps free, and the distance to the next usual frame.
PROVEN_AFTER: Final = 5


def holds(policy: WatchPolicy, watch: Watched, now: datetime) -> bool:
    """Whether a market keeps its slot though its look is over: for a guaranteed time, or
    because a window is nearly full. Counted from the confirmed subscription, where the
    proof begins. Floods and the caps of the budget are not affected by this."""
    began = getattr(watch, "confirmed_at", None) or watch.started_at
    age = (now - began).total_seconds()
    if policy.hold_seconds and watch.trades >= policy.hold_trades and age < policy.hold_seconds:
        return True
    return bool(watch.trades and policy.near_seconds) and any(
        n - policy.near_seconds <= age < n + PROVEN_AFTER for n in WINDOWS
    )


def slots_now(policy: WatchPolicy | None, slots: int, left_share: float) -> int:
    """Markets at once, by the share of the reserved bytes that is left. A market that is
    running is never ended for this: only its slot is not filled again."""
    if policy is None or policy.slots_low is None or left_share >= policy.low_share:
        return slots
    return min(slots, policy.slots_low)


# The comparison draw keeps its place in every rotation: without markets chosen by chance
# nothing could tell a better market from a better selection.
ROTATION_FRESH: Final = ("FRESH", "COMPARISON", "FRESH", "FRESH", "REWATCH", "FRESH")

POLICIES: Final[Mapping[str, WatchPolicy]] = {
    p.key: p
    for p in (
        WatchPolicy("REFILL", "Freie Plätze nachbesetzen", refill_after=90, max_refills=3,
                    margin_bytes=16_000),
        WatchPolicy(
            "EFFICIENT", "Nachbesetzen, nachrichtenlastige Märkte früh beenden",
            refill_after=90, max_refills=3, yield_messages=150, yield_share=0.05,
            extend_trades=10, rotation=ROTATION_FRESH, margin_bytes=16_000,
        ),
    )
}  # fmt: skip

__all__ = [
    "POLICIES", "ROTATION_FRESH", "WINDOWS", "WatchPolicy", "ends_early", "goes_on", "holds",
    "reserve_of", "rules_for", "slots_now",
]  # fmt: skip
