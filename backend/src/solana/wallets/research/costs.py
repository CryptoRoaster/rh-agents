"""One hypothetical position, priced: gross, every cost, net. Integers in lamports.

The components are differences between four simulations of the same position,
so they add up exactly and no cost is counted twice:

    gross      the market's move on the whole stake: mid prices, no cost
    trading    - protocol and creator fees of the curve (the recorded fee tier)
    impact     - the constant product's price impact of our own size
    slippage   - an allowance for trades that land in front of ours (assumption)
    network    - base fees, including failed attempts (assumption)
    priority   - priority fees, including failed attempts (assumption)
    = net

The delay is not a cost line: it already sits in the entry and exit states. Our
own entry is not fed back into the later states, which charges the impact at
both ends and is conservative. A sale never brings more than the real SOL left in
the curve; what is missing then is part of the impact, so a market that ran
empty is a counted loss and not an excluded case. The rent of the token account
(0.002 SOL) comes back when it is closed: it binds capital and is no cost.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from src.solana.wallets.analytics.market import CurveState
from src.solana.wallets.research import rules

BPS: Final = 10_000
Leg = tuple[int, int, CurveState]  # share numerator, denominator of the tokens held, state


@dataclass(frozen=True)
class Result:
    gross: int
    trading: int
    impact: int
    slippage: int
    network: int
    priority: int
    net: int
    impact_flag: bool

    def as_dict(self) -> dict[str, int]:
        return {
            "gross": self.gross,
            "trading": self.trading,
            "impact": self.impact,
            "slippage": self.slippage,
            "network": self.network,
            "priority": self.priority,
            "net": self.net,
        }


def pack(state: CurveState) -> list[Any]:
    return [state.vq, state.vt, state.rq, state.rt, state.fee_bps, state.creator_fee_bps]


def unpack(values: Sequence[Any]) -> CurveState:
    vq, vt, rq, rt, fee, creator = (int(v) for v in values)
    return CurveState(vq, vt, rq, rt, fee, creator, "STORED")


def _proceeds(
    entry: CurveState, legs: Sequence[Leg], size: int, *, fees: bool, impact: bool, haircut: int
) -> int | None:
    """What comes back for `size` lamports; None when the curve cannot fill the buy."""
    rate = entry.fee_bps + entry.creator_fee_bps if fees else 0
    paid = size * BPS // (BPS + rate)
    if impact:
        tokens = paid * entry.vt // (entry.vq + paid)
    else:
        tokens = paid * entry.vt // entry.vq
    if tokens <= 0 or tokens > entry.rt:
        return None
    held = tokens * (BPS - haircut) // BPS
    total = 0
    for index, (numerator, denominator, state) in enumerate(legs):
        part = held if index == len(legs) - 1 else held * numerator // denominator
        held -= part
        if part <= 0:
            continue
        if impact:
            out = part * state.vq // (state.vt + part)
        else:
            out = part * state.vq // state.vt
        if impact:
            out = min(out, state.rq)  # the curve cannot pay more than it holds
        if fees:
            out -= -(-out * state.fee_bps // BPS) + -(-out * state.creator_fee_bps // BPS)
        total += out * (BPS - haircut) // BPS
    return total


def settle(
    entry: CurveState, legs: Sequence[Leg], size: int, cost: str
) -> tuple[Result | None, str]:
    """The position's result under one cost model, or None with the reason."""
    haircut = rules.SLIPPAGE_BPS[cost]
    mid = _proceeds(entry, legs, size, fees=False, impact=False, haircut=0)
    fee = _proceeds(entry, legs, size, fees=True, impact=False, haircut=0)
    curve = _proceeds(entry, legs, size, fees=True, impact=True, haircut=0)
    final = _proceeds(entry, legs, size, fees=True, impact=True, haircut=haircut)
    if mid is None or fee is None or curve is None or final is None:
        return None, "CURVE_LIMIT"
    flag = size > rules.IMPACT_FLAG * max(entry.rq, 1)
    gross = mid - size
    if cost == "none":
        return Result(gross, 0, 0, 0, 0, 0, gross, flag), "PRICED"
    sold = sum(1 for numerator, _, _ in legs if numerator > 0)
    attempts = (1 + sold) * (1 + rules.FAILED_ATTEMPTS[cost]) * rules.FEE_FACTOR[cost]
    network = round(rules.BASE_FEE_LAMPORTS * attempts)
    priority = round(rules.PRIORITY_FEE_LAMPORTS * attempts)
    net = final - size - network - priority
    return (
        Result(gross, mid - fee, fee - curve, curve - final, network, priority, net, flag),
        "PRICED",
    )


def total_loss(size: int, cost: str) -> int:
    """The conservative reading of an entry whose exit is not proven."""
    if cost == "none":
        return -size
    attempts = (1 + rules.FAILED_ATTEMPTS[cost]) * rules.FEE_FACTOR[cost]
    return -size - round((rules.BASE_FEE_LAMPORTS + rules.PRIORITY_FEE_LAMPORTS) * attempts)
