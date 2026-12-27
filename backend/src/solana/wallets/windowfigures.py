"""Analysis window figures from the shared ledger (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02).

The operation's day figures (`wi_operation_days`) counted requests as
reserved credits / 10 until PR #188: getMultipleAccounts reserves 1 credit,
the history methods 10, so a window of account lookups showed a tenth of its
requests. The ledger is authoritative for what was sent and reserved; this
module copies it into the wallet memory per window (`wi_operation_windows`),
so the dashboard (which reads only the wallet memory) shows:

- requests and reserved credits per method, and per outcome (OK or not),
- the window's own credit and request caps (how much of each it used),
- the pass's counts (cache hits, transactions already stored, account lookups
  reused, listings skipped: provider calls avoided),
- billed credits only where the ledger holds a provider-confirmed figure for
  a reservation (`billed_known`); otherwise None, never an estimate.

`sync_window` writes one window (after it ends; idempotent upsert).
`repair` rebuilds every window of a series from the ledger and the journal's
window summaries, then sets each UTC day's `requests`, `credits_reserved` and
`windows` in `wi_operation_days` to the sums of its windows: an idempotent
correction (a second run changes nothing); the ledger itself is only read.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.providerbudget.ledger import SharedBudget
from src.solana.providerbudget.sql import approvals, reservations
from src.solana.wallets.sql import operation_days, operation_windows
from src.solana.wallets.store import insert_ignore

OK_OUTCOMES: Final = frozenset({"OK"})
# The pass report counts that are provider calls avoided (each one a request
# that was not sent because the answer was already known).
AVOIDED_COUNTS: Final = (
    "cache_hits",
    "transactions_known",
    "accounts_reused",
    "ata_listings_skipped",
)
KEPT_COUNTS: Final = (
    *AVOIDED_COUNTS,
    "accounts_requests",
    "listing_requests",
    "transactions_fetched",
    "trades_added",
    "items_done",
    "items_deferred",
    "tx_unsupported",
    "tx_trade",
    "signatures_listed",
)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def ledger_windows(budget: SharedBudget, window_ids: Sequence[str]) -> dict[str, Any]:
    """Per window: its approval (state, caps, times) and its reservations
    grouped by method and outcome (read only)."""
    if not window_ids:
        return {}
    ids = list(window_ids)
    async with budget.sessions() as session:
        heads = (
            await session.execute(
                select(
                    approvals.c.approval_id,
                    approvals.c.state,
                    approvals.c.issued_at,
                    approvals.c.finished_at,
                    approvals.c.credit_limit,
                    approvals.c.request_limit,
                ).where(approvals.c.approval_id.in_(ids))
            )
        ).all()
        usage = (
            await session.execute(
                select(
                    reservations.c.approval_id,
                    reservations.c.method,
                    reservations.c.outcome,
                    func.count(),
                    func.coalesce(func.sum(reservations.c.reserved), 0),
                    func.coalesce(func.sum(reservations.c.expected), 0),
                    func.count(reservations.c.billed),
                    func.sum(reservations.c.billed),
                )
                .where(reservations.c.approval_id.in_(ids))
                .group_by(reservations.c.approval_id, reservations.c.method, reservations.c.outcome)
            )
        ).all()
    found: dict[str, Any] = {
        str(row.approval_id): {
            "state": str(row.state),
            "issued_at": _aware(row.issued_at),
            "finished_at": None if row.finished_at is None else _aware(row.finished_at),
            "credit_limit": int(row.credit_limit),
            "request_limit": int(row.request_limit),
            "by_method": {},
        }
        for row in heads
    }
    for approval_id, method, outcome, count, reserved, expected, billed_n, billed in usage:
        window = found.get(str(approval_id))
        if window is None:
            continue
        entry = window["by_method"].setdefault(
            str(method),
            {
                "requests": 0,
                "reserved": 0,
                "expected": 0,
                "ok": 0,
                "failed": 0,
                "billed_known": 0,
                "billed": None,
            },
        )
        entry["requests"] += int(count)
        entry["reserved"] += int(reserved)
        entry["expected"] += int(expected)
        entry["ok" if outcome in OK_OUTCOMES else "failed"] += int(count)
        if int(billed_n):
            entry["billed_known"] += int(billed_n)
            entry["billed"] = int(entry["billed"] or 0) + int(billed or 0)
    return found


def _row(
    window_id: str,
    series_id: str,
    ledger: Mapping[str, Any],
    *,
    summary: Mapping[str, Any] | None,
    stop_reason: str | None,
    batch_id: UUID | None,
    pass_revision: str | None,
    now: datetime,
    fixture: bool,
) -> dict[str, Any]:
    methods = dict(ledger["by_method"])
    known = sum(int(m["billed_known"]) for m in methods.values())
    counts = {}
    for key in KEPT_COUNTS:
        value = (summary or {}).get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            counts[key] = value
    return {
        "window_id": window_id,
        "series_id": series_id,
        "day": ledger["issued_at"].date(),
        "batch_id": batch_id,
        "state": ledger["state"],
        "issued_at": ledger["issued_at"],
        "finished_at": ledger["finished_at"],
        "credit_limit": ledger["credit_limit"],
        "request_limit": ledger["request_limit"],
        "requests": sum(int(m["requests"]) for m in methods.values()),
        "reserved": sum(int(m["reserved"]) for m in methods.values()),
        "expected": sum(int(m["expected"]) for m in methods.values()),
        "failed_requests": sum(int(m["failed"]) for m in methods.values()),
        "billed_known": known,
        "billed": (sum(int(m["billed"] or 0) for m in methods.values()) if known else None),
        "by_method": methods,
        "counts": counts,
        "stop_reason": None if stop_reason is None else stop_reason[:60],
        "pass_revision": pass_revision,
        "synced_at": now,
        "is_fixture": fixture,
    }


async def _upsert(session: AsyncSession, row: Mapping[str, Any]) -> bool:
    """Insert or replace one window row; True when anything changed. A later
    sync keeps what an earlier one knew of the pass (counts, batch, stop
    reason, pass revision) when it does not know it itself."""
    existing = (
        await session.execute(
            select(operation_windows).where(operation_windows.c.window_id == row["window_id"])
        )
    ).first()
    if existing is None:
        await insert_ignore(session, operation_windows, dict(row), ["window_id"])
        return True
    merged = dict(row)
    for key in ("counts", "batch_id", "stop_reason", "pass_revision"):
        if not merged[key] and getattr(existing, key):
            merged[key] = getattr(existing, key)
    compare = [k for k in merged if k not in ("window_id", "synced_at")]
    if _same({k: getattr(existing, k) for k in compare}, {k: merged[k] for k in compare}):
        return False
    await session.execute(
        update(operation_windows)
        .where(operation_windows.c.window_id == row["window_id"])
        .values(**{k: v for k, v in merged.items() if k != "window_id"})
    )
    return True


def _same(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    def norm(value: Any) -> Any:
        if isinstance(value, datetime):
            return _aware(value).isoformat()
        if isinstance(value, UUID):
            return str(value)
        return value

    return all(norm(a.get(k)) == norm(b.get(k)) for k in b)


async def sync_window(
    budget: SharedBudget,
    sessions: async_sessionmaker[AsyncSession],
    window_id: str,
    *,
    series_id: str,
    summary: Mapping[str, Any] | None,
    stop_reason: str | None,
    batch_id: UUID | None,
    pass_revision: str | None,
    now: datetime,
    fixture: bool,
) -> dict[str, Any] | None:
    """Copy one window's ledger figures and pass counts into the wallet memory."""
    ledger = (await ledger_windows(budget, [window_id])).get(window_id)
    if ledger is None:
        return None
    row = _row(
        window_id,
        series_id,
        ledger,
        summary=summary,
        stop_reason=stop_reason,
        batch_id=batch_id,
        pass_revision=pass_revision,
        now=now,
        fixture=fixture,
    )
    async with sessions.begin() as session:
        await _upsert(session, row)
    return row


def journal_windows(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The window summaries a controller journal holds (WINDOW_STARTED/ENDED)."""
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        window_id = row.get("window_id")
        if not isinstance(window_id, str):
            continue
        entry = found.setdefault(window_id, {})
        if row.get("event") == "WINDOW_STARTED":
            entry["batch_id"] = row.get("batch_id")
        elif row.get("event") == "WINDOW_ENDED":
            summary = row.get("summary")
            entry["summary"] = summary if isinstance(summary, dict) else None
            entry["stop_reason"] = row.get("stop_reason")
    return found


async def repair(
    budget: SharedBudget,
    sessions: async_sessionmaker[AsyncSession],
    *,
    series_id: str,
    journal: Sequence[Mapping[str, Any]],
    apply: bool,
    now: datetime,
    fixture: bool = False,
) -> dict[str, Any]:
    """Rebuild every window row of `series_id` and correct its day figures.
    `apply` False: computes and reports the differences, writes nothing."""
    windows = await budget.approvals_with_prefix(f"{series_id}_W")
    ids = [str(w["approval_id"]) for w in windows]
    ledger = await ledger_windows(budget, ids)
    from_journal = journal_windows(journal)
    rows = []
    for window_id in ids:
        known = from_journal.get(window_id, {})
        batch = known.get("batch_id")
        rows.append(
            _row(
                window_id,
                series_id,
                ledger[window_id],
                summary=known.get("summary"),
                stop_reason=known.get("stop_reason"),
                batch_id=UUID(str(batch)) if batch else None,
                pass_revision=None,
                now=now,
                fixture=fixture,
            )
        )
    by_day: dict[date, dict[str, int]] = defaultdict(
        lambda: {"windows": 0, "requests": 0, "credits_reserved": 0}
    )
    for row in rows:
        figures = by_day[row["day"]]
        figures["windows"] += 1
        figures["requests"] += int(row["requests"])
        figures["credits_reserved"] += int(row["reserved"])
    report: dict[str, Any] = {
        "series_id": series_id,
        "apply": apply,
        "windows": len(rows),
        "window_rows_changed": 0,
        "days": [],
    }
    async with sessions.begin() as session:
        stored = {
            r.day: r
            for r in (
                await session.execute(
                    select(operation_days).where(
                        operation_days.c.kind == "ENRICHMENT",
                        operation_days.c.day.in_(list(by_day)),
                    )
                )
            ).all()
        }
        for day, figures in sorted(by_day.items()):
            day_row = stored.get(day)
            before = (
                None
                if day_row is None
                else {
                    "windows": int(day_row.windows),
                    "requests": int(day_row.requests),
                    "credits_reserved": int(day_row.credits_reserved),
                }
            )
            report["days"].append(
                {
                    "day": day.isoformat(),
                    "before": before,
                    "after": dict(figures),
                    "changed": before is not None and before != figures,
                }
            )
            if apply and day_row is not None and before != figures:
                await session.execute(
                    update(operation_days)
                    .where(operation_days.c.day == day, operation_days.c.kind == "ENRICHMENT")
                    .values(**figures, updated_at=now)
                )
        if apply:
            for row in rows:
                report["window_rows_changed"] += int(await _upsert(session, row))
        else:
            for row in rows:
                existing = (
                    await session.execute(
                        select(operation_windows).where(
                            operation_windows.c.window_id == row["window_id"]
                        )
                    )
                ).first()
                report["window_rows_changed"] += int(existing is None)
    return report


__all__ = [
    "AVOIDED_COUNTS",
    "journal_windows",
    "ledger_windows",
    "repair",
    "sync_window",
]
