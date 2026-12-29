"""PROTOTYPE, not in use: the same score history, each evaluation result stored once.

`mi_score_history` repeats a whole result (seven components with names and inputs) in
every row, although most rows say what an earlier row, often of another market, said
before. Here a result is stored once, and a history row names it:

    mi_compact_markets    chain, mint
    mi_compact_results    rules version, score, components, classes, security, risk, digest
    mi_compact_history    market, result, as_of, confirmed_at, recorded_at, is_fixture

Every row of the original stays a row, with its own three moments. Rows are never
merged, not even equal ones side by side: the gap between them is evidence. Results
are told apart by their whole content, not by the stored digest, so two results that
differ anywhere stay two. `RESTORED` gives back the original table, column by column.

No migration creates these tables, no running code imports this module, and nothing here
opens a database. `archive` / `restore` do the same for a file of older rows.
"""

from __future__ import annotations

import hashlib
import json
import lzma
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    Boolean,
    Column,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    select,
)

from src.solana.markets import sql as m
from src.solana.wallets.research.history import utc

COLUMNS: Final = tuple(c.name for c in m.score_history.c)
MOMENTS: Final = ("as_of", "confirmed_at", "recorded_at")
RESULT: Final = (
    "rules_version",
    "score",
    "possible",
    "components",
    "classes",
    "security_status",
    "risk_level",
    "input_digest",
)
ARCHIVE_FORMAT: Final = "mi-history-archive/1"

metadata = MetaData(schema=m.SCHEMA)
markets = Table(
    "mi_compact_markets",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("chain", String(20), nullable=False),
    Column("mint", m.Address, nullable=False),
    UniqueConstraint("chain", "mint", name="uq_mi_compact_markets"),
)
results = Table(
    "mi_compact_results",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("content_key", String(64), nullable=False, unique=True),
    Column("rules_version", String(40), nullable=False),
    Column("score", Float, nullable=False),
    Column("possible", Integer, nullable=False),
    Column("components", m.Json, nullable=False),
    Column("classes", m.Json, nullable=False),
    Column("security_status", String(12), nullable=False),
    Column("risk_level", String(12), nullable=False),
    Column("input_digest", String(64), nullable=False),
)
history = Table(
    "mi_compact_history",
    metadata,
    Column("market", Integer, primary_key=True, autoincrement=False),
    Column("as_of", m.Moment, primary_key=True),
    Column("result", Integer, primary_key=True, autoincrement=False),
    Column("confirmed_at", m.Moment, nullable=False),
    Column("recorded_at", m.Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)
TABLES: Final = (markets, results, history)


def _source(name: str) -> Any:
    if name in RESULT:
        return results.c[name]
    return markets.c[name] if name in ("chain", "mint") else history.c[name]


RESTORED: Final = select(*(_source(name).label(name) for name in COLUMNS)).select_from(
    history.join(markets, markets.c.id == history.c.market).join(
        results, results.c.id == history.c.result
    )
)


def plain(row: Any) -> dict[str, Any]:
    """A history row as a plain mapping, moments in UTC."""
    values = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)
    return {k: utc(values[k]) if k in MOMENTS else values[k] for k in COLUMNS}


def _text(value: Any) -> str:
    """One spelling for one value. 0 and 0.0, null and a missing key stay different."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_key(row: Mapping[str, Any]) -> str:
    return hashlib.sha256(_text([row[k] for k in RESULT]).encode()).hexdigest()


def digest(rows: Iterable[Mapping[str, Any]]) -> str:
    """Of whole rows, all columns, in the table's own key order."""
    lines = sorted(
        _text([r[k].isoformat() if k in MOMENTS else r[k] for k in COLUMNS]) for r in rows
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


@dataclass
class Compact:
    markets: list[dict[str, Any]] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)


def pack(rows: Iterable[Mapping[str, Any]]) -> Compact:
    found = Compact()
    known_markets: dict[tuple[str, str], int] = {}
    known_results: dict[str, int] = {}
    for row in rows:
        where = (row["chain"], row["mint"])
        market = known_markets.setdefault(where, len(known_markets) + 1)
        if market > len(found.markets):
            found.markets.append({"id": market, "chain": where[0], "mint": where[1]})
        key = content_key(row)
        result = known_results.setdefault(key, len(known_results) + 1)
        if result > len(found.results):
            found.results.append({"id": result, "content_key": key, **{k: row[k] for k in RESULT}})
        found.history.append(
            {
                "market": market,
                "result": result,
                **{k: row[k] for k in MOMENTS},
                "is_fixture": row["is_fixture"],
            }
        )
    return found


def unpack(found: Compact) -> list[dict[str, Any]]:
    by_market = {r["id"]: r for r in found.markets}
    by_result = {r["id"]: r for r in found.results}
    rows = []
    for item in found.history:
        values = {**by_market[item["market"]], **by_result[item["result"]], **item}
        rows.append({k: values[k] for k in COLUMNS})
    return rows


class ArchiveDamaged(ValueError):
    """The archive does not hold what it says: nothing of it is used."""


def archive(rows: Sequence[Mapping[str, Any]]) -> bytes:
    """The rows as one compressed document that carries its own proof."""
    found = pack(rows)
    body = {
        "format": ARCHIVE_FORMAT,
        "rows": len(rows),
        "digest": digest(rows),
        "markets": [[r["chain"], r["mint"]] for r in found.markets],
        "results": [[r[k] for k in RESULT] for r in found.results],
        "history": [
            [r["market"], r["result"], *(r[k].isoformat() for k in MOMENTS), r["is_fixture"]]
            for r in found.history
        ],
    }
    return lzma.compress(_text(body).encode(), preset=6)


def restore(data: bytes) -> list[dict[str, Any]]:
    """The archived rows, or an error: never a part of them."""
    try:
        body = json.loads(lzma.decompress(data))
        if body["format"] != ARCHIVE_FORMAT:
            raise ArchiveDamaged("ARCHIVE_FORMAT")
        rows = unpack(
            Compact(
                [{"id": i, "chain": c, "mint": x} for i, (c, x) in enumerate(body["markets"], 1)],
                [
                    {"id": i, **dict(zip(RESULT, r, strict=True))}
                    for i, r in enumerate(body["results"], 1)
                ],
                [
                    {
                        "market": market,
                        "result": result,
                        **{
                            k: datetime.fromisoformat(v)
                            for k, v in zip(MOMENTS, moments, strict=True)
                        },
                        "is_fixture": fixture,
                    }
                    for market, result, *moments, fixture in body["history"]
                ],
            )
        )
        count, proof = body["rows"], body["digest"]
    except ArchiveDamaged:
        raise
    except (lzma.LZMAError, EOFError, ValueError, KeyError, TypeError) as error:
        raise ArchiveDamaged("ARCHIVE_UNREADABLE") from error
    if len(rows) != count or digest(rows) != proof:
        raise ArchiveDamaged("ARCHIVE_DIGEST")
    return rows
