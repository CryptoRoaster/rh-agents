"""One database under one snapshot: what it holds, counted, and its dump.

The snapshot is a REPEATABLE READ, READ ONLY transaction that stays open while
`pg_dump` reads under the same one: counts, digests and dump show one moment. Only
ACCESS SHARE locks are taken, and the transaction refuses to hold any other.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from src.solana.backup import files, sensitive, tools
from src.solana.backup.config import Config, Dataset
from src.solana.discovery import sql as discovery
from src.solana.markets import sql as markets
from src.solana.providerbudget import sql as budget
from src.solana.signals import sql as signals
from src.solana.wallets import sql as wallets

VERSIONS: Final = {
    item.SCHEMA: item.schema_versions.name
    for item in (wallets, markets, signals, budget, discovery)
}
# Small, and nothing can compute them again: their content is always compared.
CRITICAL: Final = frozenset(
    str(item)
    for item in (
        signals.schema_versions, signals.hypotheses, signals.verdicts, signals.state,
        signals.signals, signals.decisions,
        wallets.schema_versions, wallets.research_protocols, wallets.research_validation,
        wallets.validation_results, wallets.research_state, wallets.analytics_state,
        wallets.enrichment_state,
        markets.schema_versions, markets.state,
        budget.schema_versions, budget.approvals, budget.counters,
        discovery.schema_versions,
    )
)  # fmt: skip
# The text of a row must not depend on a server's settings.
SETTINGS: Final = (
    "SET LOCAL TimeZone = 'UTC'", "SET LOCAL DateStyle = 'ISO, YMD'",
    "SET LOCAL IntervalStyle = 'iso_8601'", "SET LOCAL extra_float_digits = 1",
    "SET LOCAL bytea_output = 'hex'",
)  # fmt: skip
OWN: Final = "n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'"
OBJECTS: Final = f"""
SELECT (SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace
        WHERE {OWN} AND k.contype = 'f') AS foreign_keys,
       (SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace
        WHERE {OWN} AND k.contype IN ('p', 'u', 'c', 'x')) AS constraints,
       (SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace
        WHERE {OWN} AND NOT k.convalidated) AS unvalidated,
       (SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {OWN}) AS indexes,
       (SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE {OWN} AND NOT (i.indisvalid AND i.indisready)) AS invalid_indexes,
       (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE {OWN} AND c.relkind = 'S') AS sequences
"""  # noqa: S608
_ENTRY: Final = re.compile(r"^\d+; \d+ \d+ TABLE DATA (\S+) (\S+) ", re.M)


class DatabaseFailed(RuntimeError):
    """The database cannot be read, or what was read does not fit together."""


def why(error: BaseException) -> str:
    cause = getattr(error, "orig", None) or error
    said = " ".join(str(cause).split())
    return sensitive.redacted(f"{type(cause).__name__}: {said}")[:300]


def _asynchronous(url: URL) -> URL:
    return url.set(drivername="postgresql+asyncpg")


@asynccontextmanager
async def snapshot(
    url: URL, *, seconds: float, lock_seconds: int
) -> AsyncIterator[AsyncConnection]:
    engine = create_async_engine(
        _asynchronous(url), poolclass=NullPool, connect_args={"timeout": 15},
        execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True},
    )  # fmt: skip
    try:
        async with engine.connect() as connection:
            for item in (
                f"SET LOCAL statement_timeout = {int(seconds * 1000)}",
                f"SET LOCAL lock_timeout = {lock_seconds * 1000}",
                "SET LOCAL idle_in_transaction_session_timeout = 0",
                *SETTINGS,
            ):
                await connection.execute(text(item))
            yield connection
    finally:
        await engine.dispose()


async def describe(
    connection: AsyncConnection, *, digests: int | Collection[str], watch: Callable[[], None]
) -> dict[str, Any]:
    """Tables with their exact rows, schema versions and objects, as this snapshot sees them.

    `digests` names the tables whose content is hashed, or the size up to which it is.
    """
    quote = connection.dialect.identifier_preparer.quote_identifier
    listed = await connection.execute(
        text(
            "SELECT n.nspname, c.relname, pg_total_relation_size(c.oid) AS bytes FROM pg_class c "
            f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind = 'r' AND {OWN} "
            "ORDER BY 1, 2"
        )
    )
    tables: dict[str, dict[str, Any]] = {}
    versions: dict[str, int | None] = {}
    for schema, name, size in listed.all():
        watch()
        full, quoted = f"{schema}.{name}", f"{quote(schema)}.{quote(name)}"
        wanted = (
            full in CRITICAL or size <= digests if isinstance(digests, int) else full in digests
        )
        if wanted:
            row = "encode(sha256(convert_to(t::text, 'UTF8')), 'hex')"
            query = (
                "SELECT count(*), encode(sha256(convert_to(coalesce(string_agg(h, '' ORDER BY "
                f"h COLLATE \"C\"), ''), 'UTF8')), 'hex') FROM (SELECT {row} AS h FROM ONLY "
                f"{quoted} t) rows"
            )
            rows, digest = (await connection.execute(text(query))).one()
            tables[full] = {"rows": int(rows), "sha256": str(digest)}
        else:
            rows = await connection.scalar(text(f"SELECT count(*) FROM ONLY {quoted}"))
            tables[full] = {"rows": int(rows or 0)}
        if VERSIONS.get(schema) == name:
            versions[schema] = await connection.scalar(text(f"SELECT max(version) FROM {quoted}"))
    objects = (await connection.execute(text(OBJECTS))).mappings().one()
    return {"tables": tables, "schema_versions": versions, "objects": dict(objects)}


async def size_of(dataset: Dataset, config: Config) -> int:
    """The size on disk, an upper bound of the dump. Also the proof of access."""
    try:
        async with snapshot(
            dataset.database(), seconds=30, lock_seconds=config.lock_timeout_seconds
        ) as connection:
            found = await connection.scalar(text("SELECT pg_database_size(current_database())"))
    except (SQLAlchemyError, OSError, TimeoutError) as error:
        raise DatabaseFailed(f"DATABASE_NOT_READABLE: {dataset.key}: {why(error)}") from None
    return int(found or 0)


async def dump(
    dataset: Dataset, config: Config, directory: Path, watch: Callable[[], None]
) -> dict[str, Any]:
    """The dump in `directory` and everything the manifest says about it."""
    url = dataset.database()
    host, port = str(url.query["host"]), str(url.query.get("port", "5432"))
    out = directory / f"{dataset.key}.dump"
    try:
        async with snapshot(
            url, seconds=config.dump_seconds, lock_seconds=config.lock_timeout_seconds
        ) as connection:
            taken = datetime.now(UTC)
            facts = (
                await connection.execute(
                    text(
                        "SELECT pg_export_snapshot() AS snapshot, version() AS server, "
                        "current_setting('server_version') AS version, "
                        "current_setting('server_version_num')::int / 10000 AS major, "
                        "current_setting('transaction_read_only') AS read_only, "
                        "pg_database_size(current_database()) AS bytes, "
                        "pg_encoding_to_char(d.encoding) AS encoding, d.datcollate AS collation, "
                        "d.datctype AS ctype, d.datlocprovider::text AS provider "
                        "FROM pg_database d WHERE d.datname = current_database()"
                    )
                )
            ).one()
            if facts.read_only != "on":
                raise DatabaseFailed(f"NOT_READ_ONLY: {dataset.key}")
            if facts.major > config.postgres_major:
                raise DatabaseFailed(f"SERVER_NEWER_THAN_TOOLS: {dataset.key}: {facts.version}")
            found = await describe(connection, digests=config.digest_bytes, watch=watch)
            if not found["tables"]:
                raise DatabaseFailed(f"NO_TABLES: {dataset.key}")
            modes = await connection.scalars(
                text(
                    "SELECT DISTINCT mode FROM pg_locks WHERE pid = pg_backend_pid() "
                    "AND locktype = 'relation'"
                )
            )
            if set(modes) - {"AccessShareLock"}:
                raise DatabaseFailed(f"UNEXPECTED_LOCK: {dataset.key}")
            await tools.call(
                [
                    str(config.tools / "pg_dump"), "--format=custom", "--no-password",
                    f"--snapshot={facts.snapshot}",
                    f"--lock-wait-timeout={config.lock_timeout_seconds}s",
                    f"--host={host}", f"--port={port}", f"--username={url.username}",
                    f"--file={out}", f"--dbname={url.database}",
                ],
                seconds=config.dump_seconds, watch=watch, gentle=True,
            )  # fmt: skip
    except (SQLAlchemyError, OSError, TimeoutError) as error:
        raise DatabaseFailed(f"DATABASE_NOT_READABLE: {dataset.key}: {why(error)}") from None
    await listed(config, out, found["tables"], dataset.key)
    return {
        "taken_at": taken.isoformat(),
        "database": {
            "name": url.database, "user": url.username, "host": host, "port": int(port),
            "server": facts.server, "version": facts.version, "bytes": facts.bytes,
            "encoding": facts.encoding, "collation": facts.collation, "ctype": facts.ctype,
            "provider": facts.provider,
        },
        "lock_modes": ["AccessShareLock"],
        "rows": sum(item["rows"] for item in found["tables"].values()),
        **found,
        "files": [out.name],
    }  # fmt: skip


async def listed(config: Config, path: Path, tables: Collection[str], key: str) -> None:
    """The dump's own contents list names exactly the tables that were counted."""
    if files.empty(path):
        raise DatabaseFailed(f"DUMP_EMPTY: {key}")
    said = await tools.call([str(config.tools / "pg_restore"), "--list", str(path)], seconds=120)
    names = {f"{schema}.{name}" for schema, name in _ENTRY.findall(said)}
    if names != set(tables):
        raise DatabaseFailed(f"DUMP_INCOMPLETE: {key}: {len(names)} of {len(tables)} tables")


def hashed(directory: Path, names: list[str], watch: Callable[[], None]) -> list[dict[str, Any]]:
    paths = [directory / name for name in names]
    files.sync(paths)
    return [
        {"name": path.name, "bytes": path.stat().st_size, "sha256": files.digest(path, watch)}
        for path in paths
    ]
