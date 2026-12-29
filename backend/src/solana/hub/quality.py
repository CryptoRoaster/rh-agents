"""How complete the evidence is, and what it costs the signals.

Every figure names its numerator, its denominator, its span and what it does not
say. A check that was refused on its merits (`REJECTED`) and one that could not be
answered (`UNKNOWN`, `INCOMPLETE`, `STALE`) are never added up into one number.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, case, func, select

from src.solana.hub import flow
from src.solana.hub.parts import Sessions, given, iso, ready, share, tally, together
from src.solana.markets import sql as m
from src.solana.signals import gates, rules
from src.solana.signals import sql as s
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc

WINDOWS: Final = (1, 6, 24, 168)
MAX_DECISIONS: Final = 5_000  # the newest of a span; more is said, not silently cut
OPEN: Final = ("UNKNOWN", "INCOMPLETE", "STALE")
FULL_WINDOW: Final = 300

# What evidence an open check is waiting for. A check may need more than one.
NEEDS: Final[dict[str, dict[str, Any]]] = {
    "SECURITY": {
        "name": "Sicherheitsprüfung vor dem Signal",
        "gates": ("security", "program", "limits"),
        "how": "Eine Prüfung (Token-Konto und größte Halter) früher und für mehr beobachtete "
        "Märkte lesen; höchstens 15 Minuten gültig.",
        "cost": "Credits aus dem Tagesanteil der Sicherheitsprüfung; mehr nur mit Freigabe.",
    },
    "WINDOW": {
        "name": "Lückenlose Beobachtung vor dem Signal",
        "gates": ("manipulation", "creator", "activity"),
        "how": "Märkte vom Start an und mindestens 300 Sekunden ohne Unterbrechung beobachten.",
        "cost": "Weniger, dafür längere Beobachtungen im vorhandenen Discovery-Anteil.",
    },
    "TIMELY": {
        "name": "Auslöser rechtzeitig empfangen",
        "gates": ("data",),
        "how": "Der auslösende Trade muss live empfangen sein; nachgeladene Historie kommt "
        "dafür immer zu spät.",
        "cost": "Keine Einstellung hilft nachträglich; betroffene Signale bleiben Forschung.",
    },
    "HISTORY": {
        "name": "Wallet-Vorgeschichte zum Signalzeitpunkt",
        "gates": ("history", "positive", "groups"),
        "how": "Wallets mit wiederkehrenden Käufen zuerst anreichern, damit ihre Historie "
        "vor dem nächsten Signal vorliegt.",
        "cost": "Andere Reihenfolge der Warteschlange im vorhandenen Tagesbudget.",
    },
    "USD": {
        "name": "SOL/USD-Referenz",
        "gates": ("liquidity_usd",),
        "how": "Eine belegte SOL/USD-Quelle anbinden.",
        "cost": "Neue Quelle: braucht eine eigene Freigabe.",
    },
    "COURSE": {
        "name": "Längerer Marktverlauf",
        "gates": ("volume", "hours", "steps", "age"),
        "how": "Dieselben Märkte über Stunden wiederholt beobachten.",
        "cost": "Discovery-Anteil; verdrängt neue Märkte.",
    },
    "PRICING": {
        "name": "Belegbarer Ein- und Ausstieg",
        "gates": ("entry", "exit", "costs", "liquidity", "venue"),
        "how": "Gebührenstufe und Kurvenstand zum Zeitpunkt aufzeichnen.",
        "cost": "Im vorhandenen Datenstrom enthalten, soweit der Markt beobachtet wird.",
    },
}
NEED_OF: Final = {gate: key for key, need in NEEDS.items() for gate in need["gates"]}


def metric(
    key: str, name: str, part_: float | None, whole: float | None, *, unit: str, basis: str,
    limits: str, reason: str | None = None,
) -> dict[str, Any]:  # fmt: skip
    known = part_ is not None and whole is not None and whole > 0
    return {
        "key": key, "name": name, "numerator": part_, "denominator": whole,
        "share": share(part_, whole), "unit": unit, "basis": basis, "limits": limits,
        "state": "KNOWN" if known else "UNKNOWN",
        "reason": None if known else reason or "NO_CASES",
    }  # fmt: skip


def needs(rows: Iterable[Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """Why signals did not qualify, by the merits and by the evidence apart."""
    groups: Counter[str] = Counter()
    affected: Counter[str] = Counter()
    only: Counter[str] = Counter()
    checks: dict[str, Counter[str]] = {}
    combined: Counter[frozenset[str]] = Counter()
    total = 0
    for found in rows:
        total += 1
        refused, open_ = set(), set()
        for g in found:
            key, status = str(g["key"]), str(g["status"])
            checks.setdefault(key, Counter())[status] += 1
            if status == "REJECTED":
                refused.add(key)
            elif status in OPEN:
                open_.add(key)
        wanted = {NEED_OF.get(key, "OTHER") for key in open_}
        affected.update(wanted)
        if refused:
            groups["MERITS_AND_DATA" if open_ else "MERITS_ONLY"] += 1
        elif open_:
            groups["DATA_ONLY"] += 1
            combined[frozenset(wanted)] += 1
            if len(wanted) == 1:
                only.update(wanted)
        else:
            groups["PASSED"] += 1
    improvements = [
        {
            "key": key, "name": need["name"], "how": need["how"], "cost": need["cost"],
            "affected": affected[key], "alone": only[key],
            # Signals nothing speaks against that could be decided if this were known too.
            "among_undecided": sum(n for own, n in combined.items() if key in own),
        }
        for key, need in NEEDS.items()
        if affected[key]
    ]  # fmt: skip
    improvements.sort(
        key=lambda x: (-x["alone"], -x["among_undecided"], -x["affected"], str(x["key"]))
    )
    return {
        "signals": total,
        "groups": {k: groups[k] for k in ("PASSED", "MERITS_ONLY", "MERITS_AND_DATA", "DATA_ONLY")},
        "checks": [
            {
                "key": key, "name": gates.NAMES.get(key, key),
                "passed": counts["PASS"], "refused": counts["REJECTED"],
                "open": sum(counts[x] for x in OPEN),
            }
            for key, counts in sorted(
                checks.items(), key=lambda x: -sum(x[1][k] for k in ("REJECTED", *OPEN))
            )
        ],
        "improvements": improvements,
        "smallest_sets": [
            {"needs": sorted(NEEDS[k]["name"] if k in NEEDS else k for k in own), "signals": n}
            for own, n in sorted(combined.items(), key=lambda x: (-x[1], sorted(x[0])))[:5]
        ],
    }  # fmt: skip


async def _captured(source: Sessions, hours: int, now: datetime) -> dict[str, Any]:
    start = now - timedelta(hours=hours)
    w, tr, dm, wl, k = (
        t.market_watches.c, t.trades.c, t.discovery_markets.c, t.wallet_lifecycle.c, m.markets.c,
    )  # fmt: skip
    series = await flow.inflow(source, hours=24, now=now) if hours <= 24 else None
    spans = await flow.watched(source, start, now)
    running = await flow.discovery(source, now)
    async with source() as session:
        # Whole minutes only: a span that starts within one touches a minute too many.
        last = now.replace(second=0, microsecond=0)
        first = last - timedelta(hours=hours)
        whole_minutes = and_(dm.first_seen_at >= first, dm.first_seen_at < last)
        minute = flow._bucket(dm.first_seen_at, 60)
        minutes, launches = (
            await session.execute(
                select(
                    func.count(func.distinct(case((whole_minutes, minute)))), func.count()
                ).where(
                    dm.first_seen_at >= first, dm.first_seen_at < now, dm.source == flow.LAUNCHES,
                    dm.is_fixture.is_(False),
                )
            )
        ).one()  # fmt: skip
        watches = [
            (r.mint, utc(r.subscribed_at), utc(r.ended_at), r.end_reason)
            for r in await session.execute(
                select(w.mint, w.subscribed_at, w.ended_at, w.end_reason).where(
                    w.recorded_at >= start, w.source_key.like(flow.LIVE), w.is_fixture.is_(False)
                )
            )
        ]
        watched = {x[0] for x in watches}
        fresh = await session.scalar(
            select(func.count()).select_from(t.discovery_markets).where(
                dm.first_seen_at >= first, dm.source == flow.LAUNCHES, dm.watches > 0,
                dm.is_fixture.is_(False),
            )
        )  # fmt: skip
        traders = select(tr.wallet).where(
            tr.imported_at >= start, tr.event_time >= start, tr.source_key.like(flow.LIVE),
            tr.is_fixture.is_(False),
        ).distinct().subquery()  # fmt: skip
        seen, known = (
            await session.execute(
                select(
                    func.count(),
                    tally(wl.lifecycle.in_(("PARTIAL", "SUFFICIENT"))),
                ).select_from(traders.outerjoin(t.wallet_lifecycle, wl.address == traders.c.wallet))
            )
        ).one()
        hour = now.replace(minute=0, second=0, microsecond=0)
        prices = [
            utc(r.known_at)
            for r in await session.execute(
                select(m.prices.c.known_at).where(
                    m.prices.c.known_at >= hour - timedelta(hours=hours), m.prices.c.known_at < hour
                )
            )
        ]
        migrated, pools = (
            await session.execute(
                select(
                    func.count(),
                    tally(t.market_pools.c.status == "POOL_STATE_VERIFIED"),
                )
                .select_from(
                    m.markets.outerjoin(t.market_pools, t.market_pools.c.mint == k.mint)
                )
                .where(k.venue == "PUMP_AMM")
            )
        ).one()  # fmt: skip
        dd = t.discovery_days.c
        day = (
            await session.execute(
                select(
                    func.sum(dd.connected_seconds), func.sum(dd.outage_seconds),
                    func.sum(dd.reconnects), func.min(dd.day), func.max(dd.day),
                ).where(
                    dd.day >= start.date(), dd.source == "HELIUS_LOGS", dd.is_fixture.is_(False)
                )
            )
        ).one()  # fmt: skip
    whole = hours * 3600
    observed = flow.seconds(flow.clipped(spans, start, now))
    longest: dict[str, float] = {}
    for mint, a, b, _ in watches:
        longest[mint] = max(longest.get(mint, 0), (b - a).total_seconds())
    pauses = [] if series is None else [
        g for g in series["gaps"] if datetime.fromisoformat(g["until"]) > start
    ]  # fmt: skip

    def lost(cause: str) -> int:
        return round(
            sum(
                (
                    datetime.fromisoformat(g["until"])
                    - max(start, datetime.fromisoformat(g["from"]))
                ).total_seconds()
                for g in pauses
                if g["cause"] == cause
            )
        )

    return {
        "metrics": [
            metric("launches", "Launch-Abdeckung", minutes, hours * 60, unit="Minuten",
                   basis=f"Volle Minuten mit mindestens einer Meldung im Kanal für neue Token; "
                         f"{launches} neue Token",
                   limits="Eine Minute ohne Meldung kann still oder ausgefallen sein. Wie viele "
                          "Token insgesamt entstanden, ist nicht bekannt."),
            metric("observed", "Trade-Abdeckung (Zeit)", round(observed), whole, unit="Sekunden",
                   basis="Zeit, in der mindestens ein Markt auf Trades beobachtet wurde",
                   limits="Höchstens vier Märkte gleichzeitig: beobachtete Zeit ist nicht der "
                          "Gesamtmarkt."),
            metric("markets", "Trade-Abdeckung (neue Märkte)", fresh, launches, unit="Märkte",
                   basis="Neue Token des Zeitraums, die mindestens einmal beobachtet wurden",
                   limits="Die Auswahl ist nicht zufällig; Ergebnisse gelten nur für die Auswahl."),
            metric("wallets", "Wallet-Abdeckung", int(known), seen, unit="Wallets",
                   basis="Im Zeitraum handelnde Wallets, deren Historie mindestens teilweise "
                         "ausgewertet ist",
                   limits="Stand heute, nicht zum Zeitpunkt des Trades."),
            metric("window300", "300-Sekunden-Fenster vollständig",
                   sum(1 for v in longest.values() if v >= FULL_WINDOW), len(watched),
                   unit="Märkte", basis="Beobachtete Märkte mit mindestens einer Beobachtung von "
                                        "300 Sekunden am Stück",
                   limits="Ruhige Märkte werden vorher beendet; das ist kein Fehler."),
            metric("pumpswap", "PumpSwap-Abdeckung", int(pools), migrated, unit="Märkte",
                   basis="Bekannte PumpSwap-Märkte mit belegtem Pool-Zustand (Bestand, nicht "
                         "Zeitraum)",
                   limits="Wechsel zu PumpSwap, die nicht beobachtet wurden, fehlen im Nenner."),
            metric("usd", "SOL/USD-Verfügbarkeit",
                   len({int(x.timestamp()) // 3600 for x in prices}), hours, unit="Stunden",
                   basis="Volle Stunden mit mindestens einem belegten SOL/USD-Kurs",
                   limits="Ohne Kurs bleiben alle USD-Werte unbekannt; nichts wird umgerechnet."),
        ],
        "interruptions": {
            "covers": "24h" if series is None else f"{hours}h",
            "known": series is not None,
            "budget_seconds": lost("HOURLY_BUDGET") if series is not None else None,
            "budget_pauses": sum(1 for g in pauses if g["cause"] == "HOURLY_BUDGET"),
            "other_seconds": lost("NOT_WATCHED") if series is not None else None,
            "missing_seconds": lost("NO_RECORDING") if series is not None else None,
            "list": pauses[-60:],
            "basis": "Abstände ab 3 Minuten zwischen zwei Beobachtungen. Beginnt es kurz nach "
                     "der vollen Stunde wieder, war der Stundenanteil des Budgets verbraucht "
                     "(aus den Aufzeichnungen abgeleitet).",
        },
        "stream": {
            "connected_seconds": int(day[0] or 0), "outage_seconds": int(day[1] or 0),
            "reconnects": int(day[2] or 0),
            "from_day": None if day[3] is None else day[3].isoformat(),
            "until_day": None if day[4] is None else day[4].isoformat(),
            "basis": "ganze UTC-Tage, die den Zeitraum berühren",
            "ends": dict(Counter(x[3] for x in watches)),
        },
        "discovery": {
            "state": running.get("state"), "reason": running.get("reason"),
            "fresh": running["fresh"], "watching": len(running.get("watching") or []),
        },
    }  # fmt: skip


async def _judged(store: Sessions, hours: int, now: datetime) -> dict[str, Any]:
    start = now - timedelta(hours=hours)
    c, d = s.current.c, s.decisions.c
    chosen = (
        c.signal_at >= start, c.signal_at < now, c.rules_version == rules.VERSION,
        c.is_fixture.is_(False),
    )  # fmt: skip
    newest = (
        select(d.key, func.max(d.seq).label("seq"))
        .where(d.key.in_(select(c.key).where(*chosen).order_by(c.signal_at.desc()).limit(MAX_DECISIONS)))
        .group_by(d.key)
        .subquery()
    )  # fmt: skip
    async with store() as session:

        async def by(column: Any) -> dict[str, int]:
            rows = await session.execute(
                select(column, func.count()).where(*chosen).group_by(column)
            )
            return {str(k): int(n) for k, n in rows}

        states, classes, modes, outcomes, security = [
            await by(x) for x in (c.state, c.market_class, c.mode, c.outcome, c.security)
        ]
        refused = {
            str(k): int(n)
            for k, n in await session.execute(
                select(c.rejection, func.count())
                .where(*chosen, c.state == "REJECTED")
                .group_by(c.rejection)
            )
        }
        rows = [
            r.gates or []
            for r in await session.execute(
                select(s.decisions.c.document["gates"].label("gates")).join(
                    newest, (d.key == newest.c.key) & (d.seq == newest.c.seq)
                )
            )
        ]
        late = await session.scalar(
            select(func.count())
            .select_from(s.signals.join(s.current, c.key == s.signals.c.key))
            .where(*chosen, s.signals.c.recorded_at > s.signals.c.signal_at + timedelta(minutes=30))
        ) if session.bind.dialect.name == "postgresql" else None  # fmt: skip
    total = sum(states.values())
    entered = outcomes.get("PROVEN", 0) + outcomes.get("UNRESOLVED", 0)
    timely = total - sum(security.get(x, 0) for x in OPEN)
    judged = needs(rows)
    data = next((x for x in judged["checks"] if x["key"] == "data"), None)
    return {
        "signals": total, "states": states, "modes": modes, "recorded_much_later": late,
        "truncated": total > len(rows),
        "failures": judged,
        "metrics": [
            metric("security", "Sicherheitsprüfung rechtzeitig", timely, total, unit="Signale",
                   basis="Signale mit einem gültigen Prüfergebnis, das vor der Entscheidung "
                         "vorlag",
                   limits="Rechtzeitig heißt nicht bestanden."),
            metric("complete", "Belege rechtzeitig aufgezeichnet",
                   None if data is None else data["passed"], len(rows), unit="Signale",
                   basis="Signale, deren Belege zum Entscheidungszeitpunkt schon gespeichert waren",
                   limits="Später importierte Historie zählt nie als rechtzeitig."),
            metric("classes", "Marktklasse unbekannt", classes.get("UNKNOWN", 0), total,
                   unit="Signale", basis="Signale ohne belegtes Alter oder belegten Handelsplatz",
                   limits="Unbekannt ist keine Eigenschaft des Marktes, sondern eine Datenlücke."),
            metric("undecidable", "Ablehnungen ohne Vergleichswert",
                   refused.get("UNDECIDABLE", 0) + refused.get("NO_DATA", 0),
                   sum(refused.values()), unit="Ablehnungen",
                   basis="Abgelehnte Signale, deren weiterer Verlauf nicht bewertbar ist",
                   limits="Aus Sicherheitsgründen Abgelehnte sind davon getrennt (REQUIRED)."),
            metric("unresolved", "Unaufgelöste Simulationen", outcomes.get("UNRESOLVED", 0),
                   entered, unit="Simulationen",
                   basis="Hypothetische Einstiege ohne belegten Ausstieg im Primärfall",
                   limits="Einschließlich abgelehnter Signale: eine Forschungsgröße, keine "
                          "Positionen."),
            metric("reconstructed", "Nachträglich rekonstruiert", modes.get("RECONSTRUCTED", 0),
                   total, unit="Signale",
                   basis="Entscheidungen, die später als 10 Minuten nach dem Signal entstanden",
                   limits="Enthält auch Signale aus später importierter Historie."),
        ],
    }  # fmt: skip


async def _ages(source: Sessions, now: datetime) -> dict[str, Any]:
    columns = (
        ("trades", "Trades (Datenstrom)", t.trades.c.known_at,
         t.trades.c.source_key.like(flow.LIVE)),
        ("launches", "Neue Token", t.discovery_markets.c.first_seen_at, None),
        ("security", "Sicherheitsprüfungen", t.market_security.c.recorded_at, None),
        ("states", "Marktzustände", t.market_states.c.recorded_at, None),
        ("pools", "PumpSwap-Pools", t.market_pools.c.updated_at, None),
        ("wallets", "Wallet-Anreicherung", t.wallet_lifecycle.c.analysed_at, None),
        ("research", "Strategieforschung", t.research_runs.c.finished_at, None),
        ("markets", "Marktbewertung", m.runs.c.finished_at, None),
        ("prices", "SOL/USD-Kurs", m.prices.c.known_at, None),
    )  # fmt: skip
    out = []
    async with source() as session:
        for key, name, column, only in columns:
            query = select(func.max(column))
            at = await session.scalar(query if only is None else query.where(only))
            age = None if at is None else round((now - utc(at)).total_seconds())
            out.append({"key": key, "name": name, "at": iso(at), "age_seconds": age})
    return {"items": out}


async def quality(
    source: Sessions | None, store: Sessions | None, *, hours: int, now: datetime
) -> dict[str, Any]:
    async def captured() -> dict[str, Any]:
        return await _captured(given(source), hours, now)

    async def judged() -> dict[str, Any]:
        return await _judged(await ready(store), hours, now)

    async def ages() -> dict[str, Any]:
        return await _ages(given(source), now)

    return {
        "hours": hours, "windows": list(WINDOWS), "until": iso(now),
        "from": iso(now - timedelta(hours=hours)),
        **await together(capture=captured(), signals=judged(), ages=ages()),
    }  # fmt: skip
