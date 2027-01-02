"""What the observation and the signals make of the credits, and what other rules would.

Measured figures come from the stores, as everywhere in the hub. The comparison of rules
is a simulation somebody ran and saved as a file (`efficiency.cli report`); this view
reads that file and computes none of it. Without the file it says so.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from src.solana.efficiency import baseline, load, observation, study
from src.solana.efficiency.scenarios import APPROVED_REQUESTS, TARGETS
from src.solana.hub.parts import Sessions, given, iso, ready, together
from src.solana.signals import rules, timing
from src.solana.signals.views import NotAvailable
from src.solana.wallets import discovery as dc

REPORT_ENV: Final = "SOLANA_EFFICIENCY_REPORT"
MAX_BYTES: Final = 4_000_000
# The price is not looked at here: this view reads no recorded course.
CLASSES: Final[dict[str, str]] = {
    **{str(k): v for k, v in timing.CLASSES.items()},
    "ON_TIME": "gespeichert, und auch der Einstieg läge vor Ablauf; Preis hier nicht geprüft",
    # No lateness of the service: it did not run yet.
    "BEFORE_SERVICE": "vor dem Start des Dienstes empfangen, keine Verspätung des Dienstes",
}  # fmt: skip
LENGTHS: Final = ("60", "300", "600", "3600")
SHOWN: Final = (
    "time_share", "market_hours", "market_hours_with_trades", "usable_trades", "new_wallets",
    "signals", "timely", "decided", "decided_possible", "checkable", "checkable_possible",
    "credits", "requests", "pause_hours", "at_least_300", "timely_possible",
)  # fmt: skip


# Of the runs within the requests approved today: the whole configuration and the old rule.
SHOWN_APPROVED: Final[dict[str, str]] = {
    "S13@49": "Gesamtkonfiguration mit den freigegebenen Anfragen",
    "goal:TRADES@49": "frühere Regel mit den freigegebenen Anfragen",
    "PLAN@49": "festgeschriebene Regel der unabhängigen Prüfung",
}


async def _observed(source: Sessions | None, start: datetime, now: datetime) -> dict[str, Any]:
    seen = await load.observed(given(source), None, start, now)
    if seen.since is None or seen.since >= now:
        raise NotAvailable("NO_RECORDING")
    begun = max(start, seen.since)
    figures = baseline.efficiency(seen, [], begun, now)
    return {
        "from": iso(begun), "complete": begun == start,
        "coverage": observation.coverage(seen.spans, begun, now, slots=dc.WATCH_SLOTS),
        "parallel": observation.parallel(seen.spans, begun, now),
        "ends": observation.ends(w for w in seen.spans if w.start < now and w.end > begun),
        "trades": figures["trades"], "usable_trades": figures["usable_trades"],
        "wallets": figures["wallets"], "new_wallets": figures["new_wallets"],
        "targets": list(TARGETS),
        # How many trades the markets had is unknown: no share of them is formed.
        "trade_share": None,
    }  # fmt: skip


async def _signals(
    store: Sessions | None, source: Sessions | None, start: datetime, now: datetime
) -> dict[str, Any]:
    own = await ready(store)
    found = await load.operated(own, given(source), start, now)
    begun = await load.began(own)
    steps = baseline.latencies(found, start, now, begun)
    served = [s for s in found if s.received_at >= start]
    classes: dict[str, Counter[str]] = {}
    for s in served:
        class_ = str(timing.classify(study.case_of(s), delay=study.PRIMARY, price_proven=True))
        if begun is None or s.received_at < begun:
            class_ = "BEFORE_SERVICE"
        classes.setdefault(s.strategy, Counter())[class_] += 1
    return {
        "classes": CLASSES,
        "rows": [
            {
                "strategy": strategy, **own, "by_class": dict(classes.get(strategy, {})),
                "valid_seconds": rules.VALID_SECONDS[strategy],
            }
            for strategy, own in steps.items()
        ],
        "order": {
            str(k): n
            for k, n in Counter(
                timing.causality(study.case_of(s)).state
                for s in served if begun is not None and s.received_at >= begun
            ).items()
        },
    }  # fmt: skip


def _read(environ: Mapping[str, str]) -> dict[str, Any]:
    whole = _file(environ)
    try:
        simulation = whole["simulation"]
        if simulation.get("state") != "SIMULATED":
            raise NotAvailable("SIMULATION_NOT_COMPUTABLE")
        return {
            "state": "SIMULATED", "at": whole["at"],
            "evaluation": simulation["evaluation"], "optimism": simulation["optimism"],
            "targets": [
                {k: x[k] for k in ("share", "state", "by", "by_the_mean_only")}
                for x in simulation["targets"]
            ],
            "limits": simulation["limits"],
            # The model of today's rule against the same hours as they were: all of it, also
            # what it misses by more than the coverage.
            "validation": simulation["validation"],
            # Chosen on the recording they are judged by: no confirmation of anything.
            "status": simulation["status"],
            "primary": {
                k: simulation["primary"][k]
                for k in ("name", "state", "cases_in_the_recording", "needed", "note")
            },
            "rows": [
                {
                    "key": key, "name": SHOWN_APPROVED.get(key) or simulation["names"][key],
                    **{k: own[k] for k in SHOWN},
                    "credits_per_decided": own["credits_per_decided"],
                    "timely_possible_per_1000": own["per_1000_credits"]["timely_possible"],
                    # What the row assumes, beside what it brings.
                    "checks": own["checks"], "most_requests": own["most_requests"],
                    "whole_watch_share": own["whole_watch_share"],
                    "requests_allowed": APPROVED_REQUESTS,
                    "approval": "NONE" if own["most_requests"] <= APPROVED_REQUESTS
                    else "HIGHER_REQUEST_LIMIT",
                }
                for group in ("results", "approved")
                for key, own in simulation[group].items()
                if group == "results" or key in SHOWN_APPROVED
            ],
            "detection": {
                strategy: {
                    k: own[k] for k in ("live", "in_time", "receipt_to_stored", "event_to_stored")
                }
                for strategy, own in whole["detection"]["latency"].items()
            },
        }  # fmt: skip
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise NotAvailable("SIMULATION_REPORT_UNREADABLE") from error


def _file(environ: Mapping[str, str]) -> dict[str, Any]:
    name = environ.get(REPORT_ENV, "").strip()
    if not name:
        raise NotAvailable("NO_SIMULATION_REPORT")
    path = Path(name)
    try:
        if path.stat().st_size > MAX_BYTES:
            raise NotAvailable("SIMULATION_REPORT_UNREADABLE")
        found = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise NotAvailable("SIMULATION_REPORT_UNREADABLE") from error
    if not isinstance(found, dict):
        raise NotAvailable("SIMULATION_REPORT_UNREADABLE")
    return found


def _evidence(environ: Mapping[str, str]) -> dict[str, Any]:
    """What only the stored report can say: it read the budget and replayed the arrivals.
    Every block keeps its own class of evidence and the report's moment, never today's."""
    whole = _file(environ)
    try:
        day = whole["baseline"]["24"]
        if day["state"] == "NO_RECORDING":
            raise NotAvailable("REPORT_WITHOUT_RECORDING")
        windows = whole["windows"]
        return {
            "at": whole["at"],
            "day": {
                "state": day["state"], "from": day["from"], "until": day["until"],
                "pauses": day["pauses"], "limits": day["limits"], "markets": day["markets"],
                "parallel": day["parallel"], "candidates": day["candidates"],
                "per_credit": day["per_credit"], "credits": day["efficiency"]["credits"],
            },
            "windows": {
                "states": windows["operated"]["states"],
                "markets": windows["markets"], "markets_seen": windows["markets_seen"],
                **{
                    key: {
                        "state": windows[key]["state"],
                        "strategies": {
                            s: {"signals": own["signals"],
                                "lengths": {n: own["lengths"][n] for n in LENGTHS}}
                            for s, own in windows[key]["strategies"].items()
                        },
                    }
                    for key in ("operated", "fast", "fast_with_running_proofs")
                },
            },
            "stages": {
                key: {
                    "state": own["state"], "names": own["names"], "unknown": own["unknown"],
                    "before_the_service": own.get("before_the_service"),
                    "rows": [
                        {
                            "strategy": r["strategy"], "class": r["class"],
                            "signals": r["signals"], "within": r["within"],
                            "total": r["steps"]["T0-T6"],
                            "steps": {
                                k: {"p50": v["p50"], "unknown_share": v["unknown_share"]}
                                for k, v in r["steps"].items()
                            },
                        }
                        for r in own["rows"]
                    ],
                }
                for key, own in (
                    ("operated", whole["stages"]), ("fast", whole["detection"]["stages"])
                )
            },
            "reach": {
                "reasons": whole["timing"]["reasons"], "rows": whole["timing"]["reach"],
                "operated": whole["timing"]["operated_signals"],
            },
            "safety": {
                "operated": whole["security"]["operated"],
                "orders": whole["security"]["orders"]["rows"],
            },
            "dollar": whole["dollar_reference"],
        }  # fmt: skip
    except (KeyError, TypeError, AttributeError) as error:
        raise NotAvailable("SIMULATION_REPORT_UNREADABLE") from error


def _groups(cohorts: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each group once per way of detecting: what somebody could have acted on, and what
    only has a price. A group of both sides has two answers and never one sum."""
    out = []
    for key, own in cohorts["groups"].items():
        both = "steps_fast" in own
        # Without a side of its own a mixed group stays mixed: part of it was never measured.
        first = {"MEASURED": "RUNNING", "SIMULATED": "FAST"}.get(
            own["state"], "RUNNING" if both else "MIXED"
        )
        for side, name in (("steps", first), ("steps_fast", "FAST")):
            if side in own:
                out.append(
                    {
                        "group": key, "name": own["name"],
                        "side": name,
                        "signals": own["signals"], "independent": own["independent"],
                        "qualified": own[side]["steps"]["qualified"]["yes"],
                        "executable": own[side]["executable"],
                        "exploratory": own[side]["exploratory"],
                    }
                )  # fmt: skip
    return out


def _since(found: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The same cases on both sides, only those received while the signal service ran."""
    if found is None:
        return None
    names = ("strategy", "signals", "in_time_running", "in_time_running_open", "in_time_fast")
    return {
        "from": found["from"], "before": found["before"],
        # A report of before did not say how many were open: that is unknown, not none.
        "rows": [{k: row.get(k) for k in names} for row in found["rows"]],
    }  # fmt: skip


def _method(environ: Mapping[str, str]) -> dict[str, Any]:
    """How far the figures carry: comparison groups, evidence from later, what is missing."""
    whole = _file(environ)
    try:
        look, holdout = whole["lookahead"], whole["holdout"]
        # Judged again at two moments: one of them, or every signal would count twice.
        again = [r for r in look["again"] if r["moment"] == "STATED"]
        return {
            "at": whole["at"],
            "groups": _groups(whole["cohorts"]),
            "not_comparable": whole["cohorts"].get("not_comparable"),
            # A report of before had only the whole time: nothing is shown in its place.
            "since_service": _since(whole["cohorts"].get("latency_since_service")),
            "decisions": whole["decisions"],
            "lookahead": {
                "state": look["state"], "kinds": look["kinds"], "sources": look["sources"],
                "signals": look["signals"], "strongest": look["strongest"],
                "rows": look["rows"], "note": look["note"],
                "verdict_changed": sum(r["verdict_changed"] for r in again),
                "verdict_not_comparable": sum(r.get("verdict_not_comparable", 0) for r in again),
                "checks_changed": sum(r["checks_changed"] for r in again),
                "trigger_gone": sum(r["trigger_gone"] for r in again),
                "trigger_gone_at_both": sum(r["trigger_gone_at_both"] for r in again),
            },
            "obstacles": {
                side: {k: own[k] for k in ("signals", "ways", "rows", "without_any",
                                           "if_improved", "note")}
                for side, own in whole["obstacles"].items()
            },
            "slower": {
                k: {x: own[x] for x in ("model", "found", "in_time", "still_in_time", "lost")}
                for k, own in whole["slower"].items()
            },
            "holdout": {
                **{
                    k: holdout[k]
                    for k in ("state", "reason", "unseen_days", "earliest", "looked_until",
                              "needs_its_own_recording")
                },
                # Only a report that could simulate has explored anything; the rest stands.
                "explored": holdout.get("explored"),
            },
        }  # fmt: skip
    except (KeyError, TypeError, AttributeError) as error:
        raise NotAvailable("SIMULATION_REPORT_UNREADABLE") from error


async def efficiency(
    source: Sessions | None, store: Sessions | None, *, hours: int, now: datetime
) -> dict[str, Any]:
    start = now - timedelta(hours=hours)

    async def simulation() -> dict[str, Any]:
        return await asyncio.to_thread(_read, os.environ)

    async def evidence() -> dict[str, Any]:
        return await asyncio.to_thread(_evidence, os.environ)

    async def method() -> dict[str, Any]:
        return await asyncio.to_thread(_method, os.environ)

    return {
        "hours": hours, "from": iso(start), "until": iso(now),
        **await together(
            observation=_observed(source, start, now),
            signals=_signals(store, source, start, now),
            simulation=simulation(),
            evidence=evidence(),
            method=method(),
        ),
        "active": False,  # none of the compared rules runs
    }  # fmt: skip


__all__ = ["REPORT_ENV", "efficiency"]
