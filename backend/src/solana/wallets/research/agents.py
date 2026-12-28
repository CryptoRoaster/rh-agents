"""What each agent could add to the research, and the read-only contract for it.

An assessment of the recorded facts, not an integration: no agent reads this,
none is activated, and nothing here changes a decision, an approval or a trade
release. A later integration takes `contract()` and its version.
"""

from __future__ import annotations

from typing import Any, Final

CONTRACT_VERSION: Final = "rh-strategy-research-contract/1"

AGENTS: Final[tuple[dict[str, str], ...]] = (
    {
        "agent": "ORBIT",
        "role": "Marktbeteiligung und Kapitalfluss",
        "verdict": "ALREADY_COVERED",
        "finding": "Käuferzahl, Nettozufluss und neue Käufer stehen als deterministische Merkmale "
        "je Signal bereit; ein Agent ergänzt sie derzeit nicht.",
    },
    {
        "agent": "ATLAS",
        "role": "Sicherheit, Creator und Geldgeber",
        "verdict": "USEFUL_WITH_DATA",
        "finding": "Sicherheitsnachweise fehlen für alle heutigen Märkte; mit Messwerten könnte "
        "ATLAS Creator- und Geldgeberrisiken einordnen.",
    },
    {
        "agent": "SIGNAL",
        "role": "Organische oder koordinierte Aktivität",
        "verdict": "USEFUL_WITH_DATA",
        "finding": "Beziehungshinweise fließen bereits in die Zählung unabhängiger Stimmen ein; "
        "die Datenbasis (Same-Slot, Geldgeber) ist noch dünn.",
    },
    {
        "agent": "VECTOR",
        "role": "Marktstruktur und Muster",
        "verdict": "ALREADY_COVERED",
        "finding": "Muster C1–C7 sind feste, prüfbare Regeln. Frühere Agentenurteile auf "
        "denselben Märkten waren überwiegend nicht verwertbar.",
    },
    {
        "agent": "PULSE",
        "role": "Zeitpunkt",
        "verdict": "ALREADY_COVERED",
        "finding": "Verzögerung und Haltedauer sind Sensitivitätsachsen; ein Agent hat keine "
        "zusätzliche Information.",
    },
    {
        "agent": "ANCHOR",
        "role": "Liquidität und Kosten",
        "verdict": "ALREADY_COVERED",
        "finding": "Preiswirkung, Gebühren und Kurvengrenzen werden aus den Reserven berechnet.",
    },
    {
        "agent": "FUSE",
        "role": "Verbindung unabhängiger Hinweise",
        "verdict": "TOO_EARLY",
        "finding": "Erst sinnvoll, wenn mindestens zwei Strategien unabhängig bestätigt sind.",
    },
    {
        "agent": "COMMANDER",
        "role": "Spätere Koordination",
        "verdict": "TOO_EARLY",
        "finding": "Keine bestätigte Strategie, die zu koordinieren wäre.",
    },
    {
        "agent": "SENTINEL",
        "role": "Freigabe",
        "verdict": "UNCHANGED",
        "finding": "Kein Feld dieses Vertrags gewährt oder ändert eine Freigabe.",
    },
    {
        "agent": "LEDGER",
        "role": "Nachvollziehbarkeit",
        "verdict": "ALREADY_COVERED",
        "finding": "Regelversion, Signalschlüssel und Datenstand sind je Ergebnis gespeichert.",
    },
)


def contract(protocol: str) -> dict[str, Any]:
    return {
        "contract": CONTRACT_VERSION,
        "mode": "READ_ONLY",
        "activation": "NOT_ACTIVE",
        "protocol": protocol,
        "agents": AGENTS,
        "fields": {
            "signal_key": "sha256 of protocol, variant and trigger",
            "variant": "frozen rule that raised the signal",
            "signal_at": "block time of the trigger",
            "known_at": "when the recording had it",
            "features": "facts known at the signal, never later ones",
            "security": "PASS, FAIL or UNKNOWN; UNKNOWN is never a permissible entry",
            "verdict": "forward validation result, or PENDING",
        },
        "trade_release": "NOT_GRANTED",
    }


__all__ = ["AGENTS", "CONTRACT_VERSION", "contract"]
