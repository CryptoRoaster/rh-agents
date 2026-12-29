"""The one seam to the Market Intelligence: `rh-market-intel-contract/1`.

It is developed beside this package and may be missing, older or newer. This
reads three of its tables by name, only its append-only history and only what
was recorded by the moment asked for, and copies no code and no register:

    mi_schema_version  version
    mi_score_history   mint, as_of, rules_version, score, possible, components,
                       classes, security_status, risk_level, confirmed_at, recorded_at
    mi_markets         mint, symbol, name, venue, pool, liquidity_usd, liquidity_at,
                       active_1h, unknown_1h, active_24h, unknown_24h, evaluated_at, is_fixture

`mi_markets` holds the newest evaluation only. Its figures count for a decision
only if that evaluation was not later than the decision. Anything missing is
UNKNOWN with its reason; nothing is filled in.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    func,
    inspect,
    select,
)
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.wallets.research.history import utc

CONTRACT: Final = "rh-market-intel-contract/1"
SCHEMA: Final = "solana_market_intel"
SUPPORTED: Final = (1,)
MAX_AGE: Final = timedelta(minutes=15)
metadata = MetaData(schema=SCHEMA)
Moment = DateTime(timezone=True)

versions = Table("mi_schema_version", metadata, Column("version", Integer))
history = Table(
    "mi_score_history",
    metadata,
    Column("mint", String(44)),
    Column("as_of", Moment),
    Column("rules_version", String(40)),
    Column("score", Float),
    Column("possible", Integer),
    Column("components", JSON),
    Column("classes", JSON),
    Column("security_status", String(12)),
    Column("risk_level", String(12)),
    Column("confirmed_at", Moment),
    Column("recorded_at", Moment),
    Column("is_fixture", Boolean),
)
markets = Table(
    "mi_markets",
    metadata,
    Column("mint", String(44)),
    Column("symbol", String(40)),
    Column("name", String(120)),
    Column("venue", String(20)),
    Column("pool", String(44)),
    Column("liquidity_usd", Float),
    Column("liquidity_at", Moment),
    Column("active_1h", Integer),
    Column("unknown_1h", Integer),
    Column("active_24h", Integer),
    Column("unknown_24h", Integer),
    Column("evaluated_at", Moment),
    Column("is_fixture", Boolean),
)


@dataclass(frozen=True)
class Reading:
    """What the Market Intelligence had recorded about one market by a moment."""

    status: str  # AVAILABLE / STALE / NO_RECORD / UNAVAILABLE / UNSUPPORTED_VERSION
    reason: str | None = None
    as_of: datetime | None = None
    recorded_at: datetime | None = None
    rules_version: str | None = None
    score: float | None = None
    possible: int | None = None
    classes: Mapping[str, Any] = field(default_factory=dict)
    risk_level: str | None = None
    current: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "contract": CONTRACT,
            "status": self.status,
            "reason": self.reason,
            "as_of": None if self.as_of is None else self.as_of.isoformat(),
            "recorded_at": None if self.recorded_at is None else self.recorded_at.isoformat(),
            "rules_version": self.rules_version,
            "score": self.score,
            "possible": self.possible,
            "classes": dict(self.classes),
            "risk_level": self.risk_level,
        }


@dataclass
class Book:
    """The records of some markets, asked by moment."""

    status: str
    version: int | None = None
    rows: dict[str, list[Any]] = field(default_factory=dict)
    newest: dict[str, Any] = field(default_factory=dict)

    def identity(self, mint: str) -> dict[str, Any]:
        row = self.newest.get(mint)
        return {} if row is None else {"symbol": row.symbol, "name": row.name}

    def at(self, mint: str, moment: datetime) -> Reading:
        if self.status != "AVAILABLE":
            return Reading(self.status, "MARKET_INTELLIGENCE_NOT_INSTALLED")
        known = [
            r
            for r in self.rows.get(mint, [])
            if utc(r.as_of) <= moment and utc(r.recorded_at) <= moment
        ]
        if not known:
            return Reading("NO_RECORD", "NOT_EVALUATED_BEFORE_THE_SIGNAL")
        row = max(known, key=lambda r: utc(r.as_of))
        # `confirmed_at` moves with later passes: only what lies before the moment counts.
        seen = min(utc(row.confirmed_at), moment)
        stale = moment - max(seen, utc(row.as_of)) > MAX_AGE
        current: dict[str, Any] = {}
        newest = self.newest.get(mint)
        if newest is not None and newest.evaluated_at is not None:
            at = utc(newest.evaluated_at)
            if at <= moment and moment - at <= MAX_AGE:
                current = {
                    "liquidity_usd": newest.liquidity_usd,
                    "active_1h": newest.active_1h,
                    "unknown_1h": newest.unknown_1h,
                    "active_24h": newest.active_24h,
                    "unknown_24h": newest.unknown_24h,
                    "venue": newest.venue,
                    "pool": newest.pool,
                    "evaluated_at": at,
                }
        return Reading(
            "STALE" if stale else "AVAILABLE",
            "EVALUATION_TOO_OLD" if stale else None,
            utc(row.as_of),
            utc(row.recorded_at),
            row.rules_version,
            row.score,
            row.possible,
            dict(row.classes or {}),
            row.risk_level,
            current,
        )


async def version(session: AsyncSession) -> int | None:
    def read(sync: Connection) -> int | None:
        translate = sync.get_execution_options().get("schema_translate_map") or {}
        if not inspect(sync).has_table(versions.name, schema=translate.get(SCHEMA, SCHEMA)):
            return None
        found = sync.execute(select(func.max(versions.c.version))).scalar()
        return None if found is None else int(found)

    return await (await session.connection()).run_sync(read)


async def load(session: AsyncSession, mints: Sequence[str]) -> Book:
    found = await version(session)
    if found is None:
        return Book("UNAVAILABLE")
    if found not in SUPPORTED:
        return Book("UNSUPPORTED_VERSION", found)
    book = Book("AVAILABLE", found)
    for row in await session.execute(select(history).where(history.c.mint.in_(mints))):
        book.rows.setdefault(row.mint, []).append(row)
    for row in await session.execute(select(markets).where(markets.c.mint.in_(mints))):
        book.newest[row.mint] = row
    return book


__all__ = ["CONTRACT", "Book", "Reading", "load", "version"]
