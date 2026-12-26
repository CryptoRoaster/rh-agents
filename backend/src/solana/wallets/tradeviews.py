"""Read-only views of the observed trades (`wi_trades`) for the cockpit.

Both views state what the data is: recorded curve trades of the followed
curves in the recorded windows, imported offline. A wallet with too few closed
positions or an incomplete history gets `INSUFFICIENT_DATA`, never a verdict.
Wallets are listed by activity (trade count), never by result.
"""

from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.performance import (
    LABEL,
    MIN_CLOSED_POSITIONS,
    evaluable,
    wallet_performance,
)
from src.solana.wallets.persistence import schema_version
from src.solana.wallets.sql import (
    account_discovery,
    analysis_queue,
    analysis_runs,
    enrichment_items,
    enrichment_state,
    provider_calls,
    sources,
    token_accounts,
    trade_import_progress,
    trade_rejects,
    trade_tx,
    trades,
    wallet_activity,
    wallet_roles,
    wallet_signatures,
    wallets,
)

TRADE_SCHEMA: Final = 4
ENRICH_SCHEMA: Final = 5
OPTIMIZATION_SCHEMA: Final = 6  # token accounts, discoveries, raw cache
MAX_PAGE: Final = 100
SORTS: Final = (
    "trades",
    "activity",
    "pnl",
    "hit_rate",
    "coverage",
    "mints",
    "closed",
    "discovered",
)
DISCOVERY_SCHEMA: Final = 7  # wi_wallet_activity, discovery markets and days
# The operation's view of a trader (wi_wallet_activity, schema 7).
STATUS_FILTERS: Final = (
    "ALL",
    "NEW",  # first received within NEW_SECONDS
    "RECURRING",  # trades on two or more UTC days
    "IN_ANALYSIS",
    "PENDING",  # queued, or a need the intake may take
    "SUFFICIENT",
    "INCOMPLETE",  # history not complete within the observation
    "BOT_LIKE",
    "ACTIVE",  # a trade within ACTIVE_SECONDS
    "ANALYSED",  # its taken mints are analysed
    "REFRESH_DUE",  # analysed, new mints traded since
)
NEW_SECONDS: Final = 24 * 3600
ACTIVE_SECONDS: Final = 7 * 24 * 3600
QUALITY_FILTERS: Final = (
    "ALL",
    "SUFFICIENT",
    "EVALUABLE",
    "INSUFFICIENT",
    "HISTORY_COMPLETE",
    "SELLS_WITHOUT_BUY",
    "OPEN_POSITIONS",
    "ENRICHED",
)
ROLE_FILTERS: Final = ("ALL", "REGISTERED", "NOT_REGISTERED", "BOT_LIKE", "SELECTED")
ENRICH_PROFILE: Final = "TRADE_ENRICH"
# A controller that has not written for this long is reported as not reporting
# (it writes at least every 30 s while it waits, and after every step).
NOT_REPORTING_SECONDS: Final = 300
MAX_SUMMARY_TRADES: Final = 250_000
MAX_WALLET_TRADES: Final = 20_000
MOST_ACTIVE: Final = 10
SCOPE: Final = (
    "Recorded pump.fun curve trades of the curves the stream pilots followed, in "
    "their recorded windows; imported offline from the journals, no provider call."
)
_COLUMNS: Final = (
    trades.c.signature,
    trades.c.event_index,
    trades.c.slot,
    trades.c.event_time,
    trades.c.wallet,
    trades.c.mint,
    trades.c.side,
    trades.c.quote_mint,
    trades.c.quote_amount,
    trades.c.token_amount,
    trades.c.fee,
    trades.c.creator_fee,
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def _ready(session: AsyncSession) -> int | None:
    version = await schema_version(await session.connection())
    return version if version is not None and version >= TRADE_SCHEMA else None


def _unavailable() -> dict[str, Any]:
    return {
        "available": False,
        "reason": f"WALLET_SCHEMA_BELOW_{TRADE_SCHEMA}: the trade history needs wallet "
        "schema version 4 (migration not applied)",
    }


async def _enrichment_rows(
    session: AsyncSession, version: int, addresses: list[str] | None = None
) -> tuple[dict[str, list[Mapping[Any, Any]]], dict[str, frozenset[str]]]:
    """Fetched transactions and the mints read to their start, per wallet (v5)."""
    if version < ENRICH_SCHEMA:
        return {}, {}
    query = select(trade_tx)
    # Read to the start and holding every known trade of the wallet and mint
    # (no coverage note): the history of that mint is complete as far as the
    # wallet's token accounts with a known trade go.
    done = select(enrichment_items.c.wallet, enrichment_items.c.mint).where(
        enrichment_items.c.state == "DONE",
        enrichment_items.c.account_confirmed.is_(True),
        enrichment_items.c.note.is_(None),
    )
    if addresses is not None:
        query = query.where(trade_tx.c.wallet.in_(addresses))
        done = done.where(enrichment_items.c.wallet.in_(addresses))
    tx_rows: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for row in (await session.execute(query)).all():
        tx_rows[str(row.wallet)].append(row._mapping)
    complete: dict[str, set[str]] = defaultdict(set)
    for row in (await session.execute(done)).all():
        complete[str(row.wallet)].add(str(row.mint))
    return tx_rows, {wallet: frozenset(mints) for wallet, mints in complete.items()}


async def trade_summary(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with sessions() as session:
        version = await _ready(session)
        if version is None:
            return _unavailable()
        total = int((await session.execute(select(func.count()).select_from(trades))).scalar() or 0)
        rows = (
            await session.execute(
                select(*_COLUMNS)
                .order_by(trades.c.wallet, trades.c.slot, trades.c.signature, trades.c.event_index)
                .limit(MAX_SUMMARY_TRADES)
            )
        ).all()
        sides = dict(
            (await session.execute(select(trades.c.side, func.count()).group_by(trades.c.side)))
            .tuples()
            .all()
        )
        kinds = dict(
            (
                await session.execute(
                    select(trades.c.curve_kind, func.count()).group_by(trades.c.curve_kind)
                )
            )
            .tuples()
            .all()
        )
        span = (
            await session.execute(
                select(func.min(trades.c.event_time), func.max(trades.c.event_time))
            )
        ).one()
        mints = int(
            (await session.execute(select(func.count(func.distinct(trades.c.mint))))).scalar() or 0
        )
        journals = (
            await session.execute(
                select(trade_import_progress, sources.c.label)
                .join(sources, sources.c.source_key == trade_import_progress.c.source_key)
                .order_by(sources.c.label)
            )
        ).all()
        rejects = dict(
            (
                await session.execute(
                    select(trade_rejects.c.reason, func.count()).group_by(trade_rejects.c.reason)
                )
            )
            .tuples()
            .all()
        )
        by_wallet: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            by_wallet[row.wallet].append(row._mapping)
        known = (
            set(
                (
                    await session.execute(
                        select(wallets.c.address).where(wallets.c.address.in_(list(by_wallet)))
                    )
                )
                .scalars()
                .all()
            )
            if by_wallet
            else set()
        )
        tx_rows, complete = await _enrichment_rows(session, version)
        registered_total = int(
            (
                await session.execute(
                    select(func.count()).select_from(wallets).where(wallets.c.is_fixture.is_(False))
                )
            ).scalar()
            or 0
        )
    performances = {
        address: wallet_performance(
            address,
            items,
            tx_rows=tx_rows.get(address, ()),
            complete_mints=complete.get(address, frozenset()),
        )
        for address, items in by_wallet.items()
    }
    counts: dict[str, int] = defaultdict(int)
    for journal in journals:
        for key, value in (journal.counts or {}).items():
            counts[key] += int(value)
    ranked = sorted(performances.values(), key=lambda p: (-int(p["trades"]), p["address"]))
    return {
        "available": True,
        "scope": SCOPE,
        "label": LABEL,
        "trades": total,
        "trades_read": len(rows),
        "truncated": total > len(rows),
        "buys": int(sides.get("BUY", 0)),
        "sells": int(sides.get("SELL", 0)),
        "curve_kinds": {str(k): int(v) for k, v in kinds.items()},
        "first_trade_at": _iso(span[0]),
        "last_trade_at": _iso(span[1]),
        "wallets": len(performances),
        "mints": mints,
        "wallets_in_memory": len(known),
        # Two stores of addresses, never added up: the wallet register (creators,
        # signers, funders and traders of the live observation) and the trader
        # addresses of the recorded trades; overlap counted once.
        "addresses": {
            "registered": registered_total,
            "traders": len(performances),
            "overlap": len(known),
            "unique": registered_total + len(performances) - len(known),
        },
        "wallets_evaluable": sum(1 for p in performances.values() if evaluable(p)),
        "wallets_sufficient": sum(
            1 for p in performances.values() if p["verdict"] == "OBSERVED_ONLY"
        ),
        "wallets_history_complete": sum(
            1 for p in performances.values() if p["history"] == "COMPLETE_IN_OBSERVATION"
        ),
        "wallets_with_sells_without_buy": sum(
            1 for p in performances.values() if p["sells_without_buy"]
        ),
        "wallets_with_open_positions": sum(1 for p in performances.values() if p["positions_open"]),
        "wallets_bot_like": sum(1 for p in performances.values() if p["bot_like"]),
        "sufficient_rule": f"at least {MIN_CLOSED_POSITIONS} closed positions, history "
        "matched for at least 90 % of sold tokens",
        "import": {
            "journals": [
                {
                    "label": journal.label,
                    "source_key": journal.source_key,
                    "status": journal.status,
                    "lines_done": int(journal.lines_done),
                    "counts": journal.counts,
                    "updated_at": _iso(journal.updated_at),
                }
                for journal in journals
            ],
            "complete": sum(1 for journal in journals if journal.status == "COMPLETE"),
            "failed_tx_excluded": counts.get("failed_tx", 0),
            "duplicates_skipped": counts.get("trades_known", 0),
            "rejects": {str(k): int(v) for k, v in rejects.items()},
            "provider_calls": 0,
        },
        "most_active": [
            {
                "address": p["address"],
                "trades": p["trades"],
                "mints": p["mints"],
                "positions_closed": p["positions_closed"],
                "history": p["history"],
                "verdict": p["verdict"],
                "bot_like": p["bot_like"],
                "in_memory": p["address"] in known,
            }
            for p in ranked[:MOST_ACTIVE]
        ],
        "most_active_rule": "by observed trade count, never by result",
    }


async def wallet_trades(
    sessions: async_sessionmaker[AsyncSession], address: str, *, limit: int
) -> dict[str, Any]:
    async with sessions() as session:
        version = await _ready(session)
        if version is None:
            return _unavailable()
        rows = (
            await session.execute(
                select(*_COLUMNS, trades.c.curve_kind, sources.c.label)
                .join(sources, sources.c.source_key == trades.c.source_key)
                .where(trades.c.wallet == address)
                .order_by(trades.c.slot, trades.c.signature, trades.c.event_index)
                .limit(MAX_WALLET_TRADES + 1)
            )
        ).all()
        in_memory = (
            await session.execute(select(wallets.c.address).where(wallets.c.address == address))
        ).first() is not None
        tx_rows, complete = await _enrichment_rows(session, version, [address])
        last_fetch = (
            (
                await session.execute(
                    select(func.max(trade_tx.c.fetched_at)).where(trade_tx.c.wallet == address)
                )
            ).scalar()
            if version >= ENRICH_SCHEMA
            else None
        )
    truncated = len(rows) > MAX_WALLET_TRADES
    rows = rows[:MAX_WALLET_TRADES]
    performance = wallet_performance(
        address,
        [row._mapping for row in rows],
        tx_rows=tx_rows.get(address, ()),
        complete_mints=complete.get(address, frozenset()),
    )
    recent = list(reversed(rows))[:limit]
    return {
        "available": True,
        "address": address,
        "scope": SCOPE,
        "in_memory": in_memory,
        "truncated": truncated,
        "performance": performance,
        "trades": [
            {
                "signature": row.signature,
                "event_index": row.event_index,
                "slot": row.slot,
                "event_time": _iso(row.event_time),
                "mint": row.mint,
                "side": row.side,
                "quote": "SOL" if row.quote_mint is None else row.quote_mint,
                "quote_amount": str(int(row.quote_amount)),
                "token_amount": str(int(row.token_amount)),
                "known_fees": str(int(row.fee) + int(row.creator_fee)),
                "curve_kind": row.curve_kind,
                "source": row.label,
            }
            for row in recent
        ],
        "trades_total": len(rows),
        "observed_from": _iso(rows[0].event_time) if rows else None,
        "observed_to": _iso(rows[-1].event_time) if rows else None,
        "last_fetch_at": _iso(last_fetch),
    }


async def enrichment_status(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """The continuous enrichment as stored: controller state, queue, quality, credits.

    Read only. The controller writes its state to `wi_enrichment_state`; one
    that stopped writing is named NOT_REPORTING (never shown as running)."""
    from src.solana.wallets import enrichment as en

    async with sessions() as session:
        version = await schema_version(await session.connection())
        if version is None or version < ENRICH_SCHEMA:
            return {
                "available": False,
                "reason": f"WALLET_SCHEMA_BELOW_{ENRICH_SCHEMA}: the enrichment needs wallet "
                "schema version 5 (migration not applied)",
            }
        state = (
            await session.execute(
                select(enrichment_state).order_by(enrichment_state.c.updated_at.desc()).limit(1)
            )
        ).first()
        classes = dict(
            (
                await session.execute(
                    select(trade_tx.c.classification, func.count()).group_by(
                        trade_tx.c.classification
                    )
                )
            )
            .tuples()
            .all()
        )
        calls = (
            await session.execute(
                select(
                    provider_calls.c.method,
                    provider_calls.c.outcome,
                    provider_calls.c.reserved,
                    provider_calls.c.expected,
                    provider_calls.c.at,
                )
                .join(analysis_runs, analysis_runs.c.run_id == provider_calls.c.run_id)
                .where(analysis_runs.c.profile == ENRICH_PROFILE)
            )
        ).all()
        last_run = (
            await session.execute(
                select(analysis_runs)
                .where(analysis_runs.c.profile == ENRICH_PROFILE)
                .order_by(analysis_runs.c.started_at.desc())
                .limit(1)
            )
        ).first()
    batches = await en.all_batch_progress(sessions)
    progress = en.combined_progress(batches)
    current = now()
    today = current.date()
    used_today = [c for c in calls if c.at is not None and _aware(c.at).date() == today]
    controller: dict[str, Any] | None = None
    if state is not None:
        heartbeat = _aware(state.heartbeat_at) if state.heartbeat_at else None
        silent = heartbeat is None or current - heartbeat > timedelta(seconds=NOT_REPORTING_SECONDS)
        finished = state.state in ("STOPPED", "ERROR")
        detail = dict(state.detail or {})
        controller = {
            "series_id": state.series_id,
            "state": state.state if finished or not silent else "NOT_REPORTING",
            "reported_state": state.state,
            "reason": state.reason,
            "window_id": state.window_id,
            "current_wallet": state.current_wallet,
            "current_mint": state.current_mint,
            "started_at": _iso(state.started_at),
            "progress_at": _iso(state.progress_at),
            "heartbeat_at": _iso(state.heartbeat_at),
            "resume_at": detail.get("resume_at"),
            "budget": detail.get("budget"),
            "is_fixture": bool(state.is_fixture),
        }
    wallets_done = sum(1 for w in progress["wallets"] if w["state"] == "DONE") if progress else 0
    return {
        "available": True,
        "scope": "Trade histories of the selected wallets, extended from their token "
        "accounts (read-only provider methods under the shared budget ledger).",
        "controller": controller,
        "batch": progress,
        "batches": [
            {
                "batch_id": b["batch_id"],
                "wallets": len(b["wallets"]),
                "items": b["items"],
                "items_total": b["items_total"],
            }
            for b in batches
        ],
        "wallets_selected": len(progress["wallets"]) if progress else 0,
        "wallets_done": wallets_done,
        "wallets_remaining": (len(progress["wallets"]) - wallets_done) if progress else 0,
        "quality": {
            "transactions": {str(k): int(v) for k, v in classes.items()},
            "trades_added": progress["trades_added"] if progress else 0,
            "transactions_known_skipped": progress["transactions_known"] if progress else 0,
            "token_accounts_confirmed": progress["account_confirmed"] if progress else 0,
            "token_accounts_not_confirmed": progress["account_not_confirmed"] if progress else 0,
            "items_fully_covered": progress.get("items_fully_covered", 0) if progress else 0,
            "items_done": progress["items"].get("DONE", 0) if progress else 0,
            "items_total": progress["items_total"] if progress else 0,
            "items_failed": (progress["items"].get("FAILED", 0) if progress else 0),
            "items_skipped": (progress["items"].get("SKIPPED", 0) if progress else 0),
            "unsupported": progress["unsupported"] if progress else 0,
        },
        "credits": {
            "requests": len(calls),
            "reserved": sum(int(c.reserved) for c in calls),
            "expected": sum(int(c.expected) for c in calls),
            "requests_today": len(used_today),
            "reserved_today": sum(int(c.reserved) for c in used_today),
            "not_ok": sum(1 for c in calls if c.outcome != "OK"),
            "basis": "AUDIT_RESERVED",
        },
        "last_pass": None
        if last_run is None
        else {
            "approval_id": last_run.approval_id,
            "status": last_run.status,
            "stop_reason": last_run.stop_reason,
            "started_at": _iso(last_run.started_at),
            "finished_at": _iso(last_run.finished_at),
        },
        "last_progress_at": progress["last_progress_at"] if progress else None,
    }


async def _performances(
    session: AsyncSession, version: int, *, journal_only: bool = False
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[datetime | None, datetime | None]]]:
    """Every observed wallet's performance (as the summary computes it) and
    its observation period. `journal_only`: the trades as the offline import
    gave them, without anything the enrichment added (the comparison base)."""
    from src.solana.wallets import enrichment as en

    query = select(*_COLUMNS)
    if journal_only:  # everything but what the enrichment added
        query = query.where(
            trades.c.source_key.not_in([en.REAL_SOURCE.source_key, en.FIXTURE_SOURCE.source_key])
        )
    rows = (
        await session.execute(
            query.order_by(
                trades.c.wallet, trades.c.slot, trades.c.signature, trades.c.event_index
            ).limit(MAX_SUMMARY_TRADES)
        )
    ).all()
    by_wallet: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        by_wallet[row.wallet].append(row._mapping)
    tx_rows, complete = ({}, {}) if journal_only else await _enrichment_rows(session, version)
    performances = {
        address: wallet_performance(
            address,
            items,
            tx_rows=tx_rows.get(address, ()),
            complete_mints=complete.get(address, frozenset()),
        )
        for address, items in by_wallet.items()
    }
    periods = {
        address: (items[0]["event_time"], items[-1]["event_time"])
        for address, items in by_wallet.items()
    }
    return performances, periods


def _share(value: Any) -> float | None:
    return None if value is None else float(value)


def _activity_fields(item: Any) -> dict[str, Any]:
    if item is None:
        return {
            "first_known_at": None,
            "first_imported_at": None,
            "first_source_key": None,
            "active_days": None,
            "analysis_state": None,
            "next_need": None,
            "intake_priority": None,
            "bot_flags": [],
        }
    return {
        "first_known_at": _iso(_aware(item.first_known_at)),
        "first_imported_at": _iso(_aware(item.first_imported_at)),
        "first_source_key": item.first_source_key,
        "active_days": int(item.active_days),
        "analysis_state": item.analysis_state,
        "next_need": item.next_need,
        "intake_priority": int(item.priority),
        "bot_flags": list(item.bot_flags or []),
    }


def _status_matches(status: str, row: Mapping[str, Any], item: Any, now: datetime) -> bool:
    if status == "ALL":
        return True
    if status == "SUFFICIENT":
        return bool(row["verdict"] == "OBSERVED_ONLY")
    if status == "INCOMPLETE":
        return bool(row["history"] != "COMPLETE_IN_OBSERVATION")
    if status == "BOT_LIKE":
        return bool(row["bot_like"]) or bool(item is not None and item.bot_flags)
    if item is None:
        return False
    if status == "NEW":
        return (now - _aware(item.first_known_at)).total_seconds() <= NEW_SECONDS
    if status == "RECURRING":
        return int(item.active_days) >= 2
    if status == "IN_ANALYSIS":
        return str(item.analysis_state) == "IN_ANALYSIS"
    if status == "ACTIVE":
        return (now - _aware(item.last_trade_at)).total_seconds() <= ACTIVE_SECONDS
    if status == "ANALYSED":
        return str(item.analysis_state) == "DONE"
    if status == "REFRESH_DUE":
        return str(item.next_need) == "NEW_ACTIVITY"
    return str(item.analysis_state) == "QUEUED" or str(item.next_need) in (
        "FIRST_ANALYSIS",
        "HISTORY_GAP",
        "NEW_ACTIVITY",
    )


async def trader_wallets(
    sessions: async_sessionmaker[AsyncSession],
    *,
    query: str = "",
    quality: str = "ALL",
    role: str = "ALL",
    sort: str = "trades",
    descending: bool = True,
    offset: int = 0,
    limit: int = 25,
    status: str = "ALL",
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """Every observed trader address, searchable, filterable, sortable and
    paged (never only the most active). Sorting by result is offered as a
    column order only; no wallet is called profitable from it."""
    if (
        quality not in QUALITY_FILTERS
        or role not in ROLE_FILTERS
        or sort not in SORTS
        or status not in STATUS_FILTERS
    ):
        raise ValueError("unknown filter or sort")
    limit = max(1, min(int(limit), MAX_PAGE))
    offset = max(0, int(offset))
    async with sessions() as session:
        version = await _ready(session)
        if version is None:
            return _unavailable()
        performances, periods = await _performances(session, version)
        registered = (
            set(
                (
                    await session.execute(
                        select(wallets.c.address).where(wallets.c.address.in_(list(performances)))
                    )
                )
                .scalars()
                .all()
            )
            if performances
            else set()
        )
        roles: dict[str, set[str]] = defaultdict(set)
        if performances:
            for address, name in (
                await session.execute(
                    select(wallet_roles.c.address, wallet_roles.c.role).where(
                        wallet_roles.c.address.in_(list(performances))
                    )
                )
            ).tuples():
                roles[str(address)].add(str(name))
        selected: dict[str, str] = {}
        fetched_at: dict[str, datetime] = {}
        if version >= ENRICH_SCHEMA:
            for address, state in (
                await session.execute(
                    select(analysis_queue.c.address, analysis_queue.c.state).where(
                        analysis_queue.c.note.startswith("ENRICHMENT:", autoescape=True)
                    )
                )
            ).tuples():
                selected[str(address)] = str(state)
            for address, at in (
                await session.execute(
                    select(trade_tx.c.wallet, func.max(trade_tx.c.fetched_at)).group_by(
                        trade_tx.c.wallet
                    )
                )
            ).tuples():
                fetched_at[str(address)] = at
        activity: dict[str, Any] = {}
        if version >= DISCOVERY_SCHEMA:
            for item in (await session.execute(select(wallet_activity))).all():
                activity[str(item.address)] = item
    needle = query.strip()
    current = now()
    rows: list[dict[str, Any]] = []
    for address, p in performances.items():
        if needle and needle.lower() not in address.lower():
            continue
        if role == "REGISTERED" and address not in registered:
            continue
        if role == "NOT_REGISTERED" and address in registered:
            continue
        if role == "BOT_LIKE" and not p["bot_like"]:
            continue
        if role == "SELECTED" and address not in selected:
            continue
        valued = int(p["tx_cost_coverage"]["trades_valued"])
        known_cost = int(p["tx_cost_coverage"]["trades_with_known_cost"])
        row = {
            "address": address,
            "trades": p["trades"],
            "buys": p["buys"],
            "sells": p["sells"],
            "mints": p["mints"],
            "positions_closed": p["positions_closed"],
            "positions_open": p["positions_open"],
            "realized_observed_sol": p["realized_observed_sol"],
            "realized_observed_lamports": p["realized_observed_lamports"],
            "known_fees_lamports": p["known_fees_lamports"],
            "network_costs_known_lamports": p["network_costs_known_lamports"],
            "trades_with_known_network_cost": known_cost,
            "trades_without_known_network_cost": max(0, valued - known_cost),
            "wins": p["wins"],
            "closed_sample": p["positions_closed"],
            "hit_rate": p["hit_rate"],
            "hold_seconds_median": p["hold_seconds_median"],
            "sells_without_buy": p["sells_without_buy"],
            "matched_sell_share": p["matched_sell_share"],
            "history": p["history"],
            "verdict": p["verdict"],
            "evaluable": evaluable(p),
            "bot_like": p["bot_like"],
            "gaps": p["gaps"],
            "token_account_history": p["token_account_history"],
            "first_trade_at": _iso(periods[address][0]),
            "last_trade_at": _iso(periods[address][1]),
            "last_fetch_at": _iso(fetched_at.get(address)),
            "registered": address in registered,
            "roles": sorted(roles.get(address, ())),
            "enrichment": selected.get(address),
            **_activity_fields(activity.get(address)),
        }
        if not _status_matches(status, row, activity.get(address), current):
            continue
        if quality == "SUFFICIENT" and row["verdict"] != "OBSERVED_ONLY":
            continue
        if quality == "EVALUABLE" and not row["evaluable"]:
            continue
        if quality == "INSUFFICIENT" and row["verdict"] == "OBSERVED_ONLY":
            continue
        if quality == "HISTORY_COMPLETE" and row["history"] != "COMPLETE_IN_OBSERVATION":
            continue
        if quality == "SELLS_WITHOUT_BUY" and not row["sells_without_buy"]:
            continue
        if quality == "OPEN_POSITIONS" and not row["positions_open"]:
            continue
        if quality == "ENRICHED" and address not in fetched_at:
            continue
        rows.append(row)

    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        value: Any
        if sort == "activity":
            value = row["last_trade_at"]
        elif sort == "pnl":
            value = row["realized_observed_lamports"]
        elif sort == "hit_rate":
            value = _share(row["hit_rate"])
        elif sort == "coverage":
            value = _share(row["matched_sell_share"])
        elif sort == "mints":
            value = row["mints"]
        elif sort == "closed":
            value = row["positions_closed"]
        elif sort == "discovered":
            value = row["first_known_at"]
        else:
            value = row["trades"]
        # Unknown values last in either direction; ties by address.
        return (value is None, value if value is not None else 0)

    known = [r for r in rows if key(r)[0] is False]
    unknown = [r for r in rows if key(r)[0] is True]
    known.sort(key=lambda r: r["address"])
    known.sort(key=lambda r: key(r)[1], reverse=descending)
    unknown.sort(key=lambda r: r["address"])
    ordered = known + unknown
    return {
        "available": True,
        "total": len(ordered),
        "offset": offset,
        "limit": limit,
        "sort": sort,
        "descending": descending,
        "quality": quality,
        "role": role,
        "status": status,
        "query": needle,
        "rule": "every observed trader address; sorting by result orders a column, it "
        "rates no wallet",
        "rows": ordered[offset : offset + limit],
    }


async def _improved(session: AsyncSession, version: int, subjects: set[str]) -> dict[str, Any]:
    """The same wallets before (journal trades only) and after (with what the
    enrichment added): a comparison on identical stored data."""
    before, _ = await _performances(session, version, journal_only=True)
    after, _ = await _performances(session, version)
    improved = 0
    gaps_closed = 0
    for address in subjects:
        old, new = before.get(address), after.get(address)
        if old is None or new is None:
            continue
        if int(new["sells_without_buy"]) < int(old["sells_without_buy"]) or (
            _share(new["matched_sell_share"]) or 0
        ) > (_share(old["matched_sell_share"]) or 0):
            improved += 1
        gaps_closed += max(0, int(old["sells_without_buy"]) - int(new["sells_without_buy"]))
    return {
        "wallets_compared": len(subjects),
        "wallets_with_improved_cost_basis": improved,
        "sells_without_buy_resolved": gaps_closed,
        "sufficient_before": sum(1 for p in before.values() if p["verdict"] == "OBSERVED_ONLY"),
        "sufficient_after": sum(1 for p in after.values() if p["verdict"] == "OBSERVED_ONLY"),
        "evaluable_before": sum(1 for p in before.values() if evaluable(p)),
        "evaluable_after": sum(1 for p in after.values() if evaluable(p)),
        "basis": "identical stored trades: before = the journal import alone, after = "
        "journal plus the enrichment's additions and fetched transaction facts",
    }


async def measurement(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    """Live figures of the enrichment by pass rules (first rules vs. the
    optimisation's), from the audit and the run summaries. Reserved credits
    are the ledger's reservations; billed credits are only an estimate
    (about one per answered request, operator statements) and named so."""
    async with sessions() as session:
        version = await _ready(session)
        if version is None or version < ENRICH_SCHEMA:
            return {"available": False, "reason": "WALLET_SCHEMA_BELOW_5"}
        runs = (
            await session.execute(
                select(analysis_runs.c.run_id, analysis_runs.c.summary).where(
                    analysis_runs.c.profile == ENRICH_PROFILE,
                    analysis_runs.c.is_fixture.is_(False),
                )
            )
        ).all()
        calls = (
            await session.execute(
                select(
                    provider_calls.c.run_id,
                    provider_calls.c.address,
                    provider_calls.c.outcome,
                    provider_calls.c.reserved,
                )
                .join(analysis_runs, analysis_runs.c.run_id == provider_calls.c.run_id)
                .where(
                    analysis_runs.c.profile == ENRICH_PROFILE,
                    provider_calls.c.is_fixture.is_(False),
                )
            )
        ).all()
        subjects = set(
            (
                await session.execute(
                    select(analysis_queue.c.address).where(
                        analysis_queue.c.note.startswith("ENRICHMENT:", autoescape=True)
                    )
                )
            )
            .scalars()
            .all()
        )
        comparison = await _improved(session, version, subjects)
        unreadable = await _unreadable(session, version)
        accounts = await _account_figures(session, version)
    rules_of = {
        row.run_id: str((row.summary or {}).get("pass_rules") or "wi-enrich-pass-v1")
        for row in runs
    }
    groups: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "passes": 0,
            "requests": 0,
            "reserved": 0,
            "not_ok": 0,
            "wallets": set(),
            "trades_added": 0,
            "items_done": 0,
            "items_fully_covered": 0,
            "cache_hits": 0,
            "discoveries_found": 0,
        }
    )
    for row in runs:
        group = groups[rules_of[row.run_id]]
        summary = dict(row.summary or {})
        group["passes"] += 1
        for key in ("trades_added", "items_done", "items_fully_covered", "cache_hits"):
            group[key] += int(summary.get(key) or 0)
        group["discoveries_found"] += int(summary.get("discovery_found") or 0)
    for call in calls:
        group = groups[rules_of.get(call.run_id, "wi-enrich-pass-v1")]
        group["requests"] += 1
        group["reserved"] += int(call.reserved)
        group["not_ok"] += int(call.outcome != "OK")
        if call.address:
            group["wallets"].add(str(call.address))
    by_rules: dict[str, Any] = {}
    for name, group in sorted(groups.items()):
        wallets_touched = len(group.pop("wallets"))
        requests = group["requests"]
        by_rules[name] = {
            **group,
            "wallets_touched": wallets_touched,
            "billed_estimate": requests,
            "reserved_per_added_trade": (
                round(group["reserved"] / group["trades_added"], 1)
                if group["trades_added"]
                else None
            ),
            "requests_per_added_trade": (
                round(requests / group["trades_added"], 2) if group["trades_added"] else None
            ),
            "reserved_per_closed_gap": (
                round(group["reserved"] / group["items_fully_covered"], 1)
                if group["items_fully_covered"]
                else None
            ),
            "requests_per_wallet": (
                round(requests / wallets_touched, 1) if wallets_touched else None
            ),
            "not_ok_share": round(group["not_ok"] / requests, 4) if requests else None,
        }
    return {
        "available": True,
        "kind": "LIVE",
        "by_pass_rules": by_rules,
        "comparison": comparison,
        "unreadable": unreadable,
        "accounts": accounts,
        "rule": "live figures only (simulations are in the tests, never here); an "
        "efficiency is claimed only from these numbers",
    }


async def _unreadable(session: AsyncSession, version: int) -> dict[str, int]:
    """What could not be read, by cause (named, counted, never guessed)."""
    from src.solana.wallets import enrichment as en

    found: dict[str, int] = defaultdict(int)
    for error, count in (
        await session.execute(
            select(wallet_signatures.c.decode_error, func.count())
            .where(wallet_signatures.c.decode_error.is_not(None))
            .group_by(wallet_signatures.c.decode_error)
        )
    ).tuples():
        text = str(error)
        if text == en.VERSION_REFUSED_V0:
            found["TRANSACTION_VERSION_1_NOT_YET_READ"] += int(count)
        elif text == en.VERSION_REFUSED_V1:
            found["TRANSACTION_VERSION_ABOVE_SUPPORTED"] += int(count)
        elif text == "NOT_FOUND_AT_FINALIZED":
            found["NOT_FOUND_AT_FINALIZED"] += int(count)
        elif text.startswith("DECODE:"):
            found["UNDECODABLE"] += int(count)
    for detail in (
        await session.execute(
            select(trade_tx.c.detail).where(trade_tx.c.classification == "UNSUPPORTED")
        )
    ).scalars():
        value = dict(detail or {})
        if value.get("venue") == "PUMP_AMM" or en.PUMP_AMM_PROGRAM in (value.get("programs") or []):
            found["PUMP_AMM_TRADE_NOT_DECODED"] += 1
        else:
            found[str(value.get("reason") or "TOKEN_MOVEMENT_BY_ANOTHER_PROGRAM")] += 1
    return {cause: found[cause] for cause in en.UNREADABLE_CAUSES if found.get(cause)}


async def _account_figures(session: AsyncSession, version: int) -> dict[str, Any]:
    if version < OPTIMIZATION_SCHEMA:
        return {"available": False}
    by: dict[str, int] = defaultdict(int)
    confirmed = 0
    for source, state, covered in (
        await session.execute(
            select(token_accounts.c.source, token_accounts.c.state, token_accounts.c.known_covered)
        )
    ).tuples():
        by[f"{source}:{state}"] += 1
        confirmed += int(int(covered) > 0)
    outcomes = dict(
        (
            await session.execute(
                select(account_discovery.c.outcome, func.count()).group_by(
                    account_discovery.c.outcome
                )
            )
        )
        .tuples()
        .all()
    )
    from_cache = (
        await session.execute(
            select(func.count())
            .select_from(account_discovery)
            .where(account_discovery.c.from_cache.is_(True))
        )
    ).scalar_one()
    return {
        "available": True,
        "by_source_and_state": dict(sorted(by.items())),
        "confirmed": confirmed,
        "discoveries": {str(k): int(v) for k, v in outcomes.items()},
        "discoveries_from_cache": int(from_cache),
    }


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


__all__ = [
    "ENRICH_SCHEMA",
    "MAX_WALLET_TRADES",
    "TRADE_SCHEMA",
    "enrichment_status",
    "measurement",
    "trade_summary",
    "trader_wallets",
    "wallet_trades",
]
