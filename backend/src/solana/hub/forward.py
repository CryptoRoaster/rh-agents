"""Every planned look of the forward validations: when it can be taken and what came.

The dates of D and E are the signal rules' own (`evaluation.schedule`), those of the
research and of the exit comparison the research's. The end of a span is not the
moment of its look: the last exits must have had their time first.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, or_, select

from src.solana.hub.parts import Sessions, given, iso, part, ready
from src.solana.signals import evaluation
from src.solana.signals import rules as signal_rules
from src.solana.signals import sql as s
from src.solana.wallets import sql as t
from src.solana.wallets.exits import rules as exit_rules
from src.solana.wallets.exits import views as exit_views
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.history import utc

NEEDS: Final = {
    "OBSERVING": "Der Beobachtungszeitraum läuft noch",
    "WAITING_FOR_EXITS": "Die letzten hypothetischen Ausstiege des Zeitraums stehen noch aus",
    "WAITING_FOR_MARKETS": "Einzelne Märkte sind noch nicht berechnet (höchstens ein Tag Geduld)",
    "DUE": "Fällig: wird beim nächsten Durchlauf ausgewertet",
    "TAKEN": "Ausgewertet und gespeichert",
}


def _look(
    *, group: str, strategies: list[str], hours: int, frozen: datetime, until: datetime,
    earliest: datetime, state: str, judged: datetime | None, verdicts: dict[str, Any],
    missing: int = 0,
) -> dict[str, Any]:  # fmt: skip
    return {
        "group": group, "strategies": strategies, "hours": hours, "frozen_at": iso(frozen),
        "window_until": iso(until), "earliest_at": iso(earliest), "state": state,
        "waiting_for": NEEDS[state], "missing_markets": missing, "evaluated_at": iso(judged),
        "verdicts": verdicts,
    }  # fmt: skip


async def _own(store: Sessions, now: datetime) -> dict[str, Any]:
    async with store() as session:
        frozen = await evaluation.frozen(session)
        judged = await evaluation.judged(session)
        mi = s.mints.c
        missing = await session.scalar(
            select(func.count())
            .select_from(s.mints)
            .where(or_(mi.error.is_not(None), mi.undecided.is_(True)))
        )
    return {
        "looks": [
            _look(
                group=x["hypothesis"], strategies=[x["strategy"]], hours=int(x["look"]),
                frozen=x["frozen_at"], until=x["until"], earliest=x["earliest"], state=x["state"],
                judged=x["judged_at"],
                verdicts={} if x["verdict"] is None else {x["strategy"]: x["verdict"]},
                missing=x["missing_markets"],
            )
            for x in evaluation.schedule(frozen, judged, now, missing=missing or 0)
        ]
    }  # fmt: skip


async def _research(source: Sessions, now: datetime) -> dict[str, Any]:
    rp, rv = t.research_protocols.c, t.research_validation.c
    settle = timedelta(seconds=research.SETTLE_SECONDS)
    looks = []
    async with source() as session:
        cutoffs = {
            r.protocol: utc(r.cutoff_at)
            for r in await session.execute(select(rp.protocol, rp.cutoff_at))
        }
        for protocol, horizons in (
            (research.PROTOCOL, research.HORIZONS_HOURS),
            (exit_rules.PROTOCOL, exit_rules.HORIZONS_HOURS),
        ):
            cutoff = cutoffs.get(protocol)
            if cutoff is None:
                continue
            done = {
                r.horizon_hours: r
                for r in await session.execute(
                    select(rv.horizon_hours, rv.evaluated_at, rv.results).where(
                        rv.protocol == protocol
                    )
                )
            }
            exits = protocol == exit_rules.PROTOCOL
            for hours in horizons:
                until, row = cutoff + timedelta(hours=hours), done.get(hours)
                state = (
                    "TAKEN" if row is not None else "OBSERVING" if now < until
                    else "WAITING_FOR_EXITS" if now < until + settle else "DUE"
                )  # fmt: skip
                looks.append(
                    _look(
                        group=protocol, strategies=["Ausstiege"] if exits else ["A", "B", "C"],
                        hours=hours, frozen=cutoff, until=until, earliest=until + settle,
                        state=state, judged=None if row is None else row.evaluated_at,
                        verdicts={} if row is None else _verdicts(row.results, exits),
                    )
                )  # fmt: skip
    return {"looks": looks}


def _verdicts(results: Any, exits: bool) -> dict[str, Any]:
    """What a stored horizon says per strategy, or per exit rule, in its own words."""
    proven = ((results or {}).get("bases") or {}).get("proven") or {}
    if exits:
        return {exit_views.NAMES.get(v, v): x["verdict"] for v, x in proven.items()}
    variants = {k: signal_rules.STRATEGIES[k]["variant"] for k in ("A", "B", "C")}
    return {k: proven[v]["verdict"] for k, v in variants.items() if v in proven}


async def forward(
    source: Sessions | None, store: Sessions | None, *, now: datetime
) -> dict[str, Any]:
    async def own() -> dict[str, Any]:
        return await _own(await ready(store), now)

    async def shared() -> dict[str, Any]:
        return await _research(given(source), now)

    parts = {"signals": await part(own()), "research": await part(shared())}
    looks = [x for p in parts.values() for x in p.get("looks", [])]
    looks.sort(key=lambda x: (str(x["earliest_at"]), x["group"]))
    open_ = [x for x in looks if x["state"] != "TAKEN"]
    return {
        "looks": looks,
        "next": open_[0] if open_ else None,
        "missing": {k: p["reason"] for k, p in parts.items() if not p["available"]},
        "settling": {
            "signals_seconds": signal_rules.FINAL_AFTER + int(evaluation.SETTLED.total_seconds()),
            "research_seconds": research.SETTLE_SECONDS,
            "patience_seconds": int(evaluation.PATIENCE.total_seconds()),
        },
    }
