"""The whole measurement: baseline, replay, simulation, causal comparison. Reads only."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from src.solana.efficiency import (
    baseline,
    cohorts,
    feasible,
    holdout,
    knowledge,
    load,
    lookahead,
    observation,
    obstacles,
    priority,
    protocols,
    reference,
    register,
    replay,
    safety,
    scenarios,
    sensitivity,
    stages,
    stress,
    study,
    watchrules,
    windows,
)
from src.solana.efficiency.load import Sessions
from src.solana.hub.parts import iso
from src.solana.markets import measure, simulate
from src.solana.signals.rules import SECURITY_MAX_AGE, SUPPORTED_KINDS
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets import watchproof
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


def slower(
    rec: replay.Recording, base: replay.Result, workers: int
) -> dict[str, dict[str, Any]]:  # fmt: skip
    """The whole detection again under slower steps: which cases it still finds, and in time.
    Judged anew each time, never the quick results moved by some seconds."""

    def told(model: replay.Model, found: replay.Result) -> dict[str, Any]:
        own = {s.key: s for s in load.replayed(found.found)}
        late = [(s.persisted_at - s.signal_at).total_seconds() for s in own.values()
                if s.persisted_at is not None]  # fmt: skip
        good = {k for k, s in own.items() if study.in_time(s)}
        first = {k for k, s in quick.items() if study.in_time(s)}
        return {
            "state": "SIMULATED", "model": dict(model.__dict__), "found": len(own),
            "in_time": len(good), "event_to_stored": baseline.quantiles(late),
            "still_in_time": len(first & good), "lost": len(first - good),
            "by_strategy": {
                k: sum(1 for x in good if own[x].strategy == k)
                for k in sorted({s.strategy for s in own.values()})
            },
        }  # fmt: skip

    quick = {s.key: s for s in load.replayed(base.found)}
    out = {"ASSUMED": told(replay.Model(), base)}
    for name, model in replay.SLOWER.items():
        out[name] = told(model, replay_all(rec, model, workers))
    return out


def _simulate(job: tuple[str, Any, Any, scenarios.Prices, int]) -> tuple[str, dict[str, Any]]:
    name, traces, setup, prices, days = job
    return name, scenarios.run(traces, setup, prices, days=days)


def _rate(job: tuple[scenarios.Choice, Any, scenarios.Prices, int, float]) -> dict[str, Any]:
    best, traces, prices, days, breaks = job
    return scenarios.rated(best, traces, prices, days=days, disconnects=breaks)


def choose(
    traces: Any, prices: scenarios.Prices, days: int, breaks: float, apply: Callable[..., Any]
) -> tuple[scenarios.Choice, dict[str, Any]]:
    """One thing after the other, each on the earlier part alone: which markets stay, the
    size with the release, then how long a market is held. Every step keeps the row with
    the most full windows of trading markets among those that watch nearly the most."""

    def rate(options: Sequence[scenarios.Choice]) -> list[dict[str, Any]]:
        return list(apply(_rate, [(o, traces, prices, days, breaks) for o in options]))

    steps: dict[str, Any] = {}
    grid = rate([scenarios.Choice(p) for p in scenarios.GRID])
    best = scenarios.Choice(scenarios.chosen(grid))
    steps["policy"] = grid
    sizes = [
        scenarios.Choice(best.policy, size, more, plan)
        for size, more in scenarios.SIZES.values()
        for plan in ("HOURLY", "FIVE", "SPREAD", "ADAPTIVE", "CONTINUITY")
    ]
    steps["size_and_release"] = rate(sizes)
    best = sizes[scenarios.better(steps["size_and_release"])]
    held = [
        replace(best, policy=scenarios.held(best.policy, name, f"{best.policy.key}_{name}"))
        for name in scenarios.HOLDS
    ]
    steps["hold"] = rate(held)
    place = scenarios.better(steps["hold"])
    other = scenarios.chosen(grid, by="usable_trades")
    hold = list(scenarios.HOLDS)[place]
    return replace(
        held[place], trades=scenarios.held(other, hold, f"{other.key}_{hold}")
    ), steps  # fmt: skip


def halves(
    ordered: Sequence[tuple[datetime, scenarios.Trace]],
) -> tuple[datetime, datetime, datetime]:
    """Where the recorded watches begin, where the later half begins, and where they end."""
    first, last = ordered[0][0], ordered[-1][0]
    return first, first + (last - first) * TUNE_SHARE, last


def simulation(
    traces: Sequence[tuple[datetime, scenarios.Trace]], prices: scenarios.Prices, *, days: int,
    workers: int, seen: load.Observed | None = None, until: datetime | None = None,
) -> dict[str, Any]:  # fmt: skip
    """Parameters from the earlier half of the recording, results from the later one."""
    ordered = sorted(traces, key=lambda x: x[0])
    first, border, last = halves(ordered)
    earlier = scenarios.grouped([x for at, x in ordered if at < border])
    later = scenarios.grouped([x for at, x in ordered if at >= border])
    breaks = 0.0 if seen is None else disconnects(seen.until(border))
    pool = ProcessPoolExecutor(workers) if workers > 1 else None
    apply: Callable[..., Any] = map if pool is None else pool.map
    few = max(2, days // 2)  # for choosing and for the single dimensions
    best, steps = choose(earlier, prices, few, breaks, apply)
    grid = steps["policy"]
    single = scenarios.variants(best, breaks)
    named = scenarios.scenarios(best, breaks)
    jobs: list[Any] = [(key, later, setup, prices, days) for key, (_, setup) in named.items()]
    last_one = named["S13"][1]
    jobs += [
        # Another choice of markets under the same guaranteed time.
        (
            f"S13:{p.key}",
            later,
            replace(
                last_one,
                policy=replace(
                    p,
                    hold_seconds=best.policy.hold_seconds,
                    hold_trades=best.policy.hold_trades,
                    near_seconds=best.policy.near_seconds,
                ),
            ),
            prices,
            days,
        )
        for p in scenarios.rivals(grid)
    ]
    jobs += stress.jobs(named, later, prices, few)
    jobs.append(("S13:tuning", earlier, last_one, prices, days))
    jobs += [(key, later, setup, prices, few) for key, (_, _, setup) in single.items()]
    jobs.append(("S0:tuning", earlier, named["S0"][1], prices, days))
    results: dict[str, dict[str, Any]] = dict(apply(_simulate, jobs))
    # Today's approval carries fewer requests than some rules ask for. Those run once more
    # within it: only these rows can be set beside S0 without another approval.
    setups = {key: setup for key, own, setup, _, _ in jobs if own is later and "~" not in key}
    within = [
        (f"{key}@{scenarios.APPROVED_REQUESTS}", later,
         replace(setup, requests=scenarios.APPROVED_REQUESTS), prices, results[key]["days"])
        for key, setup in setups.items()
        if results[key]["most_requests"] > scenarios.APPROVED_REQUESTS
    ]  # fmt: skip
    # The frozen rule by itself: what this report would choose can be another one.
    if (frozen := holdout.setup()) is not None:
        within.append((holdout.ROW, later, replace(frozen, disconnects=breaks), prices, days))
    approved: dict[str, dict[str, Any]] = dict(apply(_simulate, within))
    if pool is not None:
        pool.shutdown()
    setups |= {key: setup for key, _, setup, _, _ in within}
    stressed = {k: results.pop(k) for k in [k for k in results if "~" in k]}
    validation: dict[str, Any] | None = None
    if seen is not None and until is not None:
        validation = {
            "evaluation": check(results["S0"], seen, border, until),
            "tuning": check(results["S0:tuning"], seen, first, border),
        }
    optimism = max([1.0, *(v["time_share"]["ratio"] or 1.0 for v in (validation or {}).values())])
    main = {k: v for k, v in results.items() if ":" not in k}
    # Side by side, all inside today's limits: a rule that needs more stands in as its row
    # with fewer requests, never as the other one.
    beside = {
        k: v
        for k, v in {**{k: results[k] for k in setups if k in results}, **approved}.items()
        if v["most_requests"] <= scenarios.APPROVED_REQUESTS
        and k.split(":")[0] not in ("size", "size_refill", "pacing", "slots")
    }
    for key, (dimension, name, _) in single.items():
        results[key] = {"dimension": dimension, "name": name, **results[key]}
    return {
        "state": "SIMULATED",
        "tuning": {"from": iso(first), "until": iso(border), "watches": _sizes(earlier)},
        "evaluation": {"from": iso(border), "until": iso(last), "watches": _sizes(later)},
        "chosen": {
            **watchrules.describe(best.policy), "session_bytes": best.session_bytes,
            "extend_bytes": best.extend_bytes, "pacing": best.pacing,
        },
        "grid": grid,
        "steps": {k: v for k, v in steps.items() if k != "policy"},
        "variants": {k: results[k] for k in single},
        "bias": bias(main),
        "names": {k: n for k, (n, _) in named.items()},
        "results": main,
        "register": {
            **register.table(named),
            "approved": {
                key: register.entry(key, "", setup) for key, _, setup, _, _ in within
            },
        },
        "approved": approved,
        "limits_by_scenario": {
            k: register.limits(found, setups[k], dc.WATCH_SLOTS, scenarios.DAY_CREDITS)
            for k, found in {**main, **approved}.items()
        },
        "limit_names": register.LIMITS,
        "primary": register.primary({**main, **approved}, complete(later)),
        "secondary": {k: register.secondary(v) for k, v in {**main, **approved}.items()},
        "pareto": register.pareto(beside),
        "stress": {
            "names": {k: v[0] for k, v in stress.CASES.items()},
            "rows": {k: _short(v) for k, v in stressed.items()},
        },
        "status": "EXPLORATORY",
        "status_reason": "Die Regel, die S13 wählt, wurde nach Einsicht in beide Hälften "
        "geändert. Keine der beiden ist eine unabhängige Stichprobe.",
        "sensitivity": {k: v for k, v in results.items() if ":" in k and k not in single},
        "targets": scenarios.targets(main, optimism),
        "disconnects_per_hour": round(breaks, 3),
        "validation": validation,
        "optimism": round(optimism, 3),
        "limits": limits(optimism),
    }  # fmt: skip


def limits(optimism: float) -> list[str]:
    """What the simulation takes for granted, as the page shows it."""
    over = (
        "Der simulierte Bestand liegt über der gemessenen Zeitabdeckung. Nur die Zielstufen "
        "sind um diesen Faktor gekürzt, die Zeilen der Tabelle nicht."
    )
    return [
        *([over] if optimism > 1 else []),
        "Gezogen werden aufgezeichnete Beobachtungen, auch mehrfach: ob der Markt so viele "
        "gleichwertige weitere hergibt, ist nicht belegt.",
        "Wann Nachrichten ohne Trade kamen, ist nicht aufgezeichnet: Sie werden gleichmäßig "
        "verteilt. Endete eine Beobachtung in Stille, ist angenommen, dass in ihren letzten "
        f"{dc.QUIET_SECONDS} Sekunden keine kam.",
        "Simulierte Tage sind Ziehungen aus denselben Beobachtungen, keine Handelstage: ihre "
        "Spannen sagen nichts über andere Tage.",
        "Zeit über das Aufgezeichnete hinaus zählt ohne Trades.",
        "Zeitabdeckung heißt: eine Verbindung mit mindestens einem Markt. Ein ruhiger Markt "
        "zählt mit, in den Marktstunden mit Trades dagegen nicht.",
        "Ein Signal behält seinen Abstand zum Beginn seiner Beobachtung: längeres Halten "
        "kann hier keine neuen Signale mit vollem Fenster erzeugen, nur mehr volle Fenster.",
    ]


def complete(pool: Any) -> dict[str, int]:
    """Candidates in the recorded watches themselves that count for the primary figure."""
    raised = [r for own in pool.values() for x in own for r in x.signals]

    def whole(checks: knowledge.Checks | None) -> bool:
        return knowledge.judge(checks, frozenset()).complete is True

    return {
        "running": sum(1 for r in raised if r.rated and r.sound_now >= 1 and whole(r.now)),
        "fast": sum(1 for r in raised if r.timely_fast and whole(r.fast)),
    }


def _short(found: dict[str, Any]) -> dict[str, Any]:
    return {
        "state": found["state"], "days": found["days"], **{
            k: found[k]["mean"] for k in ("time_share", "credits", "requests", "usable_trades",
                                          "signals", "timely", "decided", "checkable",
                                          "checkable_possible")
        },
        "usable_trades_per_1000": found["per_1000_credits"]["usable_trades"],
        "most_requests": found["most_requests"],
    }  # fmt: skip


def bias(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """How each set of rules shifts which markets are seen, against S0. The draw by chance
    keeps its place in every rotation: its share must never reach zero."""
    base = results["S0"]["by_kind"]
    rows = {}
    for key, found in results.items():
        own = found["by_kind"]
        rows[key] = {
            "by_kind": own,
            "shift": round(sum(abs((own[k] or 0) - (base[k] or 0)) for k in own) / 2, 4),
            "markets": found["markets"]["mean"],
            "watches_per_market": None if not found["markets"]["mean"]
            else round(found["watches"]["mean"] / found["markets"]["mean"], 2),
            "comparison_kept": bool(own["comparison"]),
        }  # fmt: skip
    return {
        "state": "SIMULATED",
        "rows": rows,
        "note": "Regeln sehen nur, was die Verbindung bisher zeigte, nie ein Ergebnis. Wer "
        "nachrichtenlastige Märkte früh beendet, sieht deren späteren Verlauf nicht: "
        "Aussagen gelten für die beobachteten Märkte, nicht für alle Starts.",
    }


def disconnects(seen: load.Observed) -> float:
    """Breaks per connected hour, as recorded."""
    hours = sum((c["end"] - c["start"]).total_seconds() for c in seen.at_work) / 3_600
    broken = sum(1 for c in seen.at_work if str(c["outcome"]).startswith("DISCONNECTED"))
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


def explored(simulated: Mapping[str, Any]) -> dict[str, Any] | None:
    """The third criterion of the plan, for the rule of the plan, on the data it was chosen
    on: no result, but whoever plans the look should know it. What this report would choose
    today is another question, and may be another rule."""
    rule, per = simulated["approved"].get(holdout.ROW), "per_1000_credits"
    if rule is None:
        return None
    return {
        "usable_trades_per_1000": rule[per]["usable_trades"],
        "usable_trades_per_1000_s0": simulated["results"]["S0"][per]["usable_trades"],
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
                select(tr.mint)
                .where(tr.quote_mint.in_(reference.DOLLARS), tr.imported_at <= now)
                .distinct()
            )
        ).scalars()
        mints = list(dollars)
        rows = (
            await session.execute(
                select(
                    tr.mint, tr.event_time, tr.quote_mint, tr.quote_amount, tr.token_amount
                ).where(tr.mint.in_(mints), tr.token_amount > 0, tr.imported_at <= now)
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


def _look(job: tuple[Any, Any, Any]) -> dict[str, list[sensitivity.Look]]:
    return sensitivity.examine(job)


def checked(
    rec: replay.Recording, signals: Sequence[study.Signal], workers: int
) -> list[lookahead.Checked]:
    jobs = []
    for part in replay.parts(rec, workers):
        own = set(part.mints)
        jobs.append((part, [s for s in signals if s.mint in own]))
    if len(jobs) < 2:
        return [x for j in jobs for x in lookahead.examine(j)]
    with ProcessPoolExecutor(len(jobs)) as pool:
        return [x for part in pool.map(lookahead.examine, jobs) for x in part]


def looked(
    rec: replay.Recording, found: dict[str, replay.Found], model: replay.Model, workers: int
) -> tuple[list[sensitivity.Look], list[sensitivity.Look]]:
    jobs = []
    for part in replay.parts(rec, workers):
        own = set(part.mints)
        jobs.append((part, {k: f for k, f in found.items() if f.candidate.mint in own}, model))
    if len(jobs) < 2:
        parts = [_look(j) for j in jobs]
    else:
        with ProcessPoolExecutor(len(jobs)) as pool:
            parts = list(pool.map(_look, jobs))
    return [x for p in parts for x in p["looks"]], [x for p in parts for x in p["control"]]


def window_table(
    seen: load.Observed, rec: replay.Recording, evidence: Callable[[str], Any],
    signals: Sequence[study.Signal], fast: Sequence[study.Signal], start: datetime, now: datetime,
) -> tuple[dict[str, Any], dict[str, windows.Market]]:  # fmt: skip
    """The stretch before every signal, as it could be proven: by the running operation,
    by the fast detection, and by it with running proofs."""
    begun = max(start, seen.since or start)
    gaps = baseline.stretches(seen, begun, now)
    markets = load.windowed(
        seen, rec, evidence, [(g.start, g.end) for g in gaps if g.kind == "BUDGET"],
        [(g.start, g.end) for g in gaps if g.kind in ("RECONNECT", "STOPPED")],
        # Without the ledger no gap has a known cause.
        [(g.start, g.end) for g in gaps if g.kind == "UNKNOWN"]
        if seen.connections else [(begun, now)],
    )  # fmt: skip

    def triggers(
        own: Sequence[study.Signal], commit: timedelta = watchproof.COMMIT
    ) -> list[windows.Trigger]:
        return [
            windows.Trigger(
                s.key, s.strategy, s.mint, s.signal_at,
                # `decided_at` of a stored one says from when it holds, not when it read: its
                # stamp is the latest that can have been.
                s.persisted_at if commit == watchproof.COMMIT else s.decided_at,
                s.valid_until, commit,
            )
            for s in own if s.received_at >= begun
        ]  # fmt: skip

    return {
        "from": iso(begun),
        "markets": windows.per_market(markets.values(), begun, now),
        "markets_seen": sum(1 for m in markets.values() if m.proofs),
        "operated": {"state": "MEASURED", **windows.per_signal(triggers(signals), markets)},
        "fast": {"state": "REPLAYED", **windows.per_signal(triggers(fast, load.READ), markets)},
        "fast_with_running_proofs": {
            "state": "SIMULATED",
            **windows.per_signal(triggers(fast, load.READ), load.with_running(seen, markets)),
        },
    }, markets  # fmt: skip


def hour_price(seen: load.Observed, start: datetime, end: datetime) -> float | None:
    """Credits for one market watched for an hour, both counted in the same stretch."""
    found = baseline.efficiency(seen, [], start, end)["credits_per"]["market_hour"]
    return None if found["value"] is None else float(found["value"])


async def everything(
    source: Sessions, store: Sessions, budget: Sessions | None, *, now: datetime,
    hours: int = 168, days: int = 40, workers: int = 4, say: Callable[[str], None] = print,
) -> dict[str, Any]:  # fmt: skip
    """Everything the recording says up to `now`, which may not reach into the unseen part."""
    holdout.guard(now)
    began = time.monotonic()

    def step(name: str) -> None:
        say(f"{time.monotonic() - began:6.1f} s  {name}")

    start = now - timedelta(hours=hours)
    seen = await load.observed(source, budget, start, now, drawn=True)
    signals = await load.operated(store, source, start, now)
    begun = await load.began(store)
    step(f"read {len(seen.watches)} watches, {len(signals)} signals")
    out: dict[str, Any] = {
        "at": iso(now), "recorded_from": iso(seen.since),
        "protocols": {
            "unchanged": protocols.unchanged(), "proposed": protocols.proposals(),
            "usable": protocols.USABLE,
        },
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
        "stages": stages.table(fast, simulated=True),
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

    out["timing"] = study.compare(
        {"OPERATED": [by_key[k] for k in sorted(live)], "FAST": fast}, evidence, now
    )
    out["decisions"] = study.decided(signals)
    out["cohorts"] = cohorts.compare(
        signals, fast, evidence, now, live=rec.live, reference=sorted(found.reference),
        causes=found.differences, begun=begun,
    )  # fmt: skip
    out["timing"]["operated_signals"] = {
        # The comparison needs both sides: a stored signal the replay did not find is left out.
        "all": len(signals), "compared": len(live), "left_out": len(signals) - len(live),
    }  # fmt: skip
    out["causes"] = {
        "live": study.causes(s for s in signals if s.key in live),
        "fast": study.causes(fast),
    }
    known = [s for s in signals if s.mint in rec.live]
    out["obstacles"] = obstacles.resolve(
        {"OPERATED": known, "FAST": fast}, evidence, now, begun=begun
    )
    out["stages"] = stages.table(signals, simulated=False, begun=begun)
    span = (now - max(start, seen.since or start)).total_seconds() / 86_400
    out["security"] = {
        **security(fast, found.found, span),
        # Readings are loaded for markets with live trades only. Of a signal in another market
        # nothing was looked up, which is not the same as no reading.
        "operated": {
            **safety.operated(known, rec.batch.base.security),
            "not_looked_up": len(signals) - len(known),
        },
        "fast": {**safety.operated(fast, rec.batch.base.security), "state": "REPLAYED"},
        "orders": safety.compare(seen, fast),
    }  # fmt: skip
    step("compared")
    out["windows"], markets = window_table(seen, rec, evidence, signals, fast, start, now)
    step("windows")
    out["lookahead"] = lookahead.summary(checked(rec, signals, workers))
    out["redecided"] = lookahead.redecided(signals, rec, model)
    step("look-ahead audit")
    out["sensitivity"] = sensitivity.summary(
        *looked(rec, found.found, model, workers), {s.key: s for s in fast}, evidence, now
    )
    step("delayed information")
    out["slower"] = slower(rec, found, workers)
    step("slower steps")
    out["feasibility"] = feasible.strategies(
        fast, span, hour_price(seen, max(start, seen.since or start), now),
        out["dollar_reference"],
    )  # fmt: skip
    out["states"] = observation.STATES
    out["holdout"] = holdout.state(None, now, {})
    try:
        ordered = sorted(load.traces(seen, fast, found.found, by_key, begun, markets),
                         key=lambda x: x[0])  # fmt: skip
        border = halves(ordered)[1]
    except (IndexError, ValueError):
        out["simulation"] = {"state": "NOT_COMPUTABLE", "reason": "TOO_FEW_WATCHES"}
        return out
    # What a message costs is part of the choice: only the earlier half may tell it.
    prices = load.byte_prices(seen.until(border), dc.SESSION_BYTES)
    if prices is None:
        out["simulation"] = {"state": "NOT_COMPUTABLE", "reason": "BYTE_PRICES_NOT_MEASURED"}
        return out
    drawn = [w.by_chance for w in seen.watches]
    try:
        simulated = simulation(ordered, prices, days=days, workers=workers, seen=seen, until=now)
    except ValueError as error:  # too few watches of one kind in a half
        out["simulation"] = {"state": "NOT_COMPUTABLE", "reason": str(error).split(":")[0]}
        return out
    out["simulation"] = {
        # Why a market was picked is not recorded: its key tells it, checked by the rotation.
        "by_chance": {
            "found": round(sum(drawn) / len(drawn), 4) if drawn else None,
            "rotation": dc.ROTATION.count("COMPARISON") / len(dc.ROTATION),
        },
        "bytes": {"plain": round(prices.plain), "trade": round(prices.trade)},
        "signal_service_since": iso(begun),
        **simulated,
    }
    full = [(c["start"], c["end"]) for c in seen.at_work if measure.full_bytes(c)]
    async with source() as session:
        pools = await measure.measured(session, full, now)
    out["established"] = {
        **established(pools, days),
        "graded": feasible.pools(
            pools.pool_bytes_per_hour, pools.pool_markets, scenarios.DAY_CREDITS
        ),
    }
    register_ = out["simulation"]["register"]
    out["holdout"] |= {
        "chosen_by_this_report": register_["approved"].get(holdout.NUMBER, {}).get("id"),
        "explored": explored(out["simulation"]),
    }
    chosen = out["holdout"]["chosen_by_this_report"]
    out["holdout"]["chosen_is_the_plan"] = chosen == holdout.PLAN["rule"]
    step("simulated")
    return out


__all__ = ["everything", "replay_all", "security", "simulation"]
