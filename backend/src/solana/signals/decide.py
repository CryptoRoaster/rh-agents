"""From a trigger to a candidate, and from a candidate to its decisions. Pure.

A candidate is what was known when the signal became available. It is decided
then, and again only when a new safety reading arrives while it is still valid:
each of these is a decision of its own with its own moment. When the validity
ends with evidence still missing, the signal expires.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.signals import agents, execution, gates, measure, rules, scoring
from src.solana.signals.contracts import (
    ExecutionEstimate,
    MarketSnapshot,
    Provenance,
    SecuritySnapshot,
    SignalCandidate,
    SignalDecision,
    State,
    Status,
    Tally,
    WalletSnapshot,
)
from src.solana.signals.marketport import Reading
from src.solana.signals.measure import Subject, Trigger
from src.solana.wallets.analytics.market import MarketTrade
from src.solana.wallets.research.tape import Security

WINDOWS: Final = {
    "A": 60,
    "B": 60,
    "C": 60,
    "D": int(rules.D["window"]),
    "E": int(rules.E["window"]),
}
REFERENCES: Final = {"A": 300, "B": 300, "C": 300, "D": int(rules.D["volume_reference"]), "E": 3600}
RECENT: Final = 300
BEFORE_SECONDS: Final = 3_600
BEFORE_POINTS: Final = 80
TOO_LATE: Final = "KNOWN_TOO_LATE"
FINAL: Final = (State.REJECTED, State.EXPIRED, State.PAPER_SIGNAL)


def episode(at: datetime) -> str:
    """The interval of time in which signals of one token are one opportunity."""
    return str(int(at.timestamp()) // rules.EPISODE)


def key_of(strategy: str, mint: str, trade: MarketTrade) -> str:
    return rules.digest_of(
        [
            rules.VERSION, strategy, rules.STRATEGIES[strategy]["variant"], mint, trade.signature,
            trade.event_index,
        ]
    )  # fmt: skip


def security_of(readings: Sequence[Security], moment: datetime, now: datetime) -> SecuritySnapshot:
    """The newest reading that was available at `moment`."""
    known = [r for r in readings if r.known_at <= moment]
    newest = max(known, key=lambda r: r.known_at) if known else None
    status, reason = gates.security_status(newest, moment)
    if newest is None:
        later = any(r.known_at > moment for r in readings)
        origin = Provenance("wi_market_security", moment, moment, None, now, "UNKNOWN", False, None)
        return SecuritySnapshot(
            origin, status, ("ONLY_LATER_EVIDENCE" if later else reason or "NOT_CHECKED",)
        )
    origin = Provenance(
        newest.source_key or "wi_market_security",
        newest.known_at,
        newest.known_at,
        newest.known_at,
        now,
        "MEASURED",
        newest.verdict in ("PASS", "FAIL"),
        int((moment - newest.known_at).total_seconds()),
    )
    reasons = tuple(newest.reasons) if status is not Status.STALE else ("EXPIRED",)
    return SecuritySnapshot(origin, status, reasons, dict(newest.facts))


def _wallets(
    subject: Subject,
    voices: Mapping[str, Sequence[MarketTrade]],
    at: datetime,
    available_at: datetime,
    now: datetime,
) -> list[WalletSnapshot]:
    found: list[WalletSnapshot] = []
    for group, own in sorted(voices.items()):
        amounts: dict[str, int] = {}
        for trade in own:
            amounts[trade.wallet] = amounts.get(trade.wallet, 0) + trade.quote_amount
        for wallet, amount in sorted(amounts.items()):
            history = subject.histories.get(wallet)
            prior = None if history is None else history.before(at)
            origin = Provenance(
                "wi_trades", at, available_at, at, now,
                "MEASURED" if prior is not None and prior.known_then else "RECONSTRUCTED",
                prior is not None, int((available_at - at).total_seconds()),
            )  # fmt: skip
            found.append(
                WalletSnapshot(
                    origin,
                    wallet,
                    group,
                    0 if prior is None else prior.closed,
                    0 if prior is None else prior.net,
                    0 if prior is None else prior.net_without_top,
                    prior is not None and prior.known_then,
                    amount,
                )
            )
    return found


def _before(subject: Subject, index: int, known_by: datetime) -> list[list[float]]:
    """The trades of the hour before recorded by then, relative to the signal's price."""
    view = subject.view
    lo, price = view.since(index, BEFORE_SECONDS), view.price[index]
    if not price:
        return []
    points = [
        [round(view.stamp[i] - view.stamp[index], 1), round(view.price[i] / price - 1, 5)]
        for i in range(lo, index + 1)
        if subject.known_at(subject.tape.trades[i]) <= known_by
    ]
    if len(points) > BEFORE_POINTS:
        step = len(points) / BEFORE_POINTS
        kept = {int(i * step) for i in range(BEFORE_POINTS)} | {len(points) - 1}
        points = [p for i, p in enumerate(points) if i in kept]
    return points


def candidate(
    subject: Subject, trigger: Trigger, readings: Sequence[Security], market: Reading, *,
    now: datetime,
) -> SignalCandidate:  # fmt: skip
    """Everything the decision may use, as it was at the trigger."""
    tape, index = subject.tape, trigger.index
    trade = tape.trades[index]
    seconds = WINDOWS[trigger.strategy]
    facts = dict(trigger.facts) or measure.window(subject, index, seconds)
    lo = int(facts.pop("from"))
    # Every trade a check reads, not only the window of the trigger: the decision is made
    # when the last of them was here.
    reach = max(
        seconds + REFERENCES[trigger.strategy], rules.MANIPULATION_WINDOW, rules.PHASE["window"],
        RECENT,
    )  # fmt: skip
    first = max(min(lo, subject.view.since(index, reach)) - 1, 0)
    used = tape.trades[first : index + 1]
    available_at = max(trade.at, *(subject.known_at(t) for t in used))
    earlier = sum(1 for t in tape.trades[:first] if subject.known_at(t) > available_at)
    shape = measure.phase(subject, index)
    wide = measure.window(subject, index, max(seconds, rules.MANIPULATION_WINDOW))
    age, basis = subject.age(trade.at, available_at)
    migrated = subject.migrated_at is not None and subject.migrated_at <= trade.at
    kind = measure.market_class(age, basis, migrated, market.classes)
    recent_proven = subject.view.proven(index, RECENT)
    creator = subject.creator_at(available_at)
    involved = {t.wallet for own in trigger.voices.values() for t in own}
    features = {
        **{k: v for k, v in facts.items() if k != "proven"},
        "window_proven": facts["proven"],
        "top_buyer_share": wide["top_buyer_share"],
        "round_trip_share": wide["round_trip_share"],
        "course_proven": wide["proven"],
        "volume_ratio": measure.volume_ratio(subject, index, seconds, REFERENCES[trigger.strategy]),
        "recent_trades": subject.recent(trade.at, RECENT, available_at),
        "recent_proven": recent_proven,
        "creator": creator,
        "creator_sold": subject.creator_sold(index, available_at),
        # A trade that arrived later was a gap at the decision.
        "creator_course_proven": bool(
            tape._starts_initial and tape.proven_since(index) == 0 and not earlier
        ),
        # Known at the signal: who of them had already sold again.
        "wallets_out": len({t.wallet for t in used if t.side == "SELL"} & involved),
        "phase_flags": shape["flags"],
        "phase_reason": shape["reason"],
        "price": subject.view.price[index],
        "price_before": _before(subject, index, available_at),
        "imported_later": earlier,
        "age_basis": basis,
    }
    usd = market.current.get("liquidity_usd")
    snapshot = MarketSnapshot(
        Provenance(
            "wi_trades", trade.at, available_at, trade.at, now,
            "MEASURED" if not earlier else "RECONSTRUCTED", bool(facts["proven"]),
            int((available_at - trade.at).total_seconds()),
        ),
        mint=tape.mint,
        venue="PUMP_CURVE",
        market_kind=trade.curve_kind,
        pool=subject.pool,
        age_seconds=age,
        age_basis=basis,
        price=subject.view.price[index],
        liquidity_lamports=trade.rq,
        liquidity_usd=None if usd is None else float(usd),
        steps=subject.tally(trade.at, rules.STEP, 12, available_at),
        hours=subject.tally(trade.at, rules.HOUR, 24, available_at),
        market_class=kind,
        phase=shape["phase"],
        market_intelligence=market.as_dict(),
    )  # fmt: skip
    return SignalCandidate(
        key=key_of(trigger.strategy, tape.mint, trade),
        strategy=trigger.strategy,
        variant=rules.STRATEGIES[trigger.strategy]["variant"],
        mint=tape.mint,
        signal_at=trade.at,
        available_at=available_at,
        episode=episode(trade.at),
        trigger=trade.signature,
        lead=trigger.lead,
        wallets=_wallets(subject, trigger.voices, trade.at, available_at, now),
        market=snapshot,
        security=security_of(readings, available_at, now),
        execution=execution.estimate(subject.state(index), trade.at, available_at, now),
        features=features,
        dependence=trigger.dependence,
    )


def mode_of(c: SignalCandidate, now: datetime) -> str:
    """LIVE only if it was decided within minutes and from what was here by then."""
    prompt = (now - c.available_at).total_seconds() <= rules.LIVE_SECONDS
    timely = (c.available_at - c.signal_at).total_seconds() <= rules.LIVE_SECONDS
    return "LIVE" if prompt and timely else "RECONSTRUCTED"


def decide(
    c: SignalCandidate,
    readings: Sequence[Security],
    record: scoring.Record,
    *,
    now: datetime,
    mode: str,
    after: datetime | None = None,
) -> list[SignalDecision]:
    """The decisions of a candidate up to `now`; with `after`, only the later ones."""
    valid_until = c.signal_at + timedelta(seconds=rules.VALID_SECONDS[c.strategy])
    end = max(valid_until, c.available_at)
    moments = [c.available_at]
    moments += sorted({r.known_at for r in readings if c.available_at < r.known_at <= end})
    found: list[SignalDecision] = []

    def recorded(moment: datetime) -> str:
        """A decision written long after its moment is a reconstruction, also when the
        signal itself was seen live: its outcome could already be known."""
        late = (now - moment).total_seconds() > rules.LIVE_SECONDS
        return "RECONSTRUCTED" if mode == "LIVE" and late else mode

    for moment in moments:
        if moment > now:
            break
        if after is not None and moment <= after:
            continue
        found.append(_judge(c, readings, record, moment, valid_until, now, recorded(moment)))
        if found[-1].state is State.PAPER_SIGNAL and moment > valid_until:
            # Known only when it was over: nobody could have acted on it in time.
            found[-1] = replace(found[-1], state=State.EXPIRED, reason=TOO_LATE)
        if found[-1].state is not State.WAITING_FOR_EVIDENCE:
            return found
    if now > end:
        last = found[-1] if found else _judge(c, readings, record, end, valid_until, now, mode)
        found.append(
            replace(
                last,
                state=State.EXPIRED,
                reason=f"VALIDITY_ENDED;{last.reason}",
                decided_at=end,
                mode=recorded(end),
            )
        )
    return found


def _judge(
    c: SignalCandidate, readings: Sequence[Security], record: scoring.Record, moment: datetime,
    valid_until: datetime, now: datetime, mode: str,
) -> SignalDecision:  # fmt: skip
    seen = replace(c, security=security_of(readings, moment, now))
    seen.known_by(moment)
    history = record.before(c.strategy, c.market.market_class, moment)
    checks = gates.check(seen)
    state, reason = gates.verdict(checks)
    scored = scoring.score(seen, history, moment)
    enough = history.cases >= rules.MIN_CASES
    return SignalDecision(
        key=c.key,
        state=state,
        reason=reason,
        decided_at=moment,
        mode=mode,
        gates=checks,
        score=scored["score"],
        score_possible=scored["possible"],
        components=scored["components"],
        agents=agents.judge(seen, checks, scored, state, moment, valid_until),
        valid_until=valid_until,
        rules_version=rules.VERSION,
        expected={
            "status": "COMPUTED" if enough else "NOT_COMPUTABLE",
            "mean": history.mean if enough else None,
            "low": history.low if enough else None,
            "high": history.high if enough else None,
            "cases": history.cases,
            "tokens": history.tokens,
            "scope": history.market_class,
            "unresolved": history.unresolved,
            "until": history.provenance.available_at,
            "as_of": history.provenance.computed_at,
            "priority": scored["priority"],
            "missing_points": scored["missing_points"],
        },
    )


def invalidated(
    c: SignalCandidate, readings: Sequence[Security], subject: Subject, start: datetime,
    until: datetime,
) -> tuple[datetime, str] | None:  # fmt: skip
    """What ended a hypothetical signal before its entry, from what was here by then. A
    sale of the creator counts whenever it happened: between the trigger and a later
    decision no check has seen it. One imported after the entry ends nothing: dropping
    the case then would be a selection by its outcome."""
    found = [(r.known_at, "SECURITY_FAILED") for r in readings if r.verdict == "FAIL"]
    creator = c.features.get("creator")
    if creator is not None:
        found += [
            (max(t.at, subject.known_at(t), start + timedelta(microseconds=1)), "CREATOR_SOLD")
            for t in subject.tape.trades
            if t.side == "SELL" and t.wallet == creator
        ]
    inside = [(at, why) for at, why in found if start < at <= until]
    return min(inside) if inside else None


# ------------------------------------------------------------------------- stored form


def _origin(value: Mapping[str, Any]) -> Provenance:
    times = {
        k: None if value[k] is None else datetime.fromisoformat(value[k])
        for k in ("event_at", "available_at", "measured_at", "computed_at")
    }
    return Provenance(**{**value, **times})


def restore(document: Mapping[str, Any]) -> SignalCandidate:
    """A stored candidate, exactly as it was judged first."""
    d = dict(document)
    market = dict(d["market"])
    for name in ("steps", "hours"):
        market[name] = None if market[name] is None else Tally(**market[name])
    estimate = {**d["execution"], "provenance": _origin(d["execution"]["provenance"])}
    security = {**d["security"], "provenance": _origin(d["security"]["provenance"])}
    security["status"] = Status(security["status"])
    return SignalCandidate(
        **{
            **d,
            "signal_at": datetime.fromisoformat(d["signal_at"]),
            "available_at": datetime.fromisoformat(d["available_at"]),
            "wallets": [
                WalletSnapshot(**{**w, "provenance": _origin(w["provenance"])})
                for w in d["wallets"]
            ],
            "market": MarketSnapshot(**{**market, "provenance": _origin(market["provenance"])}),
            "security": SecuritySnapshot(**security),
            "execution": ExecutionEstimate(**estimate),
        }
    )
