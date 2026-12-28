"""The exit comparison in the controller's side task: after the research, alone.

It runs only once an operator froze the protocol (`runner.freeze`) and while the
research is enabled. A runtime with changed exit rules freezes them as a new
protocol with its own forward sample; the old one keeps its rows and results.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.exits import rules, runner
from src.solana.wallets.research import operate as research
from src.solana.wallets.research import runner as research_runner

TIME_BUDGET: Final = 60.0


async def cycle(sessions: async_sessionmaker[AsyncSession], *, now: datetime) -> dict[str, Any]:
    active = await research.activation(sessions)
    if not active or not active.get("enabled"):
        return {"state": "DISABLED"}
    rp = t.research_protocols
    async with sessions() as session:
        if not await runner.available(session):
            return {"state": "DISABLED"}
        known = await research_runner.protocol_row(session, rules.PROTOCOL)
        earlier = await session.scalar(
            select(rp.c.operator)
            .where(rp.c.protocol.like(f"{rules.FAMILY}:%"))
            .order_by(rp.c.frozen_at.desc())
            .limit(1)
        )
        last = await research_runner.get_state(session, runner.LAST_RUN) or {}
    if known is None:
        if earlier is None:
            return {"state": "DISABLED"}
        await runner.freeze(sessions, operator=f"auto:{earlier.removeprefix('auto:')}", now=now)
    terms = {**research.DEFAULTS, **(active.get("terms") or {})}
    interval = timedelta(seconds=int(terms["interval_seconds"]))
    started = last.get("started_at")
    if (
        known is not None
        and started is not None
        and last.get("protocol") == rules.PROTOCOL
        and now - datetime.fromisoformat(started) < interval
    ):
        return {"state": "WAITING"}
    report = await runner.run(sessions, now=now, time_budget_seconds=TIME_BUDGET)
    return {"state": "RAN", "run": report.as_dict()}


async def exit_cycle(controller: Any) -> None:
    """The controller's hook; a fault is journaled and stays here."""
    now = controller.clock()
    try:
        result = await cycle(controller.wallet_sessions, now=now)
    except Exception as error:  # noqa: BLE001 - the exits fail alone
        controller.journal("EXIT_FAULT", error=type(error).__name__, text=str(error)[:200])
        return
    if result["state"] == "RAN" and result["run"]["mints_done"]:
        run = result["run"]
        controller.journal(
            "EXIT_RUN",
            markets=run["mints_done"],
            failed=run["mints_failed"],
            remaining=run["remaining"],
            signals_new=run["signals_new"],
            seconds=run["seconds"],
        )


__all__ = ["cycle", "exit_cycle"]
