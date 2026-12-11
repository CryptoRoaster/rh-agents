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

Data quality (`src.solana.quality`) is derived here from the stored curve
reads at read time, so a schema-v2 recording (LIVE02) shows launch mode,
real and virtual reserves, price and liquidity quality and outcome
comparability without being migrated. The price is the curve's computed
price; only real reserves are shown as liquidity; rankings list comparable
windows only and raw observations stay separately visible with their
exclusion reasons. Token names, symbols and URIs are untrusted provider text:
returned as plain strings, never as markup or a followed link.

Every response names its data origin: FIXTURE (recorded fixtures), LIVE
(a live observer wrote it), OFFLINE_REPLAY (recorded live data replayed
offline), or MIXED/NONE.
"""

from collections import Counter
from collections.abc import Callable, Sequence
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
from src.solana.intelligence.timesources import time_sources
from src.solana.live.ledger import ledger_rows
from src.solana.live.quality_store import curve_samples, window_from_row
from src.solana.live.state import ObserverState, RunRecord
from src.solana.metrics import nearest_rank
from src.solana.outcomes import NOT_REALISABLE, CurveSample, displayed_status
from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.quality import (
    EXECUTABLE_PRICE,
    RULES_VERSION,
    LaunchMode,
    LaunchQuality,
    LiquidityQuality,
    OutcomeQuality,
    PriceQuality,
    assess_launch,
    assess_outcome,
    outcome_statistics,
    ranking,
    summarise_launches,
)
from src.solana.scoring import Dimension

HEARTBEAT_STALE_SECONDS: Final = 20
CLAIMS_SCHEMA: Final = 2
DIAGNOSTICS_SCHEMA: Final = 3
MODES: Final = frozenset(mode.value for mode in LaunchMode)
PRICE_QUALITIES: Final = frozenset(quality.value for quality in PriceQuality)
# PumpPortal refusal classes (fixed keys of `pumpportal.parse_message`).
REJECTION_CLASSES: Final = (
    "curve_not_derived_from_mint",
    "new_token_without_bonding_curve",
    "foreign_pool",
    "pool_invalid",
    "claim_without_signature_or_mint",
    "unexpected_tx_type",
    "unknown_message",
    "provider_error_message",
    "frame_not_json",
    "frame_not_object",
    "frame_too_large",
)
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


def _no_quality(schema_version: int) -> dict[str, Any]:
    reason = "SCHEMA_V1_NO_ACCOUNT_READS" if schema_version < CLAIMS_SCHEMA else "NOT_ASSESSED"
    return {
        "rules_version": RULES_VERSION,
        "launch_mode": LaunchMode.UNKNOWN.value,
        "mode_basis": reason,
        "price_quality": PriceQuality.UNKNOWN.value,
        "liquidity_quality": LiquidityQuality.UNKNOWN.value,
        "price_reasons": [reason],
        "liquidity_reasons": [reason],
        "reserves": None,
        "executable_price": EXECUTABLE_PRICE,
    }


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
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        schema_version: int = DIAGNOSTICS_SCHEMA,
    ) -> None:
        self.sessions = sessions
        self.schema_version = schema_version
        self.store = SqlLaunchStore(sessions)
        self.state = ObserverState(sessions)

    @property
    def has_v2(self) -> bool:
        return self.schema_version >= CLAIMS_SCHEMA

    @property
    def has_v3(self) -> bool:
        return self.schema_version >= DIAGNOSTICS_SCHEMA

    async def _samples(self, launch_ids: Sequence[UUID] | None) -> dict[UUID, list[CurveSample]]:
        if not self.has_v2:
            return {}
        grouped, _ = await curve_samples(self.sessions, launch_ids)
        return grouped

    async def _qualities(
        self, records: Sequence[LaunchRecord], now: datetime, *, single: bool = False
    ) -> tuple[dict[UUID, LaunchQuality], dict[UUID, list[CurveSample]]]:
        if not self.has_v2:  # no account reads were recorded: nothing to assess
            return {}, {}
        # One launch (the detail view) reads only its own snapshots; a listing
        # reads the decoded curve reads once per request.
        grouped = await self._samples([record.id for record in records] if single else None)
        return (
            {
                record.id: assess_launch(record.id, grouped.get(record.id, []), now=now)
                for record in records
            },
            grouped,
        )

    async def _outcome_qualities(
        self,
        records: dict[UUID, LaunchRecord],
        qualities: dict[UUID, LaunchQuality],
        grouped: dict[UUID, list[CurveSample]],
        launch_id: UUID | None = None,
    ) -> list[OutcomeQuality]:
        if not qualities:
            return []
        query = select(outcome_windows)
        if launch_id is not None:
            query = query.where(outcome_windows.c.launch_id == launch_id)
        async with self.sessions() as session:
            rows = (await session.execute(query)).all()
        found: list[OutcomeQuality] = []
        for row in rows:
            record = records.get(row.launch_id)
            if record is None or record.id not in qualities:  # pragma: no cover - FK
                continue
            found.append(
                assess_outcome(
                    window_from_row(row),
                    record,
                    grouped.get(record.id, []),
                    qualities[record.id],
                )
            )
        return found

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
        quality: LaunchQuality | None = None,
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
        assessed = quality.as_json() if quality is not None else _no_quality(self.schema_version)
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
                "basis": "CURVE_COMPUTED (virtual quote / virtual token reserves)",
                "quality": assessed["price_quality"],
                "executable": EXECUTABLE_PRICE["status"],
            },
            "liquidity": None
            if record.liquidity_quote_raw is None
            else {
                "quote_raw": str(record.liquidity_quote_raw),
                "sol": _sol(record.liquidity_quote_raw, quote),
                "basis": "REAL_QUOTE_RESERVES (never virtual reserves)",
                "quality": assessed["liquidity_quality"],
            },
            "launch_mode": assessed["launch_mode"],
            "price_quality": assessed["price_quality"],
            "liquidity_quality": assessed["liquidity_quality"],
            "data_quality": assessed,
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
            "time_sources": time_sources(record),
            "safety": SAFETY,
        }

    async def launches(
        self,
        *,
        now: datetime,
        sort: str = "age",
        phase: str | None = None,
        quality: str | None = None,
        mode: str | None = None,
        price_quality: str | None = None,
        limit: int = 100,
        offset: int = 0,
        launch_ids: set[UUID] | None = None,
        search: str | None = None,
        annotate: Callable[[LaunchRecord], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """`launch_ids` limits the listing to one run's launches (see
        `src.solana.intelligence.runs`); `search` matches symbol, name or mint
        (case-insensitive, plain text); `annotate` adds per-launch fields."""
        if sort not in SORTS:
            raise ValueError("sort must be age or score")
        if mode is not None and mode not in MODES:
            raise ValueError("mode must be STANDARD, MAYHEM or UNKNOWN")
        if price_quality is not None and price_quality not in PRICE_QUALITIES:
            raise ValueError("unknown price quality")
        latest = await self._latest_scores()
        finality = await self.state.finality_by_launch()
        records = await self.store.launches()
        if launch_ids is not None:
            records = [record for record in records if record.id in launch_ids]
        if search:
            needle = search.casefold()
            records = [
                record
                for record in records
                if any(
                    needle in (value or "").casefold()
                    for value in (record.symbol, record.name, record.mint)
                )
            ]
        qualities, _ = await self._qualities(records, now)
        rows = [
            {
                **self._row(
                    record,
                    latest.get(record.id),
                    finality.get(record.id),
                    now,
                    qualities.get(record.id),
                ),
                **(annotate(record) if annotate is not None else {}),
            }
            for record in records
        ]
        if phase is not None:
            rows = [row for row in rows if row["phase"] == phase]
        if quality is not None:
            rows = [row for row in rows if row["evidence_quality"] == quality]
        if mode is not None:
            rows = [row for row in rows if row["launch_mode"] == mode]
        if price_quality is not None:
            rows = [row for row in rows if row["price_quality"] == price_quality]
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
        qualities, grouped = await self._qualities([record], now, single=True)
        row = self._row(
            record,
            history[-1] if history else None,
            finality.get(launch_id),
            now,
            qualities.get(launch_id),
        )
        window_quality = {
            item.window_seconds: item.as_json()
            for item in await self._outcome_qualities(
                {launch_id: record}, qualities, grouped, launch_id
            )
        }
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
                "quality": window_quality.get(item.window_seconds),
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

    async def _assess_all(
        self, now: datetime
    ) -> tuple[Sequence[LaunchRecord], dict[UUID, LaunchQuality], list[OutcomeQuality]]:
        records = await self.store.launches()
        qualities, grouped = await self._qualities(records, now)
        items = await self._outcome_qualities(
            {record.id: record for record in records}, qualities, grouped
        )
        return records, qualities, items

    async def outcomes(
        self,
        *,
        now: datetime,
        window_seconds: int,
        limit: int = 50,
        launch_ids: set[UUID] | None = None,
    ) -> dict[str, Any]:
        """Comparable windows ranked apart from every raw measured observation.

        ``launch_ids`` limits ranking, raw observations and statistics to one
        run's launches; ``None`` keeps every launch.
        """
        records, _, items = await self._assess_all(now)
        if launch_ids is not None:
            records = [record for record in records if record.id in launch_ids]
            items = [item for item in items if item.launch_id in launch_ids]
        by_id = {record.id: record for record in records}

        def label(item: OutcomeQuality) -> dict[str, Any]:
            record = by_id[item.launch_id]
            return {
                "launch_id": str(item.launch_id),
                "mint": record.mint,
                "symbol": record.symbol,
                **item.as_json(),
            }

        ranked = ranking(items, window_seconds, limit=limit)
        raw = [
            label(item)
            for item in sorted(items, key=lambda item: str(item.launch_id))
            if item.window_seconds == window_seconds and item.status == "MEASURED"
        ]
        stats = outcome_statistics(item for item in items if item.window_seconds == window_seconds)
        return {
            "now": now.isoformat(),
            "window_seconds": window_seconds,
            "ranking": [
                {
                    **entry,
                    "mint": by_id[UUID(entry["launch_id"])].mint,
                    "symbol": by_id[UUID(entry["launch_id"])].symbol,
                }
                for entry in ranked
            ],
            "ranking_basis": "STANDARD launches with sufficient price evidence only",
            "raw_observations": raw[:limit],
            "raw_total": len(raw),
            "statistics": stats.get(str(window_seconds)),
            "note": NOT_REALISABLE,
        }

    async def _rejections(self, stats: dict[str, Any]) -> dict[str, Any]:
        events = stats.get("ws_events", {}) or {}
        counts = {name: int(events.get(name, 0)) for name in REJECTION_CLASSES}
        result: dict[str, Any] = {
            "by_class": counts,
            "total": sum(counts.values()),
            "pda_check": "UNCHANGED: a curve not derived from its mint is refused",
        }
        if self.has_v3:
            from src.solana.live.diagnostics_store import stored

            found = await stored(self.sessions)
            result["samples"] = {
                "available": True,
                "by_class": found["samples_by_class"],
                "latest": found["samples"][-10:],
                "bounds": (stats.get("diagnostic_samples") or {}).get("bounds"),
            }
            result["provider_schema_findings"] = found["findings"]
        else:
            result["samples"] = {
                "available": False,
                "reason": f"SCHEMA_V{self.schema_version}: no frames were sampled",
            }
        if result["total"] and not (result["samples"].get("by_class") or {}):
            result["causes"] = "UNKNOWN: no sample of the refused frames was recorded"
        return result

    async def status(self, *, now: datetime) -> dict[str, Any]:
        runs = await self.state.runs(limit=20)
        run = runs[0] if runs else None
        records, qualities, outcome_items = await self._assess_all(now)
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
            "data_quality": {
                "rules_version": RULES_VERSION,
                "available": self.has_v2,
                "launches": summarise_launches(qualities.values()),
                "outcomes": outcome_statistics(outcome_items),
                "note": "Mode from the bonding-curve account; price quality from the reserve "
                "identities; only real reserves are liquidity. " + NOT_REALISABLE,
            },
            "rejected_events": await self._rejections(stats),
            "provider_schema": stats.get("provider_schema"),
            "window": stats.get("window"),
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
