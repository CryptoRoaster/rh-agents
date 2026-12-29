"""The readings of one monitor pass: files, process, both databases, disk.

Every source fails alone and says how; no error text is kept, because it can
carry a connection string. Both databases are opened READ ONLY with short
timeouts and closed again, so a hanging database costs one pass at most a few
seconds and never holds a connection the operation needs.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import Table, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.providerbudget import sql as b
from src.solana.wallets import sql as t
from src.solana.wallets.analytics import operate as analytics
from src.solana.wallets.analytics import validation as wallet_validation
from src.solana.wallets.exits import rules as exit_rules
from src.solana.wallets.exits import runner as exits
from src.solana.wallets.monitor.checks import Readings, moment
from src.solana.wallets.observe import pools, store
from src.solana.wallets.persistence import create_engine, read_only
from src.solana.wallets.research import operate as research
from src.solana.wallets.research import rules as research_rules
from src.solana.wallets.research import runner
from src.solana.wallets.research.history import utc

DB_SECONDS: Final = 20.0
CONNECT_SECONDS: Final = 5.0
CONTROLLER_MARK: Final = "enrichctl"
POOL_TRIES: Final = 3


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def process_alive(pid: Any) -> bool | None:
    """Whether that process still is the controller; None when it cannot be told.
    A reused process id is not mistaken for it."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        found = subprocess.run(
            ["/bin/ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not found.stdout.strip():
        return False
    return CONTROLLER_MARK in found.stdout


def process_figures(pid: Any) -> dict[str, Any] | None:
    """Memory and CPU time of the controller, as the system reports them."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        found = subprocess.run(
            ["/bin/ps", "-o", "rss=,time=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return None
    if len(found) != 2 or not found[0].isdigit():
        return None
    return {"memory": int(found[0]) * 1024, "cpu_time": found[1]}


async def _count(session: AsyncSession, query: Any) -> int:
    return int(await session.scalar(query) or 0)


async def wallet_facts(session: AsyncSession, now: datetime) -> dict[str, Any]:
    markets, state = t.discovery_markets, t.enrichment_state
    trade = await session.scalar(select(func.max(t.trades.c.event_time)))
    writes = [
        await session.scalar(select(func.max(column)))
        for column in (t.trades.c.imported_at, markets.c.updated_at, state.c.heartbeat_at)
    ]
    day = now - timedelta(hours=24)
    facts: dict[str, Any] = {
        "last_trade": trade,
        "last_write": max((utc(w) for w in writes if w is not None), default=None),
        "trades_day": await _count(
            session,
            select(func.count()).select_from(t.trades).where(t.trades.c.imported_at >= day),
        ),
        "wallets_day": await _count(
            session,
            select(func.count())
            .select_from(t.wallet_activity)
            .where(t.wallet_activity.c.first_known_at >= day),
        ),
        "last_wallet": await session.scalar(select(func.max(t.wallet_activity.c.first_known_at))),
        "last_enriched": await session.scalar(
            select(func.max(t.enrichment_items.c.updated_at)).where(
                t.enrichment_items.c.state == "DONE"
            )
        ),
        "cycles": {},
    }
    if session.get_bind().dialect.name == "postgresql":
        facts["bytes"] = await session.scalar(
            select(func.pg_database_size(func.current_database()))
        )
    if await exits.available(session):
        ms, mp = t.market_states, t.market_pools
        facts["pools"] = {
            "verified": await _count(
                session, select(func.count()).select_from(mp).where(mp.c.status == pools.VERIFIED)
            ),
            # Tried and still not read, of the last day's migrations.
            "unread": await _count(
                session,
                select(func.count())
                .select_from(mp)
                .where(
                    mp.c.status == pools.UNKNOWN,
                    mp.c.attempts >= POOL_TRIES,
                    mp.c.migration_known_at >= day,
                ),
            ),
            "last_state": await session.scalar(
                select(func.max(ms.c.known_at)).where(ms.c.venue == store.AMM)
            ),
        }
    facts["cycles"], active = await _cycles(session)
    facts |= await _validations(session, now, active)
    return facts


async def _last_failed(session: AsyncSession, runs: Table) -> bool:
    state = await session.scalar(
        select(runs.c.state)
        .where(runs.c.finished_at.is_not(None))
        .order_by(runs.c.finished_at.desc())
        .limit(1)
    )
    return state == "FAILED"


async def _cycles(session: AsyncSession) -> tuple[dict[str, Any], dict[str, bool]]:
    wa, ar = t.wallet_analytics, t.analytics_runs
    rm, rr, em = t.research_mints, t.research_runs, t.exit_mints
    found = await session.scalar(
        select(t.analytics_state.c.value).where(t.analytics_state.c.key == analytics.ACTIVATION_KEY)
    )
    first = dict(found or {})
    second = dict(await runner.get_state(session, research.ACTIVATION_KEY) or {})
    cycles = {
        "analytics": {
            "enabled": bool(first.get("enabled")),
            "interval": dict(first.get("terms") or {}).get("interval_seconds"),
            "last": await session.scalar(select(func.max(ar.c.finished_at))),
            "broken": await _last_failed(session, ar),
            "pending": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.stale.is_(True))
            ),
            "failed": await _count(
                session, select(func.count()).select_from(wa).where(wa.c.error.is_not(None))
            ),
        },
        "research": {
            "enabled": bool(second.get("enabled")),
            "interval": dict(second.get("terms") or {}).get("interval_seconds"),
            "last": await session.scalar(select(func.max(rr.c.finished_at))),
            "broken": await _last_failed(session, rr),
            "pending": await _count(
                session, select(func.count()).select_from(rm).where(rm.c.stale.is_(True))
            ),
            "failed": await _count(
                session, select(func.count()).select_from(rm).where(rm.c.error.is_not(None))
            ),
        },
        "exits": {"enabled": False},
    }
    active = {k: bool(v["enabled"]) for k, v in cycles.items()}
    if await exits.available(session):
        protocol = await runner.protocol_row(session, exit_rules.PROTOCOL)
        last = await runner.get_state(session, exits.LAST_RUN) or {}
        active["exits"] = protocol is not None and active["research"]
        cycles["exits"] = {
            "enabled": active["exits"],
            "interval": cycles["research"]["interval"],
            "last": last.get("started_at"),
            "broken": last.get("state") == "FAILED",
            "pending": await _count(
                session, select(func.count()).select_from(em).where(em.c.stale.is_(True))
            ),
            "failed": await _count(
                session, select(func.count()).select_from(em).where(em.c.error.is_not(None))
            ),
        }
    return cycles, active


async def _validations(
    session: AsyncSession, now: datetime, active: Mapping[str, bool]
) -> dict[str, Any]:
    """Every forward check that is still open, with the moment it is due."""
    due: list[datetime] = []
    done: list[datetime] = []
    rv, vr, rs = t.research_validation, t.validation_results, t.rank_snapshots
    protocols = {
        research_rules.PROTOCOL: active["research"],
        exit_rules.PROTOCOL: active["exits"],
    }
    results = {
        (r.protocol, r.horizon_hours): utc(r.evaluated_at)
        for r in (
            await session.execute(select(rv.c.protocol, rv.c.horizon_hours, rv.c.evaluated_at))
        ).all()
    }
    done += results.values()
    for key, on in protocols.items():
        row = await runner.protocol_row(session, key)
        if row is None or not on:
            continue
        due += [
            utc(row.cutoff_at) + timedelta(hours=h, seconds=research_rules.SETTLE_SECONDS)
            for h in research_rules.HORIZONS_HOURS
            if (key, h) not in results
        ]
    if active["analytics"]:
        known = {
            (r.snapshot_id, r.horizon_hours): utc(r.evaluated_at)
            for r in (
                await session.execute(
                    select(vr.c.snapshot_id, vr.c.horizon_hours, vr.c.evaluated_at)
                )
            ).all()
        }
        done += known.values()
        snapshots = await session.execute(
            select(rs.c.snapshot_id, rs.c.taken_at).where(rs.c.is_fixture.is_(False))
        )
        due += [
            utc(row.taken_at) + timedelta(hours=h) + wallet_validation.SETTLE
            for row in snapshots.all()
            for h in wallet_validation.HORIZONS_HOURS
            if (row.snapshot_id, h) not in known
        ]
    return {
        "validation_due": sorted(d for d in due if d <= now),
        "validation_next": min((d for d in due if d > now), default=None),
        "validation_last": max(done, default=None),
    }


async def budget_facts(session: AsyncSession, now: datetime) -> dict[str, Any]:
    periods, counters = b.billing_periods, b.counters
    ends = await session.scalar(
        select(func.max(periods.c.ends_at)).where(
            periods.c.starts_at <= now, periods.c.ends_at > now
        )
    )
    following = await _count(
        session, select(func.count()).select_from(periods).where(periods.c.starts_at > now)
    )
    row = (
        await session.execute(
            select(counters.c.reserved_used, counters.c.reserved_limit)
            .where(counters.c.kind == "DAY", counters.c.key == now.date().isoformat())
            .limit(1)
        )
    ).first()
    return {
        "period_ends": ends,
        "renewal": following > 0,
        "day_used": 0 if row is None else int(row.reserved_used),
        "day_limit": None if row is None else row.reserved_limit,
    }


async def _database(
    url: str | None, read: Callable[[AsyncSession, datetime], Awaitable[dict[str, Any]]],
    now: datetime,
) -> tuple[dict[str, Any] | None, str | None]:  # fmt: skip
    if not url:
        return None, "NOT_CONFIGURED"
    engine = None
    try:
        engine = create_engine(url, pool_timeout=CONNECT_SECONDS, connect_timeout=CONNECT_SECONDS)
        read_only(engine)
        async with asyncio.timeout(DB_SECONDS):
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                return await read(session, now), None
    except TimeoutError:
        return None, "TIMEOUT"
    except Exception as error:  # noqa: BLE001 - only the kind is kept, never the text
        return None, f"UNREACHABLE:{type(error).__name__}"[:60]
    finally:
        if engine is not None:
            await engine.dispose()


async def collect(
    directory: Path,
    *,
    now: datetime,
    wallet_url: str | None,
    budget_url: str | None,
    alive: Callable[[Any], bool | None] = process_alive,
    disk: Callable[[Path], int | None] | None = None,
) -> Readings:
    """`directory` is the series' state directory (status.json and its files)."""
    status = read_json(directory / "status.json")
    hold = directory / "HOLD"
    wallet, budget = await asyncio.gather(
        _database(wallet_url, wallet_facts, now), _database(budget_url, budget_facts, now)
    )
    if budget[0] is not None and status is not None:
        # The approved renewal rule registers the next period by itself.
        billing = dict(dict(status.get("detail") or {}).get("billing") or {})
        budget[0]["renewal"] = budget[0]["renewal"] or billing.get("policy") == "IN_FORCE"
    return Readings(
        now=now,
        status=status,
        supervisor=read_json(directory / "supervisor.json"),
        process_alive=None if status is None else alive(status.get("pid")),
        process=None if status is None else process_figures(status.get("pid")),
        hold=hold.read_text(encoding="utf-8")[:80] or "HOLD" if hold.exists() else None,
        stop_file=(directory / "STOP").exists(),
        wallet_db=wallet[0],
        wallet_db_error=wallet[1],
        budget_db=budget[0],
        budget_db_error=budget[1],
        disk_free=(disk or free_space)(directory),
    )


def free_space(path: Path) -> int | None:
    try:
        return shutil.disk_usage(path if path.exists() else Path(os.sep)).free
    except OSError:
        return None


__all__ = ["budget_facts", "collect", "moment", "process_alive", "read_json", "wallet_facts"]
