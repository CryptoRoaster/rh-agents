"""The observation's activation: two switches, both off until an operator sets them.

`security` allows live security readings (at most 100 reserved credits a UTC
day), `observation` the screens, account subscriptions and pool readings (at
most `OBSERVE_DAY_CREDITS`). Each activation is stored with its operator, its
limits and the policy digest, and its moment opens a new observation epoch:
results are always shown apart from those recorded before it. A runtime whose
policy differs from the activated one observes nothing (`POLICY_CHANGED`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.observe import policy
from src.solana.wallets.research import runner

KEY: Final = "observe_activation"
LOG_KEY: Final = "observe_activation_log"
SCHEMA: Final = 12
PARTS: Final = ("security", "observation")
LIMITS: Final = {
    "security": policy.SECURITY_DAY_CREDITS,
    "observation": policy.OBSERVE_DAY_CREDITS,
}


class ActivationRefused(ValueError):
    """Without an operator, an unknown part, or above the documented limit."""


async def activation(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with sessions() as session:
        value = await runner.get_state(session, KEY)
    return dict(value) if isinstance(value, dict) else {}


def day_limit(document: Mapping[str, Any], part: str) -> int:
    """Reserved credits a day this part may use now; 0 when it is off."""
    item = document.get(part) or {}
    if not item.get("enabled") or item.get("policy") != policy.POLICY:
        return 0
    return min(int(item.get("day_credits") or 0), LIMITS[part])


async def switch(
    sessions: async_sessionmaker[AsyncSession],
    part: str,
    *,
    enabled: bool,
    operator: str,
    now: datetime,
    reason: str = "",
    day_credits: int | None = None,
) -> dict[str, Any]:
    if part not in PARTS:
        raise ActivationRefused(f"PART_UNKNOWN: {', '.join(PARTS)}")
    if not operator.strip():
        raise ActivationRefused("OPERATOR_REQUIRED")
    credits = LIMITS[part] if day_credits is None else day_credits
    if not 1 <= credits <= LIMITS[part]:
        raise ActivationRefused(f"DAY_CREDITS: 1..{LIMITS[part]}")
    from src.solana.wallets.persistence import schema_version

    async with sessions() as session:
        version = await schema_version(await session.connection())
    if version is None or version < SCHEMA:
        raise ActivationRefused(f"WALLET_SCHEMA_BELOW_{SCHEMA}")
    before = await activation(sessions)
    entry = {
        "enabled": enabled,
        "operator": operator[:80],
        "reason": reason[:300],
        "since": now.isoformat(),
        "day_credits": credits if enabled else 0,
        "policy": policy.POLICY,
        "trade_release": "NOT_GRANTED",
    }
    document = {**before, part: entry}
    async with sessions.begin() as session:
        log = await runner.get_state(session, LOG_KEY) or []
        await runner.set_state(session, LOG_KEY, [*log, {"part": part, **entry}][-50:], now)
        await runner.set_state(session, KEY, document, now)
    return document


async def epochs(session: AsyncSession) -> list[dict[str, Any]]:
    """When the way of capturing changed, oldest first."""
    log = await runner.get_state(session, LOG_KEY) or []
    return [
        {k: item.get(k) for k in ("part", "enabled", "since", "policy", "day_credits")}
        for item in log
    ]
