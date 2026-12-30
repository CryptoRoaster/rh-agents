"""When something could be known, decided and acted on. Pure.

Each moment answers one question, and none stands in for another. A row's own stamp is
taken before its transaction commits: it says when it was written, not when another
process could read it. Only a read that returned the row proves that, and history has no
such proof. Moments of history are therefore ESTIMATED, from the latest it can be shown
to have been, and a missing one is never guessed.

All moments are UTC. Durations inside one process come from the monotonic clock; between
processes they are differences of UTC stamps of one host.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final

from src.solana.signals import rules

LIVE_SECONDS: Final = rules.LIVE_SECONDS

# name: (meaning, where it is or comes from, written before or after its commit, reliability,
# what a missing one means)
MOMENTS: Final[dict[str, tuple[str, str, str, str, str]]] = {
    "event_at": (
        "Blockzeit des Ereignisses auf der Kette", "wi_trades.event_time (Gleichheit: occurred_at)",
        "vor", "auf die Sekunde genau, von der Kette", "Ereignis zählt nicht",
    ),
    "received_at": (
        "Empfang der Nachricht auf diesem Rechner", "wi_trades.known_at",
        "vor", "UTC-Uhr des Rechners beim Empfang", "nicht rechtzeitig belegbar",
    ),
    "imported_at": (
        "Zeitstempel beim Schreiben der Zeile", "wi_trades.imported_at",
        "vor", "liegt vor dem Commit, ist also kein Sichtbarkeitsbeweis", "nicht belegbar",
    ),
    "seen_at": (
        "erste Lesung durch einen unabhängigen Leser", "efficiency.detect (nur laufende Erkennung)",
        "nach", "beweist die Sichtbarkeit", "für Historie nicht vorhanden: ESTIMATED",
    ),
    "processing_started_at": (
        "Beginn der Bearbeitung aus der Warteschlange", "efficiency.detect", "nach",
        "gemessen", "Bearbeitungsdauer unbekannt",
    ),
    "evaluated_at": (
        "Beginn eines Bewertungslaufs", "mi_score_history.as_of, wi_exit_outcomes.evaluated_at",
        "vor", "ein Stempel je Lauf, vor dem Schreiben", "Bewertung zählt nicht",
    ),
    "recorded_at": (
        "Zeitstempel der gespeicherten Bewertung oder Entscheidung",
        "mi_score_history.recorded_at, si_*.recorded_at, wi_market_security.recorded_at",
        "vor", "liegt vor dem Commit", "nicht belegbar",
    ),
    "available_at": (
        "frühester Zeitpunkt, zu dem ein unabhängiger Leser die Angabe nutzen konnte",
        "abgeleitet: seen_at, sonst Ende des schreibenden Laufs, sonst obere Schranke",
        "nach", "PROVEN mit seen_at, sonst ESTIMATED", "nicht verwendbar",
    ),
    "detected_at": (
        "Auslöser gefunden", "efficiency.detect, sonst si_signals.recorded_at", "vor",
        "gemessen", "Erkennung nicht belegbar",
    ),
    "decided_at": (
        "Zeitpunkt, ab dem die Entscheidung gilt", "si_decisions.decided_at", "vor",
        "aus den Belegen abgeleitet, nicht die Uhrzeit der Berechnung",
        "keine Entscheidung",
    ),
    "persisted_at": (
        "Entscheidung gespeichert", "si_decisions.recorded_at", "vor",
        "Stempel der Transaktion", "Einstieg nicht belegbar",
    ),
    "valid_until": (
        "Ende der Gültigkeit", "si_decisions.document.valid_until", "vor",
        "Regel: Blockzeit plus Gültigkeit der Strategie", "nicht prüfbar",
    ),
    "earliest_executable_at": (
        "spätester der Zeitpunkte available_at, decided_at, persisted_at", "abgeleitet", "nach",
        "so gut wie ihr schwächster Teil", "kein Einstieg",
    ),
}  # fmt: skip


class Class(StrEnum):
    ON_TIME = "ON_TIME"
    LATE = "LATE"
    EXPIRED_BEFORE_DECISION = "EXPIRED_BEFORE_DECISION"
    EXPIRED_BEFORE_PERSISTENCE = "EXPIRED_BEFORE_PERSISTENCE"
    INSUFFICIENT = "INSUFFICIENT_TIMESTAMP_EVIDENCE"
    UNEXECUTABLE = "UNEXECUTABLE"
    RECONSTRUCTED = "RECONSTRUCTED"


CLASSES: Final[dict[Class, str]] = {
    Class.ON_TIME: "rechtzeitig entschieden, gespeichert und mit belegtem Kurs",
    Class.LATE: "gespeichert, aber der Einstieg läge nach Ablauf der Gültigkeit",
    Class.EXPIRED_BEFORE_DECISION: "Belege oder Entscheidung erst nach Ablauf",
    Class.EXPIRED_BEFORE_PERSISTENCE: "entschieden, aber erst nach Ablauf gespeichert",
    Class.INSUFFICIENT: "ein nötiger Zeitpunkt fehlt oder widerspricht sich",
    Class.UNEXECUTABLE: "rechtzeitig, aber ohne belegten Marktzustand beim Einstieg",
    Class.RECONSTRUCTED: "Belege erst nachträglich eingelesen",
}


class Basis(StrEnum):
    PROVEN = "PROVEN"
    ESTIMATED = "ESTIMATED"
    MISSING = "MISSING"


@dataclass(frozen=True)
class Available:
    """From when something could be used, and how well that is known."""

    at: datetime | None
    basis: Basis
    source: str

    def before(self, moment: datetime) -> bool:
        """Strictly earlier. Two sources with the same stamp have no provable order, so
        an equal one counts as not yet there."""
        return self.at is not None and self.at < moment


def available(
    *, recorded_at: datetime | None, seen_at: datetime | None = None,
    committed_by: datetime | None = None, bound: timedelta | None = None, source: str,
) -> Available:  # fmt: skip
    """A row's availability: the read that returned it, else the end of the run that wrote
    it, else its stamp plus the longest its writer takes. Without any of these: missing."""
    if seen_at is not None:
        return Available(seen_at, Basis.PROVEN, source)
    if recorded_at is None:
        return Available(None, Basis.MISSING, source)
    if committed_by is not None:
        return Available(max(recorded_at, committed_by), Basis.ESTIMATED, source)
    if bound is not None:
        return Available(recorded_at + bound, Basis.ESTIMATED, source)
    return Available(None, Basis.MISSING, source)


def together(items: Iterable[Available]) -> Available:
    """Evidence is complete when its last part is there; one missing part leaves it open."""
    found = list(items)
    if not found:
        return Available(None, Basis.MISSING, "NONE")
    for item in found:
        if item.at is None:
            return item
    last = max(found, key=lambda x: x.at or datetime.min)
    proven = all(x.basis is Basis.PROVEN for x in found)
    return Available(last.at, Basis.PROVEN if proven else Basis.ESTIMATED, last.source)


@dataclass(frozen=True)
class Case:
    """The moments of one signal, as far as they are known."""

    signal_at: datetime | None
    valid_until: datetime | None
    evidence: Available
    decided_at: datetime | None
    persisted_at: datetime | None

    @property
    def earliest_executable_at(self) -> datetime | None:
        if self.evidence.at is None or self.decided_at is None or self.persisted_at is None:
            return None
        return max(self.evidence.at, self.decided_at, self.persisted_at)


def entry_at(case: Case, delay: int) -> datetime | None:
    start = case.earliest_executable_at
    return None if start is None else start + timedelta(seconds=delay)


def classify(case: Case, *, delay: int, price_proven: bool | None) -> Class:
    """What became of a signal in time. `price_proven` is asked only for an entry inside
    the validity; None there means nobody could say, which is not a price."""
    signal, end, ready = case.signal_at, case.valid_until, case.evidence.at
    if signal is None or end is None or end < signal:
        return Class.INSUFFICIENT
    if ready is None or case.decided_at is None or case.persisted_at is None:
        return Class.INSUFFICIENT
    if min(ready, case.decided_at) < signal or case.persisted_at < case.decided_at:
        return Class.INSUFFICIENT  # known before it happened, or stored before it was made
    if (ready - signal).total_seconds() > LIVE_SECONDS:
        return Class.RECONSTRUCTED
    if max(ready, case.decided_at) > end:
        return Class.EXPIRED_BEFORE_DECISION
    if case.persisted_at > end:
        return Class.EXPIRED_BEFORE_PERSISTENCE
    moment = entry_at(case, delay)
    assert moment is not None
    if moment > end:
        return Class.LATE
    return Class.ON_TIME if price_proven else Class.UNEXECUTABLE


def counted(classes: Iterable[Class]) -> Mapping[str, int]:
    out = {str(c): 0 for c in Class}
    for item in classes:
        out[str(item)] += 1
    return out


def document() -> dict[str, Any]:
    names = ("meaning", "source", "commit", "reliability", "missing")
    return {
        "moments": {k: dict(zip(names, v, strict=True)) for k, v in MOMENTS.items()},
        "classes": {str(k): v for k, v in CLASSES.items()},
        "order": "Beleg strikt vor der Entscheidung, Einstieg strikt nach der Speicherung; "
        "gleiche Zeitstempel zweier Quellen gelten als noch nicht verfügbar",
        "validity": "ein Zeitpunkt genau am Ende der Gültigkeit zählt noch",
    }


__all__ = [
    "CLASSES", "MOMENTS", "Available", "Basis", "Case", "Class", "available", "classify",
    "counted", "document", "entry_at", "together",
]  # fmt: skip
