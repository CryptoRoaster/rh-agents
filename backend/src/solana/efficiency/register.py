"""Which scenario meant what, in which version, with every parameter. Pure.

The numbers S0 to S15 were given twice, with different meanings. A result is only known by
its version and its number together; the digest of its parameters tells whether two of them
were the same rules. No earlier result is renamed: this table says what it was.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Any, Final

from src.solana.efficiency.scenarios import APPROVED_REQUESTS, Setup
from src.solana.efficiency.sensitivity import LAGS
from src.solana.signals import rules
from src.solana.wallets import dayplan, watchpolicy
from src.solana.wallets.watchpolicy import WatchPolicy

VERSION: Final = "v3"
VERSIONS: Final[dict[str, str]] = {
    "v1": "erster Auftrag RH-INTELLIGENCE-EFFICIENCY-AND-REALTIME-01 mit S0 bis S15; "
    "umgesetzt ab f014c6a, zuletzt 02d2262",
    "v2": "Fortsetzung mit S0 bis S13; umgesetzt ab 69c94da, zuletzt cd66f84",
    "v3": "diese Fassung: Nummern und Regeln wie v2, Prüfungen nur mit dem Wissen des "
    "Szenarios, eigene Läufe innerhalb der freigegebenen Anfragen",
}
# number: (what the first order asked for, what v1 ran, what v2 and v3 run)
_ROWS: Final[dict[str, tuple[str | None, str | None, str | None]]] = {
    "S0": ("Bestand", "Bestand", "Bestand"),
    "S1": ("adaptives Nachbesetzen", "REFILL", "REFILL"),
    "S2": ("Reservierungsmodell", "Verbindung 1,0 MB", "die in der früheren Hälfte gewählte "
           "Größe, bei unveränderter Wahl 1,5 MB"),
    "S3": ("Budgettaktung", "SPREAD", "der gewählte Plan, sonst SPREAD"),
    "S4": ("Marktauswahl und Verlängerung", "gewählte Auswahl", "gewählte Auswahl"),
    "S5": ("weniger Märkte, länger", "2 Märkte", "2 Märkte"),
    "S6": ("Sicherheitspriorisierung", "Reihenfolge", "Reihenfolge"),
    "S7": ("schnelle Erkennung", "Ereignisse", "Ereignisse"),
    "S8": ("etablierte Märkte", "eigene Simulation der Pools", "eigene Simulation der Pools"),
    "S9": ("beste Kombination", "Auswahl, SPREAD, schnell", "Auswahl, Größe, Plan, schnell"),
    "S10": ("robuste Kombination mit Reserve", "andere Auswahl, RESERVE, schnell",
            "wie S9 mit RESERVE"),
    "S11": ("zeitlich korrekte Verfügbarkeit", None, "laufende Beobachtungsnachweise"),
    "S12": ("realistische Einstiege", None, "schnell mit laufenden Nachweisen"),
    "S13": ("verspätete Evidenz", None, "Gesamtkonfiguration"),
    "S14": ("technische Störungen", "Gesamtsystem, dreifache Abbrüche", None),
    "S15": ("Gesamtsystem", "Gesamtsystem", None),
}  # fmt: skip
# Where a subject of the first order is answered today, if not under its number.
_NOW: Final[dict[str, str]] = {
    "S11": "v3/S12 und das Zeitmodell in `timing`",
    "S12": "v3/S12 und die Verzögerungen in `timing.delays`",
    "S13": f"`sensitivity`: verspätete Belege, {LAGS[0]} bis {LAGS[-1]} s",
    "S14": "`simulation.stress`: S13~breaks_x3",
    "S15": "v3/S13",
}


def parameters(setup: Setup) -> dict[str, Any]:
    """Every parameter, also those left as they are."""
    own = asdict(replace(setup, pacing=setup.pacing or dayplan.PLANS["HOURLY"]))
    # Conditions the rules meet, no parameters of them: what a stress case changes, and how
    # often connections broke in the recording at hand.
    own.pop("altered")
    own.pop("disconnects")
    return own


def built(own: Mapping[str, Any]) -> Setup:
    """The rules these parameters stand for. TypeError when today's code has others."""
    policy, pacing = own["policy"], own["pacing"]
    tuples = {k: tuple(policy[k]) for k in ("spares", "rotation") if policy and policy.get(k)}
    return Setup(
        **{
            **own,
            "policy": None if policy is None else WatchPolicy(**{**policy, **tuples}),
            "pacing": dayplan.Pacing(
                **{**pacing, "quotas": tuple((str(k), float(v)) for k, v in pacing["quotas"])}
            ),
            "rotation": tuple(own["rotation"]),
        }
    )


def identify(number: str, own: Mapping[str, Any]) -> str:
    digest = rules.digest_of({"version": VERSION, **own})[:12]
    return f"{VERSION}/{number}:{digest}"


def entry(number: str, name: str, setup: Setup) -> dict[str, Any]:
    own = parameters(setup)
    return {"id": identify(number, own), "name": name, "parameters": own}


def table(named: Mapping[str, tuple[str, Setup]]) -> dict[str, Any]:
    rows = []
    for number, (asked, first, now) in _ROWS.items():
        same = first is not None and first == now
        rows.append(
            {
                "number": number, "first_order": asked, "v1": first or "nicht als Szenario",
                "v3": now or "nicht als Szenario",
                "same_rules_as_v1": same,
                "subject_now_in": _NOW.get(number, f"{VERSION}/{number}"),
                "run": number in named or number == "S8",
            }
        )  # fmt: skip
    return {
        "version": VERSION, "versions": VERSIONS, "rows": rows,
        "scenarios": {k: entry(k, name, setup) for k, (name, setup) in named.items()},
    }  # fmt: skip


# ----------------------------------------------------------------------------- limits

LIMITS: Final[dict[str, str]] = {
    "credits": "Credits je Tag",
    "requests": "Anfragen je Tag: Verbindungen und Verlängerungen",
    "connections": "Verbindungsaufbauten je Tag",
    "extensions": "Verlängerungen je Tag",
    "parallel": "gleichzeitige Verbindungen der Entdeckung",
    "bytes": "Bytes je Reservierung",
    "month": "Credits je Kalendermonat, 31 Tage, nach den vollen Anteilen der anderen Verbraucher",
    "markets": "Märkte gleichzeitig",
}
MONTH_DAYS: Final = 31
MONTH_CREDITS: Final = 600_000  # ledger plan and billing period, all consumers together
# The day shares of the other consumers, taken as used in full: WALLET_INTEL, MONITORING.
OTHERS_DAY: Final = 16_000 + 1_000


def limits(found: Mapping[str, Any], setup: Setup, slots: int, day_credits: int) -> dict[str, Any]:
    """Each limit on its own: keeping one says nothing about the next. The bytes are never
    WITHIN: a frame limit bounds what is received here, not what the provider bills."""
    asked = found["most_requests"]
    fits = asked <= APPROVED_REQUESTS
    used = found["worst_case_credits"]
    most = setup.slots
    if setup.policy is not None and setup.policy.slots is not None:
        most = min(most, setup.policy.slots)
    left = MONTH_CREDITS - MONTH_DAYS * OTHERS_DAY
    hard = setup.policy is not None and setup.policy.frame_bytes > 0
    rows = {
        "credits": (used, day_credits, used <= day_credits),
        "requests": (asked, APPROVED_REQUESTS, fits),
        "connections": (found["connections"]["high"], None, None),
        "extensions": (found["extensions"]["high"], None, None),
        "parallel": (1, 1, True),
        "bytes": (setup.session_bytes, setup.session_bytes, None),
        "month": (MONTH_DAYS * used, left, MONTH_DAYS * used <= left),
        "markets": (most, slots, most <= slots),
    }
    return {
        "rows": {
            k: {"used": a, "limit": b, "state": "WITHIN" if ok else "EXCEEDED" if ok is False
                else ("BOUNDED_ON_THIS_SIDE" if hard else "NOT_PROVEN") if k == "bytes"
                else "COUNTED_AS_REQUEST"}
            for k, (a, b, ok) in rows.items()
        },
        "reserve_bytes": watchpolicy.reserve_of(setup.policy),
        "approval": "NONE" if fits else "HIGHER_REQUEST_LIMIT",
    }  # fmt: skip


# ----------------------------------------------------------------------------- comparison

PRIMARY: Final = "checkable"
PRIMARY_NAME: Final = (
    "vollständig, rechtzeitig und kausal korrekt bewertbare Kandidaten je 1.000 Credits"
)
MIN_CASES: Final = 30  # as everywhere: below it nothing is compared
# (key, name, larger is better). Nobody weighs one against another.
AXES: Final = (
    ("coverage", "zeitliche Abdeckung", True),
    ("quality", "Anteil im Aufgezeichneten vollständig beobachteter Fenster", True),
    ("usable_trades", "verwertbare Trades je 1.000 Credits", True),
    ("primary", PRIMARY_NAME, True),
    ("credits", "Credits je Tag", False),
    ("requests", "Anfragen je Tag", False),
)


def figures(found: Mapping[str, Any]) -> dict[str, float]:
    """`primary` is what is certain. Where checks stay open more may be true: `primary_most`."""
    per = found["per_1000_credits"]
    return {
        "coverage": found["time_share"]["mean"], "quality": found["whole_watch_share"] or 0.0,
        "usable_trades": per["usable_trades"] or 0.0, "primary": per[PRIMARY] or 0.0,
        "primary_most": max(per[PRIMARY] or 0.0, per["checkable_possible"] or 0.0),
        "credits": found["credits"]["mean"], "requests": found["requests"]["mean"],
    }  # fmt: skip


def secondary(found: Mapping[str, Any]) -> dict[str, Any]:
    """The ten figures beside the primary one, never in its place."""
    per = found["per_1000_credits"]
    return {
        "usable_trades_per_1000": per["usable_trades"], "positions_per_1000": per["positions"],
        "long_watches_300_per_1000": per["long_watches_300_with_trades"],
        "new_wallets_per_1000": per["new_wallets"], "time_share": found["time_share"]["mean"],
        "market_hours_with_trades": found["market_hours_with_trades"]["mean"],
        "whole_watch_share": found["whole_watch_share"],
        # Proven in time, and with what nobody could tell for this rule.
        "safety_in_time": [found["safety"]["mean"], found["safety_possible"]["mean"]],
        "without_price_share": found["without_price_share"],
        # Late, or stored at a moment that leaves it open: the two are not told apart here.
        "not_shown_in_time_share": None if not found["signals"]["mean"]
        else round(1 - found["timely"]["mean"] / found["signals"]["mean"], 4),
    }  # fmt: skip


def pareto(results: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Who is beaten by another in every respect at once. The rest stands side by side."""
    own = {k: figures(v) for k, v in results.items()}

    def beats(a: Mapping[str, float], b: Mapping[str, float]) -> bool:
        # What is open for the other may be as much as it can be: only more than that beats it.
        other = {**b, "primary": b["primary_most"]}
        pairs = [(a[k], other[k]) if up else (other[k], a[k]) for k, _, up in AXES]
        return all(x >= y for x, y in pairs) and any(x > y for x, y in pairs)

    rows = {
        key: {**mine, "beaten_by": sorted(k for k, x in own.items() if k != key and beats(x, mine))}
        for key, mine in own.items()
    }
    return {
        "axes": [{"key": k, "name": n, "more_is_better": up} for k, n, up in AXES],
        "rows": rows, "front": sorted(k for k, v in rows.items() if not v["beaten_by"]),
        "note": "Keine Gewichte: wer hier steht, ist nur nicht in allem unterlegen.",
    }  # fmt: skip


def primary(
    results: Mapping[str, Mapping[str, Any]], cases: Mapping[str, int]
) -> dict[str, Any]:  # fmt: skip
    """`cases`: complete candidates in the recording itself, by detection. The simulation
    draws them again and again, which makes no further cases of them."""
    enough = min(cases.values(), default=0) >= MIN_CASES
    open_ = sorted(k for k, v in results.items() if v["checks"] == "NOT_VERIFIED")
    return {
        "name": PRIMARY_NAME, "cases_in_the_recording": dict(cases), "needed": MIN_CASES,
        "comparable": enough and not open_, "not_verified": open_,
        "state": "COMPARABLE" if enough and not open_ else "NOT_COMPARABLE",
        "rows": {
            k: {
                "certain": v["per_1000_credits"]["checkable"],
                "at_most": v["per_1000_credits"]["checkable_possible"],
            }
            for k, v in results.items()
        },
        "note": "Das Kriterium bleibt, auch wenn es hier nichts entscheidet. Keine andere Zahl "
        "tritt an seine Stelle.",
    }  # fmt: skip


__all__ = [
    "AXES", "LIMITS", "MIN_CASES", "PRIMARY", "VERSION", "VERSIONS", "entry", "figures", "limits",
    "built", "identify", "parameters", "pareto", "primary", "secondary", "table",
]  # fmt: skip
