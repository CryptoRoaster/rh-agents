"""Discovery schema version 4, PREPARED and NOT APPLIED: point-in-time trade capture.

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

`MIGRATION` is deliberately **not** in `src.solana.persistence.MIGRATIONS`:
the runtime stays at version 3, refuses a database at version 4
(`SchemaTooNew`), and nothing in the runtime imports this module. Applying it
to an operative database needs an operator decision, a backup and an
activation step (`docs/solana-evidence-depth-collection-proposal.md`). Tests
apply it to isolated databases only.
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
from src.solana.persistence import Migration

VERSION: Final = 4
DESCRIPTION: Final = (
    "Point-in-time trade capture: trade observations with receipt time and basis, "
    "source coverage and gaps, derived trade windows (additive; prepared, not applied)"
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

V4_TABLES: Final = (trade_observations, trade_coverage, trade_windows)


def _v4(sync: Connection) -> None:
    prepared.create_all(sync, tables=list(V4_TABLES))


MIGRATION: Final = Migration(VERSION, DESCRIPTION, _v4)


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
    "DESCRIPTION",
    "MIGRATION",
    "V4_TABLES",
    "VERSION",
    "observations",
    "prepared",
    "trade_coverage",
    "trade_observations",
    "trade_windows",
]
