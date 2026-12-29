"""The versioned data contracts between evidence, decision and outcome.

Every snapshot carries its provenance: who stated it, when it was true
(`event_at`), when it could be known here (`available_at`), when it was measured
and computed, and how good, complete and fresh it is. `known_by` is the one
guard against hindsight: a snapshot that became available after the decision
raises `LookAhead` instead of being used.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

VERSION: Final = "rh-signal-contract/1"


class LookAhead(ValueError):
    """Something from after the decision was about to be used for it."""


class Status(StrEnum):
    """What one mandatory check says. Only PASS lets a signal through."""

    PASS = "PASS"
    REJECTED = "REJECTED"
    INCOMPLETE = "INCOMPLETE"
    STALE = "STALE"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class State(StrEnum):
    OBSERVED = "OBSERVED"
    UNDER_REVIEW = "UNDER_REVIEW"
    WAITING_FOR_EVIDENCE = "WAITING_FOR_EVIDENCE"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    PAPER_SIGNAL = "PAPER_SIGNAL"
    PAPER_OPEN = "PAPER_OPEN"
    PAPER_CLOSED = "PAPER_CLOSED"
    UNRESOLVED = "UNRESOLVED"
    INVALIDATED = "INVALIDATED"


@dataclass(frozen=True)
class Provenance:
    source: str
    event_at: datetime
    available_at: datetime
    measured_at: datetime | None
    computed_at: datetime
    quality: str  # MEASURED / RECONSTRUCTED / ESTIMATED / UNKNOWN
    complete: bool
    age_seconds: int | None
    version: str = VERSION


@dataclass(frozen=True)
class Snapshot:
    provenance: Provenance

    def known_by(self, moment: datetime) -> None:
        """Raises unless all of this was available at `moment`."""
        for name in ("event_at", "available_at"):
            at = getattr(self.provenance, name)
            if at > moment:
                raise LookAhead(f"{type(self).__name__}.{name} {at.isoformat()} > {moment}")


@dataclass(frozen=True)
class Tally:
    """Active intervals of a window: how many are proven, how many could still be."""

    active: int
    unknown: int
    of: int

    def at_least(self, needed: int) -> bool | None:
        if self.active >= needed:
            return True
        return None if self.active + self.unknown >= needed else False


@dataclass(frozen=True)
class MarketSnapshot(Snapshot):
    mint: str
    venue: str
    market_kind: str
    pool: str | None = None
    age_seconds: int | None = None
    age_basis: str | None = None
    price: float | None = None  # SOL per token unit, from the proven reserves
    liquidity_lamports: int | None = None
    liquidity_usd: float | None = None
    steps: Tally | None = None  # five-minute intervals of the last hour
    hours: Tally | None = None  # of the last day
    market_class: str = "UNKNOWN"
    phase: str = "UNKNOWN"
    figures: Mapping[str, Any] = field(default_factory=dict)
    market_intelligence: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WalletSnapshot(Snapshot):
    address: str
    group: str
    prior_closed: int
    prior_net: int
    prior_net_without_top: int
    known_then: bool
    bought_lamports: int = 0

    @property
    def record(self) -> str:
        """POSITIVE counts only what this memory really held at the signal."""
        if self.prior_closed == 0:
            return "NONE"
        if not self.known_then:
            return "IMPORTED_LATER"
        if self.prior_closed < 3:
            return "SHORT"
        return "POSITIVE" if self.prior_net > 0 else "NOT_POSITIVE"


@dataclass(frozen=True)
class SecuritySnapshot(Snapshot):
    status: Status
    reasons: Sequence[str] = ()
    facts: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionEstimate(Snapshot):
    """What an entry at the decision would face: from the state proven then."""

    size: int
    state: Sequence[int] | None
    impact: float | None
    round_trip_cost: int | None  # buy and sell at the same state, standard costs
    realistic_size: int | None
    reason: str | None = None


@dataclass(frozen=True)
class StrategyEvidence(Snapshot):
    """The strategy's own closed cases before the decision."""

    strategy: str
    market_class: str
    cases: int
    tokens: int
    mean: int | None
    low: int | None
    profit_factor: float | None
    average_win: int | None
    average_loss: int | None
    unresolved: int = 0
    high: int | None = None


@dataclass(frozen=True)
class SignalCandidate:
    key: str
    strategy: str
    variant: str
    mint: str
    signal_at: datetime
    available_at: datetime
    episode: str
    trigger: str
    lead: str | None
    wallets: Sequence[WalletSnapshot]
    market: MarketSnapshot
    security: SecuritySnapshot
    execution: ExecutionEstimate
    features: Mapping[str, Any]
    conditions: Sequence[Mapping[str, Any]] = ()  # the strategy's own, beyond the gates
    dependence: Sequence[str] = ()

    def known_by(self, moment: datetime) -> None:
        if self.signal_at > moment:
            raise LookAhead(f"signal_at {self.signal_at.isoformat()} > {moment.isoformat()}")
        for item in (self.market, self.security, self.execution, *self.wallets):
            item.known_by(moment)

    @property
    def groups(self) -> tuple[str, ...]:
        return tuple(sorted({w.group for w in self.wallets}))


@dataclass(frozen=True)
class SignalDecision:
    key: str
    state: State
    reason: str
    decided_at: datetime
    mode: str  # LIVE / RECONSTRUCTED
    gates: Sequence[Mapping[str, Any]]
    score: float
    score_possible: int
    components: Sequence[Mapping[str, Any]]
    agents: Sequence[Mapping[str, Any]]
    valid_until: datetime
    rules_version: str
    expected: Mapping[str, Any]


@dataclass(frozen=True)
class SignalOutcome:
    key: str
    entries: Mapping[str, Any]
    exits: Mapping[str, Any]
    horizons: Mapping[str, Any]
    path: Sequence[Sequence[float]]
    resolved: bool


def plain(value: Any) -> Any:
    """JSON-ready: times as ISO text, tuples as lists."""
    if hasattr(value, "__dataclass_fields__"):
        return plain(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value
