"""Selective, batched Helius enrichment of discovered launches.

Discovery (PumpPortal) is free; every Helius call costs credits from a daily
and a monthly budget (`ledger.ProviderLedger`). So nothing is read per launch
by reflex. Each pass plans a bounded set of batched reads, highest need first:

1. `ACCOUNTS` — mint + bonding curve of new launches, 50 launches per
   `getMultipleAccounts` (100 accounts, 1 credit). Proves the curve (owner,
   discriminator), creator, quote mint, reserves → price and liquidity,
   `complete`, and the mint's decimals, supply, authorities and Token-2022
   extensions. A launch with a migration claim goes first; then newest first
   (freshness matters most for early discovery).
2. `CURVE_SNAPSHOT` — the curve of every launch whose outcome window is due,
   100 curves per `getMultipleAccounts`: the point samples outcomes are
   measured from.
3. Signature finality is checked by `backfill.check_finality` (256 per
   `getSignatureStatuses`, 1 credit).
4. `HOLDERS` — `getTokenLargestAccounts` (top 20 token accounts) plus one
   `getMultipleAccounts` for their owners: 2 credits per launch, so only for
   launches with signals (a score total at or above `holders_min_total`) and
   a deterministic sample of the rest (low and unscored launches included,
   so the read set is not biased toward high scores). Holder concentration is
   a fact of its own; it is not WHALES (flow concentration among traders).
5. `LATENCY_SAMPLE` — a deterministic 1-in-N sample of launches gets one
   `getTransaction` (10 credits) for the block time: the detection latency of
   the free stream is measured on a sample, not assumed.

Sampling is a hash of the mint, so it is reproducible and not steerable by
arrival order. An exhausted Helius budget ends the pass and pauses
enrichment; discovery continues without it (`BudgetExhausted` is caught by
the caller).

Every read is stored in `solana_account_snapshots` with its status
(`DECODED`, `NOT_FOUND`, `LAYOUT_ERROR`, `OWNER_MISMATCH`, …). A launch's
facts change only from a decoded read. No safety verdict is derived.
"""

import base64
import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.accounts import (
    BONDING_CURVE_FIELDS,
    AccountLayoutError,
    CurveFacts,
    MintFacts,
    decode_bonding_curve,
    decode_mint,
    decode_token_account,
    is_bonding_curve_of,
)
from src.solana.address import b58decode
from src.solana.discovery.models import EvidenceBasis, LaunchPhase, RawPrice, TimeBasis
from src.solana.discovery.sql import (
    SqlLaunchStore,
    _record,
    account_snapshots,
    launches,
    outcome_windows,
    scores,
)
from src.solana.discovery.store import LaunchRecord
from src.solana.live.claims import MIGRATION_CLAIMED
from src.solana.live.costs import MAX_MULTIPLE_ACCOUNTS
from src.solana.live.rpc import RpcClient, RpcError
from src.solana.outcomes import CurveSample, OutcomeStatus
from src.solana.programs import PUMP_FUN_PROGRAM, WRAPPED_SOL_MINT

PROVIDER: Final = "HELIUS_FREE"
READ_COMMITMENT: Final = "confirmed"
CLAIM_ONLY_FLAGS: Final = frozenset({"UNVERIFIED_ON_CHAIN", "SLOT_UNKNOWN"})
MAX_NOT_FOUND_READS: Final = 3
MAX_LATENCY_ATTEMPTS: Final = 2
# An account carries `is_mayhem_mode` when at least this many fields were present.
MAYHEM_FIELD_POSITION: Final = [name for name, _ in BONDING_CURVE_FIELDS].index(
    "is_mayhem_mode"
) + 1


class TaskKind(StrEnum):
    ACCOUNTS = "ACCOUNTS"
    CURVE_SNAPSHOT = "CURVE_SNAPSHOT"
    HOLDERS = "HOLDERS"
    LATENCY_SAMPLE = "LATENCY_SAMPLE"


class ReadStatus(StrEnum):
    DECODED = "DECODED"
    NOT_FOUND = "NOT_FOUND"
    LAYOUT_ERROR = "LAYOUT_ERROR"
    OWNER_MISMATCH = "OWNER_MISMATCH"
    MALFORMED_RESPONSE = "MALFORMED_RESPONSE"
    NOT_THIS_LAUNCH = "NOT_THIS_LAUNCH"  # the read does not belong to the launch


@dataclass(frozen=True)
class EnrichmentCaps:
    """Per-pass caps; the ledger's day/month/run limits apply on top."""

    account_batches: int = 4  # ≤ 200 launches per pass
    snapshot_batches: int = 4  # ≤ 400 curves per pass
    holder_reads: int = 5  # ≤ 10 credits per pass
    latency_samples: int = 1  # ≤ 10 credits per pass
    holders_min_total: int = 50
    holders_sample_per_mille: int = 20  # 2 % of all other launches
    latency_sample_per_mille: int = 5  # 0.5 %
    holders_min_age: timedelta = timedelta(minutes=5)
    snapshot_window: timedelta = timedelta(seconds=90)

    def __post_init__(self) -> None:
        for name in ("holders_sample_per_mille", "latency_sample_per_mille"):
            if not 0 <= getattr(self, name) <= 1000:
                raise ValueError(f"{name} must be within 0..1000")


# Instruction discriminators of `create` and `create_v2` in the pinned pump IDL
# (tests/solana/idl/excerpt.json); their first accounts are mint, mint
# authority, bonding curve.
PUMP_CREATE_DISCRIMINATORS: Final = frozenset(
    {bytes([24, 30, 200, 40, 5, 28, 7, 119]), bytes([214, 144, 76, 236, 95, 139, 49, 180])}
)


# A Solana transaction is at most 1,232 bytes, so no instruction's data is
# longer than ~1,690 base58 characters; a real `create` carries name, symbol,
# uri and creator (~130–200 bytes), far beyond the 128-character address limit.
MAX_INSTRUCTION_DATA_TEXT: Final = 1_700


def _index(value: Any, size: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < size


def _instruction_creates(instruction: Any, keys: list[str], record: LaunchRecord) -> bool:
    if not isinstance(instruction, dict):
        return False
    program, accounts, data = (
        instruction.get("programIdIndex"),
        instruction.get("accounts"),
        instruction.get("data"),
    )
    if not _index(program, len(keys)) or not isinstance(accounts, list):
        return False
    assert isinstance(program, int)  # checked by _index; for the type checker
    if not isinstance(data, str) or keys[program] != PUMP_FUN_PROGRAM or len(accounts) < 3:
        return False
    if not all(_index(index, len(keys)) for index in accounts[:3]):
        return False
    try:
        head = b58decode(data, max_text=MAX_INSTRUCTION_DATA_TEXT)[:8]
    except ValueError:
        return False
    return (
        head in PUMP_CREATE_DISCRIMINATORS
        and keys[accounts[0]] == record.mint
        and keys[accounts[2]] == record.curve_account
    )


def _creates_launch(answer: Any, record: LaunchRecord) -> bool:
    """Whether a `getTransaction` answer (json encoding) is the successful
    transaction that **created** this launch: a pump.fun `create` /
    `create_v2` instruction (top level or inner) whose mint and bonding-curve
    accounts are the launch's. A later trade on the same token is not."""
    if not isinstance(answer, dict):
        return False
    meta, transaction = answer.get("meta"), answer.get("transaction")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return False
    message = transaction.get("message") if isinstance(transaction, dict) else None
    if not isinstance(message, dict):
        return False
    static = message.get("accountKeys")
    if not isinstance(static, list) or not all(isinstance(key, str) for key in static):
        return False
    keys = list(static)  # v0 order: static keys, loaded writable, loaded readonly
    loaded = meta.get("loadedAddresses")
    if loaded is not None:
        # Any deviation would shift the v0 indices: refuse instead of filtering.
        if not isinstance(loaded, dict):
            return False
        for group in ("writable", "readonly"):
            values = loaded.get(group, [])
            if not isinstance(values, list) or not all(isinstance(key, str) for key in values):
                return False
            keys += values
    top = message.get("instructions", [])
    inner_groups = meta.get("innerInstructions") or []
    if not isinstance(top, list) or not isinstance(inner_groups, list):
        return False
    instructions = list(top)
    for inner in inner_groups:
        nested = inner.get("instructions", []) if isinstance(inner, dict) else None
        if not isinstance(nested, list):
            return False
        instructions += nested
    return any(_instruction_creates(item, keys, record) for item in instructions)


def sampled(mint: str | None, per_mille: int, salt: str) -> bool:
    """Deterministic sample membership: a hash of the mint, not arrival order."""
    if mint is None or per_mille <= 0:
        return False
    digest = hashlib.sha256(f"{salt}:{mint}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 1000 < per_mille


@dataclass(frozen=True)
class Candidate:
    record: LaunchRecord
    reads: dict[str, int]  # decoded snapshot counts by kind
    not_found: int
    attempts: dict[str, int]  # every read by kind, whatever its status
    total: int | None
    due_windows: tuple[datetime, ...]
    last_curve_read: datetime | None
    last_mint_read: datetime | None = None


@dataclass
class Plan:
    accounts: list[LaunchRecord] = field(default_factory=list)
    snapshots: list[LaunchRecord] = field(default_factory=list)
    holders: list[tuple[LaunchRecord, bool]] = field(default_factory=list)  # (launch, sampled)
    latency: list[LaunchRecord] = field(default_factory=list)

    def credits(self) -> int:
        """The plan's Helius credits, from the documented method costs."""
        batches = -(-len(self.accounts) // (MAX_MULTIPLE_ACCOUNTS // 2))
        batches += -(-len(self.snapshots) // MAX_MULTIPLE_ACCOUNTS)
        return batches + 2 * len(self.holders) + 10 * len(self.latency)

    def within(self, credits: int) -> "Plan":
        """The plan cut to at most `credits`, lowest priority first: latency
        samples, holder reads, curve snapshots, then account reads (newest kept)."""
        trimmed = Plan(
            list(self.accounts), list(self.snapshots), list(self.holders), list(self.latency)
        )
        for part in (trimmed.latency, trimmed.holders, trimmed.snapshots, trimmed.accounts):
            while part and trimmed.credits() > max(credits, 0):
                part.pop()
        return trimmed


def _needs_accounts(c: Candidate) -> bool:
    """A launch whose curve was never decoded, or a claim still unproven
    because its mint has not decoded yet (retried a bounded number of times)."""
    if c.record.mint is None:
        return False
    if c.reads.get("CURVE", 0) == 0 and c.not_found < MAX_NOT_FOUND_READS:
        return True
    return (
        "UNVERIFIED_ON_CHAIN" in c.record.flags
        and c.reads.get("MINT", 0) == 0
        and c.attempts.get("MINT", 0) < MAX_NOT_FOUND_READS
    )


def plan(candidates: Sequence[Candidate], *, now: datetime, caps: EnrichmentCaps) -> Plan:
    """Pure: which reads this pass makes, in priority order and within the caps."""
    result = Plan()
    unread = [c for c in candidates if _needs_accounts(c)]
    unread.sort(
        key=lambda c: (
            MIGRATION_CLAIMED not in c.record.flags,
            -c.record.first_detected_at.timestamp(),
            str(c.record.id),
        )
    )
    result.accounts = [c.record for c in unread[: caps.account_batches * 50]]
    chosen = {record.id for record in result.accounts}
    due = [
        c
        for c in candidates
        if c.record.id not in chosen
        and c.reads.get("CURVE", 0) > 0
        and any(
            due_at - timedelta(seconds=15) <= now <= due_at + caps.snapshot_window
            and (c.last_curve_read is None or c.last_curve_read < due_at - timedelta(seconds=15))
            for due_at in c.due_windows
        )
    ]
    due.sort(key=lambda c: (min(c.due_windows), str(c.record.id)))
    result.snapshots = [c.record for c in due[: caps.snapshot_batches * MAX_MULTIPLE_ACCOUNTS]]
    holder_pool = [
        c
        for c in candidates
        if c.reads.get("CURVE", 0) > 0
        and c.reads.get("HOLDERS", 0) == 0
        and c.record.phase == LaunchPhase.BONDING_CURVE
        and now - c.record.first_detected_at >= caps.holders_min_age
    ]
    signalled = [
        c for c in holder_pool if c.total is not None and c.total >= caps.holders_min_total
    ]
    signalled.sort(key=lambda c: (-(c.total or 0), str(c.record.id)))
    sampled_rest = [
        c
        for c in holder_pool
        if c not in signalled and sampled(c.record.mint, caps.holders_sample_per_mille, "holders")
    ]
    sampled_rest.sort(key=lambda c: str(c.record.id))
    # Alternate: the sample is never starved by a long signalled queue.
    order: list[tuple[Candidate, bool]] = []
    for index in range(max(len(signalled), len(sampled_rest))):
        if index < len(signalled):
            order.append((signalled[index], False))
        if index < len(sampled_rest):
            order.append((sampled_rest[index], True))
    result.holders = [(c.record, was_sampled) for c, was_sampled in order[: caps.holder_reads]]
    latency = [
        c
        for c in candidates
        if c.record.created_at is None
        and c.reads.get("CURVE", 0) > 0  # landed: its transaction can be found
        and c.reads.get("TX_TIME", 0) == 0
        and c.attempts.get("TX_TIME", 0) < MAX_LATENCY_ATTEMPTS
        and sampled(c.record.mint, caps.latency_sample_per_mille, "latency")
    ]
    latency.sort(key=lambda c: (-c.record.first_detected_at.timestamp(), str(c.record.id)))
    result.latency = [c.record for c in latency[: caps.latency_samples]]
    return result


def _account_bytes(value: Any) -> tuple[bytes, str] | None:
    if not isinstance(value, dict):
        return None
    data, owner = value.get("data"), value.get("owner")
    if (
        not isinstance(data, list)
        or len(data) != 2
        or data[1] != "base64"
        or not isinstance(data[0], str)
        or not isinstance(owner, str)
    ):
        raise ValueError("account not in base64 encoding")
    return base64.b64decode(data[0], validate=True), owner


def _context_slot(answer: Any) -> int | None:
    context = answer.get("context") if isinstance(answer, dict) else None
    slot = context.get("slot") if isinstance(context, dict) else None
    return slot if isinstance(slot, int) and not isinstance(slot, bool) and slot >= 0 else None


def _values(answer: Any, expected: int) -> list[Any]:
    values = answer.get("value") if isinstance(answer, dict) else None
    if not isinstance(values, list) or len(values) != expected:
        raise ValueError("account list malformed")
    return values


def curve_price(facts: CurveFacts) -> RawPrice | None:
    if facts.virtual_token_reserves <= 0:
        return None
    return RawPrice(
        quote_raw=facts.virtual_quote_reserves,
        base_raw=facts.virtual_token_reserves,
        quote_mint=facts.quote_mint or WRAPPED_SOL_MINT,
    )


def curve_facts_json(facts: CurveFacts) -> dict[str, Any]:
    return {
        "virtual_token_reserves": str(facts.virtual_token_reserves),
        "virtual_quote_reserves": str(facts.virtual_quote_reserves),
        "real_token_reserves": str(facts.real_token_reserves),
        "real_quote_reserves": str(facts.real_quote_reserves),
        "token_total_supply": str(facts.token_total_supply),
        "complete": facts.complete,
        "creator": facts.creator,
        "quote_mint": facts.quote_mint,
        "quote_mint_basis": "ACCOUNT" if facts.quote_mint else "IDL_DEFAULT_SOL",
        # None when the account predates the field: its default is not evidence.
        "is_mayhem_mode": facts.is_mayhem_mode if facts.mayhem_field_present else None,
        "created_at_slot": facts.created_at_slot,
        "fields_present": facts.fields_present,
        "initial_virtual_quote_reserves": None
        if facts.initial_virtual_quote_reserves is None
        else str(facts.initial_virtual_quote_reserves),
    }


def mint_facts_json(facts: MintFacts) -> dict[str, Any]:
    return {
        "token_program": facts.token_program,
        "supply_raw": str(facts.supply_raw),
        "decimals": facts.decimals,
        "mint_authority": facts.mint_authority,
        "freeze_authority": facts.freeze_authority,
        "extensions": list(facts.extensions),
        "restrictive_extensions": list(facts.restrictive_extensions),
        "unknown_extensions": list(facts.unknown_extensions),
        "verdict": "NOT_ASSESSED",
    }


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value)
    return int(text) if text.isdigit() and len(text) <= 39 else None


def sample_from_snapshot(read_at: datetime, slot: int | None, facts: dict[str, Any]) -> CurveSample:
    """A stored curve read as a sample; facts a newer schema added may be absent.

    Snapshots written before `initial_virtual_quote_reserves` was stored (the
    LIVE02 observation) read it as UNKNOWN, never as zero; `is_mayhem_mode`
    counts only where the account carried the field.
    """
    vt, vq = int(facts["virtual_token_reserves"]), int(facts["virtual_quote_reserves"])
    mayhem = facts.get("is_mayhem_mode")
    present = facts.get("fields_present")
    fields = present if isinstance(present, int) and not isinstance(present, bool) else None
    basis = facts.get("quote_mint_basis")
    quote = facts.get("quote_mint")
    return CurveSample(
        read_at=read_at,
        slot=slot,
        price=Fraction(vq, vt) if vt > 0 else None,
        liquidity_quote_raw=int(facts["real_quote_reserves"]),
        complete=bool(facts["complete"]),
        virtual_quote_raw=vq,
        virtual_token_raw=vt,
        real_token_raw=int(facts["real_token_reserves"]),
        initial_virtual_quote_raw=_optional_int(facts.get("initial_virtual_quote_reserves")),
        is_mayhem_mode=mayhem
        if isinstance(mayhem, bool) and (fields is None or fields >= MAYHEM_FIELD_POSITION)
        else None,
        quote_mint=quote if isinstance(quote, str) else None,
        quote_basis=basis if isinstance(basis, str) else None,
        fields_present=fields,
    )


@dataclass(frozen=True)
class ReadItem:
    """One launch in a merged pass read (`merged-pass-read-v1`)."""

    record: LaunchRecord
    purpose: str
    mint: bool  # the mint account rides in the same call


def merged_keys(items: Sequence[ReadItem]) -> int:
    return sum(2 if item.mint else 1 for item in items)


def merged_calls(items: Sequence[ReadItem]) -> int:
    """`getMultipleAccounts` calls a merged read needs (≤ 100 accounts each)."""
    return -(-merged_keys(items) // MAX_MULTIPLE_ACCOUNTS)


def merge_plan(
    work: "Plan",
    extras: Sequence[tuple[LaunchRecord, str]],
    *,
    stale_mints: set[UUID],
) -> list[ReadItem]:
    """One read list for the pass, most decisive first; mints refreshed for free.

    Outcome snapshots and the ladder's and the depth collection's due reads
    come first (they decide or measure now), then the probes of newly admitted
    launches (mint and curve). A launch due twice is read once, under the
    first purpose. A stale mint is added to a launch's curve read only while it
    does not add a call: a refresh never costs a credit of its own."""
    items: list[ReadItem] = []
    seen: set[UUID] = set()
    for record in work.snapshots:
        if record.id not in seen:
            seen.add(record.id)
            items.append(ReadItem(record, "OUTCOME", False))
    for record, purpose in extras:
        if record.id not in seen:
            seen.add(record.id)
            items.append(ReadItem(record, purpose, False))
    for record in work.accounts:
        if record.id not in seen:
            seen.add(record.id)
            items.append(ReadItem(record, "DISCOVERY", True))
    calls = merged_calls(items)
    for index, item in enumerate(items):
        if item.mint or item.record.id not in stale_mints or item.record.mint is None:
            continue
        refreshed = ReadItem(item.record, item.purpose, True)
        trial = [*items[:index], refreshed, *items[index + 1 :]]
        if merged_calls(trial) <= calls:
            items = trial
    return items


@dataclass
class EnrichmentReport:
    planned_credits: int = 0
    deferred_credits: int = 0  # planned, but left for a later pass (rate window)
    accounts_read: int = 0
    snapshots_read: int = 0
    holders_read: int = 0
    latency_samples: int = 0
    statuses: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def count(self, kind: str, status: ReadStatus) -> None:
        key = f"{kind}:{status.value}"
        self.statuses[key] = self.statuses.get(key, 0) + 1


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class Enricher:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        rpc: RpcClient,
        *,
        caps: EnrichmentCaps | None = None,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.sessions, self.rpc = sessions, rpc
        self.store = SqlLaunchStore(sessions)
        self.caps = caps or EnrichmentCaps()
        self._wall = wall
        # A run scoped to its own launches reads nothing about earlier ones.
        self.scope_since: datetime | None = None
        # The continuous pilot's ladder: only admitted launches are read at all
        # (src.solana.live.ladder); None reads every launch in scope.
        self.admit: Callable[[UUID], bool] | None = None
        # PILOT03 (`merged-pass-read-v1`): every curve and mint read of a pass
        # in one batched call; `extra_reads` adds the ladder's and the depth
        # collection's due reads, and a mint older than `mint_refresh` rides
        # along when it adds no call. None keeps the earlier separate reads.
        self.extra_reads: Callable[[datetime], list[tuple[UUID, str]]] | None = None
        self.mint_refresh: timedelta | None = None
        self.last_merged: list[ReadItem] = []

    # -- candidates --------------------------------------------------------------

    async def candidates(self, now: datetime) -> list[Candidate]:
        async with self.sessions() as session:
            query = select(launches)
            if self.scope_since is not None:
                query = query.where(launches.c.first_detected_at >= self.scope_since)
            records = [_record(row) for row in await session.execute(query)]
            if self.admit is not None:
                records = [record for record in records if self.admit(record.id)]
            reads: dict[UUID, dict[str, int]] = {}
            not_found: dict[UUID, int] = {}
            attempts: dict[UUID, dict[str, int]] = {}
            last_curve: dict[UUID, datetime] = {}
            last_mint: dict[UUID, datetime] = {}
            rows = await session.execute(
                select(
                    account_snapshots.c.launch_id,
                    account_snapshots.c.kind,
                    account_snapshots.c.status,
                    func.count(),
                    func.max(account_snapshots.c.read_at),
                ).group_by(
                    account_snapshots.c.launch_id,
                    account_snapshots.c.kind,
                    account_snapshots.c.status,
                )
            )
            for launch_id, kind, status, count, latest in rows:
                per_kind = attempts.setdefault(launch_id, {})
                per_kind[kind] = per_kind.get(kind, 0) + int(count)
                if status == ReadStatus.DECODED:
                    reads.setdefault(launch_id, {})[kind] = int(count)
                    if kind == "CURVE":
                        last_curve[launch_id] = _aware(latest)  # type: ignore[assignment]
                    elif kind == "MINT":
                        last_mint[launch_id] = _aware(latest)  # type: ignore[assignment]
                elif status == ReadStatus.NOT_FOUND and kind == "CURVE":
                    not_found[launch_id] = not_found.get(launch_id, 0) + int(count)
            totals: dict[UUID, int | None] = {}
            for row in await session.execute(
                select(scores.c.launch_id, scores.c.total).order_by(scores.c.scored_at)
            ):
                totals[row.launch_id] = row.total
            due: dict[UUID, list[datetime]] = {}
            for row in await session.execute(
                select(outcome_windows.c.launch_id, outcome_windows.c.due_at).where(
                    outcome_windows.c.status == OutcomeStatus.PENDING.value,
                    outcome_windows.c.due_at <= now + timedelta(seconds=15),
                    outcome_windows.c.due_at >= now - self.caps.snapshot_window,
                )
            ):
                due.setdefault(row.launch_id, []).append(_aware(row.due_at))  # type: ignore[arg-type]
        return [
            Candidate(
                record=record,
                reads=reads.get(record.id, {}),
                not_found=not_found.get(record.id, 0),
                attempts=attempts.get(record.id, {}),
                total=totals.get(record.id),
                due_windows=tuple(due.get(record.id, ())),
                last_curve_read=last_curve.get(record.id),
                last_mint_read=last_mint.get(record.id),
            )
            for record in records
        ]

    # -- the pass ----------------------------------------------------------------

    async def run_pass(self, *, max_credits: int | None = None) -> EnrichmentReport:
        """One planned pass, within `max_credits` when given. BudgetExhausted
        propagates (the caller pauses enrichment or stops the run)."""
        now = self._wall()
        candidates = await self.candidates(now)
        full = plan(candidates, now=now, caps=self.caps)
        if self.extra_reads is not None:
            return await self._merged_pass(candidates, full, now, max_credits)
        work = full if max_credits is None else full.within(max_credits)
        report = EnrichmentReport(
            planned_credits=work.credits(), deferred_credits=full.credits() - work.credits()
        )
        for start in range(0, len(work.accounts), MAX_MULTIPLE_ACCOUNTS // 2):
            await self._accounts(work.accounts[start : start + MAX_MULTIPLE_ACCOUNTS // 2], report)
        for start in range(0, len(work.snapshots), MAX_MULTIPLE_ACCOUNTS):
            await self._snapshots(work.snapshots[start : start + MAX_MULTIPLE_ACCOUNTS], report)
        for record, was_sampled in work.holders:
            await self._holders(record, was_sampled, report)
        for record in work.latency:
            await self._latency(record, report)
        return report

    async def _merged_pass(
        self,
        candidates: Sequence[Candidate],
        full: Plan,
        now: datetime,
        max_credits: int | None,
    ) -> EnrichmentReport:
        assert self.extra_reads is not None
        by_id = {c.record.id: c for c in candidates}
        extras = [
            (by_id[launch_id].record, purpose)
            for launch_id, purpose in self.extra_reads(now)
            if launch_id in by_id
        ]
        refresh = self.mint_refresh
        stale = {
            c.record.id
            for c in candidates
            if refresh is not None
            and (c.last_mint_read is None or now - c.last_mint_read >= refresh)
        }
        items = merge_plan(full, extras, stale_mints=stale)
        budget = None if max_credits is None else max(0, max_credits)
        holders, latency = list(full.holders), list(full.latency)
        while (
            budget is not None
            and items
            and (merged_calls(items) + 2 * len(holders) + 10 * len(latency) > budget)
        ):
            if latency:
                latency.pop()
            elif holders:
                holders.pop()
            else:
                items.pop()  # the probes go first, then the latest due reads
        planned = merged_calls(items) + 2 * len(holders) + 10 * len(latency)
        report = EnrichmentReport(
            planned_credits=planned,
            deferred_credits=max(
                0,
                merged_calls(merge_plan(full, extras, stale_mints=set()))
                + 2 * len(full.holders)
                + 10 * len(full.latency)
                - planned,
            ),
        )
        self.last_merged = []
        chunk: list[ReadItem] = []
        for item in items:
            if merged_keys([*chunk, item]) > MAX_MULTIPLE_ACCOUNTS:
                await self._combined(chunk, report)
                chunk = []
            chunk.append(item)
        if chunk:
            await self._combined(chunk, report)
        for record, was_sampled in holders:
            await self._holders(record, was_sampled, report)
        for record in latency:
            await self._latency(record, report)
        return report

    async def _combined(self, batch: Sequence[ReadItem], report: EnrichmentReport) -> None:
        keys: list[str] = []
        for item in batch:
            if item.mint:
                assert item.record.mint is not None
                keys.append(item.record.mint)
            keys.append(item.record.curve_account)
        answer = await self._call(
            report, self.rpc.get_multiple_accounts(keys, commitment=READ_COMMITMENT)
        )
        if answer is None:
            return
        slot = _context_slot(answer)
        try:
            values = _values(answer, len(keys))
        except ValueError:
            report.errors.append("ACCOUNTS_MALFORMED")
            return
        self.last_merged.extend(batch)
        at = 0
        for item in batch:
            mint: MintFacts | None = None
            if item.mint:
                mint = await self._decode_mint(item.record, values[at], slot, item.purpose, report)
                at += 1
            curve = await self._decode_curve(item.record, values[at], slot, item.purpose, report)
            at += 1
            if item.purpose == "DISCOVERY":
                report.accounts_read += 1
            else:
                report.snapshots_read += 1
            if mint is not None or curve is not None:
                await self._apply(item.record.id, mint, curve, slot)

    async def _save(
        self,
        record: LaunchRecord,
        kind: str,
        purpose: str,
        status: ReadStatus,
        slot: int | None,
        facts: dict[str, Any],
        *,
        sampled_read: bool = False,
    ) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                account_snapshots.insert().values(
                    id=uuid4(),
                    launch_id=record.id,
                    kind=kind,
                    purpose=purpose,
                    status=status.value,
                    slot=slot,
                    read_at=self._wall(),
                    provider=PROVIDER,
                    sampled=sampled_read,
                    facts=facts,
                )
            )

    async def _call(self, report: EnrichmentReport, coroutine: Any) -> Any:
        try:
            return await coroutine
        except RpcError as error:
            report.errors.append(error.code)
            if error.fatal:
                raise
            return None

    async def _accounts(self, batch: Sequence[LaunchRecord], report: EnrichmentReport) -> None:
        keys: list[str] = []
        for record in batch:
            assert record.mint is not None
            keys += [record.mint, record.curve_account]
        answer = await self._call(
            report, self.rpc.get_multiple_accounts(keys, commitment=READ_COMMITMENT)
        )
        if answer is None:
            return
        slot = _context_slot(answer)
        try:
            values = _values(answer, len(keys))
        except ValueError:
            report.errors.append("ACCOUNTS_MALFORMED")
            return
        for index, record in enumerate(batch):
            report.accounts_read += 1
            mint = await self._decode_mint(record, values[2 * index], slot, "DISCOVERY", report)
            curve = await self._decode_curve(
                record, values[2 * index + 1], slot, "DISCOVERY", report
            )
            if mint is not None or curve is not None:
                await self._apply(record.id, mint, curve, slot)

    async def _decode_mint(
        self,
        record: LaunchRecord,
        value: Any,
        slot: int | None,
        purpose: str,
        report: EnrichmentReport,
    ) -> MintFacts | None:
        try:
            raw = _account_bytes(value)
            if raw is None:
                report.count("MINT", ReadStatus.NOT_FOUND)
                await self._save(record, "MINT", purpose, ReadStatus.NOT_FOUND, slot, {})
                return None
            facts = decode_mint(*raw)
        except (AccountLayoutError, ValueError) as error:
            report.count("MINT", ReadStatus.LAYOUT_ERROR)
            await self._save(
                record, "MINT", purpose, ReadStatus.LAYOUT_ERROR, slot, {"error": str(error)[:200]}
            )
            return None
        report.count("MINT", ReadStatus.DECODED)
        await self._save(record, "MINT", purpose, ReadStatus.DECODED, slot, mint_facts_json(facts))
        return facts

    async def _decode_curve(
        self,
        record: LaunchRecord,
        value: Any,
        slot: int | None,
        purpose: str,
        report: EnrichmentReport,
    ) -> CurveFacts | None:
        try:
            raw = _account_bytes(value)
            if raw is None:
                report.count("CURVE", ReadStatus.NOT_FOUND)
                await self._save(record, "CURVE", purpose, ReadStatus.NOT_FOUND, slot, {})
                return None
            data, owner = raw
            if owner != PUMP_FUN_PROGRAM:
                report.count("CURVE", ReadStatus.OWNER_MISMATCH)
                await self._save(
                    record, "CURVE", purpose, ReadStatus.OWNER_MISMATCH, slot, {"owner": owner}
                )
                return None
            facts = decode_bonding_curve(data)
        except (AccountLayoutError, ValueError) as error:
            report.count("CURVE", ReadStatus.LAYOUT_ERROR)
            await self._save(
                record, "CURVE", purpose, ReadStatus.LAYOUT_ERROR, slot, {"error": str(error)[:200]}
            )
            return None
        report.count("CURVE", ReadStatus.DECODED)
        await self._save(
            record, "CURVE", purpose, ReadStatus.DECODED, slot, curve_facts_json(facts)
        )
        return facts

    async def _apply(
        self,
        launch_id: UUID,
        mint: MintFacts | None,
        curve: CurveFacts | None,
        slot: int | None,
    ) -> None:
        """Move the launch's facts to what the chain showed (phase never backwards).

        A provider claim becomes on-chain evidence only when the mint **and**
        the curve decoded in the same read and the curve is the pump.fun curve
        derived from that mint; a curve not derived from the launch's mint is
        never applied.
        """
        now = self._wall()
        async with self.store.transaction() as transaction:
            record = await _locked(transaction, self.sessions, launch_id)
            if record is None:
                return
            flags = list(record.flags)
            update: dict[str, Any] = {}
            if curve is not None and not is_bonding_curve_of(record.curve_account, record.mint):
                flags.append("CURVE_NOT_DERIVED_FROM_MINT")
                curve = None
            claim = "UNVERIFIED_ON_CHAIN" in record.flags
            proven = (
                mint is not None
                and curve is not None
                and is_bonding_curve_of(record.curve_account, record.mint)
            )
            if mint is not None:
                update |= {
                    "decimals": mint.decimals,
                    "supply_raw": mint.supply_raw,
                    "token_program": mint.token_program,
                }
            if curve is not None:
                price = curve_price(curve)
                quote = curve.quote_mint or WRAPPED_SOL_MINT
                if curve.quote_mint is None:
                    flags.append("QUOTE_MINT_SOL_BY_IDL_DEFAULT")
                update |= {
                    "creator": curve.creator,
                    "quote_mint": quote,
                    "price": price,
                    "liquidity_quote_raw": curve.real_quote_reserves,
                }
                if curve.complete and record.phase == LaunchPhase.BONDING_CURVE:
                    update["phase"] = LaunchPhase.CURVE_COMPLETE
                if price is None:
                    flags.append("CURVE_RESERVES_ZERO")
            if slot is not None and slot >= record.latest_slot and (proven or not claim):
                update |= {
                    "latest_slot": slot,
                    "latest_evidence_at": now,
                    "latest_evidence_basis": EvidenceBasis.RECEIVED_AT,
                }
                if proven:
                    flags = [flag for flag in flags if flag not in CLAIM_ONLY_FLAGS]
                flags.append("ACCOUNTS_READ_BY_RPC")
            update["flags"] = tuple(dict.fromkeys(flags))
            update["missing_at_detection"] = record.missing_at_detection
            await transaction.update_launch(record.model_copy(update=update))

    # -- reads for the depth collection (src.solana.live.depth) -----------------

    async def read_accounts(self, batch: Sequence[LaunchRecord]) -> EnrichmentReport:
        """Mint and curve of these launches (≤ 50), decoded and applied as in a pass."""
        if not 0 < len(batch) <= MAX_MULTIPLE_ACCOUNTS // 2:
            raise ValueError("One accounts read covers 1..50 launches")
        report = EnrichmentReport(planned_credits=1, deferred_credits=0)
        await self._accounts(batch, report)
        return report

    async def read_curves(self, batch: Sequence[LaunchRecord], *, purpose: str) -> EnrichmentReport:
        """The curves of these launches (≤ 100) as snapshots with `purpose`."""
        if not 0 < len(batch) <= MAX_MULTIPLE_ACCOUNTS:
            raise ValueError("One curve read covers 1..100 launches")
        report = EnrichmentReport(planned_credits=1, deferred_credits=0)
        await self._snapshots(batch, report, purpose=purpose)
        return report

    async def _snapshots(
        self, batch: Sequence[LaunchRecord], report: EnrichmentReport, *, purpose: str = "OUTCOME"
    ) -> None:
        keys = [record.curve_account for record in batch]
        answer = await self._call(
            report, self.rpc.get_multiple_accounts(keys, commitment=READ_COMMITMENT)
        )
        if answer is None:
            return
        slot = _context_slot(answer)
        try:
            values = _values(answer, len(keys))
        except ValueError:
            report.errors.append("SNAPSHOTS_MALFORMED")
            return
        for record, value in zip(batch, values, strict=True):
            report.snapshots_read += 1
            curve = await self._decode_curve(record, value, slot, purpose, report)
            if curve is not None:
                await self._apply(record.id, None, curve, slot)

    async def _holders(
        self, record: LaunchRecord, was_sampled: bool, report: EnrichmentReport
    ) -> None:
        assert record.mint is not None
        answer = await self._call(
            report, self.rpc.get_token_largest_accounts(record.mint, commitment=READ_COMMITMENT)
        )
        if answer is None:
            return
        slot = _context_slot(answer)
        values = answer.get("value") if isinstance(answer, dict) else None
        if not isinstance(values, list) or not values or len(values) > 20:
            report.count("HOLDERS", ReadStatus.MALFORMED_RESPONSE)
            await self._save(record, "HOLDERS", "HOLDERS", ReadStatus.MALFORMED_RESPONSE, slot, {})
            return
        accounts: list[tuple[str, int]] = []
        for item in values:
            address = item.get("address") if isinstance(item, dict) else None
            amount = item.get("amount") if isinstance(item, dict) else None
            if not isinstance(address, str) or not isinstance(amount, str) or not amount.isdigit():
                report.count("HOLDERS", ReadStatus.MALFORMED_RESPONSE)
                await self._save(
                    record, "HOLDERS", "HOLDERS", ReadStatus.MALFORMED_RESPONSE, slot, {}
                )
                return
            accounts.append((address, int(amount)))
        owners_answer = await self._call(
            report,
            self.rpc.get_multiple_accounts(
                [address for address, _ in accounts], commitment=READ_COMMITMENT
            ),
        )
        owners: list[str | None] = [None] * len(accounts)
        if owners_answer is not None:
            try:
                for index, value in enumerate(_values(owners_answer, len(accounts))):
                    raw = _account_bytes(value)
                    if raw is not None:
                        owners[index] = decode_token_account(*raw).owner
            except (AccountLayoutError, ValueError):
                report.errors.append("HOLDER_OWNERS_MALFORMED")
        report.holders_read += 1
        report.count("HOLDERS", ReadStatus.DECODED)
        await self._save(
            record,
            "HOLDERS",
            "HOLDERS",
            ReadStatus.DECODED,
            slot,
            holder_facts(record, accounts, owners),
            sampled_read=was_sampled,
        )

    async def _latency(self, record: LaunchRecord, report: EnrichmentReport) -> None:
        answer = await self._call(
            report, self.rpc.get_transaction(record.first_signature, commitment=READ_COMMITMENT)
        )
        report.latency_samples += 1
        block_time = answer.get("blockTime") if isinstance(answer, dict) else None
        slot = answer.get("slot") if isinstance(answer, dict) else None
        if isinstance(block_time, int) and not _creates_launch(answer, record):
            # A block time proves a creation time only for the transaction
            # that touched this launch's mint and curve with the pump program
            # and succeeded.
            report.count("TX_TIME", ReadStatus.NOT_THIS_LAUNCH)
            await self._save(
                record,
                "TX_TIME",
                "LATENCY_SAMPLE",
                ReadStatus.NOT_THIS_LAUNCH,
                None,
                {},
                sampled_read=True,
            )
            return
        if not isinstance(block_time, int) or isinstance(block_time, bool) or block_time <= 0:
            report.count("TX_TIME", ReadStatus.NOT_FOUND)
            await self._save(
                record,
                "TX_TIME",
                "LATENCY_SAMPLE",
                ReadStatus.NOT_FOUND,
                None,
                {},
                sampled_read=True,
            )
            return
        created = datetime.fromtimestamp(block_time, UTC)
        report.count("TX_TIME", ReadStatus.DECODED)
        await self._save(
            record,
            "TX_TIME",
            "LATENCY_SAMPLE",
            ReadStatus.DECODED,
            slot if isinstance(slot, int) and not isinstance(slot, bool) else None,
            {"block_time": created.isoformat(), "basis": "BLOCK_TIME (1 s resolution)"},
            sampled_read=True,
        )
        async with self.store.transaction() as transaction:
            current = await _locked(transaction, self.sessions, record.id)
            if current is None:
                return
            if current.created_at is None:
                await transaction.update_launch(
                    current.model_copy(
                        update={
                            "created_at": created,
                            "created_at_basis": TimeBasis.BLOCK_TIME,
                            "flags": tuple(
                                dict.fromkeys((*current.flags, "LATENCY_SAMPLED_BY_RPC"))
                            ),
                        }
                    )
                )


async def _locked(
    transaction: Any, sessions: async_sessionmaker[AsyncSession], launch_id: UUID
) -> LaunchRecord | None:
    """The launch, read FOR UPDATE inside the caller's store transaction."""
    async with sessions() as session:
        row = (
            await session.execute(
                select(launches.c.network, launches.c.source, launches.c.curve_account).where(
                    launches.c.id == launch_id
                )
            )
        ).first()
    if row is None:
        return None
    found: LaunchRecord | None = await transaction.launch(
        row.network, row.source, row.curve_account
    )
    return found


def holder_facts(
    record: LaunchRecord,
    accounts: Sequence[tuple[str, int]],
    owners: Sequence[str | None],
    *,
    creator_detail: bool = False,
) -> dict[str, Any]:
    """Concentration among the largest token accounts; the curve's own vault apart.

    ``creator_detail`` (depth-runner-v2 only) adds the creator's own holding;
    without it the facts stay exactly as earlier runs stored them.
    """
    supply = record.supply_raw
    curve_held = sum(
        amount
        for (_, amount), owner in zip(accounts, owners, strict=True)
        if owner == record.curve_account
    )
    others = sorted(
        (
            (owner, amount)
            for (_, amount), owner in zip(accounts, owners, strict=True)
            if owner != record.curve_account
        ),
        key=lambda item: -item[1],
    )
    unknown_owner = sum(1 for owner, _ in others if owner is None)

    def share(amount: int) -> str | None:
        if not supply:
            return None
        exact = Decimal(amount) / Decimal(supply)
        return format(exact.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN), "f")

    facts: dict[str, Any] = {
        "accounts_seen": len(accounts),
        "scope": "largest token accounts only (≤ 20); smaller holders are UNKNOWN",
        "curve_held_raw": str(curve_held),
        "curve_held_share": share(curve_held),
        "top1_share_excl_curve": share(others[0][1]) if others else None,
        "top10_share_excl_curve": share(sum(amount for _, amount in others[:10])),
        "owners_unknown": unknown_owner,
        "supply_basis": "mint supply read" if supply else "UNKNOWN (mint not read)",
        "creator_among_top": record.creator is not None
        and any(owner == record.creator for owner, _ in others),
        "note": "Holder concentration; not WHALES (trader flow concentration).",
    }
    if creator_detail:
        # The creator's own holding where the largest accounts show it; outside
        # them it is below the smallest one seen (never zero).
        among = record.creator is not None and any(owner == record.creator for owner, _ in others)
        facts["creator_holding"] = (
            "CREATOR_UNKNOWN"
            if record.creator is None
            else ("AMONG_LARGEST" if among else "NOT_AMONG_LARGEST")
        )
        facts["creator_held_share"] = (
            share(sum(amount for owner, amount in others if owner == record.creator))
            if among
            else None
        )
    return facts


__all__ = [
    "PROVIDER",
    "Candidate",
    "Enricher",
    "EnrichmentCaps",
    "EnrichmentReport",
    "Plan",
    "ReadStatus",
    "TaskKind",
    "curve_price",
    "holder_facts",
    "plan",
    "sample_from_snapshot",
    "sampled",
]
