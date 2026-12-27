"""The unified wallet register and the automatic analysis intake
(RH-CONTINUOUS-WALLET-DISCOVERY-01).

Two stocks used to live apart: the evidence register (`wi_wallets`, from roles
and evidence) and the trades (`wi_trades`, from stream journals, the live
discovery and the enrichment). Every address that traded is now in both:

- `register_traders` gives each trader one `TRADER` role per source, backed by
  the evidence of its first decoded TradeEvent from that source (the event's
  `user`, read from the pump.fun program's own log), then recomputes its
  `wi_wallets` row. An address is one row however many roles it holds.
- `refresh_activity` rebuilds `wi_wallet_activity` (per address: first and last
  trade, first receipt, first import, sources, counts, active days, bot flags,
  analysis state, next need, priority) from the trades of the addresses a step
  touched. The three moments stay apart: the program clock of the first trade,
  when this system first received it, when it entered this database.

The intake (`admit`) takes wallets into the existing queue
(`wi_analysis_queue` + `wi_enrichment_items`) without an operator batch: one
batch per series and UTC day (a deterministic id, so a repeated intake adds
nothing), bounded per day and per series, ranked by named, checkable reasons
(never by profit), with a seeded comparison sample and a waiting-age bonus so
a wallet seen once is not shut out for good. A wallet already analysed comes
back only for mints it traded since (`NEW_ACTIVITY`), never for a full
re-analysis. Bot-like wallets are flagged and ranked lower, never removed.

Nothing here calls a provider.
"""

import hashlib
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets import performance as perf
from src.solana.wallets.address import AddressError, AddressKind, address_kind
from src.solana.wallets.rules import CHAIN, EvidenceType, Finality, Verification, WalletRole
from src.solana.wallets.sql import (
    analysis_queue,
    enrichment_items,
    operation_days,
    trades,
    wallet_activity,
    wallet_lifecycle,
    wallet_roles,
)
from src.solana.wallets.store import (
    EvidenceSpec,
    RoleSpec,
    add_evidence,
    add_role,
    insert_ignore,
    known_accounts,
    refresh_wallets,
)

RULES: Final = "wi-register-v1"
INTAKE_RULES: Final = "wi-intake-v1"
INTAKE_SEED: Final = "cwd01-intake-comparison"
QUEUE_NOTE_PREFIX: Final = "ENRICHMENT:wi-enrich-v1"  # = enrichment.QUEUE_NOTE (no cycle)
MAX_SOURCES: Final = 20
CHUNK: Final = 400

# Analysis states and needs (`wi_wallet_activity`).
NONE: Final = "NONE"
QUEUED: Final = "QUEUED"
IN_ANALYSIS: Final = "IN_ANALYSIS"
DONE: Final = "DONE"
NEED_FIRST: Final = "FIRST_ANALYSIS"
NEED_GAP: Final = "HISTORY_GAP"
NEED_NEW: Final = "NEW_ACTIVITY"
NEED_QUEUE: Final = "IN_QUEUE"
NEED_NONE: Final = "NONE"
NEED_NOT_A_KEY: Final = "NOT_A_SIGNING_KEY"
ADMISSIBLE_NEEDS: Final = frozenset({NEED_FIRST, NEED_GAP, NEED_NEW})

# Bot-like behaviour, named and checkable (flags only: nothing is removed).
BURST_TRADES: Final = 10  # trades within BURST_SECONDS
BURST_SECONDS: Final = 60
SAME_SLOT_ROUND_TRIPS: Final = 2  # a buy and a sell of one mint in one slot
FAST_MINTS: Final = 10  # distinct mints first traded within FAST_MINT_SECONDS
FAST_MINT_SECONDS: Final = 600
DAY_TRADES: Final = 500  # trades on one UTC day

RECENT_SECONDS: Final = 24 * 3600
EXPENSIVE_MINTS: Final = 30  # one listing per mint: a costly history
MAX_WAIT_BONUS: Final = 3

# The wallet lifecycle (schema 8, `wi_wallet_lifecycle`).
LIFECYCLE_RULES: Final = "wi-lifecycle-v1"
LIFECYCLES: Final = (
    "NEW",
    "QUEUED",
    "IN_ANALYSIS",
    "PARTIAL",
    "SUFFICIENT",
    "REFRESH_DUE",
    "DEFERRED",
    "BLOCKED",
    "INACTIVE",
    "NOT_A_WALLET",
)
INACTIVE_DAYS: Final = 30
RECHECK_DAYS: Final = 7  # an analysed wallet's next look, unless new mints come first


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# -- pure rules --------------------------------------------------------------------------


def bot_flags(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Behaviour flags from a wallet's trades (sorted by slot): never a verdict."""
    flags: list[str] = []
    times = sorted(_utc(row["event_time"]) for row in rows)
    for start in range(len(times)):
        end = start + BURST_TRADES - 1
        if end < len(times) and (times[end] - times[start]).total_seconds() <= BURST_SECONDS:
            flags.append("BURST")
            break
    sides: dict[tuple[str, int], set[str]] = defaultdict(set)
    for row in rows:
        sides[(str(row["mint"]), int(row["slot"]))].add(str(row["side"]))
    if sum(1 for value in sides.values() if len(value) == 2) >= SAME_SLOT_ROUND_TRIPS:
        flags.append("SAME_SLOT_ROUND_TRIPS")
    first_by_mint: dict[str, datetime] = {}
    for row in rows:
        mint, at = str(row["mint"]), _utc(row["event_time"])
        if mint not in first_by_mint or at < first_by_mint[mint]:
            first_by_mint[mint] = at
    firsts = sorted(first_by_mint.values())
    for start in range(len(firsts)):
        end = start + FAST_MINTS - 1
        if end < len(firsts) and (firsts[end] - firsts[start]).total_seconds() <= FAST_MINT_SECONDS:
            flags.append("MANY_MINTS_FAST")
            break
    per_day: dict[date, int] = defaultdict(int)
    for at in times:
        per_day[at.date()] += 1
    if per_day and max(per_day.values()) >= DAY_TRADES:
        flags.append("HIGH_DAILY_VOLUME")
    return flags


def need_of(
    *,
    kind: str,
    state: str,
    trades_now: int,
    trades_at_admission: int | None,
    new_mints: int,
    sells_without_buy: int,
) -> str:
    if kind != AddressKind.SIGNING_KEY.value:
        return NEED_NOT_A_KEY
    if state in (QUEUED, IN_ANALYSIS):
        return NEED_QUEUE
    if state == DONE:
        grew = trades_at_admission is None or trades_now > trades_at_admission
        return NEED_NEW if grew and new_mints > 0 else NEED_NONE
    return NEED_GAP if sells_without_buy else NEED_FIRST


def priority_of(
    activity: Mapping[str, Any],
    performance: Mapping[str, Any],
    *,
    roles: frozenset[str],
    now: datetime,
) -> tuple[int, list[str]]:
    """Named, checkable reasons and their weights. Profit is never one."""
    weight, reasons = 0, list[str]()
    count = int(activity["trades"])
    if count >= 10:
        weight, reasons = weight + 2, [*reasons, "REPEATED_ACTIVITY_10"]
    elif count >= 3:
        weight, reasons = weight + 1, [*reasons, "REPEATED_ACTIVITY_3"]
    mints = int(activity["mints"])
    if mints >= 5:
        weight, reasons = weight + 2, [*reasons, "MINTS_5_PLUS"]
    elif mints >= 2:
        weight, reasons = weight + 1, [*reasons, "MINTS_2_PLUS"]
    if int(activity["active_days"]) >= 2:
        weight, reasons = weight + 2, [*reasons, "SEVERAL_DAYS"]
    if int(activity["buys"]) and int(activity["sells"]):
        weight, reasons = weight + 1, [*reasons, "BUYS_AND_SELLS"]
    if int(performance.get("sells_without_buy") or 0):
        weight, reasons = weight + 3, [*reasons, "MISSING_COST_BASIS"]
    if roles & {"CURVE_CREATOR", "EVENT_CREATOR", "CREATE_SIGNER_CLAIMED"}:
        weight, reasons = weight + 1, [*reasons, "KNOWN_CREATOR"]
    if roles & {"FUNDER", "FUNDED"}:
        weight, reasons = weight + 1, [*reasons, "KNOWN_CONNECTION"]
    if (now - _utc(activity["last_trade_at"])).total_seconds() <= RECENT_SECONDS:
        weight, reasons = weight + 1, [*reasons, "RECENT"]
    waited = max(0, (now - _utc(activity["first_known_at"])).days)
    if waited:
        bonus = min(MAX_WAIT_BONUS, waited)
        weight, reasons = weight + bonus, [*reasons, f"WAITING_{bonus}D"]
    if mints > EXPENSIVE_MINTS:
        weight, reasons = weight - 2, [*reasons, "EXPENSIVE_HISTORY"]
    if activity.get("bot_flags"):
        weight, reasons = weight - 2, [*reasons, "BOT_LIKE"]
    return weight, reasons


def activity_of(address: str, rows: Sequence[Mapping[str, Any]], *, kind: str) -> dict[str, Any]:
    """The aggregate of one address's trades (rows: wi_trades mappings)."""
    if not rows:
        raise ValueError("An activity needs at least one trade")
    by_known = sorted(rows, key=lambda r: (_utc(r["known_at"]), int(r["slot"])))
    times = [_utc(row["event_time"]) for row in rows]
    sources = sorted({str(row["source_key"]) for row in rows})
    return {
        "chain": CHAIN,
        "address": address,
        "address_kind": kind,
        "first_trade_at": min(times),
        "last_trade_at": max(times),
        "first_known_at": _utc(by_known[0]["known_at"]),
        "last_known_at": _utc(by_known[-1]["known_at"]),
        "first_imported_at": min(_utc(row["imported_at"]) for row in rows),
        "first_source_key": str(by_known[0]["source_key"]),
        "sources": sources[:MAX_SOURCES],
        "trades": len(rows),
        "buys": sum(1 for row in rows if row["side"] == "BUY"),
        "sells": sum(1 for row in rows if row["side"] == "SELL"),
        "mints": len({str(row["mint"]) for row in rows}),
        "active_days": len({at.date() for at in times}),
        "bot_flags": bot_flags(rows),
        "is_fixture": all(bool(row["is_fixture"]) for row in rows),
    }


def lifecycle_of(
    *,
    kind: str,
    state: str,
    need: str,
    bot_like: bool,
    mints: int,
    last_trade_at: datetime,
    items: Mapping[str, int],
    sufficient: bool,
    now: datetime,
) -> tuple[str, str]:
    """Where a wallet stands, with why (never from profit)."""
    if kind != AddressKind.SIGNING_KEY.value:
        return "NOT_A_WALLET", f"ADDRESS_KIND:{kind}"
    if state == IN_ANALYSIS:
        return "IN_ANALYSIS", "ITEMS_LISTED"
    if state == QUEUED:
        return "QUEUED", "ITEMS_PENDING"
    idle = (now - _utc(last_trade_at)).days >= INACTIVE_DAYS
    if state == DONE:
        if need == NEED_NEW:
            return "REFRESH_DUE", "NEW_MINTS_SINCE_ANALYSIS"
        total, failed = int(items.get("total", 0)), int(items.get("failed", 0))
        if total and failed == total:
            return "BLOCKED", "EVERY_ITEM_FAILED_OR_SKIPPED"
        if not total:
            return "PARTIAL", "NO_ITEM_TAKEN"
        if sufficient:
            return "SUFFICIENT", "EVIDENCE_RULE_MET"
        if int(items.get("deferred", 0)):
            # Past an item's cost bound (a very long history): kept, named.
            return "DEFERRED", "ITEMS_DEFERRED_COST_BOUND"
        return "PARTIAL", "ITEMS_FAILED" if failed else "EVIDENCE_RULE_NOT_MET"
    if need in ADMISSIBLE_NEEDS:
        if bot_like:
            return "DEFERRED", "BOT_LIKE"
        if mints > EXPENSIVE_MINTS:
            return "DEFERRED", "EXPENSIVE_HISTORY"
        if idle:
            return "INACTIVE", f"NO_TRADE_{INACTIVE_DAYS}D"
        return "NEW", f"NEED:{need}"
    return "INACTIVE", f"NEED:{need}"


async def _item_counts(
    session: AsyncSession, addresses: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Per wallet: its enrichment items over every batch (counts, last finish)."""
    found: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "total": 0,
            "done": 0,
            "failed": 0,
            "deferred": 0,
            "open": 0,
            "finished_at": None,
        }
    )
    for start in range(0, len(addresses), CHUNK):
        for row in (
            await session.execute(
                select(
                    enrichment_items.c.wallet,
                    enrichment_items.c.state,
                    enrichment_items.c.updated_at,
                ).where(enrichment_items.c.wallet.in_(addresses[start : start + CHUNK]))
            )
        ).all():
            entry = found[str(row.wallet)]
            entry["total"] += 1
            state = str(row.state)
            if state in ("PENDING", "LISTED"):
                entry["open"] += 1
                continue
            if state == "DEFERRED":
                entry["deferred"] += 1
            else:
                entry["done" if state == "DONE" else "failed"] += 1
            at = _utc(row.updated_at)
            if entry["finished_at"] is None or at > entry["finished_at"]:
                entry["finished_at"] = at
    return found


async def _write_lifecycle(
    session: AsyncSession, rows: Sequence[dict[str, Any]], now: datetime
) -> int:
    """Upsert the lifecycle rows; returns how many became SUFFICIENT now."""
    if not rows:
        return 0
    addresses = [str(row["address"]) for row in rows]
    previous: dict[str, Any] = {}
    for start in range(0, len(addresses), CHUNK):
        for row in (
            await session.execute(
                select(
                    wallet_lifecycle.c.address,
                    wallet_lifecycle.c.lifecycle,
                    wallet_lifecycle.c.changed_at,
                ).where(
                    wallet_lifecycle.c.chain == CHAIN,
                    wallet_lifecycle.c.address.in_(addresses[start : start + CHUNK]),
                )
            )
        ).all():
            previous[str(row.address)] = row
    became = 0
    for values in rows:
        old = previous.get(str(values["address"]))
        changed = old is None or str(old.lifecycle) != values["lifecycle"]
        # A transition only: the first write of a row (the backfill) is the
        # starting point, not growth of that day.
        if changed and old is not None and values["lifecycle"] == "SUFFICIENT":
            became += 1
        values = {
            **values,
            "changed_at": now if changed or old is None else _utc(old.changed_at),
            "updated_at": now,
        }
        if old is None:
            await session.execute(wallet_lifecycle.insert().values(chain=CHAIN, **values))
        else:
            await session.execute(
                update(wallet_lifecycle)
                .where(
                    wallet_lifecycle.c.chain == CHAIN,
                    wallet_lifecycle.c.address == values["address"],
                )
                .values(**values)
            )
    if became:
        day = now.date()
        existing = (
            await session.execute(
                select(operation_days.c.wallets_sufficient).where(
                    operation_days.c.day == day, operation_days.c.kind == "LIFECYCLE"
                )
            )
        ).first()
        if existing is None:
            await session.execute(
                operation_days.insert().values(
                    day=day,
                    kind="LIFECYCLE",
                    windows=0,
                    credits_reserved=0,
                    requests=0,
                    trades_added=0,
                    transactions_fetched=0,
                    transactions_known=0,
                    cache_hits=0,
                    listings_skipped=0,
                    listing_requests=0,
                    items_done=0,
                    tx_unsupported=0,
                    wallets_sufficient=became,
                    stop_reasons={},
                    updated_at=now,
                    is_fixture=all(bool(r["is_fixture"]) for r in rows),
                )
            )
        else:
            await session.execute(
                update(operation_days)
                .where(operation_days.c.day == day, operation_days.c.kind == "LIFECYCLE")
                .values(
                    wallets_sufficient=operation_days.c.wallets_sufficient + became,
                    updated_at=now,
                )
            )
    return became


def sample_key(address: str, seed: str = INTAKE_SEED) -> str:
    return hashlib.sha256(f"{seed}:{address}".encode()).hexdigest()


def daily_batch_id(series_id: str, day: date) -> UUID:
    """The intake batch of one series and UTC day: the same id every time."""
    return uuid5(NAMESPACE_URL, f"rh-agents:wallet-intake:{series_id}:{day.isoformat()}")


def intake_note(series_id: str) -> str:
    return f"{QUEUE_NOTE_PREFIX}:CONT:{series_id}"[:200]


# -- reading -----------------------------------------------------------------------------


async def _trade_rows(
    session: AsyncSession, addresses: Sequence[str]
) -> dict[str, list[Mapping[Any, Any]]]:
    found: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for start in range(0, len(addresses), CHUNK):
        rows = (
            await session.execute(
                select(trades)
                .where(
                    trades.c.chain == CHAIN, trades.c.wallet.in_(addresses[start : start + CHUNK])
                )
                .order_by(trades.c.wallet, trades.c.slot, trades.c.signature, trades.c.event_index)
            )
        ).all()
        for row in rows:
            found[str(row.wallet)].append(row._mapping)
    return found


async def _roles(session: AsyncSession, addresses: Sequence[str]) -> dict[str, frozenset[str]]:
    found: dict[str, set[str]] = defaultdict(set)
    for start in range(0, len(addresses), CHUNK):
        rows = (
            await session.execute(
                select(wallet_roles.c.address, wallet_roles.c.role).where(
                    wallet_roles.c.chain == CHAIN,
                    wallet_roles.c.address.in_(addresses[start : start + CHUNK]),
                )
            )
        ).all()
        for row in rows:
            found[str(row.address)].add(str(row.role))
    return {key: frozenset(value) for key, value in found.items()}


async def analysis_states(
    session: AsyncSession, addresses: Sequence[str]
) -> tuple[dict[str, str], dict[str, frozenset[str]]]:
    """Per address: its analysis state over every enrichment batch, and the
    mints any batch already holds an item for (what an increment skips)."""
    queued: set[str] = set()
    items: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for start in range(0, len(addresses), CHUNK):
        chunk = addresses[start : start + CHUNK]
        rows = (
            await session.execute(
                select(analysis_queue.c.address).where(
                    analysis_queue.c.address.in_(chunk),
                    analysis_queue.c.note.startswith(QUEUE_NOTE_PREFIX, autoescape=True),
                )
            )
        ).scalars()
        queued |= {str(row) for row in rows}
        for row in (
            await session.execute(
                select(
                    enrichment_items.c.wallet, enrichment_items.c.mint, enrichment_items.c.state
                ).where(enrichment_items.c.wallet.in_(chunk))
            )
        ).all():
            items[str(row.wallet)].append((str(row.mint), str(row.state)))
    states: dict[str, str] = {}
    mints: dict[str, frozenset[str]] = {}
    for address in addresses:
        held = items.get(address, [])
        mints[address] = frozenset(mint for mint, _ in held)
        if any(state == "LISTED" for _, state in held):
            states[address] = IN_ANALYSIS
        elif any(state == "PENDING" for _, state in held):
            states[address] = QUEUED
        elif held or address in queued:
            states[address] = DONE
        else:
            states[address] = NONE
    return states, mints


# -- writing -----------------------------------------------------------------------------


async def register_traders(
    session: AsyncSession, by_address: Mapping[str, Sequence[Mapping[str, Any]]], now: datetime
) -> int:
    """One TRADER role per (address, source): the evidence of its first trade
    from that source. Idempotent (evidence keys and role keys are unique)."""
    roles_added = 0
    for address, rows in by_address.items():
        first_by_source: dict[str, Mapping[str, Any]] = {}
        for row in rows:  # sorted by slot, signature, event index
            first_by_source.setdefault(str(row["source_key"]), row)
        for source_key, row in first_by_source.items():
            evidence_id, _ = await add_evidence(
                session,
                EvidenceSpec(
                    evidence_type=EvidenceType.ONCHAIN_TRANSACTION,
                    source_key=source_key,
                    subject_kind="WALLET",
                    subject=address,
                    launch_mint=str(row["mint"]),
                    known_at=_utc(row["known_at"]),
                    observed_at=_utc(row["event_time"]),
                    observed_at_basis="EVENT",
                    slot=int(row["slot"]),
                    signature=str(row["signature"]),
                    finality=Finality.UNKNOWN,
                    content={
                        "event": "TradeEvent",
                        "basis": "wi_trades",
                        "event_index": int(row["event_index"]),
                        "side": str(row["side"]),
                        "event_digest": str(row["event_digest"]),
                        "rules": RULES,
                    },
                    is_fixture=bool(row["is_fixture"]),
                ),
                now,
            )
            added = await add_role(
                session,
                RoleSpec(
                    address=address,
                    role=WalletRole.TRADER,
                    evidence_id=evidence_id,
                    known_at=_utc(row["known_at"]),
                    verification=Verification.VERIFIED_ONCHAIN,
                    observed_at=_utc(row["event_time"]),
                    launch_mint=str(row["mint"]),
                ),
            )
            roles_added += int(added)
    return roles_added


async def refresh_activity(
    session: AsyncSession, addresses: Iterable[str] | None, now: datetime
) -> dict[str, Any]:
    """Rebuild the activity rows (and register the traders) of `addresses`;
    None: every address in `wi_trades`. Returns the counts and the addresses
    that had no activity row before (newly known traders)."""
    if addresses is None:
        wanted = sorted(
            str(row)
            for row in (
                await session.execute(
                    select(trades.c.wallet).where(trades.c.chain == CHAIN).distinct()
                )
            ).scalars()
        )
    else:
        wanted = sorted(set(addresses))
    if not wanted:
        return {"addresses": 0, "new": [], "roles_added": 0}
    rows_by = await _trade_rows(session, wanted)
    wanted = [address for address in wanted if rows_by.get(address)]
    before: set[str] = set()
    for start in range(0, len(wanted), CHUNK):
        before |= {
            str(row)
            for row in (
                await session.execute(
                    select(wallet_activity.c.address).where(
                        wallet_activity.c.chain == CHAIN,
                        wallet_activity.c.address.in_(wanted[start : start + CHUNK]),
                    )
                )
            ).scalars()
        }
    previous: dict[str, Any] = {}
    for start in range(0, len(wanted), CHUNK):
        for row in (
            await session.execute(
                select(
                    wallet_activity.c.address,
                    wallet_activity.c.trades_at_admission,
                    wallet_activity.c.admitted_at,
                ).where(
                    wallet_activity.c.chain == CHAIN,
                    wallet_activity.c.address.in_(wanted[start : start + CHUNK]),
                )
            )
        ).all():
            previous[str(row.address)] = row
    roles_added = await register_traders(session, rows_by, now)
    roles = await _roles(session, wanted)
    states, held_mints = await analysis_states(session, wanted)
    counts = await _item_counts(session, wanted)
    mints, curves = await known_accounts(session)
    lifecycle_rows: list[dict[str, Any]] = []
    for address in wanted:
        rows = rows_by[address]
        try:
            kind = address_kind(address, mints=mints, curves=curves).value
        except AddressError:
            continue
        values = activity_of(address, rows, kind=kind)
        performance = perf.wallet_performance(address, rows)
        old = previous.get(address)
        trades_at = None if old is None else old.trades_at_admission
        state = states[address]
        new_mints = len({str(row["mint"]) for row in rows} - held_mints[address])
        need = need_of(
            kind=kind,
            state=state,
            trades_now=len(rows),
            trades_at_admission=trades_at,
            new_mints=new_mints,
            sells_without_buy=int(performance.get("sells_without_buy") or 0),
        )
        weight, _ = priority_of(values, performance, roles=roles.get(address, frozenset()), now=now)
        values.update(
            analysis_state=state,
            next_need=need,
            priority=weight if need in ADMISSIBLE_NEEDS else 0,
            updated_at=now,
        )
        items = counts.get(address) or {"total": 0, "done": 0, "failed": 0, "open": 0}
        lifecycle, why = lifecycle_of(
            kind=kind,
            state=state,
            need=need,
            bot_like=bool(values["bot_flags"]),
            mints=int(values["mints"]),
            last_trade_at=values["last_trade_at"],
            items=items,
            sufficient=performance.get("verdict") == "OBSERVED_ONLY",
            now=now,
        )
        analysed = items.get("finished_at") if state == DONE else None
        next_check = None
        if lifecycle in ("SUFFICIENT", "PARTIAL") and analysed is not None:
            next_check = analysed + timedelta(days=RECHECK_DAYS)
        elif lifecycle in ("NEW", "REFRESH_DUE"):
            next_check = now
        lifecycle_rows.append(
            {
                "address": address,
                "lifecycle": lifecycle,
                "reason": why[:60],
                "first_seen_at": values["first_known_at"],
                "last_seen_at": values["last_known_at"],
                "analysed_at": analysed,
                "items_total": int(items.get("total", 0)),
                "items_done": int(items.get("done", 0)),
                "items_failed": int(items.get("failed", 0)),
                "items_open": int(items.get("open", 0)),
                "sells_without_buy": int(performance.get("sells_without_buy") or 0),
                "next_need": need,
                "next_check_at": next_check,
                "is_fixture": bool(values["is_fixture"]),
            }
        )
        inserted = await insert_ignore(
            session,
            wallet_activity,
            {**values, "trades_at_admission": None, "admitted_at": None},
            ["chain", "address"],
        )
        if not inserted:
            await session.execute(
                update(wallet_activity)
                .where(wallet_activity.c.chain == CHAIN, wallet_activity.c.address == address)
                .values(**values)
            )
    # After the activity rows: the register's first/last seen merge them.
    await refresh_wallets(session, wanted, now)
    sufficient = await _write_lifecycle(session, lifecycle_rows, now)
    return {
        "became_sufficient": sufficient,
        "addresses": len(wanted),
        "new": sorted(set(wanted) - before),
        "roles_added": roles_added,
    }


async def sync_register(
    sessions: async_sessionmaker[AsyncSession],
    now: datetime,
    addresses: Iterable[str] | None = None,
) -> dict[str, Any]:
    """`refresh_activity` in its own transaction (the backfill when None)."""
    async with sessions.begin() as session:
        report = await refresh_activity(session, addresses, now)
    return {**report, "new": len(report["new"])}


# -- the intake --------------------------------------------------------------------------


async def series_admitted(
    session: AsyncSession, series_id: str, since: datetime | None = None
) -> int:
    """Wallets the series (or operation) took in: over its run, or since `since`."""
    query = select(func.count(func.distinct(analysis_queue.c.address))).where(
        analysis_queue.c.note == intake_note(series_id)
    )
    if since is not None:
        query = query.where(analysis_queue.c.enqueued_at >= since)
    return int((await session.execute(query)).scalar_one())


async def series_batches(session: AsyncSession, series_id: str) -> list[UUID]:
    """The series' intake batches, oldest first."""
    rows = (
        await session.execute(
            select(analysis_queue.c.batch_id, func.min(analysis_queue.c.enqueued_at))
            .where(analysis_queue.c.note == intake_note(series_id))
            .group_by(analysis_queue.c.batch_id)
            .order_by(func.min(analysis_queue.c.enqueued_at), analysis_queue.c.batch_id)
        )
    ).all()
    return [UUID(str(row[0])) for row in rows]


# The operation's intake follows the analysis (RH-WALLET-INTELLIGENCE-
# OPTIMIZATION-02): registering a wallet (discovery, the register) never stops,
# but work items are only created while the open backlog is below what the
# analysis finishes in `INTAKE_BACKLOG_DAYS` (measured over the last
# `THROUGHPUT_DAYS` UTC days, at least `INTAKE_BACKLOG_MIN_ITEMS`). Over it, a
# small fresh share still comes in every day (`INTAKE_TRICKLE_DAY_WALLETS`,
# with its comparison sample), so new wallets keep being analysed.
INTAKE_BACKLOG_DAYS: Final = 2
INTAKE_BACKLOG_MIN_ITEMS: Final = 150
INTAKE_TRICKLE_DAY_WALLETS: Final = 10
THROUGHPUT_DAYS: Final = 3
FINISHED_STATES: Final = ("DONE", "DEFERRED", "FAILED", "SKIPPED")


async def analysis_throughput(
    session: AsyncSession, now: datetime, *, days: int = THROUGHPUT_DAYS, fixture: bool = False
) -> dict[str, Any]:
    """Work items finished per UTC day, over the last `days` complete days
    (measured from the items' last change; DONE, DEFERRED, FAILED, SKIPPED),
    and the open backlog."""
    today = datetime(now.year, now.month, now.day, tzinfo=UTC)
    start = today - timedelta(days=days)
    finished = int(
        (
            await session.execute(
                select(func.count())
                .select_from(enrichment_items)
                .where(
                    enrichment_items.c.state.in_(FINISHED_STATES),
                    enrichment_items.c.updated_at >= start,
                    enrichment_items.c.updated_at < today,
                    enrichment_items.c.is_fixture.is_(fixture),
                )
            )
        ).scalar_one()
    )
    open_items = int(
        (
            await session.execute(
                select(func.count())
                .select_from(enrichment_items)
                .where(
                    enrichment_items.c.state.in_(("PENDING", "LISTED")),
                    enrichment_items.c.is_fixture.is_(fixture),
                )
            )
        ).scalar_one()
    )
    oldest = (
        await session.execute(
            select(func.min(enrichment_items.c.updated_at)).where(
                enrichment_items.c.state == "PENDING",
                enrichment_items.c.is_fixture.is_(fixture),
            )
        )
    ).scalar()
    per_day = finished / days
    return {
        "days": days,
        "finished": finished,
        "items_per_day": round(per_day, 1),
        "open_items": open_items,
        "oldest_pending_at": None if oldest is None else _utc(oldest).isoformat(),
        "days_to_clear": None if per_day <= 0 else round(open_items / per_day, 1),
        "basis": "work items finished (DONE, DEFERRED, FAILED, SKIPPED) per complete UTC day",
    }


def intake_plan(day_wallets: int, throughput: Mapping[str, Any]) -> dict[str, Any]:
    """Today's intake bound from the backlog and the measured throughput."""
    target = max(
        INTAKE_BACKLOG_MIN_ITEMS,
        math.ceil(INTAKE_BACKLOG_DAYS * float(throughput["items_per_day"])),
    )
    room = target - int(throughput["open_items"])
    if room <= 0:
        return {
            "mode": "TRICKLE",
            "day_wallets": min(day_wallets, INTAKE_TRICKLE_DAY_WALLETS),
            "max_items": None,
            "backlog_target": target,
            "open_items": int(throughput["open_items"]),
        }
    return {
        "mode": "FOLLOW",
        "day_wallets": day_wallets,
        "max_items": max(room, INTAKE_TRICKLE_DAY_WALLETS),
        "backlog_target": target,
        "open_items": int(throughput["open_items"]),
    }


async def admit(
    sessions: async_sessionmaker[AsyncSession],
    *,
    series_id: str,
    now: datetime,
    day_wallets: int,
    total_wallets: int,
    comparison_share: float = 0.2,
    max_mints: int = 100,
    fixture: bool = False,
    since: datetime | None = None,
    total_cap_reason: str = "SERIES_WALLET_CAP",
    max_items: int | None = None,
) -> dict[str, Any]:
    """Take ranked wallets into today's intake batch of `series_id` (idempotent).
    `total_wallets` bounds the series' whole intake, or with `since` (the
    operation: the calendar month's start) the intake since then. `max_items`:
    no further wallet once this many work items were created (the operation's
    backlog bound, `intake_plan`)."""
    if not 0 <= comparison_share <= 0.5:
        raise ValueError("The comparison sample is at most half of an intake")
    batch = daily_batch_id(series_id, now.date())
    note = intake_note(series_id)
    async with sessions.begin() as session:
        admitted_total = await series_admitted(session, series_id, since)
        today = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(analysis_queue)
                    .where(analysis_queue.c.batch_id == batch)
                )
            ).scalar_one()
        )
        room = max(0, min(day_wallets - today, total_wallets - admitted_total))
        report: dict[str, Any] = {
            "batch_id": str(batch),
            "rules": INTAKE_RULES,
            "admitted": 0,
            "comparison": 0,
            "items": 0,
            "room": room,
            "admitted_today_before": today,
            "admitted_series_before": admitted_total,
        }
        if room == 0:
            report["reason"] = (
                total_cap_reason if admitted_total >= total_wallets else "DAY_WALLET_CAP"
            )
            return report
        rows = (
            await session.execute(
                select(wallet_activity).where(
                    wallet_activity.c.chain == CHAIN,
                    wallet_activity.c.next_need.in_(sorted(ADMISSIBLE_NEEDS)),
                    wallet_activity.c.address_kind == AddressKind.SIGNING_KEY.value,
                    wallet_activity.c.is_fixture.is_(fixture),
                )
            )
        ).all()
        if not rows:
            report["reason"] = "NO_CANDIDATES"
            return report
        ranked = sorted(rows, key=lambda r: (-int(r.priority), -int(r.trades), str(r.address)))
        comparison = min(room, math.floor(room * comparison_share)) if room > 1 else 0
        primary = ranked[: room - comparison]
        taken = {str(r.address) for r in primary}
        rest = sorted(
            (r for r in ranked if str(r.address) not in taken),
            key=lambda r: sample_key(str(r.address)),
        )
        chosen = [(r, False) for r in primary] + [(r, True) for r in rest[:comparison]]
        addresses = [str(r.address) for r, _ in chosen]
        rows_by = await _trade_rows(session, addresses)
        _, held = await analysis_states(session, addresses)
        for rank, (row, is_sample) in enumerate(chosen):
            if max_items is not None and report["items"] >= max_items:
                report["stopped_at_items"] = max_items
                break
            address = str(row.address)
            performance = perf.wallet_performance(address, rows_by.get(address, []))
            books = [
                book
                for book in performance["by_mint"]
                if str(book["mint"]) not in held.get(address, frozenset())
            ][:max_mints]
            if not books:
                continue
            reasons = [f"NEED:{row.next_need}", f"PRIORITY:{int(row.priority)}"]
            if is_sample:
                reasons.append("COMPARISON_SAMPLE")
            if row.bot_flags:
                reasons.append("BOT_LIKE")
            queued = await insert_ignore(
                session,
                analysis_queue,
                {
                    "id": uuid5(batch, address),
                    "batch_id": batch,
                    "chain": CHAIN,
                    "address": address,
                    "priority": int(row.priority),
                    "reasons": reasons,
                    "comparison_sample": is_sample,
                    "state": "QUEUED",
                    "note": note,
                    "enqueued_at": now,
                    "updated_at": now,
                },
                ["batch_id", "address"],
            )
            if not queued:
                continue
            for book in books:
                reason = _item_reason(book)
                await insert_ignore(
                    session,
                    enrichment_items,
                    {
                        "batch_id": batch,
                        "wallet": address,
                        "mint": str(book["mint"]),
                        "priority": _ITEM_PRIORITY[reason] * 1_000 + (room - rank),
                        "reason": reason,
                        "state": "PENDING",
                        "attempts": 0,
                        "reached_start": False,
                        "pages_read": 0,
                        "listed": 0,
                        "fetched": 0,
                        "known": 0,
                        "trades_added": 0,
                        "unsupported": 0,
                        "failed_listed": 0,
                        "updated_at": now,
                        "is_fixture": fixture,
                    },
                    ["batch_id", "wallet", "mint"],
                )
                report["items"] += 1
            await session.execute(
                update(wallet_activity)
                .where(wallet_activity.c.chain == CHAIN, wallet_activity.c.address == address)
                .values(
                    analysis_state=QUEUED,
                    next_need=NEED_QUEUE,
                    priority=0,
                    trades_at_admission=int(row.trades),
                    admitted_at=now,
                    updated_at=now,
                )
            )
            report["admitted"] += 1
            report["comparison"] += int(is_sample)
    return report


# The enrichment's item reasons (enrichment.item_reason, kept here without the
# import cycle: enrichment imports the store, the intake runs inside it).
_ITEM_PRIORITY: Final = {
    "SELL_WITHOUT_BUY": 3,
    "OPEN_POSITION": 2,
    "CLOSED_POSITION": 1,
    "OTHER": 0,
}


def _item_reason(book: Mapping[str, Any]) -> str:
    if int(book.get("sells_without_buy") or 0):
        return "SELL_WITHOUT_BUY"
    if int(book.get("open_tokens") or 0):
        return "OPEN_POSITION"
    if int(book.get("closed_positions") or 0):
        return "CLOSED_POSITION"
    return "OTHER"


async def refresh_states(sessions: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Bring `analysis_state`/`next_need` of queued wallets up to date (the
    enrichment finishes items without touching the activity rows)."""
    async with sessions.begin() as session:
        addresses = [
            str(row)
            for row in (
                await session.execute(
                    select(wallet_activity.c.address).where(
                        wallet_activity.c.chain == CHAIN,
                        wallet_activity.c.analysis_state.in_((QUEUED, IN_ANALYSIS)),
                    )
                )
            ).scalars()
        ]
        if not addresses:
            return 0
        await refresh_activity(session, addresses, now)
    return len(addresses)


__all__ = [
    "ADMISSIBLE_NEEDS",
    "DONE",
    "INTAKE_RULES",
    "IN_ANALYSIS",
    "LIFECYCLES",
    "LIFECYCLE_RULES",
    "NEED_FIRST",
    "NEED_GAP",
    "NEED_NEW",
    "NEED_NONE",
    "NEED_NOT_A_KEY",
    "NEED_QUEUE",
    "NONE",
    "QUEUED",
    "RULES",
    "activity_of",
    "admit",
    "analysis_states",
    "bot_flags",
    "daily_batch_id",
    "intake_note",
    "lifecycle_of",
    "need_of",
    "priority_of",
    "refresh_activity",
    "refresh_states",
    "register_traders",
    "sample_key",
    "series_admitted",
    "series_batches",
    "sync_register",
]
