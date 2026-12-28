"""What the recordings can prove, per source, and what is missing for more.

`market_data` counts from the wallet memory: which historical market states
exist, when each became known and what it may be used for. `observation_need`
sizes the one gap that keeps every current market out of the main evaluation:
no security reading. It plans, it requests nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.live.costs import HELIUS_RESERVED_CREDITS
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

PRODUCTIVE_TRADES: Final = 20  # a market worth one security reading
READS_PER_CHECK: Final = ("getMultipleAccounts", "getTokenLargestAccounts")
LATE_SECONDS: Final = 60  # known later than this after the block: afterwards-known

SOURCES: Final[dict[str, dict[str, str]]] = {
    "stream": {
        "name": "Discovery-Stream",
        "states": "Reserven nach jedem gesehenen Trade des beobachteten Marktes",
        "missing": "alles vor Beginn und nach Ende der Beobachtung (Median wenige Sekunden)",
        "use": "Signale und Preise",
    },
    "journal": {
        "name": "Pilot-Aufzeichnungen",
        "states": "Reserven nach jedem gesehenen Trade; Beginn und Ende der Beobachtung belegt",
        "missing": "nur ein Handelstag; Märkte nach Regeln der Piloten ausgewählt",
        "use": "Signale und Preise; einzige Quelle mit Sicherheitsnachweis",
    },
    "provider": {
        "name": "Nachgeladene Wallet-Transaktionen",
        "states": "Reserven nach den Trades einzelner Wallets",
        "missing": "Trades anderer Wallets; Reihenfolge nur bei lückenloser Kette belegt",
        "use": "nur Preise, nie Signale (geladen, weil die Wallet interessant war)",
    },
    "amm": {
        "name": "PumpSwap-Trades",
        "states": "nur Beträge des Trades",
        "missing": "Pool-Reserven vor und nach dem Trade, alle übrigen Pool-Trades",
        "use": "keine Simulation: ein gelesener Trade belegt keinen ausführbaren Preis",
    },
}


def _group() -> Any:
    tr = t.trades
    return case(
        (tr.c.curve_kind.like("PUMP_AMM%"), "amm"),
        (tr.c.source_key.like("stream:%"), "stream"),
        (tr.c.source_key.like("journal:%"), "journal"),
        else_="provider",
    )


async def market_data(session: AsyncSession) -> list[dict[str, Any]]:
    tr = t.trades
    group = _group().label("source")
    rows = (
        await session.execute(
            select(
                group,
                func.count(),
                func.count(func.distinct(tr.c.mint)),
                func.sum(case((tr.c.curve_kind == "STANDARD", 1), else_=0)),
                func.min(tr.c.event_time),
                func.max(tr.c.event_time),
            ).group_by(group)
        )
    ).all()
    found = {r[0]: r for r in rows}
    out = []
    for key, text in SOURCES.items():
        r = found.get(key)
        out.append(
            {
                "source": key,
                **text,
                "trades": 0 if r is None else int(r[1]),
                "markets": 0 if r is None else int(r[2]),
                "standard_trades": 0 if r is None else int(r[3] or 0),
                "first_at": None if r is None else utc(r[4]).isoformat(),
                "last_at": None if r is None else utc(r[5]).isoformat(),
            }
        )
    return out


async def observation_need(session: AsyncSession, now: datetime) -> dict[str, Any]:
    """Security readings for productive markets only: calls and credits per day."""
    tr = t.trades
    since = now - timedelta(days=7)
    per_market = (
        select(tr.c.mint, func.count().label("n"), func.min(tr.c.event_time).label("first"))
        .where(
            tr.c.source_key.like("stream:%"),
            tr.c.curve_kind == "STANDARD",
            tr.c.event_time >= since,
        )
        .group_by(tr.c.mint)
        .subquery()
    )
    everything, productive, first = (
        await session.execute(
            select(
                func.count(),
                func.sum(case((per_market.c.n >= PRODUCTIVE_TRADES, 1), else_=0)),
                func.min(per_market.c.first),
            )
        )
    ).one()
    proven = await session.scalar(select(func.count(func.distinct(t.market_security.c.mint))))
    days = max(1.0, (now - utc(first)).total_seconds() / 86_400) if first is not None else 1.0
    a_day = round(int(productive or 0) / days, 1)
    reserved = sum(HELIUS_RESERVED_CREDITS.get(m, 10) for m in READS_PER_CHECK)
    return {
        "status": "NOT_REQUESTED",
        "markets_with_security": int(proven or 0),
        "standard_markets_7d": int(everything or 0),
        "productive_markets_7d": int(productive or 0),
        "observed_days": round(days, 2),
        "productive_per_day": a_day,
        "threshold_trades": PRODUCTIVE_TRADES,
        "methods": list(READS_PER_CHECK),
        "calls_per_day": round(a_day * len(READS_PER_CHECK), 1),
        "expected_credits_per_day": round(a_day * len(READS_PER_CHECK), 1),
        "reserved_credits_per_day": round(a_day * reserved, 1),
        "needs_approval": True,
        "why": "Ohne Sicherheitsnachweis ist kein heutiger Markt ein zulässiger Einstieg; die "
        "Vorwärtsprüfung mit belegter Sicherheit bleibt sonst leer.",
    }


__all__ = ["SOURCES", "market_data", "observation_need"]
