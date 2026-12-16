"""RH-TRADE-FLOW-RECOVERY-01: transaction versions, trade selection, window classes.

Everything here is SYNTHETIC (no provider, no network). PILOT03 captured 9
trades, 8 of them the creator's first buy (the catch-up window fetched the
oldest signature, the creation), and 14 of 27 `getTransaction` answers were
-32015 (a transaction version newer than the request's
`maxSupportedTransactionVersion: 0`). These tests pin what the fix does and
what it does not do: no version is opened beyond what the decoder reads, a
refused version is named when the provider names it and UNKNOWN otherwise,
the creation is fetched only when every signature of the page is, and a
window says what it observed (complete, partial, net zero, verified
inactivity) without ever turning missing trades into inactivity.
"""

import asyncio
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from src.offline import market
from src.offline.pointintime import Index, KnowledgeMode
from src.solana.discovery.sql import launches
from src.solana.evidence import schema_v4
from src.solana.intelligence.export import _window_reason
from src.solana.live.budget import Budget, BudgetLimits
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import HELIUS_RESERVED_CREDITS, PeriodLimits, Provider
from src.solana.live.depth import (
    DECODABLE_TRANSACTION_VERSIONS,
    OBSERVATION_COMPLETE,
    OBSERVATION_NET_ZERO,
    OBSERVATION_NO_ACTIVITY,
    OBSERVATION_PARTIAL,
    RUNNER_VERSION_V3,
    RUNNER_VERSION_V4,
    TRADE_SELECTION_MARKET_FIRST,
    TRADE_SELECTION_OLDEST_FIRST,
    DepthConfig,
    DepthRefused,
    SignatureInfo,
    choose_signatures,
    curve_variant_of,
    spread,
    trade_mix,
    trades_from_transaction,
    window_observation,
)
from src.solana.live.depth_fixture import DepthHeliusFixturePort, trade_event, trades_of
from src.solana.live.fixture import key
from src.solana.live.load_fixture import REFUSED_V1_MESSAGE, LoadHeliusFixturePort
from src.solana.live.pilot import PilotOutput
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import PumpPortalFixturePort, build_scenario
from src.solana.live.rpc import HttpReply, RpcClient, RpcError, refused_version
from src.solana.live.run import (
    DISCOVERY_APPROVALS,
    FIXTURE_PILOT03_DEPTH,
    FIXTURE_PILOT03_LADDER,
    FIXTURE_PILOT03_OPTIONS,
    FIXTURE_PILOT04_DEPTH,
    LIVE04,
    PILOT01_CAPS,
    PILOT03,
    PILOT04,
    Refused,
    approve_discovery,
    limits_digest,
    limits_document,
)
from src.solana.persistence import MIGRATIONS
from src.solana.programs import PUMP_FUN_PROGRAM
from src.solana.wallets.simulated import synthetic_signature
from tests.offline import builder as b
from tests.solana.fixture_builder import get_transaction
from tests.solana.live_support import START, ManualClock, ScriptedHttp, SimulatedClock

RECEIVED = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


def _trade_tx() -> tuple[dict[str, Any], Any, Any]:
    scenario = build_scenario(datetime(2026, 12, 16, tzinfo=UTC))
    launch = scenario.launches[0]
    port = DepthHeliusFixturePort(scenario, PumpPortalFixturePort(scenario))
    trade = trades_of(launch)[0]
    return port._trade_transaction(trade, launch), launch, trade


# --- 1. transaction versions ---------------------------------------------------------------


def test_the_refused_version_is_the_integer_the_message_names_or_unknown():
    assert refused_version({"code": -32015, "message": REFUSED_V1_MESSAGE}) == 1
    assert refused_version({"code": -32015, "message": "Transaction version (0) is not"}) == 0
    # Not named, not a message, not an object, or not a plausible version: UNKNOWN.
    for error in (
        {"code": -32015},
        {"code": -32015, "message": "Transaction version unsupported"},
        {"code": -32015, "message": 7},
        {"code": -32015, "message": "Transaction version (1234) is not supported"},
        "Transaction version (1)",
        None,
    ):
        assert refused_version(error) is None


async def test_32015_keeps_the_named_version_and_nothing_of_the_provider_text():
    clock = ManualClock()
    answer = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32015, "message": REFUSED_V1_MESSAGE}}
    http = ScriptedHttp([HttpReply(200, json.dumps(answer).encode())])
    rpc = RpcClient(
        http,
        "https://x.invalid",
        Budget(BudgetLimits()),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    with pytest.raises(RpcError) as raised:
        await rpc.get_transaction(synthetic_signature("v1"), commitment="confirmed")
    assert raised.value.code == "RPC_-32015" and raised.value.refused_version == 1
    assert not raised.value.fatal
    assert "requesting client" not in str(raised.value)  # the code only, never the text
    # The request declared version 0 and nothing else; it is never asked again.
    [body] = http.requests
    assert body["params"][1]["maxSupportedTransactionVersion"] == 0


async def test_another_rpc_error_names_no_version():
    clock = ManualClock()
    answer = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32009, "message": "Slot skipped"}}
    http = ScriptedHttp([HttpReply(200, json.dumps(answer).encode())])
    rpc = RpcClient(
        http,
        "https://x.invalid",
        Budget(BudgetLimits()),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    with pytest.raises(RpcError) as raised:
        await rpc.get_transaction(synthetic_signature("skip"), commitment="confirmed")
    assert raised.value.code == "RPC_-32009" and raised.value.refused_version is None


def test_legacy_and_version_0_decode_alike_and_say_which_they_were():
    tx, launch, trade = _trade_tx()
    legacy, notes_legacy = trades_from_transaction(
        tx, mint=launch.mint, received_at=RECEIVED, is_fixture=True
    )
    zero, notes_zero = trades_from_transaction(
        {**tx, "version": 0}, mint=launch.mint, received_at=RECEIVED, is_fixture=True
    )
    absent = {k: v for k, v in tx.items() if k != "version"}
    implicit, notes_implicit = trades_from_transaction(
        absent, mint=launch.mint, received_at=RECEIVED, is_fixture=True
    )
    assert [(e.side, e.base_raw, e.quote_raw) for e in legacy] == [
        (e.side, e.base_raw, e.quote_raw) for e in zero
    ]
    assert legacy[0].base_raw == trade.tokens
    assert notes_legacy["TX_VERSION_LEGACY"] == 1 and notes_zero["TX_VERSION_0"] == 1
    # A `json` answer without the field is a legacy transaction (the RPC's own rule).
    assert notes_implicit["TX_VERSION_LEGACY"] == 1 and len(implicit) == 1
    assert DECODABLE_TRANSACTION_VERSIONS == ("legacy", 0)


@pytest.mark.parametrize("version", [1, 2, 127, "0", "1", 0.0, True, False, None, [0], {"v": 0}])
def test_an_answer_in_any_other_version_is_labelled_and_never_decoded(version):
    tx, launch, _ = _trade_tx()
    events, notes = trades_from_transaction(
        {**tx, "version": version}, mint=launch.mint, received_at=RECEIVED, is_fixture=True
    )
    assert events == []
    assert notes == Counter({"UNSUPPORTED_VERSION_IN_ANSWER": 1})


def test_a_version_0_trade_through_lookup_tables_and_inner_instructions_is_decoded():
    """The event's program and event authority travel as v0 lookup-table addresses;
    the event is read from the self-CPI (inner instruction) and from the log, once."""
    _, launch, trade = _trade_tx()
    payload = trade_event(trade, launch, int(RECEIVED.timestamp()))
    for log_carrier, cpi_carrier in ((False, True), (True, False), (True, True)):
        tx = get_transaction(
            f"alt-{log_carrier}-{cpi_carrier}",
            slot=5,
            block_time=RECEIVED,
            program=PUMP_FUN_PROGRAM,
            outer_data=b"\x01" * 8,
            outer_accounts=[launch.mint, launch.curve],
            payloads=[payload],
            log_carrier=log_carrier,
            cpi_carrier=cpi_carrier,
        )
        tx["version"] = 0
        assert tx["meta"]["loadedAddresses"]["readonly"], "keys resolved through the table"
        events, notes = trades_from_transaction(
            tx, mint=launch.mint, received_at=RECEIVED, is_fixture=True
        )
        assert len(events) == 1 and notes["TX_VERSION_0"] == 1
        assert events[0].base_raw == trade.tokens and events[0].quote_raw == trade.sol
        assert notes["CARRIER_ECHO"] == int(log_carrier and cpi_carrier)


def test_token_and_sol_balances_are_not_an_input_of_the_trade_decoder():
    tx, launch, _ = _trade_tx()
    base, _ = trades_from_transaction(tx, mint=launch.mint, received_at=RECEIVED, is_fixture=True)
    stripped = json.loads(json.dumps(tx))
    for name in ("preBalances", "postBalances", "preTokenBalances", "postTokenBalances"):
        stripped["meta"].pop(name, None)
    again, _ = trades_from_transaction(
        stripped, mint=launch.mint, received_at=RECEIVED, is_fixture=True
    )
    assert again == base  # the TradeEvent carries amounts and reserves itself


# --- 2. selection ----------------------------------------------------------------------------


def _page(count: int) -> list[SignatureInfo]:
    """A newest-first page; slot 100 - count + 1 (the oldest) is the creation."""
    return [
        SignatureInfo(synthetic_signature(f"p{index}"), 100 - index, False, None)
        for index in range(count)
    ]


def test_oldest_first_is_exactly_the_earlier_spread():
    page = _page(10)
    for count in (0, 1, 3, 10, 50):
        for catch_up in (True, False):
            chosen, left = choose_signatures(
                page,
                count,
                rule=TRADE_SELECTION_OLDEST_FIRST,
                catch_up=catch_up,
                creation=page[-1].signature,
            )
            assert chosen == spread(page, count, oldest_first=catch_up) and left is False


def test_market_first_leaves_the_creation_out_when_the_budget_cannot_read_everything():
    page = _page(10)
    creation = page[-1].signature
    one, left = choose_signatures(
        page, 1, rule=TRADE_SELECTION_MARKET_FIRST, catch_up=True, creation=creation
    )
    assert [item.slot for item in one] == [100] and left  # the newest market transaction
    three, left = choose_signatures(
        page, 3, rule=TRADE_SELECTION_MARKET_FIRST, catch_up=True, creation=creation
    )
    assert creation not in {item.signature for item in three} and left
    assert three[-1].slot == 100 and three[0].slot == 92  # spread: oldest market .. newest
    assert [item.slot for item in three] == sorted(item.slot for item in three)  # chain order


def test_market_first_reads_the_creation_when_it_reads_the_whole_page():
    page = _page(4)
    chosen, left = choose_signatures(
        page, 4, rule=TRADE_SELECTION_MARKET_FIRST, catch_up=True, creation=page[-1].signature
    )
    assert [item.slot for item in chosen] == [97, 98, 99, 100] and not left
    assert choose_signatures(
        page, 0, rule=TRADE_SELECTION_MARKET_FIRST, catch_up=True, creation=None
    ) == ([], False)


def test_market_first_without_the_creation_in_the_page_spreads_as_before():
    page = _page(10)
    chosen, left = choose_signatures(
        page, 3, rule=TRADE_SELECTION_MARKET_FIRST, catch_up=False, creation="elsewhere"
    )
    assert chosen == spread(page, 3, oldest_first=False) and not left


def test_an_unknown_selection_rule_is_refused():
    with pytest.raises(ValueError):
        choose_signatures(_page(3), 1, rule="newest-only", catch_up=True, creation=None)
    with pytest.raises(DepthRefused):
        DepthConfig(trade_selection="newest-only")
    with pytest.raises(DepthRefused, match="late plan"):
        DepthConfig(trade_selection=TRADE_SELECTION_MARKET_FIRST)


def test_trades_are_split_into_creator_first_buy_creator_and_market():
    tx, launch, trade = _trade_tx()
    events, _ = trades_from_transaction(tx, mint=launch.mint, received_at=RECEIVED, is_fixture=True)
    [event] = events
    assert trade_mix(events, creation=event.signature, creator=None) == {"CREATOR_FIRST_BUY": 1}
    assert trade_mix(events, creation="other", creator=event.trader) == {"CREATOR_BUY": 1}
    assert trade_mix(events, creation="other", creator="someone") == {"MARKET_BUY": 1}
    sell = replace(event, side="SELL")
    assert trade_mix([sell], creation=None, creator=None) == {"MARKET_SELL": 1}


def test_the_curve_variant_comes_from_our_decoded_read_only():
    assert curve_variant_of({"status": "DECODED", "is_mayhem_mode": True}) == "MAYHEM"
    assert curve_variant_of({"status": "DECODED", "is_mayhem_mode": False}) == "STANDARD"
    assert curve_variant_of({"status": "PROVIDER_ERROR", "is_mayhem_mode": True}) == "UNKNOWN"
    assert curve_variant_of({"status": "DECODED"}) == "UNKNOWN"
    assert curve_variant_of(None) == "UNKNOWN"


# --- 3. data quality -------------------------------------------------------------------------


def test_a_window_says_what_it_observed():
    assert window_observation(complete=True, successful=4) == OBSERVATION_COMPLETE
    assert window_observation(complete=True, successful=0) == OBSERVATION_NO_ACTIVITY
    assert window_observation(complete=False, successful=4) == OBSERVATION_PARTIAL
    assert window_observation(complete=False, successful=0) == OBSERVATION_PARTIAL


def test_a_version_gap_is_partial_coverage_never_inactivity():
    window = {"metrics": {"incomplete_reasons": ["GAP_UNSUPPORTED_VERSION"]}}
    assert _window_reason(window) == "UNSUPPORTED_VERSION"
    assert market.GAP_CLASS["UNSUPPORTED_VERSION"] == market.SAMPLED

    def coverage(observations: list[dict[str, Any]]) -> dict[str, Any]:
        bundle = b.bundle([b.launch("V", observations=[b.claim(), *observations])])
        view = Index(bundle).view(bundle.launches[0], bundle.exported_at, KnowledgeMode.STRICT)
        return market.coverage(view)

    gap = b.observation(
        "TRADE_COVERAGE_GAP",
        200,
        status="UNSUPPORTED_VERSION",
        basis="DERIVED",
        start=b.at(-10),
        end=b.at(190),
    )
    assert coverage([gap])["status"] == market.FLOW_PARTIAL
    quiet = {**gap, "status": "CURVE_UNCHANGED_NOT_READ"}
    assert coverage([quiet])["status"] == market.FLOW_NET_ONLY
    complete = b.observation(
        "TRADE_COVERAGE",
        200,
        status="COVERED",
        basis="DERIVED",
        start=b.at(-10),
        end=b.at(190),
        window_start=b.at(-10),
    )
    assert coverage([complete])["status"] == market.FLOW_COMPLETE
    missing = coverage([])
    assert missing["status"] == market.FLOW_NOT_CAPTURED
    assert "never zero" in missing["note"]


# --- PILOT04: PILOT03's limits, consumed after its one run ------------------------------------


def test_pilot04_changes_only_the_trade_selection_and_version():
    assert PILOT04.depth is not None and PILOT03.depth is not None
    # RH-TRANSACTION-VERSION-RECOVERY-01: the trade windows also ask for version 1.
    assert PILOT04.depth == replace(
        PILOT03.depth, trade_selection=TRADE_SELECTION_MARKET_FIRST, max_transaction_version=1
    )
    assert PILOT03.depth.max_transaction_version == 0
    assert PILOT04.depth.runner == RUNNER_VERSION_V4 and PILOT03.depth.runner == RUNNER_VERSION_V3
    same = {"key", "database", "depth", "order"}
    for name in PILOT03.__dataclass_fields__:
        if name not in same:
            assert getattr(PILOT04, name) == getattr(PILOT03, name), name
    ours, theirs = limits_document(PILOT04), limits_document(PILOT03)
    assert ours["depth"] == theirs["depth"] | {
        "runner": RUNNER_VERSION_V4,
        "trade_selection": TRADE_SELECTION_MARKET_FIRST,
        "max_transaction_version": 1,
    }
    assert limits_digest(PILOT04) != limits_digest(PILOT03)
    assert dict(DISCOVERY_APPROVALS) == {}
    # getTransaction stays reserved at 10 credits; the budget rules are PILOT03's.
    assert HELIUS_RESERVED_CREDITS["getTransaction"] == 10
    assert PILOT04.run_limits == PILOT03.run_limits and PILOT04.ladder == PILOT03.ladder


def _observer(
    sessions: Any, clock: SimulatedClock, out: Path, depth: DepthConfig, http: Any, ws: Any
) -> CombinedObserver:
    return CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key="FIXTURE-TRADE-FLOW-RECOVERY",
            duration_seconds=260,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=2_000, requests=1_500),
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=1_000),
            },
            pass_seconds=5,
            heartbeat_seconds=1,
            min_reconnect_seconds=0.5,
            run_scope=True,
            allowed_methods=LIVE04.allowed_methods,
            helius_attempts_per_second=5,
            helius_credit_rate=(2_000, 300.0),
            stop_on_helius_exhausted=True,
            stop_on_rate_limited=True,
            single_run=True,
            depth=depth,
            ladder=FIXTURE_PILOT03_LADDER,
            caps=PILOT01_CAPS,
            **replace(FIXTURE_PILOT03_OPTIONS, snapshot_seconds=30).combined(),
        ),
        sessions=clock.track(sessions),
        pilot=PilotOutput.create(out),
        schema=len(MIGRATIONS),
        ws_port=ws,
        ws_url=PUMPPORTAL_URL,
        http_port=http,
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


async def _rows(sessions: Any, table: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(select(table))).mappings())


@pytest.mark.parametrize("max_version", [1, 0])
async def test_pilot04_rules_fetch_market_trades_and_label_every_version_gap(
    live_sessions, tmp_path, max_version
):
    clock = SimulatedClock()
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = LoadHeliusFixturePort(scenario, ws, creation_trade=True, refused_share=0.5)
    parent = tmp_path / "pilots"
    parent.mkdir(mode=0o700)
    # PILOT04 asks for version 1; the same runner at version 0 still labels the gaps.
    depth = replace(FIXTURE_PILOT04_DEPTH, max_transaction_version=max_version)
    assert FIXTURE_PILOT04_DEPTH.max_transaction_version == 1
    run = _observer(live_sessions, clock, parent / "run", depth, http, ws)
    result = await asyncio.wait_for(run.run(asyncio.Event()), 240)
    assert result.stop_reason == "DURATION_REACHED"
    assert run.depth is not None and run.depth.report.runner == RUNNER_VERSION_V4

    windows = await _rows(live_sessions, schema_v4.trade_windows)
    trades = await _rows(live_sessions, schema_v4.trade_observations)
    rows = {row["id"]: row for row in await _rows(live_sessions, launches)}
    assert windows and trades
    read = [w for w in windows if not (w["metrics"] or {}).get("curve_unchanged")]
    for window in windows:
        metrics = window["metrics"]
        assert metrics["observation"] in {
            OBSERVATION_COMPLETE,
            OBSERVATION_NO_ACTIVITY,
            OBSERVATION_PARTIAL,
            OBSERVATION_NET_ZERO,
        }
        assert (metrics["observation"] == OBSERVATION_NET_ZERO) == bool(
            metrics.get("curve_unchanged")
        )
        assert window["complete"] == (
            metrics["observation"] in {OBSERVATION_COMPLETE, OBSERVATION_NO_ACTIVITY}
        )
    for window in read:
        selection = window["metrics"]["selection"]
        assert selection["rule"] == TRADE_SELECTION_MARKET_FIRST
        # The creation is read only when the whole page was read.
        if (
            selection["creation_in_page"]
            and selection["chosen"] < window["metrics"]["signatures"]["successful_new"]
        ):
            assert selection["creation_left_out"]
    creations = {row["first_signature"] for row in rows.values()}
    by_window_reads = Counter(
        w["metrics"]["selection"]["creation_left_out"] for w in read if "selection" in w["metrics"]
    )
    fetched_creations = [row for row in trades if row["signature"] in creations]
    assert len(fetched_creations) <= by_window_reads[False]

    refused, decoded = Counter(), Counter()
    for window in read:
        versions = window["metrics"]["versions"]
        refused.update(versions["refused"])
        decoded.update(versions["decoded"])
        assert versions["decodable"] == ["legacy", "0", "1"][: max_version + 2]
        if versions["refused"]:
            assert not window["complete"]
            assert "GAP_UNSUPPORTED_VERSION" in window["metrics"]["incomplete_reasons"]
    if max_version == 1:
        # Version-1 transactions are asked for, served and decoded: no version gap.
        assert http.served_v1 and not http.refused and not refused
        assert decoded["1"] == len(http.served_v1)
        assert set(http.served_v1) & {row["signature"] for row in trades}
        assert run.depth.report.trade_decode["TX_VERSION_1"] == len(http.served_v1)
    else:
        # Every refused transaction is labelled with the version it named; none decoded.
        assert refused == Counter({"1": len(http.refused)}) and http.refused
        assert not http.served_v1 and "1" not in decoded
        assert not {row["signature"] for row in trades} & set(http.refused)
        assert run.depth.report.trade_decode["REFUSED_VERSION_1"] == len(http.refused)
    # The budget: within the pace and PILOT03's caps.
    assert run.budget is not None
    assert run.helius_reserved <= run.budget.paced(clock.wall()) <= 2_000


async def test_the_same_stream_under_pilot03_rules_reads_the_creation_first(
    live_sessions, tmp_path
):
    clock = SimulatedClock()
    scenario = build_scenario(clock.start)
    ws = PumpPortalFixturePort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = LoadHeliusFixturePort(scenario, ws, creation_trade=True)
    parent = tmp_path / "pilots"
    parent.mkdir(mode=0o700)
    run = _observer(live_sessions, clock, parent / "run", FIXTURE_PILOT03_DEPTH, http, ws)
    await asyncio.wait_for(run.run(asyncio.Event()), 240)
    rows = {row["id"]: row for row in await _rows(live_sessions, launches)}
    trades = await _rows(live_sessions, schema_v4.trade_observations)
    windows = await _rows(live_sessions, schema_v4.trade_windows)
    catch_up = [
        w
        for w in windows
        if not w["metrics"].get("curve_unchanged") and w["metrics"]["selection"]["catch_up"]
    ]
    # oldest-first-v1: every catch-up whose page held the creation read it (PILOT03's finding).
    for window in catch_up:
        if window["metrics"]["selection"]["creation_in_page"]:
            assert not window["metrics"]["selection"]["creation_left_out"]
    first_buys = [t for t in trades if t["signature"] == rows[t["launch_id"]]["first_signature"]]
    assert first_buys and all(t["trader"] == rows[t["launch_id"]]["creator"] for t in first_buys)


def test_the_fixture_creator_buy_is_a_real_decoder_input():
    scenario = build_scenario(START)
    launch = scenario.launches[0]
    http = LoadHeliusFixturePort(scenario, PumpPortalFixturePort(scenario), creation_trade=True)
    tx = http._create_transaction(launch)
    events, _ = trades_from_transaction(tx, mint=launch.mint, received_at=RECEIVED, is_fixture=True)
    assert [(e.side, e.trader) for e in events] == [("BUY", launch.creator)]
    plain = LoadHeliusFixturePort(scenario, PumpPortalFixturePort(scenario))
    assert (
        trades_from_transaction(
            plain._create_transaction(launch),
            mint=launch.mint,
            received_at=RECEIVED,
            is_fixture=True,
        )[0]
        == []
    )
    assert key("pp-creator:" + launch.label) == launch.creator


def test_pilot04_is_consumed_after_its_one_run_and_keeps_its_limits() -> None:
    # It ran once (2026-12-16, run 11fa0520): no database reopens it, in code
    # or in a ledger.
    from src.solana.live.run import CONSUMED_APPROVALS
    from src.solana.providerbudget.ledger import CONSUMED_APPROVALS as LEDGER_CONSUMED
    from src.solana.providerbudget.ledger import RETIRED_APPROVALS

    assert PILOT04.key == "RH_SOLANA_CONTINUOUS_PILOT_04"
    assert PILOT04.database == "solana_continuous_pilot04"
    assert dict(DISCOVERY_APPROVALS) == {}
    assert PILOT04.key in CONSUMED_APPROVALS
    assert PILOT04.key in LEDGER_CONSUMED and PILOT04.key in RETIRED_APPROVALS
    environ = {
        "SOLANA_LIVE_OBSERVATION_APPROVAL": PILOT04.key,
        "SOLANA_RPC_HTTP_URL": "https://rpc.invalid/?api-key=never-sent",
    }
    for database in ("solana_continuous_pilot04", "solana_continuous_pilot03"):
        with pytest.raises(Refused, match="is consumed"):
            approve_discovery(
                environ | {"SOLANA_DISCOVERY_DATABASE_URL": f"postgresql+asyncpg://u@/{database}"}
            )
    # The rules frozen before any outcome: the digest the start approval named.
    assert limits_digest(PILOT04) == (
        "b4adf273eb78634bf5ef38deb284962a5ce0007d2affe270ce1a99520a73cd6e"
    )
