"""The activation of the permanent passive observation: off until an operator sets it.

It is stored with its operator, its moment and the digest of this policy, holds
until it is revoked, and permits exactly one thing: reading the wallet memory and
writing the signal store. It holds no provider, no budget and no release to trade.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.signals import rules, runner

FAMILY: Final = "si-operation-1"
KEY: Final = "activation"
LOG: Final = "activation_log"
INTERVAL_SECONDS: Final = 60
CYCLE_MARKETS: Final = 500
CYCLE_SECONDS: Final = 45.0


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "rules": rules.VERSION,
        "interval": INTERVAL_SECONDS,
        "markets": CYCLE_MARKETS,
        "seconds": CYCLE_SECONDS,
        "provider": None,
        "paper_trading": None,
        "trade_release": "NOT_GRANTED",
    }


DIGEST: Final = rules.digest_of(document())[:12]
POLICY: Final = f"{FAMILY}:{DIGEST}"


class ActivationRefused(ValueError):
    """Without an operator, or not confirmed with the digest of this policy."""


def state_of(value: Mapping[str, Any] | None) -> str:
    if not value or not value.get("enabled"):
        return "NOT_ACTIVATED"
    return "ACTIVE" if value.get("policy") == POLICY else "POLICY_CHANGED"


async def activation(session: AsyncSession) -> dict[str, Any]:
    value = await runner.get_state(session, KEY)
    return dict(value) if isinstance(value, dict) else {}


async def switch(
    store: async_sessionmaker[AsyncSession], *, enabled: bool, operator: str, now: datetime,
    confirm: str = "", reason: str = "",
) -> dict[str, Any]:  # fmt: skip
    if not operator.strip():
        raise ActivationRefused("OPERATOR_REQUIRED")
    if enabled and confirm != DIGEST:
        raise ActivationRefused(f"CONFIRM_POLICY: {DIGEST}")
    await runner.require(store)
    entry = {
        "enabled": enabled,
        "operator": operator[:80],
        "since": now.isoformat(),
        "reason": reason[:300],
        "policy": POLICY,
        "trade_release": "NOT_GRANTED",
    }
    async with store.begin() as session:
        log = await runner.get_state(session, LOG) or []
        await runner.set_state(session, LOG, [*log, entry][-50:], now)
        await runner.set_state(session, KEY, entry, now)
    return entry
