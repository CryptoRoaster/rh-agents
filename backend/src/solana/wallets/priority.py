"""Which wallets to analyse first: checkable reasons, plus an unbiased comparison sample.

Eligible are on-chain verified creators that are signing keys (a PDA or a mere
provider claim is never investigated as a wallet). Each candidate's priority
is the sum of named, verifiable reasons — every reason is stored with the
queue entry, so a reader can check why a wallet was chosen:

- NOT_ANALYSED: no checkpoint yet, or only an ANALYSIS_PENDING one (a pass
  stopped before its first page). A history found unavailable, or a pass
  whose budget ran out, is LOW_COVERAGE instead.
- VERIFIED_CREATOR: an on-chain creator (always, for an eligible wallet).
- REPEAT_CREATOR: on-chain creator of at least two launches.
- NEW_CREATOR: first seen within the last day.
- HIGH_LAUNCH_RATE: at least three on-chain launches within one day.
- NEW_FUNDING_EDGE: a real funding edge known after its last analysis.
- RISK_EVIDENCE: a current reputation level other than UNKNOWN.
- STALE_CHECKPOINT: analysed more than seven days ago.
- LOW_COVERAGE: its history is truncated, partial, unavailable or was stopped.

Launch mode is not a reason: Mayhem mode alone indicates nothing. A frequent
creator is a reference to look at, not a risk.

A **comparison sample** is drawn as well: wallets outside the priority picks,
chosen by a seeded hash of the address (deterministic, independent of any
reason), so the analysis never looks only at conspicuous wallets.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.address import AddressKind
from src.solana.wallets.history import Coverage
from src.solana.wallets.rules import CHAIN, FUNDING_RELATIONS, RiskLevel, WalletRole
from src.solana.wallets.sql import (
    analysis_checkpoints,
    analysis_queue,
    edges,
    reputation,
    wallet_roles,
    wallets,
)
from src.solana.wallets.store import current_reputation

WEIGHTS: Final = {
    "NOT_ANALYSED": 5,
    "VERIFIED_CREATOR": 20,
    "REPEAT_CREATOR": 25,
    "NEW_CREATOR": 30,
    "HIGH_LAUNCH_RATE": 15,
    "NEW_FUNDING_EDGE": 15,
    "RISK_EVIDENCE": 25,
    "STALE_CHECKPOINT": 10,
    "LOW_COVERAGE": 10,
}
MAX_CANDIDATES: Final = 10_000
NEW_WINDOW: Final = timedelta(days=1)
STALE_AFTER: Final = timedelta(days=7)
RATE_WINDOW: Final = timedelta(days=1)
RATE_THRESHOLD: Final = 3
LOW_COVERAGE: Final = frozenset(
    {
        Coverage.HISTORY_TRUNCATED.value,
        Coverage.HISTORY_PARTIAL.value,
        Coverage.HISTORY_UNAVAILABLE.value,
        Coverage.ANALYSIS_BUDGET_EXHAUSTED.value,
    }
)
ONCHAIN_CREATOR_ROLES: Final = (WalletRole.CURVE_CREATOR.value, WalletRole.EVENT_CREATOR.value)


@dataclass(frozen=True)
class QueueEntry:
    address: str
    priority: int
    reasons: tuple[str, ...]
    comparison_sample: bool


def sample_key(seed: str, address: str) -> str:
    return hashlib.sha256(f"{seed}|{address}".encode()).hexdigest()


async def candidates(session: AsyncSession, now: datetime) -> list[QueueEntry]:
    rows = (
        await session.execute(
            select(wallets.c.address, wallets.c.creator_launches, wallets.c.first_seen_at)
            .where(
                wallets.c.chain == CHAIN,
                wallets.c.address_kind == AddressKind.SIGNING_KEY.value,
                wallets.c.creator_launches > 0,
            )
            .order_by(wallets.c.address)
            .limit(MAX_CANDIDATES)
        )
    ).all()
    addresses = [row.address for row in rows]
    if not addresses:
        return []
    checkpoints = {
        row.address: row
        for row in (
            await session.execute(
                select(
                    analysis_checkpoints.c.address,
                    analysis_checkpoints.c.analysed_at,
                    analysis_checkpoints.c.coverage,
                ).where(analysis_checkpoints.c.address.in_(addresses))
            )
        ).all()
    }
    rate_rows = (
        await session.execute(
            select(wallet_roles.c.address, func.count(func.distinct(wallet_roles.c.launch_mint)))
            .where(
                wallet_roles.c.address.in_(addresses),
                wallet_roles.c.role.in_(ONCHAIN_CREATOR_ROLES),
                wallet_roles.c.observed_at >= now - RATE_WINDOW,
                wallet_roles.c.observed_at <= now,
            )
            .group_by(wallet_roles.c.address)
        )
    ).all()
    recent_launches = {address: int(count) for address, count in rate_rows}
    edge_rows = (
        await session.execute(
            select(edges.c.source_address, edges.c.target_address, edges.c.known_at).where(
                edges.c.relation.in_([item.value for item in FUNDING_RELATIONS]),
                edges.c.is_fixture.is_(False),
                (edges.c.source_address.in_(addresses)) | (edges.c.target_address.in_(addresses)),
            )
        )
    ).all()
    wanted = set(addresses)
    latest_edge: dict[str, datetime] = {}
    for source, target, known in edge_rows:
        for address in (source, target):
            if address in wanted:
                stamp = _aware(known)
                latest_edge[address] = max(latest_edge.get(address, stamp), stamp)
    rated = set(
        (
            await session.execute(
                select(reputation.c.address)
                .where(reputation.c.address.in_(addresses))
                .group_by(reputation.c.address)
            )
        ).scalars()
    )
    risky = set()
    for address in sorted(rated):
        current = await current_reputation(session, address, as_of=now)
        if current is not None and current.level != RiskLevel.UNKNOWN:
            risky.add(address)
    found: list[QueueEntry] = []
    for row in rows:
        reasons = ["VERIFIED_CREATOR"]
        checkpoint = checkpoints.get(row.address)
        if checkpoint is None or checkpoint.coverage == Coverage.ANALYSIS_PENDING.value:
            # A pass stopped before its first page (the run halted, e.g. on a
            # refused answer) leaves an ANALYSIS_PENDING checkpoint: an attempt,
            # not an analysis. The wallet stays NOT_ANALYSED. (Unavailable or
            # budget-exhausted histories count as LOW_COVERAGE.)
            reasons.append("NOT_ANALYSED")
        else:
            analysed = _aware(checkpoint.analysed_at)
            if analysed < now - STALE_AFTER:
                reasons.append("STALE_CHECKPOINT")
            if checkpoint.coverage in LOW_COVERAGE:
                reasons.append("LOW_COVERAGE")
            edge_known = latest_edge.get(row.address)
            if edge_known is not None and _aware(edge_known) > analysed:
                reasons.append("NEW_FUNDING_EDGE")
        if row.creator_launches >= 2:
            reasons.append("REPEAT_CREATOR")
        if row.first_seen_at is not None and _aware(row.first_seen_at) >= now - NEW_WINDOW:
            reasons.append("NEW_CREATOR")
        if recent_launches.get(row.address, 0) >= RATE_THRESHOLD:
            reasons.append("HIGH_LAUNCH_RATE")
        if row.address in risky:
            reasons.append("RISK_EVIDENCE")
        found.append(
            QueueEntry(
                address=row.address,
                priority=sum(WEIGHTS[item] for item in reasons),
                reasons=tuple(sorted(reasons)),
                comparison_sample=False,
            )
        )
    return found


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def select_queue(
    found: Sequence[QueueEntry], *, limit: int, sample_size: int, seed: str
) -> list[QueueEntry]:
    """The top `limit` by priority (ties by address), plus a seeded comparison sample."""
    if limit < 0 or sample_size < 0:
        raise ValueError("Queue sizes cannot be negative")
    ranked = sorted(found, key=lambda item: (-item.priority, item.address))
    picked = ranked[:limit]
    taken = {item.address for item in picked}
    rest = sorted(
        (item for item in found if item.address not in taken),
        key=lambda item: sample_key(seed, item.address),
    )
    sample = [
        QueueEntry(
            address=item.address,
            priority=item.priority,
            reasons=tuple(sorted({*item.reasons, "COMPARISON_SAMPLE"})),
            comparison_sample=True,
        )
        for item in rest[:sample_size]
    ]
    return picked + sample


async def build_queue(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    limit: int,
    sample_size: int,
    seed: str,
) -> tuple[UUID, list[QueueEntry]]:
    batch = uuid4()
    async with sessions.begin() as session:
        chosen = select_queue(
            await candidates(session, now), limit=limit, sample_size=sample_size, seed=seed
        )
        for item in chosen:
            await session.execute(
                analysis_queue.insert().values(
                    id=uuid4(),
                    batch_id=batch,
                    chain=CHAIN,
                    address=item.address,
                    priority=item.priority,
                    reasons=list(item.reasons),
                    comparison_sample=item.comparison_sample,
                    state="QUEUED",
                    note=None,
                    enqueued_at=now,
                    updated_at=now,
                )
            )
    return batch, chosen


__all__ = [
    "MAX_CANDIDATES",
    "WEIGHTS",
    "QueueEntry",
    "build_queue",
    "candidates",
    "sample_key",
    "select_queue",
]
