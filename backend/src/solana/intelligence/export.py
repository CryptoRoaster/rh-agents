"""Point-in-time evidence export: the one bridge from Solana discovery to the agents.

Nothing outside `src.solana` may import this package, and this package may
import nothing of the trading side (tests/solana/test_isolation.py). The agents'
offline replay therefore never reads these databases: it reads the file this
module writes, a versioned contract (`FORMAT`), validated again on its side.

Every observation keeps two clocks:

- `event_time`: when the fact held on chain or at the provider (may be null);
- `known_at`: when this system had it (our read, our receipt, our check).

The latest-state columns of `solana_launches` (phase, price, liquidity, flags,
latest evidence) are overwritten as a launch is watched, so they would leak the
future into a replay; they are not exported. Neither are later assessments
(`solana_launch_quality`, assessed long after the reads they summarise): the
reads themselves are exported with their own read time instead. Outcome
windows are exported in a separate section that a replay may read only after
its decisions are sealed.

A discovery database at schema 4 (the LIVE04 depth runner) adds its own
point-in-time evidence: decoded trades (`TRADE`, event time = the event's own
timestamp or block time, known at = our receipt), the trade windows it read
(`TRADE_COVERAGE`: a contiguous run of complete windows, known when the last
of them was read; `TRADE_COVERAGE_GAP`: a sampled, truncated or unread
window, never zero trades) and its creator/funder histories
(`solana_wallet_funding`) as the wallet section, marked as such. A v4
database together with a wallet memory is refused: two funding sources are
never mixed silently.

Read only: every transaction is READ ONLY, both databases pass the isolation
checks, and both must be marked copies (a name containing "copy" or
"replay"), so this command cannot be pointed at an operative database. The
file is written outside the repository with mode 0600.

    uv run python -m src.solana.intelligence.export --out /protected/bundle.json
"""

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.solana.discovery.sql import (
    SqlLaunchStore,
    account_snapshots,
    outcome_quality,
    outcome_windows,
    provider_claims,
    scores,
    signature_finality,
)
from src.solana.discovery.store import LaunchRecord
from src.solana.evidence import schema_v4
from src.solana.intelligence.runs import RunWindow, attribute, aware, windows
from src.solana.live.state import ObserverState
from src.solana.persistence import (
    MIGRATIONS,
    OLDEST_READABLE,
    IsolationError,
    assert_isolated,
    create_engine,
    database_url,
    schema_version,
)
from src.solana.wallets.persistence import (
    COPY_MARKERS,
    WalletIsolationError,
    assert_wallet_database,
    wallet_url,
)
from src.solana.wallets.persistence import create_engine as create_wallet_engine
from src.solana.wallets.persistence import read_only as wallet_read_only
from src.solana.wallets.persistence import schema_version as wallet_schema_version
from src.solana.wallets.sql import analysis_checkpoints, edges, wallet_roles

FORMAT: Final = "rh-solana-evidence-v1"
CLAIMS_SCHEMA: Final = 2
QUALITY_SCHEMA: Final = 3
DEPTH_SCHEMA: Final = 4
# The wallet section built from a v4 discovery database (depth runner), not
# from the wallet memory: its edges and checkpoints carry this quality.
DEPTH_FUNDING_QUALITY: Final = "DEPTH_RUN_MEASURED"
# Only evidenced value edges count as funding (src.solana.intelligence.funding).
FUNDING_RELATIONS: Final = ("FUNDING_PROVEN", "SOL_TRANSFER")
CREATOR_ROLES: Final = ("CURVE_CREATOR", "EVENT_CREATOR", "CREATE_SIGNER_CLAIMED")
REPOSITORY: Final = Path(__file__).resolve().parents[4]


class ExportRefused(RuntimeError):
    """The export would leave the guarantees above; nothing was written."""


def _text(value: Any) -> Any:
    """JSON-safe, exact: Decimals and UUIDs as strings, instants as UTC ISO text."""
    if isinstance(value, datetime):
        return aware(value).astimezone(UTC).isoformat()
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _text(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_text(item) for item in value]
    return value


@dataclass
class Rows:
    """Everything the export reads, as plain values (built without a database in tests)."""

    discovery_schema: int
    runs: list[RunWindow]
    launches: list[LaunchRecord]
    claims: list[dict[str, Any]] = field(default_factory=list)
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    finality: list[dict[str, Any]] = field(default_factory=list)
    scores: list[dict[str, Any]] = field(default_factory=list)
    windows: list[dict[str, Any]] = field(default_factory=list)
    window_quality: list[dict[str, Any]] = field(default_factory=list)
    wallet_schema: int | None = None
    edges: list[dict[str, Any]] = field(default_factory=list)
    roles: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    # Schema 4 (depth runner): trades, trade windows, creator/funder histories.
    trades: list[dict[str, Any]] = field(default_factory=list)
    trade_windows: list[dict[str, Any]] = field(default_factory=list)
    funding: list[dict[str, Any]] = field(default_factory=list)


async def read_discovery(sessions: async_sessionmaker[AsyncSession], version: int) -> Rows:
    runs = windows(await ObserverState(sessions).runs(limit=10_000))
    found = Rows(
        discovery_schema=version,
        runs=runs,
        launches=list(await SqlLaunchStore(sessions).launches()),
    )
    async with sessions() as session:
        found.finality = [
            dict(row._mapping)
            for row in await session.execute(
                select(
                    signature_finality.c.launch_id,
                    signature_finality.c.status,
                    signature_finality.c.observed_commitment,
                    signature_finality.c.first_seen_at,
                    signature_finality.c.checked_at,
                    signature_finality.c.checks,
                ).where(signature_finality.c.launch_id.is_not(None))
            )
        ]
        found.scores = [
            dict(row._mapping)
            for row in await session.execute(
                select(
                    scores.c.launch_id,
                    scores.c.scored_at,
                    scores.c.config_version,
                    scores.c.total,
                    scores.c.coverage,
                    scores.c.priority,
                    scores.c.dimensions,
                    scores.c.evidence_quality,
                    scores.c.unknown_reasons,
                )
            )
        ]
        found.windows = [
            dict(row._mapping)
            for row in await session.execute(
                select(
                    outcome_windows.c.launch_id,
                    outcome_windows.c.window_seconds,
                    outcome_windows.c.due_at,
                    outcome_windows.c.status,
                    outcome_windows.c.measured_at,
                    outcome_windows.c.measurement,
                )
            )
        ]
        if version >= CLAIMS_SCHEMA:
            found.claims = [
                dict(row._mapping)
                for row in await session.execute(
                    select(
                        provider_claims.c.launch_id,
                        provider_claims.c.provider,
                        provider_claims.c.kind,
                        provider_claims.c.stated_commitment,
                        provider_claims.c.received_at,
                        provider_claims.c.facts,
                        provider_claims.c.is_fixture,
                    ).where(provider_claims.c.launch_id.is_not(None))
                )
            ]
            found.snapshots = [
                dict(row._mapping)
                for row in await session.execute(
                    select(
                        account_snapshots.c.launch_id,
                        account_snapshots.c.kind,
                        account_snapshots.c.purpose,
                        account_snapshots.c.status,
                        account_snapshots.c.slot,
                        account_snapshots.c.read_at,
                        account_snapshots.c.provider,
                        account_snapshots.c.facts,
                    )
                )
            ]
        if version >= QUALITY_SCHEMA:
            found.window_quality = [
                dict(row._mapping)
                for row in await session.execute(
                    select(
                        outcome_quality.c.launch_id,
                        outcome_quality.c.window_seconds,
                        outcome_quality.c.rules_version,
                        outcome_quality.c.price_evidence,
                        outcome_quality.c.comparable,
                        outcome_quality.c.reasons,
                        outcome_quality.c.price_change,
                    )
                )
            ]
        if version >= DEPTH_SCHEMA:
            trades = schema_v4.trade_observations
            found.trades = [
                dict(row._mapping)
                for row in await session.execute(
                    select(
                        trades.c.launch_id,
                        trades.c.signature,
                        trades.c.event_index,
                        trades.c.slot,
                        trades.c.side,
                        trades.c.trader,
                        trades.c.base_raw,
                        trades.c.quote_raw,
                        trades.c.virtual_quote_reserves,
                        trades.c.virtual_token_reserves,
                        trades.c.occurred_at,
                        trades.c.occurred_at_basis,
                        trades.c.received_at,
                        trades.c.source,
                        trades.c.basis,
                        trades.c.commitment,
                        trades.c.payload_sha256,
                        trades.c.is_fixture,
                    )
                )
            ]
            tw = schema_v4.trade_windows
            found.trade_windows = [
                dict(row._mapping)
                for row in await session.execute(
                    select(
                        tw.c.launch_id,
                        tw.c.window_start,
                        tw.c.window_end,
                        tw.c.known_at,
                        tw.c.rules_version,
                        tw.c.complete,
                        tw.c.metrics,
                    )
                )
            ]
            wf = schema_v4.wallet_funding
            found.funding = [
                dict(row._mapping)
                for row in await session.execute(
                    select(
                        wf.c.launch_id,
                        wf.c.wallet,
                        wf.c.depth,
                        wf.c.role,
                        wf.c.history_complete,
                        wf.c.funder,
                        wf.c.funding_block_time,
                        wf.c.funding_lamports,
                        wf.c.relation,
                        wf.c.coverage,
                        wf.c.recorded_at,
                    )
                )
            ]
    return found


def _window_reason(window: Mapping[str, Any]) -> str:
    metrics = window["metrics"] or {}
    if metrics.get("curve_unchanged"):
        return "CURVE_UNCHANGED_NOT_READ"
    signatures = metrics.get("signatures") or {}
    if signatures.get("page_truncated"):
        return "PAGE_TRUNCATED"
    reasons = metrics.get("incomplete_reasons") or []
    if reasons:
        return str(reasons[0]).removeprefix("GAP_")
    return "INCOMPLETE"


def trade_observations(rows: "Rows") -> dict[UUID, list[dict[str, Any]]]:
    """TRADE, TRADE_COVERAGE and TRADE_COVERAGE_GAP observations per launch (schema 4).

    A coverage observation spans a contiguous run of complete windows (each
    window starts where the previous one ended), from the run's first start to
    the window just read, and is known when that window was read. A window
    that is not complete breaks the run and becomes a gap with its reason.
    """
    found: dict[UUID, list[dict[str, Any]]] = {}
    for trade in rows.trades:
        found.setdefault(trade["launch_id"], []).append(
            _observation(
                "TRADE",
                event_time=trade["occurred_at"],
                known_at=trade["received_at"],
                basis=trade["basis"],
                source=f"solana_trade_observations:{trade['source']}",
                status=trade["commitment"],
                facts={
                    "signature": trade["signature"],
                    "event_index": trade["event_index"],
                    "slot": trade["slot"],
                    "side": trade["side"],
                    "trader": trade["trader"],
                    "base_raw": trade["base_raw"],
                    "quote_raw": trade["quote_raw"],
                    "virtual_quote_reserves": trade["virtual_quote_reserves"],
                    "virtual_token_reserves": trade["virtual_token_reserves"],
                    "occurred_at_basis": trade["occurred_at_basis"],
                    "payload_sha256": trade["payload_sha256"],
                    "is_fixture": trade["is_fixture"],
                },
            )
        )
    by_launch: dict[UUID, list[dict[str, Any]]] = {}
    for window in rows.trade_windows:
        by_launch.setdefault(window["launch_id"], []).append(window)
    for launch_id, items in by_launch.items():
        chain_start: datetime | None = None
        previous_end: datetime | None = None
        for window in sorted(items, key=lambda item: (item["window_end"], item["window_start"])):
            start, end = aware(window["window_start"]), aware(window["window_end"])
            if window["complete"]:
                if chain_start is None or previous_end is None or start != previous_end:
                    chain_start = start
                found.setdefault(launch_id, []).append(
                    _observation(
                        "TRADE_COVERAGE",
                        event_time=None,
                        known_at=window["known_at"],
                        basis="DERIVED",
                        source=f"solana_trade_windows:{window['rules_version']}",
                        status="COVERED",
                        facts={"start": chain_start, "end": end, "window_start": start},
                    )
                )
                previous_end = end
            else:
                found.setdefault(launch_id, []).append(
                    _observation(
                        "TRADE_COVERAGE_GAP",
                        event_time=None,
                        known_at=window["known_at"],
                        basis="DERIVED",
                        source=f"solana_trade_windows:{window['rules_version']}",
                        status=_window_reason(window),
                        facts={"start": start, "end": end},
                    )
                )
                chain_start = previous_end = None
    return found


async def read_wallets(
    sessions: async_sessionmaker[AsyncSession], version: int, rows: Rows
) -> None:
    rows.wallet_schema = version
    async with sessions() as session:
        rows.edges = [
            dict(row._mapping)
            for row in await session.execute(
                select(
                    edges.c.source_address,
                    edges.c.target_address,
                    edges.c.relation,
                    edges.c.amount_raw,
                    edges.c.occurred_at,
                    edges.c.known_at,
                    edges.c.finality,
                    edges.c.evidence_quality,
                    edges.c.is_fixture,
                ).where(edges.c.relation.in_(FUNDING_RELATIONS))
            )
        ]
        rows.roles = [
            dict(row._mapping)
            for row in await session.execute(
                select(
                    wallet_roles.c.address,
                    wallet_roles.c.role,
                    wallet_roles.c.launch_mint,
                    wallet_roles.c.observed_at,
                    wallet_roles.c.known_at,
                    wallet_roles.c.verification,
                ).where(wallet_roles.c.role.in_(CREATOR_ROLES))
            )
        ]
        rows.checkpoints = [
            dict(row._mapping)
            for row in await session.execute(
                select(
                    analysis_checkpoints.c.address,
                    analysis_checkpoints.c.coverage,
                    analysis_checkpoints.c.analysed_at,
                    analysis_checkpoints.c.reached_start,
                    analysis_checkpoints.c.is_fixture,
                )
            )
        ]


def _observation(
    kind: str,
    *,
    event_time: datetime | None,
    known_at: datetime,
    basis: str,
    source: str,
    status: str | None,
    facts: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "kind": kind,
        "event_time": _text(event_time),
        "known_at": _text(known_at),
        "basis": basis,
        "source": source,
        "status": status,
        "facts": _text(dict(facts)),
    }


SNAPSHOT_KINDS: Final = {
    "CURVE": "CURVE_READ",
    "MINT": "MINT_READ",
    "HOLDERS": "HOLDER_READ",
    "TX_TIME": "TX_TIME_READ",
}


def rows_fixture(rows: Rows, launch_id: Any) -> bool:
    for record in rows.launches:
        if record.id == launch_id:
            return record.is_fixture
    return True  # an unknown launch is never presented as real


def build(rows: Rows, *, exported_at: datetime) -> dict[str, Any]:
    """The bundle, with a digest over its content (the export time excluded)."""
    observations: dict[UUID, list[dict[str, Any]]] = {item.id: [] for item in rows.launches}
    for claim in rows.claims:
        target = observations.get(claim["launch_id"])
        if target is None:
            continue
        target.append(
            _observation(
                f"{claim['kind']}_CLAIM",
                event_time=None,
                known_at=claim["received_at"],
                basis="PROVIDER_STATED",
                source=f"solana_provider_claims:{claim['provider']}",
                status=claim["stated_commitment"],
                facts=claim["facts"] or {},
            )
        )
    for read in rows.snapshots:
        target = observations.get(read["launch_id"])
        if target is None:
            continue
        target.append(
            _observation(
                SNAPSHOT_KINDS.get(str(read["kind"]), f"{read['kind']}_READ"),
                event_time=None,
                known_at=read["read_at"],
                basis="MEASURED",
                source=f"solana_account_snapshots:{read['purpose']}:{read['provider']}",
                status=read["status"],
                facts={**(read["facts"] or {}), "slot": read["slot"]},
            )
        )
    for check in rows.finality:
        target = observations.get(check["launch_id"])
        if target is None or check["checked_at"] is None:
            continue  # never checked: nothing was known about its finality
        target.append(
            _observation(
                "FINALITY_CHECK",
                event_time=None,
                known_at=check["checked_at"],
                basis="MEASURED",
                source="solana_signature_finality",
                status=check["status"],
                facts={
                    "observed_commitment": check["observed_commitment"],
                    "first_seen_at": check["first_seen_at"],
                    "checks": check["checks"],
                },
            )
        )
    for score in rows.scores:
        target = observations.get(score["launch_id"])
        if target is None:
            continue
        target.append(
            _observation(
                "DISCOVERY_SCORE",
                event_time=None,
                known_at=score["scored_at"],
                basis="DERIVED",
                source=f"solana_launch_scores:{score['config_version']}",
                status=score["evidence_quality"],
                facts={
                    "total": score["total"],
                    "coverage": score["coverage"],
                    "priority": score["priority"],
                    "dimensions": score["dimensions"],
                    "unknown_reasons": score["unknown_reasons"],
                },
            )
        )
    for launch_id, extra in trade_observations(rows).items():
        target = observations.get(launch_id)
        if target is not None:
            target.extend(extra)
    for items in observations.values():
        items.sort(
            key=lambda item: (item["known_at"], item["kind"], json.dumps(item, sort_keys=True))
        )

    quality = {
        (item["launch_id"], int(item["window_seconds"])): item for item in rows.window_quality
    }
    outcomes = []
    for window in sorted(
        rows.windows, key=lambda item: (str(item["launch_id"]), int(item["window_seconds"]))
    ):
        assessed = quality.get((window["launch_id"], int(window["window_seconds"])))
        outcomes.append(
            {
                "launch_id": _text(window["launch_id"]),
                "window_seconds": int(window["window_seconds"]),
                "due_at": _text(window["due_at"]),
                "status": window["status"],
                "measured_at": _text(window["measured_at"]),
                "measurement": _text(window["measurement"]),
                "quality": None
                if assessed is None
                else _text(
                    {
                        "rules_version": assessed["rules_version"],
                        "price_evidence": assessed["price_evidence"],
                        "comparable": assessed["comparable"],
                        "reasons": assessed["reasons"],
                        "price_change": assessed["price_change"],
                    }
                ),
            }
        )

    launches = []
    for record in sorted(rows.launches, key=lambda item: (item.first_detected_at, str(item.id))):
        run = attribute(record.first_detected_at, rows.runs)
        launches.append(
            {
                "launch_id": str(record.id),
                "run_id": None if run is None else str(run.run_id),
                "network": record.network,
                "source": record.source,
                "curve_kind": record.curve_kind,
                "curve_account": record.curve_account,
                "mint": record.mint,
                "name": record.name,
                "symbol": record.symbol,
                "first_detected_at": _text(record.first_detected_at),
                "first_signature": record.first_signature,
                "missing_at_detection": list(record.missing_at_detection),
                "is_fixture": record.is_fixture,
                "observations": observations[record.id],
            }
        )

    if rows.wallet_schema is not None and rows.funding:
        raise ExportRefused(
            "A schema-4 discovery database carries its own funding histories: "
            "export it without the wallet memory (two funding sources are never mixed)"
        )
    wallet: dict[str, Any] = {"available": rows.wallet_schema is not None or bool(rows.funding)}
    if rows.funding and rows.wallet_schema is None:
        # A schema-4 database's own funding histories exist only from the first
        # one recorded: before it, no wallet memory was available. A bundle-wide
        # flag made earlier decisions name a later state (PILOT02: 3 508
        # reproduction mismatches, all `ATLAS.data_gaps`).
        wallet["available_since"] = _text(min(item["recorded_at"] for item in rows.funding))
    if rows.funding:
        wallet["funding_edges"] = sorted(
            (
                _text(
                    {
                        "source": item["funder"],
                        "target": item["wallet"],
                        "relation": item["relation"] or "FUNDING_PROVEN",
                        "amount_raw": item["funding_lamports"],
                        "occurred_at": item["funding_block_time"],
                        "known_at": item["recorded_at"],
                        "finality": "confirmed",
                        "evidence_quality": DEPTH_FUNDING_QUALITY,
                        "is_fixture": rows_fixture(rows, item["launch_id"]),
                    }
                )
                for item in rows.funding
                if item["funder"] is not None
            ),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
        mints = {record.id: record.mint for record in rows.launches}
        wallet["creator_roles"] = sorted(
            (
                _text(
                    {
                        "address": item["wallet"],
                        "role": "CURVE_CREATOR",
                        "launch_mint": mints.get(item["launch_id"]),
                        "observed_at": item["recorded_at"],
                        "known_at": item["recorded_at"],
                        "verification": DEPTH_FUNDING_QUALITY,
                    }
                )
                for item in rows.funding
                if item["depth"] == 0
            ),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
        wallet["checkpoints"] = sorted(
            (
                _text(
                    {
                        "address": item["wallet"],
                        "coverage": item["coverage"],
                        "known_at": item["recorded_at"],
                        "reached_start": item["history_complete"],
                        "is_fixture": rows_fixture(rows, item["launch_id"]),
                    }
                )
                for item in rows.funding
            ),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
    if rows.wallet_schema is not None:
        wallet["schema_version"] = rows.wallet_schema
        wallet["funding_edges"] = sorted(
            (
                _text(
                    {
                        "source": item["source_address"],
                        "target": item["target_address"],
                        "relation": item["relation"],
                        "amount_raw": item["amount_raw"],
                        "occurred_at": item["occurred_at"],
                        "known_at": item["known_at"],
                        "finality": item["finality"],
                        "evidence_quality": item["evidence_quality"],
                        "is_fixture": item["is_fixture"],
                    }
                )
                for item in rows.edges
            ),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
        wallet["creator_roles"] = sorted(
            (
                _text(
                    {
                        "address": item["address"],
                        "role": item["role"],
                        "launch_mint": item["launch_mint"],
                        "observed_at": item["observed_at"],
                        "known_at": item["known_at"],
                        "verification": item["verification"],
                    }
                )
                for item in rows.roles
            ),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
        wallet["checkpoints"] = sorted(
            (
                _text(
                    {
                        "address": item["address"],
                        "coverage": item["coverage"],
                        "known_at": item["analysed_at"],
                        "reached_start": item["reached_start"],
                        "is_fixture": item["is_fixture"],
                    }
                )
                for item in rows.checkpoints
            ),
            key=lambda item: json.dumps(item, sort_keys=True),
        )

    content = {
        "format": FORMAT,
        "source": {
            "discovery_schema": rows.discovery_schema,
            "wallet_schema": rows.wallet_schema,
            "excluded": [
                "solana_launches latest-state columns (phase, price, liquidity, flags, "
                "latest evidence): overwritten after detection",
                "solana_launch_quality: assessed after the reads it summarises",
                "solana_trades: not exported (no point-in-time receipt time)",
                *(
                    [
                        "wallet section from solana_wallet_funding (depth runner, "
                        f"{DEPTH_FUNDING_QUALITY}), not from the wallet memory"
                    ]
                    if rows.funding
                    else []
                ),
                "solana_launches creator, quote_mint, decimals, supply, token_program, "
                "created_at: filled in after detection (missing_at_detection); the "
                "observations carry them with their own read time",
            ],
        },
        "runs": [
            _text(
                {
                    "run_id": run.run_id,
                    "label": run.label,
                    "mode": run.mode,
                    "is_fixture": run.is_fixture,
                    "scope_start": run.scope_start,
                    "started_at": run.started_at,
                    "stopped_at": run.stopped_at,
                    "stop_reason": run.stop_reason,
                }
            )
            for run in sorted(rows.runs, key=lambda item: item.started_at)
        ],
        "launches": launches,
        "outcomes": outcomes,
        "wallet": wallet,
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {**content, "exported_at": _text(exported_at), "content_sha256": digest}


def _marked(url: str, error: type[Exception]) -> None:
    name = make_url(url).database or ""
    if not any(marker in name for marker in COPY_MARKERS):
        raise error(
            f"Export reads only a marked copy: database {name!r} must contain "
            + " or ".join(repr(item) for item in COPY_MARKERS)
        )


def target_path(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if path == REPOSITORY or REPOSITORY in path.parents:
        raise ExportRefused("The export holds operational data; write it outside the repository")
    if not path.parent.is_dir():
        raise ExportRefused(f"No such directory: {path.parent}")
    return path


def write(path: Path, bundle: Mapping[str, Any]) -> None:
    """Atomically, owner-readable only."""
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(bundle, handle, sort_keys=True, separators=(",", ":"))
    os.replace(temporary, path)


async def _open_discovery(url: str) -> tuple[AsyncEngine, int]:
    engine = create_engine(url)
    wallet_read_only(engine)  # the same guard: every transaction READ ONLY
    async with engine.connect() as connection:
        await assert_isolated(connection)
        version = await schema_version(connection)
    if version is None or not OLDEST_READABLE <= version <= len(MIGRATIONS):
        await engine.dispose()
        raise IsolationError(f"Schema version {version} is not readable")
    return engine, version


async def _open_wallet(url: str) -> tuple[AsyncEngine, int]:
    engine = create_wallet_engine(url)
    wallet_read_only(engine)
    async with engine.connect() as connection:
        await assert_wallet_database(connection)
        version = await wallet_schema_version(connection)
    if version is None:
        await engine.dispose()
        raise WalletIsolationError("The wallet database is not migrated")
    return engine, version


async def export(out: Path, environ: Mapping[str, str]) -> dict[str, Any]:
    discovery = database_url(environ)
    _marked(discovery, IsolationError)
    wallet = environ.get("SOLANA_WALLET_DATABASE_URL", "").strip()
    if wallet:
        wallet = wallet_url(environ)
        _marked(wallet, WalletIsolationError)
    engine, version = await _open_discovery(discovery)
    try:
        rows = await read_discovery(async_sessionmaker(engine, expire_on_commit=False), version)
    finally:
        await engine.dispose()
    if wallet:
        wallet_engine, wallet_version = await _open_wallet(wallet)
        try:
            await read_wallets(
                async_sessionmaker(wallet_engine, expire_on_commit=False), wallet_version, rows
            )
        finally:
            await wallet_engine.dispose()
    bundle = build(rows, exported_at=datetime.now(UTC))
    write(out, bundle)
    return bundle


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="output file, outside the repository")
    args = parser.parse_args(argv)
    try:
        path = target_path(args.out)
        bundle = asyncio.run(export(path, environ if environ is not None else os.environ))
    except (ExportRefused, IsolationError, WalletIsolationError) as error:
        print(f"EXPORT_REFUSED: {error}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "format": bundle["format"],
                "content_sha256": bundle["content_sha256"],
                "launches": len(bundle["launches"]),
                "outcomes": len(bundle["outcomes"]),
                "wallet": bundle["wallet"]["available"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
