"""Read-only cockpit views of a depth collection (discovery schema 4, LIVE04).

Everything here is what the depth runner recorded, labelled by basis:
MEASURED (our reads: trades decoded from transactions, holder and curve
reads, wallet histories), DERIVED (window metrics computed from them). A
window that was not read completely says so; missing trades are never zero.
A database below schema 4 has no depth collection and says that, too.
"""

from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import account_snapshots, launches, provider_budgets
from src.solana.evidence import schema_v4

DEPTH_SCHEMA: Final = 4
MAX_TRADES: Final = 300


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _text(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _text(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_text(item) for item in value]
    return value


def _price(facts: dict[str, Any]) -> str | None:
    try:
        quote = Decimal(str(facts["virtual_quote_reserves"]))
        token = Decimal(str(facts["virtual_token_reserves"]))
    except (KeyError, InvalidOperation, TypeError):
        return None
    if token <= 0:
        return None
    return str((quote / token).quantize(Decimal("1E-12")))


def unavailable(schema_version: int) -> dict[str, Any]:
    return {
        "available": False,
        "schema_version": schema_version,
        "reason": "NO_DEPTH_COLLECTION: this database is below schema 4 "
        "(LIVE02/LIVE03 recorded no trades, holder series or funding histories)",
    }


async def run_depth(
    sessions: async_sessionmaker[AsyncSession], run_id: UUID, *, schema_version: int
) -> dict[str, Any]:
    """What the depth runner did in one run: followed launches, tasks, evidence, cost."""
    if schema_version < DEPTH_SCHEMA:
        return unavailable(schema_version)
    followed_t = schema_v4.depth_followed
    tasks_t = schema_v4.depth_tasks
    async with sessions() as session:
        followed = list(
            (
                await session.execute(
                    select(
                        followed_t.c.launch_id,
                        followed_t.c.rank,
                        followed_t.c.rule,
                        followed_t.c.detected_at,
                        followed_t.c.selected_at,
                        followed_t.c.follow_until,
                        launches.c.mint,
                        launches.c.symbol,
                        launches.c.name,
                    )
                    .join(launches, launches.c.id == followed_t.c.launch_id)
                    .where(followed_t.c.run_id == run_id)
                    .order_by(followed_t.c.rank)
                )
            ).mappings()
        )
        if not followed:
            return {
                "available": False,
                "schema_version": schema_version,
                "reason": "NO_DEPTH_COLLECTION_IN_THIS_RUN",
            }
        ids = [row["launch_id"] for row in followed]
        task_rows = list(
            (
                await session.execute(
                    select(
                        tasks_t.c.launch_id,
                        tasks_t.c.need,
                        tasks_t.c.state,
                        tasks_t.c.reason,
                        tasks_t.c.requests,
                        tasks_t.c.reserved_credits,
                    ).where(tasks_t.c.run_id == run_id)
                )
            ).mappings()
        )
        trades = schema_v4.trade_observations
        trade_counts = {
            (row.launch_id, row.side): row.count
            for row in await session.execute(
                select(trades.c.launch_id, trades.c.side, func.count().label("count"))
                .where(trades.c.run_id == run_id)
                .group_by(trades.c.launch_id, trades.c.side)
            )
        }
        windows = schema_v4.trade_windows
        window_rows = list(
            (
                await session.execute(
                    select(
                        windows.c.launch_id,
                        windows.c.complete,
                        windows.c.metrics,
                        windows.c.window_end,
                    ).where(windows.c.launch_id.in_(ids))
                )
            ).mappings()
        )
        funding_t = schema_v4.wallet_funding
        funding_rows = list(
            (
                await session.execute(
                    select(
                        funding_t.c.launch_id,
                        funding_t.c.depth,
                        funding_t.c.coverage,
                        funding_t.c.funder,
                    ).where(funding_t.c.run_id == run_id)
                )
            ).mappings()
        )
        holder_reads = Counter(
            row.launch_id
            for row in await session.execute(
                select(account_snapshots.c.launch_id).where(
                    account_snapshots.c.purpose == "DEPTH_HOLDERS",
                    account_snapshots.c.launch_id.in_(ids),
                )
            )
        )
        claim = (
            (
                await session.execute(
                    select(schema_v4.approval_claims).where(
                        schema_v4.approval_claims.c.run_id == run_id
                    )
                )
            )
            .mappings()
            .first()
        )
        budget_rows = []
        if claim is not None:
            budget_rows = list(
                (
                    await session.execute(
                        select(provider_budgets).where(
                            provider_budgets.c.period == "RUN",
                            provider_budgets.c.period_start == claim["approval_key"],
                        )
                    )
                ).mappings()
            )
    by_need: dict[str, Counter[str]] = {}
    reasons: Counter[str] = Counter()
    requests = credits = 0
    for row in task_rows:
        by_need.setdefault(row["need"], Counter())[row["state"]] += 1
        if row["reason"]:
            reasons[f"{row['need']}:{row['state']}:{row['reason']}"] += 1
        requests += int(row["requests"] or 0)
        credits += int(row["reserved_credits"] or 0)
    windows_by_launch: dict[UUID, Counter[str]] = {}
    covered_to: dict[UUID, datetime] = {}
    for row in window_rows:
        end = row["window_end"]
        if end is not None and (
            row["launch_id"] not in covered_to or end > covered_to[row["launch_id"]]
        ):
            covered_to[row["launch_id"]] = end
        metrics = row["metrics"] or {}
        label = (
            "COMPLETE"
            if row["complete"]
            else "CURVE_UNCHANGED"
            if metrics.get("curve_unchanged")
            else "INCOMPLETE"
        )
        windows_by_launch.setdefault(row["launch_id"], Counter())[label] += 1
    funding_by_launch: dict[UUID, list[dict[str, Any]]] = {}
    for row in funding_rows:
        funding_by_launch.setdefault(row["launch_id"], []).append(dict(row))
    items = []
    reached: Counter[str] = Counter()
    for row in followed:
        launch_id = row["launch_id"]
        coverage = _follow_coverage(
            row["detected_at"], row["follow_until"], covered_to.get(launch_id)
        )
        reached[coverage["follow_up_end"]] += 1
        own = funding_by_launch.get(launch_id, [])
        creator = next((item for item in own if item["depth"] == 0), None)
        items.append(
            {
                "launch_id": str(launch_id),
                "rank": row["rank"],
                # paced-first-come-v1, or mayhem-targeted-v1 (LIVE05: taken for its mode)
                "rule": row["rule"],
                "mint": row["mint"],
                "symbol": row["symbol"],
                "name": row["name"],
                "detected_at": _iso(row["detected_at"]),
                "follow_until": _iso(row["follow_until"]),
                "buys": trade_counts.get((launch_id, "BUY"), 0),
                "sells": trade_counts.get((launch_id, "SELL"), 0),
                "windows": dict(sorted(windows_by_launch.get(launch_id, Counter()).items())),
                "holder_reads": holder_reads.get(launch_id, 0),
                "creator_funding": None if creator is None else creator["coverage"],
                "funding_depth": max((item["depth"] for item in own), default=None),
                **coverage,
            }
        )
    window_total: Counter[str] = Counter()
    for counter in windows_by_launch.values():
        window_total.update(counter)
    return {
        "available": True,
        "schema_version": schema_version,
        "run_id": str(run_id),
        "basis": "MEASURED reads; window counts DERIVED",
        "followed": items,
        "tasks": {need: dict(sorted(states.items())) for need, states in sorted(by_need.items())},
        "task_reasons": dict(reasons.most_common(20)),
        "task_cost": {"requests": requests, "reserved_credits": credits},
        "trades": {
            "buys": sum(v for (_, side), v in trade_counts.items() if side == "BUY"),
            "sells": sum(v for (_, side), v in trade_counts.items() if side == "SELL"),
        },
        "windows": dict(sorted(window_total.items())),
        "follow_up_end": dict(sorted(reached.items())),
        "funding": dict(sorted(Counter(row["coverage"] for row in funding_rows).items())),
        "claim": None
        if claim is None
        else _text(
            {
                "approval_key": claim["approval_key"],
                "claimed_at": claim["claimed_at"],
                "code_version": claim["code_version"],
                "limits_digest": claim["limits_digest"],
                "duration_seconds": claim["duration_seconds"],
            }
        ),
        "run_budget": [
            _text(
                {
                    "provider": row["provider"],
                    "credits_reserved": row["credits_used"],
                    "credits_limit": row["credits_limit"],
                    "requests": row["requests"],
                    "requests_limit": row["requests_limit"],
                    "exhausted": row["exhausted"],
                }
            )
            for row in budget_rows
        ],
        "note": "Reserved credits are a conservative reservation, not a bill. "
        "A window not read completely is marked; missing trades are never zero.",
    }


def _follow_coverage(
    detected: datetime | None, follow_until: datetime | None, covered_to: datetime | None
) -> dict[str, Any]:
    """How far the trade windows of one followed launch actually reached.

    The last scheduled window is labelled 1800 s but starts earlier, before the
    follow-up ends, and ends when it was read: its measured end, not its label,
    says how much of the follow-up is covered. REACHED only when a window ends
    at or after the follow-up's end; SHORT otherwise, with the seconds.
    """
    if detected is None or follow_until is None:
        return {"follow_up_end": "UNKNOWN", "covered_to_seconds": None, "follow_up_seconds": None}
    span = (follow_until - detected).total_seconds()
    if covered_to is None:
        return {"follow_up_end": "NO_WINDOW", "covered_to_seconds": None, "follow_up_seconds": span}
    reach = (covered_to - detected).total_seconds()
    return {
        "follow_up_end": "REACHED" if covered_to >= follow_until else "SHORT",
        "covered_to_seconds": round(reach, 3),
        "follow_up_seconds": span,
    }


async def launch_depth(
    sessions: async_sessionmaker[AsyncSession], launch_id: UUID, *, schema_version: int
) -> dict[str, Any]:
    """One launch's depth evidence: trades, windows, holder series, curve path, funding."""
    if schema_version < DEPTH_SCHEMA:
        return unavailable(schema_version)
    trades = schema_v4.trade_observations
    async with sessions() as session:
        followed = (
            (
                await session.execute(
                    select(schema_v4.depth_followed).where(
                        schema_v4.depth_followed.c.launch_id == launch_id
                    )
                )
            )
            .mappings()
            .first()
        )
        if followed is None:
            return {
                "available": False,
                "schema_version": schema_version,
                "reason": "NOT_FOLLOWED: this launch was not selected for depth collection",
            }
        trade_rows = list(
            (
                await session.execute(
                    select(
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
                        trades.c.basis,
                    )
                    .where(trades.c.launch_id == launch_id)
                    .order_by(trades.c.slot, trades.c.event_index)
                    .limit(MAX_TRADES + 1)
                )
            ).mappings()
        )
        windows = schema_v4.trade_windows
        window_rows = list(
            (
                await session.execute(
                    select(
                        windows.c.window_start,
                        windows.c.window_end,
                        windows.c.complete,
                        windows.c.metrics,
                    )
                    .where(windows.c.launch_id == launch_id)
                    .order_by(windows.c.window_end)
                )
            ).mappings()
        )
        reads = list(
            (
                await session.execute(
                    select(
                        account_snapshots.c.purpose,
                        account_snapshots.c.status,
                        account_snapshots.c.read_at,
                        account_snapshots.c.slot,
                        account_snapshots.c.facts,
                    )
                    .where(
                        account_snapshots.c.launch_id == launch_id,
                        account_snapshots.c.purpose.in_(
                            ("DEPTH_HOLDERS", "DEPTH_CURVE", "DEPTH_WINDOW_CURVE")
                        ),
                    )
                    .order_by(account_snapshots.c.read_at)
                )
            ).mappings()
        )
        funding_t = schema_v4.wallet_funding
        funding_rows = list(
            (
                await session.execute(
                    select(funding_t)
                    .where(funding_t.c.launch_id == launch_id)
                    .order_by(funding_t.c.depth, funding_t.c.recorded_at)
                )
            ).mappings()
        )
        tasks_t = schema_v4.depth_tasks
        task_rows = list(
            (
                await session.execute(
                    select(
                        tasks_t.c.need,
                        tasks_t.c.state,
                        tasks_t.c.reason,
                        tasks_t.c.due_at,
                        tasks_t.c.finished_at,
                        tasks_t.c.requests,
                        tasks_t.c.reserved_credits,
                        tasks_t.c.detail,
                    )
                    .where(tasks_t.c.launch_id == launch_id)
                    .order_by(tasks_t.c.due_at)
                )
            ).mappings()
        )
    holders = []
    curve = []
    for read in reads:
        facts = read["facts"] or {}
        if read["purpose"] == "DEPTH_HOLDERS":
            holders.append(
                {
                    "read_at": _iso(read["read_at"]),
                    "status": read["status"],
                    "offset_seconds": facts.get("schedule_offset_seconds"),
                    "accounts_seen": facts.get("accounts_seen"),
                    "top1_share_excl_curve": facts.get("top1_share_excl_curve"),
                    "top10_share_excl_curve": facts.get("top10_share_excl_curve"),
                    "curve_held_share": facts.get("curve_held_share"),
                    "creator_among_top": facts.get("creator_among_top"),
                    "creator_holding": facts.get("creator_holding"),
                    "creator_held_share": facts.get("creator_held_share"),
                    "owners": (facts.get("owners") or [])[:20],
                    "scope": facts.get("scope"),
                }
            )
        else:
            curve.append(
                {
                    "read_at": _iso(read["read_at"]),
                    "slot": read["slot"],
                    "status": read["status"],
                    "price_lamports_per_raw": _price(facts),
                    # DEPTH_WINDOW_CURVE (LIVE05): read right before a trade window.
                    "read_for": "TRADE_WINDOW"
                    if read["purpose"] == "DEPTH_WINDOW_CURVE"
                    else "CURVE_PATH",
                    "is_mayhem_mode": facts.get("is_mayhem_mode"),
                    "complete": facts.get("complete"),
                    "real_quote_reserves": facts.get("real_quote_reserves"),
                }
            )
    truncated = len(trade_rows) > MAX_TRADES
    return {
        "available": True,
        "schema_version": schema_version,
        "launch_id": str(launch_id),
        "rank": followed["rank"],
        "detected_at": _iso(followed["detected_at"]),
        "follow_until": _iso(followed["follow_until"]),
        "trades": [_text(dict(row)) for row in trade_rows[:MAX_TRADES]],
        "trades_shown_limit": MAX_TRADES,
        "trades_truncated_in_view": truncated,
        "windows": [
            _text(
                {
                    "start": row["window_start"],
                    "end": row["window_end"],
                    "complete": row["complete"],
                    "trades": (row["metrics"] or {}).get("trades"),
                    "buys": (row["metrics"] or {}).get("buys"),
                    "sells": (row["metrics"] or {}).get("sells"),
                    "unique_buyers": (row["metrics"] or {}).get("unique_buyers"),
                    "price_change": (row["metrics"] or {}).get("price_change"),
                    "incomplete_reasons": (row["metrics"] or {}).get("incomplete_reasons"),
                    "curve_unchanged": bool((row["metrics"] or {}).get("curve_unchanged")),
                    "counts_are_lower_bounds": (row["metrics"] or {}).get(
                        "counts_are_lower_bounds"
                    ),
                    "transactions": (row["metrics"] or {}).get("transactions"),
                    "covered_to_seconds": None
                    if row["window_end"] is None or followed["detected_at"] is None
                    else round((row["window_end"] - followed["detected_at"]).total_seconds(), 3),
                }
            )
            for row in window_rows
        ],
        **_follow_coverage(
            followed["detected_at"],
            followed["follow_until"],
            max((row["window_end"] for row in window_rows if row["window_end"]), default=None),
        ),
        "holders": holders,
        "curve": curve,
        "funding": [
            _text(
                {
                    "wallet": row["wallet"],
                    "depth": row["depth"],
                    "role": row["role"],
                    "coverage": row["coverage"],
                    "history_signatures": row["history_signatures"],
                    "history_complete": row["history_complete"],
                    "funder": row["funder"],
                    "funding_lamports": row["funding_lamports"],
                    "funding_block_time": row["funding_block_time"],
                    "relation": row["relation"],
                    "recorded_at": row["recorded_at"],
                }
            )
            for row in funding_rows
        ],
        "tasks": [_text(dict(row)) for row in task_rows],
        "note": "Trades are decoded pump.fun events from transactions we read (MEASURED); "
        "a window without complete reads is marked and its counts are lower bounds. "
        "A funder relation is evidence of a transfer, not of common control.",
    }


__all__ = ["DEPTH_SCHEMA", "launch_depth", "run_depth", "unavailable"]
