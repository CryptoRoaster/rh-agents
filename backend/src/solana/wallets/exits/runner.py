"""The incremental exit run: only markets with signals whose evidence changed.

It reads `wi_research_signals` and never writes them. Development rows (signals
before this protocol's cut-off) are recomputed when the evidence improves; a
forward row keeps every priced outcome and is only completed. Local, bounded,
no provider.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.exits import engine, rules
from src.solana.wallets.exits.evidence import Evidence, Interval, Watch, build
from src.solana.wallets.observe import pools, store
from src.solana.wallets.persistence import schema_version
from src.solana.wallets.research import book, runner, stats
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.history import WalletHistory, utc
from src.solana.wallets.research.tape import make_tape

SCHEMA: Final = 12
CHAIN: Final = "solana"
BATCH_MINTS: Final = 10
MAX_MINTS: Final = 500
MAX_STATES: Final = 50_000
WATERMARK: Final = "exit_watermark"
LAST_RUN: Final = "exit_last_run"
SUPPORTED: Final = "STANDARD"


@dataclass
class RunReport:
    protocol: str
    started_at: str
    state: str = "FAILED"
    marked_stale: int = 0
    mints_done: int = 0
    mints_failed: int = 0
    remaining: int = 0
    signals_new: int = 0
    signals_updated: int = 0
    seconds: float = 0.0
    validations: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "seconds": round(self.seconds, 2)}


async def available(session: AsyncSession) -> bool:
    version = await schema_version(await session.connection())
    return version is not None and version >= SCHEMA


async def freeze(
    sessions: async_sessionmaker[AsyncSession], *, operator: str, now: datetime
) -> dict[str, Any]:
    """Freezes the exits once: signals from `now` on are this protocol's forward sample."""
    async with sessions.begin() as session:
        if not await available(session):
            raise runner.ResearchRefused(f"WALLET_SCHEMA_BELOW_{SCHEMA}")
        row = await runner.protocol_row(session, rules.PROTOCOL)
        if row is None:
            await session.execute(
                insert(t.research_protocols).values(
                    protocol=rules.PROTOCOL,
                    rules=runner._json(rules.document()),
                    frozen_at=now,
                    cutoff_at=now,
                    operator=operator[:80],
                )
            )
            row = await runner.protocol_row(session, rules.PROTOCOL)
    return {
        "protocol": row.protocol,
        "frozen_at": utc(row.frozen_at).isoformat(),
        "cutoff_at": utc(row.cutoff_at).isoformat(),
        "operator": row.operator,
    }


SOURCES: Final = {
    "signal": (t.research_signals, t.research_signals.c.updated_at),
    "watch": (t.market_watches, t.market_watches.c.recorded_at),
    "security": (t.market_security, t.market_security.c.recorded_at),
    "state": (t.market_states, t.market_states.c.recorded_at),
    "state_watch": (t.state_watches, t.state_watches.c.recorded_at),
    "pool": (t.market_pools, t.market_pools.c.updated_at),
}


# `recorded_at` is taken before its commit: what is this young is looked at twice.
COMMIT_LAG: Final = timedelta(minutes=2)


async def _mark_stale(session: AsyncSession, now: datetime) -> int:
    em, rs = t.exit_mints, t.research_signals
    mark = await runner.get_state(session, WATERMARK) or {}
    fresh = mark.get("protocol") != rules.PROTOCOL
    newest: dict[str, Any] = {}
    changed: set[str] = set()
    for key, (table, column) in SOURCES.items():
        found = await session.scalar(select(func.max(column)))
        newest[key] = None if found is None else min(utc(found), now - COMMIT_LAG)
        since = runner.EPOCH if fresh else runner._parse(mark.get(key))
        rows = await session.execute(select(table.c.mint).where(column > since).distinct())
        changed |= set(rows.scalars().all())
    signalled = set(
        (
            await session.execute(
                select(rs.c.mint)
                .where(
                    rs.c.protocol == research.PROTOCOL,
                    rs.c.variant.in_(rules.VARIANTS),
                    rs.c.market_kind == SUPPORTED,
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    changed &= signalled
    known = set((await session.execute(select(em.c.mint))).scalars().all())
    new = sorted(changed - known)
    if new:
        await session.execute(
            insert(em), [{"chain": CHAIN, "mint": m, "stale": True, "signals": 0} for m in new]
        )
    old = sorted(changed & known)
    for start in range(0, len(old), 500):
        await session.execute(
            update(em).where(em.c.mint.in_(old[start : start + 500])).values(stale=True)
        )
    await runner.set_state(
        session,
        WATERMARK,
        {
            **{
                k: (utc(v) if v is not None else runner.EPOCH).isoformat()
                for k, v in newest.items()
            },
            "protocol": rules.PROTOCOL,
        },
        now,
    )
    return len(changed)


@dataclass
class Batch:
    base: runner.Batch
    signals: dict[str, list[Any]]
    watches: dict[str, list[Watch]]
    intervals: dict[str, list[Interval]]
    states: dict[str, list[store.State]]
    pools: dict[str, Any]


def _state(row: Any) -> store.State:
    return store.State(
        row.mint,
        row.venue,
        int(row.slot),
        utc(row.known_at),
        int(row.quote_effective),
        int(row.base_effective),
        int(row.quote_real),
        int(row.base_real),
        bool(row.complete),
        row.basis,
    )


async def load(session: AsyncSession, mints: Sequence[str]) -> Batch:
    rs, mw, sw, ms, mp = (
        t.research_signals,
        t.market_watches,
        t.state_watches,
        t.market_states,
        t.market_pools,
    )
    base = await runner._load(session, mints)
    signals: dict[str, list[Any]] = defaultdict(list)
    for row in (
        await session.execute(
            select(rs)
            .where(
                rs.c.mint.in_(mints),
                rs.c.protocol == research.PROTOCOL,
                rs.c.variant.in_(rules.VARIANTS),
                rs.c.market_kind == SUPPORTED,
            )
            .order_by(rs.c.signal_at, rs.c.signal_key)
        )
    ).all():
        signals[row.mint].append(row)
    watches: dict[str, list[Watch]] = defaultdict(list)
    for row in (await session.execute(select(mw).where(mw.c.mint.in_(mints)))).all():
        watches[row.mint].append(Watch(utc(row.subscribed_at), utc(row.ended_at), row.end_reason))
    intervals: dict[str, list[Interval]] = defaultdict(list)
    for row in (await session.execute(select(sw).where(sw.c.mint.in_(mints)))).all():
        intervals[row.mint].append(
            Interval(utc(row.subscribed_at), utc(row.ended_at), row.end_reason, row.venue)
        )
    states: dict[str, list[store.State]] = {}
    for mint in mints:
        found = await session.execute(
            select(ms).where(ms.c.mint == mint).order_by(ms.c.known_at).limit(MAX_STATES)
        )
        states[mint] = [_state(row) for row in found.all()]
    rows = await session.execute(
        select(mp).where(mp.c.mint.in_(mints), mp.c.status == pools.VERIFIED)
    )
    return Batch(base, signals, watches, intervals, states, {r.mint: r for r in rows.all()})


def evidence_of(mint: str, batch: Batch) -> Evidence:
    watches = batch.watches.get(mint, [])
    tape = make_tape(
        mint,
        [runner._trade(r) for r in batch.base.trades.get(mint, [])],
        watches=[(w.start, w.end) for w in watches],
    )
    pool = batch.pools.get(mint)
    facts = {} if pool is None else dict(pool.facts)
    return build(
        tape,
        watches=watches,
        states=batch.states.get(mint, []),
        intervals=batch.intervals.get(mint, []),
        tiers=[pools.FeeTier(*(int(v) for v in item)) for item in facts.get("tiers") or []],
        supply=int(facts["supply"]) if facts.get("supply") else None,
    )


def compute_market(
    mint: str, batch: Batch, histories: Mapping[str, WalletHistory]
) -> list[dict[str, Any]]:
    evidence = evidence_of(mint, batch)
    readings = batch.base.security.get(mint, [])
    market = batch.base.markets.get(mint)
    creator = market.creator if market is not None else None
    for reading in readings:
        found = reading.facts.get("creator")
        creator = creator or (str(found) if found else None)
    rows = []
    for row in batch.signals.get(mint, []):
        position = None
        if row.lead_wallet is not None and row.variant.startswith("A"):
            history = histories.get(row.lead_wallet)
            position = next(
                (
                    p
                    for p in (history.positions.get(mint, []) if history is not None else [])
                    if any(e.signature == row.trigger_signature for e in p.events)
                ),
                None,
            )
        signal = engine.Signal(
            key=row.signal_key,
            variant=row.variant,
            at=utc(row.signal_at),
            lead=row.lead_wallet,
            wallets=tuple(str(w["address"]) for w in row.wallets or []),
            creator=creator,
            position=position,
        )
        late = row.features.get("known_then") is False or (
            utc(row.known_at) - utc(row.signal_at) > timedelta(seconds=research.TIMELY_SECONDS)
        )
        rows.append({"signal": row, "late": late, **engine.evaluate(evidence, signal, readings)})
    return rows


async def _store(
    session: AsyncSession, mint: str, rows: Sequence[dict[str, Any]], *, cutoff: datetime,
    now: datetime, fixture: bool,
) -> tuple[int, int]:  # fmt: skip
    eo = t.exit_outcomes
    existing = {
        r.signal_key: r
        for r in (
            await session.execute(
                select(eo.c.signal_key, eo.c.phase, eo.c.outcomes, eo.c.evidence, eo.c.recorded_at)
                .where(eo.c.mint == mint, eo.c.protocol == rules.PROTOCOL)
            )
        ).all()
    }  # fmt: skip
    # A development signal the research no longer has leaves with it.
    gone = [k for k, r in existing.items() if k not in {x["signal"].signal_key for x in rows}]
    if gone:
        await session.execute(
            delete(eo).where(
                eo.c.protocol == rules.PROTOCOL, eo.c.signal_key.in_(gone), eo.c.phase == "DEV"
            )
        )
    new = updated = 0
    for item in rows:
        row, before = item["signal"], existing.get(item["signal"].signal_key)
        result = {"e": item["e"], "x": item["x"], "p": item["p"]}
        phase = "FORWARD" if utc(row.signal_at) >= cutoff else "DEV"
        if before is not None and before.phase == "FORWARD":
            result = engine.complete({"e": before.evidence["e"], **before.outcomes}, result)
        reach = engine.stage(result)
        values = {
            "stage": reach["stage"],
            "gap": reach["gap"],
            "evidence": runner._json({"e": result["e"], "reach": reach, "late": item["late"]}),
            "outcomes": runner._json({"x": result["x"], "p": result["p"]}),
            "resolved": engine.resolved(result),
            "updated_at": now,
        }
        if before is not None:
            if before.outcomes == values["outcomes"] and before.evidence == values["evidence"]:
                continue
            updated += 1
            await session.execute(
                update(eo)
                .where(eo.c.protocol == rules.PROTOCOL, eo.c.signal_key == row.signal_key)
                .values(**values)
            )
            continue
        new += 1
        await session.execute(
            insert(eo).values(
                protocol=rules.PROTOCOL,
                signal_key=row.signal_key,
                phase=phase,
                strategy=row.strategy,
                variant=row.variant,
                mint=mint,
                signal_at=row.signal_at,
                lead_wallet=row.lead_wallet,
                case_key=row.case_key,
                overlap=row.overlap,
                market_kind=row.market_kind,
                market_phase=row.market_phase,
                recorded_at=now,
                is_fixture=fixture,
                **values,
            )
        )
    return new, updated


async def run(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    max_mints: int = MAX_MINTS,
    time_budget_seconds: float = 60.0,
    fixture: bool = False,
) -> RunReport:
    started = time.monotonic()
    report = RunReport(rules.PROTOCOL, now.isoformat())
    async with sessions.begin() as session:
        protocol = await runner.protocol_row(session, rules.PROTOCOL)
        if protocol is None:
            raise runner.ResearchRefused("EXIT_PROTOCOL_NOT_FROZEN")
        report.marked_stale = await _mark_stale(session, now)
    cutoff, em = utc(protocol.cutoff_at), t.exit_mints
    try:
        while (
            report.mints_done + report.mints_failed < max_mints
            and time.monotonic() - started < time_budget_seconds
        ):
            async with sessions() as session:
                chosen = await session.execute(
                    select(em.c.mint)
                    .where(
                        em.c.stale.is_(True),
                        or_(em.c.recheck_at.is_(None), em.c.recheck_at <= now),
                    )
                    .order_by(em.c.mint)
                    .limit(BATCH_MINTS)
                )
                mints = list(chosen.scalars().all())
                if not mints:
                    break
                batch = await load(session, mints)
            histories = await asyncio.to_thread(runner._histories, batch.base)
            for mint in mints:
                error: str | None = None
                rows: list[dict[str, Any]] = []
                try:
                    rows = await asyncio.to_thread(compute_market, mint, batch, histories)
                    async with sessions.begin() as session:
                        new, updated = await _store(
                            session, mint, rows, cutoff=cutoff, now=now, fixture=fixture
                        )
                    report.signals_new += new
                    report.signals_updated += updated
                    report.mints_done += 1
                except Exception as failure:  # noqa: BLE001 - one market fails alone
                    error = f"{type(failure).__name__}: {failure}"[:200]
                    report.mints_failed += 1
                # A dead database fails here too, and ends the run.
                async with sessions.begin() as session:
                    await session.execute(
                        update(em)
                        .where(em.c.mint == mint)
                        .values(
                            stale=error is not None,
                            computed_at=now,
                            signals=len(rows),
                            recheck_at=None if error is None else now + timedelta(hours=6),
                            error=error,
                        )
                    )
        async with sessions() as session:
            left = await session.scalar(
                select(func.count()).select_from(em).where(em.c.stale.is_(True))
            )
        report.remaining = int(left or 0)
        report.validations = await validate(sessions, now=now, cutoff=cutoff)
        report.state = "COMPLETED" if report.remaining == 0 else "PARTIAL"
    finally:
        report.seconds = time.monotonic() - started
        async with sessions.begin() as session:
            await runner.set_state(session, LAST_RUN, report.as_dict(), now)
    return report


# --------------------------------------------------------------------------- cases


async def load_cases(
    session: AsyncSession,
    variants: Sequence[str],
    codes: Sequence[str],
    params: book.Params,
    *,
    conditions: Sequence[Any] = (),
    watched: int = 0,
) -> dict[tuple[str, str], list[book.Case]]:
    """(variant, exit): the same entry signals, each with that exit; `watched`
    keeps only cases whose market is proven that many seconds after the entry,
    and leaves a rule that watches traders open where those are proven for less."""
    eo, delay = t.exit_outcomes, str(params.delay)
    found: dict[tuple[str, str], list[book.Case]] = {
        (v, c): [] for v in variants for c in codes if rules.applies(c, v)
    }
    if watched:
        seconds = eo.c.outcomes[("p", delay, "seconds")].as_integer()
        conditions = [*conditions, seconds >= watched]
    rows = await session.execute(
        select(
            eo.c.signal_key,
            eo.c.variant,
            eo.c.mint,
            eo.c.signal_at,
            eo.c.case_key,
            eo.c.lead_wallet,
            eo.c.overlap,
            eo.c.market_kind,
            eo.c.phase,
            eo.c.evidence[("e", delay)].label("entry"),
            eo.c.evidence["late"].label("late"),
            eo.c.outcomes[("p", delay, "traders")].as_integer().label("traders"),
            *[eo.c.outcomes[("x", code, delay)].label(f"x_{code}") for code in codes],
        ).where(eo.c.protocol == rules.PROTOCOL, eo.c.variant.in_(variants), *conditions)
    )
    verdicts = {"SECURITY_VERIFIED": "PASS", "SECURITY_REJECTED": "FAIL"}
    for r in rows.all():
        for code in codes:
            if (r.variant, code) not in found:
                continue
            out = getattr(r, f"x_{code}")
            if watched and rules.needs_traders(code) and (r.traders or 0) < watched:
                out = {"s": "EXIT_TRADERS_NOT_PROVEN"}
            found[(r.variant, code)].append(
                book.Case(
                    key=r.signal_key,
                    variant=r.variant,
                    mint=r.mint,
                    signal_at=utc(r.signal_at),
                    case=r.case_key,
                    lead=r.lead_wallet,
                    overlap=r.overlap,
                    security=verdicts.get(r.entry["sec"]["s"], "UNKNOWN"),
                    market_kind=r.market_kind,
                    entry=r.entry,
                    exit=out,
                    late=r.phase == "FORWARD" and bool(r.late),
                )
            )
    return found


def compare(
    cases: Mapping[tuple[str, str], list[book.Case]], params: book.Params, *, common: bool
) -> dict[tuple[str, str], book.Book]:
    """A book per variant and exit; with `common`, per variant only the cases
    every one of its exits could price."""
    books = {key: book.build(key[0], items, params) for key, items in cases.items()}
    if not common:
        return books
    out = {}
    for variant in {v for v, _ in books}:
        mine = {code: item for (v, code), item in books.items() if v == variant}
        shared = book.common_cases(mine)
        out.update({(variant, code): book.restrict(item, shared) for code, item in mine.items()})
    return out


# --------------------------------------------------------------------------- validation


async def horizon_result(session: AsyncSession, *, cutoff: datetime, hours: int) -> dict[str, Any]:
    """The four primary hypotheses on forward signals: exit against T60, same cases."""
    eo = t.exit_outcomes
    until = cutoff + timedelta(hours=hours)
    minimums = rules.VALIDATION_MINIMUMS[hours]
    out: dict[str, Any] = {
        "from": cutoff.isoformat(),
        "until": until.isoformat(),
        "minimums": minimums,
        "bases": {},
    }
    window = [eo.c.phase == "FORWARD", eo.c.signal_at >= cutoff, eo.c.signal_at < until]
    for basis in ("proven", "theoretical"):
        params = book.Params(basis=basis)
        results = {}
        for variant, item in rules.PRIMARY.items():
            codes = [item["exit"], rules.REFERENCE]
            cases = await load_cases(
                session,
                [variant],
                codes,
                params,
                conditions=window,
                watched=rules.COMPARE_SECONDS,
            )
            books = compare(cases, params, common=True)
            mine, reference = (books[(variant, code)] for code in codes)
            seed = f"exit|{hours}|{basis}|{variant}"
            summary = book.summary(mine, params, seed=seed)
            against = stats.difference(mine.positions, reference.positions, seed)
            verdict, missing = runner.verdict(summary["figures"], against, minimums)
            results[variant] = {
                **item,
                "figures": summary["figures"],
                "reference": book.summary(reference, params, seed=seed)["figures"],
                "signals": summary["signals"],
                "against_reference": against,
                "verdict": verdict,
                "missing": missing,
            }
        out["bases"][basis] = results
    return out


async def validate(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, cutoff: datetime
) -> list[int]:
    """Writes each horizon once, after it passed and settled (as `research.runner`)."""
    rv = t.research_validation
    done: list[int] = []
    for hours in rules.HORIZONS_HOURS:
        if now < cutoff + timedelta(hours=hours, seconds=research.SETTLE_SECONDS):
            continue
        async with sessions.begin() as session:
            exists = await session.scalar(
                select(rv.c.horizon_hours).where(
                    rv.c.protocol == rules.PROTOCOL, rv.c.horizon_hours == hours
                )
            )
            if exists is not None:
                continue
            result = await horizon_result(session, cutoff=cutoff, hours=hours)
            await session.execute(
                insert(rv).values(
                    protocol=rules.PROTOCOL,
                    horizon_hours=hours,
                    evaluated_at=now,
                    results=runner._json(result),
                )
            )
            done.append(hours)
    return done
