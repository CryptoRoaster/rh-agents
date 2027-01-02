"""Why a candidate could not be judged and entered: every obstacle, each signal once. Pure.

A signal usually has several. Counting each obstacle by itself says how common it is, never
how much would be gained by removing it: for that, everything else has to be answered, too.
So every improvement is asked for the signals whose obstacles it removes completely.

An improvement answers questions. It does not make the answer a good one: a case that could
then be checked in full is no signal, and the last column says so.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import study
from src.solana.signals import execution, rules, timing
from src.solana.wallets.exits.evidence import Evidence

FASTER: Final = "FASTER_PROCESSING"
EXISTING: Final = "EXISTING_DATA"
WATCHING: Final = "BETTER_OBSERVATION"
SOURCE: Final = "NEW_SOURCE"
MERITS: Final = "MERITS"
LOST: Final = "NOT_REMOVABLE"
SERVICE: Final = "RUNNING_SERVICE"
WAYS: Final[dict[str, str]] = {
    SERVICE: "laufender Signaldienst, seit dessen Start gegeben",
    FASTER: "schnellere Verarbeitung",
    EXISTING: "vorhandene Daten und Abfragen, andere Reihenfolge",
    WATCHING: "bessere Marktbeobachtung, möglicherweise",
    SOURCE: "nur mit zusätzlicher Quelle",
    MERITS: "fachlich zwingend, kein Mangel",
    LOST: "nicht behebbar: beim Empfang schon vorbei",
}
# key: (name, what could remove it)
OBSTACLES: Final[dict[str, tuple[str, str]]] = {
    "ENTRY_PRICE": ("fehlender Preis beim Einstieg", WATCHING),
    "EXIT_PRICE": ("fehlender Preis beim Ausstieg", WATCHING),
    "WINDOW_BEFORE": ("fehlendes Beobachtungsfenster vor dem Signal", WATCHING),
    "TOO_SHORT_AFTER": ("Beobachtung endete vor dem Ausstieg", WATCHING),
    "POOL_RESERVES": ("fehlende Pool-Reserve oder Gebührenstufe", WATCHING),
    "PRICE_OPEN": (
        "Preis noch offen: Zeitraum nicht vorbei oder Trade in derselben Sekunde",
        WATCHING,
    ),
    "VENUE": ("ungeeigneter Handelsplatz", MERITS),
    "MARKET_KIND": ("Art des Marktes nicht bekannt", WATCHING),
    "MIGRATED": ("Markt gewechselt", SOURCE),
    "SAFETY": ("fehlende Sicherheitsprüfung", EXISTING),
    "CREATOR": ("fehlende Creator-Informationen", WATCHING),
    "LIQUIDITY": ("unbekannte Liquidität", WATCHING),
    "VOLUME_DAY": ("fehlende 24-Stunden-Daten", WATCHING),
    "DOLLAR": ("unbekannter SOL/USD-Kurs", SOURCE),
    "UNCHECKED": ("keine einzige Prüfung gespeichert", FASTER),
    "HISTORY": ("Vorgeschichte der Wallets nicht bekannt", EXISTING),
    "VALIDITY": ("schon beim Empfang zu spät", LOST),
    "CONTEXT": ("älterer Trade des Zeitfensters erst später eingelesen", FASTER),
    "BEFORE_SERVICE": ("vor dem Start des Signaldienstes empfangen", SERVICE),
    "PROCESSING": ("rechtzeitig empfangen, zu spät verarbeitet", FASTER),
    "STORING_OPEN": (
        "rechtzeitig empfangen, Speicherung nur als Spanne oder Annahme bekannt",
        FASTER,
    ),
    "ORDER": ("Reihenfolge von Beleg und Entscheidung offen", FASTER),
    "GROUPS": ("Wallet-Gruppen nicht unabhängig", MERITS),
    "REFUSED": ("berechtigte fachliche Ablehnung", MERITS),
}
_OPEN: Final[dict[str, str]] = {
    "security": "SAFETY", "program": "SAFETY", "limits": "SAFETY", "creator": "CREATOR",
    "venue": "MARKET_KIND", "liquidity": "LIQUIDITY", "activity": "WINDOW_BEFORE",
    "manipulation": "WINDOW_BEFORE", "data": "VALIDITY", "entry": "POOL_RESERVES",
    "exit": "POOL_RESERVES", "costs": "POOL_RESERVES", "history": "HISTORY",
    "positive": "HISTORY", "groups": "HISTORY", "liquidity_usd": "DOLLAR", "volume": "VOLUME_DAY",
    "hours": "VOLUME_DAY", "steps": "VOLUME_DAY", "age": "VOLUME_DAY",
}  # fmt: skip


def of(
    s: study.Signal, priced: study.Priced | None, delay: int, begun: datetime | None = None
) -> frozenset[str]:
    """Everything that stands between this candidate and a case judged and priced in full.
    `begun`: what was received before the service ran did not wait for a faster one."""
    found = {_OPEN[k] for k in s.open} if s.checks else {"UNCHECKED"}
    # `received_at` is when the last trade was here that a check read, also one from before the
    # signal. Without waiting for it the signal itself could have been judged at its receipt.
    first = s.received_at if s.simulated else min(s.imported_at or s.received_at, s.received_at)
    if "data" in s.open and (first - s.signal_at).total_seconds() <= rules.LIVE_SECONDS:
        found = found - {"VALIDITY"} | {"CONTEXT"}
    # The check refuses both a market of another kind and one whose kind nobody could tell.
    # Only the first is unfit; the price of the second is missing like any other.
    nameless = s.kind == "UNKNOWN" or s.checks.get("venue") == "UNKNOWN"
    for key in s.refused:
        alone = key == "groups" or (key == "manipulation" and s.notes.get(key) == "ONE_GROUP")
        venue = "MARKET_KIND" if nameless else "VENUE"
        found.add("GROUPS" if alone else venue if key == "venue" else "REFUSED")
    wait = timedelta(seconds=delay)
    case = study.case_of(s)
    class_ = timing.classify(case, delay=delay, price_proven=True)
    if class_ is not timing.Class.ON_TIME:
        if first + wait > s.valid_until:
            found.add("VALIDITY")
        elif begun is not None and first < begun:
            found.add("BEFORE_SERVICE")
        elif s.received_at + wait > s.valid_until:
            found.add("CONTEXT")
        elif class_ in (timing.Class.ORDER_NOT_PROVEN, timing.Class.DECIDED_TOO_SOON,
                        timing.Class.INSUFFICIENT, timing.Class.CONTRADICTORY):  # fmt: skip
            found.add("ORDER")
        elif class_ in (timing.Class.UNCERTAIN, timing.Class.ASSUMED):
            found.add("STORING_OPEN")  # not shown to be too late
        else:
            found.add("PROCESSING")
    if priced is None:
        return frozenset(found | {"ENTRY_PRICE"})
    if priced.status == "NOT_SUPPORTED":
        # Without any recorded evidence of a fitting market it is the price that is missing.
        found.add("ENTRY_PRICE" if s.supported or nameless else "VENUE")
    elif priced.status == execution.PENDING or (
        priced.entered and (priced.order_open or priced.exit_open)
    ):
        found.add("PRICE_OPEN")
    elif priced.status in (execution.NO_ENTRY, execution.UNRESOLVED):
        entry = priced.status == execution.NO_ENTRY
        found.add(
            "MIGRATED" if priced.reason == "MARKET_MIGRATED"
            else "POOL_RESERVES" if priced.reason in ("FEE_TIER_UNKNOWN", "NOT_COMPUTED")
            else "REFUSED" if priced.reason == "SIZE_NOT_REALISTIC"
            else "ENTRY_PRICE" if entry
            else "TOO_SHORT_AFTER" if priced.reason == "OBSERVATION_ENDED" else "EXIT_PRICE"
        )  # fmt: skip
    return frozenset(found)


def priced_from(
    s: study.Signal, proof: Evidence | None, now: datetime, delay: int
) -> study.Priced | None:
    """The price at the entry this signal would have had if it had been stored at once: with
    the real delay a late signal would lack a price only because it was late, and one
    obstacle would be told twice."""
    if not s.supported or proof is None:
        return study.Priced("NOT_SUPPORTED")
    start = study.case_of(s).earliest_executable_at
    if start is None or start + timedelta(seconds=delay) > s.valid_until:
        start = execution.base_moment(s.signal_at, s.received_at)
    return study.price(proof, s, start, delay, now)


def table(found: Mapping[str, tuple[str, frozenset[str]]]) -> dict[str, Any]:
    """`found`: per signal its strategy and its obstacles."""
    rows: dict[str, Counter[str]] = defaultdict(Counter)
    by: dict[str, Counter[str]] = defaultdict(Counter)
    numbers: Counter[int] = Counter()
    sets: Counter[frozenset[str]] = Counter()
    for strategy, own in found.values():
        numbers[len(own)] += 1
        sets[own] += 1
        for key in own:
            rows[key]["affected"] += 1
            rows[key]["alone"] += len(own) == 1
            by[key][strategy] += 1

    def freed(removed: Iterable[str]) -> dict[str, int]:
        """Signals with nothing left in the way of a full check. A refusal on its merits is
        an answer: such a case is checked in full, and refused. One that came too late is
        none, whatever else is improved."""
        gone = set(removed)
        judged = [
            own for _, own in found.values()
            if own & gone and not {k for k in own - gone if OBSTACLES[k][1] != MERITS}
        ]  # fmt: skip
        return {
            "fully_checkable": len(judged),
            "without_a_refusal": sum(1 for own in judged if not own - gone),
        }

    ways = [w for w in WAYS if w not in (MERITS, LOST)]
    mine = {w: {k for k, (_, way) in OBSTACLES.items() if way == w} for w in ways}
    return {
        "signals": len(found), "ways": WAYS,
        "rows": [
            {
                "obstacle": k, "name": OBSTACLES[k][0], "way": OBSTACLES[k][1],
                "affected": v["affected"], "alone": v["alone"],
                "with_others": v["affected"] - v["alone"],
                "by_strategy": dict(sorted(by[k].items())),
                **({} if OBSTACLES[k][1] in (MERITS, LOST) else {"if_removed": freed([k])}),
            }
            for k, v in sorted(rows.items(), key=lambda x: (-x[1]["affected"], x[0]))
        ],
        "obstacles_per_signal": {str(k): v for k, v in sorted(numbers.items())},
        "without_any": numbers[0],
        "if_improved": {
            **{w: freed(mine[w]) for w in ways},
            # What came before the service has to be processed at all to be processed faster.
            "FASTER_AND_EXISTING": freed(mine[SERVICE] | mine[FASTER] | mine[EXISTING]),
            "WITHOUT_A_NEW_SOURCE": freed(
                mine[SERVICE] | mine[FASTER] | mine[EXISTING] | mine[WATCHING]
            ),
            "EVERYTHING": freed(set().union(*mine.values())),
        },
        "most_common_sets": [
            {"obstacles": sorted(k), "signals": n} for k, n in sets.most_common(8)
        ],
        "note": "Zeilen überschneiden sich und werden nie addiert. Die möglichen Fälle sind eine "
        "Obergrenze: ob eine bessere Beobachtung den Nachweis geliefert hätte, ist offen, und "
        "vollständig prüfbar heißt nicht qualifiziert.",
    }  # fmt: skip


def resolve(
    sides: Mapping[str, Sequence[study.Signal]], evidence: Callable[[str], Evidence | None],
    now: datetime, delay: int = study.PRIMARY, *, begun: datetime | None = None,
) -> dict[str, Any]:  # fmt: skip
    """`begun` is the start of the running service, so it is asked of its side alone."""
    out: dict[str, Any] = {}
    for side, own in sides.items():
        priced = {
            s.key: priced_from(s, evidence(s.mint) if s.supported else None, now, delay)
            for s in own
        }  # fmt: skip
        out[side] = {
            **table({s.key: (s.strategy, of(
                s, priced[s.key], delay, begun if side == "OPERATED" else None
            )) for s in own}),
            # Apart from everything else: is there a price 30 s after the earliest moment?
            "entry_price": dict(
                Counter("NONE" if p is None else p.status for p in priced.values())
            ),
            "price_reasons": dict(
                Counter(str(p.reason) for p in priced.values() if p is not None and p.reason)
            ),
        }  # fmt: skip
    return out


__all__ = ["OBSTACLES", "WAYS", "of", "priced_from", "resolve", "table"]
