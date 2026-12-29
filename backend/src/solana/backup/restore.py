"""The proof: checksums, and a complete restore into a server made for it.

The server is created here, in an empty directory, and reachable only through a
socket in that directory. No address of another server is ever accepted, so nothing
can be restored into an operating database. The directory stays; its server stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.solana.backup import application, database, files, place, tools
from src.solana.backup.config import MIB, Config, ConfigRefused
from src.solana.backup.run import FAULTS, Interrupted, LowSpace, Seams, error_text

PORT: Final = 5432  # names the socket only; the server listens on no address
SOCKET_LIMIT: Final = 103  # bytes of a socket path on macOS
PASSED: Final = "PASSED"
FAILED: Final = "FAILED"
SERVER: Final = f"""
listen_addresses = ''
port = {PORT}
max_connections = 10
shared_buffers = 64MB
maintenance_work_mem = 64MB
max_wal_size = 1GB
fsync = off
autovacuum = off
"""


class Different(RuntimeError):
    """The backup is damaged, or what was restored is not what was saved."""


def _nothing() -> None:
    return None


def manifest(target: Path, name: str) -> dict[str, Any]:
    if not place.ID.fullmatch(name):
        raise ConfigRefused("NOT_A_BACKUP_ID")
    value = place.read(target / name / place.MANIFEST)
    if value is None or not place.valid(value, name):
        raise ConfigRefused(f"NOT_A_VALID_BACKUP: {name}")
    return value


def verify(target: Path, name: str, watch: Callable[[], None] = _nothing) -> dict[str, Any]:
    """Every file of the backup, and of those it refers to, against its checksum."""
    problems: list[str] = []
    checked = size = 0
    for entry in manifest(target, name)["datasets"]:
        if entry.get("status") not in ("SAVED", "REFERENCED"):
            continue
        for item in entry.get("files") or []:
            path = target / str(entry["held_by"]) / str(item["name"])
            shown = f"{entry['held_by']}/{item['name']}"
            try:
                if path.stat().st_size != item["bytes"]:
                    problems.append(f"SIZE_DIFFERS: {shown}")
                elif files.digest(path, watch) != item["sha256"]:
                    problems.append(f"CHECKSUM_DIFFERS: {shown}")
            except OSError as error:
                problems.append(f"NOT_READABLE: {shown}: {type(error).__name__}")
            checked += 1
            size += int(item["bytes"])
    if not checked:
        problems.append("NOTHING_HELD")
    return {"id": name, "valid": not problems, "files": checked, "bytes": size,
            "problems": problems}  # fmt: skip


def _socket(into: Path) -> Path:
    path = Path(os.path.realpath(into)) / "s"
    if len(os.fsencode(path / f".s.PGSQL.{PORT}")) > SOCKET_LIMIT:
        raise ConfigRefused("SOCKET_PATH_TOO_LONG: choose a shorter directory")
    return path


def _allowed(config: Config, into: Path, mounts: list[tools.Mount]) -> None:
    if not into.is_absolute():
        raise ConfigRefused("PATH_NOT_ABSOLUTE: --into")
    place.check(config, into, mounts)
    if Path(os.path.realpath(into)).is_relative_to(os.path.realpath(config.target)):
        raise ConfigRefused("INSIDE_THE_BACKUPS: --into")
    if os.path.lexists(into) and (not into.is_dir() or any(into.iterdir())):
        raise ConfigRefused("DIRECTORY_NOT_EMPTY: a restore needs a new or an empty directory")


def _same_place(one: str | Path, other: str | Path) -> bool:
    return os.path.realpath(one) == os.path.realpath(other)


class Server:
    """A throw-away server in `into`. It knows no other one."""

    def __init__(self, config: Config, into: Path, socket: Path) -> None:
        self.config, self.socket = config, socket
        self.data = into / "pgdata"
        self.log = into / "server.log"
        self.user = getpass.getuser()
        # Without a locale a PostgreSQL server does not start on macOS.
        self.locale = {"LC_ALL": "en_US.UTF-8" if sys.platform == "darwin" else "C"}

    def url(self, name: str) -> URL:
        return URL.create(
            "postgresql", username=self.user, database=name,
            query={"host": str(self.socket), "port": str(PORT)},
        )  # fmt: skip

    async def start(self) -> None:
        self.socket.mkdir(mode=0o700)
        await self._tool(
            "initdb", f"--pgdata={self.data}", f"--username={self.user}", "--auth-local=peer",
            "--auth-host=reject", "--encoding=UTF8", "--locale=C", "--no-sync",
        )  # fmt: skip
        with (self.data / "postgresql.conf").open("a") as out:
            out.write(
                f"{SERVER}unix_socket_directories = '{str(self.socket).replace("'", "''")}'\n"
            )
        await self._tool(
            "pg_ctl", "start", "-w", "-t", "60", f"--pgdata={self.data}", f"--log={self.log}"
        )
        async with self._admin("postgres") as connection:
            where = await connection.scalar(text("SHOW data_directory"))
        if not _same_place(str(where), self.data):
            raise Different("NOT_THE_OWN_SERVER")

    async def stop(self) -> None:
        if (self.data / "postmaster.pid").exists():
            await self._tool(
                "pg_ctl", "stop", "-w", "-t", "60", "--mode=fast", f"--pgdata={self.data}"
            )

    async def create(self, name: str, facts: dict[str, Any]) -> None:
        def literal(value: Any) -> str:
            return "'" + str(value).replace("'", "''") + "'"

        if facts["provider"] != "c":
            raise Different(f"LOCALE_PROVIDER_NOT_SUPPORTED: {facts['provider']}")
        async with self._admin("postgres") as connection:
            quoted = connection.dialect.identifier_preparer.quote_identifier(name)
            await connection.execute(
                text(
                    f"CREATE DATABASE {quoted} TEMPLATE template0 "
                    f"ENCODING {literal(facts['encoding'])} "
                    f"LC_COLLATE {literal(facts['collation'])} LC_CTYPE {literal(facts['ctype'])}"
                )
            )

    async def restore(self, name: str, path: Path, watch: Callable[[], None]) -> None:
        await self._tool(
            "pg_restore", "--exit-on-error", "--single-transaction", "--no-owner",
            "--no-privileges", "--no-password", f"--host={self.socket}", f"--port={PORT}",
            f"--username={self.user}", f"--dbname={name}", str(path), watch=watch,
        )  # fmt: skip

    async def _tool(
        self, name: str, *arguments: str, watch: Callable[[], None] | None = None
    ) -> None:
        await tools.call(
            [str(self.config.tools / name), *arguments],
            seconds=self.config.restore_seconds, watch=watch, gentle=name == "pg_restore",
            extra=self.locale,
        )  # fmt: skip

    @contextlib.asynccontextmanager
    async def _admin(self, name: str) -> Any:
        engine = create_async_engine(
            self.url(name).set(drivername="postgresql+asyncpg"), poolclass=NullPool,
            isolation_level="AUTOCOMMIT",
        )  # fmt: skip
        try:
            async with engine.connect() as connection:
                yield connection
        finally:
            await engine.dispose()


def compare(saved: dict[str, Any], found: dict[str, Any]) -> list[str]:
    """What the restored database shows differently from the manifest."""
    problems = []
    before, after = saved["tables"], found["tables"]
    for name in sorted(set(before) | set(after)):
        if name not in after:
            problems.append(f"TABLE_MISSING: {name}")
        elif name not in before:
            problems.append(f"TABLE_NOT_IN_THE_MANIFEST: {name}")
        elif before[name]["rows"] != after[name]["rows"]:
            problems.append(f"ROWS_DIFFER: {name}: {before[name]['rows']}, {after[name]['rows']}")
        elif before[name].get("sha256") != after[name].get("sha256"):
            problems.append(f"CONTENT_DIFFERS: {name}")
    if saved["schema_versions"] != found["schema_versions"]:
        problems.append("SCHEMA_VERSIONS_DIFFER")
    for name in ("foreign_keys", "constraints", "indexes", "sequences"):
        if saved["objects"][name] != found["objects"][name]:
            problems.append(
                f"OBJECTS_DIFFER: {name}: {saved['objects'][name]}, {found['objects'][name]}"
            )
    if found["objects"]["invalid_indexes"]:
        problems.append(f"INVALID_INDEXES: {found['objects']['invalid_indexes']}")
    if found["objects"]["unvalidated"] > saved["objects"]["unvalidated"]:
        problems.append("CONSTRAINTS_NOT_VALIDATED")
    return problems


async def _database(
    server: Server, config: Config, path: Path, entry: dict[str, Any], watch: Callable[[], None]
) -> tuple[dict[str, Any], list[str]]:
    name = str(entry["database"]["name"])
    begun = time.monotonic()
    await server.create(name, entry["database"])
    await server.restore(name, path, watch)
    restored = time.monotonic()
    with_digest = {table for table, item in entry["tables"].items() if "sha256" in item}
    async with database.snapshot(
        server.url(name), seconds=config.restore_seconds, lock_seconds=10
    ) as connection:
        found = await database.describe(connection, digests=with_digest, watch=watch)
        reading = await application.readable(connection)
        size = await connection.scalar(text("SELECT pg_database_size(current_database())"))
    problems = compare(entry, found) + [
        f"NOT_READABLE_BY_THIS_CODE: {schema}: {item.get('reason') or item.get('version')}"
        for schema, item in reading.items()
        if not item["readable"]
    ]
    return {
        "database": name, "tables": len(found["tables"]),
        "rows": sum(item["rows"] for item in found["tables"].values()),
        "digests": len(with_digest), "schema_versions": found["schema_versions"],
        "objects": found["objects"], "application": reading, "bytes": int(size or 0),
        "restore_seconds": round(restored - begun, 1),
        "compare_seconds": round(time.monotonic() - restored, 1),
    }, problems  # fmt: skip


def _used(path: Path) -> int:
    total = 0
    for base, _, names in os.walk(path):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(base, name)).st_blocks * 512
    return total


async def restore_check(
    config: Config, name: str, into: Path, *, seams: Seams | None = None
) -> dict[str, Any]:
    """Restores the whole backup and compares it. The outcome is recorded either way."""
    seams = seams or Seams()
    _allowed(config, into, await seams.mounts())
    place.prepare(config.target)
    with place.locked(config.target):
        wanted = manifest(config.target, name)
        databases = any(item.get("kind") == "postgres" for item in wanted["datasets"])
        socket = _socket(into) if databases else into
        started, begun = seams.clock(), time.monotonic()
        stopped = threading.Event()

        def watch() -> None:
            if stopped.is_set():
                raise Interrupted("INTERRUPTED: the check was told to end")
            if seams.clock() - started > timedelta(seconds=config.restore_seconds):
                raise Interrupted(f"RESTORE_TIMEOUT: more than {config.restore_seconds:.0f} s")
            now = seams.space(into)
            if now.free < place.reserve(config, now.total):
                raise LowSpace("LOW_SPACE: the reserve was reached during the check")

        record: dict[str, Any] = {
            "at": started.isoformat(), "backup_id": name, "state": FAILED, "into": str(into),
            "datasets": {}, "problems": [],
        }  # fmt: skip
        try:
            await _checked(config, wanted, into, socket, seams, watch, record)
            if not record["problems"]:
                record["state"] = PASSED
        except (*FAULTS, Different, Interrupted, LowSpace) as error:
            record["problems"].append(error_text(error))
        except (SQLAlchemyError, TimeoutError, ValueError) as error:
            record["problems"].append(f"RESTORED_NOT_READABLE: {database.why(error)}")
        except BaseException as error:
            stopped.set()
            record["problems"].append(f"INTERRUPTED: {type(error).__name__}")
            raise
        finally:
            record["seconds"] = round(time.monotonic() - begun, 1)
            record["bytes"] = _used(into)
            place.append(config.target / place.CHECKS, record)
    return record


async def _checked(
    config: Config, wanted: dict[str, Any], into: Path, socket: Path, seams: Seams,
    watch: Callable[[], None], record: dict[str, Any],
) -> None:  # fmt: skip
    sums = await asyncio.to_thread(verify, config.target, wanted["id"], watch)
    record["checksums"] = {"files": sums["files"], "bytes": sums["bytes"]}
    if not sums["valid"]:
        record["problems"] += sums["problems"]
        return  # a damaged file is never restored
    entries = [item for item in wanted["datasets"] if item["status"] in ("SAVED", "REFERENCED")]
    needed = 512 * MIB + sum(
        2 * item["database"]["bytes"] if item["kind"] == "postgres" else item["raw_bytes"]
        for item in entries
    )
    there = seams.space(into)
    if there.free - needed < place.reserve(config, there.total):
        raise LowSpace(f"LOW_SPACE: up to {needed // MIB} MiB needed beside the reserve")
    databases = [item for item in entries if item["kind"] == "postgres"]
    if databases:
        await tools.postgres(
            config.tools, config.postgres_major, "initdb", "pg_ctl", "postgres", "pg_restore"
        )
    place.private(into)
    server = Server(config, into, socket)
    try:
        if databases:
            await server.start()
        for item in entries:
            held = config.target / str(item["held_by"])
            path = held / item["files"][0]["name"]
            if item["kind"] == "postgres":
                found, problems = await _database(server, config, path, item, watch)
            else:
                index = held / item["files"][1]["name"]
                found = await asyncio.to_thread(
                    files.unpack, path, index, into / "files" / item["key"], watch
                )
                whole = found["files"] == found["extracted"] == item["rows"]
                problems = [f"FILE_DIFFERS: {name}" for name in found["different"]]
                problems += [] if whole else [f"FILES_MISSING: {item['key']}"]
            record["datasets"][item["key"]] = found
            record["problems"] += problems
    finally:
        await server.stop()
