"""Holder evidence over time: concentration at detection, and how it changed.

A holder read (`getTokenLargestAccounts` + owner resolution) sees the largest
token accounts only, so it measures concentration, never a holder count. Every
result says so (`scope`). From a series of reads of one launch this module
derives, point-in-time (only reads known by the instant):

- **at detection**: the first read, if it was taken within
  `DETECTION_READ_WITHIN` of first detection; a later first read is reported
  with its delay, never presented as the state at detection;
- **change**: top-1 / top-10 share (bonding curve excluded) and the curve's
  own share, first versus latest read, with a direction only beyond
  `TREND_THRESHOLD`;
- **creator**: whether the creator entered or left the largest holders;
- **coverage**: reads, unresolved owners, and the reasons a series cannot say
  more (`SINGLE_READ`, `LARGEST_ACCOUNTS_ONLY`, `FIRST_READ_LATE`).

`EARLY_SCHEDULE` is the proposed follow-up schedule for the next collection
(`src.solana.evidence.collection`); nothing here takes a read.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

RULES_VERSION: Final = "holders-v1"
DETECTION_READ_WITHIN: Final = timedelta(seconds=60)
TREND_THRESHOLD: Final = Decimal("0.05")
# Seconds after first detection at which a follow-up holder read is proposed.
EARLY_SCHEDULE: Final = (20, 60, 180, 420, 900)


@dataclass(frozen=True)
class HolderRead:
    known_at: datetime
    slot: int | None
    top1_share: Decimal | None
    top10_share: Decimal | None
    curve_held_share: Decimal | None
    creator_among_top: bool | None
    owners_unknown: int
    accounts_seen: int
    scope: str
    source_ref: str  # which stored row this came from (kind:source:known_at)


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def from_facts(facts: dict[str, Any], *, known_at: datetime, source_ref: str) -> HolderRead:
    """A holder read from the stored facts of one HOLDER_READ observation."""
    slot = facts.get("slot")
    unknown = facts.get("owners_unknown")
    seen = facts.get("accounts_seen")
    return HolderRead(
        known_at=known_at,
        slot=slot if isinstance(slot, int) else None,
        top1_share=_decimal(facts.get("top1_share_excl_curve")),
        top10_share=_decimal(facts.get("top10_share_excl_curve")),
        curve_held_share=_decimal(facts.get("curve_held_share")),
        creator_among_top=facts.get("creator_among_top")
        if isinstance(facts.get("creator_among_top"), bool)
        else None,
        owners_unknown=unknown if isinstance(unknown, int) else 0,
        accounts_seen=seen if isinstance(seen, int) else 0,
        scope=str(facts.get("scope") or "UNKNOWN"),
        source_ref=source_ref,
    )


def _direction(first: Decimal | None, last: Decimal | None) -> str:
    if first is None or last is None:
        return "UNKNOWN"
    delta = last - first
    if delta >= TREND_THRESHOLD:
        return "RISING"
    if delta <= -TREND_THRESHOLD:
        return "FALLING"
    return "STABLE"


def _delta(first: Decimal | None, last: Decimal | None) -> str | None:
    return None if first is None or last is None else str(last - first)


def series(reads: list[HolderRead], *, detected_at: datetime, at: datetime) -> dict[str, Any]:
    """The holder picture of one launch as known at `at`."""
    known = sorted(
        (item for item in reads if item.known_at <= at),
        key=lambda item: (item.known_at, item.slot or 0),
    )
    gaps: list[str] = []
    if not known:
        return {
            "rules": RULES_VERSION,
            "basis": "DERIVED",
            "reads": 0,
            "at_detection": None,
            "gaps": ["NO_HOLDER_READ_KNOWN"],
        }
    first, last = known[0], known[-1]
    delay = first.known_at - detected_at
    at_detection = None
    if delay <= DETECTION_READ_WITHIN:
        at_detection = {
            "top10_share": None if first.top10_share is None else str(first.top10_share),
            "top1_share": None if first.top1_share is None else str(first.top1_share),
            "read_delay_seconds": round(delay.total_seconds(), 3),
        }
    else:
        gaps.append("FIRST_READ_LATE")
    if len(known) == 1:
        gaps.append("SINGLE_READ")
    if any(item.scope != "ALL_HOLDERS" for item in known):
        gaps.append("LARGEST_ACCOUNTS_ONLY")
    if any(item.owners_unknown for item in known):
        gaps.append("OWNERS_PARTLY_UNRESOLVED")
    creator: str
    if first.creator_among_top is None or last.creator_among_top is None:
        creator = "UNKNOWN"
    elif first.creator_among_top == last.creator_among_top:
        creator = "AMONG_TOP" if last.creator_among_top else "NOT_AMONG_TOP"
    else:
        creator = "ENTERED_TOP" if last.creator_among_top else "LEFT_TOP"
    return {
        "rules": RULES_VERSION,
        "basis": "DERIVED",
        "inputs_basis": "MEASURED",
        "reads": len(known),
        "first_read_delay_seconds": round(delay.total_seconds(), 3),
        "span_seconds": round((last.known_at - first.known_at).total_seconds(), 3),
        "at_detection": at_detection,
        "latest_top10_share": None if last.top10_share is None else str(last.top10_share),
        "latest_age_seconds": round((at - last.known_at).total_seconds(), 3),
        "top10_change": _delta(first.top10_share, last.top10_share),
        "top10_direction": _direction(first.top10_share, last.top10_share)
        if len(known) > 1
        else "UNKNOWN",
        "top1_change": _delta(first.top1_share, last.top1_share),
        "curve_held_change": _delta(first.curve_held_share, last.curve_held_share),
        "max_top10_share": max(
            (str(item.top10_share) for item in known if item.top10_share is not None),
            key=Decimal,
            default=None,
        ),
        "creator_among_top": creator,
        "scope": sorted({item.scope for item in known}),
        "gaps": gaps,
        "evidence": [item.source_ref for item in known[-8:]],
    }


def schedule(detected_at: datetime) -> list[datetime]:
    """When follow-up reads would be due, per `EARLY_SCHEDULE` (a proposal only)."""
    return [detected_at + timedelta(seconds=offset) for offset in EARLY_SCHEDULE]


__all__ = [
    "DETECTION_READ_WITHIN",
    "EARLY_SCHEDULE",
    "RULES_VERSION",
    "TREND_THRESHOLD",
    "HolderRead",
    "from_facts",
    "schedule",
    "series",
]
