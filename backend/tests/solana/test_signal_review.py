"""What the independent review found, each held by a test. SYNTHETIC data only."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, insert, select, update

from src.solana.api import create_app
from src.solana.markets import persistence as market_schema
from src.solana.markets import runner as market_runner
from src.solana.signals import (
    __main__ as command,
)
from src.solana.signals import (
    decide,
    evaluation,
    execution,
    expectancy,
    lifecycle,
    marketport,
    measure,
    persistence,
    portfolio,
    rules,
    runner,
    scoring,
    service,
    sources,
    timing,
    views,
)
from src.solana.signals import sql as s
from src.solana.signals.contracts import State
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc
from tests.solana.signal_support import (
    CREATOR,
    ESTABLISHED,
    LATER,
    NOTHING,
    SOL,
    T0,
    after,
    at,
    consensus_market,
    found,
    judged,
    lead_trigger,
    reading,
    recorded,
    status,
    subject,
    wallet,
    winners,
)
from tests.solana.test_signal_rules import case, climb, d_case
from tests.solana.test_signal_store import (  # noqa: F401
    BASE,
    WHEN,
    Pair,
    api,
    count,
    fill,
    go,
    pair,
)
from tests.solana.test_strategy_research import NOW, growing
from tests.solana.test_wallet_analytics import _no_check

DAY = timedelta(days=1)


# --- how a hypothesis is judged -----------------------------------------------------------


def forward(strategy: str, factor: float, *, start: int = 0, number: int = 200, **kw: Any) -> list:
    """Closed cases, one every 200 minutes: 200 of them take 28 days."""
    kw.setdefault("qualified", True)
    return [
        case(n, factor + 0.01 * (n % 7), strategy=strategy, minute=n * 200, **kw)
        for n in range(start, start + number)
    ]


def looks(own: list, rivals: list, now: Any, known: Mapping[str, Any] | None = None) -> list:
    cases = {**{x: [] for x in rules.STRATEGIES}, "D": own, "B": rivals}
    return evaluation.looks(cases, {}, {"D": T0}, known or {}, now)


MONTH = T0 + timedelta(days=33)


def test_refused_signals_never_confirm_a_hypothesis():
    rivals = forward("B", 0.8)
    refused = forward("D", 1.4, qualified=False)
    assert {x.verdict for x in looks(refused, rivals, MONTH)} == {"INSUFFICIENT_EVIDENCE"}
    passed = looks(forward("D", 1.4), rivals, MONTH)
    assert [(x.name, x.verdict) for x in passed] == [
        ("24", "INSUFFICIENT_EVIDENCE"), ("168", "INSUFFICIENT_EVIDENCE"), ("720", "SUPPORTED"),
    ]  # fmt: skip


def test_the_comparison_belongs_to_the_judgement():
    own = forward("D", 1.4)
    assert looks(own, forward("B", 1.6), MONTH)[-1].verdict == "NOT_SUPPORTED"
    assert looks(own, [], MONTH)[-1].verdict == "INSUFFICIENT_EVIDENCE"
    unsafe = forward("B", 0.8, security="UNKNOWN")
    assert looks(own, unsafe, MONTH)[-1].verdict == "INSUFFICIENT_EVIDENCE"


def test_a_planned_look_is_taken_once_and_only_the_last_one_settles():
    own, rivals = forward("D", 1.4), forward("B", 0.8)
    identity = rules.hypothesis("D")["id"]
    assert looks(own, rivals, T0 + timedelta(hours=25)) == []  # its exits are not over yet
    assert [x.name for x in looks(own, rivals, T0 + timedelta(hours=52))] == ["24"]
    failed = {identity: {"24": "x", "168": "x", "720": "NOT_SUPPORTED"}}
    assert looks(own, rivals, MONTH + DAY, failed) == []  # a better later moment is no new look
    empty = expectancy.evaluate(expectancy.sample([]), seed="t")
    stage = lambda seen, frozen=True: expectancy.stage(empty, seen, frozen=frozen)  # noqa: E731
    assert stage({"720": "NOT_SUPPORTED"}) == "FAILED"
    assert stage({"24": "SUPPORTED", "168": "SUPPORTED"}) == "FORWARD_TESTING"
    assert stage({"720": "SUPPORTED"}) == "VALIDATED"
    assert stage({}, frozen=False) == "INSUFFICIENT_DATA"


def test_a_confirmation_can_only_be_taken_back_and_belongs_to_one_hypothesis():
    identity = rules.hypothesis("D")["id"]
    seen = {identity: {"24": "x", "168": "x", "720": "SUPPORTED"}}
    later = [replace(c, signal_at=c.signal_at + 30 * DAY) for c in forward("D", 0.7)]
    assert looks(later, [], MONTH + 20 * DAY, seen) == []  # only at its planned moment
    taken = looks(later, [], MONTH + 30 * DAY, seen)
    assert [(x.name, x.verdict) for x in taken] == [("1440", "NOT_SUPPORTED")]
    good = [replace(c, signal_at=c.signal_at + 30 * DAY) for c in forward("D", 1.4)]
    kept = looks(good, [], MONTH + 30 * DAY, seen)
    assert [(x.name, x.verdict) for x in kept] == [("1440", "SUPPORTED")]
    passed = {identity: {**seen[identity], "1440": "SUPPORTED"}}
    assert looks(good + later, [], MONTH + 45 * DAY, passed) == []  # asked once, not again
    empty = {x: [] for x in rules.STRATEGIES}
    assert evaluation._forward(empty, {"D": T0}, passed)["D"]["stage"] == "VALIDATED"
    seen[identity]["1440"] = "NOT_SUPPORTED"
    assert looks(later, [], MONTH + 90 * DAY, seen) == []
    assert evaluation._forward(empty, {"D": T0}, seen)["D"]["stage"] == "DEGRADED"
    other = {"si-d1:another": {"720": "SUPPORTED"}}
    assert evaluation._forward(empty, {"D": T0}, other)["D"]["stage"] == "FORWARD_TESTING"


def test_a_loosened_check_is_another_hypothesis(monkeypatch):
    before = rules.hypothesis("D")["id"]
    assert rules.hypothesis("D")["rules"] == rules.VERSION
    monkeypatch.setattr(rules, "MIN_REAL_SOL", 1)
    monkeypatch.setattr(rules, "VERSION", f"x:{rules.digest_of(rules.document())[:12]}")
    assert rules.hypothesis("D")["id"] != before


def test_cases_that_share_any_wallet_or_group_are_one_cluster():
    links = [{"a", "b"}, {"b", "c"}, {"c", "d"}, {"x"}]
    cases = [case(n, 1.2, links=frozenset(x), minute=n * 20) for n, x in enumerate(links)]
    joined = expectancy.joined(cases)
    assert [joined[c.key] for c in cases] == ["a", "a", "a", "x"]
    assert expectancy.evaluate(expectancy.sample(cases), seed="t")["groups"] == 2
    alone = case(9, 1.2, links=frozenset())
    assert expectancy.joined([alone]) == {alone.key: "Mint9"}
    held = [case(n, 1.2, links=frozenset({f"w{n}", "hub"}), minute=0) for n in range(6)]
    assert portfolio.summary(portfolio.run("B", held))["refused"] == {"GROUP_LIMIT": 3}


# --- what a decision may know -------------------------------------------------------------


def test_a_decision_waits_for_every_trade_its_checks_read():
    rows = consensus_market()
    s_ = subject(rows, prior=winners(1, 2, 3, 4))
    trigger = measure.confirmed_consensus(s_)[0]
    trade = s_.tape.trades[trigger.index]
    before = [x for x in s_.tape.trades[: trigger.index] if (trade.at - x.at).total_seconds() > 700]
    assert before  # inside the reference span, outside the window of the trigger
    arrived = trade.at + timedelta(seconds=400)
    late = {(before[-1].signature, before[-1].event_index): arrived}
    c, decisions = judged(
        subject(rows, prior=winners(1, 2, 3, 4), known=late), trigger, [reading(20)]
    )
    assert c.available_at == arrived and decisions[0].decided_at == arrived
    much_later = {k: trade.at + timedelta(hours=2) for k in late}
    c = found(subject(rows, prior=winners(1, 2, 3, 4), known=much_later), trigger)
    assert decide.mode_of(c, c.available_at) == "RECONSTRUCTED"


def test_a_creator_or_launch_learned_later_is_unknown_at_the_decision():
    s_ = subject(consensus_market(), prior=winners(1, 2, 3, 4))
    trigger = measure.confirmed_consensus(s_)[0]
    s_.creator_known_at = s_.launch_known_at = LATER
    c, decisions = judged(s_, trigger, [reading(20)])
    assert c.features["creator"] is None and c.features["creator_sold"] is None
    assert status(decisions[0], "creator") == "UNKNOWN"
    assert c.market.age_basis == "AT_LEAST"
    s_.creator_known_at = s_.launch_known_at = T0 - DAY
    assert found(s_, trigger).market.age_basis == "LAUNCH_FEED"


@pytest.mark.parametrize("among_top,expected", [(True, "PASS"), (False, "INCOMPLETE")])
def test_a_creator_missing_from_the_top_holders_may_have_sold(among_top, expected):
    _, c, _ = d_case()
    gap = replace(c, features={**c.features, "creator_course_proven": False})
    seen = [reading(20, creator_among_top=among_top)]
    decisions = decide.decide(gap, seen, scoring.Record(), now=LATER, mode="LIVE")
    assert status(decisions[0], "creator") == expected


def test_a_signal_known_after_its_validity_is_no_signal(monkeypatch):
    monkeypatch.setitem(rules.VALID_SECONDS, "D", 120)
    s_, c, decisions = d_case([reading(20)])
    assert decisions[-1].state is State.PAPER_SIGNAL
    late = replace(c, available_at=c.signal_at + timedelta(seconds=119))
    kept = decide.decide(late, [reading(20)], scoring.Record(), now=LATER, mode="LIVE")
    assert kept[-1].state is State.PAPER_SIGNAL
    late = replace(c, available_at=c.signal_at + timedelta(seconds=121))
    over = decide.decide(late, [reading(20)], scoring.Record(), now=LATER, mode="LIVE")
    assert [(d.state, d.reason) for d in over] == [(State.EXPIRED, "KNOWN_TOO_LATE")]
    assert lifecycle.steps(c.available_at, [{**d.__dict__} for d in over], None)[-1][0] == (
        State.EXPIRED
    )


# --- outcomes ------------------------------------------------------------------------------


def test_a_sale_between_the_signal_and_the_decision_is_known_at_the_entry():
    steps = [*growing(-60, 8, 10), (wallet(1), "SELL", 10**12, 12.0), *growing(40, 8, 10, first=9)]
    s_ = subject(recorded(steps))
    ask = {"price": None, "groups": {wallet(1): "one"}, "now": LATER}
    base = at(20)  # decided after the sale
    blind = execution.outcome(s_.evidence, base=base, **ask)["exits"]["30"]["WALLET"]
    seen = execution.outcome(s_.evidence, base=base, since=at(0), **ask)["exits"]["30"]["WALLET"]
    assert blind["trigger"] == "MAX_HOLD" or blind["status"] == execution.UNRESOLVED
    assert seen["trigger"] == "WALLET" and seen["trigger_at"] == at(50).isoformat()


def test_a_sale_after_a_gap_in_the_traders_is_not_proven_to_be_the_first():
    steps = [*growing(-60, 14, 10), (wallet(1), "SELL", 10**12, 100.0), *growing(110, 8, 10)]
    s_ = subject(recorded(steps))
    ask = {"base": at(0), "price": None, "groups": {wallet(1): "one"}, "now": LATER}
    whole = execution.outcome(s_.evidence, **ask)["exits"]["30"]["WALLET"]
    assert whole["trigger"] == "WALLET"
    real = s_.evidence.path

    def gap(*args: Any) -> Any:
        path = real(*args)
        path.traders_until = at(60)
        return path

    s_.evidence.path = gap  # type: ignore[method-assign]
    broken = execution.outcome(s_.evidence, **ask)["exits"]["30"]["WALLET"]
    assert broken["status"] == execution.UNRESOLVED and broken["at"] == at(60).isoformat()


# --- the run ------------------------------------------------------------------------------


async def signals_of(pair: Pair, *columns: Any) -> list[Any]:  # noqa: F811
    async with pair.store() as session:
        o = s.outcomes.c
        joined = s.outcomes.join(s.current, s.current.c.key == o.key)
        query = select(*columns).select_from(joined).order_by(o.key)
        return list((await session.execute(query)).all())


async def test_the_secure_sample_asks_for_safety_at_the_entry_and_not_later(pair):  # noqa: F811
    await fill(pair)
    async with pair.source.begin() as session:
        await session.execute(update(t.market_security).values(known_at=T0 + timedelta(hours=1)))
    await go(pair)
    rows = await signals_of(pair, s.outcomes.c.security, s.outcomes.c.base_at)
    assert rows and {r.security for r in rows} == {"UNKNOWN"}
    async with pair.store() as session:
        cases, _ = await evaluation._cases(session)
        assert not any(evaluation.pick(own, "secure") for own in cases.values())
        compared = (await session.execute(select(s.comparisons.c.security))).scalars()
        assert "PASS" not in set(compared)


async def test_one_market_that_cannot_be_read_stops_no_other(pair, monkeypatch):  # noqa: F811
    mints = await fill(pair, 4)
    real = sources.load

    async def breaks(session: Any, some: Any, hints: Any) -> Any:
        if mints[0] in some:
            await session.execute(select(t.trades.c.mint).where(t.trades.c.slot == "x" * 5000))
            raise ValueError("synthetic")
        return await real(session, some, hints)

    monkeypatch.setattr(sources, "load", breaks)
    report = await go(pair)
    assert report.state == "COMPLETED" and (report.markets, report.failed) == (3, 1)
    assert report.signals_new > 0 and report.remaining == 0


async def test_one_signal_that_cannot_be_decided_stops_no_other(pair, monkeypatch):  # noqa: F811
    mints = await fill(pair, 3)
    real = decide.decide

    def breaks(c: Any, *rest: Any, mode: str, **kw: Any) -> Any:
        if c.mint == mints[0] and mode != "PROBE":
            raise ValueError("synthetic")
        return real(c, *rest, mode=mode, **kw)

    monkeypatch.setattr(decide, "decide", breaks)
    report = await go(pair)
    assert report.state == "COMPLETED" and report.errors["ValueError"] > 0
    decided = {r.mint for r in await signals_of(pair, s.current.c.mint)}
    assert decided == set(mints[1:])
    monkeypatch.setattr(decide, "decide", real)
    await go(pair, WHEN + timedelta(minutes=1))  # it was left undecided, not forgotten
    assert {r.mint for r in await signals_of(pair, s.current.c.mint)} == set(mints)


async def test_a_database_that_is_away_is_no_fault_of_a_market(pair, monkeypatch):  # noqa: F811
    await fill(pair, 2)

    async def gone(*_: Any) -> bool:
        return False

    async def breaks(*_: Any) -> Any:
        raise OSError("synthetic")

    monkeypatch.setattr(sources, "load", breaks)
    monkeypatch.setattr(runner, "_reachable", gone)
    with pytest.raises(OSError, match="synthetic"):
        await go(pair)
    assert await count(pair, s.mints, s.mints.c.error.is_not(None)) == 0


async def test_a_pass_by_hand_and_the_service_share_one_lock(pair):  # noqa: F811
    assert service.LOCK_KEY == runner.LOCK_KEY
    if not os.environ.get("TEST_DATABASE_URL"):
        return
    async with runner.single(pair.store, service.LOCK_KEY):
        with pytest.raises(runner.Refused, match="ALREADY_RUNNING"):
            async with runner.single(pair.store):
                pass


async def test_test_data_is_no_evidence_for_a_recorded_signal(pair):  # noqa: F811
    await fill(pair, 4)
    await go(pair)
    async with pair.store() as session:
        real, marked = await runner.record(session), await runner.record(session, fixture=True)
    assert not real.rows and not real.open and (marked.rows or marked.open)


def test_a_reading_imported_afterwards_moves_no_entry():
    """The decision had already expired without it: it stays the one that counts."""
    _, c, _ = d_case()
    imported = [reading(120)]
    base = execution.base_moment(c.signal_at, c.available_at)
    assert runner._start(c, imported, None, LATER) == (at(120), True)  # in time it completes it
    made = SimpleNamespace(state="EXPIRED", decided_at=c.signal_at + timedelta(seconds=600))
    assert runner._start(c, imported, made, LATER) == (base, False)
    signal = SimpleNamespace(state="PAPER_SIGNAL", decided_at=at(120))
    assert runner._start(c, [], signal, LATER) == (at(120), True)


async def test_a_stored_final_decision_is_not_probed_again(pair, monkeypatch):  # noqa: F811
    await fill(pair)
    await go(pair)
    before = await signals_of(pair, s.outcomes.c.key, s.outcomes.c.base_at)
    async with pair.store.begin() as session:
        await session.execute(update(s.outcomes).values(resolved=False))
        await session.execute(update(s.mints).values(stale=True))

    def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("decided again")

    monkeypatch.setattr(decide, "decide", never)
    later = await go(pair, WHEN + timedelta(hours=1))
    assert later.failed == 0 and later.outcomes > 0
    assert await signals_of(pair, s.outcomes.c.key, s.outcomes.c.base_at) == before


async def test_a_pool_found_later_is_a_change(pair):  # noqa: F811
    mints = await fill(pair, 2)
    await go(pair)
    assert (await go(pair, WHEN + timedelta(minutes=1))).changed == 0
    async with pair.source.begin() as session:
        await session.execute(
            insert(t.market_pools).values(
                chain="solana", mint=mints[0], pool="P" * 44, status="POOL_STATE_VERIFIED",
                attempts=1, facts={}, updated_at=WHEN + timedelta(minutes=2), is_fixture=True,
            )
        )  # fmt: skip
    assert (await go(pair, WHEN + timedelta(minutes=5))).changed == 1


async def test_a_change_inside_the_pause_is_evaluated_after_it(pair):  # noqa: F811
    await fill(pair, 2)
    assert (await go(pair)).evaluated
    async with pair.store.begin() as session:  # something of them is still to come
        await session.execute(update(s.outcomes).values(resolved=False))
        await session.execute(update(s.mints).values(next_check_at=WHEN + timedelta(minutes=1)))
    inside = await go(pair, WHEN + timedelta(minutes=5))
    assert inside.outcomes > 0 and not inside.evaluated
    after_ = await go(pair, WHEN + timedelta(minutes=20))
    assert after_.outcomes == 0 and after_.evaluated


async def test_the_looks_are_stored_once(pair):  # noqa: F811
    await fill(pair, 1)
    await runner.freeze(pair.store, operator="op", now=T0)
    await go(pair, WHEN, evaluate=True)
    first = await count(pair, s.verdicts)
    assert first == 4  # two hypotheses, after one and after seven days
    await evaluation.compute(pair.store, pair.source, now=WHEN + DAY)
    assert await count(pair, s.verdicts) == first
    async with pair.store() as session:
        stages = (await evaluation.get(session, "stages")).value
    assert stages["D"]["stage"] == "FORWARD_TESTING"
    assert stages["D"]["verdicts"] == {
        "24": "INSUFFICIENT_EVIDENCE", "168": "INSUFFICIENT_EVIDENCE",
    }  # fmt: skip


# --- routes -------------------------------------------------------------------------------


async def test_a_wrong_address_of_the_store_leaves_the_cockpit_alive(pair, monkeypatch):  # noqa: F811
    for url in ("postgresql+asyncpg://u@/solana_wallet_live", "no address"):
        monkeypatch.setenv(persistence.URL_ENV, url)
        app = create_app(pair.source, clock=lambda: WHEN)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                body = (await client.get(BASE)).json()
                assert body["reason"] == "SIGNAL_STORE_MISCONFIGURED" and "no " not in body["text"]


async def test_the_reason_filter_finds_what_the_reasons_count(pair, api):  # noqa: F811
    await fill(pair, 3)
    async with pair.source.begin() as session:
        await session.execute(update(t.market_security).values(verdict="FAIL", reasons=["X"]))
    await go(pair)
    async with pair.store.begin() as session:
        for table in (s.current, s.outcomes, s.signals, s.comparisons):
            await session.execute(update(table).values(is_fixture=False))
    await evaluation.compute(pair.store, pair.source, now=WHEN)
    summary = (await api.get(f"{BASE}/rejected")).json()["summary"]
    assert len(summary["reasons"]) > 1
    for reason in summary["reasons"]:
        found_ = (await api.get(f"{BASE}/rejected", params={"reason": reason["key"]})).json()
        assert found_["total"] == reason["count"], reason
        assert all(reason["name"] in [f["name"] for f in i["failed"]] for i in found_["items"])


async def test_a_validation_level_selects_its_strategies(pair, api):  # noqa: F811
    await fill(pair, 2)
    await go(pair, evaluate=True)
    stages = (await api.get(BASE)).json()["stages"]
    everything = (await api.get(f"{BASE}/signals")).json()["total"]
    total = 0
    for stage in rules.STAGES:
        body = (await api.get(f"{BASE}/signals", params={"stage": stage, "limit": 200})).json()
        assert all(stages[i["strategy"]]["stage"] == stage for i in body["items"])
        total += body["total"]
    assert total == everything


async def test_the_unchanged_scenario_repeats_the_stored_expected_value(pair, api):  # noqa: F811
    """Many closed cases of one strategy, in two market classes, before one signal."""
    await fill(pair, 1)
    await go(pair)
    async with pair.store.begin() as session:
        own = (await session.execute(select(s.outcomes))).first()
        cases = [
            case(n, 1.1 + 0.02 * n, strategy=own.strategy, mint=f"Case{n}", minute=-6_000 + 30 * n)
            for n in range(24)
        ]
        for n, c in enumerate(cases):
            settled = execution.primary(c.outcome)
            values = {k: v for k, v in own._mapping.items() if k not in ("key", "document")}
            values |= {
                "key": f"{n:064x}", "mint": c.mint, "episode": c.episode, "status": settled.status,
                "market_class": own.market_class if n % 2 else "OLDER",
                "signal_at": c.signal_at, "base_at": c.base_at, "entry_at": settled.entry_at,
                "exit_at": settled.exit_at, "net": settled.net, "document": c.outcome,
            }  # fmt: skip
            await session.execute(insert(s.outcomes).values(**values))
        history = await runner.record(session, fixture=True)
        decided = (
            await session.execute(select(s.decisions).where(s.decisions.c.key == own.key))
        ).first()
        moment = decided.decided_at.replace(tzinfo=T0.tzinfo)
        document = dict(decided.document)
        facts = history.before(own.strategy, own.market_class, moment)
        document["expected"] = {
            **document["expected"], "as_of": facts.provenance.computed_at.isoformat(),
        }  # fmt: skip
        await session.execute(
            update(s.decisions).where(s.decisions.c.key == own.key).values(document=document)
        )
    body = (await api.get(f"{BASE}/signals/{own.key}/scenario")).json()
    assert body["computable"] and facts.cases >= rules.MIN_CASES
    assert (body["scope"], body["cases"], body["net"]) == (
        facts.market_class, facts.cases, facts.mean,
    )  # fmt: skip
    assert body["scope"] == own.market_class


# --- the real Market Intelligence -----------------------------------------------------------


async def test_34_the_real_market_intelligence_is_read_through_the_contract(pair):  # noqa: F811
    """Its own migration and its own pass write the tables; only the seam reads them."""
    mints = await fill(pair, 2)
    async with pair.source_engine.begin() as connection:
        await market_schema.migrate(connection, check=_no_check)
    moment = T0 + timedelta(minutes=2)
    await market_runner.run(pair.source, now=moment)
    pair.writes.clear()
    async with pair.source() as session:
        assert await marketport.version(session) == 1
        book = await marketport.load(session, mints)
    assert book.status == "AVAILABLE" and set(book.rows) == set(book.newest) == set(mints)
    now = book.at(mints[0], moment + timedelta(minutes=1))
    assert now.status == "AVAILABLE" and now.rules_version and now.possible is not None
    assert {"ESTABLISHED", "PERSISTENT", "OLDER_LIQUID"} <= set(now.classes)
    assert now.current["evaluated_at"] == moment
    assert book.at(mints[0], moment - timedelta(seconds=1)).status == "NO_RECORD"
    assert book.at(mints[0], moment + timedelta(minutes=30)).status == "STALE"
    await go(pair)
    assert pair.writes == []  # read, never written
    async with pair.store() as session:
        documents = (await session.execute(select(s.signals.c.document))).scalars().all()
    seen = [d["market"]["market_intelligence"] for d in documents]
    assert {x["status"] for x in seen} <= {"AVAILABLE", "STALE", "NO_RECORD"}
    for d, x in zip(documents, seen, strict=True):
        assert x["as_of"] is None or x["as_of"] <= d["available_at"]


def test_without_a_market_record_a_signal_says_so():
    s_ = subject(consensus_market(), prior=winners(1, 2, 3, 4))
    trigger = measure.confirmed_consensus(s_)[0]
    assert found(s_, trigger, market=NOTHING).market.market_intelligence["status"] == "UNAVAILABLE"
    assert found(s_, trigger, market=ESTABLISHED).market.market_class == "ESTABLISHED"


__all__ = ["NOW", "SOL", "after", "climb", "lead_trigger"]


async def test_the_wallet_profiles_of_today_stand_apart_from_the_decision(pair):  # noqa: F811
    await fill(pair)
    await go(pair)
    async with pair.store() as session:
        rows = (await session.execute(select(s.signals.c.key, s.signals.c.document))).all()
    key, document = next((k, d) for k, d in rows if d["wallets"])
    named = document["wallets"][0]["address"]
    async with pair.store.begin() as session:
        await session.execute(
            update(s.results)
            .where(s.results.c.name == "profiles")
            .values(value=[{"address": a, "positions": 12} for a in (named, "someone else")])
        )
    found = await views.Views(pair.store).detail(key)
    assert found is not None and found["profiles_at"] is not None
    assert found["profiles"] == {named: {"address": named, "positions": 12}}
    assert "profiles" not in found["candidate"] and "profiles" not in (found["decision"] or {})


def _priced(found: Any) -> str:
    """The entry of the result on the same page: both name one moment."""
    base = datetime.fromisoformat(found["outcome"]["base_at"])
    return (base + timedelta(seconds=rules.PRIMARY["delay"])).isoformat()


async def test_the_modelled_entry_is_the_one_the_evaluation_prices(pair: Pair) -> None:  # noqa: F811
    await fill(pair)
    await go(pair)
    async with pair.store() as session:
        row = (await session.execute(select(s.signals))).first()
    assert row is not None
    # Received two days after the event, it is a reconstruction and counts from the block.
    late, base = utc(row.signal_at) + timedelta(days=2), utc(row.signal_at)
    async with pair.store.begin() as session:
        await session.execute(
            update(s.signals).where(s.signals.c.key == row.key).values(available_at=late)
        )
        await session.execute(
            update(s.outcomes).where(s.outcomes.c.key == row.key).values(base_at=base)
        )
    found = await views.Views(pair.store).detail(row.key)
    assert found is not None
    assert found["timing"]["modelled_entry_at"] == _priced(found) < late.isoformat()
    async with pair.store.begin() as session:
        await session.execute(delete(s.outcomes).where(s.outcomes.c.key == row.key))
    found = await views.Views(pair.store).detail(row.key)
    assert found is not None and found["timing"]["modelled_entry_at"] is None


@pytest.mark.parametrize("last", ["reading", "safety", "trade"])
def test_the_evidence_is_there_with_the_last_of_it(last: str) -> None:
    base = datetime(2026, 12, 29, 10, tzinfo=UTC)
    at = {k: base + timedelta(seconds=300 if k == last else 10) for k in
          ("reading", "safety", "trade")}  # fmt: skip
    signal = SimpleNamespace(
        strategy="A", signal_at=base, available_at=at["trade"], recorded_at=base,
        document={
            "market": {"market_intelligence": {
                "status": "AVAILABLE", "recorded_at": at["reading"].isoformat()}},
            "features": {},
        },
    )  # fmt: skip
    gate = {"key": "security", "status": "PASS", "reason": None, "at": at["safety"].isoformat()}
    first = SimpleNamespace(document={"gates": [gate]}, decided_at=base, recorded_at=base)
    stored = timing.available(recorded_at=base, committed_by=base, source="si_runs")
    told = views._timing(signal, first, stored, None)
    assert base + timedelta(seconds=300) <= datetime.fromisoformat(told["evidence_at"])


async def test_an_assumed_storing_proves_no_entry(pair: Pair) -> None:  # noqa: F811
    await fill(pair)
    await go(pair)
    async with pair.store.begin() as session:
        run = dict((await session.execute(select(s.runs))).one()._mapping)
        await session.execute(update(s.runs).values(finished_at=None))
        # How long a run takes is only known from the one before: an assumption for this one.
        before = utc(run["started_at"]) - timedelta(minutes=5)
        await session.execute(
            insert(s.runs).values(
                **{k: v for k, v in run.items() if k not in ("id", "started_at", "finished_at")},
                started_at=before, finished_at=before + timedelta(seconds=20),
            )
        )  # fmt: skip
        key = (await session.execute(select(s.signals.c.key))).scalars().first()
    told = (await views.Views(pair.store).detail(str(key)))["timing"]  # type: ignore[index]
    assert told["stored_basis"] == "ESTIMATED"
    assert told["earliest_entry_at"] is None and told["slowest"] is None


async def test_a_signal_shows_its_way_and_whether_an_entry_was_possible(pair: Pair) -> None:  # noqa: F811
    await fill(pair)
    await go(pair)
    async with pair.store() as session:
        keys = (await session.execute(select(s.signals.c.key))).scalars().all()
    async with pair.store.begin() as session:
        one = (await session.execute(select(s.signals).where(s.signals.c.key == keys[0]))).one()
        features = {**one.document["features"], "course_proven": False}
        await session.execute(
            update(s.signals)
            .where(s.signals.c.key == keys[0])
            .values(document={**one.document, "features": features})
        )
    pair.writes.clear()
    open_windows = 0
    for key in keys:
        found = await views.Views(pair.store).detail(key)
        assert found is not None
        told = found["timing"]
        # Of the last trade a check used, which need not be its own: it is called that.
        assert told["received_at"] == found["candidate"]["available_at"]
        async with pair.store() as session:
            own = (
                await session.execute(
                    select(s.signals.c.recorded_at, s.decisions.c.decided_at)
                    .join(s.decisions, s.decisions.c.key == s.signals.c.key)
                    .where(s.signals.c.key == key)
                    .order_by(s.decisions.c.decided_at)
                )
            ).first()
        assert own is not None
        assert told["detected_at"] == utc(own.recorded_at).isoformat()
        assert told["decided_at"] == utc(own.decided_at).isoformat()
        assert told["visible_at"] is None  # nobody records it: never guessed
        assert told["reachable"] in ("NO", "UNKNOWN")  # the price is not looked up here
        assert told["earliest_entry_at"] > told["stored_at"] >= told["received_at"]
        assert told["modelled_entry_at"] == _priced(found)
        window = told["proofs"][-1]
        assert window["name"] == "Fenster vor dem Signal"
        proven = found["candidate"]["features"].get("course_proven")
        assert window["reason"] == (None if proven else "WINDOW_NOT_PROVEN")
        open_windows += not proven
        # The decision reads more than what has a moment here: it is named, not bounded.
        assert len(told["evidence_unchecked"]) == 3
        if found["decision"]["state"] != "PAPER_SIGNAL":
            assert told["reasons"]
    assert pair.writes == [] and open_windows  # both answers were there


async def test_the_page_says_when_the_run_ended_and_when_no_safety_was_read(pair):  # noqa: F811
    """A decision carries the beginning of its run; it was stored by the run's end."""
    await fill(pair)
    await go(pair)
    async with pair.store() as session:
        first = (await session.execute(select(s.decisions).order_by(s.decisions.c.seq))).first()
        (began,) = (await session.execute(select(s.runs.c.started_at))).scalars()
    assert first is not None and utc(first.recorded_at) == utc(began)
    ended = utc(began) + timedelta(seconds=40)
    gates = [g for g in first.document["gates"] if g["key"] != "security"]
    for left in (first.document["gates"], gates):
        async with pair.store.begin() as session:
            await session.execute(update(s.runs).values(finished_at=ended))
            await session.execute(
                update(s.decisions)
                .where(s.decisions.c.key == first.key, s.decisions.c.seq == first.seq)
                .values(document={**first.document, "gates": left})
            )
        told = (await views.Views(pair.store).detail(first.key))["timing"]
        assert (told["stored_at"], told["stored_by"]) == (utc(began).isoformat(), ended.isoformat())
        entry = datetime.fromisoformat(told["earliest_entry_at"])
        assert entry == ended + timedelta(seconds=told["delay"])
        known = [x["name"] for x in told["proofs"]]
        assert ("Sicherheitsnachweis" in known) is (left is not gates)
    assert "NO_PROOF" in [x["key"] for x in told["labels"]]  # none was read: never a PASS


async def test_the_timing_is_that_of_the_first_decision_and_of_its_own_proofs(pair):  # noqa: F811
    """A later decision closes the first one; its moment and its answers are not the first's."""
    await fill(pair)
    await go(pair)
    async with pair.store() as session:
        rows = (await session.execute(select(s.decisions).order_by(s.decisions.c.seq))).all()
        proven = dict(
            (await session.execute(select(s.signals.c.key, s.signals.c.document))).tuples().all()
        )
    first = {row.key: row for row in reversed(rows)}
    key = next(k for k, row in first.items() if {"security"} & {
        g["key"] for g in row.document["gates"]})  # fmt: skip
    later = dict(first[key]._mapping)
    last = max(row.seq for row in rows if row.key == key)
    moved = WHEN + timedelta(hours=5)
    gates = [
        {**g, "status": "REJECTED", "reason": "LATER"} if g["key"] == "security" else g
        for g in later["document"]["gates"]
    ]
    later |= {"seq": last + 1, "recorded_at": moved, "decided_at": moved,
              "document": {**later["document"], "gates": gates}}  # fmt: skip
    async with pair.store.begin() as session:
        await session.execute(insert(s.decisions), [later])
    for known in (True, False):
        document = proven[key]
        features = {**document["features"], "course_proven": known}
        async with pair.store.begin() as session:
            await session.execute(
                update(s.signals)
                .where(s.signals.c.key == key)
                .values(document={**document, "features": features})
            )
        found = await views.Views(pair.store).detail(key)
        told = found["timing"]
        assert told["stored_at"] <= told["stored_by"] < moved.isoformat()
        assert told["stored_basis"] == "BOUNDED"  # by the end of the run that wrote it
        safety, window = told["proofs"]
        status = next(g for g in first[key].document["gates"] if g["key"] == "security")["status"]
        assert (safety["name"], safety["status"]) == ("Sicherheitsnachweis", status)
        assert status != "REJECTED" and safety["reason"] != "LATER"
        assert window["status"] == ("PASS" if known else "UNKNOWN")


# --- what the second review found ----------------------------------------------------------


def creator_sale(sale: float, second: float, imported: timedelta | None = None) -> Any:
    """A consensus whose safety becomes known `second` after it, with a sale of the creator
    `sale` seconds after it: the candidate, its decisions and what ended it."""
    plain_one = subject(consensus_market(), prior=winners(1, 2, 3, 4))
    start = plain_one.tape.trades[measure.confirmed_consensus(plain_one)[0].index].at
    offset = (start - T0).total_seconds()
    s_ = subject(
        consensus_market(after=[(CREATOR, "SELL", 10**11, offset + sale)]),
        prior=winners(1, 2, 3, 4),
    )
    if imported is not None:
        sold = next(x for x in s_.tape.trades if x.wallet == CREATOR and x.side == "SELL")
        s_.known = {(sold.signature, sold.event_index): sold.at + imported}
    readings = [reading(offset + second)]
    c = decide.candidate(s_, measure.confirmed_consensus(s_)[0], readings, ESTABLISHED, now=LATER)
    base, qualified = runner._start(c, readings, None, LATER)
    until = base + timedelta(seconds=rules.PRIMARY["delay"])
    return base, qualified, decide.invalidated(c, readings, s_, base, until)


def test_a_creator_sale_before_the_decision_ends_the_signal():
    base, qualified, broken = creator_sale(sale=60, second=200)
    assert qualified and broken is not None and broken[1] == "CREATOR_SOLD"
    assert broken[0] > base  # it follows the decision in the archive
    assert creator_sale(sale=210, second=200)[2][1] == "CREATOR_SOLD"  # before the entry
    assert creator_sale(sale=260, second=200)[2] is None  # after it


def test_a_creator_sale_imported_after_the_entry_drops_no_case():
    assert creator_sale(sale=210, second=200, imported=timedelta(hours=3))[2] is None
    assert creator_sale(sale=60, second=200, imported=timedelta(hours=3))[2] is None


def test_a_decision_written_long_after_its_moment_is_no_live_one():
    c = d_case()[1]
    start = c.available_at
    late = reading((start - T0).total_seconds() + 200)
    moment = late.known_at
    wait = scoring.Record()
    prompt = decide.decide(c, [late], wait, now=moment + timedelta(minutes=1), mode="LIVE")
    after_outage = decide.decide(c, [late], wait, now=moment + 2 * DAY, mode="LIVE")
    assert prompt[-1].decided_at == after_outage[-1].decided_at
    assert prompt[-1].mode == "LIVE" and after_outage[-1].mode == "RECONSTRUCTED"


def test_a_look_waits_a_day_for_a_market_that_failed_and_says_so_then():
    own, rivals = forward("D", 1.4), forward("B", 0.8)
    cases = {**{x: [] for x in rules.STRATEGIES}, "D": own, "B": rivals}
    due = T0 + timedelta(hours=52)
    assert evaluation.looks(cases, {}, {"D": T0}, {}, due, missing=1) == []
    taken = evaluation.looks(cases, {}, {"D": T0}, {}, due + DAY, missing=1)
    assert [(x.name, x.document["missing_markets"]) for x in taken] == [("24", 1)]


async def test_failed_markets_are_counted_for_the_looks(pair, monkeypatch):  # noqa: F811
    mints = await fill(pair, 2)
    seen: list[int] = []

    async def compute(*_: Any, missing: int, **__: Any) -> None:
        seen.append(missing)

    monkeypatch.setattr(evaluation, "compute", compute)
    await go(pair, evaluate=True)
    async with pair.store.begin() as session:
        await session.execute(update(s.mints).where(s.mints.c.mint == mints[0]).values(error="X"))
    await go(pair, WHEN + timedelta(minutes=1), evaluate=True)
    assert seen == [0, 1]


async def test_a_result_of_earlier_rules_is_not_shown(pair):  # noqa: F811
    await fill(pair, 1)
    await go(pair, evaluate=True)
    async with pair.store.begin() as session:
        assert await evaluation.get(session, "stages") is not None
        await session.execute(update(s.results).values(rules_version="si-rules-1:earlier"))
        assert await evaluation.get(session, "stages") is None
    assert (await views.Views(pair.store).performance("all"))["result"] is None


async def test_a_signal_not_decided_yet_has_no_page(pair):  # noqa: F811
    await fill(pair, 1)
    await go(pair)
    key = (await signals_of(pair, s.current.c.key))[0].key
    assert await views.Views(pair.store).detail(key) is not None
    async with pair.store.begin() as session:
        await session.execute(s.current.delete().where(s.current.c.key == key))
    assert await views.Views(pair.store).detail(key) is None


def test_qualified_signals_are_counted_once_per_opportunity():
    twice = [case(1, 1.2, qualified=True), replace(case(1, 1.2, qualified=True), key="second")]
    summary = evaluation._summary(twice, "t")
    assert summary["signals"] == 1 and summary["qualified"] == 1


@pytest.mark.parametrize(("ended", "code"), [("DUPLICATE", 3), ("STOPPED", 0)])
async def test_a_service_kept_out_by_another_pass_is_started_again(monkeypatch, ended, code):
    class Engine:
        def connect(self) -> Any:
            raise NotImplementedError

        async def dispose(self) -> None: ...

    @contextlib.asynccontextmanager
    async def connected() -> Any:
        yield None

    async def nothing(*_: Any) -> None: ...

    async def serve(*_: Any) -> str:
        return ended

    monkeypatch.setattr(Engine, "connect", lambda self: connected())
    monkeypatch.setattr(command.persistence, "database_url", lambda: "")
    monkeypatch.setattr(command.persistence, "create_engine", lambda _: Engine())
    monkeypatch.setattr(command.persistence, "assert_signal_database", nothing)
    monkeypatch.setattr(command.persistence, "source_engine", lambda _: Engine())
    monkeypatch.setattr(command, "wallet_url", lambda: "")
    monkeypatch.setattr(command, "_serve", serve)
    assert await command.main(command.parse(["serve"])) == code

    async def freeze(*_: object, **__: object) -> list[dict[str, str]]:
        return [{"id": "si-d1", "strategy": "D"}]

    monkeypatch.setattr(command.runner, "freeze", freeze)
    assert await command.main(command.parse(["freeze", "--operator", "A"])) == 0


# --- the planned looks of a store ---------------------------------------------------------

FIRST_LOOK = timedelta(hours=24 + 26 + 1)  # its span, the last exit, the last outcome stored


async def looks_of(pair) -> list[tuple[str, str, int]]:  # noqa: F811
    async with pair.store() as session:
        rows = await session.execute(select(s.verdicts).order_by(s.verdicts.c.hypothesis))
        return [(r.strategy, r.look, r.document["missing_markets"]) for r in map(_named, rows)]


def _named(row: Any) -> Any:
    names = {rules.hypothesis(x)["id"]: x for x in ("D", "E")}
    return SimpleNamespace(strategy=names[row.hypothesis], look=row.look, document=row.document)


async def frozen_store(pair) -> list[str]:  # noqa: F811
    mints = await fill(pair, 2)
    await runner.freeze(pair.store, operator="op", now=WHEN)
    await go(pair, WHEN + timedelta(minutes=1), evaluate=True)
    return mints


async def test_a_look_is_taken_when_it_is_due_without_a_new_signal(pair):  # noqa: F811
    await frozen_store(pair)
    early = await go(pair, WHEN + FIRST_LOOK - timedelta(minutes=1))
    assert not early.evaluated and await looks_of(pair) == []
    due = await go(pair, WHEN + FIRST_LOOK)
    assert due.signals_new == 0 and due.evaluated
    assert await looks_of(pair) == [("D", "24", 0), ("E", "24", 0)]
    async with pair.store() as session:
        first = (await session.execute(select(s.verdicts))).all()
    again = await go(pair, WHEN + FIRST_LOOK + timedelta(hours=1))
    assert not again.evaluated
    await go(pair, WHEN + FIRST_LOOK + timedelta(hours=2), evaluate=True)
    async with pair.store() as session:
        assert (await session.execute(select(s.verdicts))).all() == first


async def test_a_failed_market_holds_a_stored_look_back_for_a_day_at_most(pair):  # noqa: F811
    mints = await frozen_store(pair)
    async with pair.store.begin() as session:
        failed = update(s.mints).where(s.mints.c.mint == mints[0]).values(error="ValueError")
        await session.execute(failed)
    await go(pair, WHEN + FIRST_LOOK, evaluate=True)
    assert await looks_of(pair) == []
    late = await go(pair, WHEN + FIRST_LOOK + DAY)
    assert late.evaluated
    assert await looks_of(pair) == [("D", "24", 1), ("E", "24", 1)]


async def test_a_freeze_is_shown_after_the_next_evaluation_without_a_new_signal(pair):  # noqa: F811
    await fill(pair, 1)
    await go(pair, evaluate=True)
    await runner.freeze(pair.store, operator="op", now=WHEN)
    assert (await go(pair, WHEN + timedelta(minutes=16))).evaluated
    async with pair.store() as session:
        stages = await evaluation.get(session, "stages")
    assert stages.value["D"]["frozen_at"] is not None
    assert not (await go(pair, WHEN + timedelta(minutes=40))).evaluated


def test_the_schedule_names_window_earliest_moment_and_what_is_missing():
    start, name = {"D": T0}, rules.hypothesis("D")["id"]
    now = T0 + timedelta(hours=30)
    first, week, _ = evaluation.schedule(start, {}, now, missing=0)
    assert first["until"] == T0 + DAY and first["earliest"] == T0 + FIRST_LOOK
    assert first["state"] == "WAITING_FOR_EXITS" and week["state"] == "OBSERVING"
    late = T0 + timedelta(hours=60)
    assert evaluation.schedule(start, {}, late, missing=0)[0]["state"] == "DUE"
    held = evaluation.schedule(start, {}, late, missing=2)[0]
    assert held["state"] == "WAITING_FOR_MARKETS" and held["latest"] == T0 + FIRST_LOOK + DAY
    done = {name: {"24": SimpleNamespace(verdict="INSUFFICIENT_EVIDENCE", judged_at=late)}}
    taken = evaluation.schedule(start, done, late, missing=2)[0]
    assert (taken["state"], taken["judged_at"]) == ("TAKEN", late)


@pytest.mark.parametrize("status", ["AVAILABLE", "STALE", "UNAVAILABLE"])
def test_the_evidence_of_a_decision_is_dated_with_what_its_writers_take(
    status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each row with the assumed time of its own writer, and the entry with the delay in force."""
    signal_at = NOW - timedelta(minutes=5)
    received, read = signal_at + timedelta(seconds=2), signal_at + timedelta(seconds=3)
    scored = signal_at + timedelta(seconds=4)
    reading = {"status": status, "recorded_at": scored.isoformat()}
    row = SimpleNamespace(
        signal_at=signal_at, available_at=received, recorded_at=NOW, strategy="D",
        document={"market": {"market_intelligence": reading}, "features": {}},
    )  # fmt: skip
    gate = {"key": "security", "status": "PASS", "reason": None, "at": read.isoformat()}
    first = SimpleNamespace(decided_at=NOW, recorded_at=NOW, document={"gates": [gate]})
    given: dict[str, Any] = {}
    real = timing.stored_case

    def kept(**kw: Any) -> Any:
        given.update(kw)
        return real(**kw)

    monkeypatch.setattr(timing, "stored_case", kept)
    stored = timing.available(recorded_at=NOW, bound=timing.STORED, source="si_runs")
    told = views._timing(row, first, stored, received)
    dated = {x.source: (x.not_before, x.at) for x in given["others"]}
    wanted = {"wi_market_security": (read, read + timing.STORED)}
    if status != "UNAVAILABLE":
        wanted["mi_score_history"] = (scored, scored + timing.EVALUATED)
    assert dated == wanted and timing.EVALUATED and timing.STORED
    assert told["delay"] == rules.PRIMARY["delay"] == 30
