"""The wallet memory's tables: its own database, its own schema, its own versions.

The memory outlives any single observation run, so it is not a table set
inside an observation database (LIVE01, LIVE02 …): it is a separate database
(`SOLANA_WALLET_DATABASE_URL`, see `persistence.py`) that imports from
observation databases, read-only, and keeps where every row came from.

Append-only by design:

- `wi_evidence` rows are never updated; a later judgement about one is a row
  in `wi_evidence_status`.
- Reputation is a history (`wi_reputation`): a correction is a new row that
  names the row it supersedes.
- An incident's status changes are rows in `wi_incident_history`; the
  `status` column of `wi_incidents` mirrors the latest of them for indexing.

Idempotency: every imported row has a deterministic key (`evidence_key`,
`edge_key`, `incident_key`, unique (chain, mint) per launch); inserts are
ON CONFLICT DO NOTHING, so a repeated import adds no business duplicate.

Look-ahead: every evidence, role, edge, label and reputation row carries
`known_at` — when this system (or the source it was imported from) first
knew it. "As of T" queries only see rows with `known_at <= T`.
"""

from typing import Final

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA: Final = "solana_wallet_intel"
Json = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
Raw = Numeric(39, 0)
Address = String(44)
Signature = String(88)

metadata = MetaData(schema=SCHEMA)

schema_versions = Table(
    "wi_schema_version",
    metadata,
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("description", String(300), nullable=False),
    Column("applied_at", DateTime(timezone=True), nullable=False),
)

# Where data came from: an observation database (identified by its observer
# run ids, so that a copy and its original are the same source), a dataset,
# a fixture.
sources = Table(
    "wi_sources",
    metadata,
    Column("source_key", String(80), primary_key=True),
    Column("kind", String(30), nullable=False),
    Column("label", String(80), nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("provenance", Json, nullable=False),
    Column("license", String(120)),
    Column("first_imported_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

import_runs = Table(
    "wi_import_runs",
    metadata,
    Column("run_id", Uuid, primary_key=True),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("status", String(20), nullable=False),
    Column("rules_version", String(20), nullable=False),
    Column("limits", Json, nullable=False),
    Column("counts", Json, nullable=False),
    Column("truncated", Boolean, nullable=False),
)

evidence = Table(
    "wi_evidence",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("evidence_key", String(64), nullable=False, unique=True),
    Column("chain", String(20), nullable=False),
    Column("evidence_type", String(30), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("provider", String(40)),
    Column("subject_kind", String(20), nullable=False),  # WALLET, LAUNCH, EDGE, INCIDENT
    Column("subject", String(88), nullable=False),
    Column("launch_mint", Address),
    Column("observed_at", DateTime(timezone=True)),  # when the fact held on chain
    Column("observed_at_basis", String(30)),
    Column("known_at", DateTime(timezone=True), nullable=False),  # when it was first known
    Column("imported_at", DateTime(timezone=True), nullable=False),
    Column("slot", BigInteger),
    Column("signature", Signature),
    Column("finality", String(20), nullable=False),
    Column("verification", String(30), nullable=False),  # as recorded; later: wi_evidence_status
    Column("quality", String(10), nullable=False),
    Column("content", Json, nullable=False),
    Column("content_sha256", String(64), nullable=False),
    Column("rules_version", String(20), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_evidence_subject", "chain", "subject"),
    Index("ix_wi_evidence_mint", "launch_mint"),
    Index("ix_wi_evidence_type", "evidence_type", "quality"),
)

evidence_status = Table(
    "wi_evidence_status",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id"), nullable=False),
    Column("status", String(30), nullable=False),
    Column("reason", String(500), nullable=False),
    Column("changed_at", DateTime(timezone=True), nullable=False),
    Column("actor", String(80), nullable=False),
    Column("rules_version", String(20), nullable=False),
    Index("ix_wi_evidence_status", "evidence_id", "changed_at"),
)

wallets = Table(
    "wi_wallets",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("address", Address, primary_key=True),
    Column("address_kind", String(20), nullable=False),
    Column("first_seen_at", DateTime(timezone=True)),
    Column("last_seen_at", DateTime(timezone=True)),
    Column("first_known_at", DateTime(timezone=True), nullable=False),
    Column("last_known_at", DateTime(timezone=True), nullable=False),
    Column("last_verified_slot", BigInteger),
    Column("verification", String(30), nullable=False),  # best evidence so far
    Column("roles", Json, nullable=False),  # sorted distinct roles (summary of wi_wallet_roles)
    # Launches this address is the on-chain creator of / was claimed to have sent.
    Column("creator_launches", Integer, nullable=False),
    Column("claimed_launches", Integer, nullable=False),
    Column("sources", Json, nullable=False),  # sorted distinct source keys (bounded)
    Column("last_analyzed_at", DateTime(timezone=True)),
    Column("last_analysis_rules", String(20)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_wallets_seen", "last_seen_at"),
    Index("ix_wi_wallets_kind", "address_kind"),
    Index("ix_wi_wallets_creator", "creator_launches", "claimed_launches"),
    Index("ix_wi_wallets_known", "last_known_at"),
)

wallet_roles = Table(
    "wi_wallet_roles",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("address", Address, nullable=False),
    Column("role", String(30), nullable=False),
    Column("launch_mint", Address),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id"), nullable=False),
    Column("observed_at", DateTime(timezone=True)),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("verification", String(30), nullable=False),
    UniqueConstraint("chain", "address", "role", "evidence_id", name="uq_wi_wallet_role"),
    Index("ix_wi_roles_address", "chain", "address", "role"),
    Index("ix_wi_roles_mint", "launch_mint", "role"),
)

launches = Table(
    "wi_launches",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("curve_account", Address),
    Column("program_id", Address),
    Column("launch_signature", Signature),
    Column("launch_slot", BigInteger),
    Column("launched_at", DateTime(timezone=True)),
    Column("launched_at_basis", String(30)),
    Column("first_known_at", DateTime(timezone=True), nullable=False),
    Column("launch_mode", String(10), nullable=False),
    Column("mode_basis", String(60), nullable=False),
    Column("mode_evidence_at", DateTime(timezone=True)),
    Column("price_quality", String(20), nullable=False),
    Column("liquidity_quality", String(20), nullable=False),
    Column("quality_evidence_at", DateTime(timezone=True)),
    Column("quality_rules_version", String(20)),
    Column("creator_address", Address),  # established on chain, else NULL
    Column("creator_status", String(30), nullable=False),
    Column("creator_claimed", Address),  # what a provider stated (unverified)
    Column("mint_authority", Address),
    Column("freeze_authority", Address),
    Column("authority_status", String(20), nullable=False),  # READ / NOT_READ
    Column("authority_evidence_at", DateTime(timezone=True)),
    Column("holder_evidence", Json),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    UniqueConstraint("chain", "mint", name="uq_wi_launch_mint"),
    Index("ix_wi_launches_creator", "chain", "creator_address", "launched_at"),
    Index("ix_wi_launches_claimed", "chain", "creator_claimed"),
    Index("ix_wi_launches_time", "launched_at"),
)

launch_sources = Table(
    "wi_launch_sources",
    metadata,
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.wi_launches.id"), primary_key=True),
    Column(
        "source_key",
        String(80),
        ForeignKey(f"{SCHEMA}.wi_sources.source_key"),
        primary_key=True,
    ),
    Column("source_launch_id", Uuid, nullable=False),
    Column("first_detected_at", DateTime(timezone=True), nullable=False),
    Column("first_signature", Signature),
    Column("facts", Json, nullable=False),  # this source's view, kept even if others differ
    Column("imported_at", DateTime(timezone=True), nullable=False),
)

launch_outcomes = Table(
    "wi_launch_outcomes",
    metadata,
    Column("launch_id", Uuid, ForeignKey(f"{SCHEMA}.wi_launches.id"), primary_key=True),
    Column("source_key", String(80), primary_key=True),
    Column("window_seconds", Integer, primary_key=True),
    Column("stored_status", String(30), nullable=False),
    Column("measured_at", DateTime(timezone=True)),
    Column("comparable", Boolean, nullable=False),
    Column("launch_mode", String(10), nullable=False),
    Column("price_evidence", String(20), nullable=False),
    Column("price_change", String(60)),
    Column("reasons", Json, nullable=False),
    Column("rules_version", String(20), nullable=False),
)

incidents = Table(
    "wi_incidents",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("incident_key", String(64), nullable=False, unique=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address),
    Column("pool_or_curve", Address),
    Column("event_at", DateTime(timezone=True)),
    Column("event_slot", BigInteger),
    Column("incident_type", String(40), nullable=False),
    Column("status", String(30), nullable=False),  # mirrors the latest history row
    Column("evidence_quality", String(10), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("summary", String(500), nullable=False),
    Column("rules_version", String(20), nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_incidents_mint", "chain", "mint"),
    Index("ix_wi_incidents_status", "status", "incident_type"),
)

incident_history = Table(
    "wi_incident_history",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("incident_id", Uuid, ForeignKey(f"{SCHEMA}.wi_incidents.id"), nullable=False),
    Column("from_status", String(30)),
    Column("to_status", String(30), nullable=False),
    Column("rationale", String(1000), nullable=False),
    Column("rule", String(80)),
    Column("evidence_ids", Json, nullable=False),
    Column("changed_at", DateTime(timezone=True), nullable=False),
    Column("actor", String(80), nullable=False),
    Column("rules_version", String(20), nullable=False),
    Index("ix_wi_incident_history", "incident_id", "changed_at"),
)

incident_wallets = Table(
    "wi_incident_wallets",
    metadata,
    Column("incident_id", Uuid, ForeignKey(f"{SCHEMA}.wi_incidents.id"), primary_key=True),
    Column("chain", String(20), primary_key=True),
    Column("address", Address, primary_key=True),
    Column("role", String(30), primary_key=True),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id")),
    Index("ix_wi_incident_wallets_address", "chain", "address"),
)

incident_evidence = Table(
    "wi_incident_evidence",
    metadata,
    Column("incident_id", Uuid, ForeignKey(f"{SCHEMA}.wi_incidents.id"), primary_key=True),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id"), primary_key=True),
)

reputation = Table(
    "wi_reputation",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("address", Address, nullable=False),
    Column("kind", String(20), nullable=False),  # ASSESSMENT / CORRECTION / RETRACTION
    Column("level", String(20), nullable=False),
    Column("rationale", String(1000), nullable=False),
    Column("confidence", Numeric(4, 3), nullable=False),
    Column("assessed_at", DateTime(timezone=True), nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("valid_from", DateTime(timezone=True), nullable=False),
    Column("valid_until", DateTime(timezone=True)),
    Column("rules_version", String(20), nullable=False),
    Column("scope", Json, nullable=False),
    Column("evidence_ids", Json, nullable=False),
    Column("incident_ids", Json, nullable=False),
    Column("supersedes_id", Uuid, ForeignKey(f"{SCHEMA}.wi_reputation.id")),
    Column("actor", String(80), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_reputation_address", "chain", "address", "known_at"),
    Index("ix_wi_reputation_level", "level"),
)

service_labels = Table(
    "wi_service_labels",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("address", Address, nullable=False),
    Column("service_kind", String(20), nullable=False),
    Column("label", String(120), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("verification", String(30), nullable=False),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id"), nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("chain", "address", "service_kind", "source_key", name="uq_wi_service"),
    Index("ix_wi_service_address", "chain", "address"),
)

external_labels = Table(
    "wi_external_labels",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("subject_kind", String(20), nullable=False),  # MINT, WALLET, POOL
    Column("subject", Address, nullable=False),
    Column("label", String(60), nullable=False),
    Column("detail", Json, nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("row_key", String(64), nullable=False),
    Column("verification", String(30), nullable=False),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id"), nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("source_key", "row_key", name="uq_wi_external_label"),
    Index("ix_wi_external_subject", "chain", "subject"),
)

edges = Table(
    "wi_edges",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("edge_key", String(64), nullable=False, unique=True),
    Column("chain", String(20), nullable=False),
    Column("source_address", Address, nullable=False),
    Column("target_address", Address, nullable=False),
    Column("relation", String(30), nullable=False),
    Column("asset", Address),  # NULL = SOL; else the token mint
    Column("amount_raw", Raw),
    Column("signature", Signature),
    Column("instruction_index", Integer),
    Column("inner_instruction_index", Integer),
    Column("slot", BigInteger),
    Column("occurred_at", DateTime(timezone=True)),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("finality", String(20), nullable=False),
    Column("evidence_quality", String(10), nullable=False),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id"), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_edges_out", "chain", "source_address", "occurred_at"),
    Index("ix_wi_edges_in", "chain", "target_address", "occurred_at"),
)

# --- v2: incremental wallet analysis (RH_SOLANA_WALLET_GRAPH_01) ------------------

# One decoded transaction per (chain, signature, finality, decoder version),
# shared by every wallet it touches: a transaction is fetched once, not once per
# wallet. `decoded` is the decoder's document; `raw_sha256` pins what was decoded.
tx_cache = Table(
    "wi_tx_cache",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("signature", Signature, primary_key=True),
    Column("finality", String(20), primary_key=True),
    Column("decoder_version", String(10), primary_key=True),
    Column("slot", BigInteger, nullable=False),
    Column("block_time", DateTime(timezone=True)),
    Column("success", Boolean, nullable=False),
    Column("raw_sha256", String(64), nullable=False),
    Column("decoded", Json, nullable=False),
    Column("fetched_at", DateTime(timezone=True), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

# The signatures a wallet's history listed (getSignaturesForAddress), and
# whether this wallet's analysis has processed the transaction yet.
wallet_signatures = Table(
    "wi_wallet_signatures",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("address", Address, primary_key=True),
    Column("signature", Signature, primary_key=True),
    Column("slot", BigInteger, nullable=False),
    Column("block_time", DateTime(timezone=True)),
    Column("failed", Boolean, nullable=False),
    Column("confirmation", String(20)),
    Column("seen_at", DateTime(timezone=True), nullable=False),
    Column("processed_at", DateTime(timezone=True)),
    # Set when the transaction could not be decoded: processed (never fetched
    # again, no retry loop) but not evidence, so the history stays PARTIAL.
    Column("decode_error", String(120)),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_wallet_signatures_open", "chain", "address", "processed_at", "slot"),
)

# Where a wallet's analysis stands: what history range was read, which gaps are
# known, what is still open, what it cost. Restart-safe: every step updates it.
analysis_checkpoints = Table(
    "wi_analysis_checkpoints",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("address", Address, primary_key=True),
    Column("profile", String(20), nullable=False),
    Column("hop", Integer, nullable=False),  # 0: primary; 1: a followed funder
    Column("analysed_at", DateTime(timezone=True), nullable=False),
    Column("newest_signature", Signature),
    Column("newest_slot", BigInteger),
    Column("oldest_signature", Signature),
    Column("oldest_slot", BigInteger),
    Column("reached_start", Boolean, nullable=False),
    Column("gaps", Json, nullable=False),
    Column("windows", Json, nullable=False),
    Column("signatures_seen", Integer, nullable=False),
    Column("pending_transactions", Integer, nullable=False),
    Column("transactions_fetched", Integer, nullable=False),
    Column("cache_hits", Integer, nullable=False),
    Column("coverage", String(30), nullable=False),
    Column("stop_reason", String(60)),
    Column("error", String(120)),
    Column("attempts", Integer, nullable=False),
    Column("requests", Integer, nullable=False),
    Column("credits_reserved", BigInteger, nullable=False),
    Column("credits_expected", BigInteger, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_wi_checkpoints_coverage", "coverage"),
)

analysis_queue = Table(
    "wi_analysis_queue",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("batch_id", Uuid, nullable=False),
    Column("chain", String(20), nullable=False),
    Column("address", Address, nullable=False),
    Column("priority", Integer, nullable=False),
    Column("reasons", Json, nullable=False),
    Column("comparison_sample", Boolean, nullable=False),
    Column("state", String(20), nullable=False),  # QUEUED, DONE, STOPPED, SKIPPED, SUPERSEDED
    Column("note", String(200)),
    Column("enqueued_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("batch_id", "address", name="uq_wi_queue_batch_address"),
    Index("ix_wi_queue_state", "state", "priority"),
)

analysis_runs = Table(
    "wi_analysis_runs",
    metadata,
    Column("run_id", Uuid, primary_key=True),
    Column("profile", String(20), nullable=False),
    Column("approval_id", String(80), nullable=False),
    Column("ledger_id", Uuid),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("status", String(20), nullable=False),
    Column("stop_reason", String(60)),
    Column("summary", Json, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    # One approval, one run, in this memory: enforced by the database too.
    UniqueConstraint("approval_id", name="uq_wi_analysis_runs_approval"),
)

# Every provider request a wallet analysis made (or a cache hit it avoided one by).
provider_calls = Table(
    "wi_provider_calls",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, ForeignKey(f"{SCHEMA}.wi_analysis_runs.run_id"), nullable=False),
    Column("address", Address),
    Column("method", String(40), nullable=False),
    Column("reservation_id", Uuid),
    Column("reserved", Integer, nullable=False),
    Column("expected", Integer, nullable=False),
    Column("outcome", String(40), nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_provider_calls_run", "run_id", "at"),
)

# What the HTTP attempt of a provider request looked like (schema v3): bounded,
# safe facts only — status, size, duration, how the `Date` headers read, the
# provider clock, a category and validated header names. Never a header value,
# URL, body, cookie or secret. Kept also when the answer was refused.
transport_diagnostics = Table(
    "wi_transport_diagnostics",
    metadata,
    Column("call_id", Uuid, ForeignKey(f"{SCHEMA}.wi_provider_calls.id"), primary_key=True),
    Column("run_id", Uuid, ForeignKey(f"{SCHEMA}.wi_analysis_runs.run_id"), nullable=False),
    Column("method", String(40), nullable=False),
    Column("request_id", BigInteger),
    Column("http_status", Integer),
    Column("response_bytes", BigInteger),
    Column("elapsed_ms", Integer),
    Column("date_headers", Integer, nullable=False),
    Column("date_status", String(20), nullable=False),
    Column("provider_clock", String(20), nullable=False),
    Column("clock_skew_ms", Integer),
    Column("category", String(40), nullable=False),
    Column("header_names", Json, nullable=False),
    Column("header_names_dropped", Integer, nullable=False),
    Column("host_clock_attested", Boolean, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_transport_diagnostics_run", "run_id", "at"),
)

# Service roles with provenance, validity and correction. A row is never edited
# except to end it (`ended_at`, `end_reason`); a correction is a new row that
# supersedes the old one. A service role is an attribute, never a risk level.
service_roles = Table(
    "wi_service_roles",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("address", Address, nullable=False),
    Column("service_kind", String(20), nullable=False),
    Column("label", String(120), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("origin", String(30), nullable=False),  # MANUAL / EXTERNAL_DATASET / FIXTURE
    Column("provenance", Json, nullable=False),
    Column("evidence_id", Uuid, ForeignKey(f"{SCHEMA}.wi_evidence.id"), nullable=False),
    Column("verification", String(30), nullable=False),
    Column("valid_from", DateTime(timezone=True), nullable=False),
    Column("valid_until", DateTime(timezone=True)),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    Column("end_reason", String(20)),  # CORRECTED / RETRACTED
    Column("supersedes_id", Uuid, ForeignKey(f"{SCHEMA}.wi_service_roles.id")),
    Column("actor", String(80), nullable=False),
    Column("reason", String(500), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_service_roles_address", "chain", "address", "known_at"),
)

# --- schema v4: observed curve trades (RH-WALLET-DATA-FOUNDATION-01) ---------------
#
# One row per decoded pump.fun TradeEvent: who bought or sold how much of which
# mint, the fees the event states and the curve reserves after it. The key is
# the event's identity in its transaction (signature, order of the event among
# the transaction's log events), so the same trade seen in two journals is one
# row. Failed transactions never get a row. A trade row is never updated.
trades = Table(
    "wi_trades",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("signature", Signature, primary_key=True),
    Column("event_index", Integer, primary_key=True),
    Column("event_digest", String(64), nullable=False),  # sha256 of the event payload
    Column("slot", BigInteger, nullable=False),
    Column("event_time", DateTime(timezone=True), nullable=False),  # program clock, 1 s
    Column("wallet", Address, nullable=False),
    Column("mint", Address, nullable=False),
    Column("side", String(4), nullable=False),  # BUY / SELL
    Column("quote_mint", Address),  # None: SOL; amounts then are lamports
    Column("quote_amount", Raw, nullable=False),  # curve input (BUY) / output (SELL)
    Column("token_amount", Raw, nullable=False),
    Column("fee", Raw, nullable=False),
    Column("fee_bps", Integer, nullable=False),
    Column("creator_fee", Raw, nullable=False),
    Column("creator_fee_bps", Integer, nullable=False),
    Column("virtual_quote_reserves", Raw, nullable=False),  # after the trade
    Column("virtual_token_reserves", Raw, nullable=False),
    Column("real_quote_reserves", Raw, nullable=False),
    Column("real_token_reserves", Raw, nullable=False),
    Column("curve_kind", String(20), nullable=False),  # STANDARD / MAYHEM
    Column("ix_name", String(40), nullable=False),
    Column("decoder", String(20), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),  # first received
    Column("imported_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_trades_wallet", "chain", "wallet", "slot"),
    Index("ix_wi_trades_mint", "chain", "mint", "slot"),
)

# How far the import of one journal got: committed together with the trades
# of each batch, so an interrupted import resumes after the last committed
# line and never processes a committed line again. `prefix_sha256` covers the
# bytes already processed: a journal that changed underneath is refused.
trade_import_progress = Table(
    "wi_trade_import_progress",
    metadata,
    Column(
        "source_key",
        String(80),
        ForeignKey(f"{SCHEMA}.wi_sources.source_key"),
        primary_key=True,
    ),
    Column("path", String(400), nullable=False),
    Column("bytes_done", BigInteger, nullable=False),
    Column("lines_done", BigInteger, nullable=False),
    Column("prefix_sha256", String(64), nullable=False),
    Column("status", String(20), nullable=False),  # RUNNING / COMPLETE
    Column("counts", Json, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("is_fixture", Boolean, nullable=False),
)

# A line or event the import could not use: kept with its reason, never
# silently dropped, and never the end of the import.
trade_rejects = Table(
    "wi_trade_rejects",
    metadata,
    Column(
        "source_key",
        String(80),
        ForeignKey(f"{SCHEMA}.wi_sources.source_key"),
        primary_key=True,
    ),
    Column("line_no", BigInteger, primary_key=True),
    Column("item", Integer, primary_key=True),  # -1: the line; otherwise the event index
    Column("reason", String(60), nullable=False),
    Column("line_sha256", String(64), nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

# The enrichment of observed trade histories (schema v5, RH-WALLET-CONTINUOUS-
# ENRICHMENT-01). One work item per selected wallet and mint: the wallet's
# associated token account for that mint, how far its history was listed
# (newest/oldest signature read, start reached) and what was done with it.
# Committed with the data of each step, so a stopped pass resumes there.
enrichment_items = Table(
    "wi_enrichment_items",
    metadata,
    Column("batch_id", Uuid, primary_key=True),  # = wi_analysis_queue.batch_id
    Column("wallet", Address, primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("priority", Integer, nullable=False),
    Column("reason", String(40), nullable=False),  # why this mint first
    Column("token_program", Address),  # the mint's owner, once read
    Column("token_account", Address),  # the associated token account derived from it
    # PENDING, LISTED (history listed, transactions open), DONE, FAILED, SKIPPED
    Column("state", String(20), nullable=False),
    Column("note", String(120)),
    Column("attempts", Integer, nullable=False),  # consecutive provider failures
    Column("newest_signature", Signature),
    Column("oldest_signature", Signature),
    Column("reached_start", Boolean, nullable=False),
    Column("pages_read", Integer, nullable=False),
    Column("listed", Integer, nullable=False),
    Column("fetched", Integer, nullable=False),
    Column("known", Integer, nullable=False),  # already in wi_trades or wi_trade_tx
    Column("trades_added", Integer, nullable=False),
    Column("unsupported", Integer, nullable=False),
    Column("failed_listed", Integer, nullable=False),  # failed transactions listed
    Column("account_confirmed", Boolean),  # the listing holds a known trade of it
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_enrichment_items_state", "batch_id", "state", "priority"),
)

# What one fetched transaction shows for one (wallet, mint): its network fee
# and who paid it, tips to known tip accounts, the wallet's token balance
# change for the mint and what kind of movement that was. One row per
# transaction and subject; never updated. Its curve trades go to wi_trades.
trade_tx = Table(
    "wi_trade_tx",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("signature", Signature, primary_key=True),
    Column("wallet", Address, primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("slot", BigInteger, nullable=False),
    Column("block_time", DateTime(timezone=True)),
    Column("success", Boolean, nullable=False),
    Column("fee_payer", Address, nullable=False),
    Column("network_fee", Raw, nullable=False),  # meta.fee: base plus priority fee
    Column("wallet_paid_fee", Boolean, nullable=False),
    Column("tips", Raw, nullable=False),  # lamports from the wallet to known tip accounts
    Column("tip_accounts", Json, nullable=False),
    # TRADE, TRANSFER_IN, TRANSFER_OUT, NO_TOKEN_CHANGE, UNSUPPORTED, FAILED
    Column("classification", String(20), nullable=False),
    Column("token_delta", Raw, nullable=False),  # the wallet's change of this mint
    Column("curve_trades", Integer, nullable=False),  # the wallet's curve trades of this mint
    Column("detail", Json, nullable=False),
    Column("raw_sha256", String(64), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("fetched_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_trade_tx_wallet", "chain", "wallet", "mint", "slot"),
)

# The continuous enrichment operation as its controller last wrote it: the
# state, why, what it works on and when it last made progress. Read by the
# dashboard; written only by the one controller of a series.
enrichment_state = Table(
    "wi_enrichment_state",
    metadata,
    Column("series_id", String(80), primary_key=True),
    Column("batch_id", Uuid),
    Column("state", String(30), nullable=False),
    Column("reason", String(120)),
    Column("window_id", String(80)),
    Column("current_wallet", Address),
    Column("current_mint", Address),
    Column("detail", Json, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("progress_at", DateTime(timezone=True)),
    Column("heartbeat_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

# Schema v6 (RH-WALLET-INTELLIGENCE-OPTIMIZATION-01), additive.
#
# The raw `getTransaction` answer of every transaction the enrichment fetched
# (keyed by signature and the highest version it was asked at). A later need
# for the same transaction (another wallet or mint, a re-read with a newer
# decoder) is answered from here, never from the provider again.
tx_raw = Table(
    "wi_tx_raw",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("signature", Signature, primary_key=True),
    Column("finality", String(20), nullable=False),
    Column("max_version", Integer, nullable=False),  # maxSupportedTransactionVersion asked
    Column("version", String(10), nullable=False),  # "legacy", "0", "1"
    Column("slot", BigInteger, nullable=False),
    Column("raw", Json, nullable=False),
    Column("raw_sha256", String(64), nullable=False),
    Column("source_key", String(80), ForeignKey(f"{SCHEMA}.wi_sources.source_key"), nullable=False),
    Column("fetched_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

# Every token account read for one work item, with how it was found:
# ATA_DERIVED (the associated token account of the wallet for the mint) or
# TRANSACTION_BALANCE (an account a fetched transaction's token balances name
# with this wallet as owner and this mint: an attested owner, not a guess).
# The item's own listing cursor is the account it reads now; a finished one is
# kept here with its counts, so an item may read several accounts (a wallet
# that trades through non-associated or recreated accounts).
token_accounts = Table(
    "wi_token_accounts",
    metadata,
    Column("batch_id", Uuid, primary_key=True),
    Column("wallet", Address, primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("account", Address, primary_key=True),
    Column("token_program", Address, nullable=False),
    Column("source", String(30), nullable=False),
    Column("evidence_signature", Signature),  # the transaction that named it
    # READING, READ (listed to its start), EMPTY (no signature at all), PENDING
    # (found, not yet read), NOT_READ_WALLET_PATTERN (skipped: the wallet does not use it)
    Column("state", String(32), nullable=False),
    Column("listed", Integer, nullable=False),
    Column("pages_read", Integer, nullable=False),
    Column("known_covered", Integer, nullable=False),  # known trades its listing holds
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

# One account discovery per (item, signature): a known trade's transaction
# read to find the token account it moved tokens through. Never repeated for
# the same signature; its outcome is kept.
account_discovery = Table(
    "wi_account_discovery",
    metadata,
    Column("batch_id", Uuid, primary_key=True),
    Column("wallet", Address, primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("signature", Signature, primary_key=True),
    # FOUND, ALREADY_READ, NOT_ATTRIBUTABLE, NOT_FOUND, UNSUPPORTED_VERSION, UNDECODABLE
    Column("outcome", String(30), nullable=False),
    Column("account", Address),
    Column("from_cache", Boolean, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

# --- v7: continuous wallet discovery (RH-CONTINUOUS-WALLET-DISCOVERY-01) -------------

# One row per address that ever traded in `wi_trades`: an aggregate, rebuilt
# from the trades for the addresses a step touched (never hand-edited). The
# three moments stay apart: `first_trade_at` (the program clock of the first
# trade), `first_known_at` (when this system first received it, the journal's
# or the stream's receipt) and `first_imported_at` (when it entered this
# database). `analysis_state` and `next_need` are what the automatic intake
# decided last; `bot_flags` name behaviour, they never remove a wallet.
wallet_activity = Table(
    "wi_wallet_activity",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("address", Address, primary_key=True),
    Column("address_kind", String(20), nullable=False),
    Column("first_trade_at", DateTime(timezone=True), nullable=False),
    Column("last_trade_at", DateTime(timezone=True), nullable=False),
    Column("first_known_at", DateTime(timezone=True), nullable=False),
    Column("last_known_at", DateTime(timezone=True), nullable=False),
    Column("first_imported_at", DateTime(timezone=True), nullable=False),
    Column("first_source_key", String(80), nullable=False),
    Column("sources", Json, nullable=False),  # sorted distinct source keys (bounded)
    Column("trades", Integer, nullable=False),
    Column("buys", Integer, nullable=False),
    Column("sells", Integer, nullable=False),
    Column("mints", Integer, nullable=False),
    Column("active_days", Integer, nullable=False),  # distinct UTC days with a trade
    Column("bot_flags", Json, nullable=False),
    Column("analysis_state", String(20), nullable=False),  # NONE QUEUED IN_ANALYSIS DONE
    Column("next_need", String(40), nullable=False),
    Column("priority", Integer, nullable=False),
    Column("trades_at_admission", Integer),  # trades when last taken into the queue
    Column("admitted_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_activity_first_known", "first_known_at"),
    Index("ix_wi_activity_last_trade", "last_trade_at"),
    Index("ix_wi_activity_need", "analysis_state", "priority"),
)

# The markets the discovery watched or may watch: one row per mint, the
# checkpoint of the market selection. `state`: CANDIDATE (known, not yet
# watched), WATCHING, RESTING (watched, may come back), DONE (quiet or
# graduated), REJECTED (`reason`). `comparison_sample`: chosen by a seeded hash,
# not by activity.
discovery_markets = Table(
    "wi_discovery_markets",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("curve", Address),
    Column("creator", Address),
    Column("source", String(40), nullable=False),  # PUMPPORTAL_NEW_TOKEN, TRADES, JOURNAL
    Column("curve_kind", String(20), nullable=False),  # STANDARD / MAYHEM / UNKNOWN
    Column("state", String(20), nullable=False),
    Column("reason", String(60)),
    Column("comparison_sample", Boolean, nullable=False),
    Column("first_seen_at", DateTime(timezone=True), nullable=False),
    Column("last_trade_at", DateTime(timezone=True)),
    Column("watched_seconds", Integer, nullable=False),
    Column("watches", Integer, nullable=False),
    Column("trades_seen", Integer, nullable=False),
    Column("traders_seen", Integer, nullable=False),
    Column("new_traders", Integer, nullable=False),
    Column("credits_reserved", Integer, nullable=False),
    Column("next_watch_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_discovery_markets_state", "state", "next_watch_at"),
)

# One row per UTC day and stream source: what the discovery received and what
# it cost (real counts only, written as it runs; never back-filled).
discovery_days = Table(
    "wi_discovery_days",
    metadata,
    Column("day", Date, primary_key=True),
    Column("source", String(40), primary_key=True),
    Column("messages", Integer, nullable=False),
    Column("trades", Integer, nullable=False),
    Column("trades_new", Integer, nullable=False),
    Column("traders_new", Integer, nullable=False),
    Column("traders_known", Integer, nullable=False),
    Column("launches", Integer, nullable=False),
    Column("tasks_created", Integer, nullable=False),
    Column("credits_reserved", Integer, nullable=False),
    Column("credits_estimated", Numeric(14, 3), nullable=False),
    Column("connected_seconds", Integer, nullable=False),
    Column("outage_seconds", Integer, nullable=False),
    Column("reconnects", Integer, nullable=False),
    Column("errors", Json, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

V2_TABLES: Final = (
    tx_cache,
    wallet_signatures,
    analysis_checkpoints,
    analysis_queue,
    analysis_runs,
    provider_calls,
    service_roles,
)

V3_TABLES: Final = (transport_diagnostics,)

V4_TABLES: Final = (trades, trade_import_progress, trade_rejects)

V5_TABLES: Final = (enrichment_items, trade_tx, enrichment_state)

V6_TABLES: Final = (tx_raw, token_accounts, account_discovery)

V7_TABLES: Final = (wallet_activity, discovery_markets, discovery_days)

# RH-PERMANENT-WALLET-INTELLIGENCE-01 (schema 8, additive).
#
# One row per wallet: where it stands in its processing (`lifecycle`, derived
# from the register, the queue and the enrichment items, never from profit):
# NEW (found, not yet taken in), QUEUED, IN_ANALYSIS, PARTIAL (analysed, items
# left uncovered or failed), SUFFICIENT (analysed, every taken mint covered,
# no cost basis missing), REFRESH_DUE (new mints traded since its analysis),
# DEFERRED (ranked down for now: bot-like or a very costly history), BLOCKED
# (every item failed or was skipped), INACTIVE (nothing to do, no trade for
# 30 days), NOT_A_WALLET (a PDA or token account, never taken in). With the
# analysis time, the item coverage and what it needs next and when.
wallet_lifecycle = Table(
    "wi_wallet_lifecycle",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("address", Address, primary_key=True),
    Column("lifecycle", String(20), nullable=False),
    Column("reason", String(60), nullable=False),
    Column("first_seen_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=False),
    Column("analysed_at", DateTime(timezone=True)),  # its last item finished
    Column("items_total", Integer, nullable=False),
    Column("items_done", Integer, nullable=False),
    Column("items_failed", Integer, nullable=False),  # FAILED or SKIPPED
    Column("items_open", Integer, nullable=False),
    Column("sells_without_buy", Integer, nullable=False),
    Column("next_need", String(40), nullable=False),
    Column("next_check_at", DateTime(timezone=True)),
    Column("changed_at", DateTime(timezone=True), nullable=False),  # lifecycle last changed
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_lifecycle_state", "lifecycle", "changed_at"),
)

# The analysis side's day figures (one row per UTC day and kind), written by
# the controller after each window: reserved credits (ledger), requests (one
# per reservation), what the windows added and what they did not have to ask
# for (transactions already known, cached, listings skipped). Billed credits
# are not stored: the provider states them, nothing here estimates them away.
# `kind` LIFECYCLE rows count wallets that became SUFFICIENT that day.
operation_days = Table(
    "wi_operation_days",
    metadata,
    Column("day", Date, primary_key=True),
    Column("kind", String(20), primary_key=True),  # ENRICHMENT, LIFECYCLE
    Column("windows", Integer, nullable=False, default=0),
    Column("credits_reserved", Integer, nullable=False, default=0),
    Column("requests", Integer, nullable=False, default=0),
    Column("trades_added", Integer, nullable=False, default=0),
    Column("transactions_fetched", Integer, nullable=False, default=0),
    Column("transactions_known", Integer, nullable=False, default=0),
    Column("cache_hits", Integer, nullable=False, default=0),
    Column("listings_skipped", Integer, nullable=False, default=0),
    Column("listing_requests", Integer, nullable=False, default=0),
    Column("items_done", Integer, nullable=False, default=0),
    Column("tx_unsupported", Integer, nullable=False, default=0),
    Column("wallets_sufficient", Integer, nullable=False, default=0),
    Column("stop_reasons", Json, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

V8_TABLES: Final = (wallet_lifecycle, operation_days)

# Schema 9 (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02): one row per analysis
# window, rebuilt from the shared ledger (authoritative: requests and reserved
# credits per method and outcome, the window's own credit and request caps)
# and the window's pass counts (cache hits, transactions already stored,
# account lookups reused, listings skipped). Billed credits only where the
# ledger holds a provider-confirmed figure (`billed_known`), never estimated.
operation_windows = Table(
    "wi_operation_windows",
    metadata,
    Column("window_id", String(80), primary_key=True),
    Column("series_id", String(60), nullable=False),
    Column("day", Date, nullable=False),
    Column("batch_id", Uuid),
    Column("state", String(12), nullable=False),  # the ledger approval's state
    Column("issued_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("credit_limit", Integer, nullable=False),
    Column("request_limit", Integer, nullable=False),
    Column("requests", Integer, nullable=False),
    Column("reserved", Integer, nullable=False),
    Column("expected", Integer, nullable=False),
    Column("failed_requests", Integer, nullable=False),
    Column("billed_known", Integer, nullable=False),  # reservations with a billed figure
    Column("billed", Integer),  # their sum; None when none is known
    Column("by_method", Json, nullable=False),
    Column("counts", Json, nullable=False),
    Column("stop_reason", String(60)),
    Column("pass_revision", String(40)),
    Column("synced_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_operation_windows_day", "day"),
)

V9_TABLES: Final = (operation_windows,)

# Schema v10 (RH-WALLET-INTELLIGENCE-ANALYTICS-01): derived analytics, computed
# locally from the recorded trades (no provider). Current figures per wallet,
# the append-only watch-list history, relation hints, immutable ranking
# snapshots with their forward validation, runs, a key-value state and day
# figures for the dashboard's time series.
wallet_analytics = Table(
    "wi_wallet_analytics",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("address", String(44), primary_key=True),
    Column("rules_version", String(40), nullable=False),
    Column("input_digest", String(64), nullable=False),
    Column("stale", Boolean, nullable=False),  # inputs changed since the last computation
    Column("computed_at", DateTime(timezone=True)),
    Column("data_cutoff", DateTime(timezone=True)),
    Column("trades", Integer, nullable=False),
    Column("mints", Integer, nullable=False),
    Column("positions_closed", Integer, nullable=False),
    Column("positions_open", Integer, nullable=False),
    Column("closed_mints", Integer, nullable=False),
    Column("net_realized", Numeric(39, 0)),  # every matched sale (FIFO realized_observed)
    Column("net_closed", Numeric(39, 0)),  # closed positions only (the ranking's base)
    Column("roi", Float),
    Column("hit_rate", Float),
    Column("profit_factor", Float),
    Column("max_drawdown", Numeric(39, 0)),
    Column("net_without_top1", Numeric(39, 0)),
    Column("ci_low", Numeric(39, 0)),
    Column("ci_high", Numeric(39, 0)),
    Column("p_value", Float),
    Column("significant", Boolean, nullable=False),
    Column("hold_median", Float),
    Column("entry_age_median", Float),
    Column("main_phase", String(20)),
    Column("first_trade_at", DateTime(timezone=True)),
    Column("last_trade_at", DateTime(timezone=True)),
    Column("first_known_at", DateTime(timezone=True)),
    Column("performance_level", String(24)),
    Column("consistency_level", String(24)),
    Column("risk_level", String(24)),
    Column("reproducibility_level", String(24)),
    Column("quality_level", String(24)),
    Column("network_level", String(24)),
    Column("activity_level", String(24)),
    Column("repro_15", Numeric(39, 0)),
    Column("repro_30", Numeric(39, 0)),
    Column("repro_60", Numeric(39, 0)),
    Column("qualified", Boolean, nullable=False),
    Column("fifo_sufficient", Boolean, nullable=False),  # FIFO verdict OBSERVED_ONLY
    Column("watch_state", String(24), nullable=False),
    Column("watch_reason", String(60)),
    Column("watch_since", DateTime(timezone=True)),
    Column("profiles", Json, nullable=False),
    Column("relation_kinds", Json, nullable=False),
    Column("detail", Json),
    Column("error", String(200)),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_wallet_analytics_stale", "stale"),
    Index("ix_wi_wallet_analytics_watch", "watch_state", "ci_low"),
    Index("ix_wi_wallet_analytics_net", "net_realized"),
    Index("ix_wi_wallet_analytics_ci", "ci_low"),
    Index("ix_wi_wallet_analytics_last", "last_trade_at"),
    Index("ix_wi_wallet_analytics_closed", "positions_closed"),
)

watch_history = Table(
    "wi_watch_history",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("address", String(44), nullable=False),
    Column("from_state", String(24)),
    Column("to_state", String(24), nullable=False),
    Column("reason", String(60)),
    Column("changes", Json, nullable=False),  # detected changes (performance, size, ...)
    Column("figures", Json, nullable=False),  # the key figures at that moment
    Column("rules_version", String(40), nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_watch_history_address", "chain", "address", "at"),
    Index("ix_wi_watch_history_at", "at"),
)

relation_hints = Table(
    "wi_relation_hints",
    metadata,
    Column("hint_key", String(64), primary_key=True),
    Column("kind", String(30), nullable=False),
    Column("category", String(20), nullable=False),  # MEASURED / STATISTICAL / HYPOTHESIS
    Column("members", Json, nullable=False),
    Column("member_count", Integer, nullable=False),
    Column("strength", Integer, nullable=False),
    Column("evidence", Json, nullable=False),
    Column("counter", String(400), nullable=False),
    Column("first_seen_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=False),
    Column("current", Boolean, nullable=False),  # found by the latest relations pass
    Column("rules_version", String(40), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_relation_hints_kind", "kind", "current"),
)

relation_members = Table(
    "wi_relation_members",
    metadata,
    Column("hint_key", String(64), primary_key=True),
    Column("address", String(44), primary_key=True),
    Index("ix_wi_relation_members_address", "address"),
)

rank_snapshots = Table(
    "wi_rank_snapshots",
    metadata,
    Column("snapshot_id", Uuid, primary_key=True),
    Column("taken_at", DateTime(timezone=True), nullable=False),
    Column("data_cutoff", DateTime(timezone=True)),  # newest known_at of the trades used
    Column("rules_version", String(80), nullable=False),
    Column("params", Json, nullable=False),
    Column("params_digest", String(64), nullable=False),
    Column("coverage", Json, nullable=False),
    Column("counts", Json, nullable=False),
    Column("exploratory", Boolean, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_rank_snapshots_taken", "taken_at"),
)

rank_snapshot_members = Table(
    "wi_rank_snapshot_members",
    metadata,
    Column("snapshot_id", Uuid, primary_key=True),
    Column("group_name", String(20), primary_key=True),
    Column("address", String(44), primary_key=True),
    Column("rank", Integer),
    Column("watch_state", String(24)),
    Column("dimensions", Json, nullable=False),
    Column("figures", Json, nullable=False),
    Column("reasons", Json, nullable=False),
)

validation_results = Table(
    "wi_validation_results",
    metadata,
    Column("snapshot_id", Uuid, primary_key=True),
    Column("horizon_hours", Integer, primary_key=True),
    Column("evaluated_at", DateTime(timezone=True), nullable=False),
    Column("status", String(30), nullable=False),
    Column("by_group", Json, nullable=False),
    Column("comparison", Json, nullable=False),
    Column("members", Json, nullable=False),
    Column("rules_version", String(40), nullable=False),
)

analytics_runs = Table(
    "wi_analytics_runs",
    metadata,
    Column("run_id", Uuid, primary_key=True),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("state", String(20), nullable=False),
    Column("trigger", String(30), nullable=False),
    Column("marked_stale", Integer, nullable=False),
    Column("computed", Integer, nullable=False),
    Column("failed", Integer, nullable=False),
    Column("remaining_stale", Integer, nullable=False),
    Column("seconds", Float),
    Column("notes", Json, nullable=False),
    Column("rules_version", String(80), nullable=False),
    Index("ix_wi_analytics_runs_started", "started_at"),
)

analytics_state = Table(
    "wi_analytics_state",
    metadata,
    Column("key", String(40), primary_key=True),
    Column("value", Json, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

intel_days = Table(
    "wi_intel_days",
    metadata,
    Column("day", Date, primary_key=True),
    Column("figures", Json, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

V10_TABLES: Final = (
    wallet_analytics,
    watch_history,
    relation_hints,
    relation_members,
    rank_snapshots,
    rank_snapshot_members,
    validation_results,
    analytics_runs,
    analytics_state,
    intel_days,
)
# Indexes v10 adds to existing tables (the runner's incremental watermark).
V10_INDEXES: Final = (
    Index("ix_wi_trades_imported", trades.c.imported_at),
    Index("ix_wi_trade_tx_fetched", trade_tx.c.fetched_at),
)

# --- v11: wallet strategy research (RH-WALLET-STRATEGY-RESEARCH-01) -----------------------
# Local research tables. Nothing here is an order, an intent or a release.

# One row per market observation interval: between subscribed_at and ended_at every
# trade of the curve was received (or its absence observed). Written by the
# discovery as each watch ends, and back-filled from the recorded pilots.
market_watches = Table(
    "wi_market_watches",
    metadata,
    Column("watch_key", String(64), primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("source_key", String(80), nullable=False),
    Column("subscribed_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True), nullable=False),
    Column("end_reason", String(40), nullable=False),
    Column("messages", Integer, nullable=False),
    Column("trades", Integer, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_market_watches_mint", "chain", "mint", "subscribed_at"),
    Index("ix_wi_market_watches_recorded", "recorded_at"),
)

# One row per recorded security reading of a mint (mint account and largest
# holders), with the moment it was known. A mint without a row is UNKNOWN.
market_security = Table(
    "wi_market_security",
    metadata,
    Column("evidence_key", String(64), primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("source_key", String(80), nullable=False),
    Column("verdict", String(12), nullable=False),  # PASS / FAIL / UNKNOWN
    Column("reasons", Json, nullable=False),
    Column("facts", Json, nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_market_security_mint", "chain", "mint", "known_at"),
    Index("ix_wi_market_security_recorded", "recorded_at"),
)

# A frozen rule set. Signals before `cutoff_at` are development data; later
# ones are the forward sample. A row is written once and never changed.
research_protocols = Table(
    "wi_research_protocols",
    metadata,
    Column("protocol", String(80), primary_key=True),
    Column("rules", Json, nullable=False),
    Column("frozen_at", DateTime(timezone=True), nullable=False),
    Column("cutoff_at", DateTime(timezone=True), nullable=False),
    Column("operator", String(80), nullable=False),
)

research_runs = Table(
    "wi_research_runs",
    metadata,
    Column("run_id", Uuid, primary_key=True),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("state", String(20), nullable=False),
    Column("trigger", String(30), nullable=False),
    Column("protocol", String(80), nullable=False),
    Column("marked_stale", Integer, nullable=False),
    Column("mints_done", Integer, nullable=False),
    Column("mints_failed", Integer, nullable=False),
    Column("remaining", Integer, nullable=False),
    Column("signals_new", Integer, nullable=False),
    Column("signals_updated", Integer, nullable=False),
    Column("seconds", Float),
    Column("notes", Json, nullable=False),
    Index("ix_wi_research_runs_started", "started_at"),
)

research_state = Table(
    "wi_research_state",
    metadata,
    Column("key", String(40), primary_key=True),
    Column("value", Json, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# Progress per mint: what is still to compute, and why a mint failed.
research_mints = Table(
    "wi_research_mints",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("stale", Boolean, nullable=False),
    Column("computed_at", DateTime(timezone=True)),
    Column("protocol", String(80)),
    Column("trades", Integer, nullable=False),
    Column("signals", Integer, nullable=False),
    Column("recheck_at", DateTime(timezone=True)),
    Column("error", String(200)),
    Index("ix_wi_research_mints_stale", "stale"),
)

# One hypothetical signal of one rule variant. The decision columns of a
# FORWARD row are written once; only unresolved outcomes are completed later.
research_signals = Table(
    "wi_research_signals",
    metadata,
    Column("signal_key", String(64), primary_key=True),
    Column("protocol", String(80), nullable=False),
    Column("phase", String(8), nullable=False),  # DEV / FORWARD
    Column("strategy", String(12), nullable=False),
    Column("variant", String(24), nullable=False),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("signal_at", DateTime(timezone=True), nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("trigger_signature", Signature, nullable=False),
    Column("lead_wallet", Address),
    Column("wallets", Json, nullable=False),
    Column("cohort", String(20), nullable=False),
    Column("overlap", Boolean, nullable=False),
    Column("security", String(12), nullable=False),  # PASS / FAIL / UNKNOWN
    Column("security_detail", Json, nullable=False),
    Column("market_kind", String(20), nullable=False),
    Column("liquidity", BigInteger),  # real lamports in the curve at the signal
    Column("token_age", Integer),
    Column("market_phase", String(20), nullable=False),
    Column("pattern", String(12)),
    Column("case_key", String(64), nullable=False),
    Column("features", Json, nullable=False),
    Column("outcomes", Json, nullable=False),
    Column("resolved", Boolean, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_research_signals_variant", "protocol", "variant", "signal_at"),
    Index("ix_wi_research_signals_mint", "mint", "protocol"),
    Index("ix_wi_research_signals_wallet", "lead_wallet", "protocol"),
)

# The result of one frozen horizon: written once when it is due.
research_validation = Table(
    "wi_research_validation",
    metadata,
    Column("protocol", String(80), primary_key=True),
    Column("horizon_hours", Integer, primary_key=True),
    Column("evaluated_at", DateTime(timezone=True), nullable=False),
    Column("results", Json, nullable=False),
)

V11_TABLES: Final = (
    market_watches,
    market_security,
    research_protocols,
    research_runs,
    research_state,
    research_mints,
    research_signals,
    research_validation,
)

# --- v12: research data quality (RH-RESEARCH-DATA-QUALITY-01) -----------------------------
# Account-state evidence, screens, pools and the separate exit protocol. Additive:
# nothing the earlier versions wrote is changed or read differently.

# One observed state of a market's own account(s): the pump.fun curve, or a
# PumpSwap pool with both vaults. `known_at` is when it was received or read.
market_states = Table(
    "wi_market_states",
    metadata,
    Column("state_key", String(64), primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("venue", String(12), nullable=False),  # CURVE / PUMP_AMM
    Column("slot", BigInteger, nullable=False),
    Column("known_at", DateTime(timezone=True), nullable=False),
    Column("quote_effective", Raw, nullable=False),
    Column("base_effective", Raw, nullable=False),
    Column("quote_real", Raw, nullable=False),
    Column("base_real", Raw, nullable=False),
    Column("complete", Boolean, nullable=False),
    Column("basis", String(20), nullable=False),  # NOTIFICATION / READ / JOURNAL
    Column("source_key", String(80), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_market_states_mint", "chain", "mint", "slot"),
    Index("ix_wi_market_states_recorded", "recorded_at"),
)

# One interval in which every state change of the account(s) was received. It
# proves prices and silence, never who traded (that is `wi_market_watches`).
state_watches = Table(
    "wi_state_watches",
    metadata,
    Column("watch_key", String(64), primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("venue", String(12), nullable=False),
    Column("stage", String(12), nullable=False),  # ACTIVE / DEEP / FOLLOW_UP
    Column("source_key", String(80), nullable=False),
    Column("subscribed_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True), nullable=False),
    Column("end_reason", String(40), nullable=False),
    Column("messages", Integer, nullable=False),
    Column("bytes", BigInteger, nullable=False),
    Column("states", Integer, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_state_watches_mint", "chain", "mint", "subscribed_at"),
    Index("ix_wi_state_watches_recorded", "recorded_at"),
)

# The pre-check of candidate curves: up to 100 in one read.
market_screens = Table(
    "wi_market_screens",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("screened_at", DateTime(timezone=True), primary_key=True),
    Column("slot", BigInteger, nullable=False),
    Column("result", String(16), nullable=False),  # LIVE THIN MAYHEM COMPLETE UNSUPPORTED ABSENT
    Column("quote_real", Raw),
    Column("changed", Boolean),  # since its previous screen; None: first screen
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_market_screens_at", "screened_at"),
)

# Token -> bonding curve -> migration -> PumpSwap pool.
market_pools = Table(
    "wi_market_pools",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("curve", Address),
    Column("pool", Address, nullable=False),
    Column("base_vault", Address),
    Column("quote_vault", Address),
    Column("quote_mint", Address),
    Column("status", String(24), nullable=False),  # POOL_STATE_* / POOL_LAYOUT_UNSUPPORTED
    Column("migration_known_at", DateTime(timezone=True)),
    Column("attempts", Integer, nullable=False),
    Column("next_read_at", DateTime(timezone=True)),
    Column("facts", Json, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
)

# The exits of the exit protocol for one stored entry signal. The signal itself
# stays in `wi_research_signals`, untouched. A FORWARD row's priced outcomes are
# never rewritten, only completed.
exit_outcomes = Table(
    "wi_exit_outcomes",
    metadata,
    Column("protocol", String(80), primary_key=True),
    Column("signal_key", String(64), primary_key=True),
    Column("phase", String(8), nullable=False),  # DEV / FORWARD of the exit protocol
    Column("strategy", String(12), nullable=False),
    Column("variant", String(24), nullable=False),
    Column("mint", Address, nullable=False),
    Column("signal_at", DateTime(timezone=True), nullable=False),
    Column("lead_wallet", Address),
    Column("case_key", String(64), nullable=False),
    Column("overlap", Boolean, nullable=False),
    Column("market_kind", String(20), nullable=False),
    Column("market_phase", String(20), nullable=False),
    Column("stage", String(24), nullable=False),  # how far the evidence reaches
    Column("gap", String(40)),  # why it ends there
    Column("evidence", Json, nullable=False),
    Column("outcomes", Json, nullable=False),
    Column("resolved", Boolean, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_wi_exit_outcomes_variant", "protocol", "variant", "signal_at"),
    Index("ix_wi_exit_outcomes_mint", "mint", "protocol"),
)

exit_mints = Table(
    "wi_exit_mints",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("stale", Boolean, nullable=False),
    Column("computed_at", DateTime(timezone=True)),
    Column("signals", Integer, nullable=False),
    Column("recheck_at", DateTime(timezone=True)),
    Column("error", String(200)),
    Index("ix_wi_exit_mints_stale", "stale"),
)

V12_TABLES: Final = (
    market_states,
    state_watches,
    market_screens,
    market_pools,
    exit_outcomes,
    exit_mints,
)

V1_TABLES: Final = (
    sources,
    import_runs,
    evidence,
    evidence_status,
    wallets,
    wallet_roles,
    launches,
    launch_sources,
    launch_outcomes,
    incidents,
    incident_history,
    incident_wallets,
    incident_evidence,
    reputation,
    service_labels,
    external_labels,
    edges,
)

__all__ = [
    "V10_INDEXES",
    "V10_TABLES",
    "V11_TABLES",
    "V12_TABLES",
    "exit_mints",
    "exit_outcomes",
    "market_pools",
    "market_screens",
    "market_states",
    "state_watches",
    "V8_TABLES",
    "operation_days",
    "market_security",
    "market_watches",
    "research_mints",
    "research_protocols",
    "research_runs",
    "research_signals",
    "research_state",
    "research_validation",
    "wallet_lifecycle",
    "SCHEMA",
    "V1_TABLES",
    "V2_TABLES",
    "V3_TABLES",
    "V4_TABLES",
    "V5_TABLES",
    "V6_TABLES",
    "V7_TABLES",
    "account_discovery",
    "discovery_days",
    "discovery_markets",
    "analysis_checkpoints",
    "analysis_queue",
    "analysis_runs",
    "edges",
    "enrichment_items",
    "enrichment_state",
    "evidence",
    "evidence_status",
    "external_labels",
    "import_runs",
    "incident_evidence",
    "incident_history",
    "incident_wallets",
    "incidents",
    "launch_outcomes",
    "launch_sources",
    "launches",
    "metadata",
    "provider_calls",
    "reputation",
    "schema_versions",
    "service_labels",
    "service_roles",
    "sources",
    "trade_import_progress",
    "trade_rejects",
    "trade_tx",
    "trades",
    "transport_diagnostics",
    "token_accounts",
    "tx_cache",
    "tx_raw",
    "wallet_activity",
    "wallet_roles",
    "wallet_signatures",
    "wallets",
]
