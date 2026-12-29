"""The existing strategies per kind of market. Reads the frozen research; changes nothing in it.

Every stored signal belongs to exactly one segment, decided from what was known
at the signal: its own recorded age and liquidity, and an evaluation of the
market that was made before it and is no older than 15 minutes. So the segments
of a variant add up to that variant, and no market gets into "established"
because it became so later. The random sample lies across the segments and is
shown apart from them.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import groups, rules
from src.solana.markets import sql as m
from src.solana.wallets import sql as t
from src.solana.wallets.research import book, runner
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.history import utc

KEY: Final = "segments"
VERSION: Final = "mi-segments-1"
SEGMENTS: Final[dict[str, str]] = {
    "ESTABLISHED": "Etablierte Token",
    "PERSISTENT": "Dauerhaft aktive Token",
    "REACTIVATED": "Reaktivierte Token",
    "OLDER_LIQUID": "Ältere liquide Token",
    "OLDER_UNPROVEN": "Älter als 24 Stunden, Liquidität nicht belegt",
    "YOUNG": "Junge Token, 1 bis 24 Stunden",
    "FRESH": "Frische Launches, unter 1 Stunde",
    "AGE_UNKNOWN": "Alter unbekannt",
}
SAMPLE: Final = "RANDOM_SAMPLE"
SAMPLE_NAME: Final = "Zufällige Vergleichsstichprobe"
VARIANTS: Final = tuple(s["primary"] for s in research.STRATEGIES.values())
MIN_TOKENS: Final = 25  # as the research's own robustness floor
MIN_POSITIONS: Final = 60


@dataclass(frozen=True)
class Past:
    """An evaluation, and until when later passes found the same without a break."""

    as_of: datetime
    confirmed_at: datetime
    classes: Mapping[str, bool | None]


def segment(age: int | None, past: Past | None, signal_at: datetime) -> str:
    known: Mapping[str, bool | None] = {}
    limit = timedelta(seconds=rules.EVALUATION_MAX_AGE)
    if past is not None and past.as_of <= signal_at <= past.confirmed_at + limit:
        known = past.classes
    if age is None:
        return "AGE_UNKNOWN"
    if known.get("ESTABLISHED"):
        return "ESTABLISHED"
    if known.get("PERSISTENT"):
        return "PERSISTENT"
    if known.get("REDISCOVERED"):
        return "REACTIVATED"
    if age >= rules.OLDER_MIN_AGE:
        return "OLDER_LIQUID" if known.get("OLDER_LIQUID") else "OLDER_UNPROVEN"
    return "YOUNG" if age >= 3_600 else "FRESH"


async def assignments(session: AsyncSession, protocol: str) -> dict[str, tuple[str, str]]:
    """signal key -> (segment, mint), by evaluations of the rules in force alone."""
    history: dict[str, list[Past]] = defaultdict(list)
    sh, rs = m.score_history, t.research_signals
    signalled = select(rs.c.mint).where(rs.c.protocol == protocol, rs.c.variant.in_(VARIANTS))
    for r in await session.execute(
        select(sh.c.mint, sh.c.as_of, sh.c.confirmed_at, sh.c.classes)
        .where(sh.c.rules_version == rules.VERSION, sh.c.mint.in_(signalled))
        .order_by(sh.c.as_of)
    ):
        history[r.mint].append(Past(utc(r.as_of), utc(r.confirmed_at), dict(r.classes)))
    found = {}
    for r in await session.execute(
        select(rs.c.signal_key, rs.c.mint, rs.c.signal_at, rs.c.token_age).where(
            rs.c.protocol == protocol, rs.c.variant.in_(VARIANTS)
        )
    ):
        at = utc(r.signal_at)
        known = history.get(r.mint, [])
        index = bisect_right([p.as_of for p in known], at) - 1
        past = known[index] if index >= 0 else None
        found[r.signal_key] = (segment(r.token_age, past, at), r.mint)
    return found


def _row(
    part: book.Book, params: book.Params, merged: Mapping[str, str], name: str
) -> dict[str, Any]:
    result = book.summary(part, params, seed=f"{VERSION}|{name}")
    funnel, figures = result["funnel"], result["figures"]
    leads = {j.case.lead for j in part.judged if j.reason == book.COUNTED and j.case.lead}
    tokens, positions = int(figures.get("tokens") or 0), int(figures.get("positions") or 0)
    enough = tokens >= MIN_TOKENS and positions >= MIN_POSITIONS
    return {
        "markets": result["signal_tokens"],
        "signals": result["signals"],
        "security_checked": result["security_checked"],
        "entries": result["entries_proven"],
        "exits": funnel[book.COUNTED],
        "not_executable": funnel["LIQUIDITY"] + funnel["UNSUPPORTED_MARKET"],
        "missing_prices": funnel["ENTRY_UNKNOWN"] + funnel["EXIT_UNKNOWN"],
        "coverage": result["coverage"],
        "net": figures.get("net"),
        "median": figures.get("median"),
        "hit_rate": figures.get("hit_rate"),
        "profit_factor": figures.get("profit_factor"),
        "max_drawdown": figures.get("max_drawdown"),
        "hold_mean": figures.get("hold_mean"),
        "positions": positions,
        "tokens": tokens,
        "interval": figures.get("interval"),
        "robustness": figures.get("robustness", "NOT_ASSESSABLE"),
        "independent_leads": groups.independent(leads, merged) if leads else None,
        "worst_case_net": result["worst_case_net"],
        "assessable": enough,
        "verdict": "ASSESSABLE" if enough else "NO_SIGNALS" if not part.judged else "TOO_FEW_CASES",
    }


def split(
    whole: book.Book, assigned: Mapping[str, tuple[str, str]]
) -> tuple[dict[str, book.Book], book.Book]:
    """One book, judged once with its capital limit, then divided: nothing counts twice."""
    parts = {key: book.Book(whole.variant) for key in SEGMENTS}
    sample = book.Book(whole.variant)
    for judged in whole.judged:
        key, mint = assigned[judged.case.key]
        parts[key].judged.append(judged)
        if rules.in_sample(mint):
            sample.judged.append(judged)
    return parts, sample


async def compute(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    protocol: str = research.PROTOCOL,
) -> dict[str, Any]:
    async with sessions() as session:
        assigned = await assignments(session, protocol)
        hints = [
            list(r.members)
            for r in await session.execute(
                select(t.relation_hints.c.members).where(
                    t.relation_hints.c.current.is_(True),
                    t.relation_hints.c.kind.in_(groups.JOINT_KINDS),
                )
            )
        ]
        merged = groups.clusters(hints)
        delays: dict[str, Any] = {}
        for delay in research.DELAYS:
            params = book.Params(delay=delay)
            cases = await runner.load_cases(session, VARIANTS, params, protocol=protocol)
            strategies = {}
            for variant in VARIANTS:
                known = [c for c in cases[variant] if c.key in assigned]
                whole = book.build(variant, known, params)
                parts, sample = split(whole, assigned)
                strategies[variant] = {
                    "segments": {
                        key: _row(part, params, merged, f"{variant}|{key}")
                        for key, part in parts.items()
                    },
                    "sample": _row(sample, params, merged, f"{variant}|{SAMPLE}"),
                    "total": _row(whole, params, merged, f"{variant}|ALL"),
                }
            delays[str(delay)] = strategies
    return {
        "at": now.isoformat(),
        "version": VERSION,
        "rules": rules.VERSION,
        "protocol": protocol,
        "primary": {k: v for k, v in research.PRIMARY.items() if k != "delay"},
        "names": {**SEGMENTS, SAMPLE: SAMPLE_NAME},
        "variants": {
            s["primary"]: {"letter": k, "name": s["name"]} for k, s in research.STRATEGIES.items()
        },
        "delays": delays,
        "floor": {"tokens": MIN_TOKENS, "positions": MIN_POSITIONS},
    }
