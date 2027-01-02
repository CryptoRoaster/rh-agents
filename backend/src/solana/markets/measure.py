"""The recorded observation as the simulation's input, and what really happened. Reads only."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, case, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import simulate
from src.solana.markets import sql as m
from src.solana.markets.scenarios import scenarios
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

STREAM: Final = "stream:helius-logs:"
KEY: Final = "simulation"
LONGEST: Final = timedelta(days=1)  # how long before an extension its connection may have begun
FEED: Final = "PUMPPORTAL_NEW_TOKEN"  # as in `register`: a message that a token is new
GRACE: Final = timedelta(seconds=5)  # the last trades are stored just after the end


async def measured(
    session: AsyncSession,
    sessions_full: Sequence[tuple[datetime, datetime]],
    until: datetime | None = None,
) -> simulate.Measured:
    """`sessions_full`: the connections that ended because their bytes were used, each
    exactly `SESSION_BYTES`, so the bytes of a message follow from their messages. `until`:
    only what was written by then."""
    mw, sw = t.market_watches, t.state_watches
    watched = [] if until is None else [mw.c.recorded_at <= until]
    traded = [] if until is None else [t.trades.c.imported_at <= until]
    followed = [] if until is None else [sw.c.recorded_at <= until]
    created: Any = m.markets.c.token_created_at
    known: Any = mw.join(m.markets, m.markets.c.mint == mw.c.mint)
    if until is not None:
        # The register fills this in later and keeps no moment for it: so as it does, a proven
        # start before the feed's word, but each from its own record, if that was there.
        dm, wl = t.discovery_markets, t.launches
        known = mw.outerjoin(
            dm, and_(dm.c.mint == mw.c.mint, dm.c.source == FEED, dm.c.first_seen_at <= until)
        ).outerjoin(
            wl,
            and_(wl.c.mint == mw.c.mint, wl.c.first_known_at <= until, wl.c.updated_at <= until),
        )
        created = case((wl.c.launched_at.is_not(None), wl.c.launched_at), else_=dm.c.first_seen_at)
    rows = (
        await session.execute(
            select(
                mw.c.mint,
                mw.c.subscribed_at,
                mw.c.ended_at,
                mw.c.end_reason,
                mw.c.messages,
                mw.c.trades,
                created.label("token_created_at"),
            )
            .select_from(known)
            .where(mw.c.source_key.like(f"{STREAM}%"), *watched)
            .order_by(mw.c.watch_key)  # what is drawn from them must not hang on their place
        )
    ).all()
    # A wallet is new in the watch in which it was first known at all.
    wa = t.wallet_activity
    first: dict[str, list[datetime]] = {}
    for r in await session.execute(
        select(t.trades.c.mint, t.trades.c.wallet, t.trades.c.known_at)
        .join(wa, wa.c.address == t.trades.c.wallet)
        .where(t.trades.c.known_at == wa.c.first_known_at, *traded)
        .distinct()
    ):
        first.setdefault(r.mint, []).append(utc(r.known_at))
    draws: dict[str, list[simulate.Draw]] = {"all": [], "fresh": [], "young": []}
    inside = 0
    for r in rows:
        start, end = utc(r.subscribed_at), utc(r.ended_at)
        seconds = max(1.0, (end - start).total_seconds())
        if any(a <= start and start <= b for a, b in sessions_full):
            inside += int(r.messages)
        new = sum(1 for at in first.get(r.mint, ()) if start <= at <= end + GRACE)
        draw = simulate.Draw(
            seconds,
            int(r.messages),
            new,
            int(r.trades),
            r.end_reason.startswith("CONNECTION_ENDED"),
        )
        draws["all"].append(draw)
        if r.token_created_at is not None:
            age = (start - utc(r.token_created_at)).total_seconds()
            if age < 3_600:
                draws["fresh"].append(draw)
            elif age < 86_400:
                draws["young"].append(draw)
    notes = []
    per_message = 0.0
    if inside and sessions_full:
        per_message = simulate.SESSION_BYTES * len(sessions_full) / inside
    else:
        notes.append("BYTES_PER_MESSAGE_NOT_MEASURED")
    rates: dict[str, float | None] = {"PUMP_AMM": None, "CURVE": None}
    markets = Counter[str]()
    seconds_of, bytes_of = Counter[str](), Counter[str]()
    seen: set[tuple[str, str]] = set()
    for r in await session.execute(
        select(sw.c.mint, sw.c.venue, sw.c.subscribed_at, sw.c.ended_at, sw.c.bytes).where(
            *followed
        )
    ):
        seconds_of[r.venue] += round((utc(r.ended_at) - utc(r.subscribed_at)).total_seconds())
        bytes_of[r.venue] += int(r.bytes)
        if (r.venue, r.mint) not in seen:
            seen.add((r.venue, r.mint))
            markets[r.venue] += 1
    for venue in rates:
        if seconds_of[venue] >= 3_600:
            rates[venue] = bytes_of[venue] / seconds_of[venue] * 3_600
    return simulate.Measured(
        draws, per_message, rates["PUMP_AMM"], rates["CURVE"], markets["PUMP_AMM"], notes
    )


async def connections(
    budget: async_sessionmaker[AsyncSession], since: datetime
) -> list[dict[str, Any]]:
    """The discovery's settled connections from the ledger (read only), those that began
    since then. An extension belongs to the connection it was reserved in. If that one began
    earlier, or is not settled, neither of the two is here."""
    from src.solana.providerbudget.sql import reservations as rv

    async with budget() as session:
        rows = await session.execute(
            select(rv.c.created_at, rv.c.settled_at, rv.c.outcome, rv.c.reserved)
            .where(
                rv.c.consumer == "DISCOVERY",
                rv.c.method == "websocket",
                rv.c.created_at >= since - LONGEST,
                rv.c.settled_at.is_not(None),
            )
            .order_by(rv.c.created_at)
        )
        found: list[dict[str, Any]] = []
        for r in rows:
            if str(r.outcome) == "EXTENDED":
                # More credits for the connection that was open: no connection of its own.
                at = utc(r.created_at)
                own = next((c for c in reversed(found) if c["start"] <= at <= c["end"]), None)
                if own is not None:
                    own["reserved"] += int(r.reserved)
                    own["extensions"] = own.get("extensions", 0) + 1
                continue
            found.append(
                {
                    "start": utc(r.created_at),
                    "end": utc(r.settled_at),
                    "outcome": str(r.outcome),
                    "reserved": int(r.reserved),
                }
            )
        return [c for c in found if c["start"] >= since]


def full_bytes(connection: Mapping[str, Any]) -> bool:
    """It used up `dc.SESSION_BYTES`. An extended one used more, and how many more nobody
    recorded with it; one of another size reserved other credits; one that kept some free
    says so in its outcome."""
    return (
        connection["outcome"] == "SESSION_BYTES"
        and not connection.get("extensions")
        and connection["reserved"] == simulate.SESSION_CREDITS
    )


def actual(items: Sequence[dict[str, Any]], market_seconds: float) -> dict[str, Any]:
    """The recorded operation as it ran: the measured counterpart of variant A."""
    if not items:
        return {"status": "NOT_MEASURED"}
    outcomes = Counter(i["outcome"].split(":")[0] for i in items)
    seconds = {
        key: round(
            sum(
                (i["end"] - i["start"]).total_seconds()
                for i in items
                if i["outcome"].split(":")[0] == key
            )
        )
        for key in outcomes
    }
    credits = sum(i["reserved"] for i in items)
    span = (items[-1]["end"] - items[0]["start"]).total_seconds()
    connected = sum(seconds.values())
    idle = sum(i["reserved"] for i in items if i["outcome"] == "IDLE")
    hours = market_seconds / 3_600
    return {
        "status": "MEASURED",
        "from": items[0]["start"].isoformat(),
        "until": items[-1]["end"].isoformat(),
        "connections": len(items),
        "outcomes": dict(outcomes),
        "seconds": seconds,
        "credits_reserved": credits,
        "credits_reserved_idle": idle,
        "idle_share": round(outcomes["IDLE"] / len(items), 4),
        "connected_share": round(connected / span, 4) if span else None,
        "market_hours": round(hours, 2),
        "credits_per_market_hour": round(credits / hours, 1) if hours else None,
        "without_connection_hours": round((span - connected) / 3_600, 2),
    }


def validation(
    recorded: dict[str, Any], variants: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Variant A against what really happened, and B relative to A. The simulated
    level is only as good as the first; the comparison between variants shares its bias."""
    if recorded["status"] != "MEASURED":
        return None
    a, b = variants["A"], variants["B"]

    def gain(name: str) -> float | None:
        if not a[name] or not a[name]["mean"]:
            return None
        return round(float(b[name]["mean"]) / float(a[name]["mean"]) - 1, 3)

    per_connection = recorded["market_hours"] / recorded["connections"]
    simulated = a["market_hours"]["mean"] / a["connections"]["mean"]
    return {
        "idle_share": {"measured": recorded["idle_share"], "simulated": a["idle_share"]["mean"]},
        "market_hours_per_connection": {
            "measured": round(per_connection, 3),
            "simulated": round(simulated, 3),
        },
        "b_over_a_market_hours": gain("market_hours"),
        "b_over_a_new_traders": gain("new_traders"),
        "note": "Die Simulation zählt die ganze Belegung eines Platzes, die Messung nur die "
        "belegte Zeit bis zur letzten Nachricht. Belastbar ist der Vergleich der Varianten, "
        "nicht ihre absolute Höhe.",
    }


async def report(
    wallet: async_sessionmaker[AsyncSession],
    budget: async_sessionmaker[AsyncSession] | None,
    *,
    now: datetime,
    runs: int = 60,
) -> dict[str, Any]:
    found = [] if budget is None else await connections(budget, now - timedelta(days=30))
    full = [(i["start"], i["end"]) for i in found if full_bytes(i)]
    async with wallet() as session:
        inputs = await measured(session, full)
        mw = t.market_watches
        watched = 0.0
        for r in await session.execute(
            select(mw.c.subscribed_at, mw.c.ended_at).where(mw.c.source_key.like(f"{STREAM}%"))
        ):
            watched += (utc(r.ended_at) - utc(r.subscribed_at)).total_seconds()
    result: dict[str, Any] = {
        "at": now.isoformat(),
        "measured": actual(found, watched),
        "inputs": {
            "watches": len(inputs.draws["all"]),
            "fresh": len(inputs.draws["fresh"]),
            "young": len(inputs.draws["young"]),
            "bytes_per_message": round(inputs.bytes_per_message, 1),
            "pool_bytes_per_hour": inputs.pool_bytes_per_hour,
            "curve_bytes_per_hour": inputs.curve_bytes_per_hour,
            "pool_markets": inputs.pool_markets,
            "notes": inputs.notes,
        },
        "limits": [
            "C und D stützen sich auf wenige über Konten beobachtete Pools; sie zeigen Kosten, "
            "keine Händler",
            "Neue Wallets, qualifizierte Token und belegte Ein- und Ausstiege nicht beobachteter "
            "Märkte sind aus den Aufzeichnungen nicht ableitbar",
        ],
    }
    if inputs.bytes_per_message > 0 and inputs.draws["all"]:
        result["variants"] = simulate.compare(inputs, runs=runs)
        result["validation"] = validation(result["measured"], result["variants"])
    else:
        result["variants"] = None
        result["reason"] = "BYTES_PER_MESSAGE_NOT_MEASURED"
    result["scenarios"] = scenarios(result["measured"], result["inputs"], result["variants"])
    return result
