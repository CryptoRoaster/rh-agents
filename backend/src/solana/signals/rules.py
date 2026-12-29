"""The versioned rule set of the Signal Intelligence: one document, one digest.

Every threshold was written down before any result of it was looked at. A
changed constant is another version with its own decisions; stored decisions keep
the version they were made with. The frozen protocols of the strategy research
(A, B, C) and of the exits are used as they are and are not part of this file.

The weights of the score are research hypotheses, not proven parameters, and a
score is an order of observation, never a probability of profit.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

from src.solana.wallets.research import rules as research

FAMILY: Final = "si-rules-1"
# Raised whenever the meaning of a check, a moment or a sample changes in code without a
# number changing: decisions of another revision are never mixed with these.
REVISION: Final = 3
CHAIN: Final = "solana"
MINUTE: Final = 60
HOUR: Final = 3_600
DAY: Final = 86_400
SOL: Final = 1_000_000_000

# --- strategies ---
# A, B and C raise their signals in the frozen research protocol; this layer reads them.
STRATEGIES: Final[dict[str, dict[str, Any]]] = {
    "A": {
        "name": "Wallet-Nachahmung",
        "origin": "research",
        "variant": "A2",
        "rule": "erster Kauf einer Wallet mit mindestens 3 vor dem Signal geschlossenen "
        "Positionen und positivem Netto darüber",
    },
    "B": {
        "name": "Wallet-Konsens",
        "origin": "research",
        "variant": "B3_60",
        "rule": "drei vermutlich unabhängige Käufergruppen in 60 Sekunden",
    },
    "C": {
        "name": "Marktmuster",
        "origin": "research",
        "variant": "C",
        "rule": "erstes erfülltes Muster C1 bis C6, ohne zu verwenden, wer handelt",
    },
    "D": {
        "name": "Bestätigter Wallet-Konsens",
        "origin": "signals",
        "variant": "D1",
        "rule": "drei unabhängige Käufergruppen in 10 Minuten mit positiver Vorgeschichte, "
        "steigendem Volumen und etabliertem, liquidem Markt",
    },
    "E": {
        "name": "Akkumulation vor Ausbruch",
        "origin": "signals",
        "variant": "E1",
        "rule": "wiederholte Käufe unabhängiger Gruppen über 60 Minuten bei moderater "
        "Kursbewegung in einem etablierten, liquiden Markt",
    },
}
WALLET_FREE: Final = ("C",)  # never judged by who trades

# --- market class both new hypotheses ask for ---
ESTABLISHED: Final[dict[str, int]] = {
    "min_age": DAY,
    "min_liquidity_usd": 100_000,
    "min_active_hours": 20,  # of the last 24
    "min_active_steps": 10,  # of the last 12 five-minute intervals
}
STEP: Final = 300

# --- strategy D: confirmed consensus ---
D: Final[dict[str, Any]] = {
    "window": 600,
    "min_groups": 3,
    "min_positive_groups": 2,  # groups with a positive record known before the signal
    "volume_reference": 3_600,  # the hour before the window, scaled to its length
    "min_volume_ratio": 1.5,
    "spacing": 900,
}

# --- strategy E: accumulation ---
E_WINDOWS: Final = (300, 900, 1_800, 3_600, 14_400)
E: Final[dict[str, Any]] = {
    "window": 3_600,  # primary; the other windows are exploratory
    "max_range": 0.15,  # highest over lowest price in the window
    "change": (-0.05, 0.10),  # last over first price
    "min_groups": 3,
    "min_repeat_groups": 2,  # groups that bought at least twice
    "min_net": 2 * SOL,
    "min_volume_growth": 1.2,  # second half over first half
    "max_buyer_share": 0.35,
    "liquidity_floor": 0.98,  # end over start
}

# --- strategy B: the exploratory grid ---
GRID_GROUPS: Final = (2, 3, 5)
GRID_WINDOWS: Final = (60, 180, 300, 600, 900)
GROUP_MODES: Final[dict[str, str]] = {
    "all": "jede vermutete Gruppe zählt als eine Stimme",
    "naive": "jede Wallet zählt einzeln (Vergleich: so sähe es ohne Gruppen aus)",
    "without_group": "die auffällige Gruppe zählt gar nicht",
}

# --- security and hard gates ---
SECURITY_MAX_AGE: Final = research.SECURITY_MAX_AGE_SECONDS
MIN_REAL_SOL: Final = research.MIN_REAL_SOL
MAX_TOP10_SHARE: Final = research.MAX_TOP10_SHARE
SUPPORTED_KINDS: Final = ("STANDARD", "PUMP_AMM_VERIFIED")
MIN_RECENT_TRADES: Final = 3  # in the last five minutes
MANIPULATION_WINDOW: Final = 300  # a shorter one would call every single buyer dominant
MAX_BUYER_SHARE: Final = 0.60  # one buyer above this share of the bought SOL excludes
MAX_ROUND_TRIPS: Final = 0.50  # share of wallets that bought and sold within the window
MAX_IMPACT: Final = 0.05  # price impact of the primary size at the entry
VALID_SECONDS: Final[dict[str, int]] = {"A": 120, "B": 120, "C": 120, "D": 600, "E": 900}
FOLLOW_UP_HOURS: Final = 720  # after a confirmation: one check of each further 30 days
LIVE_SECONDS: Final = 600  # a decision made later than this after the signal is a reconstruction

# --- execution ---
DELAYS: Final = (5, 15, 30, 60, 120, 300)
SIZES: Final = (10_000_000, 50_000_000, 100_000_000, 250_000_000, 500_000_000, SOL)
PRIMARY: Final[dict[str, Any]] = {
    "delay": research.PRIMARY["delay"],
    "size": research.PRIMARY["size"],
    "cost": research.PRIMARY["cost"],
    "exit": research.PRIMARY["exit"],
}
SIZE_SHARE: Final = 0.01  # a size above this share of the real SOL is not realistic
COSTS: Final = ("none", "standard", "stress", "adverse")
TIP: Final = 100_000  # adverse case only: a tip per attempt
RENT: Final = 2_039_280  # adverse case only: the token account's rent is not recovered
ADVERSE_SLIPPAGE_BPS: Final = 200  # adverse case: on top of the stress allowance, per side
STOP_LOSS: Final = 0.20
TAKE_PROFIT: Final = 0.25
TRAILING: Final = 0.20
TREND_BREAK: Final = 0.10  # below the price 60 s before
LIQUIDITY_LOSS: Final = 0.25  # below the highest since the entry
MAX_HOLD: Final = 300  # rules that wait for something end here
EXITS: Final[dict[str, dict[str, Any]]] = {
    **{
        f"T{s}": {"name": name, "seconds": s, "rule": f"alles {name} nach dem Einstieg"}
        for s, name in (
            (30, "30 s"),
            (60, "1 min"),
            (300, "5 min"),
            (900, "15 min"),
            (1_800, "30 min"),
            (3_600, "60 min"),
            (14_400, "4 h"),
            (86_400, "24 h"),
        )
    },
    "WALLET": {
        "name": "Ausstieg der Wallet",
        "rule": "erster beobachteter Verkauf einer beteiligten Wallet, einen Zeitversatz später",
    },
    "REVERSAL": {
        "name": "Umkehr des Konsenses",
        "rule": "zweite beteiligte Gruppe verkauft, einen Zeitversatz später",
    },
    "TREND": {
        "name": "Markttrendbruch",
        "rule": "Kurs 10 % unter dem Stand vor 60 s, einen Zeitversatz später",
    },
    "LIQUIDITY": {
        "name": "Liquiditätsverlust",
        "rule": "SOL im Markt 25 % unter dem Höchststand, einen Zeitversatz später",
    },
    "STOP": {
        "name": "Verlustgrenze −20 %",
        "rule": "erster belegter Kurs bei −20 %, einen Zeitversatz später",
    },
    "PROFIT": {
        "name": "Gewinnziel +25 %",
        "rule": "erster belegter Kurs bei +25 %, einen Zeitversatz später",
    },
    "TRAIL": {
        "name": "Nachgezogene Grenze",
        "rule": "20 % unter dem höchsten Kurs seit dem Einstieg, einen Zeitversatz später",
    },
}
HORIZONS: Final = (30, 60, 300, 900, 1_800, 3_600, 14_400, 86_400)
FINAL_AFTER: Final = DAY + 2 * HOUR  # nothing more is expected of a signal after this

# --- market phase, from what the recording proved up to the signal ---
PHASE: Final[dict[str, Any]] = {
    "window": 300,
    "min_trades": 5,
    "trend": 0.10,
    "sideways_range": 0.20,
    "breakout_range": 0.15,
    "breakout_gap": 60,
    "breakout": 0.05,
    "pullback_rise": 0.20,
    "pullback": (0.10, 0.40),
    "high_volatility": 0.40,
    "low_volatility": 0.10,
    "liquidity": 0.10,
    "quiet": 1_800,
}
PHASES: Final[dict[str, str]] = {
    "SIDEWAYS": "Seitwärtsbewegung",
    "UPTREND": "Aufwärtstrend",
    "DOWNTREND": "Abwärtstrend",
    "BREAKOUT": "Ausbruch",
    "PULLBACK": "Rücksetzer",
    "REVIVAL": "Wiederbelebung",
    "UNKNOWN": "Unbekannt",
}
CLASSES: Final[dict[str, str]] = {
    "NEW": "Neuer Launch",
    "YOUNG": "Junger Token",
    "OLDER": "Älterer Token",
    "OLDER_LIQUID": "Älter und liquide",
    "PERSISTENT": "Dauerhaft aktiv",
    "ESTABLISHED": "Etabliert",
    "MIGRATED": "Migriert",
    "UNKNOWN": "Unbekannt",
}

# --- score ---
WEIGHTS: Final[dict[str, int]] = {
    "market": 15,
    "wallets": 20,
    "consensus": 15,
    "confirmation": 15,
    "history": 15,
    "reward": 10,
    "execution": 10,
}
COMPONENTS: Final[dict[str, str]] = {
    "market": "Marktqualität",
    "wallets": "Wallet-Qualität",
    "consensus": "Unabhängiger Konsens",
    "confirmation": "Marktbestätigung",
    "history": "Strategiehistorie",
    "reward": "Chance und Risiko",
    "execution": "Kosten und Ausführung",
}
NOT_APPLICABLE: Final[dict[str, tuple[str, ...]]] = {
    "A": ("consensus",),  # one wallet is followed: there is no consensus to judge
    "C": ("wallets", "consensus"),
}
LIQUIDITY_SCALE: Final = (5.0, 1_000.0)  # SOL: no points below, all points above, logarithmic
EVIDENCE_DAYS: Final = 90  # how far back the earlier cases of a strategy count
MIN_CASES: Final = 10  # comparable cases before a history or a reward earns anything

# --- evaluation ---
STAGES: Final[dict[str, str]] = {
    "INSUFFICIENT_DATA": "Datenbasis reicht nicht",
    "EXPLORATORY": "Explorativ ausgewertet",
    "CANDIDATE": "Kandidat für die Vorwärtsprüfung",
    "FORWARD_TESTING": "Vorwärtsprüfung läuft",
    "VALIDATED": "Vorwärts bestätigt",
    "FAILED": "Nicht bestätigt",
    "DEGRADED": "Nach Bestätigung verschlechtert",
}
MINIMUMS: Final[dict[str, int]] = {"positions": 150, "tokens": 60, "days": 20}
MAX_UNRESOLVED: Final = 0.20  # above this share no result may qualify
EFFECT: Final = 0.05  # the smallest edge worth finding: 5 % of the stake per position
POWER_Z: Final = (1.6449, 0.8416)  # one-sided 5 %, power 80 %
FDR_Q: Final = 0.10
FOLDS: Final = 4  # walk-forward

# --- virtual books ---
CAPITAL: Final = SOL
MAX_OPEN: Final = research.MAX_OPEN_POSITIONS
MAX_PER_TOKEN: Final = 1
MAX_PER_GROUP: Final = 3
COMBINED: Final = ("D", "E", "B", "A", "C")  # who comes first when two want the same token

# --- grouping ---
EPISODE: Final = 900  # signals of one token in one such interval are one opportunity


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "revision": REVISION,
        "research": research.PROTOCOL,
        "strategies": STRATEGIES,
        "established": ESTABLISHED,
        "step": STEP,
        "D": D,
        "E": [E, E_WINDOWS],
        "grid": [GRID_GROUPS, GRID_WINDOWS, GROUP_MODES],
        "gates": {
            "security_max_age": SECURITY_MAX_AGE,
            "min_real_sol": MIN_REAL_SOL,
            "max_top10": MAX_TOP10_SHARE,
            "kinds": SUPPORTED_KINDS,
            "recent_trades": MIN_RECENT_TRADES,
            "manipulation_window": MANIPULATION_WINDOW,
            "buyer_share": MAX_BUYER_SHARE,
            "round_trips": MAX_ROUND_TRIPS,
            "impact": MAX_IMPACT,
            "valid": VALID_SECONDS,
            "live": LIVE_SECONDS,
        },
        "execution": {
            "delays": DELAYS,
            "sizes": SIZES,
            "primary": PRIMARY,
            "size_share": SIZE_SHARE,
            "costs": COSTS,
            "adverse": [TIP, RENT, ADVERSE_SLIPPAGE_BPS],
            "exits": EXITS,
            "terms": [STOP_LOSS, TAKE_PROFIT, TRAILING, TREND_BREAK, LIQUIDITY_LOSS, MAX_HOLD],
            "horizons": HORIZONS,
        },
        "phase": PHASE,
        "score": [WEIGHTS, NOT_APPLICABLE, LIQUIDITY_SCALE, MIN_CASES, EVIDENCE_DAYS],
        "evaluation": [MINIMUMS, MAX_UNRESOLVED, EFFECT, POWER_Z, FDR_Q, FOLDS],
        "books": [CAPITAL, MAX_OPEN, MAX_PER_TOKEN, MAX_PER_GROUP, COMBINED],
        "episode": EPISODE,
    }


def digest_of(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


DIGEST: Final = digest_of(document())[:12]
VERSION: Final = f"{FAMILY}:{DIGEST}"


def hypothesis(strategy: str) -> dict[str, Any]:
    """The frozen statement a new strategy is judged by, with its own digest."""
    own = {"D": D, "E": E}[strategy]
    body = {
        # Every check, cost, validity and grouping: a loosened one is another hypothesis.
        "rules": VERSION,
        "strategy": strategy,
        "variant": STRATEGIES[strategy]["variant"],
        "rule": STRATEGIES[strategy]["rule"],
        "parameters": {**own, "market": ESTABLISHED},
        "primary": PRIMARY,
        "metric": "Netto je Position in Lamports, Untergrenze des 90-%-Intervalls "
        "(Stichprobe nach Token)",
        "against": {"D": "B", "E": "RANDOM"}[strategy],
        "criterion": "Untergrenze über null und besser als die Vergleichsgruppe mit belegter "
        "Sicherheit im selben Zeitraum; jeder Termin wird genau einmal ausgewertet, nur der "
        "letzte entscheidet; nach einer Bestätigung prüft je ein Termin die nächsten 30 Tage "
        "und kann sie nur zurücknehmen",
        "evaluated_after_hours": list(research.HORIZONS_HOURS),
        "follow_up_hours": FOLLOW_UP_HOURS,
        "exclusions": "alle Pflichtprüfungen bestanden; ungeklärte Ausstiege höchstens "
        f"{MAX_UNRESOLVED:.0%}, auch als Totalverlust gerechnet noch positiv",
        "minimums": MINIMUMS,
    }
    digest = digest_of(body)[:12]
    return {"id": f"si-{strategy.lower()}1:{digest}", "digest": digest, **body}


__all__ = ["DIGEST", "VERSION", "digest_of", "document", "hypothesis"]
