"""Bounded local queries over evidenced wallet relations (`wi_edges`). No RPC.

Every query is limited in depth (at most two hops, enforced), nodes, edges,
edges read per node, result size and wall time; a limit reached is reported
as `truncated` with the reason, never silently. Traversal keeps a visited
set, so a cycle (A → B → A) is walked once. A service wallet (exchange,
bridge, program …: `wi_service_labels`) is shown but never expanded and never
counts as a common funder or common target: thousands of unrelated wallets
share an exchange, which says nothing about common control.

An address with more evidenced relations than `per_node_edges` that is not a
labelled service is reported as a potential **hub** (an unlabelled large
distributor): it is shown, never expanded beyond the root, never a path's
middle and never a common funder. It is not classified as an exchange.

Only edges that exist are returned: an empty result means "no evidenced
relation in the memory", not "no relation on chain".

Time: every query is bounded twice. `setup_seconds` bounds waiting for a query
slot (at most `MAX_CONCURRENT_QUERIES` graph queries run at once), the pool,
the connection and the session setup (`BUSY` / `CONNECTION_TIMEOUT`);
`timeout_seconds` then bounds the query work (`TIMEOUT`, client-side and as the
server's `statement_timeout`). A cut-off query yields an empty, explicitly
truncated result — never a guess and never a 500.
"""

import asyncio
import contextlib
import weakref
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.address import canonical
from src.solana.wallets.rules import CHAIN, FUNDING_RELATIONS, Relation
from src.solana.wallets.sql import edges
from src.solana.wallets.store import service_addresses

HARD_MAX_DEPTH: Final = 2
MAX_CONCURRENT_QUERIES: Final = 3
QUERY_CANCELED: Final = "57014"  # PostgreSQL SQLSTATE of a statement timeout
Direction = Literal["in", "out", "both"]


class GraphLimitError(ValueError):
    """A requested limit is above the hard bound."""


@dataclass(frozen=True)
class GraphLimits:
    max_depth: int = 2
    max_nodes: int = 200
    max_edges: int = 500
    per_node_edges: int = 100
    max_paths: int = 20
    timeout_seconds: float = 2.0
    setup_seconds: float = 1.0


HARD_LIMITS: Final = GraphLimits()
DEFAULT_LIMITS: Final = GraphLimits()


def checked(limits: GraphLimits) -> GraphLimits:
    for name, value in asdict(limits).items():
        if value <= 0 or value > getattr(HARD_LIMITS, name):
            raise GraphLimitError(f"{name}={value} is outside 1..{getattr(HARD_LIMITS, name)}")
    return limits


def _iso(value: datetime | None) -> str | None:
    """UTC ISO text with fixed precision (SQLite returns naive UTC values), so
    two timestamps also compare correctly as text."""
    if value is None:
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat(timespec="microseconds")


def _edge_json(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "source": row.source_address,
        "target": row.target_address,
        "relation": row.relation,
        "asset": row.asset,
        "amount_raw": None if row.amount_raw is None else str(int(row.amount_raw)),
        "signature": row.signature,
        "instruction_index": row.instruction_index,
        "inner_instruction_index": row.inner_instruction_index,
        "slot": row.slot,
        "occurred_at": _iso(row.occurred_at),
        "known_at": _iso(row.known_at),
        "finality": row.finality,
        "evidence_quality": row.evidence_quality,
        "is_fixture": row.is_fixture,
    }


async def _services(
    session: AsyncSession, addresses: Iterable[str], as_of: datetime | None
) -> set[str]:
    """Service roles as they stood at `as_of`: no later role reaches back."""
    return await service_addresses(session, addresses, as_of=as_of)


async def _timeout(session: AsyncSession, seconds: float) -> None:
    if session.bind.dialect.name == "postgresql":
        await session.execute(text(f"SET LOCAL statement_timeout = {int(seconds * 1000)}"))


_SLOTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


def _slots() -> asyncio.Semaphore:
    """The query slots of the running event loop (a semaphore is loop-bound)."""
    loop = asyncio.get_running_loop()
    slots = _SLOTS.get(loop)
    if slots is None:
        slots = _SLOTS[loop] = asyncio.Semaphore(MAX_CONCURRENT_QUERIES)
    return slots


def _is_statement_timeout(error: DBAPIError) -> bool:
    return getattr(error.orig, "sqlstate", None) == QUERY_CANCELED


class _Unread(Exception):
    """The memory could not be read within its bounds; `reason` says which."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _bounded[T](
    sessions: async_sessionmaker[AsyncSession],
    limits: GraphLimits,
    work: Callable[[AsyncSession], Awaitable[T]],
) -> T:
    """Run `work` in one read transaction under both time bounds, or raise `_Unread`.

    The slot, the pool, the connection and `SET LOCAL statement_timeout` must be
    ready within `setup_seconds`; the work then has `timeout_seconds`. Closing
    (the rollback that returns the connection) has its own bound: a connection
    that does not close in time is invalidated, never returned to the pool.
    """
    slots = _slots()
    try:
        await asyncio.wait_for(slots.acquire(), timeout=limits.setup_seconds)
    except TimeoutError:
        raise _Unread("BUSY") from None
    try:
        session = sessions()
        try:
            try:
                async with asyncio.timeout(limits.setup_seconds):
                    await session.connection()  # pool wait and connect happen here
                    await _timeout(session, limits.timeout_seconds)
            except (TimeoutError, PoolTimeout):
                raise _Unread("CONNECTION_TIMEOUT") from None
            try:
                async with asyncio.timeout(limits.timeout_seconds):
                    return await work(session)
            except TimeoutError:
                raise _Unread("TIMEOUT") from None
            except DBAPIError as error:
                if _is_statement_timeout(error):
                    raise _Unread("TIMEOUT") from None
                raise
        finally:
            try:
                async with asyncio.timeout(limits.timeout_seconds):
                    await session.close()
            except Exception:
                # A connection that cannot be closed cleanly (timeout, or a
                # driver error after a cancelled statement) is dropped, never
                # pooled; a failure to drop it must not hide the query's outcome.
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(limits.timeout_seconds):
                        await session.invalidate()
    finally:
        slots.release()


_UNREAD_NOTE: Final = {
    "TIMEOUT": "The query timed out: nothing can be said about relations from this result.",
    "CONNECTION_TIMEOUT": (
        "The memory could not be reached in time: nothing can be said about relations "
        "from this result."
    ),
    "BUSY": (
        "Too many graph queries at once: nothing can be said about relations from this result."
    ),
}


def _filters(
    relations: Sequence[Relation] | None,
    since: datetime | None,
    until: datetime | None,
    as_of: datetime | None,
) -> list[Any]:
    clauses: list[Any] = [edges.c.chain == CHAIN]
    if relations:
        clauses.append(edges.c.relation.in_([item.value for item in relations]))
    if since is not None:
        clauses.append(edges.c.occurred_at >= since)
    if until is not None:
        clauses.append(edges.c.occurred_at <= until)
    if as_of is not None:
        clauses.append(edges.c.known_at <= as_of)
    return clauses


async def _edges_of(
    session: AsyncSession,
    address: str,
    direction: Direction,
    clauses: list[Any],
    limit: int,
) -> tuple[list[Any], bool]:
    rows: list[Any] = []
    truncated = False
    sides = {"out": [edges.c.source_address], "in": [edges.c.target_address]}.get(
        direction, [edges.c.source_address, edges.c.target_address]
    )
    for column in sides:
        found = (
            await session.execute(
                select(edges)
                .where(column == address, *clauses)
                .order_by(edges.c.occurred_at, edges.c.id)
                .limit(limit + 1)
            )
        ).all()
        if len(found) > limit:
            truncated = True
            found = found[:limit]
        rows.extend(found)
    return rows, truncated


async def neighbourhood(
    sessions: async_sessionmaker[AsyncSession],
    address: str,
    *,
    depth: int = 1,
    direction: Direction = "both",
    relations: Sequence[Relation] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    as_of: datetime | None = None,
    limits: GraphLimits = DEFAULT_LIMITS,
) -> dict[str, Any]:
    canonical(address)
    limits = checked(limits)
    if not 1 <= depth <= min(limits.max_depth, HARD_MAX_DEPTH):
        raise GraphLimitError(f"depth must be 1..{min(limits.max_depth, HARD_MAX_DEPTH)}")

    async def walk(session: AsyncSession) -> dict[str, Any]:
        clauses = _filters(relations, since, until, as_of)
        nodes: dict[str, dict[str, Any]] = {address: {"address": address, "depth": 0}}
        found_edges: dict[str, dict[str, Any]] = {}
        reasons: list[str] = []
        frontier = [address]
        full = False  # a global limit was reached: stop querying altogether
        for level in range(1, depth + 1):
            if full:
                break
            services = await _services(session, frontier, as_of)
            next_frontier: list[str] = []
            for node in frontier:
                if full:
                    break
                nodes[node]["service"] = node in services
                if node in services and node != address:
                    nodes[node]["expanded"] = False
                    continue
                nodes[node]["expanded"] = True
                rows, cut = await _edges_of(
                    session, node, direction, clauses, limits.per_node_edges
                )
                hub = cut and node not in services
                nodes[node]["hub"] = hub
                if cut:
                    reasons.append(f"PER_NODE_EDGE_LIMIT:{node}")
                if hub and node != address:
                    # An unlabelled large distributor: shown, not expanded. Only
                    # its edges to nodes already returned are kept.
                    nodes[node]["expanded"] = False
                    reasons.append(f"POTENTIAL_HUB:{node}")
                    for row in rows:
                        other = (
                            row.target_address if row.source_address == node else row.source_address
                        )
                        if other in nodes and len(found_edges) < limits.max_edges:
                            found_edges.setdefault(str(row.id), _edge_json(row))
                    continue
                for row in rows:
                    if len(found_edges) >= limits.max_edges:
                        reasons.append("MAX_EDGES")
                        full = True
                        break
                    other = row.target_address if row.source_address == node else row.source_address
                    if other not in nodes:
                        if len(nodes) >= limits.max_nodes:
                            reasons.append("MAX_NODES")
                            full = True
                            break
                        nodes[other] = {"address": other, "depth": level}
                        next_frontier.append(other)
                    # Only edges whose both ends are returned; a cycle is walked once.
                    found_edges.setdefault(str(row.id), _edge_json(row))
            frontier = next_frontier
        for node in await _services(session, nodes, as_of):
            nodes[node]["service"] = True
        for item in nodes.values():
            item.setdefault("service", False)
            item.setdefault("expanded", False)
            item.setdefault("hub", None)  # None: not read, so not known
        return {
            "root": address,
            "depth": depth,
            "direction": direction,
            "nodes": list(nodes.values()),
            "edges": list(found_edges.values()),
            "truncated": bool(reasons),
            "truncation_reasons": sorted(set(reasons))[:20],
            "limits": asdict(limits),
            "note": "Only evidenced relations held in the memory; empty is not 'none on chain'.",
        }

    try:
        return await _bounded(sessions, limits, walk)
    except _Unread as unread:
        return {
            "root": address,
            "depth": depth,
            "direction": direction,
            "nodes": [],
            "edges": [],
            "truncated": True,
            "truncation_reasons": [unread.reason],
            "limits": asdict(limits),
            "note": _UNREAD_NOTE[unread.reason],
        }


async def paths(
    sessions: async_sessionmaker[AsyncSession],
    source: str,
    target: str,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    as_of: datetime | None = None,
    limits: GraphLimits = DEFAULT_LIMITS,
) -> dict[str, Any]:
    """Directed funding paths source → … → target of at most two hops."""
    canonical(target)
    graph = await neighbourhood(
        sessions,
        source,
        depth=2,
        direction="out",
        relations=sorted(FUNDING_RELATIONS),
        since=since,
        until=until,
        as_of=as_of,
        limits=limits,
    )
    # Neither a service nor a potential hub is a path's middle.
    services = {node["address"] for node in graph["nodes"] if node["service"] or node["hub"]}
    outgoing: dict[str, list[dict[str, Any]]] = {}
    for edge in graph["edges"]:
        outgoing.setdefault(edge["source"], []).append(edge)
    found: list[list[dict[str, Any]]] = []
    for first in outgoing.get(source, []):
        if first["target"] == target:
            found.append([first])
        elif first["target"] not in services:
            for second in outgoing.get(first["target"], []):
                # A path is ordered in time: money arrives before it moves on.
                if second["target"] == target and (
                    first["occurred_at"] is None
                    or second["occurred_at"] is None
                    or first["occurred_at"] <= second["occurred_at"]
                ):
                    found.append([first, second])
        if len(found) > limits.max_paths:
            break
    return {
        "source": source,
        "target": target,
        "paths": found[: limits.max_paths],
        "truncated": graph["truncated"] or len(found) > limits.max_paths,
        "truncation_reasons": graph["truncation_reasons"],
        "max_hops": 2,
    }


async def common_counterparties(
    sessions: async_sessionmaker[AsyncSession],
    addresses: Sequence[str],
    *,
    role: Literal["funders", "targets"],
    since: datetime | None = None,
    until: datetime | None = None,
    as_of: datetime | None = None,
    limits: GraphLimits = DEFAULT_LIMITS,
) -> dict[str, Any]:
    """Who funded (or received from) every one of the given wallets; services excluded."""
    wanted = list(dict.fromkeys(canonical(item) for item in addresses))
    if not 2 <= len(wanted) <= 10:
        raise GraphLimitError("Give 2..10 distinct addresses")
    limits = checked(limits)
    direction: Direction = "in" if role == "funders" else "out"
    # A counterparty's own fan-out: a funder's outgoing, a target's incoming.
    fan: Direction = "out" if role == "funders" else "in"

    async def work(session: AsyncSession) -> dict[str, Any]:
        clauses = _filters(sorted(FUNDING_RELATIONS), since, until, as_of)
        sets: list[set[str]] = []
        truncated = False
        for address in wanted:
            rows, cut = await _edges_of(session, address, direction, clauses, limits.per_node_edges)
            truncated = truncated or cut
            sets.append(
                {row.source_address if role == "funders" else row.target_address for row in rows}
            )
        shared = sorted(set.intersection(*sets) - set(wanted))
        if len(shared) > limits.max_nodes:
            shared, truncated = shared[: limits.max_nodes], True
        services = await _services(session, shared, as_of)
        hubs: set[str] = set()
        for candidate in shared:
            if candidate in services:
                continue
            _, many = await _edges_of(session, candidate, fan, clauses, limits.per_node_edges)
            if many:
                hubs.add(candidate)
        return {
            "addresses": wanted,
            "role": role,
            "common": [item for item in shared if item not in services and item not in hubs],
            "excluded_service": sorted(services),
            "excluded_hub": sorted(hubs),
            "truncated": truncated,
            "truncation_reasons": ["MAX_NODES"] if truncated else [],
            "note": "A shared counterparty is a relation, not proof of common control.",
        }

    try:
        return await _bounded(sessions, limits, work)
    except _Unread as unread:
        return {
            "addresses": wanted,
            "role": role,
            "common": [],
            "excluded_service": [],
            "excluded_hub": [],
            "truncated": True,
            "truncation_reasons": [unread.reason],
            "note": _UNREAD_NOTE[unread.reason],
        }


__all__ = [
    "DEFAULT_LIMITS",
    "HARD_LIMITS",
    "HARD_MAX_DEPTH",
    "MAX_CONCURRENT_QUERIES",
    "GraphLimitError",
    "GraphLimits",
    "checked",
    "common_counterparties",
    "neighbourhood",
    "paths",
]
