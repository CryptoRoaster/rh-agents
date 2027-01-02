"""The rules of the evaluation nobody had planted a fault in: its limits in time, its two
halves, what the simulation may count, and what the page makes of a whole report.

SYNTHETIC FIXTURES only, apart from the stored report of the documentation.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, insert, select, update

from src.solana.efficiency import (
    baseline,
    cohorts,
    detect,
    holdout,
    load,
    lookahead,
    observation,
    obstacles,
    replay,
    report,
    scenarios,
    study,
    windows,
)
from src.solana.efficiency.knowledge import Checks
from src.solana.hub import efficiency as hub
from src.solana.markets import sql as mi
from src.solana.signals import runner, timing
from src.solana.signals.timing import Available, Basis
from src.solana.wallets import discovery as dc
from src.solana.wallets import sql as t
from src.solana.wallets.research.history import utc
from tests.solana.signal_support import consensus_market
from tests.solana.test_efficiency import (
    LAST,
    PRICES,
    add_watches,
    arrive,
    at,
    link,
    seen_with,
    traces,
)
from tests.solana.test_efficiency_evidence import chain, market, proof, signal
from tests.solana.test_efficiency_evidence import observed as seen_of
from tests.solana.test_evaluation_method import fast, running
from tests.solana.test_intelligence_hub import put
from tests.solana.test_market_review import source_row
from tests.solana.test_signal_store import WHEN, Pair, fill, pair  # noqa: F401
from tests.solana.test_strategy_research import NOW

DATA = Path(__file__).parents[3] / "docs" / "data" / "intelligence-efficiency.json"


# ------------------------------------------------------------- what a market hour costs


def test_what_was_spent_before_anything_was_watched_is_no_price_of_it() -> None:
    watched = observation.Watched("a", at(0), at(3_600), "QUIET", 1)
    inside = [link(0, 1_800), link(1_800, 3_600, "DISCONNECTED")]
    before = [link(-9_000, -8_000), link(-7_000, -6_000), link(-5_000, -4_000, "DISCONNECTED")]
    plain, more = seen_with(inside, watched), seen_with([*before, *inside], watched)
    assert report.hour_price(plain, at(0), at(3_600)) == 82.0
    assert report.hour_price(more, at(0), at(3_600)) == 82.0
    assert report.disconnects(more) == report.disconnects(plain) == 1.0
    assert [c["start"] for c in more.at_work] == [at(0), at(1_800)]
    assert load.Observed(None, [], {}, inside).at_work == []
    assert report.hour_price(seen_with([]), at(0), at(3_600)) is None


async def test_a_whole_report_keeps_its_halves_and_its_end_apart(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything that could only be wrong in how the parts are put together."""
    now = holdout.SEEN_UNTIL
    began = now - timedelta(hours=2)
    await add_watches(pair.source, began)
    ends = [(began, began + timedelta(minutes=30)), (now - timedelta(hours=1), now)]
    early = (began - timedelta(hours=5), began - timedelta(hours=4))

    def made(span: tuple[datetime, datetime]) -> dict[str, Any]:
        return {"start": span[0], "end": span[1], "outcome": "SESSION_BYTES", "reserved": 41}

    real = load.observed

    async def observed(*args: Any, **kw: Any) -> load.Observed:
        return replace(await real(*args, **kw), connections=[made(x) for x in (early, *ends)])

    asked: dict[str, Any] = {}
    one = traces(1)[0]

    def byte_prices(seen: load.Observed, _: int) -> scenarios.Prices:
        asked["prices"] = [c["end"] for c in seen.connections]
        return PRICES

    async def measured(_s: Any, full: Any, until: datetime) -> Any:
        asked["full"], asked["until"] = full, until
        return SimpleNamespace(pool_bytes_per_hour=None, pool_markets=0)

    def simulation(*_a: Any, **kw: Any) -> dict[str, Any]:
        asked["simulation"] = kw["until"]
        return {"state": "SIMULATED", "register": {"approved": {}}}

    async def operated(*_: Any) -> list[study.Signal]:
        ago = now - timedelta(hours=1)
        found = signal("a market nobody received a trade of")
        names = ("signal_at", "received_at", "imported_at", "detected_at", "decided_at",
                 "persisted_at")  # fmt: skip
        return [replace(found, **dict.fromkeys(names, ago))]

    monkeypatch.setattr(load, "operated", operated)
    monkeypatch.setattr(load, "observed", observed)
    monkeypatch.setattr(load, "traces", lambda *_: [(began, one), (now, one)])
    monkeypatch.setattr(load, "byte_prices", byte_prices)
    monkeypatch.setattr(report.measure, "measured", measured)
    monkeypatch.setattr(report, "simulation", simulation)
    monkeypatch.setattr(report, "established", lambda *_: {})
    monkeypatch.setattr(report, "explored", lambda *_: None)
    found = await report.everything(
        pair.source, pair.store, None, now=now, hours=24, days=2, workers=1, say=lambda _: None
    )
    assert found["simulation"]["state"] == "SIMULATED"
    safety = found["security"]["operated"]  # its readings were not loaded: that is not "never"
    assert (safety["signals"], safety["not_looked_up"], safety["by_signal"]) == (0, 1, {})
    assert asked["prices"] == [early[1], ends[0][1]]  # over in the earlier half
    assert asked["full"] == ends and asked["until"] == now == asked["simulation"]
    rows = {r["strategy"]: r for r in found["feasibility"]["rows"]}
    hour = found["baseline"]["24"]["efficiency"]["credits_per"]["market_hour"]["value"]
    assert rows["D"]["credits_of_one_window"] == pytest.approx(24 * hour, abs=1)


def test_the_rule_is_chosen_from_the_earlier_half_with_its_own_breaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [(at(n * 60), x) for n, x in enumerate(sorted(traces(60), key=lambda x: x.mint[-1]))]
    first, border, _ = report.halves(pool)
    last = pool[-1][0]
    seen = replace(
        seen_with([link(0, 600, "DISCONNECTED"), link(7_200, 10_000)]), watches=[], since=first
    )
    real, asked = report.choose, dict[str, Any]()
    setups: dict[str, Any] = {}
    run = scenarios.run

    def choose(own: Any, prices: Any, days: int, breaks: float, apply: Any) -> Any:
        asked["traces"], asked["breaks"] = {x.mint for v in own.values() for x in v}, breaks
        return real(own, prices, days, breaks, apply)

    def simulate(job: Any) -> Any:
        setups[job[0]] = job[2]
        return job[0], run(job[1], job[2], job[3], days=job[4])

    ratios = iter((1.3, 0.9))
    monkeypatch.setattr(report, "choose", choose)
    monkeypatch.setattr(report, "_simulate", simulate)
    monkeypatch.setattr(report, "check", lambda *_: {"time_share": {"ratio": next(ratios)}})
    found = report.simulation(pool, PRICES, days=2, workers=1, seen=seen, until=last)
    assert asked["traces"] == {x.mint for moment, x in pool if moment < border}
    assert asked["breaks"] == 6.0  # one in ten minutes; the later connection never broke
    assert setups[holdout.ROW].disconnects == 6.0
    assert found["optimism"] == 1.3  # the worse of both halves, never below one
    allowed = scenarios.APPROVED_REQUESTS
    wide = {k for k in found["results"] if found["results"][k]["most_requests"] > allowed}
    beside = {**found["results"], **found["approved"]}
    assert wide and all(
        beside[k]["most_requests"] <= allowed for k in found["pareto"]["rows"]
    )  # fmt: skip


# ------------------------------------------------------------ what the simulation counts


def test_a_day_opens_no_more_connections_than_it_has_requests() -> None:
    pool = scenarios.grouped(traces())
    free = scenarios.simulate_day(pool, scenarios.Setup(), PRICES, 1)
    bound = scenarios.simulate_day(pool, scenarios.Setup(requests=7), PRICES, 1)
    assert free.requests > 7 == bound.requests and bound.credits == 7 * 41
    more = scenarios.Setup(requests=7, session_bytes=500_000, extend_bytes=500_000)
    assert scenarios.simulate_day(pool, more, PRICES, 1).requests <= 7


def test_after_the_end_of_the_recording_nothing_is_counted() -> None:
    def raised(offset: float) -> scenarios.Raised:
        return scenarios.Raised(offset, "A", Checks(), Checks(), 1.0, True)

    trace = replace(
        traces()[0], usable=(10.0, 200.0, 400.0), new_wallets=(10.0, 400.0),
        signals=(raised(20.0), raised(400.0)),
    )  # fmt: skip
    day = scenarios.Day()
    scenarios._close(day, scenarios._Slot(trace, 900.0, age=900.0), scenarios.Setup())
    assert trace.seconds == 300 and day.assumed_seconds == 600
    assert (day.usable, day.new_wallets, day.signals["A"], day.timely["A"]) == (2, 1, 1, 1)


def test_silence_before_an_end_is_no_time_watched() -> None:
    mute = scenarios.grouped(
        [
            scenarios.Trace(kind, 300.0, 0, (), (), (), mint=f"{kind}{n}")
            for kind in scenarios.CLASSES
            for n in range(20)
        ]
    )
    found = scenarios.run(mute, scenarios.Setup(), PRICES, days=2)
    assert found["connected_share"]["mean"] > 0
    lost = found["connected_share"]["mean"] - found["time_share"]["mean"]
    assert lost > 0.5 * found["connected_share"]["mean"]


# --------------------------------------------------------------- nothing from afterwards


async def test_trades_imported_after_the_end_belong_to_no_watch(pair: Pair) -> None:  # noqa: F811
    await arrive(pair.source, LAST + timedelta(seconds=1))
    mint = consensus_market()[0]["mint"]
    await put(pair.source, t.sources, source_row("stream:x"))
    async with pair.source.begin() as session:
        await session.execute(
            update(t.trades).values(
                source_key="stream:x", is_fixture=False, known_at=LAST, imported_at=LAST
            )
        )
        late = (await session.execute(select(t.trades.c.signature).limit(1))).scalar_one()
        await session.execute(
            update(t.trades)
            .where(t.trades.c.signature == late)
            .values(imported_at=LAST + timedelta(hours=1))
        )
    await put(pair.source, t.market_watches, {
        "watch_key": "w", "chain": "solana", "mint": mint, "source_key": "stream:x",
        "subscribed_at": LAST - timedelta(seconds=60), "ended_at": LAST + timedelta(seconds=5),
        "end_reason": "QUIET", "messages": 9, "trades": 9, "is_fixture": False,
        "recorded_at": LAST + timedelta(seconds=6),
    })  # fmt: skip
    start = LAST - timedelta(days=1)
    counts = [
        len((await load.observed(pair.source, None, start, end)).watches[0].trades)
        for end in (LAST + timedelta(minutes=1), LAST + timedelta(hours=2))
    ]
    assert counts[1] == counts[0] + 1 > 1


async def test_a_launch_written_after_the_end_is_not_known(pair: Pair) -> None:  # noqa: F811
    mint = consensus_market()[0]["mint"]
    await put(pair.source, t.launches, {
        "id": uuid4(), "chain": "solana", "mint": mint, "launched_at": LAST,
        "first_known_at": NOW, "launch_mode": "STANDARD", "mode_basis": "x",
        "price_quality": "x", "liquidity_quality": "x", "creator_status": "UNKNOWN",
        "authority_status": "NOT_READ", "updated_at": NOW, "is_fixture": False,
    })  # fmt: skip
    await put(pair.source, t.market_watches, {
        "watch_key": "w", "chain": "solana", "mint": mint, "source_key": "stream:x",
        "subscribed_at": NOW - timedelta(seconds=90), "ended_at": NOW - timedelta(seconds=60),
        "end_reason": "QUIET", "messages": 9, "trades": 9, "is_fixture": False,
        "recorded_at": NOW - timedelta(seconds=60),
    })  # fmt: skip
    told = [
        (await load.observed(pair.source, None, NOW - timedelta(days=1), end)).watches[0]
        for end in (NOW - timedelta(seconds=1), NOW)
    ]
    assert [w.launched_at for w in told] == [None, LAST]


async def test_a_later_decision_and_a_later_hint_are_not_read(pair: Pair) -> None:  # noqa: F811
    await fill(pair, 2)
    await runner.run(pair.store, pair.source, now=WHEN)
    async with pair.store.begin() as session:
        await session.execute(update(runner.s.signals).values(is_fixture=False))
        await session.execute(
            update(runner.s.signals).values(recorded_at=WHEN - timedelta(minutes=5))
        )
    start = NOW - timedelta(days=30)
    assert await load.operated(pair.store, pair.source, start, WHEN)
    early = await load.operated(pair.store, pair.source, start, WHEN - timedelta(seconds=1))
    assert early == []  # found by then, but not decided
    await put(pair.source, t.relation_hints, {
        "hint_key": "h", "kind": "SAME_SLOT_BUYS", "category": "STATISTICAL",
        "members": ["a", "b"], "member_count": 2, "strength": 80, "evidence": {},
        "counter": "x", "first_seen_at": WHEN, "last_seen_at": WHEN, "current": True,
        "rules_version": "x", "is_fixture": False,
    })  # fmt: skip
    ends = (WHEN - timedelta(seconds=1), WHEN)
    hints = [(await replay.record(pair.source, start, end, fixture=True)).hints for end in ends]
    assert len(hints[1]) == len(hints[0]) + 1


@pytest.mark.parametrize(
    ("state", "finished", "dropped"),
    [("REFRESHED", 20, True), ("NOT_DUE", 20, False), ("REFRESHED", 61, False)],
)
async def test_a_dropped_relation_counts_until_a_pass_of_the_recording_dropped_it(
    pair: Pair, state: str, finished: int, dropped: bool,  # noqa: F811
) -> None:  # fmt: skip
    """The row says when it was found last. Between that and the next pass it was in force."""
    await fill(pair, 2)
    found, end = WHEN, WHEN + timedelta(seconds=60)
    await put(pair.source, t.relation_hints, {
        "hint_key": "h", "kind": "SAME_FUNDER", "category": "STATISTICAL",
        "members": ["a", "b"], "member_count": 2, "strength": 80, "evidence": {},
        "counter": "x", "first_seen_at": found, "last_seen_at": found, "current": False,
        "rules_version": "x", "is_fixture": False,
    })  # fmt: skip
    await put(pair.source, t.analytics_runs, {
        "run_id": uuid4(), "started_at": found + timedelta(seconds=10),
        "finished_at": found + timedelta(seconds=finished), "state": "PARTIAL", "trigger": "x",
        "marked_stale": 0, "computed": 0, "failed": 0, "remaining_stale": 1,
        "notes": {"relations": {"state": state}}, "rules_version": "x",
    })  # fmt: skip
    rec = await replay.record(pair.source, NOW - timedelta(days=30), end, fixture=True)

    def joined(seconds: int) -> bool:
        at = found + timedelta(seconds=seconds)
        return "a" in detect.research_groups(rec.hints, at).hinted

    assert joined(15)  # no longer found, and nobody knew yet
    assert joined(40) is not dropped


@pytest.mark.parametrize(("finished", "readable"), [(120, 120), (None, 0)])
async def test_a_relation_is_known_from_the_end_of_the_pass_that_found_it(
    pair: Pair, finished: int | None, readable: int,  # noqa: F811
) -> None:  # fmt: skip
    """It bears the start of its pass. Without a recorded end the start is all there is."""
    await fill(pair, 2)
    found, start = WHEN, NOW - timedelta(days=30)
    await put(pair.source, t.relation_hints, {
        "hint_key": "h", "kind": "SAME_FUNDER", "category": "STATISTICAL",
        "members": ["a", "b"], "member_count": 2, "strength": 80, "evidence": {},
        "counter": "x", "first_seen_at": found, "last_seen_at": found, "current": True,
        "rules_version": "x", "is_fixture": False,
    })  # fmt: skip
    await put(pair.source, t.analytics_runs, {
        "run_id": uuid4(), "started_at": found, "state": "COMPLETED", "trigger": "x",
        "finished_at": None if finished is None else found + timedelta(seconds=finished),
        "marked_stale": 0, "computed": 0, "failed": 0, "remaining_stale": 0,
        "notes": {"relations": {"state": "REFRESHED"}}, "rules_version": "x",
    })  # fmt: skip

    async def record(seconds: int) -> replay.Recording:
        end = found + timedelta(seconds=seconds)
        return await replay.record(pair.source, start, end, fixture=True)

    def there(hints: Any) -> bool:
        return any("a" in h.members for h in hints)

    rec = await record(3_600)
    mint = next(m for m in rec.mints if replay.View(rec, m).rows)
    for seconds in (0, 1, 60, 119, 120, 121):
        seen = replay.View(rec, mint).at(found + timedelta(seconds=seconds)).subjects[mint].hints
        assert there(seen) is (seconds >= readable), seconds
    assert there((await record(60)).hints) is (finished is None)  # nothing from after the limit
    # And so it is told of a stored signal that counted with it.
    at = found + timedelta(seconds=60)
    s = replace(running("k"), signal_at=at, wallets=("a",), imported_at=None)
    for moment, told in ((60, "POSSIBLE"), (121, "IN_TIME")):
        one = lookahead.used(s, rec)["relation"]
        own = lookahead.kind(one, found + timedelta(seconds=moment))
        assert own == ("NO_PROOF" if finished is None else told)


@pytest.mark.parametrize("finished", [None, 80])
async def test_a_run_after_the_end_proves_no_storing(pair: Pair, finished: int | None) -> None:  # noqa: F811
    """Neither by its beginning nor by its length: at the end of the recording nobody knew."""
    await fill(pair, 2)
    await runner.run(pair.store, pair.source, now=WHEN)
    later = WHEN + timedelta(seconds=75)
    async with pair.store.begin() as session:
        await session.execute(
            update(runner.s.signals).values(
                is_fixture=False, signal_at=WHEN - timedelta(seconds=10),
                available_at=WHEN - timedelta(seconds=9),
            )
        )  # fmt: skip
        await session.execute(delete(runner.s.runs))
        await session.execute(
            insert(runner.s.runs).values(
                started_at=later, state="OK", report={}, rules_version="x",
                finished_at=None if finished is None else WHEN + timedelta(seconds=finished),
            )
        )  # fmt: skip
    start = NOW - timedelta(days=30)
    early = await load.operated(pair.store, pair.source, start, WHEN + timedelta(seconds=30))
    after = await load.operated(pair.store, pair.source, start, WHEN + timedelta(seconds=90))
    assert early and len(early) == len(after)
    for s in early:
        assert timing.stored_in_time(study.case_of(s)) is None
    assert all(s.stored_by is not None and s.stored_by.at == later for s in after)


async def test_a_market_run_that_ended_after_the_end_bounds_nothing(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One began before the end and was still going on then: what it read, nobody knew yet."""
    await fill(pair, 1)
    await runner.run(pair.store, pair.source, now=WHEN)
    asked: list[Any] = []
    own = load._operated

    def note(rows: Any, judged: Any, runs: Any, *more: Any) -> Any:
        asked.append(runs)
        return own(rows, judged, runs, *more)

    monkeypatch.setattr(load, "_operated", note)
    monkeypatch.setattr(load, "_has_markets", yes)
    minute = timedelta(minutes=1)
    spans = [(WHEN - 9 * minute, WHEN - 8 * minute), (WHEN - minute, WHEN + minute)]
    async with pair.source_engine.begin() as connection:
        await connection.run_sync(mi.metadata.create_all, tables=[mi.runs])
        for began, ended in spans:
            await connection.execute(insert(mi.runs).values(
                run_id=uuid4(), started_at=began, finished_at=ended, state="COMPLETED",
                trigger="TEST", registered=1, evaluated=1, failed=0, remaining=0, notes={},
            ))  # fmt: skip
    await load.operated(pair.store, pair.source, NOW - timedelta(days=30), WHEN)
    assert asked == [spans[:1]]


async def test_what_came_before_the_service_is_no_lateness_of_it(pair: Pair) -> None:  # noqa: F811
    await fill(pair, 2)
    await runner.run(pair.store, pair.source, now=WHEN)
    g, d = runner.s.signals, runner.s.decisions
    async with pair.store.begin() as session:
        keys = sorted((await session.execute(select(g.c.key))).scalars())
        before, later = WHEN - timedelta(hours=2), WHEN + timedelta(seconds=10)
        await session.execute(
            update(g).values(is_fixture=False, strategy="D", signal_at=before, available_at=before)
        )
        await session.execute(
            update(g).where(g.c.key == keys[0])
            .values(signal_at=later, available_at=later, recorded_at=later)
        )  # fmt: skip
        await session.execute(
            update(d).where(d.c.key == keys[0]).values(decided_at=later, recorded_at=later)
        )
    told = await hub._signals(
        pair.store, pair.source, WHEN - timedelta(days=1), WHEN + timedelta(hours=1)
    )
    (row,) = told["rows"]
    assert row["by_class"]["BEFORE_SERVICE"] == len(keys) - 1 > 0
    assert sum(row["by_class"].values()) == len(keys) and row["live"] == 1
    assert sum(told["order"].values()) == 1 and "BEFORE_SERVICE" in told["classes"]
    assert (row["valid_seconds"], row["before_operation"]) == (600, len(keys) - 1)
    # Stored within the hour, but received before it: of no row of that hour.
    short = await hub._signals(
        pair.store, pair.source, WHEN - timedelta(hours=1), WHEN + timedelta(hours=1)
    )
    assert sum(short["rows"][0]["by_class"].values()) == 1 == short["rows"][0]["live"]


async def test_a_signal_is_in_time_when_its_entry_is(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both were stored within the validity; 30 s later only one of them still lies in it."""
    await fill(pair, 2)
    await runner.run(pair.store, pair.source, now=WHEN)
    valid = (running("x").valid_until - running("x").signal_at).total_seconds()
    own = [running("a", 60), running("b", valid - 10)]

    async def operated(*_: Any) -> list[study.Signal]:
        return own

    async def began(*_: Any) -> datetime:
        return at(-60)

    monkeypatch.setattr(hub.load, "operated", operated)
    monkeypatch.setattr(hub.load, "began", began)
    told = await hub._signals(pair.store, pair.source, at(-60), at(9_000))
    (row,) = told["rows"]
    assert row["by_class"] == {"ON_TIME": 1, "LATE": 1} and row["in_time"] == 2


async def yes(_session: Any) -> bool:
    return True


async def test_a_safety_proof_counts_from_its_writing(pair: Pair) -> None:  # noqa: F811
    await fill(pair, 1)
    await runner.run(pair.store, pair.source, now=WHEN)
    async with pair.store.begin() as session:
        await session.execute(update(runner.s.signals).values(is_fixture=False))
    later = WHEN + timedelta(hours=3)
    async with pair.source.begin() as session:
        await session.execute(update(t.market_security).values(recorded_at=later))
    found = await load.operated(pair.store, pair.source, NOW - timedelta(days=30), WHEN)
    stamps = {s.safety_at for s in found if s.safety_at is not None}
    assert stamps == {later}


async def test_a_dollar_price_knows_no_later_trade(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await arrive(pair.source, LAST + timedelta(seconds=1))
    dollar = next(iter(report.reference.DOLLARS))
    async with pair.source.begin() as session:
        names = list((await session.execute(select(t.trades.c.signature))).scalars())
        await session.execute(update(t.trades).values(imported_at=LAST, quote_mint=dollar))
        await session.execute(
            update(t.trades)
            .where(t.trades.c.signature == names[0])
            .values(imported_at=LAST + timedelta(hours=1))
        )
    counts: list[int] = []
    monkeypatch.setattr(
        report.reference, "derive", lambda quotes, _: counts.append(len(quotes)) or {}
    )
    for end in (LAST - timedelta(seconds=1), LAST, LAST + timedelta(hours=1)):
        await report.dollar(pair.source, end)
    assert counts[0] == 0 and counts[2] == counts[1] + 1 > 1


async def test_a_pool_is_known_from_its_last_change_on(pair: Pair) -> None:  # noqa: F811
    now = LAST + timedelta(seconds=1)
    await arrive(pair.source, now)
    rec = await replay.record(pair.source, LAST - timedelta(days=1), now, fixture=True)
    (mint,) = rec.mints
    pool = SimpleNamespace(updated_at=now, facts={"supply": "1000"})
    view = replay.View(replace(rec, batch=replace(rec.batch, pools={mint: pool})), mint)
    assert view._pool(now) == {mint: pool} == view._pool(now + timedelta(days=1))
    assert view._pool(now - timedelta(seconds=1)) == {}
    seen: list[Any] = []
    real = replay.sources._subject

    def subject(mint_: str, batch: Any, *rest: Any) -> Any:
        seen.append(batch.pools)
        return real(mint_, batch, *rest)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(replay.sources, "_subject", subject)
        view.stamps = [x - timedelta(seconds=5) for x in view.stamps]
        view.at(now - timedelta(seconds=2))
        view.at(now)
    assert seen == [{}, {mint: pool}]


async def test_the_page_does_not_list_every_registered_market(pair: Pair) -> None:  # noqa: F811
    await add_watches(pair.source, NOW - timedelta(hours=2))
    asked: list[str] = []

    def note(_c: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        asked.append(" ".join(statement.split()))

    def listed() -> int:
        return sum("discovery_markets.first_seen_at <" in x for x in asked)

    engine = pair.source_engine.sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        plain = await load.observed(pair.source, None, NOW - timedelta(days=1), NOW)
        assert listed() == 0 and plain.registered is None
        whole = await load.observed(pair.source, None, NOW - timedelta(days=1), NOW, drawn=True)
        assert listed() == 1 and whole.registered == 0
    finally:
        event.remove(engine, "before_cursor_execute", note)


# ------------------------------------------------------------------ gaps and the service


def test_a_trade_missed_by_the_watch_that_saw_both_sides_is_a_gap() -> None:
    links = chain(50, 200, 350, holes=(200.0,))
    one = market(links=links, proofs=[proof(0, 400)])
    assert one.watch(at(100), at(400)) is None  # 50 and 200 were seen, what lies between not
    later = market(links=links, proofs=[proof(60, 400)])
    assert later.watch(at(100), at(400)) is not None  # missing from before it began
    whole = market(links=chain(50, 200, 350), proofs=[proof(0, 400)])
    assert whole.watch(at(100), at(400)) is not None
    assert windows.provable(one, at(100), at(400), at(500)) is False


def test_what_came_before_the_service_did_not_wait_for_a_faster_one() -> None:
    price = study.Priced("PROVEN")
    slow = running("a", 600)
    assert obstacles.of(slow, price, 30) == {"PROCESSING"}
    assert obstacles.of(slow, price, 30, slow.received_at) == {"PROCESSING"}
    begun = slow.received_at + timedelta(seconds=1)
    assert obstacles.of(slow, price, 30, begun) == {"BEFORE_SERVICE"}
    assert obstacles.of(running("b", 5), price, 30, begun) == frozenset()  # and yet in time
    wide = replace(slow, stored_by=Available(at(1), Basis.BOUNDED, "x", at(0)))
    assert "BEFORE_SERVICE" in obstacles.of(wide, price, 30, begun)

    told = obstacles.resolve(
        {"OPERATED": [slow], "FAST": [replace(slow, key="f")]}, lambda _: None, at(7_200),
        begun=begun,
    )  # fmt: skip
    names = {side: {r["obstacle"] for r in told[side]["rows"]} for side in told}
    assert "BEFORE_SERVICE" in names["OPERATED"] and "PROCESSING" not in names["OPERATED"]
    assert "PROCESSING" in names["FAST"]  # it was simulated for the same hours
    only = obstacles.table({"x": ("A", frozenset({"BEFORE_SERVICE"}))})["if_improved"]
    assert only["FASTER_PROCESSING"]["fully_checkable"] == 0
    assert only["RUNNING_SERVICE"]["fully_checkable"] == 1
    assert only["FASTER_AND_EXISTING"]["fully_checkable"] == 1


def test_the_gain_is_told_for_the_time_the_service_ran() -> None:
    late = {"received_at": at(50), "imported_at": at(50), "signal_at": at(49)}
    stored = [running("a", 600), running("b", 60, **late)]
    found = [fast("a"), fast("b", 52, **late)]
    told = cohorts.compare(
        stored, found, lambda _: None, at(7_200), live={s.mint: 1 for s in stored}, begun=at(40)
    )
    (whole,), since = told["latency"], told["latency_since_service"]
    (row,) = since["rows"]
    assert (whole["cases"], whole["in_time_running"], whole["in_time_fast"]) == (2, 1, 2)
    assert (row["cases"], row["in_time_running"], row["in_time_fast"]) == (1, 1, 1)
    assert (whole["signals"], whole["in_time_running_open"]) == (2, 0)
    assert since["before"] == 1 and since["from"] == at(40).isoformat()
    bare = cohorts.compare(stored, found, lambda _: None, at(7_200), live={})
    assert bare["latency_since_service"] is None


def test_no_more_are_in_time_than_there_are_signals() -> None:
    """One whose storing has no known end tells no gain, but it is a signal all the same."""
    no_end = Available(None, Basis.UNKNOWN, "si_runs", at(60))
    told = cohorts.paired(
        ["a", "b"],
        {"a": running("a", 60), "b": running("b", 60, stored_by=no_end)},
        {"a": fast("a"), "b": fast("b")},
    )
    (row,) = told
    assert (row["cases"], row["signals"], row["in_time_fast"]) == (1, 2, 2)
    assert (row["in_time_running"], row["in_time_running_open"]) == (1, 1)


# ------------------------------------------------------------- the page and a real report


@pytest.fixture
def environ(tmp_path: Path) -> dict[str, str]:
    return {hub.REPORT_ENV: str(DATA)}


def test_the_page_passes_on_what_the_stored_report_says(environ: dict[str, str]) -> None:
    whole = json.loads(DATA.read_text())
    shown, told = hub._read(environ), whole["simulation"]
    rows = {r["key"]: r for r in shown["rows"]}
    assert set(told["results"]) | set(hub.SHOWN_APPROVED) == set(rows)
    for key, row in rows.items():
        own = (told["approved"] if key in hub.SHOWN_APPROVED else told["results"])[key]
        assert (row["checks"], row["most_requests"]) == (own["checks"], own["most_requests"])
        over = own["most_requests"] > scenarios.APPROVED_REQUESTS
        assert row["approval"] == ("HIGHER_REQUEST_LIMIT" if over else "NONE")
    assert {r["approval"] for r in rows.values()} == {"NONE", "HIGHER_REQUEST_LIMIT"}
    for shown_goal, goal in zip(shown["targets"], told["targets"], strict=True):
        assert shown_goal == {k: goal[k] for k in shown_goal} and "by_the_mean_only" in shown_goal
    evidence = hub._evidence(environ)
    assert evidence["stages"]["operated"]["state"] == "MEASURED"
    assert evidence["stages"]["fast"]["state"] == "SIMULATED"


def test_the_page_says_how_many_signals_are_in_no_group(tmp_path: Path) -> None:
    whole, place = json.loads(DATA.read_text()), tmp_path / "report.json"
    apart = whole["cohorts"]["not_comparable"]
    stored = whole["timing"]["operated_signals"]["all"]
    assert apart > 0 and whole["cohorts"]["groups"]["G1"]["signals"] + apart == stored
    assert hub._method({hub.REPORT_ENV: str(DATA)})["not_comparable"] == apart
    del whole["cohorts"]["not_comparable"]  # an older report: unknown, not none
    place.write_text(json.dumps(whole))
    assert hub._method({hub.REPORT_ENV: str(place)})["not_comparable"] is None


def test_the_method_counts_every_signal_at_one_moment(environ: dict[str, str]) -> None:
    whole = json.loads(DATA.read_text())
    shown = hub._method(environ)
    again = [r for r in whole["lookahead"]["again"] if r["moment"] == "STATED"]
    other = [r for r in whole["lookahead"]["again"] if r["moment"] != "STATED"]
    for name in ("checks_changed", "trigger_gone", "trigger_gone_at_both", "verdict_changed"):
        assert shown["lookahead"][name] == sum(r[name] for r in again)
    assert other and sum(r["trigger_gone"] for r in other) > 0  # a sum of both would show
    sides = {(g["group"], g["side"]) for g in shown["groups"]}
    assert {("G0", "MIXED"), ("G1", "RUNNING"), ("G2", "FAST"), ("G3", "RUNNING"),
            ("G3", "FAST")} <= sides  # fmt: skip


def test_every_figure_of_the_method_is_the_one_it_is_named_after(tmp_path: Path) -> None:
    """Each figure gets a value of its own, so none can stand in the place of another."""
    whole, unique = json.loads(DATA.read_text()), iter(range(10_000, 99_999))
    for own in whole["cohorts"]["groups"].values():
        own["signals"], own["independent"] = next(unique), next(unique)
        for side in ("steps", "steps_fast"):
            if side in own:
                own[side]["steps"]["qualified"]["yes"] = next(unique)
                for name in ("executable", "exploratory"):
                    own[side][name] = {k: next(unique) for k in ("yes", "no", "unknown")}
    for table in (whole["cohorts"]["latency"], whole["cohorts"]["latency_since_service"]["rows"]):
        for row in table:
            row |= {k: next(unique) for k in ("cases", "signals", "in_time_running",
                                              "in_time_running_open", "in_time_fast")}  # fmt: skip
    slower = ("found", "in_time", "still_in_time", "lost")
    for own in whole["slower"].values():
        own |= {k: next(unique) for k in slower}
    place = tmp_path / "report.json"
    place.write_text(json.dumps(whole))
    shown = hub._method({hub.REPORT_ENV: str(place)})
    assert shown["slower"].keys() == whole["slower"].keys() != set()
    for key, own in whole["slower"].items():
        assert shown["slower"][key] == {k: own[k] for k in ("model", *slower)}
    for row in shown["groups"]:
        own = whole["cohorts"]["groups"][row["group"]]
        fast = row["side"] == "FAST" and "steps_fast" in own
        side = own["steps_fast" if fast else "steps"]
        assert (row["signals"], row["independent"]) == (own["signals"], own["independent"])
        assert row["qualified"] == side["steps"]["qualified"]["yes"]
        assert (row["executable"], row["exploratory"]) == (side["executable"], side["exploratory"])
    since = whole["cohorts"]["latency_since_service"]
    assert shown["since_service"]["before"] == since["before"]
    for row, own in zip(shown["since_service"]["rows"], since["rows"], strict=True):
        assert row == {k: own[k] for k in row} and "signals" in row and "cases" not in row


def test_in_time_here_says_that_no_price_was_looked_for() -> None:
    assert hub.CLASSES["ON_TIME"] != timing.CLASSES[timing.Class.ON_TIME]
    assert "belegtem Kurs" not in hub.CLASSES["ON_TIME"]


def test_a_report_that_could_not_simulate_keeps_its_method(tmp_path: Path) -> None:
    whole = json.loads(DATA.read_text())
    whole["simulation"] = {"state": "NOT_COMPUTABLE", "reason": "BYTE_PRICES_NOT_MEASURED"}
    del whole["holdout"]["explored"]
    place = tmp_path / "report.json"
    place.write_text(json.dumps(whole))
    shown = hub._method({hub.REPORT_ENV: str(place)})
    assert shown["holdout"]["explored"] is None and shown["groups"] and shown["obstacles"]
    assert hub._evidence({hub.REPORT_ENV: str(place)})["day"]["state"]


def test_every_figure_of_a_procedure_is_the_one_it_is_named_after(tmp_path: Path) -> None:
    whole, unique = json.loads(DATA.read_text()), iter(range(10_000, 999_999))
    told = whole["simulation"]
    for own in (*told["results"].values(), *told["approved"].values()):
        for name in hub.SHOWN:
            if isinstance(own[name], dict) and "mean" in own[name]:
                own[name] = {k: next(unique) for k in own[name]}
        own["credits_per_decided"] = next(unique)
        own["per_1000_credits"] = {k: next(unique) for k in own["per_1000_credits"]}
    whole["baseline"]["24"]["state"] = "PARTIALLY_RECORDED"
    place = tmp_path / "report.json"
    place.write_text(json.dumps(whole))
    for row in hub._read({hub.REPORT_ENV: str(place)})["rows"]:
        own = told["approved" if row["key"] in hub.SHOWN_APPROVED else "results"][row["key"]]
        assert {k: row[k] for k in hub.SHOWN} == {k: own[k] for k in hub.SHOWN}
        assert row["credits_per_decided"] == own["credits_per_decided"]
        assert row["timely_possible_per_1000"] == own["per_1000_credits"]["timely_possible"]
        assert row["most_requests"] == own["most_requests"]
        assert row["requests_allowed"] == scenarios.APPROVED_REQUESTS == 49
    assert {"decided", "decided_possible", "checkable", "checkable_possible"} <= set(hub.SHOWN)
    shown = hub._evidence({hub.REPORT_ENV: str(place)})
    assert shown["day"]["state"] == "PARTIALLY_RECORDED"
    assert told["evaluation"] != told["tuning"]
    assert hub._read({hub.REPORT_ENV: str(place)})["evaluation"] == told["evaluation"]
    for name in ("markets", "markets_seen"):
        assert shown["windows"][name] == whole["windows"][name]
    method = hub._method({hub.REPORT_ENV: str(place)})
    assert whole["obstacles"]["OPERATED"]["rows"] != whole["obstacles"]["FAST"]["rows"]
    for side, own in whole["obstacles"].items():
        assert method["obstacles"][side]["rows"] == own["rows"]
    assert method["holdout"]["explored"] == whole["holdout"]["explored"] is not None


def test_what_a_report_says_is_passed_on_and_what_it_lacks_is_unknown(tmp_path: Path) -> None:
    whole, place = json.loads(DATA.read_text()), tmp_path / "report.json"
    whole["baseline"]["24"]["parallel"] = {"here": 1}
    since = whole["cohorts"]["latency_since_service"]["rows"]
    since[0].pop("in_time_running_open")
    since[1]["in_time_running_open"] = 7_001
    whole["detection"]["stages"].pop("before_the_service", None)
    place.write_text(json.dumps(whole))
    environ = {hub.REPORT_ENV: str(place)}
    for name in ("optimism", "validation", "limits", "status"):
        assert hub._read(environ)[name] == whole["simulation"][name] is not None
    shown = hub._evidence(environ)
    assert shown["day"]["parallel"] == {"here": 1}
    assert shown["reach"]["operated"] == whole["timing"]["operated_signals"]
    assert shown["dollar"] == whole["dollar_reference"]
    assert (
        shown["stages"]["operated"]["before_the_service"] == (whole["stages"]["before_the_service"])
    )
    assert shown["stages"]["fast"]["before_the_service"] is None
    rows = hub._method(environ)["since_service"]["rows"]
    assert [r["in_time_running_open"] for r in rows[:2]] == [None, 7_001]


async def test_what_is_observed_is_of_the_window_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_of(("a", 0, 100), ("b", 50, 300), ("c", 250, 500), ("d", 700, 900))

    async def given_(*_: Any) -> Any:
        return seen

    monkeypatch.setattr(hub.load, "observed", given_)
    monkeypatch.setattr(hub, "given", lambda x: x)
    told = await hub._observed(None, at(200), at(600))
    assert sum(x["watches"] for x in told["ends"].values()) == 2
    assert told["parallel"] == observation.parallel(seen.spans, at(200), at(600)) != {}
    with pytest.raises(hub.NotAvailable, match="NO_RECORDING"):
        await hub._observed(None, at(-500), seen.since)


def test_a_report_of_any_size_is_not_read(tmp_path: Path) -> None:
    place = tmp_path / "report.json"
    place.write_text("{}" + " " * hub.MAX_BYTES)
    with pytest.raises(hub.NotAvailable, match="UNREADABLE"):
        hub._file({hub.REPORT_ENV: str(place)})


def test_the_two_medians_of_the_storing_are_of_the_same_signals() -> None:
    """Three of five have no known end yet: a median with them is no lower bound of one without."""
    start = NOW - timedelta(hours=1)
    found = []
    for n, (wait, known) in enumerate([(9, 2), (10, 2), (75, None), (76, None), (77, None)]):
        got = start + timedelta(seconds=100 * n)
        began = got + timedelta(seconds=wait)
        found.append(
            replace(
                running(str(n)), signal_at=got - timedelta(seconds=1), received_at=got,
                imported_at=got, detected_at=began, decided_at=began, persisted_at=began,
                stored_by=Available(None, Basis.UNKNOWN, "si_runs", began) if known is None
                else Available(began + timedelta(seconds=known), Basis.BOUNDED, "si_runs", began),
            )
        )  # fmt: skip
    told = baseline.latencies(found, start, NOW, start)["A"]
    assert (told["live"], told["missing_moments"]) == (5, 3)
    low, high = told["receipt_to_stored_at_least"], told["receipt_to_stored"]
    assert low["n"] == high["n"] == 2 and low["p50"] <= high["p50"]
    assert told["event_to_stored_at_least"]["p50"] <= told["event_to_stored"]["p50"]


async def test_what_was_observed_is_passed_on_under_its_own_name(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_watches(pair.source, NOW - timedelta(hours=2))
    own = {"trades": 11, "usable_trades": 7, "wallets": 5, "new_wallets": 3}
    monkeypatch.setattr(hub.baseline, "efficiency", lambda *_: own)
    told = await hub._observed(pair.source, NOW - timedelta(hours=1), NOW)
    assert {k: told[k] for k in own} == own


async def test_an_hour_half_recorded_is_not_called_whole(
    pair: Pair,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_watches(pair.source, NOW - timedelta(hours=2))
    short = await hub._observed(pair.source, NOW - timedelta(hours=1), NOW)
    long = await hub._observed(pair.source, NOW - timedelta(hours=6), NOW)
    assert (short["complete"], long["complete"]) == (True, False)
    assert utc(datetime.fromisoformat(long["from"])) == NOW - timedelta(hours=2)


def test_the_approved_requests_are_those_of_the_plan() -> None:
    assert scenarios.APPROVED_REQUESTS == 49 and dc.SESSION_RESERVED == 41
