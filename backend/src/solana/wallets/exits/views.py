"""Read-only views of the exit comparison (schema v12).

Every figure is priced from stored exits with the requested parameters by the
functions the validation uses. Opening the page computes no exits and asks no
provider.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.exits import rules, runner
from src.solana.wallets.exits.evidence import GAPS
from src.solana.wallets.research import book, stats
from src.solana.wallets.research import rules as research
from src.solana.wallets.research import runner as research_runner
from src.solana.wallets.research import views as rv
from src.solana.wallets.research.history import utc

SAMPLES: Final = ("complete", "all")  # the same cases for every exit / whatever has a price
MARKETS: Final = ("any", "curve", "migrated")
SOURCES: Final = ("any", "trades", "states")
MAX_PICKED: Final = 4
MAX_PAGE: Final = 100
NAMES: Final[dict[str, str]] = {
    "A2": "A Wallet-Nachbildung",
    "B3_60": "B Wallet-Konsens",
    "C": "C Marktmuster",
    "M": "Einfaches Momentum",
    "RANDOM": "Zufälliger Einstieg",
}


@dataclass(frozen=True)
class ExitQuery:
    variant: str = "A2"
    period: str = "30d"
    delay: int = int(research.PRIMARY["delay"])
    size: int = int(research.PRIMARY["size"])
    cost: str = str(research.PRIMARY["cost"])
    security: str = "proven"
    sample: str = "complete"
    phase: str = "all"
    family: str = "ALL"
    market: str = "any"
    market_phase: str = "any"
    source: str = "any"
    wallet: str = ""

    def __post_init__(self) -> None:
        allowed: tuple[tuple[Any, Any, str], ...] = (
            (self.variant, rules.VARIANTS, "variant"),
            (self.period, rv.PERIODS, "period"),
            (self.delay, rules.DELAYS, "delay"),
            (self.size, research.SIZES, "size"),
            (self.cost, research.COSTS, "cost"),
            (self.security, ("proven", "theoretical"), "security"),
            (self.sample, SAMPLES, "sample"),
            (self.phase, ("all", "dev", "forward"), "phase"),
            (self.family, ("ALL", *rules.FAMILIES), "family"),
            (self.market, MARKETS, "market"),
            (self.market_phase, rv.MARKET_PHASES, "market_phase"),
            (self.source, SOURCES, "source"),
        )
        for value, options, name in allowed:
            if value not in options:
                raise ValueError(f"unknown {name}: {value}")

    @property
    def params(self) -> book.Params:
        return book.Params(delay=self.delay, size=self.size, cost=self.cost, basis=self.security)

    @property
    def codes(self) -> list[str]:
        """The reference is always there: every exit is read against it."""
        return [
            code
            for code, rule in rules.EXITS.items()
            if rules.applies(code, self.variant)
            and (self.family in ("ALL", rule["family"]) or code == rules.REFERENCE)
        ]

    def conditions(self, now: datetime) -> list[Any]:
        eo, days = t.exit_outcomes, rv.PERIODS[self.period]
        found: list[Any] = []
        if days is not None:
            found.append(eo.c.signal_at >= now - timedelta(days=days))
        if self.phase != "all":
            found.append(eo.c.phase == self.phase.upper())
        if self.market_phase != "any":
            found.append(eo.c.market_phase == self.market_phase)
        if self.wallet:
            found.append(eo.c.lead_wallet == self.wallet)
        if self.market != "any":
            migrated = eo.c.mint.in_(select(t.market_pools.c.mint))
            found.append(migrated if self.market == "migrated" else ~migrated)
        if self.source != "any":
            basis = eo.c.evidence[("e", str(self.delay), "b")].as_string()
            states = basis.in_(("ACCOUNT_STATE", "POOL_STATE"))
            found.append(states if self.source == "states" else ~states)
        return found


async def ready(session: AsyncSession) -> dict[str, Any] | None:
    if not await runner.available(session):
        return {
            "available": False,
            "reason": f"WALLET_SCHEMA_BELOW_{runner.SCHEMA}: the exits need wallet schema "
            f"{runner.SCHEMA}",
        }
    if await research_runner.protocol_row(session, rules.PROTOCOL) is None:
        return {
            "available": False,
            "reason": "NO_FROZEN_PROTOCOL: the exit comparison was not activated yet",
        }
    return None


async def _books(session: AsyncSession, query: ExitQuery, now: datetime) -> dict[str, book.Book]:
    """The book of every exit on the chosen sample."""
    last = await research_runner.get_state(session, runner.LAST_RUN) or {}

    async def build() -> dict[str, book.Book]:
        cases = await runner.load_cases(
            session,
            [query.variant],
            query.codes,
            query.params,
            conditions=query.conditions(now),
            watched=rules.COMPARE_SECONDS if query.sample == "complete" else 0,
        )
        books = {code: book.build(query.variant, c, query.params) for (_, code), c in cases.items()}
        if query.sample == "all":
            return books
        # An exit that needs more than the sample proves (600 s, or the traders)
        # would empty the shared sample of the others: it stays on fewer cases.
        shared = book.common_cases({code: b for code, b in books.items() if _shares(code)})
        return {code: book.restrict(b, shared) for code, b in books.items()}

    key = ("exits", str(last.get("started_at")), query, rv._hour(now))
    found: dict[str, book.Book] = await rv._cached(session, key, build)
    return found


def _longer(code: str) -> bool:
    return int(rules.EXITS[code].get("seconds") or 0) > rules.COMPARE_SECONDS


def _shares(code: str) -> bool:
    return not _longer(code) and not rules.needs_traders(code)


async def _paths(
    session: AsyncSession, keys: Sequence[str], delay: int
) -> dict[str, dict[str, Any]]:
    eo = t.exit_outcomes
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(keys), 500):
        rows = await session.execute(
            select(eo.c.signal_key, eo.c.outcomes[("p", str(delay))].label("path")).where(
                eo.c.protocol == rules.PROTOCOL, eo.c.signal_key.in_(keys[start : start + 500])
            )
        )
        found |= {r.signal_key: r.path for r in rows.all() if r.path}
    return found


def _against(mine: book.Book, reference: book.Book) -> dict[str, Any]:
    """Same signals, both priced: what this exit saved and what it gave away."""
    other = {p.key: p.net for p in reference.positions}
    pairs = [(p.net, other[p.key]) for p in mine.positions if p.key in other]
    return {
        "pairs": len(pairs),
        "losses_avoided": sum(m - r for m, r in pairs if r < 0 and m > r),
        "gains_missed": sum(r - m for m, r in pairs if r > 0 and m < r),
        "better": sum(1 for m, r in pairs if m > r),
        "worse": sum(1 for m, r in pairs if m < r),
    }


def _row(
    code: str,
    items: book.Book,
    reference: book.Book,
    query: ExitQuery,
    paths: Mapping[str, Mapping[str, Any]],
    cutoff: datetime,
) -> dict[str, Any]:
    rule = rules.EXITS[code]
    seed = f"exits|{code}|{query}"
    positions = items.positions
    result = book.summary(items, query.params, seed=seed)
    left = [
        paths[p.key]["mfe"] - p.net / p.size
        for p in positions
        if p.key in paths and p.size
    ]  # fmt: skip
    forward = [p for p in positions if p.entry_at - timedelta(seconds=query.delay) >= cutoff]
    primary = rules.PRIMARY.get(query.variant, {})
    return {
        "code": code,
        "name": rule["name"],
        "rule": rule["rule"],
        "family": rule["family"],
        "reference": code == rules.REFERENCE,
        "longer": _longer(code),  # needs more than the shared sample's 300 s
        "needs_traders": rules.needs_traders(code),
        "primary": primary.get("exit") == code,
        "figures": result["figures"],
        "signals": result["signals"],
        "entries": result["entries_proven"],
        "exit_missing": result["funnel"]["EXIT_UNKNOWN"],
        "exit_missing_share": result["exit_missing_share"],
        "worst_case_net": result["worst_case_net"],
        "triggers": dict(Counter(j.detail for j in items.judged if j.reason == book.COUNTED)),
        "left_on_table_median": round(median(left), 4) if left else None,
        "against_reference": {
            **_against(items, reference),
            "difference": None
            if code == rules.REFERENCE
            else stats.difference(positions, reference.positions, seed),
        },
        "forward": {
            "positions": len(forward),
            "net": sum(p.net for p in forward) if forward else None,
        },
    }


def _warnings(rows: Sequence[Mapping[str, Any]], query: ExitQuery) -> list[str]:
    counts = {r["figures"]["positions"] for r in rows if _shares(r["code"])}
    traders = {r["figures"]["positions"] for r in rows if r["needs_traders"]}
    found = []
    if traders - counts:
        found.append("TRADERS_NOT_PROVEN")
    if len(counts) > 1:
        found.append("DIFFERENT_CASE_COUNTS")
    if query.sample == "all":
        found.append("WAITING_RULES_FAVOURED")
    if query.security == "theoretical":
        found.append("SECURITY_NOT_PROVEN")
    if max(counts, default=0) < research.VALIDATION_MINIMUMS[24]["positions"]:
        found.append("FEW_CASES")
    return found


async def comparison(
    sessions: async_sessionmaker[AsyncSession],
    query: ExitQuery,
    *,
    now: datetime,
    picked: Sequence[str] = (),
) -> dict[str, Any]:
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        protocol = await research_runner.protocol_row(session, rules.PROTOCOL)
        cutoff = utc(protocol.cutoff_at)
        books = await _books(session, query, now)
        reference = books[rules.REFERENCE]
        keys = sorted({p.key for b in books.values() for p in b.positions})
        paths = await _paths(session, keys, query.delay)
        rows = [_row(c, b, reference, query, paths, cutoff) for c, b in books.items()]
        wanted = [c for c in picked if c in books][:MAX_PICKED] or _default(query)
        excursions = [paths[k] for k in keys if k in paths]
        return {
            "available": True,
            "protocol": rules.PROTOCOL,
            "cutoff_at": cutoff.isoformat(),
            "query": {**query.__dict__, "size": query.size / 1_000_000_000},
            "exits": rows,
            "warnings": _warnings(rows, query),
            "curves": {code: stats.curve(books[code].positions) for code in wanted},
            "excursion": {
                "cases": len(excursions),
                "mfe_median": _median([p["mfe"] for p in excursions]),
                "mae_median": _median([p["mae"] for p in excursions]),
                "mfe_at_median": _median([p["mfe_at"] for p in excursions]),
            },
            "funnel": book.build(
                query.variant, [j.case for j in reference.judged], query.params
            ).funnel(),
            "reach": await reach(session, query, now),
            "validation": await _validation(session),
            "last_run": await research_runner.get_state(session, runner.LAST_RUN),
            "options": options(),
        }


def _default(query: ExitQuery) -> list[str]:
    primary = rules.PRIMARY.get(query.variant, {}).get("exit")
    return [c for c in dict.fromkeys((rules.REFERENCE, primary)) if c in query.codes]


def _median(values: Sequence[float]) -> float | None:
    return round(float(median(values)), 5) if values else None


async def reach(session: AsyncSession, query: ExitQuery, now: datetime) -> dict[str, Any]:
    """How far the evidence of these signals reaches, at the primary delay."""
    eo = t.exit_outcomes
    rows = (
        await session.execute(
            select(eo.c.stage, eo.c.gap, func.count())
            .where(
                eo.c.protocol == rules.PROTOCOL,
                eo.c.variant == query.variant,
                *replace(query, source="any").conditions(now),
            )
            .group_by(eo.c.stage, eo.c.gap)
        )
    ).all()
    stages, gaps = Counter[str](), Counter[str]()
    for stage, gap, count in rows:
        stages[stage] += int(count)
        if gap is not None:
            gaps[gap] += int(count)
    return {
        "signals": sum(stages.values()),
        "stages": dict(stages),
        "gaps": dict(gaps),
        "gap_names": GAPS,
        "delay": research.PRIMARY["delay"],
    }


async def _validation(session: AsyncSession) -> dict[str, Any]:
    rv_table = t.research_validation
    protocol = await research_runner.protocol_row(session, rules.PROTOCOL)
    done = {
        r.horizon_hours: r
        for r in (
            await session.execute(select(rv_table).where(rv_table.c.protocol == rules.PROTOCOL))
        ).all()
    }
    cutoff = utc(protocol.cutoff_at)
    return {
        "hypotheses": [
            {"variant": v, "name": NAMES[v], **item, "exit_name": rules.EXITS[item["exit"]]["name"]}
            for v, item in rules.PRIMARY.items()
        ],
        "horizons": [
            {
                "hours": hours,
                "due_at": (
                    cutoff + timedelta(hours=hours, seconds=research.SETTLE_SECONDS)
                ).isoformat(),
                "state": "EVALUATED" if hours in done else "VALIDATION_PENDING",
                "evaluated_at": utc(done[hours].evaluated_at).isoformat()
                if hours in done
                else None,
                "verdicts": {
                    v: r["verdict"]
                    for v, r in done[hours].results["bases"]["proven"].items()
                }
                if hours in done
                else {},
            }
            for hours in rules.HORIZONS_HOURS
        ],
    }  # fmt: skip


async def cases(
    sessions: async_sessionmaker[AsyncSession],
    query: ExitQuery,
    *,
    now: datetime,
    picked: Sequence[str] = (),
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """The single cases with the result of each picked exit side by side."""
    limit = max(1, min(limit, MAX_PAGE))
    async with sessions() as session:
        missing = await ready(session)
        if missing is not None:
            return missing
        books = await _books(session, query, now)
        chosen = [c for c in picked if c in books][:MAX_PICKED] or _default(query)
        results: dict[str, dict[str, Any]] = {}
        for code in chosen:
            for judged in books[code].judged:
                slot = results.setdefault(judged.case.key, {"case": judged.case, "exits": {}})
                p = judged.position
                slot["exits"][code] = {
                    "reason": judged.reason,
                    "detail": judged.detail,
                    "net": None if p is None else p.net,
                    "held": None if p is None else int((p.exit_at - p.entry_at).total_seconds()),
                }
        shown = [r for r in results.values() if any(e["net"] is not None for e in
                                                    r["exits"].values())]  # fmt: skip
        shown.sort(key=lambda r: (r["case"].signal_at, r["case"].key), reverse=True)
        page = shown[offset : offset + limit]
        paths = await _paths(session, [r["case"].key for r in page], query.delay)
    return {
        "available": True,
        "picked": chosen,
        "total": len(shown),
        "offset": offset,
        "limit": limit,
        "cases": [
            {
                "key": r["case"].key,
                "mint": r["case"].mint,
                "signal_at": r["case"].signal_at.isoformat(),
                "wallet": r["case"].lead,
                "exits": r["exits"],
                "mfe": (paths.get(r["case"].key) or {}).get("mfe"),
                "mae": (paths.get(r["case"].key) or {}).get("mae"),
                "seconds": (paths.get(r["case"].key) or {}).get("seconds"),
            }
            for r in page
        ],
    }


def options() -> dict[str, Any]:
    return {
        "variants": [{"key": v, "name": NAMES[v]} for v in rules.VARIANTS],
        "families": rules.FAMILIES,
        "delays": rules.DELAYS,
        "sizes": [s / 1_000_000_000 for s in research.SIZES],
        "costs": list(research.COSTS),
        "periods": list(rv.PERIODS),
        "samples": SAMPLES,
        "markets": MARKETS,
        "market_phases": rv.MARKET_PHASES,
        "sources": SOURCES,
        "max_picked": MAX_PICKED,
    }


__all__ = ["ExitQuery", "cases", "comparison", "options", "reach", "ready"]
