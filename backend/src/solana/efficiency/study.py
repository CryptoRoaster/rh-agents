"""What the signals come to when evidence, decision and storage take the time they took.

Compares three starting points for the same signals and the same costs:

    BLOCK      the existing measure: the entry counts from the trade or its receipt
    OPERATED   after the decision was stored by the running operation
    FAST       after the event-driven detection of the replay would have stored it

An entry starts only after its starting point and only while the signal is valid. Late
ones are counted, not traded. A stored decision keeps its moments; if nothing shows that its
evidence came before it, no entry is modelled for it. The delays are compared on the cases
every delay can price, so no delay looks better by losing its bad cases. None is chosen by
its result.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Final

from src.solana.hub.quality import OPEN
from src.solana.signals import execution, rules, timing
from src.solana.signals.contracts import State
from src.solana.signals.gates import NAMES
from src.solana.wallets.exits.evidence import Evidence
from src.solana.wallets.research import stats

DELAYS: Final = (1, 2, 3, 5, 8, 10, 15, 30, 60, 120, 300)
PRIMARY: Final = int(rules.PRIMARY["delay"])
EXIT: Final = str(rules.PRIMARY["exit"])
BASES: Final[dict[str, str]] = {
    "BLOCK": "bisherige Rechnung: ab Blockzeit oder Empfang",
    "OPERATED": "ab gespeicherter Entscheidung des laufenden Betriebs",
    "FAST": "ab simulierter schneller Erkennung",
}

# What could close each open check, and which must stay as they are.
REMEDY: Final[dict[str, str]] = {
    "security": "FASTER_READING", "program": "FASTER_READING", "limits": "FASTER_READING",
    "creator": "LONGER_OBSERVATION", "manipulation": "LONGER_OBSERVATION",
    "activity": "LONGER_OBSERVATION", "data": "NOT_REMOVABLE",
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
    "NOT_REMOVABLE": "nicht behebbar: beim Empfang schon vorbei",
}


@dataclass(frozen=True)
class Decision:
    """One stored decision. A signal can have several: each keeps its own moments."""

    seq: int
    state: str
    decided_at: datetime
    persisted_at: datetime
    checks: Mapping[str, str]
    stored_by: timing.Available | None = None


@dataclass(frozen=True)
class Signal:
    """One stored or replayed signal with what the comparison needs. Its moments and checks
    are those of its original decision; `decisions` holds all of them in order."""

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
    stored_by: timing.Available | None = None  # the end of the run that stored the decision
    # The safety reading it used: when its row was written, or when it was received.
    safety_at: datetime | None = None
    seen_at: datetime | None = None  # a replay lets everything be read by then: SIMULATED
    decisions: tuple[Decision, ...] = ()
    wallets: tuple[str, ...] = ()
    groups: int | None = None  # presumed independent groups among them
    episode: str | None = None
    trigger: str | None = None
    notes: Mapping[str, str] = field(default_factory=dict)  # the reason a check gave
    kind: str | None = None  # of its market, as its trade told

    @property
    def simulated(self) -> bool:
        return self.seen_at is not None

    @property
    def valid_until(self) -> datetime:
        return self.signal_at + timedelta(seconds=rules.VALID_SECONDS[self.strategy])

    @property
    def open(self) -> frozenset[str]:
        return frozenset(k for k, v in self.checks.items() if v in OPEN)

    @property
    def answered(self) -> bool:
        """Every check has an answer. A signal without a single check was never checked."""
        return bool(self.checks) and not self.open

    @property
    def refused(self) -> frozenset[str]:
        return frozenset(k for k, v in self.checks.items() if v == "REJECTED")


def case_of(s: Signal) -> timing.Case:
    """The moments of the original decision as they were stored, never moved. A replayed
    signal was judged from what could be read at `seen_at`, so its moments are SIMULATED."""
    if s.simulated:
        written = max(s.received_at, s.imported_at or s.received_at)
        evidence = timing.available(
            recorded_at=written, assumed_at=s.seen_at, source="replay"
        )  # fmt: skip
        return timing.Case(
            s.signal_at, s.valid_until, evidence, s.decided_at, s.persisted_at,
            basis=timing.Basis.SIMULATED,
        )  # fmt: skip
    others = []
    if s.market_at is not None:
        others.append(
            timing.available(
                recorded_at=s.market_at, committed_by=s.market_done, source="mi_score_history"
            )
        )
    if s.safety_at is not None:
        others.append(
            timing.available(
                recorded_at=s.safety_at, bound=timing.COMMIT, source="wi_market_security"
            )
        )
    return timing.stored_case(
        signal_at=s.signal_at, valid_until=s.valid_until, received_at=s.received_at,
        imported_at=s.imported_at, decided_at=s.decided_at, stamped_at=s.persisted_at,
        stored_by=s.stored_by, others=others,
    )  # fmt: skip


def in_time(s: Signal) -> bool:
    """Surely stored within its validity: an open question is no yes."""
    return timing.stored_in_time(case_of(s)) is True


@dataclass(frozen=True)
class Priced:
    status: str
    position: stats.Position | None = None
    adverse: int | None = None  # the net result under the worst cost assumptions
    # A trade in the same second as the entry: block times are whole seconds, so nobody can
    # say whether the price was the one before or after it.
    order_open: bool = False
    exit_open: bool = False  # the same at the exit
    reason: str | None = None  # why there is no price

    @property
    def entered(self) -> bool:
        return self.status in (execution.PROVEN, execution.UNRESOLVED)

    @property
    def certain(self) -> bool:
        """Both prices, and no trade in the second of either that leaves one open."""
        return self.position is not None and not self.order_open and not self.exit_open


def same_second(evidence: Evidence, moment: datetime) -> bool:
    second = moment.replace(microsecond=0).timestamp()
    times = evidence.tape._times
    place = bisect_right(times, second + 0.999_999) - 1
    return place >= 0 and times[place] >= second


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
    open_ = same_second(evidence, start + timedelta(seconds=delay))
    if settled.status != execution.PROVEN or settled.parts is None:
        return Priced(settled.status, order_open=open_, reason=settled.reason)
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
        open_,
        same_second(evidence, settled.exit_at),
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


# Eleven separate questions. None stands in for another, and each can stay open.
STEPS: Final[dict[str, str]] = {
    "recognised": "Kandidat erkannt",
    "recognised_in_time": "Kandidat vor Ablauf erkannt",
    "decided": "Entscheidung getroffen",
    "fully_checked": "jede Pflichtprüfung beantwortet",
    "stored_in_time": "Entscheidung vor Ablauf gespeichert",
    "causal": "Belege nachweislich vor der Entscheidung",
    "qualified": "alle Pflichtprüfungen bestanden",
    "entry_price": "Einstiegspreis belegt",
    "entry_in_validity": "Einstieg innerhalb der Gültigkeit",
    "exit_price": "Ausstieg belegt",
    "position": "Position vollständig auswertbar",
}
# What a price alone never makes: a signal somebody could have acted on.
EXECUTABLE: Final = (
    "decided", "fully_checked", "stored_in_time", "causal", "qualified", "entry_price",
    "entry_in_validity",
)  # fmt: skip
EXPLORATORY: Final = ("stored_in_time", "causal", "entry_price", "entry_in_validity", "exit_price")


def every(answers: Iterable[bool | None]) -> bool | None:
    """One no is a no; without one, an open answer leaves it open."""
    found = list(answers)
    return False if False in found else None if None in found else True


def steps(
    s: Signal, case: timing.Case, priced: Priced | None, delay: int
) -> dict[str, bool | None]:
    """`priced` is None while no entry can be modelled: then no price was looked up."""
    end = case.valid_until
    found_last = s.detected_at
    if s.stored_by is not None:
        found_last = s.stored_by.at if s.stored_by.basis in timing.PROOF else None
    recognised: bool | None = None
    if s.detected_at is not None and end is not None:
        recognised = False if s.detected_at > end else None
        if found_last is not None and found_last <= end:
            recognised = True
    class_ = timing.classify(case, delay=delay, price_proven=True)
    certain = {
        timing.Class.ON_TIME: True, timing.Class.LATE: False,
        timing.Class.EXPIRED_BEFORE_DECISION: False,
        timing.Class.EXPIRED_BEFORE_PERSISTENCE: False, timing.Class.RECONSTRUCTED: False,
    }  # fmt: skip
    entry: bool | None = None
    leave: bool | None = None
    if priced is not None:
        entry = None if priced.entered and priced.order_open else priced.entered
        leave = priced.status == execution.PROVEN
        if leave and priced.exit_open:
            leave = None
        if priced.status == execution.PENDING:
            entry = leave = None
    out: dict[str, bool | None] = {
        "recognised": True, "recognised_in_time": recognised,
        "decided": s.persisted_at is not None,
        "fully_checked": bool(s.checks) and not s.open,
        "stored_in_time": timing.stored_in_time(case),
        "causal": timing.shown_causal(case),
        "qualified": bool(s.checks) and not s.open and not s.refused,
        "entry_price": entry, "entry_in_validity": certain.get(class_), "exit_price": leave,
    }  # fmt: skip
    out["position"] = every(out.values())
    return out


def tally(rows: Sequence[Mapping[str, bool | None]]) -> dict[str, Any]:
    """Each question on its own, how many are left after all before it, and the two
    combinations that must not be confused."""
    left = list(rows)
    out: dict[str, Any] = {"signals": len(rows), "steps": {}}
    for name in STEPS:
        found = Counter(r[name] for r in rows)
        left = [r for r in left if r[name] is True]
        out["steps"][name] = {
            "yes": found[True], "no": found[False], "unknown": found[None], "left": len(left),
        }  # fmt: skip
    for key, names in (("executable", EXECUTABLE), ("exploratory", EXPLORATORY)):
        found = Counter(every(r[n] for n in names) for r in rows)
        out[key] = {"yes": found[True], "no": found[False], "unknown": found[None]}
    return out


def compare(
    signals: Mapping[str, Sequence[Signal]],
    evidence: Callable[[str], Evidence | None],
    now: datetime,
) -> dict[str, Any]:
    """Every starting point, strategy and delay. `signals` by starting point (OPERATED,
    FAST); BLOCK uses the operated ones with the existing base moment."""
    kept: dict[tuple[str, str, int], dict[str, stats.Position]] = {}
    entered_: dict[tuple[str, str, int], dict[str, Priced]] = defaultdict(dict)
    # Entered as well, and left out of every mean: a trade in the second of the exit.
    exits_open: Counter[tuple[str, str, int]] = Counter()
    reasons: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    qualities: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    classes: dict[str, dict[str, Any]] = defaultdict(dict)
    funnels: dict[str, dict[str, Any]] = defaultdict(dict)
    sources = {"BLOCK": signals["OPERATED"], **signals}
    for basis, own in sources.items():
        by_strategy: dict[str, list[Signal]] = defaultdict(list)
        for s in own:
            by_strategy[s.strategy].append(s)
        for strategy, group in sorted(by_strategy.items()):
            counted: dict[int, Counter[str]] = {d: Counter() for d in DELAYS}
            answers: list[dict[str, bool | None]] = []
            for s in group:
                case = case_of(s)
                start = (
                    execution.base_moment(s.signal_at, s.received_at)
                    if basis == "BLOCK" else case.earliest_executable_at
                )  # fmt: skip
                proof = evidence(s.mint) if s.supported else None
                for delay in DELAYS:
                    found = Priced("NO_START" if start is None else "NOT_SUPPORTED")
                    if proof is not None and start is not None:
                        found = price(proof, s, start, delay, now)
                    # A price that is still to come is neither there nor missing.
                    entered = None if found.status == execution.PENDING else found.entered
                    class_ = timing.classify(case, delay=delay, price_proven=entered)
                    if basis != "BLOCK":
                        counted[delay][str(class_)] += 1
                    if delay == PRIMARY and basis != "BLOCK":
                        told = timing.reach(
                            case, delay=delay, price_proven=entered,
                            safety=s.checks.get("security"), price_order_open=found.order_open,
                        )  # fmt: skip
                        reasons[basis][strategy].update([told.answer, *told.reasons])
                        qualities[basis][strategy][str(told.basis)] += 1
                        answers.append(steps(s, case, None if start is None else found, delay))
                    # The existing measure asks no validity: that is what it is compared for.
                    allowed = basis == "BLOCK" or class_ is timing.Class.ON_TIME
                    # A trade in the second of the entry leaves the price open: no sample.
                    if found.order_open:
                        continue
                    if allowed and entered:
                        if found.exit_open:
                            exits_open[basis, strategy, delay] += 1
                        else:
                            entered_[basis, strategy, delay][s.key] = found
                    if found.certain and found.position is not None and allowed:
                        kept.setdefault((basis, strategy, delay), {})[s.key] = found.position
            if basis != "BLOCK":
                classes[basis][strategy] = {str(d): dict(c) for d, c in counted.items()}
                funnels[basis][strategy] = tally(answers)
    return {
        "bases": BASES,
        "classes": classes,
        "steps": {"names": STEPS, "rows": funnels},
        "basis": {k: {s: dict(c) for s, c in v.items()} for k, v in qualities.items()},
        "reach": {k: {s: dict(c) for s, c in v.items()} for k, v in reasons.items()},
        "reasons": timing.REASONS,
        "full_samples": [
            {
                "basis": b,
                "strategy": s,
                "delay": d,
                "signals": len(by := entered_.get((b, s, d), {})),
                "exit_order_open": exits_open[b, s, d],
                **whole(by, f"{b}:{s}:{d}:full"),
            }
            for b, s, d in sorted(entered_.keys() | exits_open.keys())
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


def decided(signals: Iterable[Signal]) -> dict[str, Any]:
    """The first decision, the first one that qualified and what came later, apart. A later
    one never stands for an earlier: each is in time or late by its own storing."""
    rows: dict[str, Counter[str]] = {}
    for s in signals:
        row = rows.setdefault(s.strategy, Counter())
        row["signals"] += 1
        if not s.decisions:
            row["without_a_decision"] += 1
            continue
        first, *later = s.decisions
        row["first_qualified"] += first.state == str(State.PAPER_SIGNAL)
        row["later_decisions"] += len(later)
        row["with_later_decisions"] += bool(later)
        row["checks_changed_later"] += any(d.checks != first.checks for d in later)
        good = next((d for d in s.decisions if d.state == str(State.PAPER_SIGNAL)), None)
        if good is not None:
            row["ever_qualified"] += 1
            nothing = timing.Available(None, timing.Basis.UNKNOWN, "")  # not asked for here
            told = timing.stored_in_time(
                timing.Case(
                    s.signal_at, s.valid_until, nothing, good.decided_at, good.persisted_at,
                    stored_by=good.stored_by,
                )
            )  # fmt: skip
            row["qualified_in_time"] += told is True
            row["qualified_time_open"] += told is None
            row["qualified_only_later"] += good is not first
    keys = ("signals", "without_a_decision", "first_qualified", "ever_qualified",
            "qualified_in_time", "qualified_time_open", "qualified_only_later", "later_decisions",
            "with_later_decisions", "checks_changed_later")  # fmt: skip
    return {
        "state": "MEASURED",
        "rows": [{"strategy": k, **{x: v[x] for x in keys}} for k, v in sorted(rows.items())],
    }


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
    "BASES", "DELAYS", "EXECUTABLE", "EXPLORATORY", "REMEDIES", "REMEDY", "STEPS", "Decision",
    "Priced", "Signal", "case_of", "causes", "compare", "every", "in_time", "price", "result",
    "same_second", "steps", "tally", "whole",
]  # fmt: skip
