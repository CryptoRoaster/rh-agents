"""Read-only views of the strategy research for the cockpit.

Every figure comes from stored signals (`wi_research_signals`) priced with the
requested parameters by the same functions the runner and the validation use.
Opening, filtering or refreshing the page starts no research run and asks no
provider. Results are cached until the next run changes the signals.
"""

from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Final

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.persistence import schema_version
from src.solana.wallets.research import agents, book, costs, rules, runner, sources, stats
from src.solana.wallets.research.history import utc

PERIODS: Final = {"24h": 1, "7d": 7, "14d": 14, "30d": 30, "90d": 90, "all": None}
AGES: Final = {
    "any": None,
    "lt5m": (None, 300),
    "5to60m": (300, 3_600),
    "gt60m": (3_600, None),
    "unknown": "UNKNOWN",
}
LIQUIDITIES: Final = {
    "any": None,
    "lt5": (None, 5_000_000_000),
    "5to20": (5_000_000_000, 20_000_000_000),
    "gt20": (20_000_000_000, None),
}
MARKET_PHASES: Final = ("any", "EARLY_CURVE", "MID_CURVE", "LATE_CURVE")
MAIN: Final = tuple(s["primary"] for s in rules.STRATEGIES.values())
STALE_AFTER: Final = timedelta(hours=3)
CACHE_SIZE: Final = 200
STATUS_FILTERS: Final = ("all", "counted", "excluded", "open", "unknown")
UNKNOWN_REASONS: Final = ("SECURITY_UNKNOWN", "ENTRY_UNKNOWN", "LATE_INFORMATION")
MAX_PAGE: Final = 100


@dataclass(frozen=True)
class Query:
    """The filter bar: what every view of one page state shares."""

    period: str = "30d"
    delay: int = int(rules.PRIMARY["delay"])
    size: int = int(rules.PRIMARY["size"])
    cost: str = str(rules.PRIMARY["cost"])
    exit: str = str(rules.PRIMARY["exit"])
    security: str = str(rules.PRIMARY["security"])
    sample: str = "all"
    phase: str = "all"
    quality: str = "all"
    profile: str = "any"
    age: str = "any"
    liquidity: str = "any"
    market_phase: str = "any"

    def __post_init__(self) -> None:
        allowed: tuple[tuple[Any, Any, str], ...] = (
            (self.period, PERIODS, "period"),
            (self.delay, rules.DELAYS, "delay"),
            (self.size, rules.SIZES, "size"),
            (self.cost, rules.COSTS, "cost"),
            (self.exit, rules.EXITS, "exit"),
            (self.security, ("proven", "theoretical"), "security"),
            (self.sample, ("all", "common"), "sample"),
            (self.phase, ("all", "dev", "forward"), "phase"),
            (self.quality, ("all", "linked"), "quality"),
            (self.age, AGES, "age"),
            (self.liquidity, LIQUIDITIES, "liquidity"),
            (self.market_phase, MARKET_PHASES, "market_phase"),
        )
        for value, options, name in allowed:
            if value not in options:
                raise ValueError(f"unknown {name}: {value}")

    @property
    def params(self) -> book.Params:
        return book.Params(
            delay=self.delay,
            size=self.size,
            cost=self.cost,
            exit=self.exit,
            basis=self.security,
            sample=self.sample,
        )

    def start(self, now: datetime) -> datetime | None:
        days = PERIODS[self.period]
        return None if days is None else now - timedelta(days=days)

    def conditions(self, now: datetime) -> list[Any]:
        rs = t.research_signals
        found: list[Any] = []
        start = self.start(now)
        if start is not None:
            found.append(rs.c.signal_at >= start)
        if self.phase != "all":
            found.append(rs.c.phase == self.phase.upper())
        if self.market_phase != "any":
            found.append(rs.c.market_phase == self.market_phase)
        for column, chosen in (
            (rs.c.token_age, AGES[self.age]),
            (rs.c.liquidity, LIQUIDITIES[self.liquidity]),
        ):
            if chosen == "UNKNOWN":
                found.append(column.is_(None))
            elif isinstance(chosen, tuple):
                low, high = chosen
                if low is not None:
                    found.append(column >= low)
                if high is not None:
                    found.append(column < high)
        if self.profile != "any":
            wa = t.wallet_analytics
            found.append(
                rs.c.lead_wallet.in_(
                    select(wa.c.address).where(
                        cast(wa.c.profiles, String).like(f'%"{self.profile}"%')
                    )
                )
            )
        return found


_cache: OrderedDict[Any, Any] = OrderedDict()


async def _version(session: AsyncSession) -> str:
    """Changes with every run that changed something: the cache key of all figures."""
    rr = t.research_runs
    row = (
        await session.execute(
            select(rr.c.run_id)
            .where(or_(rr.c.mints_done > 0, rr.c.state == "RUNNING"))
            .order_by(rr.c.started_at.desc())
            .limit(1)
        )
    ).scalar()
    return str(row)


async def _cached(
    session: AsyncSession, key: Sequence[Any], build: Callable[[], Awaitable[Any]]
) -> Any:
    bind = session.get_bind()
    full = (str(getattr(bind, "url", bind)), await _version(session), *key)
    if full in _cache:
        _cache.move_to_end(full)
        return _cache[full]
    value = await build()
    _cache[full] = value
    while len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return value


def _hour(now: datetime) -> str:
    """Rolling periods move with the clock: a cached figure lives at most 5 minutes."""
    return str(int(now.timestamp()) // 300)


async def ready(session: AsyncSession) -> dict[str, Any] | None:
    version = await schema_version(await session.connection())
    if version is None or version < runner.SCHEMA:
        return {
            "available": False,
            "reason": f"WALLET_SCHEMA_BELOW_{runner.SCHEMA}: the research needs wallet schema "
            f"{runner.SCHEMA}",
        }
    if await runner.protocol_row(session) is None:
        return {
            "available": False,
            "reason": "NO_FROZEN_PROTOCOL: the research was not activated yet",
        }
    return None


def _filtered(cases: Sequence[book.Case], query: Query) -> list[book.Case]:
    if query.quality == "all":
        return list(cases)
    return [c for c in cases if c.entry is None or c.entry.get("b") in (None, "LINKED_TRADES")]


async def _books(
    session: AsyncSession, query: Query, variants: Sequence[str], now: datetime
) -> dict[str, book.Book]:
    async def build() -> dict[str, book.Book]:
        cases = await runner.load_cases(
            session, variants, query.params, conditions=query.conditions(now)
        )
        books = {
            v: book.build(v, _filtered(items, query), query.params) for v, items in cases.items()
        }
        return books

    key = ("books", replace(query, sample="all"), tuple(variants), _hour(now))
    found: dict[str, book.Book] = await _cached(session, key, build)
    return found


async def _shared_cases(session: AsyncSession, query: Query, now: datetime) -> set[str]:
    books = await _books(session, query, MAIN, now)
    return book.common_cases(books)


async def _sampled(
    session: AsyncSession, query: Query, variants: Sequence[str], now: datetime
) -> dict[str, book.Book]:
    books = await _books(session, query, variants, now)
    if query.sample == "all":
        return books
    shared = await _shared_cases(session, query, now)
    return {v: book.restrict(b, shared) for v, b in books.items()}


# --------------------------------------------------------------------------- status


async def status(session: AsyncSession, now: datetime) -> dict[str, Any]:
    """The research operation: last run with work, last check, freshness, progress."""
    rr, rm, rs = t.research_runs, t.research_mints, t.research_signals
    activation = await runner.get_state(session, "activation")

    def view(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "run_id": str(row.run_id),
            "started_at": utc(row.started_at).isoformat(),
            "finished_at": None if row.finished_at is None else utc(row.finished_at).isoformat(),
            "state": row.state,
            "trigger": row.trigger,
            "seconds": row.seconds,
            "markets": row.mints_done,
            "failed": row.mints_failed,
            "remaining": row.remaining,
            "signals_new": row.signals_new,
            "signals_updated": row.signals_updated,
        }

    newest = (await session.execute(select(rr).order_by(rr.c.started_at.desc()).limit(1))).first()
    worked = (
        await session.execute(
            select(rr)
            .where(rr.c.state.in_(("COMPLETED", "PARTIAL")), rr.c.mints_done > 0)
            .order_by(rr.c.started_at.desc())
            .limit(1)
        )
    ).first()
    markets, stale, failed = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(rm.c.stale.is_(True)),
                func.count().filter(rm.c.error.is_not(None)),
            ).select_from(rm)
        )
    ).one()
    signals, first, last = (
        await session.execute(
            select(func.count(), func.min(rs.c.signal_at), func.max(rs.c.signal_at)).where(
                rs.c.protocol == rules.PROTOCOL
            )
        )
    ).one()
    newest_trade = (await session.execute(select(func.max(t.trades.c.event_time)))).scalar()
    checked = utc(newest.started_at) if newest is not None else None
    return {
        "activation": activation,
        "last_check": view(newest),
        "last_work": view(worked),
        "stale": checked is None or now - checked > STALE_AFTER,
        "markets": markets,
        "markets_pending": stale,
        "markets_failed": failed,
        "signals": signals,
        "first_signal_at": None if first is None else utc(first).isoformat(),
        "last_signal_at": None if last is None else utc(last).isoformat(),
        "newest_trade_at": None if newest_trade is None else utc(newest_trade).isoformat(),
    }


async def _protocol(session: AsyncSession) -> dict[str, Any]:
    row = await runner.protocol_row(session)
    return {
        "protocol": row.protocol,
        "frozen_at": utc(row.frozen_at).isoformat(),
        "cutoff_at": utc(row.cutoff_at).isoformat(),
        "primary": rules.PRIMARY,
    }


# --------------------------------------------------------------------------- overview


def _strategy_view(key: str, result: Mapping[str, Any], items: book.Book) -> dict[str, Any]:
    variant = items.variant
    item = rules.VARIANTS[variant]
    return {
        "id": key,
        "variant": variant,
        "name": rules.STRATEGIES[key]["name"] if key in rules.STRATEGIES else item["name"],
        "short": rules.STRATEGIES[key]["short"] if key in rules.STRATEGIES else item["name"],
        "variant_name": item["name"],
        "rule": item["rule"],
        **result,
        "curve": stats.curve(items.positions),
    }


async def _validated(session: AsyncSession) -> dict[str, str]:
    """The best verdict each strategy's primary variant reached (proven basis)."""
    rows = await session.execute(
        select(t.research_validation.c.results).where(
            t.research_validation.c.protocol == rules.PROTOCOL
        )
    )
    found: dict[str, str] = {}
    for results in rows.scalars().all():
        for variant, item in (results.get("bases", {}).get("proven") or {}).items():
            if found.get(variant) != "SUPPORTED":
                found[variant] = str(item["verdict"])
    return found


async def overview(
    sessions: async_sessionmaker[AsyncSession], query: Query, *, now: datetime
) -> dict[str, Any]:
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        operation = await status(session, now)
        protocol = await _protocol(session)
        verdicts = await _validated(session)

        async def build() -> dict[str, Any]:
            variants = [*MAIN, "RANDOM", "FIRST_SECURE"]
            books = await _sampled(session, query, variants, now)
            shared = await _shared_cases(session, query, now)
            momentum = books["M"].positions
            split = {
                name: await _sampled(session, replace(query, phase=name), variants, now)
                for name in ("dev", "forward")
            }
            strategies = []
            for key, item in (*rules.STRATEGIES.items(), ("R", None), ("F", None)):
                variant = item["primary"] if item else {"R": "RANDOM", "F": "FIRST_SECURE"}[key]
                result = book.summary(books[variant], query.params, seed="view")
                view = _strategy_view(key, result, books[variant])
                view["against_momentum"] = (
                    {"status": "BASELINE"}
                    if key == "M"
                    else stats.difference(books[variant].positions, momentum, f"view|{variant}")
                )
                view["sample_warning"] = _sample_warning(result, query)
                view["samples"] = {
                    name: {
                        "signals": len(found[variant].judged),
                        "days": len({p.entry_at.date() for p in found[variant].positions}),
                        **_short(found[variant].positions),
                    }
                    for name, found in split.items()
                }
                strategies.append(view)
            return {
                "strategies": strategies,
                "common_cases": len(shared),
                "common_by_pair": _pairs(await _books(session, query, MAIN, now)),
            }

        body = await _cached(session, ("overview", query, _hour(now)), build)
        window = await _window(session, query, now)
    for item in body["strategies"]:
        item["research_status"] = (
            "VALIDATED" if verdicts.get(item["variant"]) == "SUPPORTED" else "EXPLORATORY"
        )
        item["validation_verdict"] = verdicts.get(item["variant"], "PENDING")
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "query": query.__dict__,
        "protocol": protocol,
        "operation": operation,
        "window": window,
        **body,
        "reasons": book.REASONS,
        "options": options(),
        "trade_release": "NOT_GRANTED",
        "label": "HYPOTHETICAL_NOT_EXECUTABLE",
    }


def _pairs(books: Mapping[str, book.Book]) -> dict[str, int]:
    names = list(books)
    return {
        f"{a}|{b}": len(book.common_cases({a: books[a], b: books[b]}))
        for i, a in enumerate(names)
        for b in names[i + 1 :]
    }


def _sample_warning(result: Mapping[str, Any], query: Query) -> str | None:
    """When a book may look better only because of which cases are missing."""
    if query.sample == "common":
        return None
    share = result.get("exit_missing_share")
    if share is not None and share >= 0.2:
        return "EXITS_MISSING"
    coverage = result.get("coverage")
    if coverage is not None and coverage < 0.2:
        return "LOW_COVERAGE"
    return None


async def _window(session: AsyncSession, query: Query, now: datetime) -> dict[str, Any]:
    """What the recordings cover of the requested period."""
    tr = t.trades
    market = [tr.c.source_key.like(f"{s}%") for s in rules.SIGNAL_SOURCES]
    start = query.start(now)
    conditions = [or_(*market)]
    if start is not None:
        conditions.append(tr.c.event_time >= start)
    day = func.date(tr.c.event_time)
    rows = (
        await session.execute(
            select(day, func.count(), func.count(func.distinct(tr.c.mint)))
            .where(and_(*conditions))
            .group_by(day)
            .order_by(day)
        )
    ).all()
    first = (await session.execute(select(func.min(tr.c.event_time)).where(or_(*market)))).scalar()
    first = None if first is None else utc(first)
    wanted = start if start is not None else first
    days = 0 if wanted is None else (now.date() - wanted.date()).days + 1
    return {
        "requested_from": None if wanted is None else wanted.isoformat(),
        "observed_from": None if first is None else first.isoformat(),
        "days_requested": days,
        "days_observed": len(rows),
        "complete": bool(
            rows
            and len(rows) >= days
            and first is not None
            and wanted is not None
            and first <= wanted
        ),
        "days": [{"day": str(d), "trades": int(n), "markets": int(m)} for d, n, m in rows],
    }


def options() -> dict[str, Any]:
    return {
        "periods": list(PERIODS),
        "delays": rules.DELAYS,
        "sizes": rules.SIZES,
        "costs": rules.COSTS,
        "exits": {k: v["name"] for k, v in rules.EXITS.items()},
        "ages": list(AGES),
        "liquidities": list(LIQUIDITIES),
        "market_phases": MARKET_PHASES,
    }


# --------------------------------------------------------------------------- one strategy


async def strategy(
    sessions: async_sessionmaker[AsyncSession], key: str, query: Query, *, now: datetime
) -> dict[str, Any] | None:
    if key not in (*rules.STRATEGIES, "R", "F"):
        return None
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing

        async def build() -> dict[str, Any]:
            return await _strategy(session, key, query, now)

        body = await _cached(session, ("strategy", key, query, _hour(now)), build)
        protocol = await _protocol(session)
        verdicts = await _validated(session)
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "protocol": protocol,
        "query": query.__dict__,
        "reasons": book.REASONS,
        "validation_verdict": verdicts.get(body["variant"], "PENDING"),
        **body,
    }


async def _strategy(session: AsyncSession, key: str, query: Query, now: datetime) -> dict[str, Any]:
    primary = {"R": "RANDOM", "F": "FIRST_SECURE"}.get(key) or rules.STRATEGIES[key]["primary"]
    variants = [v for v, item in rules.VARIANTS.items() if item["strategy"] == key]
    books = await _sampled(session, query, variants, now)
    main = books[primary]
    summaries = {v: book.summary(b, query.params, seed="view") for v, b in books.items()}
    tests = {
        v: s["figures"]["interval"]["p_not_positive"]
        for v, s in summaries.items()
        if s["figures"].get("interval", {}).get("status") == "COMPUTED"
    }
    passed = stats.benjamini_hochberg(tests, rules.FDR_Q) if tests else set()
    exits = []
    codes = rules.EXITS if key == "A" else rules.OWN_EXITS
    for code in codes:
        changed = replace(query, exit=code)
        found = (await _sampled(session, changed, [primary], now))[primary]
        exits.append(
            {
                "code": code,
                **rules.EXITS[code],
                **book.summary(found, changed.params, seed="view"),
                "primary": code == rules.PRIMARY["exit"],
            }
        )
    delays = []
    for delay in rules.DELAYS:
        changed = replace(query, delay=delay)
        found = (await _sampled(session, changed, [primary], now))[primary]
        delays.append({"delay": delay, **book.summary(found, changed.params, seed="view")})
    result = summaries[primary]
    view = _strategy_view(key, result, main)
    facts = await _facts(session, main, query)
    return {
        **view,
        "variants": [
            {
                "code": v,
                "name": rules.VARIANTS[v]["name"],
                "rule": rules.VARIANTS[v]["rule"],
                "primary": v == primary,
                "positive_after_multiple_testing": v in passed,
                **{k: s for k, s in summaries[v].items() if k not in ("variant",)},
            }
            for v in variants
        ],
        "tested_variants": len(tests),
        "exits": exits,
        "delays": delays,
        "path": facts["path"],
        "groups": facts["groups"],
        "tokens": facts["tokens"],
        "wallets": facts["wallets"],
        "sample_warning": _sample_warning(result, query),
    }


async def _facts(session: AsyncSession, main: book.Book, query: Query) -> dict[str, Any]:
    """Breakdowns and price paths of the counted positions (hindsight analysis)."""
    positions = {p.key: p for p in main.positions}
    rs = t.research_signals
    delay = str(query.delay)
    keys = list(positions)
    rows: list[Any] = []
    for start in range(0, len(keys), 500):
        found = await session.execute(
            select(
                rs.c.signal_key,
                rs.c.market_phase,
                rs.c.token_age,
                rs.c.liquidity,
                rs.c.pattern,
                rs.c.outcomes[("p", delay)].label("path"),
                rs.c.outcomes["wallet"].label("wallet"),
            ).where(rs.c.signal_key.in_(keys[start : start + 500]))
        )
        rows.extend(found.all())
    paths = [r.path for r in rows if r.path]
    groups: dict[str, dict[str, list[stats.Position]]] = {
        "market_phase": defaultdict(list),
        "token_age": defaultdict(list),
        "liquidity": defaultdict(list),
        "pattern": defaultdict(list),
        "wallet_hold": defaultdict(list),
    }
    for r in rows:
        p = positions[r.signal_key]
        groups["market_phase"][r.market_phase].append(p)
        groups["token_age"][_age_group(r.token_age)].append(p)
        groups["liquidity"][_liquidity_group(r.liquidity)].append(p)
        if r.pattern:
            groups["pattern"][r.pattern].append(p)
        if r.wallet:
            groups["wallet_hold"][_hold_group(r.wallet)].append(p)
    return {
        "path": _path_figures(paths),
        "groups": {
            name: [{"group": g, **_short(items)} for g, items in sorted(found.items())]
            for name, found in groups.items()
            if found
        },
        "tokens": _top(main.positions, lambda p: p.mint),
        "wallets": _top([p for p in main.positions if p.lead], lambda p: str(p.lead)),
    }


def _short(items: Sequence[stats.Position]) -> dict[str, Any]:
    nets = [p.net for p in items]
    return {
        "positions": len(items),
        "tokens": len({p.mint for p in items}),
        "net": sum(nets) if nets else None,
        "mean": round(sum(nets) / len(nets)) if nets else None,
        "hit_rate": round(sum(1 for n in nets if n > 0) / len(nets), 4) if nets else None,
    }


def _top(items: Sequence[stats.Position], name: Callable[[stats.Position], str]) -> list[Any]:
    groups: dict[str, list[stats.Position]] = defaultdict(list)
    for p in items:
        groups[name(p)].append(p)
    ordered = sorted(groups.items(), key=lambda kv: (-abs(sum(p.net for p in kv[1])), kv[0]))
    return [{"address": k, **_short(v)} for k, v in ordered[:20]]


def _age_group(seconds: int | None) -> str:
    if seconds is None:
        return "UNKNOWN"
    return "LT_5M" if seconds < 300 else "5_TO_60M" if seconds < 3_600 else "GT_60M"


def _liquidity_group(lamports: int | None) -> str:
    if lamports is None:
        return "UNKNOWN"
    sol = lamports / 1e9
    return "LT_5" if sol < 5 else "5_TO_20" if sol < 20 else "GT_20"


def _hold_group(wallet: Mapping[str, Any]) -> str:
    hold = wallet.get("hold_seconds")
    if hold is None:
        return "STILL_OPEN"
    return "LT_30S" if hold < 30 else "30_TO_120S" if hold < 120 else "GT_120S"


def _path_figures(paths: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not paths:
        return {"positions": 0}

    def mid(name: str) -> float:
        return round(float(median([float(p[name]) for p in paths])), 5)

    marks: dict[str, list[float]] = defaultdict(list)
    for p in paths:
        for seconds, change in (p.get("marks") or {}).items():
            marks[seconds].append(float(change))
    return {
        "positions": len(paths),
        "complete": sum(1 for p in paths if p.get("complete")),
        "mfe_median": mid("mfe"),
        "mae_median": mid("mae"),
        "mfe_at_median": mid("mfe_at"),
        "mae_at_median": mid("mae_at"),
        "by_hold": [
            {"seconds": int(s), "n": len(v), "median": round(median(v), 5)}
            for s, v in sorted(marks.items(), key=lambda kv: int(kv[0]))
        ],
        "note": "HINDSIGHT",
    }


# --------------------------------------------------------------------------- sensitivity


async def sensitivity(
    sessions: async_sessionmaker[AsyncSession], query: Query, *, now: datetime
) -> dict[str, Any]:
    """Delays x sizes per strategy; `same` compares only signals priced at every delay."""
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing

        async def build() -> list[dict[str, Any]]:
            out = []
            loaded = {}
            for delay in rules.DELAYS:
                changed = replace(query, delay=delay, sample="all")
                loaded[delay] = {
                    v: _filtered(items, query)
                    for v, items in (
                        await runner.load_cases(
                            session, MAIN, changed.params, conditions=query.conditions(now)
                        )
                    ).items()
                }
            for key, item in rules.STRATEGIES.items():
                variant = item["primary"]
                cells = []
                for size in rules.SIZES:
                    books = {}
                    for delay in rules.DELAYS:
                        params = replace(query, delay=delay, size=size).params
                        built = {
                            v: book.build(v, loaded[delay][v], params)
                            for v in (MAIN if query.sample == "common" else (variant,))
                        }
                        books[delay] = (
                            book.restrict(built[variant], book.common_cases(built))
                            if query.sample == "common"
                            else built[variant]
                        )
                    shared = set.intersection(
                        *({p.key for p in b.positions} for b in books.values())
                    )
                    for delay, found in books.items():
                        positions = found.positions
                        same = [p for p in positions if p.key in shared]
                        funnel = found.funnel()
                        cells.append(
                            {
                                "delay": delay,
                                "size": size,
                                "signals": len(found.judged),
                                "coverage": (
                                    round(len(positions) / len(found.judged), 4)
                                    if found.judged
                                    else None
                                ),
                                "exit_unknown": funnel["EXIT_UNKNOWN"],
                                **_short(positions),
                                "same": _short(same),
                            }
                        )
                out.append({"id": key, "name": item["name"], "variant": variant, "cells": cells})
            return out

        body = await _cached(session, ("sensitivity", replace(query, delay=30), _hour(now)), build)
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "query": query.__dict__,
        "delays": rules.DELAYS,
        "sizes": rules.SIZES,
        "strategies": body,
    }


# --------------------------------------------------------------------------- signals


def _status_of(reason: str) -> str:
    if reason == book.COUNTED:
        return "counted"
    if reason == "EXIT_UNKNOWN":
        return "open"
    return "unknown" if reason in UNKNOWN_REASONS else "excluded"


async def signals(
    sessions: async_sessionmaker[AsyncSession],
    query: Query,
    *,
    now: datetime,
    variant: str,
    show: str = "all",
    token: str = "",
    wallet: str = "",
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    if variant not in rules.VARIANTS:
        raise ValueError(f"unknown variant {variant}")
    if show not in STATUS_FILTERS:
        raise ValueError(f"unknown status {show}")
    limit = max(1, min(limit, MAX_PAGE))
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        found = (await _sampled(session, query, [variant], now))[variant]
        rows = [
            j
            for j in reversed(found.judged)
            if (show == "all" or _status_of(j.reason) == show)
            and (not token or j.case.mint == token)
            and (not wallet or j.case.lead == wallet)
        ]
        page = rows[offset : offset + limit]
        details = await _signal_rows(session, [j.case.key for j in page])
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "query": query.__dict__,
        "variant": variant,
        "strategy": rules.VARIANTS[variant]["strategy"],
        "total": len(rows),
        "counts": dict(Counter(_status_of(j.reason) for j in found.judged)),
        "offset": offset,
        "limit": limit,
        "reasons": book.REASONS,
        "rows": [
            {**_judged(j), **_event(details[j.case.key], query)}
            for j in page
            if j.case.key in details
        ],
    }


async def _signal_rows(session: AsyncSession, keys: Sequence[str]) -> dict[str, Any]:
    rs = t.research_signals
    if not keys:
        return {}
    columns = [c for c in rs.c if c.name != "outcomes"]
    rows = await session.execute(
        select(*columns, rs.c.outcomes["after"].label("after")).where(rs.c.signal_key.in_(keys))
    )
    return {r.signal_key: r for r in rows.all()}


def _judged(item: book.Judged) -> dict[str, Any]:
    p = item.position
    return {
        "key": item.case.key,
        "reason": item.reason,
        "reason_detail": item.detail,
        "status": _status_of(item.reason),
        "entry_at": None if p is None else p.entry_at.isoformat(),
        "exit_at": None if p is None else p.exit_at.isoformat(),
        "net": None if p is None else p.net,
        "costs": (
            None
            if p is None
            else {
                part: getattr(p, part)
                for part in (
                    "gross",
                    "trading",
                    "impact",
                    "slippage",
                    "network",
                    "priority",
                    "net",
                )
            }
        ),
    }


def _event(r: Any, query: Query) -> dict[str, Any]:
    features = dict(r.features)
    return {
        "variant": r.variant,
        "mint": r.mint,
        "signal_at": utc(r.signal_at).isoformat(),
        "known_at": utc(r.known_at).isoformat(),
        "detection_seconds": round((utc(r.known_at) - utc(r.signal_at)).total_seconds(), 1),
        "phase": r.phase,
        "lead_wallet": r.lead_wallet,
        "wallets": r.wallets,
        "cohort": r.cohort,
        "pattern": r.pattern,
        "security": r.security,
        "security_detail": r.security_detail,
        "market_kind": r.market_kind,
        "market_phase": r.market_phase,
        "liquidity": r.liquidity,
        "token_age": r.token_age,
        "consensus": features.pop("consensus", None),
        "known_then": features.pop("known_then", None),
        "features": features,
        "after": r.after,
        "delay": query.delay,
        "size": query.size,
    }


async def signal(
    sessions: async_sessionmaker[AsyncSession], key: str, query: Query
) -> dict[str, Any] | None:
    """One signal in full, and how the other rules judged the same case."""
    rs = t.research_signals
    async with sessions() as session:
        row = (await session.execute(select(rs).where(rs.c.signal_key == key))).first()
        if row is None:
            return None
        others = (
            await session.execute(
                select(rs)
                .where(
                    rs.c.case_key == row.case_key,
                    rs.c.protocol == row.protocol,
                    rs.c.variant.in_([*MAIN, "RANDOM", "FIRST_SECURE"]),
                )
                .order_by(rs.c.signal_at)
            )
        ).all()

    def judge(r: Any) -> book.Judged:
        code = query.params.exit_of(r.variant)
        delay = str(query.delay)
        return book.judge(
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
                entry=r.outcomes["e"].get(delay),
                exit=(r.outcomes["x"].get(code) or {}).get(delay),
            ),
            query.params,
        )

    judged = judge(row)
    entry = row.outcomes["e"].get(str(query.delay)) or {}
    out = (row.outcomes["x"].get(query.params.exit_of(row.variant)) or {}).get(
        str(query.delay)
    ) or {}
    view = {
        **_judged(judged),
        **_event(_Row(row), query),
        "available": True,
        "exit_rule": query.params.exit_of(row.variant),
        "entry_price": _price(entry.get("st")),
        "entry_basis": entry.get("b"),
        "exit_prices": [_price(leg[2]) for leg in out.get("l") or []],
        "exit_trigger": out.get("w"),
        "path": (row.outcomes.get("p") or {}).get(str(query.delay)),
        "wallet_itself": row.outcomes.get("wallet"),
        "worst_case_net": (
            costs.total_loss(query.size, query.cost) if judged.reason == "EXIT_UNKNOWN" else None
        ),
        "others": [],
        "reasons": book.REASONS,
    }
    by_variant: dict[str, Any] = {}
    for other in others:
        if other.signal_key != key:
            by_variant.setdefault(other.variant, other)
    for variant in [*MAIN, "RANDOM", "FIRST_SECURE"]:
        if variant == row.variant:
            continue
        r: Any = by_variant.get(variant)
        entry_view: dict[str, Any] = {
            "variant": variant,
            "strategy": rules.VARIANTS[variant]["strategy"],
            "name": rules.VARIANTS[variant]["name"],
            "signal": r is not None,
        }
        if r is not None:
            entry_view.update(_judged(judge(r)))
            entry_view["seconds_apart"] = int(
                (utc(r.signal_at) - utc(row.signal_at)).total_seconds()
            )
        view["others"].append(entry_view)
    return view


class _Row:
    """A full signal row read like the list query's (with `after` beside it)."""

    def __init__(self, row: Any) -> None:
        self._row = row
        self.after = row.outcomes.get("after")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._row, name)


def _price(packed: Sequence[Any] | None) -> str | None:
    """SOL per token (6 decimals) of a stored state."""
    if not packed:
        return None
    state = costs.unpack(packed)
    return f"{state.price / 1000:.12f}"


# --------------------------------------------------------------------------- patterns


async def patterns(
    sessions: async_sessionmaker[AsyncSession], query: Query, *, now: datetime
) -> dict[str, Any]:
    active = [k for k, p in rules.PATTERNS.items() if p["status"] != "REJECTED"]
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing

        async def build() -> list[dict[str, Any]]:
            books = await _sampled(session, query, [*active, "RANDOM", "M"], now)
            forward = await _sampled(session, replace(query, phase="forward"), active, now)
            out = []
            for code, item in rules.PATTERNS.items():
                view: dict[str, Any] = {
                    "code": code,
                    "name": item["name"],
                    "rule": item["rule"],
                    "status": item["status"],
                    "terms": {k: v for k, v in item.items() if k not in ("name", "rule", "status")},
                }
                if code in active:
                    found = books[code]
                    view.update(book.summary(found, query.params, seed="view"))
                    view["against_random"] = stats.difference(
                        found.positions, books["RANDOM"].positions, f"pattern|{code}|R"
                    )
                    view["against_momentum"] = stats.difference(
                        found.positions, books["M"].positions, f"pattern|{code}|M"
                    )
                    view["forward"] = {
                        "signals": len(forward[code].judged),
                        **_short(forward[code].positions),
                    }
                out.append(view)
            return out

        body = await _cached(session, ("patterns", query, _hour(now)), build)
        protocol = await _protocol(session)
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "query": query.__dict__,
        "protocol": protocol,
        "patterns": body,
        "reasons": book.REASONS,
    }


# --------------------------------------------------------------------------- validation


async def validation(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        row = await runner.protocol_row(session)
        cutoff = utc(row.cutoff_at)
        stored = {
            r.horizon_hours: r
            for r in (
                await session.execute(
                    select(t.research_validation).where(
                        t.research_validation.c.protocol == rules.PROTOCOL
                    )
                )
            ).all()
        }

        async def interim() -> dict[str, Any]:
            return await runner.horizon_result(
                session, cutoff=cutoff, hours=max(rules.HORIZONS_HOURS)
            )

        running = await _cached(session, ("validation", _hour(now)), interim)
        protocols = (
            await session.execute(
                select(t.research_protocols).order_by(t.research_protocols.c.frozen_at)
            )
        ).all()
        audit = await runner.get_state(session, "follower_audit")
    horizons = []
    for hours in rules.HORIZONS_HOURS:
        # The run judges a horizon only after its settling time: so does the page.
        ends = cutoff + timedelta(hours=hours)
        due = ends + timedelta(seconds=rules.SETTLE_SECONDS)
        item = stored.get(hours)
        elapsed = max(0.0, (now - cutoff).total_seconds())
        horizons.append(
            {
                "hours": hours,
                "window_ends_at": ends.isoformat(),
                "due_at": due.isoformat(),
                "state": "EVALUATED" if item is not None else "DUE" if now >= due else "PENDING",
                "elapsed_share": round(min(1.0, elapsed / (hours * 3600)), 4),
                "minimums": rules.VALIDATION_MINIMUMS[hours],
                "evaluated_at": None if item is None else utc(item.evaluated_at).isoformat(),
                "results": None if item is None else item.results,
            }
        )
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "protocol": {
            "protocol": rules.PROTOCOL,
            "frozen_at": utc(row.frozen_at).isoformat(),
            "cutoff_at": cutoff.isoformat(),
            "primary": rules.PRIMARY,
            "operator": row.operator,
        },
        "horizons": horizons,
        "interim": running,
        "hypotheses": hypotheses(),
        "protocols": [
            {
                "protocol": p.protocol,
                "frozen_at": utc(p.frozen_at).isoformat(),
                "current": p.protocol == rules.PROTOCOL,
            }
            for p in protocols
        ],
        "follower_audit": audit,
        "reasons": book.REASONS,
        "trade_release": "NOT_GRANTED",
    }


def hypotheses() -> list[dict[str, Any]]:
    """The questions the frozen rules ask; the answer is the comparison's, not ours."""
    questions = {
        "A": "Bleibt nach Kosten und Verzögerung ein Vorteil gegenüber einfachem Momentum, "
        "wenn man Wallets mit positiver Vorgeschichte folgt?",
        "B": "Trägt der gemeinsame Kauf mehrerer vermutlich unabhängiger Wallets mehr "
        "Information als allgemeine Kaufaktivität?",
        "C": "Haben wiederkehrende Marktmerkmale einen Informationswert, ohne einen späteren "
        "erfolgreichen Wallet-Einstieg zu kennen?",
    }
    out: list[dict[str, Any]] = [
        {
            "id": key,
            "strategy": key,
            "question": text,
            "variant": rules.STRATEGIES[key]["primary"],
            "rule": rules.VARIANTS[rules.STRATEGIES[key]["primary"]]["rule"],
            "status": "ACTIVE",
        }
        for key, text in questions.items()
    ]
    for code, item in rules.PATTERNS.items():
        out.append(
            {
                "id": code,
                "strategy": "C",
                "question": item["name"],
                "variant": code,
                "rule": item["rule"],
                "status": item["status"],
            }
        )
    return out


# --------------------------------------------------------------------------- wallets


async def wallet_results(
    sessions: async_sessionmaker[AsyncSession],
    query: Query,
    *,
    now: datetime,
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """Strategy A per followed wallet (full copy), most evaluated positions first."""
    limit = max(1, min(limit, MAX_PAGE))
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing

        async def build() -> list[dict[str, Any]]:
            return await _wallets(session, query, now)

        body = await _cached(session, ("wallets", query, _hour(now)), build)
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "query": query.__dict__,
        "total": len(body),
        "offset": offset,
        "limit": limit,
        "rows": body[offset : offset + limit],
    }


async def _wallets(session: AsyncSession, query: Query, now: datetime) -> list[dict[str, Any]]:
    rs = t.research_signals
    cases = (
        await runner.load_cases(session, ["A1"], query.params, conditions=query.conditions(now))
    )["A1"]
    by_wallet: dict[str, list[book.Case]] = defaultdict(list)
    for case in _filtered(cases, query):
        # Per wallet its own book: other wallets' positions do not block it.
        by_wallet[str(case.lead)].append(replace(case, overlap=False))
    observed: dict[str, Any] = {
        r.signal_key: r.wallet
        for r in (
            await session.execute(
                select(rs.c.signal_key, rs.c.outcomes["wallet"].label("wallet")).where(
                    rs.c.protocol == rules.PROTOCOL,
                    rs.c.variant == "A1",
                    *query.conditions(now),
                )
            )
        ).all()
    }
    out = []
    for address, items in by_wallet.items():
        found = book.build("A1", items, query.params)
        positions = found.positions
        same = [observed.get(p.key) or {} for p in positions]
        cost = sum(int(w.get("cost") or 0) for w in same)
        funnel = found.funnel()
        out.append(
            {
                "address": address,
                "signals": len(items),
                "coverage": round(len(positions) / len(items), 4),
                "excluded": {k: n for k, n in funnel.items() if n and k != book.COUNTED},
                **_short(positions),
                "roi": (
                    round(sum(p.net for p in positions) / sum(p.size for p in positions), 5)
                    if positions
                    else None
                ),
                "gross": sum(p.gross for p in positions) if positions else None,
                "wallet_roi_same": (
                    round(sum(int(w.get("net") or 0) for w in same) / cost, 5) if cost else None
                ),
                "evidence": "EXPLORATORY" if len(positions) >= 20 else "INSUFFICIENT",
            }
        )
    out.sort(key=lambda r: (-r["positions"], -r["signals"], r["address"]))
    return out


async def wallet(
    sessions: async_sessionmaker[AsyncSession], address: str, query: Query, *, now: datetime
) -> dict[str, Any]:
    """One wallet: what it reached, what a follower could have, and where it took part."""
    rs = t.research_signals
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        mine = [*query.conditions(now), rs.c.lead_wallet == address]
        wide = replace(query, security="theoretical")
        bases = {}
        for name, chosen in (("proven", replace(query, security="proven")), ("theoretical", wide)):
            built: list[tuple[int, book.Params, book.Book]] = []
            for delay in rules.DELAYS:
                params = replace(chosen, delay=delay).params
                cases = (await runner.load_cases(session, ["A1"], params, conditions=mine))["A1"]
                own = [replace(c, overlap=False) for c in cases]
                built.append((delay, params, book.build("A1", own, params)))
            everywhere = set.intersection(*({p.key for p in b.positions} for _, _, b in built))
            bases[name] = [
                {
                    "delay": delay,
                    **book.summary(found, params, seed=address),
                    "same": _short([p for p in found.positions if p.key in everywhere]),
                }
                for delay, params, found in built
            ]
        rows = (
            await session.execute(
                select(
                    rs.c.signal_key,
                    rs.c.mint,
                    rs.c.signal_at,
                    rs.c.market_phase,
                    rs.c.token_age,
                    rs.c.liquidity,
                    rs.c.market_kind,
                    rs.c.security,
                    rs.c.features,
                    rs.c.outcomes["wallet"].label("wallet"),
                )
                .where(rs.c.protocol == rules.PROTOCOL, rs.c.variant == "A1", *mine)
                .order_by(rs.c.signal_at.desc())
            )
        ).all()
        joint = (
            await session.execute(
                select(rs.c.signal_key, rs.c.mint, rs.c.signal_at, rs.c.wallets, rs.c.features)
                .where(
                    rs.c.protocol == rules.PROTOCOL,
                    rs.c.variant == rules.STRATEGIES["B"]["primary"],
                    cast(rs.c.wallets, String).like(f'%"{address}"%'),
                )
                .order_by(rs.c.signal_at.desc())
                .limit(20)
            )
        ).all()
    holds = [r.wallet["hold_seconds"] for r in rows if (r.wallet or {}).get("hold_seconds")]
    returns = [r.features["return_60"] for r in rows if r.features.get("return_60") is not None]
    partial = sum(1 for r in rows if (r.wallet or {}).get("sells", 0) > 1)
    added = sum(1 for r in rows if (r.wallet or {}).get("buys", 0) > 1)
    again = sum(1 for r in rows if (r.features.get("wallet") or {}).get("reentry"))
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "address": address,
        "query": query.__dict__,
        "signals": len(rows),
        "bases": bases,
        "entries": {
            "market_phase": dict(Counter(r.market_phase for r in rows)),
            "market_kind": dict(Counter(r.market_kind for r in rows)),
            "token_age": dict(Counter(_age_group(r.token_age) for r in rows)),
            "liquidity": dict(Counter(_liquidity_group(r.liquidity) for r in rows)),
            "return_60_median": round(median(returns), 5) if returns else None,
        },
        "exits": {
            "hold_median": median(holds) if holds else None,
            "staged_sales": partial,
            "added_buys": added,
            "reentries": again,
            "still_open": sum(1 for r in rows if (r.wallet or {}).get("status") == "OPEN"),
        },
        "consensus": [
            {
                "key": r.signal_key,
                "mint": r.mint,
                "at": utc(r.signal_at).isoformat(),
                "wallets": len(r.wallets),
                "voices": (r.features.get("consensus") or {}).get("voices"),
            }
            for r in joint
        ],
        "examples": [
            {
                "key": r.signal_key,
                "mint": r.mint,
                "at": utc(r.signal_at).isoformat(),
                "security": r.security,
                "market_phase": r.market_phase,
                "wallet": r.wallet,
            }
            for r in rows[:10]
        ],
        "reasons": book.REASONS,
        "trade_release": "NOT_GRANTED",
    }


# --------------------------------------------------------------------------- methodology


async def methodology(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    """The frozen rules, the data sources, the open data need and the agents' contract."""
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return {**missing, "rules": rules.document()}

        async def build() -> dict[str, Any]:
            return {
                "sources": await sources.market_data(session),
                "observation_need": await sources.observation_need(session, now),
            }

        body = await _cached(session, ("methodology", _hour(now)), build)
        protocol = await _protocol(session)
    return {
        "available": True,
        "generated_at": now.isoformat(),
        "protocol": protocol,
        "rules": rules.document(),
        "strategies": rules.STRATEGIES,
        "agents": agents.contract(rules.PROTOCOL),
        "previous_agent_decisions": {
            "comparable": False,
            "reason": "Frühere Agentenentscheidungen nutzten andere Beträge, Ausstiege und "
            "Limits und betreffen nur wenige Märkte; ein Vergleich wäre keiner.",
        },
        "reasons": book.REASONS,
        "trade_release": "NOT_GRANTED",
        **body,
    }


__all__ = [
    "Query",
    "methodology",
    "overview",
    "patterns",
    "sensitivity",
    "signal",
    "signals",
    "strategy",
    "validation",
    "wallet",
    "wallet_results",
]
