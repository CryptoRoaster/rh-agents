"""The exit comparison (wi-exit-1): evidence after a signal, the exits' rules,
no look-ahead, the incremental runner, the comparison and its warnings.

SYNTHETIC markets only. Results are recalculated here from the constant product
by hand, not with the code under test. PostgreSQL runs when TEST_DATABASE_URL is set.
"""

from __future__ import annotations

import json
from datetime import timedelta
from fractions import Fraction
from typing import Any

import pytest
from sqlalchemy import insert, select

from src.solana.wallets import sql as t
from src.solana.wallets.exits import engine, evidence, operate, rules, runner, views
from src.solana.wallets.observe import pools
from src.solana.wallets.observe import store as ob
from src.solana.wallets.research import costs
from src.solana.wallets.research import operate as research_operate
from src.solana.wallets.research import runner as research_runner
from src.solana.wallets.research.tape import Security
from tests.solana.test_strategy_research import (
    MINT,
    NOW,
    SOL,
    _filled,
    _market,
    at,
    passed,
    recorded,
    sessions,  # noqa: F401 - the fixture
    tape_of,
    wallet,
)
from tests.solana.test_wallet_analytics import _seed

BUYERS = [wallet(n) for n in range(6)]
SIGNAL = 50.0  # the last recorded trade; from here on account states speak
DELAY = 30
ENTRY = SIGNAL + DELAY


def base_rows() -> list[dict[str, Any]]:
    return recorded([(w, "BUY", 2 * SOL, 10.0 * n) for n, w in enumerate(BUYERS)])


def moved(row: dict[str, Any], second: float, lamports: int, slot: int) -> ob.State:
    """The curve after `lamports` went in (+) or out (-) since the last trade."""
    vq, vt = int(row["virtual_quote_reserves"]), int(row["virtual_token_reserves"])
    rq, rt = int(row["real_quote_reserves"]), int(row["real_token_reserves"])
    after = vq + lamports
    tokens = vt - vq * vt // after
    return ob.State(MINT, ob.CURVE, slot, at(second), after, vt - tokens, rq + lamports,
                    rt - tokens, False, "NOTIFICATION")  # fmt: skip


def market(
    moves: list[tuple[float, int]], *, until: float = 1_000.0, rows: Any = None, **kw: Any
) -> evidence.Evidence:
    """The recorded trades, then states at `moves` (second, lamports since the last trade)."""
    rows = rows or base_rows()
    before = moved(rows[-2], SIGNAL - 0.5, 0, 999)
    found = [before, moved(rows[-1], SIGNAL + 0.5, 0, 1_000)]
    found += [moved(rows[-1], s, n, 1_001 + i) for i, (s, n) in enumerate(moves)]
    watch = evidence.Watch(at(-5), at(SIGNAL + 3), "QUIET")
    interval = evidence.Interval(at(SIGNAL - 1), at(until), "HORIZON", ob.CURVE)
    return evidence.build(
        tape_of(rows, watches=[(watch.start, watch.end)]),
        watches=[watch],
        states=found,
        intervals=[interval],
        **kw,
    )


def signal(variant: str = "C", **kw: Any) -> engine.Signal:
    values: dict[str, Any] = {"lead": None, "wallets": tuple(BUYERS[:3]), "creator": None}
    return engine.Signal("k", variant, at(SIGNAL), **{**values, **kw})


def result(found: evidence.Evidence, code: str, **kw: Any) -> dict[str, Any]:
    readings = kw.pop("readings", [passed()])
    out = engine.evaluate(found, signal(**kw), readings)
    return dict(out["x"][code][str(DELAY)])


# --- evidence -------------------------------------------------------------------------


def test_where_the_trades_end_the_account_states_continue_without_counting_twice():
    found = market([(70, SOL), (100, 2 * SOL)])
    path = found.path(at(30), at(400))
    assert path.gap is None and path.until == at(400)
    # trades at 40 and 50, then the two states; the state at 50.5 is the trade at 50 again
    assert [t.at for t in path.ticks] == [at(40), at(50), at(70), at(100)]
    assert [t.delta for t in path.ticks] == [2 * SOL, 2 * SOL, SOL, SOL]
    assert path.traders_until < at(70)  # from there on nobody knows who traded
    state, why = found.state_at(at(80))
    assert why == "PROVEN" and state is not None and state.basis == "ACCOUNT_STATE"


def test_a_gap_is_named_and_never_bridged():
    found = market([(70, SOL)], until=200)
    assert found.state_at(at(150))[1] == "PROVEN"
    assert found.state_at(at(201))[1] == "OBSERVATION_ENDED"
    path = found.path(at(60), at(360))
    assert path.until == at(200) and path.gap == "OBSERVATION_ENDED"
    later = evidence.Interval(at(210), at(400), "HORIZON", ob.CURVE)
    rows = base_rows()
    states = [moved(rows[-1], 211, SOL, 2_000)]
    later.prepare(states)
    found.intervals.append(later)
    assert found.path(at(60), at(360)).until == at(200)  # ten unseen seconds stay a gap


def test_a_read_that_contradicts_the_stream_ends_the_proof():
    rows = base_rows()
    seen = moved(rows[-1], 60, SOL, 1_000)
    other = ob.State(**{**moved(rows[-1], 120, 3 * SOL, 1_100).__dict__, "basis": "READ"})
    interval = evidence.Interval(at(55), at(300), "HORIZON", ob.CURVE).prepare([seen, other])
    assert interval.end == seen.known_at
    same = ob.State(**{**moved(rows[-1], 120, SOL, 1_100).__dict__, "basis": "READ"})
    interval = evidence.Interval(at(55), at(300), "HORIZON", ob.CURVE).prepare([seen, same])
    assert interval.end == at(300)


def test_after_the_migration_only_a_verified_pool_state_prices():
    rows = base_rows()
    done = moved(rows[-1], 90, 70 * SOL, 1_100)
    done = ob.State(**{**done.__dict__, "complete": True})
    watch = evidence.Interval(at(49), at(95), "MIGRATED", ob.CURVE)
    start = moved(rows[-1], 50.5, 0, 1_000)
    closed = evidence.build(tape_of(rows), states=[start, done], intervals=[watch])
    assert closed.state_at(at(100)) == (None, "MARKET_MIGRATED")
    pool = pools.PoolState(1_200, 80 * SOL, 200 * 10**12, 2 * SOL)
    amm = ob.amm_state(MINT, pool, known_at=at(150), basis="NOTIFICATION")
    opened = evidence.build(
        tape_of(rows),
        states=[start, done, amm],
        intervals=[
            evidence.Interval(at(49), at(95), "MIGRATED", ob.CURVE),
            evidence.Interval(at(149), at(600), "HORIZON", ob.AMM),
        ],
        tiers=[pools.FeeTier(0, 2, 93, 30)],
        supply=10**15,
    )
    assert opened.state_at(at(100)) == (None, "MARKET_MIGRATED")  # before the pool was seen
    state, _ = opened.state_at(at(300))
    assert state is not None and state.basis == "POOL_STATE"
    assert (state.vq, state.rq, state.fee_bps, state.creator_fee_bps) == (
        82 * SOL,
        80 * SOL,
        95,
        30,
    )


# --- the exits ------------------------------------------------------------------------

# after the entry at 80: up at 100, higher at 130, down at 160, deep at 200
WAVE = [(100.0, 3 * SOL), (130.0, 8 * SOL), (160.0, 2 * SOL), (200.0, -9 * SOL)]


@pytest.mark.parametrize(
    ("code", "held", "why"),
    [
        ("T60", 60, "TIME"),
        ("P10", 50, "PROFIT"),  # +12 % at 100, sold one delay later
        ("P30", 80, "PROFIT"),
        ("L10", 150, "STOP"),
        ("R10", 110, "TRAIL"),
        ("M_FADE", 80, "M_FADE"),  # last buy at 130, 20 s without one, then the delay
        ("T300", 300, "TIME"),
    ],
)
def test_each_exit_sells_one_delay_after_what_triggered_it(code, held, why):
    found = result(market(WAVE), code)
    if code == "M_FADE":  # the first pause of 20 s starts at the entry itself
        held = 50 if 100 - ENTRY >= 20 else held
    assert (found["s"], found["h"], found["w"]) == ("PRICED", held, why)


def by_hand(entry: list[int], legs: list[tuple[Fraction, list[int]]], size: int) -> Fraction:
    """Constant product with the standard costs, in exact fractions."""
    vq, vt, _, _, fee, creator = entry
    paid = Fraction(size * 10_000, 10_000 + fee + creator)
    held = paid * vt / (vq + paid) * Fraction(99, 100)
    total = Fraction(0)
    for share, (q, v, _, _, f, c) in legs:
        part = held * share
        held -= part
        out = part * q / (v + part)
        total += out * (1 - Fraction(f + c, 10_000)) * Fraction(99, 100)
    attempts = Fraction(11, 10) * (1 + len(legs))
    return total - size - 205_000 * attempts


@pytest.mark.parametrize("code", ["T60", "P10", "L10", "G15"])
def test_the_result_of_an_exit_matches_the_constant_product_by_hand(code):
    found = engine.evaluate(market(WAVE), signal(), [passed()])
    entry, out = found["e"][str(DELAY)], found["x"][code][str(DELAY)]
    legs = [(n, d, costs.unpack(s)) for n, d, s in out["l"]]
    size = 100_000_000
    mine, why = costs.settle(costs.unpack(entry["st"]), legs, size, "standard")
    assert why == "PRICED" and mine is not None
    expected = by_hand(entry["st"], [(Fraction(n, d), s) for n, d, s in out["l"]], size)
    assert abs(mine.net - expected) < 20  # lamports of rounding
    assert len(legs) == (2 if code == "G15" else 1)


def test_a_rule_that_waits_is_unknown_without_the_whole_path_a_time_exit_is_not():
    short = market([(100, SOL // 10)], until=200)
    assert result(short, "T60")["s"] == "PRICED"
    assert result(short, "P10")["s"] == "EXIT_OBSERVATION_ENDED"  # it could have fired unseen
    assert result(short, "T300")["s"] == "EXIT_OBSERVATION_ENDED"
    fired = market([(100, 3 * SOL)], until=200)
    assert result(fired, "P10")["s"] == "PRICED"


def test_nothing_after_an_exit_changes_it_and_nothing_later_legitimises_an_entry():
    early = engine.evaluate(market(WAVE), signal(), [passed()])
    crash = engine.evaluate(market([*WAVE, (300, -11 * SOL)]), signal(), [passed()])
    for code in ("T15", "T60", "P10", "P30", "L10", "R10", "G15"):
        for delay, value in early["x"][code].items():
            assert value["s"] == "PRICED"
            if SIGNAL + int(delay) + value["h"] < 300:
                assert crash["x"][code][delay] == value, (code, delay)
    late = engine.evaluate(market(WAVE), signal(), [passed(ENTRY + 1)])
    assert late["e"][str(DELAY)]["sec"] == {"s": "SECURITY_UNKNOWN", "later": True}
    assert late["e"]["60"]["sec"]["s"] == "SECURITY_VERIFIED"  # known before that entry
    stale = engine.evaluate(market(WAVE), signal(), [passed(ENTRY - 901)])
    assert stale["e"][str(DELAY)]["sec"]["s"] == "SECURITY_STALE"


def test_security_and_creator_exits_react_to_what_became_known():
    failed = [passed(), Security(at(120), "FAIL", ("HOLDER_CONCENTRATION",))]
    risk = next(c for c, r in rules.EXITS.items() if r["family"] == "RISK" and c != "S_CREATOR")
    found = result(market(WAVE), risk, readings=failed)
    assert (found["h"], found["w"]) == (70, risk)  # known at 120, sold at 150
    # who traded is unknown from the states on: a creator's sale cannot be excluded
    assert result(market(WAVE), "S_CREATOR")["s"].startswith("EXIT_")


def test_a_mirage_of_an_exit_at_the_end_of_the_observation_does_not_exist():
    found = market(WAVE, until=ENTRY + 45)
    out = engine.evaluate(found, signal(), [passed()])
    assert out["x"]["T60"][str(DELAY)] == {"s": "EXIT_OBSERVATION_ENDED"}
    reach = engine.stage(out)
    assert (reach["stage"], reach["gap"]) == ("EXIT_UNAVAILABLE", "OBSERVATION_ENDED")
    assert "POSITION_OBSERVED" in reach["steps"]
    whole = engine.stage(engine.evaluate(market([]), signal(), []))
    assert whole["stage"] == "RESEARCH_COMPLETE" and "MARKET_INACTIVE" in whole["steps"]
    assert "SECURITY_PENDING" in whole["steps"]  # apart from the prices


def test_completing_never_rewrites_what_was_proven():
    old = engine.evaluate(market(WAVE, until=ENTRY + 45), signal(), [passed()])
    new = engine.evaluate(market([(100, SOL)]), signal(), [passed(-500, "FAIL")])
    merged = engine.complete(old, new)
    assert merged["e"][str(DELAY)] == old["e"][str(DELAY)]
    for code, found in old["x"].items():
        for key, value in found.items():
            if value["s"] == "PRICED":
                assert merged["x"][code][key] == value
    assert merged["x"]["T60"][str(DELAY)] == new["x"]["T60"][str(DELAY)]


def test_a_kept_entry_keeps_its_exits_and_path_when_its_evidence_is_withdrawn():
    """A later read can end the proof before an entry that was already proven."""
    old = engine.evaluate(market(WAVE, until=ENTRY + 45), signal(), [passed()])
    new = engine.evaluate(market([], until=SIGNAL + 10), signal(), [passed()])
    key = str(DELAY)
    assert not old["p"][key]["complete"] and new["e"][key]["s"] != "PROVEN"
    assert key not in new["p"] and key not in new["x"]["T60"]
    merged = engine.complete(old, new)
    assert merged["e"][key] == old["e"][key] and merged["p"][key] == old["p"][key]
    assert {c: v[key] for c, v in merged["x"].items()} == {c: v[key] for c, v in old["x"].items()}
    assert engine.stage(merged) == engine.stage(old)
    assert not engine.resolved(merged)


def test_the_protocol_names_few_hypotheses_and_its_digest_is_pinned():
    assert set(rules.PRIMARY) == {"A2", "B3_60", "C", "M"}
    assert rules.PROTOCOL == "wi-exit-1:a643a096daed"  # changed rules are another protocol


# --- the runner -----------------------------------------------------------------------


async def _table(sessions_: Any, table: Any) -> list[dict[str, Any]]:
    async with sessions_() as session:
        found = (await session.execute(select(table))).mappings().all()
    return sorted((dict(r) for r in found), key=lambda r: json.dumps(r, default=str))


async def test_the_exits_leave_the_frozen_research_untouched_and_repeat_to_nothing(sessions):  # noqa: F811
    await _filled(sessions, markets=3)
    before = [
        await _table(sessions, x)
        for x in (t.research_signals, t.research_runs, t.research_protocols)
    ]
    with pytest.raises(research_runner.ResearchRefused, match="EXIT_PROTOCOL_NOT_FROZEN"):
        await runner.run(sessions, now=NOW, fixture=True)
    assert (await operate.cycle(sessions, now=NOW))["state"] == "DISABLED"
    await runner.freeze(sessions, operator="op", now=NOW)
    done = await runner.run(sessions, now=NOW, fixture=True)
    assert done.mints_done == 3 and done.mints_failed == 0 and done.signals_new > 0
    again = await runner.run(sessions, now=NOW + timedelta(hours=1), fixture=True)
    # Rows younger than `COMMIT_LAG` are looked at once more, and change nothing.
    assert (again.mints_done, again.signals_new, again.signals_updated) == (3, 0, 0)
    third = await runner.run(sessions, now=NOW + timedelta(hours=2), fixture=True)
    assert (third.mints_done, third.signals_new, third.signals_updated) == (0, 0, 0)
    assert await _table(sessions, t.research_signals) == before[0]
    assert await _table(sessions, t.research_runs) == before[1]
    kept = [
        r for r in await _table(sessions, t.research_protocols) if r["protocol"] != rules.PROTOCOL
    ]
    assert kept == before[2]


async def test_the_entries_equal_the_frozen_researchs(sessions):  # noqa: F811
    await _filled(sessions, markets=3)
    await runner.freeze(sessions, operator="op", now=NOW)
    await runner.run(sessions, now=NOW, fixture=True)
    old = {r["signal_key"]: r for r in await _table(sessions, t.research_signals)}
    compared = 0
    for row in await _table(sessions, t.exit_outcomes):
        for delay, entry in old[row["signal_key"]]["outcomes"]["e"].items():
            if entry["s"] == "PROVEN":
                assert row["evidence"]["e"][delay]["st"] == entry["st"]
                compared += 1
    assert compared


async def test_new_account_states_complete_a_forward_signal_but_never_move_it(sessions):  # noqa: F811
    start = NOW + timedelta(hours=1)
    rows = _market(0, start)
    await _seed(sessions, rows)
    await research_runner.freeze(sessions, operator="op", now=NOW)
    await runner.freeze(sessions, operator="op", now=NOW)
    later = start + timedelta(hours=1)
    await research_runner.run(sessions, now=later, fixture=True)
    await runner.run(sessions, now=later, fixture=True)
    before = {r["signal_key"]: r for r in await _table(sessions, t.exit_outcomes)}
    assert before and {r["phase"] for r in before.values()} == {"FORWARD"}
    last = rows[-1]
    mint = last["mint"]
    seen = last["event_time"]
    state = ob.State(mint, ob.CURVE, 9_000, seen + timedelta(seconds=1),
                     int(last["virtual_quote_reserves"]), int(last["virtual_token_reserves"]),
                     int(last["real_quote_reserves"]), int(last["real_token_reserves"]), False,
                     "NOTIFICATION")  # fmt: skip
    async with sessions.begin() as session:
        await ob.add_states(session, [state], "observe:x", later, fixture=True)
        await ob.add_state_watch(
            session, mint=mint, venue=ob.CURVE, stage="DEEP", source="observe:x",
            start=seen - timedelta(seconds=30), end=seen + timedelta(minutes=30),
            reason="HORIZON", messages=1, received=600, states=1,
            now=later + timedelta(seconds=1), fixture=True,
        )  # fmt: skip
    done = await runner.run(sessions, now=later + timedelta(hours=1), fixture=True)
    assert done.mints_done == 1 and done.signals_updated > 0
    after = {r["signal_key"]: r for r in await _table(sessions, t.exit_outcomes)}
    assert after.keys() == before.keys()
    more = 0
    for key, old in before.items():
        assert after[key]["signal_at"] == old["signal_at"]
        for code, found in old["outcomes"]["x"].items():
            for delay, value in found.items():
                now = after[key]["outcomes"]["x"][code][delay]
                if value["s"] == "PRICED":
                    assert now == value
                elif now["s"] == "PRICED":
                    more += 1
    assert more > 0


async def test_time_alone_supports_no_exit(sessions):  # noqa: F811
    await _filled(sessions, markets=2)
    await runner.freeze(sessions, operator="op", now=NOW)
    done = await runner.run(sessions, now=NOW + timedelta(hours=25), fixture=True)
    assert done.validations == [24]
    assert (
        await runner.run(sessions, now=NOW + timedelta(hours=26), fixture=True)
    ).validations == []
    async with sessions() as session:
        found = await session.scalar(
            select(t.research_validation.c.results).where(
                t.research_validation.c.protocol == rules.PROTOCOL
            )
        )
    verdicts = {r["verdict"] for basis in found["bases"].values() for r in basis.values()}
    assert verdicts == {"INSUFFICIENT_EVIDENCE"}


async def test_a_market_that_cannot_be_stored_fails_alone(sessions, monkeypatch):  # noqa: F811
    await _filled(sessions, markets=3)
    await runner.freeze(sessions, operator="op", now=NOW)
    bad = sorted(r["mint"] for r in await _table(sessions, t.research_mints))[0]
    store = runner._store

    async def broken(session: Any, mint: str, *args: Any, **kw: Any) -> tuple[int, int]:
        found = await store(session, mint, *args, **kw)
        if mint == bad:
            raise KeyError("30")
        return found

    monkeypatch.setattr(runner, "_store", broken)
    done = await runner.run(sessions, now=NOW + timedelta(hours=25), fixture=True)
    assert (done.mints_done, done.mints_failed, done.remaining) == (2, 1, 1)
    assert (done.state, done.validations) == ("PARTIAL", [24])
    mints = {r["mint"]: r for r in await _table(sessions, t.exit_mints)}
    assert mints[bad]["stale"] and mints[bad]["error"] == "KeyError: '30'"
    assert bad not in {r["mint"] for r in await _table(sessions, t.exit_outcomes)}  # undone
    monkeypatch.setattr(runner, "_store", store)
    again = await runner.run(sessions, now=NOW + timedelta(hours=32), fixture=True)
    assert (again.mints_failed, again.remaining) == (0, 0)


async def test_the_controllers_cycle_refreezes_changed_rules_and_waits_its_interval(
    sessions,  # noqa: F811
    monkeypatch,
):
    await _filled(sessions, markets=1)
    await research_operate.enable(sessions, operator="op", now=NOW)
    assert (await operate.cycle(sessions, now=NOW))["state"] == "DISABLED"  # not activated
    await runner.freeze(sessions, operator="op", now=NOW)
    assert (await operate.cycle(sessions, now=NOW))["state"] == "RAN"
    assert (await operate.cycle(sessions, now=NOW + timedelta(seconds=5)))["state"] == "WAITING"
    monkeypatch.setattr(rules, "PROTOCOL", "wi-exit-1:000000000000")
    later = NOW + timedelta(hours=2)
    assert (await operate.cycle(sessions, now=later))["state"] == "RAN"
    rows = [r for r in await _table(sessions, t.research_protocols)
            if r["protocol"].startswith("wi-exit-1:")]  # fmt: skip
    assert len(rows) == 2  # its own forward sample; the old one stays as it was


# --- the comparison -------------------------------------------------------------------


async def _case(
    sessions_: Any, n: int, seconds: int, exits: dict[str, Any], traders: int | None = None
) -> None:
    """One stored outcome; prices as multiples of the entry price. Rules not
    given end after 300 s at the entry's price, if that was observed."""
    rest = (1.0, 300) if seconds >= 300 else "EXIT_OBSERVATION_ENDED"
    traders = seconds if traders is None else traders
    exits = {**{c: rest for c in rules.EXITS if rules.applies(c, "C")}, **exits}
    entry = [40 * SOL, 800 * 10**12, 10 * SOL, 500 * 10**12, 95, 30]

    def priced(factor: float, held: int) -> dict[str, Any]:
        vq = int(40 * SOL * factor)
        return {"s": "PRICED", "h": held, "w": "TIME",
                "l": [[1, 1, [vq, 800 * 10**12, vq - 30 * SOL, 500 * 10**12, 95, 30]]]}  # fmt: skip

    when = NOW - timedelta(hours=2) + timedelta(minutes=10 * n)
    x = {c: {"30": priced(*v) if isinstance(v, tuple) else {"s": v}} for c, v in exits.items()}
    async with sessions_.begin() as session:
        await session.execute(
            insert(t.exit_outcomes).values(
                protocol=rules.PROTOCOL, signal_key=f"case-{n}", phase="DEV", strategy="C",
                variant="C", mint=f"mint-{n}", signal_at=when, lead_wallet=None,
                case_key=f"case-{n}", overlap=False, market_kind="STANDARD",
                market_phase="CURVE", stage="EXIT_OBSERVABLE", gap=None, resolved=False,
                evidence={
                    "e": {"30": {"s": "PROVEN", "st": entry, "b": "ACCOUNT_STATE",
                                 "sec": {"s": "SECURITY_VERIFIED"}}},
                    "reach": {}, "late": False,
                },
                outcomes={"x": x, "p": {"30": {"mfe": 0.5, "mae": -0.4, "mfe_at": 20,
                                               "seconds": seconds, "traders": traders}}},
                recorded_at=NOW, updated_at=NOW, is_fixture=True,
            )
        )  # fmt: skip


async def test_a_waiting_rule_is_never_compared_on_the_cases_it_happened_to_win(sessions):  # noqa: F811
    """Six markets. In the three watched to the end the profit exit loses in two;
    in the three cut short it is only known where it won."""
    await runner.freeze(sessions, operator="op", now=NOW)
    await _case(sessions, 0, 300, {"T60": (0.9, 60), "P10": (0.7, 300)})
    await _case(sessions, 1, 300, {"T60": (0.9, 60), "P10": (0.7, 300)})
    await _case(sessions, 2, 300, {"T60": (1.0, 60), "P10": (1.2, 40)})
    for n in (3, 4, 5):
        await _case(sessions, n, 90, {"T60": (1.0, 60), "P10": (1.3, 40)})
    await _case(sessions, 6, 90, {"T60": (0.8, 60), "P10": "EXIT_OBSERVATION_ENDED"})

    async def rows(sample: str) -> tuple[dict[str, Any], list[str]]:
        query = views.ExitQuery(variant="C", sample=sample)
        found = await views.comparison(sessions, query, now=NOW)
        return {r["code"]: r for r in found["exits"]}, found["warnings"]

    complete, warnings = await rows("complete")
    assert complete["P10"]["figures"]["positions"] == 3 == complete["T60"]["figures"]["positions"]
    assert complete["P10"]["figures"]["net"] < 0 and "WAITING_RULES_FAVOURED" not in warnings
    everything, warnings = await rows("all")
    assert everything["P10"]["figures"]["positions"] == 6
    assert everything["T60"]["figures"]["positions"] == 7
    assert everything["P10"]["figures"]["net"] > complete["P10"]["figures"]["net"]
    assert {"WAITING_RULES_FAVOURED", "DIFFERENT_CASE_COUNTS", "FEW_CASES"} <= set(warnings)
    against = complete["P10"]["against_reference"]
    assert (against["better"], against["worse"]) == (1, 2)
    shown = await views.cases(
        sessions, views.ExitQuery(variant="C"), now=NOW, picked=["T60", "P10"]
    )
    assert shown["total"] == 3 and set(shown["cases"][0]["exits"]) == {"T60", "P10"}


def test_the_query_refuses_what_it_does_not_know():
    for change in ({"variant": "Z"}, {"delay": 7}, {"family": "LUCK"}, {"sample": "best"}):
        with pytest.raises(ValueError, match="unknown"):
            views.ExitQuery(**change)
    codes = views.ExitQuery(variant="C", family="PROFIT").codes
    assert rules.REFERENCE in codes and "W_PART" not in views.ExitQuery(variant="C").codes


async def test_a_rule_that_watches_traders_counts_only_where_the_traders_are_proven(sessions):  # noqa: F811
    """Two markets are watched to the end by account state, one also by trades."""
    await runner.freeze(sessions, operator="op", now=NOW)
    await _case(sessions, 0, 300, {"W_FADE": (1.3, 40)}, traders=45)
    await _case(sessions, 1, 300, {"W_FADE": "EXIT_OBSERVATION_ENDED"}, traders=45)
    await _case(sessions, 2, 300, {"W_FADE": (0.9, 40)})
    found = await views.comparison(sessions, views.ExitQuery(variant="C"), now=NOW)
    rows = {r["code"]: r for r in found["exits"]}
    assert rows["T60"]["figures"]["positions"] == rows["P10"]["figures"]["positions"] == 3
    assert rows["W_FADE"]["figures"]["positions"] == 1 and rows["W_FADE"]["figures"]["net"] < 0
    assert rows["W_FADE"]["against_reference"]["pairs"] == 1
    assert "TRADERS_NOT_PROVEN" in found["warnings"]
    assert "DIFFERENT_CASE_COUNTS" not in found["warnings"]
