"""Whether a stored decision counted something as known before it was. Pure, reads nothing.

Two moments are asked, and they are not the same:

    STATED   `decided_at`, for which the decision claims to hold: the receipt of its trade
    JUDGED   the beginning of the run that really read, judged and stored it

A row used by the decision whose own stamp lies after the stated moment is a CONFIRMED
violation of what the decision claims. One whose stamp lies before it, but whose latest
possible availability does not, is only POSSIBLE. Neither moves an entry forward: an entry
starts when the decision was stored, and the run had read its rows by then.

What was used is one question, what it changed another. So every signal is judged once more
from the rows that surely could be read at each of the two moments, with the strategy's own
code. Only the trades of its own market stay up to the row of its own trade: that one comes
after the receipt by design, and without it there is nothing to judge.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import detect, replay, study
from src.solana.signals import rules, timing
from src.solana.signals.contracts import State
from src.solana.signals.timing import Available, Basis
from src.solana.wallets.analytics.metrics import closed_of
from src.solana.wallets.research.history import utc

# From the strongest finding to the weakest. A signal counts once in each row.
KINDS: Final[dict[str, str]] = {
    "CONFIRMED": "der Beleg entstand nachweislich nach dem angegebenen Zeitpunkt",
    "POSSIBLE": "Stempel davor, Verfügbarkeit davor nicht belegt",
    "NO_PROOF": "kein Zeitpunkt des Belegs aufgezeichnet",
    "IN_TIME": "belegt oder geschätzt davor lesbar",
}
SOURCES: Final[dict[str, str]] = {
    "trade": "wi_trades: die Zeile des auslösenden Trades, gemessen am Beginn des Laufs",
    "history": "wi_trades: frühere abgeschlossene Positionen der Wallets, gemessen am Stempel "
    "ihrer letzten Zeile",
    "market": "mi_score_history: Bewertung, verfügbar mit dem Ende ihres Laufs",
    "safety": "wi_market_security: Sicherheitsnachweis",
    "watch": "wi_market_watches: Beobachtung, erst nach ihrem Ende gespeichert (Stunden, Schritte)",
    "relation": "wi_relation_hints: Beziehung zwischen Wallets des Signals",
    "creator": "wi_launches: Creator, ohne eigenen Zeitpunkt; letzte Änderung zählt",
}


@dataclass(frozen=True)
class Again:
    """The same signal judged from what could be read at another moment."""

    there: bool  # the trigger existed in those rows
    state: str = ""
    checks: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Checked:
    key: str
    strategy: str
    order: str  # of the stored decision, by `timing.causality`
    state: str
    sources: Mapping[str, tuple[str, bool]]  # kind, and whether it was there when judged
    stated: Again | None
    judged: Again | None
    changed_stated: frozenset[str] = frozenset()
    changed_judged: frozenset[str] = frozenset()
    # Whether the verdict can be set beside the stored one at all (`comparable`).
    same_stated: bool = True
    same_judged: bool = True


def kind(found: Available, moment: datetime) -> str:
    if found.surely_after(moment):
        return "CONFIRMED"
    if found.at is None:
        return "NO_PROOF"
    return "IN_TIME" if found.before(moment) else "POSSIBLE"


def again(
    view: replay.View, key: str, mint: str, readable: datetime, judged: datetime,
    *, first: bool = True,
) -> Again:  # fmt: skip
    """Judged anew at `judged`: the trigger, every value and every check. The trades of this
    market by their rows until `readable`, everything else only if it surely could be read
    by then and by `judged`. Not the old verdict at another time. `first`: the decision the
    signal would have begun with, else the one that would hold then."""
    lag = max(readable - judged, timedelta(0))
    loaded = view.at(readable, lag, bound=timing.COMMIT)
    own = detect.examine(mint, loaded, lambda k: k != key, judged)
    if not own:
        return Again(False)
    decisions = detect.judge(own[0], loaded, max(judged, own[0].available_at))
    if not decisions:
        return Again(False)
    one = decisions[0 if first else -1]
    return Again(True, str(one.state), {str(g["key"]): str(g["status"]) for g in one.gates})


def used(s: study.Signal, rec: replay.Recording) -> dict[str, Available]:
    """The rows a stored decision counted with, each with its stamp and its latest moment."""
    out = {
        "trade": timing.available(
            recorded_at=s.imported_at, bound=timing.COMMIT, source="wi_trades"
        )
    }
    if s.market_at is not None:
        out["market"] = timing.available(
            recorded_at=s.market_at, committed_by=s.market_done, source="mi_score_history"
        )
    if s.safety_at is not None:
        out["safety"] = timing.available(
            recorded_at=s.safety_at, bound=timing.COMMIT, source="wi_market_security"
        )
    if s.strategy in ("D", "E"):
        rows = [w for w in rec.batch.watches.get(s.mint, []) if w.start <= s.signal_at]
        if rows:
            stamps = [rec.written.get(("watch", s.mint, w.start), w.end) for w in rows]
            # Only what had been written when the run began can have been read by it.
            read = [x for x in stamps if s.persisted_at is None or x <= s.persisted_at]
            if read:
                out["watch"] = timing.available(
                    recorded_at=max(read), bound=timing.COMMIT, source="wi_market_watches"
                )
    members = set(s.wallets)
    hints = [
        timing.available(
            recorded_at=h.seen_at, committed_by=getattr(h, "written_by", None),
            source="wi_relation_hints",
        )
        for h in rec.hints
        if h.seen_at <= s.signal_at and members & set(h.members)
    ]  # fmt: skip
    if hints:  # all of them were counted with: the last one says when
        out["relation"] = timing.together(hints)
    launch = rec.launches.get(s.mint)
    if launch is not None and launch.creator_address and s.checks.get("creator") != "UNKNOWN":
        # Any later merge of the row moves its stamp: a late one says nothing about when the
        # creator was known. An early one shows that it was.
        stamp = utc(launch.updated_at)
        out["creator"] = (
            timing.available(recorded_at=stamp, bound=timing.COMMIT, source="wi_launches")
            if s.decided_at is None or stamp <= s.decided_at
            else Available(None, Basis.UNKNOWN, "wi_launches")
        )
    return out


def histories(view: replay.View, s: study.Signal, begun: datetime) -> Available | None:
    """The record of the signal's wallets as the run could read it. The strategy takes every
    position closed before the signal, also one whose trades were fetched only later. A
    trade that was received is not yet readable: the newest row of those positions says from
    when the whole record was. One without a stamp leaves that open."""
    rows: list[Available] = []
    for wallet in s.wallets:
        found = view._history(wallet, begun)
        if found is None:
            continue
        for position in closed_of(p for own in found.positions.values() for p in own):
            if position.closed_at is not None and utc(position.closed_at) < s.signal_at:
                rows += [
                    timing.available(
                        recorded_at=view.rec.imported.get((str(e.signature), int(e.event_index))),
                        bound=timing.COMMIT, source="wi_trades",
                    )
                    for e in position.events
                ]  # fmt: skip
    return timing.together(rows) if rows else None


# The market evaluation is not part of the recording: judged again, a check that rests on it
# is open whatever was known. Such a difference is none of the evidence.
NOT_REPLAYED: Final = frozenset({"liquidity_usd"})


def differs(stored: Mapping[str, str], found: Again) -> frozenset[str]:
    return frozenset(
        k for k in stored if k not in NOT_REPLAYED and found.checks.get(k) != stored[k]
    )


def comparable(stored: Mapping[str, str], found: Again) -> bool:
    """A verdict that lacks an answer only because its source is not replayed says nothing
    about the evidence."""
    return all(
        stored.get(k, "UNKNOWN") == "UNKNOWN" or found.checks.get(k) == stored[k]
        for k in NOT_REPLAYED
    )


def examine(job: tuple[replay.Recording, Sequence[study.Signal]]) -> list[Checked]:
    """One part of the markets. A signal without its trade's stamp cannot be asked."""
    rec, signals = job
    by_mint: dict[str, list[study.Signal]] = defaultdict(list)
    for s in signals:
        if s.mint in rec.live:
            by_mint[s.mint].append(s)
    out = []
    for mint, own in sorted(by_mint.items()):
        view = replay.View(rec, mint)
        for s in own:
            case = study.case_of(s)
            order = timing.causality(case).state
            stated_at, begun = s.decided_at, s.persisted_at
            if stated_at is None or begun is None:
                continue
            rows = used(s, rec)
            if (record := histories(view, s, begun)) is not None:
                rows["history"] = record
            found = {
                # A trade is known with its receipt, which is the stated moment itself; its row
                # is what the run read, so its row is asked for the run.
                name: (
                    kind(x, begun if name == "trade" else stated_at),
                    x.not_before is not None and x.not_before <= begun,
                )
                for name, x in rows.items()
            }
            stated = judged = None
            if s.imported_at is not None:
                # The row of the trade itself comes after its receipt: the earliest moment
                # at which anybody could have judged from the store at all.
                stated = again(view, s.key, mint, max(stated_at, s.imported_at), stated_at)
                judged = again(view, s.key, mint, begun, begun)
            out.append(
                Checked(
                    s.key, s.strategy, str(order), s.decisions[0].state if s.decisions else "",
                    found, stated, judged,
                    differs(s.checks, stated) if stated is not None and stated.there
                    else frozenset(),
                    differs(s.checks, judged) if judged is not None and judged.there
                    else frozenset(),
                    stated is None or not stated.there or comparable(s.checks, stated),
                    judged is None or not judged.there or comparable(s.checks, judged),
                )
            )  # fmt: skip
    return out


def _verdict(state: str) -> str:
    """An end by time is the same open verdict, seen later."""
    return "WAITING_FOR_EVIDENCE" if state == State.EXPIRED else state


def summary(found: Sequence[Checked]) -> dict[str, Any]:
    rows = []
    for strategy in sorted({x.strategy for x in found}):
        own = [x for x in found if x.strategy == strategy]
        for name in SOURCES:
            with_it = [x for x in own if name in x.sources]
            if not with_it:
                continue
            kinds = Counter(x.sources[name][0] for x in with_it)
            rows.append(
                {
                    "strategy": strategy, "source": name, "signals": len(own),
                    "used": len(with_it), **{k: kinds[k] for k in KINDS},
                    "there_when_judged": sum(1 for x in with_it if x.sources[name][1]),
                }
            )  # fmt: skip
    again_ = []
    for strategy in sorted({x.strategy for x in found}):
        own = [x for x in found if x.strategy == strategy]
        for moment in ("stated", "judged"):
            asked = [(x, y) for x in own if (y := getattr(x, moment)) is not None]
            there = [(x, y) for x, y in asked if y.there]
            both = [(x, y) for x, y in there if getattr(x, f"same_{moment}")]
            changes = Counter(c for x, _ in there for c in getattr(x, f"changed_{moment}"))
            again_.append(
                {
                    "strategy": strategy, "moment": moment.upper(), "asked": len(asked),
                    "not_askable": len(own) - len(asked),
                    "trigger_gone": len(asked) - len(there),
                    # Not there at the other moment either: the run read a row that was
                    # written while it ran, or the recording does not have it.
                    "trigger_gone_at_both": sum(
                        1 for x, y in asked
                        if not y.there
                        and all(z is not None and not z.there for z in (x.stated, x.judged))
                    ),
                    "checks_changed": sum(1 for x, _ in there if getattr(x, f"changed_{moment}")),
                    "verdict_not_comparable": len(there) - len(both),
                    "verdict_changed": sum(
                        1 for x, y in both if _verdict(y.state) != _verdict(x.state)
                    ),
                    "newly_qualified": sum(
                        1 for x, y in both
                        if y.state == State.PAPER_SIGNAL and x.state != State.PAPER_SIGNAL
                    ),
                    "no_longer_qualified": sum(
                        1 for x, y in both
                        if x.state == State.PAPER_SIGNAL and y.state != State.PAPER_SIGNAL
                    ),
                    "by_check": dict(changes.most_common()),
                }
            )  # fmt: skip
    # Each signal once, by its strongest finding; the trade's own row is apart, because every
    # signal has it by design.
    strongest: Counter[str] = Counter()
    harmless = gone = unknown = 0
    order = list(KINDS)
    for x in found:
        kinds_ = [k for n, (k, _) in x.sources.items() if n != "trade"]
        worst = min(kinds_, key=order.index, default="IN_TIME")
        strongest[worst] += 1
        if worst in ("CONFIRMED", "POSSIBLE") and x.stated is not None:
            # A trigger that is not there without it is the largest effect there is.
            gone += not x.stated.there
            unknown += x.stated.there and not x.same_stated
            harmless += (
                x.stated.there and x.same_stated and _verdict(x.stated.state) == _verdict(x.state)
            )
    return {
        "state": "MEASURED", "kinds": KINDS, "sources": SOURCES, "signals": len(found),
        "rows": rows, "strongest": {k: strongest[k] for k in KINDS},
        "without_effect_on_the_verdict": harmless, "trigger_gone_without_it": gone,
        "effect_not_comparable": unknown,
        "again": again_,
        "order": dict(Counter(x.order for x in found)),
        "note": "Angegeben ist der Empfang, geurteilt hat erst ein späterer Lauf. Ein "
        "unverändertes Urteil belegt keine Freiheit von Vorgriff: fast jedes Signal scheitert "
        "auch an anderen Prüfungen. Dafür steht die Gegenprobe mit einem Signal, das sonst "
        "alles besteht.",
    }  # fmt: skip


def redecided(
    signals: Sequence[study.Signal], rec: replay.Recording, model: replay.Model
) -> dict[str, Any]:
    """HYPOTHETICAL, and apart from every measured figure: a decision whose evidence is only
    bounded, made again after that bound with all that could be read then. The stored one
    keeps its moments and its verdict."""
    rows: dict[str, Counter[str]] = defaultdict(Counter)
    views: dict[str, replay.View] = {}
    commit, compute = timedelta(seconds=model.commit), timedelta(seconds=model.compute)
    for s in signals:
        case = study.case_of(s)
        if timing.causality(case).state is not timing.Order.NOT_PROVEN or s.mint not in rec.live:
            continue
        own = rows[s.strategy]
        own["not_proven"] += 1
        ready = case.evidence.at
        if ready is None or ready > s.valid_until:
            own["after_validity"] += 1
            continue
        view = views.setdefault(s.mint, replay.View(rec, s.mint))
        judged = ready + commit + compute
        found = again(view, s.key, s.mint, ready, judged, first=False)
        own["judged_again"] += 1
        if not found.there:
            own["trigger_gone"] += 1
            continue
        own["qualified"] += found.state == State.PAPER_SIGNAL
        own["verdict_not_comparable"] += not comparable(s.checks, found)
        own["checks_changed"] += bool(differs(s.checks, found))
        stored = judged + timedelta(seconds=model.persist)
        own["stored_in_time"] += stored <= s.valid_until
        own["entry_in_validity"] += (
            stored + timedelta(seconds=int(rules.PRIMARY["delay"])) <= s.valid_until
        )
    names = (
        "not_proven", "after_validity", "judged_again", "trigger_gone", "checks_changed",
        "qualified", "verdict_not_comparable", "stored_in_time", "entry_in_validity",
    )  # fmt: skip
    return {
        "state": "SIMULATED",
        "rows": [
            {"strategy": k, **{n: v[n] for n in names}} for k, v in sorted(rows.items())
        ],
        "note": "Eine neue Entscheidung zu einem späteren Zeitpunkt, vollständig neu geprüft. "
        "Sie ersetzt keine gespeicherte.",
    }  # fmt: skip


__all__ = [
    "KINDS", "SOURCES", "Again", "Checked", "again", "comparable", "differs", "examine", "kind",
    "redecided", "summary", "used",
]  # fmt: skip
