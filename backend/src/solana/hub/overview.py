"""The four areas in one answer each, the five strategy books, and what needs a look.

A figure stands where it was made: the hub adds nothing up across areas and never
sums the books of strategies that bet on the same tokens.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.hub import flow, forward
from src.solana.hub.parts import Sessions, given, iso, ready, share, tally, together
from src.solana.markets import runner as market_runner
from src.solana.markets import sql as m
from src.solana.markets import store as market_store
from src.solana.markets import views as market_views
from src.solana.signals import agents, evaluation, gates, rules
from src.solana.signals import sql as s
from src.solana.signals import views as signal_views
from src.solana.signals.contracts import State
from src.solana.signals.views import NotAvailable
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

OPEN_STATES: Final = (State.PAPER_SIGNAL, State.PAPER_OPEN)
MAX_REASONS: Final = 6
# The checks only some strategies have (`gates.own`); all others apply to each.
_ESTABLISHED: Final = ("age", "liquidity_usd", "hours", "steps", "groups")
OWN_CHECKS: Final[dict[str, tuple[str, ...]]] = {
    "A": ("history",), "B": (), "C": (), "D": (*_ESTABLISHED, "positive", "volume"),
    "E": _ESTABLISHED,
}  # fmt: skip
OWNED: Final = {x for own in OWN_CHECKS.values() for x in own}
EVALUATION_OLD: Final = timedelta(hours=2)


async def _signals(store: Sessions, now: datetime) -> dict[str, Any]:
    view = signal_views.Views(store)
    found = await view.overview(now)
    c, w = s.current.c, s.signal_wallets.c
    chosen = (c.rules_version == rules.VERSION, c.is_fixture.is_(False))
    async with store() as session:
        own = (
            await session.execute(
                select(
                    func.count(),
                    tally(c.qualified.is_(True)),
                    tally(and_(c.qualified.is_(True), c.sample == "FORWARD")),
                    tally(c.outcome == "PROVEN"), tally(c.outcome == "UNRESOLVED"),
                ).where(*chosen)
            )
        ).one()  # fmt: skip
        # Grouped first, then counted: the database can do that in parallel, which it
        # cannot for count(distinct ...).
        minted = select(c.mint).where(*chosen).group_by(c.mint).subquery()
        markets = await session.scalar(select(func.count()).select_from(minted))
        # The best score that was refused all the same: no score passes a check.
        refused = (
            await session.execute(
                select(s.current).where(*chosen, c.state.in_(("REJECTED", "EXPIRED")))
                .order_by(c.score.desc(), c.key).limit(1)
            )
        ).one_or_none()  # fmt: skip
        per_wallet = (
            select(w.address, func.min(c.mint).label("first"), func.max(c.mint).label("last"))
            .join(s.current, c.key == w.key)
            .where(*chosen)
            .group_by(w.address)
            .subquery()
        )
        wallets, across = (
            await session.execute(
                select(
                    func.count(),
                    tally(per_wallet.c.first != per_wallet.c.last),
                ).select_from(per_wallet)
            )
        ).one()
        grouped = (
            select(w["group"].label("name"))
            .join(s.current, c.key == w.key)
            .where(*chosen, w["group"].is_not(None))
            .group_by(w["group"])
            .subquery()
        )
        groups = await session.scalar(select(func.count()).select_from(grouped))
    states = found["states"]
    return {
        "from": found["period"]["from"], "until": found["period"]["until"],
        "rules_version": found["rules_version"],
        "signals": int(own[0]), "markets": int(markets or 0), "qualified": int(own[1]),
        "qualified_forward": int(own[2]), "simulated": int(own[3]), "unresolved": int(own[4]),
        "best_refused": None if refused is None else signal_views.item(refused),
        "wallets": int(wallets), "wallets_across": int(across), "groups": int(groups or 0),
        "conspicuous_group": found["conspicuous_group"], "fixtures": found["fixtures"],
        "columns": found["columns"], "states": states,
        "state_names": {str(k): v for k, v in signal_views.STATE_NAMES.items()},
        "paper": {
            "signal": states["PAPER_SIGNAL"], "open": states["PAPER_OPEN"],
            "closed": states["PAPER_CLOSED"], "unresolved": states["UNRESOLVED"],
        },
        "rejected": states["REJECTED"], "expired": states["EXPIRED"],
        "invalidated": states["INVALIDATED"],
        "service": found["service"], "last_run": found["last_run"], "source": found["source"],
        "stages": found["stages"], "trade_release": found["trade_release"],
    }  # fmt: skip


async def _markets(source: Sessions, now: datetime) -> dict[str, Any]:
    async with source() as session:
        missing = await market_views.ready(session)
        if missing is not None:
            raise NotAvailable(str(missing["reason"]))
        summary = dict(await market_store.get_state(session, market_runner.SUMMARY) or {})
        capture = await market_views.capture(session, now)
        service = await market_views._service(session, now)
        k = m.markets.c
        evaluated = await session.scalar(
            select(func.count()).select_from(m.markets).where(k.evaluated_at.is_not(None))
        )
    spans = await flow.watched(source, now - timedelta(hours=24), now)
    seen = flow.seconds(flow.clipped(spans, now - timedelta(hours=24), now))
    registered = summary.get("registered")
    return {
        "at": summary.get("at"), "registered": registered, "evaluated": evaluated,
        "stages": summary.get("stages") or {},
        "observed": None if registered is None
        else registered - int((summary.get("stages") or {}).get("INDEXED", 0)),
        "persistent": summary.get("class_PERSISTENT"),
        "persistent_open": summary.get("open_PERSISTENT"),
        "liquidity_known": summary.get("liquidity_known"),
        "liquidity_250k": summary.get("liquidity_250k"),
        "traded_24h": summary.get("traded_24h"),
        "observed_share_24h": share(seen, 86_400), "observed_seconds_24h": round(seen),
        "capture": capture, "service": service,
    }  # fmt: skip


async def _wallets(source: Sessions, now: datetime) -> dict[str, Any]:
    a, wl = t.wallet_activity.c, t.wallet_lifecycle.c
    async with source() as session:
        traders, across, fresh = (
            await session.execute(
                select(
                    func.count(), tally(a.mints >= 2),
                    tally(a.first_known_at >= now - timedelta(hours=24)),
                ).where(a.is_fixture.is_(False))
            )
        ).one()  # fmt: skip
        lifecycle = {
            str(k): int(n)
            for k, n in await session.execute(
                select(wl.lifecycle, func.count()).group_by(wl.lifecycle)
            )
        }
        rh = t.relation_hints.c
        relations = await session.scalar(
            select(func.count()).select_from(t.relation_hints).where(rh.current.is_(True))
        )
    return {
        "traders": int(traders), "across": int(across), "new_24h": int(fresh),
        "lifecycle": lifecycle, "sufficient": lifecycle.get("SUFFICIENT", 0),
        "relations": relations or 0,
    }  # fmt: skip


def progress(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """Each minimum on its own: one that is met never stands in for another."""
    figures = facts.get("figures") or {}
    unresolved = facts.get("unresolved_share")
    rows = [
        {
            "key": key, "name": name, "have": int(figures.get(key) or 0),
            "need": rules.MINIMUMS[key], "met": int(figures.get(key) or 0) >= rules.MINIMUMS[key],
        }
        for key, name in (
            ("positions", "Abgeschlossene Positionen"), ("tokens", "Unabhängige Token"),
            ("days", "Beobachtungstage"),
        )
    ]  # fmt: skip
    rows.append(
        {
            "key": "unresolved", "name": "Unaufgelöst, höchstens", "have": unresolved,
            "need": rules.MAX_UNRESOLVED,
            "met": unresolved is not None and unresolved <= rules.MAX_UNRESOLVED,
        }
    )  # fmt: skip
    return rows


async def _ahead(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """What counts for the minimums: qualified signals after the freeze, nothing else."""
    c = s.current.c
    rows: dict[str, list[Any]] = {k: [] for k in rules.STRATEGIES}
    seen: set[tuple[str, str, str]] = set()
    for r in await session.execute(
        select(c.strategy, c.mint, c.episode, c.signal_at, c.outcome).where(
            c.rules_version == rules.VERSION, c.is_fixture.is_(False), c.qualified.is_(True),
            c.sample == "FORWARD",
        ).order_by(c.signal_at, c.key)
    ):  # fmt: skip
        # As in the verdict: the first signal of an opportunity, whatever became of it.
        if (r.strategy, r.mint, r.episode) in seen:
            continue
        seen.add((r.strategy, r.mint, r.episode))
        if r.outcome in ("PROVEN", "UNRESOLVED"):
            rows[r.strategy].append(r)
    out = {}
    for key, own in rows.items():
        closed = [r for r in own if r.outcome == "PROVEN"]
        out[key] = {
            "figures": {
                "positions": len(closed), "tokens": len({r.mint for r in closed}),
                "days": len({utc(r.signal_at).date() for r in closed}),
            },
            "unresolved_share": share(len(own) - len(closed), len(own)),
        }  # fmt: skip
    return out


async def _strategies(store: Sessions, now: datetime) -> dict[str, Any]:
    c = s.current.c
    async with store() as session:
        stored = await evaluation.get(session, "period:all")
        stages = await evaluation.get(session, "stages")
        counted = await _ahead(session)
        chosen = (c.rules_version == rules.VERSION, c.is_fixture.is_(False))
        counts: dict[str, dict[str, int]] = {
            k: dict.fromkeys(
                ("total", "live", "reconstructed", "forward", "qualified", "qualified_forward",
                 "open", "rejected", "expired"), 0,
            )
            for k in rules.STRATEGIES
        }  # fmt: skip
        rows = await session.execute(
            select(c.strategy, c.mode, c.sample, c.state, c.qualified, func.count().label("n"))
            .where(*chosen)
            .group_by(c.strategy, c.mode, c.sample, c.state, c.qualified)
        )
        for r in rows:
            own = counts[r.strategy]
            own["total"] += r.n
            own["live" if r.mode == "LIVE" else "reconstructed"] += r.n
            own["forward"] += r.n if r.sample == "FORWARD" else 0
            own["qualified"] += r.n if r.qualified else 0
            # A refused live signal is no forward position.
            own["qualified_forward"] += r.n if r.qualified and r.sample == "FORWARD" else 0
            own["open"] += r.n if r.state in OPEN_STATES else 0
            own["rejected"] += r.n if r.state == "REJECTED" else 0
            own["expired"] += r.n if r.state == "EXPIRED" else 0
        reasons: dict[str, list[dict[str, Any]]] = {k: [] for k in rules.STRATEGIES}
        for r in await session.execute(
            select(c.strategy, c.reason, func.count().label("n"))
            .where(*chosen, c.state.in_(("REJECTED", "EXPIRED")))
            .group_by(c.strategy, c.reason)
            .order_by(func.count().desc(), c.reason)
        ):
            if len(reasons[r.strategy]) < MAX_REASONS:
                key = str(r.reason).split(";")[-1].split(":")[0]
                reasons[r.strategy].append(
                    {
                        "key": key if key in gates.NAMES else None, "signals": r.n,
                        "text": signal_views.reason_text(r.reason),
                    }
                )  # fmt: skip
    value = {} if stored is None else stored.value.get("strategies") or {}
    levels = {} if stages is None else stages.value

    def book(facts: dict[str, Any]) -> dict[str, Any]:
        figures = facts.get("figures") or {}
        interval = figures.get("interval") or {}
        return {
            "candidates": facts.get("signals"), "entered": facts.get("entered"),
            "closed": figures.get("positions"), "pending": facts.get("pending"),
            "unresolved": facts.get("unresolved"),
            "unresolved_share": facts.get("unresolved_share"),
            "net": figures.get("net"), "mean": figures.get("mean"),
            "median": figures.get("median"), "hit_rate": figures.get("hit_rate"),
            "tokens": figures.get("tokens"), "days": figures.get("days"),
            "low": interval.get("low"), "high": interval.get("high"),
            "without_top1": figures.get("without_top1"),
            "best_token_share": figures.get("best_token_share"),
            # Every open exit taken as a total loss; the largest group's part of the wins.
            "conservative": facts.get("conservative"),
            "top_group_share": facts.get("top_group_share"),
        }  # fmt: skip

    out = []
    for key, about in rules.STRATEGIES.items():
        found, stage = value.get(key) or {}, levels.get(key) or {}
        out.append(
            {
                "key": key, "name": about["name"], "rule": about["rule"],
                "counts": counts[key], "reasons": reasons[key],
                "checks": [x for x in gates.NAMES if x in OWN_CHECKS[key] or x not in OWNED],
                # Every criterion and the lower bound: only the stored verdict says so.
                "confirmed": stage.get("stage") == "VALIDATED",
                "stage": stage.get("stage"),
                "stage_name": rules.STAGES.get(stage.get("stage") or ""),
                "frozen_at": stage.get("frozen_at"), "source": stage.get("source"),
                "verdicts": stage.get("verdicts") or {},
                "forward_positions": counted[key]["figures"]["positions"],
                "books": {k: book(found.get(k) or {}) for k in evaluation.SAMPLES},
                # Exploration may look finished long before the forward test has begun.
                "progress": {
                    "forward": progress(counted[key]),
                    "explored": progress(found.get("secure") or {}),
                },
            }
        )  # fmt: skip
    old = stored is None or now - utc(stored.as_of) > EVALUATION_OLD
    return {
        "items": out, "as_of": None if stored is None else iso(stored.as_of), "old": old,
        "samples": evaluation.SAMPLES, "minimums": rules.MINIMUMS,
        "max_unresolved": rules.MAX_UNRESOLVED,
        "case": {
            "delay": rules.PRIMARY["delay"], "size": rules.PRIMARY["size"],
            "exit": rules.EXITS[rules.PRIMARY["exit"]]["name"], "cost": rules.PRIMARY["cost"],
        },
    }  # fmt: skip


def alert(code: str, level: str, text: str, view: str, **more: Any) -> dict[str, Any]:
    return {"code": code, "level": level, "text": text, "view": view, **more}


def alerts(parts: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """What a reader should know before trusting a figure, the worst first."""
    out: list[dict[str, Any]] = []
    names = {
        "signals": ("Signal Intelligence", "signals"),
        "markets": ("Market Intelligence", "markets"),
        "wallets": ("Wallet Intelligence", "wallets"), "strategies": ("Strategien", "strategies"),
        "forward": ("Vorwärtsprüfung", "operations"),
    }  # fmt: skip
    for key, (name, view) in names.items():
        found = parts[key]
        if not found["available"]:
            out.append(
                alert("SOURCE_AWAY", "error", f"{name} ist gerade nicht lesbar", view,
                      reason=found["reason"])
            )  # fmt: skip
    signals, markets = parts["signals"], parts["markets"]
    if signals["available"]:
        service = signals["service"]
        if service["state"] not in ("RUNNING", "RECOVERING"):
            out.append(
                alert(
                    "SIGNALS_NOT_RUNNING", "warn", f"Signaldienst: {service['name']}", "operations"
                )
            )  # fmt: skip
        if signals["source"].get("stale"):
            out.append(
                alert("TRADES_OLD", "info", "Seit längerem kein neuer Trade aufgezeichnet",
                      "operations")
            )  # fmt: skip
        if not signals["qualified"]:
            out.append(
                alert("NONE_QUALIFIED", "info",
                      "Kein Signal hat bisher alle Pflichtprüfungen bestanden", "signals")
            )  # fmt: skip
    if markets["available"] and "capture" in markets:
        capture, service = markets["capture"], markets["service"]
        if capture["state"] == "BUDGET_PAUSE":
            out.append(
                alert("BUDGET_PAUSE", "info",
                      "Trade-Beobachtung pausiert planmäßig bis zum nächsten Stundenanteil",
                      "operations")
            )  # fmt: skip
        elif capture["state"] not in ("ACTIVE", "NO_MARKET"):
            out.append(alert("CAPTURE", "warn", str(capture["text"]), "operations"))
        if service["stale"]:
            out.append(alert("MARKETS_OLD", "warn", "Marktbewertung ist veraltet", "operations"))
        if service["last_run_state"] in ("FAILED", "RUN_FAILED") or service["last_error"]:
            out.append(
                alert("MARKET_RUN_FAILED", "error", "Letzte Marktbewertung ist fehlgeschlagen",
                      "operations")
            )  # fmt: skip
        if not markets["liquidity_known"]:
            out.append(
                alert(
                    "NO_USD", "info", "Kein SOL/USD-Kurs: USD-Werte bleiben unbekannt", "operations"
                )
            )
    if parts["strategies"]["available"] and parts["strategies"]["old"]:
        out.append(alert("EVALUATION_OLD", "warn", "Strategieauswertung ist älter als 2 Stunden",
                         "strategies"))  # fmt: skip
    order = {"error": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda x: order[x["level"]])


async def overview(
    source: Sessions | None, store: Sessions | None, *, now: datetime
) -> dict[str, Any]:
    async def signals() -> dict[str, Any]:
        return await _signals(await ready(store), now)

    async def markets() -> dict[str, Any]:
        return await _markets(given(source), now)

    async def wallets() -> dict[str, Any]:
        return await _wallets(given(source), now)

    async def strategies() -> dict[str, Any]:
        return await _strategies(await ready(store), now)

    # The looks guard their own two sources: a second limit around them would take both.
    parts, looks = await asyncio.gather(
        together(signals=signals(), markets=markets(), wallets=wallets(), strategies=strategies()),
        forward.forward(source, store, now=now),
    )
    parts["forward"] = {"available": True, **looks}
    return {
        "now": iso(now), "mode": "PASSIVE", "trade_release": "NOT_GRANTED",
        "register": agents.TASKS, "alerts": alerts(parts), **parts,
    }  # fmt: skip
