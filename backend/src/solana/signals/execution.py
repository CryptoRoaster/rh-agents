"""Hypothetical entries and exits after a signal: proven states only. Pure.

An entry or an exit exists only at a moment for which the evidence proves the
market's reserves. A gap is an open exit with its reason, never a price between
two known ones, never zero and never a sale at the end of the observation. A
rule that waits for something acts one delay after what triggered it, so a stop
or a target is filled at the market of then and not at its own level.

The frozen research protocol prices the same case with the same functions
(`research.costs`). Only the `adverse` case is this package's own: the stress
assumptions, a tip for every attempt, more slippage, and an account rent that
never comes back.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.signals import rules
from src.solana.signals.contracts import ExecutionEstimate, Provenance
from src.solana.wallets.analytics.market import CurveState
from src.solana.wallets.exits.evidence import Evidence, Path, Tick
from src.solana.wallets.research import costs
from src.solana.wallets.research import rules as research

PROVEN: Final = "PROVEN"
PENDING: Final = "PENDING"
UNRESOLVED: Final = "UNRESOLVED"
NO_ENTRY: Final = "NO_ENTRY"
SOURCE: Final = "wi_trades, wi_market_states"
LAG: Final = timedelta(seconds=120)  # what happened is stored a moment later
PATH_POINTS: Final = 160

GAPS: Final[dict[str, str]] = {
    "CURVE_LIMIT": "Der Markt hätte die Position nicht füllen können",
    "SIZE_NOT_REALISTIC": "Position zu groß für die belegte Liquidität",
}


def base_moment(signal_at: datetime, available_at: datetime) -> datetime:
    """From when a follower could have acted: the moment the signal was known here.
    One recorded much later is a reconstruction and counts from its block time."""
    late = (available_at - signal_at).total_seconds()
    return available_at if 0 <= late <= rules.LIVE_SECONDS else signal_at


# ---------------------------------------------------------------- before the decision


def estimate(
    state: CurveState | None, at: datetime, available_at: datetime, now: datetime
) -> ExecutionEstimate:
    """What the primary size would have cost at the state the trigger reported."""
    size = int(rules.PRIMARY["size"])
    origin = Provenance(
        SOURCE, at, available_at, at, now, "MEASURED", state is not None,
        int((available_at - at).total_seconds()),
    )  # fmt: skip
    if state is None:
        return ExecutionEstimate(origin, size, None, None, None, None, "FEE_TIER_UNKNOWN")
    result, why = costs.settle(state, [(1, 1, state)], size, "standard")
    fees = state.fee_bps + state.creator_fee_bps
    paid = size * costs.BPS // (costs.BPS + fees)
    realistic = [s for s in rules.SIZES if s <= rules.SIZE_SHARE * state.rq]
    return ExecutionEstimate(
        origin,
        size,
        tuple(costs.pack(state)),
        round(paid / (state.vq + paid), 5),
        None if result is None else -result.net,
        max(realistic) if realistic else None,
        None if result is not None else why,
    )


# ----------------------------------------------------------------- after the decision


def _state(evidence: Evidence, moment: datetime, now: datetime) -> dict[str, Any]:
    if moment > now - LAG:
        return {"status": PENDING, "at": moment.isoformat()}
    state, why = evidence.state_at(moment)
    if state is None:
        return {"status": UNRESOLVED, "at": moment.isoformat(), "reason": why}
    return {"status": PROVEN, "at": moment.isoformat(), "state": costs.pack(state)}


@dataclass
class _After:
    """The market after one entry, with the triggers of every rule that waits."""

    evidence: Evidence
    path: Path
    entry_at: datetime
    price: float
    real: int
    groups: Mapping[str, str]  # wallet -> presumed group
    since: datetime  # the signal itself

    def _sales(self) -> list[tuple[datetime, str]]:
        """Recorded sales of the wallets of the signal. One before the entry counts
        as known at the entry: following it any further makes no sense."""
        early = [
            (self.entry_at, t.wallet)
            for t in self.evidence.tape.trades
            if t.side == "SELL" and t.wallet in self.groups and self.since < t.at <= self.entry_at
        ]
        later = [
            (t.at, t.wallet)
            for t in self.path.ticks
            if t.wallet is not None and t.delta < 0 and t.wallet in self.groups
        ]
        return early + later

    def trigger(self, rule: str) -> datetime | None:
        ticks = self.path.ticks
        if rule == "WALLET":
            sales = self._sales()
            return sales[0][0] if sales else None
        if rule == "REVERSAL":
            gone: set[str] = set()
            for at, wallet in self._sales():
                gone.add(self.groups[wallet])
                if len(gone) >= 2:
                    return at
            return None
        peak, most = self.price, self.real
        for index, tick in enumerate(ticks):
            peak, most = max(peak, tick.price), max(most, tick.real)
            if (
                (rule == "STOP" and tick.price <= self.price * (1 - rules.STOP_LOSS))
                or (rule == "PROFIT" and tick.price >= self.price * (1 + rules.TAKE_PROFIT))
                or (rule == "TRAIL" and tick.price <= peak * (1 - rules.TRAILING))
                or (rule == "LIQUIDITY" and tick.real <= most * (1 - rules.LIQUIDITY_LOSS))
                or (rule == "TREND" and self._broken(ticks, index))
            ):
                return tick.at
        return None

    def _broken(self, ticks: Sequence[Tick], index: int) -> bool:
        edge = ticks[index].at - timedelta(seconds=60)
        if edge < self.entry_at:
            return False
        before = self.price
        for tick in ticks[:index]:
            if tick.at > edge:
                break
            before = tick.price
        return ticks[index].price < before * (1 - rules.TREND_BREAK)

    def needs_traders(self, rule: str) -> bool:
        return rule in ("WALLET", "REVERSAL")


def _exit(after: _After, rule: str, delay: int, now: datetime) -> dict[str, Any]:
    seconds = rules.EXITS[rule].get("seconds")
    if seconds is not None:
        return _state(after.evidence, after.entry_at + timedelta(seconds=seconds), now)
    limit = after.entry_at + timedelta(seconds=rules.MAX_HOLD)
    trigger = after.trigger(rule)
    if trigger is None:
        known = after.path.traders_until if after.needs_traders(rule) else after.path.until
        if known < limit:
            if limit > now - LAG:
                return {"status": PENDING, "at": limit.isoformat()}
            reason = after.path.gap or "TRADERS_NOT_RECORDED"
            return {"status": UNRESOLVED, "at": known.isoformat(), "reason": reason}
        return {**_state(after.evidence, limit, now), "trigger": "MAX_HOLD"}
    if after.needs_traders(rule) and trigger > max(after.path.traders_until, after.entry_at):
        # An earlier sale may be missing: this one is not proven to be the first.
        reason = after.path.gap or "TRADERS_NOT_RECORDED"
        known = after.path.traders_until
        return {"status": UNRESOLVED, "at": known.isoformat(), "reason": reason}
    found = _state(after.evidence, trigger + timedelta(seconds=delay), now)
    return {**found, "trigger": rule, "trigger_at": trigger.isoformat()}


def _horizons(
    evidence: Evidence, base: datetime, price: float | None, groups: Mapping[str, str],
    now: datetime,
) -> tuple[dict[str, Any], list[list[float]]]:  # fmt: skip
    """What the market did after the signal, as far as it is recorded."""
    whole = evidence.path(base, min(base + timedelta(seconds=max(rules.HORIZONS)), now))
    found: dict[str, Any] = {}
    for seconds in rules.HORIZONS:
        moment = base + timedelta(seconds=seconds)
        item = _state(evidence, moment, now)
        covered = (min(whole.until, moment) - base).total_seconds() / seconds
        item["coverage"] = round(max(0.0, min(1.0, covered)), 3)
        state = item.pop("state", None)
        if state is not None and price:
            item["change"] = round(state[0] / state[1] / price - 1, 5)
            item["liquidity"] = state[2]
            item["tradable"] = state[2] >= rules.MIN_REAL_SOL
        ticks = [t for t in whole.ticks if t.at <= moment]
        if whole.until >= moment and price:
            prices = [price, *(t.price for t in ticks)]
            item["best"] = round(max(prices) / price - 1, 5)
            item["worst"] = round(min(prices) / price - 1, 5)
        if whole.traders_until >= moment:
            item["wallet_sales"] = sum(1 for t in ticks if t.wallet in groups and t.delta < 0)
        found[str(seconds)] = item
    points: list[list[float]] = []
    if price:
        for tick in whole.ticks:
            offset = round((tick.at - base).total_seconds(), 1)
            points.append([offset, round(tick.price / price - 1, 5)])
    if len(points) > PATH_POINTS:
        step = len(points) / PATH_POINTS
        kept = {int(i * step) for i in range(PATH_POINTS)} | {len(points) - 1}
        points = [p for i, p in enumerate(points) if i in kept]
    return found, points


def outcome(
    evidence: Evidence, *, base: datetime, price: float | None, groups: Mapping[str, str],
    now: datetime, delays: Sequence[int] = rules.DELAYS, exits: Sequence[str] = tuple(rules.EXITS),
    horizons: bool = True, since: datetime | None = None,
) -> dict[str, Any]:  # fmt: skip
    """Everything measured after a signal. Never read by a decision. `since` is the
    signal, if a follower could act only later: sales in between count as known."""
    entries: dict[str, Any] = {}
    found: dict[str, dict[str, Any]] = {}
    for delay in delays:
        entry_at = base + timedelta(seconds=delay)
        entry = _state(evidence, entry_at, now)
        entries[str(delay)] = entry
        if entry["status"] != PROVEN:
            continue
        state = entry["state"]
        path = evidence.path(entry_at, min(entry_at + timedelta(seconds=rules.MAX_HOLD), now))
        after = _After(
            evidence, path, entry_at, state[0] / state[1], state[2], groups, since or base
        )
        found[str(delay)] = {rule: _exit(after, rule, delay, now) for rule in exits}
    ahead, points = _horizons(evidence, base, price, groups, now) if horizons else ({}, [])
    return {"entries": entries, "exits": found, "horizons": ahead, "path": points}


def _keep(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> dict[str, Any]:
    return dict(old) if old is not None and old.get("status") == PROVEN else dict(new)


def complete(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> dict[str, Any]:
    """What was proven stays as it is; only what was open is filled in."""
    if old is None:
        return dict(new)
    out: dict[str, Any] = {"entries": {}, "exits": {}, "horizons": {}, "path": new["path"]}
    for part in ("entries", "horizons"):
        for key, value in new[part].items():
            out[part][key] = _keep(old[part].get(key), value)
    for delay in {*new["exits"], *old["exits"]}:
        before = old["exits"].get(delay) or {}
        fresh = new["exits"].get(delay) or {}
        out["exits"][delay] = {
            rule: _keep(before.get(rule), fresh.get(rule) or before[rule])
            for rule in {**before, **fresh}
        }
    if len(old.get("path") or []) > len(out["path"]):
        out["path"] = old["path"]
    return out


def pending(result: Mapping[str, Any]) -> list[datetime]:
    """The moments still to come."""
    items = [*result["entries"].values(), *result["horizons"].values()]
    items += [item for own in result["exits"].values() for item in own.values()]
    return sorted({datetime.fromisoformat(i["at"]) for i in items if i["status"] == PENDING})


# --------------------------------------------------------------------------- one case


@dataclass(frozen=True)
class Settled:
    status: str  # PROVEN / PENDING / UNRESOLVED / NO_ENTRY
    reason: str | None = None
    entry_at: datetime | None = None
    exit_at: datetime | None = None
    parts: Mapping[str, int] | None = None  # gross, every cost, net
    impact_flag: bool = False
    trigger: str | None = None

    @property
    def net(self) -> int | None:
        return None if self.parts is None else self.parts["net"]


def adverse(result: costs.Result, size: int, legs: int = 1) -> dict[str, int]:
    """The stress case with a tip per attempt, more slippage and a lost rent."""
    parts = {**result.as_dict(), "tip": 0, "rent": 0}
    back = max(size + result.net + result.network + result.priority, 0)
    extra = (size + back) * rules.ADVERSE_SLIPPAGE_BPS // costs.BPS
    attempts = (1 + legs) * (1 + research.FAILED_ATTEMPTS["stress"])
    parts["slippage"] += extra
    parts["tip"] = round(rules.TIP * attempts)
    parts["rent"] = rules.RENT
    parts["net"] = result.net - extra - parts["tip"] - parts["rent"]
    return parts


def price_case(
    entry: Mapping[str, Any], leaving: Mapping[str, Any], size: int, cost: str
) -> Settled:
    """One stored entry and exit under one size and one cost model."""
    entry_at = datetime.fromisoformat(entry["at"])
    if entry["status"] != PROVEN:
        status = PENDING if entry["status"] == PENDING else NO_ENTRY
        return Settled(status, entry.get("reason"), entry_at)
    bought = costs.unpack(entry["state"])
    if size > max(research.SIZES) and size > rules.SIZE_SHARE * bought.rq:
        return Settled(NO_ENTRY, "SIZE_NOT_REALISTIC", entry_at)
    if leaving["status"] != PROVEN:
        return Settled(leaving["status"], leaving.get("reason"), entry_at)
    model = "stress" if cost == "adverse" else cost
    result, why = costs.settle(bought, [(1, 1, costs.unpack(leaving["state"]))], size, model)
    if result is None:
        return Settled(NO_ENTRY, why, entry_at)
    parts = (
        adverse(result, size) if cost == "adverse" else {**result.as_dict(), "tip": 0, "rent": 0}
    )
    return Settled(
        PROVEN,
        None,
        entry_at,
        datetime.fromisoformat(leaving["at"]),
        parts,
        result.impact_flag,
        leaving.get("trigger"),
    )


def settle(result: Mapping[str, Any], *, delay: int, size: int, cost: str, leave: str) -> Settled:
    entry = result["entries"].get(str(delay))
    if entry is None:
        return Settled(NO_ENTRY, "NOT_COMPUTED")
    leaving = (result["exits"].get(str(delay)) or {}).get(leave)
    if entry["status"] == PROVEN and leaving is None:
        return Settled(UNRESOLVED, "NOT_COMPUTED", datetime.fromisoformat(entry["at"]))
    return price_case(entry, leaving or {"status": UNRESOLVED}, size, cost)


def primary(result: Mapping[str, Any], cost: str | None = None) -> Settled:
    p = rules.PRIMARY
    return settle(result, delay=p["delay"], size=p["size"], cost=cost or p["cost"], leave=p["exit"])


def loss_if_unresolved(size: int, cost: str) -> int:
    """The conservative reading of an entry without a proven exit."""
    if cost != "adverse":
        return costs.total_loss(size, cost)
    tips = round(rules.TIP * (1 + research.FAILED_ATTEMPTS["stress"]))
    return costs.total_loss(size, "stress") - tips - rules.RENT
