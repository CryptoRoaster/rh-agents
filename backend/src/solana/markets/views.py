"""What the dashboard reads: stored evaluations and their evidence. Reads only.

No view computes an evaluation, starts a run or asks a provider. What ages by
itself (a security PASS, a heartbeat, the evaluation) is judged against the
moment of the request, so an old green never stays green on the screen.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import and_, case, false, func, null, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import (
    activity,
    classes,
    hypotheses,
    integration,
    measure,
    money,
    operate,
    persistence,
    register,
    risk,
    rules,
    runner,
    score,
    segments,
    service,
    stages,
    storage,
    storagectl,
    store,
)
from src.solana.markets import sql as m
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets import sql as t
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.history import utc

MAP_LIMIT: Final = 400
MAX_WATCHLIST: Final = 200
WALLET_ROWS: Final = 100
CAPTURE_HEARTBEAT: Final = timedelta(seconds=180)
CAPTURE_SILENT: Final = timedelta(minutes=10)
MIN_TOP_SCORE: Final = 40.0
PERIODS: Final[dict[str, tuple[timedelta, timedelta]]] = {
    "1h": (timedelta(hours=1), rules.STEP),
    "6h": (timedelta(hours=6), rules.STEP),
    "24h": (timedelta(hours=24), rules.STEP),
    "7d": (timedelta(days=7), timedelta(hours=1)),
    "30d": (timedelta(days=30), timedelta(hours=6)),
}
k = m.markets.c

QUICK: Final[dict[str, Any]] = {
    "all": None,
    "older_liquid": k.older_liquid.is_(True),
    "steady": k.steady.is_(True),
    "persistent": k.persistent.is_(True),
    "established": k.established.is_(True),
    "volume_spike": k.volume_spike.is_(True),
    "rediscovered": k.rediscovered.is_(True),
    "sample": k.in_sample.is_(True),
}
SORTS: Final[dict[str, Any]] = {
    "score": k.score,
    "symbol": func.lower(k.symbol),
    "age": k.token_created_at,  # reversed below: the older the token, the smaller the date
    "liquidity": k.liquidity_usd,
    "liquidity_quote": k.liquidity_quote,
    # As the table shows them: where the last hour was not observed, the last observed one.
    "volume_1h": func.coalesce(k.volume_1h, k.seen_volume),
    "volume_24h": k.volume_24h,
    "change": func.coalesce(k.price_change_1h, k.seen_change),
    "active_1h": case(
        (k.unknown_1h < rules.STEPS_PER_HOUR, k.active_1h),
        (k.seen_unknown < rules.STEPS_PER_HOUR, k.seen_active),
        else_=None,
    ),
    "active_24h": k.active_24h,
    "seen_active": k.seen_active,
    "wallets": k.observed_wallets,
    "observed": k.last_observed_at,
    "security": k.security_at,
}
QUOTE_FLOORS: Final = {"sol1": 1, "sol10": 10, "sol50": 50, "sol100": 100}
VOLUME_FLOORS: Final = {"v10k": 10_000, "v50k": 50_000, "v250k": 250_000}
ACTIVITY_1H: Final = {
    "a10": k.active_1h >= 10,
    "a6": k.active_1h >= 6,
    "a1": k.active_1h >= 1,
    "s10": k.seen_active >= 10,
    "s6": k.seen_active >= 6,
    "unknown": or_(k.active_1h.is_(None), k.unknown_1h == rules.STEPS_PER_HOUR),
}
ACTIVITY_24H: Final = {
    "a20": k.active_24h >= 20,
    "a12": k.active_24h >= 12,
    "a1": k.active_24h >= 1,
}
ACTIVITY_7D: Final = {"a6": k.active_7d >= 6, "a3": k.active_7d >= 3, "a1": k.active_7d >= 1}
PRIORITY: Final = {
    "high": k.score >= 60,
    "medium": and_(k.score >= 30, k.score < 60),
    "low": k.score < 30,
}
WALLETS: Final = {"w1": k.observed_wallets >= 1, "w3": k.observed_wallets >= 3}
CHECKS: Final = {
    "PASSED": "Bestanden",
    "EXPIRED": "Abgelaufen",
    "OPEN": "Offen",
    "WARNING": "Warnung",
}


@dataclass(frozen=True)
class Filter:
    """One screener request. Unknown words are refused, never ignored."""

    q: str = ""
    quick: str = "all"
    scope: str = "observed"
    age: str = "all"
    liquidity: str = "all"
    volume: str = "all"
    activity_1h: str = "all"
    activity_24h: str = "all"
    activity_7d: str = "all"
    venue: str = "all"
    check: str = "all"
    priority: str = "all"
    wallets: str = "all"
    quality: str = "all"
    stage: str = "all"
    wallet: str = ""
    mints: tuple[str, ...] | None = None  # the browser's own watchlist

    def __post_init__(self) -> None:
        choices: dict[str, Sequence[str]] = {
            "quick": tuple(QUICK),
            "scope": ("observed", "all"),
            "age": (*(b[0] for b in rules.AGE_BANDS), "ge24h", "ge7d", "unknown"),
            "liquidity": (
                *(b[0] for b in rules.LIQUIDITY_BANDS),
                "ge100k",
                "ge250k",
                *QUOTE_FLOORS,
                "unknown",
            ),
            "volume": (*VOLUME_FLOORS, *QUOTE_FLOORS, "unknown"),
            "activity_1h": tuple(ACTIVITY_1H),
            "activity_24h": tuple(ACTIVITY_24H),
            "activity_7d": tuple(ACTIVITY_7D),
            "venue": ("CURVE", "PUMP_AMM", "OTHER"),
            "check": tuple(CHECKS),
            "priority": tuple(PRIORITY),
            "wallets": tuple(WALLETS),
            "quality": ("GOOD", "PARTIAL", "THIN", "NONE"),
            "stage": tuple(stages.STAGES),
        }
        for name, allowed in choices.items():
            value = getattr(self, name)
            if value != "all" and value not in allowed:
                raise ValueError(f"unknown {name}")
        if self.mints is not None and len(self.mints) > MAX_WATCHLIST:
            raise ValueError("too many mints")


def _check(now: datetime) -> dict[str, Any]:
    limit = now - timedelta(seconds=rules.SECURITY_MAX_AGE)
    warning = or_(k.security_verdict == "FAIL", k.risk_level == risk.STRONG)
    calm = and_(
        or_(k.security_verdict.is_(None), k.security_verdict != "FAIL"),
        or_(k.risk_level.is_(None), k.risk_level != risk.STRONG),
    )
    passed = k.security_verdict == "PASS"
    return {
        "WARNING": warning,
        "PASSED": and_(calm, passed, k.security_at >= limit, k.security_at <= now),
        "EXPIRED": and_(calm, passed, k.security_at < limit),
        "OPEN": and_(calm, or_(k.security_verdict.is_(None), k.security_verdict != "PASS")),
    }


def check_of(row: Any, now: datetime) -> str:
    """The same rule for one row that `_check` gives the database."""
    if row.security_verdict == "FAIL" or row.risk_level == risk.STRONG:
        return "WARNING"
    status = runner.current_security(row, now)
    if status["valid"]:
        return "PASSED"
    return "EXPIRED" if status["reason"] == "EXPIRED" else "OPEN"


def _age(value: str, now: datetime) -> Any:
    if value == "unknown":
        return k.token_created_at.is_(None)
    if value in ("ge24h", "ge7d"):
        seconds = rules.DAY if value == "ge24h" else 7 * rules.DAY
        return k.token_created_at <= now - timedelta(seconds=seconds)
    _, low, high = next(b for b in rules.AGE_BANDS if b[0] == value)
    found = [k.token_created_at <= now - timedelta(seconds=low)]
    if high is not None:
        found.append(k.token_created_at > now - timedelta(seconds=high))
    return and_(*found)


def _liquidity(value: str) -> Any:
    if value == "unknown":
        return k.liquidity_usd.is_(None)
    if value in QUOTE_FLOORS:
        # Only what is known to be SOL: other quote assets are another unit.
        return and_(k.liquidity_quote >= QUOTE_FLOORS[value], k.quote_mint == WRAPPED_SOL_MINT)
    if value in ("ge100k", "ge250k"):
        return k.liquidity_usd >= (100_000 if value == "ge100k" else 250_000)
    _, low, high = next(b for b in rules.LIQUIDITY_BANDS if b[0] == value)
    found = [k.liquidity_usd >= low]
    if high is not None:
        found.append(k.liquidity_usd < high)
    return and_(*found)


def _volume(value: str) -> Any:
    if value == "unknown":
        return and_(k.volume_1h.is_(None), k.volume_1h_usd.is_(None))
    if value in QUOTE_FLOORS:
        return and_(k.volume_1h >= QUOTE_FLOORS[value], k.quote_mint == WRAPPED_SOL_MINT)
    return k.volume_1h_usd >= VOLUME_FLOORS[value]


def _escaped(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def conditions(query: Filter, now: datetime) -> list[Any]:
    found: list[Any] = [k.chain == rules.CHAIN]
    text = query.q.strip()
    if text:
        like = f"%{_escaped(text.lower())}%"
        found.append(
            or_(
                func.lower(k.symbol).like(like, escape="\\"),
                func.lower(k.name).like(like, escape="\\"),
                k.mint.startswith(text, autoescape=True),
                k.pool.startswith(text, autoescape=True),
                k.mint.in_(
                    select(m.pools.c.mint).where(m.pools.c.pool.startswith(text, autoescape=True))
                ),
            )
        )
    elif query.scope == "observed" and query.mints is None and not query.wallet:
        found.append(k.stage != "INDEXED")
    quick = QUICK[query.quick]
    if quick is not None:
        found.append(quick)
    if query.mints is not None:
        found.append(k.mint.in_(query.mints) if query.mints else false())
    if query.wallet:
        found.append(
            k.mint.in_(
                select(t.trades.c.mint).where(
                    t.trades.c.chain == rules.CHAIN, t.trades.c.wallet == query.wallet
                )
            )
        )
    if query.age != "all":
        found.append(_age(query.age, now))
    if query.liquidity != "all":
        found.append(_liquidity(query.liquidity))
    if query.volume != "all":
        found.append(_volume(query.volume))
    for name, table in (
        ("activity_1h", ACTIVITY_1H),
        ("activity_24h", ACTIVITY_24H),
        ("activity_7d", ACTIVITY_7D),
        ("priority", PRIORITY),
        ("wallets", WALLETS),
    ):
        value = getattr(query, name)
        if value != "all":
            found.append(table[value])
    if query.venue == "OTHER":
        found.append(or_(k.venue.is_(None), k.venue.not_in(("CURVE", "PUMP_AMM"))))
    elif query.venue != "all":
        found.append(k.venue == query.venue)
    if query.check != "all":
        found.append(_check(now)[query.check])
    if query.quality != "all":
        found.append(
            or_(k.data_quality.is_(None), k.data_quality == "NONE")
            if query.quality == "NONE"
            else k.data_quality == query.quality
        )
    if query.stage != "all":
        found.append(k.stage == query.stage)
    return found


def _iso(value: Any) -> str | None:
    return None if value is None else utc(value).isoformat()


def _seconds(value: Any, now: datetime) -> int | None:
    return None if value is None else round((now - utc(value)).total_seconds())


LIST_COLUMNS: Final = tuple(c for c in m.markets.c if c.name not in ("detail", "digest"))


def row_of(r: Any, now: datetime) -> dict[str, Any]:
    quote = money.QUOTES.get(r.quote_mint or "")
    return {
        "mint": r.mint,
        "symbol": r.symbol,
        "name": r.name,
        "identity_basis": r.identity_basis,
        "venue": r.venue,
        "pool": r.pool,
        "pools": r.pools,
        "quote": None if quote is None else quote[0],
        "origin": r.origin,
        "in_sample": r.in_sample,
        "token_age_seconds": _seconds(r.token_created_at, now),
        "token_age_basis": r.token_created_basis,
        "age_band": rules.band(_seconds(r.token_created_at, now), rules.AGE_BANDS),
        "pool_age_seconds": _seconds(r.pool_created_at, now),
        "known_for_seconds": _seconds(r.first_seen_at, now),
        "last_observed_at": _iso(r.last_observed_at),
        "last_trade_at": _iso(r.last_trade_at),
        "evaluated_at": _iso(r.evaluated_at),
        "liquidity_usd": r.liquidity_usd,
        "liquidity_quote": r.liquidity_quote,
        "liquidity_at": _iso(r.liquidity_at),
        "liquidity_reason": r.liquidity_reason,
        "price_quote": r.price_quote,
        "price_usd": r.price_usd,
        "price_at": _iso(r.price_at),
        "price_change_1h": r.price_change_1h,
        "volume_1h": r.volume_1h,
        "volume_1h_usd": r.volume_1h_usd,
        "volume_1h_complete": r.volume_1h_complete,
        "volume_24h": r.volume_24h,
        "volume_24h_usd": r.volume_24h_usd,
        "volume_24h_complete": r.volume_24h_complete,
        "active_1h": r.active_1h,
        "unknown_1h": r.unknown_1h,
        "active_24h": r.active_24h,
        "unknown_24h": r.unknown_24h,
        "active_7d": r.active_7d,
        "unknown_7d": r.unknown_7d,
        "seen_end": _iso(r.seen_end),
        "seen_active": r.seen_active,
        "seen_unknown": r.seen_unknown,
        "seen_volume": r.seen_volume,
        "seen_change": r.seen_change,
        "traders_1h": r.traders_1h,
        "traders_24h": r.traders_24h,
        "observed_wallets": r.observed_wallets,
        "observed_independent": r.observed_independent,
        "check": check_of(r, now),
        "security_at": _iso(r.security_at),
        "risk_level": r.risk_level,
        "score": r.score,
        "score_possible": r.score_possible,
        "data_quality": r.data_quality,
        "evaluability": r.evaluability,
        "observation_need": r.observation_need,
        "classes": {
            "OLDER_LIQUID": r.older_liquid,
            "STEADY": r.steady,
            "STEADY_STRICT": r.steady_strict,
            "PERSISTENT": r.persistent,
            "ESTABLISHED": r.established,
            "VOLUME_SPIKE": r.volume_spike,
            "REDISCOVERED": r.rediscovered,
        },
        "pattern": r.pattern,
        "stage": r.stage,
        "stage_reason": r.stage_reason,
        "spark": r.spark,
    }


async def ready(session: AsyncSession) -> dict[str, Any] | None:
    """None when the schema is there; otherwise why nothing can be shown."""
    version = await persistence.schema_version(await session.connection())
    if version is None:
        return {"available": False, "reason": "MARKET_SCHEMA_MISSING"}
    if version != len(persistence.MIGRATIONS):
        return {"available": False, "reason": "MARKET_SCHEMA_OTHER_VERSION", "schema": version}
    return None


async def screener(
    sessions: async_sessionmaker[AsyncSession],
    query: Filter,
    *,
    now: datetime,
    sort: str = "score",
    descending: bool = True,
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    if sort not in SORTS:
        raise ValueError("unknown sort")
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        where = conditions(query, now)
        column = SORTS[sort]
        down = descending if sort != "age" else not descending
        total = (
            await session.execute(select(func.count()).select_from(m.markets).where(*where))
        ).scalar_one()
        rows = await session.execute(
            select(*LIST_COLUMNS)
            .where(*where)
            .order_by((column.desc() if down else column.asc()).nulls_last(), k.mint)
            .offset(offset)
            .limit(limit)
        )
        return {
            "available": True,
            "now": now.isoformat(),
            "total": int(total),
            "offset": offset,
            "limit": limit,
            "sort": sort,
            "order": "desc" if descending else "asc",
            "items": [row_of(r, now) for r in rows],
        }


async def market_map(
    sessions: async_sessionmaker[AsyncSession],
    query: Filter,
    *,
    now: datetime,
    unit: str = "usd",
    basis: str = "now",
) -> dict[str, Any]:
    """Markets with both coordinates; the others are counted, never drawn at zero."""
    if unit not in ("usd", "sol") or basis not in ("now", "seen"):
        raise ValueError("unknown unit or basis")
    x = k.liquidity_usd if unit == "usd" else k.liquidity_quote
    y = k.active_1h if basis == "now" else k.seen_active
    size = {
        ("usd", "now"): k.volume_1h_usd,
        ("sol", "now"): k.volume_1h,
        ("sol", "seen"): k.seen_volume,
        ("usd", "seen"): null(),  # that hour has no dollar value of its own
    }[(unit, basis)]
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        where = conditions(query, now)
        placed = [x.is_not(None), x > 0, y.is_not(None)]
        if unit == "sol":
            placed.append(k.quote_mint == WRAPPED_SOL_MINT)
        if basis == "now":
            # Twelve unobserved intervals are no height of zero.
            placed.append(k.unknown_1h < rules.STEPS_PER_HOUR)
        else:
            placed.append(k.seen_unknown < rules.STEPS_PER_HOUR)
        total = int(
            (
                await session.execute(select(func.count()).select_from(m.markets).where(*where))
            ).scalar_one()
        )
        with_position = int(
            (
                await session.execute(
                    select(func.count()).select_from(m.markets).where(*where, *placed)
                )
            ).scalar_one()
        )
        rows = await session.execute(
            select(*LIST_COLUMNS, x.label("x"), y.label("y"), size.label("size"))
            .where(*where, *placed)
            .order_by(x.desc(), k.mint)
            .limit(MAP_LIMIT)
        )
        points = [
            {
                "mint": r.mint,
                "symbol": r.symbol,
                "name": r.name,
                "x": float(r.x),
                "y": int(r.y),
                "unknown": r.unknown_1h if basis == "now" else r.seen_unknown,
                "size": None if r.size is None else float(r.size),
                "age_band": rules.band(_seconds(r.token_created_at, now), rules.AGE_BANDS),
                "check": check_of(r, now),
                "score": r.score,
                "at": _iso(r.evaluated_at if basis == "now" else r.seen_end),
                "liquidity_at": _iso(r.liquidity_at),
            }
            for r in rows
        ]
    return {
        "available": True,
        "now": now.isoformat(),
        "unit": unit,
        "basis": basis,
        "total": total,
        "with_position": with_position,
        "without_position": total - with_position,
        "shown": len(points),
        "target": {"liquidity": rules.OLDER_MIN_LIQUIDITY, "steps": rules.STEADY_MIN_STEPS}
        if unit == "usd"
        else None,
        "points": points,
    }


# ------------------------------------------------------------------------------- status


CAPTURE_STATES: Final[dict[str, str]] = {
    "ACTIVE": "Datenerfassung aktiv",
    "BUDGET_PAUSE": "Planmäßige Budgetpause der Marktbeobachtung",
    "NOT_APPROVED": "Marktbeobachtung nicht freigegeben",
    "SOURCE_UNAVAILABLE": "Datenquelle nicht erreichbar",
    "RECOVERING": "Verbindung wird wiederhergestellt",
    "NO_MARKET": "Kein Markt zur Beobachtung bereit",
    "SILENT": "Verbunden, aber keine neuen Daten",
    "NO_HEARTBEAT": "Kein Lebenszeichen der Datenerfassung",
    "UNKNOWN": "Zustand der Datenerfassung unbekannt",
}


def capture_state(
    *, heartbeat: datetime | None, discovery: Mapping[str, Any] | None, now: datetime
) -> str:
    """What the capture really does. A living process alone is not "active"."""
    if heartbeat is None:
        return "UNKNOWN"
    if now - heartbeat > CAPTURE_HEARTBEAT:
        return "NO_HEARTBEAT"
    if not discovery:
        return "NOT_APPROVED"
    state, reason = str(discovery.get("state")), str(discovery.get("reason") or "")
    if state == "WAITING_FOR_BUDGET":
        return "NOT_APPROVED" if "APPROVAL" in reason or "NOT_ENABLED" in reason else "BUDGET_PAUSE"
    if state == "RECONNECTING":
        refused = "HANDSHAKE" in reason or "CONNECT_FAILED" in reason
        return "SOURCE_UNAVAILABLE" if refused else "RECOVERING"
    if state == "IDLE":
        return "NO_MARKET"
    if state != "WATCHING":
        return "UNKNOWN"
    seen = [
        utc(datetime.fromisoformat(value))
        for value in (discovery.get("last_trade_at"), discovery.get("last_launch_at"))
        if value
    ]
    return "ACTIVE" if seen and now - max(seen) <= CAPTURE_SILENT else "SILENT"


async def capture(session: AsyncSession, now: datetime) -> dict[str, Any]:
    es = t.enrichment_state
    row = (await session.execute(select(es).order_by(es.c.updated_at.desc()).limit(1))).first()
    if row is None:
        return {"state": "UNKNOWN", "text": CAPTURE_STATES["UNKNOWN"]}
    detail = dict(row.detail or {})
    discovery = detail.get("discovery")
    discovery = discovery if isinstance(discovery, dict) else None
    heartbeat = None if row.heartbeat_at is None else utc(row.heartbeat_at)
    state = capture_state(heartbeat=heartbeat, discovery=discovery, now=now)
    dd = t.discovery_days
    today = (
        await session.execute(
            select(dd).where(dd.c.day == now.date(), dd.c.source == "HELIUS_LOGS")
        )
    ).first()
    ended = (await session.execute(select(func.max(t.market_watches.c.ended_at)))).scalar()
    budget = detail.get("budget") or {}
    return {
        "state": state,
        "text": CAPTURE_STATES[state],
        "heartbeat_at": _iso(heartbeat),
        "discovery": None if discovery is None else discovery.get("state"),
        "reason": None if discovery is None else discovery.get("reason"),
        "launch_feed": None if discovery is None else discovery.get("launch_feed"),
        "last_trade_at": None if discovery is None else discovery.get("last_trade_at"),
        "last_launch_at": None if discovery is None else discovery.get("last_launch_at"),
        "watching": [] if discovery is None else list(discovery.get("watching") or []),
        "slots": 4,
        "last_watch_ended_at": _iso(ended),
        "enrichment": row.state,
        "enrichment_reason": row.reason,
        "today": None
        if today is None
        else {
            "credits_reserved": int(today.credits_reserved),
            "connected_seconds": int(today.connected_seconds),
            "outage_seconds": int(today.outage_seconds),
            "day_seconds": round(
                (now - datetime(now.year, now.month, now.day, tzinfo=UTC)).total_seconds()
            ),
            "trades": int(today.trades_new),
        },
        "budget": {
            "available": budget.get("available"),
            "binding": budget.get("binding"),
            "used_today": budget.get("series_used_today"),
        },
    }


async def _service(session: AsyncSession, now: datetime) -> dict[str, Any]:
    activation = await operate.activation(session)
    memory = dict(await store.get_state(session, service.KEY) or {})
    last = dict(await store.get_state(session, runner.LAST_RUN) or {})
    permitted = operate.state_of(activation, "service")
    beat = memory.get("heartbeat_at")
    state = permitted
    if permitted == "ACTIVE":
        fresh = beat and now - datetime.fromisoformat(beat) <= service.HEARTBEAT_STALE
        state = str(memory.get("state") or "NO_HEARTBEAT") if fresh else "NO_HEARTBEAT"
    at = last.get("at")
    age = None if at is None else round((now - datetime.fromisoformat(at)).total_seconds())
    return {
        "state": state,
        "text": service.STATES.get(state, "Kein Lebenszeichen der Auswertung"),
        "heartbeat_at": beat,
        "last_error": memory.get("last_error"),
        "last_run_at": at,
        "last_run_state": last.get("state"),
        "last_run_failed": last.get("failed"),
        "age_seconds": age,
        "stale": age is None or age > rules.EVALUATION_MAX_AGE,
        "remaining": last.get("remaining"),
        "directory": operate.state_of(activation, "directory"),
    }


TOP_TESTS: Final = (
    ("EVALUATED_NOW", "aktuell bewertet"),
    ("SCORE", f"mindestens {MIN_TOP_SCORE:.0f} Punkte"),
    ("SECURITY", "Sicherheitsprüfung bestanden und nicht abgelaufen"),
    ("RISK", "keine starken Auffälligkeiten"),
    ("QUALITY", "Datenlage ausreichend"),
)


async def top(session: AsyncSession, now: datetime) -> dict[str, Any]:
    """The best markets that pass every test right now. Fewer than three stay fewer."""
    fresh = and_(
        k.chain == rules.CHAIN,
        k.evaluated_at >= now - timedelta(seconds=rules.EVALUATION_MAX_AGE),
        k.evaluated_at <= now,
    )
    checks = {
        "SCORE": k.score >= MIN_TOP_SCORE,
        "SECURITY": and_(
            k.security_verdict == "PASS",
            k.security_at >= now - timedelta(seconds=rules.SECURITY_MAX_AGE),
            k.security_at <= now,
        ),
        "RISK": k.risk_level.in_((risk.NONE, risk.HINT)),
        "QUALITY": k.data_quality.in_(("GOOD", "PARTIAL")),
    }
    counts = (
        await session.execute(
            select(
                func.count().label("EVALUATED_NOW"),
                *(
                    func.coalesce(func.sum(case((test, 1), else_=0)), 0).label(name)
                    for name, test in checks.items()
                ),
            ).where(fresh)
        )
    ).one()
    rows = await session.execute(
        select(*LIST_COLUMNS)
        .where(fresh, *checks.values())
        .order_by(k.score.desc(), k.mint)
        .limit(rules.TOP_COUNT)
    )
    found = [row_of(r, now) for r in rows]
    passed = dict(counts._mapping)
    return {
        "items": found,
        "tests": [
            {"key": key, "text": text, "markets": int(passed[key])} for key, text in TOP_TESTS
        ],
        "complete": len(found) == rules.TOP_COUNT,
    }


async def overview(sessions: async_sessionmaker[AsyncSession], *, now: datetime) -> dict[str, Any]:
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return {**missing, "capture": await capture(session, now)}
        summary = dict(await store.get_state(session, runner.SUMMARY) or {})
        sources = [
            {
                "key": r.source_key,
                "name": r.name,
                "kind": r.kind,
                "enabled": r.enabled,
                "last_success_at": _iso(r.last_success_at),
                "last_error_at": _iso(r.last_error_at),
                "last_error": r.last_error,
                "requests": int(r.requests),
            }
            for r in await session.execute(select(m.sources).order_by(m.sources.c.source_key))
        ]
        prices = (
            await session.execute(
                select(m.prices.c.at, m.prices.c.source_key)
                .where(m.prices.c.quote_mint == WRAPPED_SOL_MINT)
                .order_by(m.prices.c.at.desc())
                .limit(1)
            )
        ).first()
        return {
            "available": True,
            "now": now.isoformat(),
            "rules": rules.VERSION,
            "summary": summary,
            "top": await top(session, now),
            "capture": await capture(session, now),
            "service": await _service(session, now),
            "sources": sources,
            "price_reference": {
                "at": None if prices is None else _iso(prices.at),
                "source": None if prices is None else prices.source_key,
                "current": prices is not None
                and (now - utc(prices.at)).total_seconds() <= rules.PRICE_MAX_AGE,
            },
            "wallet_notes": await store.get_state(session, integration.KEY),
        }


# ------------------------------------------------------------------------------- one market


async def market(
    sessions: async_sessionmaker[AsyncSession], mint: str, *, now: datetime
) -> dict[str, Any] | None:
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        r = (
            await session.execute(select(m.markets).where(k.chain == rules.CHAIN, k.mint == mint))
        ).first()
        if r is None:
            return None
        detail = dict(r.detail or {})
        pools = [
            {
                "pool": p.pool,
                "venue": p.venue,
                "quote": p.quote_symbol,
                "created_at": _iso(p.created_at),
                "created_basis": p.created_basis,
                "status": p.status,
                "liquidity_usd": p.liquidity_usd,
                "liquidity_at": _iso(p.liquidity_at),
                "source": p.source_key,
            }
            for p in await session.execute(
                select(m.pools)
                .where(m.pools.c.chain == rules.CHAIN, m.pools.c.mint == mint)
                .order_by(m.pools.c.liquidity_usd.desc().nulls_last(), m.pools.c.pool)
                .limit(50)
            )
        ]
        sh, de = m.score_history.c, m.decisions.c
        history = [
            {
                "as_of": _iso(h.as_of),
                "confirmed_at": _iso(h.confirmed_at),
                "score": h.score,
                "possible": h.possible,
                "security": h.security_status,
                "risk": h.risk_level,
                "rules": h.rules_version,
            }
            for h in await session.execute(
                select(m.score_history)
                .where(sh.chain == rules.CHAIN, sh.mint == mint)
                .order_by(sh.as_of.desc())
                .limit(200)
            )
        ]
        decisions = [
            {
                "at": _iso(d.as_of),
                "kind": d.kind,
                "before": d.before,
                "after": d.after,
                "reason": d.reason,
                "text": stages.REASONS.get(d.reason, d.reason),
            }
            for d in await session.execute(
                select(m.decisions)
                .where(de.chain == rules.CHAIN, de.mint == mint)
                .order_by(de.as_of.desc(), de.decision_key)
                .limit(50)
            )
        ]
        return {
            "available": True,
            "now": now.isoformat(),
            "market": row_of(r, now),
            "times": {
                "token_created_at": _iso(r.token_created_at),
                "token_created_basis": r.token_created_basis,
                "pool_created_at": _iso(r.pool_created_at),
                "pool_created_basis": r.pool_created_basis,
                "migrated_at": _iso(r.migrated_at),
                "first_seen_at": _iso(r.first_seen_at),
                "last_observed_at": _iso(r.last_observed_at),
                "stage_since": _iso(r.stage_since),
            },
            "creator": None
            if r.creator is None
            else {
                "address": r.creator,
                "basis": r.creator_basis,
                "markets": int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(m.markets)
                            .where(k.chain == rules.CHAIN, k.creator == r.creator)
                        )
                    ).scalar_one()
                ),
            },
            "origins": [
                {"key": key, "text": register.ORIGINS.get(key, key), "at": at}
                for key, at in sorted(dict(r.origins).items(), key=lambda i: (i[1], i[0]))
            ],
            "detail": detail,
            "security": runner.current_security(r, now),
            "pools": pools,
            "history": history,
            "decisions": decisions,
            "strategies": await _strategies(session, mint),
        }


async def _strategies(session: AsyncSession, mint: str) -> dict[str, Any]:
    rs = t.research_signals
    protocol = research.PROTOCOL
    variants: dict[str, dict[str, int]] = {}
    for r in await session.execute(
        select(
            rs.c.variant,
            func.count().label("signals"),
            func.count().filter(rs.c.security == "PASS").label("checked"),
            func.count()
            .filter(rs.c.outcomes[("x", "T60", "30", "s")].as_string() == "PRICED")
            .label("priced"),
        )
        .where(
            rs.c.mint == mint,
            rs.c.protocol == protocol,
            rs.c.variant.in_(segments.VARIANTS),
        )
        .group_by(rs.c.variant)
    ):
        variants[r.variant] = {
            "signals": int(r.signals),
            "checked": int(r.checked),
            "priced": int(r.priced),
        }
    names = {s["primary"]: s["name"] for s in research.STRATEGIES.values()}
    return {
        "protocol": protocol,
        "variants": [
            {
                "variant": key,
                "name": names[key],
                **variants.get(key, {"signals": 0, "checked": 0, "priced": 0}),
            }
            for key in segments.VARIANTS
        ],
    }


def _joined(states: Sequence[str]) -> str:
    """A longer step: traded once is traded; silent only when silent throughout."""
    real = [s for s in states if s != "BEFORE_START"]
    if not real:
        return "BEFORE_START"
    if "ACTIVE" in real:
        return "ACTIVE"
    if all(s == "SILENT" for s in real):
        return "SILENT"
    return "UNOBSERVED" if all(s == "UNOBSERVED" for s in real) else "PARTIAL"


async def series(
    sessions: async_sessionmaker[AsyncSession],
    mint: str,
    *,
    now: datetime,
    period: str = "24h",
    anchor: str = "now",
) -> dict[str, Any] | None:
    """The stored 5-minute intervals of a market; a gap stays a gap."""
    if period not in PERIODS or anchor not in ("now", "seen"):
        raise ValueError("unknown period or anchor")
    length, step = PERIODS[period]
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        r = (
            await session.execute(
                select(k.token_created_at, k.seen_end).where(k.chain == rules.CHAIN, k.mint == mint)
            )
        ).first()
        if r is None:
            return None
        end = activity.floor(now)
        if anchor == "seen" and r.seen_end is not None:
            end = min(end, utc(r.seen_end))
        if step > rules.STEP:
            width = step.total_seconds()
            end = datetime.fromtimestamp(-(-end.timestamp() // width) * width, UTC)
        start = end - length
        table = m.intervals.c
        known = {
            utc(i.start): i
            for i in await session.execute(
                select(m.intervals).where(
                    table.chain == rules.CHAIN,
                    table.mint == mint,
                    table.start >= start,
                    table.start < end,
                )
            )
        }
    created = None if r.token_created_at is None else utc(r.token_created_at)
    points = []
    tally: dict[str, int] = defaultdict(int)
    at = start
    while at < end:
        items: list[Any] = []
        found: list[str] = []
        inner = at
        while inner < at + step:
            row = known.get(inner)
            if row is not None:
                items.append(row)
                found.append(str(row.state))
            elif created is not None and inner + rules.STEP <= created:
                found.append("BEFORE_START")
            elif inner < now:
                found.append("UNOBSERVED")
            inner += rules.STEP
        state = _joined(found)
        tally[state] += 1
        priced = [i for i in items if i.close is not None]
        in_usd = [i for i in items if i.close_usd is not None]
        volume_usd = [i.volume_usd for i in items if i.volume_usd is not None]
        volume = sum(i.volume for i in items)
        whole = bool(items) and len(items) == len(found) and all(i.volume_complete for i in items)
        liquid = [i.liquidity for i in items if i.liquidity is not None]
        points.append(
            {
                "at": at.isoformat(),
                "state": state,
                "active_steps": sum(1 for s in found if s == "ACTIVE"),
                "steps": len(found),
                "trades": sum(i.trades for i in items),
                "changes": sum(i.changes for i in items),
                "buys": sum(i.buys for i in items),
                "sells": sum(i.sells for i in items),
                "volume": volume if volume or whole else None,
                "volume_complete": whole,
                "volume_usd": sum(volume_usd) if volume_usd else None,
                "volume_usd_complete": len(items) == len(found)
                and all(i.volume_usd is not None or i.state == "SILENT" for i in items),
                "price": priced[-1].close if priced else None,
                "price_usd": in_usd[-1].close_usd if in_usd else None,
                "liquidity": liquid[-1] if liquid else None,
            }
        )
        at += step
    return {
        "available": True,
        "now": now.isoformat(),
        "period": period,
        "anchor": anchor,
        "step_seconds": round(step.total_seconds()),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "states": dict(tally),
        "points": points,
    }


async def market_wallets(
    sessions: async_sessionmaker[AsyncSession], mint: str, *, now: datetime
) -> dict[str, Any] | None:
    """Who traded here, from the one trade table; what the analytics say about them."""
    tt, wa, an = t.trades.c, t.wallet_activity.c, t.wallet_analytics.c
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        r = (
            await session.execute(
                select(k.creator, k.detail).where(k.chain == rules.CHAIN, k.mint == mint)
            )
        ).first()
        if r is None:
            return None
        where = (tt.chain == rules.CHAIN, tt.mint == mint)
        totals = (
            await session.execute(
                select(
                    func.count(func.distinct(tt.wallet)).label("wallets"),
                    func.count().label("trades"),
                    func.min(tt.event_time).label("first"),
                    func.max(tt.event_time).label("last"),
                ).where(*where)
            )
        ).one()
        watched = case((an.watch_state.in_(rules.OBSERVED_STATES), 1), else_=0)
        rows = (
            await session.execute(
                select(
                    tt.wallet,
                    func.count().label("trades"),
                    func.sum(case((tt.side == "BUY", 1), else_=0)).label("buys"),
                    func.sum(case((tt.side == "SELL", 1), else_=0)).label("sells"),
                    func.min(tt.event_time).label("first"),
                    func.max(tt.event_time).label("last"),
                    func.max(tt.source_key).label("source"),
                    func.max(wa.address_kind).label("kind"),
                    func.max(wa.analysis_state).label("analysis"),
                    func.max(an.watch_state).label("watch"),
                    func.max(an.positions_closed).label("closed"),
                    func.max(watched).label("observed"),
                )
                .outerjoin(t.wallet_activity, and_(wa.chain == tt.chain, wa.address == tt.wallet))
                .outerjoin(t.wallet_analytics, and_(an.chain == tt.chain, an.address == tt.wallet))
                .where(*where)
                .group_by(tt.wallet)
                .order_by(func.max(watched).desc(), func.count().desc(), tt.wallet)
                .limit(WALLET_ROWS)
            )
        ).all()
        addresses = [w.wallet for w in rows]
        volumes: dict[str, int] = defaultdict(int)
        for v in await session.execute(
            select(tt.wallet, tt.quote_amount).where(
                *where, tt.wallet.in_(addresses), tt.quote_mint.is_(None)
            )
        ):
            volumes[v.wallet] += int(v.quote_amount)
        flags = {
            f.address: list(f.bot_flags or [])
            for f in await session.execute(
                select(wa.address, wa.bot_flags).where(
                    wa.chain == rules.CHAIN, wa.address.in_(addresses)
                )
            )
        }
        noted = {
            n.address: list(n.reasons)
            for n in await session.execute(
                select(m.wallet_notes.c.address, m.wallet_notes.c.reasons).where(
                    m.wallet_notes.c.address.in_(addresses)
                )
            )
        }
    groups_here = list((r.detail or {}).get("groups") or [])
    member_of: dict[str, list[str]] = defaultdict(list)
    for group in groups_here:
        for address in group["here"]:
            member_of[address].append(str(group["hint_key"]))
    return {
        "available": True,
        "now": now.isoformat(),
        "wallets": int(totals.wallets),
        "trades": int(totals.trades),
        "first_trade_at": _iso(totals.first),
        "last_trade_at": _iso(totals.last),
        "shown": len(rows),
        "groups": groups_here,
        "items": [
            {
                "wallet": w.wallet,
                "is_creator": w.wallet == r.creator,
                "trades": int(w.trades),
                "buys": int(w.buys),
                "sells": int(w.sells),
                "volume": volumes[w.wallet] / 1e9,
                "first_at": _iso(w.first),
                "last_at": _iso(w.last),
                "source": w.source,
                "address_kind": w.kind,
                "analysis_state": w.analysis,
                "watch_state": w.watch,
                "observed": bool(w.observed),
                "positions_closed": w.closed,
                "automated": bool(flags.get(w.wallet)),
                "groups": member_of.get(w.wallet, []),
                "noted": [integration.REASONS.get(x, x) for x in noted.get(w.wallet, [])],
            }
            for w in rows
        ],
    }


# ------------------------------------------------------------------------------- method


async def methodology(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    async with sessions() as session:
        missing = await ready(session)
        frozen = None if missing else await hypotheses.frozen(session)
        activation = {} if missing else await operate.activation(session)
        summary = {} if missing else dict(await store.get_state(session, runner.SUMMARY) or {})
    return {
        "available": True,
        "now": now.isoformat(),
        "rules": rules.VERSION,
        "document": rules.document(),
        "classes": [
            {"key": key, "name": name, "rule": rules.CLASS_RULES[key]}
            for key, name in rules.CLASSES.items()
        ],
        "components": [
            {"key": key, "name": name, "points": rules.WEIGHTS[key], **score.FORMULAS[key]}
            for key, name in rules.COMPONENTS.items()
        ],
        "correlation": summary.get("correlation"),
        "stages": [{"key": key, "name": name} for key, name in stages.STAGES.items()],
        "checks": [{"key": key, "name": name} for key, name in CHECKS.items()],
        "risks": [
            {"key": key, "name": name, "counter": risk.COUNTER[key]}
            for key, name in risk.NAMES.items()
        ],
        "patterns": dict(classes.PATTERNS),
        "hypotheses": {
            "protocol": hypotheses.PROTOCOL,
            "frozen": frozen,
            "document": hypotheses.document(),
        },
        "operation": {
            "policy": operate.POLICY,
            "document": operate.document(),
            "service": operate.state_of(activation, "service"),
            "directory": operate.state_of(activation, "directory"),
        },
        "trade_release": "NOT_GRANTED",
    }


async def stored(
    sessions: async_sessionmaker[AsyncSession], key: str, *, now: datetime
) -> dict[str, Any]:
    """A result an earlier pass stored: segments or the observation comparison."""
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        value = await store.get_state(session, key)
    if value is None:
        return {"available": False, "reason": "NOT_COMPUTED_YET"}
    return {"available": True, "now": now.isoformat(), **dict(value)}


async def segment_view(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    return await stored(sessions, segments.KEY, now=now)


async def efficiency(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    return await stored(sessions, measure.KEY, now=now)


__all__ = [
    "Filter",
    "efficiency",
    "market",
    "market_map",
    "market_wallets",
    "methodology",
    "overview",
    "screener",
    "segment_view",
    "series",
]


async def storage_view(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    """Sizes, free space and growth. The simulation shown is the one an operator ran and
    kept in the measuring file; a page view never starts one."""
    file = os.environ.get(storage.FILE_ENV, "").strip()
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SET LOCAL lock_timeout = 500"))
        found = await storagectl.collect(
            session,
            now=now,
            file=Path(file) if file else None,
            disk_path=storage.disk_path(session.get_bind().engine.url),
            disk_basis="SOCKET_DIRECTORY",
            limits=storage.Limits(),
        )
    return {"available": True, **storagectl.overview(found, now)}
