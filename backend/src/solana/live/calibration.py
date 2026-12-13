"""The one-time Helius cost calibration: two method blocks under one approval.

    uv run python -m src.solana.live.calibration plan --out FILE [--per-method N] [--seed S]
    uv run python -m src.solana.live.calibration issue --plan FILE --approval-id ID \\
        --starts-at UTC --ends-at UTC --issued-by NAME
    uv run python -m src.solana.live.calibration preflight --plan FILE --approval-id ID
    uv run python -m src.solana.live.calibration reading --plan FILE --approval-id ID \\
        --phase PHASE --credits N --as-of UTC --reader NAME --source TEXT
    uv run python -m src.solana.live.calibration block --plan FILE --approval-id ID \\
        --method M --transport helius --confirm-live-provider-calls ID --identity-file PATH
    uv run python -m src.solana.live.calibration report --plan FILE --approval-id ID
    uv run python -m src.solana.live.calibration finish --plan FILE --approval-id ID
    uv run python -m src.solana.live.calibration lock --approval-id ID --reason CODE
    uv run python -m src.solana.live.calibration stop

What it measures, and nothing else: the credits Helius bills for one
`getTransaction` and for one `getSignaturesForAddress` (the two methods whose
cost the LIVE04 review could only bound in aggregate). Each method is one
**block**: a series of that method only, against targets that already exist in
the LIVE04 evidence (trade signatures, curve accounts) — no discovery, no new
market data. Between the blocks the operator reads the provider dashboard
until the first block's billing is settled; the second block may start only
when that attribution is unambiguous.

What protects it (every limit enforced before the transport is reached):

- **Plan** (`build_plan`, `verify_plan`): at most 50 requests per method and
  100 in all, both methods, fixed order, targets canonical and distinct, a
  digest over all of it. The plan file lives outside the repository (owner
  only): it holds real signatures and addresses.
- **One approval** (`calibration_approval`, `check_approval`) in the shared
  provider ledger (`providerbudget`): scope `COST_CALIBRATION`, Helius Free,
  exactly the two methods, request cap = planned requests (≤ 100), credit
  cap = planned requests × 10 (≤ 1,000), at most 60 minutes from activation
  (the ledger fixes the effective end), bound in its provenance to the code
  commit, the run id, the plan digest and the blocks. Claimed once by the run
  token derived from the run id; consumed (or locked = REVOKED) at the end.
- **Per request** the ledger reserves 10 credits before anything is sent
  (consumer MONITORING; day, month, billing period, consumer share and the
  approval caps checked atomically); the transport sends one armed attempt
  per reservation; only a request proven unsent is released.
- **Per method** at most the plan's count, and a block runs once: an approval
  that already holds a reservation for a method refuses that block again.
- **Serial, paced**: one request at a time, the wallet transport's send pace
  (≤ 8/s, ≤ 120/min) — the existing rate limits, unchanged.
- **The first HTTP 429** (or 401/403, a redirect, an untrusted clock, a wrong
  response id) halts the block at once; the approval is locked (REVOKED) on
  the spot, nothing is retried or resumed.
- **Deadline**: the block stops before the approval's effective end and
  before its own 15-minute limit; an external watchdog (`src.solana.live.watchdog`)
  bound to this process's identity terminates it if it does not.
- **Exclusivity**: no observer, wallet pilot or other calibration process, the
  key file not open elsewhere, an advisory lock on the ledger (the same one
  the wallet pilot takes).

Billing attribution (`attribute`): a dashboard reading is a statement of the
operator with provenance (`reading`), never invented here. A block's credits
are attributed only between two *settled* readings — the last two before the
block equal, the first after it at least 10 minutes after the block's last
request and the two after it equal again, at least 3 minutes apart. Elapsed
time alone proves nothing; a moving reading is UNCLEAR. A cost per request is
VERIFIED only when every sent request was answered alike and the delta is an
exact multiple of the requests; otherwise the cost stays bounded, not
verified. UNCLEAR attribution locks the approval and leaves every reservation
as it is.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.live.costs import HELIUS_EXPECTED_CREDITS, HELIUS_RESERVED_CREDITS
from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    RETIRED_APPROVALS,
    ApprovalSpec,
    ApprovalState,
    BillingStatement,
    BudgetRefused,
    Consumer,
    SharedBudget,
    record_billing_statement,
)
from src.solana.providerbudget.sql import approvals, billing_records, reservations
from src.solana.wallets.address import AddressError, canonical
from src.solana.wallets.analysis import (
    ProviderHalt,
    ProviderUnavailable,
    RunStop,
    UnsupportedTransactionVersion,
)
from src.solana.wallets.history import HistoryError, checked_signature

CALIBRATION_RULES: Final = "helius-cost-calibration-v1"
PLAN_SCHEMA: Final = "rh-helius-cost-calibration-plan/1"
SCOPE: Final = "COST_CALIBRATION"
ORDER: Final = "RH-INTELLIGENCE-CALIBRATION-01"
APPROVAL_PATTERN: Final = re.compile(r"RH_SOLANA_COST_CALIBRATION_[0-9]{2}")
FIXTURE_APPROVAL_PATTERN: Final = re.compile(r"FIXTURE_[A-Z0-9_]{1,60}")
COMMAND_MARKER: Final = "src.solana.live.calibration"
# The block order is fixed: the confirmed method first, the conflicting one second.
METHODS: Final = ("getTransaction", "getSignaturesForAddress")
MAX_REQUESTS_PER_METHOD: Final = 50
MAX_REQUESTS: Final = 100
RESERVED_PER_REQUEST: Final = 10
MAX_RESERVED_CREDITS: Final = 1_000
MAX_WINDOW_SECONDS: Final = 3_600
BLOCK_SECONDS: Final = 900
DEFAULT_PER_METHOD: Final = 40
SIGNATURE_PAGE: Final = 1_000  # what the depth paths ask for (production parameters)
TRANSACTION_COMMITMENT: Final = "finalized"
CONSUMER: Final = Consumer.MONITORING
# A block stops after this many failed (non-halting) requests: its billing would
# no longer be one variant.
MAX_FAILED_REQUESTS: Final = 5
# Billing attribution: settled readings, not elapsed time.
BILLING_GAP_SECONDS: Final = 600
SETTLE_CONFIRM_SECONDS: Final = 180
READING_BASIS: Final = "PROVIDER_DASHBOARD"
PHASES: Final = (
    "BEFORE_getTransaction",
    "AFTER_getTransaction",
    "AFTER_getSignaturesForAddress",
)
# Environment.
CODE_SHA_ENV: Final = "SOLANA_LIVE_CODE_SHA"
LIVE_CONFIRM_ENV: Final = "SOLANA_COST_CALIBRATION_APPROVAL"
STATE_DIR_ENV: Final = "SOLANA_CALIBRATION_STATE_DIR"
SOURCE_URL_ENV: Final = "SOLANA_CALIBRATION_SOURCE_URL"
STOP_FILE: Final = "STOP"
REFUSED: Final = 2
STOPPED: Final = 3

if RESERVED_PER_REQUEST * MAX_REQUESTS > MAX_RESERVED_CREDITS:  # pragma: no cover - static
    raise AssertionError("the request cap must fit the credit cap")
if any(HELIUS_RESERVED_CREDITS[method] != RESERVED_PER_REQUEST for method in METHODS):
    raise AssertionError("the calibration reserves what the cost model reserves")


class CalibrationRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def run_token(run_id: str) -> str:
    return f"cost-calibration:{run_id}"


def expected_credits(method: str) -> int:
    expected, _ = HELIUS_EXPECTED_CREDITS[method]
    return RESERVED_PER_REQUEST if expected is None else min(expected, RESERVED_PER_REQUEST)


# -- the plan ----------------------------------------------------------------------


def _signature(value: str) -> str:
    try:
        return checked_signature(value)
    except HistoryError:
        raise CalibrationRefused("PLAN_TARGET_NOT_A_SIGNATURE") from None


def _address(value: str) -> str:
    try:
        return canonical(value)
    except AddressError:
        raise CalibrationRefused("PLAN_TARGET_NOT_AN_ADDRESS") from None


def _pick(values: Sequence[str], count: int, seed: str) -> list[str]:
    """`count` distinct values, chosen reproducibly (seeded hash order), never at random."""
    unique = sorted(set(values))
    ranked = sorted(unique, key=lambda item: hashlib.sha256(f"{seed}:{item}".encode()).hexdigest())
    return ranked[:count]


def build_plan(
    signatures: Sequence[str],
    addresses: Sequence[str],
    *,
    per_method: int = DEFAULT_PER_METHOD,
    seed: str = "cost-calibration-01",
    run_id: str | None = None,
    source: Mapping[str, Any] | None = None,
    fixture: bool = False,
) -> dict[str, Any]:
    """The calibration plan from targets already in the evidence (nothing discovered)."""
    if not 1 <= per_method <= MAX_REQUESTS_PER_METHOD:
        raise CalibrationRefused("PLAN_EXCEEDS_METHOD_LIMIT")
    picked = {
        "getTransaction": [_signature(item) for item in _pick(signatures, per_method, seed)],
        "getSignaturesForAddress": [_address(item) for item in _pick(addresses, per_method, seed)],
    }
    if any(len(items) < per_method for items in picked.values()):
        raise CalibrationRefused("PLAN_NOT_ENOUGH_KNOWN_TARGETS")
    blocks = [
        {
            "method": "getTransaction",
            "requests": per_method,
            "params": {
                "encoding": "json",
                "commitment": TRANSACTION_COMMITMENT,
                "maxSupportedTransactionVersion": 0,
            },
            "targets": picked["getTransaction"],
        },
        {
            "method": "getSignaturesForAddress",
            "requests": per_method,
            "params": {"limit": SIGNATURE_PAGE, "commitment": "finalized"},
            "targets": picked["getSignaturesForAddress"],
        },
    ]
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "rules": CALIBRATION_RULES,
        "order": ORDER,
        "run_id": run_id or str(uuid4()),
        "seed": seed,
        "fixture": fixture,
        "provider": HELIUS_FREE,
        "consumer": CONSUMER.value,
        "blocks": blocks,
        "limits": limits_document(),
        "source": dict(source or {}),
    }
    plan["digest"] = _digest(plan)
    verify_plan(plan, expect_fixture=fixture)
    return plan


def limits_document() -> dict[str, int]:
    return {
        "max_requests_per_method": MAX_REQUESTS_PER_METHOD,
        "max_requests": MAX_REQUESTS,
        "reserved_per_request": RESERVED_PER_REQUEST,
        "max_reserved_credits": MAX_RESERVED_CREDITS,
        "max_window_seconds": MAX_WINDOW_SECONDS,
        "block_seconds": BLOCK_SECONDS,
        "max_concurrency": 1,
        "billing_gap_seconds": BILLING_GAP_SECONDS,
        "settle_confirm_seconds": SETTLE_CONFIRM_SECONDS,
    }


def verify_plan(plan: Mapping[str, Any], *, expect_fixture: bool) -> dict[str, Any]:
    """The plan as it must be, or CalibrationRefused (nothing is repaired)."""
    if not isinstance(plan, Mapping) or plan.get("schema") != PLAN_SCHEMA:
        raise CalibrationRefused("PLAN_SCHEMA")
    body = {key: value for key, value in plan.items() if key != "digest"}
    if plan.get("digest") != _digest(body):
        raise CalibrationRefused("PLAN_DIGEST_MISMATCH")
    if bool(plan.get("fixture")) != expect_fixture:
        raise CalibrationRefused("PLAN_FIXTURE_MISMATCH")
    if plan.get("limits") != limits_document():
        raise CalibrationRefused("PLAN_LIMITS_CHANGED")
    if plan.get("provider") != HELIUS_FREE or plan.get("consumer") != CONSUMER.value:
        raise CalibrationRefused("PLAN_PROVIDER")
    try:
        UUID(str(plan.get("run_id")))
    except ValueError:
        raise CalibrationRefused("PLAN_RUN_ID") from None
    blocks = plan.get("blocks")
    if not isinstance(blocks, list) or [b.get("method") for b in blocks] != list(METHODS):
        raise CalibrationRefused("PLAN_BLOCK_ORDER")
    total = 0
    for block in blocks:
        targets = block.get("targets")
        requests = block.get("requests")
        if not isinstance(targets, list) or not isinstance(requests, int):
            raise CalibrationRefused("PLAN_BLOCK_MALFORMED")
        if not 1 <= requests <= MAX_REQUESTS_PER_METHOD or len(targets) != requests:
            raise CalibrationRefused("PLAN_EXCEEDS_METHOD_LIMIT")
        if len(set(targets)) != len(targets):
            raise CalibrationRefused("PLAN_TARGETS_NOT_DISTINCT")
        check = _signature if block["method"] == "getTransaction" else _address
        if any(check(item) != item for item in targets):
            raise CalibrationRefused("PLAN_TARGET_NOT_CANONICAL")
        total += requests
    if total > MAX_REQUESTS or total * RESERVED_PER_REQUEST > MAX_RESERVED_CREDITS:
        raise CalibrationRefused("PLAN_EXCEEDS_LIMITS")
    return {"run_id": plan["run_id"], "digest": plan["digest"], "requests": total}


def plan_block(plan: Mapping[str, Any], method: str) -> Mapping[str, Any]:
    for block in plan["blocks"]:
        if block["method"] == method:
            return block  # type: ignore[no-any-return]
    raise CalibrationRefused("METHOD_NOT_IN_PLAN")


def plan_requests(plan: Mapping[str, Any]) -> int:
    return sum(int(block["requests"]) for block in plan["blocks"])


def save_plan(plan: Mapping[str, Any], path: Path, *, repository: Path | None = None) -> Path:
    """Owner-only, never inside the repository, never over a file."""
    path = path.resolve()
    if repository is not None and path.is_relative_to(repository.resolve()):
        raise CalibrationRefused("PLAN_FILE_INSIDE_REPOSITORY")
    if path.exists() or path.is_symlink():
        raise CalibrationRefused("PLAN_FILE_EXISTS")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(plan, handle, indent=1, sort_keys=True)
        handle.write("\n")
    return path


def load_plan(path: Path, *, expect_fixture: bool) -> dict[str, Any]:
    try:
        info = path.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CalibrationRefused("PLAN_FILE_NOT_PRIVATE")
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CalibrationRefused("PLAN_UNREADABLE") from None
    verify_plan(plan, expect_fixture=expect_fixture)
    return dict(plan)


# -- the approval ------------------------------------------------------------------


def approval_id_for(value: str, *, simulated: bool) -> str:
    if value in RETIRED_APPROVALS:
        raise CalibrationRefused("APPROVAL_CONSUMED")
    pattern = FIXTURE_APPROVAL_PATTERN if simulated else APPROVAL_PATTERN
    if not pattern.fullmatch(value):
        raise CalibrationRefused("APPROVAL_ID_NOT_FOR_THIS_TRANSPORT")
    return value


def calibration_approval(
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    code_sha: str,
    starts_at: datetime,
    ends_at: datetime,
    issued_by: str,
) -> ApprovalSpec:
    """The one approval both blocks run under, bound to code, run, plan and limits."""
    verify_plan(plan, expect_fixture=bool(plan.get("fixture")))
    if not re.fullmatch(r"[0-9a-f]{40}", code_sha):
        raise CalibrationRefused("CODE_SHA_INVALID")
    if not starts_at < ends_at:
        raise CalibrationRefused("APPROVAL_WINDOW_INVALID")
    requests = plan_requests(plan)
    return ApprovalSpec(
        approval_id=approval_id,
        scope=SCOPE,
        provider=HELIUS_FREE,
        methods=METHODS,
        max_duration_seconds=MAX_WINDOW_SECONDS,
        wallet_limit=0,
        request_limit=requests,
        credit_limit=requests * RESERVED_PER_REQUEST,
        starts_at=starts_at,
        ends_at=ends_at,
        issued_by=issued_by,
        provenance=binding(plan, code_sha),
    )


def binding(plan: Mapping[str, Any], code_sha: str) -> dict[str, Any]:
    return {
        "order": ORDER,
        "rules": CALIBRATION_RULES,
        "code_sha": code_sha,
        "run_id": plan["run_id"],
        "plan_digest": plan["digest"],
        "consumer": CONSUMER.value,
        "blocks": [
            {"method": block["method"], "requests": block["requests"]} for block in plan["blocks"]
        ],
        "limits": limits_document(),
    }


def check_approval(
    info: Mapping[str, Any] | None,
    plan: Mapping[str, Any],
    *,
    code_sha: str,
    claim: str | None = None,
    expect_state: str = "ACTIVE",
) -> dict[str, Any]:
    """The ledger's approval is exactly the one bound to this code, run and plan.

    `expect_state="ISSUED"` is the check before activation: the same binding,
    no activation window yet."""
    if info is None:
        raise CalibrationRefused("APPROVAL_UNKNOWN")
    if expect_state not in ("ACTIVE", "ISSUED"):
        raise ValueError("expect_state is ACTIVE or ISSUED")
    if info.get("approval_id") in RETIRED_APPROVALS:
        raise CalibrationRefused("APPROVAL_RETIRED")
    if info["state"] != ApprovalState(expect_state):
        raise CalibrationRefused(f"APPROVAL_{info['state']}")
    if info["scope"] != SCOPE:
        raise CalibrationRefused("APPROVAL_SCOPE")
    if info["provider"] != HELIUS_FREE:
        raise CalibrationRefused("APPROVAL_PROVIDER")
    if sorted(info["methods"]) != sorted(METHODS):
        raise CalibrationRefused("APPROVAL_METHODS")
    requests = plan_requests(plan)
    if (
        info["request_limit"] != requests
        or info["credit_limit"] != requests * RESERVED_PER_REQUEST
        or info["request_limit"] > MAX_REQUESTS
        or info["credit_limit"] > MAX_RESERVED_CREDITS
        or info["max_duration_seconds"] > MAX_WINDOW_SECONDS
        or info["wallet_limit"] != 0
    ):
        raise CalibrationRefused("APPROVAL_LIMITS")
    if info.get("provenance") != binding(plan, code_sha):
        raise CalibrationRefused("APPROVAL_BINDING_MISMATCH")
    if expect_state == "ISSUED":
        return dict(info)
    activated, end = info.get("activated_at"), info.get("effective_end")
    if activated is None or end is None:
        raise CalibrationRefused("APPROVAL_NOT_ACTIVATED")
    if (_aware(end) - _aware(activated)).total_seconds() > MAX_WINDOW_SECONDS:
        raise CalibrationRefused("APPROVAL_WINDOW_TOO_LONG")
    claimed = info.get("claimed_by")
    if claimed is not None and claimed != claim:
        raise CalibrationRefused("APPROVAL_CLAIMED_BY_ANOTHER_RUN")
    return dict(info)


async def approval_record(budget: SharedBudget, approval_id: str) -> dict[str, Any] | None:
    """The ledger's approval with what the binding check needs (provenance, activation)."""
    info = await budget.approval(approval_id)
    if info is None:
        return None
    async with budget.sessions() as session:
        row = (
            await session.execute(
                select(approvals.c.provenance, approvals.c.activated_at).where(
                    approvals.c.approval_id == approval_id
                )
            )
        ).one()
    activated = None if row.activated_at is None else _aware(row.activated_at)
    return {**info, "provenance": row.provenance, "activated_at": activated}


def _aware(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise CalibrationRefused("TIME_INVALID")
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# -- what the ledger already holds for this approval ---------------------------------


@dataclass(frozen=True)
class LedgerBlock:
    method: str
    reservations: int
    open: int
    sent: int
    released: int
    first_at: datetime | None
    last_at: datetime | None
    outcomes: dict[str, int]


async def ledger_blocks(
    sessions: async_sessionmaker[AsyncSession], approval_id: str
) -> dict[str, LedgerBlock]:
    """Per method: what the ledger reserved under this approval (authoritative)."""
    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    reservations.c.method,
                    reservations.c.state,
                    reservations.c.request_sent,
                    reservations.c.outcome,
                    reservations.c.created_at,
                    reservations.c.settled_at,
                ).where(reservations.c.approval_id == approval_id)
            )
        ).all()
    found: dict[str, LedgerBlock] = {}
    for method in METHODS:
        mine = [row for row in rows if row.method == method]
        times = [_aware(row.created_at) for row in mine] + [
            _aware(row.settled_at) for row in mine if row.settled_at is not None
        ]
        outcomes: dict[str, int] = {}
        for row in mine:
            key = str(row.outcome or row.state)
            outcomes[key] = outcomes.get(key, 0) + 1
        found[method] = LedgerBlock(
            method=method,
            reservations=len(mine),
            open=sum(1 for row in mine if row.state == "RESERVED"),
            sent=sum(1 for row in mine if row.state == "SETTLED"),
            released=sum(1 for row in mine if row.state == "RELEASED"),
            first_at=min(times) if times else None,
            last_at=max(times) if times else None,
            outcomes=dict(sorted(outcomes.items())),
        )
    return found


# -- dashboard readings and their attribution -----------------------------------------


@dataclass(frozen=True)
class Reading:
    credits: int
    as_of: datetime
    phase: str


async def record_reading(
    sessions: async_sessionmaker[AsyncSession],
    *,
    period_id: str,
    approval_id: str,
    phase: str,
    credits: int,
    as_of: datetime,
    reader: str,
    source: str,
    now: datetime,
) -> None:
    """A dashboard reading as the operator stated it (never derived here)."""
    if phase not in PHASES:
        raise CalibrationRefused("READING_PHASE_UNKNOWN")
    if credits < 0:
        raise CalibrationRefused("READING_NEGATIVE")
    if as_of.tzinfo is None:
        raise CalibrationRefused("READING_NEEDS_A_TIME_ZONE")
    if as_of > now + timedelta(seconds=120):
        raise CalibrationRefused("READING_IN_THE_FUTURE")
    if not reader.strip() or not source.strip():
        raise CalibrationRefused("READING_PROVENANCE_MISSING")
    await record_billing_statement(
        sessions,
        BillingStatement(
            provider=HELIUS_FREE,
            period_id=period_id,
            credits_used=credits,
            basis=READING_BASIS,
            provenance={
                "order": ORDER,
                "approval_id": approval_id,
                "phase": phase,
                "reader": reader[:80],
                "source": source[:160],
                "rules": CALIBRATION_RULES,
            },
            as_of=as_of,
        ),
        now=now,
    )


async def readings(
    sessions: async_sessionmaker[AsyncSession], approval_id: str
) -> dict[str, list[Reading]]:
    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    billing_records.c.credits_used,
                    billing_records.c.as_of,
                    billing_records.c.provenance,
                    billing_records.c.basis,
                ).order_by(billing_records.c.recorded_at)
            )
        ).all()
    found: dict[str, list[Reading]] = {phase: [] for phase in PHASES}
    for row in rows:
        provenance = row.provenance if isinstance(row.provenance, Mapping) else {}
        if row.basis != READING_BASIS or provenance.get("approval_id") != approval_id:
            continue
        phase = provenance.get("phase")
        if phase in found and row.as_of is not None:
            found[phase].append(Reading(int(row.credits_used), _aware(row.as_of), phase))
    for phase in found:
        found[phase].sort(key=lambda item: item.as_of)
    return found


def settled(series: Sequence[Reading], *, confirm_seconds: int = SETTLE_CONFIRM_SECONDS) -> bool:
    """The last two readings agree and lie far enough apart: billing has settled."""
    if len(series) < 2:
        return False
    first, last = series[-2], series[-1]
    return (
        first.credits == last.credits
        and (last.as_of - first.as_of).total_seconds() >= confirm_seconds
    )


@dataclass
class Attribution:
    method: str
    status: str  # ATTRIBUTED, UNCLEAR, INSUFFICIENT_READINGS, NOT_RUN
    reason: str | None = None
    before: int | None = None
    after: int | None = None
    delta: int | None = None
    sent: int = 0
    reserved: int = 0
    cost: str = "NOT_DETERMINED"  # VERIFIED, BOUNDED, NOT_DETERMINED
    credits_per_request: float | None = None
    verified_credits: int | None = None
    bounds: tuple[int, int] | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def attribute(
    method: str,
    block: LedgerBlock | None,
    before: Sequence[Reading],
    after: Sequence[Reading],
    *,
    exclusive: bool,
    gap_seconds: int = BILLING_GAP_SECONDS,
    confirm_seconds: int = SETTLE_CONFIRM_SECONDS,
) -> Attribution:
    """The block's billed credits, only when nothing else can have moved the counter."""
    if block is None or block.reservations == 0:
        return Attribution(method, "NOT_RUN")
    result = Attribution(method, "UNCLEAR", sent=block.sent, reserved=block.reservations)
    if block.open:
        result.reason = "RESERVATIONS_OPEN"
        return result
    if not exclusive:
        result.reason = "KEY_NOT_EXCLUSIVE"
        return result
    if not settled(before, confirm_seconds=confirm_seconds) or not settled(
        after, confirm_seconds=confirm_seconds
    ):
        result.status, result.reason = "INSUFFICIENT_READINGS", "READINGS_NOT_SETTLED"
        return result
    assert block.first_at is not None and block.last_at is not None
    if before[-1].as_of > block.first_at:
        result.reason = "BEFORE_READING_AFTER_BLOCK_START"
        return result
    if (after[-2].as_of - block.last_at).total_seconds() < gap_seconds:
        result.status, result.reason = "INSUFFICIENT_READINGS", "BILLING_GAP_TOO_SHORT"
        return result
    result.before, result.after = before[-1].credits, after[-1].credits
    delta = result.after - result.before
    result.delta = delta
    if delta < 0:
        result.reason = "DASHBOARD_WENT_BACK"
        return result
    if delta > block.reservations * RESERVED_PER_REQUEST:
        result.reason = "DELTA_ABOVE_RESERVED"
        return result
    if block.sent == 0:
        result.reason = "NOTHING_SENT" if delta else None
        result.status = "UNCLEAR" if delta else "ATTRIBUTED"
        return result
    result.status = "ATTRIBUTED"
    result.credits_per_request = round(delta / block.sent, 4)
    answered_alike = set(block.outcomes) == {"OK"}
    if answered_alike and delta % block.sent == 0 and delta > 0:
        result.cost = "VERIFIED"
        result.verified_credits = delta // block.sent
    else:
        result.cost = "BOUNDED"
        result.bounds = (0, delta)
        if not answered_alike:
            result.notes.append("NOT_ALL_REQUESTS_ANSWERED_ALIKE")
        if delta % block.sent:
            result.notes.append("DELTA_NOT_A_MULTIPLE_OF_REQUESTS")
        if delta == 0:
            result.notes.append("NOTHING_BILLED")
    return result


def cost_decision(attributions: Mapping[str, Attribution]) -> dict[str, Any]:
    """Per method: keep the 10-credit reservation unless the cost is VERIFIED.

    Even a verified cost is one variant (one parameter set, answered requests):
    the reservation is lowered at most to twice the verified cost (never below
    2, never above 10), and an error answer or another parameter set is not
    covered by it. Nothing here changes a cap or starts anything."""
    decided: dict[str, Any] = {}
    for method in METHODS:
        item = attributions.get(method)
        if item is None or item.status != "ATTRIBUTED" or item.cost != "VERIFIED":
            decided[method] = {
                "reserved": RESERVED_PER_REQUEST,
                "decision": "KEEP",
                "basis": None if item is None else f"{item.status}/{item.cost}",
            }
            continue
        assert item.verified_credits is not None
        proposed = min(RESERVED_PER_REQUEST, max(2, 2 * item.verified_credits))
        decided[method] = {
            "reserved": proposed,
            "decision": "LOWER" if proposed < RESERVED_PER_REQUEST else "KEEP",
            "basis": f"VERIFIED {item.verified_credits} per request over {item.sent}",
            "variant": "answered requests, plan parameters only",
        }
    return decided


# -- the block runner ----------------------------------------------------------------


@dataclass
class BlockResult:
    method: str
    planned: int
    reserved: int = 0
    sent: int = 0
    answered: int = 0
    not_found: int = 0
    unsupported_version: int = 0
    failed: int = 0
    not_sent: int = 0
    stop_reason: str | None = None
    halted: bool = False
    started_at: str | None = None
    ended_at: str | None = None
    categories: dict[str, int] = field(default_factory=dict)
    http_status: dict[str, int] = field(default_factory=dict)
    response_bytes: int = 0
    provider_clock: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _count(table: dict[str, int], key: str) -> None:
    table[key] = table.get(key, 0) + 1


async def run_block(
    budget: SharedBudget,
    port: Any,
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    method: str,
    claim: str,
    gate: Callable[[], str | None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> BlockResult:
    """One block: the plan's targets for one method, serial, each reserved first."""
    block = plan_block(plan, method)
    targets = list(block["targets"])
    result = BlockResult(method=method, planned=len(targets))
    result.started_at = clock().isoformat()
    for target in targets:
        if (reason := gate()) is not None:
            result.stop_reason = reason
            break
        if (reason := await port.pace(gate)) is not None:
            result.stop_reason = reason
            break
        try:
            reservation = await budget.reserve(
                consumer=CONSUMER,
                approval_id=approval_id,
                method=method,
                reserved=RESERVED_PER_REQUEST,
                expected=expected_credits(method),
                claim=claim,
            )
        except BudgetRefused as refused:
            result.stop_reason = f"BUDGET:{refused.code}"[:60]
            break
        result.reserved += 1
        before = port.attempts
        outcome = "OK"
        halt: str | None = None
        try:
            if (reason := gate()) is not None:
                raise RunStop(reason)  # closed while the ledger answered: never sent
            port.arm(method)
            if method == "getTransaction":
                answer: object = await port.transaction(target, commitment=TRANSACTION_COMMITMENT)
                if answer is None:
                    outcome = "NOT_FOUND"
            else:
                answer = await port.signatures(
                    target, before=None, until=None, limit=int(block["params"]["limit"])
                )
        except UnsupportedTransactionVersion:
            outcome = "RPC_-32015"
        except ProviderHalt as error:
            outcome = str(getattr(error, "outcome", None) or error.reason)[:60]
            halt = error.reason
        except RunStop as error:
            outcome = f"NOT_SENT:{error.reason}"[:60]
            result.stop_reason = error.reason
        except ProviderUnavailable as error:
            outcome = str(getattr(error, "outcome", None) or error)[:60]
        finally:
            port.disarm()
        sent = port.attempts != before
        if not sent and not outcome.startswith("NOT_SENT"):
            outcome = f"NOT_SENT:{outcome}"[:60]
        await budget.settle(reservation.id, sent=sent, outcome=outcome)
        exchange = port.last_exchange if sent else None
        if isinstance(exchange, Mapping):
            _count(result.categories, str(exchange.get("category")))
            status = exchange.get("http_status")
            _count(result.http_status, "NONE" if status is None else str(status))
            result.response_bytes += int(exchange.get("response_bytes") or 0)
            clock_state = exchange.get("provider_clock")
            if isinstance(clock_state, str) and clock_state != "NOT_CHECKED":
                _count(result.provider_clock, clock_state)
        if not sent:
            result.not_sent += 1
        else:
            result.sent += 1
            if outcome == "OK":
                result.answered += 1
            elif outcome == "NOT_FOUND":
                result.not_found += 1
            elif outcome == "RPC_-32015":
                result.unsupported_version += 1
            else:
                result.failed += 1
        if halt is not None:
            result.stop_reason, result.halted = halt, True
            break
        if result.stop_reason is not None:
            break
        if result.failed >= MAX_FAILED_REQUESTS:
            result.stop_reason = "TOO_MANY_FAILED_REQUESTS"
            break
    result.ended_at = clock().isoformat()
    return result


async def block_allowed(
    budget: SharedBudget,
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    method: str,
    exclusive: bool,
) -> dict[str, Any]:
    """Whether `method`'s block may start: once, in order, after a clear attribution."""
    sessions = budget.sessions
    done = await ledger_blocks(sessions, approval_id)
    if done[method].reservations:
        raise CalibrationRefused("BLOCK_ALREADY_RUN")
    index = METHODS.index(method)
    found = await readings(sessions, approval_id)
    if not settled(found["BEFORE_getTransaction"]):
        raise CalibrationRefused("BASELINE_NOT_SETTLED")
    if index == 0:
        if any(item.reservations for item in done.values()):
            raise CalibrationRefused("BLOCK_ORDER")
        return {"method": method, "baseline": found["BEFORE_getTransaction"][-1].credits}
    previous = METHODS[index - 1]
    verdict = attribute(
        previous,
        done[previous],
        found[f"BEFORE_{previous}"],
        found[f"AFTER_{previous}"],
        exclusive=exclusive,
    )
    if verdict.status != "ATTRIBUTED":
        raise CalibrationRefused(f"PREVIOUS_BLOCK_NOT_ATTRIBUTED:{verdict.reason}")
    return {"method": method, "previous": verdict.as_dict()}


def phase_series(found: Mapping[str, list[Reading]], method: str) -> list[Reading]:
    """The readings before a block: the baseline, or the previous block's settled after."""
    index = METHODS.index(method)
    if index == 0:
        return list(found["BEFORE_getTransaction"])
    return list(found[f"AFTER_{METHODS[index - 1]}"])


async def report(budget: SharedBudget, approval_id: str, *, exclusive: bool) -> dict[str, Any]:
    done = await ledger_blocks(budget.sessions, approval_id)
    found = await readings(budget.sessions, approval_id)
    attributions = {
        method: attribute(
            method,
            done[method],
            phase_series(found, method),
            found[f"AFTER_{method}"],
            exclusive=exclusive,
        )
        for method in METHODS
    }
    return {
        "rules": CALIBRATION_RULES,
        "approval": await budget.approval(approval_id),
        "ledger": {method: asdict(item) for method, item in done.items()},
        "readings": {phase: [asdict(item) for item in items] for phase, items in found.items()},
        "attribution": {method: item.as_dict() for method, item in attributions.items()},
        "cost_decision": cost_decision(attributions),
    }


async def lock(budget: SharedBudget, approval_id: str, *, actor: str) -> str:
    """Lock the approval (REVOKED): no further request, reservations untouched."""
    try:
        await budget.finish(approval_id, actor=actor[:80], state=ApprovalState.REVOKED)
    except BudgetRefused:
        pass  # already consumed, revoked or expired: it is locked either way
    info = await budget.approval(approval_id)
    return "UNKNOWN" if info is None else str(info["state"])


async def finish(budget: SharedBudget, approval_id: str, *, actor: str) -> str:
    """Consume the approval after the run; a consumed approval is never usable again."""
    try:
        await budget.finish(approval_id, actor=actor[:80])
    except BudgetRefused:
        pass
    info = await budget.approval(approval_id)
    return "UNKNOWN" if info is None else str(info["state"])


# -- the gate: stop file, signals, deadline, exclusivity ---------------------------------


@dataclass
class Gate:
    deadline_monotonic: float
    state_dir: Path | None
    exclusivity: Callable[[], bool] | None = None
    rescan_seconds: float = 30.0
    monotonic: Callable[[], float] = time.monotonic
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    lost: list[str] = field(default_factory=list)
    _last_scan: float = 0.0

    def __call__(self) -> str | None:
        if self.stopped.is_set():
            return "STOP_REQUESTED"
        if self.state_dir is not None and (self.state_dir / STOP_FILE).exists():
            return "STOP_REQUESTED"
        now = self.monotonic()
        if now >= self.deadline_monotonic:
            return "TIME_LIMIT"
        if self.exclusivity is not None and not self.lost:
            if now - self._last_scan >= self.rescan_seconds:
                self._last_scan = now
                try:
                    exclusive = self.exclusivity()
                except Exception:  # noqa: BLE001 - a scan that fails is no proof
                    exclusive = False
                if not exclusive:
                    self.lost.append("EXCLUSIVITY_LOST")
        return self.lost[0] if self.lost else None


def block_deadline(
    effective_end: datetime, now: datetime, *, margin_seconds: float = 30.0
) -> float:
    """Seconds this block may still send: before the approval ends and ≤ 15 minutes."""
    remaining = (effective_end - now).total_seconds() - margin_seconds
    return max(0.0, min(float(BLOCK_SECONDS), remaining))


# -- command line ----------------------------------------------------------------------


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


def _utc(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CalibrationRefused("TIME_INVALID") from None
    if moment.tzinfo is None:
        raise CalibrationRefused("TIME_NEEDS_A_TIME_ZONE")
    return moment.astimezone(UTC)


def _state_dir(environ: Mapping[str, str]) -> Path:
    value = environ.get(STATE_DIR_ENV, "").strip()
    if not value or not Path(value).is_absolute() or not Path(value).is_dir():
        raise CalibrationRefused(f"{STATE_DIR_ENV} must name an existing absolute directory")
    path = Path(value)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CalibrationRefused("STATE_DIR_NOT_PRIVATE")
    return path


async def _candidates(url: str) -> tuple[list[str], list[str], dict[str, Any]]:
    """Known trade signatures and curve accounts from the LIVE04 evidence, read only."""
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            signatures = list(
                (
                    await connection.execute(
                        text(
                            "SELECT DISTINCT signature "
                            "FROM solana_discovery.solana_trade_observations"
                        )
                    )
                ).scalars()
            )
            addresses = list(
                (
                    await connection.execute(
                        text(
                            "SELECT DISTINCT curve_account FROM solana_discovery.solana_launches "
                            "WHERE curve_account IS NOT NULL"
                        )
                    )
                ).scalars()
            )
            await connection.rollback()
    finally:
        await engine.dispose()
    source = {
        "database": str(make_url(url).database),
        "signatures_known": len(signatures),
        "addresses_known": len(addresses),
        "selection": "seeded sha256 order over known values (no discovery)",
    }
    return [str(item) for item in signatures], [str(item) for item in addresses], source


@dataclass
class _Context:
    budget: SharedBudget
    engine: Any


async def _open_ledger(environ: Mapping[str, str]) -> _Context:
    from sqlalchemy.ext.asyncio import create_async_engine

    from src.solana.providerbudget.persistence import (
        LedgerUnavailable,
        assert_budget_database,
        budget_url,
        pinned_ledger,
        schema_version,
    )

    engine = create_async_engine(budget_url(environ), pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            await assert_budget_database(connection)
            if await schema_version(connection) is None:
                raise LedgerUnavailable("The ledger schema is missing")
        budget = SharedBudget(
            async_sessionmaker(engine, expire_on_commit=False), ledger_id=pinned_ledger(environ)
        )
        await budget.check()
    except BaseException:
        await engine.dispose()
        raise
    return _Context(budget, engine)


def exclusive_now(key_file: Path | None) -> dict[str, Any]:
    from src.solana.wallets.live import exclusivity

    return exclusivity(key_file)


async def run_live_block(
    context: _Context,
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    method: str,
    simulated: bool,
    environ: Mapping[str, str],
    identity_file: Path | None,
    inner: Any = None,
    exclusivity_check: Callable[[], bool] | None = None,
    lock_factory: Callable[[Any, str], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
    clock_statement: Any = None,
) -> dict[str, Any]:
    """Everything before the first request, then the block, then the lock if it halted.

    A real block attests the host clock first (`host_clock_evidence`, as the
    wallet pilot does): Helius answers do not always carry an HTTP `Date`, and
    without an attestation the first such answer stops the block
    (`PROVIDER_DATE_MISSING`, what ended RH_SOLANA_COST_CALIBRATION_01)."""
    from src.solana.live.codeversion import code_version
    from src.solana.wallets.helius import (
        GuardedTransport,
        HeliusEndpoint,
        HeliusProviderPort,
        load_key,
    )
    from src.solana.wallets.live import Refused, advisory_lock, host_clock_evidence

    if not simulated and (
        inner is not None
        or exclusivity_check is not None
        or lock_factory is not None
        or clock is not None
    ):
        raise CalibrationRefused("SIMULATION_HOOKS_ON_A_REAL_RUN")
    wall = clock or (lambda: datetime.now(UTC))
    budget = context.budget
    code_sha = str(environ.get(CODE_SHA_ENV, "")) if simulated else code_version(environ)
    token = run_token(str(plan["run_id"]))
    info = check_approval(
        await approval_record(budget, approval_id), plan, code_sha=code_sha, claim=token
    )
    key_file = _key_file(environ)
    if exclusivity_check is None:
        if simulated:
            raise CalibrationRefused("SIMULATED_RUN_NEEDS_AN_EXCLUSIVITY_STUB")
        exclusivity_check = lambda: bool(exclusive_now(key_file)["exclusive"])  # noqa: E731
    if not exclusivity_check():
        raise CalibrationRefused("NOT_EXCLUSIVE")
    state = _state_dir(environ)
    if (state / STOP_FILE).exists():
        raise CalibrationRefused("STOP_FILE_PRESENT")
    try:
        attestation = await host_clock_evidence(
            budget, required=not simulated, statement=clock_statement
        )
    except Refused as refused:
        raise CalibrationRefused(str(refused).split(":", 1)[0]) from None
    take_lock = lock_factory or advisory_lock
    async with take_lock(context.engine, "LEDGER"):
        allowed = await block_allowed(
            budget, plan, approval_id=approval_id, method=method, exclusive=True
        )
        if info.get("claimed_by") is None:
            await budget.claim(approval_id, run_token=token, actor=f"calibration:{method}")
        now = wall()
        seconds = block_deadline(_aware(info["effective_end"]), now)
        if seconds <= 0:
            raise CalibrationRefused("APPROVAL_WINDOW_ENDING")
        started = time.monotonic()
        if identity_file is not None:
            from src.solana.live.deadlines import RunDeadlines
            from src.solana.live.watchdog import write_identity

            write_identity(
                identity_file,
                RunDeadlines.build(now, approved_seconds=seconds, local_drain_limit_seconds=30),
                approval_id,
                marker=COMMAND_MARKER,
            )
        elif not simulated:
            raise CalibrationRefused("WATCHDOG_IDENTITY_REQUIRED")
        gate = Gate(started + seconds, state, exclusivity_check)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, gate.stopped.set)
        if simulated:
            if inner is None:
                raise CalibrationRefused("SIMULATED_RUN_NEEDS_A_TRANSPORT")
            endpoint = HeliusEndpoint("simulated-not-a-key-0000")
        else:
            endpoint = load_key(key_file)
            from src.solana.wallets.live import _quiet_transport_logs

            _quiet_transport_logs()
            from src.solana.live import net  # the network, only past every check above

            inner = net.HttpxPort()
        transport = GuardedTransport(
            inner,
            endpoint,
            clock=wall,
            host_clock_attested=attestation is not None,
            attested_until=None if attestation is None else attestation["attested_until"],
        )
        port = HeliusProviderPort(
            transport,
            endpoint,
            max_requests=int(plan_block(plan, method)["requests"]),
            duration_seconds=max(1, int(seconds)),
            window_closed=gate,
        )
        try:
            result = await run_block(
                budget,
                port,
                plan,
                approval_id=approval_id,
                method=method,
                claim=token,
                gate=gate,
                clock=wall,
            )
        except BaseException:
            # Anything unexpected after the claim: lock first, then fail.
            with contextlib.suppress(Exception):
                await lock(budget, approval_id, actor=f"calibration-crash:{method}")
            raise
        finally:
            aclose = getattr(inner, "aclose", None)
            if callable(aclose):
                await aclose()
        state_after = None
        if result.stop_reason is not None:
            # Any early stop locks the approval: no resumption, no second try.
            state_after = await lock(budget, approval_id, actor=f"calibration-stop:{method}")
    return {
        "allowed": allowed,
        "block": result.as_dict(),
        "http_attempts": transport.attempts,
        "send_pace": transport.pacer.stats(),
        "approval_state_after": state_after
        or (await budget.approval(approval_id) or {}).get("state"),
        "transport": "simulated" if simulated else "helius",
    }


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.calibration")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("plan")
    make.add_argument("--out", required=True, type=Path)
    make.add_argument("--per-method", type=int, default=DEFAULT_PER_METHOD)
    make.add_argument("--seed", default="cost-calibration-01")
    issue = commands.add_parser("issue")
    issue.add_argument("--plan", required=True, type=Path)
    issue.add_argument("--approval-id", required=True)
    issue.add_argument("--starts-at", required=True)
    issue.add_argument("--ends-at", required=True)
    issue.add_argument("--issued-by", required=True)
    for name in ("preflight", "report", "finish"):
        command = commands.add_parser(name)
        command.add_argument("--plan", required=True, type=Path)
        command.add_argument("--approval-id", required=True)
    reading = commands.add_parser("reading")
    reading.add_argument("--plan", required=True, type=Path)
    reading.add_argument("--approval-id", required=True)
    reading.add_argument("--phase", required=True, choices=PHASES)
    reading.add_argument("--credits", required=True, type=int)
    reading.add_argument("--as-of", required=True)
    reading.add_argument("--reader", required=True)
    reading.add_argument("--source", required=True)
    block = commands.add_parser("block")
    block.add_argument("--plan", required=True, type=Path)
    block.add_argument("--approval-id", required=True)
    block.add_argument("--method", required=True, choices=METHODS)
    block.add_argument("--transport", choices=["helius"], default="helius")
    block.add_argument("--confirm-live-provider-calls", default=None)
    block.add_argument("--identity-file", required=True, type=Path)
    block.add_argument("--stated-utc", required=True, help="time read from an independent source")
    block.add_argument("--clock-source", required=True)
    block.add_argument("--operator", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("--plan", required=True, type=Path)
    activate.add_argument("--approval-id", required=True)
    activate.add_argument("--confirm-approval-id", required=True)
    activate.add_argument("--operator", required=True)
    locked = commands.add_parser("lock")
    locked.add_argument("--approval-id", required=True)
    locked.add_argument("--reason", required=True)
    commands.add_parser("stop")
    args = parser.parse_args(argv)
    from src.solana.live.codeversion import REPOSITORY, CodeVersionRefused
    from src.solana.providerbudget.persistence import BudgetIsolationError, LedgerUnavailable
    from src.solana.wallets.helius import KeyFileRefused

    context: _Context | None = None
    try:
        if args.command == "stop":
            state_dir = _state_dir(environ)
            (state_dir / STOP_FILE).touch()
            _print({"stop_file": str(state_dir / STOP_FILE)})
            return 0
        if args.command == "plan":
            url = environ.get(SOURCE_URL_ENV, "").strip()
            if not url:
                raise CalibrationRefused(f"{SOURCE_URL_ENV} must name the LIVE04 database")
            signatures, addresses, source = await _candidates(url)
            plan = build_plan(
                signatures, addresses, per_method=args.per_method, seed=args.seed, source=source
            )
            path = save_plan(plan, args.out, repository=REPOSITORY)
            _print({"plan": str(path), **verify_plan(plan, expect_fixture=False)})
            return 0
        context = await _open_ledger(environ)
        budget = context.budget
        if args.command == "lock":
            approval_id_for(args.approval_id, simulated=False)
            state = await lock(budget, args.approval_id, actor=f"lock:{args.reason}")
            _print({"approval_id": args.approval_id, "state": state})
            return 0
        approval_id = approval_id_for(args.approval_id, simulated=False)
        plan = load_plan(args.plan, expect_fixture=False)
        if args.command == "issue":
            from src.solana.live.codeversion import code_version

            spec = calibration_approval(
                plan,
                approval_id=approval_id,
                code_sha=code_version(environ),
                starts_at=_utc(args.starts_at),
                ends_at=_utc(args.ends_at),
                issued_by=args.issued_by[:80],
            )
            await budget.issue(spec)
            _print({"issued": approval_id, "binding": dict(spec.provenance)})
            return 0
        if args.command == "activate":
            if args.confirm_approval_id != approval_id:
                raise CalibrationRefused("APPROVAL_ID_NOT_CONFIRMED")
            check_approval(
                await approval_record(budget, approval_id),
                plan,
                code_sha=_code_sha(environ),
                claim=None,
                expect_state="ISSUED",
            )
            end = await budget.activate(approval_id, actor=args.operator[:60])
            _print({"approval_id": approval_id, "state": "ACTIVE", "effective_end": end})
            return 0
        if args.command == "reading":
            period = await _period_id(budget)
            await record_reading(
                budget.sessions,
                period_id=period,
                approval_id=approval_id,
                phase=args.phase,
                credits=args.credits,
                as_of=_utc(args.as_of),
                reader=args.reader,
                source=args.source,
                now=datetime.now(UTC),
            )
            _print(await report(budget, approval_id, exclusive=True))
            return 0
        if args.command == "preflight":
            checked = check_approval(
                await approval_record(budget, approval_id),
                plan,
                code_sha=_code_sha(environ),
                claim=run_token(str(plan["run_id"])),
            )
            _print(
                {
                    "approval": checked,
                    "plan": verify_plan(plan, expect_fixture=False),
                    "exclusivity": exclusive_now(_key_file(environ)),
                    "report": await report(budget, approval_id, exclusive=True),
                }
            )
            return 0
        if args.command == "report":
            _print(await report(budget, approval_id, exclusive=True))
            return 0
        if args.command == "finish":
            outcome = await report(budget, approval_id, exclusive=True)
            unclear = [
                method
                for method, item in outcome["attribution"].items()
                if item["status"] in ("UNCLEAR",)
            ]
            if unclear:
                state = await lock(budget, approval_id, actor="finish:attribution-unclear")
            else:
                state = await finish(budget, approval_id, actor="finish:calibration")
            _print({"approval_state": state, "unclear": unclear, "report": outcome})
            return 0
        # block
        if (
            args.confirm_live_provider_calls != approval_id
            or environ.get(LIVE_CONFIRM_ENV, "") != approval_id
        ):
            raise CalibrationRefused("LIVE_CALLS_NOT_CONFIRMED")
        from src.solana.wallets.live import ClockStatement

        result = await run_live_block(
            context,
            plan,
            approval_id=approval_id,
            method=args.method,
            simulated=False,
            environ=environ,
            identity_file=args.identity_file,
            clock_statement=ClockStatement(
                stated=_utc(args.stated_utc),
                source=args.clock_source[:80],
                operator=args.operator[:60],
            ),
        )
        _print(result)
        return STOPPED if result["block"]["stop_reason"] else 0
    except (
        CalibrationRefused,
        BudgetRefused,
        LedgerUnavailable,
        BudgetIsolationError,
        CodeVersionRefused,
        KeyFileRefused,
    ) as error:
        code = getattr(error, "code", None) or str(error)
        sys.stderr.write(f"REFUSED: {code}\n")
        return REFUSED
    except OSError as error:
        sys.stderr.write(f"REFUSED: {type(error).__name__}\n")
        return REFUSED
    finally:
        if context is not None:
            await context.engine.dispose()


def _key_file(environ: Mapping[str, str]) -> Path:
    from src.solana.wallets.live import DEFAULT_KEY_FILE, KEY_FILE_ENV

    return Path(environ.get(KEY_FILE_ENV, "").strip() or DEFAULT_KEY_FILE)


def _code_sha(environ: Mapping[str, str]) -> str:
    from src.solana.live.codeversion import code_version

    return code_version(environ)


async def _period_id(budget: SharedBudget) -> str:
    status = await budget.status()
    periods = [item for item in status.get("billing_periods", []) if item.get("running")]
    if len(periods) != 1:
        raise CalibrationRefused("BILLING_PERIOD_NOT_UNIQUE")
    return str(periods[0]["period_id"])


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()


__all__ = [
    "APPROVAL_PATTERN",
    "CALIBRATION_RULES",
    "COMMAND_MARKER",
    "METHODS",
    "Attribution",
    "BlockResult",
    "CalibrationRefused",
    "Gate",
    "LedgerBlock",
    "Reading",
    "attribute",
    "block_allowed",
    "block_deadline",
    "build_plan",
    "calibration_approval",
    "check_approval",
    "cost_decision",
    "ledger_blocks",
    "lock",
    "finish",
    "readings",
    "record_reading",
    "report",
    "run_block",
    "run_live_block",
    "settled",
    "verify_plan",
]
