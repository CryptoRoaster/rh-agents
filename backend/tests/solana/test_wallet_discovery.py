"""Continuous wallet discovery: register, intake, discovery stream, controller.

Offline. Every trade is SYNTHETIC (the pinned TradeEvent layout over sha256
labels, `test_wallet_trades.event`), every socket an in-memory fake, every
ledger a fixture ledger. No provider is called.
"""

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, update

from src.solana.accounts import is_bonding_curve_of
from src.solana.live.tradestream import StreamTrade
from src.solana.live.ws import WsClosed, WsHandshakeRefused
from src.solana.providerbudget.ledger import (
    ApprovalState,
    BillingPeriodSpec,
    Consumer,
    LedgerPlan,
    SharedBudget,
    init_ledger,
)
from src.solana.wallets import discovery as dc
from src.solana.wallets import enrichment as en
from src.solana.wallets import enrichseries as es
from src.solana.wallets import operation as op
from src.solana.wallets import register as rg
from src.solana.wallets import tradeviews as tv
from src.solana.wallets.operationviews import next_step, operation_status
from src.solana.wallets.sql import SCHEMA as WALLET_SCHEMA
from src.solana.wallets.sql import (
    analysis_queue,
    discovery_days,
    discovery_markets,
    enrichment_items,
    enrichment_state,
    trades,
    wallet_activity,
    wallet_roles,
    wallets,
)
from src.solana.wallets.store import SourceSpec
from src.solana.wallets.trades import decode_notification
from tests.solana.test_provider_budget import Clock, _approval
from tests.solana.test_wallet_enrichment import (
    MINT,
    SECOND,
    SHA,
    SOL,
    T0,
    Rig,
    rows,
    scenario,
    seed_default,
)
from tests.solana.test_wallet_intelligence import key
from tests.solana.test_wallet_trades import event, journal, logs_line

SERIES = "RH_WALLET_ENRICHMENT_SERIES_03"
NEWBIE = key("discovery-newbie")
PDA_TRADER = key("discovery-pda-trader", on_curve=False)
MINT_C = key("discovery-mint-c", on_curve=False)
MINT_D = key("discovery-mint-d", on_curve=False)


def ev(wallet: str, mint: str, *, at: datetime = T0, **values: Any) -> bytes:
    """A TradeEvent at this file's T0 (the ledger's), unless told otherwise."""
    return event(wallet, mint, at=at, **values)


def aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def decoded(label: str, slot: int, payloads: list[bytes], at: datetime = T0) -> list[StreamTrade]:
    line = json.loads(logs_line(label, slot, payloads))
    result = decode_notification(line["entry"]["raw"], at)
    assert not result.rejects
    return list(result.trades)


def source() -> SourceSpec:
    return dc.live_source(SERIES, fixture=True)


async def ingest(sessions: Any, found: Sequence[StreamTrade], now: datetime) -> dc.IngestReport:
    return await dc.ingest(sessions, found, source=source(), now=now, fixture=True)


# --- pure rules -----------------------------------------------------------------------------


def test_the_watched_curve_is_the_pump_curve_of_its_mint():
    for mint in (MINT, MINT_C, MINT_D):
        assert is_bonding_curve_of(dc.bonding_curve_address(mint), mint)


def test_credits_are_estimated_by_the_websocket_rate_and_paced_over_the_day():
    assert dc.estimated_credits(0) == 1
    assert dc.estimated_credits(1) == 3
    assert dc.estimated_credits(100_000) == 3
    assert dc.estimated_credits(100_001) == 5
    assert dc.SESSION_RESERVED == 41
    midnight = datetime(2026, 12, 27, tzinfo=T0.tzinfo)
    assert dc.paced_allowance(2_400, midnight) == 100  # the first hour only
    assert dc.paced_allowance(2_400, midnight + timedelta(hours=11, minutes=59)) == 1_200
    assert dc.paced_allowance(2_400, midnight + timedelta(hours=23, minutes=59)) == 2_400
    assert es.paced_window_credits(6_000, 0, midnight) == 1_000
    assert es.paced_window_credits(6_000, 1_000, midnight + timedelta(hours=3)) == 0
    assert es.paced_window_credits(6_000, 1_000, midnight + timedelta(hours=4)) == 1_000
    assert es.next_pacing_slot(midnight + timedelta(hours=5)) == midnight + timedelta(hours=8)


def market(
    mint: str,
    *,
    state: str = "CANDIDATE",
    kind: str = "STANDARD",
    seen: timedelta = timedelta(minutes=5),
    new_traders: int = 0,
    due: bool = True,
) -> dc.Market:
    return dc.Market(
        mint=mint,
        curve=dc.bonding_curve_address(mint),
        state=state,
        source="TEST",
        curve_kind=kind,
        comparison_sample=False,
        first_seen_at=T0 - seen,
        watches=1 if state == "RESTING" else 0,
        new_traders=new_traders,
        next_watch_at=(T0 - timedelta(minutes=1)) if due else (T0 + timedelta(hours=1)),
    )


def test_the_market_selection_mixes_rewatch_fresh_and_a_seeded_comparison():
    mints = [key(f"discovery-market-{n}", on_curve=False) for n in range(8)]
    markets = [
        market(mints[0], state="RESTING", new_traders=5),
        market(mints[1], state="RESTING", new_traders=1),
        market(mints[2], seen=timedelta(minutes=2)),  # the newest fresh launch
        market(mints[3], seen=timedelta(minutes=30)),
        market(mints[4], seen=timedelta(seconds=10)),  # too young
        market(mints[5], seen=timedelta(hours=7)),  # too old to be fresh
        market(mints[6], kind="MAYHEM", seen=timedelta(minutes=3)),
        market(mints[7], kind="MAYHEM", seen=timedelta(minutes=4)),
    ]
    chosen = dc.pick(markets, watching={}, slots=4, now=T0, started=0)
    assert [reason for _, reason in chosen] == ["REWATCH", "FRESH", "COMPARISON", "FRESH"]
    assert chosen[0][0].mint == mints[0]  # the most productive known market first
    assert chosen[1][0].mint == mints[2]
    picked = [m.mint for m, _ in chosen]
    assert len(set(picked)) == 4
    assert sum(1 for m, _ in chosen if m.curve_kind == "MAYHEM") <= dc.MAYHEM_SLOTS
    again = dc.pick(markets, watching={}, slots=4, now=T0, started=0)
    assert [m.mint for m, _ in again] == picked  # deterministic
    busy = dc.pick(
        markets, watching={mints[6]: "MAYHEM", mints[0]: "STANDARD"}, slots=4, now=T0, started=1
    )
    assert all(m.curve_kind != "MAYHEM" for m, _ in busy) and len(busy) == 2
    assert (
        dc.pick(markets, watching={m: "STANDARD" for m in mints[:4]}, slots=4, now=T0, started=0)
        == []
    )


def test_a_watch_ends_on_storms_quiet_time_and_graduation_and_rests_or_finishes():
    watch = dc.Watch(MINT, dc.bonding_curve_address(MINT), "STANDARD", "FRESH", T0)
    assert dc.watch_due_end(watch, T0 + timedelta(seconds=30), watches_before=0) is None
    assert dc.watch_due_end(watch, T0 + timedelta(seconds=151), watches_before=0) == "QUIET"
    watch.last_trade_at = T0 + timedelta(seconds=290)
    assert dc.watch_due_end(watch, T0 + timedelta(seconds=301), watches_before=0) == (
        "FIRST_LOOK_DONE"
    )
    watch.new_traders = dc.EXTEND_NEW_TRADERS
    assert dc.watch_due_end(watch, T0 + timedelta(seconds=301), watches_before=0) is None
    watch.messages = dc.STORM_MESSAGES
    assert dc.watch_due_end(watch, T0 + timedelta(seconds=301), watches_before=0) == "STORM_CAP"
    watch.graduated = True
    assert dc.watch_due_end(watch, T0, watches_before=0) == "GRADUATED"
    assert dc.after_watch("GRADUATED", watches=1, new_traders=3, trades=9, now=T0)[:2] == (
        "DONE",
        "GRADUATED",
    )
    state, reason, later = dc.after_watch("STORM_CAP", watches=1, new_traders=0, trades=900, now=T0)
    assert (state, reason, later) == ("RESTING", "STORM_CAP", T0 + timedelta(hours=4))
    assert dc.after_watch("QUIET", watches=2, new_traders=0, trades=0, now=T0)[0] == "DONE"
    assert dc.after_watch("QUIET", watches=4, new_traders=4, trades=4, now=T0)[:2] == (
        "DONE",
        "WATCH_LIMIT",
    )


def activity_row(**change: Any) -> dict[str, Any]:
    return {
        "trades": 4,
        "mints": 2,
        "active_days": 1,
        "buys": 2,
        "sells": 2,
        "last_trade_at": T0,
        "first_known_at": T0,
        "bot_flags": [],
        **change,
    }


def test_the_intake_ranks_by_named_reasons_never_by_profit():
    poor = {"sells_without_buy": 0, "realized_observed_lamports": -10 * SOL}
    rich = {"sells_without_buy": 0, "realized_observed_lamports": 10 * SOL}
    assert rg.priority_of(activity_row(), poor, roles=frozenset(), now=T0) == rg.priority_of(
        activity_row(), rich, roles=frozenset(), now=T0
    )
    weight, reasons = rg.priority_of(
        activity_row(active_days=2, bot_flags=["BURST"]),
        {"sells_without_buy": 1},
        roles=frozenset({"FUNDER"}),
        now=T0 + timedelta(days=5),
    )
    assert {"SEVERAL_DAYS", "MISSING_COST_BASIS", "KNOWN_CONNECTION", "WAITING_3D"} <= set(reasons)
    assert "BOT_LIKE" in reasons and "RECENT" not in reasons
    assert weight == sum(
        {
            "REPEATED_ACTIVITY_3": 1,
            "MINTS_2_PLUS": 1,
            "SEVERAL_DAYS": 2,
            "BUYS_AND_SELLS": 1,
            "MISSING_COST_BASIS": 3,
            "KNOWN_CONNECTION": 1,
            "WAITING_3D": 3,
            "BOT_LIKE": -2,
        }.values()
    )
    assert (
        rg.need_of(
            kind="PDA",
            state="NONE",
            trades_now=9,
            trades_at_admission=None,
            new_mints=2,
            sells_without_buy=1,
        )
        == rg.NEED_NOT_A_KEY
    )
    assert (
        rg.need_of(
            kind="SIGNING_KEY",
            state="DONE",
            trades_now=9,
            trades_at_admission=5,
            new_mints=1,
            sells_without_buy=0,
        )
        == rg.NEED_NEW
    )
    assert (
        rg.need_of(
            kind="SIGNING_KEY",
            state="DONE",
            trades_now=9,
            trades_at_admission=9,
            new_mints=1,
            sells_without_buy=0,
        )
        == rg.NEED_NONE
    )
    assert rg.QUEUE_NOTE_PREFIX == en.QUEUE_NOTE


def test_bot_flags_name_behaviour_and_remove_nothing():
    burst = [
        {"event_time": T0 + timedelta(seconds=n), "mint": MINT, "slot": 100 + n, "side": "BUY"}
        for n in range(10)
    ]
    assert rg.bot_flags(burst) == ["BURST"]
    round_trips = [
        {"event_time": T0, "mint": m, "slot": 7, "side": side}
        for m in (MINT, MINT_C)
        for side in ("BUY", "SELL")
    ]
    assert rg.bot_flags(round_trips) == ["SAME_SLOT_ROUND_TRIPS"]
    calm = [
        {"event_time": T0 + timedelta(hours=n), "mint": MINT, "slot": n, "side": "BUY"}
        for n in range(3)
    ]
    assert rg.bot_flags(calm) == []


# --- register and live ingestion --------------------------------------------------------


async def test_an_unknown_wallet_is_recognised_stored_once_and_updated_on_sight(wallet_sessions):
    first = decoded("disc-new-buy", 100, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=500)])
    report = await ingest(wallet_sessions, first, T0)
    assert (report.trades_new, report.traders_new, report.new_addresses) == (1, 1, [NEWBIE])
    (registered,) = await rows(wallet_sessions, wallets, wallets.c.address == NEWBIE)
    assert registered.address_kind == "SIGNING_KEY" and registered.roles == ["TRADER"]
    assert registered.verification == "VERIFIED_ONCHAIN"
    (activity,) = await rows(wallet_sessions, wallet_activity)
    assert (activity.trades, activity.analysis_state, activity.next_need) == (
        1,
        "NONE",
        "FIRST_ANALYSIS",
    )
    again = await ingest(wallet_sessions, first, T0 + timedelta(minutes=1))
    assert (again.trades_new, again.traders_new, again.traders_known) == (0, 0, 1)
    assert len(await rows(wallet_sessions, trades)) == 1
    assert len(await rows(wallet_sessions, wallet_roles, wallet_roles.c.address == NEWBIE)) == 1
    later_at = T0 + timedelta(hours=26)
    later = decoded(
        "disc-new-sell",
        900,
        [ev(NEWBIE, MINT, buy=False, sol=SOL, tokens=500, at=later_at)],
        at=later_at,
    )
    seen = await ingest(wallet_sessions, later, later_at)
    assert (seen.trades_new, seen.traders_new) == (1, 0)
    (activity,) = await rows(wallet_sessions, wallet_activity)
    assert activity.trades == 2 and activity.active_days == 2
    assert aware(activity.last_trade_at) == later_at.replace(microsecond=0)
    assert aware(activity.first_known_at) == T0
    (registered,) = await rows(wallet_sessions, wallets, wallets.c.address == NEWBIE)
    assert aware(registered.last_seen_at) == later_at.replace(microsecond=0)
    days = await rows(wallet_sessions, discovery_days)
    assert sorted((d.day, d.source, d.trades_new, d.traders_new) for d in days) == [
        (T0.date(), "HELIUS_LOGS", 1, 1),
        (later_at.date(), "HELIUS_LOGS", 1, 0),
    ]


async def test_a_trader_that_cannot_sign_is_kept_and_never_taken_in(wallet_sessions):
    found = decoded("disc-pda", 120, [ev(PDA_TRADER, MINT, buy=True, sol=SOL, tokens=5)])
    await ingest(wallet_sessions, found, T0)
    (activity,) = await rows(wallet_sessions, wallet_activity)
    assert (activity.address_kind, activity.next_need) == ("PDA", rg.NEED_NOT_A_KEY)
    report = await rg.admit(
        wallet_sessions, series_id=SERIES, now=T0, day_wallets=5, total_wallets=5, fixture=True
    )
    assert report["admitted"] == 0 and report["reason"] == "NO_CANDIDATES"


async def test_the_register_sync_unifies_both_stocks_and_counts_each_address_once(wallet_sessions):
    await seed_default(wallet_sessions)  # WALLET's journal sell
    first = await rg.sync_register(wallet_sessions, T0)
    assert first == {"addresses": 1, "new": 1, "roles_added": 1, "became_sufficient": 0}
    second = await rg.sync_register(wallet_sessions, T0 + timedelta(minutes=5))
    assert second == {"addresses": 1, "new": 0, "roles_added": 0, "became_sufficient": 0}
    view = await operation_status(wallet_sessions, now=lambda: T0 + timedelta(minutes=5))
    assert view["growth"]["unique_addresses"] == 1 and view["growth"]["traders"] == 1


async def test_a_launch_claim_becomes_a_candidate_with_a_provider_stated_creator(wallet_sessions):
    creator = key("discovery-creator")
    for _ in range(2):
        await dc.record_launch(
            wallet_sessions,
            mint=MINT_C,
            curve=dc.bonding_curve_address(MINT_C),
            creator=creator,
            signature="5" * 88,
            received_at=T0,
            payload_sha256="0" * 64,
            fixture=True,
        )
    (row,) = await rows(wallet_sessions, discovery_markets)
    assert (row.state, row.source, row.creator) == ("CANDIDATE", dc.LAUNCH_SOURCE, creator)
    (role,) = await rows(wallet_sessions, wallet_roles, wallet_roles.c.address == creator)
    assert (role.role, role.verification) == ("CREATE_SIGNER_CLAIMED", "PROVIDER_STATED")
    (day,) = await rows(wallet_sessions, discovery_days)
    assert (day.launches, day.messages) == (1, 2)


async def test_recorded_journals_replay_through_the_live_path_once(wallet_sessions, tmp_path):
    lines = [
        logs_line("disc-replay-1", 10, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=9)]),
        logs_line("disc-replay-2", 11, [ev(SECOND, MINT, buy=True, sol=SOL, tokens=9)]),
    ]
    path = journal(tmp_path, 31, lines)
    spec = SourceSpec(
        source_key="fixture:replay",
        kind="FIXTURE",
        label="replay",
        fingerprint="2" * 64,
        provenance={},
        is_fixture=True,
    )
    first = await dc.replay(
        wallet_sessions, dc.journal_notifications(path), source=spec, now=T0, fixture=True
    )
    assert (first["notifications"], first["trades_new"], first["traders_new"]) == (2, 2, 2)
    second = await dc.replay(
        wallet_sessions, dc.journal_notifications(path), source=spec, now=T0, fixture=True
    )
    assert (second["trades_new"], second["traders_new"], second["traders_known"]) == (0, 0, 2)
    assert await rows(wallet_sessions, discovery_markets) == []  # a replay makes no market
    days = await rows(wallet_sessions, discovery_days)
    assert {d.source for d in days} == {dc.REPLAY_SOURCE}


# --- the intake -------------------------------------------------------------------------------


async def seed_traders(sessions: Any, now: datetime = T0) -> None:
    trades_in = [
        *decoded("disc-a1", 200, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=500)]),
        *decoded("disc-a2", 201, [ev(NEWBIE, MINT, buy=False, sol=SOL, tokens=500)]),
        *decoded("disc-a3", 202, [ev(NEWBIE, MINT_C, buy=False, sol=SOL, tokens=50)]),
        *decoded("disc-b1", 203, [ev(SECOND, MINT_D, buy=True, sol=SOL, tokens=5)]),
    ]
    await ingest(sessions, trades_in, now)


async def test_the_intake_takes_ranked_wallets_automatically_and_idempotently(wallet_sessions):
    await seed_traders(wallet_sessions)
    report = await rg.admit(
        wallet_sessions, series_id=SERIES, now=T0, day_wallets=1, total_wallets=10, fixture=True
    )
    assert report["admitted"] == 1 and report["comparison"] == 0
    (queued,) = await rows(wallet_sessions, analysis_queue)
    assert queued.address == NEWBIE  # gap and buys and sells rank it first
    assert queued.batch_id == rg.daily_batch_id(SERIES, T0.date())
    assert queued.note == rg.intake_note(SERIES)
    items = await rows(wallet_sessions, enrichment_items)
    assert {i.mint for i in items} == {MINT, MINT_C}
    assert {i.reason for i in items} >= {"SELL_WITHOUT_BUY"}
    capped = await rg.admit(
        wallet_sessions, series_id=SERIES, now=T0, day_wallets=1, total_wallets=10, fixture=True
    )
    assert capped["admitted"] == 0 and capped["reason"] == "DAY_WALLET_CAP"
    next_day = T0 + timedelta(days=1)
    more = await rg.admit(
        wallet_sessions,
        series_id=SERIES,
        now=next_day,
        day_wallets=5,
        total_wallets=2,
        fixture=True,
    )
    assert more["admitted"] == 1  # SECOND, never NEWBIE again
    spent = await rg.admit(
        wallet_sessions,
        series_id=SERIES,
        now=next_day,
        day_wallets=5,
        total_wallets=2,
        fixture=True,
    )
    assert spent["reason"] == "SERIES_WALLET_CAP"
    assert len(await rows(wallet_sessions, analysis_queue)) == 2
    assert sorted(b.hex for b in await batches(wallet_sessions)) == sorted(
        [rg.daily_batch_id(SERIES, T0.date()).hex, rg.daily_batch_id(SERIES, next_day.date()).hex]
    )


async def batches(sessions: Any) -> list[UUID]:
    async with sessions() as session:
        return await rg.series_batches(session, SERIES)


async def test_an_analysed_wallet_returns_only_for_mints_it_traded_since(wallet_sessions):
    await seed_traders(wallet_sessions)
    await rg.admit(
        wallet_sessions, series_id=SERIES, now=T0, day_wallets=1, total_wallets=10, fixture=True
    )
    async with wallet_sessions.begin() as session:
        await session.execute(update(enrichment_items).values(state="DONE"))
    await rg.refresh_states(wallet_sessions, T0)
    (activity,) = await rows(wallet_sessions, wallet_activity, wallet_activity.c.address == NEWBIE)
    assert (activity.analysis_state, activity.next_need) == ("DONE", rg.NEED_NONE)
    new_mint = decoded("disc-a4", 300, [ev(NEWBIE, MINT_D, buy=True, sol=SOL, tokens=5)])
    await ingest(wallet_sessions, new_mint, T0 + timedelta(hours=2))
    (activity,) = await rows(wallet_sessions, wallet_activity, wallet_activity.c.address == NEWBIE)
    assert activity.next_need == rg.NEED_NEW
    next_day = T0 + timedelta(days=1)
    report = await rg.admit(
        wallet_sessions,
        series_id=SERIES,
        now=next_day,
        day_wallets=1,
        total_wallets=10,
        fixture=True,
    )
    assert report["admitted"] == 1
    fresh = await rows(
        wallet_sessions,
        enrichment_items,
        enrichment_items.c.batch_id == rg.daily_batch_id(SERIES, next_day.date()),
    )
    assert [(i.wallet, i.mint) for i in fresh] == [(NEWBIE, MINT_D)]


# --- the continuous controller ----------------------------------------------------------


async def continuous_ledger(ledger_db: Any, clock: Clock, *, wallet_day: int) -> SharedBudget:
    """A fixture ledger whose billing period does not bind first."""
    sessions = await ledger_db()
    period = BillingPeriodSpec(
        provider="HELIUS_FREE",
        period_id="cwd-test-2026-12",
        starts_at=datetime(2026, 12, 6, tzinfo=UTC),
        ends_at=datetime(2027, 1, 6, tzinfo=UTC),
        provider_plan_credits=1_000_000,
        reserved_limit=100_000,
        provenance={"test": True},
    )
    plan = LedgerPlan(
        day_reserved_limit=20_000,
        month_reserved_limit=600_000,
        consumer_day_limits={
            "DISCOVERY": 2_000,
            "WALLET_INTEL": wallet_day,
            "MONITORING": 1_000,
        },
    )
    ledger_id = await init_ledger(
        sessions, label="cwd-test", now=clock(), plan=plan, periods=[period], statements=[]
    )
    return SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )


async def continuous_rig(
    tmp_path: Path,
    wallet_sessions: Any,
    ledger_db: Any,
    *,
    batch_ids: Sequence[UUID] = (),
    discovery_day_credits: int = 0,
    wallet_day: int = 1_000,
    **options: Any,
) -> Rig:
    chain, _ = scenario()
    clock = Clock()
    budget = await continuous_ledger(ledger_db, clock, wallet_day=wallet_day)
    await budget.issue(
        es.series_spec(
            SERIES,
            code_sha=SHA,
            batch_ids=list(batch_ids),
            starts_at=clock(),
            days=7,
            issued_by="operator",
            wallets=10,
            day_credits=1_000,
            total_credits=7_000,
            day_wallets=5,
            discovery_day_credits=discovery_day_credits,
        )
    )
    return Rig(tmp_path, wallet_sessions, budget, clock, chain, **options)


def continuous_controller(rig: Rig, **extra: Any) -> es.Controller:
    return es.Controller(
        series_id=SERIES,
        code_sha=SHA,
        budget_factory=lambda: rig.budget,
        wallet_sessions=rig.wallet_sessions,
        directory=rig.directory,
        executor=rig.executor,
        clock=rig.clock,
        sleep=rig.sleep,
        read_clock=rig.read_clock,
        is_fixture=True,
        pid=4242,
        **extra,
    )


def stop_after(rig: Rig, sleeps: int) -> None:
    count = [0]

    def on_sleep() -> None:
        count[0] += 1
        if count[0] >= sleeps:
            (rig.directory / es.STOP_FILE).touch()

    rig.on_sleep = on_sleep


async def test_the_continuous_series_takes_new_work_itself_and_waits_when_there_is_none(
    tmp_path, wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)  # WALLET: a journal sell, no batch prepared
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db)
    stop_after(rig, 3)
    code = await continuous_controller(rig).run()
    assert code == 0
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    events = [r["event"] for r in journal]
    assert "REGISTER_SYNCED" in events and "INTAKE" in events
    intake = next(r for r in journal if r["event"] == "INTAKE")
    assert intake["admitted"] == 1
    assert rig.windows == [f"{SERIES}_W001"]  # the intake batch, no operator batch
    items = await rows(wallet_sessions, enrichment_items)
    assert items and {i.state for i in items} == {"DONE"}
    waits = [r for r in journal if r.get("state") == "WAITING_FOR_WORK"]
    assert waits, "an empty queue must wait for work, not end the series"
    assert not [r for r in journal if r.get("reason") == "BATCH_COMPLETE"]
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert (state.state, state.reason) == ("STOPPED", "STOP_REQUESTED")
    (activity,) = await rows(wallet_sessions, wallet_activity)
    assert activity.analysis_state == "DONE"


async def test_a_stop_during_a_budget_pause_is_recorded_as_stopped(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db)
    controller = continuous_controller(rig)
    stop_after(rig, 1)
    ok = await controller.pause(
        rig.clock() + timedelta(hours=3), "WAITING_FOR_BUDGET", "BUDGET:SERIES_DAY"
    )
    assert ok is False
    assert await controller._stopped() == 0
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert (state.state, state.reason) == ("STOPPED", "STOP_REQUESTED")
    status = json.loads((rig.directory / es.STATUS_FILE).read_text())
    assert status["state"] == "STOPPED"


async def test_a_spent_day_waits_for_the_budget_reset_and_then_resumes(
    tmp_path, wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    rig = await continuous_rig(
        tmp_path, wallet_sessions, ledger_db, wallet_day=200, outcomes=["STOP_REQUESTED"]
    )
    # Another holder of the ledger spent the WALLET_INTEL consumer day.
    await rig.budget.issue(_approval("EXHAUST", request_limit=10, credit_limit=200, wallet_limit=1))
    await rig.budget.activate("EXHAUST", actor="test")
    spent = await rig.budget.reserve(
        consumer=Consumer.WALLET_INTEL,
        approval_id="EXHAUST",
        method="getTransaction",
        reserved=200,
        expected=200,
    )
    await rig.budget.settle(spent.id, sent=True, outcome="OK")
    code = await continuous_controller(rig).run()
    assert code == 0
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    waits = [r for r in journal if r.get("state") == "WAITING_FOR_BUDGET"]
    assert waits and waits[0]["reason"].startswith("BUDGET:")
    (started,) = [r for r in journal if r["event"] == "WINDOW_STARTED"]
    assert started["window_id"] == f"{SERIES}_W001"
    assert datetime.fromisoformat(str(started["at"])).date() > T0.date()  # after the reset
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert (state.state, state.reason) == ("STOPPED", "STOP_REQUESTED")


async def test_a_fatal_discovery_end_makes_the_controller_error(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db)

    async def discovery(controller: es.Controller) -> None:
        raise dc.DiscoveryFatal("FATAL:HELIUS_HANDSHAKE_401")

    async def no_sleep(seconds: float) -> None:
        rig.clock.move(seconds=seconds)
        await asyncio.sleep(0)

    controller = continuous_controller(rig, discovery=discovery)
    controller._sleep = no_sleep
    code = await controller.run()
    assert code == 1
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert state.state == "ERROR" and state.reason.startswith("DISCOVERY_FATAL:")


async def test_a_discovery_fault_is_isolated_and_the_kill_switch_ends_everything(
    tmp_path, wallet_sessions, ledger_db, monkeypatch
):
    monkeypatch.setattr(es, "RECOVERY_BACKOFF_SECONDS", (0.01,) * 5)
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db)
    calls: list[str] = []

    async def discovery(controller: es.Controller) -> None:
        calls.append("run")
        if len(calls) == 1:
            raise RuntimeError("socket library hiccup")
        controller.discovery_status = dc.DiscoveryStatus(state="WATCHING")
        await controller.stop_event.wait()

    async def sleep(seconds: float) -> None:
        rig.clock.move(seconds=seconds)
        await asyncio.sleep(0.02)
        if len(calls) >= 2:
            (rig.directory / es.STOP_FILE).touch()

    controller = continuous_controller(rig, discovery=discovery)
    controller._sleep = sleep
    assert await controller.run() == 0
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    assert any(r["event"] == "DISCOVERY_FAULT" for r in journal)
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert state.state == "STOPPED" and state.detail["discovery"]["state"] == "WATCHING"
    assert controller.stop_event.is_set()


async def test_an_analytics_fault_is_isolated_from_the_operation(
    tmp_path, wallet_sessions, ledger_db, monkeypatch
):
    monkeypatch.setattr(es, "RECOVERY_BACKOFF_SECONDS", (0.01,) * 5)
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db)
    calls: list[str] = []

    async def analytics(controller: es.Controller) -> None:
        calls.append("run")
        if len(calls) == 1:
            raise RuntimeError("synthetic analytics failure")
        controller.analytics_status = {"state": "DISABLED"}

    async def sleep(seconds: float) -> None:
        rig.clock.move(seconds=seconds)
        await asyncio.sleep(0.02)
        if len(calls) >= 2:
            (rig.directory / es.STOP_FILE).touch()

    controller = continuous_controller(rig, analytics=analytics)
    controller._sleep = sleep
    assert await controller.run() == 0  # the analytics fail alone
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    assert any(r["event"] == "ANALYTICS_FAULT" for r in journal)
    assert controller.analytics_status == {"state": "DISABLED"}
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert state.state == "STOPPED"


async def test_a_revoked_series_stops_the_continuous_operation(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db)
    revoked = [False]

    async def sleep(seconds: float) -> None:
        rig.clock.move(seconds=seconds)
        if not revoked[0]:
            revoked[0] = True
            await rig.budget.finish(SERIES, actor="operator", state=ApprovalState.REVOKED)

    controller = continuous_controller(rig)
    controller._sleep = sleep
    assert await controller.run() == 0
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert (state.state, state.reason) == ("STOPPED", "SERIES_REVOKED")


def test_the_continuous_series_binds_intake_and_discovery_and_refuses_beyond_them():
    terms = es.series_terms(
        SHA,
        batch_ids=[],
        days=7,
        wallets=1_000,
        day_credits=8_000,
        total_credits=14_000,
        series_id=SERIES,
        day_wallets=200,
        discovery_day_credits=2_000,
    )
    assert terms["order"] == es.CWD_ORDER and terms["batch_ids"] == []
    assert terms["continuous"]["intake_rules"] == rg.INTAKE_RULES
    assert terms["discovery"]["consumer"] == "DISCOVERY"
    assert terms["discovery"]["total_credit_limit"] == 14_000
    assert terms["max_windows_per_day"] == es.MAX_WINDOWS_PER_DAY_CONTINUOUS
    assert terms["trade_release"] == "NOT_GRANTED"
    base: dict[str, Any] = {
        "batch_ids": [],
        "days": 7,
        "wallets": 1_000,
        "day_credits": 8_000,
        "total_credits": 14_000,
        "series_id": SERIES,
        "day_wallets": 200,
        "discovery_day_credits": 2_000,
    }
    for code, change in {
        "SERIES_DAY_WALLETS_OUT_OF_RANGE": {"day_wallets": 201},
        "SERIES_DISCOVERY_CREDITS_OUT_OF_RANGE": {"discovery_day_credits": 2_001},
        "SERIES_WALLETS_OUT_OF_RANGE": {"wallets": 1_001},
        "SERIES_DAYS_OUT_OF_RANGE": {"days": 8},
    }.items():
        with pytest.raises(es.SeriesRefused, match=code):
            es.series_terms(SHA, **{**base, **change})
    with pytest.raises(es.SeriesRefused, match="SERIES_NOT_CONTINUOUS"):
        es.series_terms(
            SHA,
            batch_ids=[UUID(int=1)],
            days=7,
            wallets=60,
            day_credits=8_000,
            total_credits=14_000,
            series_id="RH_WALLET_ENRICHMENT_SERIES_02",
            day_wallets=5,
        )
    with pytest.raises(es.SeriesRefused, match="SERIES_BATCHES_INVALID"):
        es.series_terms(
            SHA,
            batch_ids=[],
            days=7,
            wallets=60,
            day_credits=8_000,
            total_credits=14_000,
            series_id="RH_WALLET_ENRICHMENT_SERIES_02",
        )


# --- the discovery's ledger --------------------------------------------------------------


async def test_the_discovery_reserves_per_connection_under_its_day_approval_and_pacing(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    gate = op.DiscoveryLedger(controller)
    first = await gate.reserve_session(dc.SESSION_RESERVED)
    assert first is not None, gate.last_refusal  # T0 is 10:00 UTC: 11/24 of 480 = 220 paced
    approval = await rig.budget.approval(op.day_approval_id(SERIES, rig.clock()))
    assert approval is not None and approval["state"] == ApprovalState.ACTIVE
    assert approval["scope"] == es.DISCOVERY_SCOPE and approval["credit_limit"] == 480
    await gate.settle_session(first, received_bytes=150_000, outcome="SESSION_BYTES")
    held = [first]
    while (handle := await gate.reserve_session(dc.SESSION_RESERVED)) is not None:
        held.append(handle)
    assert len(held) == 5 and gate.last_refusal == "CAP:PACED"  # 5 × 41 ≤ 220 < 6 × 41
    status = await rig.budget.status()
    used = {(c["kind"], c["key"]): c["reserved_used"] for c in status["counters"]}
    assert used[("CONSUMER_DAY", f"{rig.clock().date()}:{Consumer.DISCOVERY.value}")] == 205
    (day,) = await rows(wallet_sessions, discovery_days)
    # Reserved credits count when reserved (the running sessions included), so
    # the day row equals the ledger's DISCOVERY share use; the estimate comes
    # with the settled session only.
    assert (day.credits_reserved, str(day.credits_estimated)) == (205, "5.000")
    assert await es.series_in_force(rig.budget, other_than="RH_WALLET_ENRICHMENT_SERIES_04") == [
        SERIES
    ]  # the day approval is not a series of its own
    await rig.budget.finish(SERIES, actor="operator", state=ApprovalState.REVOKED)
    assert await gate.reserve_session(dc.SESSION_RESERVED) is None
    assert gate.last_refusal == "SERIES_REVOKED"
    await gate.close_day()
    closed = await rig.budget.approval(op.day_approval_id(SERIES, rig.clock()))
    assert closed is not None and closed["state"] == ApprovalState.CONSUMED


async def test_an_extension_is_bound_by_every_cap_of_a_new_connection(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    gate = op.DiscoveryLedger(controller, smallest=11)
    held = [await gate.reserve_session(dc.SESSION_RESERVED)]
    while (more := await gate.extend_session(11)) is not None:
        held.append(more)
    taken = dc.SESSION_RESERVED + 11 * (len(held) - 1)
    assert taken <= 220 < taken + 11 and gate.last_refusal == "CAP:PACED"
    status = await rig.budget.status()
    used = {(c["kind"], c["key"]): c["reserved_used"] for c in status["counters"]}
    assert used[("CONSUMER_DAY", f"{rig.clock().date()}:{Consumer.DISCOVERY.value}")] == taken
    (day,) = await rows(wallet_sessions, discovery_days)
    assert day.credits_reserved == taken
    # Only the first reservation carries the seconds of the one connection.
    assert list(gate._opened_at) == [str(held[0][1].id)]
    await gate.settle_session(held[0], received_bytes=2_100_000, outcome="SESSION_BYTES")
    for more in held[1:]:
        await gate.settle_session(more, received_bytes=0, outcome="EXTENDED")
    (day,) = await rows(wallet_sessions, discovery_days)
    assert day.credits_estimated == dc.estimated_credits(2_100_000)  # its bytes, once


async def test_an_extension_is_no_connection_of_its_own():
    from src.solana.markets import measure
    from src.solana.providerbudget.sql import reservations as rv

    class Rows:
        """The settled reservations, as the ledger returns them."""

        def __call__(self) -> "Rows":
            return self

        async def __aenter__(self) -> "Rows":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, query: object) -> list[SimpleNamespace]:
            assert rv.c.created_at in query.selected_columns.values()  # type: ignore[attr-defined]
            return [
                SimpleNamespace(
                    created_at=T0 + timedelta(minutes=a), settled_at=T0 + timedelta(minutes=b),
                    outcome=outcome, reserved=credits,
                )
                for a, b, outcome, credits in (
                    (0, 20, "SESSION_BYTES", 41), (9, 20, "EXTENDED", 11), (15, 20, "EXTENDED", 11),
                    (60, 70, "IDLE", 41), (80, 95, "EXTENDED", 11),
                )
            ]  # fmt: skip

    found = await measure.connections(Rows(), T0)  # type: ignore[arg-type]
    assert [(c["outcome"], c["reserved"]) for c in found] == [("SESSION_BYTES", 63), ("IDLE", 41)]
    assert found[0]["extensions"] == 2
    # A connection that began before the span, or is not settled, takes its extension along.
    late = await measure.connections(Rows(), T0 + timedelta(minutes=5))  # type: ignore[arg-type]
    assert [(c["outcome"], c["reserved"]) for c in late] == [("IDLE", 41)]


@pytest.mark.parametrize(
    ("outcome", "reserved", "extensions", "full"),
    [("SESSION_BYTES", 41, 0, True), ("SESSION_BYTES", 11, 0, False),
     ("SESSION_BYTES", 41, 1, False), ("SESSION_BYTES:KEPT", 41, 0, False),
     # Its extension is not settled, so nothing but its own outcome tells of it.
     ("SESSION_BYTES:EXTENDED", 41, 0, False),
     ("IDLE", 41, 0, False)],
)  # fmt: skip
def test_only_a_connection_of_the_usual_size_tells_what_a_message_costs(
    outcome: str, reserved: int, extensions: int, full: bool
) -> None:
    from src.solana.markets import measure

    own = {"outcome": outcome, "reserved": reserved, "extensions": extensions}
    assert measure.full_bytes(own) is full


async def test_the_day_approval_counts_requests_for_the_smallest_reservation(
    tmp_path, wallet_sessions, ledger_db
):
    """Extensions of 11 credits under an approval for whole connections stopped at its
    requests, long before its credits."""
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    gate = op.DiscoveryLedger(controller)
    assert await gate.reserve_session(dc.SESSION_RESERVED) is not None
    approval = await rig.budget.approval(op.day_approval_id(SERIES, rig.clock()))
    assert approval is not None and approval["request_limit"] == 480 // 41 + 1  # as before
    while await gate.extend_session(11) is not None:
        pass
    assert gate.last_refusal != "CAP:PACED"
    for asked, kept in ((0, 1), (11, 11), (10_000, dc.SESSION_RESERVED)):
        assert op.DiscoveryLedger(controller, smallest=asked).smallest == kept


async def test_a_contradicting_ledger_releases_nothing(tmp_path, wallet_sessions, ledger_db):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    status = await rig.budget.status()
    terms = {"day_credit_limit": 480, "month_credit_limit": 10_000}
    now = rig.clock()

    def left(found, **kw):
        return min(
            op.discovery_caps(found, terms, approval_used=0, series_used=0, now=now, **kw).values()
        )

    assert left(status) > 0
    periods = [p for p in status["billing_periods"] if p.get("running")]
    assert left({**status, "billing_periods": []}) == 0  # no running period
    assert left({**status, "billing_periods": periods * 2}) == 0  # two at once
    assert left({**status, "plan": {**status["plan"], "consumer_day_limits": {}}}) == 0
    assert left(status, paced=10_000) <= 480  # no plan releases more than the day


async def test_a_restart_continues_the_day_within_its_unchanged_limit(
    tmp_path, wallet_sessions, ledger_db
):
    """2026-12-27 and 28: a controlled stop consumed the day's approval, and the
    trade recording stayed off until midnight although budget was left."""
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    day_id = op.day_approval_id(SERIES, rig.clock())
    taken = 0
    for number in (1, 2, 3):  # start, stop, start, stop, start, stop
        gate = op.DiscoveryLedger(controller)
        assert await gate.reserve_session(dc.SESSION_RESERVED) is not None, gate.last_refusal
        taken += 1
        opened = await rig.budget.approval(op.continued_id(day_id, number))
        assert opened is not None and opened["state"] == ApprovalState.ACTIVE
        assert opened["credit_limit"] == 480 - (taken - 1) * dc.SESSION_RESERVED
        await gate.close_day()
        closed = await rig.budget.approval(op.continued_id(day_id, number))
        assert closed is not None and closed["state"] == ApprovalState.CONSUMED
    gate = op.DiscoveryLedger(controller)
    while await gate.reserve_session(dc.SESSION_RESERVED) is not None:
        taken += 1
    # the same bound as without a restart: 5 × 41 ≤ 220 paced < 6 × 41
    assert taken == 5 and gate.last_refusal == "CAP:PACED"
    assert await es.series_in_force(rig.budget, other_than="RH_WALLET_ENRICHMENT_SERIES_04") == [
        SERIES
    ]  # a continuation is no series of its own


@pytest.mark.parametrize("credits", [11, 21, dc.SESSION_RESERVED])
async def test_a_restart_adds_no_request_to_the_day(tmp_path, wallet_sessions, ledger_db, credits):
    """Smaller connections are stopped by the requests, and a stop began them anew: 131 of 11
    credits were possible where the day has 49."""
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    most, made = 480 // dc.SESSION_RESERVED + 1, 0
    for stop_after in (3, 4, 99):
        gate = op.DiscoveryLedger(controller)
        for _ in range(stop_after):
            handle = await gate.reserve_session(credits)
            if handle is None:
                break
            made += 1
        await gate.close_day()
    status = await rig.budget.status()
    (day,) = [c for c in status["counters"] if c["kind"] == "CONSUMER_DAY" and c["requests"]]
    assert day["requests"] == made <= most
    assert made == (most if credits == 11 else 220 // credits)  # the rest is paced
    if credits == 11:
        assert await op.DiscoveryLedger(controller).reserve_session(credits) is None


async def test_a_revoked_day_is_not_continued(tmp_path, wallet_sessions, ledger_db):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    gate = op.DiscoveryLedger(controller)
    assert await gate.reserve_session(dc.SESSION_RESERVED) is not None
    day_id = op.day_approval_id(SERIES, rig.clock())
    await rig.budget.finish(day_id, actor="operator", state=ApprovalState.REVOKED)
    assert await op.DiscoveryLedger(controller).reserve_session(dc.SESSION_RESERVED) is None
    assert await rig.budget.approval(op.continued_id(day_id, 2)) is None


# --- the trade watcher over a fake socket ------------------------------------------------------


class FakeConnection:
    def __init__(self, script: list[Any]) -> None:
        self.script = script  # frames (dict) or exceptions, after the confirmations
        self.sent: list[dict[str, Any]] = []
        self.inbox: list[Any] = []
        self.closed = False
        self.subscription = 7_000

    async def send(self, text: str) -> None:
        message = json.loads(text)
        self.sent.append(message)
        if message["method"] == "logsSubscribe":
            self.subscription += 1
            self.inbox.append({"jsonrpc": "2.0", "id": message["id"], "result": self.subscription})
            self.inbox.extend(self.script)
            self.script = []
        else:
            self.inbox.append({"jsonrpc": "2.0", "id": message["id"], "result": True})

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if not self.inbox:
            raise WsClosed("closed by peer")
        item = self.inbox.pop(0)
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    async def close(self) -> None:
        self.closed = True


class FakePort:
    def __init__(self, connections: list[Any]) -> None:
        self.connections = connections
        self.opened = 0

    def limited(self, max_frame_bytes: int) -> "FakePort":
        self.frame_limit = max_frame_bytes
        return self

    async def connect(self, url: str, *, timeout_seconds: float) -> FakeConnection:
        self.opened += 1
        item = self.connections.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[no-any-return]


class FakeLedger:
    def __init__(self, allow: int = 10) -> None:
        self.allow = allow
        self.settled: list[tuple[int, str]] = []
        self.last_refusal: str | None = None

    async def reserve_session(self, credits: int) -> Any | None:
        if self.allow <= 0:
            self.last_refusal = "CAP:PACED"
            return None
        self.allow -= 1
        return object()

    async def settle_session(
        self, reservation: Any, *, received_bytes: int, outcome: str, messages: int = 0
    ) -> None:
        self.settled.append((received_bytes, outcome))
        self.messages = getattr(self, "messages", 0) + messages


def notification(subscription: int, label: str, slot: int, payloads: list[bytes]) -> dict[str, Any]:
    raw = json.loads(logs_line(label, slot, payloads))["entry"]["raw"]
    return {
        "jsonrpc": "2.0",
        "method": "logsNotification",
        "params": {"subscription": subscription, "result": raw},
    }


async def candidate(sessions: Any, mint: str) -> None:
    async with sessions.begin() as session:
        await dc.upsert_market(
            session, mint=mint, source="TEST", now=T0 - timedelta(minutes=5), fixture=True
        )


def watcher(
    sessions: Any, port: FakePort, gate: FakeLedger, stop: asyncio.Event
) -> dc.TradeWatcher:
    return dc.TradeWatcher(
        sessions,
        port=port,
        url=lambda: "wss://fixture.invalid/",
        ledger=gate,
        source=source(),
        status=dc.DiscoveryStatus(),
        stop=stop,
        fixture=True,
        clock=lambda: T0,
        slots=1,
    )


async def test_a_dropped_connection_keeps_every_trade_it_delivered(wallet_sessions):
    await candidate(wallet_sessions, MINT)
    frames = [
        notification(7_001, "disc-live-1", 500, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=9)]),
        notification(7_001, "disc-live-2", 501, [ev(SECOND, MINT, buy=True, sol=SOL, tokens=9)]),
        WsClosed("peer went away"),
    ]
    port = FakePort([FakeConnection(frames)])
    gate = FakeLedger()
    stop = asyncio.Event()
    run = watcher(wallet_sessions, port, gate, stop)
    outcome = await run.session()
    assert outcome.startswith("DISCONNECTED:")
    assert len(await rows(wallet_sessions, trades)) == 2  # committed before the drop ended it
    assert run.status.traders_new == 2
    (settled,) = gate.settled
    assert settled[0] > 0 and settled[1].startswith("DISCONNECTED:")
    (row,) = await rows(wallet_sessions, discovery_markets)
    assert row.state == "RESTING" and row.trades_seen == 2 and row.new_traders == 2
    assert row.watches == 1


async def test_a_socket_closed_before_its_first_message_reconnects_with_backoff(
    wallet_sessions, monkeypatch
):
    monkeypatch.setattr(dc, "BACKOFF_SECONDS", (0.01, 0.01, 0.01))
    monkeypatch.setattr(dc, "IDLE_RECHECK_SECONDS", 0.01)
    await candidate(wallet_sessions, MINT)
    stop = asyncio.Event()
    good = FakeConnection(
        [notification(7_001, "disc-late", 510, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=9)])]
    )
    port = FakePort([OSError("refused"), WsClosed("closed at once"), good])
    gate = FakeLedger(allow=3)
    run = watcher(wallet_sessions, port, gate, stop)

    async def stopper() -> None:
        while not (await rows(wallet_sessions, trades)):  # noqa: ASYNC110 - polls the DB
            await asyncio.sleep(0.01)
        stop.set()

    await asyncio.wait_for(asyncio.gather(run.run(), stopper()), 10)
    assert port.opened >= 3 and run.status.reconnects >= 2
    assert len(await rows(wallet_sessions, trades)) == 1
    days = await rows(wallet_sessions, discovery_days)
    assert sum(d.reconnects for d in days) >= 2


async def test_a_rejected_key_is_fatal_and_a_ledger_refusal_waits(wallet_sessions, monkeypatch):
    monkeypatch.setattr(dc, "BUDGET_RECHECK_SECONDS", 0.01)
    await candidate(wallet_sessions, MINT)
    stop = asyncio.Event()
    fatal = watcher(wallet_sessions, FakePort([WsHandshakeRefused(401)]), FakeLedger(), stop)
    with pytest.raises(dc.DiscoveryFatal, match="HELIUS_HANDSHAKE_401"):
        await asyncio.wait_for(fatal.run(), 5)
    broke = watcher(wallet_sessions, FakePort([]), FakeLedger(allow=0), stop)
    task = asyncio.create_task(broke.run())
    await asyncio.sleep(0.05)
    assert broke.status.state == "WAITING_FOR_BUDGET" and broke.status.reason == "CAP:PACED"
    stop.set()
    await asyncio.wait_for(task, 5)


async def test_a_storm_market_is_capped_without_spending_the_day(wallet_sessions, monkeypatch):
    monkeypatch.setattr(dc, "STORM_MESSAGES", 3)
    await candidate(wallet_sessions, MINT)
    frames = [
        notification(
            7_001,
            f"disc-storm-{n}",
            600 + n,
            [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=n + 1)],
        )
        for n in range(6)
    ]
    connection = FakeConnection(frames)
    run = watcher(wallet_sessions, FakePort([connection]), FakeLedger(), asyncio.Event())
    await run.session()
    (row,) = await rows(wallet_sessions, discovery_markets)
    assert (row.state, row.reason) == ("RESTING", "STORM_CAP")
    assert any(m["method"] == "logsUnsubscribe" for m in connection.sent)


# --- the cockpit -------------------------------------------------------------------------------


async def test_the_operation_view_counts_growth_without_double_counting(wallet_sessions):
    await seed_traders(wallet_sessions)
    view = await operation_status(wallet_sessions, now=lambda: T0 + timedelta(hours=1))
    growth = view["growth"]
    assert growth["traders"] == 2 and growth["unique_addresses"] == 2
    assert growth["new_traders_today"] == 2 and growth["trades_live"] == 4
    assert growth["pending_intake"] == 2 and growth["in_queue"] == 0
    assert [h["day"] for h in view["history"]] == [T0.date().isoformat()]  # no invented days
    assert view["controller"]["state"] is None and view["next_step"]["code"] == "STARTING"
    new = await tv.trader_wallets(
        wallet_sessions, status="NEW", now=lambda: T0 + timedelta(hours=1)
    )
    assert new["total"] == 2
    old = await tv.trader_wallets(wallet_sessions, status="NEW", now=lambda: T0 + timedelta(days=3))
    assert old["total"] == 0
    pending = await tv.trader_wallets(wallet_sessions, status="PENDING", sort="discovered")
    assert pending["total"] == 2 and pending["rows"][0]["next_need"] in rg.ADMISSIBLE_NEEDS
    with pytest.raises(ValueError):
        await tv.trader_wallets(wallet_sessions, status="RICH")


async def test_the_api_serves_the_operation_and_refuses_unknown_status(
    wallet_sessions, live_sessions
):
    from src.solana.api import create_app

    await seed_traders(wallet_sessions)
    app = create_app(live_sessions, wallet_sessions=wallet_sessions)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            found = await client.get("/api/solana/wallets/operation")
            assert found.status_code == 200 and found.json()["growth"]["traders"] == 2
            table = await client.get(
                "/api/solana/wallets/trades/wallets", params={"trader_status": "RECURRING"}
            )
            assert table.status_code == 200 and table.json()["status"] == "RECURRING"
            bad = await client.get(
                "/api/solana/wallets/trades/wallets", params={"trader_status": "BEST"}
            )
            assert bad.status_code == 422
            assert (await client.post("/api/solana/wallets/operation")).status_code == 405
    bare = create_app(live_sessions)
    async with bare.router.lifespan_context(bare):
        transport = httpx.ASGITransport(app=bare)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            body = (await client.get("/api/solana/wallets/operation")).json()
            assert body["available"] is False


async def test_the_operation_view_needs_schema_7(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.solana.wallets import persistence

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'v6.db'}",
        execution_options={"schema_translate_map": {WALLET_SCHEMA: None}},
    )
    monkeypatch.setattr(persistence, "MIGRATIONS", persistence.MIGRATIONS[:6])

    async def no_check(connection: Any) -> None:
        return None

    try:
        async with engine.begin() as connection:
            await persistence.migrate(connection, check=no_check)
        view = await operation_status(async_sessionmaker(engine, expire_on_commit=False))
        assert view["available"] is False and "WALLET_SCHEMA_BELOW_7" in view["reason"]
    finally:
        await engine.dispose()


async def test_stored_moments_stay_apart(wallet_sessions):
    found = decoded("disc-moments", 700, [ev(NEWBIE, MINT, buy=True, sol=SOL, tokens=9)])
    await ingest(wallet_sessions, found, T0 + timedelta(days=2))  # imported two days later
    (activity,) = await rows(wallet_sessions, wallet_activity)
    assert aware(activity.first_known_at) == T0  # received (the stream's receipt)
    assert aware(activity.first_imported_at) == T0 + timedelta(days=2)
    assert (await rows(wallet_sessions, wallet_roles))[0].role == "TRADER"
    async with wallet_sessions() as session:
        kinds = (await session.execute(select(wallets.c.address_kind))).scalars().all()
    assert kinds == ["SIGNING_KEY"]


def test_the_next_step_of_a_silent_controller_is_unknown_never_starting():
    assert next_step("NOT_REPORTING", "BUDGET:SERIES_DAY", None)["code"] == "UNKNOWN_NOT_REPORTING"
    assert next_step("WAITING_FOR_WORK", "NO_CANDIDATES", "x") == {
        "code": "RESUME_WAITING_FOR_WORK",
        "at": "x",
        "reason": "NO_CANDIDATES",
    }
    assert next_step("ERROR", "DISCOVERY_FATAL:x", None)["code"] == "NONE_UNTIL_OPERATOR"
    assert next_step(None, None, None)["code"] == "STARTING"


async def test_the_free_launch_feed_fails_alone_and_ends_on_the_stop(wallet_sessions, monkeypatch):
    monkeypatch.setattr(dc, "LAUNCH_MIN_RECONNECT_SECONDS", 0.01)
    monkeypatch.setattr(dc, "BACKOFF_SECONDS", (0.001,))
    stop = asyncio.Event()
    port = FakePort([OSError("refused")] * 50)
    feed = dc.LaunchFeed(
        wallet_sessions, port=port, status=dc.DiscoveryStatus(), stop=stop, fixture=True
    )
    task = asyncio.create_task(feed.run())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if port.opened >= 2:
            break
    stop.set()
    await asyncio.wait_for(task, 10)
    assert port.opened >= 2  # it reconnected after a failure, never gave up
    assert feed.status.launch_feed == "STOPPED"
    assert await rows(wallet_sessions, discovery_markets) == []
