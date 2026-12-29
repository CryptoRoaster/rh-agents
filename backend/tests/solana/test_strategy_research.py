"""Strategy research (schema v11): the recorded market, what was known when,
costs, the strategies' signals and exits, books and statistics, the incremental
runner, the forward validation, the activation, the views and their API.

Every address, mint and trade below is SYNTHETIC; no provider is called.
PostgreSQL runs when TEST_DATABASE_URL is set.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.solana.quality import INITIAL_REAL_TOKEN_RESERVES, INITIAL_VIRTUAL_TOKEN_RESERVES
from src.solana.wallets import sql as t
from src.solana.wallets.analytics import costmodel
from src.solana.wallets.analytics import operate as analytics_operate
from src.solana.wallets.analytics.market import CurveState, market_trade
from src.solana.wallets.persistence import migrate
from src.solana.wallets.research import (
    book,
    costs,
    engine,
    evidence,
    follower,
    operate,
    rules,
    runner,
    stats,
    views,
)
from src.solana.wallets.research.history import build as build_history
from src.solana.wallets.research.tape import Security, make_tape
from src.solana.wallets.sql import SCHEMA
from tests.solana.test_wallet_analytics import SOL, T0, VSOL, _no_check, _seed, trade

LAUNCHD = Path(__file__).resolve().parents[3] / "ops" / "wallet-enrichment" / "launchd.sh"
MINT = "SyntheticMint1111111111111111111111111111111"
Step = tuple[str, str, int, float]  # wallet, side, lamports (BUY) or tokens (SELL), second


def wallet(n: int) -> str:
    return f"SynthWa11et{'ABCDEFGHJKLMNPQRSTUVWXYZ'[n]}".ljust(43, "1")


@pytest.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.environ.get("TEST_DATABASE_URL")
    schema = f"test_research_{uuid4().hex}" if url else None
    db = create_async_engine(
        url or f"sqlite+aiosqlite:///{tmp_path / 'research.db'}",
        execution_options={"schema_translate_map": {SCHEMA: schema}},
    )
    admin = create_async_engine(url) if url else None
    views._cache.clear()
    try:
        async with db.begin() as connection:
            await migrate(connection, check=_no_check)
        yield async_sessionmaker(db, expire_on_commit=False)
    finally:
        await db.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


def recorded(
    steps: list[Step], *, mint: str = MINT, slot: int = 1, start: datetime = T0, tag: str = ""
) -> list[dict[str, Any]]:
    """A linked curve recording from the initial state."""
    vq, vt, rq, rt = VSOL, INITIAL_VIRTUAL_TOKEN_RESERVES, 0, INITIAL_REAL_TOKEN_RESERVES
    rows = []
    for n, (who, side, amount, second) in enumerate(steps):
        if side == "BUY":
            tokens = amount * vt // (vq + amount)
            sol = amount
            vq, vt, rq, rt = vq + sol, vt - tokens, rq + sol, rt - tokens
        else:
            tokens = amount
            sol = amount * vq // (vt + amount)
            vq, vt, rq, rt = vq - sol, vt + tokens, rq - sol, rt + tokens
        row = trade(
            side,
            tokens,
            sol,
            slot=slot + n,
            mint=mint,
            wallet=who,
            at=start + timedelta(seconds=second),
            reserves=(vq, vt, rq, rt),
        )
        rows.append({**row, "signature": f"sig-{mint}-{tag}{slot + n}"})
    return rows


def growing(second: float = 0, buyers: int = 12, gap: float = 10, first: int = 0) -> list[Step]:
    return [
        (wallet((first + n) % 20), "BUY", 600_000_000 + 10_000_000 * n, second + gap * n)
        for n in range(buyers)
    ]


def tape_of(rows: list[dict[str, Any]], **kw: Any) -> Any:
    return make_tape(str(rows[0]["mint"]), [market_trade(r) for r in rows], **kw)


def at(second: float) -> datetime:
    return T0 + timedelta(seconds=second)


def passed(second: float = -10, verdict: str = "PASS") -> Security:
    return Security(at(second), verdict, ())


def histories(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by.setdefault(row["wallet"], []).append({"known_at": row["event_time"], **row})
    return {who: build_history(who, own) for who, own in by.items()}


def computed(
    rows: list[dict[str, Any]],
    extra: list[dict[str, Any]] | None = None,
    hints: Any = (),
    **kw: Any,
) -> list[dict[str, Any]]:
    kw.setdefault("security", [passed()])
    return engine.compute(
        tape_of(rows, **kw),
        histories([*rows, *(extra or [])]),
        engine.Groups(hints),
        protocol="test",
        known={},
    )


def of(rows: list[dict[str, Any]], variant: str) -> list[dict[str, Any]]:
    return [r for r in rows if r["variant"] == variant]


# --- costs --------------------------------------------------------------------------

DEEP = CurveState(80 * SOL, 400_000_000_000_000, 50 * SOL, 200_000_000_000_000, 95, 30, "TEST")
UP = CurveState(100 * SOL, 320_000_000_000_000, 70 * SOL, 120_000_000_000_000, 95, 30, "TEST")


@pytest.mark.parametrize("cost", rules.COSTS)
@pytest.mark.parametrize("size", rules.SIZES)
def test_the_cost_parts_add_up_exactly_so_nothing_is_counted_twice(cost, size):
    found, why = costs.settle(DEEP, [(1, 2, UP), (1, 1, DEEP)], size, cost)
    assert why == "PRICED" and found is not None
    parts = found.trading + found.impact + found.slippage + found.network + found.priority
    assert found.net == found.gross - parts
    assert (parts == 0) == (cost == "none")


def test_a_position_matches_the_constant_product_by_hand():
    size = 100_000_000
    paid = Fraction(size * 10_000, 10_125)  # 95 + 30 basis points on top
    tokens = paid * DEEP.vt / (DEEP.vq + paid) * Fraction(99, 100)
    out = tokens * UP.vq / (UP.vt + tokens)
    back = out * Fraction(10_000 - 125, 10_000) * Fraction(99, 100)
    attempts = 2 * Fraction(11, 10)
    expected = back - size - attempts * (rules.BASE_FEE_LAMPORTS + rules.PRIORITY_FEE_LAMPORTS)
    found, _ = costs.settle(DEEP, [(1, 1, UP)], size, "standard")
    assert found is not None and abs(found.net - expected) <= 5  # rounding per step
    assert found.gross > found.net > 0


def test_a_round_trip_at_one_price_loses_exactly_the_costs_and_stress_loses_more():
    standard, _ = costs.settle(DEEP, [(1, 1, DEEP)], 100_000_000, "standard")
    stress, _ = costs.settle(DEEP, [(1, 1, DEEP)], 100_000_000, "stress")
    assert standard is not None and stress is not None
    assert abs(standard.gross) <= 1 and standard.net < 0
    assert stress.net < standard.net


def test_a_sale_never_pays_more_than_the_curve_holds_and_an_unfillable_buy_is_refused():
    empty = CurveState(80 * SOL, DEEP.vt, 10_000_000, DEEP.rt, 95, 30, "TEST")
    found, _ = costs.settle(DEEP, [(1, 1, empty)], 500_000_000, "standard")
    assert found is not None and found.net < -480_000_000
    dry = CurveState(DEEP.vq, DEEP.vt, DEEP.rq, 1_000, 95, 30, "TEST")
    assert costs.settle(dry, [(1, 1, UP)], 100_000_000, "standard") == (None, "CURVE_LIMIT")


def test_an_unproven_exit_reads_as_a_total_loss_including_the_fees():
    assert costs.total_loss(SOL, "none") == -SOL
    assert costs.total_loss(SOL, "stress") < costs.total_loss(SOL, "standard") < -SOL


# --- the recorded market ------------------------------------------------------------


def test_silence_counts_only_while_the_market_was_subscribed():
    rows = recorded(growing(buyers=3))
    last = 20.0
    assert tape_of(rows).state_at(at(last + 30)) == (None, "NO_PROVEN_SUCCESSOR")
    watched = tape_of(rows, watches=[(at(-5), at(last + 60))])
    state, why = watched.state_at(at(last + 30))
    assert why == "PROVEN" and state.basis == "OBSERVED_SILENCE"
    assert state.vq == rows[-1]["virtual_quote_reserves"]
    assert watched.state_at(at(last + 58))[0] is None  # a message may still be on its way
    late = tape_of(rows, watches=[(at(last + 10), at(last + 90))])
    assert late.state_at(at(last + 30))[0] is None  # subscribed too late: a gap


def test_a_missing_trade_leaves_the_price_unknown_and_never_interpolated():
    rows = recorded(growing(buyers=6))
    del rows[3]
    tape = tape_of(rows, watches=[(at(-5), at(300))])
    assert tape.state_at(at(15))[0] is not None
    assert tape.state_at(at(25)) == (None, "NO_PROVEN_SUCCESSOR")


def test_security_counts_only_what_was_known_then():
    rows = recorded(growing(buyers=3))
    limit = rules.SECURITY_MAX_AGE_SECONDS
    later = tape_of(rows, security=[passed(50)])
    assert later.security_at(at(10), limit) == ("UNKNOWN", {"reason": "ONLY_LATER_EVIDENCE"})
    assert tape_of(rows).security_at(at(10), limit)[0] == "UNKNOWN"
    old = tape_of(rows, security=[passed(-limit - 100)])
    assert old.security_at(at(10), limit)[0] == "UNKNOWN"
    bad = tape_of(rows, security=[passed(-limit - 100, "FAIL")])
    assert bad.security_at(at(10), limit)[0] == "FAIL"  # an old failure stays one
    turned = tape_of(rows, security=[passed(-10), passed(5, "FAIL")])
    assert turned.security_at(at(4), limit)[0] == "PASS"
    assert turned.security_at(at(6), limit)[0] == "FAIL"


# --- no look-ahead ------------------------------------------------------------------


def _mixed() -> list[Step]:
    steps = growing(buyers=14, gap=9)
    held = 5_000_000_000_000
    return [
        *steps,
        (wallet(1), "SELL", held, 130),
        (wallet(2), "SELL", held, 140),
        *growing(second=180, buyers=8, gap=6, first=5),
        (wallet(3), "SELL", held, 240),
    ]


@pytest.mark.parametrize("cut", (8, 14, 17, 21))
def test_a_signal_never_depends_on_what_happened_later(cut):
    rows = recorded(_mixed())
    prior = _track_record(wallet(4), wins=4)
    full = computed(rows, prior)
    early = computed(rows[:cut], prior)
    until = rows[cut - 1]["event_time"]

    def shape(found: list[dict[str, Any]]) -> list[Any]:
        return [
            (r["variant"], r["trigger_signature"], r["cohort"], r["pattern"], r["features"])
            for r in found
            # RANDOM draws a moment per interval by hash: no price is involved
            if r["signal_at"] <= until and r["variant"] != "RANDOM"
        ]

    assert shape(early) == shape(full)
    assert shape(early)


def test_the_entry_price_is_the_state_after_the_delay_not_a_later_one():
    rows = recorded(growing(buyers=14))
    signal = of(computed(rows), "B3_60")[0]
    second = (signal["signal_at"] - T0).total_seconds()
    for delay in rules.DELAYS:
        entry = signal["outcomes"]["e"][str(delay)]
        if entry["s"] != "PROVEN":
            continue
        seen = [r for r in rows if r["event_time"] <= at(second + delay)][-1]
        assert entry["st"][0] == seen["virtual_quote_reserves"]


def _track_record(who: str, *, wins: int, factor: float = 2.0) -> list[dict[str, Any]]:
    """Closed positions of `who` in other markets before T0."""
    rows = []
    for n in range(wins):
        start = T0 - timedelta(hours=2 + n)
        common = {"mint": f"Prior{n}".ljust(43, "1"), "wallet": who}
        rows.append(trade("BUY", 1_000, SOL, slot=-1_000 + 10 * n, at=start, **common))
        rows.append(
            trade(
                "SELL",
                1_000,
                int(SOL * factor),
                slot=-999 + 10 * n,
                at=start + timedelta(seconds=60),
                **common,
            )
        )
    return rows


def test_a_wallets_record_ends_before_the_signal():
    who = wallet(4)
    rows = _track_record(who, wins=3)
    history = histories(rows)[who]
    last_close = max(r["event_time"] for r in rows)
    assert history.before(last_close).closed == 2  # closing now is not "before"
    assert history.before(last_close + timedelta(seconds=1)).cohort == "SUCCESS"
    assert history.before(T0 - timedelta(days=1)).cohort == "NO_HISTORY"
    late = [{**r, "known_at": T0 + timedelta(hours=1)} for r in rows]
    assert build_history(who, late).before(T0).known_then is False


def test_a2_needs_a_positive_record_and_losers_are_the_control_group():
    rows = recorded(growing())
    won = computed(rows, _track_record(wallet(4), wins=3))
    lost = computed(rows, _track_record(wallet(4), wins=3, factor=0.5))
    thin = computed(rows, _track_record(wallet(4), wins=2))
    assert [r["lead_wallet"] for r in of(won, "A2")] == [wallet(4)]
    assert of(lost, "A2") == [] and len(of(lost, "A2_CONTROL")) == 1
    assert of(thin, "A2") == [] and of(thin, "A2_CONTROL") == []


# --- independence -------------------------------------------------------------------


def test_presumed_related_buyers_are_one_voice_and_no_hint_is_no_proof():
    rows = recorded(growing(buyers=3))
    names = [wallet(0), wallet(1), wallet(2)]
    (free,) = of(computed(rows), "B3_60")
    assert free["features"]["consensus"]["voices"] == 3
    assert free["features"]["consensus"]["independence"] == "PRESUMED"
    assert of(computed(rows, hints=[names[:2]]), "B3_60") == []
    assert of(computed(rows, creator=names[0]), "B3_60") == []
    same_slot = [{**r, "slot": 7} for r in rows]
    assert of(computed(same_slot), "B3_60") == []


def test_one_buyer_buying_three_times_is_activity_not_consensus():
    rows = recorded([(wallet(0), "BUY", SOL, 5.0 * n) for n in range(4)])
    found = computed(rows)
    assert of(found, "B3_60") == [] and len(of(found, "B_ACT")) == 1


# --- strategy A: partial sales, open positions --------------------------------------


def test_a_full_copy_follows_partial_sales_after_the_delay():
    who = wallet(4)
    steps = growing(buyers=6, gap=5)
    rows = recorded(steps)
    held = next(r["token_amount"] for r in rows if r["wallet"] == who)
    steps += [(who, "SELL", held // 2, 60), (who, "SELL", held - held // 2, 90)]
    steps += growing(second=95, buyers=8, gap=12, first=8)
    rows = recorded(steps)
    (signal,) = [r for r in of(computed(rows), "A1") if r["lead_wallet"] == who]
    out = signal["outcomes"]["x"]["WALLET"]["5"]
    assert out["s"] == "PRICED" and [leg[:2] for leg in out["l"]] == [[held // 2, held], [1, 1]]
    assert out["h"] == 95 - 20 - 5  # last sale + delay, less the entry
    seen = [r for r in rows if r["event_time"] <= at(65)][-1]
    assert out["l"][0][2][0] == seen["virtual_quote_reserves"]


def test_a_wallet_still_holding_leaves_the_copy_open_and_never_drops_it():
    rows = recorded(growing())
    signals = of(computed(rows), "A1")
    case = _case(signals[0], exit_code="WALLET")
    made = book.build("A1", [case], book.Params(delay=30))
    result = book.summary(made, book.Params(delay=30))
    assert result["funnel"]["EXIT_UNKNOWN"] == 1 and result["still_open"] == 1
    assert result["figures"]["positions"] == 0
    assert result["worst_case_net"] == costs.total_loss(100_000_000, "standard")


# --- exits --------------------------------------------------------------------------


def test_an_exit_after_a_gap_is_unknown_even_if_the_first_part_looked_good():
    rows = recorded(growing(buyers=20, gap=8))
    del rows[12]  # between entry and the 120 s exit
    signal = of(computed(rows, watches=[(at(-5), at(400))]), "B3_60")[0]
    exits = signal["outcomes"]["x"]
    entry = 16 + 30  # third buyer at 16 s, 30 s delay; the lost trade was at 96 s
    assert signal["outcomes"]["e"]["30"]["s"] == "PROVEN"
    # +25 % was reached before the gap: that trigger is proven, later ones are not
    assert exits["RISK"]["30"]["s"] == "PRICED" and entry + exits["RISK"]["30"]["h"] - 30 < 96
    for code in ("CREATOR", "FADE", "TRAIL"):
        assert exits[code]["30"]["s"] == "EXIT_PATH_NOT_PROVEN"


def test_a_stop_sells_one_delay_after_the_trigger_not_at_it():
    steps = growing(buyers=8, gap=5)
    tokens = 90_000_000_000_000
    steps += [(wallet(9), "SELL", tokens, 60), (wallet(10), "SELL", tokens, 70)]
    steps += growing(second=75, buyers=12, gap=10, first=3)
    rows = recorded(steps)
    signal = of(computed(rows), "B3_60")[0]
    out = signal["outcomes"]["x"]["RISK"]["15"]
    entry = (signal["signal_at"] - T0).total_seconds() + 15
    base = signal["outcomes"]["e"]["15"]["st"]
    price = base[0] / base[1]
    trigger = next(
        r
        for r in rows
        if r["event_time"] > at(entry)
        and not (0.8 < r["virtual_quote_reserves"] / r["virtual_token_reserves"] / price < 1.25)
    )
    assert out["w"] == "STOP"
    assert out["h"] == (trigger["event_time"] - at(entry)).total_seconds() + 15


# --- books --------------------------------------------------------------------------


def _case(row: dict[str, Any], *, exit_code: str = "T60", delay: str = "30", **kw: Any) -> Any:
    facts = {
        "key": row["signal_key"],
        "variant": row["variant"],
        "mint": row["mint"],
        "signal_at": row["signal_at"],
        "case": row["case_key"],
        "lead": row["lead_wallet"],
        "overlap": row["overlap"],
        "security": row["security"],
        "market_kind": row["market_kind"],
        "entry": row["outcomes"]["e"][delay],
        "exit": row["outcomes"]["x"].get(exit_code, {}).get(delay),
    }
    return book.Case(**{**facts, **kw})


def _made(n: int, **kw: Any) -> Any:
    """A counted case; `up` makes it a win."""
    up = kw.pop("up", True)
    facts: dict[str, Any] = {
        "key": f"k{n:03d}",
        "variant": "M",
        "mint": f"mint{n}",
        "signal_at": at(300.0 * n),
        "case": f"mint{n}:1",
        "lead": None,
        "overlap": False,
        "security": "PASS",
        "market_kind": "STANDARD",
        "entry": {"s": "PROVEN", "st": costs.pack(DEEP)},
        "exit": {"s": "PRICED", "l": [[1, 1, costs.pack(UP if up else DEEP)]], "h": 60},
    }
    return book.Case(**{**facts, **kw})


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({}, "COUNTED"),
        ({"security": "UNKNOWN"}, "SECURITY_UNKNOWN"),
        ({"security": "FAIL"}, "SECURITY_FAILED"),
        ({"market_kind": "MAYHEM"}, "UNSUPPORTED_MARKET"),
        ({"overlap": True}, "OVERLAPPING"),
        ({"entry": {"s": "ENTRY_NO_PROVEN_SUCCESSOR"}}, "ENTRY_UNKNOWN"),
        ({"exit": {"s": "EXIT_NO_PROVEN_SUCCESSOR"}}, "EXIT_UNKNOWN"),
        ({"exit": None}, "EXIT_UNKNOWN"),
        ({"late": True}, "LATE_INFORMATION"),
    ],
)
def test_every_signal_has_one_reason_and_the_reasons_add_up(change, reason):
    cases = [_made(1), _made(2, **change)]
    made = book.build("M", cases, book.Params())
    assert made.judged[1].reason == reason
    result = book.summary(made, book.Params())
    assert sum(result["funnel"].values()) == result["signals"] == 2


def test_the_theoretical_basis_admits_unknown_but_never_failed_security():
    params = book.Params(basis="theoretical")
    cases = [_made(1, security="UNKNOWN"), _made(2, security="FAIL")]
    assert [j.reason for j in book.build("M", cases, params).judged] == [
        "COUNTED",
        "SECURITY_FAILED",
    ]


def test_the_book_never_holds_more_than_its_limit():
    cases = [_made(n, signal_at=at(n)) for n in range(rules.MAX_OPEN_POSITIONS + 2)]
    made = book.build("M", cases, book.Params())
    assert made.funnel()["CAPITAL_LIMIT"] == 2
    top = stats.figures(made.positions, seed="x")["peak_capital"]
    assert top == rules.MAX_OPEN_POSITIONS * 100_000_000


def test_the_common_sample_keeps_only_cases_every_book_has():
    a = book.build("A2", [_made(1), _made(2)], book.Params())
    b = book.build("B3_60", [_made(2), _made(3)], book.Params())
    shared = book.common_cases({"A2": a, "B3_60": b})
    assert shared == {"mint2:1"}
    left = book.restrict(a, shared)
    assert [p.mint for p in left.positions] == ["mint2"]
    assert left.funnel()["OTHER_SAMPLE"] == 1
    assert book.common_cases({}) == set()


# --- statistics ---------------------------------------------------------------------


def test_figures_are_exact_and_nothing_evaluated_is_not_zero():
    assert stats.figures([], seed="x") == {"positions": 0, "status": "NO_EVALUATED_POSITION"}
    made = book.build("M", [_made(1), _made(2, up=False), _made(3, up=False)], book.Params())
    nets = [p.net for p in made.positions]
    found = stats.figures(made.positions, seed="x")
    assert found["net"] == sum(nets) and found["hit_rate"] == round(1 / 3, 4)
    assert found["max_drawdown"] == -(nets[1] + nets[2]) and found["losing_streak"] == 2
    assert found["without_top1"] == nets[1] + nets[2]
    assert found["profit_factor"] == round(nets[0] / -(nets[1] + nets[2]), 4)
    assert found["interval"]["status"] == "NOT_COMPUTABLE"  # three tokens prove nothing


def test_many_positions_in_one_token_are_not_many_observations():
    cases = [_made(n, mint="same", signal_at=at(100.0 * n)) for n in range(40)]
    found = stats.figures(book.build("M", cases, book.Params()).positions, seed="x")
    assert found["positions"] == 40 and found["interval"]["reason"] == "TOO_FEW_TOKENS"


def test_time_alone_never_supports_a_strategy():
    need = rules.VALIDATION_MINIMUMS[24]
    good = {"status": "COMPUTED", "low": 5, "high": 9}
    enough = {"positions": 30, "tokens": 10, "days": 1, "interval": good}
    assert runner.verdict({"positions": 0}, {}, need)[0] == "INSUFFICIENT_EVIDENCE"
    assert runner.verdict({**enough, "tokens": 9}, good, need)[0] == "INSUFFICIENT_EVIDENCE"
    assert runner.verdict(enough, {**good, "low": -1}, need)[0] == "NOT_SUPPORTED"
    assert runner.verdict(enough, good, need)[0] == "SUPPORTED"
    bad = {**enough, "interval": {"status": "COMPUTED", "low": -9, "high": -5}}
    assert runner.verdict(bad, good, need)[0] == "CONTRADICTED"


# --- evidence -----------------------------------------------------------------------


def test_missing_security_readings_are_unknown_never_passed():
    clean = {"mint_authority": None, "freeze_authority": None}
    assert evidence.judge(clean, {"top10_share_excl_curve": "0.10"})["verdict"] == "PASS"
    assert evidence.judge(None, {"top10_share_excl_curve": "0.10"})["verdict"] == "UNKNOWN"
    assert evidence.judge(clean, None)["verdict"] == "UNKNOWN"
    assert evidence.judge(clean, {"top10_share_excl_curve": "0.36"})["verdict"] == "FAIL"
    assert evidence.judge({**clean, "mint_authority": "X"}, None)["verdict"] == "FAIL"


# --- the runner ---------------------------------------------------------------------


def _market(n: int, start: datetime = T0) -> list[dict[str, Any]]:
    mint = f"SynthMint{'ABCDEFGHJK'[n]}".ljust(43, "1")
    return recorded(_mixed(), mint=mint, slot=1 + 1_000 * n, start=start)


async def _secure(
    sessions: async_sessionmaker[AsyncSession], mints: list[str], known: datetime = T0
) -> None:
    async with sessions.begin() as session:
        await session.execute(
            insert(t.market_security),
            [
                {
                    "evidence_key": f"{mint}-{known.isoformat()}"[:64],
                    "chain": "solana",
                    "mint": mint,
                    "known_at": known,
                    "source_key": "pilot:fixture",
                    "verdict": "PASS",
                    "reasons": [],
                    "facts": {},
                    "rules_version": evidence.RULES,
                    "recorded_at": known,
                    "is_fixture": True,
                }
                for mint in mints
            ],
        )


async def _count(sessions: async_sessionmaker[AsyncSession], *where: Any) -> int:
    async with sessions() as session:
        found = await session.scalar(
            select(func.count()).select_from(t.research_signals).where(*where)
        )
    return int(found or 0)


NOW = T0 + timedelta(days=3)


async def _filled(sessions: async_sessionmaker[AsyncSession], markets: int = 6) -> list[str]:
    rows = [r for n in range(markets) for r in _market(n)]
    await _seed(sessions, rows)
    mints = sorted({r["mint"] for r in rows})
    await _secure(sessions, mints)
    await runner.freeze(sessions, operator="op", now=NOW)
    await runner.run(sessions, now=NOW, fixture=True)
    return mints


async def test_a_run_needs_frozen_rules_and_repeating_it_changes_nothing(sessions):
    await _seed(sessions, _market(0))
    with pytest.raises(runner.ResearchRefused, match="PROTOCOL_NOT_FROZEN"):
        await runner.run(sessions, now=NOW, fixture=True)
    first = await runner.freeze(sessions, operator="op", now=NOW)
    again = await runner.freeze(sessions, operator="other", now=NOW + timedelta(days=9))
    assert again == first  # frozen once: neither the rules nor the cut-off move
    done = await runner.run(sessions, now=NOW, fixture=True)
    count = await _count(sessions)
    assert done.mints_done == 1 and done.signals_new == count > 0
    repeat = await runner.run(sessions, now=NOW + timedelta(hours=1), fixture=True)
    assert (repeat.mints_done, repeat.signals_new) == (0, 0)
    assert await _count(sessions) == count


async def test_one_broken_market_fails_alone_and_is_tried_again(sessions, monkeypatch):
    await _seed(sessions, [*_market(0), *_market(1)])
    await runner.freeze(sessions, operator="op", now=NOW)
    broken = _market(0)[0]["mint"]
    real = runner.compute_market

    def failing(mint: str, *rest: Any) -> Any:
        if mint == broken:
            raise RuntimeError("synthetic")
        return real(mint, *rest)

    monkeypatch.setattr(runner, "compute_market", failing)
    done = await runner.run(sessions, now=NOW, fixture=True)
    assert (done.mints_done, done.mints_failed, done.remaining) == (1, 1, 1)
    monkeypatch.setattr(runner, "compute_market", real)
    soon = await runner.run(sessions, now=NOW + timedelta(hours=1), fixture=True)
    assert soon.mints_done == 0  # not in a tight loop
    later = await runner.run(sessions, now=NOW + timedelta(hours=7), fixture=True)
    assert (later.mints_done, later.remaining) == (1, 0)


async def test_a_bounded_run_continues_where_it_stopped(sessions, monkeypatch):
    monkeypatch.setattr(runner, "BATCH_MINTS", 1)
    await _seed(sessions, [r for n in range(3) for r in _market(n)])
    await runner.freeze(sessions, operator="op", now=NOW)
    left = []
    for hour in range(3):
        done = await runner.run(
            sessions, now=NOW + timedelta(hours=hour), fixture=True, max_mints=1
        )
        left.append(done.remaining)
    assert left == [2, 1, 0]


async def test_a_forward_signal_is_never_rewritten_only_completed(sessions):
    start = NOW + timedelta(hours=1)
    rows = _market(0, start)
    await _seed(sessions, rows[:9])
    await runner.freeze(sessions, operator="op", now=NOW)
    await runner.run(sessions, now=start + timedelta(minutes=5), fixture=True)
    rs = t.research_signals
    assert await _count(sessions, rs.c.phase == "DEV") == 0
    columns = (rs.c.signal_key, rs.c.features, rs.c.outcomes)
    async with sessions() as session:
        before = {r[0]: r for r in (await session.execute(select(*columns))).all()}
    async with sessions.begin() as session:  # the rest of the market arrives
        await session.execute(
            insert(t.trades),
            [
                {
                    **r,
                    "chain": "solana",
                    "event_digest": "0" * 64,
                    "ix_name": r["side"].lower(),
                    "decoder": "fixture",
                    "known_at": r["event_time"],
                    "imported_at": T0 + timedelta(days=9),
                    "is_fixture": True,
                }
                for r in rows[9:]
            ],
        )
    done = await runner.run(sessions, now=start + timedelta(hours=1), fixture=True)
    assert done.signals_updated > 0
    async with sessions() as session:
        after = {r[0]: r for r in (await session.execute(select(*columns))).all()}
    for key, old in before.items():
        assert after[key].features == old.features
        for delay, entry in old.outcomes["e"].items():
            if entry["s"] == "PROVEN":
                assert after[key].outcomes["e"][delay] == entry


async def test_a_horizon_is_judged_once_and_never_early(sessions):
    await _seed(sessions, _market(0, NOW + timedelta(hours=1)))
    await _secure(sessions, [_market(0)[0]["mint"]], NOW)
    await runner.freeze(sessions, operator="op", now=NOW)
    day = NOW + timedelta(hours=24)
    assert (await runner.run(sessions, now=day, fixture=True)).validations == []
    due = day + timedelta(seconds=rules.SETTLE_SECONDS)
    assert (await runner.run(sessions, now=due, fixture=True)).validations == [24]
    assert (await runner.run(sessions, now=due + timedelta(days=1), fixture=True)).validations == []
    async with sessions() as session:
        results = (await session.execute(select(t.research_validation.c.results))).scalar_one()
    verdicts = {v["verdict"] for v in results["bases"]["proven"].values()}
    assert verdicts == {"INSUFFICIENT_EVIDENCE"}  # one market in one day


async def test_the_view_calls_a_horizon_due_exactly_when_the_run_evaluates_it(sessions):
    """The page said "due" one settling hour before the run would judge anything."""
    await _filled(sessions)
    await runner.freeze(sessions, operator="test", now=NOW)
    settled = NOW + timedelta(hours=24, seconds=rules.SETTLE_SECONDS)
    for moment, state in (
        (NOW + timedelta(hours=24, minutes=30), "PENDING"),
        (settled - timedelta(seconds=1), "PENDING"),
        (settled, "DUE"),
    ):
        found = (await views.validation(sessions, now=moment))["horizons"][0]
        assert (found["state"], found["due_at"]) == (state, settled.isoformat())
        assert found["window_ends_at"] == (NOW + timedelta(hours=24)).isoformat()
    assert (await runner.run(sessions, now=settled, fixture=True)).validations == [24]


async def test_changed_rules_are_a_new_protocol(monkeypatch):
    before = rules.digest()
    monkeypatch.setattr(rules, "STOP_LOSS", 0.10)
    assert rules.digest() != before


# --- the operation ------------------------------------------------------------------


async def test_the_cycle_runs_only_after_an_operators_activation(sessions, tmp_path):
    assert await operate.cycle(sessions, now=NOW, pilots=tmp_path) == {"state": "DISABLED"}
    with pytest.raises(operate.ActivationRefused):
        await operate.enable(sessions, operator=" ", now=NOW)
    with pytest.raises(operate.ActivationRefused):
        await operate.enable(sessions, operator="op", now=NOW, interval_seconds=1)
    document = await operate.enable(sessions, operator="op", now=NOW)
    assert document["trade_release"] == "NOT_GRANTED"
    assert (await operate.cycle(sessions, now=NOW, pilots=tmp_path))["state"] == "RAN"
    soon = NOW + timedelta(seconds=60)
    assert (await operate.cycle(sessions, now=soon, pilots=tmp_path))["state"] == "WAITING"
    await operate.disable(sessions, operator="op", now=soon)
    later = NOW + timedelta(days=1)
    assert (await operate.cycle(sessions, now=later, pilots=tmp_path))["state"] == "DISABLED"


def _controller() -> Any:
    lines: list[str] = []
    return SimpleNamespace(
        clock=lambda: NOW,
        wallet_sessions=None,
        analytics_status=None,
        research_status=None,
        lines=lines,
        journal=lambda kind, **_: lines.append(kind),
    )


async def test_a_research_fault_never_leaves_the_research(monkeypatch):
    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(operate, "cycle", broken)
    controller = _controller()
    await operate.research_cycle(controller)
    assert controller.research_status["state"] == "RECOVERING"
    assert controller.lines == ["RESEARCH_FAULT"]


async def test_the_research_still_runs_when_the_analytics_fail(monkeypatch):
    ran: list[bool] = []

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("synthetic")

    async def research(_: Any) -> None:
        ran.append(True)

    monkeypatch.setattr(analytics_operate, "cycle", broken)
    monkeypatch.setattr(analytics_operate, "research_cycle", research)
    with pytest.raises(RuntimeError):  # the controller reports and backs off
        await analytics_operate.analytics_cycle(_controller())
    assert ran == [True]


# --- views and API ------------------------------------------------------------------


async def test_every_view_shows_the_same_figures(sessions):
    await _filled(sessions)
    query = views.Query()
    whole = await views.overview(sessions, query, now=NOW)
    grid = await views.sensitivity(sessions, query, now=NOW)
    assert whole["available"] is True
    for item in whole["strategies"]:
        detail = await views.strategy(sessions, item["id"], query, now=NOW)
        assert detail["figures"] == item["figures"] and detail["funnel"] == item["funnel"]
        if item["curve"]:
            assert item["curve"][-1]["net"] == item["figures"]["net"]
        page = await views.signals(
            sessions, query, now=NOW, variant=item["variant"], show="counted", limit=100
        )
        assert page["total"] == item["figures"]["positions"]
        assert sum(r["net"] for r in page["rows"]) == (item["figures"].get("net") or 0)
        for row in grid["strategies"]:
            if row["id"] == item["id"]:
                cell = next(c for c in row["cells"] if (c["delay"], c["size"]) == (30, 100_000_000))
                assert cell["positions"] == item["figures"]["positions"]
                assert cell["net"] == item["figures"].get("net")
    consensus = next(s for s in whole["strategies"] if s["id"] == "B")
    assert consensus["figures"]["positions"] > 0


async def test_filters_change_every_figure_and_an_empty_result_is_no_zero(sessions):
    await _filled(sessions)
    base = await views.overview(sessions, views.Query(), now=NOW)
    free = await views.overview(sessions, views.Query(cost="none"), now=NOW)
    b, f = (next(s for s in x["strategies"] if s["id"] == "B") for x in (base, free))
    assert f["figures"]["net"] > b["figures"]["net"]
    assert f["figures"]["net"] == b["figures"]["gross"]
    future = await views.overview(sessions, views.Query(phase="forward"), now=NOW)
    for item in future["strategies"]:
        assert item["figures"] == {"positions": 0, "status": "NO_EVALUATED_POSITION"}
        assert item["curve"] == [] and item["coverage"] is None
    with pytest.raises(ValueError, match="unknown delay"):
        views.Query(delay=7)


async def test_the_api_is_read_only_validates_and_needs_no_demo_data(sessions, live_sessions):
    import httpx

    from src.solana.api import create_app

    mints = await _filled(sessions, markets=2)
    app = create_app(live_sessions, wallet_sessions=sessions, clock=lambda: NOW)
    root = "/api/solana/strategy-research"
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            before = await _count(sessions)
            for path in ("", "/sensitivity", "/patterns", "/validation", "/methodology"):
                found = await client.get(root + path)
                assert found.status_code == 200 and found.json()["available"] is True, path
            page = (await client.get(f"{root}/signals", params={"variant": "B3_60"})).json()
            assert page["total"] > 0 and page["rows"][0]["mint"] in mints
            key = page["rows"][0]["key"]
            assert (await client.get(f"{root}/signal/{key}")).json()["key"] == key
            assert (await client.get(f"{root}/signal/{'0' * 64}")).status_code == 404
            assert (await client.get(f"{root}/strategy/A")).status_code == 200
            assert (await client.get(f"{root}/strategy/Z")).status_code == 404
            assert (await client.get(f"{root}/wallets")).json()["total"] > 0
            for wrong in ({"delay": 7}, {"cost": "free"}, {"period": "1y"}):
                assert (await client.get(root, params=wrong)).status_code == 422, wrong
            assert (await client.post(root)).status_code == 405
            assert await _count(sessions) == before
    bare = create_app(live_sessions)
    async with bare.router.lifespan_context(bare):
        transport = httpx.ASGITransport(app=bare)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get(root)).json()["available"] is False


async def test_the_views_say_why_nothing_is_there(sessions):
    found = await views.overview(sessions, views.Query(), now=NOW)
    assert found["available"] is False and found["reason"]
    async with sessions.begin() as session:
        await session.execute(
            update(t.schema_versions).where(t.schema_versions.c.version == 11).values(version=99)
        )
        await session.execute(t.schema_versions.delete().where(t.schema_versions.c.version >= 12))
    old = await views.overview(sessions, views.Query(), now=NOW)
    assert old["available"] is False and "SCHEMA" in old["reason"]


# --- the follower audit and the cost model ------------------------------------------


async def test_the_audit_separates_changed_prices_from_changed_samples(sessions):
    who = wallet(4)
    rows = recorded([*growing(buyers=6, gap=5)])
    held = next(r["token_amount"] for r in rows if r["wallet"] == who)
    steps = [*growing(buyers=6, gap=5), (who, "SELL", held, 40)]
    steps += growing(second=45, buyers=4, gap=5, first=8)
    await _seed(sessions, recorded(steps))
    async with sessions.begin() as session:
        await session.execute(
            insert(t.wallet_analytics),
            [_analysed(who)],
        )
    found = await follower.audit(sessions, now=NOW)
    first, last = found["delays"][0], found["delays"][-1]
    assert (first["positions"], first["priced"]) == (1, 1)
    assert last["priced"] == 0 and sum(last["missing"].values()) == 1
    gone = found["compared"][-1]
    assert gone["both"] == 0 and gone["change_on_same"] == 0
    assert gone["difference"] == -gone["their_net_at_5"] == -first["figures"]["net"]


def _analysed(address: str) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for column in t.wallet_analytics.columns:
        if column.nullable or column.default is not None or column.server_default is not None:
            continue
        kind = column.type.python_type if hasattr(column.type, "python_type") else str
        row[column.name] = {int: 0, bool: False, float: 0.0, datetime: NOW, str: "X"}.get(kind, {})
    return {**row, "chain": "solana", "address": address, "positions_closed": 1}


@pytest.mark.parametrize(
    ("approved", "match", "documented", "reason"),
    [
        (False, {"getSignaturesForAddress": 1, "getTransaction": 1}, None, "NOT_APPROVED"),
        (True, None, None, "NO_UNIQUE_READING"),
        (True, {"getSignaturesForAddress": 10, "getTransaction": 1}, None, "READING_CONTRADICTS"),
        (
            True,
            {"getSignaturesForAddress": 1, "getTransaction": 1},
            {"getSignaturesForAddress": 1, "getTransaction": 5},
            "TARIFF_CHANGED",
        ),
    ],
)
def test_reservations_stay_conservative_without_proof(approved, match, documented, reason):
    model, why = costmodel.model_to_use(
        {"per_method": {"match": match}}, approved=approved, documented=documented
    )
    assert model is costmodel.CONSERVATIVE and why == reason
    assert model.reservation("unknownMethod") >= 10


# --- launchd: idempotent install ----------------------------------------------------

FAKE_LAUNCHCTL = """#!/bin/bash
state="$FAKE_STATE"; echo "$*" >>"$state/calls"
case "$1" in
  print) name=${2##*/}; [[ -e "$state/$name" ]] || exit 1; cat "$state/$name" ;;
  bootstrap) name=$(basename "$3" .plist); echo "	state = not running" >"$state/$name" ;;
  bootout) rm -f "$state/${2##*/}" ;;
esac
"""
PG, OP = "com.rh-agents.pg-intelligence", "com.rh-agents.wallet-operation"


@pytest.mark.skipif(os.uname().sysname != "Darwin", reason="launchd install runs on macOS only")
def test_a_repeated_install_keeps_the_services_and_never_restarts_the_database(tmp_path):
    state, tools = tmp_path / "state", tmp_path / "bin"
    state.mkdir()
    tools.mkdir()
    fake = tools / "launchctl"
    fake.write_text(FAKE_LAUNCHCTL)
    fake.chmod(0o755)
    env_file = tmp_path / "pilot.env"
    env_file.write_text("")
    env_file.chmod(0o600)

    def checkout(name: str) -> Path:
        repo = tmp_path / name
        (repo / "ops" / "wallet-enrichment").mkdir(parents=True)
        (repo / "ops" / "wallet-enrichment" / "supervise.sh").write_text("")
        for args in (
            ["init", "-q"],
            ["add", "."],
            ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x"],
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        return repo

    def install(repo: Path) -> str:
        (state / "calls").write_text("")
        done = subprocess.run(
            ["/bin/bash", str(LAUNCHD), "install", str(repo), "FIXTURE_SERIES"]
            + [str(env_file), "--confirm-install"],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp_path),
                "LAUNCHCTL": str(fake),
                "AGENTS_DIR": str(tmp_path / "agents"),
                "FAKE_STATE": str(state),
                "LOG_DIR": str(tmp_path / "logs"),
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    def changed() -> list[str]:
        calls = (state / "calls").read_text().splitlines()
        return [c for c in calls if not c.startswith("print")]

    one, two = checkout("one"), checkout("two")
    assert f"{PG}: INSTALLED" in install(one) and len(changed()) == 2
    again = install(one)
    assert f"{PG}: KEPT" in again and f"{OP}: KEPT" in again and changed() == []
    # launchd itself runs postgres: a new runtime must not stop it
    (state / PG).write_text("	state = running\n	pid = 4711\n")
    moved = install(two)
    assert f"{PG}: DEFINITION_REPLACED" in moved and f"{OP}: UPDATED" in moved
    assert not any(PG in c for c in changed())
    assert str(two) in (tmp_path / "agents" / f"{PG}.plist").read_text()
    # loaded, but the database was started by hand: the definition is swapped
    (state / PG).write_text("	state = not running\n")
    assert f"{PG}: UPDATED" in install(one)


def test_the_rules_document_is_complete_json():
    document = json.loads(json.dumps(rules.document()))
    assert document["primary"] == rules.PRIMARY
    assert set(document["variants"]) == set(rules.VARIANTS)
