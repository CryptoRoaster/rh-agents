"""The analytics in the permanent operation: an audited activation and one cycle.

The controller runs `analytics_cycle` as a side task (beside the discovery).
It does nothing until an operator's activation stands (`enable`), and stops
with `disable`; both are written to `wi_analytics_runs` (state ENABLED /
DISABLED, the operator in `notes`) and kept in `wi_analytics_state`.

Bounds of a cycle: at most `max_wallets` computed, at most
`time_budget_seconds`, batches in a worker thread (the event loop keeps its
heartbeats), and no new cycle before `interval_seconds` after the last one.
The analytics read the wallet memory, write only the analytics tables and
never call a provider; the cost model reads the ledger, never writes it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.analytics import costmodel
from src.solana.wallets.analytics import runner as rn

ACTIVATION_KEY: Final = "activation"
COST_MODEL_EVERY: Final = timedelta(hours=1)
DEFAULTS: Final = {
    "max_wallets": 1500,
    "time_budget_seconds": 120,
    "interval_seconds": 900,
}
LIMITS: Final = {
    "max_wallets": (1, 20_000),
    "time_budget_seconds": (5, 900),
    "interval_seconds": (300, 86_400),
}


class ActivationRefused(ValueError):
    """An activation outside the documented limits, or without an operator."""


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def activation(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any] | None:
    async with sessions() as session:
        value = (
            await session.execute(
                select(t.analytics_state.c.value).where(t.analytics_state.c.key == ACTIVATION_KEY)
            )
        ).scalar()
    return dict(value) if isinstance(value, dict) else None


async def _audit(
    session: AsyncSession, *, now: datetime, state: str, operator: str, notes: dict[str, Any]
) -> str:
    run_id = uuid.uuid4()
    await session.execute(
        insert(t.analytics_runs).values(
            run_id=run_id,
            started_at=now,
            finished_at=now,
            state=state,
            trigger=f"OPERATOR:{operator}"[:30],
            marked_stale=0,
            computed=0,
            failed=0,
            remaining_stale=0,
            notes={"operator": operator, **notes},
            rules_version=rn.RULES,
        )
    )
    return str(run_id)


async def enable(
    sessions: async_sessionmaker[AsyncSession],
    *,
    operator: str,
    now: datetime,
    reason: str = "",
    max_wallets: int = DEFAULTS["max_wallets"],
    time_budget_seconds: int = DEFAULTS["time_budget_seconds"],
    interval_seconds: int = DEFAULTS["interval_seconds"],
) -> dict[str, Any]:
    if not operator.strip():
        raise ActivationRefused("OPERATOR_REQUIRED")
    terms: dict[str, int] = {
        "max_wallets": max_wallets,
        "time_budget_seconds": time_budget_seconds,
        "interval_seconds": interval_seconds,
    }
    for key, limit in terms.items():
        low, high = LIMITS[key]
        if not low <= limit <= high:
            raise ActivationRefused(f"LIMIT_{key.upper()}: {low}..{high}")
    value: dict[str, Any] = {
        "enabled": True,
        "operator": operator,
        "reason": reason[:300],
        "since": now.isoformat(),
        "terms": terms,
        "rules": rn.RULES,
        "scope": "local analytics, ranking, watchlists, validation; no provider call",
    }
    async with sessions.begin() as session:
        value["audit_run_id"] = await _audit(
            session, now=now, state="ENABLED", operator=operator, notes=value
        )
        await rn.set_state(session, ACTIVATION_KEY, value, now)
    return value


async def disable(
    sessions: async_sessionmaker[AsyncSession], *, operator: str, now: datetime, reason: str = ""
) -> dict[str, Any]:
    if not operator.strip():
        raise ActivationRefused("OPERATOR_REQUIRED")
    before = await activation(sessions)
    value: dict[str, Any] = {
        "enabled": False,
        "operator": operator,
        "reason": reason[:300],
        "since": now.isoformat(),
        "previous": before,
    }
    async with sessions.begin() as session:
        value["audit_run_id"] = await _audit(
            session, now=now, state="DISABLED", operator=operator, notes=value
        )
        await rn.set_state(session, ACTIVATION_KEY, value, now)
    return value


async def _last_run(sessions: async_sessionmaker[AsyncSession]) -> datetime | None:
    async with sessions() as session:
        value = (
            await session.execute(
                select(func.max(t.analytics_runs.c.started_at)).where(
                    t.analytics_runs.c.state.in_(("COMPLETED", "PARTIAL", "FAILED", "RUNNING"))
                )
            )
        ).scalar()
    return None if value is None else _utc(value)


async def cycle(
    sessions: async_sessionmaker[AsyncSession],
    budget_sessions: async_sessionmaker[AsyncSession] | None,
    *,
    now: datetime,
    trigger: str = "CONTROLLER",
) -> dict[str, Any]:
    """One cycle if the activation stands and the interval passed."""
    active = await activation(sessions)
    if not active or not active.get("enabled"):
        return {"state": "DISABLED", "reason": "NO_ACTIVATION" if not active else "DISABLED"}
    terms = {**DEFAULTS, **(active.get("terms") or {})}
    last = await _last_run(sessions)
    if last is not None and now - last < timedelta(seconds=int(terms["interval_seconds"])):
        return {
            "state": "WAITING",
            "next_at": (last + timedelta(seconds=int(terms["interval_seconds"]))).isoformat(),
        }
    report = await rn.run(
        sessions,
        now=now,
        trigger=trigger,
        max_wallets=int(terms["max_wallets"]),
        time_budget_seconds=float(terms["time_budget_seconds"]),
    )
    result: dict[str, Any] = {"state": "RAN", "run": report.as_dict()}
    async with sessions() as session:
        stamp = (
            await session.execute(
                select(t.analytics_state.c.updated_at).where(
                    t.analytics_state.c.key == "cost_model"
                )
            )
        ).scalar()
    if stamp is None or now - _utc(stamp) >= COST_MODEL_EVERY:
        document = await costmodel.refresh(sessions, budget_sessions, now=now)
        result["cost_model"] = (document.get("calibration") or {}).get("verdict")
    return result


async def analytics_cycle(controller: Any, *, budget_sessions: Any = None) -> None:
    """The controller's side task body: one cycle, its status, its journal line."""
    now = controller.clock()
    result = await cycle(controller.wallet_sessions, budget_sessions, now=now)
    controller.analytics_status = {"at": now.isoformat(), **result}
    if result["state"] == "RAN":
        run = result["run"]
        controller.journal(
            "ANALYTICS_RUN",
            run_id=run["run_id"],
            computed=run["computed"],
            failed=run["failed"],
            remaining_stale=run["remaining_stale"],
            seconds=run["seconds"],
            stop=run.get("stop"),
        )


__all__ = [
    "ACTIVATION_KEY",
    "ActivationRefused",
    "DEFAULTS",
    "LIMITS",
    "activation",
    "analytics_cycle",
    "cycle",
    "disable",
    "enable",
]
