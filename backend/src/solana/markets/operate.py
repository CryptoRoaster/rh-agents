"""The activation: two switches, both off until an operator sets them.

    service     the continuous local evaluation (its own process, no provider)
    directory   requests to a public market directory, at most `day_requests` a UTC day

An activation is permanent until it is revoked, bounded by the documented
limits, stored with its operator and the digest of this policy, and logged. A
runtime whose policy differs does nothing (`POLICY_CHANGED`). A day's requests
are counted before they are sent and never given back, so a restart cannot spend
a day twice. The third step, handing free observation slots of the running
discovery to other markets, is a change of that operation and has no switch here.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import rules, store

FAMILY: Final = "mi-operation-1"
KEY: Final = "activation"
LOG_KEY: Final = "activation_log"
DAYS_KEY: Final = "directory_days"
PARTS: Final = ("service", "directory")
MAX_DAY_REQUESTS: Final = 2_000
MAX_PER_MINUTE: Final = 4  # documented: about 5 a minute without a key, per address
INTERVAL_SECONDS: Final = 60
CYCLE_MARKETS: Final = 2_000
CYCLE_SECONDS: Final = 45.0


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "classes": rules.VERSION,
        "service": {
            "interval": INTERVAL_SECONDS,
            "markets": CYCLE_MARKETS,
            "seconds": CYCLE_SECONDS,
            "provider": None,
        },
        "directory": {"day_requests": MAX_DAY_REQUESTS, "per_minute": MAX_PER_MINUTE},
        "trade_release": "NOT_GRANTED",
    }


DIGEST: Final = hashlib.sha256(json.dumps(document(), sort_keys=True).encode()).hexdigest()[:12]
POLICY: Final = f"{FAMILY}:{DIGEST}"


class ActivationRefused(ValueError):
    """Not confirmed, without an operator, or above the documented limit."""


async def activation(session: AsyncSession) -> dict[str, Any]:
    value = await store.get_state(session, KEY)
    return dict(value) if isinstance(value, dict) else {}


def state_of(document: Mapping[str, Any], part: str) -> str:
    item = document.get(part) or {}
    if not item.get("enabled"):
        return "NOT_ACTIVATED"
    return "ACTIVE" if item.get("policy") == POLICY else "POLICY_CHANGED"


async def switch(
    sessions: async_sessionmaker[AsyncSession],
    part: str,
    *,
    enabled: bool,
    operator: str,
    now: datetime,
    confirm: str = "",
    day_requests: int = MAX_DAY_REQUESTS,
    terms_confirmed: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    if part not in PARTS:
        raise ActivationRefused(f"PART_UNKNOWN: {', '.join(PARTS)}")
    if not operator.strip():
        raise ActivationRefused("OPERATOR_REQUIRED")
    if enabled and confirm != DIGEST:
        raise ActivationRefused(f"CONFIRM_POLICY: {DIGEST}")
    if enabled and part == "directory":
        if not terms_confirmed:
            raise ActivationRefused("TERMS_NOT_CONFIRMED: storing the directory's data")
        if not 1 <= day_requests <= MAX_DAY_REQUESTS:
            raise ActivationRefused(f"DAY_REQUESTS: 1..{MAX_DAY_REQUESTS}")
    entry: dict[str, Any] = {
        "enabled": enabled,
        "operator": operator[:80],
        "since": now.isoformat(),
        "reason": reason[:300],
        "policy": POLICY,
        "trade_release": "NOT_GRANTED",
    }
    if part == "directory":
        entry |= {
            "day_requests": day_requests if enabled else 0,
            "terms_confirmed": terms_confirmed,
        }
    async with sessions.begin() as session:
        await store.lock_state(session, KEY, {}, now)
        before = await activation(session)
        log = await store.get_state(session, LOG_KEY) or []
        await store.set_state(session, LOG_KEY, [*log, {"part": part, **entry}][-50:], now)
        await store.set_state(session, KEY, {**before, part: entry}, now)
        return {**before, part: entry}


async def requests_today(session: AsyncSession, now: datetime) -> int:
    days = await store.get_state(session, DAYS_KEY) or {}
    return int(days.get(now.date().isoformat(), 0))


async def take_request(sessions: async_sessionmaker[AsyncSession], now: datetime) -> bool:
    """Counts one request of today, before it is sent. False: none left, or switched off."""
    async with sessions.begin() as session:
        document = await activation(session)
        if state_of(document, "directory") != "ACTIVE":
            return False
        limit = min(int(document["directory"].get("day_requests") or 0), MAX_DAY_REQUESTS)
        await store.lock_state(session, DAYS_KEY, {}, now)  # two callers count one by one
        days = dict(await store.get_state(session, DAYS_KEY) or {})
        today = now.date().isoformat()
        used = int(days.get(today, 0))
        if used >= limit:
            return False
        kept = dict(sorted({**days, today: used + 1}.items())[-40:])
        await store.set_state(session, DAYS_KEY, kept, now)
        return True
