"""Enrichment of the observed trade histories (RH-WALLET-CONTINUOUS-ENRICHMENT-01).

The recorded curve trades (`wi_trades`) show a wallet's trades only while a
stream pilot followed a curve. A sell without an observed buy, an open
position, a hold time across a recording gap: what is missing is in the
wallet's **associated token account** of that mint — the account every curve
trade of that wallet and mint moves its tokens through. Its signature listing
is short (create, buys, sells, transfers, close) where the wallet's own listing
can run into millions, so the enrichment reads exactly that:

1. **Selection** (`select_wallets`): a bounded queue (20) from the observed
   trades by named, checkable reasons — closed positions, activity over several
   mints, missing cost bases, open positions — spread over trading patterns
   (bot-like, short and long holds, no closed position), plus a comparison
   sample drawn by a seeded hash. Never by result: realized PnL is not a reason.
   The queue is a batch in the existing `wi_analysis_queue`.
2. **Work items** (`wi_enrichment_items`): one per selected wallet and mint,
   ordered by what it can fill (a sell without a buy first). The mint's token
   program is read once (`getMultipleAccounts`, one request per wallet), the
   associated token account derived from it (`address.associated_token_address`).
3. **History**: the token account's signatures, oldest walked back to the
   start (`getSignaturesForAddress`, into the existing `wi_wallet_signatures`),
   then each listed transaction not known yet: a signature already in
   `wi_trades` (from the journals) or in `wi_trade_tx` is never fetched again.
   A fetched transaction (`getTransaction`) gives its curve trades (the same
   decoder as the journals, the same key: one trade is one row whoever saw it),
   its network fee and who paid it, tips to known tip accounts, the wallet's
   token balance change and what kind of movement that was (`wi_trade_tx`);
   its wallet-decoder document goes into the existing transaction cache.
   A transaction this reader cannot read is set aside and named, never guessed.
4. **Checkpoints**: every page and every transaction commits together with its
   item's progress, so a pass that stops anywhere resumes exactly there and
   never pays twice for what it stored.

Every request passes the existing `BudgetedPort` (reserved in the shared
ledger before it is sent, audited as it happens) under one window approval;
the pass is a `WalletAnalyzer` run (claim, deadline, audit, consumption). A
failing wallet or mint counts an attempt and the pass goes on with the next;
after `MAX_ITEM_ATTEMPTS` it is FAILED (isolated, named). Three provider
failures in a row end the pass (`PROVIDER_UNAVAILABLE`): the controller
decides when to try again. A halt (rate limit, refused credentials, an
untrusted clock or answer) ends it at once. Nothing here retries a request.
"""

import hashlib
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import and_, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana import transactions as tx
from src.solana.layouts import LayoutError
from src.solana.live.tradestream import TRADE_DISCRIMINATOR, StreamTrade, decode_trade
from src.solana.programs import PUMP_FUN_PROGRAM, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM
from src.solana.providerbudget.ledger import BudgetRefused
from src.solana.wallets import performance as perf
from src.solana.wallets import pumpamm
from src.solana.wallets.address import (
    ASSOCIATED_TOKEN_PROGRAM,
    SYSTEM_PROGRAM,
    AddressError,
    CurvePoint,
    associated_token_address,
    curve_point,
)
from src.solana.wallets.analysis import (
    UNSUPPORTED_TRANSACTION_VERSION,
    AnalysisRefused,
    BudgetedPort,
    ProviderUnavailable,
    RunStop,
    UnsupportedTransactionVersion,
    WalletAnalyzer,
)
from src.solana.wallets.decoder import DECODER_VERSION, DecodeError, Movement, decode
from src.solana.wallets.history import RESERVED, AnalysisProfile, HistoryError, parse_page
from src.solana.wallets.rules import CHAIN, Finality, canonical_json, digest
from src.solana.wallets.sql import (
    account_discovery,
    analysis_queue,
    analysis_runs,
    enrichment_items,
    token_accounts,
    trade_tx,
    trades,
    tx_cache,
    tx_raw,
    wallet_signatures,
)
from src.solana.wallets.store import SourceSpec, ensure_source, insert_ignore
from src.solana.wallets.trades import trade_row

ORDER: Final = "RH-WALLET-CONTINUOUS-ENRICHMENT-01"
RULES: Final = "wi-enrich-v1"
SELECTION_SEED: Final = "wce01-comparison-sample"
QUEUE_NOTE: Final = f"ENRICHMENT:{RULES}"
SELECTED: Final = 20
COMPARISON: Final = 4  # of SELECTED, drawn by the seeded hash
# The RPC method's own maximum (1..1,000, the provider's reference): one
# request lists a whole ordinary token account; a long one costs a tenth of the
# requests it cost at 100 (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02).
PAGE_SIZE: Final = 1_000
MAX_PAGES_PER_STEP: Final = 2  # listing pages of one item before the next item's turn
MAX_TX_PER_STEP: Final = 6  # transactions of one item before the next item's turn
MAX_ITEM_ATTEMPTS: Final = 3  # consecutive provider failures of one item: then FAILED
MAX_PROVIDER_FAILURES_IN_ROW: Final = 3  # across items: the pass ends
MAX_MINTS_PER_WALLET: Final = 100  # one getMultipleAccounts per wallet
# Per-item cost bounds (the targeted history step of the operation): a token
# account with more listed transactions than this is a bot's or a market
# maker's, and an item that fetched this many transactions without settling
# has given what one item may cost. Both are DEFERRED, named and kept with
# whatever they stored (never dropped, never silently cut): see `DEFERRED_NOTES`.
MAX_LISTED_PER_ITEM: Final = 1_000
MAX_FETCHED_PER_ITEM: Final = 120
HISTORY_LARGE: Final = "HISTORY_LARGE"
FETCH_CAP: Final = "FETCH_CAP"
DEFERRED_NOTES: Final = (HISTORY_LARGE, FETCH_CAP)
# Pass behaviour revision (code, bound by CODE_BOUND; the operation's policy
# names `PASS_RULES` and stays unchanged): v3 = page size 1,000, mint program
# reuse, per-item cost bounds, newest-first fetch of open positions, PumpSwap.
PASS_REVISION: Final = "wi-enrich-pass-v3"
# The pass rules (RH-WALLET-INTELLIGENCE-OPTIMIZATION-01): accounts found from
# known trades, coverage of the known trades, version 1, the raw cache and
# rounds fair between wallets. The selection rules (`RULES`) are unchanged.
PASS_RULES: Final = "wi-enrich-pass-v2"
MAX_TX_VERSION: Final = 1  # verified for the wallet decoder (decoder.MAX_DECODABLE_VERSION)
MAX_DISCOVERIES_PER_ITEM: Final = 3  # known trades read to find a token account
MAX_FOLLOW_UP_WALLETS: Final = 80  # wallets of one follow-up batch
ACCOUNT_ATA: Final = "ATA_DERIVED"
ACCOUNT_FROM_TX: Final = "TRANSACTION_BALANCE"
# A version-0 reader's -32015 marker: such a signature is read again at version 1.
VERSION_REFUSED_V0: Final = UNSUPPORTED_TRANSACTION_VERSION
# Refused at version 1 as well: a newer version, never asked again.
VERSION_REFUSED_V1: Final = f"{UNSUPPORTED_TRANSACTION_VERSION}_ABOVE_1"
PUMP_AMM_PROGRAM: Final = pumpamm.PUMP_AMM_PROGRAM
# The dashboard's names of what could not be read (by cause).
UNREADABLE_CAUSES: Final = (
    "TRANSACTION_VERSION_ABOVE_SUPPORTED",
    "TRANSACTION_VERSION_1_NOT_YET_READ",
    "PUMP_AMM_TRADE_NOT_DECODED",
    "TOKEN_MOVEMENT_BY_ANOTHER_PROGRAM",
    "LOG_TRUNCATED",
    "TRADE_DECODE_FAILED",
    "UNDECODABLE",
    "NOT_FOUND_AT_FINALIZED",
)
OPEN_STATES: Final = ("PENDING", "LISTED")
TERMINAL_STATES: Final = ("DONE", "FAILED", "SKIPPED")
DEFERRED: Final = "DEFERRED"  # not open, not terminal: kept, named, reopenable
TOKEN_PROGRAMS: Final = frozenset({SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM})

# Jito's eight tip accounts (`getTipAccounts`), as QuickNode's documentation
# of that method lists them (read 2026-12-23). A tip to any other service is
# not recognised and stays unknown (named in every result).
TIP_ACCOUNTS: Final = frozenset(
    {
        "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT",
        "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
        "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY",
        "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh",
        "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5",
        "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL",
        "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
        "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
    }
)
TIP_SOURCE: Final = "Jito getTipAccounts (8 accounts; QuickNode documentation, read 2026-12-23)"
# Programs that move no value of their own: a token balance change in a
# transaction of only these (and no curve trade of the wallet) is a transfer.
NO_VALUE_PROGRAMS: Final = frozenset(
    {
        SYSTEM_PROGRAM,
        SPL_TOKEN_PROGRAM,
        TOKEN_2022_PROGRAM,
        ASSOCIATED_TOKEN_PROGRAM,
        "ComputeBudget111111111111111111111111111111",
        "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
        "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
    }
)

# The pass's profile, for the analyzer's run bookkeeping (no hop, no funder).
PROFILE: Final = AnalysisProfile(
    name="TRADE_ENRICH",
    enabled=True,
    max_primary_wallets=SELECTED,
    max_hops=0,
    max_signature_pages=MAX_PAGES_PER_STEP,
    page_size=PAGE_SIZE,
    max_transactions_per_wallet=MAX_TX_PER_STEP,
    max_funders_followed=0,
    max_funder_signature_pages=0,
    max_funder_transactions=0,
    max_duration_seconds=1_800,
    max_attempts_per_wallet=MAX_ITEM_ATTEMPTS,
    max_total_addresses=SELECTED,
)
REAL_SOURCE: Final = SourceSpec(
    source_key="provider:helius-free:trade-enrichment",
    kind="PROVIDER",
    label="Helius Free RPC, trade history enrichment",
    fingerprint=hashlib.sha256(RULES.encode()).hexdigest(),
    provenance={"order": ORDER, "rules": RULES, "tips": TIP_SOURCE},
)
FIXTURE_SOURCE: Final = SourceSpec(
    source_key="fixture:simulated-helius:trade-enrichment",
    kind="FIXTURE",
    label="SYNTHETIC simulated Helius answers (trade enrichment tests)",
    fingerprint=hashlib.sha256(f"fixture:{RULES}".encode()).hexdigest(),
    provenance={"order": ORDER, "rules": RULES},
    is_fixture=True,
)

# Expected new transactions per item by its reason (for the cost estimate):
# the missing buy of a sell without one, a later sell of an open position, the
# create or close transaction of a closed one. Assumptions, not facts.
EXPECTED_NEW_TX: Final = {
    "SELL_WITHOUT_BUY": 1.5,
    "OPEN_POSITION": 1.0,
    "CLOSED_POSITION": 0.5,
    "OTHER": 0.5,
}
ITEM_PRIORITY: Final = {"SELL_WITHOUT_BUY": 3, "OPEN_POSITION": 2, "CLOSED_POSITION": 1, "OTHER": 0}


class EnrichmentRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# -- selection ------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    address: str
    priority: int
    reasons: tuple[str, ...]
    pattern: str
    comparison_sample: bool = False


def pattern_of(performance: Mapping[str, Any]) -> str:
    """The trading pattern a wallet's observed trades show (never its result)."""
    if performance.get("bot_like"):
        return "BOT_LIKE"
    if not performance.get("positions_closed"):
        return "NO_CLOSED_POSITION"
    hold = performance.get("hold_seconds_median")
    return "SHORT_HOLD" if hold is not None and float(hold) <= 60 else "LONG_HOLD"


def reasons_of(performance: Mapping[str, Any]) -> tuple[int, tuple[str, ...]]:
    """Named, checkable reasons and their weights. Realized PnL is never one."""
    weight = 0
    reasons: list[str] = []
    closed = int(performance.get("positions_closed") or 0)
    if closed >= 5:
        weight, reasons = weight + 3, [*reasons, "CLOSED_POSITIONS_5_PLUS"]
    elif closed >= 2:
        weight, reasons = weight + 1, [*reasons, "CLOSED_POSITIONS_2_PLUS"]
    mints = int(performance.get("mints") or 0)
    if mints >= 5:
        weight, reasons = weight + 2, [*reasons, "MINTS_5_PLUS"]
    elif mints >= 3:
        weight, reasons = weight + 1, [*reasons, "MINTS_3_PLUS"]
    if int(performance.get("sells_without_buy") or 0):
        weight, reasons = weight + 3, [*reasons, "MISSING_COST_BASIS"]
    if int(performance.get("positions_open") or 0):
        weight, reasons = weight + 1, [*reasons, "OPEN_POSITIONS"]
    return weight, tuple(reasons)


def sample_key(address: str, seed: str = SELECTION_SEED) -> str:
    return hashlib.sha256(f"{seed}:{address}".encode()).hexdigest()


def select_wallets(
    performances: Iterable[Mapping[str, Any]],
    *,
    count: int = SELECTED,
    comparison: int = COMPARISON,
    seed: str = SELECTION_SEED,
    exclude: frozenset[str] = frozenset(),
) -> list[Candidate]:
    """`count - comparison` wallets by reasons, spread over the patterns
    (round robin, highest weight first, then most trades, then address), and
    `comparison` wallets by the seeded hash from the rest. Deterministic."""
    if not 0 <= comparison <= count:
        raise ValueError("The comparison sample is part of the selection")
    pool: list[tuple[Candidate, int]] = []
    for item in performances:
        address = str(item["address"])
        if address in exclude:
            continue
        try:
            if curve_point(address) is CurvePoint.OFF_CURVE:
                continue  # cannot sign: never a trader's own key
        except AddressError:
            continue
        weight, reasons = reasons_of(item)
        pool.append((Candidate(address, weight, reasons, pattern_of(item)), int(item["trades"])))
    by_pattern: dict[str, list[tuple[Candidate, int]]] = defaultdict(list)
    for candidate, trades_seen in pool:
        if candidate.priority > 0:
            by_pattern[candidate.pattern].append((candidate, trades_seen))
    for items in by_pattern.values():
        items.sort(key=lambda pair: (-pair[0].priority, -pair[1], pair[0].address))
    chosen: list[Candidate] = []
    primary = count - comparison
    patterns = sorted(by_pattern)
    while len(chosen) < primary and any(by_pattern[p] for p in patterns):
        for pattern in patterns:
            if by_pattern[pattern] and len(chosen) < primary:
                chosen.append(by_pattern[pattern].pop(0)[0])
    taken = {item.address for item in chosen}
    rest = sorted(
        (c for c, _ in pool if c.address not in taken), key=lambda c: sample_key(c.address, seed)
    )
    for candidate in rest[: count - len(chosen)]:
        chosen.append(
            Candidate(
                candidate.address,
                candidate.priority,
                (*candidate.reasons, "COMPARISON_SAMPLE"),
                candidate.pattern,
                comparison_sample=True,
            )
        )
    return chosen


def item_reason(book: Mapping[str, Any]) -> str:
    if int(book.get("sells_without_buy") or 0):
        return "SELL_WITHOUT_BUY"
    if int(book.get("open_tokens") or 0):
        return "OPEN_POSITION"
    if int(book.get("closed_positions") or 0):
        return "CLOSED_POSITION"
    return "OTHER"


async def _observed(session: AsyncSession, *, fixture: bool) -> dict[str, list[Mapping[Any, Any]]]:
    rows = (
        await session.execute(
            select(trades)
            .where(trades.c.chain == CHAIN, trades.c.is_fixture.is_(fixture))
            .order_by(trades.c.wallet, trades.c.slot, trades.c.signature, trades.c.event_index)
        )
    ).all()
    by_wallet: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for row in rows:
        by_wallet[str(row.wallet)].append(row._mapping)
    return by_wallet


def _wallet_doc(candidate: Candidate, performance: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "address": candidate.address,
        "priority": candidate.priority,
        "reasons": list(candidate.reasons),
        "pattern": candidate.pattern,
        "comparison_sample": candidate.comparison_sample,
        "trades": int(performance["trades"]),
        "mints": int(performance["mints"]),
        "positions_closed": int(performance["positions_closed"]),
        "positions_open": int(performance["positions_open"]),
        "sells_without_buy": int(performance["sells_without_buy"]),
    }


def _selection_rule(count: int, comparison: int) -> str:
    return (
        f"{count - comparison} by named reasons (closed positions, mints, missing cost "
        f"basis, open positions) spread over trading patterns; {comparison} by a seeded "
        f"hash ({SELECTION_SEED}); never by result"
    )


async def _selected_before(session: AsyncSession) -> frozenset[str]:
    """Every wallet of an earlier enrichment batch (open or done)."""
    rows = (
        await session.execute(
            select(analysis_queue.c.address).where(
                analysis_queue.c.note.startswith(QUEUE_NOTE, autoescape=True)
            )
        )
    ).scalars()
    return frozenset(str(row) for row in rows)


async def preview_batch(
    sessions: async_sessionmaker[AsyncSession],
    *,
    fixture: bool = False,
    count: int = SELECTED,
    comparison: int = COMPARISON,
    follow_up: bool = False,
) -> dict[str, Any]:
    """The selection and its expected provider work, read only (nothing written).
    `follow_up`: the next batch, from wallets in no earlier batch."""
    async with sessions() as session:
        observed = await _observed(session, fixture=fixture)
        exclude = await _selected_before(session) if follow_up else frozenset()
    performances = {a: perf.wallet_performance(a, rows) for a, rows in observed.items()}
    chosen = select_wallets(
        performances.values(), count=count, comparison=comparison, exclude=exclude
    )
    reasons: dict[str, int] = defaultdict(int)
    for candidate in chosen:
        for book in performances[candidate.address]["by_mint"][:MAX_MINTS_PER_WALLET]:
            reasons[item_reason(book)] += 1
    items = sum(reasons.values())
    expected_tx = sum(EXPECTED_NEW_TX[reason] * n for reason, n in reasons.items())
    reserved = (
        len(chosen) * RESERVED["getMultipleAccounts"]
        + items * RESERVED["getSignaturesForAddress"]
        + expected_tx * RESERVED["getTransaction"]
    )
    return {
        "rules": RULES,
        "selection_rule": _selection_rule(count, comparison),
        "candidates": len(performances),
        "excluded_earlier_batches": len(exclude),
        "wallets": [_wallet_doc(c, performances[c.address]) for c in chosen],
        "items": items,
        "items_by_reason": dict(sorted(reasons.items())),
        "cost": {
            "accounts_requests": len(chosen),
            "listing_requests_minimum": items,
            "transactions_expected": round(expected_tx, 1),
            "requests_expected": round(len(chosen) + items + expected_tx, 1),
            "reserved_credits_expected": round(reserved),
            "billed_credits_expected": round(len(chosen) + items + expected_tx),
            "assumptions": {
                "new_transactions_per_item": dict(EXPECTED_NEW_TX),
                "listing_pages_per_item": f"1 ({PAGE_SIZE} signatures)",
                "reserved_per_method": dict(RESERVED),
                "billed_per_request": 1,
            },
        },
    }


async def prepare_batch(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    fixture: bool = False,
    count: int = SELECTED,
    comparison: int = COMPARISON,
    follow_up: bool = False,
) -> dict[str, Any]:
    """A new queue batch and its work items (nothing is called). Refused while
    an earlier enrichment batch still has open items, unless `follow_up`: a
    further batch from wallets in no earlier batch, worked only by a series
    that binds it (the earlier series' batch stays exactly as approved)."""
    if follow_up and not 1 <= count <= MAX_FOLLOW_UP_WALLETS:
        raise EnrichmentRefused("FOLLOW_UP_COUNT_OUT_OF_RANGE")
    if not follow_up and count != SELECTED:
        raise EnrichmentRefused("FIRST_BATCH_COUNT_FIXED")
    async with sessions.begin() as session:
        open_items = (
            await session.execute(
                select(func.count())
                .select_from(enrichment_items)
                .where(
                    enrichment_items.c.state.in_(OPEN_STATES),
                    enrichment_items.c.is_fixture.is_(fixture),
                )
            )
        ).scalar_one()
        if open_items and not follow_up:
            raise EnrichmentRefused("ENRICHMENT_BATCH_OPEN")
        observed = await _observed(session, fixture=fixture)
        exclude = await _selected_before(session) if follow_up else frozenset()
        performances = {a: perf.wallet_performance(a, rows) for a, rows in observed.items()}
        chosen = select_wallets(
            performances.values(), count=count, comparison=comparison, exclude=exclude
        )
        if not chosen:
            raise EnrichmentRefused("NO_OBSERVED_TRADES")
        batch = uuid4()
        items = 0
        for rank, candidate in enumerate(chosen):
            await session.execute(
                analysis_queue.insert().values(
                    id=uuid4(),
                    batch_id=batch,
                    chain=CHAIN,
                    address=candidate.address,
                    priority=candidate.priority,
                    reasons=[*candidate.reasons, f"PATTERN:{candidate.pattern}"],
                    comparison_sample=candidate.comparison_sample,
                    state="QUEUED",
                    note=QUEUE_NOTE,
                    enqueued_at=now,
                    updated_at=now,
                )
            )
            books = performances[candidate.address]["by_mint"][:MAX_MINTS_PER_WALLET]
            for book in books:
                reason = item_reason(book)
                await session.execute(
                    enrichment_items.insert().values(
                        batch_id=batch,
                        wallet=candidate.address,
                        mint=book["mint"],
                        # Higher first: the item's reason, then the wallet's rank.
                        priority=ITEM_PRIORITY[reason] * 1_000 + (count - rank),
                        reason=reason,
                        state="PENDING",
                        attempts=0,
                        reached_start=False,
                        pages_read=0,
                        listed=0,
                        fetched=0,
                        known=0,
                        trades_added=0,
                        unsupported=0,
                        failed_listed=0,
                        updated_at=now,
                        is_fixture=fixture,
                    )
                )
                items += 1
    return {
        "batch_id": str(batch),
        "rules": RULES,
        "wallets": [_wallet_doc(c, performances[c.address]) for c in chosen],
        "items": items,
        "selection_rule": _selection_rule(count, comparison),
        "candidates": len(performances),
    }


MEASURED_MIN_ITEMS: Final = 10  # finished items of a reason before its measured rate is used


async def measured_rates(sessions: async_sessionmaker[AsyncSession]) -> dict[str, dict[str, Any]]:
    """Per item reason, what finished items really took (RH-PERMANENT-WALLET-
    INTELLIGENCE-01): fetched transactions and listing pages per DONE item.
    The first estimate assumed 0.5-1.5 new transactions per item; reading one
    token account returns its whole history for the mint (every buy and sell
    not stored yet), measured about ten times that."""
    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    enrichment_items.c.reason,
                    func.count(),
                    func.sum(enrichment_items.c.fetched),
                    func.sum(enrichment_items.c.pages_read),
                )
                .where(enrichment_items.c.state == "DONE")
                .group_by(enrichment_items.c.reason)
            )
        ).all()
    return {
        str(reason): {
            "items": int(count),
            "transactions_per_item": round(float(fetched or 0) / count, 2),
            "pages_per_item": round(float(pages or 0) / count, 2),
        }
        for reason, count, fetched, pages in rows
        if count
    }


async def cost_plan(sessions: async_sessionmaker[AsyncSession], batch: UUID) -> dict[str, Any]:
    """The expected provider work of a batch's open items (assumptions named).

    Reserved credits per method as the ledger reserves them (`RESERVED`:
    getMultipleAccounts 1, getSignaturesForAddress and getTransaction 10 each,
    the higher of two documented figures); billed: about one per answered
    request, as every operator statement so far showed. Transactions and
    listing pages per item: the measured rate of finished items of the same
    reason once there are `MEASURED_MIN_ITEMS` of them, else the first
    assumption (`EXPECTED_NEW_TX`, one page)."""
    async with sessions() as session:
        rows = (
            await session.execute(
                select(enrichment_items).where(
                    enrichment_items.c.batch_id == batch,
                    enrichment_items.c.state.in_(OPEN_STATES),
                )
            )
        ).all()
    measured = await measured_rates(sessions)

    def rate(reason: str) -> tuple[float, float, str]:
        found = measured.get(reason)
        if found is not None and found["items"] >= MEASURED_MIN_ITEMS:
            pages = max(1.0, float(found["pages_per_item"]))
            return float(found["transactions_per_item"]), pages, f"MEASURED({found['items']})"
        return EXPECTED_NEW_TX[reason], 1.0, "ASSUMED"

    accounts = len({row.wallet for row in rows if row.token_program is None})
    listings = sum(rate(str(row.reason))[1] for row in rows if not row.reached_start)
    expected_tx = sum(rate(str(row.reason))[0] for row in rows)
    assumed_tx = sum(EXPECTED_NEW_TX[str(row.reason)] for row in rows)
    reserved = (
        accounts * RESERVED["getMultipleAccounts"]
        + listings * RESERVED["getSignaturesForAddress"]
        + expected_tx * RESERVED["getTransaction"]
    )
    return {
        "items": len(rows),
        "accounts_requests": accounts,
        "listing_requests_minimum": round(listings, 1),
        "transactions_expected": round(expected_tx, 1),
        "transactions_assumed_first_model": round(assumed_tx, 1),
        "requests_expected": round(accounts + listings + expected_tx, 1),
        "reserved_credits_expected": round(reserved),
        "billed_credits_expected": round(accounts + listings + expected_tx),
        "assumptions": {
            "new_transactions_per_item": dict(EXPECTED_NEW_TX),
            "listing_pages_per_item": f"1 ({PAGE_SIZE} signatures)",
            "reserved_per_method": dict(RESERVED),
            "billed_per_request": 1,
        },
        "measured": measured,
        "basis_by_reason": {reason: rate(reason)[2] for reason in EXPECTED_NEW_TX},
    }


# -- one fetched transaction -------------------------------------------------------


@dataclass(frozen=True)
class TxFacts:
    signature: str
    slot: int
    block_time: datetime | None
    success: bool
    fee_payer: str
    network_fee: int | None
    wallet_paid_fee: bool
    tips: int
    tip_accounts: tuple[str, ...]
    classification: str
    token_delta: int
    trades: tuple[StreamTrade, ...]  # every curve trade of the transaction
    wallet_trades: int  # of them, the wallet's of this mint
    detail: dict[str, Any] = field(default_factory=dict)
    version: str = "legacy"  # "legacy", "0" or "1"
    # Token accounts of this mint the transaction's token balances name with
    # this wallet as owner (pre- or post-balance): attested, not derived.
    owned_accounts: tuple[str, ...] = ()
    # PumpSwap trades of the transaction (`pumpamm.read_amm`), any wallet.
    amm_trades: tuple[pumpamm.AmmTrade, ...] = ()


def _token_amount(entry: object) -> int | None:
    if not isinstance(entry, Mapping):
        return None
    ui = entry.get("uiTokenAmount")
    amount = ui.get("amount") if isinstance(ui, Mapping) else None
    if not isinstance(amount, str) or not amount.isdigit():
        return None
    return int(amount)


def token_delta(meta: Mapping[str, Any], wallet: str, mint: str) -> int:
    """The wallet's change of `mint` in this transaction (pre/postTokenBalances)."""

    def total(key: str) -> int:
        value = 0
        for entry in meta.get(key) or []:
            if (
                isinstance(entry, Mapping)
                and entry.get("owner") == wallet
                and entry.get("mint") == mint
            ):
                amount = _token_amount(entry)
                if amount is None:
                    raise DecodeError("token balance without an integer amount")
                value += amount
        return value

    return total("postTokenBalances") - total("preTokenBalances")


def trade_facts(
    raw: Mapping[str, Any],
    *,
    wallet: str,
    mint: str,
    finality: str,
    received_at: datetime,
    is_fixture: bool,
    max_version: int = 0,
) -> tuple[TxFacts, dict[str, Any]]:
    """What one `getTransaction` answer shows for (wallet, mint), and its
    wallet-decoder document for the cache. DecodeError: not readable here.
    `max_version`: the version the answer was asked at (1: version 1 read in
    its verified shape, see `decoder.MAX_DECODABLE_VERSION`)."""
    decoded = decode(
        raw,
        finality=finality,
        received_at=received_at,
        is_fixture=is_fixture,
        max_version=max_version,
    )
    try:
        envelope = tx.from_get_transaction(raw, received_at=received_at, is_fixture=is_fixture)
    except tx.PayloadError as error:
        raise DecodeError(str(error)) from error
    meta = raw.get("meta")
    if not isinstance(meta, Mapping):
        raise DecodeError("missing meta")
    detail: dict[str, Any] = {}
    found: list[StreamTrade] = []
    rejected = 0
    truncated = False
    if not envelope.failed:
        extraction = tx.extract_events(envelope)
        truncated = tx.LOG_TRUNCATED in extraction.flags
        if extraction.flags:
            detail["log_flags"] = list(extraction.flags)
        for event in extraction.events:
            # Log events only: their order is the journals' event index, so a
            # trade seen in a journal and fetched here has one key.
            if event.carrier is not tx.Carrier.LOG_DATA:
                continue
            if event.program_id != PUMP_FUN_PROGRAM or event.payload[:8] != TRADE_DISCRIMINATOR:
                continue
            try:
                found.append(
                    decode_trade(
                        event,
                        signature=envelope.signature,
                        slot=envelope.slot,
                        received_at=received_at,
                    )
                )
            except (LayoutError, ValueError, KeyError, OverflowError):
                rejected += 1
    if truncated:
        found = []  # an incomplete log: its event order cannot be trusted
    delta = token_delta(meta, wallet, mint)
    mine = sum(1 for trade in found if trade.trader == wallet and trade.mint == mint)
    # PumpSwap (the migrated pool): its own events, never a curve trade.
    amm = pumpamm.read_amm(envelope)
    amm_mine = amm.of(wallet, mint)
    if amm_mine and not truncated:
        curve_net = sum(
            (t.token_amount if t.side.value == "BUY" else -t.token_amount)
            for t in found
            if t.trader == wallet and t.mint == mint
        )
        amm_net = sum((t.token_amount if t.side == "BUY" else -t.token_amount) for t in amm_mine)
        if curve_net + amm_net != delta:
            # The pool trades do not explain the wallet's token change: not counted.
            detail["amm_problem"] = "PUMP_AMM_DELTA_UNEXPLAINED"
            amm_mine = ()
    else:
        amm_mine = ()
    if amm.problems:
        detail["amm_problems"] = list(amm.problems)
    amm_liquidity = sorted({item.kind for item in amm.liquidity if item.user == wallet})
    tips = [
        t
        for t in decoded.transfers
        if t.movement is Movement.SOL_TRANSFER
        and t.source == wallet
        and t.target_account in TIP_ACCOUNTS
    ]
    programs = sorted({item.program_id for item in envelope.instructions or ()})
    if amm_mine:
        detail["venue"] = pumpamm.VENUE
        detail["amm_decoder"] = pumpamm.DECODER
    if envelope.failed:
        kind = "FAILED"
    elif truncated or rejected:
        kind = "UNSUPPORTED"
        detail["reason"] = "LOG_TRUNCATED" if truncated else "TRADE_DECODE_FAILED"
    elif mine or amm_mine:
        kind = "TRADE"
    elif delta == 0:
        kind = "NO_TOKEN_CHANGE"
    elif amm_liquidity:
        # A deposit into or a withdrawal from a PumpSwap pool: no trade.
        kind = "LIQUIDITY"
        detail["venue"] = pumpamm.VENUE
        detail["liquidity"] = amm_liquidity
    elif set(programs) <= NO_VALUE_PROGRAMS and not decoded.unsupported:
        kind = "TRANSFER_IN" if delta > 0 else "TRANSFER_OUT"
    else:
        kind = "UNSUPPORTED"
        detail["reason"] = "TOKEN_MOVEMENT_BY_ANOTHER_PROGRAM"
        detail["programs"] = [p for p in programs if p not in NO_VALUE_PROGRAMS][:8]
        if PUMP_AMM_PROGRAM in programs:
            # A trade on the migrated pool: no verified decoder here yet.
            detail["venue"] = "PUMP_AMM"
    if decoded.fee is None:
        detail["network_fee"] = "NOT_IN_ANSWER"
    facts = TxFacts(
        signature=decoded.signature,
        slot=decoded.slot,
        block_time=decoded.block_time,
        success=decoded.success,
        fee_payer=decoded.fee_payer,
        network_fee=decoded.fee,
        wallet_paid_fee=decoded.fee is not None and decoded.fee_payer == wallet,
        tips=sum(t.amount_raw for t in tips),
        tip_accounts=tuple(sorted({t.target_account for t in tips})),
        classification=kind,
        token_delta=delta,
        trades=tuple(found),
        wallet_trades=mine + len(amm_mine),
        amm_trades=tuple(amm_mine),
        detail=detail,
        version=decoded.version,
        owned_accounts=tuple(
            sorted(
                {
                    account
                    for account, owned_mint, owner in decoded.token_owners
                    if owned_mint == mint and owner == wallet
                }
            )
        ),
    )
    return facts, decoded.document()


async def known_token_programs(
    session: AsyncSession, mints: Sequence[str], *, fixture: bool
) -> dict[str, str]:
    """The token program already read for each of `mints` (any batch, any
    wallet): an item's resolved `token_program` or a token account's. Only a
    token program counts (a mint not found or owned by something else is read
    again)."""
    if not mints:
        return {}
    found: dict[str, str] = {}
    for column_mint, column_program, fixture_column in (
        (enrichment_items.c.mint, enrichment_items.c.token_program, enrichment_items.c.is_fixture),
        (token_accounts.c.mint, token_accounts.c.token_program, token_accounts.c.is_fixture),
    ):
        rows = (
            await session.execute(
                select(column_mint, column_program)
                .where(
                    column_mint.in_(list(mints)),
                    column_program.in_(sorted(TOKEN_PROGRAMS)),
                    fixture_column.is_(fixture),
                )
                .distinct()
            )
        ).all()
        for mint, program in rows:
            if found.setdefault(str(mint), str(program)) != str(program):
                found[str(mint)] = ""  # two programs on record: read it again
    return {mint: program for mint, program in found.items() if program}


# -- the pass -----------------------------------------------------------------------


@dataclass
class PassReport:
    run_id: UUID
    approval_id: str
    batch_id: UUID
    stop_reason: str | None = None
    counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    items_touched: set[tuple[str, str]] = field(default_factory=set)
    failed_items: list[dict[str, str]] = field(default_factory=list)
    exhausted: bool = False  # no open item left
    local_finish_seconds: float | None = None
    retry_after_seconds: int | None = None  # a 429's Retry-After, for the cooldown
    provider_clock: dict[str, int] = field(default_factory=dict)
    # Read by the analyzer's closing work (`RunReport` shape).
    results: list[Any] = field(default_factory=list)
    not_reached: list[str] = field(default_factory=list)
    planned: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "kind": "TRADE_ENRICHMENT",
            "rules": RULES,
            "pass_rules": PASS_RULES,
            "retry_after_seconds": self.retry_after_seconds,
            "batch_id": str(self.batch_id),
            "items_touched": len(self.items_touched),
            "failed_items": self.failed_items[:20],
            "exhausted": self.exhausted,
            "stop_reason": self.stop_reason,
            "provider_clock": dict(sorted(self.provider_clock.items())),
            **{key: int(value) for key, value in sorted(self.counts.items())},
        }


ProgressHook = Callable[[str, str], Awaitable[None]]


class EnrichmentPass(WalletAnalyzer):
    """One budgeted pass over a batch's open items, under one window approval."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        port: BudgetedPort,
        *,
        batch_id: UUID,
        source: SourceSpec,
        ledger_id: UUID | None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] | None = None,
        duration_seconds: int | None = None,
        stop_requested: Callable[[], bool | str | None] | None = None,
        on_progress: ProgressHook | None = None,
    ) -> None:
        extra: dict[str, Any] = {} if monotonic is None else {"monotonic": monotonic}
        super().__init__(
            sessions,
            port,
            profile=PROFILE,
            source=source,
            ledger_id=ledger_id,
            finality=Finality.FINALIZED,
            clock=clock,
            duration_seconds=duration_seconds,
            stop_requested=stop_requested,
            **extra,
        )
        self.batch_id = batch_id
        self.on_progress = on_progress
        self._enrichment: PassReport | None = None

    # -- run ---------------------------------------------------------------------

    async def _assert_real_memory(self) -> None:
        """Also no synthetic enrichment data in a real memory (fail closed)."""
        await super()._assert_real_memory()
        async with self.sessions() as session:
            for table in (enrichment_items, trade_tx, tx_raw, token_accounts, account_discovery):
                found = (
                    await session.execute(
                        select(func.count()).select_from(table).where(table.c.is_fixture.is_(True))
                    )
                ).scalar_one()
                if found:
                    raise AnalysisRefused("FIXTURE_DATA_IN_REAL_MEMORY")

    async def run_items(self) -> PassReport:
        report = PassReport(
            run_id=uuid4(), approval_id=self.port.approval_id, batch_id=self.batch_id
        )
        self._enrichment = report
        if not self.source.is_fixture:
            await self._assert_real_memory()
        try:
            await self._open_run(report, self._now())  # type: ignore[arg-type]
        except IntegrityError:  # a concurrent pass took the approval first
            raise BudgetRefused("APPROVAL_ALREADY_USED_IN_THIS_MEMORY") from None
        self._report = report  # type: ignore[assignment]
        self.port.sink = self._audit
        self.port.closed = self._closed
        self._deadline = float("-inf")
        try:
            try:
                await self._start_window()
            except BudgetRefused as refused:
                report.stop_reason = f"BUDGET:{refused.code}"
            if report.stop_reason is None:
                await self._reopen(report)
                await self._loop(report)
        except Exception as error:
            report.stop_reason = f"ERROR:{type(error).__name__}"
            await self._finish_bounded(report, self.batch_id, failed=True)  # type: ignore[arg-type]
            raise
        await self._finish_bounded(report, self.batch_id)  # type: ignore[arg-type]
        return report

    async def _open_items(self) -> list[Any]:
        async with self.sessions() as session:
            return list(
                (
                    await session.execute(
                        select(enrichment_items)
                        .where(
                            enrichment_items.c.batch_id == self.batch_id,
                            enrichment_items.c.state.in_(OPEN_STATES),
                            enrichment_items.c.is_fixture.is_(self.source.is_fixture),
                        )
                        .order_by(
                            enrichment_items.c.priority.desc(),
                            enrichment_items.c.updated_at,
                            enrichment_items.c.wallet,
                            enrichment_items.c.mint,
                        )
                    )
                ).all()
            )

    @staticmethod
    def round_of(items: Sequence[Any]) -> list[Any]:
        """One round: one item per wallet (its highest priority, then the one
        served longest ago), wallets ordered by when their item was last served.
        A wallet with many items or a long history gets one bounded step per
        round like every other; none waits for another to finish."""
        first: dict[str, Any] = {}
        for item in items:  # already priority first, then least recently served
            first.setdefault(str(item.wallet), item)
        return sorted(first.values(), key=lambda item: (_utc(item.updated_at), str(item.wallet)))

    async def _loop(self, report: PassReport) -> None:
        in_row = 0
        while report.stop_reason is None:
            items = await self._open_items()
            if not items:
                report.exhausted = True
                return
            progressed = False
            report.counts["rounds"] += 1
            for item in self.round_of(items):
                if (reason := self._closed()) is not None:
                    report.stop_reason = reason
                    return
                try:
                    moved = await self._step(item, report)
                except BudgetRefused as refused:
                    report.stop_reason = f"BUDGET:{refused.code}"
                    return
                except RunStop as stop:  # a stop, the deadline or a provider halt
                    report.stop_reason = stop.reason
                    retry = getattr(stop, "retry_after_seconds", None)
                    if isinstance(retry, int) and not isinstance(retry, bool):
                        report.retry_after_seconds = retry
                    return
                except (ProviderUnavailable, HistoryError) as error:
                    in_row += 1
                    report.counts["provider_failures"] += 1
                    await self._item_failed(item, str(error)[:120], report)
                    progressed = True
                    if in_row >= MAX_PROVIDER_FAILURES_IN_ROW:
                        report.stop_reason = "PROVIDER_UNAVAILABLE"
                        return
                    continue
                in_row = 0
                progressed = progressed or moved
            if not progressed:
                # Nothing could move (every open item waits on something this
                # pass cannot change): stop instead of spinning.
                report.stop_reason = "NO_PROGRESS"
                return

    # -- reopening what the first pass rules left unanswered ---------------------

    async def _reopen(self, report: PassReport) -> None:
        """Items settled under the first pass rules (no account record) whose
        known trades their associated token account did not cover go back to
        LISTED: the coverage step then looks for the account the wallet
        actually used. Each item at most once (its account record marks it)."""
        async with self.sessions.begin() as session:
            done = (
                await session.execute(
                    select(enrichment_items).where(
                        enrichment_items.c.batch_id == self.batch_id,
                        enrichment_items.c.state == "DONE",
                        enrichment_items.c.token_account.is_not(None),
                        enrichment_items.c.is_fixture.is_(self.source.is_fixture),
                    )
                )
            ).all()
            for item in done:
                recorded = (
                    await session.execute(
                        select(func.count())
                        .select_from(token_accounts)
                        .where(
                            token_accounts.c.batch_id == self.batch_id,
                            token_accounts.c.wallet == item.wallet,
                            token_accounts.c.mint == item.mint,
                        )
                    )
                ).scalar_one()
                if recorded:
                    continue
                covered, known = await self._coverage(session, item, [str(item.token_account)])
                await self._record_account(
                    session,
                    item,
                    str(item.token_account),
                    source=ACCOUNT_ATA,
                    state="READ" if int(item.listed) else "EMPTY",
                    listed=int(item.listed),
                    pages=int(item.pages_read),
                    covered=covered,
                )
                refused_v0 = (
                    await session.execute(
                        select(func.count())
                        .select_from(wallet_signatures)
                        .where(
                            wallet_signatures.c.chain == CHAIN,
                            wallet_signatures.c.address == str(item.token_account),
                            wallet_signatures.c.decode_error == VERSION_REFUSED_V0,
                        )
                    )
                ).scalar_one()
                if covered < known or refused_v0:
                    # Not covered, or holding transactions a version-0 read
                    # refused (version 1 is read now): open again.
                    await session.execute(
                        update(enrichment_items)
                        .where(*self._item_key(item))
                        .values(state="LISTED", note=None, updated_at=self._now())
                    )
                    await session.execute(
                        update(analysis_queue)
                        .where(
                            analysis_queue.c.batch_id == self.batch_id,
                            analysis_queue.c.address == str(item.wallet),
                            analysis_queue.c.state == "DONE",
                        )
                        .values(state="QUEUED", note=QUEUE_NOTE, updated_at=self._now())
                    )
                    report.counts["items_reopened"] += 1

    # -- one bounded step of one item ---------------------------------------------

    def _item_key(self, item: Any) -> tuple[Any, ...]:
        return (
            enrichment_items.c.batch_id == self.batch_id,
            enrichment_items.c.wallet == str(item.wallet),
            enrichment_items.c.mint == str(item.mint),
        )

    async def _step(self, item: Any, report: PassReport) -> bool:
        wallet, mint = str(item.wallet), str(item.mint)
        report.items_touched.add((wallet, mint))
        if item.token_account is None:
            await self._resolve_accounts(wallet, report)
            return True
        if await self._bounded(item, report):
            return True
        moved = False
        if not item.reached_start:
            if await self._prefers_discovery(item):
                # The wallet's associated accounts held none of its known trades
                # before: find the account from a known trade first.
                moved = await self._skip_to_discovery(item, report)
            else:
                await self._list(item, report)
                moved = True
            item = await self._reload(item)
            if await self._bounded(item, report):
                return True  # the listing showed it past a bound: no fetch
        fetched = 0
        if item.reached_start:
            fetched = await self._fetch(item, report)
        settled = await self._settle_item(wallet, mint, report)
        moved = moved or fetched > 0 or settled
        if self.on_progress is not None:
            await self.on_progress(wallet, mint)
        return moved

    async def _bounded(self, item: Any, report: PassReport) -> bool:
        """Defer an item past its cost bounds (`MAX_LISTED_PER_ITEM`,
        `MAX_FETCHED_PER_ITEM`) while it still has work open."""
        listed = int(item.listed) - int(item.failed_listed)
        note = None
        if listed > MAX_LISTED_PER_ITEM or (
            not item.reached_start and int(item.listed) >= MAX_LISTED_PER_ITEM
        ):
            note = HISTORY_LARGE
        elif int(item.fetched) >= MAX_FETCHED_PER_ITEM:
            note = FETCH_CAP
        if note is None:
            return False
        async with self.sessions.begin() as session:
            await session.execute(
                update(enrichment_items)
                .where(*self._item_key(item), enrichment_items.c.state.in_(OPEN_STATES))
                .values(state=DEFERRED, note=note, updated_at=self._now())
            )
        report.counts["items_deferred"] += 1
        report.counts[f"items_deferred_{note.lower()}"] += 1
        return True

    async def _reload(self, item: Any) -> Any:
        async with self.sessions() as session:
            return (
                await session.execute(select(enrichment_items).where(*self._item_key(item)))
            ).one()

    async def _prefers_discovery(self, item: Any) -> bool:
        """True for a not yet listed associated account of a wallet whose
        associated accounts were empty or held none of its known trades, and
        none held any: listing another would most likely be empty again."""
        if int(item.pages_read) or item.oldest_signature is not None:
            return False
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(token_accounts.c.state, token_accounts.c.known_covered).where(
                        token_accounts.c.batch_id == self.batch_id,
                        token_accounts.c.wallet == str(item.wallet),
                        token_accounts.c.source == ACCOUNT_ATA,
                        token_accounts.c.state.in_(("READ", "EMPTY")),
                    )
                )
            ).all()
            current = (
                await session.execute(
                    select(token_accounts.c.source).where(
                        token_accounts.c.batch_id == self.batch_id,
                        token_accounts.c.wallet == str(item.wallet),
                        token_accounts.c.mint == str(item.mint),
                        token_accounts.c.account == str(item.token_account),
                    )
                )
            ).scalar_one_or_none()
        if current == ACCOUNT_FROM_TX:
            return False
        empty = sum(1 for row in rows if int(row.known_covered) == 0)
        useful = sum(1 for row in rows if int(row.known_covered) > 0)
        return empty >= 1 and useful == 0

    async def _skip_to_discovery(self, item: Any, report: PassReport) -> bool:
        """Leave the associated account unread (recorded as such) and let the
        coverage step find the wallet's account from a known trade."""
        now = self._now()
        async with self.sessions.begin() as session:
            await session.execute(
                update(token_accounts)
                .where(
                    token_accounts.c.batch_id == self.batch_id,
                    token_accounts.c.wallet == str(item.wallet),
                    token_accounts.c.mint == str(item.mint),
                    token_accounts.c.account == str(item.token_account),
                )
                .values(state="NOT_READ_WALLET_PATTERN", updated_at=now)
            )
            await session.execute(
                update(enrichment_items)
                .where(*self._item_key(item))
                .values(reached_start=True, state="LISTED", updated_at=now)
            )
        report.counts["ata_listings_skipped"] += 1
        return True

    async def _resolve_accounts(self, wallet: str, report: PassReport) -> None:
        """The token program of every open mint of `wallet` (one request), and
        the associated token account derived from it (the first account read;
        the coverage step may find others)."""
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(enrichment_items.c.mint).where(
                        enrichment_items.c.batch_id == self.batch_id,
                        enrichment_items.c.wallet == wallet,
                        enrichment_items.c.token_account.is_(None),
                        enrichment_items.c.state.in_(OPEN_STATES),
                    )
                )
            ).scalars()
            mints = sorted(set(rows))[:MAX_MINTS_PER_WALLET]
            known = await known_token_programs(session, mints, fixture=self.source.is_fixture)
        if not mints:
            return
        # A mint's token program is a property of the mint, the same for every
        # wallet: read once, reused for every later wallet of that mint.
        unknown = [mint for mint in mints if mint not in known]
        answers: dict[str, object] = {mint: {"owner": known[mint]} for mint in known}
        if unknown:
            self._check_time()
            accounts = await self.port.multiple_accounts(unknown, wallet)
            report.counts["accounts_requests"] += 1
            answers.update(zip(unknown, accounts, strict=True))
        report.counts["accounts_reused"] += len(mints) - len(unknown)
        now = self._now()
        async with self.sessions.begin() as session:
            for mint in mints:
                account = answers[mint]
                values: dict[str, Any] = {"updated_at": now}
                owner = account.get("owner") if isinstance(account, Mapping) else None
                if account is None:
                    values.update(state="SKIPPED", note="MINT_ACCOUNT_NOT_FOUND")
                elif owner not in TOKEN_PROGRAMS:
                    values.update(state="SKIPPED", note="MINT_OWNER_NOT_A_TOKEN_PROGRAM")
                else:
                    values.update(
                        token_program=owner,
                        token_account=associated_token_address(wallet, mint, str(owner)),
                    )
                await session.execute(
                    update(enrichment_items)
                    .where(
                        enrichment_items.c.batch_id == self.batch_id,
                        enrichment_items.c.wallet == wallet,
                        enrichment_items.c.mint == mint,
                    )
                    .values(**values)
                )
                if values.get("state") == "SKIPPED":
                    report.counts["items_skipped"] += 1
                else:
                    await insert_ignore(
                        session,
                        token_accounts,
                        {
                            "batch_id": self.batch_id,
                            "wallet": wallet,
                            "mint": mint,
                            "account": values["token_account"],
                            "token_program": str(owner),
                            "source": ACCOUNT_ATA,
                            "evidence_signature": None,
                            "state": "READING",
                            "listed": 0,
                            "pages_read": 0,
                            "known_covered": 0,
                            "created_at": now,
                            "updated_at": now,
                            "is_fixture": self.source.is_fixture,
                        },
                        ["batch_id", "wallet", "mint", "account"],
                    )
        if self.on_progress is not None:
            await self.on_progress(wallet, mints[0])

    async def _list(self, item: Any, report: PassReport) -> None:
        """Walk the token account's history back toward its start (newest first)."""
        wallet, mint, account = str(item.wallet), str(item.mint), str(item.token_account)
        oldest = item.oldest_signature
        newest = item.newest_signature
        for _ in range(MAX_PAGES_PER_STEP):
            self._check_time()
            page = parse_page(
                await self.port.signatures(
                    account, before=oldest, until=None, limit=PAGE_SIZE, wallet=wallet
                ),
                limit=PAGE_SIZE,
            )
            report.counts["listing_requests"] += 1
            now = self._now()
            reached = len(page) < PAGE_SIZE
            added = failed = 0
            async with self.sessions.begin() as session:
                for entry in page:
                    stored = await insert_ignore(
                        session,
                        wallet_signatures,
                        {
                            "chain": CHAIN,
                            "address": account,
                            "signature": entry.signature,
                            "slot": entry.slot,
                            "block_time": entry.block_time,
                            "failed": entry.failed,
                            "confirmation": entry.confirmation,
                            "seen_at": now,
                            # A failed transaction moved nothing: never fetched.
                            "processed_at": now if entry.failed else None,
                            "is_fixture": self.source.is_fixture,
                        },
                        ["chain", "address", "signature"],
                    )
                    added += int(stored)
                    failed += int(stored and entry.failed)
                if page:
                    newest = newest or page[0].signature
                    oldest = page[-1].signature
                await session.execute(
                    update(enrichment_items)
                    .where(*self._item_key(item))
                    .values(
                        newest_signature=newest,
                        oldest_signature=oldest,
                        reached_start=reached,
                        pages_read=enrichment_items.c.pages_read + 1,
                        listed=enrichment_items.c.listed + added,
                        failed_listed=enrichment_items.c.failed_listed + failed,
                        state="LISTED",
                        updated_at=now,
                    )
                )
                await session.execute(
                    update(token_accounts)
                    .where(
                        token_accounts.c.batch_id == self.batch_id,
                        token_accounts.c.wallet == wallet,
                        token_accounts.c.mint == mint,
                        token_accounts.c.account == account,
                    )
                    .values(
                        listed=token_accounts.c.listed + len(page),
                        pages_read=token_accounts.c.pages_read + 1,
                        updated_at=now,
                    )
                )
            report.counts["signatures_listed"] += added
            report.counts["failed_tx_listed"] += failed
            if not page and oldest is None:
                # An empty answer is no evidence of no trading: the account may
                # not be the one the wallet used (the coverage step decides).
                report.counts["empty_listings"] += 1
            if reached:
                return

    async def _known(self, session: AsyncSession, signature: str, wallet: str, mint: str) -> bool:
        in_trades = (
            await session.execute(
                select(trades.c.signature)
                .where(
                    trades.c.chain == CHAIN,
                    trades.c.signature == signature,
                    trades.c.wallet == wallet,
                    trades.c.mint == mint,
                )
                .limit(1)
            )
        ).first()
        if in_trades is not None:
            return True
        return (
            await session.execute(
                select(trade_tx.c.signature).where(
                    trade_tx.c.chain == CHAIN,
                    trade_tx.c.signature == signature,
                    trade_tx.c.wallet == wallet,
                    trade_tx.c.mint == mint,
                )
            )
        ).first() is not None

    async def _raw(
        self, signature: str, wallet: str, report: PassReport
    ) -> tuple[Mapping[str, Any] | None, bool]:
        """The transaction's answer: from the raw cache (any earlier read, for
        any wallet or mint) or one budgeted `getTransaction` at version 1.
        Returns (answer or None when not found, from_cache)."""
        async with self.sessions() as session:
            cached = (
                await session.execute(
                    select(tx_raw.c.raw).where(
                        tx_raw.c.chain == CHAIN,
                        tx_raw.c.signature == signature,
                        tx_raw.c.finality == self.finality.value,
                        tx_raw.c.is_fixture.is_(self.source.is_fixture),
                    )
                )
            ).scalar_one_or_none()
        if cached is not None:
            report.counts["cache_hits"] += 1
            return dict(cached), True
        self._check_time()
        raw = await self.port.transaction(
            signature, wallet, commitment="finalized", max_supported_version=MAX_TX_VERSION
        )
        report.counts["transactions_fetched"] += 1
        if raw is not None:
            now = self._now()
            version = raw.get("version", "legacy")
            async with self.sessions.begin() as session:
                await ensure_source(session, self.source, now)
                await insert_ignore(
                    session,
                    tx_raw,
                    {
                        "chain": CHAIN,
                        "signature": signature,
                        "finality": self.finality.value,
                        "max_version": MAX_TX_VERSION,
                        "version": str(version)[:10],
                        "slot": int(raw.get("slot") or 0),
                        "raw": dict(raw),
                        "raw_sha256": digest(canonical_json(raw)),
                        "source_key": self.source.source_key,
                        "fetched_at": now,
                        "is_fixture": self.source.is_fixture,
                    },
                    ["chain", "signature"],
                )
        return raw, False

    @staticmethod
    def _fetch_order(item: Any) -> tuple[Any, ...]:
        """Oldest first (the missing buy of a sell without one is the oldest);
        an open position's missing sell is its newest transaction: newest first."""
        if str(item.reason) == "OPEN_POSITION":
            return (wallet_signatures.c.slot.desc(), wallet_signatures.c.signature.desc())
        return (wallet_signatures.c.slot, wallet_signatures.c.signature)

    async def _fetch(self, item: Any, report: PassReport) -> int:
        """Up to MAX_TX_PER_STEP open transactions of the account, oldest first
        (an open position: newest first, `_fetch_order`).
        Open: never processed, or refused by a version-0 read (read again once,
        at version 1)."""
        wallet, mint, account = str(item.wallet), str(item.mint), str(item.token_account)
        async with self.sessions() as session:
            open_rows = (
                await session.execute(
                    select(
                        wallet_signatures.c.signature,
                        wallet_signatures.c.slot,
                        wallet_signatures.c.decode_error,
                    )
                    .where(
                        wallet_signatures.c.chain == CHAIN,
                        wallet_signatures.c.address == account,
                        wallet_signatures.c.failed.is_(False),
                        (
                            wallet_signatures.c.processed_at.is_(None)
                            | (wallet_signatures.c.decode_error == VERSION_REFUSED_V0)
                        ),
                        wallet_signatures.c.is_fixture.is_(self.source.is_fixture),
                    )
                    .order_by(*self._fetch_order(item))
                    .limit(MAX_TX_PER_STEP * 4)
                )
            ).all()
        done = 0
        for row in open_rows:
            if done >= MAX_TX_PER_STEP:
                break
            signature, slot = str(row.signature), int(row.slot)
            requeued = row.decode_error == VERSION_REFUSED_V0
            async with self.sessions() as session:
                known = await self._known(session, signature, wallet, mint)
            if known:
                await self._mark(account, signature, None, wallet, mint, known=True)
                report.counts["transactions_known"] += 1
                continue
            try:
                raw, from_cache = await self._raw(signature, wallet, report)
            except UnsupportedTransactionVersion:
                await self._mark(
                    account, signature, VERSION_REFUSED_V1, wallet, mint, count=not requeued
                )
                report.counts["transactions_unsupported_version"] += 1
                done += 1
                continue
            done += 0 if from_cache else 1
            if raw is None:
                # Listed at finalized but not found: set aside, named, not asked again.
                await self._mark(
                    account, signature, "NOT_FOUND_AT_FINALIZED", wallet, mint, count=not requeued
                )
                report.counts["transactions_not_found"] += 1
                continue
            await self._store(
                raw, account, signature, slot, wallet, mint, report, requeued=requeued
            )
            if requeued:
                report.counts["version_1_read_again"] += 1
        return done

    async def _store(
        self,
        raw: Mapping[str, Any],
        account: str | None,
        signature: str,
        listed_slot: int | None,
        wallet: str,
        mint: str,
        report: PassReport,
        *,
        requeued: bool = False,
    ) -> TxFacts | None:
        """Decode and keep one answer for (wallet, mint): its curve trades, its
        facts and the decoder document; mark the listed signature processed.
        `account` None: a discovery read (not from a listing)."""
        now = self._now()
        try:
            facts, document = trade_facts(
                raw,
                wallet=wallet,
                mint=mint,
                finality=self.finality.value,
                received_at=now,
                is_fixture=self.source.is_fixture,
                max_version=MAX_TX_VERSION,
            )
        except DecodeError as error:
            if account is not None:
                await self._mark(
                    account, signature, f"DECODE:{error}"[:120], wallet, mint, count=not requeued
                )
            report.counts["transactions_undecodable"] += 1
            return None
        if facts.signature != signature:
            raise ProviderUnavailable("getTransaction answered for another signature")
        if listed_slot is not None and facts.slot != listed_slot:
            raise ProviderUnavailable("getTransaction slot contradicts the signature listing")
        raw_sha = digest(canonical_json(raw))
        added = conflicts = 0
        async with self.sessions.begin() as session:
            await ensure_source(session, self.source, now)
            await insert_ignore(
                session,
                tx_cache,
                {
                    "chain": CHAIN,
                    "signature": signature,
                    "finality": self.finality.value,
                    "decoder_version": DECODER_VERSION,
                    "slot": facts.slot,
                    "block_time": facts.block_time,
                    "success": facts.success,
                    "raw_sha256": raw_sha,
                    "decoded": document,
                    "fetched_at": now,
                    "source_key": self.source.source_key,
                    "is_fixture": self.source.is_fixture,
                },
                ["chain", "signature", "finality", "decoder_version"],
            )
            for trade in facts.trades:
                stored = await insert_ignore(
                    session,
                    trades,
                    trade_row(
                        trade,
                        source_key=self.source.source_key,
                        imported_at=now,
                        is_fixture=self.source.is_fixture,
                    ),
                    ["chain", "signature", "event_index"],
                )
                if stored:
                    added += 1
                    continue
                existing = (
                    await session.execute(
                        select(trades.c.event_digest).where(
                            trades.c.chain == CHAIN,
                            trades.c.signature == trade.signature,
                            trades.c.event_index == trade.index,
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None and existing != trade.digest:
                    conflicts += 1  # one key, two contents: kept as first seen, counted
            for amm_trade in facts.amm_trades:
                stored = await insert_ignore(
                    session,
                    trades,
                    pumpamm.trade_row(
                        amm_trade,
                        source_key=self.source.source_key,
                        known_at=now,
                        imported_at=now,
                        is_fixture=self.source.is_fixture,
                    ),
                    ["chain", "signature", "event_index"],
                )
                added += int(stored)
            detail = dict(facts.detail)
            if conflicts:
                detail["digest_conflicts"] = conflicts
            if facts.version != "legacy":
                detail["version"] = facts.version
            await insert_ignore(
                session,
                trade_tx,
                {
                    "chain": CHAIN,
                    "signature": signature,
                    "wallet": wallet,
                    "mint": mint,
                    "slot": facts.slot,
                    "block_time": facts.block_time,
                    "success": facts.success,
                    "fee_payer": facts.fee_payer,
                    "network_fee": facts.network_fee or 0,
                    "wallet_paid_fee": facts.wallet_paid_fee,
                    "tips": facts.tips,
                    "tip_accounts": list(facts.tip_accounts),
                    "classification": facts.classification,
                    "token_delta": facts.token_delta,
                    "curve_trades": facts.wallet_trades,
                    "detail": detail,
                    "raw_sha256": raw_sha,
                    "source_key": self.source.source_key,
                    "fetched_at": now,
                    "is_fixture": self.source.is_fixture,
                },
                ["chain", "signature", "wallet", "mint"],
            )
            values: dict[str, Any] = {
                "trades_added": enrichment_items.c.trades_added + added,
                "attempts": 0,
                "updated_at": now,
            }
            unsupported = int(facts.classification == "UNSUPPORTED") - int(requeued)
            if unsupported:
                values["unsupported"] = enrichment_items.c.unsupported + unsupported
            if account is not None:
                await self._mark_in(session, account, signature, None, now)
                values["fetched"] = enrichment_items.c.fetched + 1
            await session.execute(
                update(enrichment_items)
                .where(
                    enrichment_items.c.batch_id == self.batch_id,
                    enrichment_items.c.wallet == wallet,
                    enrichment_items.c.mint == mint,
                )
                .values(**values)
            )
        report.counts["trades_added"] += added
        report.counts["trade_digest_conflicts"] += conflicts
        report.counts[f"tx_{facts.classification.lower()}"] += 1
        if facts.version == "1":
            report.counts["tx_version_1"] += 1
        return facts

    async def _mark_in(
        self, session: AsyncSession, account: str, signature: str, error: str | None, now: datetime
    ) -> None:
        await session.execute(
            update(wallet_signatures)
            .where(
                wallet_signatures.c.chain == CHAIN,
                wallet_signatures.c.address == account,
                wallet_signatures.c.signature == signature,
            )
            .values(processed_at=now, decode_error=error)
        )

    async def _mark(
        self,
        account: str,
        signature: str,
        error: str | None,
        wallet: str,
        mint: str,
        *,
        known: bool = False,
        count: bool = True,
    ) -> None:
        """Mark a listed signature processed. `count` False: it was counted
        as unsupported before (a version-0 refusal read again)."""
        now = self._now()
        async with self.sessions.begin() as session:
            await self._mark_in(session, account, signature, error, now)
            values: dict[str, Any] = {"updated_at": now}
            if known:
                values["known"] = enrichment_items.c.known + 1
            elif count:
                values["unsupported"] = enrichment_items.c.unsupported + 1
            await session.execute(
                update(enrichment_items)
                .where(
                    enrichment_items.c.batch_id == self.batch_id,
                    enrichment_items.c.wallet == wallet,
                    enrichment_items.c.mint == mint,
                )
                .values(**values)
            )

    # -- accounts and coverage ----------------------------------------------------

    async def _read_accounts(self, session: AsyncSession, item: Any) -> list[str]:
        """The accounts whose listing was read (or is being read) for the item;
        an account left unread or only named is not one of them."""
        rows = (
            await session.execute(
                select(token_accounts.c.account, token_accounts.c.state).where(
                    token_accounts.c.batch_id == self.batch_id,
                    token_accounts.c.wallet == str(item.wallet),
                    token_accounts.c.mint == str(item.mint),
                )
            )
        ).all()
        states = {str(row.account): str(row.state) for row in rows}
        found = {a for a, state in states.items() if state in ("READ", "EMPTY", "READING")}
        current = item.token_account
        if current is not None and str(current) not in states:
            found.add(str(current))  # an item of the first pass rules: no record yet
        return sorted(found)

    async def _coverage(
        self, session: AsyncSession, item: Any, accounts: Sequence[str]
    ) -> tuple[int, int]:
        """(known trade signatures of the wallet and mint that the accounts'
        listings hold, all known trade signatures of the wallet and mint)."""
        known = select(func.distinct(trades.c.signature)).where(
            trades.c.chain == CHAIN,
            trades.c.wallet == str(item.wallet),
            trades.c.mint == str(item.mint),
        )
        total = (
            await session.execute(select(func.count()).select_from(known.subquery()))
        ).scalar_one()
        if not accounts:
            return 0, int(total)
        covered = (
            await session.execute(
                select(func.count(func.distinct(wallet_signatures.c.signature))).where(
                    wallet_signatures.c.chain == CHAIN,
                    wallet_signatures.c.address.in_(list(accounts)),
                    wallet_signatures.c.signature.in_(known),
                )
            )
        ).scalar_one()
        return int(covered), int(total)

    async def _record_account(
        self,
        session: AsyncSession,
        item: Any,
        account: str,
        *,
        source: str,
        state: str,
        listed: int,
        pages: int,
        covered: int,
        evidence: str | None = None,
    ) -> None:
        now = self._now()
        stored = await insert_ignore(
            session,
            token_accounts,
            {
                "batch_id": self.batch_id,
                "wallet": str(item.wallet),
                "mint": str(item.mint),
                "account": account,
                "token_program": str(item.token_program),
                "source": source,
                "evidence_signature": evidence,
                "state": state,
                "listed": listed,
                "pages_read": pages,
                "known_covered": covered,
                "created_at": now,
                "updated_at": now,
                "is_fixture": self.source.is_fixture,
            },
            ["batch_id", "wallet", "mint", "account"],
        )
        if not stored:
            await session.execute(
                update(token_accounts)
                .where(
                    token_accounts.c.batch_id == self.batch_id,
                    token_accounts.c.wallet == str(item.wallet),
                    token_accounts.c.mint == str(item.mint),
                    token_accounts.c.account == account,
                )
                .values(state=state, known_covered=covered, updated_at=now)
            )

    async def _settle_item(self, wallet: str, mint: str, report: PassReport) -> bool:
        """Once the current account is listed to its start and nothing listed
        is open: record it, then read the next account the wallet used (one a
        discovery found, or a new discovery from a known trade it did not
        cover), or settle the item DONE with its coverage named."""
        async with self.sessions() as session:
            item = (
                await session.execute(
                    select(enrichment_items).where(
                        enrichment_items.c.batch_id == self.batch_id,
                        enrichment_items.c.wallet == wallet,
                        enrichment_items.c.mint == mint,
                    )
                )
            ).one()
        if item.state not in OPEN_STATES:
            return False
        if not item.reached_start or item.token_account is None:
            return False
        account = str(item.token_account)
        async with self.sessions() as session:
            left = (
                await session.execute(
                    select(func.count())
                    .select_from(wallet_signatures)
                    .where(
                        wallet_signatures.c.chain == CHAIN,
                        wallet_signatures.c.address == account,
                        wallet_signatures.c.failed.is_(False),
                        (
                            wallet_signatures.c.processed_at.is_(None)
                            | (wallet_signatures.c.decode_error == VERSION_REFUSED_V0)
                        ),
                    )
                )
            ).scalar_one()
        if left:
            return False
        async with self.sessions.begin() as session:
            row = (
                await session.execute(
                    select(token_accounts).where(
                        token_accounts.c.batch_id == self.batch_id,
                        token_accounts.c.wallet == wallet,
                        token_accounts.c.mint == mint,
                        token_accounts.c.account == account,
                    )
                )
            ).one_or_none()
            if row is None or row.state in ("READING", "PENDING"):
                mine, _ = await self._coverage(session, item, [account])
                listed = 0 if row is None else int(row.listed)
                await self._record_account(
                    session,
                    item,
                    account,
                    source=ACCOUNT_ATA if row is None else str(row.source),
                    state="READ" if listed or int(item.listed) else "EMPTY",
                    listed=listed,
                    pages=0 if row is None else int(row.pages_read),
                    covered=mine,
                    evidence=None if row is None else row.evidence_signature,
                )
            accounts = await self._read_accounts(session, item)
            covered, known = await self._coverage(session, item, accounts)
            pending = (
                await session.execute(
                    select(token_accounts.c.account)
                    .where(
                        token_accounts.c.batch_id == self.batch_id,
                        token_accounts.c.wallet == wallet,
                        token_accounts.c.mint == mint,
                        token_accounts.c.state == "PENDING",
                    )
                    .order_by(token_accounts.c.created_at, token_accounts.c.account)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if pending is not None:
                await self._switch(session, item, str(pending))
                report.counts["accounts_switched"] += 1
                return True
            tried = (
                await session.execute(
                    select(func.count())
                    .select_from(account_discovery)
                    .where(
                        account_discovery.c.batch_id == self.batch_id,
                        account_discovery.c.wallet == wallet,
                        account_discovery.c.mint == mint,
                    )
                )
            ).scalar_one()
        if covered < known and tried < MAX_DISCOVERIES_PER_ITEM:
            if await self._discover(item, accounts, report):
                return True
        confirmed = covered > 0
        if known and covered >= known:
            note = None
        elif confirmed:
            note = "KNOWN_TRADES_NOT_COVERED"
        else:
            note = "TOKEN_ACCOUNT_NOT_CONFIRMED"
        async with self.sessions.begin() as session:
            await session.execute(
                update(enrichment_items)
                .where(*self._item_key(item))
                .values(
                    state="DONE",
                    account_confirmed=confirmed,
                    note=note,
                    updated_at=self._now(),
                )
            )
        report.counts["items_done"] += 1
        if known and covered >= known:
            report.counts["items_fully_covered"] += 1
        return True

    async def _switch(self, session: AsyncSession, item: Any, account: str) -> None:
        """Read `account` next: the item's listing cursor starts over for it."""
        now = self._now()
        await session.execute(
            update(token_accounts)
            .where(
                token_accounts.c.batch_id == self.batch_id,
                token_accounts.c.wallet == str(item.wallet),
                token_accounts.c.mint == str(item.mint),
                token_accounts.c.account == account,
            )
            .values(state="READING", updated_at=now)
        )
        await session.execute(
            update(enrichment_items)
            .where(*self._item_key(item))
            .values(
                token_account=account,
                newest_signature=None,
                oldest_signature=None,
                reached_start=False,
                state="LISTED",
                updated_at=now,
            )
        )

    async def _discover(self, item: Any, accounts: Sequence[str], report: PassReport) -> bool:
        """Read one known trade of the wallet and mint that no account read so
        far lists, and take the token accounts its token balances name with
        this wallet as owner (never a derived guess). Its facts (fee, tips,
        token change) are kept like any fetched transaction. True when a new
        account is next to read or the discovery itself was recorded."""
        wallet, mint = str(item.wallet), str(item.mint)
        async with self.sessions() as session:
            listed = select(wallet_signatures.c.signature).where(
                wallet_signatures.c.chain == CHAIN,
                wallet_signatures.c.address.in_(list(accounts) or [""]),
            )
            tried = select(account_discovery.c.signature).where(
                account_discovery.c.batch_id == self.batch_id,
                account_discovery.c.wallet == wallet,
                account_discovery.c.mint == mint,
            )
            signature = (
                await session.execute(
                    select(trades.c.signature)
                    .where(
                        trades.c.chain == CHAIN,
                        trades.c.wallet == wallet,
                        trades.c.mint == mint,
                        trades.c.signature.not_in(listed),
                        trades.c.signature.not_in(tried),
                    )
                    .order_by(trades.c.slot, trades.c.signature)
                    .limit(1)
                )
            ).scalar_one_or_none()
        if signature is None:
            return False
        outcome, from_cache = "NOT_FOUND", False
        new: list[str] = []
        try:
            raw, from_cache = await self._raw(str(signature), wallet, report)
        except UnsupportedTransactionVersion:
            raw, outcome = None, "UNSUPPORTED_VERSION"
        if raw is not None:
            facts = await self._store(raw, None, str(signature), None, wallet, mint, report)
            if facts is None:
                outcome = "UNDECODABLE"
            else:
                new = [a for a in facts.owned_accounts if a not in accounts]
                if new:
                    outcome = "FOUND"
                elif facts.owned_accounts:
                    outcome = "ALREADY_READ"
                else:
                    outcome = "NOT_ATTRIBUTABLE"
        found = new[0] if new else None
        now = self._now()
        async with self.sessions.begin() as session:
            await insert_ignore(
                session,
                account_discovery,
                {
                    "batch_id": self.batch_id,
                    "wallet": wallet,
                    "mint": mint,
                    "signature": str(signature),
                    "outcome": outcome,
                    "account": found,
                    "from_cache": from_cache,
                    "at": now,
                    "is_fixture": self.source.is_fixture,
                },
                ["batch_id", "wallet", "mint", "signature"],
            )
            if found is not None:
                for account in new:
                    await self._record_account(
                        session,
                        item,
                        account,
                        source=ACCOUNT_FROM_TX,
                        state="PENDING",
                        listed=0,
                        pages=0,
                        covered=0,
                        evidence=str(signature),
                    )
                await self._switch(session, item, found)
            else:
                await session.execute(
                    update(enrichment_items).where(*self._item_key(item)).values(updated_at=now)
                )
        report.counts[f"discovery_{outcome.lower()}"] += 1
        return True

    async def _item_failed(self, item: Any, error: str, report: PassReport) -> None:
        now = self._now()
        attempts = int(item.attempts) + 1
        state = "FAILED" if attempts >= MAX_ITEM_ATTEMPTS else str(item.state)
        async with self.sessions.begin() as session:
            await session.execute(
                update(enrichment_items)
                .where(
                    enrichment_items.c.batch_id == self.batch_id,
                    enrichment_items.c.wallet == item.wallet,
                    enrichment_items.c.mint == item.mint,
                )
                .values(attempts=attempts, state=state, note=error[:120], updated_at=now)
            )
        if state == "FAILED":
            report.counts["items_failed"] += 1
            report.failed_items.append({"wallet": str(item.wallet), "mint": str(item.mint)})

    # -- closing (the analyzer's `_finish_bounded` calls this) --------------------

    async def _finish(  # type: ignore[override]
        self, report: PassReport, queue_batch: UUID | None, *, failed: bool = False
    ) -> None:
        now = self._now()
        report.provider_clock = dict(self.port.provider_clock)
        async with self.sessions.begin() as session:
            for call in self.port.calls:
                await self._upsert_call(session, report.run_id, call)
            self.port.calls.clear()
            await session.execute(
                update(analysis_runs)
                .where(analysis_runs.c.run_id == report.run_id, analysis_runs.c.status == "RUNNING")
                .values(
                    finished_at=now,
                    status="FAILED" if failed else "STOPPED" if report.stop_reason else "FINISHED",
                    stop_reason=report.stop_reason and report.stop_reason[:60],
                    summary=report.summary(),
                )
            )
            # A wallet is DONE in the queue once none of its items is open.
            states = (
                await session.execute(
                    select(enrichment_items.c.wallet, enrichment_items.c.state).where(
                        enrichment_items.c.batch_id == self.batch_id
                    )
                )
            ).all()
            by_wallet: dict[str, set[str]] = defaultdict(set)
            for row in states:
                by_wallet[str(row.wallet)].add(str(row.state))
            for wallet, found in by_wallet.items():
                if found & set(OPEN_STATES):
                    continue
                await session.execute(
                    update(analysis_queue)
                    .where(
                        analysis_queue.c.batch_id == self.batch_id,
                        analysis_queue.c.address == wallet,
                        analysis_queue.c.state == "QUEUED",
                    )
                    .values(
                        state="DONE",
                        note=f"{QUEUE_NOTE}:{'FAILED_ITEMS' if 'FAILED' in found else 'OK'}",
                        updated_at=now,
                    )
                )


# -- reading back ---------------------------------------------------------------------


REPROCESS_RULES: Final = f"wi-reprocess-v1:{pumpamm.DECODER}"


async def reprocess_stored(
    sessions: async_sessionmaker[AsyncSession],
    *,
    apply: bool,
    fixture: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read again what was set aside as UNSUPPORTED, from the stored raw answers
    only (`wi_tx_raw`; no provider call): a transaction the current decoder now
    reads (a PumpSwap trade) gets its trades and its new classification; one
    without a stored answer is counted, never fetched. Idempotent: trades are
    keyed by (signature, event index), a reclassified row is UNSUPPORTED no
    more, a second run changes nothing. `apply` False: only counts."""
    moment = now or datetime.now(UTC)
    rows = await _read_all(
        sessions,
        select(trade_tx, tx_raw.c.raw)
        .select_from(
            trade_tx.outerjoin(
                tx_raw,
                and_(
                    tx_raw.c.chain == trade_tx.c.chain,
                    tx_raw.c.signature == trade_tx.c.signature,
                ),
            )
        )
        .where(
            trade_tx.c.classification == "UNSUPPORTED",
            trade_tx.c.is_fixture.is_(fixture),
        )
        .order_by(trade_tx.c.signature, trade_tx.c.wallet, trade_tx.c.mint),
    )
    report: dict[str, Any] = {
        "rules": REPROCESS_RULES,
        "apply": apply,
        "unsupported": len(rows),
        "pump_amm": 0,
        "raw_missing": 0,
        "raw_missing_pump_amm": 0,
        "reclassified": defaultdict(int),
        "still_unsupported": defaultdict(int),
        "trades_added": 0,
        "trades_present": 0,
    }
    for row in rows:
        detail = dict(row.detail or {})
        amm_row = detail.get("venue") == pumpamm.VENUE or PUMP_AMM_PROGRAM in (
            detail.get("programs") or []
        )
        report["pump_amm"] += int(amm_row)
        if row.raw is None:
            report["raw_missing"] += 1
            report["raw_missing_pump_amm"] += int(amm_row)
            continue
        try:
            facts, _ = trade_facts(
                row.raw,
                wallet=str(row.wallet),
                mint=str(row.mint),
                finality=Finality.FINALIZED.value,
                received_at=moment,
                is_fixture=fixture,
                max_version=MAX_TX_VERSION,
            )
        except DecodeError:
            report["still_unsupported"]["UNDECODABLE"] += 1
            continue
        if facts.classification == "UNSUPPORTED":
            reason = str(facts.detail.get("reason") or "UNSUPPORTED")
            problems = facts.detail.get("amm_problems") or []
            report["still_unsupported"][problems[0] if problems else reason] += 1
            continue
        report["reclassified"][facts.classification] += 1
        if not apply:
            report["trades_added"] += len(facts.amm_trades)
            continue
        async with sessions.begin() as session:
            for amm_trade in facts.amm_trades:
                stored = await insert_ignore(
                    session,
                    trades,
                    pumpamm.trade_row(
                        amm_trade,
                        source_key=str(row.source_key),
                        known_at=_utc(row.fetched_at),
                        imported_at=moment,
                        is_fixture=fixture,
                    ),
                    ["chain", "signature", "event_index"],
                )
                report["trades_added" if stored else "trades_present"] += 1
            detail.update(facts.detail)
            detail.pop("reason", None)
            detail.pop("programs", None)
            detail["reprocessed"] = {
                "rules": REPROCESS_RULES,
                "at": moment.isoformat(),
                "was": "UNSUPPORTED",
                "was_reason": (row.detail or {}).get("reason"),
            }
            await session.execute(
                update(trade_tx)
                .where(
                    trade_tx.c.chain == row.chain,
                    trade_tx.c.signature == row.signature,
                    trade_tx.c.wallet == row.wallet,
                    trade_tx.c.mint == row.mint,
                    trade_tx.c.classification == "UNSUPPORTED",
                )
                .values(
                    classification=facts.classification,
                    curve_trades=facts.wallet_trades,
                    detail=detail,
                )
            )
    report["reclassified"] = dict(report["reclassified"])
    report["still_unsupported"] = dict(report["still_unsupported"])
    return report


async def _read_all(sessions: async_sessionmaker[AsyncSession], query: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(query)).all())


async def batch_progress(
    sessions: async_sessionmaker[AsyncSession], batch: UUID | None = None
) -> dict[str, Any] | None:
    """The latest (or the named) enrichment batch: its wallets and items as stored."""
    async with sessions() as session:
        if batch is None:
            batch = (
                await session.execute(
                    select(analysis_queue.c.batch_id)
                    # Finished wallets carry `<note>:OK` or `<note>:FAILED_ITEMS`.
                    .where(analysis_queue.c.note.startswith(QUEUE_NOTE, autoescape=True))
                    .order_by(analysis_queue.c.enqueued_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if batch is None:
                return None
        queue = (
            await session.execute(
                select(analysis_queue)
                .where(analysis_queue.c.batch_id == batch)
                .order_by(analysis_queue.c.priority.desc(), analysis_queue.c.address)
            )
        ).all()
        items = (
            await session.execute(
                select(enrichment_items).where(enrichment_items.c.batch_id == batch)
            )
        ).all()
        runs = (
            await session.execute(
                select(analysis_runs)
                .where(analysis_runs.c.profile == PROFILE.name)
                .order_by(analysis_runs.c.started_at)
            )
        ).all()
    states: dict[str, int] = defaultdict(int)
    per_wallet: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for item in items:
        states[str(item.state)] += 1
        per_wallet[str(item.wallet)][str(item.state)] += 1
    mine = [run for run in runs if (run.summary or {}).get("batch_id") == str(batch)]
    last = max((_utc(item.updated_at) for item in items), default=None)
    return {
        "batch_id": str(batch),
        "wallets": [
            {
                "address": row.address,
                "priority": int(row.priority),
                "reasons": list(row.reasons or []),
                "comparison_sample": bool(row.comparison_sample),
                "state": row.state,
                "items": dict(per_wallet[str(row.address)]),
            }
            for row in queue
        ],
        "items": dict(states),
        "items_total": len(items),
        "account_confirmed": sum(1 for item in items if item.account_confirmed),
        "account_not_confirmed": sum(1 for item in items if item.account_confirmed is False),
        "items_fully_covered": sum(
            1
            for item in items
            if item.state == "DONE" and item.account_confirmed and item.note is None
        ),
        "trades_added": sum(int(item.trades_added) for item in items),
        "transactions_fetched": sum(int(item.fetched) for item in items),
        "transactions_known": sum(int(item.known) for item in items),
        "unsupported": sum(int(item.unsupported) for item in items),
        "failed_tx_listed": sum(int(item.failed_listed) for item in items),
        "last_progress_at": None if last is None else last.isoformat(),
        "passes": len(mine),
        "pass_ids": [str(run.run_id) for run in mine][-10:],
    }


async def all_batch_progress(sessions: async_sessionmaker[AsyncSession]) -> list[dict[str, Any]]:
    """Every enrichment batch (oldest first) as `batch_progress` reads it."""
    async with sessions() as session:
        rows = (
            await session.execute(
                select(analysis_queue.c.batch_id, func.min(analysis_queue.c.enqueued_at))
                .where(analysis_queue.c.note.startswith(QUEUE_NOTE, autoescape=True))
                .group_by(analysis_queue.c.batch_id)
                .order_by(func.min(analysis_queue.c.enqueued_at), analysis_queue.c.batch_id)
            )
        ).all()
    found = []
    for batch, _ in rows:
        progress = await batch_progress(sessions, batch)
        if progress is not None:
            found.append(progress)
    return found


def combined_progress(batches: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Several batches' progress as one (wallets listed once per batch)."""
    if not batches:
        return None
    items: dict[str, int] = defaultdict(int)
    for batch in batches:
        for state, count in batch["items"].items():
            items[state] += int(count)
    totals = (
        "items_total",
        "account_confirmed",
        "account_not_confirmed",
        "items_fully_covered",
        "trades_added",
        "transactions_fetched",
        "transactions_known",
        "unsupported",
        "failed_tx_listed",
        "passes",
    )
    last = max((str(b["last_progress_at"]) for b in batches if b["last_progress_at"]), default=None)
    return {
        "batch_id": str(batches[-1]["batch_id"]),
        "batch_ids": [str(b["batch_id"]) for b in batches],
        "wallets": [w for b in batches for w in b["wallets"]],
        "items": dict(items),
        **{key: sum(int(b.get(key) or 0) for b in batches) for key in totals},
        "last_progress_at": last,
        "pass_ids": [p for b in batches for p in b["pass_ids"]][-10:],
    }


async def wallet_enrichment(
    session: AsyncSession, address: str
) -> tuple[list[Mapping[Any, Any]], frozenset[str]]:
    """A wallet's fetched transactions and the mints whose token account
    history was read to its start (DONE and confirmed), for the performance."""
    rows = (
        await session.execute(
            select(trade_tx).where(trade_tx.c.chain == CHAIN, trade_tx.c.wallet == address)
        )
    ).all()
    complete = (
        await session.execute(
            select(enrichment_items.c.mint).where(
                and_(
                    enrichment_items.c.wallet == address,
                    enrichment_items.c.state == "DONE",
                    enrichment_items.c.account_confirmed.is_(True),
                )
            )
        )
    ).scalars()
    return [row._mapping for row in rows], frozenset(str(item) for item in complete)


__all__ = [
    "COMPARISON",
    "EXPECTED_NEW_TX",
    "FIXTURE_SOURCE",
    "MAX_ITEM_ATTEMPTS",
    "NO_VALUE_PROGRAMS",
    "ORDER",
    "PROFILE",
    "REAL_SOURCE",
    "RULES",
    "SELECTED",
    "TIP_ACCOUNTS",
    "Candidate",
    "EnrichmentPass",
    "EnrichmentRefused",
    "PassReport",
    "TxFacts",
    "batch_progress",
    "cost_plan",
    "prepare_batch",
    "preview_batch",
    "select_wallets",
    "token_delta",
    "trade_facts",
    "wallet_enrichment",
]
