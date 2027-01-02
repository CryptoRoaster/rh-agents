"""The tables of a shadow run: their own schema, in a database of their own.

Nothing here is a signal of the operation. Every row carries the run that wrote it, and
every run the code and the rules it used. No table refers to another store.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
)
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA: Final = "solana_signal_shadow"
VERSION: Final = 1
Json = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
Moment = DateTime(timezone=True)
metadata = MetaData(schema=SCHEMA)

schema_versions = Table(
    "sh_schema_version", metadata,
    Column("version", Integer, primary_key=True),
    Column("applied_at", Moment, nullable=False),
)  # fmt: skip

# One row for ever: who may write. Taken with a condition, renewed with every write.
lease = Table(
    "sh_lease", metadata,
    Column("singleton", Integer, primary_key=True),
    Column("run_id", String(36)),
    Column("until", Moment, nullable=False),
)  # fmt: skip

runs = Table(
    "sh_runs", metadata,
    Column("run_id", String(36), primary_key=True),
    Column("label", String(12), nullable=False),  # always SHADOW
    Column("started_at", Moment, nullable=False),
    Column("ends_at", Moment, nullable=False),  # planned
    Column("finished_at", Moment),
    Column("state", String(24), nullable=False),
    Column("reason", String(80)),
    Column("code_sha", String(40), nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("from_mark", Moment, nullable=False),  # everything stamped after it is this run's
    Column("safe_mark", Moment, nullable=False),  # everything up to it was gone through
    Column("heartbeat_at", Moment, nullable=False),
    Column("status", Json, nullable=False),
)  # fmt: skip

signals = Table(
    "sh_signals", metadata,
    Column("key", String(64), primary_key=True),
    Column("run_id", String(36), nullable=False),
    Column("strategy", String(4), nullable=False),
    Column("mint", String(44), nullable=False),
    Column("episode", String(80)),
    Column("signal_at", Moment, nullable=False),
    Column("received_at", Moment, nullable=False),
    Column("seen_at", Moment, nullable=False),  # the read that returned its rows
    Column("started_at", Moment, nullable=False),
    Column("detected_at", Moment, nullable=False),
    Column("valid_until", Moment, nullable=False),
    Column("stored_at", Moment, nullable=False),  # stamped before the commit
    Column("confirmed_at", Moment),  # read after the first commit: the latest it was found
    Column("state", String(24), nullable=False),
    Column("candidate", Json, nullable=False),
    Index("ix_sh_signals_received", "received_at"),
)  # fmt: skip

decisions = Table(
    "sh_decisions", metadata,
    Column("key", String(64), primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("run_id", String(36), nullable=False),
    Column("state", String(24), nullable=False),
    Column("reason", String(400)),
    Column("decided_at", Moment, nullable=False),
    Column("stored_at", Moment, nullable=False),
    Column("confirmed_at", Moment),  # read after its own commit: the latest it was stored
    Column("gates", Json, nullable=False),
)  # fmt: skip

# Every row of the source the run was told of, once.
events = Table(
    "sh_events", metadata,
    Column("mint", String(44), primary_key=True),
    Column("event", String(140), primary_key=True),
    Column("run_id", String(36), nullable=False),
    Column("stamp", Moment, nullable=False),  # of the source's row
    Column("first_seen_at", Moment, nullable=False),
    Column("handled_at", Moment),
    Column("state", String(12), nullable=False),  # HANDLED / GIVEN_UP
    Index("ix_sh_events_stamp", "stamp"),
)  # fmt: skip

TABLES: Final = (schema_versions, lease, runs, signals, decisions, events)

__all__ = [
    "SCHEMA", "TABLES", "VERSION", "decisions", "events", "lease", "metadata", "runs",
    "schema_versions", "signals",
]  # fmt: skip
