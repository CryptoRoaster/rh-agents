"""What an agent may know at a decision instant, and nothing later.

A `CaseView` is built once per (launch, decision instant, knowledge mode) and is
the only thing a specialist's offline capability receives. It never contains an
outcome, never an observation known after the instant, and never a count of
what will arrive later. Two knowledge modes, never mixed:

- `STRICT` (default): an item is admitted when this system *knew* it by the
  instant (`known_at <= decision_at`). This is what a live run could have used.
- `ONCHAIN_RECONSTRUCTED`: wallet funding is also admitted when it *happened*
  on chain by the instant, even if this system learned it later. Labelled as
  reconstruction everywhere; it answers "what did the chain already show",
  never "what could we have known".

Observations from the discovery stream (claims, our own reads, checks, scores)
are admitted by `known_at` in both modes: their event time is not recorded
separately, and a read cannot have been known before it was made.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from src.offline.contract import Bundle, Checkpoint, FundingEdge, Launch, Observation


class KnowledgeMode(StrEnum):
    STRICT = "STRICT"
    ONCHAIN_RECONSTRUCTED = "ONCHAIN_RECONSTRUCTED"


# Roles in the wallet memory that make an address a launch creator.
CREATOR_ROLES: Final = frozenset({"CURVE_CREATOR", "EVENT_CREATOR", "CREATE_SIGNER_CLAIMED"})
MAX_INDIRECT: Final = 25


@dataclass(frozen=True)
class FundingView:
    """The creator's funding as admissible at the instant."""

    wallet_memory_available: bool
    # The newest admissible analysis checkpoint of the creator, if any.
    checkpoint: Checkpoint | None
    incoming: tuple[FundingEdge, ...]
    # Other creators (known by the instant) that a funder of this creator funded.
    shared_funders: tuple[tuple[str, int], ...]
    # Funders of the direct funders (two hops), as (funder, via): evidenced
    # edges only, at most `MAX_INDIRECT` of them, never deeper.
    indirect: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Creator:
    address: str
    # MEASURED (our curve read) or PROVIDER_STATED (the creation claim).
    basis: str
    known_at: datetime


def creator_at(observations: Iterable[Observation], at: datetime) -> Creator | None:
    """The creator as known by the instant: our own curve read wins over the claim."""
    measured: Creator | None = None
    stated: Creator | None = None
    for item in observations:
        if item.known_at > at:
            continue
        address = item.facts.get("creator")
        if not isinstance(address, str) or not address:
            continue
        if item.kind == "CURVE_READ" and item.status == "DECODED" and measured is None:
            measured = Creator(address, "MEASURED", item.known_at)
        elif item.kind == "NEW_TOKEN_CLAIM" and stated is None:
            stated = Creator(address, "PROVIDER_STATED", item.known_at)
    return measured or stated


@dataclass(frozen=True)
class CaseView:
    launch: Launch
    decision_at: datetime
    mode: KnowledgeMode
    observations: tuple[Observation, ...]
    creator: Creator | None
    # Launches by the same creator first detected strictly before the instant.
    prior_creator_launches: int
    funding: FundingView

    def all(self, kind: str) -> tuple[Observation, ...]:
        return tuple(item for item in self.observations if item.kind == kind)

    def latest(self, kind: str) -> Observation | None:
        found = self.all(kind)
        return found[-1] if found else None

    def age(self, item: Observation) -> timedelta:
        return self.decision_at - item.known_at


def admitted(observations: Iterable[Observation], at: datetime) -> tuple[Observation, ...]:
    return tuple(
        sorted(
            (item for item in observations if item.known_at <= at),
            key=lambda item: (item.known_at, item.kind),
        )
    )


def _edge_admitted(edge: FundingEdge, at: datetime, mode: KnowledgeMode) -> bool:
    if edge.is_fixture:
        return False
    if mode == KnowledgeMode.STRICT:
        return edge.known_at is not None and edge.known_at <= at
    return edge.occurred_at is not None and edge.occurred_at <= at


class Index:
    """Per-bundle lookups, built once; every query is bounded by an instant."""

    def __init__(self, bundle: Bundle) -> None:
        self.bundle = bundle
        # Every creator reading of every launch, with the instant it was known, so a
        # "prior launches" count can only see attributions made by then.
        self.by_creator: dict[str, list[tuple[Launch, datetime]]] = {}
        for launch in bundle.launches:
            for item in launch.observations:
                address = item.facts.get("creator")
                if item.kind in {"CURVE_READ", "NEW_TOKEN_CLAIM"} and isinstance(address, str):
                    self.by_creator.setdefault(address, []).append((launch, item.known_at))
        self.creator_roles: dict[str, list[datetime | None]] = {}
        for role in bundle.wallet.creator_roles:
            if role.role in CREATOR_ROLES:
                self.creator_roles.setdefault(role.address, []).append(role.known_at)
        self.incoming: dict[str, list[FundingEdge]] = {}
        self.outgoing: dict[str, list[FundingEdge]] = {}
        for edge in bundle.wallet.funding_edges:
            self.incoming.setdefault(edge.target, []).append(edge)
            self.outgoing.setdefault(edge.source, []).append(edge)
        self.checkpoints: dict[str, list[Checkpoint]] = {}
        for checkpoint in bundle.wallet.checkpoints:
            self.checkpoints.setdefault(checkpoint.address, []).append(checkpoint)

    def _creator_known(self, address: str, at: datetime, mode: KnowledgeMode) -> bool:
        if mode == KnowledgeMode.STRICT:
            return any(
                known is not None and known <= at for known in self.creator_roles.get(address, [])
            )
        return address in self.creator_roles

    def wallet_available(self, at: datetime) -> bool:
        """Whether a wallet memory was available at `at` (point in time, not bundle-wide)."""
        wallet = self.bundle.wallet
        return wallet.available and (wallet.available_since is None or wallet.available_since <= at)

    def funding(self, creator: str | None, at: datetime, mode: KnowledgeMode) -> FundingView:
        available = self.wallet_available(at)
        if creator is None or not available:
            return FundingView(available, None, (), ())
        checkpoints = [
            item
            for item in self.checkpoints.get(creator, [])
            if not item.is_fixture and item.known_at is not None and item.known_at <= at
        ]
        checkpoint = max(checkpoints, key=lambda item: item.known_at or at) if checkpoints else None
        incoming = tuple(
            sorted(
                (edge for edge in self.incoming.get(creator, []) if _edge_admitted(edge, at, mode)),
                key=lambda edge: (edge.occurred_at or at, edge.source),
            )
        )
        shared: list[tuple[str, int]] = []
        for funder in sorted({edge.source for edge in incoming}):
            others = {
                edge.target
                for edge in self.outgoing.get(funder, [])
                if edge.target != creator
                and _edge_admitted(edge, at, mode)
                and self._creator_known(edge.target, at, mode)
            }
            if others:
                shared.append((funder, len(others)))
        indirect = sorted(
            {
                (edge.source, via)
                for via in {edge.source for edge in incoming}
                for edge in self.incoming.get(via, [])
                if edge.source != creator and _edge_admitted(edge, at, mode)
            }
        )[:MAX_INDIRECT]
        return FundingView(available, checkpoint, incoming, tuple(shared), tuple(indirect))

    def view(self, launch: Launch, at: datetime, mode: KnowledgeMode) -> CaseView:
        if at < launch.first_detected_at:
            raise ValueError("A decision cannot precede the launch's own detection")
        observations = admitted(launch.observations, at)
        creator = creator_at(observations, at)
        prior = 0
        if creator is not None:
            prior = len(
                {
                    other.launch_id
                    for other, known in self.by_creator.get(creator.address, [])
                    if other.launch_id != launch.launch_id
                    and other.first_detected_at < at
                    and known <= at
                }
            )
        return CaseView(
            launch=launch,
            decision_at=at,
            mode=mode,
            observations=observations,
            creator=creator,
            prior_creator_launches=prior,
            funding=self.funding(None if creator is None else creator.address, at, mode),
        )


def withheld(launch: Launch, at: datetime) -> dict[str, int]:
    """Observations that exist but were not known yet: protocol coverage only, never an input."""
    later: dict[str, int] = {}
    for item in launch.observations:
        if item.known_at > at:
            later[item.kind] = later.get(item.kind, 0) + 1
    return dict(sorted(later.items()))


def offsets(values: Sequence[int]) -> tuple[timedelta, ...]:
    if not values or any(value < 0 for value in values) or len(set(values)) != len(values):
        raise ValueError("Decision offsets must be distinct, non-negative seconds")
    return tuple(timedelta(seconds=value) for value in sorted(values))
