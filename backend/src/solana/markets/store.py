"""Small write helpers of the market schema: idempotent, one place for each table."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.markets import rules
from src.solana.markets import sql as m
from src.solana.wallets.research.history import utc

ROWS: Final = 400  # per statement: well below both dialects' parameter limits


def _insert(session: AsyncSession, table: Any) -> Any:
    name = session.get_bind().dialect.name
    return postgresql.insert(table) if name == "postgresql" else sqlite.insert(table)


async def insert_new(
    session: AsyncSession, table: Any, rows: Sequence[Mapping[str, Any]], keys: Sequence[str]
) -> int:
    """Insert what is not there yet; existing rows stay as they are."""
    added = 0
    size = max(1, min(ROWS, 30_000 // max(1, len(table.c))))
    for start in range(0, len(rows), size):
        statement = (
            _insert(session, table)
            .values([dict(r) for r in rows[start : start + size]])
            .on_conflict_do_nothing(index_elements=list(keys))
        )
        result = await session.execute(statement)
        added += max(0, int(getattr(result, "rowcount", 0) or 0))
    return added


async def upsert(
    session: AsyncSession,
    table: Any,
    row: Mapping[str, Any],
    keys: Sequence[str],
    keep: Sequence[str] = (),
) -> None:
    """`keep`: columns a known row keeps, because this source says less about them."""
    statement = _insert(session, table).values(**row)
    changed = {k: statement.excluded[k] for k in row if k not in keys and k not in keep}
    await session.execute(statement.on_conflict_do_update(index_elements=list(keys), set_=changed))


async def get_state(session: AsyncSession, key: str) -> Any:
    return (await session.execute(select(m.state.c.value).where(m.state.c.key == key))).scalar()


async def lock_state(session: AsyncSession, key: str, empty: Any, now: datetime) -> None:
    """Holds one state row until the transaction ends: read, change and write are one step."""
    await insert_new(session, m.state, [{"key": key, "value": empty, "updated_at": now}], ["key"])
    await session.execute(select(m.state.c.key).where(m.state.c.key == key).with_for_update())


async def set_state(session: AsyncSession, key: str, value: Any, now: datetime) -> None:
    body = json.loads(json.dumps(value, default=str))
    await upsert(session, m.state, {"key": key, "value": body, "updated_at": now}, ["key"])


async def checkpoint(session: AsyncSession, stream: str) -> datetime | None:
    value = (
        await session.execute(
            select(m.checkpoints.c.position).where(m.checkpoints.c.stream == stream)
        )
    ).scalar()
    return None if value is None else utc(value)


async def set_checkpoint(
    session: AsyncSession, stream: str, position: datetime, now: datetime
) -> None:
    await upsert(
        session,
        m.checkpoints,
        {"stream": stream, "position": position, "updated_at": now},
        ["stream"],
    )


def decision_row(
    mint: str,
    *,
    as_of: datetime,
    kind: str,
    before: str | None,
    after: str,
    reason: str,
    inputs: Mapping[str, Any],
    now: datetime,
    fixture: bool = False,
) -> dict[str, Any]:
    key = hashlib.sha256(
        f"{rules.VERSION}|{mint}|{kind}|{after}|{as_of.isoformat()}".encode()
    ).hexdigest()
    return {
        "decision_key": key,
        "chain": rules.CHAIN,
        "mint": mint,
        "as_of": as_of,
        "kind": kind,
        "before": before,
        "after": after,
        "reason": reason[:40],
        "inputs": dict(inputs),
        "rules_version": rules.VERSION,
        "recorded_at": now,
        "is_fixture": fixture,
    }


def market_row(
    mint: str, *, origin: str, seen_at: datetime, now: datetime, fixture: bool = False, **more: Any
) -> dict[str, Any]:
    """A newly known token: identity and origin, no figure of any kind."""
    row: dict[str, Any] = {c.name: None for c in m.markets.c}
    origins = {origin: seen_at.isoformat()}
    sampled = rules.in_sample(mint)
    if sampled:
        origins["RANDOM_SAMPLE"] = now.isoformat()
    row.update(
        chain=rules.CHAIN,
        mint=mint,
        origin=origin,
        origins=origins,
        in_sample=sampled,
        first_seen_at=seen_at,
        pools=0,
        stage="INDEXED",
        stage_reason="KNOWN_ONLY",
        stage_since=seen_at,
        updated_at=now,
        is_fixture=fixture,
    )
    row.update(more)
    return row


async def add_origin(session: AsyncSession, mint: str, origin: str, at: datetime) -> None:
    """A further candidate path of a known token; the first time of each path stays."""
    found = (
        await session.execute(
            select(m.markets.c.origins).where(
                m.markets.c.chain == rules.CHAIN, m.markets.c.mint == mint
            )
        )
    ).scalar()
    if found is None or origin in found:
        return
    await session.execute(
        update(m.markets)
        .where(m.markets.c.chain == rules.CHAIN, m.markets.c.mint == mint)
        .values(origins={**found, origin: at.isoformat()})
    )
