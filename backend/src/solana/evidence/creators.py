"""Creator histories and funding links, point-in-time and bounded.

Built on the wallet memory's evidenced relations (`wi_edges`, exported as
funding edges) and its rules (`src.solana.wallets.graph` bounds live queries
the same way). Two distinctions are kept everywhere:

- **direct / indirect**: a funder that sent value to the creator (depth 1), or
  one that funded such a funder (depth 2). Deeper links are never followed
  (`HARD_MAX_DEPTH`).
- **evidenced / hypothesis**: a link made of evidenced value edges
  (FUNDING_PROVEN, SOL_TRANSFER) is EVIDENCED. A statement *about* the creators
  that such links suggest — two creators sharing a funder, a funder close in
  time to a launch — is a HYPOTHESIS: it is listed with the edges it rests on
  and never becomes a finding of common control.

Coverage is part of every answer. A creator whose history was not analysed is
UNKNOWN, a partial history is PARTIAL; neither is ever "no funder", and no
result claims a complete history it does not have.

Expansion is bounded by depth, nodes, fan-out per node, edges and a request
budget for nodes whose edges would still have to be fetched; every limit
reached stops the walk and is reported as `truncated` with the reason. A node
with more edges than the fan-out is a potential hub: shown, never expanded.
"""

from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal

RULES_VERSION: Final = "creators-v1"
HARD_MAX_DEPTH: Final = 2
EVIDENCED_RELATIONS: Final = frozenset({"FUNDING_PROVEN", "SOL_TRANSFER"})
COMPLETE_COVERAGE: Final = frozenset({"COMPLETE", "HISTORY_COMPLETE"})
# A funding edge this close before a launch is listed as "funded just before".
FUNDED_BEFORE_LAUNCH: Final = timedelta(hours=1)
Mode = Literal["STRICT", "ONCHAIN_RECONSTRUCTED"]


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    relation: str
    occurred_at: datetime | None
    known_at: datetime | None
    evidence_quality: str | None = None
    is_fixture: bool = False


@dataclass(frozen=True)
class ExpansionLimits:
    max_depth: int = 2
    max_nodes: int = 60
    max_fanout: int = 25
    max_edges: int = 200
    # Nodes whose edges are not in memory yet and would cost a fetch each.
    max_fetches: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.max_depth <= HARD_MAX_DEPTH:
            raise ValueError(f"max_depth must be 1..{HARD_MAX_DEPTH}")
        for name in ("max_nodes", "max_fanout", "max_edges"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be positive")
        if self.max_fetches < 0:
            raise ValueError("max_fetches cannot be negative")


def admitted(edge: Edge, at: datetime, mode: Mode) -> bool:
    if edge.is_fixture or edge.relation not in EVIDENCED_RELATIONS:
        return False
    if mode == "STRICT":
        return edge.known_at is not None and edge.known_at <= at
    return edge.occurred_at is not None and edge.occurred_at <= at


@dataclass
class Expansion:
    root: str
    at: datetime
    mode: Mode
    links: list[dict[str, Any]] = field(default_factory=list)
    hypotheses: list[dict[str, Any]] = field(default_factory=list)
    hubs: list[str] = field(default_factory=list)
    truncated: list[str] = field(default_factory=list)
    fetches_needed: list[str] = field(default_factory=list)
    nodes: int = 1
    edges_read: int = 0
    coverage: str = "UNKNOWN"

    def report(self) -> dict[str, Any]:
        return {
            "rules": RULES_VERSION,
            "root": self.root,
            "at": self.at.isoformat(),
            "knowledge_mode": self.mode,
            "coverage": self.coverage,
            "complete_history_claimed": self.coverage in COMPLETE_COVERAGE,
            "direct": [link for link in self.links if link["kind"] == "DIRECT"],
            "indirect": [link for link in self.links if link["kind"] == "INDIRECT"],
            "hypotheses": self.hypotheses,
            "hubs": self.hubs,
            "truncated": self.truncated,
            "fetches_needed": self.fetches_needed,
            "nodes": self.nodes,
            "edges_read": self.edges_read,
        }


def expand(
    root: str,
    incoming: dict[str, list[Edge]],
    outgoing: dict[str, list[Edge]],
    *,
    at: datetime,
    mode: Mode = "STRICT",
    limits: ExpansionLimits | None = None,
    coverage: dict[str, str | None] | None = None,
    known_creators: Iterable[str] = (),
    services: Iterable[str] = (),
    in_memory: Iterable[str] | None = None,
) -> Expansion:
    """The funders of `root` up to two hops back, and what other creators they funded."""
    limits = limits or ExpansionLimits()
    coverage = coverage or {}
    service = set(services)
    creators = set(known_creators) - {root}
    memory = None if in_memory is None else set(in_memory)
    result = Expansion(root=root, at=at, mode=mode)
    result.coverage = _coverage(coverage.get(root))
    seen = {root}
    queue: deque[tuple[str, int, tuple[Edge, ...]]] = deque([(root, 0, ())])
    while queue:
        node, depth, path = queue.popleft()
        if depth >= limits.max_depth:
            continue
        if memory is not None and node not in memory:
            if len(result.fetches_needed) >= limits.max_fetches:
                result.truncated.append(f"FETCH_BUDGET:{node}")
                continue
            result.fetches_needed.append(node)
            continue  # its edges are not here; a fetch would be needed first
        edges = [edge for edge in incoming.get(node, []) if admitted(edge, at, mode)]
        if len(edges) > limits.max_fanout and node != root:
            result.hubs.append(node)
            continue
        for edge in sorted(edges, key=lambda item: (item.occurred_at or at, item.source))[
            : limits.max_fanout
        ]:
            if result.edges_read >= limits.max_edges:
                result.truncated.append("MAX_EDGES")
                queue.clear()
                break
            result.edges_read += 1
            hop = (*path, edge)
            result.links.append(
                {
                    "funder": edge.source,
                    "target": edge.target,
                    "depth": depth + 1,
                    "kind": "DIRECT" if depth == 0 else "INDIRECT",
                    "status": "EVIDENCED",
                    "relations": [item.relation for item in hop],
                    "occurred_at": [_iso(item.occurred_at) for item in hop],
                    "known_at": [_iso(item.known_at) for item in hop],
                    "funder_is_service": edge.source in service,
                }
            )
            if edge.source in seen or edge.source in service:
                continue  # a cycle is walked once; a service is never expanded
            if result.nodes >= limits.max_nodes:
                result.truncated.append("MAX_NODES")
                queue.clear()
                break
            seen.add(edge.source)
            result.nodes += 1
            queue.append((edge.source, depth + 1, hop))
    if len(incoming.get(root, [])) > limits.max_fanout:
        result.truncated.append("ROOT_FANOUT")
    # What the funders also funded: other known creators. A hypothesis only.
    for link in result.links:
        funder = link["funder"]
        if funder in service or funder in result.hubs:
            continue
        others = sorted(
            {
                edge.target
                for edge in outgoing.get(funder, [])
                if edge.target in creators and admitted(edge, at, mode)
            }
        )
        if others:
            result.hypotheses.append(
                {
                    "code": "SHARED_FUNDER",
                    "status": "HYPOTHESIS",
                    "funder": funder,
                    "depth": link["depth"],
                    "other_creators": others[:20],
                    "other_creators_total": len(others),
                    "rests_on": "evidenced funding edges; common control is not shown",
                }
            )
    return result


def _coverage(value: str | None) -> str:
    if value is None:
        return "UNKNOWN"
    return "COMPLETE" if value in COMPLETE_COVERAGE else "PARTIAL"


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def funded_before_launch(
    incoming: Sequence[Edge], launched_at: datetime, *, at: datetime, mode: Mode = "STRICT"
) -> list[dict[str, Any]]:
    """Evidenced funding that reached the creator within the hour before a launch."""
    found = []
    for edge in incoming:
        if not admitted(edge, at, mode) or edge.occurred_at is None:
            continue
        lead = launched_at - edge.occurred_at
        if timedelta(0) <= lead <= FUNDED_BEFORE_LAUNCH:
            found.append(
                {
                    "funder": edge.source,
                    "relation": edge.relation,
                    "lead_seconds": round(lead.total_seconds(), 3),
                    "status": "EVIDENCED",
                }
            )
    return found


def history(
    creator: str,
    launches: Sequence[tuple[str, datetime, datetime]],
    *,
    at: datetime,
) -> dict[str, Any]:
    """The creator's launches as known at `at`: (launch id, detected at, attributed at).

    Only launches first detected before `at` *and* attributed to the creator by
    `at` count. Cadence is the time between consecutive launches; no outcome of
    any earlier launch is read here (that would be later knowledge).
    """
    known = sorted(
        (detected, launch_id)
        for launch_id, detected, attributed in launches
        if detected <= at and attributed <= at
    )
    gaps = [
        round((later - earlier).total_seconds(), 3)
        for (earlier, _), (later, _) in zip(known, known[1:], strict=False)
    ]
    return {
        "rules": RULES_VERSION,
        "creator": creator,
        "launches_known": len(known),
        "repeat_creator": len(known) > 1,
        "min_seconds_between_launches": min(gaps) if gaps else None,
        "coverage": "OBSERVED_RUNS_ONLY",
        "note": "launches seen by this observer only; launches outside its runs are unknown",
    }


__all__ = [
    "EVIDENCED_RELATIONS",
    "HARD_MAX_DEPTH",
    "RULES_VERSION",
    "Edge",
    "Expansion",
    "ExpansionLimits",
    "admitted",
    "expand",
    "funded_before_launch",
    "history",
]
