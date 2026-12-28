"""The research in the permanent operation: an audited activation and one cycle.

The controller's analytics side task calls `research_cycle` after its own work.
Nothing happens until an operator's activation stands (`enable`: it also
freezes the current rules, so the forward sample begins there). A cycle is
bounded (markets, seconds), computes in a worker thread, reads the wallet
memory and writes only the research tables. It never touches a provider, the
budget ledger, the windows or the discovery; a fault ends the cycle, not the
controller.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.papertrading import root as pilot_root
from src.solana.wallets import sql as t
from src.solana.wallets.research import evidence, follower, rules, runner
from src.solana.wallets.research.history import utc

ACTIVATION_KEY: Final = "activation"
AUDIT_EVERY: Final = timedelta(hours=12)
DEFAULTS: Final = {"max_markets": 500, "time_budget_seconds": 60, "interval_seconds": 900}
LIMITS: Final = {
    "max_markets": (1, 20_000),
    "time_budget_seconds": (5, 600),
    "interval_seconds": (300, 86_400),
}


class ActivationRefused(ValueError):
    """Without an operator, or outside the documented limits."""


async def activation(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any] | None:
    async with sessions() as session:
        value = await runner.get_state(session, ACTIVATION_KEY)
    return dict(value) if isinstance(value, dict) else None


async def enable(
    sessions: async_sessionmaker[AsyncSession],
    *,
    operator: str,
    now: datetime,
    reason: str = "",
    max_markets: int = DEFAULTS["max_markets"],
    time_budget_seconds: int = DEFAULTS["time_budget_seconds"],
    interval_seconds: int = DEFAULTS["interval_seconds"],
) -> dict[str, Any]:
    if not operator.strip():
        raise ActivationRefused("OPERATOR_REQUIRED")
    terms = {
        "max_markets": max_markets,
        "time_budget_seconds": time_budget_seconds,
        "interval_seconds": interval_seconds,
    }
    for key, value in terms.items():
        low, high = LIMITS[key]
        if not low <= value <= high:
            raise ActivationRefused(f"LIMIT_{key.upper()}: {low}..{high}")
    protocol = await runner.freeze(sessions, operator=operator, now=now)
    document = {
        "enabled": True,
        "operator": operator[:80],
        "reason": reason[:300],
        "since": now.isoformat(),
        "terms": terms,
        "protocol": protocol,
        "scope": "local research and forward validation; no provider call, no order",
        "trade_release": "NOT_GRANTED",
    }
    async with sessions.begin() as session:
        await _log(session, document, now)
        await runner.set_state(session, ACTIVATION_KEY, document, now)
    return document


async def disable(
    sessions: async_sessionmaker[AsyncSession], *, operator: str, now: datetime, reason: str = ""
) -> dict[str, Any]:
    if not operator.strip():
        raise ActivationRefused("OPERATOR_REQUIRED")
    document = {
        "enabled": False,
        "operator": operator[:80],
        "reason": reason[:300],
        "since": now.isoformat(),
        "previous": await activation(sessions),
    }
    async with sessions.begin() as session:
        await _log(session, document, now)
        await runner.set_state(session, ACTIVATION_KEY, document, now)
    return document


async def _log(session: AsyncSession, document: dict[str, Any], now: datetime) -> None:
    """Every activation change stays readable (newest last, at most 50)."""
    log = await runner.get_state(session, "activation_log") or []
    entry = {k: document.get(k) for k in ("enabled", "operator", "reason", "since", "terms")}
    await runner.set_state(session, "activation_log", [*log, entry][-50:], now)


async def cycle(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    trigger: str = "CONTROLLER",
    pilots: Path | None = None,
) -> dict[str, Any]:
    active = await activation(sessions)
    if not active or not active.get("enabled"):
        return {"state": "DISABLED"}
    terms = {**DEFAULTS, **(active.get("terms") or {})}
    interval = timedelta(seconds=int(terms["interval_seconds"]))
    async with sessions() as session:
        last = (await session.execute(select(func.max(t.research_runs.c.started_at)))).scalar()
        known = await runner.protocol_row(session)
        audited = (
            await session.execute(
                select(t.research_state.c.updated_at).where(
                    t.research_state.c.key == "follower_audit"
                )
            )
        ).scalar()
    if last is not None and now - utc(last) < interval:
        return {"state": "WAITING", "next_at": (utc(last) + interval).isoformat()}
    if known is None:  # a runtime with new rules: a new protocol, never a silent change
        await runner.freeze(sessions, operator=f"auto:{active.get('operator')}", now=now)
    imported = await evidence.import_pilots(sessions, pilots or pilot_root(), now=now)
    report = await runner.run(
        sessions,
        now=now,
        trigger=trigger,
        max_mints=int(terms["max_markets"]),
        time_budget_seconds=float(terms["time_budget_seconds"]),
    )
    result: dict[str, Any] = {
        "state": "RAN",
        "run": report.as_dict(),
        "protocol": rules.PROTOCOL,
        "next_at": (now + interval).isoformat(),
        "imported": {k: imported[k] for k in ("pilots", "security", "watches")},
    }
    if audited is None or now - utc(audited) >= AUDIT_EVERY:
        document = await follower.audit(sessions, now=now)
        async with sessions.begin() as session:
            await runner.set_state(session, "follower_audit", document, now)
        result["follower_audit"] = True
    return result


async def research_cycle(controller: Any) -> None:
    """The controller's hook: one cycle, its status and its journal line."""
    now = controller.clock()
    try:
        result = await cycle(controller.wallet_sessions, now=now)
    except Exception as error:  # noqa: BLE001 - the research fails alone
        controller.research_status = {
            "at": now.isoformat(),
            "state": "RECOVERING",
            "reason": type(error).__name__,
        }
        controller.journal("RESEARCH_FAULT", error=type(error).__name__, text=str(error)[:200])
        return
    before = getattr(controller, "research_status", None) or {}
    if result["state"] == "WAITING" and before.get("run"):
        controller.research_status = {**before, "next_at": result["next_at"]}
        return
    controller.research_status = {"at": now.isoformat(), **result}
    if result["state"] == "RAN":
        run = result["run"]
        controller.journal(
            "RESEARCH_RUN",
            run_id=run["run_id"],
            markets=run["mints_done"],
            failed=run["mints_failed"],
            remaining=run["remaining"],
            signals_new=run["signals_new"],
            seconds=run["seconds"],
        )


__all__ = [
    "ACTIVATION_KEY",
    "ActivationRefused",
    "DEFAULTS",
    "activation",
    "cycle",
    "disable",
    "enable",
    "research_cycle",
]
