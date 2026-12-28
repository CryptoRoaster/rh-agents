"""What the existing follower simulation (wi-replication-v1) really compares.

Its delay curve sums every closed curve position of *every* wallet, and each
delay prices another set of them: a position counts only where the market was
proven at that delay. So the sum over delays is no curve of one strategy. This
audit prices the same positions again with the research cost components, states
the samples, and compares only the positions priced at every delay.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.analytics.metrics import closed_of
from src.solana.wallets.analytics.replication import Assumptions, _follow
from src.solana.wallets.performance import Position
from src.solana.wallets.research import costs, engine, rules, stats
from src.solana.wallets.research.history import utc
from src.solana.wallets.research.runner import Batch, _histories, _load, _trade
from src.solana.wallets.research.tape import make_tape

VERSION: Final = "wi-follower-audit-v1"


@dataclass(frozen=True)
class Priced:
    key: str
    wallet: str
    mint: str
    delay: int
    legacy: int  # wi-replication-v1's own net figure
    result: stats.Position
    wallet_net: int


def price_market(
    mint: str, batch: Batch, histories: Mapping[str, Any], size: int
) -> tuple[list[Priced], list[tuple[str, str, int, str]]]:
    """(priced positions, (key, wallet, delay, reason) of the others)."""
    tape = make_tape(mint, [_trade(r) for r in batch.trades.get(mint, [])])
    priced: list[Priced] = []
    missing: list[tuple[str, str, int, str]] = []
    assumptions = Assumptions()
    for wallet, history in histories.items():
        for number, position in enumerate(closed_of(history.positions.get(mint, []))):
            key = f"{wallet}:{mint}:{number}"
            for delay in rules.DELAYS:
                legacy, why, _ = _follow(position, tape, delay, size, assumptions)
                item = None if legacy is None else _decompose(tape, position, delay, size)
                if legacy is None or item is None:
                    # The old simulation priced it, the stricter exit rule here does not.
                    missing.append((key, wallet, delay, "EXIT_LIMIT" if why == "PRICED" else why))
                    continue
                entry_at, hold, result = item
                priced.append(
                    Priced(
                        key,
                        wallet,
                        mint,
                        delay,
                        legacy,
                        stats.Position(
                            key=key,
                            mint=mint,
                            case=key,
                            lead=wallet,
                            entry_at=entry_at,
                            exit_at=entry_at + timedelta(seconds=hold),
                            size=size,
                            impact_flag=result.impact_flag,
                            **result.as_dict(),
                        ),
                        int(position.pnl or 0),
                    )
                )
    return priced, missing


def _decompose(
    tape: Any, position: Position, delay: int, size: int
) -> tuple[datetime, int, costs.Result] | None:
    opening = next(e for e in position.events if e.side == "BUY")
    entry_at = utc(opening.at) + timedelta(seconds=delay)
    state, _ = tape.state_at(entry_at)
    out = engine._wallet_exit(tape, position, entry_at, delay)
    if state is None or out["s"] != "PRICED":
        return None
    legs = [(int(a), int(b), costs.unpack(c)) for a, b, c in out["l"]]
    result, _ = costs.settle(state, legs, size, "standard")
    return None if result is None else (entry_at, int(out["h"]), result)


def report(
    priced: Sequence[Priced],
    missing: Sequence[tuple[str, str, int, str]],
    *,
    size: int,
    now: datetime,
) -> dict[str, Any]:
    by_delay: dict[int, list[Priced]] = defaultdict(list)
    for item in priced:
        by_delay[item.delay].append(item)
    reasons: dict[int, Counter[str]] = defaultdict(Counter)
    for _, _, delay, why in missing:
        reasons[delay][why] += 1
    keys = {p.key for p in priced} | {m[0] for m in missing}
    wallets = {k.split(":")[0] for k in keys}
    shared = set.intersection(*({p.key for p in by_delay[d]} for d in rules.DELAYS))
    delays = []
    for delay in rules.DELAYS:
        items = by_delay[delay]
        entry_missing = sum(n for why, n in reasons[delay].items() if why.startswith("ENTRY"))
        same = [p for p in items if p.key in shared]
        by_wallet: Counter[str] = Counter()
        for p in items:
            by_wallet[p.wallet] += p.result.net
        losses = sorted(by_wallet.values())
        delays.append(
            {
                "delay": delay,
                "wallets": len(wallets),
                "wallets_priced": len({p.wallet for p in items}),
                "positions": len(keys),
                "entries_proven": len(keys) - entry_missing - reasons[delay]["AMM_LEG_NOT_PRICED"],
                "priced": len(items),
                "missing": dict(reasons[delay].most_common()),
                "legacy_net": sum(p.legacy for p in items),
                "wallet_net": sum(p.wallet_net for p in items),
                "figures": stats.figures([p.result for p in items], seed=f"audit|{delay}"),
                "worst_wallets_share": (
                    round(sum(losses[:10]) / sum(v for v in losses if v < 0), 4)
                    if any(v < 0 for v in losses)
                    else None
                ),
                "same_positions": {
                    "n": len(same),
                    "legacy_net": sum(p.legacy for p in same),
                    "wallet_net": sum(p.wallet_net for p in same),
                    "figures": stats.figures([p.result for p in same], seed=f"same|{delay}"),
                },
            }
        )
    return {
        "version": VERSION,
        "computed_at": now.isoformat(),
        "size": size,
        "costs": "standard",
        "population": "jede geschlossene Kurvenposition jeder Wallet, auch gleichzeitige "
        "Positionen im selben Markt: weder Strategie noch Portfolio",
        "delays": delays,
        "compared": _compare(by_delay),
    }


def _compare(by_delay: Mapping[int, Sequence[Priced]]) -> list[dict[str, Any]]:
    """Why a longer delay differs from 5 s: the same positions, the lost and the new."""
    base = {p.key: p.result.net for p in by_delay[5]}
    out = []
    for delay in rules.DELAYS[1:]:
        other = {p.key: p.result.net for p in by_delay[delay]}
        both = set(base) & set(other)
        out.append(
            {
                "from": 5,
                "to": delay,
                "both": len(both),
                "change_on_same": sum(other[k] - base[k] for k in both),
                "no_longer_priced": len(set(base) - both),
                "their_net_at_5": sum(base[k] for k in set(base) - both),
                "newly_priced": len(set(other) - both),
                "their_net": sum(other[k] for k in set(other) - both),
                "difference": sum(other.values()) - sum(base.values()),
            }
        )
    return out


async def audit(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    size: int = 100_000_000,
    wallets: Sequence[str] = (),
) -> dict[str, Any]:
    """The audit over the whole memory (read only); `wallets` adds one row each."""
    wa = t.wallet_analytics
    async with sessions() as session:
        chosen = set(
            (await session.execute(select(wa.c.address).where(wa.c.positions_closed >= 1)))
            .scalars()
            .all()
        )
        mints = list(
            (await session.execute(select(t.trades.c.mint).distinct().order_by(t.trades.c.mint)))
            .scalars()
            .all()
        )
    priced: list[Priced] = []
    missing: list[tuple[str, str, int, str]] = []
    for start in range(0, len(mints), 50):
        async with sessions() as session:
            batch = await _load(session, mints[start : start + 50])
        histories = {w: h for w, h in _histories(batch).items() if w in chosen}
        for mint in mints[start : start + 50]:
            some, gaps = price_market(mint, batch, histories, size)
            priced.extend(some)
            missing.extend(gaps)
    document = report(priced, missing, size=size, now=now)
    document["wallets"] = {
        wallet: report(
            [p for p in priced if p.wallet == wallet],
            [m for m in missing if m[1] == wallet],
            size=size,
            now=now,
        )
        for wallet in wallets
    }
    return document
