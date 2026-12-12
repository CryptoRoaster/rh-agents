"""Data quality (RH_SOLANA_DISCOVERY_DATA_QUALITY_FIX_01): launch mode, price and
liquidity quality, outcome comparability, bounded diagnostics, provider schema
findings, the credit model, the approved window and the offline replay."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.solana.accounts import decode_bonding_curve
from src.solana.discovery.sql import (
    account_snapshots,
    diagnostic_samples,
    launch_quality,
    outcome_quality,
)
from src.solana.live import diagnostics_store
from src.solana.live.budget import Budget, BudgetLimits
from src.solana.live.combined import LOCAL_DRAIN_LIMIT_SECONDS
from src.solana.live.costs import (
    HELIUS_DAILY_CREDITS,
    HELIUS_MONTHLY_CREDITS,
    HELIUS_RESERVED_CREDITS,
    LIVE02_HELIUS_BILLING,
    credit_report,
    expected_credits,
)
from src.solana.live.diagnostics import (
    MAX_FIELD_CHARS,
    MAX_SAMPLE_BYTES,
    MAX_SAMPLES_PER_CLASS,
    MAX_SUBJECTS,
    OTHER,
    DiagnosticSampler,
    Finding,
    Observation,
    SchemaTracker,
    project,
    schema_observations,
)
from src.solana.live.enrichment import curve_facts_json, sample_from_snapshot
from src.solana.live.pumpportal import PUMPPORTAL_URL, PumpPortalSubscriber, parse_message
from src.solana.live.pumpportal_fixture import (
    HeliusFixturePort,
    build_scenario,
    curve_account,
    new_token_message,
)
from src.solana.live.replay import replay_report
from src.solana.live.rpc import ProviderWindowClosed, RpcClient
from src.solana.live.views import Views
from src.solana.outcomes import CurveSample, OutcomeStatus, OutcomeWindow
from src.solana.quality import (
    DOCUMENTED_INITIAL_VIRTUAL_SOL,
    TOKEN_OFFSET,
    LaunchMode,
    LiquidityQuality,
    PriceEvidence,
    PriceQuality,
    assess_launch,
    assess_outcome,
    distribution,
    outcome_statistics,
    ranking,
    read_quality,
)
from tests.solana.live_support import ScriptedHttp
from tests.solana.test_cost_optimization import _bytes, _combined, _record

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
SOL = 10**9
CUSTOM = "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"


def _curve(
    *,
    at: datetime = NOW,
    real_quote: int = 2 * SOL,
    quote_offset: int = DOCUMENTED_INITIAL_VIRTUAL_SOL,
    real_token: int = 700_000_000_000_000,
    token_offset: int = TOKEN_OFFSET,
    mayhem: bool | None = False,
    complete: bool = False,
    basis: str | None = "IDL_DEFAULT_SOL",
    quote_mint: str | None = None,
    initial: int | None = None,
    stored_reserves: bool = True,
) -> CurveSample:
    vq, vt = real_quote + quote_offset, real_token + token_offset
    return CurveSample(
        read_at=at,
        slot=1,
        price=Fraction(vq, vt) if vt else None,
        liquidity_quote_raw=real_quote,
        complete=complete,
        virtual_quote_raw=vq if stored_reserves else None,
        virtual_token_raw=vt if stored_reserves else None,
        real_token_raw=real_token if stored_reserves else None,
        initial_virtual_quote_raw=initial,
        is_mayhem_mode=mayhem,
        quote_mint=quote_mint,
        quote_basis=basis,
        fields_present=21,
    )


# --- B / C: mode, price and liquidity quality ---------------------------------------


def test_a_standard_curve_whose_reserves_explain_its_price_is_verified():
    sample = _curve()
    assert read_quality(sample).price == PriceQuality.VERIFIED
    quality = assess_launch(uuid4(), [sample], now=NOW)
    assert quality.mode == LaunchMode.STANDARD
    assert quality.mode_basis == "BONDING_CURVE_ACCOUNT_IS_MAYHEM_MODE"
    assert quality.price == PriceQuality.VERIFIED
    assert quality.liquidity == LiquidityQuality.REAL_RESERVES
    assert "QUOTE_SOL_BY_IDL_DEFAULT" in quality.liquidity_reasons
    reserves = quality.as_json()["reserves"]
    assert reserves["real_quote_raw"] == str(2 * SOL)  # liquidity: real reserves only
    assert quality.as_json()["executable_price"]["status"] == "NOT_ASSESSED"


def test_a_mayhem_curve_is_identified_from_the_account_and_not_called_wrong():
    # Mayhem: virtual quote adjusted away from the documented 30 SOL offset.
    sample = _curve(mayhem=True, quote_offset=7 * SOL)
    quality = assess_launch(uuid4(), [sample], now=NOW)
    assert quality.mode == LaunchMode.MAYHEM
    assert quality.price == PriceQuality.VIRTUAL_ADJUSTED  # not "wrong", not "fraud"
    assert "VIRTUAL_QUOTE_DIVERGES_FROM_REAL" in quality.price_reasons
    # Its liquidity is still the real reserve, never the virtual one.
    assert quality.liquidity == LiquidityQuality.REAL_RESERVES
    assert quality.latest is not None and quality.latest.liquidity_quote_raw == 2 * SOL
    # A mayhem curve whose reserves do follow the identities stays VERIFIED.
    assert assess_launch(uuid4(), [_curve(mayhem=True)], now=NOW).price == PriceQuality.VERIFIED


def test_extreme_virtual_reserves_never_count_as_liquidity():
    sample = _curve(real_quote=1, quote_offset=10**18, mayhem=True)
    quality = assess_launch(uuid4(), [sample], now=NOW)
    assert quality.price == PriceQuality.VIRTUAL_ADJUSTED
    assert quality.as_json()["reserves"]["real_quote_raw"] == "1"
    assert quality.liquidity == LiquidityQuality.REAL_RESERVES


def test_unknown_mode_missing_reserves_and_closed_curves_stay_unknown():
    older = _curve(mayhem=None)  # account predates the field: its default is no evidence
    assert assess_launch(uuid4(), [older], now=NOW).mode == LaunchMode.UNKNOWN
    assert assess_launch(uuid4(), [], now=NOW).mode_basis == "NO_DECODED_CURVE_READ"
    disagree = [_curve(mayhem=False), _curve(mayhem=True, at=NOW + timedelta(seconds=1))]
    assert assess_launch(uuid4(), disagree, now=NOW).mode_basis == "MODE_READS_DISAGREE"
    missing = assess_launch(uuid4(), [_curve(stored_reserves=False)], now=NOW)
    assert missing.price == PriceQuality.UNVERIFIED
    assert missing.price_reasons == ("RESERVES_NOT_STORED",)
    closed = assess_launch(uuid4(), [_curve(complete=True)], now=NOW)
    assert closed.price == PriceQuality.UNKNOWN
    assert closed.liquidity == LiquidityQuality.CURVE_CLOSED
    empty = _curve(real_token=0, token_offset=0)
    assert read_quality(empty).price == PriceQuality.UNKNOWN
    stale = assess_launch(uuid4(), [_curve()], now=NOW + timedelta(hours=1))
    assert "EVIDENCE_STALE" in stale.reasons


def test_a_custom_quote_is_never_verified_against_the_sol_default():
    sample = _curve(basis="ACCOUNT", quote_mint=CUSTOM, quote_offset=123_456)
    quality = read_quality(sample)
    assert quality.price == PriceQuality.UNVERIFIED  # no silent WSOL default
    assert "INITIAL_VIRTUAL_QUOTE_UNKNOWN" in quality.reasons
    liquidity, reasons = assess_launch(uuid4(), [sample], now=NOW).liquidity, None
    assert liquidity == LiquidityQuality.REAL_RESERVES
    reasons = assess_launch(uuid4(), [sample], now=NOW).liquidity_reasons
    assert reasons == ("REAL_RESERVES_IN_CUSTOM_QUOTE_UNITS",)
    # The account's own initial virtual quote, when stored, verifies it.
    stored = _curve(basis="ACCOUNT", quote_mint=CUSTOM, quote_offset=123_456, initial=123_456)
    assert read_quality(stored).price == PriceQuality.VERIFIED


def test_stored_snapshots_round_trip_into_samples_with_mode_and_reserves():
    scenario = build_scenario(NOW)
    launch = scenario.launches[0]
    data, _ = _bytes(curve_account(launch, complete=False, overrides={"is_mayhem_mode": 1}))
    facts = curve_facts_json(decode_bonding_curve(data))
    sample = sample_from_snapshot(NOW, 5, facts)
    assert sample.is_mayhem_mode is True and sample.virtual_token_raw == 1_038 * 10**12
    assert sample.quote_basis == "IDL_DEFAULT_SOL"
    # An account cut before `is_mayhem_mode`: the mode is not read as False.
    short = decode_bonding_curve(data[: 8 + 5 * 8 + 1 + 32])
    assert curve_facts_json(short)["is_mayhem_mode"] is None
    # A LIVE02-era snapshot without the new keys reads them as unknown.
    legacy = {key: value for key, value in facts.items() if key != "initial_virtual_quote_reserves"}
    assert sample_from_snapshot(NOW, 5, legacy).initial_virtual_quote_raw is None


# --- D: outcomes ---------------------------------------------------------------------


def _measured(record, seconds: int, change: str) -> OutcomeWindow:
    return OutcomeWindow.model_validate(
        {
            "launch_id": record.id,
            "window_seconds": seconds,
            "due_at": NOW + timedelta(seconds=seconds),
            "status": "MEASURED",
            "measured_at": NOW + timedelta(seconds=seconds),
            "measurement": {
                "reference_price": "1",
                "end_price": "2",
                "price_change": change,
                "reasons": [],
            },
        }
    )


def _point_record(label: str):
    return _record(label, detected=NOW, flags=("PROVIDER_CLAIM_PUMPPORTAL",))


def _outcome(*, mayhem: bool | None, end_offset: int, change: str, seconds: int = 300):
    record = _point_record(uuid4().hex[:6])
    samples = [
        _curve(at=NOW + timedelta(seconds=2), mayhem=mayhem),
        _curve(
            at=NOW + timedelta(seconds=seconds + 1),
            real_quote=4 * SOL,
            quote_offset=end_offset,
            mayhem=mayhem,
        ),
    ]
    launch = assess_launch(record.id, samples, now=NOW)
    return assess_outcome(_measured(record, seconds, change), record, samples, launch)


def test_only_standard_windows_with_sufficient_price_evidence_are_comparable():
    standard = _outcome(mayhem=False, end_offset=DOCUMENTED_INITIAL_VIRTUAL_SOL, change="0.5")
    assert standard.comparable and standard.price_evidence == PriceEvidence.SUFFICIENT
    mayhem = _outcome(mayhem=True, end_offset=DOCUMENTED_INITIAL_VIRTUAL_SOL, change="9")
    assert not mayhem.comparable and "MODE_MAYHEM" in mayhem.reasons
    adjusted = _outcome(mayhem=False, end_offset=5 * SOL, change="40")
    assert not adjusted.comparable and adjusted.price_evidence == PriceEvidence.INSUFFICIENT
    assert "END_PRICE_VIRTUAL_ADJUSTED" in adjusted.reasons
    unknown = _outcome(mayhem=None, end_offset=DOCUMENTED_INITIAL_VIRTUAL_SOL, change="1")
    assert not unknown.comparable and "MODE_UNKNOWN" in unknown.reasons
    # The stored measurement itself is kept, only its comparability is added.
    assert mayhem.price_change == "9" and adjusted.price_change == "40"


def test_custom_quote_pairs_are_sufficient_only_with_a_stable_offset():
    record = _point_record("cq")
    first = _curve(at=NOW + timedelta(seconds=2), basis="ACCOUNT", quote_mint=CUSTOM)
    stable = _curve(
        at=NOW + timedelta(seconds=301), basis="ACCOUNT", quote_mint=CUSTOM, real_quote=3 * SOL
    )
    launch = assess_launch(record.id, [first, stable], now=NOW)
    good = assess_outcome(_measured(record, 300, "0.1"), record, [first, stable], launch)
    assert good.price_evidence == PriceEvidence.SUFFICIENT
    assert "QUOTE_OFFSET_STABLE_BETWEEN_READS" in good.reasons
    moved = _curve(
        at=NOW + timedelta(seconds=301),
        basis="ACCOUNT",
        quote_mint=CUSTOM,
        quote_offset=1,
    )
    bad = assess_outcome(_measured(record, 300, "0.1"), record, [first, moved], launch)
    assert bad.price_evidence == PriceEvidence.INSUFFICIENT and not bad.comparable


def test_non_measured_and_trade_based_windows_are_kept_but_never_ranked():
    record = _point_record("x")
    launch = assess_launch(record.id, [_curve()], now=NOW)
    closed = OutcomeWindow(
        launch_id=record.id,
        window_seconds=300,
        due_at=NOW,
        status=OutcomeStatus.CURVE_CLOSED,
    )
    item = assess_outcome(closed, record, [], launch)
    assert item.price_evidence == PriceEvidence.NOT_APPLICABLE
    assert item.reasons[0] == "STATUS_CURVE_CLOSED" and not item.comparable
    trade = _record("t", detected=NOW)  # Stage 02 trades: not re-assessed
    traded = assess_outcome(_measured(trade, 300, "3"), trade, [], launch)
    assert "TRADE_BASED_PRICE_NOT_ASSESSED" in traded.reasons and not traded.comparable


def test_statistics_count_every_window_and_rankings_hold_comparable_ones_only():
    items = [
        _outcome(mayhem=False, end_offset=DOCUMENTED_INITIAL_VIRTUAL_SOL, change="0.5"),
        _outcome(mayhem=False, end_offset=DOCUMENTED_INITIAL_VIRTUAL_SOL, change="-0.2"),
        _outcome(mayhem=True, end_offset=DOCUMENTED_INITIAL_VIRTUAL_SOL, change="500"),
        _outcome(mayhem=False, end_offset=SOL, change="80"),
    ]
    stats = outcome_statistics(items)["300"]
    assert stats["windows"] == 4 and stats["measured"] == 4  # nothing dropped
    assert stats["comparable"] == 2 and stats["excluded"] == 2
    by_mode = stats["by_mode"]
    assert by_mode["MAYHEM"]["measured"] == 1
    assert by_mode["STANDARD"]["sufficient_price_evidence"]["count"] == 2
    assert by_mode["STANDARD"]["insufficient_price_evidence"]["max"] == "80"
    assert stats["exclusion_reasons"]["MODE_MAYHEM"] == 1
    ranked = ranking(items, 300)
    assert [entry["price_change"] for entry in ranked] == ["0.5", "-0.2"]  # 500 and 80 out
    assert all(entry["comparable"] for entry in ranked)


def test_distributions_are_exact_nearest_rank_decimals():
    result = distribution(["1", "2", "3", "4", None, "nan", "inf", "x"])
    assert result["count"] == 4
    assert (result["min"], result["median"], result["p90"], result["max"]) == ("1", "2", "4", "4")
    assert distribution([])["median"] is None
    assert Decimal(distribution(["0.000000001"])["max"]) == Decimal("1e-9")


# --- E / F: refused events, bounded samples, provider schema -----------------------------


def test_the_pda_check_still_refuses_a_curve_not_derived_from_its_mint():
    scenario = build_scenario(NOW)
    message = new_token_message(scenario.launches[0])
    message["bondingCurveKey"] = scenario.launches[1].curve
    outcome = parse_message(json.dumps(message), NOW)
    assert outcome.claim is None and outcome.event == "curve_not_derived_from_mint"
    sampler = DiagnosticSampler()
    assert sampler.offer(outcome.event, json.dumps(message), NOW)
    diagnosis = sampler.take()[0].diagnosis
    assert diagnosis["curve_is_pump_curve_of_mint"] is False
    assert diagnosis["cause"] == "UNDETERMINED"  # possible causes listed, none claimed


def test_schema_observations_find_unknown_missing_and_mistyped_fields():
    scenario = build_scenario(NOW)
    message = new_token_message(scenario.launches[0])
    message |= {"newField": 1, "name": 5}
    message.pop("bondingCurveKey")
    found = {(item.finding, item.subject) for item in schema_observations(message)}
    assert (Finding.UNKNOWN_FIELD, "newField") in found
    assert (Finding.TYPE_MISMATCH, "name") in found
    assert (Finding.MISSING_FIELD, "bondingCurveKey") in found
    other = schema_observations({"txType": "<script>"})
    assert other == (Observation(Finding.UNKNOWN_EVENT_TYPE, "<invalid_name>", "string"),)
    # Unknown fields are counted, never used as facts: the claim is still parsed.
    assert parse_message(json.dumps({**new_token_message(scenario.launches[0]), "x": 1}), NOW).claim


def test_schema_tracking_is_bounded_whatever_the_provider_sends():
    tracker = SchemaTracker()
    for index in range(MAX_SUBJECTS * 3):
        tracker.observe(Observation(Finding.UNKNOWN_FIELD, f"f{index}"), NOW)
    names = [name for finding, name in tracker.counts if finding == Finding.UNKNOWN_FIELD]
    assert len(names) == MAX_SUBJECTS + 1 and OTHER in names
    assert tracker.counts[(Finding.UNKNOWN_FIELD, OTHER)].count == MAX_SUBJECTS * 2
    tracker.refused("x" * 500, NOW)  # a hostile label is replaced, not stored
    assert (Finding.REFUSED_MESSAGE, "<invalid_name>") in tracker.counts


@pytest.mark.parametrize(
    "frame",
    [
        b"\xff\xfe not json",
        b"[1,2,3]",
        json.dumps({"a" * 10_000: 1, "mint": "x" * 10_000}).encode(),
        json.dumps({"n": 1}).replace("1", "1e999999999").encode(),
        b"[" * 100_000 + b"]" * 100_000,
        json.dumps({f"k{i}": "v" * 500 for i in range(500)}).encode(),
        json.dumps({"apiKey": "secret-value", "Authorization": "Bearer t", "mint": "m"}).encode(),
    ],
)
def test_samples_are_bounded_flat_and_never_hold_credentials(frame):
    sample = project(frame)
    text = json.dumps(sample, default=str)
    assert len(text.encode()) <= MAX_SAMPLE_BYTES + 64
    assert "secret-value" not in text and "Bearer t" not in text
    assert all(not isinstance(value, dict | list) for value in sample.values())
    assert all(len(str(value)) <= MAX_FIELD_CHARS + 1 for value in sample.values())


def test_the_sampler_keeps_a_bounded_number_per_class_and_ignores_others():
    sampler = DiagnosticSampler()
    kept = [sampler.offer("foreign_pool", '{"pool":"x"}', NOW) for _ in range(25)]
    assert sum(kept) == MAX_SAMPLES_PER_CLASS
    assert sampler.summary()["dropped_by_class"] == {"foreign_pool": 25 - MAX_SAMPLES_PER_CLASS}
    assert not sampler.offer("not_a_class", "{}", NOW)
    big = DiagnosticSampler()
    for index in range(2_000):
        big.offer(
            "unknown_message" if index % 2 else "frame_not_json", json.dumps({"v": "z" * 9}), NOW
        )
    assert big.total_bytes <= 128 * 1024


# --- G: expected, reserved and billed credits ------------------------------------------


def test_reserved_credits_stay_conservative_and_billed_needs_provider_evidence():
    assert HELIUS_RESERVED_CREDITS["getTransaction"] == 10  # a reservation, not a bill
    assert (HELIUS_DAILY_CREDITS, HELIUS_MONTHLY_CREDITS) == (20_000, 600_000)  # unchanged
    by_method = dict(LIVE02_HELIUS_BILLING.by_method)
    assert sum(by_method.values()) == LIVE02_HELIUS_BILLING.requests == 359
    assert LIVE02_HELIUS_BILLING.billed_credits == 359
    reserved = sum(HELIUS_RESERVED_CREDITS[name] * calls for name, calls in by_method.items())
    assert reserved == LIVE02_HELIUS_BILLING.reserved_credits == 377
    assert expected_credits(by_method) == (359, "PROVIDER_CONFIRMED")
    # A method whose cost the documents disagree on stays unknown, never 1.
    assert expected_credits({"getSignaturesForAddress": 3})[0] is None
    run = credit_report("HELIUS_FREE", "RUN", "RH_SOLANA_LIVE_OBSERVATION_02", 377, by_method)
    assert (run["expected"], run["reserved"], run["billed"]) == (359, 377, 359)
    assert run["billed_basis"] == "PROVIDER_CONFIRMED"
    day = credit_report("HELIUS_FREE", "DAY", "2026-12-06", 377, by_method)
    assert day["billed"] is None and day["billed_basis"] == "NOT_CONFIRMED_BY_PROVIDER"
    other = credit_report("HELIUS_FREE", "RUN", "FIXTURE-x", 10, {"getTransaction": 1})
    assert other["billed"] is None and other["expected"] == 1


# --- J: the approved window --------------------------------------------------------


async def test_no_request_is_sent_once_the_window_is_closed():
    closed = False
    http = ScriptedHttp([1, 2])
    rpc = RpcClient(http, "https://x.invalid", Budget(BudgetLimits()), closed=lambda: closed)
    assert await rpc.call("getSlot", []) == 1
    closed = True
    with pytest.raises(ProviderWindowClosed):
        await rpc.call("getSlot", [])
    assert len(http.requests) == 1 and rpc.refused_after_close == 1 and rpc.in_flight == 0


async def test_no_connection_or_subscription_after_the_window():
    from src.solana.live.pumpportal_fixture import PumpPortalFixturePort

    scenario = build_scenario(datetime.now(UTC), speed=4)
    ws = PumpPortalFixturePort(scenario)

    async def on_frame(*_: object) -> None:
        raise AssertionError("no frame may arrive after the window")

    subscriber = PumpPortalSubscriber(
        ws, PUMPPORTAL_URL, Budget(BudgetLimits()), on_frame=on_frame, closed=lambda: True
    )
    await asyncio.wait_for(subscriber.run(asyncio.Event(), on_frame, on_frame), 5)
    assert ws.connections == 0 and subscriber.subscriptions_sent == 0


async def test_the_run_stops_requests_at_the_window_and_measures_the_local_drain(
    live_sessions,
):
    observer, *_ = _combined(live_sessions, duration=6.0)
    result = await observer.run(asyncio.Event())
    window = result.stats["window"]
    assert result.stop_reason == "DURATION_REACHED"
    assert window["helius_requests_after_window"] == 0
    assert window["last_helius_request_at"] <= window["window_end_at"]
    assert window["socket_closed_at"] is not None
    assert window["stopped_at"] >= window["window_end_at"]
    assert 0 <= window["local_drain_seconds"] <= LOCAL_DRAIN_LIMIT_SECONDS
    assert window["final_pass_seconds"] is not None
    assert window["approved_seconds"] == 6.0
    # The run's own deadlines (src.solana.live.deadlines), on the real clock.
    assert window["provider_deadline_at"] == window["window_end_at"]
    assert datetime.fromisoformat(window["drain_deadline_at"]) == datetime.fromisoformat(
        window["window_end_at"]
    ) + timedelta(seconds=LOCAL_DRAIN_LIMIT_SECONDS)
    assert window["stopped_at"] <= window["drain_deadline_at"]
    assert window["drain_within_deadline"] is True


# --- persistence, cockpit and replay ------------------------------------------------


class _MayhemHelius(HeliusFixturePort):
    """The second launch is a mayhem curve with an adjusted virtual quote."""

    def _account(self, address):
        second = self.scenario.launches[1]
        if address == second.curve and self._visible(second):
            return curve_account(
                second,
                complete=False,
                overrides={"is_mayhem_mode": 1, "virtual_quote_reserves": 9 * SOL},
            )
        return super()._account(address)


async def test_a_run_stores_quality_samples_and_schema_findings(live_sessions):
    observer, scenario, *_ = _combined(live_sessions, helius=_MayhemHelius)
    result = await observer.run(asyncio.Event())
    assert result.stats["provider_schema"]["findings"]
    assert result.stats["diagnostic_samples"]["kept_by_class"]["foreign_pool"] == 1
    async with live_sessions() as session:
        modes = {
            row.launch_id: row.launch_mode for row in await session.execute(select(launch_quality))
        }
        samples = (await session.execute(select(diagnostic_samples))).all()
        snapshots = (await session.execute(select(account_snapshots))).all()
    assert "MAYHEM" in modes.values() and "STANDARD" in modes.values()
    assert {row.event_class for row in samples} >= {"foreign_pool", "unexpected_tx_type"}
    assert all(row.sample_bytes <= MAX_SAMPLE_BYTES for row in samples)
    assert snapshots  # evidence rows untouched next to the quality rows
    stored = await diagnostics_store.stored(live_sessions)
    assert stored["findings"].get(Finding.FIELD_SET)

    views = Views(live_sessions)
    now = datetime.now(UTC)
    listing = await views.launches(now=now, mode="MAYHEM")
    assert listing["items"] and all(row["launch_mode"] == "MAYHEM" for row in listing["items"])
    item = listing["items"][0]
    assert item["price_quality"] == "VIRTUAL_ADJUSTED"
    assert item["liquidity"]["basis"].startswith("REAL_QUOTE_RESERVES")
    status = await views.status(now=now)
    assert status["data_quality"]["launches"]
    rejected = status["rejected_events"]
    assert rejected["by_class"]["foreign_pool"] == 1 and rejected["samples"]["available"]
    outcomes = await views.outcomes(now=now, window_seconds=300)
    assert all(entry["comparable"] for entry in outcomes["ranking"])
    helius = [
        row
        for row in status["providers"]["budgets"]
        if row["provider"] == "HELIUS_FREE" and row["period"] == "RUN"
    ]
    assert helius[0]["credits"]["billed"] is None  # a fixture run is never "billed"

    report = await replay_report(live_sessions, now=now, store=True)
    assert report["stored"]["launches"] == report["before"]["launches"]
    assert report["after"]["launch_quality"]
    async with live_sessions() as session:
        assert (await session.execute(select(outcome_quality))).first() is not None


async def test_the_cockpit_reads_a_schema_v2_recording_with_quality_but_no_samples(
    live_sessions,
):
    observer, *_ = _combined(live_sessions, duration=6.0)
    await observer.run(asyncio.Event())
    views = Views(live_sessions, schema_version=2)
    status = await views.status(now=datetime.now(UTC))
    assert status["data_quality"]["available"] is True
    assert status["rejected_events"]["samples"]["available"] is False
    rows = (await views.launches(now=datetime.now(UTC)))["items"]
    assert all(row["launch_mode"] in {"STANDARD", "MAYHEM", "UNKNOWN"} for row in rows)
    v1 = await Views(live_sessions, schema_version=1).launches(now=datetime.now(UTC))
    assert all(
        row["data_quality"]["mode_basis"] == "SCHEMA_V1_NO_ACCOUNT_READS" for row in v1["items"]
    )
    with pytest.raises(ValueError):
        await views.launches(now=datetime.now(UTC), mode="FRAUD")


async def test_migrating_a_v2_recording_to_v3_only_adds_tables(tmp_path):
    from sqlalchemy import func, inspect
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.solana.discovery.sql import SCHEMA, _launch_values, launches
    from src.solana.persistence import MIGRATIONS, migrate, schema_version
    from tests.solana.conftest import _no_isolation_check

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'v2.db'}",
        execution_options={"schema_translate_map": {SCHEMA: None}},
    )
    try:
        async with engine.begin() as connection:
            await migrate(connection, MIGRATIONS[:2], before=_no_isolation_check)
            await connection.execute(launches.insert().values(**_launch_values(_point_record("a"))))
            before = set(await connection.run_sync(lambda sync: inspect(sync).get_table_names()))
        async with engine.begin() as connection:
            # Version 3 is the newest a recording is ever migrated to (4 is fresh-only).
            assert await migrate(connection, MIGRATIONS[:3], before=_no_isolation_check) == 3
            assert await schema_version(connection) == 3
            after = set(await connection.run_sync(lambda sync: inspect(sync).get_table_names()))
            kept = (await connection.execute(select(func.count()).select_from(launches))).scalar()
        assert before < after  # additive: nothing dropped or renamed
        assert after - before == {
            "solana_launch_quality",
            "solana_outcome_quality",
            "solana_diagnostic_samples",
            "solana_provider_schema_findings",
        }
        assert kept == 1
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        report = await replay_report(sessions, now=NOW, store=True)
        assert report["after"]["launch_quality"]  # a launch without reads: UNKNOWN, not dropped
        assert report["before"]["launches"] == 1
    finally:
        await engine.dispose()


# --- security review follow-ups ------------------------------------------------------


async def test_a_window_closing_during_the_charge_sends_nothing():
    closed = False

    async def charge(method: str) -> None:
        nonlocal closed
        closed = True  # the window ends while the ledger is written

    http = ScriptedHttp([1])
    rpc = RpcClient(
        http, "https://x.invalid", Budget(BudgetLimits()), charge=charge, closed=lambda: closed
    )
    with pytest.raises(ProviderWindowClosed):
        await rpc.call("getSlot", [])
    assert http.requests == []


async def test_no_connection_when_the_window_closes_during_the_connect_charge():
    from src.solana.live.pumpportal_fixture import PumpPortalFixturePort

    ws = PumpPortalFixturePort(build_scenario(datetime.now(UTC), speed=4))
    closed = False

    async def on_connect(reconnect: bool) -> None:
        nonlocal closed
        closed = True

    async def on_frame(*_: object) -> None:
        raise AssertionError("no frame")

    subscriber = PumpPortalSubscriber(
        ws,
        PUMPPORTAL_URL,
        Budget(BudgetLimits()),
        on_frame=on_frame,
        on_connect=on_connect,
        closed=lambda: closed,
    )
    await asyncio.wait_for(subscriber.run(asyncio.Event(), on_frame, on_frame), 5)
    assert ws.connections == 0


async def test_a_failing_diagnostics_flush_never_blocks_the_stop_record(live_sessions, monkeypatch):
    async def broken(*_: object, **__: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(diagnostics_store, "flush", broken)
    observer, *_ = _combined(live_sessions, duration=4.0)
    result = await observer.run(asyncio.Event())
    assert result.stop_reason == "DURATION_REACHED"
    assert result.stats["diagnostic_samples"]["flush_errors"]["RuntimeError"] >= 1
    runs = (
        await __import__("src.solana.live.state", fromlist=["ObserverState"])
        .ObserverState(live_sessions)
        .runs(limit=1)
    )
    assert runs[0].stopped_at is not None


def test_a_frame_with_thousands_of_keys_is_observed_in_bounded_work():
    import time

    message = {"txType": "create", **{f"k{i}": i for i in range(20_000)}}
    started = time.perf_counter()
    found = schema_observations(message)
    tracker = SchemaTracker()
    for _ in range(50):
        for item in found:
            tracker.observe(item, NOW)
    assert len(found) <= 40 + 5
    assert (Finding.UNKNOWN_FIELD, OTHER) in tracker.counts
    assert time.perf_counter() - started < 1.0


def test_credential_keys_are_redacted_and_curve_fields_kept():
    sample = project(
        json.dumps(
            {
                "accessToken": "a1",
                "jwt": "j1",
                "seedPhrase": "s1",
                "vTokensInBondingCurve": 5,
                "name": "x‮y​z",
            }
        )
    )
    assert sample["accessToken"] == sample["jwt"] == sample["seedPhrase"] == "<redacted>"
    assert sample["vTokensInBondingCurve"] == "5"
    assert sample["name"] == "x?y?z"


async def test_stored_diagnostics_are_read_with_bounded_queries(live_sessions):
    from src.solana.live.diagnostics import SAMPLED_CLASSES

    sampler = DiagnosticSampler()
    for event in sorted(SAMPLED_CLASSES):
        for index in range(MAX_SAMPLES_PER_CLASS):
            sampler.offer(event, json.dumps({"i": index}), NOW + timedelta(seconds=index))
    kept = len(sampler.pending)
    await diagnostics_store.flush(
        live_sessions, uuid4(), "PUMPPORTAL_FREE", SchemaTracker(), sampler
    )
    stored = await diagnostics_store.stored(live_sessions)
    assert len(stored["samples"]) == diagnostics_store.LATEST_SAMPLES < kept
    assert sum(stored["samples_by_class"].values()) == kept


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({}, "not set"),
        (
            {"SOLANA_REPLAY_DATABASE_URL": "postgresql+asyncpg://u@/solana_discovery_live02"},
            "copy",
        ),
        (
            {
                "SOLANA_REPLAY_DATABASE_URL": "postgresql+asyncpg://u@/solana_live_replay",
                "SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@/solana_live_replay",
            },
            "observer's own",
        ),
    ],
)
def test_quality_replay_refuses_anything_but_a_marked_copy(environ, message, capsys):
    import sys

    from src.solana.live.run import main

    sys.modules.pop("src.solana.live.net", None)
    assert main(["quality-replay"], environ) == 2
    assert message in capsys.readouterr().err
    assert "src.solana.live.net" not in sys.modules


def test_the_replay_url_accepts_a_marked_copy_only():
    from src.solana.live.run import replay_url

    copy = "postgresql+asyncpg://u@/solana_discovery_live02_replay?host=/tmp/x"
    assert replay_url({"SOLANA_REPLAY_DATABASE_URL": copy}) == copy


async def test_a_failed_diagnostics_write_keeps_samples_and_findings(live_sessions, monkeypatch):
    sampler, tracker = DiagnosticSampler(), SchemaTracker()
    sampler.offer("foreign_pool", '{"pool":"x"}', NOW)
    tracker.observe(Observation(Finding.UNKNOWN_FIELD, "newField"), NOW)

    async def broken(*_: object) -> None:
        raise RuntimeError("write failed")

    monkeypatch.setattr(diagnostics_store, "_write", broken)
    with pytest.raises(RuntimeError):
        await diagnostics_store.flush(live_sessions, uuid4(), "PUMPPORTAL_FREE", tracker, sampler)
    assert len(sampler.pending) == 1 and tracker.dirty == {(Finding.UNKNOWN_FIELD, "newField")}
    monkeypatch.undo()
    written = await diagnostics_store.flush(
        live_sessions, uuid4(), "PUMPPORTAL_FREE", tracker, sampler
    )
    assert written == {"samples": 1, "findings": 1}
    stored = await diagnostics_store.stored(live_sessions)
    assert stored["findings"]["UNKNOWN_FIELD"] == {"newField": 1}
    assert stored["findings_truncated"] is False


def test_invisible_separators_are_replaced_in_samples():
    sample = project(json.dumps({"name": "a b⁠c؜d᠎e"}))
    assert sample["name"] == "a?b?c?d?e"
