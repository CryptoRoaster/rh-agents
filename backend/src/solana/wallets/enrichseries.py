"""The continuous trade history enrichment (RH-WALLET-CONTINUOUS-ENRICHMENT-01).

The operator approves a **series** once: a time-bounded, revocable record in
the existing provider-budget ledger (scope `WALLET_ENRICHMENT_SERIES`) bound to
one code commit, one queue batch and its caps (≤ 20 wallets, ≤ 7 days,
≤ 1,000 reserved credits a UTC day, ≤ 7,000 in all). It reserves nothing
itself. A controller, detached from any session, then runs the enrichment
(`enrichment.EnrichmentPass`) in **windows**: each its own one-time approval
`<series>_W<NNN>` (scope `WALLET_ENRICHMENT_WINDOW`, the three read methods,
≤ 1,800 s, ≤ 20 wallets, credits = what the day and the series still allow,
requests = what those credits pay for at the cheapest allowed method, at most
what the pace sends in a window: `window_request_limit`). The ledger's own day, month, billing and
WALLET_INTEL caps stay exactly as they are; the lower one always binds.

The controller's states (`STATES`, written to `wi_enrichment_state` for the
dashboard, to `status.json` and to an append-only journal):

- RUNNING: a window runs.
- WAITING_FOR_BUDGET: the day's allowance is spent (series day cap, the
  WALLET_INTEL share, the ledger's day): it waits for the next UTC day and goes
  on. A budget refusal pauses, it never ends the operation.
- COOLDOWN: the provider answered 429: the window ended at once (no retry);
  the next starts after `COOLDOWN_SECONDS` (15, 30, 60 min), at most
  `MAX_COOLDOWNS_PER_DAY` a UTC day, then the next day.
- RECOVERING: the provider did not answer usably three times in a row, or SNTP
  or exclusivity could not be checked: it waits (`RECOVERY_BACKOFF_SECONDS`)
  and checks everything again; after the last backoff it waits for the next UTC
  day instead of hammering a provider that is down.
- STOPPED: a stop request (STOP file, `stop`, SIGTERM), a revoked or expired
  series, the batch done, the series' credits spent, the billing period over.
- ERROR: anything safety-critical — refused credentials, a redirect, an answer
  for another request, a provider clock that cannot be trusted, a host clock
  off by a second or more, a ledger clock refusal, a fault of the audit or of
  the code. It never restarts by itself; `start` after an ERROR needs
  `--acknowledge-error`.

One controller per host and series (a file lock), one window at a time (the
ledger refuses a second open window; an advisory lock on the ledger and on the
wallet memory is held for each window), no other provider consumer beside it
(the process and key-file scan of the wallet pilot, again before every window).

The clock (the lessons of the paper series and the wallet pilots): before each
window the controller reads SNTP. More than one second off ends it (ERROR).
That reading is the independent statement the window attests the host clock
with (`host_clock_evidence`), so an answer without a provider `Date` is
accepted for that window only. A ledger watermark older than its forward-jump
window (a quiet day) is confirmed with the same reading (`confirm_clock`)
instead of refusing the next window; a confirmation the ledger finds not
needed is a pass.

The permanent wallet operation (RH-PERMANENT-WALLET-INTELLIGENCE-01,
`RH_WALLET_OPERATION_NN`) is the same controller under an approval without a
calendar end: issued once, revocable at any time, its policy bound for good
(`operation_terms`), a later code bound only by an audited `CODE_BOUND` event
on its record. Day and calendar-month caps bound it (a spent month, day or
billing period pauses it, never ends it); windows are named by UTC day
(`W<YYYYMMDD><NN>`). The intake runs every round and during pauses, beside any
open backlog, and open batches take turns (`fair_pick`). A database or ledger
that is not reachable is waited out (`transient_fault`); a crash's unfinished
window is passed over by itself on the next start. STOP, revocation, ERROR
and ledger mismatches stay hard stops.

Nothing here signs, holds a wallet or sends an order: read-only provider
methods only, `trade_release` NOT_GRANTED.
"""

import asyncio
import contextlib
import fcntl
import json
import os
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    ApprovalSpec,
    ApprovalState,
    BudgetRefused,
    Consumer,
    SharedBudget,
)
from src.solana.providerbudget.sql import approvals
from src.solana.wallets import enrichment as en
from src.solana.wallets.analytics.tariff import (
    MIN_GUARD_REQUESTS,
    Choice,
    bound_reservation,
    choose,
)
from src.solana.wallets.helius import ALLOWED_METHODS
from src.solana.wallets.history import RESERVED
from src.solana.wallets.sql import analysis_queue, enrichment_state
from src.solana.wallets.store import _insert

ORDER: Final = en.ORDER
SERIES_SCOPE: Final = "WALLET_ENRICHMENT_SERIES"
WINDOW_SCOPE: Final = "WALLET_ENRICHMENT_WINDOW"
SERIES_METHOD: Final = "wallet-enrichment-authorization"
# A time-bounded series (`..._SERIES_NN`) or the unbounded, revocable wallet
# operation (`RH_WALLET_OPERATION_NN`, RH-PERMANENT-WALLET-INTELLIGENCE-01).
_ID: Final = r"RH_WALLET_(?:ENRICHMENT_SERIES|OPERATION)_[0-9]{2}"
SERIES_PATTERN: Final = re.compile(_ID)
OPERATION_PATTERN: Final = re.compile(r"RH_WALLET_OPERATION_[0-9]{2}")
APPROVAL_PREFIXES: Final = ("RH_WALLET_ENRICHMENT_SERIES_", "RH_WALLET_OPERATION_")
# A continuous series' discovery day approval (it ends with its UTC day).
# A day continued after a restart carries a counter: _D20261228R2.
DISCOVERY_DAY_PATTERN: Final = re.compile(rf"({_ID})_D([0-9]{{8}})(?:R([0-9]{{1,2}}))?")
# The day approvals of the observation (`observe.budget`): S security, O observation.
OBSERVE_DAY_PATTERN: Final = re.compile(rf"({_ID})_[SO]([0-9]{{8}})(?:R([0-9]{{1,2}}))?")
# A series numbers its windows (W001..W999); the operation names them by UTC
# day and number (W<YYYYMMDD><NN>), so its ids never run out and a month's
# windows are one prefix.
WINDOW_PATTERN: Final = re.compile(rf"({_ID})_W([0-9]{{3}}|[0-9]{{10}})")
OPT_ORDER: Final = "RH-WALLET-INTELLIGENCE-OPTIMIZATION-01"
CWD_ORDER: Final = "RH-CONTINUOUS-WALLET-DISCOVERY-01"
PWI_ORDER: Final = "RH-PERMANENT-WALLET-INTELLIGENCE-01"
# The operation has no calendar end: its ledger record carries this sentinel
# (the column needs a time) and its terms say NEVER; only a revocation ends it.
NO_EXPIRY: Final = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
OPERATION_WINDOW_WALLETS: Final = 1_000  # distinct wallets one window may touch
# The send pace a multi-batch series binds (`pacing.ENRICHMENT_PACE`).
ENRICHMENT_PACE_TERMS: Final = {"per_second": 2, "per_minute": 60, "min_interval": 0.5}
CONSUMER: Final = Consumer.WALLET_INTEL
RESERVED_PER_REQUEST: Final = 10  # getSignaturesForAddress, getTransaction, getMultipleAccounts
# The first series' ceilings (RH-WALLET-CONTINUOUS-ENRICHMENT-01): unchanged.
MAX_DAYS: Final = 7
MAX_WALLETS: Final = 20
MAX_DAY_CREDITS: Final = 1_000
MAX_TOTAL_CREDITS: Final = 7_000


@dataclass(frozen=True)
class SeriesProfile:
    """What a series id may be issued with: code ceilings, reviewed here. The
    operator issues values at or below them; lower ledger limits bind."""

    order: str
    max_days: int
    max_wallets: int
    max_day_credits: int
    max_total_credits: int
    multi_batch: bool  # several queue batches, worked through in order
    # Continuous: an automatic intake keeps the queue filled (no BATCH_COMPLETE,
    # WAITING_FOR_WORK instead) and the discovery runs beside the enrichment.
    continuous: bool = False
    max_day_wallets: int = 0
    max_discovery_day_credits: int = 0
    # Permanent (the wallet operation): no calendar end, no cumulative cap that
    # ends it; `max_wallets` and `max_total_credits` are then month ceilings.
    permanent: bool = False
    max_discovery_month_credits: int = 0


# A series id must be opened here (in code, reviewed) before it can be issued.
# 01 keeps the terms it was issued with (its digest is never recomputed into
# another shape); 02 is the successor of RH-WALLET-INTELLIGENCE-OPTIMIZATION-01:
# up to the WALLET_INTEL day share the operator may grant (16,000), at most
# seven days of it, and up to 100 wallets over its batches.
SERIES_PROFILES: Final = {
    "RH_WALLET_ENRICHMENT_SERIES_01": SeriesProfile(
        en.ORDER, MAX_DAYS, MAX_WALLETS, MAX_DAY_CREDITS, MAX_TOTAL_CREDITS, False
    ),
    "RH_WALLET_ENRICHMENT_SERIES_02": SeriesProfile(OPT_ORDER, 7, 100, 16_000, 112_000, True),
    # 03: the continuous wallet operation of RH-CONTINUOUS-WALLET-DISCOVERY-01:
    # at most seven days, the WALLET_INTEL share (16,000/day) for the
    # enrichment, the DISCOVERY share (2,000/day) for the stream, at most 200
    # wallets taken in a day and 1,000 over the series.
    "RH_WALLET_ENRICHMENT_SERIES_03": SeriesProfile(
        CWD_ORDER,
        7,
        1_000,
        16_000,
        112_000,
        True,
        continuous=True,
        max_day_wallets=200,
        max_discovery_day_credits=2_000,
    ),
    # The permanent wallet operation (RH-PERMANENT-WALLET-INTELLIGENCE-01):
    # issued once, revocable at any time, no end date. Its ceilings are the
    # operating limits of the order, per UTC day and per calendar month (the
    # month ones only bound a month, they never end the operation): the
    # enrichment at most 8,000 reserved credits a day (31 x 8,000 a month), the
    # discovery 2,000 a day (31 x 2,000 a month), at most 200 wallets taken in a
    # day and 6,000 a month. The ledger's day, month and billing caps bind too.
    "RH_WALLET_OPERATION_01": SeriesProfile(
        PWI_ORDER,
        0,
        6_000,
        8_000,
        248_000,
        True,
        continuous=True,
        max_day_wallets=200,
        max_discovery_day_credits=2_000,
        permanent=True,
        max_discovery_month_credits=62_000,
    ),
}
OPEN_SERIES: Final = frozenset(SERIES_PROFILES)
MAX_WINDOWS_PER_DAY: Final = 6
MAX_WINDOWS_PER_DAY_CONTINUOUS: Final = 24  # windows end early when the work runs out
WORK_RECHECK_SECONDS: Final = 600.0  # WAITING_FOR_WORK: the intake looks again
PACING_SLOTS: Final = 6  # by slot k of the UTC day, at most (k + 1) / 6 of its credits
INTAKE_COMPARISON_SHARE: Final = 0.2
DISCOVERY_SCOPE: Final = "WALLET_DISCOVERY_DAY"
DISCOVERY_METHOD: Final = "websocket"
WINDOW_SECONDS: Final = 1_800
WINDOW_VALID_SECONDS: Final = WINDOW_SECONDS + 300
MIN_WINDOW_CREDITS: Final = 5 * RESERVED_PER_REQUEST  # below: not worth a window, wait
COOLDOWN_SECONDS: Final = (900.0, 1_800.0, 3_600.0)
MAX_COOLDOWNS_PER_DAY: Final = len(COOLDOWN_SECONDS)
RECOVERY_BACKOFF_SECONDS: Final = (60.0, 120.0, 300.0, 600.0, 1_800.0)
HEARTBEAT_SECONDS: Final = 30.0
MAX_CLOCK_OFFSET_SECONDS: Final = 1.0
OPERATOR: Final = "wallet-enrichment"
STATE_DIR: Final = "wallet-enrichment"
STATUS_FILE: Final = "status.json"
JOURNAL_FILE: Final = "journal.jsonl"
LOCK_FILE: Final = "controller.lock"
STOP_FILE: Final = "STOP"
STATES: Final = (
    "STARTING",
    "RUNNING",
    "WAITING_FOR_BUDGET",
    "WAITING_FOR_WORK",
    "COOLDOWN",
    "RECOVERING",
    "STOPPED",
    "ERROR",
)

# How a window's end is read. Anything not named here is safety-critical.
RATE_LIMITED: Final = frozenset({"PROVIDER_RATE_LIMITED"})
# CLOCK_DRIFT: the ledger saw the wall clock move against this process's
# monotonic clock (a Mac asleep mid-window). The window ends as refused; the
# next round starts a fresh ledger view and verifies the wall clock against
# SNTP (≤ 1 s) before it may reserve again, so the bridge is checked, not assumed.
TRANSIENT: Final = frozenset(
    {"PROVIDER_UNAVAILABLE", "EXCLUSIVITY_LOST", "BUDGET:CLOCK_DRIFT", "NO_PROGRESS"}
)
WINDOW_DONE: Final = frozenset({"TIME_LIMIT"})
STOP_CODES: Final = frozenset({"STOP_REQUESTED"})
# The ledger's refusal codes (`<counter>_EXHAUSTED`): the day's or the
# window's allowance is spent; the next round reads the budget again.
BUDGET_PAUSE: Final = frozenset(
    {
        "CONSUMER_DAY_EXHAUSTED",
        "DAY_EXHAUSTED",
        "MONTH_EXHAUSTED",
        "APPROVAL_EXHAUSTED",
        "APPROVAL_EXPIRED",
    }
)
BUDGET_END: Final = frozenset({"BILLING_PERIOD_UNREGISTERED", "BILLING_EXHAUSTED"})


class SeriesRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ClockUnavailable(RuntimeError):
    """SNTP gave no usable answer: transient, the controller recovers."""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _json(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def next_midnight(now: datetime) -> datetime:
    tomorrow = now.date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=UTC)


# -- the series record -----------------------------------------------------------------


async def approval_record(budget: SharedBudget, approval_id: str) -> dict[str, Any] | None:
    """The ledger's approval with its provenance (the binding check needs it)."""
    info = await budget.approval(approval_id)
    if info is None:
        return None
    async with budget.sessions() as session:
        provenance = (
            await session.execute(
                select(approvals.c.provenance).where(approvals.c.approval_id == approval_id)
            )
        ).scalar_one()
    record = {**info, "provenance": dict(provenance or {})}
    if OPERATION_PATTERN.fullmatch(approval_id):
        # The operation's code moves only by an operator's CODE_BOUND event on
        # its record (audited, append-only); the latest one is the bound code.
        events = await budget.approval_events_of(approval_id)
        bound = [e for e in events if e["event"] == "CODE_BOUND"]
        record["code_history"] = [
            {"code_sha": e["detail"], "at": e["at"], "actor": e["actor"]} for e in bound
        ]
        record["bound_code"] = (
            str(bound[-1]["detail"]) if bound else str(record["provenance"].get("code_sha", ""))
        )
    return record


def profile_of(series_id: str) -> SeriesProfile:
    profile = SERIES_PROFILES.get(series_id)
    if profile is None:
        raise SeriesRefused("SERIES_NOT_OPEN_IN_CODE")
    return profile


def series_terms(
    code_sha: str,
    *,
    batch_id: UUID | None = None,
    days: int,
    wallets: int,
    day_credits: int,
    total_credits: int,
    series_id: str = "RH_WALLET_ENRICHMENT_SERIES_01",
    batch_ids: Sequence[UUID] | None = None,
    day_wallets: int | None = None,
    discovery_day_credits: int | None = None,
) -> dict[str, Any]:
    """What a series binds: code, batch(es), caps, rules. Caps above the series
    profile's ceilings refuse. A single-batch profile binds `batch_id` (the
    first series' exact shape); a multi-batch one an ordered `batch_ids`. A
    continuous one may bind no batch (its intake fills the queue) and binds
    the intake and discovery rules and caps besides."""
    profile = profile_of(series_id)
    batches = list(batch_ids) if batch_ids is not None else []
    if batch_id is not None:
        batches = [batch_id, *[b for b in batches if b != batch_id]]
    if (not batches and not profile.continuous) or len(set(batches)) != len(batches):
        raise SeriesRefused("SERIES_BATCHES_INVALID")
    if profile.continuous:
        if day_wallets is None or not 1 <= day_wallets <= min(profile.max_day_wallets, wallets):
            raise SeriesRefused("SERIES_DAY_WALLETS_OUT_OF_RANGE")
        if discovery_day_credits is None or not (
            0 <= discovery_day_credits <= profile.max_discovery_day_credits
        ):
            raise SeriesRefused("SERIES_DISCOVERY_CREDITS_OUT_OF_RANGE")
    elif day_wallets is not None or discovery_day_credits is not None:
        raise SeriesRefused("SERIES_NOT_CONTINUOUS")
    if len(batches) > 1 and not profile.multi_batch:
        raise SeriesRefused("SERIES_SINGLE_BATCH")
    if not 1 <= days <= profile.max_days:
        raise SeriesRefused("SERIES_DAYS_OUT_OF_RANGE")
    if not 1 <= wallets <= profile.max_wallets:
        raise SeriesRefused("SERIES_WALLETS_OUT_OF_RANGE")
    if not MIN_WINDOW_CREDITS <= day_credits <= profile.max_day_credits:
        raise SeriesRefused("SERIES_DAY_CREDITS_OUT_OF_RANGE")
    if not day_credits <= total_credits <= min(profile.max_total_credits, day_credits * days):
        raise SeriesRefused("SERIES_TOTAL_CREDITS_OUT_OF_RANGE")
    if not re.fullmatch(r"[0-9a-f]{40}", code_sha):
        raise SeriesRefused("CODE_SHA_INVALID")
    binding: dict[str, Any] = (
        {
            "batch_ids": [str(b) for b in batches],
            "pass_rules": en.PASS_RULES,
            "pace": dict(ENRICHMENT_PACE_TERMS),
        }
        if profile.multi_batch
        else {"batch_id": str(batches[0])}
    )
    if profile.continuous:
        assert day_wallets is not None and discovery_day_credits is not None
        binding.update(continuous_terms(day_wallets, discovery_day_credits, days))
    return dict(
        _json(
            {
                "kind": SERIES_SCOPE,
                "order": profile.order,
                "rules": en.RULES,
                "code_sha": code_sha,
                **binding,
                "consumer": CONSUMER.value,
                "provider": HELIUS_FREE,
                "methods": sorted(ALLOWED_METHODS),
                "days": days,
                "wallets": wallets,
                "day_credit_limit": day_credits,
                "total_credit_limit": total_credits,
                "reserved_per_request": RESERVED_PER_REQUEST,
                "window_seconds": WINDOW_SECONDS,
                "max_windows_per_day": (
                    MAX_WINDOWS_PER_DAY_CONTINUOUS if profile.continuous else MAX_WINDOWS_PER_DAY
                ),
                "cooldown_seconds": list(COOLDOWN_SECONDS),
                "recovery_backoff_seconds": list(RECOVERY_BACKOFF_SECONDS),
                "clock": "SNTP before every window: offset <= 1 s, attests the window, confirms "
                "a stale ledger watermark",
                "lower_ledger_limits_bind": True,
                "trade_release": "NOT_GRANTED",
            }
        )
    )


def continuous_terms(day_wallets: int, discovery_day_credits: int, days: int) -> dict[str, Any]:
    """The intake and discovery a continuous series binds (rules, caps, load)."""
    from src.solana.wallets import discovery as dc
    from src.solana.wallets import register

    return {
        "continuous": {
            "register_rules": register.RULES,
            "intake_rules": register.INTAKE_RULES,
            "intake_seed": register.INTAKE_SEED,
            "day_wallets": day_wallets,
            "comparison_share": INTAKE_COMPARISON_SHARE,
            "work_recheck_seconds": WORK_RECHECK_SECONDS,
            "pacing_slots": PACING_SLOTS,
            "selection": "named reasons (repeated activity, mints, days, buys and sells, "
            "missing cost basis, known creator or connection, recency, waiting age); never "
            "by profit or PnL; a seeded comparison sample; bot-like ranked lower, never "
            "removed; an analysed wallet comes back only for new mints",
        },
        "discovery": {
            "rules": dc.RULES,
            "consumer": Consumer.DISCOVERY.value,
            "scope": DISCOVERY_SCOPE,
            "method": DISCOVERY_METHOD,
            "day_credit_limit": discovery_day_credits,
            "total_credit_limit": discovery_day_credits * days,
            "pacing": "by any hour of the UTC day at most its elapsed hours (+1) of 24",
            "session_bytes": dc.SESSION_BYTES,
            "session_reserved": dc.SESSION_RESERVED,
            "watch_slots": dc.WATCH_SLOTS,
            "mayhem_slots": dc.MAYHEM_SLOTS,
            "first_watch_seconds": dc.FIRST_WATCH_SECONDS,
            "max_watch_seconds": dc.MAX_WATCH_SECONDS,
            "storm_messages": dc.STORM_MESSAGES,
            "max_watches_per_market": dc.MAX_WATCHES,
            "rotation": list(dc.ROTATION),
            "backoff_seconds": list(dc.BACKOFF_SECONDS),
            "commitment": dc.COMMITMENT,
            "launch_feed": "PumpPortal subscribeNewToken and subscribeMigration only (free, "
            "no key); trade subscriptions are refused",
        },
    }


def operation_terms(
    code_sha: str,
    *,
    series_id: str,
    batch_ids: Sequence[UUID],
    day_credits: int,
    month_credits: int,
    day_wallets: int,
    month_wallets: int,
    discovery_day_credits: int,
    discovery_month_credits: int,
) -> dict[str, Any]:
    """What the permanent operation binds: its policy (rules, consumers,
    provider, methods, pace, intake and discovery) and its periodic caps. No
    end date and no cumulative cap: a day and a month bound it, the ledger's
    own caps bind as well, a revocation ends it. `code_sha` is the code it was
    issued for; a later code is bound only by an audited CODE_BOUND event."""
    profile = profile_of(series_id)
    if not profile.permanent:
        raise SeriesRefused("NOT_AN_OPERATION")
    batches = list(batch_ids)
    if len(set(batches)) != len(batches):
        raise SeriesRefused("SERIES_BATCHES_INVALID")
    if not MIN_WINDOW_CREDITS <= day_credits <= profile.max_day_credits:
        raise SeriesRefused("SERIES_DAY_CREDITS_OUT_OF_RANGE")
    if not day_credits <= month_credits <= min(profile.max_total_credits, day_credits * 31):
        raise SeriesRefused("OPERATION_MONTH_CREDITS_OUT_OF_RANGE")
    if not 1 <= day_wallets <= profile.max_day_wallets:
        raise SeriesRefused("SERIES_DAY_WALLETS_OUT_OF_RANGE")
    if not day_wallets <= month_wallets <= min(profile.max_wallets, day_wallets * 31):
        raise SeriesRefused("OPERATION_MONTH_WALLETS_OUT_OF_RANGE")
    if not 0 <= discovery_day_credits <= profile.max_discovery_day_credits:
        raise SeriesRefused("SERIES_DISCOVERY_CREDITS_OUT_OF_RANGE")
    if (
        not discovery_day_credits
        <= discovery_month_credits
        <= min(profile.max_discovery_month_credits, discovery_day_credits * 31)
    ):
        raise SeriesRefused("OPERATION_DISCOVERY_MONTH_OUT_OF_RANGE")
    if not re.fullmatch(r"[0-9a-f]{40}", code_sha):
        raise SeriesRefused("CODE_SHA_INVALID")
    continuous = continuous_terms(day_wallets, discovery_day_credits, 1)
    discovery = dict(continuous["discovery"])
    discovery.pop("total_credit_limit")
    discovery["month_credit_limit"] = discovery_month_credits
    return dict(
        _json(
            {
                "kind": SERIES_SCOPE,
                "mode": "PERMANENT",
                "order": profile.order,
                "rules": en.RULES,
                "code_sha": code_sha,
                "code_changes": "only by an operator's CODE_BOUND event on this record, "
                "audited; the policy below must stay exactly the same under the new code",
                "expires": "NEVER (revocable at any time; a STOP file pauses it for good "
                "until removed)",
                "batch_ids": [str(b) for b in batches],
                "pass_rules": en.PASS_RULES,
                "pace": dict(ENRICHMENT_PACE_TERMS),
                "continuous": {**continuous["continuous"], "month_wallets": month_wallets},
                "discovery": discovery,
                "consumer": CONSUMER.value,
                "provider": HELIUS_FREE,
                "methods": sorted(ALLOWED_METHODS),
                "day_credit_limit": day_credits,
                "month_credit_limit": month_credits,
                "window_wallets": OPERATION_WINDOW_WALLETS,
                "reserved_per_request": RESERVED_PER_REQUEST,
                "window_seconds": WINDOW_SECONDS,
                "max_windows_per_day": MAX_WINDOWS_PER_DAY_CONTINUOUS,
                "cooldown_seconds": list(COOLDOWN_SECONDS),
                "recovery_backoff_seconds": list(RECOVERY_BACKOFF_SECONDS),
                "clock": "SNTP before every window: offset <= 1 s, attests the window, confirms "
                "a stale ledger watermark",
                "budget_exhausted": "pause, resume at the next allowed budget (day, month, "
                "billing period); never stop",
                "restart": "after a crash: resumes by itself (an unfinished window is waited "
                "out, never reused); never after STOP, revocation, ERROR or a ledger refusal",
                "lower_ledger_limits_bind": True,
                "trade_release": "NOT_GRANTED",
            }
        )
    )


def operation_spec(
    series_id: str,
    *,
    code_sha: str,
    batch_ids: Sequence[UUID],
    starts_at: datetime,
    issued_by: str,
    day_credits: int,
    month_credits: int,
    day_wallets: int,
    month_wallets: int,
    discovery_day_credits: int,
    discovery_month_credits: int,
) -> ApprovalSpec:
    if not OPERATION_PATTERN.fullmatch(series_id) or series_id not in OPEN_SERIES:
        raise SeriesRefused("SERIES_NOT_OPEN_IN_CODE")
    terms = operation_terms(
        code_sha,
        series_id=series_id,
        batch_ids=batch_ids,
        day_credits=day_credits,
        month_credits=month_credits,
        day_wallets=day_wallets,
        month_wallets=month_wallets,
        discovery_day_credits=discovery_day_credits,
        discovery_month_credits=discovery_month_credits,
    )
    return ApprovalSpec(
        approval_id=series_id,
        scope=SERIES_SCOPE,
        provider=HELIUS_FREE,
        methods=(SERIES_METHOD,),
        max_duration_seconds=WINDOW_VALID_SECONDS,
        wallet_limit=0,
        request_limit=0,
        credit_limit=0,
        starts_at=starts_at,
        ends_at=NO_EXPIRY,
        issued_by=issued_by,
        provenance=terms,
    )


def expected_terms(series_id: str, terms: Mapping[str, Any], code_sha: str) -> dict[str, Any]:
    """The terms this code would bind for the stored ones (the binding check)."""
    if profile_of(series_id).permanent:
        continuous = terms.get("continuous") or {}
        discovery = terms.get("discovery") or {}
        return operation_terms(
            code_sha,
            series_id=series_id,
            batch_ids=batch_ids_of(terms),
            day_credits=int(terms.get("day_credit_limit", 0)),
            month_credits=int(terms.get("month_credit_limit", 0)),
            day_wallets=int(continuous.get("day_wallets", 0)),
            month_wallets=int(continuous.get("month_wallets", 0)),
            discovery_day_credits=int(discovery.get("day_credit_limit", -1)),
            discovery_month_credits=int(discovery.get("month_credit_limit", -1)),
        )
    return series_terms(
        code_sha,
        batch_ids=batch_ids_of(terms),
        days=int(terms.get("days", 0)),
        wallets=int(terms.get("wallets", 0)),
        day_credits=int(terms.get("day_credit_limit", 0)),
        total_credits=int(terms.get("total_credit_limit", 0)),
        series_id=series_id,
        day_wallets=(terms.get("continuous") or {}).get("day_wallets"),
        discovery_day_credits=(terms.get("discovery") or {}).get("day_credit_limit"),
    )


def series_spec(
    series_id: str,
    *,
    code_sha: str,
    batch_id: UUID | None = None,
    starts_at: datetime,
    days: int,
    issued_by: str,
    wallets: int = MAX_WALLETS,
    day_credits: int = MAX_DAY_CREDITS,
    total_credits: int = MAX_TOTAL_CREDITS,
    batch_ids: Sequence[UUID] | None = None,
    day_wallets: int | None = None,
    discovery_day_credits: int | None = None,
) -> ApprovalSpec:
    if not SERIES_PATTERN.fullmatch(series_id):
        raise SeriesRefused("SERIES_ID_INVALID")
    if series_id not in OPEN_SERIES:
        raise SeriesRefused("SERIES_NOT_OPEN_IN_CODE")
    if profile_of(series_id).permanent:
        raise SeriesRefused("OPERATION_HAS_NO_DAYS")
    terms = series_terms(
        code_sha,
        batch_id=batch_id,
        days=days,
        wallets=wallets,
        day_credits=day_credits,
        total_credits=total_credits,
        series_id=series_id,
        batch_ids=batch_ids,
        day_wallets=day_wallets,
        discovery_day_credits=discovery_day_credits,
    )
    return ApprovalSpec(
        approval_id=series_id,
        scope=SERIES_SCOPE,
        provider=HELIUS_FREE,
        methods=(SERIES_METHOD,),
        max_duration_seconds=WINDOW_VALID_SECONDS,
        wallet_limit=0,
        request_limit=0,
        credit_limit=0,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(days=days),
        issued_by=issued_by,
        provenance=terms,
    )


def check_series(info: Mapping[str, Any] | None, *, code_sha: str, now: datetime) -> dict[str, Any]:
    """The ledger's series record is in force and bound to exactly this code."""
    if info is None:
        raise SeriesRefused("SERIES_UNKNOWN")
    if info["approval_id"] not in OPEN_SERIES:
        raise SeriesRefused("SERIES_NOT_OPEN_IN_CODE")
    if info["scope"] != SERIES_SCOPE:
        raise SeriesRefused("SERIES_SCOPE")
    state = str(info["state"])
    if state == ApprovalState.REVOKED:
        raise SeriesRefused("SERIES_REVOKED")
    if state != ApprovalState.ISSUED:
        raise SeriesRefused(f"SERIES_{state}")
    if info["credit_limit"] or info["request_limit"] or info["wallet_limit"]:
        raise SeriesRefused("SERIES_CAPS")
    if list(info["methods"]) != [SERIES_METHOD]:
        raise SeriesRefused("SERIES_METHODS")
    terms = dict(info.get("provenance") or {})
    series_id = str(info["approval_id"])
    permanent = profile_of(series_id).permanent
    # A series binds exactly this code; the operation binds the code it was
    # issued for or the one an audited CODE_BOUND event named last, and its
    # policy must read the same under the running code.
    issued_code = str(terms.get("code_sha", "")) if permanent else code_sha
    try:
        expected = expected_terms(series_id, terms, issued_code)
    except (ValueError, TypeError, SeriesRefused):
        raise SeriesRefused("SERIES_BINDING_MISMATCH") from None
    if terms != expected:
        raise SeriesRefused("SERIES_BINDING_MISMATCH")
    if permanent and code_sha != str(info.get("bound_code") or issued_code):
        raise SeriesRefused("CODE_NOT_BOUND")
    if now < _aware(info["starts_at"]):
        raise SeriesRefused("SERIES_NOT_STARTED")
    if now >= _aware(info["ends_at"]):
        raise SeriesRefused("SERIES_EXPIRED")
    return dict(info)


def batch_ids_of(terms: Mapping[str, Any]) -> list[UUID]:
    """The batches a series binds, in order (a single `batch_id` or `batch_ids`)."""
    if "batch_ids" in terms:
        return [UUID(str(item)) for item in terms["batch_ids"]]
    if "batch_id" not in terms:
        return []
    return [UUID(str(terms.get("batch_id")))]


async def series_in_force(budget: SharedBudget, *, other_than: str) -> list[str]:
    """Other enrichment series (or windows of them) not yet finished: a new
    series is issued and started only when none is (no parallel series)."""
    rows = [
        row for prefix in APPROVAL_PREFIXES for row in await budget.approvals_with_prefix(prefix)
    ]
    return [
        str(row["approval_id"])
        for row in rows
        if row["state"] in (ApprovalState.ISSUED, ApprovalState.ACTIVE)
        and str(row["approval_id"]) != other_than
        and not str(row["approval_id"]).startswith(f"{other_than}_W")
        and not DISCOVERY_DAY_PATTERN.fullmatch(str(row["approval_id"]))
        and not OBSERVE_DAY_PATTERN.fullmatch(str(row["approval_id"]))
    ]


def other_controllers(directory: Path) -> list[str]:
    """Series whose controller holds its lock on this host now (not this one)."""
    held: list[str] = []
    parent = directory.parent
    if not parent.is_dir():
        return held
    for sibling in sorted(parent.iterdir()):
        if sibling == directory or not SERIES_PATTERN.fullmatch(sibling.name):
            continue
        lock = sibling / LOCK_FILE
        if not lock.exists():
            continue
        descriptor = os.open(lock, os.O_RDONLY)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(sibling.name)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
    return held


def series_of(window_id: str) -> str:
    match = WINDOW_PATTERN.fullmatch(window_id)
    if match is None:
        raise SeriesRefused("WINDOW_ID_INVALID")
    return match.group(1)


def window_id_for(series_id: str, number: int, day: date | None = None) -> str:
    """W001.. for a series; W<YYYYMMDD><NN> (the number within the UTC day) for
    the operation."""
    if OPERATION_PATTERN.fullmatch(series_id):
        if day is None or not 1 <= number <= 99:
            raise SeriesRefused("WINDOW_ID_INVALID")
        return f"{series_id}_W{day:%Y%m%d}{number:02d}"
    return f"{series_id}_W{number:03d}"


def window_prefixes(series_id: str, now: datetime) -> tuple[str, ...]:
    """The approval prefixes a round reads: every window of a series; this and
    the previous month's windows of the operation (a window left open across
    a month's end is still seen)."""
    if not OPERATION_PATTERN.fullmatch(series_id):
        return (f"{series_id}_W",)
    first = now.date().replace(day=1)
    previous = first - timedelta(days=1)
    return (f"{series_id}_W{previous:%Y%m}", f"{series_id}_W{now:%Y%m}")


def next_month(now: datetime) -> datetime:
    first = now.date().replace(day=1) + timedelta(days=32)
    return datetime(first.year, first.month, 1, tzinfo=UTC)


def window_request_limit(credits: int) -> int:
    """A window's request cap, independent of its credit cap (both bind in the
    ledger, each on its own): as many requests as its credits pay for at the
    cheapest allowed method (getMultipleAccounts reserves 1, the history
    methods 10: the credit cap is what binds those), and never more than the
    enrichment pace can send in a window (`ENRICHMENT_PACE_TERMS` x
    `WINDOW_SECONDS`). Before RH-WALLET-INTELLIGENCE-OPTIMIZATION-02 it was
    credits / 10, which ended a window of account lookups after a tenth of its
    credits (`BUDGET:APPROVAL_EXHAUSTED`)."""
    cheapest = min(int(RESERVED[method]) for method in ALLOWED_METHODS)
    paced = min(
        WINDOW_SECONDS * int(ENRICHMENT_PACE_TERMS["per_second"]),
        WINDOW_SECONDS // 60 * int(ENRICHMENT_PACE_TERMS["per_minute"]),
    )
    return max(0, min(credits // cheapest, paced))


def window_spec(
    series_id: str,
    number: int,
    *,
    credits: int,
    wallets: int,
    now: datetime,
    issued_by: str,
    tariff: Choice | None = None,
) -> ApprovalSpec:
    """`tariff`: the calibrated cost model this window is bound to, with the
    worst-case guard's request cap; None: the conservative reservation."""
    requests = window_request_limit(credits)
    provenance: dict[str, Any] = {"series": series_id, "window": number, "order": ORDER}
    if tariff is not None and tariff.calibrated:
        requests = min(requests, int(tariff.requests or 0))
        provenance["cost_model"] = tariff.model.version
    if credits < MIN_WINDOW_CREDITS:
        raise SeriesRefused("WINDOW_TOO_SMALL")
    return ApprovalSpec(
        approval_id=window_id_for(series_id, number, now.date()),
        scope=WINDOW_SCOPE,
        provider=HELIUS_FREE,
        methods=tuple(sorted(ALLOWED_METHODS)),
        max_duration_seconds=WINDOW_SECONDS,
        wallet_limit=wallets,
        request_limit=requests,
        credit_limit=credits,
        starts_at=now,
        ends_at=now + timedelta(seconds=WINDOW_VALID_SECONDS),
        issued_by=issued_by,
        provenance=provenance,
    )


# -- budget -------------------------------------------------------------------------


def allowance(
    status: Mapping[str, Any],
    windows: Sequence[Mapping[str, Any]],
    terms: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Reserved credits a window may take now: the smallest of the series' day
    and total remainders and the ledger's own day, WALLET_INTEL, month and
    billing remainders (a cap the ledger does not show yet counts as unused;
    no running billing period: nothing)."""
    plan = status["plan"]
    day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    used = {(str(c["kind"]), str(c["key"])): int(c["reserved_used"]) for c in status["counters"]}
    window_used = {
        str(w["approval_id"]): used.get(("APPROVAL", str(w["approval_id"])), 0) for w in windows
    }
    today = [w for w in windows if _aware(w["issued_at"]).date() == now.date()]
    running = [p for p in status["billing_periods"] if p.get("running")]
    share = plan["consumer_day_limits"].get(CONSUMER.value)
    month_windows = [
        w for w in windows if _aware(w["issued_at"]).strftime("%Y-%m") == now.strftime("%Y-%m")
    ]
    # The operation: a month cap that pauses it; a series: a total that ends it.
    total = (
        {
            "OPERATION_MONTH": int(terms["month_credit_limit"])
            - sum(window_used[str(w["approval_id"])] for w in month_windows)
        }
        if "month_credit_limit" in terms
        else {"SERIES_TOTAL": int(terms["total_credit_limit"]) - sum(window_used.values())}
    )
    caps = {
        "SERIES_DAY": int(terms["day_credit_limit"])
        - sum(window_used[str(w["approval_id"])] for w in today),
        **total,
        "LEDGER_DAY": int(plan["day_reserved_limit"]) - used.get(("DAY", day), 0),
        "CONSUMER_DAY": (0 if share is None else int(share))
        - used.get(("CONSUMER_DAY", f"{day}:{CONSUMER.value}"), 0),
        "MONTH": int(plan["month_reserved_limit"]) - used.get(("MONTH", month), 0),
        "BILLING": (
            int(running[0]["reserved_limit"])
            - used.get(("BILLING", str(running[0]["period_id"])), 0)
            if len(running) == 1
            else 0
        ),
    }
    caps = {key: max(0, value) for key, value in caps.items()}
    binding = min(caps, key=lambda key: caps[key])
    available = caps[binding]
    # Whole requests only: a window never holds credits it cannot spend.
    available -= available % RESERVED_PER_REQUEST
    return {
        "available": available,
        "binding": binding,
        "caps": caps,
        "windows_today": len(today),
        "windows": len(windows),
        "series_used": sum(window_used.values()),
        "series_used_today": sum(window_used[str(w["approval_id"])] for w in today),
        "used_this_month": sum(window_used[str(w["approval_id"])] for w in month_windows),
    }


def paced_window_credits(day_credits: int, used_today: int, now: datetime) -> int:
    """A continuous series' window credits by the day's pacing slot: by slot k
    (of `PACING_SLOTS`) at most (k + 1) / slots of the day's credits."""
    slot = now.hour * PACING_SLOTS // 24
    allowed = day_credits * (slot + 1) // PACING_SLOTS - used_today
    allowed -= allowed % RESERVED_PER_REQUEST
    return max(0, allowed)


def next_pacing_slot(now: datetime) -> datetime:
    slot = now.hour * PACING_SLOTS // 24
    start = datetime(now.year, now.month, now.day, tzinfo=UTC)
    return start + timedelta(hours=(slot + 1) * 24 // PACING_SLOTS)


# -- the clock ----------------------------------------------------------------------


@dataclass(frozen=True)
class ClockReading:
    offset_seconds: float
    source: str
    read_at: datetime

    @property
    def stated(self) -> datetime:
        """The UTC time the source gave: the host clock corrected by the offset."""
        return self.read_at + timedelta(seconds=self.offset_seconds)


SNTP_BINARY: Final = "/usr/bin/sntp"
SNTP_HOST: Final = "time.apple.com"


async def read_sntp(host: str = SNTP_HOST) -> ClockReading:
    """One reading of the system SNTP client (as the paper series reads it)."""
    from src.solana.live.paperseries import sntp_offset_of

    try:
        process = await asyncio.create_subprocess_exec(
            SNTP_BINARY,
            host,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(process.communicate(), timeout=10.0)
    except (OSError, TimeoutError):
        raise ClockUnavailable("SNTP_UNAVAILABLE") from None
    if process.returncode != 0:
        raise ClockUnavailable("SNTP_FAILED")
    try:
        offset = sntp_offset_of(out.decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001 - the paper series' own ClockUnavailable
        raise ClockUnavailable("SNTP_NO_VALID_ANSWER") from None
    return ClockReading(offset, f"sntp {host} (wallet-enrichment)", datetime.now(UTC))


# -- files ----------------------------------------------------------------------------


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SeriesRefused("STATE_DIR_NOT_PRIVATE")
    return path


SUPERVISOR_FILE: Final = "supervisor.json"


def read_supervisor(directory: Path) -> dict[str, Any]:
    """What the launchd supervisor (`ops/wallet-enrichment/supervise.sh`) wrote
    about itself, or MANUAL (started by hand, nothing restarts it)."""
    path = directory / SUPERVISOR_FILE
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"kind": "MANUAL"}
    if not isinstance(document, dict):
        return {"kind": "MANUAL"}
    keep = ("kind", "label", "started_at", "restarts", "last_exit", "last_exit_at", "hold")
    return {key: document.get(key) for key in keep if key in document}


def append_journal(path: Path, row: Mapping[str, Any]) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(_json(row), sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_journal(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def write_status(path: Path, document: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(_json(document), handle, indent=1, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


@contextlib.contextmanager
def single_controller(directory: Path) -> Any:
    """One controller per series on this host: a second start is refused."""
    private_dir(directory)
    descriptor = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SeriesRefused("CONTROLLER_ALREADY_RUNNING") from None
        os.ftruncate(descriptor, 0)
        os.write(descriptor, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(descriptor)


def unfinished_window(journal: Sequence[Mapping[str, Any]]) -> str | None:
    started: dict[str, bool] = {}
    for row in journal:
        if row.get("event") == "WINDOW_STARTED":
            started[str(row["window_id"])] = True
        elif row.get("event") == "WINDOW_ENDED":
            started.pop(str(row["window_id"]), None)
    return next(iter(started), None)


def start_check(
    directory: Path, *, acknowledge_error: bool, resume_crashed: bool = False
) -> str | None:
    """What a start must not pass over: an ERROR, or a window that never ended.
    The permanent operation (`resume_crashed`) passes over a window a crash
    left unfinished by itself: the window's approval is waited out and never
    reused, its credits stay counted, its items stay open. An ERROR always
    needs the operator."""
    status_path = directory / STATUS_FILE
    previous = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    open_window = unfinished_window(read_journal(directory / JOURNAL_FILE))
    if previous.get("state") != "ERROR" and open_window and resume_crashed:
        return open_window
    if (previous.get("state") == "ERROR" or open_window) and not acknowledge_error:
        raise SeriesRefused(
            "UNFINISHED_WINDOW" if open_window else f"PREVIOUS_ERROR:{previous.get('reason')}"
        )
    return open_window


# -- the operation's helpers ----------------------------------------------------------


def transient_fault(error: BaseException) -> bool:
    """A database or ledger that is not reachable now (connection refused or
    lost, a timeout): transient. A ledger that answers but does not match (no
    identity, another ledger, a plan off its digest), a schema fault or any
    other error is not: those stay hard stops."""
    from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, ProgrammingError

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ProgrammingError):
            return False
        if isinstance(current, (OperationalError, InterfaceError)):
            return True
        if isinstance(current, DBAPIError) and current.connection_invalidated:
            return True
        if isinstance(current, (ConnectionError, TimeoutError)):
            return True
        name = type(current).__name__
        if name in (
            "CannotConnectNowError",
            "ConnectionDoesNotExistError",
            "ConnectionFailureError",
            "TooManyConnectionsError",
            "AdminShutdownError",
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def fair_pick(
    open_batches: Sequence[UUID], served: Mapping[UUID, datetime], intake: set[UUID]
) -> UUID:
    """The open batch whose turn it is: never served first (the intake's own
    before handed-over ones, older before newer), then the one served longest
    ago. Turns alternate, so a long backlog never shuts new wallets out and new
    wallets never push the backlog back for good."""
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    order = {batch: index for index, batch in enumerate(open_batches)}
    return min(
        open_batches,
        key=lambda b: (served.get(b, epoch), 0 if b in intake else 1, order[b]),
    )


async def open_batches_of(
    sessions: async_sessionmaker[AsyncSession], batch_ids: Sequence[UUID]
) -> list[UUID]:
    """The batches (of `batch_ids`, in that order) with an open item: one query."""
    if not batch_ids:
        return []
    from src.solana.wallets.sql import enrichment_items

    async with sessions() as session:
        found = {
            UUID(str(row))
            for row in (
                await session.execute(
                    select(enrichment_items.c.batch_id)
                    .where(
                        enrichment_items.c.batch_id.in_(list(batch_ids)),
                        enrichment_items.c.state.in_(en.OPEN_STATES),
                    )
                    .distinct()
                )
            ).scalars()
        }
    return [batch for batch in batch_ids if batch in found]


# What one window's summary adds to the day's analysis figures (wi_operation_days).
WINDOW_FIGURES: Final = {
    "trades_added": "trades_added",
    "transactions_fetched": "transactions_fetched",
    "transactions_known": "transactions_known",
    "cache_hits": "cache_hits",
    "ata_listings_skipped": "listings_skipped",
    "listing_requests": "listing_requests",
    "items_done": "items_done",
    "tx_unsupported": "tx_unsupported",
}


async def record_window(
    sessions: async_sessionmaker[AsyncSession],
    now: datetime,
    *,
    reserved: int,
    requests: int,
    summary: Mapping[str, Any],
    stop_reason: str | None,
    fixture: bool,
) -> None:
    """Add one window to its UTC day's analysis figures (append-only counts;
    billed credits are never written here: the provider states those)."""
    from src.solana.wallets.sql import operation_days

    values: dict[str, Any] = {target: 0 for target in WINDOW_FIGURES.values()}
    for key, target in WINDOW_FIGURES.items():
        value = summary.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            values[target] = int(value)
    # `requests`: the ledger's request counter of the window's approval (every
    # request sent, answered or not). Not derived from the reserved credits:
    # getMultipleAccounts reserves 1 credit, the history methods 10.
    day = now.date()
    async with sessions.begin() as session:
        row = (
            await session.execute(
                select(operation_days).where(
                    operation_days.c.day == day, operation_days.c.kind == "ENRICHMENT"
                )
            )
        ).first()
        stops = dict(row.stop_reasons or {}) if row is not None else {}
        if stop_reason:
            stops[stop_reason[:40]] = int(stops.get(stop_reason[:40], 0)) + 1
        if row is None:
            await session.execute(
                operation_days.insert().values(
                    day=day,
                    kind="ENRICHMENT",
                    windows=1,
                    credits_reserved=reserved,
                    requests=requests,
                    stop_reasons=stops,
                    updated_at=now,
                    is_fixture=fixture,
                    **values,
                )
            )
            return
        from sqlalchemy import update as _update

        await session.execute(
            _update(operation_days)
            .where(operation_days.c.day == day, operation_days.c.kind == "ENRICHMENT")
            .values(
                windows=operation_days.c.windows + 1,
                credits_reserved=operation_days.c.credits_reserved + reserved,
                requests=operation_days.c.requests + requests,
                stop_reasons=stops,
                updated_at=now,
                **{key: getattr(operation_days.c, key) + value for key, value in values.items()},
            )
        )


# -- the controller -------------------------------------------------------------------


@dataclass
class WindowOutcome:
    stop_reason: str | None
    exhausted: bool
    summary: dict[str, Any] = field(default_factory=dict)


class WindowExecutor(Protocol):
    async def __call__(
        self,
        window_id: str,
        *,
        budget: SharedBudget,
        batch_id: UUID,
        reading: ClockReading,
        stop_requested: Callable[[], str | None],
        on_progress: Callable[[str, str], Awaitable[None]],
    ) -> WindowOutcome: ...


Sleep = Callable[[float], Awaitable[None]]


class Controller:
    """The loop: check, window, read its end, pause or stop. Every wait is
    chunked (heartbeat, stop file) and every decision journalled."""

    def __init__(
        self,
        *,
        series_id: str,
        code_sha: str,
        budget_factory: Callable[[], SharedBudget],
        wallet_sessions: async_sessionmaker[AsyncSession],
        directory: Path,
        executor: WindowExecutor,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Sleep = asyncio.sleep,
        read_clock: Callable[[], Awaitable[ClockReading]] = read_sntp,
        exclusive: Callable[[], bool] = lambda: True,
        is_fixture: bool = False,
        pid: int | None = None,
        discovery: Callable[["Controller"], Awaitable[None]] | None = None,
        analytics: Callable[["Controller"], Awaitable[None]] | None = None,
        observation: Callable[["Controller"], Awaitable[None]] | None = None,
    ) -> None:
        self.series_id, self.code_sha = series_id, code_sha
        profile = SERIES_PROFILES.get(series_id)
        self.continuous = bool(profile is not None and profile.continuous)
        self.permanent = bool(profile is not None and profile.permanent)
        # Fair turns over open batches: the one served longest ago goes next
        # (never-served first, the intake's own before handed-over ones), so new
        # wallets get in at once and no older batch is pushed back for good.
        self.served: dict[UUID, datetime] = {}
        self.intake_batches: set[UUID] = set()
        self.last_intake: dict[str, Any] | None = None
        self.last_intake_at: datetime | None = None
        self._intake_reason: str | None = None
        self.recoveries = 0
        self.db_fault: str | None = None
        self.billing: dict[str, Any] | None = None
        # The discovery task (continuous series only): its status is published
        # with the controller's; a fatal discovery end makes the controller ERROR.
        self.discovery = discovery
        # The local analytics (no provider): a side task that runs only while the
        # operator's audited activation stands (`analytics.operate`).
        self.analytics = analytics
        self.analytics_status: dict[str, Any] | None = None
        self.research_status: dict[str, Any] | None = None  # `research.operate`
        # Security readings and account-state observation (`observe.service`): a
        # side task that does nothing until an operator's activation stands.
        self.observation = observation
        self.observe_status: dict[str, Any] | None = None
        self.discovery_status: Any = None
        self.discovery_error: str | None = None
        self._stop_event: asyncio.Event | None = None
        # A fresh ledger view every round: its drift anchor starts anew, so a
        # host that slept between windows is checked again (SNTP), not refused
        # for the rest of the process.
        self.budget_factory, self.wallet_sessions = budget_factory, wallet_sessions
        self.budget = budget_factory()
        self.directory, self.executor = directory, executor
        self.clock, self._sleep, self.read_clock = clock, sleep, read_clock
        self.exclusive, self.is_fixture = exclusive, is_fixture
        self.pid = os.getpid() if pid is None else pid
        self.state = "STARTING"
        self.reason: str | None = None
        self.started_at = clock()
        self.window_id: str | None = None
        self.current: tuple[str | None, str | None] = (None, None)
        self.progress_at: datetime | None = None
        self.detail: dict[str, Any] = {}
        self.batch_id: UUID | None = None
        self.batch_ids: list[UUID] = []
        self.terms: dict[str, Any] = {}
        # Persistent across restarts: read back from the journal (cooldowns of
        # each UTC day, transient faults since the last window that ended well).
        self.cooldowns: dict[date, int] = defaultdict(int)
        self.faults_in_row = 0
        self._restore_counters()
        self.stop_flag = False
        self.windows_run = 0

    # -- state ---------------------------------------------------------------------

    def _restore_counters(self) -> None:
        for row in read_journal(self.directory / JOURNAL_FILE):
            event = row.get("event")
            if event == "STATE" and row.get("state") == "COOLDOWN" and "cooldown" in row:
                try:
                    at = _aware(datetime.fromisoformat(str(row["at"])))
                except ValueError:
                    continue
                self.cooldowns[at.date()] += 1
            elif event == "STATE" and row.get("state") == "RECOVERING" and "attempt" in row:
                self.faults_in_row = max(self.faults_in_row, int(row.get("attempt") or 0))
            elif event == "WINDOW_ENDED" and row.get("stop_reason") in (None, *WINDOW_DONE):
                self.faults_in_row = 0
            elif event == "WINDOW_STARTED" and row.get("batch_id"):
                try:
                    at = _aware(datetime.fromisoformat(str(row["at"])))
                    self.served[UUID(str(row["batch_id"]))] = at
                except ValueError:
                    continue

    @property
    def stop_event(self) -> asyncio.Event:
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
        return self._stop_event

    def stop_requested(self) -> str | None:
        if self.stop_flag or (self.directory / STOP_FILE).exists():
            self.stop_event.set()
            return "STOP_REQUESTED"
        return None

    def halt_reason(self) -> str | None:
        """What ends a running window: a stop, or a fatal discovery end."""
        if self.discovery_error is not None:
            return f"DISCOVERY_FATAL:{self.discovery_error}"[:60]
        return self.stop_requested()

    def journal(self, event: str, **values: Any) -> None:
        append_journal(
            self.directory / JOURNAL_FILE,
            {"event": event, "at": self.clock(), "series_id": self.series_id, **values},
        )

    def _detail(self) -> dict[str, Any]:
        detail = {
            **self.detail,
            "mode": "PERMANENT" if self.permanent else "SERIES",
            "recoveries": self.recoveries,
            "database_fault": self.db_fault,
            "last_intake_at": self.last_intake_at,
            "pass_revision": en.PASS_REVISION,
            "supervisor": read_supervisor(self.directory),
        }
        if self.billing is not None:
            detail["billing"] = self.billing
        if self.analytics_status is not None:
            detail["analytics"] = self.analytics_status
        if self.research_status is not None:
            detail["research"] = self.research_status
        if self.observe_status is not None:
            detail["observation"] = self.observe_status
        if self.last_intake is not None and "plan" in self.last_intake:
            detail["intake_plan"] = self.last_intake["plan"]
        if self.discovery_status is None:
            return detail
        return {**detail, "discovery": self.discovery_status.document()}

    async def publish(self) -> None:
        now = self.clock()
        document = {
            "series_id": self.series_id,
            "state": self.state,
            "reason": self.reason,
            "window_id": self.window_id,
            "current_wallet": self.current[0],
            "current_mint": self.current[1],
            "batch_id": None if self.batch_id is None else str(self.batch_id),
            "started_at": self.started_at,
            "progress_at": self.progress_at,
            "heartbeat_at": now,
            "pid": self.pid,
            "code_sha": self.code_sha,
            "mode": "PERMANENT" if self.permanent else "SERIES",
            "detail": self._detail(),
        }
        write_status(self.directory / STATUS_FILE, document)
        values = {
            "batch_id": self.batch_id,
            "state": self.state,
            "reason": None if self.reason is None else self.reason[:120],
            "window_id": self.window_id,
            "current_wallet": self.current[0],
            "current_mint": self.current[1],
            "detail": _json({**self._detail(), "pid": self.pid, "code_sha": self.code_sha}),
            "started_at": self.started_at,
            "progress_at": self.progress_at,
            "heartbeat_at": now,
            "updated_at": now,
            "is_fixture": self.is_fixture,
        }
        try:
            async with self.wallet_sessions.begin() as session:
                await session.execute(
                    _insert(session, enrichment_state)
                    .values(series_id=self.series_id, **values)
                    .on_conflict_do_update(index_elements=["series_id"], set_=values)
                )
        except Exception as error:  # noqa: BLE001 - classified: only an outage passes
            if not transient_fault(error):
                raise
            # The wallet memory is away: status.json above is still written; the
            # dashboard row catches up with the next heartbeat after it is back.
            if self.db_fault is None:
                self.journal("DATABASE_UNAVAILABLE", error=type(error).__name__)
            self.db_fault = type(error).__name__
        else:
            if self.db_fault is not None:
                self.journal("DATABASE_BACK", error=self.db_fault)
            self.db_fault = None

    async def set_state(self, state: str, reason: str | None = None, **detail: Any) -> None:
        self.state, self.reason = state, reason
        self.detail = {**self.detail, **detail}
        self.journal("STATE", state=state, reason=reason, **detail)
        await self.publish()

    async def on_progress(self, wallet: str, mint: str) -> None:
        self.current = (wallet, mint)
        self.progress_at = self.clock()
        await self.publish()

    async def pause(self, until: datetime, state: str, reason: str, **detail: Any) -> bool:
        """Wait until `until` in chunks; False if a stop came meanwhile. A
        continuous operation keeps taking new wallets in while it waits (no
        provider call); waiting for work ends as soon as there is some."""
        await self.set_state(state, reason, resume_at=until, **detail)
        while self.clock() < until:
            if self.halt_reason():
                return False
            await self._sleep(min(HEARTBEAT_SECONDS, (until - self.clock()).total_seconds()))
            await self.publish()
            if self.continuous and self.terms and state != "RECOVERING":
                due = self.last_intake_at is None or (
                    (self.clock() - self.last_intake_at).total_seconds() >= WORK_RECHECK_SECONDS
                )
                if due:
                    try:
                        report = await self._intake(self.clock())
                    except Exception as error:  # noqa: BLE001 - the next round retries
                        self.journal("INTAKE_FAILED", error=type(error).__name__)
                        self.last_intake_at = self.clock()
                    else:
                        if state == "WAITING_FOR_WORK" and report.get("admitted"):
                            break
        return self.halt_reason() is None

    def finish(self, state: str, reason: str) -> int:
        self.state, self.reason = state, reason
        return 0 if state == "STOPPED" else 1

    # -- one round ---------------------------------------------------------------------

    async def _series(self) -> dict[str, Any]:
        info = await approval_record(self.budget, self.series_id)
        series = check_series(info, code_sha=self.code_sha, now=self.clock())
        self.terms = dict(series["provenance"])
        self.batch_ids = batch_ids_of(self.terms)
        return series

    async def _confirm_clock(self, reading: ClockReading, status: Mapping[str, Any]) -> None:
        watermark = status.get("watermark")
        if watermark is None:
            return
        stale = (
            self.clock() - _aware(datetime.fromisoformat(str(watermark)))
        ).total_seconds() > float(status["plan"]["forward_jump_audit_seconds"]) - 300
        if not stale:
            return
        try:
            await self.budget.confirm_clock(actor=OPERATOR, stated=reading.stated)
            self.journal("CLOCK_CONFIRMED", stated=reading.stated, source=reading.source)
        except BudgetRefused as refused:
            if refused.code != "NOT_NEEDED" and not refused.code.endswith("NOT_NEEDED"):
                raise

    async def run(self) -> int:
        """Until STOPPED or ERROR. Returns the exit code (0 stopped, 1 error).
        A continuous series runs its discovery as a task beside the loop."""
        tasks: list[asyncio.Task[None]] = []
        if self.discovery is not None and self.continuous:
            tasks.append(asyncio.create_task(self._discovery_loop()))
        if self.analytics is not None and self.continuous:
            tasks.append(asyncio.create_task(self._analytics_loop()))
        if self.observation is not None and self.continuous:
            tasks.append(asyncio.create_task(self._observation_loop()))
        try:
            return await self._run()
        finally:
            self.stop_event.set()
            for task in tasks:
                try:
                    await asyncio.wait_for(task, 60)
                except BaseException:  # noqa: BLE001 - the controller's end wins
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task

    async def _analytics_loop(self) -> None:
        """The local analytics until the stop; a fault is journaled and retried
        later, it never touches the windows or the ledger."""
        assert self.analytics is not None
        faults = 0
        while not self.stop_event.is_set():
            try:
                await self.analytics(self)
                faults = 0
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - the analytics fail alone
                faults += 1
                self.journal("ANALYTICS_FAULT", error=type(error).__name__, text=str(error)[:200])
                self.analytics_status = {
                    **(self.analytics_status or {}),
                    "state": "RECOVERING",
                    "reason": type(error).__name__,
                    "at": self.clock().isoformat(),
                }
            if self.stop_event.is_set():
                return
            wait = RECOVERY_BACKOFF_SECONDS[min(max(faults, 1), len(RECOVERY_BACKOFF_SECONDS)) - 1]
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop_event.wait(), wait)

    async def _observation_loop(self) -> None:
        """The observation until the stop; a fault is journaled and retried
        later, it never touches the windows, the discovery or the analytics."""
        assert self.observation is not None
        faults = 0
        while not self.stop_event.is_set():
            try:
                await self.observation(self)
                faults = 0
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - the observation fails alone
                faults += 1
                self.journal("OBSERVATION_FAULT", error=type(error).__name__, text=str(error)[:200])
                self.observe_status = {
                    "state": "RECOVERING",
                    "reason": type(error).__name__,
                    "at": self.clock().isoformat(),
                }
            if self.stop_event.is_set():
                return
            wait = RECOVERY_BACKOFF_SECONDS[min(max(faults, 1), len(RECOVERY_BACKOFF_SECONDS)) - 1]
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop_event.wait(), wait)

    async def _discovery_loop(self) -> None:
        """The discovery until the stop: a fault restarts it after a backoff
        (it fails alone); a fatal end (a rejected key) ends the controller."""
        from src.solana.wallets.discovery import DiscoveryFatal

        assert self.discovery is not None
        faults = 0
        while not self.stop_event.is_set():
            try:
                await self.discovery(self)
                faults = 0
            except DiscoveryFatal as fatal:
                self.discovery_error = fatal.code
                self.journal("DISCOVERY_FATAL", code=fatal.code)
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - the discovery fails alone
                faults += 1
                self.journal("DISCOVERY_FAULT", error=type(error).__name__, text=str(error)[:200])
                if self.discovery_status is not None:
                    self.discovery_status.state = "RECOVERING"
                    self.discovery_status.reason = type(error).__name__
            if self.stop_event.is_set():
                return
            wait = RECOVERY_BACKOFF_SECONDS[min(max(faults, 1), len(RECOVERY_BACKOFF_SECONDS)) - 1]
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop_event.wait(), wait)

    async def _run(self) -> int:
        self.journal("CONTROLLER_STARTED", pid=self.pid, code_sha=self.code_sha)
        await self.set_state("STARTING")
        synced = not self.continuous
        while True:
            if self.discovery_error is not None:
                return await self._stopped()
            if self.stop_requested():
                await self.set_state("STOPPED", "STOP_REQUESTED")
                return self.finish("STOPPED", "STOP_REQUESTED")
            try:
                if not synced:
                    from src.solana.wallets import register

                    report = await register.sync_register(self.wallet_sessions, self.clock())
                    self.journal("REGISTER_SYNCED", **report)
                    synced = True
                code = await self._round()
            except SeriesRefused as refused:
                stopped = refused.code in ("SERIES_REVOKED", "SERIES_EXPIRED")
                state = "STOPPED" if stopped else "ERROR"
                await self.set_state(state, refused.code)
                return self.finish(state, refused.code)
            except ClockUnavailable as error:
                if not await self._recover(f"CLOCK_UNAVAILABLE:{error}"):
                    return await self._stopped()
                continue
            except Exception as error:  # noqa: BLE001 - every unexpected fault ends it
                if transient_fault(error):
                    # A database or ledger that is away (a restart, a Mac waking
                    # up): back off and check everything again, never ERROR.
                    reason = f"DATABASE_UNAVAILABLE:{type(error).__name__}"[:60]
                    self.journal(
                        "TRANSIENT_FAULT", error=type(error).__name__, text=str(error)[:200]
                    )
                    if not await self._recover(reason):
                        return await self._stopped()
                    continue
                reason = f"UNEXPECTED:{type(error).__name__}"
                self.journal("UNEXPECTED", error=type(error).__name__, text=str(error)[:200])
                await self.set_state("ERROR", reason)
                return self.finish("ERROR", reason)
            if code is not None:
                return code

    async def _recover(self, reason: str) -> bool:
        """A transient fault: back off and check again; after the last backoff,
        the next UTC day. False when a stop came while waiting."""
        self.faults_in_row += 1
        self.recoveries += 1
        self.detail = {
            **self.detail,
            "last_fault": {"reason": reason[:120], "at": self.clock().isoformat()},
        }
        if self.faults_in_row > len(RECOVERY_BACKOFF_SECONDS):
            self.faults_in_row = 0
            return await self.pause(
                next_midnight(self.clock()), "RECOVERING", reason, backoff="NEXT_UTC_DAY"
            )
        wait = RECOVERY_BACKOFF_SECONDS[self.faults_in_row - 1]
        return await self.pause(
            self.clock() + timedelta(seconds=wait),
            "RECOVERING",
            reason,
            backoff=wait,
            attempt=self.faults_in_row,
        )

    async def _round(self) -> int | None:
        self.budget = self.budget_factory()
        await self._series()
        if self.permanent:
            await self._billing_renewal()
        if self.continuous:
            from src.solana.wallets import register

            # New wallets first: the intake runs every round, whatever is still
            # open (bounded per day and per month or series, idempotent).
            await self._intake(self.clock())
            async with self.wallet_sessions() as session:
                intake = await register.series_batches(session, self.series_id)
            self.intake_batches = set(intake)
            self.batch_ids = [*self.batch_ids, *[b for b in intake if b not in self.batch_ids]]
        progress = None
        self.batch_id = None
        if self.continuous:
            open_batches = await open_batches_of(self.wallet_sessions, self.batch_ids)
            if open_batches:
                self.batch_id = fair_pick(open_batches, self.served, self.intake_batches)
        else:
            for batch in self.batch_ids:  # in order: the first with open items
                progress = await en.batch_progress(self.wallet_sessions, batch)
                if progress is not None and any(
                    progress["items"].get(state) for state in en.OPEN_STATES
                ):
                    self.batch_id = batch
                    break
        if self.batch_id is None and self.continuous:
            return await self._wait_for_work()
        if self.batch_id is None:
            self.batch_id = self.batch_ids[-1] if self.batch_ids else None
            await self.set_state("STOPPED", "BATCH_COMPLETE", batch=progress)
            return self.finish("STOPPED", "BATCH_COMPLETE")
        status = await self.budget.status()
        now = self.clock()
        windows = [
            row
            for prefix in window_prefixes(self.series_id, now)
            for row in await self.budget.approvals_with_prefix(prefix)
        ]
        for window in windows:
            if window["state"] not in (ApprovalState.ISSUED, ApprovalState.ACTIVE):
                continue
            # Left open by a crash: never reused, never continued. Its credits
            # stay counted; it is waited out until its end, then passed over.
            info = await self.budget.approval(str(window["approval_id"]))
            ends = _aware(info["ends_at"]) if info is not None else self.clock()
            if self.clock() < ends:
                ok = await self.pause(
                    ends, "RECOVERING", "WINDOW_LEFT_OPEN", window_id=window["approval_id"]
                )
                return None if ok else await self._stopped()
            self.journal("WINDOW_LEFT_OPEN_EXPIRED", window_id=window["approval_id"])
        now = self.clock()
        room = allowance(status, windows, self.terms, now)
        if "SERIES_TOTAL" in room["caps"] and room["caps"]["SERIES_TOTAL"] < MIN_WINDOW_CREDITS:
            await self.set_state("STOPPED", "SERIES_CREDITS_SPENT", budget=room)
            return self.finish("STOPPED", "SERIES_CREDITS_SPENT")
        if room["caps"]["BILLING"] < MIN_WINDOW_CREDITS:
            if self.permanent:
                # No running period (or it is spent): wait for the next one the
                # ledger registers, look again every hour; never stop.
                ok = await self.pause(
                    min(next_midnight(now), now + timedelta(hours=1)),
                    "WAITING_FOR_BUDGET",
                    "BUDGET:BILLING",
                    budget=room,
                )
                return None if ok else await self._stopped()
            await self.set_state("STOPPED", "BILLING_PERIOD_END", budget=room)
            return self.finish("STOPPED", "BILLING_PERIOD_END")
        windows_cap = int(self.terms.get("max_windows_per_day", MAX_WINDOWS_PER_DAY))
        if room["available"] < MIN_WINDOW_CREDITS or room["windows_today"] >= windows_cap:
            until = next_month(now) if room["binding"] == "OPERATION_MONTH" else next_midnight(now)
            ok = await self.pause(
                until, "WAITING_FOR_BUDGET", f"BUDGET:{room['binding']}", budget=room
            )
            return None if ok else await self._stopped()
        if self.cooldowns[now.date()] >= MAX_COOLDOWNS_PER_DAY:
            ok = await self.pause(next_midnight(now), "COOLDOWN", "RATE_LIMITED_TODAY")
            return None if ok else await self._stopped()
        credits = int(room["available"])
        if self.continuous:
            # Spread over the day: never the day's credits right after midnight.
            paced = paced_window_credits(
                int(self.terms["day_credit_limit"]), int(room["series_used_today"]), now
            )
            if paced < MIN_WINDOW_CREDITS:
                ok = await self.pause(
                    next_pacing_slot(now), "WAITING_FOR_BUDGET", "BUDGET:DAY_PACING", budget=room
                )
                return None if ok else await self._stopped()
            credits = min(credits, paced)
        tariff = await self._tariff(status, now)
        room["cost_model"] = None if tariff is None else tariff.as_dict()
        if (
            tariff is not None
            and tariff.requests is not None
            and tariff.requests < MIN_GUARD_REQUESTS
        ):
            ok = await self.pause(
                next_pacing_slot(now), "WAITING_FOR_BUDGET", "BUDGET:WORST_CASE_GUARD", budget=room
            )
            return None if ok else await self._stopped()
        if not self.exclusive():
            if not await self._recover("NOT_EXCLUSIVE"):
                return await self._stopped()
            return None
        reading = await self.read_clock()
        if abs(reading.offset_seconds) > MAX_CLOCK_OFFSET_SECONDS:
            reason = f"HOST_CLOCK_OFF:{reading.offset_seconds:+.3f}s"
            await self.set_state("ERROR", reason)
            return self.finish("ERROR", reason)
        await self._confirm_clock(reading, status)
        issued_at = self.clock()
        if self.permanent:
            today = [
                w
                for w in windows
                if str(w["approval_id"]).startswith(f"{self.series_id}_W{issued_at:%Y%m%d}")
            ]
            number = 1 + max((int(str(w["approval_id"])[-2:]) for w in today), default=0)
        else:
            number = len(windows) + 1
        spec = window_spec(
            self.series_id,
            number,
            credits=credits,
            wallets=int(self.terms.get("window_wallets") or self.terms["wallets"]),
            now=issued_at,
            issued_by=OPERATOR,
            tariff=tariff,
        )
        await self.budget.issue(spec)
        await self.budget.activate(spec.approval_id, actor=OPERATOR)
        self.window_id = spec.approval_id
        self.served[self.batch_id] = issued_at
        self.journal(
            "WINDOW_STARTED",
            window_id=spec.approval_id,
            credits=spec.credit_limit,
            requests=spec.request_limit,
            cost_model=None if tariff is None else tariff.as_dict(),
            batch_id=str(self.batch_id),
        )
        await self.set_state("RUNNING", None, window_credits=spec.credit_limit, budget=room)
        try:
            outcome = await self.executor(
                spec.approval_id,
                budget=self.budget,
                batch_id=self.batch_id,
                reading=reading,
                stop_requested=self.halt_reason,
                on_progress=self.on_progress,
            )
        finally:
            self.windows_run += 1
        self.journal(
            "WINDOW_ENDED",
            window_id=spec.approval_id,
            stop_reason=outcome.stop_reason,
            exhausted=outcome.exhausted,
            summary=outcome.summary,
        )
        self.window_id = None
        await self._window_figures(spec.approval_id, outcome)
        if self.continuous:
            await self._after_window(spec.approval_id, outcome)
        return await self._after(outcome)

    async def _billing_renewal(self) -> None:
        """Register the next billing period when the operator's renewal policy
        says one is due (`providerbudget.renewal`); without a policy nothing
        happens and a spent period pauses as before. Never a fault of the
        operation: a failure is journaled and the round goes on."""
        from src.solana.providerbudget import renewal

        now = self.clock()
        try:
            result = await renewal.renew(self.budget, now=now)
            info = await renewal.policy_record(self.budget)
            periods = await renewal.registered_periods(self.budget)
        except Exception as error:  # noqa: BLE001 - the next round tries again
            self.billing = {"policy": "UNKNOWN", "error": type(error).__name__}
            return
        self.billing = {**renewal.renewal_status(info, periods, now), "last": result}
        if result.get("registered"):
            self.journal(
                "BILLING_PERIOD_REGISTERED",
                period_id=result["registered"],
                policy=renewal.POLICY_ID,
            )

    async def _window_figures(self, window_id: str, outcome: WindowOutcome) -> None:
        """The window's ledger figures into the wallet memory (any series; a
        missing row is not a fault: `sync-windows` rebuilds it)."""
        now = self.clock()
        try:
            from src.solana.wallets import windowfigures

            await windowfigures.sync_window(
                self.budget,
                self.wallet_sessions,
                window_id,
                series_id=self.series_id,
                summary=outcome.summary,
                stop_reason=outcome.stop_reason,
                batch_id=self.batch_id,
                pass_revision=en.PASS_REVISION,
                now=now,
                fixture=self.is_fixture,
            )
        except Exception as error:  # noqa: BLE001 - see above
            self.journal("WINDOW_FIGURES_FAILED", error=type(error).__name__)

    async def _tariff(self, status: Mapping[str, Any], now: datetime) -> Choice | None:
        """The cost model of the next window (`analytics.tariff`): the permanent
        operation only; every other series keeps the conservative reservation."""
        if not self.permanent:
            return None
        return await choose(
            self.wallet_sessions,
            self.budget.sessions,
            day_limits=status["plan"]["consumer_day_limits"],
            now=now,
            slots=PACING_SLOTS,
        )

    async def _after_window(self, window_id: str, outcome: WindowOutcome) -> None:
        """The register's states and the day's analysis figures after a window
        (a stale figure is not a fault: the next window writes it again)."""
        from src.solana.wallets import register

        now = self.clock()
        try:
            await register.refresh_states(self.wallet_sessions, now)
        except Exception as error:  # noqa: BLE001 - a stale state is not a fault
            self.journal("REGISTER_REFRESH_FAILED", error=type(error).__name__)
        try:
            used, requests = await self._window_used(window_id)
            await record_window(
                self.wallet_sessions,
                now,
                reserved=used,
                requests=requests,
                summary=outcome.summary,
                stop_reason=outcome.stop_reason,
                fixture=self.is_fixture,
            )
        except Exception as error:  # noqa: BLE001 - see above
            self.journal("ANALYSIS_FIGURES_FAILED", error=type(error).__name__)

    async def _window_used(self, window_id: str) -> tuple[int, int]:
        """Reserved credits and requests of a window, from the ledger's counter."""
        status = await self.budget.status()
        for counter in status["counters"]:
            if counter["kind"] == "APPROVAL" and counter["key"] == window_id:
                return int(counter["reserved_used"]), int(counter["requests"])
        return 0, 0

    async def _handover_wallets(self) -> int:
        bound = batch_ids_of(self.terms)
        if not bound:
            return 0
        async with self.wallet_sessions() as session:
            return int(
                (
                    await session.execute(
                        select(func.count(func.distinct(analysis_queue.c.address))).where(
                            analysis_queue.c.batch_id.in_(bound)
                        )
                    )
                ).scalar_one()
            )

    async def _intake(self, now: datetime) -> dict[str, Any]:
        """Take new wallets in (bounded, idempotent, no provider call). The
        operation counts its own intake per calendar month; a series over its
        whole run, handed-over batches included."""
        from src.solana.wallets import register
        from src.solana.wallets.discovery import bump_day

        terms = dict(self.terms["continuous"])
        await register.refresh_states(self.wallet_sessions, now)
        if self.permanent:
            limit = int(terms["month_wallets"])
            since: datetime | None = datetime(now.year, now.month, 1, tzinfo=UTC)
            cap = "MONTH_WALLET_CAP"
        else:
            limit = max(0, int(self.terms["wallets"]) - await self._handover_wallets())
            since, cap = None, "SERIES_WALLET_CAP"
        day_wallets, max_items, plan = int(terms["day_wallets"]), None, None
        if self.permanent:
            # The intake follows the analysis: within the policy's day cap, no
            # more work than the measured throughput clears (`intake_plan`).
            async with self.wallet_sessions() as session:
                throughput = await register.analysis_throughput(
                    session, now, fixture=self.is_fixture
                )
            plan = {**register.intake_plan(day_wallets, throughput), "throughput": throughput}
            day_wallets, max_items = int(plan["day_wallets"]), plan["max_items"]
        report = await register.admit(
            self.wallet_sessions,
            series_id=self.series_id,
            now=now,
            day_wallets=day_wallets,
            total_wallets=limit,
            comparison_share=float(terms["comparison_share"]),
            fixture=self.is_fixture,
            since=since,
            total_cap_reason=cap,
            max_items=max_items,
        )
        if plan is not None:
            report["plan"] = plan
            if not report["admitted"] and report.get("reason") == "DAY_WALLET_CAP":
                if plan["mode"] == "TRICKLE":
                    report["reason"] = "BACKLOG_TRICKLE_CAP"
        self.last_intake, self.last_intake_at = report, now
        reason = None if report["admitted"] else str(report.get("reason") or "NO_NEW_WORK")
        if report["admitted"] or reason != self._intake_reason:
            self.journal("INTAKE", **report)
        self._intake_reason = reason
        if report["admitted"]:
            async with self.wallet_sessions.begin() as session:
                await bump_day(
                    session,
                    now.date(),
                    "INTAKE",
                    now,
                    tasks_created=int(report["items"]),
                    fixture=self.is_fixture,
                )
        return report

    async def _wait_for_work(self) -> int | None:
        """No open item anywhere: wait for work (the intake keeps looking while
        it waits). An empty queue never ends a continuous operation."""
        report = self.last_intake or {}
        ok = await self.pause(
            self.clock()
            + timedelta(seconds=float(self.terms["continuous"]["work_recheck_seconds"])),
            "WAITING_FOR_WORK",
            str(report.get("reason") or "NO_NEW_WORK"),
            intake=report,
        )
        return None if ok else await self._stopped()

    async def _stopped(self) -> int:
        """A stop that came during a pause: recorded like any other stop, so the
        status, the journal and the dashboard row never keep the paused state.
        A fatal discovery end that woke the pause is an ERROR."""
        if self.discovery_error is not None:
            reason = f"DISCOVERY_FATAL:{self.discovery_error}"[:120]
            await self.set_state("ERROR", reason)
            return self.finish("ERROR", reason)
        await self.set_state("STOPPED", "STOP_REQUESTED")
        return self.finish("STOPPED", "STOP_REQUESTED")

    async def _after(self, outcome: WindowOutcome) -> int | None:
        reason = outcome.stop_reason
        if reason is None or outcome.exhausted:
            self.faults_in_row = 0
            return None  # the next round sees the batch done, or runs on
        code = reason.split(":", 1)[1] if reason.startswith("BUDGET:") else reason
        if reason in STOP_CODES:
            await self.set_state("STOPPED", reason)
            return self.finish("STOPPED", reason)
        if reason in WINDOW_DONE or (reason.startswith("BUDGET:") and code in BUDGET_PAUSE):
            self.faults_in_row = 0
            return None  # the next round reads the budget again and waits if spent
        if reason.startswith("BUDGET:") and code in BUDGET_END:
            if self.permanent:  # the next round waits for the next period
                return None
            await self.set_state("STOPPED", "BILLING_PERIOD_END")
            return self.finish("STOPPED", "BILLING_PERIOD_END")
        if reason in RATE_LIMITED:
            today = self.clock().date()
            self.cooldowns[today] += 1
            used = self.cooldowns[today]
            if used > MAX_COOLDOWNS_PER_DAY:
                ok = await self.pause(next_midnight(self.clock()), "COOLDOWN", reason)
            else:
                wait = COOLDOWN_SECONDS[used - 1]
                retry = outcome.summary.get("retry_after_seconds")
                if isinstance(retry, int) and not isinstance(retry, bool) and retry > wait:
                    wait = float(min(retry, COOLDOWN_SECONDS[-1]))  # the provider's, capped
                ok = await self.pause(
                    self.clock() + timedelta(seconds=wait), "COOLDOWN", reason, cooldown=wait
                )
            return None if ok else await self._stopped()
        if reason in TRANSIENT:
            return None if await self._recover(reason) else await self._stopped()
        await self.set_state("ERROR", reason)
        return self.finish("ERROR", reason)


# -- the real window ----------------------------------------------------------------------


async def window_reservation(budget: SharedBudget, window_id: str) -> dict[str, int]:
    """What each call of this window reserves, from its own approval's record."""
    return bound_reservation((await approval_record(budget, window_id) or {}).get("provenance"))


async def real_window(
    window_id: str,
    *,
    budget: SharedBudget,
    batch_id: UUID,
    reading: ClockReading,
    stop_requested: Callable[[], str | None],
    on_progress: Callable[[str, str], Awaitable[None]],
    budget_engine: Any,
    wallet_engine: Any,
    wallet_sessions: async_sessionmaker[AsyncSession],
    key_file: Path,
) -> WindowOutcome:
    """One window on the live path: the pilot's transport, pace and guards."""
    from src.solana.wallets import live
    from src.solana.wallets.analysis import BudgetedPort
    from src.solana.wallets.helius import GuardedTransport, HeliusProviderPort, load_key
    from src.solana.wallets.pacing import ENRICHMENT_PACE, PILOT_PACE, SendPacer

    info = await budget.approval(window_id)
    if info is None or info["scope"] != WINDOW_SCOPE or info["state"] != ApprovalState.ACTIVE:
        raise SeriesRefused("WINDOW_NOT_ACTIVE")
    try:
        evidence = await live.host_clock_evidence(
            budget,
            required=True,
            statement=live.ClockStatement(
                stated=reading.stated, source=reading.source, operator=OPERATOR
            ),
        )
    except live.Refused as refused:  # nothing reserved, nothing sent
        with contextlib.suppress(BudgetRefused):
            await budget.finish(window_id, actor=OPERATOR)  # never left open
        return WindowOutcome(f"HOST_CLOCK:{refused.code.split(':')[0]}"[:60], False, {})
    assert evidence is not None
    endpoint = load_key(key_file)
    live._quiet_transport_logs()
    from src.solana.live import net  # the network, only past every check above

    inner = net.HttpxPort()
    series_terms_now = dict(
        (await approval_record(budget, series_of(window_id)) or {}).get("provenance") or {}
    )
    pace = ENRICHMENT_PACE if "pace" in series_terms_now else PILOT_PACE
    transport = GuardedTransport(
        inner,
        endpoint,
        host_clock_attested=True,
        attested_until=evidence["attested_until"],
        pacer=SendPacer(pace),
    )
    port = HeliusProviderPort(
        transport,
        endpoint,
        max_requests=int(info["request_limit"]),
        duration_seconds=WINDOW_SECONDS,
    )
    budgeted = BudgetedPort(
        port, budget, approval_id=window_id, reserved=await window_reservation(budget, window_id)
    )
    live.bind_window(port, budgeted)
    scan = [time.monotonic()]
    lost: list[str] = []

    def gate() -> str | None:
        if (reason := stop_requested()) is not None:
            return reason
        if not lost and time.monotonic() - scan[0] >= live.RESCAN_SECONDS:
            scan[0] = time.monotonic()
            try:
                if not live.exclusivity(key_file)["exclusive"]:
                    lost.append("EXCLUSIVITY_LOST")
            except Exception:  # noqa: BLE001 - a scan that fails is no proof
                lost.append("EXCLUSIVITY_LOST")
        return lost[0] if lost else None

    enrich = en.EnrichmentPass(
        wallet_sessions,
        budgeted,
        batch_id=batch_id,
        source=en.REAL_SOURCE,
        ledger_id=budget.ledger_id,
        duration_seconds=WINDOW_SECONDS,
        stop_requested=gate,
        on_progress=on_progress,
    )
    try:
        async with (
            live.advisory_lock(budget_engine, "LEDGER"),
            live.advisory_lock(wallet_engine, "WALLET_MEMORY"),
        ):
            report = await enrich.run_items()
    finally:
        aclose = getattr(inner, "aclose", None)
        if callable(aclose):
            await aclose()
    return WindowOutcome(report.stop_reason, report.exhausted, report.summary())


# -- the command line ----------------------------------------------------------------

ROOT_ENV: Final = "SOLANA_WALLET_ENRICHMENT_ROOT"
DEFAULT_ROOT: Final = Path.home() / ".local" / "share" / "rh-solana-intelligence"
REFUSED_EXIT: Final = 3


def state_dir(environ: Mapping[str, str], series_id: str) -> Path:
    if not SERIES_PATTERN.fullmatch(series_id):
        raise SeriesRefused("SERIES_ID_INVALID")
    value = environ.get(ROOT_ENV, "").strip()
    root = Path(value) if value else DEFAULT_ROOT
    if not root.is_absolute():
        raise SeriesRefused("STATE_ROOT_NOT_ABSOLUTE")
    return root / STATE_DIR / series_id


def _print(value: Any) -> None:
    import sys

    sys.stdout.write(json.dumps(_json(value), indent=1, sort_keys=True) + "\n")


async def _preview(environ: Mapping[str, str]) -> dict[str, Any]:
    """Read only, on any wallet memory from v4 on: the selection and its cost."""
    from src.solana.wallets.persistence import (
        assert_wallet_database,
        create_engine,
        schema_version,
        wallet_url,
    )

    engine = create_engine(wallet_url(environ))
    try:
        async with engine.connect() as connection:
            await assert_wallet_database(connection)
            version = await schema_version(connection)
            if version is None or version < 4:
                raise SeriesRefused("WALLET_SCHEMA_BEFORE_TRADES")
        return {
            "wallet_schema": version,
            **await en.preview_batch(async_sessionmaker(engine, expire_on_commit=False)),
        }
    finally:
        await engine.dispose()


async def _offline(
    args: Any, sessions: async_sessionmaker[AsyncSession], environ: Mapping[str, str]
) -> dict[str, Any]:
    """The commands that touch only the wallet memory (never a provider)."""
    from src.solana.wallets import discovery as dc
    from src.solana.wallets import register
    from src.solana.wallets.sql import wallet_activity
    from src.solana.wallets.store import SourceSpec
    from src.solana.wallets.trades import SOURCE_KIND, find_journals, journal_source

    now = datetime.now(UTC)
    if args.command == "register-sync":
        return await register.sync_register(sessions, now)
    if args.command == "throughput":
        from src.solana.wallets.throughput import throughput_figures

        async with sessions() as session:
            return {
                "throughput": await register.analysis_throughput(session, now),
                **await throughput_figures(session, now),
            }
    if args.command == "replay-journals":
        root = Path(args.root) if args.root else Path(environ.get(ROOT_ENV) or DEFAULT_ROOT)
        reports = []
        for path in find_journals(root):
            source = journal_source(path)
            spec = SourceSpec(
                source_key=source.source_key,
                kind=SOURCE_KIND,
                label=source.label,
                fingerprint=source.fingerprint,
                provenance=dict(source.provenance),
            )
            report = await dc.replay(sessions, dc.journal_notifications(path), source=spec, now=now)
            reports.append({"journal": path.name, "source_key": spec.source_key, **report})
        return {"journals": len(reports), "reports": reports}
    async with sessions() as session:
        rows = (
            await session.execute(
                select(wallet_activity)
                .where(wallet_activity.c.next_need.in_(sorted(register.ADMISSIBLE_NEEDS)))
                .order_by(
                    wallet_activity.c.priority.desc(),
                    wallet_activity.c.trades.desc(),
                    wallet_activity.c.address,
                )
                .limit(max(1, min(int(args.limit), 200)))
            )
        ).all()
    return {
        "rules": register.INTAKE_RULES,
        "candidates": [
            {
                "address": row.address,
                "need": row.next_need,
                "priority": row.priority,
                "trades": row.trades,
                "mints": row.mints,
                "active_days": row.active_days,
                "bot_flags": row.bot_flags,
            }
            for row in rows
        ],
    }


def _parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m src.solana.wallets.enrichctl")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("preview", help="selection and expected cost, read only")
    prepare = commands.add_parser("prepare", help="queue the batch (no provider call)")
    prepare.add_argument(
        "--follow-up",
        action="store_true",
        help="a further batch while one is open: wallets not in any earlier batch",
    )
    prepare.add_argument("--count", type=int, default=en.SELECTED)
    commands.add_parser("preview-follow-up", help="the next batch's selection and cost, read only")
    plan = commands.add_parser("plan", help="expected cost of a batch's open items")
    plan.add_argument("--batch-id", required=True)
    budget = commands.add_parser("budget", help="what a window may take now, read only")
    budget.add_argument("--series-id", required=True)
    issue = commands.add_parser("issue", help="the operator's series approval")
    issue.add_argument("--series-id", required=True)
    issue.add_argument("--confirm-series-id", required=True)
    issue.add_argument("--batch-id", action="append", dest="batch_ids", default=[])
    issue.add_argument("--operator", required=True)
    issue.add_argument("--days", type=int, default=MAX_DAYS)
    issue.add_argument("--wallets", type=int, default=MAX_WALLETS)
    issue.add_argument("--day-credits", type=int, default=MAX_DAY_CREDITS)
    issue.add_argument("--total-credits", type=int, default=MAX_TOTAL_CREDITS)
    issue.add_argument("--day-wallets", type=int, help="continuous series: intake per UTC day")
    issue.add_argument(
        "--discovery-day-credits", type=int, help="continuous series: DISCOVERY credits a day"
    )
    issue.add_argument("--month-credits", type=int, help="operation: WALLET_INTEL a month")
    issue.add_argument("--month-wallets", type=int, help="operation: intake a month")
    issue.add_argument(
        "--discovery-month-credits", type=int, help="operation: DISCOVERY credits a month"
    )
    bind = commands.add_parser(
        "bind-code", help="operation: bind the running checkout's commit (audited event)"
    )
    bind.add_argument("--series-id", required=True)
    bind.add_argument("--confirm-series-id", required=True)
    bind.add_argument("--operator", required=True)
    revoke = commands.add_parser("revoke", help="end the series for good")
    revoke.add_argument("--series-id", required=True)
    revoke.add_argument("--confirm-series-id", required=True)
    revoke.add_argument("--operator", required=True)
    start = commands.add_parser("start", help="run the controller (detached: ops/...)")
    start.add_argument("--series-id", required=True)
    start.add_argument("--acknowledge-error", action="store_true")
    stop = commands.add_parser("stop", help="the kill switch: a STOP file")
    stop.add_argument("--series-id", required=True)
    show = commands.add_parser("status", help="controller, series and windows")
    show.add_argument("--series-id", required=True)
    commands.add_parser(
        "register-sync", help="every trader into the register and activity (no provider call)"
    )
    replay = commands.add_parser(
        "replay-journals", help="recorded stream journals through the live path (no provider call)"
    )
    replay.add_argument("--root", help="state root holding stream-paper-pilot-*/live/journal.jsonl")
    intake = commands.add_parser("intake-preview", help="the intake's ranking, read only")
    intake.add_argument("--limit", type=int, default=20)
    commands.add_parser(
        "throughput",
        help="measured pace, the v3 rules replayed on the same items, day-budget scenarios "
        "(read only)",
    )
    windows = commands.add_parser(
        "sync-windows",
        help="window figures from the ledger, day figures corrected (dry run unless --apply)",
    )
    windows.add_argument("--series-id", required=True)
    windows.add_argument("--apply", action="store_true")
    reprocess = commands.add_parser(
        "reprocess-stored",
        help="UNSUPPORTED transactions read again from stored answers (dry run unless --apply)",
    )
    reprocess.add_argument("--apply", action="store_true")
    return parser


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    """Every command; refusals print one code and exit 3."""
    import signal
    import sys
    from functools import partial

    from src.solana.live.codeversion import CodeVersionRefused, code_version
    from src.solana.providerbudget.persistence import BudgetIsolationError, LedgerUnavailable
    from src.solana.wallets import live
    from src.solana.wallets.analytics.operate import analytics_cycle
    from src.solana.wallets.observe.service import run_observation
    from src.solana.wallets.operation import run_discovery
    from src.solana.wallets.persistence import WalletIsolationError

    args = _parser().parse_args(list(argv))
    context: Any = None
    try:
        if args.command == "preview":
            _print(await _preview(environ))
            return 0
        if args.command == "stop":
            directory = private_dir(state_dir(environ, args.series_id))
            (directory / STOP_FILE).touch()
            _print({"stop_file": str(directory / STOP_FILE)})
            return 0
        if args.command in ("register-sync", "replay-journals", "intake-preview", "throughput"):
            context = await live._open(environ, ledger=False)
            _print(await _offline(args, context.wallet_sessions, environ))
            return 0
        if args.command in ("prepare", "plan", "preview-follow-up"):
            context = await live._open(environ, ledger=False)
            if args.command == "prepare":
                _print(
                    await en.prepare_batch(
                        context.wallet_sessions,
                        now=datetime.now(UTC),
                        follow_up=args.follow_up,
                        count=args.count,
                        comparison=max(1, args.count // 5),
                    )
                )
            elif args.command == "preview-follow-up":
                _print(await en.preview_batch(context.wallet_sessions, follow_up=True))
            else:
                _print(await en.cost_plan(context.wallet_sessions, UUID(args.batch_id)))
            return 0
        if args.command == "reprocess-stored":
            context = await live._open(environ, ledger=False)
            _print(
                await en.reprocess_stored(
                    context.wallet_sessions, apply=bool(args.apply), now=datetime.now(UTC)
                )
            )
            return 0
        context = await live._open(environ)
        ledger: SharedBudget = context.budget
        if args.command == "sync-windows":
            from src.solana.wallets import windowfigures

            journal = read_journal(state_dir(environ, args.series_id) / JOURNAL_FILE)
            _print(
                await windowfigures.repair(
                    ledger,
                    context.wallet_sessions,
                    series_id=args.series_id,
                    journal=journal,
                    apply=bool(args.apply),
                    now=datetime.now(UTC),
                )
            )
            return 0
        if args.command == "status":
            directory = state_dir(environ, args.series_id)
            status_path = directory / STATUS_FILE
            _print(
                {
                    "series": await approval_record(ledger, args.series_id),
                    "windows": await ledger.approvals_with_prefix(f"{args.series_id}_W"),
                    "controller": json.loads(status_path.read_text(encoding="utf-8"))
                    if status_path.exists()
                    else None,
                    "batch": await en.batch_progress(context.wallet_sessions),
                }
            )
            return 0
        if args.command == "budget":
            info = await approval_record(ledger, args.series_id)
            if info is None:
                raise SeriesRefused("SERIES_UNKNOWN")
            windows = await ledger.approvals_with_prefix(f"{args.series_id}_W")
            _print(allowance(await ledger.status(), windows, info["provenance"], datetime.now(UTC)))
            return 0
        if (
            args.command in ("issue", "revoke", "bind-code")
            and args.confirm_series_id != args.series_id
        ):
            raise SeriesRefused("SERIES_ID_NOT_CONFIRMED")
        if args.command == "revoke":
            await ledger.finish(
                args.series_id, actor=args.operator[:60], state=ApprovalState.REVOKED
            )
            _print(await approval_record(ledger, args.series_id))
            return 0
        code_sha = code_version(environ)
        if args.command == "bind-code":
            record = await approval_record(ledger, args.series_id)
            if record is None or not profile_of(args.series_id).permanent:
                raise SeriesRefused("NOT_AN_OPERATION")
            terms = dict(record["provenance"])
            # The new code must read the same policy, or it needs a new approval.
            try:
                same = expected_terms(args.series_id, terms, str(terms.get("code_sha"))) == terms
            except (ValueError, TypeError, SeriesRefused):
                same = False
            if not same:
                raise SeriesRefused("POLICY_CHANGED_NEEDS_NEW_APPROVAL")
            if record.get("bound_code") == code_sha:
                raise SeriesRefused("CODE_ALREADY_BOUND")
            await ledger.record_event(
                args.series_id, event="CODE_BOUND", actor=args.operator[:80], detail=code_sha
            )
            _print(await approval_record(ledger, args.series_id))
            return 0
        if args.command == "issue":
            if await series_in_force(ledger, other_than=args.series_id):
                raise SeriesRefused("ANOTHER_SERIES_IN_FORCE")
            batches = [UUID(item) for item in args.batch_ids]
            if profile_of(args.series_id).permanent:
                for batch in batches:
                    progress = await en.batch_progress(context.wallet_sessions, batch)
                    if progress is None or not progress["items_total"]:
                        raise SeriesRefused("BATCH_UNKNOWN")
                missing = [
                    name
                    for name in (
                        "month_credits",
                        "month_wallets",
                        "day_wallets",
                        "discovery_day_credits",
                        "discovery_month_credits",
                    )
                    if getattr(args, name) is None
                ]
                if missing:
                    raise SeriesRefused(f"OPERATION_NEEDS:{','.join(missing)}"[:60])
                await ledger.issue(
                    operation_spec(
                        args.series_id,
                        code_sha=code_sha,
                        batch_ids=batches,
                        starts_at=datetime.now(UTC),
                        issued_by=args.operator[:80],
                        day_credits=args.day_credits,
                        month_credits=args.month_credits,
                        day_wallets=args.day_wallets,
                        month_wallets=args.month_wallets,
                        discovery_day_credits=args.discovery_day_credits,
                        discovery_month_credits=args.discovery_month_credits,
                    )
                )
                _print(await approval_record(ledger, args.series_id))
                return 0
            if not batches and not profile_of(args.series_id).continuous:
                raise SeriesRefused("SERIES_BATCHES_INVALID")
            wallets_total = 0
            for batch in batches:
                progress = await en.batch_progress(context.wallet_sessions, batch)
                if progress is None or not progress["items_total"]:
                    raise SeriesRefused("BATCH_UNKNOWN")
                wallets_total += len(progress["wallets"])
            if wallets_total > args.wallets:
                raise SeriesRefused("BATCH_LARGER_THAN_SERIES")
            await ledger.issue(
                series_spec(
                    args.series_id,
                    code_sha=code_sha,
                    batch_ids=batches,
                    starts_at=datetime.now(UTC),
                    days=args.days,
                    issued_by=args.operator[:80],
                    wallets=args.wallets,
                    day_credits=args.day_credits,
                    total_credits=args.total_credits,
                    day_wallets=args.day_wallets,
                    discovery_day_credits=args.discovery_day_credits,
                )
            )
            _print(await approval_record(ledger, args.series_id))
            return 0
        # start
        directory = state_dir(environ, args.series_id)
        key_file = live._key_file(environ)
        if other_controllers(directory):
            raise SeriesRefused("ANOTHER_CONTROLLER_RUNNING")
        if await series_in_force(ledger, other_than=args.series_id):
            raise SeriesRefused("ANOTHER_SERIES_IN_FORCE")
        permanent = profile_of(args.series_id).permanent
        with single_controller(directory):
            abandoned = start_check(
                directory, acknowledge_error=args.acknowledge_error, resume_crashed=permanent
            )
            if abandoned is not None:
                append_journal(
                    directory / JOURNAL_FILE,
                    {
                        "event": "WINDOW_ENDED",
                        "at": datetime.now(UTC),
                        "window_id": abandoned,
                        "stop_reason": "CONTROLLER_RESTARTED_ACKNOWLEDGED"
                        if args.acknowledge_error
                        else "CONTROLLER_RESTARTED_AFTER_CRASH",
                    },
                )
            sessions = ledger.sessions
            ledger_id = ledger.ledger_id
            controller = Controller(
                series_id=args.series_id,
                code_sha=code_sha,
                budget_factory=lambda: SharedBudget(sessions, ledger_id=ledger_id),
                wallet_sessions=context.wallet_sessions,
                directory=directory,
                executor=partial(
                    real_window,
                    budget_engine=context.budget_engine,
                    wallet_engine=context.wallet_engine,
                    wallet_sessions=context.wallet_sessions,
                    key_file=key_file,
                ),
                exclusive=lambda: bool(live.exclusivity(key_file)["exclusive"]),
                discovery=partial(run_discovery, key_file=key_file)
                if profile_of(args.series_id).continuous
                else None,
                analytics=partial(analytics_cycle, budget_sessions=sessions)
                if profile_of(args.series_id).continuous
                else None,
                observation=partial(run_observation, key_file=key_file)
                if profile_of(args.series_id).continuous
                else None,
            )
            loop = asyncio.get_running_loop()

            def request_stop() -> None:
                controller.stop_flag = True

            for number in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    loop.add_signal_handler(number, request_stop)
            return await controller.run()
    except (
        SeriesRefused,
        BudgetRefused,
        LedgerUnavailable,
        BudgetIsolationError,
        WalletIsolationError,
        CodeVersionRefused,
        live.Refused,
        en.EnrichmentRefused,
    ) as error:
        code = getattr(error, "code", None) or str(error)
        sys.stderr.write(f"REFUSED: {code}\n")
        return REFUSED_EXIT
    finally:
        if context is not None:
            await live._close(context)


def main() -> None:
    import sys

    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


__all__ = [
    "BUDGET_PAUSE",
    "COOLDOWN_SECONDS",
    "MAX_DAY_CREDITS",
    "MAX_TOTAL_CREDITS",
    "OPEN_SERIES",
    "ORDER",
    "RECOVERY_BACKOFF_SECONDS",
    "SERIES_SCOPE",
    "STATES",
    "WINDOW_SCOPE",
    "ClockReading",
    "ClockUnavailable",
    "Controller",
    "SeriesRefused",
    "WindowOutcome",
    "allowance",
    "check_series",
    "fair_pick",
    "operation_spec",
    "operation_terms",
    "transient_fault",
    "main",
    "real_window",
    "run",
    "series_spec",
    "series_terms",
    "single_controller",
    "start_check",
    "window_spec",
]
