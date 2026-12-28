"""The incremental analytics run: local computation over the wallet memory, no provider.

One run:

1. finds what changed since the last run (the watermark: newest import time
   of a trade and fetch time of a transaction) and marks those wallets stale,
   together with every wallet that traded a mint with new trades (its market
   context changed); a new rules version marks every wallet stale;
2. refreshes the relation hints when trades changed (at most every
   `RELATIONS_EVERY`), and marks members of new hints stale;
3. computes stale wallets in bounded batches (`batch_size`, `max_wallets`,
   `time_budget_seconds`), the CPU work off the event loop; a failing wallet
   gets its error recorded and does not stop the run;
4. applies the multiple-testing control over every wallet's p-value and
   re-derives the levels of wallets whose significance changed;
5. takes the day's ranking snapshot once a complete pass is done, and
   evaluates every snapshot horizon that has passed;
6. writes the day's figures for the dashboard's time series.

Every step commits its own transaction; an interrupted run leaves the stale
marks, so the next run continues where it stopped. Rows are keyed by address
(upsert), so a repeated run adds no duplicate.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import sql as t
from src.solana.wallets.analytics import behaviour as bh
from src.solana.wallets.analytics import metrics as mx
from src.solana.wallets.analytics import ranking as rk
from src.solana.wallets.analytics import relations as rel
from src.solana.wallets.analytics import replication as rp
from src.solana.wallets.analytics import validation as vd
from src.solana.wallets.analytics.market import build_markets
from src.solana.wallets.performance import books_summary, wallet_books
from src.solana.wallets.persistence import schema_version

SCHEMA: Final = 10
CHAIN: Final = "solana"
COMPONENTS: Final = {
    "metrics": mx.RULES_VERSION,
    "behaviour": bh.RULES_VERSION,
    "replication": rp.RULES_VERSION,
    "relations": rel.RULES_VERSION,
    "ranking": rk.RULES_VERSION,
    "validation": vd.RULES_VERSION,
}
# One short version over every component: a new component version marks every wallet stale.
RULES: Final = (
    "wi-analytics-1:"
    + hashlib.sha256(json.dumps(COMPONENTS, sort_keys=True).encode()).hexdigest()[:12]
)
BATCH_SIZE: Final = 100
MAX_WALLETS: Final = 1500
TIME_BUDGET_SECONDS: Final = 120.0
MAX_MINT_TRADES: Final = 50_000
MAX_RELATION_TRADES: Final = 2_000_000
RELATIONS_EVERY: Final = timedelta(hours=1)
DETAIL_POSITIONS: Final = 100
HISTORY_STATES: Final = frozenset(rk.WATCH_STATES) - {"NEW", "INSUFFICIENT_DATA"}
_COLUMNS: Final = (
    t.trades.c.signature,
    t.trades.c.event_index,
    t.trades.c.slot,
    t.trades.c.event_time,
    t.trades.c.wallet,
    t.trades.c.mint,
    t.trades.c.side,
    t.trades.c.quote_mint,
    t.trades.c.quote_amount,
    t.trades.c.token_amount,
    t.trades.c.fee,
    t.trades.c.fee_bps,
    t.trades.c.creator_fee,
    t.trades.c.creator_fee_bps,
    t.trades.c.virtual_quote_reserves,
    t.trades.c.virtual_token_reserves,
    t.trades.c.real_quote_reserves,
    t.trades.c.real_token_reserves,
    t.trades.c.curve_kind,
    t.trades.c.source_key,
    t.trades.c.known_at,
)


class AnalyticsRefused(RuntimeError):
    """The wallet memory cannot be analysed (schema too old)."""


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _json(value: Any) -> Any:
    """JSON-safe copy (datetimes, decimals)."""
    return json.loads(json.dumps(value, default=_default))


def _default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(type(value).__name__)


@dataclass
class RunReport:
    run_id: str
    started_at: datetime
    trigger: str
    marked_stale: int = 0
    computed: int = 0
    failed: int = 0
    remaining_stale: int = 0
    relations: dict[str, Any] = field(default_factory=dict)
    snapshot: str | None = None
    validations: list[dict[str, Any]] = field(default_factory=list)
    seconds: float = 0.0
    stop: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "started_at": self.started_at.isoformat(),
            "trigger": self.trigger,
            "marked_stale": self.marked_stale,
            "computed": self.computed,
            "failed": self.failed,
            "remaining_stale": self.remaining_stale,
            "relations": self.relations,
            "snapshot": self.snapshot,
            "validations": self.validations,
            "seconds": round(self.seconds, 2),
            "stop": self.stop,
            "rules": RULES,
            "components": COMPONENTS,
        }


# --------------------------------------------------------------------------- state


async def _state(session: AsyncSession, key: str) -> Any:
    row = (
        await session.execute(
            select(t.analytics_state.c.value).where(t.analytics_state.c.key == key)
        )
    ).first()
    return row[0] if row else None


async def _set_state(session: AsyncSession, key: str, value: Any, now: datetime) -> None:
    await session.execute(delete(t.analytics_state).where(t.analytics_state.c.key == key))
    await session.execute(
        insert(t.analytics_state).values(key=key, value=_json(value), updated_at=now)
    )


set_state = _set_state


# --------------------------------------------------------------------------- stale marks


async def _mark_stale(session: AsyncSession, now: datetime, fixture: bool) -> int:
    """Insert rows for unseen traders and mark changed wallets stale; returns marks."""
    wa = t.wallet_analytics
    mark = await _state(session, "watermark") or {}
    newest_trade = (await session.execute(select(func.max(t.trades.c.imported_at)))).scalar()
    newest_tx = (await session.execute(select(func.max(t.trade_tx.c.fetched_at)))).scalar()
    marked = 0
    # traders not yet in the table (signing keys only: PDAs are not wallets)
    missing = select(t.wallet_activity.c.address, t.wallet_activity.c.first_known_at).where(
        t.wallet_activity.c.chain == CHAIN,
        t.wallet_activity.c.address_kind == "SIGNING_KEY",
        t.wallet_activity.c.is_fixture.is_(fixture),
        ~select(wa.c.address)
        .where(wa.c.chain == CHAIN, wa.c.address == t.wallet_activity.c.address)
        .exists(),
    )
    new_rows = [
        {
            "chain": CHAIN,
            "address": row.address,
            "rules_version": RULES,
            "input_digest": "",
            "stale": True,
            "trades": 0,
            "mints": 0,
            "positions_closed": 0,
            "positions_open": 0,
            "closed_mints": 0,
            "significant": False,
            "qualified": False,
            "fifo_sufficient": False,
            "watch_state": "NEW",
            "watch_reason": "NOT_YET_ANALYSED",
            "first_known_at": row.first_known_at,
            "profiles": [],
            "relation_kinds": [],
            "is_fixture": fixture,
        }
        for row in (await session.execute(missing)).all()
    ]
    for start in range(0, len(new_rows), 500):
        await session.execute(insert(wa), new_rows[start : start + 500])
    marked += len(new_rows)
    if mark.get("rules") != RULES:
        result = await session.execute(
            update(wa).where(wa.c.chain == CHAIN, wa.c.stale.is_(False)).values(stale=True)
        )
        marked += int(getattr(result, "rowcount", 0) or 0)
    else:
        since_trade = _parse(mark.get("trade"))
        since_tx = _parse(mark.get("tx"))
        changed_wallets = select(t.trades.c.wallet).where(t.trades.c.imported_at > since_trade)
        changed_tx = select(t.trade_tx.c.wallet).where(t.trade_tx.c.fetched_at > since_tx)
        changed_mints = select(t.trades.c.mint).where(t.trades.c.imported_at > since_trade)
        context = select(t.trades.c.wallet).where(t.trades.c.mint.in_(changed_mints))
        result = await session.execute(
            update(wa)
            .where(
                wa.c.chain == CHAIN,
                wa.c.stale.is_(False),
                or_(
                    wa.c.address.in_(changed_wallets),
                    wa.c.address.in_(changed_tx),
                    wa.c.address.in_(context),
                ),
            )
            .values(stale=True)
        )
        marked += int(getattr(result, "rowcount", 0) or 0)
    await _set_state(
        session,
        "watermark",
        {
            "trade": (_utc(newest_trade) or datetime(1970, 1, 1, tzinfo=UTC)).isoformat(),
            "tx": (_utc(newest_tx) or datetime(1970, 1, 1, tzinfo=UTC)).isoformat(),
            "rules": RULES,
        },
        now,
    )
    return marked


def _parse(value: Any) -> datetime:
    if not value:
        return datetime(1970, 1, 1, tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- loading


async def _launches(session: AsyncSession, mints: Sequence[str]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    dm = t.discovery_markets
    for start in range(0, len(mints), 1000):
        part = list(mints[start : start + 1000])
        rows = (
            await session.execute(
                select(dm.c.mint, dm.c.first_seen_at, dm.c.creator, dm.c.source).where(
                    dm.c.chain == CHAIN, dm.c.mint.in_(part)
                )
            )
        ).all()
        for row in rows:
            # a creation message gives the launch time; a market found from trades does not
            launched = row.first_seen_at if str(row.source).endswith("NEW_TOKEN") else None
            found[row.mint] = {
                "launched_at": _utc(launched),
                "basis": f"{row.source}:first_seen_at" if launched else None,
                "creator": row.creator,
            }
    return found


async def _markets(
    session: AsyncSession, mints: Sequence[str]
) -> tuple[list[Mapping[Any, Any]], frozenset[str]]:
    rows: list[Mapping[Any, Any]] = []
    truncated: set[str] = set()
    for start in range(0, len(mints), 200):
        part = list(mints[start : start + 200])
        counts: dict[str, int] = {
            str(mint): int(n)
            for mint, n in (
                await session.execute(
                    select(t.trades.c.mint, func.count())
                    .where(t.trades.c.chain == CHAIN, t.trades.c.mint.in_(part))
                    .group_by(t.trades.c.mint)
                )
            ).all()
        }
        small = [m for m in part if counts.get(m, 0) <= MAX_MINT_TRADES]
        truncated |= {m for m in part if counts.get(m, 0) > MAX_MINT_TRADES}
        if small:
            found = await session.execute(
                select(*_COLUMNS).where(t.trades.c.chain == CHAIN, t.trades.c.mint.in_(small))
            )
            rows.extend(row._mapping for row in found.all())
        for mint in part:
            if mint in truncated:  # the newest trades only, named as truncated
                found = await session.execute(
                    select(*_COLUMNS)
                    .where(t.trades.c.chain == CHAIN, t.trades.c.mint == mint)
                    .order_by(t.trades.c.slot.desc())
                    .limit(MAX_MINT_TRADES)
                )
                rows.extend(row._mapping for row in found.all())
    return rows, frozenset(truncated)


async def _assumptions(session: AsyncSession) -> rp.Assumptions:
    tx = t.trade_tx
    rows = (
        await session.execute(
            select(tx.c.network_fee, tx.c.success, tx.c.wallet_paid_fee)
            .where(tx.c.chain == CHAIN)
            .limit(200_000)
        )
    ).all()
    fees = sorted(int(r.network_fee) for r in rows if r.wallet_paid_fee and r.success)
    failed = sum(1 for r in rows if not r.success)
    if not fees:
        return rp.Assumptions()
    return rp.Assumptions(
        network_fee_lamports=fees[len(fees) // 2],
        network_fee_basis=f"median network fee of {len(fees)} fetched transactions (ESTIMATED)",
        failure_rate=round(failed / len(rows), 4) if rows else 0.0,
        failure_basis=f"{failed} of {len(rows)} fetched transactions failed (ESTIMATED)",
    )


# --------------------------------------------------------------------------- compute


def compute_wallet(
    address: str,
    trade_rows: Sequence[Mapping[Any, Any]],
    tx_rows: Sequence[Mapping[Any, Any]],
    complete: frozenset[str],
    markets: Mapping[Any, Any],
    activity: Mapping[Any, Any],
    hints: Sequence[Mapping[Any, Any]],
    assumptions: rp.Assumptions,
    now: datetime,
) -> dict[str, Any]:
    """Everything per wallet that does not depend on other wallets."""
    ordered = sorted(trade_rows, key=lambda r: (r["slot"], r["signature"], r["event_index"]))
    books = wallet_books(ordered, tx_rows=tx_rows)
    summary = books_summary(address, books, complete)
    first = _utc(ordered[0]["event_time"]) if ordered else None
    last = _utc(ordered[-1]["event_time"]) if ordered else None
    days = len({_utc(r["event_time"]).date() for r in ordered})  # type: ignore[union-attr]
    mint_last = {mint: market.trades[-1].at for mint, market in markets.items() if market.trades}
    metrics = mx.wallet_metrics(
        address,
        books,
        now=now,
        first_trade=first,
        last_trade=last,
        trade_days=days,
        mint_last_trade=mint_last,
    )
    positions = mx.positions_of(books)
    flags = activity.get("bot_flags") or []
    behaviour = bh.behaviour(
        positions,
        markets,
        bot_flags=[str(f) for f in flags] if isinstance(flags, list) else list(flags),
        relation_kinds=[str(h["kind"]) for h in hints],
    )
    replication = rp.replication(positions, markets, assumptions)
    quality = {
        "matched_sell_share": summary["matched_sell_share"],
        "fee_coverage": summary["tx_cost_coverage"]["share"],
        "unsupported_movements": summary["unsupported_movements"],
        "history": summary["history"],
        "fifo_verdict": summary["verdict"],
        "gaps": summary["gaps"],
        "token_account_history": summary["token_account_history"],
    }
    phases = Counter(mx.phase_of(p) for p in mx.closed_of(positions))
    return {
        "address": address,
        "metrics": metrics,
        "behaviour": behaviour,
        "replication": replication,
        "quality": quality,
        "hints": [
            {k: h[k] for k in ("hint_key", "kind", "category", "strength", "members")}
            for h in hints
        ],
        "first_trade_at": first,
        "last_trade_at": last,
        "main_phase": phases.most_common(1)[0][0] if phases else None,
    }


def finalize(
    computed: Mapping[Any, Any],
    *,
    significant: bool,
    previous: str | None,
    in_pending_snapshot: bool,
    validated: bool,
    first_known_at: datetime | None,
    funding_analysed: bool,
    now: datetime,
) -> dict[str, Any]:
    metrics = computed["metrics"]
    quality = computed["quality"]
    dims = rk.dimensions(
        metrics=metrics,
        quality=quality,
        replication=computed["replication"],
        relations=computed["hints"],
        funding_analysed=funding_analysed,
        significant=significant,
        last_trade_at=_utc(computed.get("last_trade_at")),
        now=now,
    )
    qual = rk.qualification(metrics, quality, significant)
    state, why = rk.watch_state(
        dims=dims,
        qualified=qual["qualified"],
        closed=int(metrics["counts"]["closed"]),
        first_known_at=first_known_at,
        previous=previous,
        in_pending_snapshot=in_pending_snapshot,
        validated=validated,
        recent_net=metrics["windows"]["7d"]["net_lamports"],
        now=now,
    )
    return {"dimensions": dims, "qualification": qual, "watch_state": state, "watch_reason": why}


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


def row_values(
    computed: Mapping[Any, Any],
    final: Mapping[Any, Any],
    *,
    digest: str,
    significant: bool,
    now: datetime,
    cutoff: datetime | None,
) -> dict[str, Any]:
    m = computed["metrics"]
    realized, conc, unc = m["realized"], m["concentration"], m["uncertainty"]
    dims = final["dimensions"]
    heads = {d: rp.headline(computed["replication"], d) for d in (15, 30, 60)}
    detail = {
        "metrics": {**m, "positions": m["positions"][:DETAIL_POSITIONS]},
        "behaviour": computed["behaviour"],
        "replication": computed["replication"],
        "quality": computed["quality"],
        "hints": computed["hints"],
        "dimensions": dims,
        "qualification": final["qualification"],
    }
    return {
        "rules_version": RULES,
        "input_digest": digest,
        "stale": False,
        "computed_at": now,
        "data_cutoff": cutoff,
        "trades": int(m["counts"]["trades"]),
        "mints": int(m["counts"]["mints"]),
        "positions_closed": int(m["counts"]["closed"]),
        "positions_open": int(m["counts"]["open"]),
        "closed_mints": int(m["counts"]["closed_mints"]),
        "net_realized": realized["net_lamports"],
        "net_closed": realized["closed_net_lamports"],
        "roi": _num(realized["closed_roi"]),
        "hit_rate": _num(realized["hit_rate"]),
        "profit_factor": _num(realized["profit_factor"]),
        "max_drawdown": m["risk"]["max_drawdown_lamports"],
        "net_without_top1": conc["net_without_top1_lamports"],
        "ci_low": unc.get("net_low_lamports"),
        "ci_high": unc.get("net_high_lamports"),
        "p_value": unc.get("p_one_sided"),
        "significant": significant,
        "hold_median": m["holding"]["median_seconds"],
        "entry_age_median": computed["behaviour"].get("median_token_age_seconds"),
        "main_phase": computed["main_phase"],
        "first_trade_at": computed["first_trade_at"],
        "last_trade_at": computed["last_trade_at"],
        "performance_level": dims["PERFORMANCE"]["level"],
        "consistency_level": dims["CONSISTENCY"]["level"],
        "risk_level": dims["RISK"]["level"],
        "reproducibility_level": dims["REPRODUCIBILITY"]["level"],
        "quality_level": dims["DATA_QUALITY"]["level"],
        "network_level": dims["NETWORK_RISK"]["level"],
        "activity_level": dims["ACTIVITY"]["level"],
        "repro_15": heads[15]["net_lamports"],
        "repro_30": heads[30]["net_lamports"],
        "repro_60": heads[60]["net_lamports"],
        "qualified": bool(final["qualification"]["qualified"]),
        "fifo_sufficient": computed["quality"]["fifo_verdict"] == "OBSERVED_ONLY",
        "watch_state": final["watch_state"],
        "watch_reason": final["watch_reason"][:60],
        "profiles": [p["profile"] for p in computed["behaviour"]["profiles"]],
        "relation_kinds": sorted({h["kind"] for h in computed["hints"]}),
        "detail": _json(detail),
        "error": None,
    }


def changes(old: Mapping[Any, Any] | None, new: Mapping[Any, Any]) -> list[str]:
    """Changes worth recording for a watched wallet (`wi_watch_history`)."""
    if old is None:
        return []
    found: list[str] = []
    before, after = old.get("net_realized"), new.get("net_realized")
    if before is not None and after is not None:
        delta = int(after) - int(before)
        if abs(delta) >= 500_000_000:
            found.append("PERFORMANCE_IMPROVED" if delta > 0 else "PERFORMANCE_DETERIORATED")
    if (new.get("mints") or 0) > (old.get("mints") or 0):
        found.append("NEW_MINTS")
    if set(new.get("relation_kinds") or []) - set(old.get("relation_kinds") or []):
        found.append("NEW_RELATIONS")
    order = ["STRONG", "MODERATE", "WEAK", "INSUFFICIENT_EVIDENCE"]
    q_old, q_new = old.get("quality_level"), new.get("quality_level")
    if q_old in order and q_new in order and order.index(q_new) > order.index(q_old):
        found.append("DATA_QUALITY_LOST")
    old_detail = old.get("detail") or {}
    size_old = (
        ((old_detail.get("behaviour") or {}).get("features") or {}).get("position_size_sol") or {}
    ).get("median")
    size_new = (
        ((new["detail"].get("behaviour") or {}).get("features") or {}).get("position_size_sol")
        or {}
    ).get("median")
    if size_old and size_new and (size_new > 1.5 * size_old or size_new < size_old / 1.5):
        found.append("POSITION_SIZE_CHANGED")
    freq_old = ((old_detail.get("metrics") or {}).get("activity") or {}).get("trades_per_trade_day")
    freq_new = ((new["detail"].get("metrics") or {}).get("activity") or {}).get(
        "trades_per_trade_day"
    )
    if freq_old and freq_new and (freq_new > 1.5 * freq_old or freq_new < freq_old / 1.5):
        found.append("TRADE_FREQUENCY_CHANGED")
    return found


def _digest(rows: Sequence[Mapping[Any, Any]], tx_rows: Sequence[Mapping[Any, Any]]) -> str:
    newest = max((str(r["known_at"]) for r in rows), default="")
    return hashlib.sha256(f"{RULES}|{len(rows)}|{newest}|{len(tx_rows)}".encode()).hexdigest()


# --------------------------------------------------------------------------- the run


async def run(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    trigger: str = "CLI",
    max_wallets: int = MAX_WALLETS,
    batch_size: int = BATCH_SIZE,
    time_budget_seconds: float = TIME_BUDGET_SECONDS,
    fixture: bool = False,
    relations_due: bool | None = None,
) -> RunReport:
    started = time.monotonic()
    report = RunReport(str(uuid.uuid4()), now, trigger)
    async with sessions() as session:
        version = await schema_version(await session.connection())
        if version is None or version < SCHEMA:
            raise AnalyticsRefused(f"WALLET_SCHEMA_BELOW_{SCHEMA}")
    async with sessions.begin() as session:
        await session.execute(
            insert(t.analytics_runs).values(
                run_id=uuid.UUID(report.run_id),
                started_at=now,
                state="RUNNING",
                trigger=trigger[:30],
                marked_stale=0,
                computed=0,
                failed=0,
                remaining_stale=0,
                notes={},
                rules_version=RULES,
            )
        )
        report.marked_stale = await _mark_stale(session, now, fixture)
    state = "FAILED"  # until the run ends (a cancel leaves it FAILED)
    try:
        await _relations(sessions, report, now, fixture, relations_due)
        await _compute(
            sessions,
            report,
            now=now,
            max_wallets=max_wallets,
            batch_size=batch_size,
            deadline=started + time_budget_seconds,
            fixture=fixture,
        )
        await _significance(sessions, now, fixture)
        await _aggregates(sessions, now, fixture)
        async with sessions() as session:
            report.remaining_stale = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(t.wallet_analytics)
                        .where(t.wallet_analytics.c.stale.is_(True))
                    )
                ).scalar()
                or 0
            )
        if report.remaining_stale == 0:
            report.snapshot = await _snapshot(sessions, now, fixture)
        report.validations = await _validate(sessions, now, fixture)
        await _days(sessions, now, fixture)
        state = "COMPLETED" if report.remaining_stale == 0 else "PARTIAL"
    except Exception as error:  # the run row says why; the stale marks stay
        report.stop = f"{type(error).__name__}: {error}"[:200]
        state = "FAILED"
        raise
    finally:
        report.seconds = time.monotonic() - started
        async with sessions.begin() as session:
            await session.execute(
                update(t.analytics_runs)
                .where(t.analytics_runs.c.run_id == uuid.UUID(report.run_id))
                .values(
                    finished_at=now + timedelta(seconds=report.seconds),
                    state=state,
                    marked_stale=report.marked_stale,
                    computed=report.computed,
                    failed=report.failed,
                    remaining_stale=report.remaining_stale,
                    seconds=round(report.seconds, 3),
                    notes=_json(
                        {
                            "relations": report.relations,
                            "snapshot": report.snapshot,
                            "validations": report.validations,
                            "stop": report.stop,
                        }
                    ),
                )
            )
    return report


async def _relations(
    sessions: async_sessionmaker[AsyncSession],
    report: RunReport,
    now: datetime,
    fixture: bool,
    due: bool | None,
) -> None:
    async with sessions() as session:
        last = await _state(session, "relations")
    if due is None:
        if last and _parse(last.get("at")) > now - RELATIONS_EVERY and not report.marked_stale:
            report.relations = {"state": "NOT_DUE", "last": last}
            return
    elif not due:
        report.relations = {"state": "SKIPPED"}
        return
    async with sessions() as session:
        total = int(
            (await session.execute(select(func.count()).select_from(t.trades))).scalar() or 0
        )
        if total > MAX_RELATION_TRADES:
            report.relations = {"state": "SKIPPED_TOO_MANY_TRADES", "trades": total}
            return
        rows = [r._mapping for r in (await session.execute(select(*_COLUMNS))).all()]
        mints = sorted({str(r["mint"]) for r in rows})
        launches = await _launches(session, mints)
        traders = frozenset(
            r.address
            for r in (
                await session.execute(
                    select(t.wallet_activity.c.address).where(
                        t.wallet_activity.c.address_kind == "SIGNING_KEY"
                    )
                )
            ).all()
        )
        edges = [
            r._mapping
            for r in (
                await session.execute(
                    select(
                        t.edges.c.source_address, t.edges.c.target_address, t.edges.c.signature
                    ).where(t.edges.c.is_fixture.is_(fixture))
                )
            ).all()
        ]
        services = frozenset(
            r.address for r in (await session.execute(select(t.service_labels.c.address))).all()
        )
    markets = await asyncio.to_thread(build_markets, rows, launches)
    hints = await asyncio.to_thread(
        lambda: rel.relation_hints(
            markets, traders=traders, edges=edges, services=services, now=now
        )
    )
    async with sessions.begin() as session:
        known = {
            r.hint_key: r
            for r in (
                await session.execute(
                    select(t.relation_hints.c.hint_key, t.relation_hints.c.first_seen_at)
                )
            ).all()
        }
        await session.execute(update(t.relation_hints).values(current=False))
        new_members: set[str] = set()
        for hint in hints:
            values = {
                "kind": hint["kind"],
                "category": hint["category"],
                "members": hint["members"],
                "member_count": len(hint["members"]),
                "strength": int(hint["strength"]),
                "evidence": _json(hint["evidence"]),
                "counter": hint["counter"][:400],
                "last_seen_at": now,
                "current": True,
                "rules_version": rel.RULES_VERSION,
                "is_fixture": fixture,
            }
            if hint["hint_key"] in known:
                await session.execute(
                    update(t.relation_hints)
                    .where(t.relation_hints.c.hint_key == hint["hint_key"])
                    .values(**values)
                )
            else:
                await session.execute(
                    insert(t.relation_hints).values(
                        hint_key=hint["hint_key"], first_seen_at=now, **values
                    )
                )
                new_members |= set(hint["members"])
        await session.execute(delete(t.relation_members))
        member_rows = [
            {"hint_key": h["hint_key"], "address": a} for h in hints for a in h["members"]
        ]
        for start in range(0, len(member_rows), 1000):
            await session.execute(insert(t.relation_members), member_rows[start : start + 1000])
        if new_members:
            await session.execute(
                update(t.wallet_analytics)
                .where(t.wallet_analytics.c.address.in_(sorted(new_members)))
                .values(stale=True)
            )
        summary = {
            "at": now.isoformat(),
            "hints": len(hints),
            "by_kind": dict(Counter(h["kind"] for h in hints)),
            "new_hint_members": len(new_members),
            "trades": len(rows),
        }
        await _set_state(session, "relations", summary, now)
    report.relations = {"state": "REFRESHED", **summary}


async def _validated(session: AsyncSession) -> set[str]:
    value = await _state(session, "validated") or {}
    return set(value.get("addresses") or [])


async def _pending_members(session: AsyncSession) -> set[str]:
    snaps = (await session.execute(select(t.rank_snapshots.c.snapshot_id))).all()
    done = Counter(
        r.snapshot_id
        for r in (await session.execute(select(t.validation_results.c.snapshot_id))).all()
    )
    pending = [s.snapshot_id for s in snaps if done[s.snapshot_id] < len(vd.HORIZONS_HOURS)]
    if not pending:
        return set()
    rows = await session.execute(
        select(t.rank_snapshot_members.c.address).where(
            t.rank_snapshot_members.c.snapshot_id.in_(pending),
            t.rank_snapshot_members.c.group_name == "TOP",
        )
    )
    return {r.address for r in rows.all()}


async def _compute(
    sessions: async_sessionmaker[AsyncSession],
    report: RunReport,
    *,
    now: datetime,
    max_wallets: int,
    batch_size: int,
    deadline: float,
    fixture: bool,
) -> None:
    wa = t.wallet_analytics
    order = {s: i for i, s in enumerate(rk.WATCH_STATES)}
    async with sessions() as session:
        stale = (
            await session.execute(
                select(wa.c.address, wa.c.watch_state)
                .join(
                    t.wallet_activity,
                    and_(
                        t.wallet_activity.c.chain == wa.c.chain,
                        t.wallet_activity.c.address == wa.c.address,
                    ),
                    isouter=True,
                )
                .where(wa.c.chain == CHAIN, wa.c.stale.is_(True), wa.c.is_fixture.is_(fixture))
                .order_by(t.wallet_activity.c.trades.desc().nulls_last(), wa.c.address)
                .limit(max_wallets * 4)
            )
        ).all()
        assumptions = await _assumptions(session)
        p_values = {
            r.address: float(r.p_value)
            for r in (
                await session.execute(
                    select(wa.c.address, wa.c.p_value).where(wa.c.p_value.is_not(None))
                )
            ).all()
        }
        validated = await _validated(session)
        pending = await _pending_members(session)
        cutoff = _utc((await session.execute(select(func.max(t.trades.c.known_at)))).scalar())
        checked = {
            r.address
            for r in (await session.execute(select(t.analysis_checkpoints.c.address))).all()
        }
    # watched wallets first (a business priority), then by activity
    queue = sorted(
        stale,
        key=lambda r: (0 if r.watch_state in HISTORY_STATES else 1, order.get(r.watch_state, 99)),
    )[:max_wallets]
    addresses = [r.address for r in queue]
    for start in range(0, len(addresses), batch_size):
        if time.monotonic() > deadline:
            report.stop = report.stop or "TIME_BUDGET_REACHED"
            break
        batch = addresses[start : start + batch_size]
        await _compute_batch(
            sessions,
            report,
            batch,
            now=now,
            assumptions=assumptions,
            p_values=p_values,
            validated=validated,
            pending=pending,
            cutoff=cutoff,
            checked=checked,
        )


async def _compute_batch(
    sessions: async_sessionmaker[AsyncSession],
    report: RunReport,
    batch: list[str],
    *,
    now: datetime,
    assumptions: rp.Assumptions,
    p_values: dict[str, float],
    validated: set[str],
    pending: set[str],
    cutoff: datetime | None,
    checked: set[str],
) -> None:
    from src.solana.wallets.tradeviews import _enrichment_rows

    wa = t.wallet_analytics
    async with sessions() as session:
        version = int(await schema_version(await session.connection()) or 0)
        trade_rows: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
        for row in (
            await session.execute(
                select(*_COLUMNS).where(t.trades.c.chain == CHAIN, t.trades.c.wallet.in_(batch))
            )
        ).all():
            trade_rows[row.wallet].append(row._mapping)
        tx_rows, complete = await _enrichment_rows(session, version, batch)
        mints = sorted({str(r["mint"]) for rows in trade_rows.values() for r in rows})
        market_rows, truncated = await _markets(session, mints)
        launches = await _launches(session, mints)
        activity = {
            r.address: r._mapping
            for r in (
                await session.execute(
                    select(
                        t.wallet_activity.c.address,
                        t.wallet_activity.c.bot_flags,
                        t.wallet_activity.c.first_known_at,
                    ).where(t.wallet_activity.c.address.in_(batch))
                )
            ).all()
        }
        hint_rows = (
            await session.execute(
                select(t.relation_members.c.address, t.relation_hints)
                .join(
                    t.relation_hints,
                    t.relation_hints.c.hint_key == t.relation_members.c.hint_key,
                )
                .where(
                    t.relation_members.c.address.in_(batch), t.relation_hints.c.current.is_(True)
                )
            )
        ).all()
        old_rows = {
            r.address: r._mapping
            for r in (await session.execute(select(wa).where(wa.c.address.in_(batch)))).all()
        }
    hints: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for row in hint_rows:
        hints[row.address].append(row._mapping)

    def work() -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        markets = build_markets(market_rows, launches, truncated=truncated)
        done: dict[str, dict[str, Any]] = {}
        failed: dict[str, str] = {}
        for address in batch:
            try:
                rows = trade_rows.get(address, [])
                computed = compute_wallet(
                    address,
                    rows,
                    tx_rows.get(address, []),
                    complete.get(address, frozenset()),
                    {m: markets[m] for m in {str(r["mint"]) for r in rows} if m in markets},
                    activity.get(address) or {},
                    hints.get(address, []),
                    assumptions,
                    now,
                )
                computed["digest"] = _digest(rows, tx_rows.get(address, []))
                done[address] = computed
            except Exception as error:  # isolate the wallet; the run goes on
                failed[address] = f"{type(error).__name__}: {error}"[:200]
        return done, failed

    done, failed = await asyncio.to_thread(work)
    for address, computed in done.items():
        p = computed["metrics"]["uncertainty"].get("p_one_sided")
        if p is not None:
            p_values[address] = float(p)
        else:
            p_values.pop(address, None)
    significant = rk.benjamini_hochberg(p_values)
    async with sessions.begin() as session:
        for address, computed in done.items():
            old = old_rows.get(address)
            found_activity = activity.get(address)
            first_known = _utc(found_activity["first_known_at"]) if found_activity else None
            final = finalize(
                computed,
                significant=address in significant,
                previous=old["watch_state"] if old else None,
                in_pending_snapshot=address in pending,
                validated=address in validated,
                first_known_at=first_known,
                funding_analysed=address in checked,
                now=now,
            )
            values = row_values(
                computed,
                final,
                digest=computed["digest"],
                significant=address in significant,
                now=now,
                cutoff=cutoff,
            )
            values["first_known_at"] = first_known
            previous_state = old["watch_state"] if old else None
            if previous_state != values["watch_state"]:
                values["watch_since"] = now
            found = changes(old, values) if old and old.get("detail") else []
            await session.execute(
                update(wa).where(wa.c.chain == CHAIN, wa.c.address == address).values(**values)
            )
            if (
                previous_state != values["watch_state"]
                and (values["watch_state"] in HISTORY_STATES or previous_state in HISTORY_STATES)
            ) or (found and values["watch_state"] in HISTORY_STATES):
                await session.execute(
                    insert(t.watch_history).values(
                        id=uuid.uuid4(),
                        chain=CHAIN,
                        address=address,
                        from_state=previous_state,
                        to_state=values["watch_state"],
                        reason=values["watch_reason"],
                        changes=found,
                        figures=_json(
                            {
                                k: values[k]
                                for k in (
                                    "net_realized",
                                    "positions_closed",
                                    "ci_low",
                                    "performance_level",
                                    "consistency_level",
                                    "reproducibility_level",
                                    "quality_level",
                                )
                            }
                        ),
                        rules_version=RULES,
                        at=now,
                        is_fixture=bool(old["is_fixture"]) if old else False,
                    )
                )
        for address, error in failed.items():
            await session.execute(
                update(wa)
                .where(wa.c.chain == CHAIN, wa.c.address == address)
                .values(stale=False, error=error, computed_at=now, rules_version=RULES)
            )
    report.computed += len(done)
    report.failed += len(failed)


async def _significance(
    sessions: async_sessionmaker[AsyncSession], now: datetime, fixture: bool
) -> None:
    """Apply the multiple-testing control over every wallet and re-derive the
    levels of those whose significance changed (from their stored detail)."""
    wa = t.wallet_analytics
    async with sessions() as session:
        rows = (
            await session.execute(
                select(wa.c.address, wa.c.p_value, wa.c.significant).where(
                    wa.c.p_value.is_not(None), wa.c.is_fixture.is_(fixture)
                )
            )
        ).all()
    passed = rk.benjamini_hochberg({r.address: float(r.p_value) for r in rows})
    flipped = [r.address for r in rows if (r.address in passed) != bool(r.significant)]
    if not flipped:
        return
    async with sessions.begin() as session:
        validated = await _validated(session)
        pending = await _pending_members(session)
        checked = {
            r.address
            for r in (await session.execute(select(t.analysis_checkpoints.c.address))).all()
        }
        for row in (await session.execute(select(wa).where(wa.c.address.in_(flipped)))).all():
            detail = row.detail or {}
            if not detail.get("metrics"):
                continue
            computed = {
                "metrics": detail["metrics"],
                "quality": detail["quality"],
                "replication": detail["replication"],
                "hints": detail.get("hints") or [],
                "last_trade_at": row.last_trade_at,
            }
            final = finalize(
                computed,
                significant=row.address in passed,
                previous=row.watch_state,
                in_pending_snapshot=row.address in pending,
                validated=row.address in validated,
                first_known_at=_utc(row.first_known_at),
                funding_analysed=row.address in checked,
                now=now,
            )
            dims = final["dimensions"]
            new_detail = {**detail, "dimensions": dims, "qualification": final["qualification"]}
            await session.execute(
                update(wa)
                .where(wa.c.address == row.address)
                .values(
                    significant=row.address in passed,
                    performance_level=dims["PERFORMANCE"]["level"],
                    qualified=bool(final["qualification"]["qualified"]),
                    watch_state=final["watch_state"],
                    watch_reason=final["watch_reason"][:60],
                    detail=_json(new_detail),
                )
            )


async def _snapshot(
    sessions: async_sessionmaker[AsyncSession], now: datetime, fixture: bool
) -> str | None:
    """The day's ranking snapshot (once per UTC day, after a complete pass)."""
    wa = t.wallet_analytics
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    async with sessions.begin() as session:
        exists = (
            await session.execute(
                select(func.count())
                .select_from(t.rank_snapshots)
                .where(
                    t.rank_snapshots.c.taken_at >= day_start,
                    t.rank_snapshots.c.is_fixture.is_(fixture),
                )
            )
        ).scalar()
        if exists:
            return None
        rows = [
            dict(r._mapping)
            for r in (
                await session.execute(
                    select(
                        wa.c.address,
                        wa.c.watch_state,
                        wa.c.ci_low,
                        wa.c.net_realized,
                        wa.c.positions_closed,
                        wa.c.quality_level,
                        wa.c.main_phase,
                        wa.c.last_trade_at,
                        wa.c.performance_level,
                        wa.c.consistency_level,
                        wa.c.risk_level,
                        wa.c.reproducibility_level,
                        wa.c.network_level,
                        wa.c.activity_level,
                        wa.c.watch_reason,
                    ).where(wa.c.is_fixture.is_(fixture), wa.c.computed_at.is_not(None))
                )
            ).all()
        ]
        for row in rows:
            row["last_trade_at"] = _utc(row["last_trade_at"])
            row["ci_low"] = int(row["ci_low"]) if row["ci_low"] is not None else None
        snapshot_id = uuid.uuid4()
        groups, exploratory = vd.select_groups(str(snapshot_id), rows, now=now)
        cutoff = _utc((await session.execute(select(func.max(t.trades.c.known_at)))).scalar())
        params = {
            "rules": RULES,
            "minimums": rk.MINIMUMS,
            "fdr_q": rk.FDR_Q,
            "top_size": vd.TOP_SIZE,
            "horizons_hours": list(vd.HORIZONS_HOURS),
            "market_sources": list(vd.MARKET_SOURCES),
        }
        await session.execute(
            insert(t.rank_snapshots).values(
                snapshot_id=snapshot_id,
                taken_at=now,
                data_cutoff=cutoff,
                rules_version=RULES[:80],
                params=params,
                params_digest=hashlib.sha256(
                    json.dumps(params, sort_keys=True).encode()
                ).hexdigest(),
                coverage={
                    "analysed_wallets": len(rows),
                    "with_closed_positions": sum(
                        1 for r in rows if (r["positions_closed"] or 0) > 0
                    ),
                },
                counts={name: len(items) for name, items in groups.items()},
                exploratory=exploratory,
                is_fixture=fixture,
            )
        )
        member_rows = []
        for name, items in groups.items():
            for rank, item in enumerate(items, start=1):
                member_rows.append(
                    {
                        "snapshot_id": snapshot_id,
                        "group_name": name,
                        "address": item["address"],
                        "rank": rank if name == "TOP" else None,
                        "watch_state": item.get("watch_state"),
                        "dimensions": {
                            k: item.get(k)
                            for k in (
                                "performance_level",
                                "consistency_level",
                                "risk_level",
                                "reproducibility_level",
                                "quality_level",
                                "network_level",
                                "activity_level",
                            )
                        },
                        "figures": _json(
                            {
                                "ci_low": item.get("ci_low"),
                                "net_realized": item.get("net_realized"),
                                "positions_closed": item.get("positions_closed"),
                            }
                        ),
                        "reasons": [item.get("watch_reason")],
                    }
                )
        if member_rows:
            await session.execute(insert(t.rank_snapshot_members), member_rows)
    return str(snapshot_id)


async def _validate(
    sessions: async_sessionmaker[AsyncSession], now: datetime, fixture: bool
) -> list[dict[str, Any]]:
    done: list[dict[str, Any]] = []
    async with sessions() as session:
        snaps = (
            await session.execute(
                select(t.rank_snapshots).where(t.rank_snapshots.c.is_fixture.is_(fixture))
            )
        ).all()
        results = {
            (r.snapshot_id, r.horizon_hours)
            for r in (
                await session.execute(
                    select(t.validation_results.c.snapshot_id, t.validation_results.c.horizon_hours)
                )
            ).all()
        }
    for snap in snaps:
        taken = _utc(snap.taken_at)
        assert taken is not None
        for horizon in vd.HORIZONS_HOURS:
            if (snap.snapshot_id, horizon) in results or not vd.due(taken, horizon, now):
                continue
            async with sessions.begin() as session:
                members = (
                    await session.execute(
                        select(t.rank_snapshot_members).where(
                            t.rank_snapshot_members.c.snapshot_id == snap.snapshot_id
                        )
                    )
                ).all()
                addresses = sorted({m.address for m in members})
                rows: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
                end = taken + timedelta(hours=horizon)
                for row in (
                    await session.execute(
                        select(*_COLUMNS).where(
                            t.trades.c.wallet.in_(addresses),
                            t.trades.c.event_time > taken,
                            t.trades.c.event_time <= end,
                        )
                    )
                ).all():
                    rows[row.wallet].append(row._mapping)
                per_wallet = {
                    a: vd.forward_result(rows.get(a, []), start=taken, end=end) for a in addresses
                }
                by_group: dict[str, Any] = {}
                for name, items in vd.group_members([m._mapping for m in members]).items():
                    by_group[name] = vd.evaluate_group([per_wallet[a] for a in items])
                comparison = vd.compare(by_group)
                status = (by_group.get("TOP") or {}).get("status", "INSUFFICIENT_FORWARD_DATA")
                await session.execute(
                    insert(t.validation_results).values(
                        snapshot_id=snap.snapshot_id,
                        horizon_hours=horizon,
                        evaluated_at=now,
                        status=status,
                        by_group=_json(by_group),
                        comparison=_json(comparison),
                        members=_json(per_wallet),
                        rules_version=vd.RULES_VERSION,
                    )
                )
                if horizon >= 7 * 24 and status == "EVALUATED":
                    beats = all(
                        (comparison.get(g) or {}).get("status") == "COMPARED"
                        and comparison[g]["median_difference_lamports"] > 0
                        for g in ("RANDOM_CONTROL", "ACTIVE_CONTROL")
                    )
                    if beats:
                        top = vd.group_members([m._mapping for m in members]).get("TOP", [])
                        winners = [
                            a
                            for a in top
                            if per_wallet[a]["closed"] >= 3
                            and (per_wallet[a]["net_lamports"] or 0) > 0
                        ]
                        known = await _validated(session)
                        await _set_state(
                            session,
                            "validated",
                            {"addresses": sorted(known | set(winners)), "rule": VALIDATED_RULE},
                            now,
                        )
                done.append(
                    {
                        "snapshot_id": str(snap.snapshot_id),
                        "horizon_hours": horizon,
                        "status": status,
                    }
                )
    return done


async def _aggregates(
    sessions: async_sessionmaker[AsyncSession], now: datetime, fixture: bool
) -> None:
    """Figures across wallets the dashboard shows (delay curve, profile counts)."""
    wa = t.wallet_analytics
    async with sessions.begin() as session:
        rows = (
            await session.execute(
                select(wa.c.address, wa.c.detail, wa.c.profiles).where(
                    wa.c.positions_closed >= 1, wa.c.is_fixture.is_(fixture)
                )
            )
        ).all()
        delays: dict[str, dict[str, Any]] = {}
        profiles: Counter[str] = Counter()
        for row in rows:
            profiles.update(row.profiles or [])
            replication = (row.detail or {}).get("replication") or {}
            for delay, item in (replication.get("delays") or {}).items():
                figure = (item.get("by_size") or {}).get("0.100000000") or {}
                slot = delays.setdefault(
                    delay,
                    {
                        "wallets": 0,
                        "wallets_evaluated": 0,
                        "closed_curve_positions": 0,
                        "priced_positions": 0,
                        "follower_net_lamports": 0,
                        "wallet_net_same_positions_lamports": 0,
                        "follower_positive_positions_share": None,
                        "_wins": 0,
                    },
                )
                slot["wallets"] += 1
                slot["wallets_evaluated"] += item.get("status") == "EVALUATED"
                slot["closed_curve_positions"] += int(item.get("closed_curve_positions") or 0)
                priced = int(figure.get("priced_positions") or 0)
                slot["priced_positions"] += priced
                slot["follower_net_lamports"] += int(figure.get("net_lamports") or 0)
                slot["wallet_net_same_positions_lamports"] += int(
                    figure.get("wallet_net_same_positions_lamports") or 0
                )
                if figure.get("hit_rate") is not None and priced:
                    slot["_wins"] += round(float(figure["hit_rate"]) * priced)
        for slot in delays.values():
            wins = slot.pop("_wins")
            if slot["priced_positions"]:
                slot["follower_positive_positions_share"] = round(
                    wins / slot["priced_positions"], 4
                )
        await _set_state(
            session,
            "aggregates",
            {
                "delay_curve_size_sol": "0.1",
                "delays": dict(sorted(delays.items(), key=lambda kv: int(kv[0]))),
                "profiles": dict(profiles.most_common()),
                "wallets_with_closed_positions": len(rows),
                "kind": "HYPOTHETICAL follower on proven curve states; ESTIMATED costs",
            },
            now,
        )


VALIDATED_RULE: Final = (
    "in der Top-Gruppe eines Snapshots, dessen 7- oder 30-Tage-Prüfung ausgewertet wurde und "
    "deren Median über Zufalls- und Aktivitäts-Kontrollgruppe liegt; die Wallet selbst schloss "
    "danach mindestens 3 Positionen mit positivem Netto (nur marktweite Aufzeichnungen)"
)


async def _days(sessions: async_sessionmaker[AsyncSession], now: datetime, fixture: bool) -> None:
    """Today's figures (upserted) for the dashboard's time series."""
    wa = t.wallet_analytics
    day = now.date()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    async with sessions.begin() as session:
        counts: dict[str, int] = {
            str(state): int(n)
            for state, n in (
                await session.execute(
                    select(wa.c.watch_state, func.count())
                    .where(wa.c.is_fixture.is_(fixture))
                    .group_by(wa.c.watch_state)
                )
            ).all()
        }

        async def count(query: Any) -> int:
            return int((await session.execute(query)).scalar() or 0)

        figures = {
            "registered_wallets": await count(select(func.count()).select_from(t.wallets)),
            "traders": await count(
                select(func.count())
                .select_from(t.wallet_activity)
                .where(t.wallet_activity.c.address_kind == "SIGNING_KEY")
            ),
            "new_traders_today": await count(
                select(func.count())
                .select_from(t.wallet_activity)
                .where(
                    t.wallet_activity.c.address_kind == "SIGNING_KEY",
                    t.wallet_activity.c.first_known_at >= day_start,
                )
            ),
            "trades": await count(select(func.count()).select_from(t.trades)),
            "analysed": await count(
                select(func.count()).select_from(wa).where(wa.c.computed_at.is_not(None))
            ),
            "evaluable": await count(
                select(func.count()).select_from(wa).where(wa.c.positions_closed >= 1)
            ),
            "fifo_sufficient": await count(
                select(func.count()).select_from(wa).where(wa.c.fifo_sufficient.is_(True))
            ),
            "watch_states": {str(k): int(v) for k, v in counts.items()},
            "qualified": int(counts.get("QUALIFIED", 0)) + int(counts.get("VALIDATION_PENDING", 0)),
            "validated": int(counts.get("VALIDATED", 0)),
            "preliminary": sum(
                int(counts.get(s, 0)) for s in ("PRELIMINARY", "WATCHLIST", "DEEP_ANALYSIS")
            ),
        }
        await session.execute(delete(t.intel_days).where(t.intel_days.c.day == day))
        await session.execute(insert(t.intel_days).values(day=day, figures=figures, updated_at=now))


__all__ = [
    "COMPONENTS",
    "AnalyticsRefused",
    "RULES",
    "RunReport",
    "VALIDATED_RULE",
    "changes",
    "compute_wallet",
    "finalize",
    "row_values",
    "run",
    "set_state",
]
