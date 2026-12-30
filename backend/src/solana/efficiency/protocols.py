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
    "available": "erste belegte Lesung durch einen unabhängigen Leser; für Historie das Ende des "
    "schreibenden Laufs oder Zeitstempel plus dessen Obergrenze, als ESTIMATED ausgewiesen",
    "decision_at": "frühestens, wenn der letzte nötige Beleg verfügbar ist",
    "entry_at": "spätester Zeitpunkt aus Verfügbarkeit, Entscheidung und Speicherung, plus "
    "Verzögerung",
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
    }
    digest = signals.digest_of(body)[:12]
    return {"id": f"{family}:{digest}", "state": STATE, "frozen_at": None, "digest": digest, **body}


def proposals() -> Mapping[str, dict[str, Any]]:
    return {family: proposal(family) for family in _NEXT}


__all__ = ["DELAYS", "IN_FORCE", "current", "proposal", "proposals", "unchanged"]
