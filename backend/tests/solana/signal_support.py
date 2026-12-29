"""Synthetic markets for the Signal Intelligence tests. Everything here is a FIXTURE."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from src.solana.signals import decide, execution, gates, measure, rules, scoring
from src.solana.signals.contracts import SignalCandidate, SignalDecision
from src.solana.signals.marketport import Reading
from src.solana.signals.measure import Hint, Subject, Trigger
from src.solana.wallets.exits.evidence import Watch, build
from src.solana.wallets.research.tape import Security
from tests.solana.test_strategy_research import (
    MINT,
    Step,
    at,
    histories,
    recorded,
    tape_of,
    wallet,
)
from tests.solana.test_strategy_research import _track_record as track_record
from tests.solana.test_wallet_analytics import SOL, T0

CREATOR = wallet(19)
FILLER = wallet(18)
LATER = T0 + timedelta(days=9)
FACTS: dict[str, object] = {
    "token_program": gates.PROGRAMS[1],
    "top10_share_excl_curve": "0.21",
    "creator_among_top": False,
    "creator_held_share": "0.01",
}
ESTABLISHED = Reading(
    "AVAILABLE",
    classes={"ESTABLISHED": True, "PERSISTENT": True, "OLDER_LIQUID": True},
    current={"liquidity_usd": 250_000.0},
)
NOTHING = Reading("UNAVAILABLE", "MARKET_INTELLIGENCE_NOT_INSTALLED")


def reading(second: float, verdict: str = "PASS", **facts: object) -> Security:
    reasons = () if verdict == "PASS" else ("MINT_AUTHORITY_ACTIVE",)
    return Security(at(second), verdict, reasons, {**FACTS, **facts}, "observe:fixture")


def subject(
    rows: Sequence[dict[str, Any]],
    *,
    hints: Sequence[Hint] = (),
    prior: Sequence[Any] = (),
    creator: str | None = CREATOR,
    age: timedelta = timedelta(hours=30),
    watched: float | None = 600,
    known: Mapping[tuple[str, int], datetime] | None = None,
    hours: int = 24,
) -> Subject:
    """`watched` is how long after its last trade the market was still observed."""
    tape = tape_of(list(rows))
    tape.creator = creator
    first, last = rows[0]["event_time"], rows[-1]["event_time"]
    watches = (
        [] if watched is None
        else [Watch(first - timedelta(seconds=5), last + timedelta(seconds=watched), "ENDED")]
    )  # fmt: skip
    tape.watches = [(w.start, w.end) for w in watches]
    earlier = [first - timedelta(hours=n) for n in range(hours)]
    return Subject(
        build(tape, watches=watches),
        histories([*rows, *prior]),
        hints,
        known=known or {},
        times=[(x, x) for x in [*earlier, *(r["event_time"] for r in rows)]],
        launched_at=first - age,
        launch_basis="LAUNCH_FEED",
        first_seen_at=first,
    )


def deep_start(second: float) -> list[Step]:
    """The curve of a market that already holds 70 SOL."""
    return [(wallet(17), "BUY", 70 * SOL, second)]


def filler(start: float, end: float, gap: float = 240, amount: int = SOL // 5) -> list[Step]:
    """Steady small trading of one wallet: activity without another buyer."""
    steps: list[Step] = []
    second, number = start, 0
    while second < end:
        steps.append((FILLER, "BUY", amount + number, second))
        second, number = second + gap, number + 1
    return steps


def consensus_market(
    *, buyers: Sequence[int] = (1, 2, 3, 4), amount: int = SOL, after: Sequence[Step] = ()
) -> list[dict[str, Any]]:
    """Two hours of steady trading, then several wallets buy within ten minutes."""
    steps = [
        *deep_start(-7_300),
        *filler(-7_000, 0),
        *((wallet(n), "BUY", amount, 30.0 + 60 * i) for i, n in enumerate(buyers)),
        *after,
    ]
    return recorded(steps)


def accumulation_market(after: Sequence[Step] = ()) -> list[dict[str, Any]]:
    """Three wallets keep buying a little for an hour while the price hardly moves."""
    quarter = SOL // 4
    steps = [
        *deep_start(-7_300),
        *filler(-7_000, -200, amount=SOL // 100),
        *((wallet(1), "BUY", quarter, 100.0 + 400 * n) for n in range(3)),
        *((wallet(2), "BUY", quarter, 1_500.0 + 100 * n) for n in range(1)),
        *((wallet(2), "BUY", quarter, 2_000.0 + 300 * n) for n in range(3)),
        *((wallet(3), "BUY", quarter, 2_100.0 + 300 * n) for n in range(3)),
        *((wallet(4), "BUY", quarter, 2_200.0 + 300 * n) for n in range(2)),
        *((wallet(5), "BUY", quarter, 3_000.0 + 100 * n) for n in range(2)),
        *after,
    ]
    return recorded(sorted(steps, key=lambda s: s[3]))


def winners(*numbers: int) -> list[dict[str, Any]]:
    """Closed gains of these wallets in other markets, each trade with its own signature."""
    return [
        {**r, "signature": f"{r['signature']}-{n}"}
        for n in numbers
        for r in track_record(wallet(n), wins=4)
    ]


def found(
    s: Subject, trigger: Trigger, readings: Sequence[Security] = (), market: Reading = ESTABLISHED,
    now: datetime = LATER,
) -> SignalCandidate:  # fmt: skip
    return decide.candidate(s, trigger, list(readings), market, now=now)


def judged(
    s: Subject, trigger: Trigger, readings: Sequence[Security] = (), market: Reading = ESTABLISHED,
    record: scoring.Record | None = None, now: datetime = LATER,
) -> tuple[SignalCandidate, list[SignalDecision]]:  # fmt: skip
    c = found(s, trigger, readings, market, now)
    decisions = decide.decide(
        c, list(readings), record or scoring.Record(), now=now, mode=decide.mode_of(c, now)
    )
    return c, decisions


def after(s: Subject, c: SignalCandidate, now: datetime = LATER) -> dict[str, Any]:
    return execution.outcome(
        s.evidence, base=execution.base_moment(c.signal_at, c.available_at), price=c.market.price,
        groups={w.address: w.group for w in c.wallets}, now=now,
    )  # fmt: skip


def status(decision: SignalDecision, key: str) -> str:
    return next(str(g["status"]) for g in decision.gates if g["key"] == key)


def lead_trigger(s: Subject, who: str) -> Trigger:
    """Strategy A on the first buy of one wallet, as the frozen protocol raises it."""
    index = next(i for i, t in enumerate(s.tape.trades) if t.wallet == who and t.side == "BUY")
    trade = s.tape.trades[index]
    group = s.groups_at(trade.at).find(who)
    return Trigger("A", index, {group: [trade]}, (), {}, who)


__all__ = [
    "CREATOR",
    "ESTABLISHED",
    "LATER",
    "MINT",
    "NOTHING",
    "SOL",
    "T0",
    "Hint",
    "accumulation_market",
    "after",
    "at",
    "consensus_market",
    "deep_start",
    "filler",
    "found",
    "judged",
    "lead_trigger",
    "measure",
    "reading",
    "recorded",
    "rules",
    "status",
    "subject",
    "track_record",
    "wallet",
    "winners",
]
