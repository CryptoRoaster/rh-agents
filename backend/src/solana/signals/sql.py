"""The signal store: its own schema, in its own database if the operator wants so.

What was decided is only ever added (`si_signals`, `si_decisions`,
`si_transitions`); what happened afterwards is kept apart (`si_outcomes`), and the
list the pages read is a projection of both (`si_current`). No foreign key and no
column of this schema touches another one.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
)
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA: Final = "solana_signal_intel"
Json = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
Moment = DateTime(timezone=True)
Address = String(44)
Key = String(64)
metadata = MetaData(schema=SCHEMA)

schema_versions = Table(
    "si_schema_version",
    metadata,
    Column("version", Integer, primary_key=True),
    Column("description", String(200), nullable=False),
    Column("applied_at", Moment, nullable=False),
)

state = Table(
    "si_state",
    metadata,
    Column("key", String(60), primary_key=True),
    Column("value", Json, nullable=False),
    Column("updated_at", Moment, nullable=False),
)

# A frozen hypothesis: written once, never changed.
hypotheses = Table(
    "si_hypotheses",
    metadata,
    Column("id", String(60), primary_key=True),
    Column("strategy", String(4), nullable=False),
    Column("document", Json, nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("frozen_at", Moment, nullable=False),
    Column("operator", String(80), nullable=False),
)

# One planned look at a frozen hypothesis: judged once, never again.
verdicts = Table(
    "si_verdicts",
    metadata,
    Column("hypothesis", String(60), primary_key=True),
    Column("look", String(12), primary_key=True),  # hours after the freeze, or DEGRADED
    Column("verdict", String(24), nullable=False),
    Column("until", Moment, nullable=False),
    Column("document", Json, nullable=False),
    Column("judged_at", Moment, nullable=False),
)

# What was known when a signal arose. Immutable.
signals = Table(
    "si_signals",
    metadata,
    Column("key", Key, primary_key=True),
    Column("strategy", String(4), nullable=False),
    Column("variant", String(24), nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("mint", Address, nullable=False),
    Column("pool", Address),
    Column("venue", String(20), nullable=False),
    Column("signal_at", Moment, nullable=False),
    Column("available_at", Moment, nullable=False),
    Column("episode", String(24), nullable=False),
    Column("trigger", String(88), nullable=False),
    Column("document", Json, nullable=False),  # the whole candidate, contract 1
    Column("source_key", Key),  # the research signal it stands for
    Column("recorded_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_si_signals_mint", "mint", "signal_at"),
)

signal_wallets = Table(
    "si_signal_wallets",
    metadata,
    Column("key", Key, primary_key=True),
    Column("address", Address, primary_key=True),
    Column("group", Address, nullable=False),
    Index("ix_si_signal_wallets_address", "address"),
)

# How each wallet itself did in a market: derived, descriptive, replaced as a whole.
wallet_positions = Table(
    "si_wallet_positions",
    metadata,
    Column("address", Address, primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("number", Integer, primary_key=True),
    Column("opened_at", Moment, nullable=False),
    Column("closed_at", Moment, nullable=False),
    Column("net", BigInteger, nullable=False),
    Column("phase", String(12), nullable=False),
    Column("market_class", String(16), nullable=False),
    Column("age_seconds", BigInteger),
    Column("liquidity", BigInteger, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_si_wallet_positions_mint", "mint"),
)

# One row per decision. A later one is another row, never a change.
decisions = Table(
    "si_decisions",
    metadata,
    Column("key", Key, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("state", String(24), nullable=False),
    Column("reason", String(200), nullable=False),
    Column("decided_at", Moment, nullable=False),
    Column("mode", String(16), nullable=False),  # LIVE / RECONSTRUCTED
    Column("document", Json, nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("recorded_at", Moment, nullable=False),
)

transitions = Table(
    "si_transitions",
    metadata,
    Column("key", Key, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("state", String(24), nullable=False),
    Column("at", Moment, nullable=False),
    Column("reason", String(200), nullable=False),
    Column("recorded_at", Moment, nullable=False),
)

# What happened after the signal. Never read by a decision about the same signal.
outcomes = Table(
    "si_outcomes",
    metadata,
    Column("key", Key, primary_key=True),
    Column("strategy", String(4), nullable=False),
    Column("mint", Address, nullable=False),
    Column("episode", String(24), nullable=False),
    Column("market_class", String(16), nullable=False),
    Column("supported", Boolean, nullable=False),
    Column("signal_at", Moment, nullable=False),
    Column("base_at", Moment, nullable=False),
    # The safety evidence at `base_at`, the moment the entry counts from.
    Column("security", String(16), nullable=False),
    # The frozen primary case, taken from the document.
    Column("status", String(12), nullable=False),
    Column("entry_at", Moment),
    Column("exit_at", Moment),
    Column("net", BigInteger),
    Column("document", Json, nullable=False),
    Column("resolved", Boolean, nullable=False),
    Column("next_check_at", Moment),
    Column("rules_version", String(40), nullable=False),
    Column("updated_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_si_outcomes_strategy", "strategy", "signal_at"),
)

# The current state of each signal, for lists: derived, can be rebuilt.
current = Table(
    "si_current",
    metadata,
    Column("key", Key, primary_key=True),
    Column("strategy", String(4), nullable=False),
    Column("mint", Address, nullable=False),
    Column("symbol", String(40)),
    Column("name", String(120)),
    Column("signal_at", Moment, nullable=False),
    Column("state", String(24), nullable=False),
    Column("column", String(12), nullable=False),  # where the pipeline shows it
    Column("reason", String(200), nullable=False),
    Column("failed", String(300), nullable=False),  # ",key,key," of every check not passed
    Column("qualified", Boolean, nullable=False),  # every check passed and still valid at entry
    Column("market_class", String(16), nullable=False),
    Column("phase", String(12), nullable=False),
    Column("security", String(16), nullable=False),
    Column("quality", String(16), nullable=False),
    Column("score", Float, nullable=False),
    Column("possible", Integer, nullable=False),
    Column("priority", Float, nullable=False),
    Column("groups", Integer),
    Column("wallets", Integer),
    Column("liquidity", BigInteger),
    Column("age_seconds", BigInteger),
    Column("expected", BigInteger),
    Column("expected_low", BigInteger),
    Column("cases", Integer, nullable=False),
    Column("valid_until", Moment, nullable=False),
    Column("episode", String(24), nullable=False),
    Column("net", BigInteger),  # primary case, standard costs
    Column("outcome", String(12), nullable=False),
    Column("rejection", String(16)),
    Column("decided_at", Moment, nullable=False),
    Column("mode", String(16), nullable=False),
    Column("sample", String(12), nullable=False),  # DEVELOPMENT / FORWARD
    Column("rules_version", String(40), nullable=False),
    Column("updated_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_si_current_time", "signal_at", "key"),
    Index("ix_si_current_column", "column", "signal_at"),
    Index("ix_si_current_strategy", "strategy", "signal_at"),
    Index("ix_si_current_priority", "priority", "key"),
    Index("ix_si_current_mint", "mint"),
)

# Comparison groups and exploratory variants: priced alike, never shown as signals.
comparisons = Table(
    "si_comparisons",
    metadata,
    Column("key", Key, primary_key=True),
    Column("variant", String(40), nullable=False),
    Column("mint", Address, nullable=False),
    Column("signal_at", Moment, nullable=False),
    Column("base_at", Moment, nullable=False),
    Column("group", Address),
    Column("market_class", String(16), nullable=False),
    Column("phase", String(12), nullable=False),
    Column("market_kind", String(20), nullable=False),
    Column("security", String(16), nullable=False),
    Column("outcome", Json, nullable=False),
    Column("resolved", Boolean, nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("updated_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_si_comparisons_variant", "variant", "signal_at"),
    Index("ix_si_comparisons_mint", "mint"),
)

# The checkpoint per market: what is stale is worked through, in any number of passes.
mints = Table(
    "si_mints",
    metadata,
    Column("mint", Address, primary_key=True),
    Column("stale", Boolean, nullable=False),
    Column("undecided", Boolean, nullable=False),  # measured, its signals not yet decided
    Column("computed_at", Moment),
    Column("next_check_at", Moment),
    Column("signals", Integer, nullable=False),
    Column("not_evaluable", Integer, nullable=False),  # recorded trades without reserves
    Column("error", String(120)),
    Column("rules_version", String(40)),
    Index("ix_si_mints_stale", "stale"),
    Index("ix_si_mints_next", "next_check_at"),
    Index("ix_si_mints_undecided", "undecided"),
)

runs = Table(
    "si_runs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("started_at", Moment, nullable=False),
    Column("finished_at", Moment),
    Column("state", String(20), nullable=False),
    Column("report", Json, nullable=False),
    Column("rules_version", String(40), nullable=False),
)

# Evaluations over many signals: computed by the run, only read by the pages.
results = Table(
    "si_results",
    metadata,
    Column("name", String(60), primary_key=True),
    Column("as_of", Moment, nullable=False),
    Column("value", Json, nullable=False),
    Column("rules_version", String(40), nullable=False),
)

TABLES: Final = (
    state,
    hypotheses,
    verdicts,
    signals,
    signal_wallets,
    decisions,
    transitions,
    outcomes,
    current,
    comparisons,
    wallet_positions,
    mints,
    runs,
    results,
)
