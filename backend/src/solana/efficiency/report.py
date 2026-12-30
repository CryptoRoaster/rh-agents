"""The whole measurement: baseline, replay, simulation, causal comparison. Reads only."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from src.solana.efficiency import (
    baseline,
    load,
    observation,
    priority,
    protocols,
    reference,
    replay,
    scenarios,
    study,
    watchrules,
)
from src.solana.efficiency.load import Sessions
from src.solana.hub.parts import iso
from src.solana.markets import measure, simulate
from src.solana.signals.rules import SECURITY_MAX_AGE, SUPPORTED_KINDS
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets.exits import runner as exits
from src.solana.wallets.research.history import utc

TUNE_SHARE: Final = 0.5
ANCHOR: Final = datetime(2026, 1, 1, tzinfo=UTC)  # where the simulated polls are counted from


def _replay(job: tuple[replay.Recording, replay.Model]) -> replay.Result:
    return replay.replay(job[0], job[1], tick=ANCHOR)


def replay_all(rec: replay.Recording, model: replay.Model, workers: int) -> replay.Result:
    jobs = [(part, model) for part in replay.parts(rec, workers)]
    if len(jobs) < 2:
        return replay.merge([_replay(j) for j in jobs])
    with ProcessPoolExecutor(len(jobs)) as pool:
        return replay.merge(list(pool.map(_replay, jobs)))


def _simulate(job: tuple[str, Any, Any, scenarios.Prices, int]) -> tuple[str, dict[str, Any]]:
    name, traces, setup, prices, days = job
    return name, scenarios.run(traces, setup, prices, days=days)


def _rate(job: tuple[Any, Any, scenarios.Prices, int, float]) -> dict[str, Any]:
    policy, traces, prices, days, breaks = job
    return scenarios.rated(policy, traces, prices, days=days, disconnects=breaks)


def simulation(
    traces: Sequence[tuple[datetime, scenarios.Trace]], prices: scenarios.Prices, *, days: int,
    workers: int, seen: load.Observed | None = None, until: datetime | None = None,
) -> dict[str, Any]:  # fmt: skip
    """Parameters from the earlier half of the recording, results from the later one."""
    ordered = sorted(traces, key=lambda x: x[0])
    first, last = ordered[0][0], ordered[-1][0]
    border = first + (last - first) * TUNE_SHARE
    earlier = scenarios.grouped([x for at, x in ordered if at < border])
    later = scenarios.grouped([x for at, x in ordered if at >= border])
    breaks = 0.0 if seen is None else disconnects(seen)
    pool = ProcessPoolExecutor(workers) if workers > 1 else None
    apply: Callable[..., Any] = map if pool is None else pool.map
    grid = list(apply(_rate, [(p, earlier, prices, days, breaks) for p in scenarios.GRID]))
    best = scenarios.chosen(grid)
    named = scenarios.scenarios(best, breaks)
    jobs: list[Any] = [(key, later, setup, prices, days) for key, (_, setup) in named.items()]
    jobs += [
        (f"S0:{share}", later, named["S0"][1], prices.times(share), days) for share in (0.7, 1.3)
    ]
    jobs += [(f"S15:{share}", later, named["S15"][1], prices.times(share), days)
             for share in (0.7, 1.3)]  # fmt: skip
    jobs += [
        (f"S15:{p.key}", later, replace(named["S15"][1], policy=p), prices, days)
        for p in scenarios.rivals(grid)
    ]
    jobs.append(("S15:tuning", earlier, named["S15"][1], prices, days))
    jobs.append(("S0:tuning", earlier, named["S0"][1], prices, days))
    results: dict[str, dict[str, Any]] = dict(apply(_simulate, jobs))
    if pool is not None:
        pool.shutdown()
    validation: dict[str, Any] | None = None
    if seen is not None and until is not None:
        validation = {
            "evaluation": check(results["S0"], seen, border, until),
            "tuning": check(results["S0:tuning"], seen, first, border),
        }
    optimism = max([1.0, *(v["time_share"]["ratio"] or 1.0 for v in (validation or {}).values())])
    main = {k: v for k, v in results.items() if ":" not in k}
    return {
        "state": "SIMULATED",
        "tuning": {"from": iso(first), "until": iso(border), "watches": _sizes(earlier)},
        "evaluation": {"from": iso(border), "until": iso(last), "watches": _sizes(later)},
        "chosen": watchrules.describe(best),
        "grid": grid,
        "names": {k: n for k, (n, _) in named.items()},
        "results": main,
        "sensitivity": {k: v for k, v in results.items() if ":" in k},
        "targets": scenarios.targets(main, optimism),
        "disconnects_per_hour": round(breaks, 3),
        "validation": validation,
        "optimism": round(optimism, 3),
        "limits": [
            "Der simulierte Bestand liegt über der gemessenen Zeitabdeckung. Nur die Zielstufen "
            "sind um diesen Faktor gekürzt, die Zeilen der Tabelle nicht.",
            "Gezogen werden aufgezeichnete Beobachtungen, auch mehrfach: ob der Markt so viele "
            "gleichwertige weitere hergibt, ist nicht belegt.",
            "Nachrichten verteilen sich gleichmäßig über eine Beobachtung; Schübe darin sind "
            "nicht aufgezeichnet.",
            "Zeit über das Aufgezeichnete hinaus zählt ohne Trades.",
            "Zeitabdeckung heißt: eine Verbindung mit mindestens einem Markt. Ein ruhiger Markt "
            "zählt mit, in den Marktstunden mit Trades dagegen nicht.",
        ],
    }


def disconnects(seen: load.Observed) -> float:
    """Breaks per connected hour, as recorded."""
    hours = sum((c["end"] - c["start"]).total_seconds() for c in seen.connections) / 3_600
    broken = sum(1 for c in seen.connections if str(c["outcome"]).startswith("DISCONNECTED"))
    return broken / hours if hours else 0.0


def check(
    simulated: dict[str, Any], seen: load.Observed, start: datetime, end: datetime
) -> dict[str, Any]:
    """S0 against what the same time really was, each per day."""
    days = (end - start).total_seconds() / 86_400
    own = [c for c in seen.connections if start <= c["start"] < end]
    watched = [w for w in seen.watches if start <= w.watched.start < end]
    covered = observation.coverage(seen.spans, start, end, slots=dc.WATCH_SLOTS)
    ends = [str(c["outcome"]) for c in own]
    outcomes = simulated["outcomes"]

    def pair(real: float, model: float) -> dict[str, float | None]:
        ratio = round(model / real, 3) if real else None
        return {"measured": round(real, 3), "simulated": round(model, 3), "ratio": ratio}

    return {
        "time_share": pair(covered["share"] or 0.0, simulated["time_share"]["mean"]),
        "connected_share": pair(
            sum((c["end"] - c["start"]).total_seconds() for c in own) / 86_400 / days,
            simulated["connected_share"]["mean"],
        ),
        "market_hours": pair(
            (covered["market_hours"] or 0.0) / days, simulated["market_hours"]["mean"]
        ),
        "connections": pair(len(own) / days, simulated["connections"]["mean"]),
        "idle_share": pair(
            ends.count("IDLE") / max(1, len(ends)),
            outcomes.get("IDLE", 0) / max(1, sum(outcomes.values())),
        ),
        "usable_trades": pair(
            sum(1 for w in watched for t in w.trades if t[2] in SUPPORTED_KINDS) / days,
            simulated["usable_trades"]["mean"],
        ),
        "watches": pair(len(watched) / days, simulated["watches"]["mean"]),
    }


def _sizes(groups: dict[str, list[scenarios.Trace]]) -> dict[str, int]:
    return {k: len(v) for k, v in groups.items()}


def security(
    signals: Sequence[study.Signal], fast: dict[str, replay.Found], days: float
) -> dict[str, Any]:
    """How many undecided signals a reading at once would have reached in the day's
    credits. What it would have said is unknown and counted for nothing."""
    each = 2  # credits, the operation's own upper bound for one market
    budget = 100 / each
    wanted: dict[str, list[tuple[datetime, priority.Want]]] = {}
    for s in signals:
        if s.refused or not s.open & priority.SECURITY_CHECKS or s.key not in fast:
            continue
        at = fast[s.key].detected_at
        want = priority.Want(s.mint, s.open, False, s.valid_until, s.received_at)
        wanted.setdefault(at.date().isoformat(), []).append((at, want))
    reached = only = asked = 0
    for own in wanted.values():
        used, seen = 0, dict[str, datetime]()
        for at, want in sorted(own, key=lambda x: x[0]):
            asked += 1
            recent = seen.get(want.mint)
            if recent is None or (at - recent).total_seconds() > SECURITY_MAX_AGE:
                if used + 1 > budget or not priority.choose([want], {}, at, room=1):
                    continue
                used, seen[want.mint] = used + 1, at
            reached += 1
            only += want.open_checks <= priority.SECURITY_CHECKS
    return {
        "state": "SIMULATED", "day_credits": 100, "undecided_signals_without_reading": asked,
        "reached_in_time": reached, "then_fully_checkable": only,
        "days": round(days, 2), "result_of_the_reading": "UNKNOWN",
    }  # fmt: skip


async def dollar(source: Sessions, now: datetime) -> dict[str, Any]:
    tr = t.trades.c
    async with source() as session:
        dollars = (
            await session.execute(
                select(tr.mint).where(tr.quote_mint.in_(reference.DOLLARS)).distinct()
            )
        ).scalars()
        mints = list(dollars)
        rows = (
            await session.execute(
                select(
                    tr.mint, tr.event_time, tr.quote_mint, tr.quote_amount, tr.token_amount
                ).where(tr.mint.in_(mints), tr.token_amount > 0)
            )
        ).all()
    sol = (None, "So11111111111111111111111111111111111111112")
    return reference.derive(
        [
            reference.Quote(
                r.mint, utc(r.event_time), r.quote_mint in reference.DOLLARS,
                r.quote_amount / r.token_amount,
            )
            for r in rows if r.quote_mint in (*sol, *reference.DOLLARS)
        ],
        now,
    )  # fmt: skip


def established(measured: simulate.Measured, days: int) -> dict[str, Any]:
    """S8 with the existing simulation: half the credits for account subscriptions of
    known pools. It shows what they cost; traders are not seen there."""
    try:
        runs = [simulate.simulate_day("D", measured, seed=n) for n in range(days)]
    except ValueError as error:
        return {"state": "NOT_COMPUTABLE", "reason": str(error)}
    hours = [r.market_seconds / 3_600 for r in runs]
    return {
        "state": "SIMULATED", "credits": round(sum(r.credits for r in runs) / days),
        "market_hours": round(sum(hours) / days, 1), "pools": measured.pool_markets,
        "new_wallets_known": False,
    }  # fmt: skip


async def everything(
    source: Sessions, store: Sessions, budget: Sessions | None, *, now: datetime,
    hours: int = 168, days: int = 40, workers: int = 4, say: Callable[[str], None] = print,
) -> dict[str, Any]:  # fmt: skip
    began = time.monotonic()

    def step(name: str) -> None:
        say(f"{time.monotonic() - began:6.1f} s  {name}")

    start = now - timedelta(hours=hours)
    seen = await load.observed(source, budget, start, now)
    signals = await load.operated(store, source, start, now)
    begun = await load.began(store)
    step(f"read {len(seen.watches)} watches, {len(signals)} signals")
    out: dict[str, Any] = {
        "at": iso(now), "recorded_from": iso(seen.since),
        "protocols": {"unchanged": protocols.unchanged(), "proposed": protocols.proposals()},
        "baseline": baseline.table(seen, signals, now, begun),
        "dollar_reference": await dollar(source, now),
    }  # fmt: skip
    rec = await replay.record(source, start, now)
    step(f"read {len(rec.mints)} markets")
    model = replay.Model()
    found = replay_all(rec, model, workers)
    step(f"replayed {found.steps} arrivals")
    fast = load.replayed(found.found)
    out["detection"] = {
        **replay.summary(found),
        "model": model.__dict__,
        "latency": baseline.latencies(fast, start, now, start),
    }
    by_key = {s.key: s for s in signals}
    live = {s.key for s in signals if s.key in found.found}
    proofs: dict[str, Any] = {}

    def evidence(mint: str) -> Any:
        if mint not in proofs:
            known = mint in rec.batch.base.trades
            proofs[mint] = exits.evidence_of(mint, rec.batch) if known else None
        return proofs[mint]

    out["timing"] = {
        "market_readings": study.early_market_readings(signals),
        **study.compare(
            {"OPERATED": [by_key[k] for k in sorted(live)], "FAST": fast}, {}, evidence, now
        ),
    }
    out["causes"] = {
        "live": study.causes(s for s in signals if s.key in live),
        "fast": study.causes(fast),
    }
    span = (now - max(start, seen.since or start)).total_seconds() / 86_400
    out["security"] = security(fast, found.found, span)
    step("compared")
    prices = load.byte_prices(seen, dc.SESSION_BYTES)
    if prices is None:
        out["simulation"] = {"state": "NOT_COMPUTABLE", "reason": "BYTE_PRICES_NOT_MEASURED"}
        return out
    traces = load.traces(seen, fast, found.found, by_key, begun)
    out["simulation"] = {
        "bytes": {"plain": round(prices.plain), "trade": round(prices.trade)},
        "signal_service_since": iso(begun),
        **simulation(traces, prices, days=days, workers=workers, seen=seen, until=now),
    }
    full = [(c["start"], c["end"]) for c in seen.connections if c["outcome"] == "SESSION_BYTES"]
    async with source() as session:
        out["established"] = established(await measure.measured(session, full), days)
    out["states"] = observation.STATES
    step("simulated")
    return out


__all__ = ["everything", "replay_all", "security", "simulation"]
