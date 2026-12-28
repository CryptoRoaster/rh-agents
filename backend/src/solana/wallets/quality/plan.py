"""What each area costs and yields: measured, planned, and three scenarios. Pure.

MEASURED figures come from the ledger and the recorded data of whole past days;
PLANNED ones are the documented caps of parts that are not switched on. Nothing
here changes a budget or a reservation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from src.solana.wallets.observe import policy

LIMITS: Final = {"day": 20_000, "month": 600_000, "enrichment": 8_000, "discovery": 2_000}
MONTH_DAYS: Final = 31
AREAS: Final[dict[str, str]] = {
    "DISCOVERY": "Discovery",
    "ENRICHMENT": "Wallet-Anreicherung",
    "SECURITY": "Sicherheitsprüfung",
    "OBSERVATION": "Vertiefte Beobachtung und PumpSwap",
    "LOCAL": "Analyse, Forschung, Exits, Überwachung",
}
# Bytes of one account notification (measured 2026-12-28 on recorded streams).
STATE_MESSAGE_BYTES: Final = 606
STATE_ROW_BYTES: Final = 420  # row and index entries
BYTES_PER_CREDIT: Final = 50_000


def per_day(
    rows: Sequence[Mapping[str, Any]], consumer: str | None, days: Sequence[str]
) -> dict[str, Any]:
    chosen = [r for r in rows if consumer in (None, r["consumer"]) and r["day"] in days]
    count = max(len(days), 1)
    return {
        "requests": round(sum(int(r["requests"]) for r in chosen) / count),
        "reserved": round(sum(int(r["reserved"]) for r in chosen) / count),
        "expected": round(sum(int(r["expected"]) for r in chosen) / count),
    }


def areas(
    ledger: Sequence[Mapping[str, Any]],
    days: Sequence[str],
    *,
    observed: Mapping[str, Any],
    local_seconds: float,
    enabled: Mapping[str, bool],
    discovery_bytes: int | None,
) -> list[dict[str, Any]]:
    """One row per area: per day, reserved and expected credits, and its insight."""
    states = policy.OBSERVE_DAY_CREDITS * BYTES_PER_CREDIT // STATE_MESSAGE_BYTES
    discovery = per_day(ledger, "DISCOVERY", days)
    enrichment = per_day(ledger, "WALLET_INTEL", days)
    security = observed if enabled.get("security") else {}
    deep = observed if enabled.get("observation") else {}
    return [
        {
            "key": "DISCOVERY",
            "basis": "MEASURED",
            **discovery,
            "cap": LIMITS["discovery"],
            "connections": "1 WebSocket, dazu der kostenlose Launch-Kanal",
            "bytes": discovery_bytes,
            "rows_per_day": None,
            "insight": "neue Wallets und jeder Trade beobachteter Märkte",
        },
        {
            "key": "ENRICHMENT",
            "basis": "MEASURED",
            **enrichment,
            "cap": LIMITS["enrichment"],
            "connections": "keine",
            "bytes": None,
            "rows_per_day": None,
            "insight": "frühere Trades bekannter Wallets",
        },
        {
            "key": "SECURITY",
            "basis": "MEASURED" if security else "PLANNED",
            "requests": security.get("security_reserved", policy.SECURITY_DAY_CREDITS),
            "reserved": security.get("security_reserved", policy.SECURITY_DAY_CREDITS),
            "expected": security.get("security_reserved", policy.SECURITY_DAY_CREDITS),
            "cap": policy.SECURITY_DAY_CREDITS,
            "connections": "keine",
            "bytes": None,
            # One holder read a market and one shared account read a round.
            "rows_per_day": security.get(
                "security_readings",
                policy.SECURITY_DAY_CREDITS * policy.SECURITY_BATCH // (policy.SECURITY_BATCH + 1),
            ),
            "insight": "belegte Sicherheit vor dem Einstieg",
        },
        {
            "key": "OBSERVATION",
            "basis": "MEASURED" if deep else "PLANNED",
            "requests": deep.get("screens", 24 * 3_600 // policy.SCREEN_SECONDS),
            "reserved": deep.get("observe_reserved", policy.OBSERVE_DAY_CREDITS),
            "expected": deep.get("observe_reserved", policy.OBSERVE_DAY_CREDITS),
            "cap": policy.OBSERVE_DAY_CREDITS,
            "connections": "1 weiterer WebSocket",
            "bytes": deep.get("observe_bytes", policy.OBSERVE_DAY_CREDITS * BYTES_PER_CREDIT),
            "rows_per_day": deep.get("states", states),
            "insight": "Kurs, Liquidität und Stille bis 60 min nach dem letzten Trade",
        },
        {
            "key": "LOCAL",
            "basis": "MEASURED",
            "requests": 0,
            "reserved": 0,
            "expected": 0,
            "cap": 0,
            "connections": "keine",
            "bytes": None,
            "rows_per_day": None,
            "cpu_seconds": round(local_seconds, 1),
            "insight": "alle Auswertungen, ohne Provider",
        },
    ]


def scenarios(
    rows: Sequence[Mapping[str, Any]], projections: Sequence[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    """A unchanged, B better evidence inside the same budget, C calibrated reservation."""
    found = {r["key"]: r for r in rows}
    base = found["DISCOVERY"]["reserved"] + found["ENRICHMENT"]["reserved"]
    base_cap = LIMITS["discovery"] + LIMITS["enrichment"]
    extra = policy.SECURITY_DAY_CREDITS + policy.OBSERVE_DAY_CREDITS

    def items(model: str) -> float | None:
        return next(
            (
                float(p["items_per_day"])
                for p in projections or []
                if model in str(p["model"]) and p["day_credits_reserved"] == LIMITS["enrichment"]
            ),
            None,
        )

    def scenario(key: str, name: str, cap: int, usual: int, **values: Any) -> dict[str, Any]:
        return {
            "key": key,
            "name": name,
            "day_cap": cap,
            "usual_day": usual,
            "month_at_cap": cap * MONTH_DAYS,
            "within_day": cap <= LIMITS["day"],
            "within_month": cap * MONTH_DAYS <= LIMITS["month"],
            **values,
        }

    conservative, calibrated = items("conservative"), items("calibrated")
    return [
        scenario(
            "A",
            "Unverändert",
            base_cap,
            base,
            enrichment_items=conservative,
            observed_after_signal=False,
            security_live=False,
            needs=[],
        ),
        scenario(
            "B",
            "Bessere Belege, gleiches Gesamtbudget",
            base_cap + extra,
            base + extra,
            enrichment_items=conservative,
            observed_after_signal=True,
            security_live=True,
            needs=["F", "G"],
        ),
        scenario(
            "C",
            "Wie B, mit kalibrierter Reservierung",
            base_cap + extra,
            base + extra,
            enrichment_items=calibrated,
            observed_after_signal=True,
            security_live=True,
            needs=["E", "F", "G"],
        ),
    ]


def per_result(reserved: int | None, counts: Mapping[str, int]) -> dict[str, float | None]:
    """Reserved credits per result; None where there was no result, or no whole day."""
    return {
        key: round(reserved / n, 1) if n and reserved is not None else None
        for key, n in counts.items()
    }
