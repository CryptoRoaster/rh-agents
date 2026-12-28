"""Data quality, costs and the system view: three durations kept apart, a funnel
whose losses add up, dashboard readings against the ledger, the read-only API
and the operator's command line. SYNTHETIC data; no provider is called."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import insert, select

from src.solana.providerbudget.ledger import BillingStatement, Consumer, record_billing_statement
from src.solana.wallets import sql as t
from src.solana.wallets.analytics import costmodel
from src.solana.wallets.exits import runner as exits
from src.solana.wallets.monitor import run as monitor
from src.solana.wallets.observe import cli, operate, policy
from src.solana.wallets.quality import coverage, plan
from src.solana.wallets.quality import views as quality
from tests.solana.test_provider_budget import Clock, _active
from tests.solana.test_strategy_research import NOW, _filled, at, sessions  # noqa: F401
from tests.solana.test_wallet_discovery import continuous_ledger
from tests.solana.test_wallet_monitor import healthy


def seen(mint: str, start: float, end: float, reason: str = "QUIET") -> coverage.Seen:
    return coverage.Seen(mint, at(start), at(end), reason)


def test_subscription_trade_span_and_continuous_observation_are_three_numbers():
    found = coverage.durations(
        [seen("a", 0, 120), seen("b", 0, 60, "CONNECTION_ENDED:STOPPED"), seen("b", 90, 150)],
        [seen("a", 100, 1_000, "HORIZON")],
        {"a": (at(5), at(12)), "b": (at(3), at(3))},
    )
    assert found["subscription_median"] == 60.0 and found["trade_span_median"] == 3.5
    # a: log watch and account states overlap, one stretch of 1000 s; b: the gap splits it
    assert found["continuous_median"] == 530.0
    assert found["markets_reaching"] == {"120": 1, "300": 1, "900": 1, "1800": 0, "3600": 0}
    assert found["end_reasons"]["CONNECTION_ENDED"]["watches"] == 1


def test_every_lost_signal_has_exactly_one_reason():
    def row(security: str, *steps: str, gap: str | None = None) -> tuple[Any, ...]:
        return ("C", "", {"security": security, "steps": steps, "gap": gap}, 1)

    ok = "SECURITY_VERIFIED"
    found = coverage.funnel(
        [
            row("SECURITY_UNKNOWN", "ENTRY_OBSERVABLE", "EXIT_OBSERVABLE", "RESEARCH_COMPLETE"),
            row("SECURITY_STALE"),
            row(ok, gap="NOT_OBSERVED"),
            row(ok, "ENTRY_OBSERVABLE", gap="OBSERVATION_ENDED"),
            row(ok, "ENTRY_OBSERVABLE", "EXIT_OBSERVABLE", gap="MARKET_MIGRATED"),
            row(ok, "ENTRY_OBSERVABLE", "EXIT_OBSERVABLE", "RESEARCH_COMPLETE"),
        ]
    )
    counts = [s["count"] for s in found["steps"]]
    assert counts == [6, 4, 3, 2, 1]
    for before, step in zip(counts, found["steps"][1:], strict=False):
        assert before - step["count"] == sum(step["lost"].values())


# --- costs ------------------------------------------------------------------------------


def test_one_reading_separates_the_cost_models_or_says_that_it_cannot():
    usage = {"getTransaction": {"answered": 1_000}, "getSignaturesForAddress": {"answered": 100}}
    judge = costmodel.judge_interval
    assert judge(usage, 1_100)["verdict"] == "SUPPORTS_BILLED_1"
    worst = judge(usage, None)["if_worst_case"][0]
    assert judge(usage, worst)["verdict"] == "SUPPORTS_WORST_CASE"
    assert judge(usage, None)["verdict"] == "AWAITING_DASHBOARD_READING"
    assert judge(usage, 3 * worst)["verdict"] == "USAGE_OUTSIDE_LEDGER"  # another key user
    assert judge({}, 500)["verdict"] == "USAGE_OUTSIDE_LEDGER"
    single = judge({"getSignaturesForAddress": {"answered": 1}}, 1)
    assert (single["verdict"], single["cost"]) == ("MEASURED_SINGLE_METHOD", 1.0)
    wide = judge({"getTransaction": {"answered": 1}}, 40, websocket=(0, 90))
    assert wide["verdict"] == "NOT_SEPARABLE"


async def test_readings_are_compared_with_the_ledger_per_interval_and_consumer(ledger_db):
    clock = Clock()
    budget = await continuous_ledger(ledger_db, clock, wallet_day=1_000)
    ledger_sessions = budget.sessions

    async def dashboard(credits: int) -> None:
        await record_billing_statement(
            ledger_sessions,
            BillingStatement(
                provider="HELIUS_FREE",
                period_id="cwd-test-2026-12",
                credits_used=credits,
                as_of=clock(),
                basis="PROVIDER_DASHBOARD",
                provenance={"test": True},
            ),
            now=clock(),
        )

    await _active(budget)
    await dashboard(1_000)
    clock.move(seconds=60)
    for _ in range(3):
        held = await budget.reserve(
            consumer=Consumer.WALLET_INTEL,
            approval_id="TEST_APPROVAL",
            method="getSignaturesForAddress",
            reserved=10,
            expected=1,
        )
        await budget.settle(held.id, sent=True, outcome="OK")
    clock.move(seconds=60)
    await dashboard(1_003)
    clock.move(seconds=60)
    held = await budget.reserve(
        consumer=Consumer.WALLET_INTEL,
        approval_id="TEST_APPROVAL",
        method="getTransaction",
        reserved=10,
        expected=1,
    )
    await budget.settle(held.id, sent=True, outcome="OK")
    clock.move(seconds=60)
    found = await costmodel.billing_intervals(ledger_sessions, now=clock())
    (interval,) = found["intervals"]
    assert (interval["verdict"], interval["cost"]) == ("MEASURED_SINGLE_METHOD", 1.0)
    # what a reading taken now would have to show under either cost
    assert found["now"]["dashboard_if_billed_1"] == [1_004, 1_004]
    assert found["now"]["dashboard_if_worst_case"][0] > 1_004
    rows = await costmodel.usage_by_consumer(ledger_sessions, now=clock())
    assert {(r["consumer"], r["method"], r["requests"], r["reserved"]) for r in rows} == {
        ("WALLET_INTEL", "getSignaturesForAddress", 3, 30),
        ("WALLET_INTEL", "getTransaction", 1, 10),
    }


def test_the_scenarios_stay_inside_the_approved_budget_and_name_what_they_need():
    ledger = [
        {"day": "2026-12-27", "consumer": Consumer.DISCOVERY.value, "requests": 32,
         "reserved": 1_300, "expected": 1_300},
        {"day": "2026-12-27", "consumer": Consumer.WALLET_INTEL.value, "requests": 900,
         "reserved": 8_000, "expected": 900},
        {"day": "2026-12-28", "consumer": Consumer.WALLET_INTEL.value, "requests": 9,
         "reserved": 99, "expected": 9},
    ]  # fmt: skip
    rows = plan.areas(
        ledger, ["2026-12-27"], observed={}, local_seconds=9, enabled={}, discovery_bytes=1
    )
    by_key = {r["key"]: r for r in rows}
    assert by_key["ENRICHMENT"]["reserved"] == 8_000  # the unfinished day is left out
    assert by_key["SECURITY"]["basis"] == "PLANNED" and by_key["SECURITY"]["cap"] == 100
    found = plan.scenarios(rows, None)
    assert [s["day_cap"] for s in found] == [10_000, 10_500, 10_500]
    assert all(s["within_day"] and s["within_month"] for s in found)
    assert [s["needs"] for s in found] == [[], ["F", "G"], ["E", "F", "G"]]
    assert plan.per_result(100, {"a": 4, "b": 0}) == {"a": 25.0, "b": None}
    assert plan.per_result(None, {"a": 4}) == {"a": None}


# --- views and API ------------------------------------------------------------------------


async def _watched(sessions_: Any, mint: str, start: datetime, seconds: int) -> None:
    async with sessions_.begin() as session:
        await session.execute(
            insert(t.market_watches).values(
                watch_key=f"watch-{mint}",
                chain="solana",
                mint=mint,
                source_key="stream:test",
                subscribed_at=start,
                ended_at=start + timedelta(seconds=seconds),
                end_reason="QUIET",
                messages=1,
                trades=0,
                recorded_at=start,
                is_fixture=False,
            )
        )


async def test_before_and_after_the_new_capture_are_never_pooled(sessions):  # noqa: F811
    await _filled(sessions, markets=2)
    await _watched(sessions, "old", NOW - timedelta(days=1), 100)
    found = await quality.quality(sessions, now=NOW)
    assert found["available"] and found["comparison"] is None
    assert found["activation"]["security"]["enabled"] is False
    await operate.switch(sessions, "observation", enabled=True, operator="op", now=NOW)
    later = NOW + timedelta(hours=6)
    await _watched(sessions, "new", NOW + timedelta(hours=1), 900)
    found = await quality.quality(sessions, now=later)
    before, after = found["comparison"]["before"], found["comparison"]["after"]
    assert before["durations"]["subscription_median"] == 100.0
    assert after["durations"]["subscription_median"] == 900.0
    assert before["to"] == after["from"] == NOW.isoformat()
    with pytest.raises(ValueError, match="unknown period"):
        await quality.quality(sessions, now=NOW, period="99d")


async def test_the_new_routes_answer_validate_and_write_nothing(
    sessions,  # noqa: F811
    live_sessions,
    tmp_path,
    monkeypatch,
):
    import httpx

    from src.solana.api import create_app

    monkeypatch.setenv(monitor.ROOT_ENV, str(tmp_path))
    await _filled(sessions, markets=2)
    app = create_app(live_sessions, wallet_sessions=sessions, clock=lambda: NOW)
    root = "/api/solana/strategy-research"
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            closed = (await client.get(f"{root}/exits")).json()
            assert closed["available"] is False and "NO_FROZEN_PROTOCOL" in closed["reason"]
            await exits.freeze(sessions, operator="op", now=NOW)
            await exits.run(sessions, now=NOW, fixture=True)
            async with sessions() as session:
                before = (await session.execute(select(t.exit_outcomes.c.updated_at))).all()
            for path in ("/exits", "/exits/cases", "/quality", "/costs"):
                found = await client.get(root + path)
                assert found.status_code == 200 and found.json()["available"] is True, path
            shown = (
                await client.get(f"{root}/exits", params={"variant": "C", "pick": "T60,P10"})
            ).json()
            assert set(shown["curves"]) == {"T60", "P10"}
            for wrong in ({"variant": "Z"}, {"delay": 7}, {"sample": "best"}, {"family": "X"}):
                answer = await client.get(f"{root}/exits", params=wrong)
                assert answer.status_code == 422, wrong
            assert (await client.get(f"{root}/quality", params={"period": "9y"})).status_code == 422
            assert (await client.post(f"{root}/exits")).status_code == 405
            async with sessions() as session:
                after = (await session.execute(select(t.exit_outcomes.c.updated_at))).all()
            assert after == before
            system = (await client.get("/api/solana/wallets/system")).json()
            assert system["available"] is False and "MONITOR_NOT_RUNNING" in system["reason"]
            directory = monitor.monitor_directory(tmp_path, monitor.OPERATION)
            monitor.one_pass(directory, healthy(NOW, process_alive=False))
            system = (await client.get("/api/solana/wallets/system")).json()
            assert (system["overall"], system["stale"]) == ("ERROR", False)
    old = quality.system(directory, now=NOW + timedelta(minutes=6))
    assert old["stale"] is True  # a silent monitor is not a healthy operation


async def test_below_the_new_schema_every_view_says_so(sessions):  # noqa: F811
    async with sessions.begin() as session:
        await session.execute(t.schema_versions.delete().where(t.schema_versions.c.version == 12))
    for found in (
        await quality.quality(sessions, now=NOW),
        await quality.costs(sessions, now=NOW),
    ):
        assert found["available"] is False and "SCHEMA" in found["reason"]


# --- the command line ------------------------------------------------------------------------


async def test_enabling_needs_the_policys_digest_and_an_operator(sessions, monkeypatch, capsys):  # noqa: F811
    from types import SimpleNamespace

    from src.solana.wallets import live

    async def opened(environ: Any, **kw: Any) -> Any:
        return SimpleNamespace(wallet_sessions=sessions)

    async def closed(context: Any) -> None:
        return None

    monkeypatch.setattr(live, "_open", opened)
    monkeypatch.setattr(live, "_close", closed)
    enable = ["enable", "security", "--operator", "op", "--confirm-policy"]
    assert await cli.run([*enable, "wrong"], {}) == 3
    assert policy.DIGEST in capsys.readouterr().out
    assert operate.day_limit(await operate.activation(sessions), "security") == 0
    assert await cli.run([*enable, policy.DIGEST, "--day-credits", "500"], {}) == 3
    assert await cli.run([*enable, policy.DIGEST, "--day-credits", "40"], {}) == 0
    assert operate.day_limit(await operate.activation(sessions), "security") == 40
    assert await cli.run(["disable", "security", "--operator", "op"], {}) == 0
    assert operate.day_limit(await operate.activation(sessions), "security") == 0
    capsys.readouterr()
    assert await cli.run(["exits-freeze", "--operator", "op"], {}) == 0
    assert json.loads(capsys.readouterr().out)["protocol"].startswith("wi-exit-1:")
    assert await cli.run(["status"], {}) == 0


async def test_only_whole_days_between_two_readings_are_a_proven_lower_bound(sessions):  # noqa: F811
    noon = datetime(2026, 12, 26, 12, tzinfo=UTC)
    async with sessions.begin() as session:
        for day in (26, 27, 28):
            row = {
                "day": noon.date().replace(day=day),
                "source": "T",
                "credits_estimated": 1_000,
                "errors": {},
                "updated_at": noon,
                "is_fixture": True,
            }
            empty = {c.name: 0 for c in t.discovery_days.columns if c.name not in row}
            await session.execute(insert(t.discovery_days).values(**empty, **row))

    async def intervals(budget: Any, *, now: datetime, websocket_measured: Any) -> dict[str, Any]:
        for start, end in (
            (noon, noon + timedelta(hours=6)),
            (noon, noon + timedelta(days=2)),
            (noon.replace(hour=0), noon + timedelta(days=1)),
        ):
            found.append(await websocket_measured(start, end))
        return {}

    found: list[int] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(costmodel, "billing_intervals", intervals)
        patch.setattr(costmodel, "ledger_usage", lambda *a, **k: _none())
        patch.setattr(costmodel, "usage_by_consumer", lambda *a, **k: _rows())
        await costmodel.refresh(sessions, sessions, now=noon, store=False)
    assert found == [0, 1_000, 1_000]


async def _none() -> tuple[dict[str, dict[str, int]], int]:
    return {}, 0


async def _rows() -> list[dict[str, Any]]:
    return []
