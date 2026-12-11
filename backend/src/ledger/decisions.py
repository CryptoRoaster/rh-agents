"""LEDGER decision protocol: an append-only, hash-chained record of offline decisions.

Accounting (`accounting.py`) books fills; this records *decisions*, and only
decisions: there are no fills, positions, balances or trade results here, and
nothing in this module can produce one. Each entry carries the hash of its
predecessor, so a removed, reordered or edited entry breaks the chain at a
named sequence number. The protocol is plain JSON Lines plus a head hash, so a
reader can verify it without this code.
"""

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

GENESIS: Final = "0" * 64
FORMAT: Final = "rh-ledger-decisions-v1"


class ChainBroken(ValueError):
    """The protocol does not verify; `sequence` names the first bad entry."""

    def __init__(self, sequence: int, reason: str) -> None:
        super().__init__(f"Decision protocol broken at entry {sequence}: {reason}")
        self.sequence = sequence
        self.reason = reason


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_hash(previous: str, sequence: int, record: Mapping[str, Any]) -> str:
    material = canonical({"previous": previous, "sequence": sequence, "record": record})
    return hashlib.sha256(material.encode()).hexdigest()


@dataclass
class DecisionLog:
    """In memory while a replay runs; written once, whole, when it is sealed."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    head: str = GENESIS

    def append(self, record: Mapping[str, Any]) -> str:
        if "fill" in record or "position" in record or "pnl" in record:
            raise ValueError("The decision protocol records decisions, never fills or results")
        sequence = len(self.entries)
        digest = entry_hash(self.head, sequence, record)
        self.entries.append(
            {"sequence": sequence, "previous": self.head, "hash": digest, "record": dict(record)}
        )
        self.head = digest
        return digest

    def lines(self) -> Iterator[str]:
        for entry in self.entries:
            yield canonical(entry)


def verify(entries: Iterable[Mapping[str, Any]]) -> tuple[int, str]:
    """(count, head) of a valid chain; raises ChainBroken otherwise."""
    previous = GENESIS
    count = 0
    for expected, entry in enumerate(entries):
        if entry.get("sequence") != expected:
            raise ChainBroken(expected, "sequence gap or reorder")
        if entry.get("previous") != previous:
            raise ChainBroken(expected, "predecessor hash mismatch")
        record = entry.get("record")
        if not isinstance(record, Mapping):
            raise ChainBroken(expected, "record missing")
        if entry_hash(previous, expected, record) != entry.get("hash"):
            raise ChainBroken(expected, "content hash mismatch")
        previous = str(entry["hash"])
        count += 1
    return count, previous


def read(path: Path) -> list[dict[str, Any]]:
    with path.open() as handle:
        return [json.loads(line) for line in handle if line.strip()]
