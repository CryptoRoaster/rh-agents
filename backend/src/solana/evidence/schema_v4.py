"""Discovery schema version 4: point-in-time trade capture and the depth collection.

`solana_trades` (version 1) stores no receipt time, so a trade cannot be
replayed point-in-time and the evidence export leaves trades out. Version 4
adds, strictly additively (no existing table, column or row changes):

- `solana_trade_observations`: one row per received trade event, with its
  receipt time (`received_at`, the point-in-time key), source, basis
  (PROVIDER_STATED or MEASURED), commitment, event index and payload digest.
  The same trade from a stream claim and from a confirmed transaction are two
  rows; `src.solana.evidence.tradeflow.normalize` decides between them.
- `solana_trade_coverage`: the intervals a trade source was connected and the
  gaps (disconnects, reconnects, rate limits), so a window can say whether it
  is complete.
- `solana_trade_windows`: derived window metrics with their rules version and
  the instant they were computed for.
- `solana_depth_followed`: the launches a depth collection followed, with the
  selection rule and when each was chosen.
- `solana_depth_tasks`: every planned depth task (need, due time, deadline)
  and what became of it (done, partial, not run for budget, shed for
  back-pressure, missed, provider error, window closed), with the requests
  and reserved credits it took: persistent, traceable coverage.
- `solana_wallet_funding`: creator and funder histories up to depth 2, as
  measured from signature pages and decoded transactions, with their coverage
  (complete or truncated history); never a label.
- `solana_depth_approval_claims`: the one claim of a run-bound approval
  (key unique), bound to code version, database identity, provider hosts,
  limits and duration.

Version 4 is **fresh-only** (`Migration.fresh_only`): `migrate` applies it
only to a database without any launch or observer run. The LIVE01–LIVE03
databases are never migrated to it; the cockpit reads 1..4.
"""

from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    select,
)
from sqlalchemy.engine import Connection

from src.solana.discovery.sql import SCHEMA, Json, Raw
from src.solana.migration import Migration

VERSION: Final = 4
DESCRIPTION: Final = (
    "Point-in-time trade capture and depth collection: trade observations with receipt "
    "time and basis, source coverage and gaps, derived trade windows, followed launches, "
    "depth tasks, wallet funding, approval claims (additive; fresh databases only)"
)

# A separate catalogue: importing this module never adds tables to the runtime's
# metadata. `solana_launches` is a reference stub for the foreign key only; it is
# never created from here.
prepared = MetaData(schema=SCHEMA)
_launches = Table("solana_launches", prepared, Column("id", Uuid, primary_key=True))

trade_observations = Table(
    "solana_trade_observations",
    prepared,
    Column("id", Uuid, primary_key=True),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("run_id", Uuid),
    Column("signature", String(88), nullable=False),
    Column("event_index", Integer, nullable=False),
    Column("slot", BigInteger),
    Column("side", String(4), nullable=False),
    Column("trader", String(44)),
    Column("base_raw", Raw, nullable=False),
    Column("quote_raw", Raw),
    Column("virtual_quote_reserves", Raw),
    Column("virtual_token_reserves", Raw),
    Column("occurred_at", DateTime(timezone=True)),
    Column("occurred_at_basis", String(24)),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("source", String(40), nullable=False),
    Column("basis", String(16), nullable=False),
    Column("commitment", String(16)),
    Column("payload_sha256", String(64), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    CheckConstraint("basis IN ('PROVIDER_STATED','MEASURED')", name="ck_trade_obs_basis"),
    CheckConstraint("side IN ('BUY','SELL')", name="ck_trade_obs_side"),
    CheckConstraint("event_index >= 0", name="ck_trade_obs_event_index"),
    UniqueConstraint(
        "signature", "event_index", "basis", "payload_sha256", name="uq_trade_obs_copy"
    ),
    Index("ix_trade_obs_launch_received", "launch_id", "received_at"),
)

trade_coverage = Table(
    "solana_trade_coverage",
    prepared,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, nullable=False),
    Column("source", String(40), nullable=False),
    Column("state", String(20), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "state IN ('COVERED','DISCONNECTED','RECONNECTING','RATE_LIMITED',"
        "'NOT_SUBSCRIBED','PROVIDER_ERROR')",
        name="ck_trade_coverage_state",
    ),
    CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ck_trade_coverage_order"),
    Index("ix_trade_coverage_run", "run_id", "started_at"),
)

trade_windows = Table(
    "solana_trade_windows",
    prepared,
    Column("id", Uuid, primary_key=True),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("window_start", DateTime(timezone=True), nullable=False),
    Column("window_end", DateTime(timezone=True), nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("complete", Boolean, nullable=False),
    Column("metrics", Json, nullable=False),
    Column("computed_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint(
        "launch_id",
        "window_start",
        "window_end",
        "known_at",
        "rules_version",
        name="uq_trade_window",
    ),
)

depth_followed = Table(
    "solana_depth_followed",
    prepared,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, nullable=False),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("rank", Integer, nullable=False),
    Column("rule", String(40), nullable=False),
    Column("detected_at", DateTime(timezone=True), nullable=False),
    Column("selected_at", DateTime(timezone=True), nullable=False),
    Column("follow_until", DateTime(timezone=True), nullable=False),
    CheckConstraint("rank >= 1", name="ck_depth_followed_rank"),
    UniqueConstraint("run_id", "launch_id", name="uq_depth_followed_launch"),
    UniqueConstraint("run_id", "rank", name="uq_depth_followed_rank"),
)

DEPTH_TASK_STATES: Final = (
    "PLANNED",
    "DONE",
    "PARTIAL",
    "SKIPPED_NO_CHANGE",
    "NOT_RUN_BUDGET",
    "NOT_RUN_RATE",
    "SHED_BACKPRESSURE",
    "MISSED_DEADLINE",
    "PROVIDER_ERROR",
    "WINDOW_CLOSED",
    "NOT_APPLICABLE",
)
depth_tasks = Table(
    "solana_depth_tasks",
    prepared,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, nullable=False),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("need", String(24), nullable=False),
    Column("subject", String(44)),
    Column("depth", Integer),
    Column("due_at", DateTime(timezone=True), nullable=False),
    Column("deadline", DateTime(timezone=True), nullable=False),
    Column("state", String(20), nullable=False),
    Column("reason", String(80)),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("requests", Integer, nullable=False),
    Column("reserved_credits", Integer, nullable=False),
    Column("detail", Json, nullable=False),
    CheckConstraint(
        "state IN (" + ",".join(f"'{state}'" for state in DEPTH_TASK_STATES) + ")",
        name="ck_depth_task_state",
    ),
    CheckConstraint("requests >= 0 AND reserved_credits >= 0", name="ck_depth_task_costs"),
    Index("ix_depth_tasks_run_launch", "run_id", "launch_id", "due_at"),
)

wallet_funding = Table(
    "solana_wallet_funding",
    prepared,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, nullable=False),
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.solana_launches.id"), nullable=False),
    Column("wallet", String(44), nullable=False),
    Column("depth", Integer, nullable=False),
    Column("role", String(16), nullable=False),
    Column("history_signatures", Integer),
    Column("history_failed", Integer),
    Column("history_complete", Boolean, nullable=False),
    Column("oldest_signature", String(88)),
    Column("oldest_block_time", DateTime(timezone=True)),
    Column("newest_block_time", DateTime(timezone=True)),
    Column("funder", String(44)),
    Column("funding_signature", String(88)),
    Column("funding_slot", BigInteger),
    Column("funding_block_time", DateTime(timezone=True)),
    Column("funding_lamports", Raw),
    Column("relation", String(32)),
    Column("coverage", String(32), nullable=False),
    Column("basis", String(16), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("detail", Json, nullable=False),
    CheckConstraint("depth BETWEEN 0 AND 2", name="ck_wallet_funding_depth"),
    CheckConstraint("basis IN ('MEASURED')", name="ck_wallet_funding_basis"),
    CheckConstraint("role IN ('CREATOR','FUNDER')", name="ck_wallet_funding_role"),
    Index("ix_wallet_funding_run_wallet", "run_id", "wallet"),
)

approval_claims = Table(
    "solana_depth_approval_claims",
    prepared,
    Column("approval_key", String(80), primary_key=True),
    Column("run_id", Uuid, nullable=False, unique=True),
    Column("claimed_at", DateTime(timezone=True), nullable=False),
    Column("code_version", String(64), nullable=False),
    Column("database_identity", Json, nullable=False),
    Column("provider_hosts", String(200), nullable=False),
    Column("limits_digest", String(64), nullable=False),
    Column("limits", Json, nullable=False),
    Column("duration_seconds", Integer, nullable=False),
)

V4_TABLES: Final = (
    trade_observations,
    trade_coverage,
    trade_windows,
    depth_followed,
    depth_tasks,
    wallet_funding,
    approval_claims,
)


def _v4(sync: Connection) -> None:
    prepared.create_all(sync, tables=list(V4_TABLES))


MIGRATION: Final = Migration(VERSION, DESCRIPTION, _v4, fresh_only=True)


def observations(sync: Connection, launch_id: Any) -> list[dict[str, Any]]:
    """One launch's stored trade observations in bundle form (kind TRADE), receipt order."""
    rows = sync.execute(
        select(trade_observations)
        .where(trade_observations.c.launch_id == launch_id)
        .where(trade_observations.c.is_fixture.is_(False))
        .order_by(trade_observations.c.received_at, trade_observations.c.signature)
    ).mappings()
    out = []

    def iso(value: datetime | None) -> str | None:
        # SQLite returns naive values; every instant here is stored in UTC.
        if value is None:
            return None
        return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).isoformat()

    for row in rows:
        out.append(
            {
                "kind": "TRADE",
                "event_time": iso(row["occurred_at"]),
                "known_at": iso(row["received_at"]),
                "basis": row["basis"],
                "source": row["source"],
                "status": row["commitment"],
                "facts": {
                    "signature": row["signature"],
                    "event_index": row["event_index"],
                    "slot": row["slot"],
                    "side": row["side"],
                    "trader": row["trader"],
                    "base_raw": str(row["base_raw"]),
                    "quote_raw": None if row["quote_raw"] is None else str(row["quote_raw"]),
                    "virtual_quote_reserves": None
                    if row["virtual_quote_reserves"] is None
                    else str(row["virtual_quote_reserves"]),
                    "virtual_token_reserves": None
                    if row["virtual_token_reserves"] is None
                    else str(row["virtual_token_reserves"]),
                    "payload_sha256": row["payload_sha256"],
                },
            }
        )
    return out


__all__ = [
    "DEPTH_TASK_STATES",
    "DESCRIPTION",
    "MIGRATION",
    "V4_TABLES",
    "VERSION",
    "approval_claims",
    "depth_followed",
    "depth_tasks",
    "observations",
    "prepared",
    "trade_coverage",
    "trade_observations",
    "trade_windows",
    "wallet_funding",
]
