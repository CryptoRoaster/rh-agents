"""One pass of the Market Intelligence: register, collect, evaluate, note. Local only.

A pass is bounded in markets and time, resumes where the last one stopped, and
isolates every market: one that fails keeps its last evaluation, says so, and is
tried again later. It writes the `mi_` tables only. Two passes never run at the
same time (an advisory lock of its own, which no capture process uses).
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, case, delete, func, insert, select, text, update
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.solana.markets import evaluate, load, money, register, risk, rules, score, store
from src.solana.markets import sql as m
from src.solana.markets.activity import State
from src.solana.wallets.research.history import utc

LOCK_KEY: Final = 7_402_026_122_901  # the market runner's own; no other code uses it
TIMEOUT_STATE: Final = "57014"  # the statement took too long: this data, not the connection
BATCH: Final = 100
RETRY: Final = timedelta(minutes=15)
LAST_RUN: Final = "last_run"
SUMMARY: Final = "summary"


class AlreadyRunning(RuntimeError):
    """Another pass holds the lock: this one does nothing."""


class Unreadable(RuntimeError):
    """This market's stored data cannot be read; the message is the error's name."""


@dataclass
class Report:
    registered: int = 0
    evaluated: int = 0
    failed: int = 0
    remaining: int = 0
    changes: dict[str, int] = field(default_factory=dict)
    errors: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0
    state: str = "COMPLETED"

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@contextlib.asynccontextmanager
async def single(
    sessions: async_sessionmaker[AsyncSession], key: int = LOCK_KEY
) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    """A lock of this package, held on one connection: the runner's for a pass, the
    service's for its whole life. A session would give its connection back to the pool
    at the commit, and the lock with it. Yields a check that raises once it is lost."""

    async def held() -> None:
        return None

    async with sessions() as session:
        engine = session.bind
    assert isinstance(engine, AsyncEngine)
    if engine.dialect.name != "postgresql":
        yield held  # the light suite's SQLite has one process by construction
        return
    async with engine.connect() as connection:
        got = (
            await connection.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})
        ).scalar_one()
        await connection.commit()
        if not got:
            raise AlreadyRunning("MARKET_RUNNER_ALREADY_RUNNING")

        async def alive() -> None:
            await connection.execute(text("SELECT 1"))  # fails with the connection, and its lock
            await connection.commit()

        try:
            yield alive
        finally:
            with contextlib.suppress(DBAPIError):  # a lost connection has released it already
                await connection.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                await connection.commit()


async def due(session: AsyncSession, now: datetime, limit: int) -> list[str]:
    rows = await session.execute(
        select(m.markets.c.mint)
        .where(m.markets.c.next_evaluation_at.is_not(None), m.markets.c.next_evaluation_at <= now)
        .order_by(m.markets.c.next_evaluation_at, m.markets.c.mint)
        .limit(limit)
    )
    return list(rows.scalars())


async def _write_intervals(
    session: AsyncSession, mint: str, found: evaluate.Evaluation, now: datetime
) -> None:
    """Only what changed: a market with weeks of history is not rewritten every pass."""
    table = m.intervals
    known = {
        utc(r.start): (r.state, r.trades, r.changes, r.covered, r.volume_usd, r.liquidity)
        for r in await session.execute(
            select(
                table.c.start,
                table.c.state,
                table.c.trades,
                table.c.changes,
                table.c.covered,
                table.c.volume_usd,
                table.c.liquidity,
            ).where(table.c.chain == rules.CHAIN, table.c.mint == mint)
        )
    }
    quote = money.QUOTES.get(found.quote_mint)
    unit = 10 ** quote[1] if quote else None
    rows, replaced = [], []
    starts = set(found.grid.slots) | set(found.liquidity)
    for start in sorted(starts):
        slot = found.grid.slot(start)
        if slot.state is State.BEFORE_START:
            continue
        volume_usd = None if slot.bar is None else slot.bar.volume_usd
        liquidity = found.liquidity.get(start)
        covered = round(min(slot.covered, rules.STEP.total_seconds()))
        mark = (slot.state.value, slot.trades, slot.changes, covered, volume_usd, liquidity)
        if known.get(start) == mark:
            continue
        if start in known:
            replaced.append(start)
        rows.append(
            {
                "chain": rules.CHAIN,
                "mint": mint,
                "start": start,
                "state": slot.state.value,
                "trades": slot.trades,
                "changes": slot.changes,
                "buys": slot.buys,
                "sells": slot.sells,
                "traders": len(slot.traders),
                "volume": slot.quote / unit if unit else 0.0,
                "volume_complete": slot.volume_complete,
                "volume_usd": volume_usd,
                "covered": covered,
                "open": slot.first,
                "high": slot.high,
                "low": slot.low,
                "close": slot.close,
                "close_usd": None if slot.bar is None else slot.bar.close,
                "liquidity": liquidity,
                "computed_at": now,
            }
        )
    for index in range(0, len(replaced), 500):
        await session.execute(
            delete(table).where(
                table.c.chain == rules.CHAIN,
                table.c.mint == mint,
                table.c.start.in_(replaced[index : index + 500]),
            )
        )
    await store.insert_new(session, table, rows, ["chain", "mint", "start"])


async def write(
    session: AsyncSession,
    mint: str,
    found: evaluate.Evaluation,
    *,
    as_of: datetime,
    now: datetime,
    before: Mapping[str, Any],
) -> None:
    values = dict(found.values)
    stage, reason = values["stage"], values["stage_reason"]
    changed = before["stage"] != stage
    fixture = bool(before["is_fixture"])
    if changed:
        values["stage_since"] = as_of
        await store.insert_new(
            session,
            m.decisions,
            [
                store.decision_row(
                    mint,
                    as_of=as_of,
                    kind="STAGE",
                    before=before["stage"],
                    after=stage,
                    reason=reason,
                    inputs={
                        "score": values["score"],
                        "liquidity_quote": values["liquidity_quote"],
                        "seen_active": values["seen_active"],
                        "last_trade_at": str(values["last_trade_at"]),
                        "last_observed_at": str(values["last_observed_at"]),
                        "classes": found.classes,
                    },
                    now=now,
                    fixture=fixture,
                )
            ],
            ["decision_key"],
        )
    gap = None if before["evaluated_at"] is None else as_of - utc(before["evaluated_at"])
    unbroken = gap is not None and gap <= timedelta(seconds=rules.EVALUATION_MAX_AGE)
    if before["digest"] == found.digest and unbroken and before["digest_at"] is not None:
        await session.execute(
            update(m.score_history)
            .where(
                m.score_history.c.chain == rules.CHAIN,
                m.score_history.c.mint == mint,
                m.score_history.c.as_of == before["digest_at"],
                m.score_history.c.rules_version == rules.VERSION,
                m.score_history.c.confirmed_at < as_of,
            )
            .values(confirmed_at=as_of)
        )
    else:
        values["digest_at"] = as_of
        await store.insert_new(
            session,
            m.score_history,
            [
                {
                    "chain": rules.CHAIN,
                    "mint": mint,
                    "as_of": as_of,
                    "rules_version": rules.VERSION,
                    "score": values["score"],
                    "possible": values["score_possible"],
                    "components": found.components,
                    "classes": found.classes,
                    "security_status": found.security["status"],
                    "risk_level": found.risk["level"],
                    "input_digest": found.digest,
                    "confirmed_at": as_of,
                    "recorded_at": now,
                    "is_fixture": fixture,
                }
            ],
            ["chain", "mint", "as_of", "rules_version"],
        )
    await _write_intervals(session, mint, found, now)
    await session.execute(
        update(m.markets)
        .where(m.markets.c.chain == rules.CHAIN, m.markets.c.mint == mint)
        .values(
            **values,
            digest=found.digest,
            evaluated_at=as_of,
            rules_version=rules.VERSION,
            error=None,
            updated_at=now,
        )
    )
    if values["rediscovered"]:
        await store.add_origin(session, mint, "REACTIVATED", as_of)


def _of_the_database(error: Exception) -> bool:
    """A fault every market would meet, so the pass ends instead of blaming them all."""
    if not isinstance(error, DBAPIError):
        return False
    if getattr(error.orig, "sqlstate", None) == TIMEOUT_STATE:
        return False
    return error.connection_invalidated or isinstance(error, (OperationalError, InterfaceError))


async def _load(
    sessions: async_sessionmaker[AsyncSession], mints: Sequence[str], as_of: datetime
) -> tuple[dict[str, evaluate.Facts], dict[str, str]]:
    """The facts, and the markets whose own data cannot be read: found by halving."""
    try:
        async with sessions() as session:
            return await load.facts(session, mints, as_of), {}
    except Exception as error:
        if _of_the_database(error):
            raise
        if len(mints) == 1:
            return {}, {mints[0]: type(error).__name__}
    half = len(mints) // 2
    left, broken = await _load(sessions, mints[:half], as_of)
    right, more = await _load(sessions, mints[half:], as_of)
    return {**left, **right}, {**broken, **more}


async def evaluate_batch(
    sessions: async_sessionmaker[AsyncSession],
    mints: Sequence[str],
    context: evaluate.Context,
    *,
    as_of: datetime,
    now: datetime,
    report: Report,
) -> None:
    known, unread = await _load(sessions, mints, as_of)
    async with sessions() as session:
        table = m.markets
        before = {
            r.mint: dict(r._mapping)
            for r in await session.execute(
                select(
                    table.c.mint,
                    table.c.stage,
                    table.c.digest,
                    table.c.digest_at,
                    table.c.evaluated_at,
                    table.c.is_fixture,
                ).where(table.c.chain == rules.CHAIN, table.c.mint.in_(mints))
            )
        }
    done, failures = 0, []
    # One transaction for the batch, a savepoint for each market in it.
    async with sessions.begin() as session:
        for mint in mints:
            try:
                if mint in unread:
                    raise Unreadable(unread[mint])
                result = evaluate.evaluate(known[mint], context, as_of)
                async with session.begin_nested():
                    await write(session, mint, result, as_of=as_of, now=now, before=before[mint])
                done += 1
            except Exception as error:  # one market never stops the others
                if _of_the_database(error):
                    raise
                name = str(error) if isinstance(error, Unreadable) else type(error).__name__
                failures.append(name)
                await session.execute(
                    update(m.markets)
                    .where(m.markets.c.chain == rules.CHAIN, m.markets.c.mint == mint)
                    .values(error=name[:200], next_evaluation_at=now + RETRY)
                )
    report.evaluated += done
    report.failed += len(failures)
    for name in failures:
        report.errors[name] = report.errors.get(name, 0) + 1


async def summarize(session: AsyncSession, now: datetime) -> dict[str, Any]:
    """The dashboard's totals, counted once per pass instead of once per page view."""
    k = m.markets.c

    def total(test: Any) -> Any:
        return func.coalesce(func.sum(case((test, 1), else_=0)), 0)

    looked = k.stage != "INDEXED"
    flags = {
        "OLDER_LIQUID": k.older_liquid,
        "STEADY": k.steady,
        "STEADY_STRICT": k.steady_strict,
        "PERSISTENT": k.persistent,
        "ESTABLISHED": k.established,
        "VOLUME_SPIKE": k.volume_spike,
        "REDISCOVERED": k.rediscovered,
    }
    columns = {
        "registered": func.count(),
        "compared": total(looked),
        "age_known": total(k.token_created_at.is_not(None)),
        "older_24h": total(k.token_created_at <= now - timedelta(days=1)),
        "older_7d": total(k.token_created_at <= now - timedelta(days=7)),
        "liquidity_known": total(k.liquidity_usd.is_not(None)),
        "liquidity_100k": total(k.liquidity_usd >= rules.OLDER_MIN_LIQUIDITY),
        "liquidity_250k": total(k.liquidity_usd >= rules.ESTABLISHED_MIN_LIQUIDITY),
        "with_known_wallets": total(k.observed_wallets > 0),
        "traded_24h": total(k.active_24h > 0),
        "security_pass": total(
            and_(
                k.security_verdict == "PASS",
                k.security_at >= now - timedelta(seconds=rules.SECURITY_MAX_AGE),
            )
        ),
        "security_pass_ever_last": total(k.security_verdict == "PASS"),
        "security_fail": total(k.security_verdict == "FAIL"),
        "in_sample": total(k.in_sample.is_(True)),
        **{f"class_{key}": total(column.is_(True)) for key, column in flags.items()},
        **{f"open_{key}": total(and_(looked, column.is_(None))) for key, column in flags.items()},
    }
    row = (await session.execute(select(*(c.label(n) for n, c in columns.items())))).one()
    found: dict[str, Any] = {key: int(value) for key, value in row._mapping.items()}
    for name, column in (("stages", k.stage), ("venues", k.venue), ("origins", k.origin)):
        found[name] = {
            str(value or "UNKNOWN"): int(count)
            for value, count in (
                await session.execute(select(column, func.count()).group_by(column))
            ).tuples()
        }
    last = (
        await session.execute(
            select(k.mint, k.symbol, k.last_trade_at)
            .where(k.last_trade_at.is_not(None))
            .order_by(k.last_trade_at.desc())
            .limit(1)
        )
    ).first()
    found["last_market"] = (
        None
        if last is None
        else {"mint": last.mint, "symbol": last.symbol, "at": utc(last.last_trade_at).isoformat()}
    )
    found["next_evaluation_at"] = str(
        (await session.execute(select(func.min(k.next_evaluation_at)))).scalar() or ""
    )
    newest = (
        select(k.mint, k.evaluated_at).where(looked).order_by(k.evaluated_at.desc()).limit(2_000)
    ).subquery()
    sh = m.score_history.c
    parts = [
        {c["key"]: float(c["points"]) for c in row.components}
        for row in await session.execute(
            select(sh.components)
            .join(newest, newest.c.mint == sh.mint)
            .join(m.markets, and_(k.mint == sh.mint, k.digest_at == sh.as_of))
            .where(sh.rules_version == rules.VERSION)
        )
    ]
    found["correlation"] = (
        {"markets": len(parts), "values": score.correlation(parts)} if len(parts) >= 30 else None
    )
    found["at"] = now.isoformat()
    return found


async def run(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    max_markets: int = 5_000,
    time_budget_seconds: float = 120.0,
    trigger: str = "MANUAL",
) -> Report:
    started = time.monotonic()
    report = Report()
    run_id = uuid.uuid4()
    async with single(sessions):
        async with sessions.begin() as session:
            # A pass that died left its row open; it holds no lock, so it is over.
            await session.execute(
                update(m.runs)
                .where(m.runs.c.state == "RUNNING")
                .values(state="FAILED", finished_at=now, error="PROCESS_GONE")
            )
            await session.execute(
                insert(m.runs).values(
                    run_id=run_id,
                    started_at=now,
                    state="RUNNING",
                    trigger=trigger[:30],
                    registered=0,
                    evaluated=0,
                    failed=0,
                    remaining=0,
                    notes={},
                )
            )
        error: str | None = None
        try:
            report.registered += await register.from_discovery(sessions, now)
            report.registered += await register.from_launches(sessions, now)
            await register.from_pools(sessions, now)
            report.changes = await register.collect_changes(sessions, now)
            async with sessions() as session:
                context = await load.context(session, now)
            while report.evaluated + report.failed < max_markets:
                if time.monotonic() - started > time_budget_seconds:
                    break
                async with sessions() as session:
                    room = max_markets - report.evaluated - report.failed
                    mints = await due(session, now, min(BATCH, room))
                if not mints:
                    break
                async with sessions() as session:
                    parts = await load.parts(session, mints, now)
                for part in parts:
                    await evaluate_batch(sessions, part, context, as_of=now, now=now, report=report)
        except BaseException as failure:
            error, report.state = type(failure).__name__, "FAILED"
            raise
        finally:
            report.seconds = round(time.monotonic() - started, 2)
            async with sessions.begin() as session:
                report.remaining = int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(m.markets)
                            .where(
                                m.markets.c.next_evaluation_at.is_not(None),
                                m.markets.c.next_evaluation_at <= now,
                            )
                        )
                    ).scalar_one()
                )
                if report.state == "COMPLETED" and (report.remaining or report.failed):
                    report.state = "PARTIAL"
                await session.execute(
                    update(m.runs)
                    .where(m.runs.c.run_id == run_id)
                    .values(
                        finished_at=now + timedelta(seconds=report.seconds),
                        state=report.state,
                        registered=report.registered,
                        evaluated=report.evaluated,
                        failed=report.failed,
                        remaining=report.remaining,
                        seconds=report.seconds,
                        notes={"changes": report.changes, "errors": report.errors},
                        error=error,
                    )
                )
                if error is None:
                    await store.set_state(session, SUMMARY, await summarize(session, now), now)
                await store.set_state(
                    session, LAST_RUN, {"at": now.isoformat(), **report.as_dict()}, now
                )
    return report


def current_security(row: Any, now: datetime) -> dict[str, Any]:
    """A stored verdict read now: a PASS expires while nobody recomputes anything."""
    if row.security_verdict is None or row.security_at is None:
        return risk.security_status(None, now)
    return risk.security_status(
        risk.Security(row.security_verdict, utc(row.security_at), (), {}), now
    )
