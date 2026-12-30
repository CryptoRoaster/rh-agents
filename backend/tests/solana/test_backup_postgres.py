"""Local backups on a real server: one snapshot, its locks, and a complete restore.

Runs when TEST_DATABASE_URL names a server over a Unix socket, with that server's own
tools at hand. The two source databases are made here and removed here. Where the role
may not create databases, as in CI, they live on a server of their own that is started
and removed here, so nobody has to be given that right. The restore uses another server
in a short directory.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.backup import database, place, restore, run, status
from src.solana.backup.config import MIB, Config, Dataset
from src.solana.signals import persistence as signals
from src.solana.signals import runner
from src.solana.signals import sql as s
from src.solana.wallets import persistence as wallets
from src.solana.wallets import sql as w

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs PostgreSQL")


@dataclass
class Bench:
    config: Config
    wallet: URL
    signal: URL


def _tools(major: int) -> Path | None:
    named = os.environ.get("TEST_POSTGRES_TOOLS")
    found = [
        Path(named) if named else Path(f"/opt/homebrew/opt/postgresql@{major}/bin"),
        Path(f"/usr/lib/postgresql/{major}/bin"),
    ]
    return next((path for path in found if (path / "initdb").is_file()), None)


@pytest.fixture
def short() -> Iterator[Path]:
    """pytest's own directories are too long for a socket on macOS."""
    path = Path(tempfile.mkdtemp(prefix="rhb", dir="/tmp"))
    yield path
    shutil.rmtree(path)


async def _role(base: URL) -> tuple[bool, int, str]:
    admin = create_async_engine(base)
    async with admin.connect() as connection:
        found = await connection.execute(
            text(
                "SELECT rolcreatedb OR rolsuper, "
                "current_setting('server_version_num')::int / 10000, rolname::text "
                "FROM pg_roles WHERE rolname = current_user"
            )
        )
        may, major, user = found.one()
    await admin.dispose()
    return may, major, user


@pytest.fixture(scope="module")
def source() -> Iterator[tuple[URL, Path, int]]:
    """A server on which this module may create databases, its tools and its version."""
    base = make_url(os.environ["TEST_DATABASE_URL"])
    host = base.query.get("host")
    if not isinstance(host, str) or not host.startswith("/"):
        pytest.skip("TEST_DATABASE_URL names no Unix socket")
    may, major, user = asyncio.run(_role(base))
    where = _tools(major)
    if where is None:
        pytest.skip("the server's own tools are missing")
    if may:
        yield base.set(username=base.username or user), where, major
        return
    home = Path(tempfile.mkdtemp(prefix="rhs", dir="/tmp"))
    data = str(home / "data")

    def tool(name: str, *arguments: str) -> None:
        subprocess.run(
            [str(where / name), "-D", data, *arguments],
            check=True, stdout=subprocess.DEVNULL, timeout=60,
        )  # fmt: skip

    try:
        tool(
            "initdb",
            "--username=bench",
            "--auth=trust",
            "--encoding=UTF8",
            "--locale=C",
            "--no-sync",
        )
        tool(
            "pg_ctl",
            "-w",
            "-l",
            str(home / "log"),
            "-o",
            f"-k {home} -c listen_addresses=",
            "start",
        )
        try:
            query = {"host": str(home)}
            own = URL.create(base.drivername, "bench", database="postgres", query=query)
            yield own, where, major
        finally:
            tool("pg_ctl", "-w", "-m", "immediate", "stop")
    finally:
        shutil.rmtree(home)


@pytest.fixture
async def bench(tmp_path: Path, source: tuple[URL, Path, int]) -> AsyncIterator[Bench]:
    base, where, major = source
    admin = create_async_engine(base, isolation_level="AUTOCOMMIT")
    mark = uuid4().hex[:12]
    names = (f"solana_wallet_backup_{mark}", f"solana_signal_backup_{mark}")
    urls = [base.set(database=name) for name in names]
    try:
        async with admin.connect() as connection:
            for name in names:
                await connection.execute(text(f'CREATE DATABASE "{name}"'))
        await _fill(*urls)
        plain = [
            url.set(drivername="postgresql").render_as_string(hide_password=False) for url in urls
        ]
        yield Bench(
            Config(
                target=tmp_path / "target", tools=where, postgres_major=major,
                reserve_bytes=MIB, reserve_percent=0, lock_timeout_seconds=1,
                datasets=(
                    Dataset("wallet", "Wallet Memory", "postgres", (), 24, url=plain[0]),
                    Dataset("signal", "Signale", "postgres", (), 24, url=plain[1],
                            depends_on=("wallet",)),
                ),
            ),
            *urls,
        )  # fmt: skip
    finally:
        async with admin.connect() as connection:
            for name in names:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def _fill(wallet: URL, signal: URL) -> None:
    """SYNTHETIC rows only."""
    engine = create_async_engine(wallet)
    async with engine.begin() as connection:
        await wallets.migrate(connection)
        await connection.execute(
            insert(w.research_protocols).values(
                protocol="p1", rules={"b": [1, 2.5], "a": "ü"}, frozen_at=NOW, cutoff_at=NOW,
                operator="test",
            )
        )  # fmt: skip
        await connection.execute(
            insert(w.research_validation).values(
                protocol="p1", horizon_hours=24, evaluated_at=NOW, results={"net": -0.1}
            )
        )
    await engine.dispose()
    engine = create_async_engine(signal)
    async with engine.begin() as connection:
        await signals.migrate(connection)
        await connection.execute(
            insert(s.verdicts).values(
                hypothesis="h", look="24", verdict="OPEN", until=NOW, document={"n": 1},
                judged_at=NOW,
            )
        )  # fmt: skip
    await runner.freeze(async_sessionmaker(engine), operator="test", now=NOW)
    await engine.dispose()


async def _count(url: URL, table: Any) -> int:
    engine = create_async_engine(url)
    async with engine.connect() as connection:
        found = await connection.scalar(select(func.count()).select_from(table))
    await engine.dispose()
    return int(found or 0)


async def test_a_backup_restores_completely_and_the_application_reads_it(bench: Bench, short: Path):
    done = await run.backup(bench.config)
    assert done["state"] == "OK", done
    manifest = restore.manifest(bench.config.target, done["id"])
    by_key = {entry["key"]: entry for entry in manifest["datasets"]}
    assert by_key["wallet"]["schema_versions"] == {w.SCHEMA: wallets.MIGRATIONS[-1].version}
    assert by_key["signal"]["tables"]["solana_signal_intel.si_hypotheses"]["rows"] == 2
    assert all("sha256" in item for entry in by_key.values() for item in entry["tables"].values())
    checked = await restore.restore_check(bench.config, done["id"], short / "r")
    assert checked["state"] == "PASSED", checked["problems"]
    signal, wallet = checked["datasets"]["signal"], checked["datasets"]["wallet"]
    reading = signal["application"][s.SCHEMA]
    assert reading["hypotheses"] == 2 and reading["verdicts"] == 1
    assert reading["frozen_for_this_code"] == ["D", "E"]
    assert wallet["objects"]["foreign_keys"] > 0 and wallet["application"][w.SCHEMA]["readable"]
    assert (short / "r" / "pgdata").is_dir()  # left in place
    assert not (short / "r" / "pgdata" / "postmaster.pid").exists()  # and stopped
    assert status.read_status(bench.config.target, NOW)["last_restore_check"]["state"] == "PASSED"


async def test_counts_digests_and_dump_show_one_moment_and_nobody_waits(
    bench: Bench, short: Path, monkeypatch: pytest.MonkeyPatch
):
    before = await _count(bench.signal, s.state)
    call = database.tools.call
    seen: dict[str, Any] = {}

    async def between(argv: list[str], **options: Any) -> str:
        if argv[0].endswith("pg_dump") and "signal_backup" in argv[-1]:
            engine = create_async_engine(bench.signal)
            async with engine.begin() as connection:  # a writer, after the count, before the dump
                await connection.execute(text("SET LOCAL lock_timeout = '1s'"))
                await connection.execute(
                    insert(s.state).values(key="late", value={"n": 1}, updated_at=NOW)
                )
                seen["modes"] = set(
                    await connection.scalars(
                        text(
                            "SELECT DISTINCT l.mode FROM pg_locks l JOIN pg_stat_activity a "
                            "USING (pid) WHERE a.state = 'idle in transaction' AND l.locktype = "
                            "'relation' AND l.pid <> pg_backend_pid() "
                            "AND a.datname = current_database()"
                        )
                    )
                )
            await engine.dispose()
        return await call(argv, **options)

    monkeypatch.setattr(database.tools, "call", between)
    done = await run.backup(bench.config)
    assert done["state"] == "OK", done
    assert seen["modes"] == {"AccessShareLock"}
    assert await _count(bench.signal, s.state) == before + 1
    entry = restore.manifest(bench.config.target, done["id"])["datasets"][1]
    assert entry["tables"]["solana_signal_intel.si_state"]["rows"] == before
    checked = await restore.restore_check(bench.config, done["id"], short / "r")
    assert checked["state"] == "PASSED", checked["problems"]


async def test_a_table_that_is_locked_or_not_readable_fails_the_run(bench: Bench):
    engine = create_async_engine(bench.signal)
    async with engine.begin() as connection:
        await connection.execute(text("LOCK TABLE solana_signal_intel.si_state"))
        done = await run.backup(bench.config)
    await engine.dispose()
    assert done["state"] == "FAILED" and "DATABASE_NOT_READABLE: signal" in done["error"]
    assert place.backups(bench.config.target)[0] == []
    assert (bench.config.target / f"{done['id']}.incomplete" / "wallet.dump").is_file()


async def test_a_role_without_rights_fails_the_run(bench: Bench, monkeypatch: pytest.MonkeyPatch):
    """The role is changed inside the snapshot: no role is created on the server."""
    describe = database.describe

    async def poor(connection: Any, **options: Any) -> dict[str, Any]:
        await connection.execute(text("SET LOCAL ROLE pg_monitor"))
        return await describe(connection, **options)

    monkeypatch.setattr(database, "describe", poor)
    engine = create_async_engine(bench.wallet)
    async with engine.connect() as connection:
        strong = await connection.scalar(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        )
    await engine.dispose()
    if not strong:
        pytest.skip("the role cannot take another one")
    done = await run.backup(bench.config)
    assert done["state"] == "FAILED" and "permission denied" in done["error"]


async def test_a_row_changed_after_the_backup_is_told_from_the_saved_one(
    bench: Bench, short: Path, monkeypatch: pytest.MonkeyPatch
):
    done = await run.backup(bench.config)
    original = restore.Server.restore

    async def altered(
        self: restore.Server, name: str, path: Path, watch: Callable[[], None]
    ) -> None:
        await original(self, name, path, watch)
        if "signal_backup" in name:
            async with self._admin(name) as connection:
                await connection.execute(
                    text("UPDATE solana_signal_intel.si_verdicts SET verdict = 'OTHER'")
                )

    monkeypatch.setattr(restore.Server, "restore", altered)
    checked = await restore.restore_check(bench.config, done["id"], short / "r")
    assert checked["state"] == "FAILED"
    assert checked["problems"] == ["CONTENT_DIFFERS: solana_signal_intel.si_verdicts"]
    assert not (short / "r" / "pgdata" / "postmaster.pid").exists()


async def test_a_cancelled_restore_stops_its_server(
    bench: Bench, short: Path, monkeypatch: pytest.MonkeyPatch
):
    done = await run.backup(bench.config)
    reached = asyncio.Event()

    async def hanging(*_: Any) -> None:
        reached.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(restore.Server, "restore", hanging)
    task = asyncio.create_task(restore.restore_check(bench.config, done["id"], short / "r"))
    await reached.wait()
    assert (short / "r" / "pgdata" / "postmaster.pid").exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (short / "r" / "pgdata" / "postmaster.pid").exists()
    assert place.lines(bench.config.target / place.CHECKS)[-1]["state"] == "FAILED"
