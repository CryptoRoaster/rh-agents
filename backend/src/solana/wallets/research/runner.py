"""The incremental research run: changed markets only, local, resumable.

A market is computed again when it gained trades, an observation interval or a
security reading, or when a wallet trading in it gained fetched history. Each
batch commits on its own; a failing market keeps its error and does not stop
the others; an interrupted run leaves the stale marks. A signal key is a hash
of protocol, variant, market and trigger, so nothing is counted twice.

Development signals (before the protocol's cut-off) are recomputed when their
market's record improves. A forward signal's decision is written once; later
data may only complete an unresolved outcome (`engine.complete`).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.analytics.market import market_trade
from src.solana.wallets.analytics.runner import _COLUMNS as TRADE_COLUMNS
from src.solana.wallets.persistence import schema_version
from src.solana.wallets.research import book, engine, rules, stats
from src.solana.wallets.research.history import WalletHistory, build, utc
from src.solana.wallets.research.tape import Security, make_tape

SCHEMA: Final = 11
CHAIN: Final = "solana"
BATCH_MINTS: Final = 20
MAX_MINTS: Final = 2_000
TIME_BUDGET_SECONDS: Final = 60.0
MAX_MINT_TRADES: Final = 20_000
MAX_WALLET_TRADES: Final = 200_000
EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
INDEPENDENT_KINDS: Final = ("CREATOR_SELF_TRADE",)  # hints that join no two wallets


class ResearchRefused(RuntimeError):
    """The wallet memory is too old, or no protocol is frozen."""


@dataclass
class RunReport:
    run_id: str
    protocol: str
    trigger: str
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


def _json(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


async def get_state(session: AsyncSession, key: str) -> Any:
    return (
        await session.execute(select(t.research_state.c.value).where(t.research_state.c.key == key))
    ).scalar()


async def set_state(session: AsyncSession, key: str, value: Any, now: datetime) -> None:
    await session.execute(delete(t.research_state).where(t.research_state.c.key == key))
    await session.execute(
        insert(t.research_state).values(key=key, value=_json(value), updated_at=now)
    )


async def require_schema(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as session:
        version = await schema_version(await session.connection())
    if version is None or version < SCHEMA:
        raise ResearchRefused(f"WALLET_SCHEMA_BELOW_{SCHEMA}")


async def protocol_row(session: AsyncSession, protocol: str = rules.PROTOCOL) -> Any:
    return (
        await session.execute(
            select(t.research_protocols).where(t.research_protocols.c.protocol == protocol)
        )
    ).first()


async def freeze(
    sessions: async_sessionmaker[AsyncSession], *, operator: str, now: datetime
) -> dict[str, Any]:
    """Freezes the current rules (once): signals from `now` on are the forward sample."""
    await require_schema(sessions)
    async with sessions.begin() as session:
        row = await protocol_row(session)
        if row is None:
            await session.execute(
                insert(t.research_protocols).values(
                    protocol=rules.PROTOCOL,
                    rules=_json(rules.document()),
                    frozen_at=now,
                    cutoff_at=now,
                    operator=operator[:80],
                )
            )
            row = await protocol_row(session)
    return {
        "protocol": row.protocol,
        "frozen_at": utc(row.frozen_at).isoformat(),
        "cutoff_at": utc(row.cutoff_at).isoformat(),
        "operator": row.operator,
    }


# --------------------------------------------------------------------------- stale marks


def _parse(value: Any) -> datetime:
    return utc(datetime.fromisoformat(str(value))) if value else EPOCH


async def _mark_stale(session: AsyncSession, now: datetime, fixture: bool) -> int:
    rm = t.research_mints
    mark = await get_state(session, "watermark") or {}
    newest = {
        "trade": (await session.execute(select(func.max(t.trades.c.imported_at)))).scalar(),
        "watch": (await session.execute(select(func.max(t.market_watches.c.recorded_at)))).scalar(),
        "security": (
            await session.execute(select(func.max(t.market_security.c.recorded_at)))
        ).scalar(),
    }
    known = set((await session.execute(select(rm.c.mint))).scalars().all())
    since = {k: _parse(mark.get(k)) for k in newest}
    changed: set[str] = set()
    if mark.get("protocol") != rules.PROTOCOL:
        changed |= set(
            (
                await session.execute(
                    select(t.trades.c.mint).where(t.trades.c.is_fixture.is_(fixture)).distinct()
                )
            )
            .scalars()
            .all()
        )
    else:
        trades = (
            select(t.trades.c.mint)
            .where(t.trades.c.imported_at > since["trade"], t.trades.c.is_fixture.is_(fixture))
            .distinct()
        )
        changed |= set((await session.execute(trades)).scalars().all())
        fetched = (
            select(t.trades.c.wallet)
            .where(
                t.trades.c.imported_at > since["trade"],
                t.trades.c.source_key.like("provider:%"),
            )
            .distinct()
        )
        history = (
            select(t.trades.c.mint)
            .where(t.trades.c.wallet.in_(fetched), t.trades.c.is_fixture.is_(fixture))
            .distinct()
        )
        changed |= set((await session.execute(history)).scalars().all())
        for table, key in ((t.market_watches, "watch"), (t.market_security, "security")):
            rows = await session.execute(
                select(table.c.mint).where(table.c.recorded_at > since[key]).distinct()
            )
            changed |= set(rows.scalars().all())
    fresh = sorted(changed - known)
    for start in range(0, len(fresh), 500):
        await session.execute(
            insert(rm),
            [
                {"chain": CHAIN, "mint": m, "stale": True, "trades": 0, "signals": 0}
                for m in fresh[start : start + 500]
            ],
        )
    old = sorted(changed & known)
    for start in range(0, len(old), 500):
        await session.execute(
            update(rm).where(rm.c.mint.in_(old[start : start + 500])).values(stale=True)
        )
    await set_state(
        session,
        "watermark",
        {
            **{k: (utc(v) if v is not None else EPOCH).isoformat() for k, v in newest.items()},
            "protocol": rules.PROTOCOL,
        },
        now,
    )
    return len(changed)


# --------------------------------------------------------------------------- loading


@dataclass
class Batch:
    trades: dict[str, list[Mapping[Any, Any]]]
    wallets: dict[str, list[Mapping[Any, Any]]]
    markets: dict[str, Any]
    watches: dict[str, list[tuple[datetime, datetime]]]
    security: dict[str, list[Security]]


async def _load(session: AsyncSession, mints: Sequence[str]) -> Batch:
    tr = t.trades
    trades: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for mint in mints:
        found = await session.execute(
            select(*TRADE_COLUMNS)
            .where(tr.c.chain == CHAIN, tr.c.mint == mint)
            .order_by(tr.c.slot.desc())
            .limit(MAX_MINT_TRADES)
        )
        trades[mint] = [r._mapping for r in found.all()]
    addresses = sorted({str(r["wallet"]) for rows in trades.values() for r in rows})
    wallets: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for start in range(0, len(addresses), 500):
        found = await session.execute(
            select(*TRADE_COLUMNS)
            .where(tr.c.chain == CHAIN, tr.c.wallet.in_(addresses[start : start + 500]))
            .limit(MAX_WALLET_TRADES)
        )
        for row in found.all():
            wallets[row.wallet].append(row._mapping)
    dm, mw, ms = t.discovery_markets, t.market_watches, t.market_security
    markets = {
        r.mint: r
        for r in (
            await session.execute(
                select(dm.c.mint, dm.c.creator, dm.c.source, dm.c.first_seen_at).where(
                    dm.c.chain == CHAIN, dm.c.mint.in_(mints)
                )
            )
        ).all()
    }
    watches: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for r in (
        await session.execute(
            select(mw.c.mint, mw.c.subscribed_at, mw.c.ended_at).where(mw.c.mint.in_(mints))
        )
    ).all():
        watches[r.mint].append((utc(r.subscribed_at), utc(r.ended_at)))
    security: dict[str, list[Security]] = defaultdict(list)
    for r in (await session.execute(select(ms).where(ms.c.mint.in_(mints)))).all():
        security[r.mint].append(
            Security(utc(r.known_at), r.verdict, tuple(r.reasons), dict(r.facts), r.source_key)
        )
    return Batch(trades, wallets, markets, watches, security)


async def _groups(session: AsyncSession, fixture: bool) -> list[list[str]]:
    rh = t.relation_hints
    rows = await session.execute(
        select(rh.c.members).where(
            rh.c.current.is_(True),
            rh.c.is_fixture.is_(fixture),
            rh.c.kind.notin_(INDEPENDENT_KINDS),
        )
    )
    return [sorted(str(m) for m in members) for members in rows.scalars().all()]


def _histories(batch: Batch) -> dict[str, WalletHistory]:
    return {wallet: build(wallet, rows) for wallet, rows in batch.wallets.items()}


def compute_market(
    mint: str, batch: Batch, histories: Mapping[str, WalletHistory], hints: Sequence[Sequence[str]]
) -> list[dict[str, Any]]:
    rows = batch.trades.get(mint) or []
    if not rows:
        return []
    market = batch.markets.get(mint)
    security = batch.security.get(mint, [])
    creator = market.creator if market is not None else None
    launched = basis = None
    if market is not None and str(market.source).endswith("NEW_TOKEN"):
        launched, basis = utc(market.first_seen_at), "LAUNCH_FEED"
    for item in security:
        creator = creator or item.facts.get("creator")
        if launched is None and item.facts.get("detected_at"):
            launched, basis = _parse(item.facts["detected_at"]), "PILOT_DETECTION"
    tape = make_tape(
        mint,
        [_trade(r) for r in rows],
        creator=creator,
        launched_at=launched,
        launch_basis=basis,
        watches=batch.watches.get(mint, []),
        security=security,
    )
    traders = {str(r["wallet"]) for r in rows}
    return engine.compute(
        tape,
        {w: histories[w] for w in sorted(traders) if w in histories},
        engine.Groups(hints),
        protocol=rules.PROTOCOL,
        known={(str(r["signature"]), int(r["event_index"])): utc(r["known_at"]) for r in rows},
    )


def _trade(row: Mapping[Any, Any]) -> Any:
    trade = market_trade(row)
    return (
        trade
        if trade.at.tzinfo is not None
        else trade.__class__(**{**trade.__dict__, "at": utc(trade.at)})
    )


# --------------------------------------------------------------------------- writing


async def _store(
    session: AsyncSession,
    mint: str,
    rows: Sequence[dict[str, Any]],
    *,
    cutoff: datetime,
    now: datetime,
    fixture: bool,
) -> tuple[int, int]:
    rs = t.research_signals
    existing = {
        r.signal_key: r
        for r in (
            await session.execute(
                select(rs.c.signal_key, rs.c.phase, rs.c.outcomes, rs.c.resolved).where(
                    rs.c.mint == mint, rs.c.protocol == rules.PROTOCOL
                )
            )
        ).all()
    }
    await session.execute(
        delete(rs).where(rs.c.mint == mint, rs.c.protocol == rules.PROTOCOL, rs.c.phase == "DEV")
    )
    fresh: list[dict[str, Any]] = []
    new = updated = 0
    for row in rows:
        before = existing.get(row["signal_key"])
        phase = "FORWARD" if row["signal_at"] >= cutoff else "DEV"
        if before is None:
            new += 1
        if before is not None and before.phase == "FORWARD":
            if before.resolved:
                continue
            merged = engine.complete(before.outcomes, row["outcomes"])
            if _json(merged) != before.outcomes:
                updated += 1
                await session.execute(
                    update(rs)
                    .where(rs.c.signal_key == row["signal_key"])
                    .values(
                        outcomes=_json(merged), resolved=engine.resolved(merged), updated_at=now
                    )
                )
            continue
        fresh.append(
            {
                **row,
                "phase": phase,
                "chain": CHAIN,
                "recorded_at": now,
                "updated_at": now,
                "is_fixture": fixture,
                "wallets": _json(row["wallets"]),
                "security_detail": _json(row["security_detail"]),
                "features": _json(row["features"]),
                "outcomes": _json(row["outcomes"]),
            }
        )
    for start in range(0, len(fresh), 200):
        await session.execute(insert(rs), fresh[start : start + 200])
    return new, updated


# --------------------------------------------------------------------------- the run


async def run(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    trigger: str = "CLI",
    max_mints: int = MAX_MINTS,
    time_budget_seconds: float = TIME_BUDGET_SECONDS,
    fixture: bool = False,
) -> RunReport:
    started = time.monotonic()
    await require_schema(sessions)
    async with sessions() as session:
        protocol = await protocol_row(session)
    if protocol is None:
        raise ResearchRefused("PROTOCOL_NOT_FROZEN")
    cutoff = utc(protocol.cutoff_at)
    report = RunReport(str(uuid.uuid4()), rules.PROTOCOL, trigger)
    run_id = uuid.UUID(report.run_id)
    async with sessions.begin() as session:
        await session.execute(
            insert(t.research_runs).values(
                run_id=run_id,
                started_at=now,
                state="RUNNING",
                trigger=trigger[:30],
                protocol=rules.PROTOCOL,
                marked_stale=0,
                mints_done=0,
                mints_failed=0,
                remaining=0,
                signals_new=0,
                signals_updated=0,
                notes={},
            )
        )
        report.marked_stale = await _mark_stale(session, now, fixture)
        hints = await _groups(session, fixture)
    state, note = "FAILED", None
    rm = t.research_mints
    try:
        while (
            report.mints_done + report.mints_failed < max_mints
            and time.monotonic() - started < time_budget_seconds
        ):
            async with sessions() as session:
                mints = list(
                    (
                        await session.execute(
                            select(rm.c.mint)
                            .where(
                                rm.c.stale.is_(True),
                                or_(rm.c.recheck_at.is_(None), rm.c.recheck_at <= now),
                            )
                            .order_by(rm.c.mint)
                            .limit(BATCH_MINTS)
                        )
                    )
                    .scalars()
                    .all()
                )
                if not mints:
                    break
                batch = await _load(session, mints)
            histories = await asyncio.to_thread(_histories, batch)
            for mint in mints:
                error: str | None = None
                rows: list[dict[str, Any]] = []
                try:
                    rows = await asyncio.to_thread(compute_market, mint, batch, histories, hints)
                except Exception as failure:  # noqa: BLE001 - one market fails alone
                    error = f"{type(failure).__name__}: {failure}"[:200]
                async with sessions.begin() as session:
                    if error is None:
                        new, updated = await _store(
                            session, mint, rows, cutoff=cutoff, now=now, fixture=fixture
                        )
                        report.signals_new += new
                        report.signals_updated += updated
                        report.mints_done += 1
                    else:
                        report.mints_failed += 1
                    await session.execute(
                        update(rm)
                        .where(rm.c.mint == mint)
                        .values(
                            stale=error is not None,
                            computed_at=now,
                            protocol=rules.PROTOCOL,
                            trades=len(batch.trades.get(mint, [])),
                            signals=len(rows),
                            recheck_at=None if error is None else now + timedelta(hours=6),
                            error=error,
                        )
                    )
        async with sessions() as session:
            report.remaining = int(
                (
                    await session.execute(
                        select(func.count()).select_from(rm).where(rm.c.stale.is_(True))
                    )
                ).scalar()
                or 0
            )
        report.validations = await validate(sessions, now=now, cutoff=cutoff)
        state = "COMPLETED" if report.remaining == 0 else "PARTIAL"
    except Exception as error:
        note = f"{type(error).__name__}: {error}"[:300]
        raise
    finally:
        report.seconds = time.monotonic() - started
        async with sessions.begin() as session:
            await session.execute(
                update(t.research_runs)
                .where(t.research_runs.c.run_id == run_id)
                .values(
                    finished_at=now + timedelta(seconds=report.seconds),
                    state=state,
                    marked_stale=report.marked_stale,
                    mints_done=report.mints_done,
                    mints_failed=report.mints_failed,
                    remaining=report.remaining,
                    signals_new=report.signals_new,
                    signals_updated=report.signals_updated,
                    seconds=round(report.seconds, 3),
                    notes={"error": note, "validations": report.validations},
                )
            )
    return report


# --------------------------------------------------------------------------- reading cases


async def load_cases(
    session: AsyncSession,
    variants: Sequence[str],
    params: book.Params,
    *,
    protocol: str = rules.PROTOCOL,
    conditions: Sequence[Any] = (),
) -> dict[str, list[book.Case]]:
    """The signals of the variants with just the entry and exit the parameters need."""
    rs = t.research_signals
    found: dict[str, list[book.Case]] = {v: [] for v in variants}
    delay = str(params.delay)
    for code in sorted({params.exit_of(v) for v in variants}):
        chosen = [v for v in variants if params.exit_of(v) == code]
        rows = await session.execute(
            select(
                rs.c.signal_key,
                rs.c.variant,
                rs.c.mint,
                rs.c.signal_at,
                rs.c.case_key,
                rs.c.lead_wallet,
                rs.c.overlap,
                rs.c.security,
                rs.c.market_kind,
                rs.c.pattern,
                rs.c.phase,
                rs.c.known_at,
                rs.c.features["known_then"].label("known_then"),
                rs.c.outcomes[("e", delay)].label("entry"),
                rs.c.outcomes[("x", code, delay)].label("exit"),
            ).where(rs.c.protocol == protocol, rs.c.variant.in_(chosen), *conditions)
        )
        for r in rows.all():
            found[r.variant].append(
                book.Case(
                    key=r.signal_key,
                    variant=r.variant,
                    mint=r.mint,
                    signal_at=utc(r.signal_at),
                    case=r.case_key,
                    lead=r.lead_wallet,
                    overlap=r.overlap,
                    security=r.security,
                    market_kind=r.market_kind,
                    entry=r.entry,
                    exit=r.exit,
                    pattern=r.pattern,
                    late=r.phase == "FORWARD"
                    and (
                        r.known_then is False
                        or utc(r.known_at) - utc(r.signal_at)
                        > timedelta(seconds=rules.TIMELY_SECONDS)
                    ),
                )
            )
    return found


# --------------------------------------------------------------------------- validation


def forward_conditions(cutoff: datetime, until: datetime) -> list[Any]:
    rs = t.research_signals
    return [
        rs.c.phase == "FORWARD",
        rs.c.signal_at >= cutoff,
        rs.c.signal_at < until,
    ]


def verdict(
    figures: Mapping[str, Any], against: Mapping[str, Any], minimums: Mapping[str, int]
) -> tuple[str, list[str]]:
    """What one horizon shows. Time alone never makes a result positive."""
    missing = [
        f"{name} {figures.get(name, 0)}/{needed}"
        for name, needed in minimums.items()
        if int(figures.get(name) or 0) < needed
    ]
    bounds = figures.get("interval") or {}
    if missing or bounds.get("status") != "COMPUTED":
        return "INSUFFICIENT_EVIDENCE", missing
    if bounds["low"] > 0 and against.get("status") == "COMPUTED" and against["low"] > 0:
        return "SUPPORTED", []
    if bounds["high"] < 0:
        return "CONTRADICTED", []
    return "NOT_SUPPORTED", []


async def horizon_result(session: AsyncSession, *, cutoff: datetime, hours: int) -> dict[str, Any]:
    """Primary comparison on forward signals only, on both security bases."""
    until = cutoff + timedelta(hours=hours)
    variants = [s["primary"] for s in rules.STRATEGIES.values()] + ["RANDOM", "FIRST_SECURE"]
    minimums = rules.VALIDATION_MINIMUMS[hours]
    out: dict[str, Any] = {
        "from": cutoff.isoformat(),
        "until": until.isoformat(),
        "minimums": minimums,
        "bases": {},
    }
    late = select(func.count()).where(
        *forward_conditions(cutoff, until),
        t.research_signals.c.protocol == rules.PROTOCOL,
    )
    out["signals_all_variants"] = int((await session.execute(late)).scalar() or 0)
    for basis in ("proven", "theoretical"):
        params = book.Params(basis=basis)
        cases = await load_cases(
            session, variants, params, conditions=forward_conditions(cutoff, until)
        )
        books = {v: book.build(v, items, params) for v, items in cases.items()}
        momentum = books["M"].positions
        results: dict[str, Any] = {}
        for variant, item in books.items():
            result = book.summary(item, params, seed=f"validation|{hours}|{basis}")
            against = (
                {"status": "BASELINE"}
                if variant == "M"
                else stats.difference(item.positions, momentum, f"{hours}|{variant}|{basis}")
            )
            state, missing = verdict(result["figures"], against, minimums)
            results[variant] = {
                **result,
                "against_momentum": against,
                "verdict": state,
                "missing": missing,
            }
        out["bases"][basis] = results
    return out


async def validate(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, cutoff: datetime
) -> list[int]:
    """Writes each horizon once, when it has passed and settled."""
    rv = t.research_validation
    done: list[int] = []
    for hours in rules.HORIZONS_HOURS:
        if now < cutoff + timedelta(hours=hours, seconds=rules.SETTLE_SECONDS):
            continue
        async with sessions.begin() as session:
            exists = (
                await session.execute(
                    select(rv.c.horizon_hours).where(
                        rv.c.protocol == rules.PROTOCOL, rv.c.horizon_hours == hours
                    )
                )
            ).scalar()
            if exists is not None:
                continue
            result = await horizon_result(session, cutoff=cutoff, hours=hours)
            await session.execute(
                insert(rv).values(
                    protocol=rules.PROTOCOL,
                    horizon_hours=hours,
                    evaluated_at=now,
                    results=_json(result),
                )
            )
            done.append(hours)
    return done
