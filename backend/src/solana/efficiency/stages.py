"""How long a signal takes from the chain to the screen, stage by stage. Pure.

T0 to T8 are nine moments, each with its own source. A stored stamp is one of the running
operation (MEASURED), one of the replay is SIMULATED, and what nobody recorded is UNKNOWN
and counted as such: the interface keeps no log of answers and a browser none at all.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.efficiency.baseline import quantiles
from src.solana.efficiency.study import Signal
from src.solana.hub.parts import share
from src.solana.signals import timing

NAMES: Final[dict[str, str]] = {
    "T0": "Ereignis auf der Kette",
    "T1": "Empfang",
    "T2": "Speicherung",
    "T3": "für die Erkennung lesbar",
    "T4": "Auslöser erkannt",
    "T5": "Pflichtprüfungen abgeschlossen",
    "T6": "Entscheidung gespeichert",
    "T7": "über die Schnittstelle abrufbar",
    "T8": "im Dashboard sichtbar",
}
WITHIN: Final = (5, 10, 15, 30, 60, 120)
COMMIT: Final = timedelta(seconds=0.5)  # the replay's assumption, no commit is recorded


def moments(s: Signal, simulated: bool) -> dict[str, datetime | None]:
    """T3 is an upper assumption after T2. T5 has no stamp of its own in the running
    service: checks and storage are one transaction there."""
    stored = s.imported_at
    return {
        "T0": s.signal_at, "T1": s.received_at, "T2": stored,
        "T3": None if stored is None else stored + COMMIT,
        "T4": s.detected_at,
        "T5": s.persisted_at if simulated else None,
        "T6": s.persisted_at,
        "T7": None, "T8": None,
    }  # fmt: skip


def evidence_class(s: Signal) -> str:
    prompt = (s.received_at - s.signal_at).total_seconds() <= timing.LIVE_SECONDS
    return "LIVE" if prompt else "RECONSTRUCTED"


def table(
    signals: Sequence[Signal], *, simulated: bool, begun: datetime | None = None
) -> dict[str, Any]:
    """By strategy and evidence class. `begun`: a signal received before the signal service
    existed waited for its installation, not for its processing: it is left out and counted."""
    groups: dict[tuple[str, str], list[Signal]] = defaultdict(list)
    early = 0
    for s in signals:
        if begun is not None and s.received_at < begun:
            early += 1
            continue
        groups[s.strategy, evidence_class(s)].append(s)
    rows = []
    for (strategy, class_), own in sorted(groups.items()):
        found = [moments(s, simulated) for s in own]
        steps: dict[str, Any] = {}
        names = list(NAMES)
        for a, b in [
            *zip(names, names[1:], strict=False),
            ("T0", "T6"),
            ("T1", "T6"),
            ("T0", "T8"),
        ]:
            values = [
                (y - x).total_seconds()
                for m in found
                if (x := m[a]) is not None and (y := m[b]) is not None
            ]
            steps[f"{a}-{b}"] = {
                **quantiles(values), "unknown_share": share(len(own) - len(values), len(own)),
            }  # fmt: skip
        waits = [None if s.persisted_at is None else (s.persisted_at - s.signal_at).total_seconds()
                 for s in own]  # fmt: skip
        rows.append(
            {
                "strategy": strategy, "class": class_, "signals": len(own), "steps": steps,
                "within": {
                    **{str(n): share(sum(1 for w in waits if w is not None and w <= n), len(own))
                       for n in WITHIN},
                    "validity": share(
                        sum(1 for s in own
                            if s.persisted_at is not None and s.persisted_at <= s.valid_until),
                        len(own),
                    ),
                },
            }
        )  # fmt: skip
    return {
        "state": "SIMULATED" if simulated else "MEASURED", "names": NAMES,
        "before_the_service": early, "rows": rows,
        "unknown": {
            "T5": None if simulated else "Prüfung und Speicherung sind im Betrieb eine Transaktion",
            "T7": "Abrufe werden nicht aufgezeichnet; die Schnittstelle hält Antworten bis 60 s",
            "T8": "Anzeige geschieht im Browser; die Seite fragt alle 30 s",
        },
    }  # fmt: skip


def with_import(signals: Sequence[Signal], imported: Mapping[str, datetime]) -> list[Signal]:
    """The stored signals with the stamp of their trade's row, where it is known."""
    return [replace(s, imported_at=imported.get(s.key, s.imported_at)) for s in signals]


__all__ = ["NAMES", "WITHIN", "evidence_class", "moments", "table", "with_import"]
