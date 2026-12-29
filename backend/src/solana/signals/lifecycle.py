"""The state of a signal over time, from its decisions and what followed. Pure.

A state is only ever added. The hypothetical position opens with a proven entry
and closes with a proven exit; without one it stays UNRESOLVED, whatever the time.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from src.solana.signals import execution, rejections, rules
from src.solana.signals.contracts import State

COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "WATCH": (State.OBSERVED,),
    "REVIEW": (State.UNDER_REVIEW, State.WAITING_FOR_EVIDENCE),
    "SIGNAL": (State.PAPER_SIGNAL,),
    "OPEN": (State.PAPER_OPEN, State.UNRESOLVED),
    "CLOSED": (State.PAPER_CLOSED,),
    "REJECTED": (State.REJECTED, State.EXPIRED, State.INVALIDATED),
}
COLUMN_OF: Final = {state: column for column, states in COLUMNS.items() for state in states}
Step = tuple[State, datetime, str]


def steps(
    available_at: datetime,
    decisions: Sequence[Mapping[str, Any]],
    outcome: Mapping[str, Any] | None,
    broken: tuple[datetime, str] | None = None,
) -> list[Step]:
    """Every state with its moment, in order."""
    found: list[Step] = [(State.OBSERVED, available_at, "TRIGGERED")]
    if not decisions:
        return found
    found.append((State.UNDER_REVIEW, decisions[0]["decided_at"], "CHECKS_STARTED"))
    for item in decisions:
        found.append((State(item["state"]), item["decided_at"], item["reason"]))
    if found[-1][0] is not State.PAPER_SIGNAL or outcome is None:
        return found
    if broken is not None:
        return [*found, (State.INVALIDATED, *broken)]
    settled = execution.primary(outcome)
    if settled.entry_at is None or settled.status == execution.NO_ENTRY:
        if settled.entry_at is not None:
            found.append((State.EXPIRED, settled.entry_at, f"NO_ENTRY;{settled.reason}"))
        return found
    entry = outcome["entries"][str(rules.PRIMARY["delay"])]
    if entry["status"] != execution.PROVEN:
        return found
    found.append((State.PAPER_OPEN, settled.entry_at, "ENTRY_PROVEN"))
    if settled.status == execution.PROVEN and settled.exit_at is not None:
        found.append((State.PAPER_CLOSED, settled.exit_at, "EXIT_PROVEN"))
    elif settled.status == execution.UNRESOLVED:
        delay, leave = str(rules.PRIMARY["delay"]), rules.PRIMARY["exit"]
        at = datetime.fromisoformat(outcome["exits"][delay][leave]["at"])
        found.append((State.UNRESOLVED, at, settled.reason or "EXIT_NOT_PROVEN"))
    return found


def missing(stored: Sequence[str], wanted: Sequence[Step]) -> list[Step]:
    """The steps to add. What is stored stays, even where it would now read
    differently: only what comes after it is appended."""
    states = [str(state) for state, _, _ in wanted]
    if states[: len(stored)] == list(stored):
        return list(wanted[len(stored) :])
    last = str(wanted[-1][0])
    return [] if stored and stored[-1] == last else [wanted[-1]]


def quality(document: Mapping[str, Any], outcome: Mapping[str, Any] | None) -> str:
    """COMPLETE, PARTIAL or RECONSTRUCTED: how much of a signal is measured."""
    market = document["market"]["provenance"]
    late = (
        datetime.fromisoformat(document["available_at"])
        - datetime.fromisoformat(document["signal_at"])
    ).total_seconds()
    if market["quality"] != "MEASURED" or late > rules.LIVE_SECONDS:
        return "RECONSTRUCTED"
    settled = None if outcome is None else execution.primary(outcome)
    if market["complete"] and settled is not None and settled.status == execution.PROVEN:
        return "COMPLETE"
    return "PARTIAL"


def rejection_of(
    state: State, gates: Sequence[Mapping[str, Any]], outcome: Mapping[str, Any] | None
) -> str | None:
    if COLUMN_OF[state] != "REJECTED":
        return None
    return "REQUIRED" if state is State.INVALIDATED else rejections.classify(gates, outcome)
