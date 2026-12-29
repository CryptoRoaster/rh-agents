"""The incremental run: reads the wallet memory, writes the signal store only.

Three steps, each resumable at any point:

    1  mark     markets with new evidence, and those with something due, become stale
    2  measure  per market: new candidates, their outcomes and the comparison groups
    3  decide   undecided signals in the order of time, from what was known by then

One market is one transaction and one failure: it is named, retried later, and
the others go on. Keys are derived from the evidence, so a repeated step finds its
rows already there. A stored candidate or decision is never written again.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, insert, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.solana.signals import (
    decide,
    evaluation,
    execution,
    lifecycle,
    marketport,
    measure,
    persistence,
    profiles,
    rules,
    scoring,
    sources,
)
from src.solana.signals import sql as s
from src.solana.signals.contracts import SignalCandidate, State, plain
from src.solana.signals.measure import Subject, Trigger
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc
from src.solana.wallets.research.tape import Security

BATCH: Final = 10
MAX_MINTS: Final = 2_000
DECIDE_BATCH: Final = 200
LOCK_KEY: Final = 7_283_411_905  # this package's own
MARKS: Final = "marks"
LAST: Final = "last_run"
SOURCE: Final = "source"
UNEVALUATED: Final = "unevaluated"  # something changed since the last evaluation
RETRY: Final = timedelta(hours=1)
EVALUATE_EVERY: Final = timedelta(minutes=15)
KEEP_RUNS: Final = 500
Sessions = async_sessionmaker[AsyncSession]


class Refused(RuntimeError):
    """The store is missing, of another version, or already being written."""


@dataclass
class Report:
    started_at: str
    state: str = "FAILED"
    changed: int = 0
    markets: int = 0
    failed: int = 0
    remaining: int = 0
    signals_new: int = 0
    decisions: int = 0
    outcomes: int = 0
    comparisons: int = 0
    evaluated: bool = False
    states: dict[str, int] = field(default_factory=dict)
    errors: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0

    def fault(self, error: Exception) -> None:
        self.failed += 1
        name = type(error).__name__
        self.errors[name] = self.errors.get(name, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "seconds": round(self.seconds, 2)}


# ----------------------------------------------------------------------------- state


async def get_state(session: AsyncSession, key: str) -> Any:
    return await session.scalar(select(s.state.c.value).where(s.state.c.key == key))


async def set_state(session: AsyncSession, key: str, value: Any, now: datetime) -> None:
    done = await session.execute(
        update(s.state).where(s.state.c.key == key).values(value=plain(value), updated_at=now)
    )
    if not done.rowcount:  # type: ignore[attr-defined]
        await session.execute(insert(s.state).values(key=key, value=plain(value), updated_at=now))


@contextlib.asynccontextmanager
async def single(
    store: Sessions, key: int = LOCK_KEY
) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    """One writer at a time, held on one connection. Yields a check that raises once
    the connection, and the lock with it, is gone."""

    async def held() -> None:
        return None

    async with store() as session:
        engine = session.bind
    assert isinstance(engine, AsyncEngine)
    if engine.dialect.name != "postgresql":
        yield held
        return
    async with engine.connect() as connection:
        got = await connection.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})
        await connection.commit()
        if not got:
            raise Refused("ALREADY_RUNNING")

        async def alive() -> None:
            await connection.execute(text("SELECT 1"))
            await connection.commit()

        try:
            yield alive
        finally:
            with contextlib.suppress(DBAPIError):
                await connection.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                await connection.commit()


async def require(store: Sessions) -> None:
    async with store() as session:
        why = await persistence.usable(session)
    if why is not None:
        raise Refused(why)


async def freeze(store: Sessions, *, operator: str, now: datetime) -> list[dict[str, Any]]:
    """Freezes the two new hypotheses once: signals from then on are their forward sample."""
    if not operator.strip():
        raise Refused("OPERATOR_REQUIRED")
    await require(store)
    async with store.begin() as session:
        for strategy in ("D", "E"):
            document = rules.hypothesis(strategy)
            known = select(s.hypotheses.c.id).where(s.hypotheses.c.id == document["id"])
            if await session.scalar(known) is None:
                await session.execute(
                    insert(s.hypotheses).values(
                        id=document["id"],
                        strategy=strategy,
                        document=plain(document),
                        rules_version=rules.VERSION,
                        frozen_at=now,
                        operator=operator[:80],
                    )
                )
                await set_state(session, UNEVALUATED, True, now)
        rows = (await session.execute(select(s.hypotheses).order_by(s.hypotheses.c.id))).all()
    return [
        {"id": r.id, "strategy": r.strategy, "frozen_at": utc(r.frozen_at), "operator": r.operator}
        for r in rows
    ]


frozen = evaluation.frozen


# ------------------------------------------------------------------------------ mark


async def mark(store: Sessions, source: Sessions, now: datetime) -> int:
    async with store() as session:
        marks = await get_state(session, MARKS) or {}
    if marks.get("rules") != rules.VERSION:
        marks = {}
    async with source() as session:
        changed, fresh = await sources.changed(session, marks, now)
        newest = await sources.newest_activity(session)
    async with store.begin() as session:
        known = set((await session.execute(select(s.mints.c.mint))).scalars())
        new = sorted(changed - known)
        for start in range(0, len(new), 500):
            await session.execute(
                insert(s.mints),
                [
                    {
                        "mint": m,
                        "stale": True,
                        "undecided": False,
                        "signals": 0,
                        "not_evaluable": 0,
                    }
                    for m in new[start : start + 500]
                ],
            )
        old = sorted(changed & known)
        for start in range(0, len(old), 500):
            await session.execute(
                update(s.mints)
                .where(s.mints.c.mint.in_(old[start : start + 500]))
                .values(stale=True)
            )
        await session.execute(
            update(s.mints).where(s.mints.c.next_check_at <= now).values(stale=True)
        )
        await set_state(session, MARKS, {**fresh, "rules": rules.VERSION}, now)
        await set_state(session, SOURCE, {**newest, "read_at": now}, now)
    return len(changed)


# --------------------------------------------------------------------------- measure


def _positions(subject: Subject) -> dict[str, int]:
    found: dict[str, int] = {}
    for number, trade in enumerate(subject.tape.trades):
        found.setdefault(trade.signature, number)
    return found


def _research_triggers(subject: Subject, rows: Sequence[Any]) -> list[tuple[Trigger, Any]]:
    """The signals the frozen protocol raised, found again on the tape by their trigger."""
    where = _positions(subject)
    found: list[tuple[Trigger, Any]] = []
    for row in rows:
        strategy = sources.STRATEGY_VARIANTS.get(row.variant)
        index = where.get(row.trigger_signature)
        if strategy is None or index is None:
            continue
        at = subject.tape.trades[index].at
        heard: Mapping[str, Sequence[Any]] = {}
        why: tuple[str, ...] = ()
        if strategy == "B":
            heard, why = measure.voices(subject, index, decide.WINDOWS["B"], subject.groups_at(at))
        elif strategy == "A" and row.lead_wallet is not None:
            group = subject.groups_at(at).find(row.lead_wallet)
            heard = {group: [subject.tape.trades[index]]}
        found.append(
            (Trigger(strategy, index, heard, why, {}, row.lead_wallet, row.signal_key), row)
        )
    return found


@dataclass
class Measured:
    candidates: list[tuple[SignalCandidate, str | None]]
    comparisons: list[dict[str, Any]]
    not_evaluable: int
    own: list[dict[str, Any]] = field(default_factory=list)


def _comparison(
    subject: Subject, variant: str, index: int, readings: Sequence[Security], market: Any,
    group: str | None, now: datetime, fixture: bool,
) -> dict[str, Any]:  # fmt: skip
    trade = subject.tape.trades[index]
    known = subject.known_at(trade)
    base = execution.base_moment(trade.at, known)
    age, basis = subject.age(trade.at, known)
    migrated = subject.migrated_at is not None and subject.migrated_at <= trade.at
    result = execution.outcome(
        subject.evidence,
        base=base,
        price=subject.view.price[index],
        groups={},
        now=now,
        delays=(rules.PRIMARY["delay"],),
        exits=(rules.PRIMARY["exit"],),
        horizons=False,
    )
    seen = decide.security_of(readings, base, now)  # where the entry counts from
    return {
        "key": rules.digest_of([rules.VERSION, variant, trade.signature, trade.event_index]),
        "variant": variant,
        "mint": subject.tape.mint,
        "signal_at": trade.at,
        "base_at": base,
        "group": group,
        "market_class": measure.market_class(
            age, basis, migrated, market.at(subject.tape.mint, known).classes
        ),
        "phase": measure.phase(subject, index)["phase"],
        "market_kind": trade.curve_kind,
        "security": str(seen.status),
        "outcome": result,
        "resolved": not execution.pending(result),
        "rules_version": rules.VERSION,
        "updated_at": now,
        "is_fixture": fixture,
    }


def grid_name(groups: int, seconds: int, mode: str) -> str:
    return f"B{groups}_{seconds}_{mode}"


def measure_market(
    mint: str,
    loaded: sources.Loaded,
    flagged: Sequence[str],
    now: datetime,
) -> Measured:
    """Candidates and comparison groups of one market. No database, no clock."""
    subject = loaded.subjects.get(mint)
    if subject is None:
        return Measured([], [], 0)
    readings, fixture = loaded.readings[mint], mint in loaded.fixtures
    rows = loaded.signals.get(mint, [])
    triggers = [(x, r.signal_key) for x, r in _research_triggers(subject, rows)]
    triggers += [(x, None) for x in measure.confirmed_consensus(subject)]
    triggers += [(x, None) for x in measure.accumulation(subject)]
    candidates: dict[str, tuple[SignalCandidate, str | None]] = {}
    for trigger, origin in triggers:
        at = subject.known_at(subject.tape.trades[trigger.index])
        found = decide.candidate(subject, trigger, readings, loaded.market.at(mint, at), now=now)
        candidates.setdefault(found.key, (found, origin))
    comparisons: dict[str, dict[str, Any]] = {}

    def compare(variant: str, index: int, group: str | None = None) -> None:
        row = _comparison(subject, variant, index, readings, loaded.market, group, now, fixture)
        comparisons.setdefault(row["key"], row)

    where = _positions(subject)
    for row in rows:
        index_ = where.get(row.trigger_signature)
        if row.variant in sources.BASELINES and index_ is not None:
            compare(row.variant, index_, row.lead_wallet)
    everything = subject.groups_at(now)
    outside = frozenset(flagged)
    for count in rules.GRID_GROUPS:
        for seconds in rules.GRID_WINDOWS:
            for mode in rules.GROUP_MODES:
                for index in measure.consensus(
                    subject, count, seconds, everything,
                    outside if mode == "without_group" else frozenset(),
                    naive=mode == "naive",
                ):  # fmt: skip
                    compare(grid_name(count, seconds, mode), index)
    for seconds in rules.E_WINDOWS:
        if seconds != rules.E["window"]:
            for trigger in measure.accumulation(subject, seconds):
                compare(f"E_{seconds}", trigger.index)
    own = profiles.own_positions(subject, loaded.market, fixture)
    return Measured(list(candidates.values()), list(comparisons.values()), loaded.amm[mint], own)


def _start(
    c: SignalCandidate, readings: Sequence[Security], final: Any, now: datetime
) -> tuple[datetime, bool]:
    """From when a follower could act: the decision, if a later reading completed it.
    A decision already made is the one that counts, whatever is imported afterwards."""
    base = execution.base_moment(c.signal_at, c.available_at)
    if final is not None:
        state, at = State(final.state), utc(final.decided_at)
    else:
        done = decide.decide(c, readings, scoring.Record(), now=now, mode="PROBE")
        if not done:
            return base, False
        state, at = done[-1].state, done[-1].decided_at
    return (max(base, at), True) if state is State.PAPER_SIGNAL else (base, False)


async def _store_market(
    session: AsyncSession, mint: str, loaded: sources.Loaded, found: Measured, now: datetime
) -> tuple[int, int]:
    known = {
        r.key: r
        for r in await session.execute(
            select(s.signals.c.key, s.signals.c.document).where(
                s.signals.c.mint == mint, s.signals.c.rules_version == rules.VERSION
            )
        )
    }
    subject, fixture = loaded.subjects.get(mint), mint in loaded.fixtures
    fresh = [(c, origin) for c, origin in found.candidates if c.key not in known]
    for c, origin in fresh:
        await session.execute(
            insert(s.signals).values(
                key=c.key, strategy=c.strategy, variant=c.variant, rules_version=rules.VERSION,
                mint=mint, pool=c.market.pool, venue=c.market.venue, signal_at=c.signal_at,
                available_at=c.available_at, episode=c.episode, trigger=c.trigger,
                document=plain(c), source_key=origin, recorded_at=now, is_fixture=fixture,
            )
        )  # fmt: skip
        if c.wallets:
            await session.execute(
                insert(s.signal_wallets),
                [{"key": c.key, "address": w.address, "group": w.group} for w in c.wallets],
            )
    written = 0
    next_check: list[datetime] = []
    if subject is not None:
        readings = loaded.readings[mint]
        stored = {
            r.key: r
            for r in await session.execute(
                select(s.outcomes).where(s.outcomes.c.key.in_([*known, *(c.key for c, _ in fresh)]))
            )
        }
        d = s.decisions.c
        final = {
            r.key: r
            for r in await session.execute(
                select(d.key, d.state, d.decided_at)
                .where(d.key.in_(list(known)), d.state.in_([str(x) for x in decide.FINAL]))
                .order_by(d.key, d.seq)
            )
        }
        every = [decide.restore(r.document) for r in known.values()] + [c for c, _ in fresh]
        for c in every:
            old = stored.get(c.key)
            base, qualified = _start(c, readings, final.get(c.key), now)
            if old is not None and old.resolved and utc(old.base_at) == base:
                continue
            before = None if old is None or utc(old.base_at) != base else old.document
            new = execution.outcome(
                subject.evidence, base=base, price=c.market.price,
                groups={w.address: w.group for w in c.wallets}, now=now,
                since=c.signal_at,
            )  # fmt: skip
            result = execution.complete(before, new)
            until = base + timedelta(seconds=rules.PRIMARY["delay"])
            broken = decide.invalidated(c, readings, subject, base, until) if qualified else None
            result["invalidated"] = None if broken is None else [broken[0].isoformat(), broken[1]]
            ahead = execution.pending(result)
            valid = c.signal_at + timedelta(seconds=rules.VALID_SECONDS[c.strategy])
            due = [m + execution.LAG for m in ahead] + ([valid] if valid > now else [])
            over = not ahead and now >= base + timedelta(seconds=rules.FINAL_AFTER)
            settled = execution.primary(result)
            values = {
                "strategy": c.strategy, "mint": mint, "episode": c.episode,
                "market_class": c.market.market_class,
                "supported": c.market.market_kind in rules.SUPPORTED_KINDS,
                "signal_at": c.signal_at, "base_at": base, "status": settled.status,
                "security": str(decide.security_of(readings, base, now).status),
                "is_fixture": fixture,
                "entry_at": settled.entry_at, "exit_at": settled.exit_at, "net": settled.net,
                "document": plain(result), "resolved": over, "rules_version": rules.VERSION,
                "next_check_at": min(due) if due else None, "updated_at": now,
            }  # fmt: skip
            if due:
                next_check.append(min(due))
            elif not over:
                next_check.append(base + timedelta(seconds=rules.FINAL_AFTER))
            if old is None:
                await session.execute(insert(s.outcomes).values(key=c.key, **values))
            else:
                await session.execute(
                    update(s.outcomes).where(s.outcomes.c.key == c.key).values(**values)
                )
            written += 1
    # The comparison groups are derived and hold no decision: replaced as a whole.
    await session.execute(delete(s.comparisons).where(s.comparisons.c.mint == mint))
    rows = [{**row, "outcome": plain(row["outcome"])} for row in found.comparisons]
    for start in range(0, len(rows), 200):
        await session.execute(insert(s.comparisons), rows[start : start + 200])
    await session.execute(delete(s.wallet_positions).where(s.wallet_positions.c.mint == mint))
    if found.own:
        await session.execute(insert(s.wallet_positions), found.own)
    if any(not row["resolved"] for row in found.comparisons):
        next_check.append(now + timedelta(minutes=5))
    await session.execute(
        update(s.mints)
        .where(s.mints.c.mint == mint)
        .values(
            stale=False, undecided=bool(fresh) or written > 0, computed_at=now, error=None,
            rules_version=rules.VERSION,
            next_check_at=min(next_check) if next_check else None,
            signals=len(known) + len(fresh), not_evaluable=found.not_evaluable,
        )
    )  # fmt: skip
    return len(fresh), written


# ---------------------------------------------------------------------------- decide


async def record(
    session: AsyncSession, since: datetime | None = None, *, fixture: bool = False
) -> scoring.Record:
    """The closed primary cases, once per opportunity, with when they could be known.
    Test data is never evidence for a recorded signal, nor the other way round."""
    found = scoring.Record()
    seen: set[tuple[str, str, str]] = set()
    o = s.outcomes.c
    query = (
        select(
            o.strategy, o.mint, o.episode, o.market_class, o.status, o.entry_at, o.exit_at, o.net
        )
        .where(o.rules_version == rules.VERSION, o.supported.is_(True), o.is_fixture.is_(fixture))
        .order_by(o.signal_at, o.key)
    )
    if since is not None:
        query = query.where(o.signal_at >= since)
    for r in await session.execute(query):
        case = (r.strategy, r.mint, r.episode)
        if case in seen:
            continue
        seen.add(case)
        if r.status == execution.PROVEN:
            entry_at, exit_at = utc(r.entry_at), utc(r.exit_at)
            found.add(
                r.strategy,
                scoring.Closed(
                    exit_at + execution.LAG, r.mint, r.market_class, int(r.net), entry_at, exit_at
                ),
            )
        elif r.status == execution.UNRESOLVED and r.entry_at is not None:
            hold = timedelta(seconds=rules.EXITS[rules.PRIMARY["exit"]]["seconds"])
            found.add_open(r.strategy, utc(r.entry_at) + hold + execution.LAG, r.market_class)
    return found


async def _readings(source: Sessions, mints: Sequence[str]) -> dict[str, list[Security]]:
    ms = t.market_security
    out: dict[str, list[Security]] = defaultdict(list)
    async with source() as session:
        for start in range(0, len(mints), 500):
            rows = await session.execute(
                select(ms).where(ms.c.mint.in_(mints[start : start + 500])).order_by(ms.c.known_at)
            )
            for r in rows:
                out[r.mint].append(
                    Security(
                        utc(r.known_at), r.verdict, tuple(r.reasons), dict(r.facts), r.source_key
                    )
                )
    return out


async def _decide(store: Sessions, source: Sessions, now: datetime, report: Report) -> None:
    """The signals of every market measured since its last decision, oldest first. The
    mark is stored, so a run that died in between leaves nothing undecided."""
    open_mints = select(s.mints.c.mint).where(s.mints.c.undecided.is_(True))
    async with store() as session:
        rows = await session.execute(
            select(s.signals.c.key, s.signals.c.mint, s.signals.c.signal_at)
            .where(s.signals.c.rules_version == rules.VERSION, s.signals.c.mint.in_(open_mints))
            .order_by(s.signals.c.signal_at, s.signals.c.key)
        )
        found = rows.all()
        work = [(r.key, r.mint) for r in found]
        history = {False: scoring.Record(), True: scoring.Record()}
        if found:
            oldest = utc(found[0].signal_at) - timedelta(days=rules.EVIDENCE_DAYS + 1)
            history = {x: await record(session, oldest, fixture=x) for x in (False, True)}
        starts = await frozen(session)
    readings = await _readings(source, sorted({m for _, m in work}))
    states: Counter[str] = Counter()

    async def judge(part: Sequence[tuple[str, str]]) -> None:
        async with store.begin() as session:
            done = await _decide_part(session, part, readings, history, starts, now)
        for state, new in done:
            states[state] += 1
            report.decisions += new

    broken: set[str] = set()
    for start in range(0, len(work), DECIDE_BATCH):
        part = work[start : start + DECIDE_BATCH]
        try:
            await judge(part)
        except Exception:
            if not await _reachable(store):
                raise
            # One signal that cannot be decided stops no other: each on its own.
            for one in part:
                try:
                    await judge([one])
                except Exception as error:
                    if not await _reachable(store):
                        raise
                    broken.add(one[1])
                    report.fault(error)
        await asyncio.sleep(0)
    async with store.begin() as session:
        await session.execute(
            update(s.mints)
            .where(s.mints.c.undecided.is_(True), s.mints.c.mint.not_in(broken))
            .values(undecided=False)
        )
    report.states = dict(states)


async def _by_key(session: AsyncSession, table: Any, keys: Sequence[str]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = defaultdict(list)
    query = select(table).where(table.c.key.in_(keys))
    if "seq" in table.c:
        query = query.order_by(table.c.key, table.c.seq)
    for row in await session.execute(query):
        out[row.key].append(row)
    return out


async def _decide_part(
    session: AsyncSession,
    part: Sequence[tuple[str, str]],
    readings: Mapping[str, Sequence[Security]],
    history: Mapping[bool, scoring.Record],
    starts: Mapping[str, datetime],
    now: datetime,
) -> list[tuple[str, int]]:
    keys = [k for k, _ in part]
    signals = await _by_key(session, s.signals, keys)
    decided = await _by_key(session, s.decisions, keys)
    outcomes = await _by_key(session, s.outcomes, keys)
    passed = await _by_key(session, s.transitions, keys)
    known = {
        k: (symbol, name)
        for k, symbol, name in await session.execute(
            select(s.current.c.key, s.current.c.symbol, s.current.c.name).where(
                s.current.c.key.in_(keys)
            )
        )
    }
    done: list[tuple[str, int]] = []
    new_decisions: list[dict[str, Any]] = []
    new_steps: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for key, mint in part:
        signal = signals[key][0]
        old = [
            {"state": d.state, "reason": d.reason, "decided_at": utc(d.decided_at),
             "document": d.document, "mode": d.mode}
            for d in decided.get(key, [])
        ]  # fmt: skip
        fresh = 0
        if not old or State(old[-1]["state"]) not in decide.FINAL:
            c = decide.restore(signal.document)
            mode = old[0]["mode"] if old else decide.mode_of(c, now)
            for item in decide.decide(
                c, readings.get(mint, []), history[bool(signal.is_fixture)], now=now, mode=mode,
                after=old[-1]["decided_at"] if old else None,
            ):  # fmt: skip
                document = plain(item)
                old.append(
                    {"state": str(item.state), "reason": item.reason, "mode": item.mode,
                     "decided_at": item.decided_at, "document": document}
                )  # fmt: skip
                fresh += 1
                new_decisions.append(
                    {
                        "key": key, "seq": len(old), "state": str(item.state),
                        "reason": item.reason[:200], "decided_at": item.decided_at,
                        "mode": item.mode, "document": document, "rules_version": rules.VERSION,
                        "recorded_at": now,
                    }
                )  # fmt: skip
        outcome = outcomes[key][0].document if key in outcomes else None
        broken = None
        if outcome is not None and outcome.get("invalidated"):
            at, why = outcome["invalidated"]
            broken = (datetime.fromisoformat(at), why)
        wanted = lifecycle.steps(utc(signal.available_at), old, outcome, broken)
        before = passed.get(key, [])
        added = lifecycle.missing([x.state for x in before], wanted)
        for number, (state, at, why) in enumerate(added, len(before) + 1):
            new_steps.append(
                {"key": key, "seq": number, "state": str(state), "at": at,
                 "reason": why[:200], "recorded_at": now}
            )  # fmt: skip
        final = added[-1][0] if added else State(before[-1].state)
        why = added[-1][2] if added else before[-1].reason
        rows.append(_projection(signal, old, outcome, final, why, starts, known.get(key), now))
        done.append((str(final), fresh))
    if new_decisions:
        await session.execute(insert(s.decisions), new_decisions)
    if new_steps:
        await session.execute(insert(s.transitions), new_steps)
    await session.execute(delete(s.current).where(s.current.c.key.in_(keys)))
    await session.execute(insert(s.current), rows)
    return done


def _projection(
    signal: Any, decided: Sequence[Mapping[str, Any]], outcome: Mapping[str, Any] | None,
    state: State, reason: str, starts: Mapping[str, datetime],
    identity: tuple[str | None, str | None] | None, now: datetime,
) -> dict[str, Any]:  # fmt: skip
    d, last = signal.document, decided[-1] if decided else None
    judged = {} if last is None else last["document"]
    expected = judged.get("expected") or {}
    settled = None if outcome is None else execution.primary(outcome)
    wallets = d["wallets"]
    wallet_free = signal.strategy in rules.WALLET_FREE
    start = starts.get(signal.strategy)
    mode = "PENDING" if last is None else last["mode"]
    forward = start is not None and utc(signal.signal_at) >= start and mode == "LIVE"
    gates = judged.get("gates") or []
    return {
        "key": signal.key,
        "strategy": signal.strategy,
        "mint": signal.mint,
        "symbol": None if identity is None else identity[0],
        "name": None if identity is None else identity[1],
        "signal_at": signal.signal_at,
        "state": str(state),
        "column": lifecycle.COLUMN_OF[state],
        "reason": reason[:200],
        "failed": "".join(
            f",{g['key']}" for g in gates if g["status"] not in ("PASS", "NOT_APPLICABLE")
        )[:299]
        + ",",
        "qualified": last is not None
        and last["state"] == State.PAPER_SIGNAL
        and state is not State.INVALIDATED,
        "market_class": d["market"]["market_class"],
        "phase": d["market"]["phase"],
        "security": next((g["status"] for g in gates if g["key"] == "security"), "UNKNOWN"),
        "quality": lifecycle.quality(d, outcome),
        "score": judged.get("score", 0.0),
        "possible": judged.get("score_possible", 0),
        "priority": expected.get("priority", 0.0),
        "groups": None if wallet_free else len({w["group"] for w in wallets}),
        "wallets": None if wallet_free else len(wallets),
        "liquidity": d["market"]["liquidity_lamports"],
        "age_seconds": d["market"]["age_seconds"],
        "expected": expected.get("mean"),
        "expected_low": expected.get("low"),
        "cases": expected.get("cases", 0),
        "valid_until": utc(signal.signal_at)
        + timedelta(seconds=rules.VALID_SECONDS[signal.strategy]),
        "episode": signal.episode,
        "net": None if settled is None else settled.net,
        "outcome": "NONE" if settled is None else settled.status,
        "rejection": lifecycle.rejection_of(state, gates, outcome),
        "decided_at": signal.available_at if last is None else last["decided_at"],
        "mode": mode,
        "sample": "FORWARD" if forward else "DEVELOPMENT",
        "rules_version": rules.VERSION,
        "updated_at": now,
        "is_fixture": signal.is_fixture,
    }


async def _identify(store: Sessions, source: Sessions, mints: set[str]) -> None:
    """Names, where the Market Intelligence knows them. Display only."""
    if not mints:
        return
    async with source() as session:
        book = await marketport.load(session, sorted(mints))
    async with store.begin() as session:
        for mint in sorted(mints & set(book.newest)):
            own = book.identity(mint)
            await session.execute(
                update(s.current)
                .where(s.current.c.mint == mint)
                .values(symbol=(own["symbol"] or None), name=(own["name"] or None))
            )


# ------------------------------------------------------------------------------- run


async def run(
    store: Sessions,
    source: Sessions,
    *,
    now: datetime,
    max_mints: int = MAX_MINTS,
    budget_seconds: float | None = None,
    evaluate: bool | None = None,
    alive: Callable[[], Awaitable[None]] | None = None,
) -> Report:
    """One pass. `evaluate` forces or suppresses the evaluation over all signals; by
    default it follows a change or a planned look that is due, at most every quarter of
    an hour."""
    await require(store)
    began = time.monotonic()
    report = Report(now.isoformat())
    async with store.begin() as session:
        run_id = (
            await session.execute(
                insert(s.runs)
                .values(started_at=now, state="RUNNING", report={}, rules_version=rules.VERSION)
                .returning(s.runs.c.id)
            )
        ).scalar_one()
    try:
        report.changed = await mark(store, source, now)
        async with store() as session:
            stale = list(
                (
                    await session.execute(
                        select(s.mints.c.mint)
                        .where(s.mints.c.stale.is_(True))
                        .order_by(s.mints.c.computed_at.is_not(None), s.mints.c.mint)
                        .limit(max_mints)
                    )
                ).scalars()
            )
        async with source() as session:
            hints = await sources.hints(session)
            flagged = await sources.conspicuous(session)
        touched: set[str] = set()
        for start in range(0, len(stale), BATCH):
            if budget_seconds is not None and time.monotonic() - began > budget_seconds:
                report.state = "TIME_BUDGET"
                break
            if alive is not None:
                await alive()
            part = stale[start : start + BATCH]
            await _measure_part(store, source, part, hints, flagged, now, touched, report)
        await _decide(store, source, now, report)
        await _identify(store, source, touched)
        async with store.begin() as session:
            left = select(func.count()).where(s.mints.c.stale.is_(True))
            report.remaining = await session.scalar(left) or 0
            faulty = or_(s.mints.c.error.is_not(None), s.mints.c.undecided.is_(True))
            broken = (
                await session.scalar(select(func.count()).select_from(s.mints).where(faulty)) or 0
            )
            await set_state(session, "conspicuous_group", list(flagged), now)
            last = await get_state(session, evaluation.KEY)
            waiting = bool(touched) or bool(await get_state(session, UNEVALUATED))
            await set_state(session, UNEVALUATED, waiting, now)
            planned = await evaluation.due(session, now, missing=broken)
        due = last is None or now - datetime.fromisoformat(last["at"]) >= EVALUATE_EVERY
        changed = waiting or planned or last is None or last.get("rules") != rules.VERSION
        if evaluate or (evaluate is None and due and changed and not report.remaining):
            await evaluation.compute(
                store, source, now=now, settled=not report.remaining, missing=broken
            )
            async with store.begin() as session:
                await set_state(session, UNEVALUATED, False, now)
            report.evaluated = True
        if report.state == "FAILED":
            report.state = "COMPLETED"
    except Exception as error:
        report.errors[type(error).__name__] = report.errors.get(type(error).__name__, 0) + 1
        raise
    finally:
        report.seconds = time.monotonic() - began
        with contextlib.suppress(Exception):  # the store itself may be what failed
            await _finish(store, run_id, report, now)
    return report


async def _reachable(*databases: Sessions) -> bool:
    """Whether a fault was about one market or about a database that is away."""
    try:
        for database in databases:
            async with database() as session:
                await session.execute(select(1))
    except Exception:
        return False
    return True


async def _measure_part(
    store: Sessions, source: Sessions, part: Sequence[str], hints: Sequence[measure.Hint],
    flagged: Sequence[str], now: datetime, touched: set[str], report: Report,
) -> None:  # fmt: skip
    async def load(some: Sequence[str]) -> sources.Loaded:
        async with source() as session:
            return await sources.load(session, some, hints)

    together: sources.Loaded | None = None
    try:
        together = await load(part)
    except Exception:
        if not await _reachable(store, source):
            raise
        # One of them cannot be read: each on its own, so that it fails alone.
    for mint in part:
        try:
            loaded = together or await load([mint])
            found = await asyncio.to_thread(measure_market, mint, loaded, flagged, now)
            async with store.begin() as session:
                new, written = await _store_market(session, mint, loaded, found, now)
        except Exception as error:
            if not await _reachable(store, source):
                raise  # a database is away: nothing about this market
            report.fault(error)
            async with store.begin() as session:
                await session.execute(
                    update(s.mints)
                    .where(s.mints.c.mint == mint)
                    .values(
                        stale=False, error=type(error).__name__[:120], next_check_at=now + RETRY
                    )
                )  # fmt: skip
            continue
        report.markets += 1
        report.signals_new += new
        report.outcomes += written
        report.comparisons += len(found.comparisons)
        if new or written:
            touched.add(mint)


async def _finish(store: Sessions, run_id: int, report: Report, now: datetime) -> None:
    async with store.begin() as session:
        ended = now + timedelta(seconds=report.seconds)
        await session.execute(
            update(s.runs)
            .where(s.runs.c.id == run_id)
            .values(finished_at=ended, state=report.state, report=report.as_dict())
        )
        await session.execute(delete(s.runs).where(s.runs.c.id <= run_id - KEEP_RUNS))
        await set_state(session, LAST, {**report.as_dict(), "finished_at": ended}, now)
