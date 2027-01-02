"""Already-fetched Solana transactions, and the program events inside them.

Two JSON-RPC shapes are accepted, both exactly as a node returns them:

* `getTransaction` with `encoding: "json"` — slot, block time, the message's
  account keys (plus `meta.loadedAddresses` for v0 messages), instructions,
  inner instructions and logs;
* a `logsNotification` result (`logsSubscribe`) — slot, signature, error and
  logs only: no block time and no instruction accounts.

An event reaches us by one of two carriers. `emit!` writes a
`Program data: <base64>` log line inside the emitting program's invocation;
`emit_cpi!` makes the program call itself with `EVENT_IX_TAG_LE` + event as
instruction data. The same event can travel by both carriers in one
transaction; the caller de-duplicates by payload digest.

Attribution is by the invoking program only: a log line belongs to the program
on top of the invocation stack, a self-CPI to the program it calls. A self-CPI
event cannot be forged by another program: Anchor's event handler requires the
program's own `event_authority` PDA as signer, which only the program itself
can provide, so a foreign call with the tag fails — and with it the whole
transaction, which yields no events. Anything
that makes that attribution uncertain (a truncated log, an unbalanced stack)
ends log extraction for the transaction and is reported, never guessed past.

A transaction that failed is reported as failed and yields no events: its
state changes were reverted, so its events describe nothing that happened.
"""

import base64
import binascii
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any

from src.solana.address import Base58Error, b58decode, decode_fixed, is_address
from src.solana.programs import EVENT_IX_TAG_LE, PROGRAMS

MAX_LOG_LINES = 10_000
MAX_INSTRUCTIONS = 4_096
MAX_INSTRUCTION_DATA = 10_240
MAX_ACCOUNT_KEYS = 256
MAX_UNIX_SECONDS = 4_102_444_800  # 2100-01-01


class PayloadError(ValueError):
    """A provider payload that is not the JSON-RPC shape it claims to be."""


class EnvelopeKind(StrEnum):
    GET_TRANSACTION = "GET_TRANSACTION"
    LOGS_NOTIFICATION = "LOGS_NOTIFICATION"


class Carrier(StrEnum):
    LOG_DATA = "LOG_DATA"
    CPI_EVENT = "CPI_EVENT"


@dataclass(frozen=True)
class Instruction:
    program_id: str
    accounts: tuple[str, ...]
    data: bytes
    inner: bool


@dataclass(frozen=True)
class TransactionEnvelope:
    kind: EnvelopeKind
    signature: str
    slot: int
    block_time: datetime | None
    failed: bool
    logs: tuple[str, ...] | None
    # Outer and inner instructions in execution order; None for log-only shapes.
    instructions: tuple[Instruction, ...] | None
    received_at: datetime
    is_fixture: bool


@dataclass(frozen=True)
class RawEvent:
    program_id: str
    carrier: Carrier
    payload: bytes  # discriminator + Borsh body
    index: int  # order within the transaction, per carrier

    @property
    def digest(self) -> str:
        return sha256(self.payload).hexdigest()


@dataclass(frozen=True)
class Extraction:
    events: tuple[RawEvent, ...]
    flags: tuple[str, ...]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PayloadError(message)


def _int(value: object, message: str) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63, message)
    assert isinstance(value, int)
    return value


def _signature(value: object) -> str:
    _require(isinstance(value, str), "signature must be text")
    assert isinstance(value, str)
    try:
        data = decode_fixed(value, 64)
    except Base58Error as error:
        raise PayloadError("signature is not a 64-byte base58 value") from error
    _require(any(data), "signature is all zero")
    return value


def _logs(value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    _require(isinstance(value, list) and len(value) <= MAX_LOG_LINES, "logs must be a list")
    assert isinstance(value, list)
    _require(all(isinstance(line, str) for line in value), "log lines must be text")
    return tuple(value)


def _received(received_at: datetime) -> datetime:
    _require(received_at.utcoffset() is not None, "received_at must be timezone-aware")
    return received_at


def from_logs_notification(
    result: Mapping[str, Any], *, received_at: datetime, is_fixture: bool
) -> TransactionEnvelope:
    """The `params.result` object of a `logsNotification`."""
    _require(isinstance(result, Mapping), "notification result must be an object")
    context, value = result.get("context"), result.get("value")
    _require(isinstance(context, Mapping) and isinstance(value, Mapping), "missing context/value")
    assert isinstance(context, Mapping) and isinstance(value, Mapping)
    logs = _logs(value.get("logs"))
    _require(logs is not None, "a logs notification carries logs")
    return TransactionEnvelope(
        kind=EnvelopeKind.LOGS_NOTIFICATION,
        signature=_signature(value.get("signature")),
        slot=_int(context.get("slot"), "slot must be a non-negative integer"),
        block_time=None,
        failed=value.get("err") is not None,
        logs=logs,
        instructions=None,
        received_at=_received(received_at),
        is_fixture=is_fixture,
    )


def _instruction(raw: object, keys: Sequence[str], *, inner: bool) -> Instruction:
    _require(isinstance(raw, Mapping), "instruction must be an object")
    assert isinstance(raw, Mapping)
    program_index = _int(raw.get("programIdIndex"), "programIdIndex must be an index")
    accounts = raw.get("accounts")
    _require(
        isinstance(accounts, list) and len(accounts) <= MAX_ACCOUNT_KEYS,
        "instruction accounts must be a bounded list",
    )
    assert isinstance(accounts, list)
    indexes = [_int(item, "account index must be an index") for item in accounts]
    _require(
        program_index < len(keys) and all(item < len(keys) for item in indexes),
        "instruction index outside the account keys",
    )
    data = raw.get("data")
    _require(isinstance(data, str) and len(data) <= MAX_INSTRUCTION_DATA * 2, "data must be text")
    assert isinstance(data, str)
    try:
        payload = b58decode(data, max_text=MAX_INSTRUCTION_DATA * 2) if data else b""
    except Base58Error as error:
        raise PayloadError("instruction data is not base58") from error
    _require(len(payload) <= MAX_INSTRUCTION_DATA, "instruction data too long")
    return Instruction(
        program_id=keys[program_index],
        accounts=tuple(keys[item] for item in indexes),
        data=payload,
        inner=inner,
    )


def from_get_transaction(
    result: Mapping[str, Any], *, received_at: datetime, is_fixture: bool
) -> TransactionEnvelope:
    """A `getTransaction` result requested with `encoding: "json"`."""
    _require(isinstance(result, Mapping), "transaction result must be an object")
    meta, transaction = result.get("meta"), result.get("transaction")
    _require(isinstance(meta, Mapping) and isinstance(transaction, Mapping), "missing meta")
    assert isinstance(meta, Mapping) and isinstance(transaction, Mapping)
    message = transaction.get("message")
    signatures = transaction.get("signatures")
    _require(isinstance(message, Mapping), "missing message")
    _require(isinstance(signatures, list) and bool(signatures), "missing signatures")
    assert isinstance(message, Mapping) and isinstance(signatures, list)
    static = message.get("accountKeys")
    _require(isinstance(static, list), "accountKeys must be a list (encoding json)")
    assert isinstance(static, list)
    loaded = meta.get("loadedAddresses") or {"writable": [], "readonly": []}
    _require(isinstance(loaded, Mapping), "loadedAddresses must be an object")
    writable, readonly = loaded.get("writable") or [], loaded.get("readonly") or []
    _require(isinstance(writable, list) and isinstance(readonly, list), "loaded address lists")
    keys = [*static, *writable, *readonly]
    _require(len(keys) <= MAX_ACCOUNT_KEYS, "too many account keys")
    _require(all(is_address(key) for key in keys), "account keys must be base58 addresses")

    outer = message.get("instructions")
    _require(isinstance(outer, list) and len(outer) <= MAX_INSTRUCTIONS, "instructions list")
    assert isinstance(outer, list)
    groups = meta.get("innerInstructions") or []
    _require(isinstance(groups, list), "innerInstructions must be a list")
    inner_groups: dict[int, list[object]] = {}
    for group in groups:
        _require(isinstance(group, Mapping), "inner instruction group must be an object")
        index = _int(group.get("index"), "inner group index")
        items = group.get("instructions")
        _require(isinstance(items, list) and index not in inner_groups, "inner group list")
        inner_groups[index] = items
    _require(all(index < len(outer) for index in inner_groups), "inner group without outer")
    # Count before decoding anything: decoding is the expensive part.
    total = len(outer) + sum(len(items) for items in inner_groups.values())
    _require(total <= MAX_INSTRUCTIONS, "too many instructions")

    ordered: list[Instruction] = []
    for position, raw in enumerate(outer):
        ordered.append(_instruction(raw, keys, inner=False))
        ordered.extend(
            _instruction(item, keys, inner=True) for item in inner_groups.get(position, [])
        )

    block_time = result.get("blockTime")
    when = None
    if block_time is not None:
        seconds = _int(block_time, "blockTime must be unix seconds")
        _require(seconds < MAX_UNIX_SECONDS, "blockTime outside any plausible time")
        when = datetime.fromtimestamp(seconds, UTC)
    return TransactionEnvelope(
        kind=EnvelopeKind.GET_TRANSACTION,
        signature=_signature(signatures[0]),
        slot=_int(result.get("slot"), "slot must be a non-negative integer"),
        block_time=when,
        failed=meta.get("err") is not None,
        logs=_logs(meta.get("logMessages")),
        instructions=tuple(ordered),
        received_at=_received(received_at),
        is_fixture=is_fixture,
    )


_INVOKE = re.compile(r"Program (\S+) invoke \[(\d+)\]")
_SUCCESS = re.compile(r"Program (\S+) success")
_FAILED = re.compile(r"Program (\S+) failed: .*")
_DATA = "Program data: "
TRUNCATED = "Log truncated"

LOG_TRUNCATED = "LOG_TRUNCATED"
LOG_STACK_INCONSISTENT = "LOG_STACK_INCONSISTENT"
LOG_DATA_MALFORMED = "LOG_DATA_MALFORMED"
LOG_INVOCATION_FAILED = "LOG_INVOCATION_FAILED"


def _log_events(logs: Sequence[str]) -> tuple[list[RawEvent], list[str]]:
    stack: list[str] = []
    events: list[RawEvent] = []
    flags: list[str] = []
    for line in logs:
        if line == TRUNCATED:
            flags.append(LOG_TRUNCATED)
            break
        invoke = _INVOKE.fullmatch(line)
        if invoke is not None:
            if int(invoke.group(2)) != len(stack) + 1:
                flags.append(LOG_STACK_INCONSISTENT)
                break
            stack.append(invoke.group(1))
            continue
        if _FAILED.fullmatch(line) is not None:
            # A successful transaction cannot contain a failed invocation (a
            # failing CPI aborts the transaction). One that claims to is not
            # trusted for any event.
            flags.append(LOG_INVOCATION_FAILED)
            break
        ended = _SUCCESS.fullmatch(line)
        if ended is not None:
            if not stack or stack[-1] != ended.group(1):
                flags.append(LOG_STACK_INCONSISTENT)
                break
            stack.pop()
            continue
        if line.startswith(_DATA) and stack and stack[-1] in PROGRAMS:
            parts = line[len(_DATA) :].split(" ")
            try:
                payload = base64.b64decode(parts[0], validate=True) if len(parts) == 1 else b""
            except (binascii.Error, ValueError):
                payload = b""
            if len(payload) < 8:
                flags.append(LOG_DATA_MALFORMED)
                continue
            events.append(RawEvent(stack[-1], Carrier.LOG_DATA, payload, len(events)))
    return events, flags


def log_is_whole(logs: Sequence[str] | None) -> bool:
    """The log of a successful transaction opens an invocation and closes every one. One
    that is empty or breaks off says so nowhere else; whatever it left out is unknown."""
    opened = sum(1 for line in logs or () if _INVOKE.fullmatch(line))
    return 0 < opened == sum(1 for line in logs or () if _SUCCESS.fullmatch(line))


def extract_events(envelope: TransactionEnvelope) -> Extraction:
    """Every event the three launch programs emitted in a successful transaction."""
    if envelope.failed:
        return Extraction((), ())
    events: list[RawEvent] = []
    flags: list[str] = []
    if envelope.logs is not None:
        found, problems = _log_events(envelope.logs)
        if LOG_INVOCATION_FAILED in problems:
            return Extraction((), (LOG_INVOCATION_FAILED,))
        events.extend(found)
        flags.extend(problems)
    cpi_index = 0
    for instruction in envelope.instructions or ():
        if (
            instruction.inner
            and instruction.program_id in PROGRAMS
            and instruction.data[:8] == EVENT_IX_TAG_LE
            and len(instruction.data) >= 16
        ):
            events.append(
                RawEvent(instruction.program_id, Carrier.CPI_EVENT, instruction.data[8:], cpi_index)
            )
            cpi_index += 1
    return Extraction(tuple(events), tuple(dict.fromkeys(flags)))


__all__ = [
    "LOG_DATA_MALFORMED",
    "LOG_INVOCATION_FAILED",
    "LOG_STACK_INCONSISTENT",
    "LOG_TRUNCATED",
    "Carrier",
    "EnvelopeKind",
    "Extraction",
    "Instruction",
    "PayloadError",
    "RawEvent",
    "TransactionEnvelope",
    "extract_events",
    "from_get_transaction",
    "from_logs_notification",
    "log_is_whole",
]
