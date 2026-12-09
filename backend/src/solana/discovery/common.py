"""What every launch adapter shares: the evidence record and the time rules."""

from dataclasses import dataclass
from datetime import UTC, datetime

from src.solana.address import ZERO_ADDRESS
from src.solana.discovery.models import Evidence, TimeBasis
from src.solana.transactions import RawEvent, TransactionEnvelope

# Unix seconds a program clock may plausibly report: after Solana's genesis
# (2020-03-16) and before 2100. Outside, the reading is not a time.
_EARLIEST = int(datetime(2020, 3, 16, tzinfo=UTC).timestamp())
_LATEST = int(datetime(2100, 1, 1, tzinfo=UTC).timestamp())


class AdapterRefusal(ValueError):
    """A decoded event whose facts contradict each other or the transaction."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class EventContext:
    envelope: TransactionEnvelope
    raw: RawEvent
    event_name: str

    def evidence(self) -> Evidence:
        return Evidence(
            signature=self.envelope.signature,
            slot=self.envelope.slot,
            program_id=self.raw.program_id,
            carrier=self.raw.carrier,
            event_name=self.event_name,
            payload_sha256=self.raw.digest,
            block_time=self.envelope.block_time,
            received_at=self.envelope.received_at,
            is_fixture=self.envelope.is_fixture,
        )


def program_time(
    seconds: int, envelope: TransactionEnvelope
) -> tuple[datetime | None, TimeBasis | None]:
    """The program's own clock where it is a plausible time, else the block time."""
    if _EARLIEST <= seconds < _LATEST:
        return datetime.fromtimestamp(seconds, UTC), TimeBasis.EVENT_TIMESTAMP
    return block_time(envelope)


def block_time(envelope: TransactionEnvelope) -> tuple[datetime | None, TimeBasis | None]:
    if envelope.block_time is None:
        return None, None
    return envelope.block_time, TimeBasis.BLOCK_TIME


def set_address(value: str) -> str | None:
    """An address field, or None where the program left it at the default key."""
    return None if value == ZERO_ADDRESS else value


MAX_LABEL = 512
LABEL_OVERSIZED = "LABEL_OVERSIZED"


def label(value: str, flags: list[str]) -> str | None:
    """A creator-written label within the stored bound, or UNKNOWN (flagged)."""
    if len(value) > MAX_LABEL:
        if LABEL_OVERSIZED not in flags:
            flags.append(LABEL_OVERSIZED)
        return None
    return value


def agreeing(first: int, second: int, flag: str, flags: list[str]) -> int | None:
    """A quantity two fields both report, or UNKNOWN when they disagree.

    pump.fun events carry each quote amount twice (`sol_*` and `quote_*`,
    after the program generalised its quote mint). Their relation is not
    documented, so only a value both fields state is taken.
    """
    if first == second:
        return first
    flags.append(flag)
    return None


__all__ = [
    "AdapterRefusal",
    "EventContext",
    "agreeing",
    "label",
    "block_time",
    "program_time",
    "set_address",
]
