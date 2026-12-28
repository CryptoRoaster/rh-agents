"""The frozen exits: one protocol, one digest, few hypotheses named in advance.

The entry signals are `wi-research-1`'s. Everything here was fixed before the
forward sample of this protocol began. Its four primary hypotheses compare one
exit per strategy with the reference exit (all after 60 s) on the same cases;
every other exit, delay, size and cost is sensitivity analysis and is reported
as such, however good it looks.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

from src.solana.wallets.research import rules as research

FAMILY: Final = "wi-exit-1"
VARIANTS: Final = ("A2", "B3_60", "C", "M", "RANDOM")
DELAYS: Final = research.DELAYS
REFERENCE: Final = "T60"
MAX_HOLD: Final = 300  # every rule that waits for something ends here
FLOW_SECONDS: Final = 30
MIN_FLOW: Final = 500_000_000  # lamports sold in FLOW_SECONDS before pressure counts
HORIZONS: Final = (120, 300, 900, 1_800, 3_600)
PATH_SECONDS: Final = 600

FAMILIES: Final[dict[str, str]] = {
    "TIME": "Zeit",
    "PROFIT": "Gewinnziel",
    "LOSS": "Verlustgrenze",
    "TRAIL": "Nachgezogene Grenze",
    "STAGED": "Gestaffelt",
    "WALLET": "Wallet-Verhalten",
    "MARKET": "Marktverhalten",
    "RISK": "Sicherheitsrisiko",
}


def _exit(family: str, name: str, rule: str, **values: Any) -> dict[str, Any]:
    return {"family": family, "name": name, "rule": rule, **values}


EXITS: Final[dict[str, dict[str, Any]]] = {
    **{
        f"T{s}": _exit("TIME", f"{s} s", f"alles {s} s nach dem Einstieg", seconds=s)
        for s in (15, 30, 60, 120, 300, 600)
    },
    **{
        f"P{gain:02d}": _exit(
            "PROFIT",
            f"+{gain} % / −{loss} %",
            f"erster Kurs bei +{gain} % oder −{loss} %, sonst nach {MAX_HOLD} s",
            gain=gain / 100,
            loss=loss / 100,
        )
        for gain, loss in ((5, 10), (10, 10), (15, 15), (20, 20), (30, 20))
    },
    **{
        f"L{loss}": _exit(
            "LOSS",
            f"−{loss} %",
            f"erster Kurs bei −{loss} %, sonst nach {MAX_HOLD} s",
            loss=loss / 100,
        )
        for loss in (10, 20)
    },
    **{
        f"R{gap}": _exit(
            "TRAIL",
            f"{gap} % unter Hoch",
            f"{gap} % unter dem höchsten Kurs seit dem Einstieg, sonst nach {MAX_HOLD} s",
            trail=gap / 100,
        )
        for gap in (10, 20)
    },
    "G15": _exit(
        "STAGED",
        "½ bei +15 %, Rest 15 % unter Hoch",
        f"Hälfte bei +15 %, Rest 15 % unter dem höchsten Kurs oder nach {MAX_HOLD} s",
        gain=0.15,
        trail=0.15,
    ),
    "W_SALE": _exit(
        "WALLET", "Erster Verkauf", "erster Verkauf einer Signal-Wallet, sonst nach 300 s"
    ),
    "W_PART": _exit(
        "WALLET",
        "Anteilig mitverkaufen",
        "bei jedem Verkauf der Signal-Wallet deren verkaufter Anteil, Rest nach 300 s "
        "(nur Strategie A)",
    ),
    "W_FULL": _exit(
        "WALLET",
        "Vollständiger Ausstieg",
        "wenn die Signal-Wallet ihre Position ganz verkauft hat, sonst nach 300 s "
        "(nur Strategie A)",
    ),
    "W_TWO": _exit(
        "WALLET",
        "Zwei Konsens-Wallets",
        "zweite verkaufende Wallet der Konsensgruppe, sonst nach 300 s (nur Strategie B)",
    ),
    "W_FADE": _exit(
        "WALLET",
        "Keine neuen Käufer",
        "30 s ohne einen Käufer, der seit dem Einstieg noch nicht gekauft hatte; sonst nach 300 s",
    ),
    "M_FADE": _exit("MARKET", "Kaufvolumen bleibt aus", "20 s ohne Kauf, sonst nach 300 s"),
    "M_SELL": _exit(
        "MARKET",
        "Verkaufsdruck",
        "in 30 s mehr SOL verkauft als gekauft und mindestens 0,5 SOL verkauft; sonst nach 300 s",
    ),
    "M_LIQ": _exit(
        "MARKET",
        "Liquidität fällt",
        "SOL im Markt 20 % unter dem höchsten Stand seit dem Einstieg; sonst nach 300 s",
        drop=0.20,
    ),
    "M_MOM": _exit(
        "MARKET",
        "Momentum verloren",
        "Kurs 5 % unter dem Kurs 30 s davor; sonst nach 300 s",
        drop=0.05,
    ),
    "S_CREATOR": _exit("RISK", "Creator verkauft", "erster Verkauf des Creators; sonst nach 300 s"),
    "S_SECURITY": _exit(
        "RISK",
        "Sicherheit verletzt",
        "eine spätere Messung lehnt den Markt ab; sonst nach 300 s",
    ),
}

# Fixed in advance: exit, strategy variant, and why. All against T60, same cases,
# at the primary parameters of `wi-research-1` (30 s, 0.10 SOL, standard costs).
PRIMARY: Final[dict[str, dict[str, str]]] = {
    "A2": {"exit": "W_SALE", "why": "wer der Wallet folgt, verkauft mit ihr"},
    "B3_60": {"exit": "W_TWO", "why": "die Gruppe löst sich auf, wenn zwei verkaufen"},
    "C": {"exit": "M_LIQ", "why": "das Muster ist Zufluss; fließt er ab, ist es vorbei"},
    "M": {"exit": "R10", "why": "Momentum endet mit dem ersten deutlichen Rückgang"},
}
# A rule that waits is priced early when it triggers, but only a market watched to
# the end can show that it did not. Comparing whatever could be priced would favour
# such rules, so a comparison takes only cases watched for the whole maximum hold.
COMPARE_SECONDS: Final = MAX_HOLD
HORIZONS_HOURS: Final = research.HORIZONS_HOURS
VALIDATION_MINIMUMS: Final = research.VALIDATION_MINIMUMS


def applies(code: str, variant: str) -> bool:
    if code in ("W_PART", "W_FULL"):
        return variant.startswith("A")
    if code == "W_TWO":
        return variant.startswith("B")
    if code == "W_SALE":
        return variant[0] in "AB"
    return True


def needs_traders(code: str) -> bool:
    """Whether the rule watches who trades. Account states show prices, not
    traders: where only they cover the market, such a rule may have fired unseen
    (a followed wallet that never sold would be the one missing)."""
    return EXITS[code]["family"] == "WALLET" or code == "S_CREATOR"


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "signals": research.PROTOCOL,
        "variants": VARIANTS,
        "delays": DELAYS,
        "exits": EXITS,
        "reference": REFERENCE,
        "max_hold": MAX_HOLD,
        "flow": [FLOW_SECONDS, MIN_FLOW],
        "primary": PRIMARY,
        "comparison": f"same cases, each proven for {COMPARE_SECONDS} s after the entry; "
        "a rule that watches traders only where the traders are proven as long",
        "horizons": HORIZONS,
        "path_seconds": PATH_SECONDS,
        "security": "newest reading known at the entry (signal plus delay), at most "
        f"{research.SECURITY_MAX_AGE_SECONDS} s old; never a later one",
        "price_evidence": "linked trades, observed silence, account states inside a proven "
        "interval; a PumpSwap state only from a verified pool",
        "horizons_hours": HORIZONS_HOURS,
        "minimums": VALIDATION_MINIMUMS,
    }


DIGEST: Final = hashlib.sha256(
    json.dumps(document(), sort_keys=True, default=str, ensure_ascii=False).encode()
).hexdigest()[:12]
PROTOCOL: Final = f"{FAMILY}:{DIGEST}"
