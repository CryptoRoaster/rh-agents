"""The versioned rule set of the market classes and the score.

Every threshold is a hypothesis fixed before any later result was looked at. It
is part of `document()`; a changed constant gives a new digest, and every stored
score and decision names the version it was made with. Nothing here was fitted to
later price gains.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Any, Final

FAMILY: Final = "mi-rules-1"
CHAIN: Final = "solana"

# --- time grid --------------------------------------------------------------------------
STEP: Final = timedelta(minutes=5)
STEPS_PER_HOUR: Final = 12
HOURS_PER_DAY: Final = 24
DAYS_PER_WEEK: Final = 7
HISTORY: Final = timedelta(days=30)  # how far back an evaluation reads

# --- bands: (key, lower bound inclusive, upper bound exclusive) -----------------------------
MINUTE: Final = 60
HOUR: Final = 3_600
DAY: Final = 86_400
AGE_BANDS: Final[tuple[tuple[str, int, int | None], ...]] = (
    ("lt15m", 0, 15 * MINUTE),
    ("15to60m", 15 * MINUTE, HOUR),
    ("1to6h", HOUR, 6 * HOUR),
    ("6to24h", 6 * HOUR, DAY),
    ("1to7d", DAY, 7 * DAY),
    ("7to30d", 7 * DAY, 30 * DAY),
    ("30to90d", 30 * DAY, 90 * DAY),
    ("gt90d", 90 * DAY, None),
)
LIQUIDITY_BANDS: Final[tuple[tuple[str, int, int | None], ...]] = (
    ("lt10k", 0, 10_000),
    ("10to25k", 10_000, 25_000),
    ("25to50k", 25_000, 50_000),
    ("50to100k", 50_000, 100_000),
    ("100to250k", 100_000, 250_000),
    ("250kto1m", 250_000, 1_000_000),
    ("gt1m", 1_000_000, None),
)

# --- classes ----------------------------------------------------------------------------
OLDER_MIN_AGE: Final = DAY
OLDER_MIN_LIQUIDITY: Final = 100_000
STEADY_MIN_STEPS: Final = 10  # of the last 12 completed intervals
PERSISTENT_MIN_HOURS: Final = 20  # of the last 24
ESTABLISHED_MIN_AGE: Final = 7 * DAY
ESTABLISHED_MIN_LIQUIDITY: Final = 250_000
ESTABLISHED_MIN_DAYS: Final = 6  # of the last 7
SPIKE_MIN_VOLUME: Final = 50_000
SPIKE_MAX_STEPS: Final = 4
# The stricter variant that is examined beside STEADY: ten intervals with one
# tiny trade each are "steady" by count alone.
STRICT_MIN_VOLUME: Final = 10_000
STRICT_MIN_TRADERS: Final = 10

CLASSES: Final[dict[str, str]] = {
    "OLDER_LIQUID": "Älter und liquide",
    "STEADY": "Stetiger Handel",
    "STEADY_STRICT": "Stetiger Handel, strenge Variante",
    "PERSISTENT": "Dauerhaft aktiv",
    "ESTABLISHED": "Etabliert",
    "VOLUME_SPIKE": "Volumenspitze",
    "REDISCOVERED": "Wiederentdeckt",
}
CLASS_RULES: Final[dict[str, str]] = {
    "OLDER_LIQUID": "mindestens 24 Stunden alt und mindestens 100.000 USD Liquidität",
    "STEADY": "in mindestens 10 der letzten 12 abgeschlossenen 5-Minuten-Intervalle gehandelt",
    "STEADY_STRICT": "wie Stetiger Handel, dazu mindestens 10.000 USD Stundenvolumen und "
    "mindestens 10 verschiedene Teilnehmer in der Stunde",
    "PERSISTENT": "mindestens 24 Stunden alt, mindestens 100.000 USD, Handel in mindestens 20 der "
    "letzten 24 Stunden und in mindestens 10 der letzten 12 Intervalle",
    "ESTABLISHED": "mindestens 7 Tage alt, mindestens 250.000 USD, Handel an mindestens 6 der "
    "letzten 7 Tage und in der letzten Stunde",
    "VOLUME_SPIKE": "mindestens 50.000 USD Stundenvolumen in höchstens 4 aktiven Intervallen",
    "REDISCOVERED": "nach mindestens 6 Stunden ohne belegten Handel wieder gehandelt",
}
REDISCOVERY_GAP: Final = 6 * HOUR

# --- how old a value may be to still count as current ---------------------------------------
PRICE_MAX_AGE: Final = 900  # the quote asset's USD reference
LIQUIDITY_MAX_AGE: Final = HOUR
SECURITY_MAX_AGE: Final = 900  # identical to research.rules.SECURITY_MAX_AGE_SECONDS
EVALUATION_MAX_AGE: Final = 900  # an older evaluation is shown as stale and never in the top 3

# --- score --------------------------------------------------------------------------------
WEIGHTS: Final[dict[str, int]] = {
    "liquidity": 20,
    "steadiness": 20,
    "volume": 15,
    "participants": 15,
    "wallets": 15,
    "stability": 10,
    "coverage": 5,
}
COMPONENTS: Final[dict[str, str]] = {
    "liquidity": "Liquidität",
    "steadiness": "Stetiger Handel",
    "volume": "Volumenentwicklung",
    "participants": "Unterschiedliche Marktteilnehmer",
    "wallets": "Aktivität beobachteter Wallets",
    "stability": "Kursstabilität",
    "coverage": "Datenabdeckung",
}
LIQUIDITY_FLOOR: Final = 10_000  # 0 points
LIQUIDITY_FULL: Final = 1_000_000  # full points; logarithmic in between
VOLUME_REFERENCE_HOURS: Final = 6  # the hours before the last one it is compared with
VOLUME_MIN_REFERENCE_HOURS: Final = 3  # of them, fully observed
VOLUME_BEST: Final = (0.8, 2.0)  # ratio to the reference that earns full points
VOLUME_ZERO_BELOW: Final = 0.2
VOLUME_HYPE_ABOVE: Final = 5.0  # from here on only a third: a jump is not a development
CONCENTRATION_FREE: Final = 0.5  # share of the volume in the 3 strongest intervals
PARTICIPANTS_FULL: Final = 200
WALLET_POINTS: Final = 3  # per independent observed wallet active in 24 h
STABILITY_ZERO: Final = 0.5  # a high/low range of 50 % in the hour gives no points
STABILITY_MIN_STEPS: Final = 6  # priced intervals needed
TOP_COUNT: Final = 3
# Watch states whose wallets count as "observed" (existing analytics, unchanged).
OBSERVED_STATES: Final = (
    "PRELIMINARY",
    "WATCHLIST",
    "DEEP_ANALYSIS",
    "QUALIFIED",
    "VALIDATION_PENDING",
    "VALIDATED",
)

# --- comparison sample ------------------------------------------------------------------
SAMPLE_SEED: Final = "mi-comparison-1"
SAMPLE_SHARE: Final = 100  # one token in 100, by hash, independent of any figure


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "age_bands": [list(b) for b in AGE_BANDS],
        "liquidity_bands": [list(b) for b in LIQUIDITY_BANDS],
        "classes": {
            "older": [OLDER_MIN_AGE, OLDER_MIN_LIQUIDITY],
            "steady": STEADY_MIN_STEPS,
            "strict": [STRICT_MIN_VOLUME, STRICT_MIN_TRADERS],
            "persistent": PERSISTENT_MIN_HOURS,
            "established": [ESTABLISHED_MIN_AGE, ESTABLISHED_MIN_LIQUIDITY, ESTABLISHED_MIN_DAYS],
            "spike": [SPIKE_MIN_VOLUME, SPIKE_MAX_STEPS],
            "rediscovery": REDISCOVERY_GAP,
        },
        "max_age": {
            "price": PRICE_MAX_AGE,
            "liquidity": LIQUIDITY_MAX_AGE,
            "security": SECURITY_MAX_AGE,
            "evaluation": EVALUATION_MAX_AGE,
        },
        "score": {
            "weights": WEIGHTS,
            "liquidity": [LIQUIDITY_FLOOR, LIQUIDITY_FULL],
            "volume": [
                VOLUME_REFERENCE_HOURS,
                VOLUME_MIN_REFERENCE_HOURS,
                list(VOLUME_BEST),
                VOLUME_ZERO_BELOW,
                VOLUME_HYPE_ABOVE,
                CONCENTRATION_FREE,
            ],
            "participants": PARTICIPANTS_FULL,
            "wallets": [WALLET_POINTS, list(OBSERVED_STATES)],
            "stability": [STABILITY_ZERO, STABILITY_MIN_STEPS],
        },
        "sample": [SAMPLE_SEED, SAMPLE_SHARE],
    }


DIGEST: Final = hashlib.sha256(json.dumps(document(), sort_keys=True).encode()).hexdigest()[:12]
VERSION: Final = f"{FAMILY}:{DIGEST}"


def band(value: float | None, bands: tuple[tuple[str, int, int | None], ...]) -> str | None:
    if value is None:
        return None
    for key, low, high in bands:
        if value >= low and (high is None or value < high):
            return key
    return None


def in_sample(mint: str) -> bool:
    """The representative comparison draw: decided by the address alone."""
    value = int(hashlib.sha256(f"{SAMPLE_SEED}:{mint}".encode()).hexdigest()[:12], 16)
    return value % SAMPLE_SHARE == 0
