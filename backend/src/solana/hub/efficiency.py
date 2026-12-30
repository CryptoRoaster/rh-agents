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

from src.solana.efficiency import baseline, load, observation, study, timing
from src.solana.efficiency.scenarios import TARGETS
from src.solana.hub.parts import Sessions, given, iso, ready, together
from src.solana.signals import rules
from src.solana.signals.views import NotAvailable
from src.solana.wallets import discovery as dc

REPORT_ENV: Final = "SOLANA_EFFICIENCY_REPORT"
MAX_BYTES: Final = 4_000_000
CLASSES: Final[dict[str, str]] = {
    "ON_TIME": "vor Ablauf gespeichert, Preis hier nicht geprüft",
    "LATE": "gespeichert, aber zu spät für einen Einstieg nach 30 s",
    "EXPIRED_BEFORE_DECISION": "vor der Entscheidung abgelaufen",
    "EXPIRED_BEFORE_PERSISTENCE": "vor der Speicherung abgelaufen",
    "INSUFFICIENT_TIMESTAMP_EVIDENCE": "Zeitpunkte reichen nicht",
    "RECONSTRUCTED": "aus importierter Historie",
}
SHOWN: Final = (
    "time_share", "market_hours", "market_hours_with_trades", "usable_trades", "new_wallets",
    "signals", "timely", "decided", "checkable", "credits", "pause_hours",
)  # fmt: skip


async def _observed(source: Sessions | None, start: datetime, now: datetime) -> dict[str, Any]:
    seen = await load.observed(given(source), None, start, now)
    if seen.since is None or seen.since >= now:
        raise NotAvailable("NO_RECORDING")
    begun = max(start, seen.since)
    figures = baseline.efficiency(seen, [], begun, now)
    return {
        "from": iso(begun), "complete": begun == start,
        "coverage": observation.coverage(seen.spans, begun, now, slots=dc.WATCH_SLOTS),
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
    steps = baseline.latencies(found, start, now, await load.began(own))
    classes: dict[str, Counter[str]] = {}
    for s in found:
        if s.received_at >= start:
            class_ = timing.classify(study.case_of(s), delay=study.PRIMARY, price_proven=True)
            classes.setdefault(s.strategy, Counter())[str(class_)] += 1
    return {
        "classes": CLASSES,
        "rows": [
            {
                "strategy": strategy, **own, "by_class": dict(classes.get(strategy, {})),
                "valid_seconds": rules.VALID_SECONDS[strategy],
            }
            for strategy, own in steps.items()
        ],
        "early_market_readings": study.early_market_readings(found),
    }  # fmt: skip


def _read(environ: Mapping[str, str]) -> dict[str, Any]:
    name = environ.get(REPORT_ENV, "").strip()
    if not name:
        raise NotAvailable("NO_SIMULATION_REPORT")
    path = Path(name)
    try:
        if path.stat().st_size > MAX_BYTES:
            raise NotAvailable("SIMULATION_REPORT_UNREADABLE")
        whole = json.loads(path.read_text())
        simulation = whole["simulation"]
        if simulation.get("state") != "SIMULATED":
            raise NotAvailable("SIMULATION_NOT_COMPUTABLE")
        return {
            "state": "SIMULATED", "at": whole["at"],
            "evaluation": simulation["evaluation"], "optimism": simulation["optimism"],
            "targets": [
                {"share": x["share"], "state": x["state"], "by": x["by"]}
                for x in simulation["targets"]
            ],
            "limits": simulation["limits"],
            "rows": [
                {
                    "key": key, "name": simulation["names"][key],
                    **{k: own[k] for k in SHOWN},
                    "credits_per_decided": own["credits_per_decided"],
                }
                for key, own in simulation["results"].items()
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


async def efficiency(
    source: Sessions | None, store: Sessions | None, *, hours: int, now: datetime
) -> dict[str, Any]:
    start = now - timedelta(hours=hours)

    async def simulation() -> dict[str, Any]:
        return await asyncio.to_thread(_read, os.environ)

    return {
        "hours": hours, "from": iso(start), "until": iso(now),
        **await together(
            observation=_observed(source, start, now),
            signals=_signals(store, source, start, now),
            simulation=simulation(),
        ),
        "active": False,  # none of the compared rules runs
    }  # fmt: skip


__all__ = ["REPORT_ENV", "efficiency"]
