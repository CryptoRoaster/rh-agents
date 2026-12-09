"""Read models for the cockpit: what the observation database says, as JSON.

Pure reads. Every number is either evidenced or `null` with the field named in
`unknown_fields`; nothing is estimated. Prices are exact raw ratios (quote base
units per token base unit). SOL amounts are shown only where the quote mint is
wrapped SOL (9 decimals, a property of that mint). FDV is price × total supply
in the quote asset; there is no USD conversion. The safety status is always
NOT_ASSESSED: mint/freeze authorities and Token-2022 extensions, where an
enrichment read them, are shown as facts, never as a safety verdict, and no
trade path exists at all.

Schema v1 databases (the LIVE01 observation) are read as they are: the
sections that need schema-v2 tables (provider claims, provider budgets,
account snapshots) say `available: false` instead of failing or migrating.

Outcome windows still PENDING well after their due time, with no observer
running, are shown as INCOMPLETE_OBSERVATION marked `derived` (see
`outcomes.displayed_status`); nothing is written.

Every response names its data origin: FIXTURE (recorded fixtures), LIVE
(a live observer wrote it), OFFLINE_REPLAY (recorded live data replayed
offline), or MIXED/NONE.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from typing import Any, Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import (
    SqlLaunchStore,
    account_snapshots,
    outcome_windows,
    provider_claims,
    scores,
)
from src.solana.discovery.store import LaunchRecord
from src.solana.live.ledger import ledger_rows
from src.solana.live.state import ObserverState, RunRecord
from src.solana.metrics import nearest_rank
from src.solana.outcomes import NOT_REALISABLE, displayed_status
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.scoring import Dimension

HEARTBEAT_STALE_SECONDS: Final = 20
CLAIMS_SCHEMA: Final = 2
SOL_DECIMALS: Final = 9
SAFETY: Final = {
    "status": "NOT_ASSESSED",
    "trade_path": "NONE",
    "notes": [
        "Observation only: no BUY, SELL, approval or signing path exists for Solana.",
        "Mint/freeze authority and Token-2022 extensions are facts where read, not a verdict.",
        "Holder and LP-control safety is not assessed: UNKNOWN.",
        "A high score is not a BUY approval; UNKNOWN is not a safety PASS.",
    ],
}
SORTS: Final = frozenset({"age", "score"})
QUALITIES: Final = frozenset({"HIGH", "MEDIUM", "LOW", "UNSCORED"})


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    aware = _aware(value)
    return aware.isoformat() if aware is not None else None


def _decimal(value: Fraction, places: int = 12) -> str:
    # Enough digits for the integer part plus the places: never InvalidOperation,
    # whatever the decimals or supply a launch states.
    digits = len(str(abs(value.numerator) // value.denominator)) + places + 10
    with localcontext(prec=max(100, digits)):
        exact = Decimal(value.numerator) / Decimal(value.denominator)
        quantum = Decimal(1).scaleb(-places)
        return format(exact.quantize(quantum, rounding=ROUND_HALF_EVEN).normalize(), "f")


def _sol(raw: int | None, quote_mint: str | None) -> str | None:
    if raw is None or quote_mint != WRAPPED_SOL_MINT:
        return None
    return _decimal(Fraction(raw, 10**SOL_DECIMALS), SOL_DECIMALS)


def connection(run: RunRecord | None, now: datetime) -> dict[str, Any]:
    if run is None:
        return {
            "display_mode": "DISCONNECTED",
            "data_mode": None,
            "connected": False,
            "reason": "NO_OBSERVER_RUN",
        }
    age = (now - run.heartbeat_at).total_seconds()
    connected = (
        run.stopped_at is None and age <= HEARTBEAT_STALE_SECONDS and run.ws_state == "SUBSCRIBED"
    )
    if run.stopped_at is not None:
        reason = run.stop_reason or "STOPPED"
    elif age > HEARTBEAT_STALE_SECONDS:
        reason = "HEARTBEAT_STALE"
    elif not connected:
        reason = f"WS_{run.ws_state}"
    else:
        reason = None
    data_mode = "FIXTURE" if run.is_fixture else "LIVE_OBSERVE"
    display = "FIXTURE" if run.is_fixture else ("LIVE_OBSERVE" if connected else "DISCONNECTED")
    return {
        "display_mode": display,
        "data_mode": data_mode,
        "connected": connected,
        "reason": reason,
        "heartbeat_age_seconds": round(age, 1),
    }


def data_origin(modes: Sequence[str], fixture_flags: Sequence[bool]) -> str:
    """FIXTURE, LIVE, OFFLINE_REPLAY, MIXED or NONE, from the runs that wrote data."""
    origins = set()
    for mode, is_fixture in zip(modes, fixture_flags, strict=True):
        if mode == "OFFLINE_REPLAY":
            origins.add("OFFLINE_REPLAY")
        elif is_fixture:
            origins.add("FIXTURE")
        else:
            origins.add("LIVE")
    if not origins:
        return "NONE"
    return origins.pop() if len(origins) == 1 else "MIXED"


def dimension_completeness(score: Any) -> dict[str, Any]:
    """Which of the five dimensions are known, never a filled-in total."""
    parts = {part["dimension"]: part for part in (score.dimensions if score is not None else [])}
    known = [name for name in Dimension if parts.get(name.value, {}).get("band") is not None]
    return {
        "known": [name.value for name in known],
        "unknown": [name.value for name in Dimension if name not in known],
        "known_count": len(known),
        "of": len(Dimension),
        "complete": len(known) == len(Dimension),
    }


class Views:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *, schema_version: int = CLAIMS_SCHEMA
    ) -> None:
        self.sessions = sessions
        self.schema_version = schema_version
        self.store = SqlLaunchStore(sessions)
        self.state = ObserverState(sessions)

    @property
    def has_v2(self) -> bool:
        return self.schema_version >= CLAIMS_SCHEMA

    async def _observer_running(self, now: datetime) -> bool:
        runs = await self.state.runs(limit=1)
        if not runs:
            return False
        run = runs[0]
        age = (now - run.heartbeat_at).total_seconds()
        return run.stopped_at is None and age <= HEARTBEAT_STALE_SECONDS

    async def _snapshots(self, launch_id: UUID | None = None) -> list[Any]:
        if not self.has_v2:
            return []
        query = select(account_snapshots).order_by(account_snapshots.c.read_at)
        if launch_id is not None:
            query = query.where(account_snapshots.c.launch_id == launch_id)
        async with self.sessions() as session:
            return list((await session.execute(query)).all())

    async def _latest_scores(self) -> dict[UUID, Any]:
        async with self.sessions() as session:
            rows = await session.execute(select(scores).order_by(scores.c.scored_at))
            return {row.launch_id: row for row in rows}

    def _row(
        self,
        record: LaunchRecord,
        score: Any,
        finality: str | None,
        now: datetime,
    ) -> dict[str, Any]:
        born = record.created_at or record.first_detected_at
        price = record.price
        ratio = Fraction(price.quote_raw, price.base_raw) if price is not None else None
        quote = price.quote_mint if price is not None else record.quote_mint
        fdv_raw = ratio * record.supply_raw if ratio is not None and record.supply_raw else None
        per_token = (
            ratio * 10**record.decimals / 10**SOL_DECIMALS
            if ratio is not None and record.decimals is not None and quote == WRAPPED_SOL_MINT
            else None
        )
        values = {
            "mint": record.mint,
            "created_at": record.created_at,
            "price": price,
            "price_sol_per_token": per_token,
            "liquidity": record.liquidity_quote_raw,
            "supply": record.supply_raw,
            "decimals": record.decimals,
            "fdv": fdv_raw,
            "creator": record.creator,
        }
        unknown = sorted(name for name, value in values.items() if value is None)
        dimensions = list(score.dimensions) if score is not None else []
        return {
            "id": str(record.id),
            "is_fixture": record.is_fixture,
            "source": record.source.value,
            "mint": record.mint,
            "curve_account": record.curve_account,
            "name": record.name,
            "symbol": record.symbol,
            "phase": record.phase.value,
            "discovered_at": record.first_detected_at.isoformat(),
            "created_at": record.created_at.isoformat() if record.created_at else None,
            "created_at_basis": record.created_at_basis.value if record.created_at_basis else None,
            "age_seconds": max(0, int((now - born).total_seconds())),
            "age_basis": "CREATED_AT" if record.created_at else "FIRST_DETECTED_AT",
            "detection_latency_ms": record.detection_latency_ms,
            "price": None
            if price is None or ratio is None
            else {
                "quote_raw": str(price.quote_raw),
                "base_raw": str(price.base_raw),
                "quote_mint": price.quote_mint,
                "quote_per_base_unit": _decimal(ratio, 18),
                "sol_per_token": _decimal(per_token, 12) if per_token is not None else None,
            },
            "liquidity": None
            if record.liquidity_quote_raw is None
            else {
                "quote_raw": str(record.liquidity_quote_raw),
                "sol": _sol(record.liquidity_quote_raw, quote),
            },
            "fdv": None
            if fdv_raw is None
            else {
                "quote_raw": _decimal(fdv_raw, 0),
                "sol": _decimal(fdv_raw / 10**SOL_DECIMALS, SOL_DECIMALS)
                if quote == WRAPPED_SOL_MINT
                else None,
                "basis": "price x total supply; no USD conversion",
            },
            "score": None
            if score is None
            else {
                "scored_at": _iso(score.scored_at),
                "total": score.total,
                "priority": score.priority,
                "coverage": str(score.coverage),
                "dimensions": dimensions,
                "freshness_seconds": max(0, int((now - record.latest_evidence_at).total_seconds())),
                "evidence_quality": score.evidence_quality,
                "quality_reasons": list(score.quality_reasons or []),
                "unknown_reasons": dict(score.unknown_reasons or {}),
            },
            "evidence_quality": score.evidence_quality if score is not None else "UNSCORED",
            "dimension_completeness": dimension_completeness(score),
            "finality": finality or "UNCHECKED",
            "discovery_basis": "PROVIDER_CLAIM"
            if "PROVIDER_CLAIM_PUMPPORTAL" in record.flags
            else "ON_CHAIN_EVENT",
            # Accounts read is not enough when the claimed signature itself
            # was dropped or failed on chain.
            "verified_on_chain": "UNVERIFIED_ON_CHAIN" not in record.flags
            and finality not in {"DROPPED", "FAILED"},
            "flags": list(record.flags),
            "missing_at_detection": list(record.missing_at_detection),
            "unknown_fields": unknown,
            "safety": SAFETY,
        }

    async def launches(
        self,
        *,
        now: datetime,
        sort: str = "age",
        phase: str | None = None,
        quality: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        if sort not in SORTS:
            raise ValueError("sort must be age or score")
        latest = await self._latest_scores()
        finality = await self.state.finality_by_launch()
        rows = [
            self._row(record, latest.get(record.id), finality.get(record.id), now)
            for record in await self.store.launches()
        ]
        if phase is not None:
            rows = [row for row in rows if row["phase"] == phase]
        if quality is not None:
            rows = [row for row in rows if row["evidence_quality"] == quality]
        if sort == "age":
            rows.sort(key=lambda row: (row["age_seconds"], row["id"]))
        else:
            rows.sort(
                key=lambda row: (
                    row["score"] is None or row["score"]["total"] is None,
                    -(row["score"]["total"] or 0) if row["score"] else 0,
                    row["age_seconds"],
                )
            )
        return {
            "now": now.isoformat(),
            "total": len(rows),
            "items": rows[offset : offset + limit],
            "sort": sort,
        }

    async def launch(self, launch_id: UUID, *, now: datetime) -> dict[str, Any] | None:
        records = {record.id: record for record in await self.store.launches()}
        record = records.get(launch_id)
        if record is None:
            return None
        finality = await self.state.finality_by_launch()
        async with self.sessions() as session:
            history = (
                await session.execute(
                    select(scores)
                    .where(scores.c.launch_id == launch_id)
                    .order_by(scores.c.scored_at)
                )
            ).all()
            windows = (
                await session.execute(
                    select(outcome_windows)
                    .where(outcome_windows.c.launch_id == launch_id)
                    .order_by(outcome_windows.c.window_seconds)
                )
            ).all()
        row = self._row(record, history[-1] if history else None, finality.get(launch_id), now)
        trades = await self.store.trades(launch_id)
        row["timeline"] = [
            {
                "scored_at": _iso(item.scored_at),
                "total": item.total,
                "priority": item.priority,
                "coverage": str(item.coverage),
                "evidence_quality": item.evidence_quality,
                "bands": {part["dimension"]: part["band"] for part in item.dimensions},
            }
            for item in history
        ]
        running = await self._observer_running(now)
        row["outcomes"] = [
            {
                "window_seconds": item.window_seconds,
                "due_at": _iso(item.due_at),
                "stored_status": item.status,
                **displayed_status(
                    item.status, _aware(item.due_at) or now, now=now, observer_running=running
                ),
                "measured_at": _iso(item.measured_at),
                "measurement": item.measurement,
            }
            for item in windows
        ]
        row["enrichment"] = self._enrichment(await self._snapshots(launch_id))
        row["outcome_note"] = NOT_REALISABLE
        row["trades"] = {
            "count": len(trades),
            "recent": [
                {
                    "signature": trade.evidence.signature,
                    "slot": trade.evidence.slot,
                    "side": trade.side.value,
                    "trader": trade.trader,
                    "base_raw": str(trade.base_raw),
                    "quote_raw": str(trade.quote_raw) if trade.quote_raw is not None else None,
                    "occurred_at": trade.occurred_at.isoformat() if trade.occurred_at else None,
                }
                for trade in trades[-50:][::-1]
            ],
        }
        row["evidence"] = {
            "first_signature": record.first_signature,
            "latest_slot": None if "SLOT_UNKNOWN" in record.flags else record.latest_slot,
            "latest_evidence_at": record.latest_evidence_at.isoformat(),
            "latest_evidence_basis": record.latest_evidence_basis.value,
            "creator": record.creator,
            "token_program": record.token_program,
            "quote_mint": record.quote_mint,
            "uri": record.uri,
        }
        return row

    def _enrichment(self, snapshots: Sequence[Any]) -> dict[str, Any]:
        """The latest account read per kind, as stored facts (or why there are none)."""
        if not self.has_v2:
            return {"available": False, "reason": f"SCHEMA_V{self.schema_version}"}
        latest: dict[str, Any] = {}
        for item in snapshots:
            latest[item.kind] = item
        return {
            "available": True,
            "reads": len(snapshots),
            "latest": {
                kind: {
                    "status": item.status,
                    "purpose": item.purpose,
                    "slot": item.slot,
                    "read_at": _iso(item.read_at),
                    "provider": item.provider,
                    "sampled": item.sampled,
                    "facts": item.facts,
                }
                for kind, item in sorted(latest.items())
            },
        }

    async def _providers(self, now: datetime, discovery: str | None) -> dict[str, Any]:
        if not self.has_v2:
            return {"available": False, "reason": f"SCHEMA_V{self.schema_version}"}
        rows = await ledger_rows(self.sessions)
        async with self.sessions() as session:
            claims = (
                await session.execute(select(provider_claims.c.kind, provider_claims.c.received_at))
            ).all()
            snapshots = (
                await session.execute(select(account_snapshots.c.kind, account_snapshots.c.status))
            ).all()
        recent = [
            c for c in claims if (now - (_aware(c.received_at) or now)).total_seconds() <= 3600
        ]
        return {
            "available": True,
            "discovery": {
                # The provider the latest run discovered with; a Stage 02 run
                # (LIVE01) discovered through Helius logsSubscribe, not PumpPortal.
                "provider": discovery,
                "methods": ["subscribeNewToken", "subscribeMigration"]
                if discovery == "PUMPPORTAL_FREE"
                else [],
                "stated_commitment": "processed" if discovery == "PUMPPORTAL_FREE" else None,
                "claims_total": len(claims),
                "claims_last_hour": len(recent),
                "by_kind": dict(Counter(c.kind for c in claims)),
                "note": "Provider claims; verified on chain only where enrichment read them.",
            },
            "enrichment": {
                "provider": "HELIUS_FREE",
                "reads_total": len(snapshots),
                "by_kind_status": {
                    f"{kind}:{status}": count
                    for (kind, status), count in sorted(
                        Counter((s.kind, s.status) for s in snapshots).items()
                    )
                },
            },
            "budgets": rows,
        }

    async def status(self, *, now: datetime) -> dict[str, Any]:
        runs = await self.state.runs(limit=20)
        run = runs[0] if runs else None
        records: Sequence[LaunchRecord] = await self.store.launches()
        minute = [r for r in records if (now - r.first_detected_at).total_seconds() <= 60]
        hour = [r for r in records if (now - r.first_detected_at).total_seconds() <= 3600]
        latencies = sorted(
            r.detection_latency_ms for r in hour if r.detection_latency_ms is not None
        )
        async with self.sessions() as session:
            windows = (
                await session.execute(
                    select(
                        outcome_windows.c.window_seconds,
                        outcome_windows.c.status,
                        outcome_windows.c.due_at,
                    )
                )
            ).all()
        running = await self._observer_running(now)
        outcome_counts: dict[str, Counter[str]] = {}
        derived = 0
        for window_seconds, stored, due_at in windows:
            shown = displayed_status(
                stored, _aware(due_at) or now, now=now, observer_running=running
            )
            derived += bool(shown["derived"])
            outcome_counts.setdefault(str(window_seconds), Counter())[str(shown["status"])] += 1
        latest_scores = await self._latest_scores()
        completeness = Counter(
            dimension_completeness(latest_scores.get(r.id))["known_count"] for r in records
        )
        stats = run.stats if run is not None else {}
        budget = stats.get("budget", {})
        limits = stats.get("limits", {})
        if not budget and "helius_guard" in stats:
            # A cost-optimised run: RPC counters are Helius', WS counters PumpPortal's.
            from src.solana.live.combined import HELIUS_RUN_GUARD, PUMPPORTAL_RUN_GUARD

            discovery = stats.get("discovery_guard", {})
            budget = {
                **stats["helius_guard"],
                **{name: discovery.get(name) for name in ("ws_messages", "ws_bytes", "reconnects")},
            }
            limits = {
                **HELIUS_RUN_GUARD.model_dump(mode="json"),
                "max_ws_messages": PUMPPORTAL_RUN_GUARD.max_ws_messages,
                "max_ws_bytes": PUMPPORTAL_RUN_GUARD.max_ws_bytes,
                "max_reconnects": PUMPPORTAL_RUN_GUARD.max_reconnects,
            }
        return {
            "now": now.isoformat(),
            "connection": connection(run, now),
            "run": None
            if run is None
            else {
                "run_id": str(run.run_id),
                "mode": run.mode,
                "is_fixture": run.is_fixture,
                "provider_host": run.provider_host,
                "program_id": run.program_id,
                "commitment": run.commitment,
                "started_at": run.started_at.isoformat(),
                "heartbeat_at": run.heartbeat_at.isoformat(),
                "stopped_at": run.stopped_at.isoformat() if run.stopped_at else None,
                "stop_reason": run.stop_reason,
                "ws_state": run.ws_state,
                "duration_seconds": stats.get("duration_seconds"),
            },
            "budget": {
                "rpc_requests": budget.get("rpc_requests"),
                "max_rpc_requests": limits.get("max_rpc_requests"),
                "http_attempts": budget.get("http_attempts"),
                "max_http_attempts": limits.get("max_http_attempts"),
                "retries": budget.get("retries"),
                "rate_limited": budget.get("rate_limited"),
                "ws_messages": budget.get("ws_messages"),
                "max_ws_messages": limits.get("max_ws_messages"),
                "ws_bytes": budget.get("ws_bytes"),
                "max_ws_bytes": limits.get("max_ws_bytes"),
                "reconnects": budget.get("reconnects"),
                "max_reconnects": limits.get("max_reconnects"),
                "rpc_by_method": budget.get("rpc_by_method", {}),
                "exhausted": stats.get("budget_exhausted"),
            },
            "provider_errors": {
                **budget.get("provider_errors", {}),
                **{
                    f"payload:{name}": value
                    for name, value in {
                        "payload_errors": stats.get("ingest", {}).get("payload_errors", 0),
                    }.items()
                    if value
                },
            },
            "ingest": stats.get("ingest", {}),
            "ws_events": stats.get("ws_events", {}),
            "backfill": stats.get("backfill", []),
            "finality": stats.get("finality", [])[-1:],
            "discovery": {
                "launches_total": len(records),
                "per_minute": len(minute),
                "per_hour": len(hour),
                "latency_ms": {
                    "measured": len(latencies),
                    "unknown": len(hour) - len(latencies),
                    "median": nearest_rank(latencies, 50),
                    "p90": nearest_rank(latencies, 90),
                    "window": "launches detected in the last hour",
                },
                "phases": dict(Counter(r.phase.value for r in records)),
                "sources": dict(Counter(r.source.value for r in records)),
                "fixture_launches": sum(r.is_fixture for r in records),
            },
            "outcomes": {
                key: dict(value)
                for key, value in sorted(outcome_counts.items(), key=lambda i: int(i[0]))
            },
            "outcomes_derived": derived,
            "outcome_note": NOT_REALISABLE,
            "schema_version": self.schema_version,
            "data_origin": data_origin(
                [item.mode for item in runs], [item.is_fixture for item in runs]
            ),
            "finality_counts": await self.state.finality_counts(),
            "score_completeness": {
                "launches_by_known_dimensions": {
                    str(key): completeness.get(key, 0) for key in range(len(Dimension) + 1)
                },
                "unscored": sum(1 for r in records if r.id not in latest_scores),
                "note": "Unknown dimensions stay unknown; no total is filled in.",
            },
            "providers": await self._providers(
                now,
                stats.get("discovery_provider")
                or (f"LOGS_SUBSCRIBE {run.provider_host}" if run is not None else None),
            ),
            "discovery_run": {
                "discovery_provider": stats.get("discovery_provider"),
                "enrichment_provider": stats.get("enrichment_provider"),
                "claims": stats.get("claims"),
                "gaps": stats.get("gaps", []),
                "helius_paused": stats.get("helius_paused"),
                "enrichment": stats.get("enrichment", [])[-1:],
                "coverage_note": stats.get("coverage_note"),
            },
            "runs": [
                {
                    "run_id": str(item.run_id),
                    "mode": item.mode,
                    "started_at": item.started_at.isoformat(),
                    "stopped_at": item.stopped_at.isoformat() if item.stopped_at else None,
                    "stop_reason": item.stop_reason,
                }
                for item in runs
            ],
            "safety": SAFETY,
        }


__all__ = [
    "QUALITIES",
    "SAFETY",
    "SORTS",
    "Views",
    "connection",
    "data_origin",
    "dimension_completeness",
]
