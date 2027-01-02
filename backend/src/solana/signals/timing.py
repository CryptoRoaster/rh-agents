"""When something could be known, decided and acted on. Pure.

Each moment answers one question, and none stands in for another. What was stored is never
moved: a decision keeps the moment it was stored with, also when its evidence is only shown
to have been there later. The question is then whether the order of the two is proven, and
if it is not, the answer is UNKNOWN and no entry is modelled.

A row's own stamp is taken inside its transaction. It says since when the row can exist at
the earliest, never since when another process could read it. A read that returned the row
proves that it was there by then, and says nothing about the time before. So availability is
an interval: `not_before` (its stamp) and `at` (the latest it became readable), with the
quality of the upper end. Two equal stamps of two sources have no provable order.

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
# Assumed time from the receipt of a trade until its row can be read: a flush every two
# seconds, one more for the commit. No bound: of 25,000 recorded trades one in a thousand was
# stamped later than 2.9 s after its receipt, the slowest after 9.7 s. So it is ESTIMATED.
STORED: Final = timedelta(seconds=3)
COMMIT: Final = timedelta(seconds=1)  # assumed from a stamp until its row can be read
# Assumed where the end of a market run is not at hand; the longest of 2,163 took 44 s.
EVALUATED: Final = timedelta(seconds=45)

FIELDS: Final = (
    "meaning", "source", "category", "resolution", "commit", "reliability", "missing",
    "contradictory",
)  # fmt: skip
# The seven kinds of moments. None is ever shown as another one.
CATEGORIES: Final[dict[str, str]] = {
    "STORED": "tatsächlich gespeicherter historischer Zeitpunkt",
    "MEASURED": "gemessene Verarbeitung",
    "CONFIRMED": "bestätigte Sichtbarkeit nach dem Commit",
    "UPPER_BOUND": "belegte obere Schranke der Verfügbarkeit",
    "ESTIMATED": "geschätzte Verfügbarkeit",
    "HYPOTHETICAL": "Verfügbarkeit in einer Simulation",
    "UNKNOWN": "unbekannte Verfügbarkeit",
}
_US: Final = "Mikrosekunde"
MOMENTS: Final[dict[str, tuple[str, str, str, str, str, str, str, str]]] = {
    "event_at": (
        "Blockzeit des Ereignisses auf der Kette", "wi_trades.event_time",
        "STORED", "ganze Sekunde", "vor", "von der Kette, abgerundet",
        "Ereignis zählt nicht",
        "Empfang vor der Blockzeit: widersprüchlich, nicht verwendbar",
    ),
    "occurred_at": (
        "dasselbe wie event_at in den Verträgen der Entdeckung", "discovery.models.occurred_at",
        "STORED", "ganze Sekunde", "vor", "nur mit Blockzeit belastbar, sonst Empfang",
        "Empfang gilt, als solcher gekennzeichnet", "Blockzeit gilt",
    ),
    "received_at": (
        "Empfang der Nachricht auf diesem Rechner", "wi_trades.known_at, si_signals.available_at",
        "STORED", _US, "vor", "UTC-Uhr des Rechners beim Empfang",
        "nicht rechtzeitig belegbar", "vor dem Ereignis: widersprüchlich",
    ),
    "imported_at": (
        "Zeitstempel beim Schreiben der Zeile", "wi_trades.imported_at",
        "STORED", _US, "vor", "untere Schranke der Sichtbarkeit, kein Beweis",
        "nicht belegbar", "vor dem Empfang: der Empfang gilt als untere Schranke",
    ),
    "seen_at": (
        "Lesung durch einen unabhängigen Leser: spätestens da war die Zeile sichtbar",
        "efficiency.detect (nur laufende Erkennung)",
        "CONFIRMED", _US, "nach", "beweist die Sichtbarkeit ab da, nicht die Unsichtbarkeit davor",
        "für Historie nicht vorhanden", "vor dem Stempel der Zeile: widersprüchlich",
    ),
    "processing_started_at": (
        "Beginn der Bearbeitung aus der Warteschlange", "efficiency.detect",
        "MEASURED", _US, "nach", "gemessen", "Bearbeitungsdauer unbekannt",
        "nach dem Ende der Bearbeitung: Messung verworfen",
    ),
    "evaluated_at": (
        "Beginn eines Bewertungslaufs", "mi_score_history.as_of, wi_exit_outcomes.evaluated_at",
        "STORED", _US, "vor", "ein Stempel je Lauf, vor dem Rechnen und Schreiben",
        "Bewertung zählt nicht", "nach dem Ende des Laufs: widersprüchlich",
    ),
    "confirmed_at": (
        "letzter Lauf, der dieselbe Bewertung bestätigt hat", "mi_score_history.confirmed_at",
        "STORED", _US, "vor", "wird nachträglich fortgeschrieben",
        "nur der Zeitpunkt der Bewertung gilt",
        "nie als Zeitpunkt der ursprünglichen Bewertung verwenden",
    ),
    "recorded_at": (
        "Stempel der gespeicherten Bewertung oder Entscheidung; in Läufen dessen Beginn",
        "mi_score_history.recorded_at, si_*.recorded_at, wi_market_security.recorded_at",
        "STORED", _US, "vor", "untere Schranke: gespeichert wurde danach",
        "nicht belegbar", "nach dem Ende des Laufs: widersprüchlich",
    ),
    "available_at": (
        "spätester Zeitpunkt, ab dem ein unabhängiger Leser die Angabe nutzen konnte",
        "abgeleitet: seen_at, sonst Ende des schreibenden Laufs, sonst Stempel plus Annahme",
        "UPPER_BOUND", _US, "nach", "PROVEN mit Lesung, BOUNDED mit Laufende, sonst ESTIMATED",
        "UNKNOWN, nicht verwendbar", "CONTRADICTORY, nicht verwendbar",
    ),
    "detected_at": (
        "Auslöser gefunden", "efficiency.detect, sonst si_signals.recorded_at (Laufbeginn)",
        "MEASURED", _US, "vor", "in der Erkennung gemessen, im Betrieb untere Schranke",
        "Erkennung nicht belegbar", "vor dem Empfang: widersprüchlich",
    ),
    "decided_at": (
        "Zeitpunkt, für den die Entscheidung gelten soll", "si_decisions.decided_at",
        "STORED", _US, "vor", "aus den Belegen abgeleitet, nicht die Uhrzeit der Berechnung",
        "keine Entscheidung", "vor dem Signal: widersprüchlich",
    ),
    "judged_from": (
        "frühester Beginn der Berechnung einer Entscheidung", "si_decisions.recorded_at",
        "STORED", _US, "vor", "Beginn des Laufs, der gelesen, gerechnet und gespeichert hat",
        "decided_at gilt als Zeitpunkt der Berechnung", "nach dem Ende des Laufs: widersprüchlich",
    ),
    "persisted_at": (
        "Stempel der gespeicherten Entscheidung", "si_decisions.recorded_at",
        "STORED", _US, "vor", "untere Schranke: der Lauf speichert danach",
        "Einstieg nicht belegbar", "vor der Entscheidung: widersprüchlich",
    ),
    "stored_by": (
        "spätester Zeitpunkt, zu dem die Entscheidung gespeichert war",
        "si_runs.finished_at, sonst Beginn des nächsten Laufs, sonst längster Lauf",
        "UPPER_BOUND", _US, "nach", "BOUNDED mit Laufende oder nächstem Lauf, sonst ESTIMATED",
        "persisted_at gilt", "vor dem Beginn des Laufs: widersprüchlich",
    ),
    "valid_until": (
        "Ende der Gültigkeit", "si_decisions.document.valid_until",
        "STORED", "ganze Sekunde", "vor", "Regel: Blockzeit plus Gültigkeit der Strategie",
        "nicht prüfbar", "vor dem Signal: widersprüchlich",
    ),
    "earliest_executable_at": (
        "ab da ist sicher alles belegt, entschieden und gespeichert", "abgeleitet",
        "UPPER_BOUND", _US, "nach", "nie besser als der schwächste Teil",
        "kein Einstieg", "kein Einstieg",
    ),
}  # fmt: skip


class Class(StrEnum):
    ON_TIME = "ON_TIME"
    LATE = "LATE"
    EXPIRED_BEFORE_DECISION = "EXPIRED_BEFORE_DECISION"
    EXPIRED_BEFORE_PERSISTENCE = "EXPIRED_BEFORE_PERSISTENCE"
    INSUFFICIENT = "INSUFFICIENT_TIMESTAMP_EVIDENCE"
    CONTRADICTORY = "CONTRADICTORY_TIMESTAMPS"
    ORDER_NOT_PROVEN = "ORDER_NOT_PROVEN"
    DECIDED_TOO_SOON = "DECIDED_BEFORE_EVIDENCE"
    UNCERTAIN = "END_WITHIN_BOUNDS"
    ASSUMED = "IN_TIME_BY_ASSUMPTION"
    UNEXECUTABLE = "UNEXECUTABLE"
    RECONSTRUCTED = "RECONSTRUCTED"


CLASSES: Final[dict[Class, str]] = {
    Class.ON_TIME: "rechtzeitig entschieden, gespeichert und mit belegtem Kurs",
    Class.LATE: "gespeichert, aber der Einstieg läge nach Ablauf der Gültigkeit",
    Class.EXPIRED_BEFORE_DECISION: "Entscheidung erst nach Ablauf",
    Class.EXPIRED_BEFORE_PERSISTENCE: "entschieden, aber erst nach Ablauf gespeichert",
    Class.INSUFFICIENT: "ein nötiger Zeitpunkt fehlt",
    Class.CONTRADICTORY: "Zeitpunkte widersprechen sich",
    Class.ORDER_NOT_PROVEN: "nicht belegt, dass die Belege vor der Entscheidung da waren",
    Class.DECIDED_TOO_SOON: "ein Beleg entstand nachweislich erst nach der Entscheidung",
    Class.UNCERTAIN: "Speicherung nur auf eine Spanne genau, gültiger Einstieg daher offen",
    Class.ASSUMED: "rechtzeitig nur unter einer Annahme über Schreibdauer oder Commit",
    Class.UNEXECUTABLE: "rechtzeitig, aber ohne belegten Marktzustand beim Einstieg",
    Class.RECONSTRUCTED: "Belege erst nachträglich eingelesen",
}
PRICE_UNCHECKED: Final = "rechtzeitig, Kurs beim Einstieg nicht geprüft"


class Basis(StrEnum):
    """How well a moment is known, from the best to the worst."""

    PROVEN = "PROVEN"
    BOUNDED = "BOUNDED"
    ESTIMATED = "ESTIMATED"
    SIMULATED = "SIMULATED"
    UNKNOWN = "UNKNOWN"
    CONTRADICTORY = "CONTRADICTORY"


# What may carry a yes. A replay says of itself that it is one; an estimate does not.
PROOF: Final = frozenset({Basis.PROVEN, Basis.BOUNDED, Basis.SIMULATED})
BASES: Final[dict[Basis, str]] = {
    Basis.PROVEN: "durch eine Lesung oder einen eigenen Stempel belegt",
    Basis.BOUNDED: "durch eine belegte obere Schranke gedeckt",
    Basis.ESTIMATED: "nur unter einer Annahme über Schreibdauer oder Commit",
    Basis.SIMULATED: "Zeitpunkte einer Nachspielung, nicht des Betriebs",
    Basis.UNKNOWN: "nicht belegt",
    Basis.CONTRADICTORY: "Zeitpunkte widersprechen sich",
}
_ORDER: Final = {basis: n for n, basis in enumerate(Basis)}


def weakest(*items: Basis) -> Basis:
    """What rests on several moments is as good as the worst of them."""
    return max(items, key=lambda x: _ORDER[x])


@dataclass(frozen=True)
class Available:
    """The latest moment from which something could be used, how well that is known, and
    the stamp before which it cannot have been there."""

    at: datetime | None
    basis: Basis
    source: str
    not_before: datetime | None = None

    def before(self, moment: datetime) -> bool:
        """Strictly earlier. Two sources with the same stamp have no provable order, so
        an equal one counts as not yet there."""
        return self.at is not None and self.at < moment

    def surely_after(self, moment: datetime) -> bool:
        """Proven to have come later: only its own stamp can show that, never the upper
        bound and never a read that found it."""
        return self.not_before is not None and self.not_before > moment


def available(
    *, recorded_at: datetime | None, seen_at: datetime | None = None,
    committed_by: datetime | None = None, bound: timedelta | None = None,
    assumed_at: datetime | None = None, source: str,
) -> Available:  # fmt: skip
    """A row's availability: the read that returned it, else the end of the run that wrote
    it, else its stamp plus the longest its writer is assumed to take. Without any of these
    it is unknown. `assumed_at`: when a replay lets it be read; that is SIMULATED."""
    latest, basis = None, Basis.UNKNOWN
    if assumed_at is not None:
        latest, basis = assumed_at, Basis.SIMULATED
    elif seen_at is not None:
        latest, basis = seen_at, Basis.PROVEN
    elif recorded_at is not None and committed_by is not None:
        latest, basis = committed_by, Basis.BOUNDED
    elif recorded_at is not None and bound is not None:
        latest, basis = recorded_at + bound, Basis.ESTIMATED
    if latest is not None and recorded_at is not None and latest < recorded_at:
        return Available(None, Basis.CONTRADICTORY, source, recorded_at)
    return Available(latest, basis, source, recorded_at)


def together(items: Iterable[Available]) -> Available:
    """Evidence is complete when its last part is there; one missing part leaves it open,
    and the whole is as good as its worst part."""
    found = list(items)
    if not found:
        return Available(None, Basis.UNKNOWN, "NONE")
    basis = weakest(*(x.basis for x in found))
    stamps = [x.not_before for x in found if x.not_before is not None]
    earliest = max(stamps, default=None)
    for item in sorted(found, key=lambda x: -_ORDER[x.basis]):
        if item.at is None:
            return Available(None, basis, item.source, earliest)
    last = max(found, key=lambda x: x.at or datetime.min)
    return Available(last.at, basis, last.source, earliest)


@dataclass(frozen=True)
class Case:
    """The moments of one decision, as they were stored.

    `judged_from` and `stored_by` describe a decision written by a run: it read, judged and
    stored between them, in this order, in one process. Without them `decided_at` and
    `persisted_at` are taken as the moments of judging and storing themselves. `basis` is
    the quality of the decision's own moments: SIMULATED for those of a replay."""

    signal_at: datetime | None
    valid_until: datetime | None
    evidence: Available
    decided_at: datetime | None
    persisted_at: datetime | None
    judged_from: datetime | None = None
    stored_by: Available | None = None
    basis: Basis = Basis.PROVEN
    received_at: datetime | None = None  # its trade: never before the block it is from
    # The same trade's row. Late means imported history; a later evaluation of the market is
    # none. None: taken from the evidence as a whole.
    arrived_at: datetime | None = None

    @property
    def judged(self) -> tuple[datetime | None, datetime | None]:
        """The earliest and the latest the judgement can have been made."""
        if self.judged_from is None:
            return self.decided_at, self.decided_at
        return self.judged_from, None if self.stored_by is None else self.stored_by.at

    @property
    def stored(self) -> tuple[datetime | None, datetime | None]:
        """The earliest and the latest the decision can have been stored."""
        last = self.persisted_at if self.stored_by is None else self.stored_by.at
        return self.persisted_at, last

    @property
    def stored_surely_by(self) -> datetime | None:
        """The latest it was stored, if something shows it: an assumed end bounds nothing."""
        if self.stored_by is not None and self.stored_by.basis not in PROOF:
            return None
        return self.stored[1]

    @property
    def earliest_executable_at(self) -> datetime | None:
        """From here on evidence, judgement and storing are all over. None while the order
        of evidence and judgement is not shown: such a decision starts no entry."""
        if causality(self).state is not Order.ADMISSIBLE:
            return None
        return self.stored[1]


def stored_case(
    *, signal_at: datetime, valid_until: datetime, received_at: datetime,
    decided_at: datetime | None, stamped_at: datetime | None, stored_by: Available | None,
    imported_at: datetime | None = None, others: Iterable[Available] = (),
) -> Case:  # fmt: skip
    """A decision of the running operation from its rows, unchanged. With `stored_by` its
    stamp is the beginning of the run that judged it. `imported_at`: the stamp of its trade's
    row, better than its receipt where it is known; `others` are further rows it used."""
    written = None if imported_at is None else max(imported_at, received_at)
    trades = available(
        recorded_at=written or received_at, bound=STORED if written is None else COMMIT,
        source="wi_trades",
    )  # fmt: skip
    return Case(
        signal_at, valid_until, together([trades, *others]), decided_at, stamped_at,
        judged_from=None if stored_by is None else stamped_at, stored_by=stored_by,
        received_at=received_at, arrived_at=written or received_at,
    )  # fmt: skip


class Order(StrEnum):
    ADMISSIBLE = "ADMISSIBLE"
    NOT_PROVEN = "NOT_PROVEN"
    INADMISSIBLE = "INADMISSIBLE"
    MISSING = "MISSING"
    CONTRADICTORY = "CONTRADICTORY"


@dataclass(frozen=True)
class Causality:
    state: Order
    basis: Basis
    why: str


def causality(case: Case) -> Causality:
    """Whether the evidence was there before the decision was made, and that before it was
    stored. Strictly: equal stamps leave the order open.

    An upper bound can prove it: evidence readable at the latest at 2 was readable at 3. It
    can never disprove it: evidence readable at the latest at 8 may have been there at 3."""
    evidence, bad, open_ = case.evidence, Basis.CONTRADICTORY, Basis.UNKNOWN
    (judged, judged_last), (stored, stored_last) = case.judged, case.stored
    parts = [evidence.basis, *([] if case.stored_by is None else [case.stored_by.basis])]
    if bad in parts:
        return Causality(Order.CONTRADICTORY, bad, "BOUND_BEFORE_STAMP")
    if judged is None or stored is None or case.decided_at is None or evidence.at is None:
        return Causality(Order.MISSING, open_, "MOMENT_MISSING")
    if judged_last is None or stored_last is None:
        return Causality(Order.MISSING, open_, "END_OF_STORING_UNKNOWN")
    if stored_last < judged or stored_last < case.decided_at:
        return Causality(Order.CONTRADICTORY, bad, "STORED_BEFORE_DECIDED")
    first = min(evidence.at, case.decided_at, case.received_at or evidence.at)
    if case.signal_at is not None and first < case.signal_at:
        return Causality(Order.CONTRADICTORY, bad, "KNOWN_BEFORE_IT_HAPPENED")
    if evidence.surely_after(judged_last):
        return Causality(Order.INADMISSIBLE, Basis.PROVEN, "EVIDENCE_AFTER_DECISION")
    if not evidence.before(judged):
        return Causality(Order.NOT_PROVEN, open_, "EVIDENCE_NOT_SHOWN_BEFORE_DECISION")
    if case.judged_from is None:
        if stored_last == judged:
            return Causality(Order.NOT_PROVEN, open_, "STORING_NOT_SHOWN_AFTER_DECISION")
        found = weakest(evidence.basis, case.basis)
    else:
        # The run that judged had read these rows itself: that they were there by its end
        # is certain, and the assumed bound agrees that they were there before it began.
        found = weakest(
            Basis.BOUNDED if evidence.basis is Basis.ESTIMATED else evidence.basis, case.basis
        )
    if case.stored_by is not None:
        found = weakest(found, case.stored_by.basis)
    return Causality(Order.ADMISSIBLE, found, "EVIDENCE_BEFORE_DECISION")


def stored_in_time(case: Case, wait: timedelta = timedelta(0)) -> bool | None:
    """Whether the decision was stored within the validity, with `wait` left of it. None:
    the bounds of the storing lie on both sides of that moment, one is missing, or the
    later one is only assumed: an assumption is no yes."""
    first, last = case.stored
    if first is None or case.valid_until is None:
        return None
    end = case.valid_until - wait
    if first > end:
        return False
    if case.stored_by is not None and case.stored_by.basis not in PROOF:
        return None
    return True if last is not None and last <= end else None


def shown_causal(case: Case) -> bool | None:
    """Whether the evidence was there before the decision. None while only an assumption
    says so, or nothing does."""
    found = causality(case)
    if found.state is Order.INADMISSIBLE:
        return False
    return True if found.state is Order.ADMISSIBLE and found.basis in PROOF else None


def entry_at(case: Case, delay: int) -> datetime | None:
    start = case.earliest_executable_at
    return None if start is None else start + timedelta(seconds=delay)


def classify(case: Case, *, delay: int, price_proven: bool | None) -> Class:
    """What became of the stored decision in time. A certain obstacle is named before an
    open question. `price_proven` is asked only for an entry inside the validity; None there
    means nobody could say, which is not a price."""
    signal, end, order = case.signal_at, case.valid_until, causality(case)
    if signal is None or end is None:
        return Class.INSUFFICIENT
    if end < signal or order.state is Order.CONTRADICTORY:
        return Class.CONTRADICTORY
    if order.state is Order.MISSING:
        return Class.INSUFFICIENT
    came = case.arrived_at or case.evidence.not_before or case.evidence.at
    (judged, _), (stored, last) = case.judged, case.stored
    assert came is not None and judged is not None and stored is not None and last is not None
    if (came - signal).total_seconds() > LIVE_SECONDS:
        return Class.RECONSTRUCTED
    if order.state is Order.INADMISSIBLE:
        return Class.DECIDED_TOO_SOON
    if judged > end:
        return Class.EXPIRED_BEFORE_DECISION
    if stored > end:
        return Class.EXPIRED_BEFORE_PERSISTENCE
    wait = timedelta(seconds=delay)
    if stored + wait > end:
        return Class.LATE
    if order.state is Order.NOT_PROVEN:
        return Class.ORDER_NOT_PROVEN
    if last + wait > end:
        return Class.UNCERTAIN
    if order.basis is Basis.ESTIMATED:
        return Class.ASSUMED
    return Class.ON_TIME if price_proven else Class.UNEXECUTABLE


# Why a signal cannot be entered as modelled. Several may hold; each is said.
REASONS: Final[dict[str, str]] = {
    "ENTRY_AFTER_VALIDITY": "gespeichert, aber kein Einstieg mehr innerhalb der Gültigkeit",
    "EXPIRED": "vor Entscheidung oder Speicherung abgelaufen",
    "HINDSIGHT_ONLY": "nur rückblickend auswertbar",
    "EVIDENCE_AFTER_DECISION": "ein Beleg entstand nachweislich erst nach der Entscheidung",
    "NO_PRICE": "kein belegter Marktzustand beim Einstieg",
    "NO_SAFETY_PROOF": "kein gültiger Sicherheitsnachweis zur Entscheidung",
    "PRICE_NOT_CHECKED": "Kurs beim Einstieg nicht geprüft",
    "PRICE_ORDER_OPEN": "Trades in derselben Sekunde wie der Einstieg, Reihenfolge offen",
    "MOMENT_MISSING": "ein nötiger Zeitpunkt fehlt",
    "MOMENTS_CONTRADICT": "Zeitpunkte widersprechen sich",
    "ORDER_NOT_PROVEN": "nicht belegt, dass alle Belege vor der Entscheidung lesbar waren",
    "END_WITHIN_BOUNDS": "Speicherung nur auf eine Spanne genau, gültiger Einstieg daher offen",
    "ESTIMATE_ONLY": "nur unter einer Annahme über die Schreibdauer rechtzeitig",
}
# None of these shows that the entry was impossible: alone they leave the answer open.
OPEN_REASONS: Final = frozenset(
    {
        "PRICE_NOT_CHECKED", "PRICE_ORDER_OPEN", "MOMENT_MISSING", "MOMENTS_CONTRADICT",
        "ORDER_NOT_PROVEN", "END_WITHIN_BOUNDS", "ESTIMATE_ONLY",
    }
)  # fmt: skip
_REASON: Final[dict[Class, str]] = {
    Class.LATE: "ENTRY_AFTER_VALIDITY",
    Class.EXPIRED_BEFORE_DECISION: "EXPIRED",
    Class.EXPIRED_BEFORE_PERSISTENCE: "EXPIRED",
    Class.RECONSTRUCTED: "HINDSIGHT_ONLY",
    Class.INSUFFICIENT: "MOMENT_MISSING",
    Class.CONTRADICTORY: "MOMENTS_CONTRADICT",
    Class.ORDER_NOT_PROVEN: "ORDER_NOT_PROVEN",
    Class.DECIDED_TOO_SOON: "EVIDENCE_AFTER_DECISION",
    Class.UNCERTAIN: "END_WITHIN_BOUNDS",
    Class.ASSUMED: "ESTIMATE_ONLY",
}


@dataclass(frozen=True)
class Reach:
    """Whether the modelled entry could have been made in time, and what stood against it.
    It says nothing about whether the signal qualified."""

    answer: str  # YES / NO / UNKNOWN
    class_: Class
    reasons: tuple[str, ...]
    entry_at: datetime | None  # None unless the order of the moments is shown
    basis: Basis = Basis.UNKNOWN  # of the way in time; a YES is as good as this and no better


def reach(
    case: Case, *, delay: int, price_proven: bool | None, safety: str | None,
    price_order_open: bool = False,
) -> Reach:  # fmt: skip
    """`safety`: the status of the safety check of the stored decision. An unknown answer is
    never a yes; one certain obstacle is a no, whatever else is unknown. A way that rests on
    an assumption is no yes either; one of a replay is, and is marked SIMULATED."""
    class_ = classify(case, delay=delay, price_proven=price_proven)
    order = causality(case)
    reasons: list[str] = []
    if class_ in _REASON:
        reasons.append(_REASON[class_])
    elif class_ is Class.UNEXECUTABLE:
        reasons.append("PRICE_NOT_CHECKED" if price_proven is None else "NO_PRICE")
    elif price_order_open:
        reasons.append("PRICE_ORDER_OPEN")
    if safety != "PASS":
        reasons.append("NO_SAFETY_PROOF")
    answer = "YES" if not reasons else "UNKNOWN" if OPEN_REASONS.issuperset(reasons) else "NO"
    return Reach(answer, class_, tuple(reasons), entry_at(case, delay), order.basis)


LABELS: Final[dict[str, str]] = {
    "IN_TIME": "rechtzeitig erkannt",
    "TOO_LATE": "verspätet erkannt",
    "IN_HINDSIGHT": "nachträglich rekonstruiert",
    "NOT_EXECUTABLE": "zeitlich nicht ausführbar",
    "NOT_ADMISSIBLE": "zeitlich unzulässig",
    "UNCERTAIN": "zeitlich unsicher",
    "NO_PROOF": "fehlender Nachweis",
    "SAFETY_REFUSED": "Sicherheitsprüfung nicht bestanden",
}
_LABEL: Final[dict[Class, str]] = {
    Class.ON_TIME: "IN_TIME", Class.UNEXECUTABLE: "IN_TIME", Class.LATE: "NOT_EXECUTABLE",
    Class.EXPIRED_BEFORE_DECISION: "TOO_LATE", Class.EXPIRED_BEFORE_PERSISTENCE: "TOO_LATE",
    Class.RECONSTRUCTED: "IN_HINDSIGHT", Class.INSUFFICIENT: "UNCERTAIN",
    Class.CONTRADICTORY: "UNCERTAIN", Class.ORDER_NOT_PROVEN: "UNCERTAIN",
    Class.UNCERTAIN: "UNCERTAIN", Class.DECIDED_TOO_SOON: "NOT_ADMISSIBLE",
    Class.ASSUMED: "UNCERTAIN",  # an assumption is no confirmation
}  # fmt: skip
STAGES: Final[dict[str, str]] = {
    "RECEIPT": "vom Ereignis bis zum Empfang des letzten genutzten Trades",
    "DETECTION": "vom Empfang des letzten genutzten Trades bis zum Lauf, der es fand",
}


def timeline(
    case: Case, *, received_at: datetime | None, detected_at: datetime | None,
    delay: int, safety: str | None,
) -> dict[str, Any]:  # fmt: skip
    """The way of one stored signal for its reader: every moment as it was stored, how much
    validity was left, and whether the modelled entry could have been made. The price at
    that entry is not looked up here, so an unobstructed way is UNKNOWN, never YES."""
    told = reach(case, delay=delay, price_proven=None, safety=safety)
    order = causality(case)
    stored, last = case.stored
    steps = {"RECEIPT": (case.signal_at, received_at), "DETECTION": (received_at, detected_at)}
    seconds = {
        k: (b - a).total_seconds() for k, (a, b) in steps.items() if a is not None and b is not None
    }
    longest = None if detected_at is None or last is None else (last - detected_at).total_seconds()
    # How long the storing took is not known, only that it was no longer than this: another
    # stage is the slowest for certain when it took longer than that, and it never is itself.
    # Nor is it known of one whose end is only assumed.
    proven = case.stored_by is None or case.stored_by.basis in PROOF
    if not proven or longest is None or max(seconds.values(), default=0.0) < longest:
        seconds.clear()
    slowest = max(seconds, key=lambda k: seconds[k], default=None)
    # Read and refused is no missing proof.
    unsafe = {"PASS": [], "REJECTED": ["SAFETY_REFUSED"]}.get(safety or "", ["NO_PROOF"])
    labels = [_LABEL[told.class_], *unsafe]
    end = case.valid_until

    def left() -> float | None:
        """What was surely left; if nothing was, since when at least. None: both may be."""
        if end is None or stored is None:
            return None
        if stored > end:
            return (end - stored).total_seconds()
        # That it came too late rests on the stamp; that it did not, on when it was stored.
        if not proven or last is None or last > end:
            return None
        return (end - last).total_seconds()

    return {
        "event_at": case.signal_at, "received_at": received_at,
        "detected_at": detected_at, "decided_at": case.decided_at,
        "stored_at": stored, "stored_by": last,
        "stored_basis": str(case.basis if case.stored_by is None else case.stored_by.basis),
        "evidence_at": case.evidence.at, "evidence_basis": str(case.evidence.basis),
        "visible_at": None,  # nobody records when a page showed it
        "valid_until": end,
        "left_when_stored": left(),
        "delay": delay, "earliest_entry_at": told.entry_at if proven else None,
        "reachable": told.answer, "basis": str(told.basis), "basis_text": BASES[told.basis],
        "order": str(order.state), "class": str(told.class_),
        # The price is not looked up here: that is no price that was looked for in vain.
        "class_text": PRICE_UNCHECKED if told.class_ is Class.UNEXECUTABLE
        else CLASSES[told.class_],
        "reasons": [REASONS[r] for r in told.reasons],
        "labels": [{"key": k, "text": LABELS[k]} for k in labels],
        "slowest": None if slowest is None
        else {"text": STAGES[slowest], "seconds": round(seconds[slowest], 1)},
    }  # fmt: skip


def counted(classes: Iterable[Class]) -> Mapping[str, int]:
    out = {str(c): 0 for c in Class}
    for item in classes:
        out[str(item)] += 1
    return out


def document() -> dict[str, Any]:
    return {
        "moments": {k: dict(zip(FIELDS, v, strict=True)) for k, v in MOMENTS.items()},
        "categories": CATEGORIES,
        "bases": {str(k): v for k, v in BASES.items()},
        "classes": {str(k): v for k, v in CLASSES.items()},
        "stored": "gespeicherte Zeitpunkte werden nie verschoben; was später belegt ist, macht "
        "die frühere Entscheidung unsicher oder unzulässig, nie später",
        "order": "Beleg strikt vor der Entscheidung, Speicherung strikt danach; gleiche "
        "Zeitstempel zweier Quellen gelten als nicht geordnet",
        "upper_bound": "belegt nur, was vor ihr sicher da war; für die Zeit davor bleibt es offen",
        "derivation": "ein Beleg, der spätestens zum Zeitpunkt b lesbar war, war vor jeder "
        "Entscheidung nach b lesbar: so genügt eine belegte Schranke",
        "weakest": "ein zusammengesetzter Nachweis ist nie besser als sein schwächster Teil",
        "validity": "ein Zeitpunkt genau am Ende der Gültigkeit zählt noch",
    }


__all__ = [
    "BASES", "CATEGORIES", "CLASSES", "COMMIT", "EVALUATED", "MOMENTS", "OPEN_REASONS", "REASONS",
    "STORED", "Available", "Basis", "Case", "Causality", "Class", "Order", "Reach", "available",
    "causality", "classify", "counted", "document", "entry_at", "reach", "stored_case",
    "PROOF", "shown_causal", "stored_in_time", "timeline", "together", "weakest",
]  # fmt: skip
