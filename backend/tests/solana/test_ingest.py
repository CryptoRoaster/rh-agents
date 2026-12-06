"""Ingest: one launch per curve, duplicates counted, phases forward only — on both stores."""

from datetime import UTC, datetime, timedelta

import pytest

from src.solana.discovery.ingest import MINT_SEEN_IN_OTHER_LAUNCH, DiscoveryIngest
from src.solana.discovery.models import LaunchPhase
from src.solana.discovery.store import MemoryStore
from src.solana.layouts import LAUNCHLAB_TRADE, anchor_event_discriminator
from src.solana.programs import PUMP_FUN_PROGRAM, RAYDIUM_LAUNCHLAB_PROGRAM, LaunchSource
from src.solana.transactions import from_get_transaction
from tests.solana.fixture_builder import (
    LAUNCHLAB_INITIALIZE_V2,
    PUMP_CREATE_V2,
    SOL,
    PumpCurve,
    encode,
    get_transaction,
    key,
    launchlab_accounts,
    launchlab_create,
    launchlab_trade,
    pump_create,
    pump_phase,
)

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(params=["memory", "sql"])
async def store(request, sql_store):
    return MemoryStore() if request.param == "memory" else sql_store


def envelope(
    label,
    payload,
    *,
    seconds,
    program=PUMP_FUN_PROGRAM,
    outer=PUMP_CREATE_V2,
    accounts=None,
    cpi_only=False,
):
    return from_get_transaction(
        get_transaction(
            label,
            slot=1_000 + seconds,
            block_time=T0 + timedelta(seconds=seconds),
            program=program,
            outer_data=outer,
            outer_accounts=accounts or [key("mint-A"), key("curve-A")],
            payloads=[payload],
            log_carrier=not cpi_only,
        ),
        received_at=T0 + timedelta(seconds=seconds + 3),
        is_fixture=True,
    )


async def test_a_launch_is_stored_once_with_its_first_detection(store):
    ingest = DiscoveryIngest(store)
    create = envelope("create-A", pump_create("A", T0), seconds=0)
    await ingest.ingest(create)
    replay = envelope("create-A", pump_create("A", T0), seconds=50)  # same tx, delivered later
    await ingest.ingest(replay)
    (record,) = await store.launches()
    assert record.first_detected_at == T0 + timedelta(seconds=3)
    assert record.detection_latency_ms == 3000
    assert record.first_signature == create.signature
    assert ingest.stats.launches_new == 1
    assert ingest.stats.carrier_echoes == 2  # log + self-CPI, in each delivery
    assert ingest.stats.duplicate_events == 1  # the replay


async def test_a_restart_does_not_rediscover_a_stored_launch(sql_store):
    await DiscoveryIngest(sql_store).ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    restarted = DiscoveryIngest(sql_store)
    await restarted.ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    assert restarted.stats.launches_new == 0 and restarted.stats.duplicate_events == 1
    assert len(await sql_store.launches()) == 1


async def test_a_second_creation_event_for_the_same_curve_is_a_duplicate_launch(store):
    ingest = DiscoveryIngest(store)
    await ingest.ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    # Another transaction claiming the same curve (other bytes: another clock).
    await ingest.ingest(
        envelope("create-A-again", pump_create("A", T0 + timedelta(seconds=1)), seconds=1)
    )
    assert ingest.stats.duplicate_launches == 1 and len(await store.launches()) == 1


async def test_trades_bind_to_their_launch_and_update_its_latest_state(store):
    ingest = DiscoveryIngest(store)
    await ingest.ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    curve = PumpCurve("A")
    for number in range(3):
        payload = curve.trade(f"w{number}", SOL, T0 + timedelta(seconds=10 * (number + 1)))
        await ingest.ingest(envelope(f"trade-{number}", payload, seconds=10 * (number + 1)))
    (record,) = await store.launches()
    trades = await store.trades(record.id)
    assert len(trades) == 3 and all(trade.curve_account == record.curve_account for trade in trades)
    assert record.liquidity_quote_raw == 3 * SOL
    assert record.price is not None and record.price.quote_raw == curve.v_sol
    assert record.latest_slot == 1_030


async def test_a_trade_of_an_unseen_launch_is_orphaned_not_invented(store):
    ingest = DiscoveryIngest(store)
    await ingest.ingest(envelope("trade-Z", PumpCurve("Z").trade("w", SOL, T0), seconds=0))
    assert ingest.stats.orphan_trades == 1 and await store.launches() == []


async def test_phases_move_forward_only(store):
    ingest = DiscoveryIngest(store)
    await ingest.ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    await ingest.ingest(envelope("migrate-A", pump_phase("A", T0, migrated=True), seconds=20))
    await ingest.ingest(envelope("complete-A", pump_phase("A", T0, migrated=False), seconds=30))
    (record,) = await store.launches()
    assert record.phase == LaunchPhase.MIGRATED
    assert ingest.stats.phase_changes == 1 and ingest.stats.phase_regressions_ignored == 1


async def test_launchlab_trades_bind_by_pool_and_carry_the_resolved_mint(store):
    ingest = DiscoveryIngest(store)
    await ingest.ingest(
        envelope(
            "create-E",
            launchlab_create("E"),
            seconds=0,
            program=RAYDIUM_LAUNCHLAB_PROGRAM,
            outer=LAUNCHLAB_INITIALIZE_V2,
            accounts=launchlab_accounts("E"),
            cpi_only=True,
        )
    )
    migrating = anchor_event_discriminator("TradeEvent") + encode(
        LAUNCHLAB_TRADE,
        {
            **_launchlab_trade_fields(),
            "pool_status": {"variant": "Migrate"},
        },
    )
    await ingest.ingest(
        envelope(
            "trade-E0",
            launchlab_trade("E", SOL, 10, SOL),
            seconds=5,
            program=RAYDIUM_LAUNCHLAB_PROGRAM,
            accounts=launchlab_accounts("E"),
            cpi_only=True,
        )
    )
    await ingest.ingest(
        envelope(
            "trade-E1",
            migrating,
            seconds=9,
            program=RAYDIUM_LAUNCHLAB_PROGRAM,
            accounts=launchlab_accounts("E"),
            cpi_only=True,
        )
    )
    (record,) = await store.launches()
    assert record.source == LaunchSource.RAYDIUM_LAUNCHLAB
    assert record.phase == LaunchPhase.CURVE_COMPLETE
    trades = await store.trades(record.id)
    assert [trade.mint for trade in trades] == [key("mint-E"), key("mint-E")]


def _launchlab_trade_fields():
    from src.solana.layouts import decode_struct

    return decode_struct(LAUNCHLAB_TRADE, launchlab_trade("E", 2 * SOL, 20, 3 * SOL)[8:])


async def test_one_mint_under_two_launches_is_flagged(store):
    ingest = DiscoveryIngest(store)
    await ingest.ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    # A LaunchLab pool for the very same mint.
    accounts = launchlab_accounts("E")
    accounts[6] = key("mint-A")
    await ingest.ingest(
        envelope(
            "create-E",
            launchlab_create("E"),
            seconds=4,
            program=RAYDIUM_LAUNCHLAB_PROGRAM,
            outer=LAUNCHLAB_INITIALIZE_V2,
            accounts=accounts,
            cpi_only=True,
        )
    )
    records = await store.launches()
    assert len(records) == 2 and ingest.stats.cross_launch_mints == 1
    assert MINT_SEEN_IN_OTHER_LAUNCH in records[1].flags


async def test_malformed_payloads_and_failed_transactions_create_nothing(store):
    from src.solana.transactions import EnvelopeKind

    ingest = DiscoveryIngest(store)
    await ingest.ingest_payload(
        EnvelopeKind.GET_TRANSACTION, {"slot": 1}, received_at=T0, is_fixture=True
    )
    failed = get_transaction(
        "f",
        slot=1,
        block_time=T0,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=[key("mint-A")],
        payloads=[pump_create("A", T0)],
        err={"x": 1},
    )
    await ingest.ingest_payload(
        EnvelopeKind.GET_TRANSACTION, failed, received_at=T0, is_fixture=True
    )
    assert ingest.stats.payload_errors == 1 and ingest.stats.failed_transactions_skipped == 1
    assert await store.launches() == []


async def test_a_trade_before_its_creation_binds_when_redelivered_after_it(store):
    """Out of order: the early trade is not marked seen, so its redelivery still counts."""
    ingest = DiscoveryIngest(store)
    trade = envelope("trade-early", PumpCurve("A").trade("w", SOL, T0), seconds=2)
    await ingest.ingest(trade)
    assert ingest.stats.orphan_trades == 1
    await ingest.ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    await ingest.ingest(trade)
    (record,) = await store.launches()
    assert len(await store.trades(record.id)) == 1
    assert ingest.stats.duplicate_events == 0 and ingest.stats.trades_recorded == 1


async def test_a_logs_only_creation_is_enriched_by_its_full_transaction(store):
    from src.solana.discovery.ingest import ENRICHED_FROM_REDELIVERY
    from src.solana.transactions import from_logs_notification
    from tests.solana.fixture_builder import logs_notification

    ingest = DiscoveryIngest(store)
    logs = logs_notification(
        "create-E", slot=1_000, program=RAYDIUM_LAUNCHLAB_PROGRAM, payloads=[launchlab_create("E")]
    )
    await ingest.ingest(
        from_logs_notification(logs, received_at=T0 + timedelta(seconds=1), is_fixture=True)
    )
    (first,) = await store.launches()
    assert first.mint is None and first.created_at is None
    await ingest.ingest(
        envelope(
            "create-E",
            launchlab_create("E"),
            seconds=0,
            program=RAYDIUM_LAUNCHLAB_PROGRAM,
            outer=LAUNCHLAB_INITIALIZE_V2,
            accounts=launchlab_accounts("E"),
        )
    )
    (record,) = await store.launches()
    assert record.mint == key("mint-E") and record.created_at == T0
    assert record.first_detected_at == T0 + timedelta(seconds=1)  # the logs receipt stays first
    assert record.detection_latency_ms == 1000
    assert ENRICHED_FROM_REDELIVERY in record.flags
    assert not any(flag.startswith("MINT_UNRESOLVED") for flag in record.flags)
    assert record.missing_at_detection == first.missing_at_detection  # history kept
    assert ingest.stats.launches_enriched == 1 and ingest.stats.launches_new == 1


async def test_a_mint_under_two_launches_of_one_source_binds_trades_to_neither(store):
    from src.solana.layouts import PUMP_CREATE, decode_struct

    ingest = DiscoveryIngest(store)
    await ingest.ingest(envelope("create-A", pump_create("A", T0), seconds=0))
    fields = decode_struct(PUMP_CREATE, pump_create("A", T0)[8:])
    fields["bonding_curve"] = key("curve-other")
    second = anchor_event_discriminator("CreateEvent") + encode(PUMP_CREATE, fields)
    await ingest.ingest(envelope("create-A2", second, seconds=1))
    assert len(await store.launches()) == 2 and ingest.stats.cross_launch_mints == 1
    await ingest.ingest(envelope("trade-A", PumpCurve("A").trade("w", SOL, T0), seconds=3))
    assert ingest.stats.orphan_trades == 1 and ingest.stats.trades_recorded == 0


async def test_oversized_labels_are_unknown_not_fatal(store):
    from src.solana.layouts import PUMP_CREATE, decode_struct

    ingest = DiscoveryIngest(store)
    fields = decode_struct(PUMP_CREATE, pump_create("A", T0)[8:])
    fields["name"] = "x" * 2000
    long_name = anchor_event_discriminator("CreateEvent") + encode(PUMP_CREATE, fields)
    await ingest.ingest(envelope("create-A", long_name, seconds=0))
    (record,) = await store.launches()
    assert record.name is None and "LABEL_OVERSIZED" in record.flags


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("meta", "loadedAddresses", "writable"), 7),
        (("meta", "innerInstructions"), 3),
        (("blockTime",), 10**18),
        (("slot",), 2**63),
    ],
)
async def test_hostile_payload_shapes_are_counted_not_raised(store, path, value):
    from src.solana.transactions import EnvelopeKind

    payload = get_transaction(
        "p",
        slot=1,
        block_time=T0,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=[key("mint-A")],
        payloads=[pump_create("A", T0)],
    )
    target = payload
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    ingest = DiscoveryIngest(store)
    await ingest.ingest_payload(
        EnvelopeKind.GET_TRANSACTION, payload, received_at=T0, is_fixture=True
    )
    assert ingest.stats.payload_errors == 1 and await store.launches() == []
