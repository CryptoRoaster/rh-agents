"""Which markets are looked at how closely, for how long, and for how many credits.

    1 DISCOVERY   the free launch feed and the log watches (`discovery.py`, unchanged)
    2 SCREEN      up to 100 candidate curves in one read: is there a market at all?
    3 ACTIVE      the discovery's log watch: every trade with its trader
    4 DEEP        an account subscription on a liquid standard curve that is, or just
                  was, in a log watch: every state for an hour after its last trader
                  data, so a signal's 30 s delay and its longest exit fit in
    5 FOLLOW_UP   point readings of those markets with the next screens; and the
                  PumpSwap pool of a market that migrated while it was followed

Selection never looks at whether a price rose. A market enters DEEP because
trades of it are being recorded and at least `MIN_REAL_SOL` is in it, the same
floor an entry has. Screens cover the newest launches, the followed markets and
a seeded comparison draw. The one change to the discovery (`prefer_screened`)
only orders its FRESH slots, and only by "holds SOL"; its REWATCH and COMPARISON
slots stay as they are, so inactive markets keep their share.

Everything here is a constant of `document()`: the activation stores its digest,
and a changed policy is a new observation epoch, never a silent change.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from src.solana.accounts import CurveFacts
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets.discovery import market_key
from src.solana.wallets.research import rules

FAMILY: Final = "wi-observe-1"

# --- budgets (reserved credits per UTC day) ---------------------------------------------
SECURITY_DAY_CREDITS: Final = 100  # the order's hard cap
OBSERVE_DAY_CREDITS: Final = 400
BURST_HOURS: Final = 3  # the day's share is paced, this many hours ahead

# --- 2 SCREEN ---------------------------------------------------------------------------
SCREEN_SECONDS: Final = 900
SCREEN_SIZE: Final = 100
SCREEN_COMPARISON: Final = 20  # of SCREEN_SIZE, drawn by the seed
SCREEN_MIN_AGE: Final = 60
SCREEN_MAX_AGE: Final = 6 * 3_600
SCREEN_VALID_SECONDS: Final = 1_800

# --- 4 DEEP -----------------------------------------------------------------------------
MIN_REAL_SOL: Final = rules.MIN_REAL_SOL
DEEP_SLOTS: Final = 12
POOL_SLOTS: Final = 3
HORIZON_SECONDS: Final = 3_600  # after the last trade with a known trader
DEEP_MAX_SECONDS: Final = 3 * 3_600
SESSION_BYTES: Final = 500_000  # one connection: 1 + 2 per 0.1 MB = 11 credits
SESSION_SECONDS: Final = 4 * 3_600
MARKET_BYTES: Final = 1_000_000  # per market and UTC day: one storm may not take the day
HORIZONS: Final = (120, 300, 900, 1_800, 3_600)

# --- security ---------------------------------------------------------------------------
SECURITY_BATCH: Final = 4  # markets in one round (their accounts fit one read)
READINGS_PER_MARKET: Final = 4  # a day; a reading lasts 900 s
RETRY_SECONDS: Final = (300, 900, 1_800, 3_600)  # after a failed request

LIVE: Final = "LIVE"
THIN: Final = "THIN"
MAYHEM: Final = "MAYHEM"
COMPLETE: Final = "COMPLETE"
UNSUPPORTED: Final = "UNSUPPORTED"
ABSENT: Final = "ABSENT"


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "security": {
            "day_credits": SECURITY_DAY_CREDITS,
            "batch": SECURITY_BATCH,
            "readings_per_market": READINGS_PER_MARKET,
            "max_age": rules.SECURITY_MAX_AGE_SECONDS,
        },
        "screen": {
            "every": SCREEN_SECONDS,
            "size": SCREEN_SIZE,
            "comparison": SCREEN_COMPARISON,
            "age": [SCREEN_MIN_AGE, SCREEN_MAX_AGE],
            "valid": SCREEN_VALID_SECONDS,
        },
        "deep": {
            "min_real_sol": MIN_REAL_SOL,
            "slots": DEEP_SLOTS,
            "pool_slots": POOL_SLOTS,
            "horizon": HORIZON_SECONDS,
            "max": DEEP_MAX_SECONDS,
            "session_bytes": SESSION_BYTES,
            "session_seconds": SESSION_SECONDS,
            "market_bytes_per_day": MARKET_BYTES,
        },
        "observe_day_credits": OBSERVE_DAY_CREDITS,
        "burst_hours": BURST_HOURS,
        "discovery": "FRESH slots prefer curves a screen found LIVE; REWATCH and COMPARISON as is",
    }


DIGEST: Final = hashlib.sha256(
    json.dumps(document(), sort_keys=True, default=str).encode()
).hexdigest()[:12]
POLICY: Final = f"{FAMILY}:{DIGEST}"


def session_credits(session_bytes: int = SESSION_BYTES) -> int:
    from src.solana.wallets.discovery import estimated_credits

    return estimated_credits(session_bytes)


def paced(day_credits: int, now: datetime) -> int:
    """What may be reserved by `now`: the elapsed hours plus `BURST_HOURS` of 24."""
    start = datetime(now.year, now.month, now.day, tzinfo=UTC)
    hours = int((now - start).total_seconds() // 3_600) + BURST_HOURS
    return day_credits * min(24, hours) // 24


def classify(curve: CurveFacts | None, *, present: bool) -> str:
    if not present:
        return ABSENT
    if curve is None or curve.quote_mint not in (None, WRAPPED_SOL_MINT):
        return UNSUPPORTED
    if curve.complete:
        return COMPLETE
    if curve.is_mayhem_mode:
        return MAYHEM
    return LIVE if curve.real_quote_reserves >= MIN_REAL_SOL else THIN


@dataclass(frozen=True)
class Candidate:
    mint: str
    curve: str
    kind: str  # STANDARD / MAYHEM / UNKNOWN
    state: str
    first_seen_at: datetime
    last_trade_at: datetime | None
    screened_at: datetime | None = None


def screen_list(
    candidates: Sequence[Candidate], followed: Sequence[str], now: datetime
) -> list[Candidate]:
    """Followed markets first, then the seeded comparison share, then the newest."""
    by_mint = {c.mint: c for c in candidates}
    chosen: dict[str, Candidate] = {m: by_mint[m] for m in followed if m in by_mint}

    def due(c: Candidate) -> bool:
        return c.screened_at is None or (now - c.screened_at).total_seconds() >= SCREEN_SECONDS

    pool = [c for c in candidates if c.mint not in chosen and c.kind != "MAYHEM" and due(c)]
    draw = sorted(
        pool, key=lambda c: (c.screened_at is not None, market_key(f"{now:%Y%m%d%H}{c.mint}"))
    )
    for candidate in draw[:SCREEN_COMPARISON]:
        chosen[candidate.mint] = candidate
    fresh = sorted(
        (
            c
            for c in pool
            if c.mint not in chosen
            and SCREEN_MIN_AGE <= (now - c.first_seen_at).total_seconds() <= SCREEN_MAX_AGE
        ),
        key=lambda c: (-c.first_seen_at.timestamp(), c.mint),
    )
    for candidate in fresh:
        if len(chosen) >= SCREEN_SIZE:
            break
        chosen[candidate.mint] = candidate
    return list(chosen.values())[:SCREEN_SIZE]


@dataclass(frozen=True)
class Active:
    """A market with recorded trades, as the observation sees it now."""

    mint: str
    curve: str
    kind: str
    real_sol: int
    last_trade_at: datetime  # with a known trader: the last moment a signal could have
    watched: bool  # in a log watch now
    creator: str | None = None
    complete: bool = False


def deep_list(
    active: Sequence[Active], following: Mapping[str, datetime], now: datetime
) -> list[Active]:
    """The markets to follow by account state now, most recent trader data first."""

    def wanted(market: Active) -> bool:
        since = following.get(market.mint)
        return (
            market.kind == "STANDARD"
            and not market.complete
            and (market.real_sol >= MIN_REAL_SOL or since is not None)
            and now - market.last_trade_at <= timedelta(seconds=HORIZON_SECONDS)
            and (since is None or now - since <= timedelta(seconds=DEEP_MAX_SECONDS))
        )

    # A market already followed keeps its place: a cut observation proves less
    # than one market more would add.
    chosen = sorted(
        (m for m in active if wanted(m)),
        key=lambda m: (m.mint not in following, -m.last_trade_at.timestamp(), m.mint),
    )
    return chosen[:DEEP_SLOTS]


def security_list(
    active: Sequence[Active],
    readings: Mapping[str, tuple[int, datetime]],  # mint: (today's readings, the newest)
    now: datetime,
) -> list[Active]:
    """Markets in a log watch without a valid reading: a signal can come any second.

    The reading has to be there before the signal. One that arrives after it
    never legitimises that signal, only later ones.
    """
    due = []
    for market in active:
        count, newest = readings.get(market.mint, (0, None))
        fresh = newest is not None and (now - newest).total_seconds() < (
            rules.SECURITY_MAX_AGE_SECONDS - 60
        )
        if (
            market.watched
            and market.kind == "STANDARD"
            and not market.complete
            and market.real_sol >= MIN_REAL_SOL
            and not fresh
            and count < READINGS_PER_MARKET
        ):
            due.append(market)
    due.sort(key=lambda m: (readings.get(m.mint, (0, None))[0], -m.last_trade_at.timestamp()))
    return due[:SECURITY_BATCH]
