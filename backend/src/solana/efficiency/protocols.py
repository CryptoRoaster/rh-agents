"""The next protocol versions, written down and not in force.

A version exists here only where the method changes: when evidence counts as there, when
an entry may begin, what becomes of a late decision. Thresholds, triggers, costs and
horizons are the existing ones, by reference to their digest. None is frozen, none has a
sample, and no store is written: freezing one is an operator's decision of its own.

The protocols in force are checked, not changed: their digests are listed as they were
when this was written, and `unchanged` says whether the code still yields them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from src.solana.markets import rules as markets
from src.solana.signals import operate as signal_operation
from src.solana.signals import rules as signals
from src.solana.signals import timing
from src.solana.wallets.exits import rules as exits
from src.solana.wallets.research import rules as research

IN_FORCE: Final[dict[str, str]] = {
    "wi-research-1": "42f38abfb434",
    "wi-exit-1": "a643a096daed",
    "mi-rules-1": "b2004e627baf",
    "si-rules-1": "477d4c353b3a",
    "si-operation-1": "6af9872e2ea9",
    "si-d1": "3ae61e0ffd5f",
    "si-e1": "30a48d7c4b04",
}
DELAYS: Final = (1, 2, 3, 5, 8, 10, 15, 30, 60, 120, 300)
STATE: Final = "NOT_FROZEN"


def current() -> dict[str, str]:
    """The digests this code yields for the protocols in force."""
    return {
        "wi-research-1": research.PROTOCOL.split(":")[1],
        "wi-exit-1": exits.PROTOCOL.split(":")[1],
        "mi-rules-1": markets.DIGEST,
        "si-rules-1": signals.DIGEST,
        "si-operation-1": signal_operation.DIGEST,
        "si-d1": signals.hypothesis("D")["digest"],
        "si-e1": signals.hypothesis("E")["digest"],
    }


def unchanged() -> dict[str, bool]:
    now = current()
    return {key: now[key] == digest for key, digest in IN_FORCE.items()}


_CAUSAL: Final[dict[str, Any]] = {
    "time_model": timing.document(),
    "available": "erste belegte Lesung durch einen unabhängigen Leser; sonst das Ende des "
    "schreibenden Laufs als belegte Schranke; sonst Zeitstempel plus angenommene Dauer, als "
    "ESTIMATED ausgewiesen und nie als Beweis gezählt",
    "decision_at": "der Zeitpunkt, zu dem geurteilt wurde, gelesen von der Uhr des Laufs; nie der "
    "Empfang, nie nachträglich verschoben, auch nicht auf den Zeitpunkt eines Belegs",
    "order": "jeder Beleg nachweislich vor der Entscheidung, die Speicherung nachweislich danach; "
    "gleiche Zeitstempel zweier Quellen gelten als nicht geordnet; ein später Beleg macht die "
    "gespeicherte Entscheidung unzulässig und nie später",
    "stored_at": "nach dem Commit gelesen; der Zeitstempel in der Zeile ist nur die untere Grenze",
    "entry_at": "späteste belegte Speicherung plus Verzögerung; liegt ein Trade in derselben "
    "Sekunde, gilt der Preis als offen",
    "safety": "ein Sicherheitsnachweis zählt ab dem Schreiben seiner Zeile; eine frühere "
    "Entscheidung bleibt ohne ihn, eine neue mit ihm hat ihren eigenen Zeitpunkt",
    "price": "nur der erste Preis nach entry_at derselben Entscheidung; ein besserer aus einer "
    "früheren oder späteren wird nie eingesetzt",
    "status": "Regeln, die an einer Aufzeichnung gewählt wurden, sind auf ihr EXPLORATORY; "
    "bestätigend ist nur eine Stichprobe, die ganz nach dem Einfrieren entstand",
    "validity": "unverändert; ein Einstieg danach findet nicht statt",
    "late": "nicht gehandelt; als LATE oder EXPIRED gezählt, nie verworfen",
    "missing": "INSUFFICIENT_TIMESTAMP_EVIDENCE, nie geschätzt",
    "imported_later": "RECONSTRUCTED; eigene Zeile, nie mit LIVE zusammengerechnet",
    "gaps": "ohne belegten Marktzustand kein Einstieg und kein Ausstieg",
    "delays": list(DELAYS),
    "watch_proofs": "eine laufende Beobachtung belegt nur die Zeit bis zu ihrem letzten "
    "gespeicherten Nachweis; sie zählt ab dessen Speicherung, nie über eine Lücke hinweg",
    "tallies": "Stunden und Schritte lesen nur Beobachtungen, deren Zeile schon geschrieben war",
    "redecision": "ein Nachweis, der innerhalb der Gültigkeit eintrifft, führt zu genau einer "
    "neuen Entscheidung mit eigenem Zeitpunkt; die frühere bleibt gespeichert",
    "control": "eine Prüfung mit absichtlich vorgezogenem Nachweis muss ihn finden",
    "observation": "jede Änderung von Reservierung, Freigabe, Auswahl oder Verlängerung beginnt "
    "einen eigenen Beobachtungsabschnitt; Stichproben davor und danach werden nie addiert",
    "excluded_for": [str(c) for c in timing.Class if c is not timing.Class.ON_TIME],
    "looks": "jeder Termin genau einmal, nur der letzte entscheidet",
}

# What each of the five risks is stopped by: the field above and where the code asks for it.
GUARDS: Final[dict[str, dict[str, str]]] = {
    "BACKDATED_DECISION": {
        "risk": "rückdatierte Entscheidung", "by": "decision_at, order",
        "asked_in": "timing.causality",
    },
    "LATER_EVIDENCE": {
        "risk": "Nutzung später bekannter Belege", "by": "available, order, control",
        "asked_in": "timing.causality, lookahead.examine",
    },
    "RETROACTIVE_SAFETY": {
        "risk": "rückwirkend verfügbare Sicherheitsdaten", "by": "safety, redecision",
        "asked_in": "timing.reach, study.case_of",
    },
    "IMPROVED_ENTRY": {
        "risk": "nachträglich verbesserter Einstieg", "by": "stored_at, entry_at, price",
        "asked_in": "timing.entry_at, study.same_second",
    },
    "MIXED_RESEARCH": {
        "risk": "explorative und bestätigende Forschung vermischt", "by": "status, looks",
        "asked_in": "holdout.state",
    },
}  # fmt: skip
# What the protocols in force may still be read for. Nothing stored was changed.
USABLE: Final[dict[str, str]] = {
    "wi-research-1": "Rangfolge der Regeln auf derselben Zeitachse; keine Aussage über "
    "erreichbare Einstiege, weil die Verzögerung ab der Blockzeit zählt",
    "wi-exit-1": "Vergleich von Ausstiegen nach demselben Einstieg; der Einstieg selbst ist "
    "hypothetisch",
    "mi-rules-1": "uneingeschränkt für Marktklassen; als Beleg eines Signals erst ab dem Ende "
    "des Laufs, der sie schrieb",
    "si-rules-1": "Auslöser, Prüfungen und Ablehnungen; Zeitstempel der Entscheidung ist der "
    "Empfang und kein Beleg, wann geurteilt wurde; Ergebnisse nach Kosten nur explorativ",
    "si-operation-1": "uneingeschränkt; regelt nur den Betrieb",
    "si-d1": "läuft unverändert weiter; der Anteil mit später geschriebener Beobachtung ist "
    "beim Lesen des Urteils mit anzugeben",
    "si-e1": "läuft unverändert weiter; bisher ohne Fall",
}  # fmt: skip

_NEXT: Final[dict[str, dict[str, Any]]] = {
    "wi-research-2": {
        "replaces": "wi-research-1",
        "changes": "Verzögerung zählt ab Verfügbarkeit statt ab Blockzeit; Gruppen und "
        "Wallet-Historie nur, soweit damals schon bekannt",
        "sources": ["wi_trades", "wi_market_watches", "wi_market_security", "wi_relation_hints"],
        "costs": "wi-research-1 costs, unverändert",
        "against": ["A1", "A2_CONTROL", "M", "RANDOM", "FIRST_SECURE"],
        "minimums": signals.MINIMUMS,
        "looks_after_hours": list(research.HORIZONS_HOURS),
    },
    "wi-exit-2": {
        "replaces": "wi-exit-1",
        "changes": "Ausstiegsregeln beginnen erst mit dem ausführbaren Einstieg; ein Ausstieg "
        "davor ist kein Ergebnis",
        "sources": ["wi_market_states", "wi_state_watches", "wi_trades"],
        "costs": "wi-exit-1 costs, unverändert",
        "against": ["A2", "B3_60", "C", "M", "RANDOM"],
        "minimums": signals.MINIMUMS,
        "looks_after_hours": list(research.HORIZONS_HOURS),
    },
    "si-rules-2": {
        "replaces": "si-rules-1",
        "changes": "Marktbewertung zählt erst mit dem Ende ihres Laufs; Einstieg nach der "
        "Speicherung; Zeitklasse je Signal; ereignisbasierte Erkennung mit denselben Auslösern",
        "sources": ["wi_*", "mi_score_history", "mi_runs"],
        "costs": "si-rules-1 costs, unverändert",
        "against": ["B", "RANDOM"],
        "minimums": signals.MINIMUMS,
        "looks_after_hours": list(research.HORIZONS_HOURS),
    },
}


def proposal(family: str) -> dict[str, Any]:
    own = _NEXT[family]
    body = {
        "family": family,
        "thresholds_of": f"{own['replaces']}:{IN_FORCE[own['replaces']]}",
        **own,
        "causal": _CAUSAL,
        "guards": GUARDS,
    }
    digest = signals.digest_of(body)[:12]
    return {"id": f"{family}:{digest}", "state": STATE, "frozen_at": None, "digest": digest, **body}


def proposals() -> Mapping[str, dict[str, Any]]:
    return {family: proposal(family) for family in _NEXT}


__all__ = [
    "DELAYS",
    "GUARDS",
    "IN_FORCE",
    "USABLE",
    "current",
    "proposal",
    "proposals",
    "unchanged",
]
