"""The observation score, 0 to 100: seven components, each traceable. Pure.

A component without its inputs gives 0 points and says MISSING; the total is
never scaled up for it, and `possible` shows how many points had inputs at all.
The score says how worthwhile a market is to observe. It is no price forecast,
and it can never stand in for a missing or failed security check.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from src.solana.markets import rules
from src.solana.markets.activity import Tally

OK: Final = "OK"
MISSING: Final = "MISSING"
PARTIAL: Final = "PARTIAL"  # computed from proven values, more is possible

FORMULAS: Final[dict[str, dict[str, str]]] = {
    "liquidity": {
        "formula": "20 × log(Liquidität / 10.000) / log(1.000.000 / 10.000), begrenzt auf 0 bis 20",
        "inputs": "Quote-Reserve des größten belegten Marktes und USD-Referenz, beide höchstens "
        "60 bzw. 15 Minuten alt",
        "rationale": "Handelbarkeit wächst mit der Größenordnung, nicht linear; unter 10.000 USD "
        "bewegt schon eine kleine Order den Kurs",
        "uncertainty": "Liquidität ohne belegte USD-Referenz gibt keine Punkte",
    },
    "steadiness": {
        "formula": "10 × aktive Intervalle / 12 + 10 × aktive Stunden / 24",
        "inputs": "belegte Trades, belegte Kontoänderungen oder Balken eines Verzeichnisses",
        "rationale": "kurzfristige und ganztägige Stetigkeit zu gleichen Teilen",
        "uncertainty": "nicht beobachtete Intervalle zählen nicht als aktiv und nicht als Ruhe",
    },
    "volume": {
        "formula": "15 × Verhältnis zur Vorperiode × (1 − Übermaß der drei stärksten Intervalle)",
        "inputs": "Volumen der letzten Stunde gegen den Stundenschnitt der 6 Stunden davor",
        "rationale": "volle Punkte beim 0,8- bis 2-Fachen; ein Sprung über das 5-Fache ist ein "
        "Ausschlag und keine Entwicklung",
        "uncertainty": "braucht mindestens 3 vollständig beobachtete Vergleichsstunden",
    },
    "participants": {
        "formula": "15 × log(1 + unabhängige Teilnehmer) / log(1 + 200)",
        "inputs": "verschiedene Wallets der letzten Stunde; auffällige Gruppen zählen als eine",
        "rationale": "der Nutzen weiterer Teilnehmer nimmt ab; ab 200 gibt es volle Punkte",
        "uncertainty": "mehrere Wallets können einer Person gehören, ohne dass es ein Muster zeigt",
    },
    "wallets": {
        "formula": "3 je unabhängigem beobachteten Wallet mit Trade in 24 Stunden, höchstens 15",
        "inputs": "Beobachtungsliste der Wallet Intelligence",
        "rationale": "zeigt, ob bekannte Wallets hier vergleichbar sind; abhängige Gruppen "
        "zählen einmal",
        "uncertainty": "bekannt sind vor allem Wallets aus bisher beobachteten Märkten",
    },
    "stability": {
        "formula": "10 × (1 − Kursspanne der Stunde / 50 %)",
        "inputs": "höchster und niedrigster belegter Kurs, mindestens 6 Intervalle mit Kurs",
        "rationale": "eine kleine Spanne bei laufendem Handel macht Messungen vergleichbar",
        "uncertainty": "Mayhem-Kurven setzen virtuelle Reserven zurück: kein belastbarer Kurs",
    },
    "coverage": {
        "formula": "5 × vollständig beobachtete Intervalle der letzten 24 Stunden / 288",
        "inputs": "belegte Beobachtungsabschnitte",
        "rationale": "misst nur die Datenlage",
        "uncertainty": "hängt vom eigenen Budget ab, nicht vom Markt",
    },
}


@dataclass(frozen=True)
class Inputs:
    liquidity_usd: float | None
    liquidity_reason: str
    liquidity_age: float | None
    steps: Tally
    hours: Tally
    volume_1h: float
    volume_1h_complete: bool
    reference_hours: Sequence[float]  # volumes of the fully observed hours before
    top3_share: float | None
    participants: int  # distinct wallets, 1 h
    independent: int  # after merging conspicuous groups
    participants_known: bool
    observed_independent: int  # observed wallets active in 24 h, groups merged
    observed_known: bool
    range_1h: float | None  # high / low - 1
    priced_steps: int
    price_usable: bool
    covered_steps: int  # of the last 288


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _part(key: str, share: float | None, status: str, **facts: Any) -> dict[str, Any]:
    weight = rules.WEIGHTS[key]
    return {
        "key": key,
        "name": rules.COMPONENTS[key],
        "points": round(weight * _clamp(share or 0.0), 1),
        "max": weight,
        "status": status,
        "inputs": facts,
    }


def volume_share(ratio: float) -> float:
    low, high = rules.VOLUME_BEST
    if ratio <= rules.VOLUME_ZERO_BELOW:
        return 0.0
    if ratio < low:
        return (ratio - rules.VOLUME_ZERO_BELOW) / (low - rules.VOLUME_ZERO_BELOW)
    if ratio <= high:
        return 1.0
    if ratio >= rules.VOLUME_HYPE_ABOVE:
        return 1 / 3
    return 1 - (ratio - high) / (rules.VOLUME_HYPE_ABOVE - high) * 2 / 3


def volume_ratio(inputs: Inputs) -> float | None:
    if (
        not inputs.volume_1h_complete
        or len(inputs.reference_hours) < rules.VOLUME_MIN_REFERENCE_HOURS
    ):
        return None
    mean = sum(inputs.reference_hours) / len(inputs.reference_hours)
    if mean <= 0:
        return None
    return round(inputs.volume_1h / mean, 4)


def components(inputs: Inputs) -> list[dict[str, Any]]:
    found = []
    share: float | None
    if inputs.liquidity_usd is None:
        found.append(_part("liquidity", None, MISSING, reason=inputs.liquidity_reason))
    else:
        share = math.log(max(inputs.liquidity_usd, 1) / rules.LIQUIDITY_FLOOR) / math.log(
            rules.LIQUIDITY_FULL / rules.LIQUIDITY_FLOOR
        )
        found.append(
            _part(
                "liquidity",
                share,
                OK,
                usd=round(inputs.liquidity_usd, 2),
                age_seconds=inputs.liquidity_age,
            )
        )
    steps, hours = inputs.steps, inputs.hours
    if steps.active + steps.silent + hours.active + hours.silent == 0:
        found.append(_part("steadiness", None, MISSING, reason="NOT_OBSERVED"))
    else:
        share = steps.active / rules.STEPS_PER_HOUR / 2 + hours.active / rules.HOURS_PER_DAY / 2
        status = PARTIAL if steps.unknown or hours.unknown else OK
        found.append(
            _part("steadiness", share, status, steps=steps.as_dict(), hours=hours.as_dict())
        )
    ratio = volume_ratio(inputs)
    if ratio is None:
        reason = (
            "HOUR_NOT_FULLY_OBSERVED" if not inputs.volume_1h_complete else "REFERENCE_NOT_OBSERVED"
        )
        found.append(
            _part(
                "volume",
                None,
                MISSING,
                reason=reason,
                reference_hours=len(inputs.reference_hours),
            )
        )
    else:
        top = inputs.top3_share or 0.0
        excess = _clamp((top - rules.CONCENTRATION_FREE) / (1 - rules.CONCENTRATION_FREE))
        found.append(
            _part(
                "volume",
                volume_share(ratio) * (1 - excess),
                OK,
                ratio=ratio,
                top3_share=inputs.top3_share,
                reference_hours=len(inputs.reference_hours),
            )
        )
    if not inputs.participants_known:
        found.append(_part("participants", None, MISSING, reason="NO_TRADERS_RECORDED"))
    else:
        share = math.log1p(inputs.independent) / math.log1p(rules.PARTICIPANTS_FULL)
        found.append(
            _part(
                "participants",
                share,
                OK if inputs.volume_1h_complete else PARTIAL,
                wallets=inputs.participants,
                independent=inputs.independent,
            )
        )
    if not inputs.observed_known:
        found.append(_part("wallets", None, MISSING, reason="NO_TRADERS_RECORDED"))
    else:
        share = inputs.observed_independent * rules.WALLET_POINTS / rules.WEIGHTS["wallets"]
        found.append(_part("wallets", share, OK, independent=inputs.observed_independent))
    if not inputs.price_usable or inputs.range_1h is None:
        found.append(
            _part(
                "stability",
                None,
                MISSING,
                reason="VIRTUAL_RESERVES_RESET" if not inputs.price_usable else "TOO_FEW_PRICES",
                priced_steps=inputs.priced_steps,
            )
        )
    elif inputs.priced_steps < rules.STABILITY_MIN_STEPS:
        found.append(
            _part(
                "stability",
                None,
                MISSING,
                reason="TOO_FEW_PRICES",
                priced_steps=inputs.priced_steps,
            )
        )
    else:
        found.append(
            _part(
                "stability",
                1 - inputs.range_1h / rules.STABILITY_ZERO,
                OK,
                range=round(inputs.range_1h, 4),
                priced_steps=inputs.priced_steps,
            )
        )
    total = rules.STEPS_PER_HOUR * rules.HOURS_PER_DAY
    found.append(
        _part("coverage", inputs.covered_steps / total, OK, steps=inputs.covered_steps, of=total)
    )
    return found


def total(parts: Sequence[Mapping[str, Any]]) -> float:
    return round(sum(float(p["points"]) for p in parts), 1)


def possible(parts: Sequence[Mapping[str, Any]]) -> int:
    """The points for which inputs existed: shown beside the score, never used to scale it."""
    return sum(int(p["max"]) for p in parts if p["status"] != MISSING)


QUALITY: Final[dict[str, str]] = {
    "GOOD": "Gut belegt",
    "PARTIAL": "Teilweise belegt",
    "THIN": "Dünn belegt",
    "NONE": "Nicht beobachtet",
}


def data_quality(parts: Sequence[Mapping[str, Any]], steps: Tally, covered: int) -> str:
    if steps.active + steps.silent == 0 and covered == 0:
        return "NONE"
    points = possible(parts)
    if points >= 85 and steps.unknown <= 2:
        return "GOOD"
    return "PARTIAL" if points >= 55 else "THIN"


def correlation(rows: Sequence[Mapping[str, float]]) -> dict[str, dict[str, float | None]]:
    """Spearman rank correlation of the components over markets: is anything counted twice?"""
    keys = list(rules.WEIGHTS)
    ranked = {key: _ranks([row[key] for row in rows]) for key in keys}
    return {a: {b: _pearson(ranked[a], ranked[b]) for b in keys} for a in keys}


def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    index = 0
    while index < len(order):
        end = index
        while end + 1 < len(order) and values[order[end + 1]] == values[order[index]]:
            end += 1
        for i in range(index, end + 1):
            ranks[order[i]] = (index + end) / 2
        index = end + 1
    return ranks


def _pearson(a: Sequence[float], b: Sequence[float]) -> float | None:
    n = len(a)
    if n < 3:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va, vb = sum((x - ma) ** 2 for x in a), sum((y - mb) ** 2 for y in b)
    if va == 0 or vb == 0:
        return None
    return round(
        sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True)) / math.sqrt(va * vb), 3
    )
