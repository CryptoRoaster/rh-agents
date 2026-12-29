"""The simulator and the compact layout: what comes back, and what a loss is called.

SYNTHETIC histories only. The compact tables exist in these tests alone: here a view
over them takes the place of `mi_score_history`, and the unchanged readers use it.
"""

from __future__ import annotations

import copy
import json
import lzma
import os
import random
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, func, insert, select, text

from src.solana.markets import compact, forecast, retention, rules, segments, storage
from src.solana.markets import persistence as market_schema
from src.solana.markets import sql as m
from src.solana.signals import marketport
from src.solana.signals import sql as s
from src.solana.wallets import sql as t
from src.solana.wallets.research import rules as research
from tests.solana import market_support as ms
from tests.solana.market_support import NOW
from tests.solana.test_market_intelligence import signal_row
from tests.solana.test_signal_store import dump, fill, go, pair  # noqa: F401
from tests.solana.test_wallet_analytics import T0, _no_check

START = NOW - timedelta(days=3)
QUARTER = timedelta(minutes=15)
SECOND = timedelta(seconds=1)
CLASSES = {"ESTABLISHED": False, "PERSISTENT": None, "OLDER_LIQUID": False, "REDISCOVERED": False}


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Any]:
    async with ms.database(tmp_path) as sessions:
        yield sessions


def mint(n: int) -> str:
    return ms.key(f"retention-{n}", on_curve=False)


def row(n: int, minute: float, until: float | None = None, **values: Any) -> dict[str, Any]:
    at = START + timedelta(minutes=minute)
    base = {
        "chain": rules.CHAIN,
        "mint": mint(n),
        "as_of": at,
        "rules_version": rules.VERSION,
        "score": 41.5,
        "possible": 60,
        "components": [{"key": "coverage", "points": 3.0, "inputs": {"share": 0.5, "n": None}}],
        "classes": dict(CLASSES),
        "security_status": "UNKNOWN",
        "risk_level": "UNKNOWN",
        "input_digest": "a" * 64,
        "confirmed_at": at if until is None else START + timedelta(minutes=until),
        "recorded_at": at,
        "is_fixture": True,
    }
    return {**base, **values}


OLD = {**CLASSES, "OLDER_LIQUID": True}
PROVEN = {**CLASSES, "ESTABLISHED": True}
SPECIAL: dict[str, list[dict[str, Any]]] = {
    "same result without a break": [row(0, 0, 600)],
    "same result after a gap": [row(1, 0, 10), row(1, 70), row(1, 130, 140)],
    "other result, same score": [
        row(2, 0, 10),
        row(2, 11, 20, components=[{"key": "coverage", "points": 3.0, "inputs": {"share": 0.6}}]),
    ],
    "same digest, other content": [row(3, 0, 5), row(3, 6, 9, classes=OLD)],
    "other rules version": [row(4, 0, 30), row(4, 0, 30, rules_version="mi-rules-0:test")],
    "class changes and returns": [
        row(5, 0, 30),
        row(5, 31, 60, classes=PROVEN),
        row(5, 61, 90),
    ],
    "class lost within the hour": [row(11, 0, 20, classes=PROVEN), row(11, 21, 40)],
    "security known later, then expired": [
        row(6, 0, 20),
        row(6, 21, 40, security_status="PASS", risk_level="LOW"),
        row(6, 41, 60, security_status="EXPIRED", risk_level="UNKNOWN"),
    ],
    "recorded late": [
        row(7, 0, 5),
        row(7, 6, 60, classes=OLD, recorded_at=START + timedelta(minutes=30)),
    ],
    "token that vanished": [row(8, 0)],
    "token that moved to a pool": [
        row(9, 0, 30, components=[{"key": "liquidity", "inputs": {"venue": "CURVE"}}]),
        row(9, 31, 90, components=[{"key": "liquidity", "inputs": {"venue": "PUMP_AMM"}}]),
    ],
    "nothing, null, false and zero": [
        row(10, 0, components=[]),
        row(10, 20, components=[None]),
        row(10, 40, components=[{"x": None}]),
        row(10, 60, components=[{"x": 0}]),
        row(10, 80, components=[{"x": 0.0}]),
        row(10, 100, components=[{"x": False}]),
        row(10, 120, components=[{"x": "Ünïcode · 0"}]),
    ],
}
ROWS = [r for rows in SPECIAL.values() for r in rows]
WITHOUT_EVALUATION = 99


def moments(rows: list[dict[str, Any]]) -> list[Any]:
    """Every edge of every row, a second to each side, and the 15 minutes after it."""
    found = set()
    for r in rows:
        for edge in (r["as_of"], r["recorded_at"], r["confirmed_at"], r["confirmed_at"] + QUARTER):
            found |= {edge - SECOND, edge, edge + SECOND}
        found.add(r["as_of"] + (r["confirmed_at"] - r["as_of"]) / 2)
    return sorted(found)


def signals(rows: list[dict[str, Any]]) -> list[tuple[str, Any, int | None]]:
    mints = sorted({r["mint"] for r in rows}) + [mint(WITHOUT_EVALUATION)]
    return [(x, at, 200_000) for x in mints for at in moments(rows)]


def big(count: int, markets: int, results: int, seed: int = 7) -> list[dict[str, Any]]:
    """Histories as in operation: few results, each long, spread over many markets."""
    draw = random.Random(seed)
    names = ("COVERAGE", "LIQUIDITY", "STABILITY", "VOLUME", "STEADINESS", "WALLETS", "PEOPLE")
    texts = [
        [
            {
                "key": name, "name": f"Komponente {name}", "max": 20, "points": draw.random() * 20,
                "status": "MEASURED", "reason": None,
                "inputs": {f"input_{i}": draw.random() for i in range(4)},
            }
            for name in names
        ]
        for _ in range(results)
    ]  # fmt: skip
    found = []
    for n in range(count):
        market, step = n % markets, n // markets
        found.append(row(10_000 + market, step * 60, step * 60 + 5,
                         components=texts[draw.randrange(results)]))  # fmt: skip
    return found


# --- the layout itself ---------------------------------------------------------------------


@pytest.mark.parametrize("name", SPECIAL)
def test_every_special_case_comes_back_whole(name):
    rows = SPECIAL[name]
    assert compact.unpack(compact.pack(rows)) == rows
    assert compact.restore(compact.archive(rows)) == rows
    # JSON equality is stricter than Python's: 0, 0.0 and false are three values.
    again = compact.restore(compact.archive(rows))
    assert compact.digest(again) == compact.digest(rows)


def test_equal_rows_side_by_side_stay_apart_and_share_their_result():
    found = compact.pack(SPECIAL["same result after a gap"])
    assert (len(found.markets), len(found.results), len(found.history)) == (1, 1, 3)
    assert [h["confirmed_at"] - h["as_of"] for h in found.history] == [
        timedelta(minutes=10), timedelta(0), timedelta(minutes=10),
    ]  # fmt: skip


def test_a_result_is_told_apart_by_its_content_and_not_by_the_stored_digest():
    assert len(compact.pack(SPECIAL["same digest, other content"]).results) == 2
    assert len(compact.pack(SPECIAL["nothing, null, false and zero"]).results) == 7


def test_the_layout_knows_every_column_of_the_history():
    parts = {"chain", "mint", "is_fixture", *compact.MOMENTS, *compact.RESULT}
    assert parts == set(compact.COLUMNS) == {c.name for c in m.score_history.c}


def test_a_damaged_archive_gives_nothing_back():
    data = compact.archive(ROWS)
    for broken in (b"", data[:-9], data[:200], b"x" + data[1:], bytes(len(data))):
        with pytest.raises(compact.ArchiveDamaged):
            compact.restore(broken)
    body = json.loads(lzma.decompress(data))

    def changed(**values: Any) -> bytes:
        return lzma.compress(json.dumps({**copy.deepcopy(body), **values}).encode())

    lost = body["history"][:-1]
    score = copy.deepcopy(body["results"])
    score[0][1] += 1
    for values in (
        {"history": lost},
        {"history": lost, "rows": len(lost)},
        {"results": score},
        {"rows": 1},
        {"digest": "0" * 64},
        {"format": "other/1"},
        {"markets": []},
        {"history": [[1, 1]]},
    ):
        with pytest.raises(compact.ArchiveDamaged):
            compact.restore(changed(**values))
    assert compact.restore(changed()) == ROWS


# --- readings, classes and signals over the compact tables ----------------------------------


async def fill_history(db: Any, rows: list[dict[str, Any]]) -> None:
    async with db.begin() as session:
        await session.execute(insert(m.score_history), rows)


async def replace_with_view(db: Any) -> int:
    """`mi_score_history` becomes a view over the compact tables, in the test database."""
    async with db() as session:
        rows = [compact.plain(r) for r in await session.execute(select(m.score_history))]
    engine = db.kw["bind"]
    schema = engine.get_execution_options()["schema_translate_map"][m.SCHEMA]
    packed = compact.pack(rows)
    async with engine.begin() as connection:
        await connection.run_sync(compact.metadata.create_all)
        for table, items in zip(
            compact.TABLES, (packed.markets, packed.results, packed.history), strict=True
        ):
            for start in range(0, len(items), 1_000):
                await connection.execute(insert(table), items[start : start + 1_000])
        await connection.run_sync(m.score_history.drop)
        query = compact.RESTORED.compile(
            dialect=engine.dialect,
            schema_translate_map={m.SCHEMA: schema},
            compile_kwargs={"render_schema_translate": True},
        )
        name = f'"{schema}".mi_score_history' if schema else "mi_score_history"
        await connection.execute(text(f"CREATE VIEW {name} AS {query}"))
    return len(packed.history)


async def read_all(db: Any) -> dict[str, Any]:
    """The signal reader at every edge, the segments, and the plain rows."""
    mints = sorted({r["mint"] for r in ROWS}) + [mint(WITHOUT_EVALUATION)]
    async with db() as session:
        book = await marketport.load(session, mints)
        order = (m.score_history.c.mint, m.score_history.c.as_of, m.score_history.c.rules_version)
        rows = [
            compact.plain(r)
            for r in await session.execute(select(m.score_history).order_by(*order))
        ]
        found = await segments.assignments(session, research.PROTOCOL)
        now = await session.execute(
            select(m.score_history.c.classes, func.count())
            .where(m.score_history.c.as_of <= START + timedelta(minutes=45))
            .group_by(m.score_history.c.mint, m.score_history.c.classes)
        ) if session.get_bind().dialect.name == "sqlite" else []  # fmt: skip
    return {
        "readings": [
            json.dumps(book.at(x, at).as_dict(), sort_keys=True)
            for x in mints
            for at in moments(ROWS)
        ],
        "rows": json.dumps(rows, default=str),
        "segments": found,
        "grouped": sorted(json.dumps(list(r), sort_keys=True) for r in now),
    }


async def test_every_reader_finds_the_same_over_the_compact_tables(db):
    await fill_history(db, ROWS)
    asked = [(x, at) for x, at, _ in signals(ROWS)][::7]
    await ms.add(
        db,
        t.research_signals,
        *(
            {**signal_row(n, age=200_000, at=at), "mint": x, "case_key": f"{n:064d}"}
            for n, (x, at) in enumerate(asked)
        ),
    )
    before = await read_all(db)
    assert await replace_with_view(db) == len(ROWS)
    after = await read_all(db)
    assert after == before
    statuses = {json.loads(x)["status"] for x in before["readings"]}
    assert statuses == {"AVAILABLE", "STALE", "NO_RECORD"}
    kinds = {found[0] for found in before["segments"].values()}
    assert {"OLDER_UNPROVEN", "OLDER_LIQUID", "ESTABLISHED"} <= kinds


async def test_a_signal_decision_is_the_same_byte_for_byte(pair):  # noqa: F811
    """The whole signal run, once over the table and once over the view."""
    mints = await fill(pair)
    async with pair.source_engine.begin() as connection:
        await market_schema.migrate(connection, check=_no_check)
    rows = [
        {
            **row(0, 0, classes=PROVEN if n % 2 else OLD, security_status="PASS",
                  risk_level="LOW", score=50.0 + step % 3),
            "mint": x,
            "as_of": T0 + timedelta(minutes=30 * step - 600),
            "recorded_at": T0 + timedelta(minutes=30 * step - 600, seconds=4),
            "confirmed_at": T0 + timedelta(minutes=30 * step - 600 + (12 if step % 2 else 0)),
        }
        for n, x in enumerate(mints)
        for step in range(60)
    ]  # fmt: skip
    await fill_history(pair.source, rows)
    await go(pair)
    first = await dump(pair)
    readings = [d["market"]["market_intelligence"] for d in await documents(pair)]
    assert any(r["status"] == "AVAILABLE" for r in readings) and first["si_signals"]
    async with pair.store.begin() as session:
        for table in reversed(s.metadata.sorted_tables):
            if table.name != s.schema_versions.name:
                await session.execute(delete(table))
    assert await replace_with_view(pair.source) == len(rows)
    await go(pair)
    assert await documents(pair) and await dump(pair) == first


async def documents(pair: Any) -> list[Any]:  # noqa: F811
    async with pair.store() as session:
        return list((await session.execute(select(s.signals.c.document))).scalars())


# --- the simulator -------------------------------------------------------------------------


def sampled(rows: list[dict[str, Any]], complete: bool = True) -> retention.Sample:
    return retention.Sample(rows, complete, signals(rows)[::3])


TABLE = {"rows": len(ROWS), "total": len(ROWS) * 2_600}


def by_key(found: dict[str, Any]) -> dict[str, Any]:
    return {x["key"]: x for x in found["scenarios"]}


def test_lossless_is_called_only_what_came_back_in_this_run():
    found = by_key(retention.report(sampled(ROWS), TABLE, None, NOW))
    assert {k: v["grade"] for k, v in found.items()} == {
        "R0": "LOSSLESS", "R1": "LOSSLESS", "R2": "LOSSLESS",
        "R3": "LOSSY", "R4": "LOSSY", "R5": "LOSSY",
    }  # fmt: skip
    for key in ("R1", "R2"):
        effect = found[key]["effects"]
        assert effect["identical"] and effect["readings_checked"] > 100
        assert effect["readings_changed"] == effect["signals_in_another_class"] == 0
    assert found["R1"]["recommended"] and not found["R2"]["recommended"]
    assert found["R5"]["effects"]["readings_changed"] > 0
    assert found["R3"]["effects"]["signals_in_another_class"] > 0


@pytest.mark.parametrize(
    "damage",
    [
        lambda rows: rows[:-1],
        lambda rows: [{**rows[0], "score": 41.50001}, *rows[1:]],
        lambda rows: [{**rows[0], "confirmed_at": rows[0]["confirmed_at"] + SECOND}, *rows[1:]],
        lambda rows: [{**rows[0], "components": []}, *rows[1:]],
    ],
)
def test_a_layout_that_lost_anything_is_not_called_lossless(monkeypatch, damage):
    real = compact.unpack
    monkeypatch.setattr(compact, "unpack", lambda found: damage(real(found)))
    found = by_key(retention.report(sampled(ROWS), TABLE, None, NOW))["R1"]
    assert found["grade"] == "NOT_VERIFIED" and not found["recommended"]


def test_the_probe_reader_is_the_signal_reader():
    """The simulator judges with the readers in use, not with a copy of them."""
    asked = retention.probes(ROWS)
    book = marketport.Book("AVAILABLE", 1)
    for r in ROWS:
        book.rows.setdefault(r["mint"], []).append(type("Row", (), r)())
    assert retention._readings(ROWS, asked) == [book.at(x, at).as_dict() for x, at in asked]


def test_removed_rows_are_counted_for_every_period():
    old = [row(n, -60 * 24 * days, classes=PROVEN) for n, days in enumerate((1, 10, 40, 100, 400))]
    found = by_key(retention.report(sampled(old), {"rows": 5, "total": 13_000}, None, NOW))["R4"]
    lost = {p["days"]: p["rows_touched_now"] for p in found["periods"]}
    assert lost == {7: 4, 14: 3, 30: 3, 60: 2, 90: 2, 180: 1, 365: 1}
    short = {p["days"] for p in found["periods"] if p["shorter_than_forward_validation"]}
    assert short == {7, 14}
    assert all(p["grade"] == "LOSSY" for p in found["periods"])
    # What is touched today is saved today: one fifth of the table for each row.
    for period in found["periods"]:
        assert period["sizes"]["now"]["share"] == pytest.approx(lost[period["days"]] / 5)


def test_todays_rows_age_during_the_forecast():
    hour = int(NOW.timestamp() // 3_600)
    rates = forecast.Rates(24, 10, 10, 0, 0, 100, 0.0, {}, hour)
    old = [row(n, 60 * 24 * (3 - days)) for n, days in enumerate((1, 10, 40, 80))]
    shape = retention.shape_of(sampled(old), {"rows": 4, "total": 4_000}, rates, NOW)
    today = [retention._kept(shape, 0, days) for days in (7, 30, 60, 90)]
    assert today == [1, 2, 3, 4]
    later = [retention._kept(shape, 30, days) - 240 * min(days, 30) for days in (7, 30, 60, 90)]
    assert later == pytest.approx([0, 0, 2, 3])


def test_the_probes_of_a_large_sample_cover_every_kind_of_edge():
    rows = [row(n, 0) for n in range(3_000)]
    asked = retention.probes(rows)
    assert len(asked) == retention.MAX_PROBES and asked == retention.probes(rows)
    kinds = {at - rows[0]["as_of"] for _, at in asked}
    assert kinds == {-SECOND, timedelta(0), QUARTER, QUARTER + SECOND}


def test_an_empty_history_proves_nothing():
    found = retention.report(retention.Sample([], True, []), {"rows": 0, "total": 0}, None, NOW)
    items = by_key(found)
    assert items["R1"]["grade"] == items["R2"]["grade"] == "NOT_VERIFIED"
    assert {v["sizes"]["status"] for v in items.values()} == {"UNKNOWN"}


def test_the_projection_follows_the_forecast():
    hour = int(NOW.timestamp() // 3_600)
    rates = forecast.Rates(24, 1_000, 900, 10, 700, 14_000, 20.0, {hour - 5: 20}, hour)
    rows = big(3_000, 300, 200)
    found = retention.report(sampled(rows), {"rows": 3_000, "total": 3_000 * 2_600}, rates, NOW)
    items = by_key(found)
    whole = items["R0"]["sizes"]["horizons"]
    assert set(whole) == {"30", "90", "180", "365", "730"}
    for key in ("R1", "R2", "R3", "R5"):
        for horizon, size in items[key]["sizes"]["horizons"].items():
            assert size["bytes"] + size["saved"] == pytest.approx(whole[horizon]["bytes"], abs=2)
    assert items["R1"]["sizes"]["horizons"]["365"]["share"] > 0.5
    # Without one repetition the layout saves nothing, and the report says so.
    assert found["worst_case"]["horizons"]["730"]["share"] < 0.05
    kept = [p["sizes"]["horizons"]["730"]["bytes"] for p in items["R4"]["periods"]]
    assert kept == sorted(kept)


async def test_the_sample_takes_whole_markets_and_is_bounded(db):
    await fill_history(db, ROWS)
    async with db() as session:
        whole = await retention.sample(session)
        part = await retention.sample(session, 7)
        with pytest.raises(storage.StorageRefused, match="SAMPLE_ROWS"):
            await retention.sample(session, retention.MAX_SAMPLE_ROWS + 1)
    assert whole.complete and compact.digest(whole.rows) == compact.digest(ROWS)
    assert not part.complete and 0 < len(part.rows) <= 7
    for name in {r["mint"] for r in part.rows}:
        assert sum(r["mint"] == name for r in part.rows) == sum(r["mint"] == name for r in ROWS)


def test_ten_thousand_rows_are_packed_and_found_again():
    rows = big(10_000, 1_000, 400)
    found = retention.report(retention.Sample(rows, True, []), TABLE, None, NOW)
    assert by_key(found)["R1"]["grade"] == by_key(found)["R2"]["grade"] == "LOSSLESS"
    assert found["sample"]["different_results"] == 400


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs PostgreSQL")
async def test_the_size_model_meets_the_real_tables(db):
    rows = big(12_000, 3_000, 1_200)
    async with db.begin() as session:
        for start in range(0, len(rows), 1_000):
            await session.execute(insert(m.score_history), rows[start : start + 1_000])

    async def size(*names: str) -> int:
        schema = db.kw["bind"].get_execution_options()["schema_translate_map"][m.SCHEMA]
        async with db() as session:
            return sum(
                [
                    (
                        await session.execute(
                            text("SELECT pg_total_relation_size(cast(:n AS regclass))"),
                            {"n": f'"{schema}"."{name}"'},
                        )
                    ).scalar_one()
                    for name in names
                ]
            )

    before = await size("mi_score_history")
    shape = retention.shape_of(
        retention.Sample(rows, True, []), {"rows": len(rows), "total": before}, None, NOW
    )
    await replace_with_view(db)
    real = await size(*(x.name for x in compact.TABLES))
    assert shape.compact_bytes(0, 0, row=retention.HISTORY_ROW) == pytest.approx(real, rel=0.15)
    assert shape.compact_bytes(0, 0) > real  # updates cost space, so the saving is not praised
    assert real < before / 3


def test_the_contract_and_its_quarter_hour_are_unchanged():
    assert marketport.CONTRACT == "rh-market-intel-contract/1"
    assert timedelta(seconds=rules.EVALUATION_MAX_AGE) == marketport.MAX_AGE == QUARTER
