"""The cockpit API: GET only, read only, labelled, nothing estimated."""

import asyncio
import os
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy import text

from src.solana.api import create_app, read_only
from src.solana.live.state import RunRecord
from src.solana.live.views import Views, connection
from src.solana.persistence import MIGRATIONS
from tests.solana.live_support import START, SimulatedClock
from tests.solana.test_live_observer import observer


@pytest.fixture
async def api(live_sessions):
    clock = SimulatedClock()
    await asyncio.wait_for(observer(live_sessions, clock, duration=150).run(asyncio.Event()), 30)
    app = create_app(live_sessions, clock=clock.wall)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


def test_every_route_is_a_get():
    app = create_app(None)
    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    assert {path for route in routes for path in [route.path]} == {
        "/api/solana/status",
        "/api/solana/launches",
        "/api/solana/launches/{launch_id}",
        "/api/solana/outcomes",
        "/api/solana/wallets/summary",
        "/api/solana/wallets",
        "/api/solana/wallets/analysis",
        "/api/solana/wallets/analysis/queue",
        "/api/solana/wallets/trades/summary",
        "/api/solana/wallets/enrichment",
        "/api/solana/wallets/enrichment/measurement",
        "/api/solana/wallets/operation",
        "/api/solana/wallets/system",
        "/api/solana/wallets/intelligence",
        "/api/solana/wallets/intelligence/ranking",
        "/api/solana/wallets/intelligence/compare",
        "/api/solana/wallets/intelligence/relations",
        "/api/solana/wallets/intelligence/validation",
        "/api/solana/wallets/intelligence/contract",
        "/api/solana/wallets/intelligence/costs",
        "/api/solana/wallets/intelligence/wallet/{address}",
        "/api/solana/wallets/trades/wallets",
        "/api/solana/wallets/{address}/trades",
        "/api/solana/wallets/{address}",
        "/api/solana/wallets/{address}/funding",
        "/api/solana/wallets/{address}/graph",
        "/api/solana/wallet-incidents",
        "/api/solana/runs",
        "/api/solana/overview",
        "/api/solana/quality",
        "/api/solana/rug",
        "/api/solana/monitoring",
        "/api/solana/collection-plan",
        "/api/solana/budget",
        "/api/solana/depth",
        "/api/solana/launches/{launch_id}/depth",
        "/api/solana/paper-trading",
        "/api/solana/paper-series",
        "/api/solana/paper-trading/{pilot}",
        "/api/solana/market-intelligence",
        "/api/solana/market-intelligence/markets",
        "/api/solana/market-intelligence/map",
        "/api/solana/market-intelligence/methodology",
        "/api/solana/market-intelligence/segments",
        "/api/solana/market-intelligence/efficiency",
        "/api/solana/market-intelligence/market/{mint}",
        "/api/solana/market-intelligence/market/{mint}/series",
        "/api/solana/market-intelligence/market/{mint}/wallets",
        "/api/solana/strategy-research",
        "/api/solana/strategy-research/sensitivity",
        "/api/solana/strategy-research/exits",
        "/api/solana/strategy-research/exits/cases",
        "/api/solana/strategy-research/quality",
        "/api/solana/strategy-research/costs",
        "/api/solana/strategy-research/patterns",
        "/api/solana/strategy-research/validation",
        "/api/solana/strategy-research/methodology",
        "/api/solana/strategy-research/signals",
        "/api/solana/strategy-research/signal/{key}",
        "/api/solana/strategy-research/strategy/{key}",
        "/api/solana/strategy-research/wallets",
        "/api/solana/strategy-research/wallet/{address}",
        "/api/solana/signal-intelligence",
        "/api/solana/signal-intelligence/signals",
        "/api/solana/signal-intelligence/radar",
        "/api/solana/signal-intelligence/pipeline",
        "/api/solana/signal-intelligence/rejected",
        "/api/solana/signal-intelligence/performance",
        "/api/solana/signal-intelligence/research",
        "/api/solana/signal-intelligence/methodology",
        "/api/solana/signal-intelligence/signals/{key}",
        "/api/solana/signal-intelligence/signals/{key}/scenario",
        "/api/solana/intelligence",
        "/api/solana/intelligence/inflow",
        "/api/solana/intelligence/activity",
        "/api/solana/intelligence/agents",
        "/api/solana/intelligence/quality",
        "/api/solana/intelligence/latency",
        "/api/solana/intelligence/efficiency",
        "/api/solana/intelligence/forward",
        "/api/solana/intelligence/operations",
        "/api/solana/intelligence/groups",
        "/api/solana/intelligence/markets",
        "/api/solana/intelligence/market/{mint}",
        "/api/solana/intelligence/wallet/{address}",
    }
    assert all(route.methods == {"GET"} for route in routes)
    assert app.openapi_url is None and app.docs_url is None


async def test_status_is_labelled_fixture_and_reports_usage(api):
    status = (await api.get("/api/solana/status")).json()
    assert status["connection"]["display_mode"] == "FIXTURE"
    assert status["connection"]["data_mode"] == "FIXTURE"
    assert status["connection"]["connected"] is False  # the run has ended
    assert status["connection"]["reason"] == "DURATION_REACHED"
    assert status["run"]["provider_host"] == "fixture://in-process"
    budget = status["budget"]
    assert budget["rpc_requests"] > 0 and budget["max_rpc_requests"] == 300
    assert budget["ws_messages"] > 0 and budget["rate_limited"] == 1
    discovery = status["discovery"]
    assert discovery["launches_total"] == 6 and discovery["fixture_launches"] == 6
    assert discovery["latency_ms"]["median"] is not None
    assert status["safety"]["status"] == "NOT_ASSESSED"
    assert status["safety"]["trade_path"] == "NONE"
    assert "not a realisable" in status["outcome_note"]


async def test_launches_sort_filter_and_show_unknowns_not_guesses(api):
    page = (await api.get("/api/solana/launches", params={"sort": "age"})).json()
    ages = [item["age_seconds"] for item in page["items"]]
    assert ages == sorted(ages) and page["total"] == 6
    by_score = (await api.get("/api/solana/launches", params={"sort": "score"})).json()["items"]
    totals = [
        i["score"]["total"] for i in by_score if i["score"] and i["score"]["total"] is not None
    ]
    assert totals == sorted(totals, reverse=True)
    migrated = (await api.get("/api/solana/launches", params={"phase": "MIGRATED"})).json()
    assert [item["symbol"] for item in migrated["items"]] == ["FXD"]
    low = (await api.get("/api/solana/launches", params={"quality": "LOW"})).json()["items"]
    assert "FXF" in {item["symbol"] for item in low}
    item = next(i for i in page["items"] if i["symbol"] == "FXA")
    assert item["is_fixture"] is True and item["source"] == "PUMP_FUN"
    assert "decimals" in item["unknown_fields"]  # pump.fun events never state decimals
    assert item["price"]["sol_per_token"] is None  # so no per-token price is invented
    assert item["fdv"]["sol"] is not None  # price x supply needs no decimals
    assert item["liquidity"]["sol"] is not None
    assert set(item["score"]["unknown_reasons"]) <= {"GAP", "LIQUIDITY", "SPEED", "WHALES", "PULSE"}
    assert len(item["score"]["dimensions"]) == 5
    assert item["safety"]["status"] == "NOT_ASSESSED"


@pytest.mark.parametrize(
    "params",
    [{"sort": "price"}, {"phase": "RUGGED"}, {"quality": "GREAT"}, {"limit": 0}, {"limit": 201}],
)
async def test_bad_queries_are_refused(api, params):
    assert (await api.get("/api/solana/launches", params=params)).status_code == 422


async def test_detail_has_timeline_outcomes_trades_and_evidence(api):
    items = (await api.get("/api/solana/launches")).json()["items"]
    a = next(i for i in items if i["symbol"] == "FXA")
    detail = (await api.get(f"/api/solana/launches/{a['id']}")).json()
    assert detail["timeline"] and detail["timeline"][0]["bands"]
    assert [w["window_seconds"] for w in detail["outcomes"]] == [
        300,
        900,
        1800,
        3600,
        21600,
        86400,
        259200,
    ]
    assert detail["trades"]["count"] > 0 and detail["trades"]["recent"]
    assert detail["evidence"]["first_signature"]
    assert (await api.get(f"/api/solana/launches/{uuid4()}")).status_code == 404


async def test_writes_are_not_routes(api):
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = await api.request(method, "/api/solana/launches")
        assert response.status_code == 405


def run(**changes):
    base = dict(
        run_id=uuid4(),
        mode="LIVE_OBSERVE",
        is_fixture=False,
        budget_key="k",
        provider_host="wss://provider.invalid",
        program_id="p",
        commitment="confirmed",
        started_at=START,
        heartbeat_at=START,
        stopped_at=None,
        stop_reason=None,
        ws_state="SUBSCRIBED",
        stats={},
    )
    return RunRecord(**(base | changes))


def test_the_display_mode_never_shows_stale_or_fixture_data_as_live():
    now = START + timedelta(seconds=5)
    assert connection(run(), now)["display_mode"] == "LIVE_OBSERVE"
    assert connection(run(), START + timedelta(seconds=60))["display_mode"] == "DISCONNECTED"
    assert connection(run(ws_state="CONNECTING"), now)["display_mode"] == "DISCONNECTED"
    assert connection(run(stopped_at=now, stop_reason="X"), now)["reason"] == "X"
    assert connection(run(is_fixture=True, mode="FIXTURE"), now)["display_mode"] == "FIXTURE"
    assert connection(None, now) == {
        "display_mode": "DISCONNECTED",
        "data_mode": None,
        "connected": False,
        "reason": "NO_OBSERVER_RUN",
    }


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="PostgreSQL read-only")
async def test_the_api_engine_cannot_write_on_postgresql():
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    read_only(engine)
    try:
        async with engine.begin() as connection_:
            with pytest.raises(DBAPIError, match="read-only"):
                await connection_.execute(text("CREATE TEMP TABLE should_fail (x int)"))
    finally:
        await engine.dispose()


async def test_outcome_ranking_and_quality_filters_are_read_only_and_validated(api):
    reply = await api.get("/api/solana/outcomes", params={"window_seconds": 300})
    assert reply.status_code == 200, reply.text
    ranked = reply.json()
    assert ranked["ranking_basis"].startswith("STANDARD")
    assert all(entry["comparable"] for entry in ranked["ranking"])
    assert "not a realisable" in ranked["note"]
    assert (await api.get("/api/solana/outcomes", params={"window_seconds": 7})).status_code == 422
    for params in ({"mode": "FRAUD"}, {"price_quality": "GOOD"}):
        assert (await api.get("/api/solana/launches", params=params)).status_code == 422
    listing = (await api.get("/api/solana/launches", params={"mode": "UNKNOWN"})).json()
    assert all(row["launch_mode"] == "UNKNOWN" for row in listing["items"])
    assert (await api.post("/api/solana/outcomes")).status_code == 405


async def test_intelligence_routes_are_per_run_read_only_and_validated(api):
    catalog = (await api.get("/api/solana/runs")).json()
    assert len(catalog["runs"]) == 1 and catalog["unattributed_launches"] == 0
    run = catalog["runs"][0]
    assert run["run_id"] == catalog["default_run_id"]
    assert run["launches"] > 0
    for path in ("overview", "quality", "rug", "monitoring", "budget"):
        default = (await api.get(f"/api/solana/{path}")).json()
        assert default["selection"]["scope"] == "RUN"
        assert default["selection"]["run_id"] == run["run_id"]
        every = (await api.get(f"/api/solana/{path}", params={"run": "all"})).json()
        assert every["selection"]["scope"] == "ALL"
        missing = await api.get(f"/api/solana/{path}", params={"run": str(uuid4())})
        assert missing.status_code == 404
        bad = await api.get(f"/api/solana/{path}", params={"run": "LIVE03; DROP"})
        assert bad.status_code == 422
    quality = (await api.get("/api/solana/quality")).json()
    assert quality["runs"][0]["launches"] == run["launches"]
    rug = (await api.get("/api/solana/rug", params={"level": "REVIEW"})).json()
    assert rug["rules_version"] == "rug-v1" and "not a probability" in rug["disclaimer"]
    assert (await api.get("/api/solana/rug", params={"level": "FRAUD"})).status_code == 422
    monitoring = (await api.get("/api/solana/monitoring")).json()
    assert monitoring["runs"][0]["replay"]["kind"] == "SIMULATION"
    assert monitoring["active_monitoring"].startswith("NONE")
    plan = (await api.get("/api/solana/collection-plan")).json()
    assert plan["status"] == "PREPARED_DISABLED" and plan["authorized"] is False
    assert plan["simulation"] == []  # fixture launches are never simulated
    assert plan["limits"]["helius"]["max_reserved_credits"] <= 20_000
    assert (await api.get("/api/solana/collection-plan", params={"run": "nope"})).status_code in (
        404,
        422,
    )


async def test_launches_are_listed_per_run_with_time_sources_and_search(api):
    run_id = (await api.get("/api/solana/runs")).json()["default_run_id"]
    page = (await api.get("/api/solana/launches", params={"run": run_id, "limit": 200})).json()
    assert page["selection"]["run_id"] == run_id
    assert page["total"] > 0
    item = page["items"][0]
    assert item["run_id"] == run_id
    assert item["time_sources"]["observed_at"] == item["discovered_at"]
    if item["created_at"] is None:
        assert item["time_sources"]["creation"]["quality"] == "UNKNOWN"
        assert item["time_sources"]["created_no_later_than"] == item["discovered_at"]
    symbol = next(i["symbol"] for i in page["items"] if i["symbol"])
    found = (await api.get("/api/solana/launches", params={"search": symbol.lower()})).json()
    assert found["total"] >= 1
    assert all(
        symbol.lower() in (i["symbol"] or "").lower()
        or symbol.lower() in (i["name"] or "").lower()
        or symbol.lower() in (i["mint"] or "").lower()
        for i in found["items"]
    )
    nothing = (await api.get("/api/solana/launches", params={"search": "zz-no-such-token"})).json()
    assert nothing["total"] == 0
    assert (await api.get("/api/solana/launches", params={"run": str(uuid4())})).status_code == 404


async def test_outcome_ranking_is_scoped_to_the_selected_run(api):
    run_id = (await api.get("/api/solana/runs")).json()["default_run_id"]
    params = {"window_seconds": 300}
    default = (await api.get("/api/solana/outcomes", params=params)).json()
    chosen = (await api.get("/api/solana/outcomes", params={**params, "run": run_id})).json()
    mixed = (await api.get("/api/solana/outcomes", params={**params, "run": "all"})).json()
    assert default["selection"]["run_id"] == chosen["selection"]["run_id"] == run_id
    # "mixed" is only claimed when more than one run is combined.
    assert mixed["selection"]["scope"] == "ALL" and mixed["selection"]["mixed"] is False
    # One recorded run: the run and the explicit union rank the same launches.
    assert chosen["raw_total"] == mixed["raw_total"]
    assert chosen["ranking"] == mixed["ranking"]
    missing = await api.get("/api/solana/outcomes", params={**params, "run": str(uuid4())})
    assert missing.status_code == 404
    assert (await api.get("/api/solana/outcomes", params={**params, "run": "x"})).status_code == 422


async def test_outcome_view_drops_launches_outside_the_run(live_sessions):
    clock = SimulatedClock()
    await asyncio.wait_for(observer(live_sessions, clock, duration=150).run(asyncio.Event()), 30)
    views = Views(live_sessions, schema_version=len(MIGRATIONS))
    now = clock.wall()
    every = await views.outcomes(now=now, window_seconds=300)
    none = await views.outcomes(now=now, window_seconds=300, launch_ids=set())
    # The 150 s run schedules 300 s windows but cannot measure them yet: the
    # statistics exist for every launch and vanish for an empty selection.
    assert every["statistics"] is not None
    assert none["statistics"] is None
    assert none["ranking"] == [] and none["raw_observations"] == []
    assert none["raw_total"] == 0
