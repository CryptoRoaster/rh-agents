"""What came in, when nothing was watched, and what happened.

Trades exist only for markets that were being watched. A bucket without a trade is
therefore one of three things, and they are kept apart: watched and quiet, not
watched while the launch channel kept running (the hourly share of the discovery's
daily credits was used up), or nothing recorded at all.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import Integer, cast, extract, func, select

from src.solana.hub.parts import Sessions, given, iso, ready, share, together
from src.solana.markets import sql as m
from src.solana.signals import rules as signal_rules
from src.solana.signals import sql as s
from src.solana.signals import views as signal_views
from src.solana.signals.contracts import State
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

LIVE: Final = "stream:%"
LAUNCHES: Final = "PUMPPORTAL_NEW_TOKEN"
SPANS: Final = {2: 120, 6: 300, 24: 900}  # hours: seconds of a bucket
WATCH_MAX: Final = timedelta(hours=1)  # no single watch is longer
FRESH: Final = timedelta(minutes=2)
RESUME_WITHIN: Final = 600  # seconds after a full hour

Span = tuple[datetime, datetime]


def merged(spans: Sequence[Span]) -> list[Span]:
    out: list[Span] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def clipped(spans: Sequence[Span], start: datetime, end: datetime) -> list[Span]:
    return [(max(a, start), min(b, end)) for a, b in spans if a < end and b > start]


def seconds(spans: Sequence[Span]) -> float:
    return sum((b - a).total_seconds() for a, b in spans)


async def discovery(source: Sessions, now: datetime) -> dict[str, Any]:
    """What the running capture says about itself, if its heartbeat is fresh."""
    e = t.enrichment_state.c
    async with source() as session:
        row = (
            await session.execute(
                select(e.detail, e.heartbeat_at).order_by(e.updated_at.desc()).limit(1)
            )
        ).first()
    found = dict((row.detail or {}).get("discovery") or {}) if row is not None else {}
    beat = None if row is None or row.heartbeat_at is None else utc(row.heartbeat_at)
    return {**found, "heartbeat_at": iso(beat), "fresh": beat is not None and now - beat <= FRESH}


async def watched(source: Sessions, start: datetime, now: datetime) -> list[Span]:
    """When at least one market's trades were being received. A watch is recorded when
    it ends; one that is running counts from the last change of its market, which can
    only be too late and never too early."""
    w, dm = t.market_watches.c, t.discovery_markets.c
    async with source() as session:
        rows = await session.execute(
            select(w.subscribed_at, w.ended_at).where(
                w.recorded_at >= start,
                w.subscribed_at >= start - WATCH_MAX,
                w.source_key.like(LIVE),
                w.is_fixture.is_(False),
            )
        )
        spans = [(utc(r.subscribed_at), utc(r.ended_at)) for r in rows]
        since = await session.scalar(select(func.min(dm.updated_at)).where(dm.state == "WATCHING"))
    running = await discovery(source, now)
    if since is not None and running["fresh"] and running.get("state") == "WATCHING":
        spans.append((min(utc(since), now), now))
    return merged(spans)


def gaps(spans: Sequence[Span], start: datetime, end: datetime, least: float) -> list[Span]:
    """The stretches between watches, from `least` seconds."""
    out, at = [], start
    for a, b in clipped(spans, start, end):
        if (a - at).total_seconds() >= least:
            out.append((at, a))
        at = max(at, b)
    if (end - at).total_seconds() >= least:
        out.append((at, end))
    return out


def _bucket(column: Any, size: int) -> Any:
    stamp = cast(func.floor(extract("epoch", column)), Integer)
    return stamp - stamp % size


async def inflow(source: Sessions | None, *, hours: int, now: datetime) -> dict[str, Any]:
    source = given(source)
    size = SPANS[hours]
    end = datetime.fromtimestamp((int(now.timestamp()) // size + 1) * size, UTC)
    start = end - timedelta(hours=hours)
    tr, dm, wa = t.trades.c, t.discovery_markets.c, t.wallet_activity.c
    live = tr.source_key.like(LIVE)

    async def counted(column: Any, *conditions: Any) -> dict[int, int]:
        at = _bucket(column, size).label("at")
        rows = await session.execute(select(at, func.count()).where(*conditions).group_by(at))
        return {int(k): int(n) for k, n in rows}

    async with source() as session:
        # A live trade is stored after it happened: the index on the import bounds it.
        window = (tr.imported_at >= start, tr.is_fixture.is_(False))
        trades = await counted(tr.event_time, *window, tr.event_time >= start, live)
        wallets = await counted(
            wa.first_known_at, wa.first_known_at >= start, wa.is_fixture.is_(False)
        )
        launches = await counted(
            dm.first_seen_at, dm.first_seen_at >= start, dm.source == LAUNCHES,
            dm.is_fixture.is_(False),
        )  # fmt: skip
        history = await session.scalar(select(func.count()).where(*window, ~live)) or 0
        last = await session.scalar(select(func.max(tr.event_time)).where(live))
    spans = await watched(source, start, now)
    running = await discovery(source, now)
    watching = running["fresh"] and running.get("state") == "WATCHING"
    buckets: list[dict[str, Any]] = []
    for n in range(hours * 3600 // size):
        at = start + timedelta(seconds=n * size)
        until = min(at + timedelta(seconds=size), now)
        key = int(at.timestamp())
        covered = seconds(clipped(spans, at, until)) if until > at else 0.0
        count = trades.get(key, 0)
        if covered == 0 and count == 0:
            state = "PAUSED" if launches.get(key) else "NO_RECORDING"
        else:
            state = "OBSERVED" if count else "QUIET"
        buckets.append(
            {
                "at": at.isoformat(), "state": state, "trades": count if covered or count else None,
                "wallets": wallets.get(key, 0), "launches": launches.get(key, 0),
                "covered": round(covered), "seconds": round((until - at).total_seconds()),
            }
        )  # fmt: skip
    known = [b for b in buckets if b["trades"] is not None]
    peak = max(known, key=lambda b: b["trades"] or 0, default=None)
    total = sum(b["trades"] or 0 for b in known)
    seen = seconds(clipped(spans, start, now))
    # Per step of watched time: a step seen for ten seconds is no step without trades.
    mean = round(total / seen * size, 1) if seen >= size else None
    return {
        "hours": hours, "bucket_seconds": size, "from": start.isoformat(), "until": iso(now),
        "buckets": buckets, "total": total, "history_imported": history,
        "mean": mean,
        "peak": None if peak is None or not peak["trades"] else
        {"at": peak["at"], "trades": peak["trades"]},
        "wallets_new": sum(wallets.values()), "launches": sum(launches.values()),
        "last_trade_at": iso(last), "watching_now": bool(watching),
        "observed_seconds": round(seen),
        "observed_share": share(seen, (now - start).total_seconds()),
        "gaps": [
            _gap(a, b, launches, size, now, running) for a, b in gaps(spans, start, now, 180)
        ],
    }  # fmt: skip


def _gap(
    a: datetime, b: datetime, launches: dict[int, int], size: int, now: datetime,
    running: dict[str, Any],
) -> Any:  # fmt: skip
    first, last = int(a.timestamp()) // size, -(-int(b.timestamp()) // size)
    # Only steps inside the gap tell what happened in it; the ones at its edges reach
    # into the watches before and after. A gap without an inner step has only those.
    inner = range(first + 1, last - 1) or range(first, last)
    alive = 2 * sum(1 for n in inner if launches.get(n * size)) >= len(inner)
    if b >= now:  # it has no end yet: only the discovery's own word tells the reason
        paused = running["fresh"] and running.get("state") == "WAITING_FOR_BUDGET"
    else:
        paused = b.timestamp() % 3600 <= RESUME_WITHIN
    return {
        "from": a.isoformat(), "until": b.isoformat(), "open": b >= now,
        "seconds": round((b - a).total_seconds()),
        # Inferred from what was recorded, never from a log of the reason.
        "cause": "NO_RECORDING" if not alive else "HOURLY_BUDGET" if paused else "NOT_WATCHED",
    }  # fmt: skip


# ------------------------------------------------------------------------------- activity

WATCH_ENDS: Final = {
    "QUIET": "keine Trades mehr",
    "FIRST_LOOK_DONE": "erster Blick beendet",
    "STORM_CAP": "Obergrenze an Meldungen erreicht",
    "CONNECTION_ENDED": "Verbindungsabschnitt beendet",
}
VERDICTS: Final = {"PASS": "bestanden", "FAIL": "nicht bestanden", "UNKNOWN": "ohne Ergebnis"}
WATCH_STATES: Final = {
    "NEW": "Neu",
    "PRELIMINARY": "Vorläufig auffällig",
    "DEEP_ANALYSIS": "Vertiefte Analyse",
    "INSUFFICIENT_DATA": "Zu wenige Daten",
    "VALIDATION_PENDING": "Wartet auf Vorwärtsdaten",
    "DETERIORATING": "Verschlechtert",
    "INACTIVE": "Inaktiv",
    "QUALIFIED": "Qualifiziert",
    "VALIDATED": "Bestätigt",
}
KINDS: Final = ("market", "wallet", "signal")


def _event(kind: str, at: datetime, key: str, text: str, **more: Any) -> dict[str, Any]:
    return {"id": f"{kind}:{key}", "kind": kind, "at": iso(at), "text": text, **more}


async def _markets(source: Sessions, until: datetime, limit: int) -> list[dict[str, Any]]:
    w, sec, d, k = t.market_watches.c, t.market_security.c, m.decisions.c, m.markets.c
    async with source() as session:
        ended = await session.execute(
            select(w.watch_key, w.mint, w.ended_at, w.trades, w.end_reason)
            .where(w.ended_at <= until, w.is_fixture.is_(False))
            .order_by(w.ended_at.desc(), w.watch_key)
            .limit(limit)
        )
        out = [
            _event(
                "market", r.ended_at, r.watch_key,
                f"Beobachtung beendet: {r.trades} Trades, "
                f"{WATCH_ENDS.get(r.end_reason, r.end_reason)}",
                mint=r.mint, type="WATCH_ENDED",
            )
            for r in ended
        ]  # fmt: skip
        read = await session.execute(
            select(sec.evidence_key, sec.mint, sec.known_at, sec.verdict)
            .where(sec.known_at <= until, sec.is_fixture.is_(False))
            .order_by(sec.known_at.desc(), sec.evidence_key)
            .limit(limit)
        )
        out += [
            _event(
                "market", r.known_at, r.evidence_key,
                f"Sicherheitsprüfung {VERDICTS.get(r.verdict, r.verdict)}",
                mint=r.mint, type="SECURITY",
            )
            for r in read
        ]  # fmt: skip
        moved = await session.execute(
            select(d.decision_key, d.mint, d.as_of, d.before, d.after)
            .where(d.as_of <= until, d.kind == "STAGE", d.is_fixture.is_(False))
            .order_by(d.as_of.desc(), d.decision_key)
            .limit(limit)
        )
        out += [
            _event(
                "market", r.as_of, r.decision_key, f"Stufe {r.before or 'neu'} → {r.after}",
                mint=r.mint, type="STAGE",
            )
            for r in moved
        ]  # fmt: skip
        out = newest(out)[:limit]
        names = {
            r.mint: r.symbol
            for r in await session.execute(
                select(k.mint, k.symbol).where(k.mint.in_({e["mint"] for e in out}))
            )
        }
    return [{**e, "symbol": names.get(e["mint"])} for e in out]


async def _wallets(source: Sessions, until: datetime, limit: int) -> list[dict[str, Any]]:
    h = t.watch_history.c
    async with source() as session:
        rows = await session.execute(
            select(h.id, h.address, h.at, h.from_state, h.to_state)
            .where(h.at <= until, h.is_fixture.is_(False))
            .order_by(h.at.desc(), h.id)
            .limit(limit)
        )
        return [
            _event(
                "wallet", r.at, str(r.id),
                f"{WATCH_STATES.get(r.from_state, r.from_state or 'neu')} → "
                f"{WATCH_STATES.get(r.to_state, r.to_state)}",
                wallet=r.address, type="WATCH_STATE",
            )
            for r in rows
        ]  # fmt: skip


async def _signals(store: Sessions, until: datetime, limit: int) -> list[dict[str, Any]]:
    c = s.current.c
    async with store() as session:
        rows = await session.execute(
            select(c.key, c.mint, c.symbol, c.strategy, c.state, c.reason, c.signal_at, c.mode)
            .where(
                c.signal_at <= until,
                c.rules_version == signal_rules.VERSION,
                c.is_fixture.is_(False),
            )
            .order_by(c.signal_at.desc(), c.key)
            .limit(limit)
        )
        return [
            _event(
                "signal", r.signal_at, r.key,
                f"Strategie {r.strategy}: {signal_views.STATE_NAMES[State(r.state)]}, "
                f"{signal_views.reason_text(r.reason)}",
                mint=r.mint, symbol=r.symbol, signal=r.key, strategy=r.strategy, state=r.state,
                mode=r.mode, type="SIGNAL",
            )
            for r in rows
        ]  # fmt: skip


def newest(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """By time, newest first. Equal moments keep the order they were read in."""
    return sorted(events, key=lambda e: datetime.fromisoformat(e["at"]), reverse=True)


async def activity(
    source: Sessions | None, store: Sessions | None, *, kind: str | None, until: datetime,
    skip: int, limit: int,
) -> dict[str, Any]:  # fmt: skip
    """The newest events up to `until`, newest first. One run can store many events of
    the same moment, so a page names the moment it ended at and how many of that moment
    were shown. A kind that cannot be read is named; the others are shown."""
    wide = skip + limit + 1

    async def one(name: str) -> dict[str, Any]:
        if name == "signal":
            return {"items": await _signals(await ready(store), until, wide)}
        read = _markets if name == "market" else _wallets
        return {"items": await read(given(source), until, wide)}

    wanted = KINDS if kind is None else (kind,)
    found = await together(**{name: one(name) for name in wanted})
    items = newest([e for f in found.values() for e in f.get("items", [])])
    shown = items[skip : skip + limit]
    more = None
    if len(items) > skip + limit:
        at = shown[-1]["at"]
        same = sum(1 for e in shown if e["at"] == at)
        again = skip if utc(until) == datetime.fromisoformat(at) else 0
        more = {"before": at, "skip": same + again}
    return {
        "items": shown,
        "next": more,
        "missing": {name: f["reason"] for name, f in found.items() if not f["available"]},
    }
