"""Analysis throughput: measured, and the pass rules compared on the same data
(RH-WALLET-INTELLIGENCE-OPTIMIZATION-02).

Every figure here is computed from the wallet memory only (no provider call)
and says what it is:

- MEASURED: what the items that finished or are in work actually did — their
  listing pages, transactions stored, trades added — and the reserved credits
  that implies (`RESERVED`: 10 per history request, 1 per account lookup).
- SIMULATED: the same items replayed under the v3 pass rules (`en.PASS_REVISION`):
  listing pages of 1,000 instead of 100, a mint's token program read once for
  every wallet, the per-item bounds (`MAX_LISTED_PER_ITEM`, `MAX_FETCHED_PER_ITEM`)
  deferring what is past them. Same items, same order, same answers: only the
  requests the rules would send differ. What a bound defers (and the trades
  those items gave) is reported, never hidden.
- Scenarios: items, wallets and trades a day at a day budget of reserved
  credits, for the current and the v3 rules, from the per-item costs above.
  A projection under stated assumptions (the item mix stays as measured), not
  a promise. Billed credits are not part of it (the provider states those).
"""

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.wallets import enrichment as en
from src.solana.wallets.history import RESERVED
from src.solana.wallets.sql import enrichment_items

OLD_PAGE_SIZE: Final = 100
LISTING: Final = int(RESERVED["getSignaturesForAddress"])
FETCH: Final = int(RESERVED["getTransaction"])
ACCOUNTS: Final = int(RESERVED["getMultipleAccounts"])
SCENARIO_BUDGETS: Final = (8_000, 12_000, 16_000)
WORKED_STATES: Final = ("DONE", "DEFERRED", "LISTED")


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def item_costs(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Reserved credits the items cost under the old rules (as they ran) and
    would cost under the v3 rules, item by item, in the order they ran."""
    seen_mints: set[str] = set()
    wallet_rounds: set[tuple[str, str]] = set()
    old = {"listing": 0, "fetch": 0, "accounts": 0}
    new = {"listing": 0, "fetch": 0, "accounts": 0}
    deferred = {"items": 0, "trades": 0, en.HISTORY_LARGE: 0, en.FETCH_CAP: 0}
    trades = 0
    for item in sorted(items, key=lambda i: (_utc(i["updated_at"]), str(i["wallet"]))):
        listed, fetched = int(item["listed"]), int(item["fetched"])
        pages = int(item["pages_read"])
        trades += int(item["trades_added"])
        key = (str(item["batch_id"]), str(item["wallet"]))
        mint = str(item["mint"])
        if key not in wallet_rounds:
            wallet_rounds.add(key)
            old["accounts"] += ACCOUNTS
        if mint not in seen_mints:
            new["accounts"] += ACCOUNTS  # at most one lookup per new mint
            seen_mints.add(mint)
        old["listing"] += pages * LISTING
        old["fetch"] += fetched * FETCH
        good = listed - int(item["failed_listed"])
        new_pages = max(1, math.ceil(listed / en.PAGE_SIZE)) if pages else 0
        if good > en.MAX_LISTED_PER_ITEM:
            new["listing"] += LISTING  # the first page shows it is too long
            deferred["items"] += 1
            deferred[en.HISTORY_LARGE] += 1
            deferred["trades"] += int(item["trades_added"])
            continue
        new["listing"] += min(new_pages, pages) * LISTING
        if fetched > en.MAX_FETCHED_PER_ITEM:
            new["fetch"] += en.MAX_FETCHED_PER_ITEM * FETCH
            deferred["items"] += 1
            deferred[en.FETCH_CAP] += 1
            share = en.MAX_FETCHED_PER_ITEM / fetched
            deferred["trades"] += int(int(item["trades_added"]) * (1 - share))
            continue
        new["fetch"] += fetched * FETCH
    old_total, new_total = sum(old.values()), sum(new.values())
    # Work still open on items listed to their start: every listed transaction
    # not yet stored is one more getTransaction under the old rules; the v3
    # bounds stop an item past them.
    remaining_old = remaining_new = 0
    for item in items:
        if str(item["state"]) != "LISTED" or not item.get("reached_start", True):
            continue
        good = int(item["listed"]) - int(item["failed_listed"])
        left = max(0, good - int(item["fetched"]) - int(item.get("known") or 0))
        remaining_old += left * FETCH
        if good <= en.MAX_LISTED_PER_ITEM:
            remaining_new += (
                min(left, max(0, en.MAX_FETCHED_PER_ITEM - int(item["fetched"]))) * FETCH
            )
    return {
        "items": len(items),
        "trades_added": trades,
        "old": {**old, "total": old_total},
        "new": {**new, "total": new_total},
        "deferred_by_bounds": deferred,
        "saving_share": None if not old_total else round(1 - new_total / old_total, 3),
        "open_work": {
            "old": remaining_old,
            "new": remaining_new,
            "avoided": remaining_old - remaining_new,
            "basis": "listed, not yet stored transactions of items in work x 10 reserved",
        },
        # The history requests reserve 10 credits but were billed 1 each in
        # every confirmed run (`src.solana.live.costs`): what v3 would reserve
        # if the reservation followed that measured billing. A cost model
        # decision of its own (needs its approval), shown here as simulation.
        "new_if_reserved_as_billed": new["listing"] // LISTING
        + new["fetch"] // FETCH
        + new["accounts"],
    }


def scenarios(
    costs: Mapping[str, Any],
    *,
    items_per_wallet: float,
    open_items: int,
    budgets: Sequence[int] = SCENARIO_BUDGETS,
) -> list[dict[str, Any]]:
    """Items, wallets and trades a day per day budget, old and v3 rules."""
    count = int(costs["items"])
    if not count:
        return []
    found = []
    trades = int(costs["trades_added"])
    lost = int(costs["deferred_by_bounds"]["trades"])
    for rules, total, kept in (
        ("CURRENT", int(costs["old"]["total"]), trades),
        ("V3", int(costs["new"]["total"]), trades - lost),
        ("V3_RESERVED_AS_BILLED", int(costs["new_if_reserved_as_billed"]), trades - lost),
    ):
        per_item = total / count
        for budget in budgets:
            items_day = budget / per_item if per_item else 0.0
            found.append(
                {
                    "rules": rules,
                    "day_credits": budget,
                    "reserved_per_item": round(per_item, 1),
                    "items_per_day": round(items_day, 1),
                    "wallets_per_day": round(items_day / items_per_wallet, 1)
                    if items_per_wallet
                    else None,
                    "trades_per_day": round(items_day * kept / count, 1),
                    "days_to_clear_queue": round(open_items / items_day, 1) if items_day else None,
                    "basis": "SIMULATED",
                    "needs_approval": rules == "V3_RESERVED_AS_BILLED" or budget > 8_000,
                }
            )
    return found


async def throughput_figures(session: AsyncSession, now: datetime) -> dict[str, Any]:
    """MEASURED per-item costs, the v3 replay and the scenarios (read only)."""
    rows = [
        dict(row._mapping)
        for row in (
            await session.execute(
                select(
                    enrichment_items.c.batch_id,
                    enrichment_items.c.wallet,
                    enrichment_items.c.mint,
                    enrichment_items.c.state,
                    enrichment_items.c.reason,
                    enrichment_items.c.listed,
                    enrichment_items.c.failed_listed,
                    enrichment_items.c.pages_read,
                    enrichment_items.c.fetched,
                    enrichment_items.c.trades_added,
                    enrichment_items.c.known,
                    enrichment_items.c.reached_start,
                    enrichment_items.c.updated_at,
                ).where(
                    enrichment_items.c.state.in_(WORKED_STATES),
                    enrichment_items.c.is_fixture.is_(False),
                )
            )
        ).all()
    ]
    open_rows = (
        await session.execute(
            select(enrichment_items.c.wallet).where(
                enrichment_items.c.state.in_(en.OPEN_STATES),
                enrichment_items.c.is_fixture.is_(False),
            )
        )
    ).all()
    open_items = len(open_rows)
    worked_wallets = {str(r["wallet"]) for r in rows}
    per_wallet = len(rows) / len(worked_wallets) if worked_wallets else 0.0
    by_reason: dict[str, dict[str, int]] = defaultdict(
        lambda: {"items": 0, "listed": 0, "fetched": 0, "trades": 0, "pages": 0}
    )
    for row in rows:
        entry = by_reason[str(row["reason"])]
        entry["items"] += 1
        entry["listed"] += int(row["listed"])
        entry["fetched"] += int(row["fetched"])
        entry["trades"] += int(row["trades_added"])
        entry["pages"] += int(row["pages_read"])
    costs = item_costs(rows)
    return {
        "measured_at": now.isoformat(),
        "basis": "MEASURED item counters (listing pages, transactions stored, trades "
        "added) x reserved credits per method; SIMULATED: the same items under the v3 "
        "pass rules; scenarios assume the measured item mix",
        "items_worked": len(rows),
        "wallets_worked": len(worked_wallets),
        "items_per_wallet": round(per_wallet, 2),
        "open_items": open_items,
        "by_reason": {
            reason: {
                **entry,
                "reserved_per_item": round(
                    (entry["pages"] * LISTING + entry["fetched"] * FETCH) / entry["items"], 1
                ),
            }
            for reason, entry in sorted(by_reason.items())
        },
        "replay": costs,
        "scenarios": scenarios(costs, items_per_wallet=per_wallet, open_items=open_items),
        "pass_revision": en.PASS_REVISION,
    }


__all__ = ["SCENARIO_BUDGETS", "item_costs", "scenarios", "throughput_figures"]
