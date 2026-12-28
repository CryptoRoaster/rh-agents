"""Wallet intelligence analytics (schema v10): FIFO positions, money, curve math,
delayed-follower simulation, ranking, relations, validation, the incremental
runner, the activation and the cost model.

Every address, mint and trade below is SYNTHETIC (labelled fixtures); no
provider is called. PostgreSQL runs when TEST_DATABASE_URL is set.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.solana.quality import INITIAL_REAL_TOKEN_RESERVES, INITIAL_VIRTUAL_TOKEN_RESERVES
from src.solana.wallets import sql as t
from src.solana.wallets.analytics import benchmark, costmodel, operate, views
from src.solana.wallets.analytics import market as mk
from src.solana.wallets.analytics import metrics as mx
from src.solana.wallets.analytics import ranking as rk
from src.solana.wallets.analytics import relations as rl
from src.solana.wallets.analytics import replication as rp
from src.solana.wallets.analytics import runner as rn
from src.solana.wallets.analytics import validation as vd
from src.solana.wallets.performance import wallet_books, wallet_performance
from src.solana.wallets.persistence import MIGRATIONS, migrate, schema_version
from src.solana.wallets.sql import SCHEMA

T0 = datetime(2026, 12, 1, tzinfo=UTC)
SOL = 1_000_000_000
VSOL = 30_000_000_000
W = "SyntheticWa11etA1111111111111111111111111111"
X = "SyntheticWa11etB1111111111111111111111111111"


async def _no_check(connection: Any) -> None:
    """The shared test database is not named like a wallet database by design."""


@pytest.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.environ.get("TEST_DATABASE_URL")
    schema = f"test_wallet_{uuid4().hex}" if url else None
    engine = create_async_engine(
        url or f"sqlite+aiosqlite:///{tmp_path / 'wallet.db'}",
        execution_options={"schema_translate_map": {SCHEMA: schema}},
    )
    admin = create_async_engine(url) if url else None
    try:
        async with engine.begin() as connection:
            await migrate(connection, check=_no_check)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


# --- synthetic rows ----------------------------------------------------------------


def trade(
    side: str,
    tokens: int,
    sol: int,
    *,
    slot: int,
    mint: str = "MintA",
    wallet: str = W,
    fee: int = 0,
    at: datetime | None = None,
    reserves: tuple[int, int, int, int] = (VSOL, INITIAL_VIRTUAL_TOKEN_RESERVES, 0, 0),
    source: str = "stream:fixture",
) -> dict[str, Any]:
    return {
        "signature": f"sig-{mint}-{slot}",
        "event_index": 0,
        "slot": slot,
        "event_time": at or T0 + timedelta(seconds=slot),
        "wallet": wallet,
        "mint": mint,
        "side": side,
        "quote_mint": None,
        "quote_amount": sol,
        "token_amount": tokens,
        "fee": fee,
        "creator_fee": 0,
        "fee_bps": 95,
        "creator_fee_bps": 5,
        "virtual_quote_reserves": reserves[0],
        "virtual_token_reserves": reserves[1],
        "real_quote_reserves": reserves[2],
        "real_token_reserves": reserves[3],
        "curve_kind": "STANDARD",
        "source_key": source,
    }


def chain(
    steps: list[tuple[str, str, int]], *, mint: str = "MintC", start: int = 1, gap: int = 2
) -> list[dict[str, Any]]:
    """A linked curve history from the initial state: (wallet, side, amount)
    where amount is lamports for a BUY and tokens for a SELL."""
    vq, vt, rq, rt = VSOL, INITIAL_VIRTUAL_TOKEN_RESERVES, 0, INITIAL_REAL_TOKEN_RESERVES
    rows = []
    for n, (wallet, side, amount) in enumerate(steps):
        if side == "BUY":
            tokens = amount * vt // (vq + amount)
            vq, vt, rq, rt = vq + amount, vt - tokens, rq + amount, rt - tokens
            sol, tok = amount, tokens
        else:
            sol = amount * vq // (vt + amount)
            vq, vt, rq, rt = vq - sol, vt + amount, rq - sol, rt + amount
            sol, tok = sol, amount
        rows.append(
            trade(
                side,
                tok,
                sol,
                slot=start + n,
                mint=mint,
                wallet=wallet,
                at=T0 + timedelta(seconds=gap * (start + n)),
                reserves=(vq, vt, rq, rt),
            )
        )
    return rows


def books_of(rows: list[dict[str, Any]], **kw: Any) -> Any:
    return wallet_books(sorted(rows, key=lambda r: (r["slot"], r["signature"])), **kw)


# --- FIFO positions and money ------------------------------------------------------


def test_partial_sells_and_staged_buys_form_one_position_with_exact_pnl():
    rows = [
        trade("BUY", 100, 1 * SOL, slot=1, fee=10_000_000),
        trade("BUY", 100, 2 * SOL, slot=2),
        trade("SELL", 150, 3 * SOL, slot=3, fee=30_000_000),
        trade("SELL", 50, 2 * SOL, slot=4),
    ]
    (book,) = books_of(rows)
    (position,) = book.positions
    assert position.status == "CLOSED"
    assert position.buys == 2 and position.sells == 2
    # cost: 1 SOL + fee 0.01 for 100, 2 SOL for 100; proceeds 3 - 0.03 + 2
    assert position.cost == 1_010_000_000 + 2 * SOL
    assert position.pnl == (3 * SOL - 30_000_000 + 2 * SOL) - (1_010_000_000 + 2 * SOL)


def test_a_sale_without_observed_buy_has_unknown_basis_never_zero():
    rows = [trade("SELL", 100, 1 * SOL, slot=1)]
    (book,) = books_of(rows)
    assert book.positions == [] or book.positions[0].status == "UNKNOWN_BASIS"
    assert book.proceeds_unknown_basis == 1 * SOL
    assert book.realized == 0  # nothing matched: no invented gain


def test_a_position_emptied_beyond_its_buys_is_no_round_trip():
    # found by the independent cross-check: bought 100, sold 370 (270 of unknown basis)
    rows = [trade("BUY", 100, 1 * SOL, slot=1), trade("SELL", 370, 4 * SOL, slot=2)]
    (book,) = books_of(rows)
    (position,) = book.positions
    assert position.status == "PARTIAL_BASIS" and position.unmatched_tokens == 270
    assert book.closed == []  # no closed position, no win
    assert book.realized == 4 * SOL * 100 // 370 - 1 * SOL  # the matched part only
    assert book.proceeds_unknown_basis == 4 * SOL * 270 // 370
    summary = wallet_performance(W, rows)
    assert summary["positions_closed"] == 0 and summary["positions_partial_basis"] == 1


def test_an_open_position_is_kept_at_cost_not_worthless():
    (book,) = books_of([trade("BUY", 100, 1 * SOL, slot=1)])
    (position,) = book.positions
    assert position.status == "OPEN"
    assert position.open_cost == 1 * SOL
    assert position.pnl is None
    metrics = mx.wallet_metrics(
        W, [book], now=T0 + timedelta(days=1), first_trade=T0, last_trade=T0, trade_days=1
    )
    assert metrics["unrealized"]["status"] == "NOT_VALUED"
    assert metrics["realized"]["net_lamports"] is None


def test_roi_uses_the_sold_tokens_cost_basis_and_profit_factor_needs_losses():
    rows = [
        trade("BUY", 100, 1 * SOL, slot=1, mint="M1"),
        trade("SELL", 100, 2 * SOL, slot=2, mint="M1"),
        trade("BUY", 100, 1 * SOL, slot=3, mint="M2"),
        trade("SELL", 100, 3 * SOL, slot=4, mint="M2"),
    ]
    books = books_of(rows)
    m = mx.wallet_metrics(W, books, now=T0, first_trade=T0, last_trade=T0, trade_days=1)
    assert m["realized"]["closed_net_lamports"] == 3 * SOL
    assert m["realized"]["closed_roi"] == "1.5000"
    assert m["realized"]["profit_factor"] is None
    assert m["realized"]["profit_factor_note"].startswith("NO_LOSS")
    assert m["realized"]["hit_rate"] == "1.0000"
    assert m["concentration"]["net_without_top1_lamports"] == 1 * SOL


def test_realized_net_matches_the_fifo_of_the_trader_table():
    rows = [
        trade("BUY", 100, 1 * SOL, slot=1, mint="M1"),
        trade("SELL", 40, 1 * SOL, slot=2, mint="M1"),  # partial sale, still open
        trade("BUY", 100, 1 * SOL, slot=3, mint="M2"),
        trade("SELL", 100, SOL // 2, slot=4, mint="M2"),
    ]
    books = books_of(rows)
    m = mx.wallet_metrics(W, books, now=T0, first_trade=T0, last_trade=T0, trade_days=1)
    fifo = wallet_performance(W, sorted(rows, key=lambda r: r["slot"]))
    assert m["realized"]["net_lamports"] == fifo["realized_observed_lamports"]
    assert m["realized"]["closed_net_lamports"] == -(SOL // 2)
    assert m["realized"]["partial_sales_of_open_positions_lamports"] == SOL - 400_000_000


def test_drawdown_and_streaks_are_exact():
    worst, curve = mx.drawdown([5, -3, -4, 10, -1])
    assert curve == [5, 2, -2, 8, 7]
    assert worst == 7


def test_bootstrap_is_deterministic_and_needs_three_mints():
    rows = []
    for i in range(6):
        rows += [
            trade("BUY", 100, SOL, slot=10 * i + 1, mint=f"M{i}"),
            trade("SELL", 100, SOL + (i - 2) * 10_000_000, slot=10 * i + 2, mint=f"M{i}"),
        ]
    closed = mx.closed_of(mx.positions_of(books_of(rows)))
    first, second = mx.bootstrap(W, closed), mx.bootstrap(W, closed)
    assert first == second and first["status"] == "COMPUTED"
    assert first["net_low_lamports"] <= first["net_high_lamports"]
    assert mx.bootstrap(W, closed[:2])["status"] != "COMPUTED"


def test_benjamini_hochberg_controls_many_tests():
    p = {f"w{i}": (i + 1) / 50 for i in range(50)}  # what chance alone gives
    assert rk.benjamini_hochberg(p) == set()
    p["strong"] = 0.0001
    assert rk.benjamini_hochberg(p) == {"strong"}
    # a lone p of 0.0055 among 58 tests is not enough (the snapshot's best wallet)
    many = {f"w{i}": 0.5 for i in range(57)} | {"best": 0.0055}
    assert rk.benjamini_hochberg(many) == set()


# --- curve math, proven states, no look-ahead ------------------------------------


def test_buy_and_sell_fill_follow_the_constant_product_with_fees():
    state = mk.CurveState(
        VSOL, INITIAL_VIRTUAL_TOKEN_RESERVES, 0, INITIAL_REAL_TOKEN_RESERVES, 95, 5, "TEST"
    )
    fill = mk.buy_fill(state, SOL)
    assert fill is not None
    net = SOL * 10_000 // (10_000 + 100)
    assert fill[0] == net * INITIAL_VIRTUAL_TOKEN_RESERVES // (VSOL + net)
    assert mk.sell_fill(state, fill[0]) is None  # no real SOL in the curve yet
    after = mk.CurveState(
        VSOL + net,
        INITIAL_VIRTUAL_TOKEN_RESERVES - fill[0],
        net,
        INITIAL_REAL_TOKEN_RESERVES - fill[0],
        95,
        5,
        "TEST",
    )
    proceeds = mk.sell_fill(after, fill[0])
    assert proceeds is not None and proceeds < SOL  # the round trip costs both fees


def test_state_needs_a_proven_successor_and_unknown_gaps_stay_unknown():
    rows = chain([("a", "BUY", SOL), ("b", "BUY", SOL), ("c", "BUY", SOL)])
    market = mk.build_markets(rows, {})["MintC"]
    state, reason = market.state_at(T0 + timedelta(seconds=3))
    assert reason == "PROVEN" and state is not None
    _, after_last = market.state_at(T0 + timedelta(seconds=100))
    assert after_last == "NO_PROVEN_SUCCESSOR"  # nothing proves no trade followed
    broken = [rows[0], rows[2]]  # the middle trade is missing
    gap = mk.build_markets(broken, {})["MintC"]
    assert gap.state_at(T0 + timedelta(seconds=3))[1] == "NO_PROVEN_SUCCESSOR"
    assert not gap.window_proven(T0, T0 + timedelta(seconds=7))
    assert market.window_proven(T0, T0 + timedelta(seconds=6))


def test_the_follower_enters_after_the_delay_and_never_sees_later_prices():
    steps = [("lead", "BUY", SOL)] + [(f"o{i}", "BUY", SOL // 2) for i in range(40)]
    first = chain(steps, gap=1)
    tokens = first[0]["token_amount"]
    later = [(f"t{i}", "BUY", SOL // 10) for i in range(10)]  # prove the exit state
    rows = chain([*steps, ("lead", "SELL", tokens), *later], gap=1)
    markets = mk.build_markets(rows, {})
    lead = [r for r in rows if r["wallet"] == "lead"]
    result = rp.replication(mx.positions_of(books_of(lead)), markets, rp.Assumptions())
    d5 = result["delays"]["5"]
    assert d5["closed_curve_positions"] == 1
    figure = d5["by_size"]["0.100000000"]
    assert figure["priced_positions"] == 1
    # five later buys raised the price before the follower could enter: its
    # return is below the lead's on the same position
    assert int(figure["net_lamports"]) * 10 < int(figure["wallet_net_same_positions_lamports"])
    assert d5["status"] == rp.UNKNOWN  # one position is no evidence
    # without the later trades the exit state is not proven: no price is assumed
    bare = mk.build_markets(chain([*steps, ("lead", "SELL", tokens)], gap=1), {})
    unproven = rp.replication(mx.positions_of(books_of(lead)), bare, rp.Assumptions())
    assert unproven["delays"]["5"]["unpriced_reasons"] == {"EXIT_NO_PROVEN_SUCCESSOR": 1}
    assert rp.MIN_FEASIBLE_SECONDS <= 5


# --- ranking ------------------------------------------------------------------------


def _metrics_for(results: list[int], mints: int | None = None) -> dict[str, Any]:
    rows = []
    for i, pnl in enumerate(results):
        mint = f"M{i % (mints or len(results))}"
        at = T0 + timedelta(hours=6 * i)
        rows += [
            trade("BUY", 100, SOL, slot=10 * i + 1, mint=mint, at=at),
            trade("SELL", 100, SOL + pnl, slot=10 * i + 2, mint=mint, at=at + timedelta(minutes=1)),
        ]
    books = books_of(rows)
    return mx.wallet_metrics(
        W,
        books,
        now=T0 + timedelta(days=30),
        first_trade=T0,
        last_trade=T0 + timedelta(days=10),
        trade_days=10,
    )


QUALITY = {"matched_sell_share": "1.0", "fee_coverage": "1.0", "unsupported_movements": 0}


def _dims(
    metrics: dict[str, Any], significant: bool = False, now: datetime = T0 + timedelta(days=30)
) -> dict[str, Any]:
    return rk.dimensions(
        metrics=metrics,
        quality=QUALITY,
        replication={"delays": {}},
        relations=[],
        funding_analysed=False,
        significant=significant,
        last_trade_at=T0 + timedelta(days=10),
        now=now,
    )


def test_insufficient_data_is_never_positive_and_missing_dimensions_are_not_neutral():
    dims = _dims(_metrics_for([5 * SOL, SOL]))
    assert dims["PERFORMANCE"]["level"] == "INSUFFICIENT_EVIDENCE"
    assert dims["NETWORK_RISK"]["level"] in ("UNKNOWN", "INSUFFICIENT_EVIDENCE")
    assert dims["REPRODUCIBILITY"]["level"] == "INSUFFICIENT_EVIDENCE"
    assert dims["PERFORMANCE"]["missing"] or dims["PERFORMANCE"]["basis"]


def test_one_big_win_does_not_qualify_and_does_not_lead():
    results = [-50_000_000] * 24 + [20 * SOL]
    metrics = _metrics_for(results, mints=10)
    dims = _dims(metrics)
    assert metrics["concentration"]["net_without_top1_lamports"] < 0
    assert dims["PERFORMANCE"]["level"] not in ("STRONG", "MODERATE")
    q = rk.qualification(metrics=metrics, quality=QUALITY, significant=False)
    assert q["qualified"] is False
    assert q["checks"]["net_without_top3_positive"] is False


def test_watch_state_keeps_insufficient_and_new_apart():
    metrics = _metrics_for([SOL])
    state, reason = rk.watch_state(
        dims=_dims(metrics, now=T0 + timedelta(days=10, hours=1)),
        qualified=False,
        closed=1,
        first_known_at=T0,
        previous=None,
        in_pending_snapshot=False,
        validated=False,
        recent_net=None,
        now=T0 + timedelta(days=10, hours=1),
    )
    assert state in ("INSUFFICIENT_DATA", "NEW", "PRELIMINARY")
    assert state not in ("QUALIFIED", "VALIDATED") and reason


# --- relations ----------------------------------------------------------------------


def test_same_slot_buys_count_only_outside_crowded_slots_and_repeated_mints():
    rows = []
    slot = 1
    for m in range(3):
        rows += [
            trade("BUY", 1, SOL, slot=slot, mint=f"R{m}", wallet="pa"),
            trade("BUY", 1, SOL, slot=slot, mint=f"R{m}", wallet="pb"),
        ]
        rows[-1]["signature"] += "b"
        slot += 10
    crowded = [
        trade("BUY", 1, SOL, slot=500, mint="R9", wallet=f"c{i}")
        for i in range(rl.CROWDED_SLOT + 2)
    ]
    for i, r in enumerate(crowded):
        r["signature"] += str(i)
    markets = mk.build_markets(rows + crowded, {})
    hints = rl.relation_hints(
        markets, traders=frozenset({"pa", "pb"} | {f"c{i}" for i in range(9)}), now=T0
    )
    kinds = {(h["kind"], tuple(h["members"])) for h in hints}
    assert ("SAME_SLOT_BUYS", ("pa", "pb")) in kinds
    assert all("c0" not in h["members"] for h in hints)
    assert all(h["counter"] for h in hints)


def test_a_funding_hub_is_not_a_cluster():
    edges = [
        {"source_address": "hub", "target_address": f"w{i}", "signature": f"s{i}"}
        for i in range(rl.HUB_FAN_OUT + 5)
    ]
    hints = rl.relation_hints(
        {}, traders=frozenset(f"w{i}" for i in range(200)), edges=edges, now=T0
    )
    assert not [h for h in hints if h["kind"] == "SHARED_FUNDER"]


# --- validation ---------------------------------------------------------------------


def test_forward_result_uses_only_market_recordings_after_the_snapshot():
    start = T0 + timedelta(hours=1)
    rows = [
        trade("BUY", 100, SOL, slot=1, at=T0),  # before the snapshot
        trade("SELL", 100, 2 * SOL, slot=2, at=start + timedelta(minutes=5)),
        trade("BUY", 100, SOL, slot=3, mint="F", at=start + timedelta(minutes=1)),
        trade("SELL", 100, 3 * SOL, slot=4, mint="F", at=start + timedelta(minutes=2)),
        trade(
            "BUY", 100, SOL, slot=5, mint="P", at=start + timedelta(minutes=1), source="provider:x"
        ),
        trade(
            "SELL",
            100,
            9 * SOL,
            slot=6,
            mint="P",
            at=start + timedelta(minutes=2),
            source="provider:x",
        ),
    ]
    result = vd.forward_result(rows, start=start, end=start + timedelta(hours=24))
    assert result["closed"] == 1
    assert result["net_lamports"] == 2 * SOL


def test_horizons_are_not_shortened():
    taken = T0
    assert not vd.due(taken, 24, taken + timedelta(hours=24, minutes=59))
    assert vd.due(taken, 24, taken + timedelta(hours=25))


# --- runner: incremental, idempotent, isolated ------------------------------------


async def _seed(sessions: async_sessionmaker[AsyncSession], rows: list[dict[str, Any]]) -> None:
    now = T0 + timedelta(days=2)
    async with sessions.begin() as session:
        await session.execute(
            insert(t.sources),
            [
                {
                    "source_key": key,
                    "kind": "FIXTURE",
                    "label": "synthetic",
                    "fingerprint": "0" * 64,
                    "provenance": {},
                    "first_imported_at": now,
                    "is_fixture": True,
                }
                for key in sorted({r["source_key"] for r in rows})
            ],
        )
        await session.execute(
            insert(t.trades),
            [
                {
                    **r,
                    "chain": "solana",
                    "event_digest": "0" * 64,
                    "ix_name": "buy" if r["side"] == "BUY" else "sell",
                    "decoder": "fixture",
                    "known_at": r["event_time"],
                    "imported_at": now,
                    "is_fixture": True,
                }
                for r in rows
            ],
        )
        wallets: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            wallets.setdefault(r["wallet"], []).append(r)
        await session.execute(
            insert(t.wallet_activity),
            [
                {
                    "chain": "solana",
                    "address": address,
                    "address_kind": "SIGNING_KEY",
                    "first_trade_at": min(r["event_time"] for r in own),
                    "last_trade_at": max(r["event_time"] for r in own),
                    "first_known_at": min(r["event_time"] for r in own),
                    "last_known_at": max(r["event_time"] for r in own),
                    "first_imported_at": now,
                    "first_source_key": own[0]["source_key"],
                    "sources": [own[0]["source_key"]],
                    "trades": len(own),
                    "buys": sum(r["side"] == "BUY" for r in own),
                    "sells": sum(r["side"] == "SELL" for r in own),
                    "mints": len({r["mint"] for r in own}),
                    "active_days": 1,
                    "bot_flags": [],
                    "analysis_state": "NONE",
                    "next_need": "NONE",
                    "priority": 0,
                    "updated_at": now,
                    "is_fixture": True,
                }
                for address, own in wallets.items()
            ],
        )


def _synthetic_rows() -> list[dict[str, Any]]:
    rows, _ = benchmark._batch(3, 60, 12)
    for r in rows:
        r["source_key"] = "stream:fixture"
    return rows


async def test_the_runner_is_incremental_idempotent_and_isolates_errors(sessions, monkeypatch):
    rows = _synthetic_rows()
    await _seed(sessions, rows)
    now = T0 + timedelta(days=40)
    first = await rn.run(sessions, now=now, trigger="TEST", fixture=True)
    assert first.failed == 0 and first.computed == len({r["wallet"] for r in rows})
    async with sessions() as session:
        stored = (
            await session.execute(select(func.count()).select_from(t.wallet_analytics))
        ).scalar()
    assert stored == first.computed
    again = await rn.run(sessions, now=now + timedelta(minutes=5), trigger="TEST", fixture=True)
    assert again.computed == 0  # nothing new: nothing recomputed

    # one new trade marks only its wallet stale
    wallet = rows[0]["wallet"]
    extra = dict(rows[0], signature="sig-extra", slot=rows[-1]["slot"] + 1)
    async with sessions.begin() as session:
        await session.execute(
            insert(t.trades).values(
                **extra,
                chain="solana",
                event_digest="1" * 64,
                ix_name="buy",
                decoder="fixture",
                known_at=extra["event_time"],
                imported_at=now + timedelta(minutes=10),
                is_fixture=True,
            )
        )
        await session.execute(
            update(t.wallet_activity)
            .where(t.wallet_activity.c.address == wallet)
            .values(updated_at=now + timedelta(minutes=10))
        )
    original = rn.compute_wallet

    def failing(address: str, *args: Any, **kw: Any) -> dict[str, Any]:
        if address == wallet:
            raise RuntimeError("synthetic failure")
        return original(address, *args, **kw)

    monkeypatch.setattr(rn, "compute_wallet", failing)
    third = await rn.run(sessions, now=now + timedelta(minutes=15), trigger="TEST", fixture=True)
    assert third.failed >= 1
    async with sessions() as session:
        error = (
            await session.execute(
                select(t.wallet_analytics.c.error).where(t.wallet_analytics.c.address == wallet)
            )
        ).scalar()
        others = (
            await session.execute(
                select(func.count())
                .select_from(t.wallet_analytics)
                .where(t.wallet_analytics.c.error.is_not(None))
            )
        ).scalar()
    assert error and "synthetic failure" in error
    assert others == 1


async def test_snapshots_are_immutable_and_validation_waits(sessions):
    await _seed(sessions, _synthetic_rows())
    now = T0 + timedelta(days=40)
    report = await rn.run(sessions, now=now, trigger="TEST", fixture=True)
    assert report.snapshot is not None
    async with sessions() as session:
        before = (await session.execute(select(t.rank_snapshot_members))).all()
    later = await rn.run(sessions, now=now + timedelta(hours=2), trigger="TEST", fixture=True)
    assert later.snapshot is None  # one per day
    async with sessions() as session:
        after = (await session.execute(select(t.rank_snapshot_members))).all()
        results = (await session.execute(select(t.validation_results))).all()
    assert before == after
    assert results == []  # 24 h are not over
    found = await views.validation(sessions, now=now + timedelta(hours=2))
    assert found["snapshots"][0]["horizons"][0]["status"] == "VALIDATION_PENDING"


async def test_views_read_the_persisted_rows_and_the_contract_lists_only_validated(sessions):
    await _seed(sessions, _synthetic_rows())
    now = T0 + timedelta(days=40)
    await rn.run(sessions, now=now, trigger="TEST", fixture=True)
    overview = await views.overview(sessions, now=now)
    assert overview["available"] and overview["figures"]["analysed"] > 0
    assert {d["key"] for d in overview["definitions"]} >= {"evaluable", "fifo_sufficient"}
    page = await views.ranking(sessions, now=now, view="all", sort="closed", limit=5)
    assert page["total"] >= len(page["rows"]) > 0
    assert [r["rank"] for r in page["rows"]] == list(range(1, len(page["rows"]) + 1))
    qualified = await views.ranking(sessions, now=now, view="qualified")
    assert qualified["total"] == 0 and qualified["empty_reason"]
    detail = await views.wallet(sessions, page["rows"][0]["address"])
    assert detail is not None and detail["summary"]["address"] == page["rows"][0]["address"]
    assert await views.wallet(sessions, "SyntheticMissing11111111111111111111111111") is None
    contract = await views.contract(sessions, now=now)
    assert contract["status"] == "NO_VALIDATED_WALLETS" and contract["signals"] == []
    assert contract["mode"] == "READ_ONLY"
    with pytest.raises(ValueError):
        await views.ranking(sessions, now=now, sort="drop table")


async def test_views_say_when_the_schema_is_older(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'old.db'}",
        execution_options={"schema_translate_map": {SCHEMA: None}},
    )
    try:
        async with engine.begin() as connection:
            await migrate(connection, check=_no_check)
            await connection.execute(
                t.schema_versions.delete().where(t.schema_versions.c.version >= 10)
            )
            assert await schema_version(connection) == 9
        found = await views.overview(async_sessionmaker(engine), now=T0)
        assert found["available"] is False and "10" in found["reason"]
    finally:
        await engine.dispose()


def test_schema_v11_is_the_newest_migration():
    assert len(MIGRATIONS) == 12 and MIGRATIONS[-1].version == 12


# --- activation and controller cycle -----------------------------------------------


async def test_the_cycle_runs_only_after_an_audited_activation_within_limits(sessions):
    await _seed(sessions, _synthetic_rows())
    now = T0 + timedelta(days=40)
    assert (await operate.cycle(sessions, None, now=now))["state"] == "DISABLED"
    with pytest.raises(operate.ActivationRefused):
        await operate.enable(sessions, operator="", now=now)
    with pytest.raises(operate.ActivationRefused):
        await operate.enable(sessions, operator="op", now=now, interval_seconds=10)
    await operate.enable(sessions, operator="op", now=now, reason="test")
    ran = await operate.cycle(sessions, None, now=now)
    assert ran["state"] == "RAN"
    assert (await operate.cycle(sessions, None, now=now + timedelta(seconds=60)))[
        "state"
    ] == "WAITING"
    await operate.disable(sessions, operator="op", now=now + timedelta(hours=1))
    assert (await operate.cycle(sessions, None, now=now + timedelta(hours=2)))[
        "state"
    ] == "DISABLED"
    async with sessions() as session:
        audit = (
            (
                await session.execute(
                    select(t.analytics_runs.c.state).where(
                        t.analytics_runs.c.state.in_(("ENABLED", "DISABLED"))
                    )
                )
            )
            .scalars()
            .all()
        )
    assert sorted(audit) == ["DISABLED", "ENABLED"]


# --- cost model --------------------------------------------------------------------


def test_the_cost_model_keeps_the_conservative_reservation_in_force():
    assert costmodel.CONSERVATIVE.reservation("getTransaction") == 10
    assert costmodel.CALIBRATED.reservation("getTransaction") == 2
    assert costmodel.CALIBRATED.reservation("someNewMethod") == costmodel.CONSERVATIVE_UNKNOWN


def test_the_calibration_report_separates_the_hypotheses():
    usage = costmodel.usage_by_method(
        [
            {
                "method": "getTransaction",
                "outcome": "OK",
                "request_sent": True,
                "count": 100,
                "reserved": 1000,
            },
            {
                "method": "getSignaturesForAddress",
                "outcome": "ANSWERED",
                "request_sent": True,
                "count": 20,
                "reserved": 200,
            },
            {
                "method": "getMultipleAccounts",
                "outcome": "OK",
                "request_sent": True,
                "count": 30,
                "reserved": 30,
            },
            {
                "method": "getTransaction",
                "outcome": "HTTP_429",
                "request_sent": True,
                "count": 5,
                "reserved": 50,
            },
        ]
    )
    assert usage["getTransaction"]["answered"] == 100 and usage["getTransaction"]["unbilled"] == 5
    report = costmodel.calibration_report(usage)
    assert report["predicted_if_billed_1"] == 150
    assert report["predicted_if_worst_case"] == 100 * 10 + 20 * 10 + 30
    assert report["verdict"] == "AWAITING_DASHBOARD_READING"
    assert (
        costmodel.calibration_report(usage, dashboard_delta=151)["verdict"] == "SUPPORTS_BILLED_1"
    )
    assert (
        costmodel.calibration_report(usage, dashboard_delta=1230)["verdict"]
        == "SUPPORTS_WORST_CASE"
    )
    assert costmodel.calibration_report(usage, dashboard_delta=600)["verdict"] == "INCONCLUSIVE"


def test_the_worst_case_guard_caps_requests_at_the_plans_daily_share():
    cap = costmodel.worst_case_requests_per_day({"getTransaction": 1.0})
    assert cap == (1_000_000 // 31 - costmodel.OTHER_CONSUMERS_DAY) // 10
    rows = costmodel.projection(
        {"items": 10, "new": {"listing": 100, "fetch": 1000, "accounts": 10}},
        open_items=100,
        items_per_wallet=2.0,
        evaluable_share=0.2,
    )
    calibrated = [r for r in rows if r["model"] == costmodel.CALIBRATED.version]
    assert all(r["needs_approval"] for r in calibrated)
    mix = {"getSignaturesForAddress": 10, "getTransaction": 100, "getMultipleAccounts": 10}
    guard = costmodel.worst_case_requests_per_day(mix)
    for r in calibrated:
        # even if every history call cost its worst case, a day stays in the plan
        assert r["items_per_day"] * r["requests_per_item"] <= guard + 1
        assert r["worst_case_guard_applied"]


def test_the_synthetic_benchmark_is_labelled_and_bounded():
    found = benchmark.run(200, trades_per_wallet=8)
    assert found["label"] == "SYNTHETIC" and found["wallets"] == 200
    assert found["extrapolated"]["1000000"]["label"].startswith("EXTRAPOLATED")


# --- API (read only, before /wallets/{address}) -----------------------------------


async def test_the_api_serves_the_analytics_read_only(sessions, live_sessions):
    import httpx

    from src.solana.api import create_app

    rows = _synthetic_rows()
    await _seed(sessions, rows)
    now = T0 + timedelta(days=40)
    await rn.run(sessions, now=now, trigger="TEST", fixture=True)
    app = create_app(live_sessions, wallet_sessions=sessions, clock=lambda: now)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            overview = (await client.get("/api/solana/wallets/intelligence")).json()
            assert overview["available"] is True and overview["figures"]["analysed"] > 0
            page = (
                await client.get(
                    "/api/solana/wallets/intelligence/ranking",
                    params={"view": "all", "rank_sort": "closed", "limit": 3},
                )
            ).json()
            assert len(page["rows"]) == 3 and page["sort"] == "closed"
            assert (
                await client.get(
                    "/api/solana/wallets/intelligence/ranking", params={"rank_sort": "nope"}
                )
            ).status_code == 422
            assert (
                await client.get("/api/solana/wallets/intelligence/ranking", params={"limit": 500})
            ).status_code == 422
            for path in ("relations", "validation", "contract", "costs"):
                found = await client.get(f"/api/solana/wallets/intelligence/{path}")
                assert found.status_code == 200 and found.json()["available"] is True
            from src.solana.live.fixture import key

            missing = await client.get(f"/api/solana/wallets/intelligence/wallet/{key('absent')}")
            assert missing.status_code == 404
            assert (
                await client.get("/api/solana/wallets/intelligence/wallet/not-an-address")
            ).status_code == 422
            assert (await client.post("/api/solana/wallets/intelligence")).status_code == 405
