"""The frozen rule set of the strategy research: one protocol, one digest.

Everything that could be tuned after seeing results is a constant here and part
of `document()`. Its digest names the protocol; a changed constant is a new
protocol with its own signals and its own validation, and the old one stays.

The primary comparison was fixed before the forward sample began
(`PRIMARY`): 30 s delay, 0.10 SOL, standard costs, exit 60 s after the entry,
the same for every strategy and baseline. All other delays, sizes, costs, exits
and variants are sensitivity analysis.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

FAMILY: Final = "wi-research-1"
DELAYS: Final = (5, 15, 30, 60, 120)
SIZES: Final = (10_000_000, 50_000_000, 100_000_000, 250_000_000, 500_000_000)
COSTS: Final = ("none", "standard", "stress")

# --- execution assumptions -------------------------------------------------------------
# The delay runs from the trigger's block time to the hypothetical fill:
# detection (~1 s measured), security check (~2 s), processing and landing (~1 s).
MIN_FEASIBLE_SECONDS: Final = 4
BASE_FEE_LAMPORTS: Final = 5_000  # one signature
PRIORITY_FEE_LAMPORTS: Final = 200_000  # median recorded fee 2026-12-27 less the base fee
SLIPPAGE_BPS: Final = {"none": 0, "standard": 100, "stress": 200}
FEE_FACTOR: Final = {"none": 0, "standard": 1, "stress": 2}
# Failed attempts per successful transaction. ASSUMPTION: the fetched
# transactions are successes only, so no share can be measured from them.
FAILED_ATTEMPTS: Final = {"none": 0.0, "standard": 0.1, "stress": 0.5}
IMPACT_FLAG: Final = 0.01  # a fill above this share of the curve's SOL is flagged

# --- permissible entries (the paper pilots' limits) ---------------------------------------
MIN_REAL_SOL: Final = 1_000_000_000
MAX_TOP10_SHARE: Final = "0.35"
SECURITY_MAX_AGE_SECONDS: Final = 900
MAX_OPEN_POSITIONS: Final = 10  # per strategy book, in signal order
REENTRY_GAP_SECONDS: Final = 300  # one position per market and variant

# --- strategy A ---------------------------------------------------------------------------
MIN_PRIOR_POSITIONS: Final = 3  # closed before the signal
CONFIRM_WINDOW_SECONDS: Final = 60
CONFIRM_MIN_BUYERS: Final = 3

# --- strategy B ---------------------------------------------------------------------------
CONSENSUS: Final = {  # variant: (independent buyers, window seconds)
    "B2_60": (2, 60),
    "B3_30": (3, 30),
    "B3_60": (3, 60),
    "B3_180": (3, 180),
    "B3_300": (3, 300),
    "B5_60": (5, 60),
}
QUALITY_WEIGHTS: Final = {"SUCCESS": 2.0, "NO_HISTORY": 1.0, "CONTROL": 0.5}
QUALITY_THRESHOLD: Final = 4.0
GROUP_BUYS: Final = 3  # B_ACT: as many buys from fewer independent wallets

# --- strategy C ---------------------------------------------------------------------------
PATTERNS: Final[dict[str, dict[str, Any]]] = {
    "C1": {
        "name": "Stabiler Liquiditätsaufbau",
        "status": "ACTIVE",
        "rule": "SOL in der Kurve in 120 s um mindestens 10 % gestiegen, in mindestens 3 von 4 "
        "Vierteln nicht gefallen, Kursrückgang im Fenster höchstens 10 %",
        "window": 120,
        "min_gain": 0.10,
        "max_drawdown": 0.10,
    },
    "C2": {
        "name": "Erholung nach dem ersten Rückgang",
        "status": "ACTIVE",
        "rule": "erster Rückgang um 20 bis 60 % vom Hoch, danach mindestens die Hälfte aufgeholt "
        "bei positivem Nettozufluss über 30 s",
        "min_dip": 0.20,
        "max_dip": 0.60,
        "recovered": 0.5,
        "window": 30,
    },
    "C3": {
        "name": "Mehr Käufer bei geringer Konzentration",
        "status": "ACTIVE",
        "rule": "mindestens 5 verschiedene Käufer in 60 s, mehr als in den 60 s davor, größter "
        "Käufer höchstens 35 % des gekauften SOL",
        "window": 60,
        "min_buyers": 5,
        "max_share": 0.35,
    },
    "C4": {
        "name": "Ausbruch nach Konsolidierung",
        "status": "ACTIVE",
        "rule": "Kursspanne höchstens 15 % von 120 s bis 15 s davor (mindestens 3 Trades), jetzt "
        "mindestens 5 % darüber",
        "window": 120,
        "gap": 15,
        "max_range": 0.15,
        "min_break": 0.05,
        "min_trades": 3,
    },
    "C5": {
        "name": "Anhaltender Nettozufluss",
        "status": "ACTIVE",
        "rule": "in 120 s mindestens 5 Käufe, Nettozufluss mindestens 2 SOL, Verkäufe höchstens "
        "30 % der Käufe, Zufluss in beiden Hälften",
        "window": 120,
        "min_buys": 5,
        "min_inflow": 2_000_000_000,
        "max_sell_ratio": 0.30,
    },
    "C6": {
        "name": "Wiederaufnahme nach Ruhephase",
        "status": "ACTIVE",
        "rule": "belegte Pause von mindestens 30 s ohne Trade, danach mindestens 3 Käufe von "
        "mindestens 2 Käufern in 30 s",
        "quiet": 30,
        "window": 30,
        "min_buys": 3,
        "min_buyers": 2,
    },
    "C7": {
        "name": "Wallet-Signal mit bestätigter Struktur",
        "status": "SEPARATE",
        "rule": "Signal von A2 höchstens 60 s nach einem Muster C1 bis C6 (nutzt "
        "Wallet-Information: getrennt berichtet, nie Teil von Strategie C)",
        "window": 60,
    },
    "C8": {
        "name": "Verhalten nach PumpSwap-Migration",
        "status": "REJECTED",
        "rule": "nicht prüfbar: aufgezeichnete PumpSwap-Trades belegen keinen Pool-Zustand "
        "(Reserven davor und danach, Reihenfolge aller Trades), also keinen ausführbaren Kurs",
    },
}
PORTFOLIO_PATTERNS: Final = ("C1", "C2", "C3", "C4", "C5", "C6")

# --- baselines ------------------------------------------------------------------------------
MOMENTUM_WINDOW: Final = 60
MOMENTUM_MIN_GAIN: Final = 0.05
MOMENTUM_MIN_BUYS: Final = 3
RANDOM_BUCKET_SECONDS: Final = 300

# --- exits ----------------------------------------------------------------------------------
STOP_LOSS: Final = 0.20
TAKE_PROFIT: Final = 0.25
TRAILING: Final = 0.20
FADE_SECONDS: Final = 20
MAX_HOLD: Final = 120
EXITS: Final[dict[str, dict[str, str]]] = {
    "T60": {"name": "Zeit: 60 s", "rule": "alles 60 s nach dem Einstieg"},
    "T30": {"name": "Zeit: 30 s", "rule": "alles 30 s nach dem Einstieg"},
    "T120": {"name": "Zeit: 120 s", "rule": "alles 120 s nach dem Einstieg"},
    "T300": {"name": "Zeit: 300 s", "rule": "alles 300 s nach dem Einstieg"},
    "RISK": {
        "name": "Verlust- und Gewinngrenze",
        "rule": "erster aufgezeichneter Kurs bei −20 % oder +25 % zum Einstieg, Verkauf einen "
        "Zeitversatz später; sonst nach 120 s",
    },
    "STAGED": {
        "name": "Gestaffelte Gewinnmitnahme",
        "rule": "Hälfte bei +25 %, Rest bei −20 % oder nach 120 s, jeweils einen "
        "Zeitversatz später",
    },
    "TRAIL": {
        "name": "Nachgezogene Grenze",
        "rule": "20 % unter dem höchsten Kurs seit dem Einstieg, einen Zeitversatz später; sonst "
        "nach 120 s",
    },
    "FADE": {
        "name": "Nachlassende Aktivität",
        "rule": "20 s ohne Kauf, einen Zeitversatz später; sonst nach 120 s",
    },
    "CREATOR": {
        "name": "Sicherheitsereignis",
        "rule": "aufgezeichneter Verkauf des Creators, einen Zeitversatz später; sonst nach 120 s",
    },
    "WALLET": {
        "name": "Exit des Wallets",
        "rule": "bei jedem Verkauf der verfolgten Wallet plus Zeitversatz deren verkaufter "
        "Anteil (nur Strategie A)",
    },
}
OWN_EXITS: Final = tuple(k for k in EXITS if k != "WALLET")
PATH_SECONDS: Final = 300  # MFE and MAE are measured this long after the entry

# --- strategies and variants -----------------------------------------------------------------
STRATEGIES: Final[dict[str, dict[str, str]]] = {
    "A": {"name": "Wallet-Nachahmung", "short": "Nachahmung", "primary": "A2"},
    "B": {"name": "Wallet-Konsens", "short": "Konsens", "primary": "B3_60"},
    "C": {"name": "Marktmuster", "short": "Marktmuster", "primary": "C"},
    "M": {"name": "Momentum", "short": "Momentum", "primary": "M"},
}
VARIANTS: Final[dict[str, dict[str, str]]] = {
    "A1": {
        "strategy": "A",
        "name": "Vollständige Kopie",
        "rule": "jeder beobachtete Erstkauf, Verkauf wie die Wallet",
    },
    "A2": {
        "strategy": "A",
        "name": "Signal mit eigenem Exit",
        "rule": "Erstkauf einer Wallet mit mindestens 3 vor dem Signal geschlossenen Positionen "
        "und positivem Nettoergebnis darüber",
    },
    "A3": {
        "strategy": "A",
        "name": "Signal mit Marktbestätigung",
        "rule": "wie A2, zusätzlich in den letzten 60 s positiver Nettozufluss, mindestens 3 "
        "andere Käufer und kein Creator-Verkauf",
    },
    "A2_CONTROL": {
        "strategy": "A",
        "name": "Kontrollgruppe",
        "rule": "wie A2, aber für Wallets mit mindestens 3 geschlossenen Positionen ohne "
        "positives Ergebnis",
    },
    "B3_60": {
        "strategy": "B",
        "name": "≥ 3 in 60 s",
        "rule": "drei vermutlich unabhängige Käufer in 60 s (vermutete Gruppen, dieselbe "
        "Transaktion oder derselbe Slot zählen als eine Stimme, der Creator als keine)",
    },
    "B2_60": {
        "strategy": "B",
        "name": "≥ 2 in 60 s",
        "rule": "zwei vermutlich unabhängige Käufer in 60 s",
    },
    "B5_60": {
        "strategy": "B",
        "name": "≥ 5 in 60 s",
        "rule": "fünf vermutlich unabhängige Käufer in 60 s",
    },
    "B3_30": {
        "strategy": "B",
        "name": "≥ 3 in 30 s",
        "rule": "drei vermutlich unabhängige Käufer in 30 s",
    },
    "B3_180": {
        "strategy": "B",
        "name": "≥ 3 in 180 s",
        "rule": "drei vermutlich unabhängige Käufer in 180 s",
    },
    "B3_300": {
        "strategy": "B",
        "name": "≥ 3 in 300 s",
        "rule": "drei vermutlich unabhängige Käufer in 300 s",
    },
    "B_QUALITY": {
        "strategy": "B",
        "name": "Qualitätsgewichtet",
        "rule": "Gewichte aus der Vorgeschichte vor dem Signal (positiv 2, keine 1, nicht "
        "positiv 0,5); Summe mindestens 4 in 60 s",
    },
    "B_ACT": {
        "strategy": "B",
        "name": "Gleiche Aktivität ohne Konsens",
        "rule": "Vergleich: mindestens 3 Käufe in 60 s von weniger als 3 unabhängigen Käufern",
    },
    "C": {
        "strategy": "C",
        "name": "Alle aktiven Muster",
        "rule": "das erste erfüllte Muster aus C1 bis C6; nutzt nie, welche Wallet handelt",
    },
    **{
        key: {"strategy": "C", "name": str(item["name"]), "rule": str(item["rule"])}
        for key, item in PATTERNS.items()
        if item["status"] != "REJECTED"
    },
    "M": {
        "strategy": "M",
        "name": "Einfaches Momentum",
        "rule": "Kurs in 60 s mindestens 5 % gestiegen bei mindestens 3 Käufen und positivem "
        "Nettozufluss",
    },
    "RANDOM": {
        "strategy": "R",
        "name": "Zufälliger Einstieg",
        "rule": "ein aufgezeichneter Zeitpunkt je Markt und 300 s, per Hash gezogen",
    },
    "FIRST_SECURE": {
        "strategy": "F",
        "name": "FIRST_SECURE_INSTANT",
        "rule": "erster aufgezeichneter Zeitpunkt, zu dem die Sicherheit des Marktes belegt ist",
    },
}
BASELINES: Final = ("M", "RANDOM", "FIRST_SECURE")
PRIMARY: Final[dict[str, Any]] = {
    "delay": 30,
    "size": 100_000_000,
    "cost": "standard",
    "exit": "T60",
    "security": "proven",
}

# --- comparison and validation ----------------------------------------------------------------
CASE_SECONDS: Final = 120  # signals of one market in one such interval are one case
HORIZONS_HOURS: Final = (24, 7 * 24, 30 * 24)
SETTLE_SECONDS: Final = 3_600
TIMELY_SECONDS: Final = 600  # a forward signal recorded later does not count
VALIDATION_MINIMUMS: Final[dict[int, dict[str, int]]] = {
    24: {"positions": 30, "tokens": 10, "days": 1},
    7 * 24: {"positions": 60, "tokens": 25, "days": 5},
    30 * 24: {"positions": 150, "tokens": 60, "days": 20},
}
BOOTSTRAP_SAMPLES: Final = 2_000
FDR_Q: Final = 0.10
# Signals are triggered only by market-wide recordings: trades fetched for single
# wallets are there because the wallet looked interesting (selection bias). They
# may still prove a price.
SIGNAL_SOURCES: Final = ("stream:", "journal:")
PHASES: Final = (("EARLY_CURVE", 5.0), ("MID_CURVE", 30.0), ("LATE_CURVE", float("inf")))


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "delays": DELAYS,
        "sizes": SIZES,
        "costs": {
            "base_fee": BASE_FEE_LAMPORTS,
            "priority_fee": PRIORITY_FEE_LAMPORTS,
            "slippage_bps": SLIPPAGE_BPS,
            "fee_factor": FEE_FACTOR,
            "failed_attempts": FAILED_ATTEMPTS,
            "impact_flag": IMPACT_FLAG,
            "sale_limit": "REAL_SOL_OF_THE_CURVE",
        },
        "entry": {
            "min_real_sol": MIN_REAL_SOL,
            "max_top10": MAX_TOP10_SHARE,
            "security_max_age": SECURITY_MAX_AGE_SECONDS,
            "max_open": MAX_OPEN_POSITIONS,
            "reentry_gap": REENTRY_GAP_SECONDS,
            "market": "STANDARD bonding curve",
        },
        "A": [MIN_PRIOR_POSITIONS, CONFIRM_WINDOW_SECONDS, CONFIRM_MIN_BUYERS],
        "B": [CONSENSUS, QUALITY_WEIGHTS, QUALITY_THRESHOLD, GROUP_BUYS],
        "C": PATTERNS,
        "baselines": [MOMENTUM_WINDOW, MOMENTUM_MIN_GAIN, MOMENTUM_MIN_BUYS, RANDOM_BUCKET_SECONDS],
        "exits": EXITS,
        "exit_terms": [STOP_LOSS, TAKE_PROFIT, TRAILING, FADE_SECONDS, MAX_HOLD],
        "variants": VARIANTS,
        "primary": PRIMARY,
        "case_seconds": CASE_SECONDS,
        "validation": {
            "horizons_hours": HORIZONS_HOURS,
            "minimums": {str(k): v for k, v in VALIDATION_MINIMUMS.items()},
            "timely_seconds": TIMELY_SECONDS,
            "bootstrap": BOOTSTRAP_SAMPLES,
            "fdr_q": FDR_Q,
        },
        "sources": SIGNAL_SOURCES,
        "market_phases": [[name, str(upper)] for name, upper in PHASES],
        "path_seconds": PATH_SECONDS,
        "min_feasible_seconds": MIN_FEASIBLE_SECONDS,
        "settle_seconds": SETTLE_SECONDS,
        "portfolio_patterns": PORTFOLIO_PATTERNS,
    }


def digest() -> str:
    text = json.dumps(document(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


PROTOCOL: Final = f"{FAMILY}:{digest()[:12]}"


def phase_of(real_lamports: int | None) -> str:
    if real_lamports is None:
        return "UNKNOWN"
    for name, upper in PHASES:
        if real_lamports / 1e9 < upper:
            return name
    return "LATE_CURVE"
