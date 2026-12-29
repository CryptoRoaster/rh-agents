"""The score: up to 100 points that order what deserves attention first.

It is no probability and no expected value, and it never opens a gate. A figure
that is missing earns nothing and is named; a component that does not apply to a
strategy is marked as such and lowers what can be reached, which is always shown
beside the points. `priority` is the share of what could be reached: the one
place where the two are related, and it says so.

Points of one component never come from another component's figure, so the same
fact is not rewarded twice; `overlap` measures whether that worked.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import log, sqrt
from statistics import fmean, mean
from typing import Any, Final

from src.solana.signals import rules
from src.solana.signals.contracts import (
    Provenance,
    SignalCandidate,
    StrategyEvidence,
)
from src.solana.wallets.research import stats

MAX_CASES: Final = 2_000  # the newest earlier cases a decision looks at


@dataclass(frozen=True)
class Closed:
    """One earlier case of a strategy, as it could be known once it had closed."""

    known_at: datetime
    mint: str
    market_class: str
    net: int
    entry_at: datetime
    exit_at: datetime


@dataclass
class Record:
    """The closed primary cases of each strategy, asked by moment.

    A decision uses what had closed by the start of its hour: coarse, causal, and the
    same for every decision of that hour, so repeating one gives the same answer.
    """

    rows: dict[str, list[Closed]] = field(default_factory=dict)
    open: dict[str, list[tuple[datetime, str]]] = field(default_factory=dict)
    _cache: dict[tuple[str, str, datetime], StrategyEvidence] = field(default_factory=dict)

    def add(self, strategy: str, closed: Closed) -> None:
        self.rows.setdefault(strategy, []).append(closed)

    def add_open(self, strategy: str, known_at: datetime, market_class: str) -> None:
        self.open.setdefault(strategy, []).append((known_at, market_class))

    def before(self, strategy: str, market_class: str, moment: datetime) -> StrategyEvidence:
        """Only positions closed before the decision; the same market class if it has
        enough of them, otherwise the whole strategy, which is then said."""
        hour = moment.replace(minute=0, second=0, microsecond=0)
        key = (strategy, market_class, hour)
        if key not in self._cache:
            self._cache[key] = self._compute(strategy, market_class, hour)
        return self._cache[key]

    def _compute(self, strategy: str, market_class: str, hour: datetime) -> StrategyEvidence:
        since = hour - timedelta(days=rules.EVIDENCE_DAYS)
        known = [r for r in self.rows.get(strategy, []) if since <= r.known_at < hour]
        same = [r for r in known if r.market_class == market_class]
        chosen, scope = (same, market_class) if len(same) >= rules.MIN_CASES else (known, "ALL")
        chosen = sorted(chosen, key=lambda r: (r.known_at, r.mint))[-MAX_CASES:]
        unproven = sum(
            1
            for at, cls in self.open.get(strategy, [])
            if since <= at < hour and scope in ("ALL", cls)
        )
        newest = chosen[-1].known_at if chosen else None
        origin = Provenance(
            "Vergleichsfälle derselben Strategie",
            newest or hour,
            newest or hour,
            newest,
            hour,
            "MEASURED" if chosen else "UNKNOWN",
            len(chosen) >= rules.MIN_CASES,
            None if newest is None else int((hour - newest).total_seconds()),
        )
        if not chosen:
            return StrategyEvidence(
                origin, strategy, scope, 0, 0, None, None, None, None, None, unproven
            )
        size = int(rules.PRIMARY["size"])
        positions = [
            stats.Position(
                str(i), r.mint, r.mint, None, r.entry_at, r.exit_at, size,
                r.net, 0, 0, 0, 0, 0, r.net,
            )
            for i, r in enumerate(chosen)
        ]  # fmt: skip
        bounds = stats.interval(positions, f"{strategy}:{scope}:{len(chosen)}")
        wins = [r.net for r in chosen if r.net > 0]
        losses = [r.net for r in chosen if r.net < 0]
        return StrategyEvidence(
            origin,
            strategy,
            scope,
            len(chosen),
            len({r.mint for r in chosen}),
            round(mean(r.net for r in chosen)),
            bounds.get("low"),
            round(sum(wins) / -sum(losses), 3) if losses else None,
            round(mean(wins)) if wins else None,
            round(mean(losses)) if losses else None,
            unproven,
            bounds.get("high"),
        )


# --------------------------------------------------------------------------- parts


def _ramp(value: float, low: float, high: float, points: float) -> float:
    """No points at `low`, all of them at `high`, straight in between."""
    share = (value - low) / (high - low)
    return round(points * max(0.0, min(1.0, share)), 2)


def _part(name: str, value: Any, points: float | None, of: float, formula: str) -> dict[str, Any]:
    return {
        "name": name,
        "value": value,
        "points": 0.0 if points is None else points,
        "of": of,
        "formula": formula,
        "missing": points is None,
    }


def _market(c: SignalCandidate) -> list[dict[str, Any]]:
    m = c.market
    low, high = rules.LIQUIDITY_SCALE
    sol = None if m.liquidity_lamports is None else m.liquidity_lamports / rules.SOL
    liquid = None if sol is None else _ramp(log(max(sol, 1e-9)), log(low), log(high), 7)
    steps = None if m.steps is None else m.steps.active
    aged: float | None = None
    if m.age_seconds is not None:
        aged = 3.0 if m.age_seconds >= rules.DAY else 1.0 if m.age_seconds >= rules.HOUR else 0.0
    return [
        _part("Liquidität in SOL", sol, liquid, 7, f"logarithmisch von {low:.0f} bis {high:.0f}"),
        _part(
            "Aktive 5-Minuten-Intervalle",
            steps,
            None if steps is None else _ramp(steps, 0, 12, 5),
            5,
            "belegt aktive von 12",
        ),
        _part("Token-Alter", m.age_seconds, aged, 3, "3 ab 24 h, 1 ab 1 h"),
    ]


def _wallets(c: SignalCandidate) -> list[dict[str, Any]]:
    if not c.wallets:
        return [_part("Vorgeschichte", None, None, 20, "keine beteiligte Wallet")]
    good = {w.group for w in c.wallets if w.record == "POSITIVE"}
    judged = [w for w in c.wallets if w.known_then and w.prior_closed >= 3]
    share = len(good) / len(c.groups)
    depth = mean(w.prior_closed for w in judged) if judged else None
    robust = sum(1 for w in judged if w.prior_net_without_top > 0) / len(judged) if judged else None
    return [
        _part(
            "Gruppen mit positiver Vorgeschichte",
            round(share, 3) if judged else None,
            _ramp(share, 0, 1, 10) if judged else None,
            10,
            "Anteil, damals schon bekannt",
        ),
        _part(
            "Geschlossene Positionen je Wallet",
            None if depth is None else round(depth, 1),
            None if depth is None else _ramp(depth, 3, 20, 5),
            5,
            "von 3 bis 20",
        ),
        _part(
            "Auch ohne besten Gewinn positiv",
            None if robust is None else round(robust, 3),
            None if robust is None else _ramp(robust, 0, 1, 5),
            5,
            "Anteil der beurteilbaren Wallets",
        ),
    ]


def _consensus(c: SignalCandidate) -> list[dict[str, Any]]:
    count, wallets = len(c.groups), len(c.wallets)
    if not count:
        return [_part("Unabhängige Gruppen", None, None, 15, "keine Käufergruppe")]
    # Without hints a group is only presumed independent: that earns no extra points.
    return [
        _part("Unabhängige Gruppen", count, _ramp(count, 1, 5, 10), 10, "von 1 bis 5"),
        _part(
            "Wallets je Gruppe",
            round(wallets / count, 2),
            _ramp(count / wallets, 0.5, 1, 5),
            5,
            "volle Punkte bei einer Wallet je Gruppe",
        ),
    ]


def _confirmation(c: SignalCandidate) -> list[dict[str, Any]]:
    f = c.features
    ratio, proven = f.get("volume_ratio"), bool(f.get("window_proven"))
    first, second = f.get("buyers_first"), f.get("buyers_second")
    net, volume = f.get("net"), f.get("volume")
    buying = None if not proven or not volume or net is None else net / volume
    growing = None if not proven or first is None or second is None else second - first
    return [
        _part(
            "Volumen gegen die Zeit davor",
            ratio,
            None if ratio is None else _ramp(ratio, 1, 3, 6),
            6,
            "vom 1-fachen bis zum 3-fachen",
        ),
        _part(
            "Käufer in der zweiten Hälfte",
            growing,
            None if growing is None else _ramp(growing, 0, 5, 4),
            4,
            "0 bis 5 mehr als in der ersten",
        ),
        _part(
            "Netto-Kaufanteil",
            None if buying is None else round(buying, 3),
            None if buying is None else _ramp(buying, 0, 0.6, 5),
            5,
            "von 0 bis 60 % des Volumens",
        ),
    ]


def _history(e: StrategyEvidence) -> list[dict[str, Any]]:
    size = int(rules.PRIMARY["size"])
    enough = e.cases >= rules.MIN_CASES
    low = None if not enough or e.low is None else e.low / size
    return [
        _part(
            "Untergrenze des Netto je Einsatz",
            None if low is None else round(low, 4),
            None if low is None else _ramp(low, 0, rules.EFFECT, 12),
            12,
            f"von 0 bis {rules.EFFECT:.0%}; ab {rules.MIN_CASES} früheren Fällen",
        ),
        _part(
            "Verschiedene Token",
            e.tokens if enough else None,
            _ramp(e.tokens, 5, 60, 3) if enough and (e.low or 0) > 0 else 0.0 if enough else None,
            3,
            "von 5 bis 60, nur bei positiver Untergrenze",
        ),
    ]


def _reward(e: StrategyEvidence) -> list[dict[str, Any]]:
    ratio = (
        None
        if e.cases < rules.MIN_CASES or not e.average_win or not e.average_loss
        else e.average_win / -e.average_loss
    )
    factor = e.profit_factor if e.cases >= rules.MIN_CASES else None
    return [
        _part(
            "Gewinn je Verlust",
            None if ratio is None else round(ratio, 2),
            None if ratio is None else _ramp(ratio, 1, 3, 5),
            5,
            "mittlerer Gewinn durch mittleren Verlust, von 1 bis 3",
        ),
        _part(
            "Profit-Faktor",
            factor,
            None if factor is None else _ramp(factor, 1, 2, 5),
            5,
            "von 1 bis 2",
        ),
    ]


def _execution(c: SignalCandidate) -> list[dict[str, Any]]:
    e = c.execution
    cost = None if e.round_trip_cost is None else e.round_trip_cost / e.size
    return [
        _part(
            "Kosten für Kauf und Verkauf",
            None if cost is None else round(cost, 4),
            None if cost is None else 6 - _ramp(cost, 0.02, 0.10, 6),
            6,
            "volle Punkte bis 2 %, keine ab 10 % des Einsatzes",
        ),
        _part(
            "Preiswirkung der Position",
            e.impact,
            None if e.impact is None else 4 - _ramp(e.impact, 0.005, rules.MAX_IMPACT, 4),
            4,
            "volle Punkte bis 0,5 %, keine ab 5 %",
        ),
    ]


SOURCES: Final[dict[str, str]] = {
    "market": "wi_trades, wi_market_watches",
    "wallets": "wi_trades, geschlossene Positionen vor dem Signal",
    "consensus": "wi_trades, wi_relation_hints",
    "confirmation": "wi_trades im Signalfenster",
    "history": "frühere Fälle derselben Strategie",
    "reward": "frühere Fälle derselben Strategie",
    "execution": "Reserven des Auslösers, Kostenmodell",
}


def score(c: SignalCandidate, e: StrategyEvidence, decided_at: datetime) -> dict[str, Any]:
    c.known_by(decided_at)
    e.known_by(decided_at)
    parts = {
        "market": _market(c),
        "wallets": _wallets(c),
        "consensus": _consensus(c),
        "confirmation": _confirmation(c),
        "history": _history(e),
        "reward": _reward(e),
        "execution": _execution(c),
    }
    skipped = rules.NOT_APPLICABLE.get(c.strategy, ())
    components = []
    for key, maximum in rules.WEIGHTS.items():
        own = [] if key in skipped else parts[key]
        points = round(sum(p["points"] for p in own), 1)
        at = e.provenance.event_at if key in ("history", "reward") else c.signal_at
        components.append(
            {
                "key": key,
                "name": rules.COMPONENTS[key],
                "applies": key not in skipped,
                "points": points,
                "of": maximum,
                "parts": own,
                "missing": [p["name"] for p in own if p["missing"]],
                "uncertain": round(sum(p["of"] for p in own if p["missing"]), 1),
                "at": at,
                "source": SOURCES[key],
            }
        )
    total = round(sum(k["points"] for k in components), 1)
    possible = sum(k["of"] for k in components if k["applies"])
    return {
        "score": total,
        "possible": possible,
        "priority": round(100 * total / possible, 1),
        "missing_points": round(sum(k["uncertain"] for k in components), 1),
        "components": components,
    }


# ------------------------------------------------------------------- does it say anything


def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and values[order[end + 1]] == values[order[start]]:
            end += 1
        for i in range(start, end + 1):
            ranks[order[i]] = (start + end) / 2
        start = end + 1
    return ranks


def correlation(left: Sequence[float], right: Sequence[float]) -> float | None:
    """Spearman's rank correlation; None without variation on both sides."""
    if len(left) < rules.MIN_CASES:
        return None
    a, b = _ranks(left), _ranks(right)
    ma, mb = fmean(a), fmean(b)
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va == 0 or vb == 0:
        return None
    shared = sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True))
    return round(shared / sqrt(va * vb), 3)


def ablation(rows: Sequence[tuple[Mapping[str, float], int]]) -> dict[str, Any]:
    """How the order by score relates to the later result, with each component left out.

    `rows` holds the points per component and the net of one priced case. `gain` is
    what a component adds to the rank correlation; `overlap` names pairs that say
    nearly the same (0.7 and more), which would reward one fact twice.
    """
    nets = [float(net) for _, net in rows]
    keys = list(rules.WEIGHTS)
    full = correlation([sum(p.get(k, 0) for k in keys) for p, _ in rows], nets)
    components: dict[str, Any] = {}
    for key in keys:
        without = correlation([sum(p.get(k, 0) for k in keys if k != key) for p, _ in rows], nets)
        alone = correlation([p.get(key, 0.0) for p, _ in rows], nets)
        gain = None if full is None or without is None else round(full - without, 3)
        components[key] = {"alone": alone, "without": without, "gain": gain}
    overlap = []
    for i, a in enumerate(keys):
        for b in keys[i + 1 :]:
            value = correlation([p.get(a, 0.0) for p, _ in rows], [p.get(b, 0.0) for p, _ in rows])
            if value is not None:
                overlap.append({"pair": [a, b], "correlation": value, "double": abs(value) >= 0.7})
    return {"cases": len(rows), "score": full, "components": components, "overlap": overlap}
