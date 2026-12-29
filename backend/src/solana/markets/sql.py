"""The tables of the Market Intelligence: their own schema inside the wallet database.

They share the database so one read can join a token with its wallets, trades
and signals. They share nothing else: no foreign key points at a `wi_` table (a
write here never locks a row the capture writes), the schema has its own version
table, and the wallet schema's version, which the running controller checks at
its start, is not touched.

`mi_snapshots`, `mi_score_history` and `mi_decisions` are append-only. Each row
says when its fact was true (`observed_at` / `as_of`), when it was known here
(`known_at`) and when it was written (`recorded_at`).
"""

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
    Numeric,
    String,
    Table,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA: Final = "solana_market_intel"
Json = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
Raw = Numeric(39, 0)
Usd = Numeric(38, 12)
Address = String(44)
Moment = DateTime(timezone=True)

metadata = MetaData(schema=SCHEMA)

schema_versions = Table(
    "mi_schema_version",
    metadata,
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("description", String(300), nullable=False),
    Column("applied_at", Moment, nullable=False),
)

sources = Table(
    "mi_sources",
    metadata,
    Column("source_key", String(80), primary_key=True),
    Column("kind", String(20), nullable=False),  # LOCAL / DIRECTORY / OPERATOR
    Column("name", String(80), nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("last_success_at", Moment),
    Column("last_error_at", Moment),
    Column("last_error", String(120)),
    Column("requests", BigInteger, nullable=False),
    Column("facts", Json, nullable=False),
    Column("updated_at", Moment, nullable=False),
)

# One row per token: what it is, where it was first seen, and its newest evaluation.
# The evaluation columns are a cache of `evaluate.py`; NULL means not known.
markets = Table(
    "mi_markets",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("symbol", String(40)),
    Column("name", String(120)),
    Column("identity_basis", String(30)),  # who states symbol and name
    Column("origin", String(24), nullable=False),  # the first candidate path
    Column("origins", Json, nullable=False),  # path -> first time
    Column("creator", Address),
    Column("creator_basis", String(30)),
    Column("in_sample", Boolean, nullable=False),
    Column("token_created_at", Moment),
    Column("token_created_basis", String(30)),
    Column("pool_created_at", Moment),
    Column("pool_created_basis", String(30)),
    Column("migrated_at", Moment),
    Column("first_seen_at", Moment, nullable=False),
    Column("last_observed_at", Moment),
    Column("last_trade_at", Moment),
    Column("venue", String(20)),
    Column("pool", Address),
    Column("quote_mint", Address),
    Column("pools", Integer, nullable=False),
    # evaluation
    Column("evaluated_at", Moment),
    Column("rules_version", String(40)),
    Column("liquidity_raw", Raw),
    Column("liquidity_quote", Float),
    Column("liquidity_usd", Float),
    Column("liquidity_at", Moment),
    Column("liquidity_reason", String(30)),
    Column("price_quote", Float),
    Column("price_usd", Float),
    Column("price_at", Moment),
    Column("price_change_1h", Float),
    Column("volume_1h", Float),  # quote units
    Column("volume_1h_usd", Float),
    Column("volume_1h_complete", Boolean),
    Column("volume_24h", Float),
    Column("volume_24h_usd", Float),
    Column("volume_24h_complete", Boolean),
    Column("active_1h", Integer),
    Column("unknown_1h", Integer),
    Column("active_24h", Integer),
    Column("unknown_24h", Integer),
    Column("active_7d", Integer),
    Column("unknown_7d", Integer),
    # the last hour that was observed, whenever that was
    Column("seen_end", Moment),
    Column("seen_active", Integer),
    Column("seen_unknown", Integer),
    Column("seen_volume", Float),
    Column("seen_change", Float),
    Column("traders_1h", Integer),
    Column("traders_24h", Integer),
    Column("observed_wallets", Integer),
    Column("observed_independent", Integer),
    Column("security_verdict", String(12)),
    Column("security_at", Moment),
    Column("risk_level", String(12)),
    Column("score", Float),
    Column("score_possible", Integer),
    Column("data_quality", String(12)),
    Column("evaluability", String(20)),
    Column("observation_need", String(12)),
    Column("older_liquid", Boolean),
    Column("steady", Boolean),
    Column("steady_strict", Boolean),
    Column("persistent", Boolean),
    Column("established", Boolean),
    Column("volume_spike", Boolean),
    Column("rediscovered", Boolean),
    Column("pattern", String(20)),
    Column("stage", String(12), nullable=False),
    Column("stage_reason", String(40), nullable=False),
    Column("stage_since", Moment, nullable=False),
    Column("spark", Json),
    Column("detail", Json),
    Column("digest", String(64)),  # of the last score history row
    Column("digest_at", Moment),  # that row's as_of
    Column("next_evaluation_at", Moment),
    Column("error", String(200)),
    Column("updated_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_markets_score", "score"),
    Index("ix_mi_markets_creator", "creator"),
    Index("ix_mi_markets_trade", "last_trade_at"),
    Index("ix_mi_markets_created", "token_created_at"),
    Index("ix_mi_markets_seen", "first_seen_at"),
    Index("ix_mi_markets_observed", "last_observed_at"),
    Index("ix_mi_markets_liquidity", "liquidity_usd"),
    Index("ix_mi_markets_liquidity_quote", "liquidity_quote"),
    Index("ix_mi_markets_volume", "volume_1h"),
    Index("ix_mi_markets_volume_24h", "volume_24h"),
    Index("ix_mi_markets_seen_end", "seen_end"),
    Index("ix_mi_markets_security", "security_at"),
    Index("ix_mi_markets_stage", "stage"),
    Index("ix_mi_markets_next", "next_evaluation_at"),
    Index("ix_mi_markets_symbol", "symbol"),
    Index("ix_mi_markets_older", "older_liquid"),
)

# The token-pool map: every market of a token, so a token is counted once.
pools = Table(
    "mi_pools",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("pool", Address, primary_key=True),
    Column("mint", Address, nullable=False),
    Column("venue", String(20), nullable=False),
    Column("quote_mint", Address),
    Column("quote_symbol", String(20)),
    Column("created_at", Moment),
    Column("created_basis", String(30)),
    Column("status", String(30), nullable=False),  # VERIFIED / STATED / UNSUPPORTED
    Column("liquidity_usd", Float),
    Column("liquidity_at", Moment),
    Column("source_key", String(80), nullable=False),
    Column("first_known_at", Moment, nullable=False),
    Column("updated_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_pools_mint", "chain", "mint"),
)

# What a directory answered about one pool at one moment. Never updated.
snapshots = Table(
    "mi_snapshots",
    metadata,
    Column("snapshot_key", String(64), primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("pool", Address, nullable=False),
    Column("source_key", String(80), nullable=False),
    Column("observed_at", Moment, nullable=False),
    Column("known_at", Moment, nullable=False),
    Column("recorded_at", Moment, nullable=False),
    Column("liquidity_usd", Usd),
    Column("price_usd", Usd),
    Column("quote_price_usd", Usd),
    Column("windows", Json, nullable=False),  # m5 … h24: trades, buyers, volume, change
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_snapshots_mint", "chain", "mint", "known_at"),
    Index("ix_mi_snapshots_recorded", "recorded_at"),
)

# A directory's own 5-minute bars; a bar exists only where it saw trades.
bars = Table(
    "mi_bars",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("pool", Address, primary_key=True),
    Column("start", Moment, primary_key=True),
    Column("mint", Address, nullable=False),
    Column("source_key", String(80), nullable=False),
    Column("open", Usd, nullable=False),
    Column("high", Usd, nullable=False),
    Column("low", Usd, nullable=False),
    Column("close", Usd, nullable=False),
    Column("volume_usd", Usd, nullable=False),
    Column("known_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_bars_mint", "chain", "mint", "start"),
)

# The span a directory's bars answer for: inside it a missing bar is a proven silence.
bar_spans = Table(
    "mi_bar_spans",
    metadata,
    Column("span_key", String(64), primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("pool", Address, nullable=False),
    Column("source_key", String(80), nullable=False),
    Column("start", Moment, nullable=False),
    Column("end", Moment, nullable=False),
    Column("known_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_bar_spans_mint", "chain", "mint", "start"),
)

# 5-minute aggregates of the evaluated markets (recomputable; the charts read them).
intervals = Table(
    "mi_intervals",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("start", Moment, primary_key=True),
    Column("state", String(12), nullable=False),
    Column("trades", Integer, nullable=False),
    Column("changes", Integer, nullable=False),
    Column("buys", Integer, nullable=False),
    Column("sells", Integer, nullable=False),
    Column("traders", Integer, nullable=False),
    Column("volume", Float, nullable=False),  # quote units
    Column("volume_complete", Boolean, nullable=False),
    Column("volume_usd", Float),  # a directory's figure
    Column("covered", Integer, nullable=False),
    Column("open", Float),
    Column("high", Float),
    Column("low", Float),
    Column("close", Float),
    Column("close_usd", Float),
    Column("liquidity", Float),  # quote units, last known in the interval
    Column("computed_at", Moment, nullable=False),
)

# USD references of quote assets, with who said so.
prices = Table(
    "mi_prices",
    metadata,
    Column("price_key", String(64), primary_key=True),
    Column("quote_mint", Address, nullable=False),
    Column("usd", Usd, nullable=False),
    Column("at", Moment, nullable=False),
    Column("known_at", Moment, nullable=False),
    Column("source_key", String(80), nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_prices_quote", "quote_mint", "known_at"),
)

score_history = Table(
    "mi_score_history",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("mint", Address, primary_key=True),
    Column("as_of", Moment, primary_key=True),
    Column("rules_version", String(40), primary_key=True),
    Column("score", Float, nullable=False),
    Column("possible", Integer, nullable=False),
    Column("components", Json, nullable=False),
    Column("classes", Json, nullable=False),
    Column("security_status", String(12), nullable=False),
    Column("risk_level", String(12), nullable=False),
    Column("input_digest", String(64), nullable=False),
    # The one column that moves: until when passes without a break found the same.
    Column("confirmed_at", Moment, nullable=False),
    Column("recorded_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_score_history_time", "as_of"),
)

decisions = Table(
    "mi_decisions",
    metadata,
    Column("decision_key", String(64), primary_key=True),
    Column("chain", String(20), nullable=False),
    Column("mint", Address, nullable=False),
    Column("as_of", Moment, nullable=False),
    Column("kind", String(12), nullable=False),  # ADMIT / STAGE
    Column("before", String(12)),
    Column("after", String(12), nullable=False),
    Column("reason", String(40), nullable=False),
    Column("inputs", Json, nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("recorded_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_decisions_mint", "chain", "mint", "as_of"),
    Index("ix_mi_decisions_time", "as_of"),
)

# Wallets of well-documented markets, noted for the existing enrichment. A note
# is no request: the existing intake decides, with its own budget and order.
wallet_notes = Table(
    "mi_wallet_notes",
    metadata,
    Column("chain", String(20), primary_key=True),
    Column("address", Address, primary_key=True),
    Column("noted_at", Moment, nullable=False),
    Column("weight", Integer, nullable=False),
    Column("reasons", Json, nullable=False),
    Column("markets", Json, nullable=False),
    Column("state", String(12), nullable=False),  # NOTED / KNOWN / DROPPED
    Column("updated_at", Moment, nullable=False),
    Column("is_fixture", Boolean, nullable=False),
    Index("ix_mi_wallet_notes_state", "state", "weight"),
)

checkpoints = Table(
    "mi_checkpoints",
    metadata,
    Column("stream", String(40), primary_key=True),
    Column("position", Moment, nullable=False),
    Column("updated_at", Moment, nullable=False),
)

runs = Table(
    "mi_runs",
    metadata,
    Column("run_id", Uuid, primary_key=True),
    Column("started_at", Moment, nullable=False),
    Column("finished_at", Moment),
    Column("state", String(12), nullable=False),  # RUNNING COMPLETED PARTIAL FAILED
    Column("trigger", String(30), nullable=False),
    Column("registered", Integer, nullable=False),
    Column("evaluated", Integer, nullable=False),
    Column("failed", Integer, nullable=False),
    Column("remaining", Integer, nullable=False),
    Column("seconds", Float),
    Column("notes", Json, nullable=False),
    Column("error", String(200)),
    Index("ix_mi_runs_started", "started_at"),
)

state = Table(
    "mi_state",
    metadata,
    Column("key", String(60), primary_key=True),
    Column("value", Json),
    Column("updated_at", Moment, nullable=False),
)

V1_TABLES: Final = (
    sources,
    markets,
    pools,
    snapshots,
    bars,
    bar_spans,
    intervals,
    prices,
    score_history,
    decisions,
    wallet_notes,
    checkpoints,
    runs,
    state,
)
