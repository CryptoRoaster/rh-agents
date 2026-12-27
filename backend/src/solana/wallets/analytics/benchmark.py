"""An isolated SYNTHETIC benchmark of the per-wallet analytics (no database, no provider).

Synthetic markets follow the bonding curve's constant product exactly (so the
chain links and the replication run as on real data); wallets buy and sell in
them at random. The data is labelled SYNTHETIC and never written anywhere.
The benchmark runs in batches of the runner's size, so memory stays bounded by
one batch, and reports wallets per second, the peak memory and a linear
extrapolation to larger counts (labelled EXTRAPOLATED).
"""

from __future__ import annotations

import random
import resource
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from src.solana.quality import INITIAL_REAL_TOKEN_RESERVES as INITIAL_REAL_TOKEN
from src.solana.quality import INITIAL_VIRTUAL_TOKEN_RESERVES as INITIAL_VIRTUAL_TOKEN
from src.solana.wallets.analytics import market as mk
from src.solana.wallets.analytics import replication as rp
from src.solana.wallets.analytics import runner as rn

LABEL: Final = "SYNTHETIC"
WALLETS_PER_BATCH: Final = 1_000
MINTS_PER_BATCH: Final = 200
START: Final = datetime(2026, 1, 1, tzinfo=UTC)
VIRTUAL_SOL: Final = 30_000_000_000


def _batch(
    seed: int, wallets: int, trades_per_wallet: int
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rng = random.Random(seed)
    names = [f"SYN{seed:06d}W{i:05d}" for i in range(wallets)]
    mints = [f"SYN{seed:06d}M{i:04d}" for i in range(MINTS_PER_BATCH)]
    rows: list[dict[str, Any]] = []
    holdings: dict[tuple[str, str], int] = {}
    slot = seed * 10_000_000
    # every wallet trades a few mints (about four trades in each), like the
    # recorded traders: buys, partial and full sells, some never sold
    per_mint: dict[str, list[str]] = {mint: [] for mint in mints}
    for name in names:
        for mint in rng.sample(mints, max(1, trades_per_wallet // 4)):
            per_mint[mint].append(name)
    for m_index, mint in enumerate(mints):
        vq, vt, rq, rt = VIRTUAL_SOL, INITIAL_VIRTUAL_TOKEN, 0, INITIAL_REAL_TOKEN
        at = START + timedelta(minutes=m_index)
        traders = per_mint[mint]
        if not traders:
            continue
        for n in range(len(traders) * 4):
            wallet = traders[rng.randrange(len(traders))]
            held = holdings.get((wallet, mint), 0)
            slot += 1
            at += timedelta(milliseconds=400 * rng.randint(1, 30))
            if held and rng.random() < 0.55:
                tokens = held if rng.random() < 0.6 else held // 2
                sol = tokens * vq // (vt + tokens)
                vq, vt, rq, rt = vq - sol, vt + tokens, rq - sol, rt + tokens
                holdings[(wallet, mint)] = held - tokens
                side, quote, amount = "SELL", sol, tokens
            else:
                spend = rng.randint(10_000_000, 2_000_000_000)
                tokens = spend * vt // (vq + spend)
                if tokens >= rt:
                    continue
                vq, vt, rq, rt = vq + spend, vt - tokens, rq + spend, rt - tokens
                holdings[(wallet, mint)] = held + tokens
                side, quote, amount = "BUY", spend, tokens
            rows.append(
                {
                    "signature": f"{mint}S{n}",
                    "event_index": 0,
                    "slot": slot,
                    "event_time": at,
                    "wallet": wallet,
                    "mint": mint,
                    "side": side,
                    "quote_mint": None,
                    "quote_amount": quote,
                    "token_amount": amount,
                    "fee": quote // 100,
                    "creator_fee": quote * 5 // 10_000,
                    "fee_bps": 95,
                    "creator_fee_bps": 5,
                    "virtual_quote_reserves": vq,
                    "virtual_token_reserves": vt,
                    "real_quote_reserves": rq,
                    "real_token_reserves": rt,
                    "curve_kind": "STANDARD",
                    "source_key": "stream:synthetic",
                }
            )
    launches = {
        mint: {"launched_at": START + timedelta(minutes=i), "basis": LABEL, "creator": None}
        for i, mint in enumerate(mints)
    }
    return rows, launches


def _peak_mib() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024, 1)


def run(wallets: int, *, trades_per_wallet: int = 12, seed: int = 7) -> dict[str, Any]:
    """Computes `wallets` synthetic wallets batch by batch; returns the timings."""
    now = START + timedelta(days=30)
    assumptions = rp.Assumptions()
    done = trades = 0
    compute_seconds = generate_seconds = 0.0
    batch = 0
    while done < wallets:
        size = min(WALLETS_PER_BATCH, wallets - done)
        started = time.perf_counter()
        rows, launches = _batch(seed * 100_000 + batch, size, trades_per_wallet)
        markets = mk.build_markets(rows, launches)
        by_wallet: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_wallet.setdefault(row["wallet"], []).append(row)
        generate_seconds += time.perf_counter() - started
        started = time.perf_counter()
        for address, own in by_wallet.items():
            context = {m: markets[m] for m in {r["mint"] for r in own}}
            rn.compute_wallet(address, own, (), frozenset(), context, {}, (), assumptions, now)
        compute_seconds += time.perf_counter() - started
        trades += len(rows)
        done += size
        batch += 1
    rate = done / compute_seconds if compute_seconds else None
    return {
        "label": LABEL,
        "wallets": done,
        "trades": trades,
        "batches": batch,
        "batch_wallets": WALLETS_PER_BATCH,
        "compute_seconds": round(compute_seconds, 2),
        "generate_seconds": round(generate_seconds, 2),
        "wallets_per_second": round(rate, 1) if rate else None,
        "peak_rss_mib": _peak_mib(),
        "extrapolated": {
            str(n): {
                "label": "EXTRAPOLATED (linear, one core)",
                "compute_hours": round(n / rate / 3600, 2) if rate else None,
            }
            for n in (10_000, 100_000, 1_000_000)
        },
        "note": (
            "incremental runs compute only wallets with new data; a full recompute happens "
            "only on a rules change"
        ),
    }


__all__ = ["LABEL", "run"]
