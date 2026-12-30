"""Local backups without PostgreSQL: runs, refusals, the status, and that nothing is deleted.

The database dump is a fake that writes bytes; files, locks, processes and the
target directory are real and lie in tmp_path.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.solana.backup import __main__ as cli
from src.solana.backup import (
    config,
    database,
    files,
    forecast,
    place,
    restore,
    run,
    sensitive,
    status,
    tools,
)
from src.solana.backup.config import GIB, Config, ConfigRefused, Dataset

NOW = datetime(2026, 12, 29, 3, 10, tzinfo=UTC)
PACKAGE = Path(config.__file__).parent
OPS = Path(__file__).resolve().parents[3] / "ops" / "intelligence-backup"
URL = "postgresql://someone@/solana_wallet_x?host=/run/sock&port=5"


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


async def _versions(_: Config) -> dict[str, str]:
    return {"pg_dump": "17.0"}


async def _commit() -> dict[str, object]:
    return {"commit": "a" * 40, "changed": False}


async def _size(_: Dataset, __: Config) -> int:
    return 1000


async def _local() -> list[tools.Mount]:
    return [tools.Mount("/dev/disk3s1", "/", "apfs", True)]


async def _one_disk(_: tools.Mount | None) -> frozenset[str]:
    return frozenset({"disk0"})


def _dump(content: bytes = b"dump", fail: BaseException | None = None) -> run.Dump:
    async def dump(
        item: Dataset, _: Config, directory: Path, watch: Callable[[], None]
    ) -> dict[str, Any]:
        (directory / f"{item.key}.dump").write_bytes(content)
        watch()
        if fail is not None:
            raise fail
        return {
            "taken_at": seen.clock().isoformat(), "rows": 3, "files": [f"{item.key}.dump"],
            "schema_versions": {"solana_wallet_intel": 12},
            "database": {"name": "solana_wallet_x", "bytes": 10},
            "tables": {"a.b": {"rows": 3}},
        }  # fmt: skip

    seen = SEAMS
    return dump


SEAMS = run.Seams(
    clock=Clock(), space=lambda _: place.Space(90 * GIB, 700 * GIB), mounts=_local,
    physical=_one_disk, commit=_commit, versions=_versions, size=_size,
)  # fmt: skip


def _seams(clock: Clock | None = None, **changed: Any) -> run.Seams:
    moment = clock or Clock()

    async def dump(*arguments: Any) -> dict[str, Any]:
        facts = await _dump()(*arguments)
        return {**facts, "taken_at": moment().isoformat()}

    return replace(SEAMS, **{"clock": moment, "dump": dump, **changed})


@pytest.fixture
def place_of(tmp_path: Path) -> Config:
    source = tmp_path / "source"
    source.mkdir()
    (source / "state.json").write_text('{"state": "RUNNING"}')
    (source / "journal.jsonl").write_text('{"n": 1}\n{"n": 2}\n')
    return Config(
        target=tmp_path / "target", tools=tmp_path / "tools", lock_wait_seconds=0,
        datasets=(
            Dataset("wallet", "Wallet Memory", "postgres", ("Wallet Memory",), 24, url=URL),
            Dataset("state", "Betriebszustand", "files", (), 24, paths=(str(source),)),
        ),
    )  # fmt: skip


def _tree(path: Path) -> dict[str, str]:
    return {
        str(item.relative_to(path)): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in sorted(path.rglob("*"))
        if item.is_file()
    }


# ----------------------------------------------------------------------------- a run


async def test_a_backup_is_complete_private_and_described(place_of: Config):
    done = await run.backup(place_of, seams=_seams())
    assert done["state"] == "OK" and done["saved"] == ["wallet", "state"]
    directory = place_of.target / done["id"]
    found = json.loads((directory / "manifest.json").read_text())
    assert found["format"] == place.FORMAT and found["status"] == "COMPLETE"
    assert found["code"]["commit"] == "a" * 40 and found["tools"] == {"pg_dump": "17.0"}
    assert found["redundancy"]["same_disk"] is True
    assert "no common moment across databases" in found["consistency"][0]
    wallet, state = found["datasets"]
    assert wallet["schema_versions"] == {"solana_wallet_intel": 12} and wallet["rows"] == 3
    assert wallet["files"][0]["sha256"] == hashlib.sha256(b"dump").hexdigest()
    assert state["rows"] == 2 and state["skipped"] == [] and state["held_by"] == done["id"]
    assert stat.S_IMODE(place_of.target.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    ours = [p for p in place_of.target.rglob("*") if p.is_file() and p.suffix != ".dump"]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in ours)
    assert restore.verify(place_of.target, done["id"])["valid"]


async def test_what_is_not_due_refers_to_the_backup_that_holds_it(place_of: Config):
    weekly = replace(place_of.datasets[1], every_hours=168)
    once = replace(weekly, key="archive", every_hours=0)
    setup = replace(place_of, datasets=(place_of.datasets[0], weekly, once))
    clock = Clock()
    first = await run.backup(setup, seams=_seams(clock))
    clock.now += timedelta(minutes=5)
    assert (await run.backup(setup, seams=_seams(clock)))["state"] == "NOTHING_DUE"
    clock.now = NOW + timedelta(hours=23, minutes=50)  # launchd starts at the hour, not the second
    second = await run.backup(setup, seams=_seams(clock))
    assert second["saved"] == ["wallet"]
    entries = json.loads((setup.target / second["id"] / "manifest.json").read_text())["datasets"]
    assert [e["status"] for e in entries] == ["SAVED", "REFERENCED", "REFERENCED"]
    assert entries[1]["held_by"] == entries[2]["held_by"] == first["id"]
    assert restore.verify(setup.target, second["id"])["files"] == 5
    clock.now = NOW + timedelta(days=8)
    assert (await run.backup(setup, seams=_seams(clock)))["saved"] == ["wallet", "state"]
    clock.now += timedelta(minutes=1)
    assert (await run.backup(setup, only=["archive"], seams=_seams(clock)))["saved"] == ["archive"]


async def test_a_reference_to_files_that_are_gone_is_not_trusted(place_of: Config):
    setup = replace(place_of, datasets=(replace(place_of.datasets[1], every_hours=0),))
    clock = Clock()
    first = await run.backup(setup, seams=_seams(clock))
    (setup.target / first["id"] / "state.tar.gz").write_bytes(b"short")
    clock.now += timedelta(hours=1)
    assert (await run.backup(setup, seams=_seams(clock)))["saved"] == ["state"]


@pytest.mark.parametrize(
    ("fault", "said"),
    [
        (database.DatabaseFailed("DATABASE_NOT_READABLE: wallet"), "DATABASE_NOT_READABLE"),
        (tools.ToolFailed("TOOL_TIMEOUT: pg_dump after 5 s"), "TOOL_TIMEOUT"),
        (PermissionError(13, "Permission denied", "/x/y"), "NOT_PERMITTED: /x/y"),
        (run.Interrupted("RUN_TIMEOUT"), "RUN_TIMEOUT"),
    ],
)
async def test_a_failed_run_stays_visible_and_is_never_a_backup(
    place_of: Config, fault: BaseException, said: str
):
    clock = Clock()
    good = await run.backup(place_of, seams=_seams(clock))
    before = _tree(place_of.target / good["id"])
    clock.now += timedelta(days=1)
    failed = await run.backup(place_of, seams=_seams(clock, dump=_dump(fail=fault)))
    assert failed["state"] == "FAILED" and said in failed["error"]
    left = place_of.target / f"{failed['id']}.incomplete"
    assert (left / "wallet.dump").read_bytes() == b"dump"  # kept, not cleaned up
    assert json.loads((left / "failure.json").read_text())["error"] == failed["error"]
    valid, bad, incomplete = place.backups(place_of.target)
    assert [v["id"] for v in valid] == [good["id"]] and not bad and incomplete == [left.name]
    with pytest.raises(ConfigRefused, match="NOT_A_VALID_BACKUP"):
        restore.manifest(place_of.target, failed["id"])
    shown = status.read_status(place_of.target, clock.now)
    assert shown["state"] == "FAILED" and shown["last_success"]["id"] == good["id"]
    assert shown["last_attempt"]["error"] == failed["error"]
    assert _tree(place_of.target / good["id"]) == before


async def test_an_unexpected_end_is_recorded_before_it_is_passed_on(place_of: Config):
    with pytest.raises(RuntimeError):
        await run.backup(place_of, seams=_seams(dump=_dump(fail=RuntimeError("bug"))))
    assert status.read_status(place_of.target, NOW)["state"] == "FAILED"


async def test_a_cancelled_run_is_failed_and_not_published(place_of: Config):
    reached = asyncio.Event()

    async def slow(*arguments: Any) -> dict[str, Any]:
        await _dump()(*arguments)
        reached.set()
        await asyncio.sleep(60)
        return {}

    task = asyncio.create_task(run.backup(place_of, seams=_seams(dump=slow)))
    await reached.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    found = status.read_status(place_of.target, NOW)
    assert found["state"] == "FAILED" and "INTERRUPTED" in found["last_attempt"]["error"]
    assert found["backups"] == 0 and found["reason"] == "NO_BACKUP"


def test_a_killed_run_is_recognised_without_its_own_word(place_of: Config):
    place.prepare(place_of.target)
    gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)  # fmt: skip
    attempt = {"id": "x", "started_at": NOW.isoformat(), "state": "RUNNING", "error": None,
               "deadline_at": (NOW + timedelta(hours=2)).isoformat()}  # fmt: skip
    place.write(place_of.target / place.ATTEMPT, {**attempt, "pid": int(gone.stdout)})
    assert status.read_status(place_of.target, NOW)["state"] == "FAILED"
    place.write(place_of.target / place.ATTEMPT, {**attempt, "pid": os.getpid()})
    assert status.read_status(place_of.target, NOW)["state"] == "RUNNING"
    assert status.read_status(place_of.target, NOW + timedelta(hours=3))["state"] == "FAILED"


# -------------------------------------------------------------------- lock and space


def _hold(lock: Path) -> subprocess.Popen[bytes]:
    code = (
        "import fcntl,sys,time; f=open(sys.argv[1]); fcntl.flock(f, fcntl.LOCK_EX);"
        "print('held', flush=True); time.sleep(60)"
    )
    return subprocess.Popen([sys.executable, "-c", code, str(lock)], stdout=subprocess.PIPE)


async def test_a_second_run_and_a_restore_check_wait_outside(
    place_of: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(restore, "SOCKET_LIMIT", 1000)
    done = await run.backup(place_of, seams=_seams())
    before = _tree(place_of.target)
    holding = _hold(place_of.target / place.LOCK)
    try:
        assert holding.stdout is not None and holding.stdout.readline() == b"held\n"
        with pytest.raises(place.Locked):
            await run.backup(place_of, seams=_seams())
        with pytest.raises(place.Locked):
            await restore.restore_check(place_of, done["id"], tmp_path / "r", seams=_seams())
        assert _tree(place_of.target) == before and not (tmp_path / "r").exists()
    finally:
        holding.send_signal(signal.SIGKILL)
        holding.wait()
    # The kernel freed the lock with the process: no stale lock keeps a run away.
    clock = Clock(NOW + timedelta(days=1))
    assert (await run.backup(place_of, seams=_seams(clock)))["state"] == "OK"


async def test_low_space_suspends_the_run_before_anything_is_written(place_of: Config):
    low = _seams(space=lambda _: place.Space(41 * GIB, 700 * GIB), size=_big)
    done = await run.backup(place_of, seams=low)
    assert done["state"] == "SUSPENDED_LOW_SPACE" and "stay reserved" in done["error"]
    names = {p.name for p in place_of.target.iterdir()}
    assert names == {place.LOCK, place.ATTEMPT, place.ATTEMPTS, place.SETTINGS}
    assert status.read_status(place_of.target, NOW)["state"] == "SUSPENDED_LOW_SPACE"
    assert "LOW_SPACE" in {w["code"] for w in status.read_status(place_of.target, NOW)["warnings"]}


async def _big(_: Dataset, __: Config) -> int:
    return 2 * GIB


async def test_space_that_runs_out_during_the_run_ends_it(place_of: Config):
    answers = iter([90 * GIB, 90 * GIB])
    low = _seams(space=lambda _: place.Space(next(answers, 1), 700 * GIB))
    done = await run.backup(place_of, seams=low)
    assert done["state"] == "SUSPENDED_LOW_SPACE" and done["id"] is not None
    assert place.backups(place_of.target)[0] == []


def test_the_reserve_is_the_larger_of_both(place_of: Config):
    assert place.reserve(place_of, 100 * GIB) == 40 * GIB
    assert place.reserve(place_of, 2000 * GIB) == 100 * GIB


# ----------------------------------------------------------------- where it may lie


async def test_a_target_in_a_worktree_in_a_source_or_on_the_network_is_refused(
    place_of: Config, tmp_path: Path
):
    for marker in ("file", "directory"):
        repository = tmp_path / marker
        repository.mkdir()
        if marker == "file":
            (repository / ".git").write_text("gitdir: elsewhere")
        else:
            (repository / ".git").mkdir()
        with pytest.raises(ConfigRefused, match="INSIDE_A_GIT_WORKTREE"):
            await run.backup(replace(place_of, target=repository / "b" / "c"), seams=_seams())
        assert not (repository / "b").exists()
    (tmp_path / "link").symlink_to(tmp_path / "source")
    with pytest.raises(ConfigRefused, match="INSIDE_A_SOURCE"):
        await run.backup(replace(place_of, target=tmp_path / "link" / "b"), seams=_seams())

    here = os.path.realpath(tmp_path)  # noqa: ASYNC240

    async def network() -> list[tools.Mount]:
        return [*await _local(), tools.Mount("//nas/x", here, "smbfs", False)]

    with pytest.raises(ConfigRefused, match="NETWORK_FILE_SYSTEM"):
        await run.backup(place_of, seams=_seams(mounts=network))
    assert not place_of.target.exists()
    allowed = replace(place_of, allow_network=True)
    assert (await run.backup(allowed, seams=_seams(mounts=network)))["state"] == "OK"


async def test_a_target_others_can_read_is_refused_and_not_changed(place_of: Config):
    place_of.target.mkdir(mode=0o755)
    place_of.target.chmod(0o755)
    with pytest.raises(ConfigRefused, match="TARGET_NOT_PRIVATE"):
        await run.backup(place_of, seams=_seams())
    assert stat.S_IMODE(place_of.target.stat().st_mode) == 0o755


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write everywhere")
async def test_missing_permissions_are_named(place_of: Config, tmp_path: Path):
    (tmp_path / "source" / "journal.jsonl").chmod(0)
    failed = await run.backup(place_of, seams=_seams())
    assert failed["state"] == "FAILED" and failed["error"].startswith("NOT_PERMITTED: ")
    assert failed["error"].endswith("journal.jsonl")
    place_of.target.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            await run.backup(place_of, seams=_seams(Clock(NOW + timedelta(hours=1))))
        assert status.read_status(place_of.target, NOW)["state"] == "FAILED"
    finally:
        place_of.target.chmod(0o700)


def test_mounts_of_both_systems_are_understood():
    mac = tools.parse_mounts(
        "/dev/disk3s7 on /Volumes/Coding (apfs, local, journaled)\n"
        "//u@nas._smb._tcp.local/Coding on /Volumes/Coding-1 (smbfs, nodev, mounted by k)\n"
        "/dev/disk3s1 on / (apfs, sealed, local)\n",
        "darwin",
    )
    assert [m.local for m in mac] == [True, False, True]
    found = tools.mount_of(Path("/Volumes/Coding-1/x"), mac)
    assert found is not None and found.kind == "smbfs"
    found = tools.mount_of(Path("/Volumes/Coding/x"), mac)
    assert found is not None and found.device == "/dev/disk3s7"
    linux = tools.parse_mounts(
        "/dev/sda1 on / type ext4 (rw)\nnas:/x on /mnt/nas type nfs4 (rw)\n", "linux"
    )
    assert [m.local for m in linux] == [True, False]


async def test_redundancy_is_claimed_only_when_it_is_proven(place_of: Config):
    async def unknown(_: tools.Mount | None) -> frozenset[str]:
        return frozenset()

    async def two() -> list[tools.Mount]:
        return [*await _local(), tools.Mount("/dev/disk9s1", str(place_of.target), "apfs", True)]

    async def by_device(mount: tools.Mount | None) -> frozenset[str]:
        assert mount is not None
        return frozenset({mount.device[:10]})

    assert await run.same_disk(place_of, await _local(), _seams(physical=unknown))
    assert not await run.same_disk(place_of, await two(), _seams(physical=by_device))


# --------------------------------------------------------------------------- secrets

BASE58 = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"


@pytest.mark.parametrize(
    "content",
    [
        "HELIUS_API_KEY=0123456789abcdef\n",
        'export RPC_API_KEY="0123456789abcdef"\n',
        '{"bot_token": "abcdefghijkl"}',
        "https://rpc.example/?api-key=0123456789abcdef",
        "postgresql://user:hunter2@host/db",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "123456789:AAabcdefghijklmnopqrstuvwxyz0123456",
        json.dumps(list(range(64))),
        "x" * (sensitive.CHUNK - 5) + "HELIUS_API_KEY=0123456789abcdef",
    ],
)
def test_a_secret_is_recognised_by_its_shape(content: str, tmp_path: Path):
    path = tmp_path / "f"
    path.write_text(content)
    with path.open("rb") as handle:
        assert sensitive.found_in(handle, path.stat().st_size)


@pytest.mark.parametrize(
    "content",
    [
        "SOLANA_WALLET_DATABASE_URL=postgresql+asyncpg://solana_wi@/db?host=/s&port=1\n",
        "HELIUS_API_KEY_FILE=/Users/x/helius\nAPI_KEY=$HELIUS\n",
        json.dumps({"token": BASE58, "mint": BASE58, "keys": [BASE58]}),
        "https://example.org/a:b?mint=1",
        "",
    ],
)
def test_ordinary_state_is_not_taken_for_a_secret(content: str, tmp_path: Path):
    path = tmp_path / "f"
    path.write_text(content)
    with path.open("rb") as handle:
        assert not sensitive.found_in(handle, path.stat().st_size)


async def test_secrets_links_and_server_directories_stay_out_and_are_named(
    place_of: Config, tmp_path: Path
):
    source = tmp_path / "source"
    (source / "helius.key").write_text("anything")
    (source / "service.env").write_text("X_API_KEY=sssshhhh-this-is-secret\n")
    (source / "link").symlink_to("/etc/hosts")
    (source / "pgdata").mkdir()
    (source / "pgdata" / "PG_VERSION").write_text("17")
    (source / "pgdata" / "base").write_text("x")
    done = await run.backup(place_of, seams=_seams())
    directory = place_of.target / done["id"]
    said = (directory / "manifest.json").read_text() + (directory / "state.index.json").read_text()
    assert "sssshhhh" not in said and "anything" not in said
    entry = json.loads((directory / "manifest.json").read_text())["datasets"][1]
    states = {Path(item["name"]).name: item["state"] for item in entry["skipped"]}
    assert states == {
        "helius.key": files.SECRET, "service.env": files.SECRET, "link": files.LINK,
        "pgdata": files.DATA_DIRECTORY,
    }  # fmt: skip
    unpacked = files.unpack(
        directory / "state.tar.gz", directory / "state.index.json", tmp_path / "out", lambda: None
    )
    assert unpacked == {"files": 2, "extracted": 2, "different": []}
    codes = {w["code"]: w["text"] for w in status.read_status(place_of.target, NOW)["warnings"]}
    assert codes["SECRETS_SKIPPED"].startswith("2 Dateien")


def test_an_error_never_repeats_a_secret():
    assert sensitive.redacted("failed: postgresql://u:hunter2@h/d") == "REDACTED"
    assert database.why(ValueError("bot_token=abcdefghijk")) == "REDACTED"


# ------------------------------------------------------------------ damage and restore


async def test_a_damaged_backup_is_found_and_never_restored(
    place_of: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    done = await run.backup(place_of, seams=_seams())
    path = place_of.target / done["id"] / "state.tar.gz"
    content = bytearray(path.read_bytes())
    content[len(content) // 2] ^= 1
    path.write_bytes(bytes(content))
    found = restore.verify(place_of.target, done["id"])
    assert not found["valid"]
    assert found["problems"] == [f"CHECKSUM_DIFFERS: {done['id']}/state.tar.gz"]
    with pytest.raises(ConfigRefused, match="SOCKET_PATH_TOO_LONG"):
        await restore.restore_check(place_of, done["id"], tmp_path / ("r" * 100), seams=_seams())
    monkeypatch.setattr(restore, "SOCKET_LIMIT", 1000)
    checked = await restore.restore_check(place_of, done["id"], tmp_path / "r", seams=_seams())
    assert checked["state"] == "FAILED" and not (tmp_path / "r").exists()
    shown = status.read_status(place_of.target, NOW)
    assert shown["last_restore_check"]["state"] == "FAILED"
    assert "RESTORE_CHECK_FAILED" in {w["code"] for w in shown["warnings"]}


async def test_files_restore_into_an_empty_directory_only(place_of: Config, tmp_path: Path):
    setup = replace(place_of, datasets=(place_of.datasets[1],))
    done = await run.backup(setup, seams=_seams())
    manifest = _tree(setup.target / done["id"])
    used = tmp_path / "used"
    used.mkdir()
    (used / "postmaster.pid").write_text("1")
    for into, said in (
        (used, "DIRECTORY_NOT_EMPTY"),
        (used / "postmaster.pid", "DIRECTORY_NOT_EMPTY"),
        (setup.target / "r", "INSIDE_THE_BACKUPS"),
        (tmp_path / "source" / "r", "INSIDE_A_SOURCE"),
        (Path("r"), "PATH_NOT_ABSOLUTE"),
    ):
        with pytest.raises(ConfigRefused, match=said):
            await restore.restore_check(setup, done["id"], into, seams=_seams())
    assert not (setup.target / place.CHECKS).exists()
    checked = await restore.restore_check(setup, done["id"], tmp_path / "r", seams=_seams())
    assert checked["state"] == "PASSED" and checked["datasets"]["state"]["files"] == 2
    assert _tree(setup.target / done["id"]) == manifest  # the manifest is never touched
    assert status.read_status(setup.target, NOW)["last_restore_check"]["state"] == "PASSED"


def test_every_difference_after_a_restore_is_reported():
    objects = {"foreign_keys": 1, "constraints": 1, "indexes": 1, "sequences": 0,
               "unvalidated": 0, "invalid_indexes": 0}  # fmt: skip
    tables = {"a.x": {"rows": 1, "sha256": "1"}, "a.y": {"rows": 1}, "a.z": {"rows": 1}}
    saved = {"tables": tables, "schema_versions": {"a": 1}, "objects": objects}
    assert restore.compare(saved, saved) == []
    found = {
        "tables": {"a.x": {"rows": 1, "sha256": "2"}, "a.y": {"rows": 2}, "a.n": {"rows": 0}},
        "schema_versions": {"a": 2},
        "objects": {**objects, "foreign_keys": 0, "invalid_indexes": 1, "unvalidated": 1},
    }
    said = " ".join(restore.compare(saved, found))
    for word in ("CONTENT_DIFFERS: a.x", "ROWS_DIFFER: a.y", "TABLE_MISSING: a.z",
                 "TABLE_NOT_IN_THE_MANIFEST: a.n", "SCHEMA_VERSIONS_DIFFER", "foreign_keys",
                 "INVALID_INDEXES", "CONSTRAINTS_NOT_VALIDATED"):  # fmt: skip
        assert word in said


def test_a_restore_knows_no_address_of_another_server():
    parameters = cli.parse(["restore-check", "20261229T031000Z", "--config", "c", "--into", "/r"])
    assert set(vars(parameters)) == {"command", "config", "id", "into"}
    source = (PACKAGE / "restore.py").read_text()
    # Its addresses are made here, from its own socket; the configured ones are not read.
    assert "listen_addresses = ''" in source
    assert ".database()" not in source and 'entry["database"]["host"]' not in source


# ---------------------------------------------------------------------------- status


def _fake(target: Path, at: datetime, size: int = 100, every: float = 24, **more: Any) -> str:
    name = place.identifier(at)
    (target / name).mkdir(mode=0o700)
    (target / name / "w.dump").write_bytes(b"x" * size)
    entry = {
        "key": "w", "name": "Wallet", "modules": ["M"], "every_hours": every, "status": "SAVED",
        "held_by": name, "bytes": size, "rows": 1, "taken_at": at.isoformat(),
        "files": [{"name": "w.dump", "bytes": size}], "database": {"name": "d"},
        "schema_versions": {"s": 1}, **more,
    }  # fmt: skip
    place.write(target / name / place.MANIFEST, {
        "format": place.FORMAT, "id": name, "status": "COMPLETE", "bytes": size,
        "finished_at": at.isoformat(), "datasets": [entry],
    })  # fmt: skip
    return name


FIELDS = {
    "available", "reason", "state", "last_success", "last_attempt", "next_run_at", "overdue",
    "last_restore_check", "free_bytes", "reserve_bytes", "total_bytes", "backups", "gaps",
    "forecast", "same_disk", "warnings",
}  # fmt: skip


def test_the_status_of_nothing_and_of_something_unreadable(tmp_path: Path):
    found = status.read_status(tmp_path / "none", NOW)
    assert (found["reason"], found["state"]) == ("NOT_CONFIGURED", "NEVER") and set(found) == FIELDS
    found = status.read_status(tmp_path, NOW)
    assert found["reason"] == "NO_BACKUP" and not found["available"] and set(found) == FIELDS
    for name in (place.SETTINGS, place.ATTEMPT, place.CHECKS):
        (tmp_path / name).write_bytes(b"\xff{not json")
    broken = tmp_path / "20261228T031000Z"
    broken.mkdir()
    (broken / place.MANIFEST).write_text('{"format": "rh-intelligence-backup/1"}')
    found = status.read_status(tmp_path, NOW)
    assert found["backups"] == 0 and set(found) == FIELDS
    assert "UNREADABLE_BACKUPS" in {w["code"] for w in found["warnings"]}
    if os.geteuid() != 0:
        tmp_path.chmod(0)
        try:
            assert status.read_status(tmp_path, NOW)["reason"] == "UNREADABLE"
        finally:
            tmp_path.chmod(0o700)


def test_a_manifest_with_wrong_types_never_raises(tmp_path: Path):
    _fake(tmp_path, NOW, every_hours="often", skipped=[1])
    found = status.read_status(tmp_path, NOW)
    assert set(found) == FIELDS and json.dumps(found)


def test_overdue_gaps_and_the_next_run(tmp_path: Path):
    for days in (10, 9, 5, 4):
        _fake(tmp_path, NOW - timedelta(days=days))
    place.write(tmp_path / place.SETTINGS, {
        "installed": True, "hours": [4], "minute": 10, "overdue_hours": 30, "same_disk": True,
        "reserve_bytes": 1, "reserve_percent": 0,
    })  # fmt: skip
    found = status.read_status(tmp_path, NOW)
    assert found["state"] == "OVERDUE" and found["overdue"] and found["available"]
    assert [gap["hours"] for gap in found["gaps"]] == [96.0, 96.0]
    assert found["gaps"][-1]["until"] == NOW.isoformat()
    at = datetime.fromisoformat(found["next_run_at"])
    assert NOW < at <= NOW + timedelta(hours=25)
    assert (at.astimezone().hour, at.astimezone().minute) == (4, 10)
    _fake(tmp_path, NOW)
    found = status.read_status(tmp_path, NOW + timedelta(hours=29))
    assert found["state"] == "OK" and not found["overdue"]
    assert found["last_success"]["age_seconds"] == 29 * 3600
    assert json.loads(json.dumps(found)) == found
    assert {w["code"] for w in found["warnings"]} == {"SAME_DISK", "NO_RESTORE_CHECK"}


def test_one_late_or_lost_data_set_is_enough(tmp_path: Path):
    _fake(tmp_path, NOW, taken_at=(NOW - timedelta(days=3)).isoformat())
    assert status.read_status(tmp_path, NOW)["state"] == "OVERDUE"
    name = _fake(tmp_path, NOW + timedelta(minutes=1))
    assert status.read_status(tmp_path, NOW + timedelta(minutes=2))["state"] == "OK"
    (tmp_path / name / "w.dump").write_bytes(b"")
    found = status.read_status(tmp_path, NOW + timedelta(minutes=2))
    assert found["state"] == "OVERDUE" and "FILES_LOST" in {w["code"] for w in found["warnings"]}
    _fake(tmp_path, NOW + timedelta(minutes=3), status="NOT_HELD")
    found = status.read_status(tmp_path, NOW + timedelta(minutes=4))
    assert found["overdue"] and "DATASET_NOT_HELD" in {w["code"] for w in found["warnings"]}


def test_the_forecast_counts_the_growth_of_the_dumps(tmp_path: Path):
    for day, size in enumerate((100, 120, 140)):
        _fake(tmp_path, NOW + timedelta(days=day), size)
    good, _, _ = place.backups(tmp_path)
    assert forecast.growth(good) == (140.0, 20.0)
    # 140 d + 10 d^2 = 1600 has the solution 7.5
    assert forecast.days_until(1612.5, 140, 20) == pytest.approx(7.5)
    assert forecast.days_until(1400, 140, 0) == 10
    assert forecast.days_until(-1, 140, 20) == 0 and forecast.days_until(5, 0, 0) is None
    assert forecast.growth([]) == (0.0, 0.0)


def test_retention_is_a_preview(tmp_path: Path):
    names = [_fake(tmp_path, NOW - timedelta(days=day), 10) for day in range(60, -1, -1)]
    _fake(tmp_path, NOW + timedelta(hours=1), held_by=names[3])
    before = _tree(tmp_path)
    found = forecast.retention(place.backups(tmp_path)[0])
    by_name = {row["id"]: row["preview"] for row in found["backups"]}
    assert found["deletes"] is False and by_name[names[-2]] == "KEEP"
    assert by_name[names[3]] == "KEEP_REFERENCED"
    assert "WOULD_BE_A_CANDIDATE" in by_name.values()
    assert found["kept_bytes"] + found["candidate_bytes"] == 710
    assert _tree(tmp_path) == before


# ----------------------------------------------------------- configuration and commands


def _raw(**changed: Any) -> dict[str, Any]:
    dataset = {"key": "w", "name": "W", "kind": "postgres", "url": URL}
    return {"target": "/b", "tools": "/t", "dataset": [dataset], **changed}


@pytest.mark.parametrize(
    ("raw", "said"),
    [
        (_raw(target="b"), "PATH_NOT_ABSOLUTE"),
        (_raw(rotate=True), "UNKNOWN_SETTING"),
        (_raw(dataset=[]), "NO_DATASETS"),
        (_raw(schedule={"hours": [24]}), "OUT_OF_RANGE"),
        (_raw(schedule={"overdue_hours": 5}), "OUT_OF_RANGE"),
        (_raw(space={"reserve_gib": 0}), "OUT_OF_RANGE"),
        (_raw(dataset=[{**_raw()["dataset"][0], "key": "../x"}]), "DATASET_KEY"),
        (_raw(dataset=[{**_raw()["dataset"][0], "depends_on": ["y"]}]), "UNKNOWN_DEPENDENCY"),
        (_raw(dataset=[{**_raw()["dataset"][0], "key": k} for k in "ab"]), "SAME_DATABASE_TWICE"),
        (_raw(dataset=[{**_raw()["dataset"][0], "url": "postgresql://u:pw@/d?host=/s"}]),
         "PASSWORD_IN_URL"),
        (_raw(dataset=[{**_raw()["dataset"][0], "url": "postgresql://u@localhost/d"}]),
         "SOCKET_REQUIRED"),
        (_raw(dataset=[{**_raw()["dataset"][0], "url": "sqlite:///x"}]), "NOT_A_DATABASE_URL"),
    ],
)  # fmt: skip
def test_a_configuration_that_is_not_clear_is_refused(raw: dict[str, Any], said: str):
    with pytest.raises(ConfigRefused, match=said) as error:
        config.parse(raw)
    assert "pw@" not in str(error.value)


def test_the_example_configuration_is_valid():
    found = config.load(OPS / "backup.toml.example")
    databases = {str(d.database().database) for d in found.datasets if d.kind == "postgres"}
    assert {"solana_wallet_intel_wglive01", "solana_signal_intel_wglive01",
            "solana_budget_wglive01"} <= databases  # fmt: skip
    assert found.reserve_bytes >= 30 * GIB and not found.allow_network
    assert cli.calendar(found).count("<dict>") == len(found.hours)


async def test_the_tools_must_have_the_configured_major_version(tmp_path: Path):
    program = tmp_path / "pg_dump"
    program.write_text("#!/bin/sh\necho 'pg_dump (PostgreSQL) 16.14 (Homebrew)'\n")
    program.chmod(0o700)
    with pytest.raises(tools.ToolFailed, match="TOOL_VERSION"):
        await tools.postgres(tmp_path, 17, "pg_dump")
    assert await tools.postgres(tmp_path, 16, "pg_dump") == {"pg_dump": "16.14"}
    with pytest.raises(tools.ToolFailed, match="TOOL_MISSING"):
        await tools.postgres(tmp_path, 16, "pg_restore")


async def test_a_tool_is_ended_in_time_and_with_its_children(tmp_path: Path):
    marker = tmp_path / "late"
    script = f"(sleep 3; touch {marker}) & wait"
    loop = asyncio.get_running_loop()
    begun = loop.time()
    with pytest.raises(tools.ToolFailed, match="TOOL_TIMEOUT: sh"):
        await tools.call(["/bin/sh", "-c", script], seconds=0.3)
    assert loop.time() - begun < 2.5
    await asyncio.sleep(3.2)
    assert not marker.exists()

    def full() -> None:
        raise run.LowSpace("LOW_SPACE")

    with pytest.raises(run.LowSpace):
        await tools.call(["/bin/sleep", "30"], seconds=30, watch=full)


async def test_no_setting_of_this_process_reaches_a_tool(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PGPASSWORD", "hunter2")
    monkeypatch.setenv("HELIUS_API_KEY", "hunter2")
    said = await tools.call(["/usr/bin/env"], seconds=10, gentle=True)
    assert "hunter2" not in said and "PGPASSWORD" not in said


def test_the_exit_codes_tell_the_outcomes_apart(
    place_of: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    path = tmp_path / "c.toml"
    source = tmp_path / "source"
    path.write_text(
        f'target = "{place_of.target}"\ntools = "/nowhere"\n[space]\nreserve_gib = 1\n'
        'reserve_percent = 0\n[limits]\nlock_wait_minutes = 0\n[[dataset]]\nkey = "s"\n'
        f'name = "S"\nkind = "files"\npaths = ["{source}"]\n'
    )
    base = ["--config", str(path)]
    assert cli.main(["status", *base]) == cli.FAILED  # none yet
    assert cli.main(["run", *base]) == cli.DONE
    name = next(p.name for p in place_of.target.iterdir() if place.ID.fullmatch(p.name))
    assert cli.main(["status", *base]) == cli.DONE
    assert cli.main(["verify", name, *base]) == cli.DONE
    assert cli.main(["run", *base, "--only", "nothing"]) == cli.REFUSED
    assert cli.main(["announce", *base, "--installed", "yes"]) == cli.DONE
    assert status.read_status(place_of.target, datetime.now(UTC))["next_run_at"] is not None
    with place.locked(place_of.target):
        assert cli.main(["run", *base, "--only", "s"]) == cli.BUSY
    path.write_text(path.read_text().replace("reserve_gib = 1\n", "reserve_gib = 1000000\n"))
    assert cli.main(["run", *base, "--only", "s"]) == cli.SUSPENDED
    assert cli.main(["status", *base]) == cli.FAILED
    assert "Traceback" not in capsys.readouterr().err


# ------------------------------------------------------------------- what it cannot do


def test_nothing_in_the_package_can_remove_a_backup():
    removing = {"unlink", "remove", "rmdir", "rmtree", "removedirs", "truncate", "TemporaryFile"}
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            name = getattr(node, "attr", None) or getattr(node, "id", None)
            assert name not in removing, (path.name, name)
            if isinstance(node, ast.Import | ast.ImportFrom):
                assert "shutil" not in ast.unparse(node) and "tempfile" not in ast.unparse(node)
    # One place replaces files, one publishes: the small state files, and the rename.
    text = {path.name: path.read_text() for path in PACKAGE.glob("*.py")}
    assert {name: t.count("os.replace(") for name, t in text.items() if "os.replace(" in t} == {
        "place.py": 1
    }
    assert sum(t.count("os.rename(") for t in text.values()) == 1


def test_programs_are_started_in_one_place_and_without_a_shell():
    calls = [
        (path.name, ast.unparse(node.func))
        for path in PACKAGE.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and any(word in ast.unparse(node.func) for word in ("subprocess", "os.exec", "os.spawn",
                                                            "os.system", "os.popen", "os.fork"))
    ]  # fmt: skip
    assert calls == [("tools.py", "asyncio.create_subprocess_exec")]
    named = {
        node.value
        for path in (PACKAGE / "database.py", PACKAGE / "restore.py", PACKAGE / "run.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant) and str(node.value) in {
            "pg_dump", "pg_restore", "initdb", "pg_ctl", "postgres", "psql", "dropdb", "createdb"
        }
    }  # fmt: skip
    assert named == {"pg_dump", "pg_restore", "initdb", "pg_ctl", "postgres"}
    absolute = [*tools.MOUNT_BINARIES, tools.DISKUTIL, *(item[0] for item in tools.GENTLE)]
    assert all(item.startswith("/") for item in absolute)


@pytest.mark.parametrize("name", ["run.sh", "install.sh"])
def test_the_scripts_are_sound_and_touch_no_backup(name: str):
    path = OPS / name
    subprocess.run(["/bin/bash", "-n", str(path)], check=True)
    said = path.read_text()
    assert os.access(path, os.X_OK) and "pg_hba" not in said
    assert not any(word in said for word in ("rm -r", "kickstart", "pg_ctl", "DROP "))
