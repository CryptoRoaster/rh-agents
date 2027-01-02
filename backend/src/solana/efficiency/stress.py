"""The same rules under worse conditions than the recorded ones. Pure.

Each condition changes the recorded watches or their price, never the rules: what a rule
gains must not hang on one of them. A thinner market is made by leaving out, never by
inventing: no trade, signal or wallet appears that was not recorded.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final

from src.solana.efficiency import knowledge
from src.solana.efficiency.scenarios import Prices, Setup, Trace

Pool = Mapping[str, Sequence[Trace]]
QUIET: Final = 120.0  # seconds of silence added to the end of every watch


def _each(pool: Pool, change: Callable[[Trace], Trace]) -> dict[str, list[Trace]]:
    return {kind: [change(x) for x in own] for kind, own in pool.items()}


def half_the_trades(pool: Pool) -> dict[str, list[Trace]]:
    """Every second trade is gone, with the signals and first sightings it may have made:
    of those every second one, too, because which trade made them is not in the trace."""
    return _each(
        pool,
        lambda x: replace(
            x, trades=x.trades[::2], usable=x.usable[::2], new_wallets=x.new_wallets[::2],
            signals=x.signals[::2], messages=max(0, x.messages - len(x.trades) // 2),
        ),
    )  # fmt: skip


def longer_quiet(pool: Pool) -> dict[str, list[Trace]]:
    return _each(pool, lambda x: replace(x, seconds=x.seconds + QUIET, silent=x.silent + QUIET))


def fewer_markets(pool: Pool) -> dict[str, list[Trace]]:
    """Half of the markets that traded at all are not on offer, in no class and with none of
    their watches: of a market that stays everything stays that its checks rest on."""
    trading = list(dict.fromkeys(x.mint for own in pool.values() for x in own if x.trades))
    gone = set(trading[1::2])
    return {kind: [x for x in own if x.mint not in gone] for kind, own in pool.items()}


def without_proofs(pool: Pool) -> dict[str, list[Trace]]:
    """Nobody recorded when a row could be read: no decision is shown to have known it."""

    def bare(x: Trace) -> Trace:
        nothing = {"sound_now": 0.0, "sound_fast": False, "chain_now": 0.0, "chain_fast": 0.0,
                   "own_now": 0.0, "own_fast": 0.0}  # fmt: skip
        return replace(x, signals=tuple(replace(s, **nothing) for s in x.signals))  # type: ignore[arg-type]

    return _each(pool, bare)


# key: (name, what happens to the watches, to the prices, to the rules' surroundings)
_SAME: Final[Callable[[Pool], Any]] = lambda pool: pool  # noqa: E731
# Under every one of these conditions other trades would have been seen, or other markets, or
# the same for another time, and the checks that rest on them would have said something else:
# nobody recorded what, so they are open there.
_THINNER: Final = frozenset(
    {knowledge.WATCH, knowledge.WATCHES, knowledge.WALLETS, knowledge.READING}
)
_ELSEWHERE: Final = frozenset({knowledge.WALLETS, knowledge.READING})
ALTERED: Final[dict[str, frozenset[str]]] = {
    "bytes_0.7": _THINNER, "bytes_1.3": _THINNER, "plain_x2": _THINNER, "trade_x2": _THINNER,
    "half_trades": _THINNER, "breaks_x3": _THINNER, "longer_quiet": _THINNER,
    "fewer_markets": _ELSEWHERE,
}  # fmt: skip
CASES: Final[dict[str, tuple[str, Callable[[Pool], Any], Callable[[Prices], Prices], float]]] = {
    "bytes_0.7": ("30 % weniger Bytes", _SAME, lambda p: p.times(0.7), 1),
    "bytes_1.3": ("30 % mehr Bytes", _SAME, lambda p: p.times(1.3), 1),
    "plain_x2": ("Meldungen ohne Trade doppelt so groß", _SAME,
                 lambda p: replace(p, plain=2 * p.plain), 1),
    "trade_x2": ("Meldungen mit Trade doppelt so groß", _SAME,
                 lambda p: replace(p, trade=2 * p.trade), 1),
    "half_trades": ("halb so viele Trades", half_the_trades, lambda p: p, 1),
    "breaks_x3": ("dreimal so viele Verbindungsabbrüche", _SAME, lambda p: p, 3),
    "longer_quiet": ("120 s längere Stille am Ende", longer_quiet, lambda p: p, 1),
    "fewer_markets": ("halb so viele handelnde Märkte", fewer_markets, lambda p: p, 1),
    "without_proofs": ("ohne örtliche Belege der Lesbarkeit", without_proofs, lambda p: p, 1),
}  # fmt: skip
TESTED: Final = ("S0", "S7", "S12", "S13")


def jobs(
    named: Mapping[str, tuple[str, Setup]], pool: Pool, prices: Prices, days: int
) -> list[tuple[str, Any, Setup, Prices, int]]:
    out = []
    for case, (_, change, price, breaks) in CASES.items():
        changed = change(pool)
        for key in TESTED:
            setup = named[key][1]
            setup = replace(
                setup, disconnects=breaks * setup.disconnects,
                altered=ALTERED.get(case, frozenset()),
            )  # fmt: skip
            out.append((f"{key}~{case}", changed, setup, price(prices), days))
    return out


__all__ = ["CASES", "TESTED", "jobs"]
