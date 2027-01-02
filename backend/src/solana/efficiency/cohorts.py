"""The groups two ways of detecting can be compared in. Pure.

A signal is one trigger of one strategy on one trade: its key is the hash of strategy,
market and trade, the same in the store, in the replay and in the full look back. Only equal
keys are the same case. An episode is a market within a stretch of time: several signals of
it are one opportunity, not several. Independent cases share no wallet and no token.

    G0  every candidate anybody recorded or found
    G1  those of the running detection          G2  those of the fast detection
    G3  in both                G4  only running                G5  only fast
    G6  in both, every check answered in both
    G7  in both, entry and exit price proven in both; money compares only those of them
        whose entry lay inside the validity on both sides

A figure about speed or money compares G3, or a part of it, with itself. What is new or
missing on one side is told beside it and never mixed in.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from statistics import median
from typing import Any, Final

from src.solana.efficiency import study
from src.solana.efficiency.baseline import quantiles
from src.solana.hub.parts import iso
from src.solana.signals import execution, timing
from src.solana.wallets.exits.evidence import Evidence
from src.solana.wallets.research import stats

GROUPS: Final[dict[str, tuple[str, str]]] = {
    "G0": ("alle live empfangenen Kandidaten, gespeichert oder gefunden", "MIXED"),
    "G1": ("bisherige Erkennung", "MEASURED"),
    "G2": ("schnelle Erkennung", "SIMULATED"),
    "G3": ("identisch in beiden", "MIXED"),
    "G4": ("nur bisherige Erkennung", "MEASURED"),
    "G5": ("nur schnelle Erkennung", "SIMULATED"),
    "G6": ("identisch, jede Prüfung in beiden beantwortet", "MIXED"),
    "G7": ("identisch, Einstiegs- und Ausstiegspreis in beiden belegt", "MIXED"),
}
IDENTITY: Final = "gleicher Schlüssel: Strategie, Markt und auslösender Trade"
UNITS: Final[dict[str, str]] = {
    "trigger": "ein Trade, der die Bedingung einer Strategie auslöst",
    "candidate": "ein Auslöser mit allen Werten seiner Prüfungen; ein Schlüssel, ein Kandidat",
    "signal": "ein gespeicherter Kandidat; seine Entscheidungen ändern den Schlüssel nicht",
    "episode": "ein Markt in einem Zeitabschnitt: mehrere Signale sind eine Gelegenheit",
    "case": "ein Vergleichsfall: derselbe Schlüssel auf beiden Seiten",
    "independent": "Fälle ohne gemeinsame Wallet oder gemeinsamen Token; vermutete "
    "Wallet-Gruppen sind hier nicht verbunden, die Zahl ist also eine Obergrenze",
}


def independent(signals: Sequence[study.Signal]) -> int:
    """Signals that share a token or a wallet are one case, also through a third one."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for s in signals:
        root = find(f"m:{s.mint}")
        for w in s.wallets:
            parent[find(f"w:{w}")] = root
            root = find(root)
    return len({find(f"m:{s.mint}") for s in signals})


def valued(s: study.Signal, p: study.Priced | None) -> bool:
    """A price alone makes no case: the entry has to lie inside the validity by proof, and
    no trade in its second, nor in that of the exit, may leave a price open."""
    if p is None or not p.certain:
        return False
    class_ = timing.classify(study.case_of(s), delay=study.PRIMARY, price_proven=True)
    return class_ is timing.Class.ON_TIME


def split(
    running: Sequence[study.Signal], fast: Sequence[study.Signal],
    evidence: Callable[[str], Evidence | None], now: datetime,
) -> tuple[dict[str, list[str]], dict[str, dict[str, study.Priced | None]]]:  # fmt: skip
    """The keys of every group, and what an entry on each side came to."""
    sides = {"G1": {s.key: s for s in running}, "G2": {s.key: s for s in fast}}
    one, two = set(sides["G1"]), set(sides["G2"])
    both = one & two
    prices: dict[str, dict[str, study.Priced | None]] = {}
    for name, own in sides.items():
        prices[name] = {}
        for key, s in own.items():
            start = study.case_of(s).earliest_executable_at
            proof = evidence(s.mint) if s.supported else None
            prices[name][key] = (
                None if start is None
                else study.Priced("NOT_SUPPORTED") if proof is None
                else study.price(proof, s, start, study.PRIMARY, now)
            )  # fmt: skip

    def proven(key: str) -> bool:
        return all((p := prices[n][key]) is not None and p.certain for n in prices)

    groups = {
        "G0": one | two, "G1": one, "G2": two, "G3": both, "G4": one - two, "G5": two - one,
        "G6": {k for k in both if not sides["G1"][k].open and not sides["G2"][k].open
               and sides["G1"][k].checks and sides["G2"][k].checks},
        "G7": {k for k in both if proven(k)},
    }  # fmt: skip
    return {k: sorted(v) for k, v in groups.items()}, prices


def describe(keys: Sequence[str], of: Mapping[str, study.Signal]) -> dict[str, Any]:
    own = [of[k] for k in keys]
    return {
        "signals": len(own), "tokens": len({s.mint for s in own}),
        "wallets": len({w for s in own for w in s.wallets}),
        "episodes": len({(s.mint, s.episode) for s in own}),
        "independent": independent(own),
        "by_strategy": dict(sorted(Counter(s.strategy for s in own).items())),
        "from": iso(min((s.signal_at for s in own), default=None)),
        "until": iso(max((s.signal_at for s in own), default=None)),
    }  # fmt: skip


def paired(
    keys: Sequence[str], running: Mapping[str, study.Signal], fast: Mapping[str, study.Signal]
) -> list[dict[str, Any]]:
    """How much sooner the same case was stored. The running side is known within the bounds
    of its run, so the gain is a span: `sooner_at_least` counts from the beginning of that
    run, `sooner_at_most` from its end. Only the first can say that nothing came later."""
    rows = []
    for strategy in sorted({running[k].strategy for k in keys}):
        gains, least, before, soonest, after = [], [], [], [], []
        for key in keys:
            a, b = running[key], fast[key]
            if a.strategy != strategy or b.persisted_at is None:
                continue
            first, last = study.case_of(a).stored
            if first is None or last is None:
                continue
            least.append((first - b.persisted_at).total_seconds())
            gains.append((last - b.persisted_at).total_seconds())
            before.append((last - a.signal_at).total_seconds())
            soonest.append((first - a.signal_at).total_seconds())
            after.append((b.persisted_at - b.signal_at).total_seconds())
        rows.append(
            {
                "strategy": strategy, "cases": len(gains),
                # Those in time are counted over all of them, also where the end of the
                # storing is unknown and no gain can be told.
                "signals": sum(1 for k in keys if running[k].strategy == strategy),
                "running": quantiles(before, "AT_MOST"),
                "running_at_least": quantiles(soonest, "AT_LEAST"),
                "fast": quantiles(after),
                "sooner_at_least": quantiles(least, "AT_LEAST"),
                "sooner_at_most": quantiles(gains, "AT_MOST"),
                "median_gain": [median(least), median(gains)] if gains else None,
                "surely_not_later": sum(1 for g in least if g >= 0),
                "surely_later": sum(1 for g in gains if g < 0),
                "in_time_running": sum(
                    1 for k in keys if running[k].strategy == strategy and study.in_time(running[k])
                ),
                "in_time_running_open": sum(
                    1 for k in keys if running[k].strategy == strategy
                    and timing.stored_in_time(study.case_of(running[k])) is None
                ),
                "in_time_fast": sum(
                    1 for k in keys if fast[k].strategy == strategy and study.in_time(fast[k])
                ),
            }
        )  # fmt: skip
    return rows


def returns(
    groups: Mapping[str, Sequence[str]], prices: Mapping[str, Mapping[str, study.Priced | None]],
    strategy_of: Mapping[str, str], sides: Mapping[str, Mapping[str, study.Signal]],
) -> list[dict[str, Any]]:  # fmt: skip
    """The same cases on both sides, and beside them what only one side brought. A price at
    an entry nobody could have made any more is told apart: it is hindsight."""

    def positions(side: str, keys: Sequence[str], late: bool = False) -> list[stats.Position]:
        own = [(sides[side][k], prices[side].get(k)) for k in keys if k in sides[side]]
        return [
            p.position for s, p in own
            if p is not None and p.position is not None and p.certain and (late or valued(s, p))
        ]  # fmt: skip

    rows = []
    for strategy in sorted(set(strategy_of.values())):

        def of(group: str, own: str = strategy) -> list[str]:
            return [k for k in groups[group] if strategy_of[k] == own]

        # A price after the end of the validity is hindsight: no entry, and no comparison.
        fair = [k for k in of("G7") if all(valued(sides[n][k], prices[n][k]) for n in prices)]
        a, b = positions("G1", fair), positions("G2", fair)
        differences = [y.net - x.net for x, y in zip(a, b, strict=True)]
        size = a[0].size if a else 1
        hindsight = of("G7")
        # A case both sides have a price for is in one of the two tables above.
        only = {k: [x for x in of("G3") if x not in set(hindsight)] for k in ("G1", "G2")}
        rows.append(
            {
                "strategy": strategy, "cases": len(a),
                "running": study.result(a, f"G7:running:{strategy}"),
                "fast": study.result(b, f"G7:fast:{strategy}"),
                "paired_mean": None if not differences
                else round(sum(differences) / len(differences) / size, 4),
                "better": sum(1 for d in differences if d > 0),
                "worse": sum(1 for d in differences if d < 0),
                # Both have a price, whether or not the running decision was still valid.
                "priced_in_hindsight": {
                    "cases": len(hindsight),
                    "running": study.result(
                        positions("G1", hindsight, True), f"late:running:{strategy}"
                    ),
                    "fast": study.result(positions("G2", hindsight, True), f"late:fast:{strategy}"),
                },
                # Effects of a changed sample, never part of the comparison above.
                "only_running_priced": study.result(
                    positions("G1", [*only["G1"], *of("G4")]), f"only:running:{strategy}"
                ),
                "only_fast_priced": study.result(
                    positions("G2", [*only["G2"], *of("G5")]), f"only:fast:{strategy}"
                ),
            }
        )  # fmt: skip
    return rows


def bridge(
    stored: Sequence[study.Signal], fast: Mapping[str, study.Signal], reference: Sequence[str],
    live: Mapping[str, Any], causes: Sequence[Mapping[str, str]],
) -> dict[str, Any]:  # fmt: skip
    """From one count to the other, step by step, each signal once."""
    keys = {s.key for s in stored}
    out: list[dict[str, Any]] = [{"step": "gespeicherte Signale", "signals": len(keys)}]
    left = [s for s in stored if s.key not in fast]
    why: Counter[str] = Counter()
    for s in left:
        prompt = (s.received_at - s.signal_at).total_seconds() <= timing.LIVE_SECONDS
        own = (min(s.imported_at or s.received_at, s.received_at) - s.signal_at).total_seconds()
        if s.mint not in live:
            why["Markt ohne live empfangenen Trade im Zeitraum"] += 1
        elif own > timing.LIVE_SECONDS:
            why["Trade erst nachträglich eingelesen, keine Erkennung möglich"] += 1
        elif not prompt:
            why["Trade live empfangen, ein älterer des Zeitfensters erst später"] += 1
        else:
            why["im Betrieb gefunden, in der Nachspielung nicht"] += 1
    out += [{"step": k, "signals": -n} for k, n in why.most_common()]
    out.append({"step": "in beiden", "signals": len(keys & set(fast))})
    out.append({"step": "nur schnelle Erkennung", "signals": len(set(fast) - keys)})
    out.append({"step": "schnelle Erkennung gesamt", "signals": len(fast)})
    whole, found = set(reference), set(fast)
    named: dict[str, Counter[str]] = defaultdict(Counter)
    for item in causes:
        named[item["kind"]][item["cause"]] += 1
    return {
        "steps": out,
        # A second comparison with another reference: the rules over the complete recording.
        "against_the_full_look_back": {
            "reference": len(whole), "fast": len(found), "matched": len(whole & found),
            "missed": len(whole - found), "extra": len(found - whole),
            "causes": {k: dict(v) for k, v in named.items()},
        },
    }  # fmt: skip


def compare(
    stored: Sequence[study.Signal], fast: Sequence[study.Signal],
    evidence: Callable[[str], Evidence | None], now: datetime, *,
    live: Mapping[str, Any], reference: Sequence[str] = (),
    causes: Sequence[Mapping[str, str]] = (), begun: datetime | None = None,
) -> dict[str, Any]:  # fmt: skip
    """`begun`: the start of the signal service. What was received before it waited for the
    service, not for a faster one, so the gain is told for the rest, too.

    `stored`: every signal the operation stored. Compared are those of markets the replay
    could see, of which every trade a check read arrived live. Where an older one was imported
    later the two sides judged different things, and such a signal is left out on both, though
    the fast way may have found it at once (`not_comparable_but_found_fast`)."""
    running = [
        s for s in stored
        if s.mint in live
        and (s.received_at - s.signal_at).total_seconds() <= timing.LIVE_SECONDS
    ]  # fmt: skip
    # A stored signal that cannot be compared is no find of the fast way alone either.
    apart = {s.key for s in stored} - {s.key for s in running}
    everything = {s.key: s for s in fast}
    fast = [s for s in fast if s.key not in apart]
    groups, prices = split(running, fast, evidence, now)
    one, two = {s.key: s for s in running}, {s.key: s for s in fast}
    either = {**two, **one}
    rows = {}
    for name, (text, quality) in GROUPS.items():
        own = groups[name]
        side = two if name in ("G2", "G5") else one
        answers = []
        for key in own:
            s = side.get(key) or either[key]
            answers.append(
                study.steps(
                    s, study.case_of(s), prices["G1" if key in one and side is one else "G2"][key],
                    study.PRIMARY,
                )
            )  # fmt: skip
        rows[name] = {
            "name": text, "state": quality, **describe(own, either), "steps": study.tally(answers),
        }  # fmt: skip
        if name in ("G3", "G6", "G7"):
            other = [
                study.steps(two[k], study.case_of(two[k]), prices["G2"][k], study.PRIMARY)
                for k in own
            ]
            rows[name]["steps_fast"] = study.tally(other)
    strategy_of = {k: s.strategy for k, s in either.items()}
    return {
        "data_until": iso(now), "identity": IDENTITY, "units": UNITS,
        "included": "Signale der laufenden Regeln in Märkten mit live empfangenen Trades, "
        "höchstens zehn Minuten nach dem Block empfangen, samt jedem älteren Trade, den eine "
        "Prüfung las",
        "excluded": "Signale mit einem nachträglich eingelesenen Trade, auch einem älteren; "
        "Testdaten, andere Regelversionen",
        "not_comparable": len(apart),
        "not_comparable_but_found_fast": len(apart & set(everything)),
        "groups": rows, "keys_unique": len(either) == len(groups["G0"]),
        "latency": paired(groups["G3"], one, two),
        "latency_since_service": None if begun is None else {
            "from": iso(begun),
            "before": sum(1 for k in groups["G3"] if one[k].received_at < begun),
            "rows": paired([k for k in groups["G3"] if one[k].received_at >= begun], one, two),
        },
        "returns": returns(groups, prices, strategy_of, {"G1": one, "G2": two}),
        "bridge": bridge(stored, everything, reference, live, causes),
        "prices": {
            side: dict(Counter("NO_START" if p is None else p.status for p in own.values()))
            for side, own in prices.items()
        },
        "price_order_open": {
            side: sum(1 for p in own.values() if p is not None and p.entered and p.order_open)
            for side, own in prices.items()
        },
        "price_exit_open": {
            side: sum(1 for p in own.values() if p is not None and p.exit_open)
            for side, own in prices.items()
        },
        "proven": execution.PROVEN,
    }  # fmt: skip


__all__ = ["GROUPS", "IDENTITY", "UNITS", "bridge", "compare", "independent", "paired", "split"]
