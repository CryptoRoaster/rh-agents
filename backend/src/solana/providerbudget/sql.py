"""The shared provider-budget ledger's tables: one dedicated database, one schema.

The ledger is shared by every consumer of a provider (discovery, wallet
intelligence, ATLAS, future monitoring). It deliberately lives in its own
database (`SOLANA_BUDGET_DATABASE_URL`), apart from the replaceable discovery
and wallet databases: switching an analysis database never opens a new budget.

- `pb_identity` holds exactly one row: the ledger's id and its fixed plan.
  Nothing creates it implicitly; a missing identity fails closed.
- `pb_counters` are the spend rows per provider and period (UTC day, UTC
  month, registered billing period, consumer day, approval), changed only by
  conditional updates inside one transaction per reservation.
- `pb_reservations` is the request log: every provider call is reserved before
  it is sent and settled after; a crash leaves it RESERVED (still counted).
- `pb_clock` is the persistent time watermark; `pb_clock_events` its audit.
- `pb_billing_periods` are registered explicitly (never derived from the
  clock), `pb_billing_records` keep provider usage statements with provenance.
- `pb_approvals` (+ wallets, events) are one-time live approvals.
- `pb_plan_changes` (schema v2) records every reallocation of the consumers'
  day shares within the unchanged day cap: who, why, the plan before and after
  and the day's counters it adjusted (RH-PAPER-BUDGET-OPTIMIZATION-01).
"""

from typing import Final

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA: Final = "solana_provider_budget"
Json = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")

metadata = MetaData(schema=SCHEMA)

schema_versions = Table(
    "pb_schema_version",
    metadata,
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("description", String(300), nullable=False),
    Column("applied_at", DateTime(timezone=True), nullable=False),
)

identity = Table(
    "pb_identity",
    metadata,
    Column("singleton", Integer, primary_key=True, autoincrement=False),
    Column("ledger_id", Uuid, nullable=False, unique=True),
    Column("label", String(80), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("plan", Json, nullable=False),
    Column("plan_sha256", String(64), nullable=False),
    CheckConstraint("singleton = 1", name="ck_pb_identity_single"),
)

billing_periods = Table(
    "pb_billing_periods",
    metadata,
    Column("provider", String(30), primary_key=True),
    Column("period_id", String(40), primary_key=True),
    Column("starts_at", DateTime(timezone=True), nullable=False),
    Column("ends_at", DateTime(timezone=True), nullable=False),
    Column("provider_plan_credits", BigInteger, nullable=False),
    Column("reserved_limit", BigInteger, nullable=False),
    Column("registered_at", DateTime(timezone=True), nullable=False),
    Column("provenance", Json, nullable=False),
)

counters = Table(
    "pb_counters",
    metadata,
    Column("provider", String(30), primary_key=True),
    Column("kind", String(20), primary_key=True),  # DAY, MONTH, BILLING, CONSUMER_DAY, APPROVAL
    Column("key", String(120), primary_key=True),
    Column("reserved_limit", BigInteger),
    Column("request_limit", BigInteger),
    Column("reserved_used", BigInteger, nullable=False),
    Column("expected_used", BigInteger, nullable=False),
    Column("requests", BigInteger, nullable=False),
    Column("released", BigInteger, nullable=False),
    Column("exhausted", String(80)),
    Column("opened_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

reservations = Table(
    "pb_reservations",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("provider", String(30), nullable=False),
    Column("consumer", String(30), nullable=False),
    Column("approval_id", String(80), nullable=False),
    Column("method", String(60), nullable=False),
    Column("reserved", BigInteger, nullable=False),
    Column("expected", BigInteger, nullable=False),
    Column("state", String(12), nullable=False),  # RESERVED, SETTLED, RELEASED
    Column("request_sent", Boolean),
    Column("outcome", String(60)),
    Column("billed", BigInteger),
    Column("counter_keys", Json, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("settled_at", DateTime(timezone=True)),
    Index("ix_pb_reservations_approval", "approval_id", "created_at"),
    Index("ix_pb_reservations_state", "state"),
)

clock = Table(
    "pb_clock",
    metadata,
    Column("singleton", Integer, primary_key=True, autoincrement=False),
    Column("watermark", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("singleton = 1", name="ck_pb_clock_single"),
)

clock_events = Table(
    "pb_clock_events",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("kind", String(30), nullable=False),  # CLOCK_REGRESSION, CLOCK_FORWARD_JUMP
    Column("observed", DateTime(timezone=True), nullable=False),
    Column("watermark", DateTime(timezone=True), nullable=False),
    Column("detail", String(300), nullable=False),
)

billing_records = Table(
    "pb_billing_records",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("provider", String(30), nullable=False),
    Column("period_id", String(40), nullable=False),
    Column("credits_used", BigInteger, nullable=False),
    Column("as_of", DateTime(timezone=True)),  # NULL: the statement gives no time
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("basis", String(30), nullable=False),  # OPERATOR_STATEMENT, PROVIDER_DASHBOARD
    Column("provenance", Json, nullable=False),
)

approvals = Table(
    "pb_approvals",
    metadata,
    Column("approval_id", String(80), primary_key=True),
    Column("scope", String(60), nullable=False),
    Column("provider", String(30), nullable=False),
    Column("methods", Json, nullable=False),
    Column("max_duration_seconds", Integer, nullable=False),
    Column("wallet_limit", Integer, nullable=False),
    Column("request_limit", Integer, nullable=False),
    Column("credit_limit", Integer, nullable=False),
    Column("starts_at", DateTime(timezone=True), nullable=False),
    Column("ends_at", DateTime(timezone=True), nullable=False),
    Column("state", String(12), nullable=False),  # ISSUED, ACTIVE, CONSUMED, EXPIRED, REVOKED
    Column("issued_at", DateTime(timezone=True), nullable=False),
    Column("activated_at", DateTime(timezone=True)),
    Column("effective_end", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("issued_by", String(80), nullable=False),
    Column("provenance", Json, nullable=False),
)

approval_wallets = Table(
    "pb_approval_wallets",
    metadata,
    Column("approval_id", String(80), primary_key=True),
    Column("address", String(44), primary_key=True),
    Column("added_at", DateTime(timezone=True), nullable=False),
)

approval_events = Table(
    "pb_approval_events",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("approval_id", String(80), nullable=False),
    Column("event", String(30), nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("actor", String(80), nullable=False),
    Column("detail", String(300), nullable=False),
    Index("ix_pb_approval_events", "approval_id", "at"),
)

plan_changes = Table(
    "pb_plan_changes",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("changed_at", DateTime(timezone=True), nullable=False),
    Column("actor", String(80), nullable=False),
    Column("order_id", String(80), nullable=False),
    Column("previous_plan", Json, nullable=False),
    Column("previous_sha256", String(64), nullable=False),
    Column("plan", Json, nullable=False),
    Column("plan_sha256", String(64), nullable=False),
    Column("counters", Json, nullable=False),
)

V1_TABLES: Final = (
    identity,
    billing_periods,
    counters,
    reservations,
    clock,
    clock_events,
    billing_records,
    approvals,
    approval_wallets,
    approval_events,
)

V2_TABLES: Final = (plan_changes,)

__all__ = [
    "SCHEMA",
    "V1_TABLES",
    "V2_TABLES",
    "approval_events",
    "approval_wallets",
    "approvals",
    "billing_periods",
    "billing_records",
    "clock",
    "clock_events",
    "counters",
    "identity",
    "metadata",
    "plan_changes",
    "reservations",
    "schema_versions",
]
