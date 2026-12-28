"""The signals of one market and their hypothetical outcomes. Pure functions.

Every decision at a moment t reads only trades at or before t, wallet records
closed before t and security readings known at t. Everything after t is
outcome: the proven curve state at t + delay (the entry), the exits and the
price path. Failures count like successes: a rule fires wherever its condition
holds in any observed market, not only where a wallet later did well.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.wallets.analytics.market import AMM_KIND, CurveState, MarketTrade
from src.solana.wallets.performance import Position
from src.solana.wallets.research import costs, rules
from src.solana.wallets.research.history import WalletHistory, utc
from src.solana.wallets.research.tape import Tape

SECOND: Final = timedelta(seconds=1)


@dataclass
class Signal:
    variant: str
    index: int
    trade: MarketTrade
    lead: str | None
    wallets: list[dict[str, Any]]
    cohort: str
    features: dict[str, Any]
    pattern: str | None = None
    position: Position | None = None
    known_then: bool = True
    after: dict[str, Any] = field(default_factory=dict)


def is_market(trade: MarketTrade) -> bool:
    return trade.source_key.startswith(rules.SIGNAL_SOURCES)


# --------------------------------------------------------------------------- features


class View:
    """Trailing-window figures of one market at the moment of one trade."""

    def __init__(self, tape: Tape) -> None:
        self.tape = tape
        self.trades = tape.trades
        self.price = [t.vq / t.vt if t.vt else 0.0 for t in tape.trades]
        self.stamp = [t.at.timestamp() for t in tape.trades]
        self.first_recoveries = self._first_recoveries()

    def since(self, index: int, seconds: float) -> int:
        """First index inside (t - seconds, t]."""
        edge = self.stamp[index] - seconds
        lo = index
        while lo > 0 and self.stamp[lo - 1] > edge:
            lo -= 1
        return lo

    def proven(self, index: int, seconds: float) -> bool:
        """Every trade of the last `seconds` is recorded (unbroken chain)."""
        before = self.since(index, seconds) - 1
        start = self.tape.proven_since(index)
        if before >= 0:
            return start <= before
        return start == 0 and self.tape._starts_initial

    def flow(self, lo: int, hi: int) -> dict[str, Any]:
        """Flow of trades lo..hi (inclusive)."""
        bought = sold = buys = sells = 0
        by_buyer: dict[str, int] = {}
        sellers: set[str] = set()
        for trade in self.trades[lo : hi + 1]:
            if trade.side == "BUY":
                buys += 1
                bought += trade.quote_amount
                by_buyer[trade.wallet] = by_buyer.get(trade.wallet, 0) + trade.quote_amount
            else:
                sells += 1
                sold += trade.quote_amount
                sellers.add(trade.wallet)
        return {
            "buys": buys,
            "sells": sells,
            "bought": bought,
            "sold": sold,
            "net": bought - sold,
            "buyers": by_buyer,
            "sellers": sellers,
        }

    def _first_recoveries(self) -> set[int]:
        """C2: per unbroken chain the trade at which the first dip was half
        recovered with positive net inflow. Later recoveries do not count."""
        p = rules.PATTERNS["C2"]
        found: set[int] = set()
        start = -1
        peak = low = 0.0
        dipped = done = False
        for i, price in enumerate(self.price):
            if self.tape.proven_since(i) != start:
                start, peak, low, dipped, done = (
                    self.tape.proven_since(i),
                    price,
                    price,
                    False,
                    False,
                )
            if done:
                continue
            if not dipped:
                peak = max(peak, price)
                if price <= peak * (1 - p["min_dip"]):
                    dipped, low = True, price
                continue
            low = min(low, price)
            if low < peak * (1 - p["max_dip"]):
                done = True
            elif price >= low + p["recovered"] * (peak - low):
                done = True
                if self.flow(self.since(i, p["window"]), i)["net"] > 0:
                    found.add(i)
        return found

    def creator_sold(self, index: int) -> bool:
        creator = self.tape.creator
        return creator is not None and any(
            t.side == "SELL" and t.wallet == creator for t in self.trades[: index + 1]
        )

    def features(self, index: int) -> dict[str, Any]:
        trade = self.trades[index]
        lo, before = self.since(index, 60), self.since(index, 120)
        now, earlier = self.flow(lo, index), self.flow(before, lo - 1)
        seen = {t.wallet for t in self.trades[:lo] if t.side == "BUY"}
        buyers = now["buyers"]
        high = max(self.price[: index + 1])
        base = self.price[lo - 1] if lo > 0 else self.price[lo]
        old_liquidity = self.trades[lo - 1].rq if lo > 0 else None
        age = None
        if self.tape.launched_at is not None:
            age = int((trade.at - utc(self.tape.launched_at)).total_seconds())
        window = self.price[lo : index + 1]
        return {
            "price": self.price[index],
            "age_seconds": age,
            "liquidity": trade.rq,
            "liquidity_change_60": None if old_liquidity is None else trade.rq - old_liquidity,
            "return_60": self.price[index] / base - 1 if base else None,
            "range_60": max(window) / min(window) - 1 if min(window) > 0 else None,
            "from_high": self.price[index] / high - 1 if high else None,
            "buys_60": now["buys"],
            "sells_60": now["sells"],
            "bought_60": now["bought"],
            "sold_60": now["sold"],
            "net_60": now["net"],
            "net_60_before": earlier["net"],
            "buyers_60": len(buyers),
            "buyers_60_before": len(earlier["buyers"]),
            "new_buyers_60": sum(1 for w in buyers if w not in seen),
            "returning_buyers_60": sum(1 for w in buyers if w in seen),
            "top_buyer_share": (
                round(max(buyers.values()) / now["bought"], 4) if now["bought"] else None
            ),
            "creator_sold": self.creator_sold(index),
            "window_proven": self.proven(index, 60),
        }


# --------------------------------------------------------------------------- patterns


def _c1(v: View, i: int) -> bool:
    p = rules.PATTERNS["C1"]
    if not v.proven(i, p["window"]):
        return False
    lo = v.since(i, p["window"])
    start = lo - 1
    if start < 0 or v.trades[start].rq <= 0:
        return False
    if v.trades[i].rq < v.trades[start].rq * (1 + p["min_gain"]):
        return False
    levels = [v.trades[start].rq]
    quarter = p["window"] / 4
    for step in range(1, 5):
        edge = v.stamp[i] - p["window"] + quarter * step
        last = start
        for j in range(lo, i + 1):
            if v.stamp[j] <= edge:
                last = j
        levels.append(v.trades[last].rq)
    if sum(1 for a, b in zip(levels, levels[1:], strict=False) if b >= a) < 3:
        return False
    peak, worst = v.price[start], 0.0
    for price in v.price[lo : i + 1]:
        peak = max(peak, price)
        worst = max(worst, 1 - price / peak)
    return bool(worst <= p["max_drawdown"])


def _c2(v: View, i: int) -> bool:
    return i in v.first_recoveries


def _c3(v: View, i: int) -> bool:
    p = rules.PATTERNS["C3"]
    if not v.proven(i, 2 * p["window"]):
        return False
    lo = v.since(i, p["window"])
    now, before = v.flow(lo, i), v.flow(v.since(i, 2 * p["window"]), lo - 1)
    buyers = now["buyers"]
    return bool(
        len(buyers) >= p["min_buyers"]
        and len(buyers) > len(before["buyers"])
        and max(buyers.values()) <= p["max_share"] * now["bought"]
    )


def _c4(v: View, i: int) -> bool:
    p = rules.PATTERNS["C4"]
    if not v.proven(i, p["window"]):
        return False
    lo, hi = v.since(i, p["window"]), v.since(i, p["gap"]) - 1
    if hi - lo + 1 < p["min_trades"]:
        return False
    window = v.price[lo : hi + 1]
    return bool(
        max(window) <= min(window) * (1 + p["max_range"])
        and v.price[i] >= max(window) * (1 + p["min_break"])
        and v.trades[i].side == "BUY"
    )


def _c5(v: View, i: int) -> bool:
    p = rules.PATTERNS["C5"]
    if not v.proven(i, p["window"]):
        return False
    lo, half = v.since(i, p["window"]), v.since(i, p["window"] / 2)
    whole = v.flow(lo, i)
    return bool(
        whole["buys"] >= p["min_buys"]
        and whole["net"] >= p["min_inflow"]
        and whole["sold"] <= p["max_sell_ratio"] * whole["bought"]
        and v.flow(lo, half - 1)["net"] > 0
        and v.flow(half, i)["net"] > 0
    )


def _c6(v: View, i: int) -> bool:
    p = rules.PATTERNS["C6"]
    lo = v.since(i, p["window"])
    if lo == 0 or v.tape.proven_since(i) > lo - 1:
        return False
    if v.stamp[lo] - v.stamp[lo - 1] < p["quiet"]:
        return False
    now = v.flow(lo, i)
    return bool(now["buys"] >= p["min_buys"] and len(now["buyers"]) >= p["min_buyers"])


CHECKS: Final = {"C1": _c1, "C2": _c2, "C3": _c3, "C4": _c4, "C5": _c5, "C6": _c6}


def _momentum(v: View, i: int) -> bool:
    if not v.proven(i, rules.MOMENTUM_WINDOW):
        return False
    lo = v.since(i, rules.MOMENTUM_WINDOW)
    base = v.price[lo - 1] if lo > 0 else v.price[lo]
    now = v.flow(lo, i)
    return bool(
        base
        and v.price[i] >= base * (1 + rules.MOMENTUM_MIN_GAIN)
        and now["buys"] >= rules.MOMENTUM_MIN_BUYS
        and now["net"] > 0
    )


# --------------------------------------------------------------------------- independence


class Groups:
    """Which wallets are presumed to belong together (hints). No hint is no proof
    of independence: the count is an upper bound of the independent voices."""

    def __init__(self, hints: Iterable[Sequence[str]] = ()) -> None:
        self.parent: dict[str, str] = {}
        self.hinted: set[str] = set()
        for members in hints:
            first = members[0] if members else None
            for member in members:
                self.hinted.add(member)
                if first is not None:
                    self.join(first, member)

    def find(self, wallet: str) -> str:
        root = wallet
        while self.parent.get(root, root) != root:
            root = self.parent[root]
        return root

    def join(self, a: str, b: str) -> None:
        one, two = self.find(a), self.find(b)
        if one != two:
            self.parent[max(one, two)] = min(one, two)

    def voices(
        self, trades: Sequence[MarketTrade], creator: str | None
    ) -> tuple[dict[str, list[MarketTrade]], list[str]]:
        """Buyers of the window, one entry per presumed independent voice, and
        the reasons two or more wallets were taken as one."""
        local = Groups()
        local.parent = dict(self.parent)
        reasons: list[str] = []
        by_slot: dict[int, str] = {}
        buyers = [t for t in trades if t.side == "BUY" and t.wallet != creator]
        if any(t.side == "BUY" and t.wallet == creator for t in trades):
            reasons.append("CREATOR_NOT_COUNTED")
        for trade in buyers:
            other = by_slot.setdefault(trade.slot, trade.wallet)
            if other != trade.wallet and local.find(other) != local.find(trade.wallet):
                local.join(other, trade.wallet)
                reasons.append("SAME_SLOT")
        found: dict[str, list[MarketTrade]] = {}
        for trade in buyers:
            found.setdefault(local.find(trade.wallet), []).append(trade)
        if len({t.wallet for t in buyers if t.wallet in self.hinted}) > 1:
            reasons.append("RELATION_HINT")
        return found, sorted(set(reasons))


# --------------------------------------------------------------------------- outcomes


def _leg(state: CurveState, numerator: int, denominator: int) -> list[Any]:
    return [numerator, denominator, costs.pack(state)]


def _own_exit(
    tape: Tape, view: View, code: str, entry_at: datetime, entry: CurveState, delay: int
) -> dict[str, Any]:
    """The legs of one predefined exit rule, or why it cannot be priced."""

    def sell(moments: Sequence[tuple[int, int, datetime]], why: str) -> dict[str, Any]:
        legs = []
        for numerator, denominator, moment in moments:
            state, reason = tape.state_at(moment)
            if state is None:
                return {"s": f"EXIT_{reason}"}
            legs.append(_leg(state, numerator, denominator))
        return {
            "s": "PRICED",
            "l": legs,
            "h": int((moments[-1][2] - entry_at).total_seconds()),
            "w": why,
        }

    if code.startswith("T") and code[1:].isdigit():
        return sell([(1, 1, entry_at + timedelta(seconds=int(code[1:])))], "TIME")
    end = entry_at + timedelta(seconds=rules.MAX_HOLD)
    react = timedelta(seconds=delay)
    start = tape.index_at(entry_at) + 1
    base = entry.vq / entry.vt
    later = [
        (t, view.price[start + k] / base - 1)
        for k, t in enumerate(tape.trades[start:])
        if t.at <= end
    ]

    def reached(moment: datetime) -> bool:
        return tape.window_proven(entry_at, moment)

    if code == "FADE":
        last_buy = entry_at
        for trade, _ in later:
            if trade.side != "BUY":
                continue
            if trade.at - last_buy >= timedelta(seconds=rules.FADE_SECONDS):
                break
            last_buy = trade.at
        trigger = min(last_buy + timedelta(seconds=rules.FADE_SECONDS), end)
        if not reached(trigger):
            return {"s": "EXIT_PATH_NOT_PROVEN"}
        if trigger == end:
            return sell([(1, 1, end)], "TIME")
        return sell([(1, 1, min(trigger + react, end))], "FADE")
    if code == "CREATOR":
        for trade, _ in later:
            if trade.side == "SELL" and tape.creator is not None and trade.wallet == tape.creator:
                if not reached(trade.at):
                    return {"s": "EXIT_PATH_NOT_PROVEN"}
                return sell([(1, 1, min(trade.at + react, end))], "CREATOR_SALE")
    peak = 0.0
    half: datetime | None = None
    if code in ("RISK", "TRAIL", "STAGED"):
        for trade, change in later:
            peak = max(peak, change)
            hit = None
            if code == "TRAIL":
                hit = "TRAIL" if (1 + change) <= (1 + peak) * (1 - rules.TRAILING) else None
            elif change <= -rules.STOP_LOSS:
                hit = "STOP"
            elif change >= rules.TAKE_PROFIT:
                if code == "RISK":
                    hit = "PROFIT"
                elif half is None:
                    half = min(trade.at + react, end)
            if hit is None:
                continue
            if not reached(trade.at):
                return {"s": "EXIT_PATH_NOT_PROVEN"}
            out = min(trade.at + react, end)
            if half is not None:
                return sell([(1, 2, half), (1, 1, max(out, half))], hit)
            return sell([(1, 1, out)], hit)
    if not reached(end):
        return {"s": "EXIT_PATH_NOT_PROVEN"}
    if half is not None:
        return sell([(1, 2, half), (1, 1, end)], "TIME")
    return sell([(1, 1, end)], "TIME")


def _wallet_exit(tape: Tape, position: Position, entry_at: datetime, delay: int) -> dict[str, Any]:
    if any(e.curve_kind == AMM_KIND for e in position.events):
        return {"s": "UNSUPPORTED_MARKET"}
    if position.status != "CLOSED":
        return {"s": "WALLET_STILL_HOLDS" if position.status == "OPEN" else "WALLET_EXIT_UNKNOWN"}
    events = sorted(position.events, key=lambda e: (utc(e.at), e.slot, e.event_index))
    sells = [e for e in events if e.side == "SELL"]
    held = 0
    legs: list[list[Any]] = []
    last = entry_at
    for event in events:
        if event.side == "BUY":
            held += event.tokens
            continue
        moment = utc(event.at) + timedelta(seconds=delay)
        share = (1, 1) if event is sells[-1] else (event.tokens, max(held, event.tokens))
        held = max(held - event.tokens, 0)
        state, why = tape.state_at(moment)
        if state is None:
            return {"s": f"EXIT_{why}"}
        legs.append(_leg(state, *share))
        last = moment
    return {
        "s": "PRICED",
        "l": legs,
        "h": int((last - entry_at).total_seconds()),
        "w": "WALLET",
    }


def _path(tape: Tape, view: View, entry_at: datetime, entry: CurveState) -> dict[str, Any]:
    """MFE and MAE of the mid price after the entry (hindsight: analysis only)."""
    base = entry.vq / entry.vt
    end = entry_at + timedelta(seconds=rules.PATH_SECONDS)
    best = worst = 0.0
    best_at = worst_at = 0
    marks: dict[str, float] = {}
    index = tape.index_at(entry_at)
    for k in range(index + 1, len(tape.trades)):
        trade = tape.trades[k]
        if trade.at > end or tape.proven_since(k) > max(index, 0):
            break
        change = view.price[k] / base - 1
        seconds = int((trade.at - entry_at).total_seconds())
        if change > best:
            best, best_at = change, seconds
        if change < worst:
            worst, worst_at = change, seconds
    for seconds in (15, 30, 60, 120, 300):
        state, _ = tape.state_at(entry_at + timedelta(seconds=seconds))
        if state is not None:
            marks[str(seconds)] = round(state.vq / state.vt / base - 1, 5)
    return {
        "mfe": round(best, 5),
        "mae": round(worst, 5),
        "mfe_at": best_at,
        "mae_at": worst_at,
        "complete": tape.window_proven(entry_at, end),
        "marks": marks,
    }


def outcomes(
    tape: Tape, view: View, signal_at: datetime, position: Position | None, exits: Sequence[str]
) -> dict[str, Any]:
    entries: dict[str, Any] = {}
    found: dict[str, dict[str, Any]] = {code: {} for code in exits}
    paths: dict[str, Any] = {}
    for delay in rules.DELAYS:
        key = str(delay)
        entry_at = signal_at + timedelta(seconds=delay)
        state, why = tape.state_at(entry_at)
        if state is None:
            entries[key] = {"s": f"ENTRY_{why}"}
            continue
        entries[key] = {"s": "PROVEN", "st": costs.pack(state), "b": state.basis}
        paths[key] = _path(tape, view, entry_at, state)
        for code in exits:
            if code == "WALLET":
                if position is not None:
                    found[code][key] = _wallet_exit(tape, position, entry_at, delay)
            else:
                found[code][key] = _own_exit(tape, view, code, entry_at, state, delay)
    return {"e": entries, "x": found, "p": paths}


# --------------------------------------------------------------------------- the rules


def _wallet_entry(trade: MarketTrade, history: WalletHistory | None) -> dict[str, Any]:
    prior = history.before(trade.at) if history is not None else None
    return {
        "address": trade.wallet,
        "at": trade.at.isoformat(),
        "lamports": trade.quote_amount,
        "cohort": prior.cohort if prior is not None else "NO_HISTORY",
        "prior_closed": prior.closed if prior is not None else 0,
        "prior_net": prior.net if prior is not None else 0,
    }


def _spaced(last: dict[str, datetime], variant: str, at: datetime) -> bool:
    before = last.get(variant)
    if before is not None and at - before < timedelta(seconds=rules.REENTRY_GAP_SECONDS):
        return False
    last[variant] = at
    return True


def find_signals(
    tape: Tape, histories: Mapping[str, WalletHistory], groups: Groups
) -> list[Signal]:
    """Every signal of every variant in this market, in time order."""
    view = View(tape)
    found: list[Signal] = []
    last: dict[str, datetime] = {}
    trades = tape.trades
    index_of = {(t.signature, t.event_index): i for i, t in enumerate(trades)}
    feature_cache: dict[int, dict[str, Any]] = {}

    def features(i: int) -> dict[str, Any]:
        if i not in feature_cache:
            feature_cache[i] = view.features(i)
        return dict(feature_cache[i])

    pattern_times: list[tuple[datetime, str]] = []
    random_pick: dict[int, tuple[str, int]] = {}

    for i, trade in enumerate(trades):
        if not is_market(trade):
            continue
        at = trade.at
        # consensus
        if trade.side == "BUY":
            for variant, (needed, seconds) in rules.CONSENSUS.items():
                lo = view.since(i, seconds)
                if i - lo + 1 < needed:
                    continue
                voices, reasons = groups.voices(trades[lo : i + 1], tape.creator)
                if len(voices) >= needed and _spaced(last, variant, at):
                    found.append(
                        _consensus(view, variant, i, lo, voices, reasons, histories, features(i))
                    )
            lo = view.since(i, 60)
            voices, reasons = groups.voices(trades[lo : i + 1], tape.creator)
            weight = 0.0
            for members in voices.values():
                history = histories.get(members[0].wallet)
                cohort = history.before(at).cohort if history is not None else "NO_HISTORY"
                weight += rules.QUALITY_WEIGHTS[cohort]
            if (
                len(voices) >= 2
                and weight >= rules.QUALITY_THRESHOLD
                and _spaced(last, "B_QUALITY", at)
            ):
                item = _consensus(view, "B_QUALITY", i, lo, voices, reasons, histories, features(i))
                item.features["weight"] = weight
                found.append(item)
            buys = sum(1 for t in trades[lo : i + 1] if t.side == "BUY")
            if buys >= rules.GROUP_BUYS and len(voices) < 3 and _spaced(last, "B_ACT", at):
                found.append(
                    _consensus(view, "B_ACT", i, lo, voices, reasons, histories, features(i))
                )
        # patterns
        first: str | None = None
        for code, check in CHECKS.items():
            if not check(view, i):
                continue
            pattern_times.append((at, code))
            first = first or code
            if _spaced(last, code, at):
                found.append(Signal(code, i, trade, None, [], "PATTERN", features(i), code))
        if first is not None and _spaced(last, "C", at):
            found.append(Signal("C", i, trade, None, [], "PATTERN", features(i), first))
        # baselines
        if _momentum(view, i) and _spaced(last, "M", at):
            found.append(Signal("M", i, trade, None, [], "BASELINE", features(i)))
        bucket = int(at.timestamp()) // rules.RANDOM_BUCKET_SECONDS
        draw = hashlib.sha256(
            f"{tape.mint}|{trade.signature}|{trade.event_index}".encode()
        ).hexdigest()
        if bucket not in random_pick or draw < random_pick[bucket][0]:
            random_pick[bucket] = (draw, i)
        if (
            "FIRST_SECURE" not in last
            and tape.security_at(at, rules.SECURITY_MAX_AGE_SECONDS)[0] == "PASS"
        ):
            last["FIRST_SECURE"] = at
            found.append(Signal("FIRST_SECURE", i, trade, None, [], "BASELINE", features(i)))
    for _, i in random_pick.values():
        found.append(Signal("RANDOM", i, trades[i], None, [], "BASELINE", features(i)))

    # strategy A: the first buy of every position a market-wide recording saw
    for wallet, history in histories.items():
        for position in history.positions.get(tape.mint, []):
            opening = next((e for e in position.events if e.side == "BUY"), None)
            if opening is None or position.events[0].side != "BUY" or wallet == tape.creator:
                continue
            key = index_of.get((opening.signature, opening.event_index))
            if key is None or not is_market(trades[key]):
                continue
            place: int = key
            trade = trades[place]
            prior = history.before(trade.at)
            entry = _wallet_entry(trade, history)
            base = features(place)
            base["wallet"] = {
                "prior_closed": prior.closed,
                "prior_net": prior.net,
                "prior_net_without_top": prior.net_without_top,
                "reentry": position is not history.positions[tape.mint][0],
            }

            def make(
                variant: str,
                *,
                k: int = place,
                own: MarketTrade = trade,
                who: str = wallet,
                facts: dict[str, Any] = base,
                item: dict[str, Any] = entry,
                pos: Position = position,
                then: bool = prior.known_then,
                group: str = prior.cohort,
            ) -> Signal:
                return Signal(
                    variant,
                    k,
                    own,
                    who,
                    [item],
                    group,
                    dict(facts),
                    position=pos,
                    known_then=then,
                )

            found.append(make("A1"))
            if prior.cohort == "CONTROL":
                found.append(make("A2_CONTROL"))
            if prior.cohort != "SUCCESS":
                continue
            found.append(make("A2"))
            lo = view.since(place, rules.CONFIRM_WINDOW_SECONDS)
            now = view.flow(lo, place)
            others = set(now["buyers"]) - {wallet}
            if (
                now["net"] > 0
                and len(others) >= rules.CONFIRM_MIN_BUYERS
                and not base["creator_sold"]
            ):
                found.append(make("A3"))
            recent = [
                code
                for moment, code in pattern_times
                if 0 <= (trade.at - moment).total_seconds() <= rules.PATTERNS["C7"]["window"]
            ]
            if recent:
                item = make("C7")
                item.pattern = recent[-1]
                found.append(item)
    found.sort(key=lambda s: (s.trade.at, s.index, s.variant, s.lead or ""))
    return found


def _consensus(
    view: View,
    variant: str,
    index: int,
    lo: int,
    voices: Mapping[str, Sequence[MarketTrade]],
    reasons: Sequence[str],
    histories: Mapping[str, WalletHistory],
    features: dict[str, Any],
) -> Signal:
    trades = view.trades
    trade = trades[index]
    members = sorted((t for group in voices.values() for t in group), key=lambda t: t.at)
    wallets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for voice, group in voices.items():
        for t in group:
            if t.wallet not in seen:
                seen.add(t.wallet)
                wallets.append({**_wallet_entry(t, histories.get(t.wallet)), "voice": voice[:8]})
    wallets.sort(key=lambda w: w["at"])
    flow = view.flow(lo, index)
    by_wallet = flow["buyers"]
    until = trade.at + timedelta(seconds=120)
    after = [t for t in trades[index + 1 :] if t.at <= until]
    features["consensus"] = {
        "voices": len(voices),
        "wallets": len(seen),
        "span_seconds": int((trade.at - members[0].at).total_seconds()) if members else 0,
        "net": flow["net"],
        "buy_sell_ratio": round(flow["bought"] / flow["sold"], 3) if flow["sold"] else None,
        "top_share": round(max(by_wallet.values()) / flow["bought"], 4) if by_wallet else None,
        "dependence": list(reasons),
        "independence": "PRESUMED",
    }
    return Signal(
        variant,
        index,
        trade,
        trade.wallet,
        wallets[:20],
        "CONSENSUS",
        features,
        after={
            "members_sold_120": len({t.wallet for t in after if t.side == "SELL"} & seen),
            "further_buyers_120": len({t.wallet for t in after if t.side == "BUY"} - seen),
            "complete": view.tape.window_proven(trade.at, until),
        },
    )


def signal_key(protocol: str, signal: Signal, mint: str) -> str:
    text = "|".join(
        (
            protocol,
            signal.variant,
            mint,
            signal.trade.signature,
            str(signal.trade.event_index),
            signal.lead or "",
        )
    )
    return hashlib.sha256(text.encode()).hexdigest()


def compute(
    tape: Tape,
    histories: Mapping[str, WalletHistory],
    groups: Groups,
    *,
    protocol: str,
    known: Mapping[tuple[str, int], datetime],
) -> list[dict[str, Any]]:
    """The rows of one market (without phase and timestamps)."""
    view = View(tape)
    rows: list[dict[str, Any]] = []
    shared: dict[int, dict[str, Any]] = {}
    busy: dict[str, datetime] = {}
    gap = timedelta(seconds=rules.REENTRY_GAP_SECONDS)
    for signal in find_signals(tape, histories, groups):
        trade = signal.trade
        if signal.variant == "A1":
            result = outcomes(tape, view, trade.at, signal.position, ("WALLET",))
        else:
            if signal.index not in shared:
                shared[signal.index] = outcomes(tape, view, trade.at, None, rules.OWN_EXITS)
            result = {**shared[signal.index]}
            if signal.position is not None:
                own = outcomes(tape, view, trade.at, signal.position, ("WALLET",))
                result["x"] = {**result["x"], "WALLET": own["x"]["WALLET"]}
        if signal.after:
            result["after"] = signal.after
        if signal.position is not None:
            hold = signal.position.hold_seconds
            closed = signal.position.status == "CLOSED"
            result["wallet"] = {  # what the followed wallet itself did (hindsight)
                "status": signal.position.status,
                "net": signal.position.pnl if closed else None,
                "cost": signal.position.cost if closed else None,
                "hold_seconds": None if hold is None else int(hold),
                "buys": signal.position.buys,
                "sells": signal.position.sells,
            }
        before = busy.get(signal.variant)
        overlap = before is not None and trade.at - before < gap
        if not overlap:
            busy[signal.variant] = trade.at
        verdict, detail = tape.security_at(trade.at, rules.SECURITY_MAX_AGE_SECONDS)
        age = signal.features.get("age_seconds")
        kind = trade.curve_kind
        signal.features["known_then"] = signal.known_then
        rows.append(
            {
                "signal_key": signal_key(protocol, signal, tape.mint),
                "protocol": protocol,
                "strategy": rules.VARIANTS[signal.variant]["strategy"],
                "variant": signal.variant,
                "mint": tape.mint,
                "signal_at": trade.at,
                "known_at": known.get((trade.signature, trade.event_index), trade.at),
                "trigger_signature": trade.signature,
                "lead_wallet": signal.lead,
                "wallets": signal.wallets,
                "cohort": signal.cohort,
                "overlap": overlap,
                "security": verdict,
                "security_detail": detail,
                "market_kind": kind,
                "liquidity": trade.rq,
                "token_age": age,
                "market_phase": rules.phase_of(trade.rq),
                "pattern": signal.pattern,
                "case_key": (f"{tape.mint}:{int(trade.at.timestamp()) // rules.CASE_SECONDS}"),
                "features": signal.features,
                "outcomes": result,
                "resolved": resolved(result),
            }
        )
    return rows


def resolved(result: Mapping[str, Any]) -> bool:
    """Every entry proven and every exit priced: nothing left to complete."""
    return all(e["s"] == "PROVEN" for e in result["e"].values()) and all(
        item["s"] == "PRICED" for exits in result["x"].values() for item in exits.values()
    )


def complete(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Fills what was unresolved; a proven entry or a priced exit never changes."""
    merged: dict[str, Any] = {**new, "e": dict(new["e"]), "x": {}, "p": dict(new.get("p", {}))}
    for key, item in old["e"].items():
        if item["s"] == "PROVEN":
            merged["e"][key] = item
    for code in {**new["x"], **old["x"]}:
        exits = dict(new["x"].get(code, {}))
        for key, item in old["x"].get(code, {}).items():
            if item["s"] == "PRICED":
                exits[key] = item
        merged["x"][code] = exits
    for key, item in old.get("p", {}).items():
        if item.get("complete"):
            merged["p"][key] = item
    return merged


__all__ = [
    "Groups",
    "Signal",
    "View",
    "complete",
    "compute",
    "find_signals",
    "outcomes",
    "resolved",
    "signal_key",
]
