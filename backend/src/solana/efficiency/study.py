"""What the signals come to when evidence, decision and storage take the time they took.

Compares three starting points for the same signals and the same costs:

    BLOCK      the existing measure: the entry counts from the trade or its receipt
    OPERATED   after the decision was stored by the running operation
    FAST       after the event-driven detection of the replay would have stored it

An entry starts only after its starting point and only while the signal is valid. Late
ones are counted, not traded. The delays are compared on the cases every delay can price,
so no delay looks better by losing its bad cases. None is chosen by its result.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Final

from src.solana.hub.quality import OPEN
from src.solana.signals import execution, rules, timing
from src.solana.signals.gates import NAMES
from src.solana.wallets.exits.evidence import Evidence
from src.solana.wallets.research import stats

DELAYS: Final = (1, 2, 3, 5, 8, 10, 15, 30, 60, 120, 300)
PRIMARY: Final = int(rules.PRIMARY["delay"])
EXIT: Final = str(rules.PRIMARY["exit"])
STORED: Final = timing.STORED
BASES: Final[dict[str, str]] = {
    "BLOCK": "bisherige Rechnung: ab Blockzeit oder Empfang",
    "OPERATED": "ab gespeicherter Entscheidung des laufenden Betriebs",
    "FAST": "ab simulierter schneller Erkennung",
}

# What could close each open check, and which must stay as they are.
REMEDY: Final[dict[str, str]] = {
    "security": "FASTER_READING", "program": "FASTER_READING", "limits": "FASTER_READING",
    "creator": "LONGER_OBSERVATION", "manipulation": "LONGER_OBSERVATION",
    "activity": "LONGER_OBSERVATION", "data": "FASTER_PROCESSING",
    "history": "EXISTING_HISTORY", "positive": "EXISTING_HISTORY", "groups": "MARKET",
    "liquidity_usd": "NEW_SOURCE", "volume": "LONGER_OBSERVATION",
    "hours": "LONGER_OBSERVATION", "steps": "LONGER_OBSERVATION", "age": "MARKET",
    "venue": "MARKET", "liquidity": "MARKET", "entry": "LONGER_OBSERVATION",
    "exit": "LONGER_OBSERVATION", "costs": "MARKET",
}  # fmt: skip
REMEDIES: Final[dict[str, str]] = {
    "FASTER_READING": "frühere Sicherheitsprüfung im selben Budget",
    "LONGER_OBSERVATION": "Beobachtung vom Start an und ohne Lücke",
    "FASTER_PROCESSING": "schnellere Verarbeitung",
    "EXISTING_HISTORY": "vorhandene Daten früher anreichern",
    "NEW_SOURCE": "nur mit neuer Datenquelle",
    "MARKET": "Eigenschaft des Marktes, keine Datenlücke",
}


@dataclass(frozen=True)
class Signal:
    """One stored or replayed signal with what the comparison needs."""

    key: str
    strategy: str
    mint: str
    signal_at: datetime
    received_at: datetime  # every trade the checks read was here
    decided_at: datetime | None
    persisted_at: datetime | None
    checks: Mapping[str, str]
    supported: bool
    market_at: datetime | None = None  # the market evaluation it used, when written ...
    market_done: datetime | None = None  # ... and the end of the run that wrote it
    imported_at: datetime | None = None  # its trade, when the row was stamped
    detected_at: datetime | None = None  # the signal itself, when it was written or found
    market_class: str | None = None

    @property
    def valid_until(self) -> datetime:
        return self.signal_at + timedelta(seconds=rules.VALID_SECONDS[self.strategy])

    @property
    def open(self) -> frozenset[str]:
        return frozenset(k for k, v in self.checks.items() if v in OPEN)

    @property
    def refused(self) -> frozenset[str]:
        return frozenset(k for k, v in self.checks.items() if v == "REJECTED")


def case_of(s: Signal, *, seen_at: datetime | None = None) -> timing.Case:
    """`seen_at`: an independent read returned the evidence then; without it the
    availability is the latest it can have been."""
    parts = [
        timing.available(
            recorded_at=s.received_at, seen_at=seen_at, bound=STORED, source="wi_trades"
        )
    ]
    if s.market_at is not None:
        parts.append(
            timing.available(
                recorded_at=s.market_at, committed_by=s.market_done, source="mi_score_history"
            )
        )
    evidence = timing.together(parts)
    decided = s.decided_at
    if decided is not None and evidence.at is not None:
        decided = max(decided, evidence.at)  # nothing is decided before its evidence
    stored = s.persisted_at
    if stored is not None and decided is not None:
        stored = max(stored, decided)
    return timing.Case(s.signal_at, s.valid_until, evidence, decided, stored)


def early_market_readings(signals: Iterable[Signal]) -> dict[str, int]:
    """Evaluations that counted for a decision although their run ended after it."""
    out = {"with_reading": 0, "run_ended_later": 0, "end_unknown": 0, "same_moment": 0}
    for s in signals:
        if s.market_at is None:
            continue
        out["with_reading"] += 1
        if s.market_done is None:
            out["end_unknown"] += 1
        elif s.market_done > s.received_at:
            out["run_ended_later"] += 1
        out["same_moment"] += s.market_at == s.received_at
    return out


@dataclass(frozen=True)
class Priced:
    status: str
    position: stats.Position | None = None
    adverse: int | None = None  # the net result under the worst cost assumptions


def price(evidence: Evidence, s: Signal, start: datetime, delay: int, now: datetime) -> Priced:
    """The primary size, costs and exit, entered `delay` seconds after `start`."""
    found = execution.outcome(
        evidence, base=start, price=None, groups={}, now=now, delays=(delay,), exits=(EXIT,),
        horizons=False,
    )  # fmt: skip
    size = int(rules.PRIMARY["size"])
    settled = execution.settle(
        found, delay=delay, size=size, cost=str(rules.PRIMARY["cost"]), leave=EXIT
    )
    if settled.status != execution.PROVEN or settled.parts is None:
        return Priced(settled.status)
    assert settled.entry_at is not None and settled.exit_at is not None
    worst = execution.settle(found, delay=delay, size=size, cost="adverse", leave=EXIT)
    parts: dict[str, Any] = {
        k: int(v) for k, v in settled.parts.items() if k not in ("tip", "rent")
    }
    return Priced(
        settled.status,
        stats.Position(
            s.key, s.mint, s.mint, None, settled.entry_at, settled.exit_at, size, **parts
        ),
        worst.net,
    )


def whole(found: Mapping[str, Priced], seed: str) -> dict[str, Any]:
    """Every case that could be entered, not only the priced ones. An entry without a proven
    exit is unresolved: left out of the mean, and once more with its whole stake lost."""
    priced = [p for p in found.values() if p.position is not None]
    lost = sum(1 for p in found.values() if p.status == execution.UNRESOLVED)
    size = int(rules.PRIMARY["size"])
    out = {**result([p.position for p in priced if p.position], seed), "unresolved": lost}
    worst = [p.adverse for p in priced if p.adverse is not None]
    if worst:
        out["mean_adverse"] = round(sum(worst) / len(worst) / size, 4)
    if priced or lost:
        nets = sum(p.position.net for p in priced if p.position) - lost * size
        out["mean_unresolved_lost"] = round(nets / (len(priced) + lost) / size, 4)
    return out


def result(positions: Sequence[stats.Position], seed: str) -> dict[str, Any]:
    if not positions:
        return {"positions": 0, "state": "NO_CASES"}
    nets = [p.net for p in positions]
    size = positions[0].size
    bounds = stats.interval(positions, seed)
    out: dict[str, Any] = {
        "positions": len(nets), "tokens": len({p.mint for p in positions}),
        "mean": round(sum(nets) / len(nets) / size, 4), "median": round(median(nets) / size, 4),
        "won": sum(1 for n in nets if n > 0), "state": "EXPLORATORY",
        "net_lamports": sum(nets),
        # Of the total, not of a mean over the rest: one lucky market must not carry it.
        "without_best": None if len(nets) < 2
        else round((sum(nets) - max(nets)) / (len(nets) - 1) / size, 4),
    }  # fmt: skip
    if bounds["status"] == "COMPUTED":
        out["interval"] = [round(bounds["low"] / size, 4), round(bounds["high"] / size, 4)]
    return out


def funnel(
    signals: Sequence[Signal], classes: Mapping[str, timing.Class], priced: Mapping[str, Priced]
) -> dict[str, int]:
    """Each step of its own; one never stands for another."""
    return {
        "recognised": len(signals),
        "fully_checked": sum(1 for s in signals if not s.open),
        "in_time": sum(
            1 for s in signals
            if classes[s.key] in (timing.Class.ON_TIME, timing.Class.UNEXECUTABLE)
        ),
        "qualified": sum(1 for s in signals if not s.open and not s.refused),
        "entry_provable": sum(1 for s in signals if classes[s.key] is timing.Class.ON_TIME),
        "position_provable": sum(
            1 for s in signals
            if classes[s.key] is timing.Class.ON_TIME
            and priced[s.key].status == execution.PROVEN
        ),
    }  # fmt: skip


def compare(
    signals: Mapping[str, Sequence[Signal]],
    seen: Mapping[str, datetime],
    evidence: Callable[[str], Evidence | None],
    now: datetime,
) -> dict[str, Any]:
    """Every starting point, strategy and delay. `signals` by starting point (OPERATED,
    FAST); BLOCK uses the operated ones with the existing base moment."""
    kept: dict[tuple[str, str, int], dict[str, stats.Position]] = {}
    entered_: dict[tuple[str, str, int], dict[str, Priced]] = defaultdict(dict)
    reasons: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    classes: dict[str, dict[str, Any]] = defaultdict(dict)
    funnels: dict[str, dict[str, Any]] = defaultdict(dict)
    sources = {"BLOCK": signals["OPERATED"], **signals}
    for basis, own in sources.items():
        by_strategy: dict[str, list[Signal]] = defaultdict(list)
        for s in own:
            by_strategy[s.strategy].append(s)
        for strategy, group in sorted(by_strategy.items()):
            counted: dict[int, Counter[str]] = {d: Counter() for d in DELAYS}
            at_primary: dict[str, timing.Class] = {}
            prices: dict[str, Priced] = {}
            for s in group:
                case = case_of(s, seen_at=seen.get(s.key) if basis == "FAST" else None)
                start = (
                    execution.base_moment(s.signal_at, s.received_at)
                    if basis == "BLOCK" else case.earliest_executable_at
                )  # fmt: skip
                proof = evidence(s.mint) if s.supported else None
                for delay in DELAYS:
                    found = Priced("NOT_SUPPORTED")
                    if proof is not None and start is not None:
                        found = price(proof, s, start, delay, now)
                    entered = found.status in (execution.PROVEN, execution.UNRESOLVED)
                    class_ = timing.classify(case, delay=delay, price_proven=entered)
                    if basis != "BLOCK":
                        counted[delay][str(class_)] += 1
                    if delay == PRIMARY:
                        at_primary[s.key], prices[s.key] = class_, found
                        if basis != "BLOCK":
                            told = timing.reach(
                                case, delay=delay, price_proven=entered,
                                safety=s.checks.get("security"),
                            )  # fmt: skip
                            reasons[basis][strategy].update([told.answer, *told.reasons])
                    # The existing measure asks no validity: that is what it is compared for.
                    allowed = basis == "BLOCK" or class_ is timing.Class.ON_TIME
                    if allowed and entered:
                        entered_[basis, strategy, delay][s.key] = found
                    if found.position is not None and allowed:
                        kept.setdefault((basis, strategy, delay), {})[s.key] = found.position
            if basis != "BLOCK":
                classes[basis][strategy] = {str(d): dict(c) for d, c in counted.items()}
                funnels[basis][strategy] = funnel(group, at_primary, prices)
    return {
        "bases": BASES,
        "classes": classes,
        "funnel": funnels,
        "reach": {k: {s: dict(c) for s, c in v.items()} for k, v in reasons.items()},
        "reasons": timing.REASONS,
        "full_samples": [
            {
                "basis": b,
                "strategy": s,
                "delay": d,
                "signals": len(by),
                **whole(by, f"{b}:{s}:{d}:full"),
            }
            for (b, s, d), by in sorted(entered_.items())
        ],
        "delays": _delays(kept),
        "same_cases": _same(kept),
        "note": "Explorativ, kleine Stichproben, mehrere Vergleiche. Keine Verzögerung und "
        "kein Schwellenwert wurde nach diesem Ergebnis gewählt.",
    }


def _delays(kept: Mapping[tuple[str, str, int], Mapping[str, stats.Position]]) -> list[Any]:
    rows = []
    for basis, strategy in sorted({(b, s) for b, s, _ in kept}):
        own = {d: kept.get((basis, strategy, d), {}) for d in DELAYS}
        # An entry 120 s later is never inside a validity of 120 s: compared where possible.
        usable = [d for d in DELAYS if own[d]]
        common = set.intersection(*(set(own[d]) for d in usable)) if usable else set()
        rows.append(
            {
                "basis": basis, "strategy": strategy, "common_cases": len(common),
                "delays": {
                    str(d): {
                        "cases": len(own[d]),
                        "common": result(
                            [own[d][k] for k in sorted(common)] if d in usable else [],
                            f"{basis}:{strategy}:{d}",
                        ),
                    }
                    for d in DELAYS
                },
            }
        )  # fmt: skip
    return rows


def _same(kept: Mapping[tuple[str, str, int], Mapping[str, stats.Position]]) -> list[Any]:
    """The primary delay on the signals both starting points can price."""
    rows = []
    for basis in ("OPERATED", "FAST"):
        for strategy in sorted({s for _, s, _ in kept}):
            old = kept.get(("BLOCK", strategy, PRIMARY), {})
            new = kept.get((basis, strategy, PRIMARY), {})
            both = sorted(set(old) & set(new))
            rows.append(
                {
                    "strategy": strategy, "basis": basis, "cases": len(both),
                    "block": result([old[k] for k in both], f"BLOCK:{strategy}"),
                    "causal": result([new[k] for k in both], f"{basis}:{strategy}"),
                    "only_block": len(set(old) - set(new)),
                }
            )  # fmt: skip
    return rows


def causes(signals: Iterable[Signal]) -> dict[str, Any]:
    """Why signals did not qualify. `alone`: this one check kept it back; the shares of
    several causes are never added up."""
    rows: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    totals: Counter[str] = Counter()
    closed: dict[str, Counter[str]] = defaultdict(Counter)
    for s in signals:
        totals[s.strategy] += 1
        held = s.open | s.refused
        for check in held:
            row = rows[s.strategy, check]
            row["affected"] += 1
            row["refused" if check in s.refused else "open"] += 1
            row["alone"] += len(held) == 1
        if s.open and not s.refused:
            # One remedy that would answer every open check of a signal nothing speaks against.
            ways = {REMEDY[c] for c in s.open}
            closed[s.strategy]["+".join(sorted(ways))] += 1
    return {
        "remedies": REMEDIES,
        "signals": dict(totals),
        "rows": [
            {
                "strategy": strategy, "check": check, "name": NAMES[check],
                "affected": row["affected"], "refused": row["refused"], "open": row["open"],
                "alone": row["alone"], "remedy": REMEDY[check],
            }
            for (strategy, check), row in sorted(
                rows.items(), key=lambda x: (x[0][0], -x[1]["affected"], x[0][1])
            )
        ],
        "undecided_by_remedy": {k: dict(v) for k, v in sorted(closed.items())},
    }  # fmt: skip


__all__ = [
    "BASES", "DELAYS", "REMEDIES", "REMEDY", "Priced", "Signal", "case_of", "causes", "compare",
    "early_market_readings", "price", "result",
]  # fmt: skip
