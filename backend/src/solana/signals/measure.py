"""What one market looked like at one trade: figures, phase and triggers. Pure.

Everything here reads trades up to and including the trigger, wallet records
closed before it, readings known at it and relation hints seen by then. The
state a decision knows is the reserve the trigger itself reports; the stricter
`Evidence.state_at`, which needs a later trade as its proof, belongs to outcomes.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from src.solana.signals import rules
from src.solana.signals.contracts import Tally
from src.solana.wallets.analytics.market import CurveState, MarketTrade
from src.solana.wallets.exits.evidence import Evidence
from src.solana.wallets.research.engine import Groups, View, is_market
from src.solana.wallets.research.history import WalletHistory
from src.solana.wallets.research.tape import Tape

OTHER_KINDS: Final = ("CREATOR_SELF_TRADE",)  # hints that join no two wallets


@dataclass(frozen=True)
class Hint:
    kind: str
    members: tuple[str, ...]
    seen_at: datetime


@dataclass
class Subject:
    """One market with everything recorded about it, prepared once."""

    evidence: Evidence
    histories: Mapping[str, WalletHistory]
    hints: Sequence[Hint] = ()
    known: Mapping[tuple[str, int], datetime] = field(default_factory=dict)
    times: Sequence[tuple[datetime, datetime]] = ()  # every trade of any venue, when known
    launched_at: datetime | None = None
    launch_basis: str | None = None
    first_seen_at: datetime | None = None
    pool: str | None = None
    migrated_at: datetime | None = None
    creator_known_at: datetime | None = None  # None: as old as the market
    launch_known_at: datetime | None = None

    def __post_init__(self) -> None:
        self.view = View(self.tape)
        self._trades = sorted((at.timestamp(), known) for at, known in self.times)

    @property
    def tape(self) -> Tape:
        return self.evidence.tape

    def known_at(self, trade: MarketTrade) -> datetime:
        return self.known.get((trade.signature, trade.event_index), trade.at)

    def groups_at(self, moment: datetime, extra: Iterable[Sequence[str]] = ()) -> Groups:
        """Presumed groups by the hints that had been found by `moment`."""
        found = [h.members for h in self.hints if h.seen_at <= moment and h.kind not in OTHER_KINDS]
        return Groups([*found, *extra])

    def state(self, index: int) -> CurveState | None:
        """The reserves the trigger reports, with the fee tier seen up to it."""
        trade, tier = self.tape.trades[index], self.tape._fee_tier(index)
        if tier is None or trade.vq <= 0 or trade.vt <= 0:
            return None
        return CurveState(trade.vq, trade.vt, trade.rq, trade.rt, *tier, "TRIGGER")

    # -- intervals --------------------------------------------------------------------

    def _stamps(self, known_by: datetime) -> list[float]:
        return [at for at, known in self._trades if known <= known_by]

    def tally(self, moment: datetime, seconds: int, count: int, known_by: datetime) -> Tally:
        """Active intervals of `seconds` among the last `count` completed ones. An
        interval without a trade is inactive only if it was observed throughout."""
        stamp = moment.timestamp()
        stamps = self._stamps(known_by)
        end = stamp - stamp % seconds
        watched = [
            (w.start.timestamp(), min(w.end.timestamp(), stamp))
            for w in [*self.evidence.watches, *self.evidence.intervals]
            if w.start <= moment
        ]
        active = unknown = 0
        for number in range(1, count + 1):
            lo, hi = end - number * seconds, end - (number - 1) * seconds
            if bisect_left(stamps, hi) > bisect_left(stamps, lo):
                active += 1
            elif self.launched_at is not None and hi <= self.launched_at.timestamp():
                continue
            elif not any(a <= lo and hi <= b for a, b in watched):
                unknown += 1
        return Tally(active, unknown, count)

    def recent(self, moment: datetime, seconds: int, known_by: datetime) -> int:
        stamp, stamps = moment.timestamp(), self._stamps(known_by)
        return bisect_right(stamps, stamp) - bisect_right(stamps, stamp - seconds)

    def age(
        self, moment: datetime, known_by: datetime | None = None
    ) -> tuple[int | None, str | None]:
        """The proven age, from what was here by `known_by`. First seen here is only a
        lower bound and says so."""
        by = known_by or moment
        here = self.launch_known_at is None or self.launch_known_at <= by
        if self.launched_at is not None and self.launched_at <= moment and here:
            return int((moment - self.launched_at).total_seconds()), self.launch_basis
        seen = self.first_seen_at
        if seen is not None and self._trades:  # only what had been recorded by then was seen
            stamps = self._stamps(by)
            seen = max(seen, datetime.fromtimestamp(stamps[0], UTC)) if stamps else None
        if seen is not None and seen <= moment:
            return int((moment - seen).total_seconds()), "AT_LEAST"
        return None, None

    def creator_at(self, moment: datetime) -> str | None:
        """The creator, if it was known here by then."""
        late = self.creator_known_at is not None and self.creator_known_at > moment
        return None if late else self.tape.creator

    def creator_sold(self, index: int, known_by: datetime) -> bool | None:
        creator = self.creator_at(known_by)
        if creator is None:
            return None
        return any(
            t.side == "SELL" and t.wallet == creator and self.known_at(t) <= known_by
            for t in self.tape.trades[: index + 1]
        )


# --------------------------------------------------------------------------- figures


def window(subject: Subject, index: int, seconds: int) -> dict[str, Any]:
    """The last `seconds` up to a trade: flow, prices, halves, buyers."""
    view, trades = subject.view, subject.tape.trades
    lo = view.since(index, seconds)
    half = view.since(index, seconds / 2)
    flow = view.flow(lo, index)
    first, second = view.flow(lo, half - 1), view.flow(half, index)
    prices = view.price[lo : index + 1]
    before = lo - 1 if lo > 0 else lo
    low, high = min(prices), max(prices)
    both = set(flow["buyers"]) & flow["sellers"]
    everyone = set(flow["buyers"]) | flow["sellers"]
    volume = flow["bought"] + flow["sold"]
    return {
        "seconds": seconds,
        "from": lo,
        "trades": index - lo + 1,
        "proven": view.proven(index, seconds),
        "net": flow["net"],
        "bought": flow["bought"],
        "sold": flow["sold"],
        "volume": volume,
        "buyers": len(flow["buyers"]),
        "buyers_first": len(first["buyers"]),
        "buyers_second": len(second["buyers"]),
        "volume_first": first["bought"] + first["sold"],
        "volume_second": second["bought"] + second["sold"],
        "net_first": first["net"],
        "net_second": second["net"],
        "change": prices[-1] / view.price[before] - 1 if view.price[before] else None,
        "range": high / low - 1 if low > 0 else None,
        "from_high": prices[-1] / high - 1 if high else None,
        "liquidity_change": (
            trades[index].rq / trades[before].rq - 1 if trades[before].rq > 0 else None
        ),
        "top_buyer_share": (
            round(max(flow["buyers"].values()) / flow["bought"], 4) if flow["bought"] else None
        ),
        "round_trip_share": round(len(both) / len(everyone), 4) if everyone else None,
        "creator_sold": any(
            t.side == "SELL" and t.wallet == subject.tape.creator for t in trades[lo : index + 1]
        )
        if subject.tape.creator is not None
        else None,
    }


def volume_ratio(subject: Subject, index: int, seconds: int, reference: int) -> float | None:
    """Volume of the window over the mean of equally long parts of the time before it.
    None unless the recording proves both spans: a gap would look like growth."""
    view = subject.view
    if not view.proven(index, seconds + reference):
        return None
    lo, start = view.since(index, seconds), view.since(index, seconds + reference)
    now, before = view.flow(lo, index), view.flow(start, lo - 1)
    earlier = float(before["bought"] + before["sold"]) * seconds / reference
    if earlier <= 0:
        return None  # silence before: growth from nothing has no ratio
    return round(float(now["bought"] + now["sold"]) / earlier, 3)


def phase(subject: Subject, index: int) -> dict[str, Any]:
    """The market phase and its flags, only where the window is fully recorded."""
    p = rules.PHASE
    view = subject.view
    facts = window(subject, index, p["window"])
    quiet = None
    if index > 0:
        lo = facts["from"]
        if lo > 0 and subject.tape.proven_since(index) <= lo - 1:
            quiet = view.stamp[lo] - view.stamp[lo - 1]
    if not facts["proven"] or facts["trades"] < p["min_trades"] or facts["change"] is None:
        reason = "WINDOW_NOT_PROVEN" if not facts["proven"] else "TOO_FEW_TRADES"
        return {"phase": "UNKNOWN", "flags": [], "reason": reason, "facts": facts}
    change, spread = facts["change"], facts["range"]
    flags = []
    if spread >= p["high_volatility"]:
        flags.append("HIGH_VOLATILITY")
    if spread <= p["low_volatility"]:
        flags.append("LOW_VOLATILITY")
    moved = facts["liquidity_change"]
    if moved is not None and moved >= p["liquidity"]:
        flags.append("LIQUIDITY_RISING")
    if moved is not None and moved <= -p["liquidity"]:
        flags.append("LIQUIDITY_FALLING")
    prices = view.price[facts["from"] : index + 1]
    base = view.price[max(facts["from"] - 1, 0)]
    calm = view.price[facts["from"] : view.since(index, p["breakout_gap"])]
    peak = max(prices)
    shallow, deep = p["pullback"]
    name = "UNKNOWN"
    if quiet is not None and quiet >= p["quiet"]:
        name = "REVIVAL"
    elif (
        len(calm) >= 3
        and max(calm) <= min(calm) * (1 + p["breakout_range"])
        and prices[-1] >= max(calm) * (1 + p["breakout"])
    ):
        name = "BREAKOUT"
    elif (
        base
        and peak >= base * (1 + p["pullback_rise"])
        and shallow <= 1 - prices[-1] / peak <= deep
        and prices[-1] > base
    ):
        name = "PULLBACK"
    elif change >= p["trend"]:
        name = "UPTREND"
    elif change <= -p["trend"]:
        name = "DOWNTREND"
    elif spread <= p["sideways_range"]:
        name = "SIDEWAYS"
    mixed = "MIXED" if name == "UNKNOWN" else None
    return {"phase": name, "flags": flags, "reason": mixed, "facts": facts}


def market_class(
    age: int | None, basis: str | None, migrated: bool, classes: Mapping[str, Any]
) -> str:
    """The market group. The finer classes come from the Market Intelligence alone."""
    if migrated:
        return "MIGRATED"
    if age is None:
        return "UNKNOWN"
    if age >= rules.DAY:
        for key in ("ESTABLISHED", "PERSISTENT", "OLDER_LIQUID"):
            if classes.get(key) is True:
                return key
        return "OLDER"
    if basis == "AT_LEAST":
        return "UNKNOWN"  # seen for less than a day: how old it is stays open
    return "NEW" if age < rules.HOUR else "YOUNG"


# --------------------------------------------------------------------------- triggers


@dataclass(frozen=True)
class Trigger:
    strategy: str
    index: int
    voices: Mapping[str, Sequence[MarketTrade]]
    dependence: tuple[str, ...]
    facts: Mapping[str, Any]
    lead: str | None = None
    origin: str | None = None  # the research signal it stands for


def voices(
    subject: Subject, index: int, seconds: int, groups: Groups
) -> tuple[dict[str, list[MarketTrade]], tuple[str, ...]]:
    lo = subject.view.since(index, seconds)
    found, reasons = groups.voices(subject.tape.trades[lo : index + 1], subject.tape.creator)
    return found, tuple(reasons)


def consensus(
    subject: Subject,
    needed: int,
    seconds: int,
    groups: Groups,
    ignore: frozenset[str] = frozenset(),
    *,
    naive: bool = False,
) -> list[int]:
    """The trades at which `needed` groups had bought within `seconds` (exploratory
    grid of strategy B), at most one per window."""
    trades = subject.tape.trades
    found: list[int] = []
    last: datetime | None = None
    inside: Counter[str] = Counter()
    lo = 0
    for index, trade in enumerate(trades):
        buys = trade.side == "BUY" and trade.wallet not in ignore
        if buys:
            inside[trade.wallet] += 1
        while subject.view.stamp[lo] <= subject.view.stamp[index] - seconds:
            old = trades[lo]
            if old.side == "BUY" and old.wallet not in ignore:
                inside[old.wallet] -= 1
                if not inside[old.wallet]:
                    del inside[old.wallet]
            lo += 1
        if not buys or not is_market(trade) or len(inside) < needed:
            continue
        if last is not None and trade.at - last < timedelta(seconds=seconds):
            continue
        if naive:
            count = len(inside)
        else:
            window_ = [t for t in trades[lo : index + 1] if t.wallet not in ignore]
            count = len(groups.voices(window_, subject.tape.creator)[0])
        if count >= needed:
            last = trade.at
            found.append(index)
    return found


def confirmed_consensus(subject: Subject) -> list[Trigger]:
    """Strategy D's trigger: the consensus alone. Everything that confirms or
    refuses it is judged afterwards, so a refused one stays visible."""
    p = rules.D
    found: list[Trigger] = []
    last: datetime | None = None
    for index, trade in enumerate(subject.tape.trades):
        if trade.side != "BUY" or not is_market(trade):
            continue
        if last is not None and trade.at - last < timedelta(seconds=p["spacing"]):
            continue
        if index - subject.view.since(index, p["window"]) + 1 < p["min_groups"]:
            continue
        heard, why = voices(subject, index, p["window"], subject.groups_at(trade.at))
        if len(heard) < p["min_groups"]:
            continue
        last = trade.at
        found.append(Trigger("D", index, heard, why, window(subject, index, p["window"])))
    return found


def accumulates(facts: Mapping[str, Any], heard: Mapping[str, Sequence[MarketTrade]]) -> bool:
    """Strategy E's pattern in one window, from the window alone."""
    p = rules.E
    low, high = p["change"]
    if not facts["proven"] or facts["change"] is None or facts["range"] is None:
        return False
    return bool(
        len(heard) >= p["min_groups"]
        and sum(1 for own in heard.values() if len(own) >= 2) >= p["min_repeat_groups"]
        and facts["net"] >= p["min_net"]
        and facts["net_first"] > 0
        and facts["net_second"] > 0
        and facts["range"] <= p["max_range"]
        and low <= facts["change"] <= high
        and facts["buyers_second"] > facts["buyers_first"]
        and facts["volume_second"] >= p["min_volume_growth"] * facts["volume_first"]
        and (facts["top_buyer_share"] or 1) <= p["max_buyer_share"]
        and (facts["liquidity_change"] is not None)
        and facts["liquidity_change"] >= p["liquidity_floor"] - 1
    )


def accumulation(subject: Subject, seconds: int = int(rules.E["window"])) -> list[Trigger]:
    """Every accumulation, whatever the price did afterwards."""
    found: list[Trigger] = []
    last: datetime | None = None
    for index, trade in enumerate(subject.tape.trades):
        if trade.side != "BUY" or not is_market(trade):
            continue
        if last is not None and trade.at - last < timedelta(seconds=seconds):
            continue
        if not subject.view.proven(index, seconds):
            continue
        facts = window(subject, index, seconds)
        if facts["net"] < rules.E["min_net"]:
            continue
        heard, why = voices(subject, index, seconds, subject.groups_at(trade.at))
        if accumulates(facts, heard):
            last = trade.at
            found.append(Trigger("E", index, heard, why, facts))
    return found
