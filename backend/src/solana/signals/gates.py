"""The mandatory checks. One that is not PASS keeps a signal from qualifying,
whatever its score: a failed one refuses it, an open one leaves it waiting.

Each check states what was seen, what was needed, when and from whom. A security
reading counts only if it was available before the decision and has not expired.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from src.solana.signals import rules
from src.solana.signals.contracts import SecuritySnapshot, SignalCandidate, State, Status

NAMES: Final[dict[str, str]] = {
    "security": "Sicherheitsprüfung",
    "creator": "Creator-Verhalten",
    "program": "Token-Programm",
    "venue": "Handelsplatz",
    "liquidity": "Liquidität",
    "activity": "Handelsaktivität",
    "data": "Datenqualität",
    "manipulation": "Manipulationshinweise",
    "entry": "Einstieg belegbar",
    "exit": "Ausstieg modellierbar",
    "costs": "Kostenrechnung",
    "limits": "Risikogrenzen",
    "history": "Wallet-Vorgeschichte",
    "age": "Token-Alter",
    "liquidity_usd": "Liquidität in USD",
    "hours": "Aktive Stunden",
    "steps": "Aktive Intervalle",
    "groups": "Unabhängige Gruppen",
    "positive": "Positive Vorgeschichte",
    "volume": "Volumenanstieg",
}
PROGRAMS: Final = (
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
)


def item(
    key: str,
    status: Status,
    value: Any,
    needed: str,
    at: datetime | None,
    source: str,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "name": NAMES[key],
        "status": str(status),
        "value": value,
        "needed": needed,
        "at": at,
        "source": source,
        "reason": reason,
    }


def _tri(answer: bool | None) -> Status:
    return Status.UNKNOWN if answer is None else Status.PASS if answer else Status.REJECTED


def security_status(reading: Any, moment: datetime) -> tuple[Status, str | None]:
    """The newest reading as it counts at `moment`: a PASS expires, a FAIL stays."""
    if reading is None:
        return Status.UNKNOWN, "NOT_CHECKED"
    if reading.verdict == "FAIL":
        return Status.REJECTED, ",".join(reading.reasons) or "FAILED"
    if reading.verdict != "PASS":
        return Status.INCOMPLETE, ",".join(reading.reasons) or "INCOMPLETE"
    if (moment - reading.known_at).total_seconds() > rules.SECURITY_MAX_AGE:
        return Status.STALE, "EXPIRED"
    return Status.PASS, None


def _security(c: SignalCandidate) -> list[dict[str, Any]]:
    s: SecuritySnapshot = c.security
    at = s.provenance.available_at if s.status is not Status.UNKNOWN else None
    source = s.provenance.source
    program = s.facts.get("token_program")
    if program is None:
        known = Status.UNKNOWN if s.status is Status.UNKNOWN else Status.INCOMPLETE
    else:
        known = _tri(program in PROGRAMS)
    sold, held = c.features.get("creator_sold"), s.facts.get("creator_among_top")
    if sold is True:
        creator, why = Status.REJECTED, "CREATOR_SOLD"
    elif c.features.get("creator") is None:
        creator, why = Status.UNKNOWN, "CREATOR_UNKNOWN"
    elif c.features.get("creator_course_proven") or held is True:
        # Absent from the top holders proves nothing: it may have sold in a gap.
        creator, why = Status.PASS, None
    else:
        creator, why = Status.INCOMPLETE, "CREATOR_COURSE_NOT_PROVEN"
    return [
        item(
            "security",
            s.status,
            list(s.reasons) or None,
            f"bestanden, höchstens {rules.SECURITY_MAX_AGE // 60} min alt, vor der Entscheidung "
            "verfügbar",
            at,
            source,
            s.reasons[0] if s.reasons else None,
        ),
        item(
            "creator",
            creator,
            {"sold": sold, "among_top": held, "share": s.facts.get("creator_held_share")},
            "Creator bekannt, kein aufgezeichneter Verkauf",
            c.signal_at,
            "wi_trades, wi_market_security",
            why,
        ),
        item("program", known, program, "SPL Token oder Token-2022", at, source),
    ]


def common(c: SignalCandidate) -> list[dict[str, Any]]:
    """The checks every strategy must pass."""
    m, e, f = c.market, c.execution, c.features
    at, trades = c.signal_at, "wi_trades"
    out = _security(c)
    supported = m.market_kind in rules.SUPPORTED_KINDS
    out.append(
        item(
            "venue",
            Status.PASS if supported else Status.REJECTED,
            m.market_kind,
            "Standardkurve oder belegter PumpSwap-Pool",
            at,
            trades,
            None if supported else "UNSUPPORTED_MARKET",
        )
    )
    liquid = None if m.liquidity_lamports is None else m.liquidity_lamports >= rules.MIN_REAL_SOL
    out.append(
        item(
            "liquidity",
            _tri(liquid),
            m.liquidity_lamports,
            "mindestens 1 SOL real im Markt",
            at,
            trades,
        )
    )
    recent = int(f.get("recent_trades") or 0)
    enough = recent >= rules.MIN_RECENT_TRADES
    # Fewer recorded trades prove inactivity only if every trade was recorded.
    active = Status.PASS if enough else _tri(False if f.get("recent_proven") else None)
    needed = f"mindestens {rules.MIN_RECENT_TRADES} Trades in 5 min"
    out.append(item("activity", active, recent, needed, at, trades))
    late = (c.available_at - c.signal_at).total_seconds()
    timely = late <= rules.LIVE_SECONDS
    out.append(
        item(
            "data",
            Status.PASS if timely else Status.INCOMPLETE,
            round(late),
            f"Auslöser höchstens {rules.LIVE_SECONDS} s nach dem Block bekannt",
            c.available_at,
            trades,
            None if timely else "RECORDED_LATER",
        )
    )
    top, turned = f.get("top_buyer_share"), f.get("round_trip_share")
    broken = [
        name
        for name, value, limit in (
            ("DOMINANT_BUYER", top, rules.MAX_BUYER_SHARE),
            ("ROUND_TRIPS", turned, rules.MAX_ROUND_TRIPS),
        )
        if value is not None and value > limit
    ]
    if c.strategy in ("B", "D", "E") and len(c.wallets) > 1 and len(c.groups) == 1:
        broken.append("ONE_GROUP")
    clean = Status.REJECTED if broken else _tri(True if f.get("course_proven") else None)
    out.append(
        item(
            "manipulation",
            clean,
            {"top_buyer_share": top, "round_trip_share": turned},
            f"kein Käufer über {100 * rules.MAX_BUYER_SHARE:.0f} %, höchstens "
            f"{100 * rules.MAX_ROUND_TRIPS:.0f} % Hin-und-her, Fenster lückenlos",
            at,
            trades,
            ",".join(broken) or (None if f.get("course_proven") else "WINDOW_NOT_PROVEN"),
        )
    )
    out.append(
        item(
            "entry",
            Status.UNKNOWN if e.state is None else Status.PASS,
            None if e.state is None else "Reserven des Auslösers",
            "Marktzustand zum Zeitpunkt der Entscheidung bekannt",
            at,
            trades,
            e.reason,
        )
    )
    sells = supported and e.state is not None and e.round_trip_cost is not None
    out.append(
        item(
            "exit",
            Status.PASS if sells else Status.UNKNOWN if supported else Status.REJECTED,
            e.round_trip_cost,
            "Verkauf der Position gegen die Reserven rechenbar",
            at,
            trades,
        )
    )
    cheap = None if e.impact is None else e.impact <= rules.MAX_IMPACT
    out.append(
        item(
            "costs",
            _tri(cheap),
            e.impact,
            f"Gebührenstufe bekannt, Preiswirkung höchstens {100 * rules.MAX_IMPACT:.0f} %",
            at,
            trades,
        )
    )
    share = c.security.facts.get("top10_share_excl_curve")
    within = None if share is None else Decimal(str(share)) <= Decimal(rules.MAX_TOP10_SHARE)
    if within and liquid is not True:
        within = liquid
    out.append(
        item(
            "limits",
            _tri(within),
            share,
            f"Top-10-Anteil höchstens {100 * Decimal(rules.MAX_TOP10_SHARE):.0f} %, "
            "Grenzen des Paper-Betriebs",
            c.security.provenance.available_at if share is not None else None,
            c.security.provenance.source,
        )
    )
    return out


def _tally(value: Any) -> Any:
    return None if value is None else {"active": value.active, "unknown": value.unknown}


def established(c: SignalCandidate) -> list[dict[str, Any]]:
    """The market both new hypotheses ask for."""
    m, need = c.market, rules.ESTABLISHED
    old: bool | None = None
    if m.age_seconds is not None:
        old = m.age_seconds >= need["min_age"]
        if not old and m.age_basis == "AT_LEAST":
            old = None
    usd = None if m.liquidity_usd is None else m.liquidity_usd >= need["min_liquidity_usd"]
    hours = None if m.hours is None else m.hours.at_least(need["min_active_hours"])
    steps = None if m.steps is None else m.steps.at_least(need["min_active_steps"])
    at, source = c.signal_at, "wi_trades, wi_market_watches"
    return [
        item("age", _tri(old), m.age_seconds, "mindestens 24 h", at, str(m.age_basis)),
        item(
            "liquidity_usd",
            _tri(usd),
            m.liquidity_usd,
            "mindestens 100.000 USD belegt",
            at,
            "Market Intelligence",
            None if usd is not None else "NO_USD_REFERENCE",
        ),
        item("hours", _tri(hours), _tally(m.hours), "20 von 24 Stunden aktiv", at, source),
        item("steps", _tri(steps), _tally(m.steps), "10 von 12 Intervallen aktiv", at, source),
    ]


def own(c: SignalCandidate) -> list[dict[str, Any]]:
    """The strategy's own conditions."""
    out: list[dict[str, Any]] = []
    by_group: dict[str, set[str]] = {}
    for wallet in c.wallets:
        by_group.setdefault(wallet.group, set()).add(wallet.record)
    if c.strategy == "A":
        record = c.wallets[0].record if c.wallets else "NONE"
        status = {
            "POSITIVE": Status.PASS,
            "NOT_POSITIVE": Status.REJECTED,
            "IMPORTED_LATER": Status.INCOMPLETE,
        }.get(record, Status.UNKNOWN)
        needed = "mindestens 3 geschlossene Positionen, positiv, damals schon bekannt"
        out.append(item("history", status, record, needed, c.signal_at, "wi_trades", record))
    if c.strategy in ("D", "E"):
        out.extend(established(c))
        needed_groups = int((rules.D if c.strategy == "D" else rules.E)["min_groups"])
        out.append(
            item(
                "groups",
                _tri(len(c.groups) >= needed_groups),
                len(c.groups),
                f"mindestens {needed_groups} vermutlich unabhängige Gruppen",
                c.signal_at,
                "wi_trades, wi_relation_hints",
            )
        )
    if c.strategy == "D":
        good = sum(1 for records in by_group.values() if "POSITIVE" in records)
        unclear = sum(
            1
            for records in by_group.values()
            if "POSITIVE" not in records and records & {"NONE", "SHORT", "IMPORTED_LATER"}
        )
        minimum = int(rules.D["min_positive_groups"])
        answer = True if good >= minimum else None if good + unclear >= minimum else False
        out.append(
            item(
                "positive",
                _tri(answer),
                {"positive": good, "unclear": unclear},
                f"mindestens {minimum} Gruppen mit belegt positiver Vorgeschichte",
                c.signal_at,
                "wi_trades",
            )
        )
        ratio = c.features.get("volume_ratio")
        out.append(
            item(
                "volume",
                _tri(None if ratio is None else ratio >= rules.D["min_volume_ratio"]),
                ratio,
                f"mindestens {rules.D['min_volume_ratio']:g}-faches Volumen der Stunde davor",
                c.signal_at,
                "wi_trades",
                "REFERENCE_NOT_PROVEN" if ratio is None else None,
            )
        )
    return out


def check(c: SignalCandidate) -> list[dict[str, Any]]:
    return [*common(c), *own(c)]


def verdict(checks: Sequence[Mapping[str, Any]]) -> tuple[State, str]:
    """REJECTED by the first failed check, WAITING by the first open one."""
    for status, state in (
        (Status.REJECTED, State.REJECTED),
        (Status.INCOMPLETE, State.WAITING_FOR_EVIDENCE),
        (Status.STALE, State.WAITING_FOR_EVIDENCE),
        (Status.UNKNOWN, State.WAITING_FOR_EVIDENCE),
    ):
        found = next((g for g in checks if g["status"] == status), None)
        if found is not None:
            return state, f"{found['key']}:{found['status']}"
    return State.PAPER_SIGNAL, "ALL_CHECKS_PASSED"
