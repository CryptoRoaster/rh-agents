"""Events are attributed to the program that emitted them, or not extracted at all."""

import base64
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from src.solana.programs import EVENT_IX_TAG_LE, PUMP_FUN_PROGRAM, RAYDIUM_LAUNCHLAB_PROGRAM
from src.solana.transactions import (
    LOG_DATA_MALFORMED,
    LOG_STACK_INCONSISTENT,
    LOG_TRUNCATED,
    Carrier,
    EnvelopeKind,
    PayloadError,
    extract_events,
    from_get_transaction,
    from_logs_notification,
)
from tests.solana.fixture_builder import (
    PUMP_CREATE_V2,
    get_transaction,
    key,
    logs_notification,
    pump_create,
    signature,
)

RECEIVED = datetime(2026, 12, 1, 12, 0, 5, tzinfo=UTC)
CREATED = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
OTHER_PROGRAM = key("some-other-program")


def _tx(**kwargs):
    defaults = dict(
        slot=10,
        block_time=CREATED,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=[key("mint-T"), key("curve-T")],
        payloads=[pump_create("T", CREATED)],
    )
    defaults.update(kwargs)
    return get_transaction("tx-T", **defaults)


def _logs(lines):
    return {
        "context": {"slot": 7},
        "value": {"signature": signature("logs"), "err": None, "logs": lines},
    }


def test_both_carriers_are_extracted_from_a_full_transaction():
    envelope = from_get_transaction(_tx(), received_at=RECEIVED, is_fixture=True)
    assert envelope.kind == EnvelopeKind.GET_TRANSACTION
    assert envelope.block_time == CREATED and envelope.slot == 10
    extraction = extract_events(envelope)
    assert [event.carrier for event in extraction.events] == [Carrier.LOG_DATA, Carrier.CPI_EVENT]
    assert len({event.digest for event in extraction.events}) == 1
    assert all(event.program_id == PUMP_FUN_PROGRAM for event in extraction.events)


def test_lookup_table_keys_resolve_past_the_static_keys():
    payload = _tx()
    assert len(payload["meta"]["loadedAddresses"]["readonly"]) == 2
    envelope = from_get_transaction(payload, received_at=RECEIVED, is_fixture=True)
    assert envelope.instructions is not None
    assert envelope.instructions[0].program_id == PUMP_FUN_PROGRAM
    assert envelope.instructions[1].inner and envelope.instructions[1].data[:8] == EVENT_IX_TAG_LE


def test_a_failed_transaction_yields_no_events():
    payload = _tx(err={"InstructionError": [0, {"Custom": 1}]})
    envelope = from_get_transaction(payload, received_at=RECEIVED, is_fixture=True)
    assert envelope.failed and extract_events(envelope).events == ()


def test_logs_only_notifications_have_no_block_time_or_instructions():
    payload = logs_notification(
        "n", slot=3, program=PUMP_FUN_PROGRAM, payloads=[pump_create("T", CREATED)]
    )
    envelope = from_logs_notification(payload, received_at=RECEIVED, is_fixture=True)
    assert envelope.block_time is None and envelope.instructions is None
    assert [event.carrier for event in extract_events(envelope).events] == [Carrier.LOG_DATA]


def test_program_data_of_a_nested_other_program_is_not_attributed_to_the_parent():
    data = base64.b64encode(pump_create("T", CREATED)).decode()
    lines = [
        f"Program {PUMP_FUN_PROGRAM} invoke [1]",
        f"Program {OTHER_PROGRAM} invoke [2]",
        f"Program data: {data}",  # emitted by the other program
        f"Program {OTHER_PROGRAM} success",
        f"Program {PUMP_FUN_PROGRAM} success",
    ]
    envelope = from_logs_notification(_logs(lines), received_at=RECEIVED, is_fixture=True)
    assert extract_events(envelope).events == ()


def test_program_data_outside_any_invocation_is_ignored():
    data = base64.b64encode(pump_create("T", CREATED)).decode()
    envelope = from_logs_notification(
        _logs([f"Program data: {data}"]), received_at=RECEIVED, is_fixture=True
    )
    assert extract_events(envelope).events == ()


def test_a_truncated_log_stops_extraction_and_says_so():
    data = base64.b64encode(pump_create("T", CREATED)).decode()
    lines = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Log truncated", f"Program data: {data}"]
    extraction = extract_events(
        from_logs_notification(_logs(lines), received_at=RECEIVED, is_fixture=True)
    )
    assert extraction.events == () and extraction.flags == (LOG_TRUNCATED,)


@pytest.mark.parametrize(
    "lines",
    [
        [f"Program {PUMP_FUN_PROGRAM} invoke [2]"],  # depth skips a level
        [f"Program {PUMP_FUN_PROGRAM} invoke [1]", f"Program {OTHER_PROGRAM} success"],
        [f"Program {PUMP_FUN_PROGRAM} success"],
    ],
)
def test_an_unbalanced_stack_stops_extraction(lines):
    data = base64.b64encode(pump_create("T", CREATED)).decode()
    extraction = extract_events(
        from_logs_notification(
            _logs([*lines, f"Program {PUMP_FUN_PROGRAM} invoke [1]", f"Program data: {data}"]),
            received_at=RECEIVED,
            is_fixture=True,
        )
    )
    assert extraction.events == () and LOG_STACK_INCONSISTENT in extraction.flags


@pytest.mark.parametrize("data", ["!!notbase64", "AAAA", "AAAAAAAAAAA= AAAA"])
def test_malformed_program_data_is_flagged(data):
    lines = [f"Program {RAYDIUM_LAUNCHLAB_PROGRAM} invoke [1]", f"Program data: {data}"]
    extraction = extract_events(
        from_logs_notification(_logs(lines), received_at=RECEIVED, is_fixture=True)
    )
    assert extraction.events == () and extraction.flags == (LOG_DATA_MALFORMED,)


def test_a_self_cpi_without_the_event_tag_is_not_an_event():
    payload = _tx()
    inner = payload["meta"]["innerInstructions"][0]["instructions"][0]
    from src.solana.address import b58encode

    inner["data"] = b58encode(b"\x01" * 8 + pump_create("T", CREATED))
    envelope = from_get_transaction(payload, received_at=RECEIVED, is_fixture=True)
    assert [event.carrier for event in extract_events(envelope).events] == [Carrier.LOG_DATA]


def _break(path, value):
    def mutate(payload):
        target = payload
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = value
        return payload

    return mutate


@pytest.mark.parametrize(
    "mutate",
    [
        _break(("meta",), None),
        _break(("slot",), -1),
        _break(("slot",), True),
        _break(("blockTime",), "yesterday"),
        _break(("transaction", "signatures"), []),
        _break(("transaction", "signatures"), ["not-a-signature"]),
        _break(("transaction", "message", "accountKeys"), ["0xdeadbeef"]),
        _break(
            ("transaction", "message", "instructions"),
            [{"programIdIndex": 99, "accounts": [], "data": ""}],
        ),
        _break(("meta", "innerInstructions"), [{"index": 5, "instructions": []}]),
        _break(("meta", "logMessages"), "not a list"),
    ],
)
def test_malformed_transactions_are_payload_errors(mutate):
    with pytest.raises(PayloadError):
        from_get_transaction(mutate(deepcopy(_tx())), received_at=RECEIVED, is_fixture=True)


def test_naive_receipt_times_are_refused():
    with pytest.raises(PayloadError):
        from_get_transaction(_tx(), received_at=datetime(2026, 12, 1), is_fixture=True)


def test_a_failed_invocation_inside_a_successful_transaction_voids_every_event():
    data = base64.b64encode(pump_create("T", CREATED)).decode()
    lines = [
        f"Program {PUMP_FUN_PROGRAM} invoke [1]",
        f"Program data: {data}",
        f"Program {PUMP_FUN_PROGRAM} failed: custom program error: 0x1770",
    ]
    extraction = extract_events(
        from_logs_notification(_logs(lines), received_at=RECEIVED, is_fixture=True)
    )
    from src.solana.transactions import LOG_INVOCATION_FAILED

    assert extraction.events == () and extraction.flags == (LOG_INVOCATION_FAILED,)
