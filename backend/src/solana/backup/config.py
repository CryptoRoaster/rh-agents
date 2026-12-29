"""What is backed up, where to, how often, and what must stay free (TOML)."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

GIB: Final = 1024**3
MIB: Final = 1024**2
KINDS: Final = ("postgres", "files")
_KEY: Final = re.compile(r"[a-z][a-z0-9-]{0,39}")


class ConfigRefused(ValueError):
    """The configuration, or the place it names, is not acceptable."""


@dataclass(frozen=True)
class Dataset:
    key: str
    name: str
    kind: str
    modules: tuple[str, ...]
    every_hours: float  # 0: once, then only when it is named by hand
    url: str = ""
    paths: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()

    def database(self) -> URL:
        return make_url(self.url)


@dataclass(frozen=True)
class Config:
    target: Path
    tools: Path
    datasets: tuple[Dataset, ...]
    postgres_major: int = 17
    allow_network: bool = False
    hours: tuple[int, ...] = (4,)
    minute: int = 10
    overdue_hours: float = 30
    reserve_bytes: int = 40 * GIB
    reserve_percent: float = 5
    dump_seconds: float = 1800
    run_seconds: float = 7200
    restore_seconds: float = 3600
    lock_timeout_seconds: int = 10
    lock_wait_seconds: float = 1800
    digest_bytes: int = 32 * MIB


def expand(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ConfigRefused(f"PATH_NOT_ABSOLUTE: {value}")
    return path


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ConfigRefused(f"NOT_A_LIST_OF_STRINGS: {where}")
    return tuple(value)


def _number(value: Any, where: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value <= high:
        raise ConfigRefused(f"OUT_OF_RANGE: {where} must be {low:g} to {high:g}")
    return float(value)


def _table(raw: Mapping[str, Any], name: str, known: set[str]) -> Mapping[str, Any]:
    found = raw.get(name, {})
    if not isinstance(found, dict):
        raise ConfigRefused(f"NOT_A_TABLE: {name}")
    _known(found, known, name)
    return found


def _known(raw: Mapping[str, Any], known: set[str], where: str) -> None:
    if unknown := sorted(set(raw) - known):
        raise ConfigRefused(f"UNKNOWN_SETTING: {where}: {', '.join(unknown)}")


def _database(value: Any, key: str) -> str:
    try:
        url = make_url(str(value or ""))
    except ArgumentError:
        raise ConfigRefused(f"NOT_A_DATABASE_URL: {key}") from None
    if url.password is not None or "password" in url.query:
        raise ConfigRefused(f"PASSWORD_IN_URL: {key} (use peer authentication over the socket)")
    host = url.query.get("host")
    if url.get_backend_name() != "postgresql" or not url.database or not url.username:
        raise ConfigRefused(f"NOT_A_DATABASE_URL: {key} needs postgresql, a user and a database")
    if set(url.query) - {"host", "port"} or not isinstance(host, str) or not host.startswith("/"):
        raise ConfigRefused(f"SOCKET_REQUIRED: {key} (?host=/socket/directory&port=N, no more)")
    if not str(url.query.get("port", "5432")).isdigit():
        raise ConfigRefused(f"NOT_A_PORT: {key}")
    return str(value)


def _dataset(raw: Any) -> Dataset:
    if not isinstance(raw, dict):
        raise ConfigRefused("NOT_A_TABLE: dataset")
    key, kind = str(raw.get("key", "")), raw.get("kind")
    if not _KEY.fullmatch(key):
        raise ConfigRefused(f"DATASET_KEY: {key!r}")
    own = {"url"} if kind == "postgres" else {"paths", "exclude"}
    _known(raw, {"key", "name", "kind", "modules", "every_hours", "depends_on"} | own, key)
    if kind not in KINDS:
        raise ConfigRefused(f"DATASET_KIND: {key}")
    if not isinstance(raw.get("name"), str) or not raw["name"]:
        raise ConfigRefused(f"DATASET_NAME: {key}")
    paths = _strings(raw.get("paths"), f"{key}.paths") if kind == "files" else ()
    if kind == "files" and not paths:
        raise ConfigRefused(f"NO_PATHS: {key}")
    for item in paths:
        expand(item)
    return Dataset(
        key=key,
        name=raw["name"],
        kind=kind,
        modules=_strings(raw.get("modules", []), f"{key}.modules"),
        every_hours=_number(raw.get("every_hours", 24), f"{key}.every_hours", 0, 24 * 366),
        url=_database(raw.get("url"), key) if kind == "postgres" else "",
        paths=paths,
        exclude=_strings(raw.get("exclude", []), f"{key}.exclude"),
        depends_on=_strings(raw.get("depends_on", []), f"{key}.depends_on"),
    )


def parse(raw: Mapping[str, Any]) -> Config:
    tables = {"schedule", "space", "limits", "dataset"}
    _known(raw, {"target", "tools", "postgres_major", "allow_network"} | tables, "top level")
    if not isinstance(raw.get("target"), str) or not isinstance(raw.get("tools"), str):
        raise ConfigRefused("TARGET_AND_TOOLS_REQUIRED")
    listed = raw.get("dataset")
    if not isinstance(listed, list) or not listed:
        raise ConfigRefused("NO_DATASETS")
    datasets = tuple(_dataset(item) for item in listed)
    keys = [item.key for item in datasets]
    if len(set(keys)) != len(keys):
        raise ConfigRefused("DATASET_KEY_TWICE")
    for item in datasets:
        if unknown := set(item.depends_on) - set(keys):
            raise ConfigRefused(f"UNKNOWN_DEPENDENCY: {item.key}: {', '.join(sorted(unknown))}")
    physical: dict[tuple[str, str, str], str] = {}
    for item in datasets:
        if item.kind == "postgres":
            url = item.database()
            place = (
                os.path.realpath(str(url.query["host"])),
                str(url.query.get("port", "5432")),
                str(url.database),
            )
            if place in physical:
                raise ConfigRefused(f"SAME_DATABASE_TWICE: {physical[place]} and {item.key}")
            physical[place] = item.key
    schedule = _table(raw, "schedule", {"hours", "minute", "overdue_hours"})
    space = _table(raw, "space", {"reserve_gib", "reserve_percent"})
    limits = _table(raw, "limits", {
        "dump_minutes", "run_minutes", "restore_minutes",
        "lock_timeout_seconds", "lock_wait_minutes", "digest_mib",
    })  # fmt: skip
    hours = schedule.get("hours", [4])
    if not isinstance(hours, list) or not hours:
        raise ConfigRefused("OUT_OF_RANGE: schedule.hours")
    if not isinstance(raw.get("allow_network", False), bool):
        raise ConfigRefused("NOT_A_BOOLEAN: allow_network")
    return Config(
        target=expand(raw["target"]),
        tools=expand(raw["tools"]),
        datasets=datasets,
        postgres_major=int(_number(raw.get("postgres_major", 17), "postgres_major", 14, 30)),
        allow_network=raw.get("allow_network", False),
        hours=tuple(sorted({int(_number(h, "schedule.hours", 0, 23)) for h in hours})),
        minute=int(_number(schedule.get("minute", 10), "schedule.minute", 0, 59)),
        overdue_hours=_number(schedule.get("overdue_hours", 30), "schedule.overdue_hours", 25, 720),
        reserve_bytes=int(_number(space.get("reserve_gib", 40), "space.reserve_gib", 1, 1e6) * GIB),
        reserve_percent=_number(space.get("reserve_percent", 5), "space.reserve_percent", 0, 90),
        dump_seconds=60 * _number(limits.get("dump_minutes", 30), "limits.dump_minutes", 1, 720),
        run_seconds=60 * _number(limits.get("run_minutes", 120), "limits.run_minutes", 1, 1440),
        restore_seconds=60
        * _number(limits.get("restore_minutes", 60), "limits.restore_minutes", 1, 1440),
        lock_timeout_seconds=int(
            _number(limits.get("lock_timeout_seconds", 10), "limits.lock_timeout_seconds", 1, 600)
        ),
        lock_wait_seconds=60
        * _number(limits.get("lock_wait_minutes", 30), "limits.lock_wait_minutes", 0, 720),
        digest_bytes=int(_number(limits.get("digest_mib", 32), "limits.digest_mib", 0, 1e5) * MIB),
    )


def load(path: Path) -> Config:
    try:
        return parse(tomllib.loads(path.read_text()))
    except OSError as error:
        raise ConfigRefused(f"CONFIG_UNREADABLE: {type(error).__name__}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigRefused(f"CONFIG_NOT_TOML: {error}") from None
