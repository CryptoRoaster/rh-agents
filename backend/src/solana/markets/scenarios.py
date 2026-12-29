"""What each way of operating would cost and bring: a plan, never a reservation.

Every figure is arithmetic on recorded quantities (credits per connection, bytes per
market hour, new traders per connected hour) and on the documented limits of the public
directory. A quantity without a record stays None and is named, never estimated.
"""

from collections.abc import Mapping
from typing import Any, Final

from src.solana.markets import directory, operate, simulate

DAYS: Final = 30
PAGE_REQUESTS: Final = 20  # one ranking pass over the directory's documented pages
SMALL: Final = 1_000  # credits a day, scenario C
LARGE: Final = 5_000  # credits a day, scenario D


def _directory() -> dict[str, Any]:
    passes = round(86_400 / directory.PAGES_EVERY.total_seconds())
    pages = PAGE_REQUESTS * passes
    bars = operate.MAX_DAY_REQUESTS - pages
    return {
        "requests_per_day": operate.MAX_DAY_REQUESTS,
        "ranking_requests": pages,
        "history_requests": bars,
        "markets_hourly": bars // passes,
        "markets_daily": bars,
    }


def _accounts(credits: int, pool_bytes_per_hour: float | None) -> dict[str, float | int] | None:
    """Market hours a day's credits buy when established pools are read by account."""
    if not pool_bytes_per_hour:
        return None
    connections = credits // simulate.STATE_CREDITS
    hours = connections * simulate.STATE_BYTES / pool_bytes_per_hour
    return {
        "credits": connections * simulate.STATE_CREDITS,
        "market_hours": round(hours, 1),
        "markets_around_the_clock": int(hours // 24),
    }


def scenarios(
    actual: Mapping[str, Any], inputs: Mapping[str, Any], variants: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    span = None
    if actual.get("status") == "MEASURED":
        connected = sum(actual["seconds"].values()) / 3_600
        span = connected + actual["without_connection_hours"]
    today = None if not span else round(actual["market_hours"] / span * 24, 1)
    silent = None if not span else round(actual["credits_reserved_idle"] / span * 24)
    pool = inputs.get("pool_bytes_per_hour")
    extra = None
    if variants and variants["A"]["new_traders"] and variants["B"]["new_traders"]:
        extra = round(variants["B"]["new_traders"]["mean"] - variants["A"]["new_traders"]["mean"])
    found = _directory()

    def paid(key: str, name: str, credits: int, effect: str) -> dict[str, Any]:
        bought = _accounts(credits, pool)
        return {
            "key": key,
            "name": name,
            "markets": None if bought is None else bought["markets_around_the_clock"],
            "market_hours_per_day": None if bought is None else bought["market_hours"],
            "new_wallets_per_day": None,
            "requests_per_day": found["requests_per_day"],
            "credits_reserved_per_day": credits,
            "credits_estimated_per_day": None if bought is None else bought["credits"],
            "credits_proven": None,
            "credits_per_month": credits * DAYS,
            "queue": effect,
            "limits": "Konten zeigen Kurs und Liquidität, aber keine Händler. Gestützt auf "
            f"{inputs.get('pool_markets') or 0} so beobachtete Pools.",
            "needs": ["E", "F", "G"],
        }

    return [
        {
            "key": "A",
            "name": "Nur eigene Daten",
            "markets": None,
            "market_hours_per_day": today,
            "new_wallets_per_day": 0,
            "requests_per_day": 0,
            "credits_reserved_per_day": 0,
            "credits_estimated_per_day": 0,
            "credits_proven": 0,
            "credits_per_month": 0,
            "queue": "keine: nur Vermerke, nie eine Einreihung",
            "limits": "Ältere liquide Märkte kommen kaum vor, weil die laufende Beobachtung "
            "frischen Launches folgt. Ohne USD-Referenz bleibt die Liquidität in USD offen.",
            "needs": ["G"],
        },
        {
            "key": "B",
            "name": "Öffentliche Verzeichnisse und ungenutzte Plätze",
            "markets": found["markets_hourly"],
            "markets_daily": found["markets_daily"],
            "market_hours_per_day": found["markets_hourly"] * 24,
            "new_wallets_per_day": extra,
            "requests_per_day": found["requests_per_day"],
            "credits_reserved_per_day": 0,
            "credits_estimated_per_day": 0,
            "credits_proven": 0,
            "credits_per_month": 0,
            "recoverable_credits_per_day": silent,
            "queue": "keine durch das Verzeichnis; mehr neue Wallets nur durch das "
            "Nachbesetzen freier Plätze",
            "limits": "Das Verzeichnis zeigt Kerzen, keine Händler. Neue Wallets kommen allein "
            "aus dem Nachbesetzen im unveränderten Budget (simuliert). Nutzungsbedingungen "
            "vor der Aktivierung klären.",
            "needs": ["E", "F", "G"],
        },
        paid("C", "Kleines eigenes Budget", SMALL, "keine: eigenes Budget neben dem heutigen"),
        paid(
            "D",
            "Ausgebaute Beobachtung",
            LARGE,
            "keine, solange die Monatsgrenze beide Töpfe trägt",
        ),
    ]


__all__ = ["scenarios"]
