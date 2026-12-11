"""Funding evidence from the wallet memory, for the creator-level signals.

Read-only (the wallet engine's transactions are READ ONLY and time-bounded).
Only evidenced value edges count as funding: FUNDING_PROVEN (first funding of
an empty wallet) and SOL_TRANSFER. A fee payment is no funding. Coverage is
reported with the result: a creator the wallet memory does not know, or whose
history was not analysed, has UNKNOWN funding, never "no funder".
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.sql import edges, wallet_roles, wallets

FUNDING_RELATIONS: Final = ("FUNDING_PROVEN", "SOL_TRANSFER")
CREATOR_ROLES: Final = ("CURVE_CREATOR", "EVENT_CREATOR", "CREATE_SIGNER_CLAIMED")


@dataclass
class FundingMemory:
    known_creators: set[str] = field(default_factory=set)
    analysed: set[str] = field(default_factory=set)
    # creator → [{funder, relation, funded_creators, signature, occurred_at}]
    funders: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    edges: int = 0

    def coverage(self, creators: set[str]) -> dict[str, Any]:
        known = creators & self.known_creators
        analysed = creators & self.analysed
        return {
            "available": True,
            "creators": len(creators),
            "known_to_wallet_memory": len(known),
            "history_analysed": len(analysed),
            "with_funding_edge": sum(1 for c in creators if self.funders.get(c)),
            "unknown": len(creators) - len(analysed),
            "funding_edges_total": self.edges,
            "note": "Funding of a creator without analysed history is UNKNOWN, not independent.",
        }


async def load_funding(sessions: async_sessionmaker[AsyncSession]) -> FundingMemory:
    memory = FundingMemory()
    async with sessions() as session:
        memory.known_creators = {
            str(row.address)
            for row in await session.execute(
                select(wallet_roles.c.address)
                .where(wallet_roles.c.role.in_(CREATOR_ROLES))
                .distinct()
            )
        }
        memory.analysed = {
            str(row.address)
            for row in await session.execute(
                select(wallets.c.address).where(wallets.c.last_analyzed_at.is_not(None))
            )
        }
        rows = (
            await session.execute(
                select(
                    edges.c.source_address,
                    edges.c.target_address,
                    edges.c.relation,
                    edges.c.signature,
                    edges.c.occurred_at,
                    edges.c.is_fixture,
                ).where(edges.c.relation.in_(FUNDING_RELATIONS))
            )
        ).all()
    memory.edges = len(rows)
    funded: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row.target_address in memory.known_creators:
            funded[str(row.source_address)].add(str(row.target_address))
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        target = str(row.target_address)
        if target not in memory.known_creators:
            continue
        grouped[target].append(
            {
                "funder": str(row.source_address),
                "relation": str(row.relation),
                "funded_creators": len(funded[str(row.source_address)]),
                "signature": row.signature,
                "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
                "is_fixture": bool(row.is_fixture),
            }
        )
    memory.funders = dict(grouped)
    return memory


__all__ = ["CREATOR_ROLES", "FUNDING_RELATIONS", "FundingMemory", "load_funding"]
