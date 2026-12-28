"""Which credits the wallet enrichment reserves per call (order option E).

The conservative model (10 per history call) stays in force until an operator
activates the calibrated one (2: the billed 1 times the safety factor). Even
then every window asks again (`choose`), and falls back to the conservative
model by itself when

- the activation is off or names another model version,
- the newest dashboard reading that spans enough history calls does not support
  a cost of 1, or would allow an average above what is reserved (`supported`),
- anything about it cannot be read.

The day limits do not change. A second limit joins them while the calibrated
model is used, the worst-case guard: even if every history call cost its dearest
documented price, the day stays within the plan's daily share, with the other
consumers' day limits set aside first (`guard_requests`). It caps the requests
of a window's approval, so the ledger enforces it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.live.costs import HELIUS_FREE_MONTHLY_CREDITS
from src.solana.wallets.analytics import costmodel
from src.solana.wallets.research import runner

KEY: Final = "cost_activation"
LOG_KEY: Final = "cost_activation_log"
MIN_HISTORY_CALLS: Final = 200  # a reading over fewer decides nothing
MIN_GUARD_REQUESTS: Final = 50  # below: not worth a window, wait for the next slot
CONSUMER: Final = "WALLET_INTEL"


class TariffRefused(ValueError):
    """Without an operator, the wrong model, or a reading that does not support it."""


@dataclass(frozen=True)
class Choice:
    model: costmodel.CostModel
    reason: str
    requests: int | None = None  # the guard's room for one window; None: no guard needed

    @property
    def calibrated(self) -> bool:
        return self.model is costmodel.CALIBRATED

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model.version,
            "reason": self.reason,
            "reserved": {m: self.model.reservation(m) for m in costmodel.HISTORY_METHODS},
            "guard_requests": self.requests,
        }


def history_cost_max(interval: Mapping[str, Any]) -> float | None:
    """The highest average cost per history call the reading leaves possible:
    everything not explained by standard calls and measured WebSocket bytes."""
    answered = interval["answered"]
    history = sum(int(answered.get(m, 0)) for m in costmodel.HISTORY_METHODS)
    if not history or interval.get("delta") is None:
        return None
    # `if_billed_1` starts at all calls plus the measured (lowest) WebSocket credits.
    others = int(interval["if_billed_1"][0]) - history
    return round((int(interval["delta"]) - others) / history, 3)


def supported(intervals: Sequence[Mapping[str, Any]]) -> tuple[bool, str, dict[str, Any] | None]:
    """Whether the newest telling reading covers the calibrated reservation."""
    for interval in reversed(intervals):
        answered = interval["answered"]
        history = sum(int(answered.get(m, 0)) for m in costmodel.HISTORY_METHODS)
        if history < MIN_HISTORY_CALLS:
            continue
        highest = history_cost_max(interval)
        found = {
            "from": interval["from"],
            "to": interval["to"],
            "delta": interval["delta"],
            "history_calls": history,
            "history_cost_max": highest,
            "verdict": interval["verdict"],
        }
        single = interval["verdict"] == "MEASURED_SINGLE_METHOD" and interval["cost"] >= 0.98
        if interval["verdict"] != "SUPPORTS_BILLED_1" and not single:
            return False, f"READING:{interval['verdict']}", found
        if highest is None or highest > costmodel.SAFETY_FACTOR:
            return False, "READING_ABOVE_RESERVATION", found
        return True, "SUPPORTED", found
    return False, "NO_READING", None


async def evidence(
    wallet_sessions: async_sessionmaker[AsyncSession],
    budget_sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
) -> tuple[bool, str, dict[str, Any] | None]:
    found = await costmodel.billing_intervals(
        budget_sessions, now=now, websocket_measured=costmodel.discovery_measured(wallet_sessions)
    )
    return supported(found["intervals"])


async def activation(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with sessions() as session:
        value = await runner.get_state(session, KEY)
    return dict(value) if isinstance(value, dict) else {}


async def switch(
    wallet_sessions: async_sessionmaker[AsyncSession],
    budget_sessions: async_sessionmaker[AsyncSession],
    *,
    enabled: bool,
    operator: str,
    now: datetime,
    confirm_model: str = "",
    reason: str = "",
) -> dict[str, Any]:
    if not operator.strip():
        raise TariffRefused("OPERATOR_REQUIRED")
    basis: dict[str, Any] | None = None
    if enabled:
        if confirm_model != costmodel.CALIBRATED.version:
            raise TariffRefused(f"CONFIRM_MODEL: {costmodel.CALIBRATED.version}")
        good, why, basis = await evidence(wallet_sessions, budget_sessions, now=now)
        if not good:
            raise TariffRefused(why)
    entry = {
        "enabled": enabled,
        "model": costmodel.CALIBRATED.version,
        "operator": operator[:80],
        "reason": reason[:300],
        "since": now.isoformat(),
        "evidence": basis,
    }
    async with wallet_sessions.begin() as session:
        log = await runner.get_state(session, LOG_KEY) or []
        await runner.set_state(session, LOG_KEY, [*log, entry][-50:], now)
        await runner.set_state(session, KEY, entry, now)
    return entry


async def worst_used_today(
    budget_sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> int:
    """This consumer's calls of the UTC day at their dearest documented price."""
    from src.solana.providerbudget.sql import reservations as r

    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    async with budget_sessions() as session:
        rows = await session.execute(
            select(r.c.method, func.count())
            .where(r.c.created_at >= start, r.c.consumer == CONSUMER, r.c.state != "RELEASED")
            .group_by(r.c.method)
        )
        return sum(int(count) * costmodel.worst_cost(str(method)) for method, count in rows.all())


def guard_requests(
    used_worst: int, day_limits: Mapping[str, int], now: datetime, *, slots: int
) -> int:
    """Requests the guard still allows by the end of this pacing slot, each
    counted at the dearest price. The rest of the day keeps its share."""
    others = sum(int(limit) for name, limit in day_limits.items() if name != CONSUMER)
    share = HELIUS_FREE_MONTHLY_CREDITS // costmodel.PLAN_DAYS
    day = max(0, share - max(others, costmodel.OTHER_CONSUMERS_DAY))
    slot = now.astimezone(UTC).hour * slots // 24
    dearest = max(costmodel.worst_cost(m) for m in costmodel.HISTORY_METHODS)
    return max(0, day * (slot + 1) // slots - used_worst) // dearest


async def choose(
    wallet_sessions: async_sessionmaker[AsyncSession],
    budget_sessions: async_sessionmaker[AsyncSession],
    *,
    day_limits: Mapping[str, int],
    now: datetime,
    slots: int,
) -> Choice:
    """The model of the next window; conservative whenever anything is missing."""
    try:
        active = await activation(wallet_sessions)
        if not active.get("enabled"):
            return Choice(costmodel.CONSERVATIVE, "NOT_ACTIVATED")
        if active.get("model") != costmodel.CALIBRATED.version:
            return Choice(costmodel.CONSERVATIVE, "MODEL_CHANGED")
        good, why, _ = await evidence(wallet_sessions, budget_sessions, now=now)
        if not good:
            return Choice(costmodel.CONSERVATIVE, why)
        used = await worst_used_today(budget_sessions, now=now)
    except Exception as error:  # noqa: BLE001 - unknown is dear, never cheap
        return Choice(costmodel.CONSERVATIVE, f"UNREADABLE:{type(error).__name__}")
    return Choice(
        costmodel.CALIBRATED,
        "SUPPORTED_AND_APPROVED",
        guard_requests(used, day_limits, now, slots=slots),
    )


def bound_reservation(provenance: Mapping[str, Any] | None) -> dict[str, int]:
    """The reservation per method a window's approval was issued with. Only the
    calibrated model's own figures are accepted; anything else is conservative."""
    bound = (provenance or {}).get("cost_model")
    model = (
        costmodel.CALIBRATED if bound == costmodel.CALIBRATED.version else costmodel.CONSERVATIVE
    )
    return dict(model.reserved)


__all__ = [
    "KEY",
    "LOG_KEY",
    "MIN_GUARD_REQUESTS",
    "MIN_HISTORY_CALLS",
    "Choice",
    "TariffRefused",
    "activation",
    "bound_reservation",
    "choose",
    "evidence",
    "guard_requests",
    "history_cost_max",
    "supported",
    "switch",
    "worst_used_today",
]
