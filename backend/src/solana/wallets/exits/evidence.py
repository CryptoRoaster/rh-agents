"""How far the market after a signal is proven: trades first, account states next.

`Evidence` joins the research tape (trades with traders, observed silence) with
the account-state intervals of `observe`. It answers two questions and names the
reason whenever it cannot: the state at a moment, and every change between two
moments (`path`). A gap is never bridged: where one source ends, another may
take over only if it was already observing at that moment.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

from src.solana.wallets.analytics.market import CurveState
from src.solana.wallets.observe import pools
from src.solana.wallets.observe.store import AMM, CURVE, State
from src.solana.wallets.research.tape import SETTLE, Tape

MAX_HOPS: Final = 16
READ_RACE: Final = timedelta(seconds=10)

GAPS: Final[dict[str, str]] = {
    "NOT_OBSERVED": "Markt war nicht beobachtet",
    "OBSERVATION_ENDED": "Beobachtung endete vorher",
    "CONNECTION_INTERRUPTED": "Verbindung unterbrochen",
    "MESSAGES_MISSING": "Meldungen fehlen",
    "UNSUPPORTED_TRANSACTION": "Transaktion nicht lesbar",
    "MARKET_MIGRATED": "Markt zu PumpSwap gewechselt",
    "FEE_TIER_UNKNOWN": "Gebührenstufe unbekannt",
}


@dataclass
class Watch:
    start: datetime
    end: datetime
    reason: str


@dataclass
class Interval(Watch):
    """A proven account-state interval with the states received in it."""

    venue: str = CURVE
    states: list[State] = field(default_factory=list)
    _times: list[datetime] = field(default_factory=list, repr=False)

    def prepare(self, found: Sequence[State]) -> Interval:
        inside = sorted(
            (s for s in found if s.venue == self.venue and self.start <= s.known_at <= self.end),
            key=lambda s: (s.known_at, s.slot),
        )
        kept: list[State] = []
        end = self.end
        for state in inside:
            newest = kept[-1] if kept else None
            if newest is not None and state.slot < newest.slot:
                continue  # an older slot arriving late (a read beside the stream)
            if (
                state.basis == "READ"
                and newest is not None
                and state.slot > newest.slot
                and (state.quote_effective, state.base_effective)
                != (newest.quote_effective, newest.base_effective)
                and not any(  # the stream reported it, a moment after the read
                    s.basis != "READ"
                    and s.slot <= state.slot
                    and timedelta(0) <= s.known_at - state.known_at <= READ_RACE
                    and (s.quote_effective, s.base_effective)
                    == (state.quote_effective, state.base_effective)
                    for s in inside
                )
            ):
                # The read shows a state the stream never reported: from the last
                # confirmed state on, this interval proves nothing.
                end = newest.known_at
                break
            kept.append(state)
        self.states = kept
        self._times = [s.known_at for s in kept]
        self.end = end
        return self

    def index_at(self, moment: datetime) -> int:
        return bisect_right(self._times, moment) - 1


@dataclass(frozen=True)
class Tick:
    """One change of the market after the entry."""

    at: datetime
    price: float
    real: int
    delta: int  # lamports into (+) or out of (-) the market
    wallet: str | None = None


@dataclass
class Path:
    ticks: list[Tick]
    until: datetime  # every change up to here is known
    traders_until: datetime  # and up to here with its trader
    gap: str | None  # why it ends before the wanted moment


@dataclass
class Evidence:
    tape: Tape
    watches: list[Watch] = field(default_factory=list)  # the log watches with their reasons
    intervals: list[Interval] = field(default_factory=list)
    tiers: tuple[pools.FeeTier, ...] = ()
    supply: int | None = None
    completed_at: datetime | None = None

    # -- one state ------------------------------------------------------------------

    def _priced(self, state: State, moment: datetime) -> CurveState | None:
        if state.venue == AMM:
            if self.supply is None:
                return None
            tier = pools.tier_for(
                self.tiers, state.quote_effective, state.base_effective, self.supply
            )
            if tier is None:
                return None
            return pools.as_curve_state(
                pools.PoolState(
                    state.slot,
                    state.quote_real,
                    state.base_real,
                    state.quote_effective - state.quote_real,
                ),
                tier.lp_bps + tier.protocol_bps,
                tier.creator_bps,
                "POOL_STATE",
            )
        index = self.tape.index_at(moment)
        fees = self.tape._fee_tier(index) if index >= 0 else None
        if fees is None:
            return None
        return CurveState(
            state.quote_effective,
            state.base_effective,
            state.quote_real,
            state.base_real,
            fees[0],
            fees[1],
            "ACCOUNT_STATE",
        )

    def state_at(self, moment: datetime) -> tuple[CurveState | None, str]:
        completed = self.completed_at is not None and moment >= self.completed_at
        if not completed:
            state, _ = self.tape.state_at(moment)
            if state is not None:
                return state, "PROVEN"
        for interval in self.intervals:
            if not interval.start <= moment <= interval.end or (
                completed and interval.venue == CURVE
            ):
                continue
            index = interval.index_at(moment)
            if index < 0 or interval.states[index].complete:
                continue
            priced = self._priced(interval.states[index], moment)
            return (None, "FEE_TIER_UNKNOWN") if priced is None else (priced, "PROVEN")
        return None, self.gap_at(moment)

    def gap_at(self, moment: datetime) -> str:
        """Why nothing is known at `moment`."""
        if self.completed_at is not None and moment >= self.completed_at:
            return "MARKET_MIGRATED"
        every: list[Watch] = [*self.watches, *self.intervals]
        if any(w.start <= moment <= w.end - SETTLE for w in every):
            return "MESSAGES_MISSING"
        ended = [w for w in every if w.end - SETTLE < moment]
        if not ended:
            return "NOT_OBSERVED"
        last = max(ended, key=lambda w: w.end)
        if last.reason.startswith(("CONNECTION_ENDED", "RUN_ENDED")):
            return "CONNECTION_INTERRUPTED"
        if last.reason in ("UNREADABLE", "BLIND"):
            return "UNSUPPORTED_TRANSACTION"
        return "OBSERVATION_ENDED"

    # -- every change ----------------------------------------------------------------

    def _by_trades(self, start: datetime, end: datetime) -> tuple[list[Tick], datetime] | None:
        """The changes after `start` the trade chain proves, and how far it does."""
        tape = self.tape
        index = tape.index_at(start)
        if index < 0 or tape.state_at(start)[0] is None:
            return None
        while (nxt := tape._next.get(index)) is not None and tape.trades[nxt].at <= start:
            index = nxt
        ticks: list[Tick] = []
        known = start
        for _ in range(len(tape.trades)):
            following = tape._next.get(index)
            if following is None:
                watched = [
                    w.end - SETTLE
                    for w in self.watches
                    if w.start <= tape.trades[index].at + timedelta(seconds=1)
                ]
                if index == len(tape.trades) - 1 and watched:
                    known = max(known, min(end, max(watched)))
                break
            trade = tape.trades[following]
            if trade.at > end:
                known = end
                break
            delta = trade.quote_amount if trade.side == "BUY" else -trade.quote_amount
            ticks.append(Tick(trade.at, trade.vq / trade.vt, trade.rq, delta, trade.wallet))
            known, index = trade.at, following
            if trade.rt == 0:
                break
        return ticks, known

    def _by_states(self, start: datetime, end: datetime) -> tuple[list[Tick], datetime] | None:
        for interval in self.intervals:
            if not interval.start <= start < interval.end:
                continue
            index = interval.index_at(start)
            if index < 0:
                continue
            before = interval.states[index]
            ticks: list[Tick] = []
            known = min(end, interval.end)
            for state in interval.states[index + 1 :]:
                if state.known_at > end:
                    break
                if state.complete:
                    known = state.known_at
                    break
                delta = state.quote_real - before.quote_real
                changed = (state.quote_effective, state.base_effective) != (
                    before.quote_effective,
                    before.base_effective,
                )
                before = state
                if changed:
                    ticks.append(
                        Tick(
                            state.known_at,
                            state.quote_effective / state.base_effective,
                            state.quote_real,
                            delta,
                        )
                    )
            return ticks, known
        return None

    def path(self, start: datetime, end: datetime) -> Path:
        ticks: list[Tick] = []
        until = traders = start
        for _ in range(MAX_HOPS):
            if until >= end:
                break
            found = self._by_trades(until, end)
            if found is not None and found[1] > until:
                if traders == until:
                    traders = found[1]
            else:
                found = self._by_states(until, end)
                if found is None or found[1] <= until:
                    break
            level = ticks[-1].real if ticks else None
            fresh = [t for t in found[0] if t.at > until]
            # The account reports the last trade a moment after its block time:
            # the first state after a switch of source is then that trade again.
            if fresh and level is not None and fresh[0].real == level:
                fresh = fresh[1:]
            ticks.extend(fresh)
            until = found[1]
        gap = None if until >= end else self.gap_at(until + SETTLE + timedelta(seconds=1))
        return Path(ticks, until, traders, gap)


def build(
    tape: Tape,
    *,
    watches: Sequence[Watch] = (),
    states: Sequence[State] = (),
    intervals: Sequence[Interval] = (),
    tiers: Sequence[pools.FeeTier] = (),
    supply: int | None = None,
) -> Evidence:
    done = [s.known_at for s in states if s.venue == CURVE and s.complete]
    done += [t.at for t in tape.trades if t.rt == 0]
    return Evidence(
        tape,
        watches=sorted(watches, key=lambda w: w.start),
        intervals=sorted((i.prepare(states) for i in intervals), key=lambda i: i.start),
        tiers=tuple(tiers),
        supply=supply,
        completed_at=min(done) if done else None,
    )
