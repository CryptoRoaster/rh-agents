"""What each exit would have brought for one stored entry signal. Pure.

The entry stands at the signal plus the delay. A rule looks at the changes after
it in order and sells one delay after what triggered it, at the state proven for
that moment; where that state is not proven the exit is unknown, never assumed.
A time exit needs only the state at its moment. A rule that waits for something
needs every change until then: without them it could have fired unseen.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.wallets.analytics.market import CurveState
from src.solana.wallets.exits import rules
from src.solana.wallets.exits.evidence import Evidence, Path, Tick
from src.solana.wallets.observe import security
from src.solana.wallets.performance import Position
from src.solana.wallets.research import costs
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.history import utc
from src.solana.wallets.research.tape import Security

STAGES: Final[dict[str, str]] = {
    "SIGNAL_DETECTED": "Signal erkannt",
    "SECURITY_PENDING": "Sicherheit nicht belegt",
    "SECURITY_VERIFIED": "Sicherheit belegt",
    "ENTRY_UNAVAILABLE": "Einstieg nicht belegbar",
    "ENTRY_OBSERVABLE": "Einstieg belegt",
    "POSITION_OBSERVED": "Verlauf teilweise belegt",
    "EXIT_UNAVAILABLE": "Ausstieg nicht belegbar",
    "EXIT_OBSERVABLE": "Ausstieg belegt",
    "MARKET_MIGRATED": "Zu PumpSwap gewechselt",
    "MARKET_INACTIVE": "Belegt ohne Handel",
    "DATA_GAP": "Datenlücke",
    "RESEARCH_COMPLETE": "Vollständig auswertbar",
}


@dataclass(frozen=True)
class Signal:
    key: str
    variant: str
    at: datetime
    lead: str | None
    wallets: tuple[str, ...]
    creator: str | None
    position: Position | None = None  # the followed wallet's own (strategy A)


def security_at(readings: Sequence[Security], moment: datetime) -> dict[str, Any]:
    """The newest reading known at `moment`; a later one never counts."""
    known = [s for s in readings if s.known_at <= moment]
    if not known:
        return {"s": security.UNKNOWN, "later": bool(readings)}
    newest = max(known, key=lambda s: s.known_at)
    return {
        "s": security.state_of(newest.verdict, newest.known_at, moment),
        "at": newest.known_at.isoformat(),
        "age": int((moment - newest.known_at).total_seconds()),
        "why": list(newest.reasons),
    }


def _leg(state: CurveState, numerator: int = 1, denominator: int = 1) -> list[Any]:
    return [numerator, denominator, costs.pack(state)]


class _Exit:
    """One entry and its path; `run` answers for one exit code."""

    def __init__(
        self,
        evidence: Evidence,
        signal: Signal,
        readings: Sequence[Security],
        entry_at: datetime,
        entry: CurveState,
        delay: int,
    ) -> None:
        self.evidence, self.signal, self.readings = evidence, signal, readings
        self.entry_at, self.entry = entry_at, entry
        self.react = timedelta(seconds=delay)
        self.end = entry_at + timedelta(seconds=rules.MAX_HOLD)
        self.path: Path = evidence.path(entry_at, self.end)
        self.base = entry.vq / entry.vt

    # -- answers

    def _sell(self, parts: Sequence[tuple[int, int, datetime]], why: str) -> dict[str, Any]:
        legs = []
        for numerator, denominator, moment in parts:
            state, reason = self.evidence.state_at(moment)
            if state is None:
                return {"s": f"EXIT_{reason}"}
            legs.append(_leg(state, numerator, denominator))
        held = int((parts[-1][2] - self.entry_at).total_seconds())
        return {"s": "PRICED", "l": legs, "h": held, "w": why}

    def _after(self, trigger: datetime) -> datetime:
        return min(trigger + self.react, self.end)

    def _timed(self, known: datetime) -> dict[str, Any]:
        """Nothing triggered: the end of the maximum hold, if all of it is known."""
        if known < self.end:
            return {"s": f"EXIT_{self.path.gap or 'PATH_NOT_PROVEN'}"}
        return self._sell([(1, 1, self.end)], "TIME")

    def _once(self, trigger: datetime | None, why: str, known: datetime) -> dict[str, Any]:
        if trigger is None or trigger > known:
            return self._timed(known)
        return self._sell([(1, 1, self._after(trigger))], why)

    # -- the rules

    def run(self, code: str) -> dict[str, Any]:
        rule = rules.EXITS[code]
        family = rule["family"]
        if family == "TIME":
            moment = self.entry_at + timedelta(seconds=int(rule["seconds"]))
            return self._sell([(1, 1, moment)], "TIME")
        if family in ("PROFIT", "LOSS", "TRAIL", "STAGED"):
            return self._by_price(rule)
        if family == "WALLET":
            return self._by_wallet(code)
        if family == "MARKET":
            return self._once(self._market_trigger(code, rule), code, self.path.until)
        if code == "S_CREATOR":
            return self._once(self._creator_sale(), code, self.path.traders_until)
        failed = [
            s.known_at
            for s in self.readings
            if s.verdict == "FAIL" and self.entry_at < s.known_at <= self.end
        ]
        return self._once(min(failed, default=None), code, self.path.until)

    def _by_price(self, rule: Mapping[str, Any]) -> dict[str, Any]:
        gain, loss, trail = rule.get("gain"), rule.get("loss"), rule.get("trail")
        staged = rule["family"] == "STAGED"
        peak = self.base
        half: datetime | None = None
        for tick in self.path.ticks:
            peak = max(peak, tick.price)
            change = tick.price / self.base - 1
            why = None
            if loss is not None and change <= -loss:
                why = "STOP"
            elif trail is not None and tick.price <= peak * (1 - trail):
                why = "TRAIL"
            elif gain is not None and change >= gain:
                if not staged:
                    why = "PROFIT"
                elif half is None:
                    half = self._after(tick.at)
            if why is not None:
                out = self._after(tick.at)
                if half is not None:
                    return self._sell([(1, 2, half), (1, 1, max(out, half))], why)
                return self._sell([(1, 1, out)], why)
        if half is not None and self.path.until >= self.end:
            return self._sell([(1, 2, half), (1, 1, self.end)], "TIME")
        return self._timed(self.path.until)

    def _by_wallet(self, code: str) -> dict[str, Any]:
        signal, known = self.signal, self.path.traders_until
        if code == "W_FADE":
            return self._once(self._fading(), code, known)
        own = signal.position
        if signal.variant.startswith("A") and own is not None:
            sells = [e for e in own.events if e.side == "SELL"]
            closed = own.status == "CLOSED"
            if any(str(e.curve_kind).startswith("PUMP_AMM") for e in own.events):
                return {"s": "UNSUPPORTED_MARKET"}
            if code == "W_FULL":
                if closed:
                    last = max(utc(e.at) for e in sells)
                    trigger = max(last, self.entry_at)
                    return self._sell([(1, 1, self._after(trigger))], code)
                return self._timed(known)
            if code == "W_SALE":
                if sells and (closed or min(utc(e.at) for e in sells) <= known):
                    # A sale between the signal and our entry is acted on at once.
                    first = max(min(utc(e.at) for e in sells), self.entry_at)
                    if first <= self.end:
                        return self._sell([(1, 1, self._after(first))], code)
                    return self._sell([(1, 1, self.end)], "TIME")
                return self._timed(known)
            return self._follow_parts(own, known)
        group = set(signal.wallets)
        sellers: list[str] = []
        needed = 2 if code == "W_TWO" else 1
        for tick in self.path.ticks:
            if tick.at > known:
                break
            if tick.delta < 0 and tick.wallet in group and tick.wallet not in sellers:
                sellers.append(str(tick.wallet))
                if len(sellers) == needed:
                    return self._sell([(1, 1, self._after(tick.at))], code)
        return self._timed(known)

    def _follow_parts(self, own: Position, known: datetime) -> dict[str, Any]:
        """Sell the share the wallet sold, each time, one delay later."""
        if own.status != "CLOSED" and known < self.end:
            return self._timed(known)
        held = 0
        parts: list[tuple[int, int, datetime]] = []
        events = sorted(own.events, key=lambda e: (utc(e.at), e.slot, e.event_index))
        for event in events:
            at = utc(event.at)
            if event.side == "BUY":
                held += event.tokens
                continue
            if at > self.end:
                break
            before, held = max(held, event.tokens), max(held - event.tokens, 0)
            moment = self._after(max(at, self.entry_at))
            if held == 0:
                parts.append((1, 1, moment))
                return self._sell(parts, "W_PART")
            parts.append((event.tokens, before, moment))
        return self._sell([*parts, (1, 1, self.end)], "TIME")

    def _creator_sale(self) -> datetime | None:
        creator = self.signal.creator
        return next(
            (
                t.at
                for t in self.path.ticks
                if creator is not None and t.wallet == creator and t.delta < 0
            ),
            None,
        )

    def _fading(self) -> datetime | None:
        """30 s without a buyer not yet seen since the entry."""
        window = timedelta(seconds=rules.FLOW_SECONDS)
        last, seen = self.entry_at, set[str]()
        for tick in self.path.ticks:
            if tick.at > self.path.traders_until:
                break
            if tick.at - last >= window:
                break
            if tick.delta > 0 and tick.wallet is not None and tick.wallet not in seen:
                seen.add(tick.wallet)
                last = tick.at
        due = last + window
        return due if due <= self.end else None

    def _market_trigger(self, code: str, rule: Mapping[str, Any]) -> datetime | None:
        ticks = self.path.ticks
        if code == "M_FADE":
            window = timedelta(seconds=research.FADE_SECONDS)
            last = self.entry_at
            for tick in ticks:
                if tick.at - last >= window:
                    break
                if tick.delta > 0:
                    last = tick.at
            return last + window if last + window <= self.end else None
        span = timedelta(seconds=rules.FLOW_SECONDS)
        if code == "M_LIQ":
            peak = self.entry.rq
            for tick in ticks:
                peak = max(peak, tick.real)
                if tick.real <= peak * (1 - rule["drop"]):
                    return tick.at
            return None
        lo = 0
        for index, tick in enumerate(ticks):
            while ticks[lo].at <= tick.at - span:
                lo += 1
            if code == "M_SELL":
                window_ticks: Sequence[Tick] = ticks[lo : index + 1]
                sold = -sum(t.delta for t in window_ticks if t.delta < 0)
                bought = sum(t.delta for t in window_ticks if t.delta > 0)
                if sold >= rules.MIN_FLOW and sold > bought:
                    return tick.at
            elif tick.at - self.entry_at >= span:
                before = ticks[lo - 1].price if lo > 0 else self.base
                if tick.price <= before * (1 - rule["drop"]):
                    return tick.at
        return None


def path_figures(evidence: Evidence, entry_at: datetime, entry: CurveState) -> dict[str, Any]:
    """Best and worst price after the entry (hindsight: analysis, never a result)."""
    base = entry.vq / entry.vt
    path = evidence.path(entry_at, entry_at + timedelta(seconds=rules.PATH_SECONDS))
    best = worst = 0.0
    best_at = worst_at = 0
    for tick in path.ticks:
        change, seconds = tick.price / base - 1, int((tick.at - entry_at).total_seconds())
        if change > best:
            best, best_at = change, seconds
        if change < worst:
            worst, worst_at = change, seconds
    marks = {}
    for seconds in rules.HORIZONS:
        state, why = evidence.state_at(entry_at + timedelta(seconds=seconds))
        marks[str(seconds)] = (
            {"s": why} if state is None else {"c": round(state.vq / state.vt / base - 1, 5)}
        )
    return {
        "mfe": round(best, 5),
        "mae": round(worst, 5),
        "mfe_at": best_at,
        "mae_at": worst_at,
        "seconds": int((path.until - entry_at).total_seconds()),
        "traders": int((path.traders_until - entry_at).total_seconds()),
        "changes": len(path.ticks),
        "complete": path.gap is None,
        "gap": path.gap,
        "marks": marks,
    }


def evaluate(evidence: Evidence, signal: Signal, readings: Sequence[Security]) -> dict[str, Any]:
    """Entries, exits and path of one signal, per delay."""
    entries: dict[str, Any] = {}
    exits: dict[str, dict[str, Any]] = {
        code: {} for code in rules.EXITS if rules.applies(code, signal.variant)
    }
    paths: dict[str, Any] = {}
    for delay in rules.DELAYS:
        key, entry_at = str(delay), signal.at + timedelta(seconds=delay)
        known = security_at(readings, entry_at)
        state, why = evidence.state_at(entry_at)
        if state is None:
            entries[key] = {"s": f"ENTRY_{why}", "sec": known}
            continue
        entries[key] = {"s": "PROVEN", "st": costs.pack(state), "b": state.basis, "sec": known}
        one = _Exit(evidence, signal, readings, entry_at, state, delay)
        for code, found in exits.items():
            found[key] = one.run(code)
        paths[key] = path_figures(evidence, entry_at, state)
    return {"e": entries, "x": exits, "p": paths}


def stage(result: Mapping[str, Any], delay: int = int(research.PRIMARY["delay"])) -> dict[str, Any]:
    """How far the evidence for this signal reaches, at one delay.

    `stage` is the furthest point, `gap` why it ends there, `steps` everything
    that holds; `security` stays apart, so a missing reading is never confused
    with a missing price.
    """
    key = str(delay)
    entry = result["e"][key]
    secured = entry["sec"]["s"] == security.VERIFIED
    steps = ["SIGNAL_DETECTED", "SECURITY_VERIFIED" if secured else "SECURITY_PENDING"]
    if entry["s"] != "PROVEN":
        gap = entry["s"].removeprefix("ENTRY_")
        steps.append("MARKET_MIGRATED" if gap == "MARKET_MIGRATED" else "ENTRY_UNAVAILABLE")
        return {"stage": steps[-1], "gap": gap, "steps": steps, "security": entry["sec"]["s"]}
    steps.append("ENTRY_OBSERVABLE")
    path = result["p"][key]
    if path["seconds"] > 0:
        steps.append("POSITION_OBSERVED")
    if path["complete"] and path["changes"] == 0:
        steps.append("MARKET_INACTIVE")
    reference = result["x"][rules.REFERENCE][key]
    gap = path["gap"]
    if reference["s"] == "PRICED":
        steps.append("EXIT_OBSERVABLE")
        if path["complete"]:
            steps.append("RESEARCH_COMPLETE")
        elif gap == "MARKET_MIGRATED":
            steps.append("MARKET_MIGRATED")
    else:
        gap = reference["s"].removeprefix("EXIT_")
        steps.append(
            "MARKET_MIGRATED"
            if gap == "MARKET_MIGRATED"
            else "DATA_GAP"
            if gap in ("MESSAGES_MISSING", "CONNECTION_INTERRUPTED", "UNSUPPORTED_TRANSACTION")
            else "EXIT_UNAVAILABLE"
        )
    return {"stage": steps[-1], "gap": gap, "steps": steps, "security": entry["sec"]["s"]}


def resolved(result: Mapping[str, Any]) -> bool:
    return (
        all(e["s"] == "PROVEN" for e in result["e"].values())
        and all(x["s"] == "PRICED" for found in result["x"].values() for x in found.values())
        and all(p["complete"] for p in result["p"].values())
    )


def complete(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Fills what was open; a proven entry (with its security) or a priced exit stays.

    A later read can end the proof before an entry that was proven: then there is no
    new exit and no new path at that delay, and the kept entry keeps its old ones."""
    entries = {k: old["e"][k] if old["e"][k]["s"] == "PROVEN" else v for k, v in new["e"].items()}
    exits: dict[str, Any] = {}
    for code, found in new["x"].items():
        before = old["x"].get(code, {})
        priced = {k: v for k, v in before.items() if v["s"] == "PRICED"}
        exits[code] = {**before, **found, **priced}
    paths = {**old["p"], **new["p"], **{k: v for k, v in old["p"].items() if v["complete"]}}
    return {"e": entries, "x": exits, "p": paths}
