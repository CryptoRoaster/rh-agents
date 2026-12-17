"""The evidence-depth collection: a bounded number of launches, followed closely.

Plan `evidence-depth-collection-v1` (`src.solana.evidence.collection`), made
executable inside the combined observer (`src.solana.live.combined`). Every
provider request goes through the observer's own `RpcClient`, so every
transport guard holds for it exactly as for the baseline enrichment: the run
ledger reserves credits before each attempt (retries included), the method
allow-list, ≤ N attempts per rolling second, ≤ 2 concurrent requests, the
credit rate window, the provider window (no request after it) and the run
budget. Nothing here sends anything on its own.

**Selection** (`paced-first-come-v1`): launches first detected in this run,
during the discovery window, in detection order; at most `max_followed`, and
never more than `burst + ceil(max_followed × elapsed / discovery)` so far, so
the followed set spreads over the whole discovery window instead of filling in
its first minutes. No score, price or quality decides: the set is not chosen
for outcomes. A launch not taken is counted, never followed later.

**Tasks per followed launch** (priority from `planner.NEED_PRIORITY`, then
deadline):

- `EARLY_OBSERVATION` (+5 s): mint and curve, decoded and applied as the
  baseline does (creator, supply, reserves).
- `HOLDER_CAPTURE` at 20/60/180/420/900 s: the largest token accounts and
  their owners; owners and amounts are kept with the holder facts.
- `TRADE_ACTIVITY` at 60/180/420/900/1800 s: one signature page of the curve
  since the last window (`until`), then at most `max_transactions`
  `getTransaction` reads, paced by the budget; pump.fun `TradeEvent`s decoded
  from them are stored as MEASURED trade observations with their receipt
  time. A window is complete only when the page was not full and every
  successful signature was fetched and decoded; otherwise its counts are lower
  bounds (`GAP_SAMPLED`, `GAP_PAGE_TRUNCATED`). A later window whose curve
  reserves did not change since the previous one is skipped without a
  request (`SKIPPED_NO_CHANGE`): its trades stay UNKNOWN, never zero.
- `WALLET_DEEPENING`: the creator's signature history (one page); only a
  page that is not full is a complete history, and only then is its oldest
  transaction read for the first funding (decoded SOL transfer into the
  wallet). A funder found is expanded the same way, up to depth 2
  (`creators.HARD_MAX_DEPTH`). A truncated history stops the expansion
  (`HISTORY_TRUNCATED`); nothing is inferred past it.
- the curve of every followed launch is read in one batch every
  `curve_seconds` (`DEPTH_CURVE` snapshots): the price and reserve path.

**Budget pacing.** Before a task runs, its worst-case reservation must fit in
what the run budget still has after a fixed reserve and after the minimum
every already planned task (and every launch still to be followed) needs; a
trade window gets only its share of the rest. A task that cannot fit is
recorded `NOT_RUN_BUDGET`; one the rate window cannot admit before its
deadline `NOT_RUN_RATE`. The queue holds at most `max_queue` tasks; beyond
that the least urgent are shed (`SHED_BACKPRESSURE`). Every task — run or not
— is a row in `solana_depth_tasks`, so coverage is traceable.

Kept apart everywhere: provider claims (PumpPortal, `solana_provider_claims`),
MEASURED trade observations and funding edges (decoded here from confirmed
transactions), and DERIVED window metrics (`solana_trade_windows`).

**depth-runner-v3** (PILOT03, `DepthConfig.late_plan`): the ladder promotes a
launch minutes after its detection, so PILOT02's plan (built for first-come
selection at detection) asked for windows that had passed before the launch
was chosen: all 30 `EARLY_OBSERVATION` tasks (due +5 s, deadline +35 s) were
planned for launches selected on average 330 s after detection and missed.
v3 plans only what can still be read:

- a task whose deadline lies before the selection is recorded `WINDOW_CLOSED`
  (`WINDOW_PASSED_BEFORE_SELECTION`), never run late and never counted as
  missed by the scheduler or as captured;
- a **catch-up trade window** at the selection reads the curve's signatures
  since its creation (one page) and decodes the oldest of them first, so the
  early trades are captured (MEASURED, known at their receipt); a holder
  capture whose offset passed becomes one capture at the selection;
- the budget is the run's paced budget (`src.solana.live.pacing`): each
  planned task reserves its minimum cost at its due time, released when it
  ends; nothing is reserved for launches not followed yet, and no fixed
  baseline share is kept apart. A task the budget cannot admit yet waits
  until its deadline (the pace accrues) and only then is `NOT_RUN_BUDGET`;
- wallet deepening reserves nothing: it runs only on headroom left over;
- the curves of followed launches are read in the pass's own batched read
  (`curve_in_pass`), and a trade window reuses a curve read at most
  `window_curve_max_age_seconds` old instead of a read of its own.

Nothing here trades, signs, scores for a decision or calls a model.
"""

import asyncio
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.accounts import AccountLayoutError, decode_token_account
from src.solana.address import Base58Error, b58decode, b58encode
from src.solana.discovery.sql import _record, account_snapshots, launches
from src.solana.discovery.store import LaunchRecord
from src.solana.evidence import creators, holders, planner, schema_v4, tradeflow
from src.solana.layouts import (
    PUMP_TRADE,
    LayoutError,
    anchor_event_discriminator,
    decode_struct,
    known_event_name,
)
from src.solana.live.costs import HELIUS_RESERVED_CREDITS, MAX_MULTIPLE_ACCOUNTS
from src.solana.live.enrichment import (
    READ_COMMITMENT,
    Enricher,
    _account_bytes,
    _context_slot,
    _values,
    holder_facts,
)
from src.solana.live.ladder import LADDER_RULE
from src.solana.live.pacing import PacedBudget
from src.solana.live.rpc import ProviderWindowClosed, RpcClient, RpcError
from src.solana.programs import PUMP_FUN_PROGRAM
from src.solana.transactions import PayloadError, extract_events, from_get_transaction
from src.solana.wallets.decoder import DecodeError, wallet_edges
from src.solana.wallets.decoder import decode as decode_wallet_transaction

RUNNER_VERSION: Final = "depth-runner-v1"
# LIVE05 (`RH_SOLANA_LIVE_OBSERVATION_05`): the same runner with a curve read
# before every trade window, decoded event details, and mayhem launches
# followed on purpose (`DepthConfig.v2`).
RUNNER_VERSION_V2: Final = "depth-runner-v2"
# PILOT03: plans only what is still reachable at a late (ladder) selection.
RUNNER_VERSION_V3: Final = "depth-runner-v3"
# PILOT04 (prepared, not approved): v3 with the market-first trade selection.
RUNNER_VERSION_V4: Final = "depth-runner-v4"
# PILOT05 (prepared, not approved; RH-TRADE-WINDOW-COMPLETENESS-01): few
# launches, read contiguously and completely or not at all (see
# `DepthCollector._trades_contiguous`).
RUNNER_VERSION_V5: Final = "depth-runner-v5"
# Which signatures of a window's page are fetched when the budget does not
# cover all of them (`DepthConfig.trade_selection`):
# - oldest-first-v1 (v1–v3): a catch-up window the oldest, a later window an
#   even spread. PILOT03: the oldest signature of a catch-up page is the
#   curve's creation, so 8 of its 9 decoded trades were the creator's first
#   buy, which the NEW_TOKEN claim already states (PROVIDER_STATED).
# - market-first-v1 (v4): the creation is fetched only when every signature
#   of the page is; otherwise the budget goes to market transactions, spread
#   evenly over the page with the newest always included (one transaction:
#   the newest). Nothing is fetched beyond the window's budget.
TRADE_SELECTION_OLDEST_FIRST: Final = "oldest-first-v1"
TRADE_SELECTION_MARKET_FIRST: Final = "market-first-v1"
# - contiguous-complete-v1 (v5): nothing is sampled. The successful signatures
#   of a followed curve are read in chain order, from where the proven coverage
#   ends, as far as the budget allows; the part read is complete up to a slot
#   boundary and the rest stays a BACKLOG that the next window reads first,
#   without asking for the page again. A launch whose backlog could never be
#   read within its bound (a full page, or more signatures than
#   `focus_backlog_transactions`), or whose chain has a hole (a refused,
#   missing or undecodable transaction), is no longer read for trades
#   (`FOCUS_DROPPED_*`): its slot goes back to the ladder.
TRADE_SELECTION_CONTIGUOUS: Final = "contiguous-complete-v1"
TRADE_SELECTIONS: Final = frozenset(
    {TRADE_SELECTION_OLDEST_FIRST, TRADE_SELECTION_MARKET_FIRST, TRADE_SELECTION_CONTIGUOUS}
)
# v5: a page that is not full lists every signature confirmed when it was
# asked, except one confirmed only in the last moments before it (ASSUMPTION:
# within this margin of the request). A fully read page therefore proves the
# chain up to the request minus this margin, or up to (excluding) the newest
# listed signature's block second, whichever is later. A later page that lists
# a signature older than a proven end is counted (`late_confirmed`) and its
# window starts that early again, so nothing listed is ever skipped.
CONFIRMATION_MARGIN: Final = timedelta(seconds=10)
# v5: why a launch is no longer read for trades (kept in the report and the
# window that decided it).
FOCUS_DROPPED_PAGE_TRUNCATED: Final = "FOCUS_DROPPED_PAGE_TRUNCATED"
FOCUS_DROPPED_BACKLOG: Final = "FOCUS_DROPPED_BACKLOG_EXCEEDS_BOUND"
FOCUS_DROPPED_HOLE: Final = "FOCUS_DROPPED_CHAIN_HOLE"
# The gap reason of the part of a window that is listed but not read yet.
GAP_BACKLOG: Final = "BACKLOG"
# Decoder notes that make a read transaction a hole in v5's chain (a failed
# transaction or one without a trade of this mint is read, not a hole).
CHAIN_HOLE_NOTES: Final = ("UNSUPPORTED_VERSION_IN_ANSWER", "TRANSACTION_MALFORMED", "DECODE_ERROR")
# The transaction versions the trade decoder reads: what a request with
# `maxSupportedTransactionVersion: 0` can return. A newer one is refused by the
# provider (-32015) and labelled with the version it names (`REFUSED_VERSION_n`,
# or `REFUSED_VERSION_UNKNOWN` when the answer does not say); an answer that
# carries any other version is never decoded (`UNSUPPORTED_VERSION_IN_ANSWER`).
DECODABLE_TRANSACTION_VERSIONS: Final = ("legacy", 0)
# Version 1 (SIMD-0385, on mainnet since epoch 1035) is VERIFIED for this
# decoder by RH_SOLANA_VERSION_PROBE_01 (RH-TRANSACTION-VERSION-RECOVERY-01):
# the node named version 1 in the -32015 PILOT03 met, and a real version-1
# pump.fun trade read at `maxSupportedTransactionVersion: 1` decoded to exactly
# the TradeEvent its program log recorded. In `json` a version-1 message keeps
# `accountKeys`, `header`, `instructions` and the meta's inner instructions and
# logs; it has no `addressTableLookups` (version 1 has no lookup tables) and
# its `meta.loadedAddresses` are empty. An answer claiming version 1 that does
# not have that shape is not decoded. Only a runner that asks for version 1
# (`DepthConfig.max_transaction_version`, depth-runner-v4) reads it; version 2
# or later stays refused and PARTIAL.
VERIFIED_TRANSACTION_VERSIONS: Final = ("legacy", 0, 1)
MAX_TRANSACTION_VERSIONS: Final = frozenset({0, 1})
# What one trade window observed (`metrics.observation`), kept apart:
# COMPLETE: every successful signature of a page that was not full was fetched
# and decoded; COMPLETE_NO_ACTIVITY: the same, with no successful signature
# (verified inactivity); PARTIAL: sampled, truncated, version or decode gaps
# (counts are lower bounds); NET_ZERO_NOT_READ: the curve's reserves did not
# change, the page was not read (net flow zero, the trade count UNKNOWN). A
# window that was not run leaves no window row: its time is UNCOVERED
# (missing), never inactive.
OBSERVATION_COMPLETE: Final = "COMPLETE"
OBSERVATION_NO_ACTIVITY: Final = "COMPLETE_NO_ACTIVITY"
OBSERVATION_PARTIAL: Final = "PARTIAL"
OBSERVATION_NET_ZERO: Final = "NET_ZERO_NOT_READ"
CATCH_UP: Final = "CATCH_UP"
SELECTION_RULE: Final = "paced-first-come-v1"
# The continuous pilot's discovery window may run 90 minutes (two hours with
# its follow-ups and shutdown); every other bound stays.
PILOT_MAX_DISCOVERY_SECONDS: Final = 5_400
# A launch whose decoded curve read says `is_mayhem_mode` (the field present),
# detected in the discovery window and at most `mayhem_max_age_seconds` ago,
# not followed yet: followed on purpose, at most `max_mayhem_targeted` of them.
# The mode is fixed at creation (pump.fun docs): no outcome decides.
MAYHEM_SELECTION_RULE: Final = "mayhem-targeted-v1"
# pump.fun's event for a mayhem curve's virtual parameters (IDL name); its body
# is kept raw (bounded) because the pinned layouts do not decode it.
MAYHEM_PARAMS_EVENT: Final = "UpdateMayhemVirtualParamsEvent"
MAX_RAW_EVENT_BYTES: Final = 512
# Window details kept per trade window at most (events, other pump.fun events).
MAX_EVENT_DETAILS: Final = 40
TRADE_SOURCE: Final = "HELIUS_GET_TRANSACTION"
# JSON-RPC -32015 to getTransaction: the transaction exists in a version newer
# than the declared `maxSupportedTransactionVersion` (as `RpcClient` codes it).
UNSUPPORTED_VERSION_CODE: Final = "RPC_-32015"
TRADE_DISCRIMINATOR: Final = anchor_event_discriminator("TradeEvent")
# The documented prefix of pump.fun's TradeEvent (mint, sol_amount,
# token_amount, is_buy, user, timestamp, virtual_sol_reserves,
# virtual_token_reserves): used only when the full pinned layout does not
# match the body, and counted as such (`PREFIX_DECODED`).
TRADE_PREFIX_BYTES: Final = 32 + 8 + 8 + 1 + 32 + 8 + 8 + 8
DEFAULT_QUOTE: Final = "11111111111111111111111111111111"
EARLY_DELAY: Final = timedelta(seconds=5)
EARLY_USEFUL: Final = timedelta(seconds=30)
HOLDER_USEFUL: Final = timedelta(seconds=45)
TRADE_USEFUL: Final = timedelta(seconds=120)
# A task due at (or just before) the end of a launch's follow-up starts this
# much earlier, so a tick that comes a moment late still finds it in time
# (LIVE04: every 1 800 s trade window was planned due = deadline and missed).
FINAL_START_SLACK: Final = timedelta(seconds=30)
# Calls a task makes at most (its worst-case reservation, with `max_transactions`).
WALLET_CALLS: Final = {"getSignaturesForAddress": 1, "getTransaction": 2}


# v3 plan entries: (need, due, useful, offset, label) and (need, offset, reason).
PlannedTask = tuple[planner.Need, datetime, timedelta, int | None, str | None]
DroppedTask = tuple[planner.Need, int | None, str]


class DepthRefused(ValueError):
    """A depth configuration outside the plan's hard limits."""


@dataclass(frozen=True)
class DepthConfig:
    max_followed: int = 60
    discovery_seconds: float = 2_700.0
    follow_seconds: float = 1_800.0
    holder_offsets: tuple[int, ...] = holders.EARLY_SCHEDULE
    trade_offsets: tuple[int, ...] = (60, 180, 420, 900, 1_800)
    curve_seconds: float = 30.0
    max_transactions: int = 10
    max_queue: int = 400
    signature_page: int = 1_000
    creator_depth: int = creators.HARD_MAX_DEPTH
    funding_transactions: int = 2
    burst: int = 5
    tick_seconds: float = 2.0
    # Never planned by the depth collection: the baseline enrichment's share.
    reserve_credits: int = 800
    reserve_requests: int = 150
    # Requests one tick may start at most (the loop yields between ticks).
    requests_per_tick: int = 40
    # depth-runner-v2 (LIVE05); the defaults keep v1 exactly as LIVE04 ran.
    max_mayhem_targeted: int = 0
    mayhem_max_age_seconds: float = 120.0
    window_curve_reads: bool = False
    event_details: bool = False
    creator_due_seconds: float = 60.0
    # The continuous pilot: launches are chosen by its ladder
    # (`src.solana.live.ladder`, rule `frugal-ladder-v1`), not first come.
    selection: str = SELECTION_RULE
    # depth-runner-v3 (PILOT03); the defaults keep v1/v2 exactly as they ran.
    late_plan: bool = False
    catch_up_min_gap_seconds: float = 60.0
    reserve_transactions: int = 1
    curve_in_pass: bool = False
    window_curve_max_age_seconds: float = 0.0
    # Credits of headroom a depth task leaves free for the baseline reads.
    task_floor_credits: int = 0
    # depth-runner-v4 (PILOT04, prepared): the trade selection rule; the
    # default keeps v1–v3 exactly as they ran.
    trade_selection: str = TRADE_SELECTION_OLDEST_FIRST
    # depth-runner-v4: the highest transaction version asked for and decoded
    # (`maxSupportedTransactionVersion`); 0 keeps v1–v3 exactly as they ran.
    max_transaction_version: int = 0
    # depth-runner-v5 (contiguous-complete-v1): after the catch-up, one trade
    # window every `window_cadence_seconds` until the follow-up ends (each
    # planned when the previous one ended, so only the next one is reserved);
    # a launch is read for trades only while its unread backlog stays within
    # `focus_backlog_transactions`.
    window_cadence_seconds: float = 0.0
    focus_backlog_transactions: int = 0

    def __post_init__(self) -> None:
        if self.selection not in {SELECTION_RULE, LADDER_RULE}:
            raise DepthRefused(f"unknown selection rule {self.selection}")
        ladder = self.selection == LADDER_RULE
        if not 0 < self.max_followed <= 60:
            raise DepthRefused("at most 60 followed launches")
        if not 0 < self.max_transactions <= 10:
            raise DepthRefused("at most 10 transactions per trade window")
        if not 0 < self.max_queue <= 400:
            raise DepthRefused("a queue of at most 400 tasks")
        if not 0 <= self.creator_depth <= creators.HARD_MAX_DEPTH:
            raise DepthRefused("creator expansion is at most depth 2")
        discovery_limit = PILOT_MAX_DISCOVERY_SECONDS if ladder else 2_700
        if not 0 < self.follow_seconds <= 1_800 or not 0 < self.discovery_seconds <= (
            discovery_limit
        ):
            raise DepthRefused(
                "discovery ≤ 90 min with the ladder (else 45 min), follow-up ≤ 30 min per launch"
            )
        if ladder and self.max_mayhem_targeted:
            raise DepthRefused("the ladder chooses every follow: no mayhem slots apart")
        if any(
            offset > self.follow_seconds for offset in (*self.holder_offsets, *self.trade_offsets)
        ):
            raise DepthRefused("every read lies within the follow-up of its launch")
        if not 0 < self.signature_page <= 1_000 or not 0 < self.funding_transactions <= 3:
            raise DepthRefused("signature page ≤ 1000, funding reads ≤ 3")
        if not 0 <= self.max_mayhem_targeted <= min(10, self.max_followed):
            raise DepthRefused("at most 10 mayhem launches followed on purpose, within the total")
        if not 0 < self.mayhem_max_age_seconds <= 300:
            raise DepthRefused("a mayhem launch is taken at most 300 s after its detection")
        if not 0 < self.creator_due_seconds <= self.follow_seconds:
            raise DepthRefused("the creator read lies within the follow-up of its launch")
        if self.late_plan and not ladder:
            raise DepthRefused("the late plan follows the ladder's promotions")
        if not 0 <= self.reserve_transactions <= self.max_transactions:
            raise DepthRefused("a window reserves at most its transaction bound")
        if not 0 < self.catch_up_min_gap_seconds <= 600:
            raise DepthRefused("a catch-up gap within 10 minutes")
        if not 0 <= self.window_curve_max_age_seconds <= 60 or self.task_floor_credits < 0:
            raise DepthRefused("a reused window curve is at most 60 s old; floor not negative")
        if (self.curve_in_pass or self.window_curve_max_age_seconds) and not self.late_plan:
            raise DepthRefused("pass curve reads and reused window curves belong to the late plan")
        if self.trade_selection not in TRADE_SELECTIONS:
            raise DepthRefused(f"unknown trade selection {self.trade_selection}")
        if (self.market_first or self.contiguous) and not self.late_plan:
            raise DepthRefused("the market-first selection belongs to the late plan")
        if (
            isinstance(self.max_transaction_version, bool)
            or self.max_transaction_version not in MAX_TRANSACTION_VERSIONS
        ):
            raise DepthRefused("transaction versions 0 or 1 only (verified decoders)")
        if self.max_transaction_version and not (self.market_first or self.contiguous):
            raise DepthRefused("version-1 transactions belong to depth-runner-v4")
        if self.contiguous:
            if self.trade_offsets:
                raise DepthRefused("v5 windows follow their cadence, not fixed offsets")
            if not 30 <= self.window_cadence_seconds <= 600:
                raise DepthRefused("a v5 window cadence within 30 s and 10 minutes")
            if not 0 < self.focus_backlog_transactions <= 100:
                raise DepthRefused("a v5 backlog bound of 1 to 100 transactions")
        elif self.window_cadence_seconds or self.focus_backlog_transactions:
            raise DepthRefused("a window cadence and a backlog bound belong to depth-runner-v5")

    @property
    def v2(self) -> bool:
        return (
            self.max_mayhem_targeted > 0
            or self.window_curve_reads
            or self.event_details
            or self.creator_due_seconds != 60.0
        )

    @property
    def market_first(self) -> bool:
        return self.trade_selection == TRADE_SELECTION_MARKET_FIRST

    @property
    def contiguous(self) -> bool:
        return self.trade_selection == TRADE_SELECTION_CONTIGUOUS

    @property
    def runner(self) -> str:
        if self.contiguous:
            return RUNNER_VERSION_V5
        if self.market_first:
            return RUNNER_VERSION_V4
        if self.late_plan:
            return RUNNER_VERSION_V3
        return RUNNER_VERSION_V2 if self.v2 else RUNNER_VERSION

    def document(self) -> dict[str, Any]:
        v2 = (
            {
                "max_mayhem_targeted": self.max_mayhem_targeted,
                "mayhem_selection_rule": MAYHEM_SELECTION_RULE,
                "mayhem_max_age_seconds": self.mayhem_max_age_seconds,
                "window_curve_reads": self.window_curve_reads,
                "event_details": self.event_details,
                "creator_due_seconds": self.creator_due_seconds,
            }
            if self.v2
            else {}
        )
        v3 = (
            {
                "late_plan": True,
                "catch_up_min_gap_seconds": self.catch_up_min_gap_seconds,
                "reserve_transactions": self.reserve_transactions,
                "curve_in_pass": self.curve_in_pass,
                "window_curve_max_age_seconds": self.window_curve_max_age_seconds,
                "task_floor_credits": self.task_floor_credits,
            }
            if self.late_plan
            else {}
        )
        # Only a v4 document names its selection: v1–v3 digests stay as pinned.
        v4 = (
            {
                "trade_selection": self.trade_selection,
                "max_transaction_version": self.max_transaction_version,
            }
            if self.market_first or self.contiguous
            else {}
        )
        # Only a v5 document names its cadence and bound: v1–v4 digests stay as pinned.
        v5 = (
            {
                "window_cadence_seconds": self.window_cadence_seconds,
                "focus_backlog_transactions": self.focus_backlog_transactions,
                "confirmation_margin_seconds": CONFIRMATION_MARGIN.total_seconds(),
            }
            if self.contiguous
            else {}
        )
        return (
            v2
            | v3
            | v4
            | v5
            | {
                "runner": self.runner,
                "selection_rule": self.selection,
                "max_followed": self.max_followed,
                "discovery_seconds": self.discovery_seconds,
                "follow_seconds": self.follow_seconds,
                "holder_offsets": list(self.holder_offsets),
                "trade_offsets": list(self.trade_offsets),
                "curve_seconds": self.curve_seconds,
                "max_transactions": self.max_transactions,
                "max_queue": self.max_queue,
                "signature_page": self.signature_page,
                "creator_depth": self.creator_depth,
                "funding_transactions": self.funding_transactions,
                "reserve_credits": self.reserve_credits,
                "reserve_requests": self.reserve_requests,
            }
        )


def reserved_cost(calls: dict[str, int]) -> int:
    return sum(HELIUS_RESERVED_CREDITS[method] * count for method, count in calls.items())


@dataclass
class DepthTask:
    id: UUID
    launch_id: UUID
    need: planner.Need
    due_at: datetime
    deadline: datetime
    subject: str | None = None
    depth: int | None = None
    offset: int | None = None
    label: str | None = None

    @property
    def priority(self) -> tuple[int, datetime, datetime, str]:
        return (planner.NEED_PRIORITY[self.need], self.deadline, self.due_at, str(self.id))

    def worst_case(self, config: DepthConfig) -> dict[str, int]:
        if self.need == "EARLY_OBSERVATION":
            return {"getMultipleAccounts": 1}
        if self.need == "HOLDER_CAPTURE":
            return {"getTokenLargestAccounts": 1, "getMultipleAccounts": 1}
        if self.need == "TRADE_ACTIVITY":
            calls = {"getSignaturesForAddress": 1, "getTransaction": config.max_transactions}
            if config.window_curve_reads:
                calls["getMultipleAccounts"] = 1
            return calls
        if self.need == "WALLET_DEEPENING":
            return {
                "getSignaturesForAddress": 1,
                "getTransaction": config.funding_transactions,
            }
        return {"getMultipleAccounts": 1}

    def minimum(self, config: "DepthConfig | None" = None) -> dict[str, int]:
        """What the task needs to run at all (a trade window: its signature page,
        and with v2 the curve read before it)."""
        if self.need == "TRADE_ACTIVITY":
            if config is not None and config.window_curve_reads:
                return {"getSignaturesForAddress": 1, "getMultipleAccounts": 1}
            return {"getSignaturesForAddress": 1}
        if self.need == "WALLET_DEEPENING":
            return dict(WALLET_CALLS)
        return self.worst_case(DepthConfig())

    def reservation(self, config: DepthConfig) -> dict[str, int]:
        """v3: what the task reserves at its due time (a window: its page, its
        own curve read unless reused, and `reserve_transactions`); wallet
        deepening reserves nothing and runs on headroom left over."""
        if self.need == "WALLET_DEEPENING":
            return {}
        if self.need == "TRADE_ACTIVITY":
            calls = {"getSignaturesForAddress": 1}
            if config.window_curve_reads and not config.window_curve_max_age_seconds:
                calls["getMultipleAccounts"] = 1
            if config.reserve_transactions:
                calls["getTransaction"] = config.reserve_transactions
            return calls
        return self.minimum(config)


@dataclass
class Followed:
    launch_id: UUID
    rank: int
    mint: str
    curve: str
    detected_at: datetime
    follow_until: datetime
    creator: str | None = None
    creator_planned: bool = False
    newest_signature: str | None = None
    fetched: set[str] = field(default_factory=set)
    last_trade_end: datetime | None = None
    reserves_at_last_trade: tuple[int, int] | None = None
    rule: str = SELECTION_RULE
    # v5: signatures listed but not read yet (chain order), where the proven
    # contiguous coverage ends, and why the launch is no longer read for trades.
    backlog: list["SignatureInfo"] = field(default_factory=list)
    covered_to: datetime | None = None
    focus: str | None = None
    # v5: what the page that listed the backlog proves once all of it is read.
    backlog_bound: datetime | None = None


@dataclass
class DepthReport:
    seen: int = 0
    followed: int = 0
    not_followed: Counter[str] = field(default_factory=Counter)
    tasks: dict[str, Counter[str]] = field(default_factory=dict)
    requests: Counter[str] = field(default_factory=Counter)
    reserved_credits: int = 0
    trades_stored: int = 0
    trade_decode: Counter[str] = field(default_factory=Counter)
    windows: Counter[str] = field(default_factory=Counter)
    holder_reads: int = 0
    curve_batches: int = 0
    window_curve_reads: Counter[str] = field(default_factory=Counter)
    mayhem_targeted: int = 0
    runner: str = RUNNER_VERSION
    funding: Counter[str] = field(default_factory=Counter)
    shed: int = 0
    errors: Counter[str] = field(default_factory=Counter)
    last_tick_at: str | None = None

    def mark(self, need: str, state: str) -> None:
        self.tasks.setdefault(need, Counter())[state] += 1

    # depth-runner-v3: tasks waiting for the paced budget (counted once each).
    budget_waits: int = 0
    # depth-runner-v4: decoded trades by curve variant and kind (creator's
    # first buy, other creator trades, market buys and sells), and windows by
    # what they observed (`OBSERVATION_*`).
    trade_mix: Counter[str] = field(default_factory=Counter)
    observations: Counter[str] = field(default_factory=Counter)
    # depth-runner-v5: launches by focus outcome, backlog transactions read
    # without a new page, signatures listed later than a proven end.
    focus: Counter[str] = field(default_factory=Counter)
    backlog_reads: int = 0
    late_confirmed: int = 0

    def as_dict(self) -> dict[str, Any]:
        return (
            {
                "runner": self.runner,
                "seen": self.seen,
                "followed": self.followed,
                "not_followed": dict(sorted(self.not_followed.items())),
                "tasks": {need: dict(sorted(c.items())) for need, c in sorted(self.tasks.items())},
                "requests": dict(sorted(self.requests.items())),
                "reserved_credits": self.reserved_credits,
                "trades_stored": self.trades_stored,
                "trade_decode": dict(sorted(self.trade_decode.items())),
                "windows": dict(sorted(self.windows.items())),
                "holder_reads": self.holder_reads,
                "curve_batches": self.curve_batches,
                "funding": dict(sorted(self.funding.items())),
                "shed": self.shed,
                "errors": dict(sorted(self.errors.items())),
                "last_tick_at": self.last_tick_at,
            }
            | (
                # depth-runner-v2 only: a v1 report keeps its earlier keys exactly
                {
                    "window_curve_reads": dict(sorted(self.window_curve_reads.items())),
                    "mayhem_targeted": self.mayhem_targeted,
                }
                if self.runner in (RUNNER_VERSION_V2, RUNNER_VERSION_V3)
                else {}
            )
            | (
                {"budget_waits": self.budget_waits}
                if self.runner in (RUNNER_VERSION_V3, RUNNER_VERSION_V4, RUNNER_VERSION_V5)
                else {}
            )
            | (
                {
                    "trade_mix": dict(sorted(self.trade_mix.items())),
                    "observations": dict(sorted(self.observations.items())),
                }
                if self.runner in (RUNNER_VERSION_V4, RUNNER_VERSION_V5)
                else {}
            )
            | (
                {
                    "focus": dict(sorted(self.focus.items())),
                    "backlog_reads": self.backlog_reads,
                    "late_confirmed": self.late_confirmed,
                }
                if self.runner == RUNNER_VERSION_V5
                else {}
            )
        )


# -- decoding (pure) ------------------------------------------------------------


@dataclass(frozen=True)
class SignatureInfo:
    signature: str
    slot: int
    failed: bool
    block_time: datetime | None


def signature_page(answer: Any, *, limit: int) -> list[SignatureInfo]:
    """A `getSignaturesForAddress` answer, newest first; ValueError when malformed."""
    if not isinstance(answer, list) or len(answer) > limit:
        raise ValueError("signature page is not a bounded list")
    out = []
    for item in answer:
        if not isinstance(item, dict):
            raise ValueError("signature entry is not an object")
        signature, slot = item.get("signature"), item.get("slot")
        if not isinstance(signature, str) or not 64 <= len(signature) <= 88:
            raise ValueError("signature entry without a signature")
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            raise ValueError("signature entry without a slot")
        when = item.get("blockTime")
        block_time = (
            datetime.fromtimestamp(when, UTC)
            if isinstance(when, int) and not isinstance(when, bool) and 0 < when < 2**32
            else None
        )
        out.append(SignatureInfo(signature, slot, item.get("err") is not None, block_time))
    return out


def spread(
    items: Sequence[SignatureInfo], count: int, *, oldest_first: bool
) -> list[SignatureInfo]:
    """`count` signatures of a newest-first page: the oldest ones, or spread evenly."""
    chronological = list(reversed(items))
    if count <= 0 or not chronological:
        return []
    if count >= len(chronological):
        return chronological
    if oldest_first:
        return chronological[:count]
    if count == 1:
        return [chronological[-1]]
    last = len(chronological) - 1
    picks = sorted({round(index * last / (count - 1)) for index in range(count)})
    return [chronological[index] for index in picks]


def choose_signatures(
    items: Sequence[SignatureInfo],
    count: int,
    *,
    rule: str,
    catch_up: bool,
    creation: str | None,
) -> tuple[list[SignatureInfo], bool]:
    """The signatures of a newest-first page to fetch, in chain order, and whether
    the curve's creation was in the page but left out (market-first only)."""
    if rule == TRADE_SELECTION_OLDEST_FIRST:
        return spread(items, count, oldest_first=catch_up), False
    if rule != TRADE_SELECTION_MARKET_FIRST:
        raise ValueError(f"unknown trade selection {rule}")
    if count <= 0 or not items:
        return [], False
    if count >= len(items):
        return list(reversed(items)), False  # everything: the window can be complete
    market = [entry for entry in items if entry.signature != creation]
    return spread(market, count, oldest_first=False), len(market) < len(items)


def merge_backlog(
    backlog: Sequence[SignatureInfo], page: Sequence[SignatureInfo], read: set[str]
) -> tuple[list[SignatureInfo], int]:
    """v5: a backlog (chain order) extended by a newest-first page's successful
    signatures that are neither read nor listed yet; and how many signatures
    the page listed twice (already read or already in the backlog)."""
    listed = {entry.signature for entry in backlog}
    out = list(backlog)
    repeated = 0
    for entry in reversed(page):
        if entry.failed:
            continue
        if entry.signature in read or entry.signature in listed:
            repeated += 1
            continue
        listed.add(entry.signature)
        out.append(entry)
    out.sort(key=lambda entry: entry.slot)  # stable: the page's order within a slot
    return out, repeated


def contiguous_prefix(backlog: Sequence[SignatureInfo], allowed: int) -> int:
    """v5: how many of a backlog (chain order) to read so that the part read
    ends at a slot boundary: the first signature left unread lies in a later
    slot than the last one read (signatures of one slot are read together)."""
    count = min(max(0, allowed), len(backlog))
    if count >= len(backlog):
        return count
    while count > 0 and backlog[count - 1].slot >= backlog[count].slot:
        count -= 1
    return count


def proven_end(backlog: Sequence[SignatureInfo], read: int) -> datetime | None:
    """v5: the instant up to which (exclusive) a read of the first `read` of a
    backlog's signatures (chain order) proves every listed signature read; None
    when nothing was read, when no block time shows it, or when all were read
    (then the page that listed them decides). Block times do not decrease with
    the slot, so every signature before the first unread one's block second
    lies in an earlier slot and is among those read."""
    if read <= 0 or read > len(backlog):
        return None
    if read < len(backlog) and backlog[read].block_time is not None:
        return backlog[read].block_time
    return backlog[read - 1].block_time if read < len(backlog) else None


def decodable_versions(max_version: int) -> tuple[str | int, ...]:
    """What a runner asking `maxSupportedTransactionVersion: max_version` decodes."""
    if isinstance(max_version, bool) or max_version not in MAX_TRANSACTION_VERSIONS:
        raise DepthRefused(f"no verified decoder for transaction version {max_version}")
    return VERIFIED_TRANSACTION_VERSIONS[: max_version + 2]


def _transaction_version(
    result: Any, decodable: Sequence[str | int] = DECODABLE_TRANSACTION_VERSIONS
) -> str | None:
    """`legacy`, `0`, `1`, or None when the answer carries a version not decoded here."""
    version = result.get("version", "legacy") if isinstance(result, dict) else None
    if version == "legacy":
        return "legacy"
    if type(version) is not int or version not in decodable:
        return None
    if version == 1 and not _version_one_shape(result):
        return None  # claims version 1 without its verified shape
    return str(version)


def _version_one_shape(result: dict[str, Any]) -> bool:
    """A version-1 answer as verified: no lookup tables, nothing loaded through one."""
    transaction, meta = result.get("transaction"), result.get("meta")
    message = transaction.get("message") if isinstance(transaction, dict) else None
    if not isinstance(message, dict) or not isinstance(meta, dict):
        return False
    if "addressTableLookups" in message:
        return False
    loaded = meta.get("loadedAddresses")
    if loaded is None:
        return True
    return isinstance(loaded, dict) and not any(loaded.get(key) for key in loaded)


def trade_mix(
    events: Sequence[tradeflow.TradeEvent], *, creation: str | None, creator: str | None
) -> Counter[str]:
    """Decoded trades by kind: the creator's first buy (the creation itself),
    other creator trades, and market buys and sells (anyone else)."""
    out: Counter[str] = Counter()
    for event in events:
        if creation is not None and event.signature == creation:
            out["CREATOR_FIRST_BUY" if event.side == "BUY" else "CREATOR_FIRST_SELL"] += 1
        elif creator is not None and event.trader == creator:
            out[f"CREATOR_{event.side}"] += 1
        else:
            out[f"MARKET_{event.side}"] += 1
    return out


def window_observation(*, complete: bool, successful: int) -> str:
    """What a window that read its page observed (`OBSERVATION_*`)."""
    if not complete:
        return OBSERVATION_PARTIAL
    return OBSERVATION_COMPLETE if successful else OBSERVATION_NO_ACTIVITY


def curve_variant_of(curve: dict[str, Any] | None) -> str:
    """STANDARD or MAYHEM from our decoded curve read, else UNKNOWN."""
    flag = (
        None if curve is None or curve.get("status") != "DECODED" else curve.get("is_mayhem_mode")
    )
    if flag is True:
        return "MAYHEM"
    if flag is False:
        return "STANDARD"
    return "UNKNOWN"


def _u64(body: bytes, at: int) -> int:
    return int.from_bytes(body[at : at + 8], "little")


def _prefix_trade(body: bytes) -> dict[str, Any]:
    if len(body) < TRADE_PREFIX_BYTES:
        raise LayoutError("trade event shorter than its documented prefix")
    if body[48] not in (0, 1):
        raise LayoutError("is_buy is not a boolean")
    return {
        "mint": b58encode(body[0:32]),
        "sol_amount": _u64(body, 32),
        "token_amount": _u64(body, 40),
        "is_buy": body[48] == 1,
        "user": b58encode(body[49:81]),
        "timestamp": int.from_bytes(body[81:89], "little", signed=True),
        "virtual_sol_reserves": _u64(body, 89),
        "virtual_token_reserves": _u64(body, 97),
    }


def trades_from_transaction(
    result: Any,
    *,
    mint: str,
    received_at: datetime,
    is_fixture: bool,
    max_version: int = 0,
) -> tuple[list[tradeflow.TradeEvent], Counter[str]]:
    """The pump.fun trades of `mint` in a `getTransaction` (json) answer, MEASURED.

    `max_version` is the `maxSupportedTransactionVersion` the answer was asked
    with: a version above it is never decoded, even if the provider sent it."""
    notes: Counter[str] = Counter()
    version = _transaction_version(result, decodable_versions(max_version))
    if version is None:
        # Never read as if it were legacy or version 0: a gap, labelled.
        notes["UNSUPPORTED_VERSION_IN_ANSWER"] += 1
        return [], notes
    notes[f"TX_VERSION_{version.upper()}"] += 1
    try:
        envelope = from_get_transaction(result, received_at=received_at, is_fixture=is_fixture)
    except (PayloadError, TypeError, ValueError, OverflowError):
        notes["TRANSACTION_MALFORMED"] += 1
        return [], notes
    if envelope.failed:
        notes["FAILED_TRANSACTION"] += 1
        return [], notes
    extraction = extract_events(envelope)
    notes.update(f"LOG_{flag}" for flag in extraction.flags)
    seen: set[str] = set()
    out: list[tradeflow.TradeEvent] = []
    for raw in extraction.events:
        if raw.program_id != PUMP_FUN_PROGRAM or raw.payload[:8] != TRADE_DISCRIMINATOR:
            continue
        if raw.digest in seen:
            notes["CARRIER_ECHO"] += 1
            continue
        seen.add(raw.digest)
        body = raw.payload[8:]
        try:
            fields = decode_struct(PUMP_TRADE, body)
            full = True
        except LayoutError:
            try:
                fields = _prefix_trade(body)
            except LayoutError:
                notes["DECODE_ERROR"] += 1
                continue
            full = False
            notes["PREFIX_DECODED"] += 1
        if fields["mint"] != mint:
            notes["OTHER_MINT"] += 1
            continue
        quote_raw = int(fields["sol_amount"])
        virtual_quote = int(fields["virtual_sol_reserves"])
        if full and fields.get("quote_mint") not in (None, DEFAULT_QUOTE):
            quote_raw = int(fields["quote_amount"])
            virtual_quote = int(fields["virtual_quote_reserves"])
            notes["CUSTOM_QUOTE"] += 1
        stamp = int(fields["timestamp"])
        occurred = (
            datetime.fromtimestamp(stamp, UTC) if 1_600_000_000 < stamp < 4_000_000_000 else None
        )
        basis_of_time: str | None = "EVENT_TIMESTAMP"
        if occurred is None:
            occurred = envelope.block_time
            basis_of_time = None if occurred is None else "BLOCK_TIME"
        out.append(
            tradeflow.TradeEvent(
                launch_key=mint,
                signature=envelope.signature,
                event_index=len(out),
                slot=envelope.slot,
                side="BUY" if fields["is_buy"] else "SELL",
                trader=str(fields["user"]),
                base_raw=int(fields["token_amount"]),
                quote_raw=quote_raw,
                occurred_at=occurred,
                received_at=received_at,
                source=TRADE_SOURCE,
                basis="MEASURED",
                commitment=READ_COMMITMENT,
                payload_sha256=raw.digest,
                virtual_quote_reserves=virtual_quote,
                virtual_token_reserves=int(fields["virtual_token_reserves"]),
                occurred_at_basis=basis_of_time,
            )
        )
    notes["TRADES"] += len(out)
    return out, notes


def event_details_from_transaction(result: Any, *, mint: str) -> list[dict[str, Any]]:
    """Every pump.fun event of a transaction, in order (v2 window details).

    A TradeEvent of `mint` decoded with the full pinned layout gives its real
    reserves, fees and mode; one of another mint is named only. An event the
    pinned layouts do not decode keeps its IDL name and digest; the mayhem
    parameters event also keeps its raw body (≤ 512 bytes), so its fields can
    be checked against observed reserves later. Nothing is inferred here."""
    try:
        envelope = from_get_transaction(result, received_at=datetime.now(UTC), is_fixture=False)
    except (PayloadError, TypeError, ValueError, OverflowError):
        return []
    if envelope.failed:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in extract_events(envelope).events:
        if raw.program_id != PUMP_FUN_PROGRAM or raw.digest in seen:
            continue
        seen.add(raw.digest)
        entry: dict[str, Any] = {
            "signature": envelope.signature,
            "slot": envelope.slot,
            "order": len(out),
            "digest": raw.digest,
        }
        body = raw.payload[8:]
        if raw.payload[:8] == TRADE_DISCRIMINATOR:
            entry["name"] = "TradeEvent"
            try:
                fields = decode_struct(PUMP_TRADE, body)
            except LayoutError:
                entry["layout"] = "NOT_FULL"
                out.append(entry)
                continue
            if fields["mint"] != mint:
                entry["mint"] = "OTHER"
                out.append(entry)
                continue
            entry |= {
                "side": "BUY" if fields["is_buy"] else "SELL",
                "sol_amount": str(fields["sol_amount"]),
                "token_amount": str(fields["token_amount"]),
                "virtual_sol_reserves": str(fields["virtual_sol_reserves"]),
                "virtual_token_reserves": str(fields["virtual_token_reserves"]),
                "real_sol_reserves": str(fields["real_sol_reserves"]),
                "real_token_reserves": str(fields["real_token_reserves"]),
                "virtual_quote_reserves": str(fields["virtual_quote_reserves"]),
                "quote_amount": str(fields["quote_amount"]),
                "fee_basis_points": str(fields["fee_basis_points"]),
                "fee": str(fields["fee"]),
                "creator_fee_basis_points": str(fields["creator_fee_basis_points"]),
                "creator_fee": str(fields["creator_fee"]),
                "mayhem_mode": bool(fields["mayhem_mode"]),
                "ix_name": str(fields["ix_name"])[:40],
            }
        else:
            name = known_event_name(PUMP_FUN_PROGRAM, raw.payload[:8])
            entry["name"] = name or "UNKNOWN_EVENT"
            if name == MAYHEM_PARAMS_EVENT:
                entry["body_bytes"] = len(body)
                entry["body_hex"] = body[:MAX_RAW_EVENT_BYTES].hex()
        out.append(entry)
    return out


def funding_from_transaction(
    result: Any, *, wallet: str, received_at: datetime, is_fixture: bool
) -> dict[str, Any] | None:
    """The SOL inflow into `wallet` that a transaction proves, or None."""
    try:
        decoded = decode_wallet_transaction(
            result, finality="CONFIRMED", received_at=received_at, is_fixture=is_fixture
        )
    except (DecodeError, TypeError, ValueError, KeyError):
        return None
    edges, _ = wallet_edges(decoded)
    for edge in edges:
        if (
            edge.target == wallet
            and edge.asset is None
            and edge.relation
            in (
                "FUNDING_PROVEN",
                "SOL_TRANSFER",
            )
        ):
            return {
                "funder": edge.source,
                "signature": decoded.signature,
                "slot": decoded.slot,
                "block_time": decoded.block_time,
                "lamports": edge.amount_raw,
                "relation": edge.relation,
            }
    return None


def _is_address(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return len(b58decode(value)) == 32
    except (Base58Error, ValueError):
        return False


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# -- the collector ---------------------------------------------------------------------


class DepthCollector:
    def __init__(
        self,
        config: DepthConfig,
        *,
        sessions: async_sessionmaker[AsyncSession],
        rpc: RpcClient,
        enricher: Enricher,
        run_id: UUID,
        is_fixture: bool,
        scope_since: datetime,
        window_end: datetime,
        credits_left: Callable[[], int],
        requests_left: Callable[[], int],
        rate_room: Callable[[], int | None],
        lock: asyncio.Lock,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        rate_reserve: int = 10,
        budget: PacedBudget | None = None,
    ) -> None:
        if config.late_plan and budget is None:
            raise DepthRefused("the late plan spends from the run's paced budget")
        self.budget = budget
        self.config = config
        self.sessions, self.rpc, self.enricher = sessions, rpc, enricher
        self.run_id, self.is_fixture = run_id, is_fixture
        self.scope_since = scope_since
        self.discovery_end = scope_since + timedelta(seconds=config.discovery_seconds)
        self.window_end = window_end
        self._credits_left, self._requests_left, self._rate_room = (
            credits_left,
            requests_left,
            rate_room,
        )
        self._lock = lock
        self._wall = wall
        self._rate_reserve = rate_reserve
        self.followed: dict[UUID, Followed] = {}
        self.queue: list[DepthTask] = []
        self.report = DepthReport(runner=config.runner)
        self._considered: set[UUID] = set()
        self._expanded: set[str] = set()
        self._last_curve_batch: datetime | None = None
        self._task_costs: dict[UUID, tuple[int, int]] = {}
        # The ladder's promotions (rule `frugal-ladder-v1`): launch ids, in order.
        self.chooser: Callable[[], list[UUID]] | None = None
        # v3: tasks already counted as waiting for the budget; the last curve
        # read the pass made for the followed launches.
        self._waiting: set[UUID] = set()
        self._curve_refused_at: datetime | None = None
        self._windows_recorded: set[tuple[UUID, datetime, datetime]] = set()
        # v5: told when a launch is no longer read for trades (the ladder frees
        # its slot); set while the run's queue is closed, so no window rolls on.
        self.on_focus_drop: Callable[[UUID, str], None] | None = None
        self._finalizing = False

    # -- selection ----------------------------------------------------------------

    @property
    def paced_cap(self) -> int:
        """Launches the first-come rule may follow: the mayhem slots stay apart."""
        return self.config.max_followed - self.config.max_mayhem_targeted

    def allowance(self, now: datetime) -> int:
        elapsed = max(0.0, (now - self.scope_since).total_seconds())
        share = min(1.0, elapsed / self.config.discovery_seconds)
        return min(
            self.paced_cap,
            self.config.burst + math.ceil(self.paced_cap * share),
        )

    def _paced_count(self) -> int:
        return sum(1 for item in self.followed.values() if item.rule == SELECTION_RULE)

    async def select(self, now: datetime) -> list[Followed]:
        if self.config.selection == LADDER_RULE:
            return await self._select_ladder(now)
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(launches)
                    .where(launches.c.first_detected_at >= self.scope_since)
                    .order_by(launches.c.first_detected_at, launches.c.id)
                )
            ).all()
        chosen: list[Followed] = []
        for row in rows:
            record = _record(row)
            if record.id in self._considered:
                continue
            self._considered.add(record.id)
            self.report.seen += 1
            detected = _aware(record.first_detected_at)
            if detected >= self.discovery_end:
                self.report.not_followed["AFTER_DISCOVERY_WINDOW"] += 1
                continue
            if record.is_fixture != self.is_fixture:
                self.report.not_followed["MIXED_FIXTURE"] += 1
                continue
            if record.mint is None or not _is_address(record.mint):
                self.report.not_followed["NO_MINT"] += 1
                continue
            if len(self.followed) >= self.config.max_followed or (
                self._paced_count() >= self.paced_cap
            ):
                self.report.not_followed["MAX_FOLLOWED"] += 1
                continue
            if self._paced_count() >= self.allowance(now):
                self.report.not_followed["PACED"] += 1
                continue
            chosen.append(await self._follow(record, detected, now, SELECTION_RULE))
        if self.config.max_mayhem_targeted > 0:
            chosen.extend(await self._select_mayhem(now))
        return chosen

    async def _select_ladder(self, now: datetime) -> list["Followed"]:
        """Follow what the ladder promoted, within the total bound; nothing else."""
        if self.chooser is None:
            raise DepthRefused("the ladder selection needs its ladder")
        chosen: list[Followed] = []
        for launch_id in self.chooser():
            if launch_id in self.followed or launch_id in self._considered:
                continue
            self._considered.add(launch_id)
            self.report.seen += 1
            record = await self._launch(launch_id)
            if record is None or record.mint is None or not _is_address(record.mint):
                self.report.not_followed["NO_MINT"] += 1
                continue
            if record.is_fixture != self.is_fixture:
                self.report.not_followed["MIXED_FIXTURE"] += 1
                continue
            if len(self.followed) >= self.config.max_followed:
                self.report.not_followed["MAX_FOLLOWED"] += 1
                continue
            detected = _aware(record.first_detected_at)
            chosen.append(await self._follow(record, detected, now, LADDER_RULE))
        return chosen

    async def _follow(
        self, record: LaunchRecord, detected: datetime, now: datetime, rule: str
    ) -> "Followed":
        assert record.mint is not None
        follow_until = min(
            detected + timedelta(seconds=self.config.follow_seconds), self.window_end
        )
        item = Followed(
            launch_id=record.id,
            rank=len(self.followed) + 1,
            mint=record.mint,
            curve=record.curve_account,
            detected_at=detected,
            follow_until=follow_until,
            creator=record.creator,
            rule=rule,
        )
        self.followed[record.id] = item
        self.report.followed += 1
        async with self.sessions.begin() as session:
            await session.execute(
                insert(schema_v4.depth_followed).values(
                    id=uuid4(),
                    run_id=self.run_id,
                    launch_id=record.id,
                    rank=item.rank,
                    rule=rule,
                    detected_at=detected,
                    selected_at=now,
                    follow_until=follow_until,
                )
            )
        await self._plan_launch(item, now)
        return item

    async def _select_mayhem(self, now: datetime) -> list["Followed"]:
        """Mayhem launches on purpose: the mode from a decoded curve read, nothing else.

        Only launches first detected in this run's discovery window, at most
        `mayhem_max_age_seconds` ago (their early windows still lie ahead),
        not followed yet; in detection order. The mode is fixed at creation,
        so taking a launch for it looks at no outcome."""
        targeted = sum(1 for item in self.followed.values() if item.rule == MAYHEM_SELECTION_RULE)
        room = min(
            self.config.max_mayhem_targeted - targeted,
            self.config.max_followed - len(self.followed),
        )
        if room <= 0 or now >= self.discovery_end:
            return []
        oldest = max(self.scope_since, now - timedelta(seconds=self.config.mayhem_max_age_seconds))
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(launches)
                    .where(launches.c.first_detected_at >= oldest)
                    .where(launches.c.first_detected_at < self.discovery_end)
                    .order_by(launches.c.first_detected_at, launches.c.id)
                )
            ).all()
            candidates = [
                record
                for row in rows
                if (record := _record(row)).id not in self.followed
                and record.is_fixture == self.is_fixture
                and record.mint is not None
                and _is_address(record.mint)
            ]
            modes: dict[UUID, bool | None] = {}
            if candidates:
                reads = (
                    await session.execute(
                        select(account_snapshots.c.launch_id, account_snapshots.c.facts)
                        .where(account_snapshots.c.launch_id.in_([r.id for r in candidates]))
                        .where(account_snapshots.c.kind == "CURVE")
                        .where(account_snapshots.c.status == "DECODED")
                        .order_by(account_snapshots.c.read_at)
                    )
                ).all()
                for launch_id, facts in reads:
                    mode = (facts or {}).get("is_mayhem_mode")
                    if launch_id in modes and modes[launch_id] != mode:
                        modes[launch_id] = None  # reads disagree: the mode is UNKNOWN
                    elif launch_id not in modes:
                        modes[launch_id] = mode if isinstance(mode, bool) else None
        chosen: list[Followed] = []
        for record in candidates:
            if len(chosen) >= room:
                break
            if modes.get(record.id) is not True:
                continue
            chosen.append(
                await self._follow(
                    record, _aware(record.first_detected_at), now, MAYHEM_SELECTION_RULE
                )
            )
            self.report.mayhem_targeted += 1
        return chosen

    def late_plan(
        self, detected: datetime, now: datetime, follow_until: datetime
    ) -> tuple[list[PlannedTask], list[DroppedTask]]:
        """v3: the reachable tasks of a launch selected at `now`, and those not planned.

        Each planned entry: (need, due, useful, offset, label); each not planned:
        (need, offset, reason). Pure: the same inputs give the same plan."""
        planned: list[PlannedTask] = []
        dropped: list[DroppedTask] = []
        gap = timedelta(seconds=self.config.catch_up_min_gap_seconds)
        early_deadline = detected + EARLY_DELAY + EARLY_USEFUL
        if early_deadline < now:
            dropped.append(("EARLY_OBSERVATION", None, "WINDOW_PASSED_BEFORE_SELECTION"))
        else:
            planned.append(("EARLY_OBSERVATION", detected + EARLY_DELAY, EARLY_USEFUL, None, None))
        kinds: tuple[tuple[planner.Need, tuple[int, ...], timedelta], ...] = (
            ("HOLDER_CAPTURE", self.config.holder_offsets, HOLDER_USEFUL),
            ("TRADE_ACTIVITY", self.config.trade_offsets, TRADE_USEFUL),
        )
        for need, offsets, useful in kinds:
            # A trade window always starts at the selection: its page reaches
            # back to the curve's creation, so the early trades are read now.
            caught_up = False
            if need == "TRADE_ACTIVITY":
                planned.append((need, now, useful, None, CATCH_UP))
                caught_up = True
            for offset in offsets:
                due = detected + timedelta(seconds=offset)
                if due - FINAL_START_SLACK > follow_until:
                    dropped.append((need, offset, "AFTER_FOLLOW_UP"))
                elif due < now + gap:
                    # Passed, or due within the catch-up gap: one catch-up read
                    # at the selection stands for all of them.
                    if not caught_up:
                        planned.append((need, now, useful, offset, CATCH_UP))
                        caught_up = True
                    else:
                        dropped.append(
                            (
                                need,
                                offset,
                                "WINDOW_PASSED_BEFORE_SELECTION"
                                if due + useful < now
                                else "COVERED_BY_CATCH_UP",
                            )
                        )
                else:
                    planned.append((need, due, useful, offset, None))
        return planned, dropped

    def plan_costs(self, detected: datetime, now: datetime) -> tuple[tuple[datetime, int], ...]:
        """What a promotion at `now` would reserve, at each due time (for the ladder)."""
        follow_until = min(
            detected + timedelta(seconds=self.config.follow_seconds), self.window_end
        )
        planned, _ = self.late_plan(detected, now, follow_until)
        out = []
        for need, due, _, offset, label in planned:
            task = DepthTask(uuid4(), UUID(int=0), need, due, due, offset=offset, label=label)
            out.append(
                (
                    min(due, follow_until - FINAL_START_SLACK),
                    reserved_cost(task.reservation(self.config)),
                )
            )
        return tuple(sorted(out))

    async def _not_planned(
        self, item: Followed, need: str, offset: int | None, reason: str
    ) -> None:
        # The window as it would have been planned at the detection: the row
        # records when it was due and that it closed before the selection.
        if offset is None:
            due, useful = item.detected_at + EARLY_DELAY, EARLY_USEFUL
        else:
            due = item.detected_at + timedelta(seconds=offset)
            useful = HOLDER_USEFUL if need == "HOLDER_CAPTURE" else TRADE_USEFUL
        async with self.sessions.begin() as session:
            await session.execute(
                insert(schema_v4.depth_tasks).values(
                    id=uuid4(),
                    run_id=self.run_id,
                    launch_id=item.launch_id,
                    need=need,
                    subject=None,
                    depth=None,
                    due_at=due,
                    deadline=due + useful,
                    state="WINDOW_CLOSED",
                    reason=reason,
                    requests=0,
                    reserved_credits=0,
                    finished_at=self._wall(),
                    detail={"offset": offset, "selected_at": self._wall().isoformat()},
                )
            )
        self.report.mark(need, "WINDOW_CLOSED")

    async def _plan_launch(self, item: Followed, now: datetime | None = None) -> None:
        if self.config.late_plan:
            selected = now or self._wall()
            planned, dropped = self.late_plan(item.detected_at, selected, item.follow_until)
            for need, offset, reason in dropped:
                await self._not_planned(item, need, offset, reason)
            late = [
                self._task(item, need, due, useful, offset=offset, label=label)
                for need, due, useful, offset, label in planned
            ]
            if item.creator is not None:
                late.append(self._wallet_task(item, item.creator, 0))
            for task in late:
                await self._enqueue(task)
            return
        tasks = [
            self._task(item, "EARLY_OBSERVATION", item.detected_at + EARLY_DELAY, EARLY_USEFUL)
        ]
        for offset in self.config.holder_offsets:
            tasks.append(
                self._task(
                    item,
                    "HOLDER_CAPTURE",
                    item.detected_at + timedelta(seconds=offset),
                    HOLDER_USEFUL,
                    offset=offset,
                )
            )
        for offset in self.config.trade_offsets:
            tasks.append(
                self._task(
                    item,
                    "TRADE_ACTIVITY",
                    item.detected_at + timedelta(seconds=offset),
                    TRADE_USEFUL,
                    offset=offset,
                )
            )
        if item.creator is not None:
            tasks.append(self._wallet_task(item, item.creator, 0))
        for task in tasks:
            await self._enqueue(task)

    def _task(
        self,
        item: Followed,
        need: planner.Need,
        due: datetime,
        useful: timedelta,
        *,
        offset: int | None = None,
        label: str | None = None,
    ) -> DepthTask:
        # Never after the follow-up ends; at least FINAL_START_SLACK to start in.
        due = min(due, item.follow_until - FINAL_START_SLACK)
        return DepthTask(
            id=uuid4(),
            launch_id=item.launch_id,
            need=need,
            due_at=due,
            deadline=min(due + useful, item.follow_until),
            offset=offset,
            label=label,
        )

    def _wallet_task(self, item: Followed, wallet: str, depth: int) -> DepthTask:
        if depth == 0:
            item.creator_planned = True
        now = self._wall()
        due = max(now, item.detected_at + timedelta(seconds=self.config.creator_due_seconds))
        return DepthTask(
            id=uuid4(),
            launch_id=item.launch_id,
            need="WALLET_DEEPENING",
            due_at=due,
            deadline=max(due, item.follow_until),
            subject=wallet,
            depth=depth,
        )

    async def _enqueue(self, task: DepthTask) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                insert(schema_v4.depth_tasks).values(
                    id=task.id,
                    run_id=self.run_id,
                    launch_id=task.launch_id,
                    need=task.need,
                    subject=task.subject,
                    depth=task.depth,
                    due_at=task.due_at,
                    deadline=task.deadline,
                    state="PLANNED",
                    reason=None,
                    requests=0,
                    reserved_credits=0,
                    detail={"offset": task.offset}
                    | ({"label": task.label} if task.label is not None else {}),
                )
            )
        if self.budget is not None:
            calls = task.reservation(self.config)
            self.budget.reserve(
                str(task.id), task.due_at, reserved_cost(calls), sum(calls.values())
            )
        self.queue.append(task)
        self.report.mark(task.need, "PLANNED")
        if len(self.queue) > self.config.max_queue:
            self.queue.sort(key=lambda item: item.priority)
            shed = self.queue[self.config.max_queue :]
            del self.queue[self.config.max_queue :]
            for item in shed:
                self.report.shed += 1
                await self._finish(item, "SHED_BACKPRESSURE", "QUEUE_FULL", {})

    async def _finish(
        self, task: DepthTask, state: str, reason: str | None, detail: dict[str, Any]
    ) -> None:
        requests, credits = self._task_costs.pop(task.id, (0, 0))
        if self.budget is not None:
            self.budget.release(str(task.id))
        self._waiting.discard(task.id)
        now = self._wall()
        async with self.sessions.begin() as session:
            await session.execute(
                update(schema_v4.depth_tasks)
                .where(schema_v4.depth_tasks.c.id == task.id)
                .values(
                    state=state,
                    # The column holds 80 characters; a longer reason (an
                    # error text) is cut, the full text stays in `detail`.
                    reason=None if reason is None else reason[:80],
                    finished_at=now,
                    requests=requests,
                    reserved_credits=credits,
                    detail={"offset": task.offset, **detail}
                    | ({"label": task.label} if task.label is not None else {})
                    | ({"reason": reason} if reason is not None and len(reason) > 80 else {}),
                )
            )
        self.report.mark(task.need, state)
        if (
            self.config.contiguous
            and task.need == "TRADE_ACTIVITY"
            and state not in {"SHED_BACKPRESSURE", "WINDOW_CLOSED"}
            and not self._finalizing
        ):
            await self._roll(task.launch_id, now)

    async def _roll(self, launch_id: UUID, now: datetime) -> None:
        """v5: the launch's next trade window, one cadence after this one ended
        (the last one at the end of its follow-up); none once it is dropped."""
        item = self.followed.get(launch_id)
        if item is None or item.focus is not None:
            return
        last = item.follow_until - FINAL_START_SLACK
        if now >= last:
            return
        due = min(now + timedelta(seconds=self.config.window_cadence_seconds), last)
        await self._enqueue(self._task(item, "TRADE_ACTIVITY", due, TRADE_USEFUL))

    def _drop(self, item: Followed, reason: str) -> None:
        """v5: the launch is no longer read for trades; its curve is still read."""
        if item.focus is not None:
            return
        item.focus = reason
        self.report.focus[reason] += 1
        if self.on_focus_drop is not None:
            self.on_focus_drop(item.launch_id, reason)

    # -- budget ----------------------------------------------------------------------

    def committed(self, excluding: DepthTask | None = None) -> tuple[int, int]:
        """Credits and requests the queued tasks (and launches still to follow) need at least."""
        credits = requests = 0
        for task in self.queue:
            if task is excluding:
                continue
            calls = task.minimum(self.config)
            credits += reserved_cost(calls)
            requests += sum(calls.values())
        slots = self.config.max_followed - len(self.followed)
        if slots > 0 and self._wall() < self.discovery_end:
            window_reads = len(self.config.trade_offsets) if self.config.window_curve_reads else 0
            per_launch = (
                1
                + 2 * len(self.config.holder_offsets)
                + HELIUS_RESERVED_CREDITS["getSignaturesForAddress"]
                * len(self.config.trade_offsets)
                + window_reads
                + reserved_cost(WALLET_CALLS)
            )
            credits += slots * per_launch
            requests += slots * (
                1
                + 2 * len(self.config.holder_offsets)
                + len(self.config.trade_offsets)
                + window_reads
                + 3
            )
        return credits, requests

    def available(self, task: DepthTask) -> tuple[int, int]:
        if self.budget is not None:
            # v3: the paced headroom, this task's own reservation included; the
            # run's hard caps stay the backstop.
            headroom = self.budget.headroom(self._wall(), excluding=str(task.id))
            return (
                min(headroom - self.config.task_floor_credits, self._credits_left()),
                self._requests_left() - self.config.reserve_requests,
            )
        credits, requests = self.committed(excluding=task)
        return (
            self._credits_left() - self.config.reserve_credits - credits,
            self._requests_left() - self.config.reserve_requests - requests,
        )

    def transactions_allowed(self, task: DepthTask) -> int:
        """This trade window's share of what the budget leaves for transactions."""
        credits, requests = self.available(task)
        page = HELIUS_RESERVED_CREDITS["getSignaturesForAddress"]
        credits -= page
        requests -= 1
        if self.config.window_curve_reads:  # already spent when this is asked, or about to be
            credits -= HELIUS_RESERVED_CREDITS["getMultipleAccounts"]
            requests -= 1
        per_tx = HELIUS_RESERVED_CREDITS["getTransaction"]
        if self.budget is not None:
            # v3: later windows hold their own reservations; this one may use
            # what the paced headroom leaves after them.
            if self.config.window_curve_max_age_seconds and self.config.window_curve_reads:
                credits += HELIUS_RESERVED_CREDITS["getMultipleAccounts"]  # reused, not read
                requests += 1
            share = max(0, credits) // per_tx
            return max(0, min(self.config.max_transactions, share, max(0, requests)))
        windows = 1 + sum(1 for item in self.queue if item.need == "TRADE_ACTIVITY")
        share = max(0, credits) // (per_tx * windows)
        return max(0, min(self.config.max_transactions, share, max(0, requests)))

    async def _call(self, task: DepthTask | None, method: str, call: Awaitable[Any]) -> Any:
        self.report.requests[method] += 1
        self.report.reserved_credits += HELIUS_RESERVED_CREDITS[method]
        if task is not None:
            requests, credits = self._task_costs.get(task.id, (0, 0))
            self._task_costs[task.id] = (
                requests + 1,
                credits + HELIUS_RESERVED_CREDITS[method],
            )
        return await call

    def _rate_admits(self, calls: dict[str, int]) -> bool:
        room = self._rate_room()
        if room is None:
            return True
        # The first request must fit now; later ones wait for the next tick if not.
        first = max(HELIUS_RESERVED_CREDITS[method] for method in calls)
        return room >= first + self._rate_reserve

    # -- one tick ------------------------------------------------------------------------

    async def step(self) -> None:
        """Select, then run what is due, most urgent first, within this tick's bound.

        RpcError (fatal) and BudgetExhausted propagate: the observer stops the run.
        ProviderWindowClosed propagates too: nothing more is sent."""
        now = self._wall()
        self.report.last_tick_at = now.isoformat()
        # The ladder promotes at a launch's check, after its discovery: its
        # promotions are taken until the provider window ends.
        if now < self.discovery_end or self.config.selection == LADDER_RULE:
            await self.select(now)
        await self._plan_creators()
        await self._curve_batch(now)
        started = 0
        self.queue.sort(key=lambda item: item.priority)
        for task in list(self.queue):
            now = self._wall()
            if task.due_at > now:
                continue
            if started >= self.config.requests_per_tick:
                break
            if now > task.deadline:
                self.queue.remove(task)
                await self._finish(task, "MISSED_DEADLINE", "DUE_AND_NOT_STARTED_IN_TIME", {})
                continue
            calls = task.worst_case(self.config)
            if task.need == "TRADE_ACTIVITY":
                calls = task.minimum(self.config)
                if self.config.window_curve_max_age_seconds:
                    calls = {"getSignaturesForAddress": 1}  # its curve read may be reused
            credits, requests = self.available(task)
            if reserved_cost(calls) > credits or sum(calls.values()) > requests:
                if (
                    self.budget is not None
                    and now + timedelta(seconds=self.config.tick_seconds) < task.deadline
                ):
                    # v3: the pace accrues; wait until the deadline, counted once.
                    if task.id not in self._waiting:
                        self._waiting.add(task.id)
                        self.report.budget_waits += 1
                    continue
                self.queue.remove(task)
                await self._finish(task, "NOT_RUN_BUDGET", "RUN_BUDGET_PACING", {})
                continue
            if not self._rate_admits(calls):
                continue  # the rate window may admit it next tick, before its deadline
            self.queue.remove(task)
            started += await self._run(task)

    async def _plan_creators(self) -> None:
        """A creator becomes known from a decoded curve (here or in the baseline pass)."""
        waiting = [item for item in self.followed.values() if not item.creator_planned]
        if not waiting:
            return
        missing = [item.launch_id for item in waiting if item.creator is None]
        if missing:
            async with self.sessions() as session:
                rows = await session.execute(
                    select(launches.c.id, launches.c.creator).where(launches.c.id.in_(missing))
                )
                for launch_id, creator in rows:
                    if creator:
                        self.followed[launch_id].creator = creator
        for item in waiting:
            if item.creator is not None and not item.creator_planned:
                await self._enqueue(self._wallet_task(item, item.creator, 0))

    async def _run(self, task: DepthTask) -> int:
        try:
            async with self._lock:
                if task.need == "EARLY_OBSERVATION":
                    state, reason, detail = await self._early(task)
                elif task.need == "HOLDER_CAPTURE":
                    state, reason, detail = await self._holders(task)
                elif task.need == "TRADE_ACTIVITY" and self.config.contiguous:
                    state, reason, detail = await self._trades_contiguous(task)
                elif task.need == "TRADE_ACTIVITY":
                    state, reason, detail = await self._trades(task)
                else:
                    state, reason, detail = await self._wallet(task)
        except ProviderWindowClosed:
            await self._finish(task, "WINDOW_CLOSED", "PROVIDER_WINDOW_CLOSED", {})
            raise
        except RpcError as error:
            if error.fatal:
                await self._finish(task, "PROVIDER_ERROR", error.code[:80], {})
                raise
            self.report.errors[error.code[:40]] += 1
            state, reason, detail = "PROVIDER_ERROR", error.code[:80], {}
        requests = self._task_costs.get(task.id, (0, 0))[0]
        await self._finish(task, state, reason, detail)
        return requests

    # -- reads ---------------------------------------------------------------------------

    async def _launch(self, launch_id: UUID) -> LaunchRecord | None:
        async with self.sessions() as session:
            row = (
                await session.execute(select(launches).where(launches.c.id == launch_id))
            ).first()
        return None if row is None else _record(row)

    async def _early(self, task: DepthTask) -> tuple[str, str | None, dict[str, Any]]:
        record = await self._launch(task.launch_id)
        if record is None or record.mint is None:
            return "NOT_APPLICABLE", "LAUNCH_WITHOUT_MINT", {}
        report = await self._call(
            task, "getMultipleAccounts", self.enricher.read_accounts([record])
        )
        refreshed = await self._launch(task.launch_id)
        item = self.followed[task.launch_id]
        if refreshed is not None and refreshed.creator and item.creator is None:
            item.creator = refreshed.creator
        if item.creator is not None and not item.creator_planned:
            await self._enqueue(self._wallet_task(item, item.creator, 0))
        return (
            "DONE" if not report.errors else "PROVIDER_ERROR",
            report.errors[0][:80] if report.errors else None,
            {"statuses": report.statuses},
        )

    def curve_due(self, now: datetime) -> list[UUID]:
        """v3: the followed launches whose curve the pass reads now (curve_in_pass)."""
        if (
            self._last_curve_batch is not None
            and (now - self._last_curve_batch).total_seconds() < self.config.curve_seconds - 1
        ):
            return []
        return [
            item.launch_id
            for item in sorted(self.followed.values(), key=lambda entry: entry.rank)
            if item.detected_at + EARLY_DELAY <= now <= item.follow_until
        ]

    def curve_read(self, now: datetime, launches: int, calls: int) -> None:
        """v3: the pass read the followed curves (in its own batched call)."""
        self._last_curve_batch = now
        self.report.curve_batches += calls
        self.report.window_curve_reads["PASS_CURVE_LAUNCHES"] += launches

    async def _curve_batch(self, now: datetime) -> None:
        if self.config.curve_in_pass:
            return  # v3: the pass reads the followed curves in its batched read
        if (
            self._last_curve_batch is not None
            and (now - self._last_curve_batch).total_seconds() < self.config.curve_seconds
        ):
            return
        active = [
            item
            for item in self.followed.values()
            if item.detected_at + EARLY_DELAY <= now <= item.follow_until
        ]
        if not active:
            return
        credits, requests = self._credits_left(), self._requests_left()
        if credits - self.config.reserve_credits < 1 or requests - self.config.reserve_requests < 1:
            self.report.errors["CURVE_BATCH_BUDGET"] += 1
            return
        if not self._rate_admits({"getMultipleAccounts": 1}):
            return
        self._last_curve_batch = now
        records = [record for item in active if (record := await self._launch(item.launch_id))]
        async with self._lock:
            for start in range(0, len(records), MAX_MULTIPLE_ACCOUNTS):
                batch = records[start : start + MAX_MULTIPLE_ACCOUNTS]
                report = await self._call(
                    None,
                    "getMultipleAccounts",
                    self.enricher.read_curves(batch, purpose="DEPTH_CURVE"),
                )
                self.report.curve_batches += 1
                for error in report.errors:
                    self.report.errors[error[:40]] += 1

    async def _holders(self, task: DepthTask) -> tuple[str, str | None, dict[str, Any]]:
        record = await self._launch(task.launch_id)
        if record is None or record.mint is None:
            return "NOT_APPLICABLE", "LAUNCH_WITHOUT_MINT", {}
        answer = await self._call(
            task,
            "getTokenLargestAccounts",
            self.rpc.get_token_largest_accounts(record.mint, commitment=READ_COMMITMENT),
        )
        slot = _context_slot(answer)
        values = answer.get("value") if isinstance(answer, dict) else None
        accounts: list[tuple[str, int]] = []
        if isinstance(values, list) and len(values) <= 20:
            for value in values:
                address = value.get("address") if isinstance(value, dict) else None
                amount = value.get("amount") if isinstance(value, dict) else None
                if not _is_address(address) or not isinstance(amount, str) or not amount.isdigit():
                    accounts = []
                    values = None
                    break
                accounts.append((str(address), int(amount)))
        if not isinstance(values, list) or len(values) > 20:
            await self._snapshot(record, "HOLDERS", "MALFORMED_RESPONSE", slot, {})
            return "PROVIDER_ERROR", "HOLDERS_MALFORMED", {}
        owners: list[str | None] = [None] * len(accounts)
        if accounts:
            owners_answer = await self._call(
                task,
                "getMultipleAccounts",
                self.rpc.get_multiple_accounts(
                    [address for address, _ in accounts], commitment=READ_COMMITMENT
                ),
            )
            try:
                for index, value in enumerate(_values(owners_answer, len(accounts))):
                    raw = _account_bytes(value)
                    if raw is not None:
                        owners[index] = decode_token_account(*raw).owner
            except (AccountLayoutError, ValueError):
                self.report.errors["HOLDER_OWNERS_MALFORMED"] += 1
        facts = holder_facts(record, accounts, owners, creator_detail=self.config.v2) | {
            "schedule_offset_seconds": task.offset,
            "detected_at": self.followed[task.launch_id].detected_at.isoformat(),
            "owners": [
                {"owner": owner, "amount_raw": str(amount)}
                for (_, amount), owner in zip(accounts, owners, strict=True)
            ],
            "basis": "MEASURED",
        }
        await self._snapshot(record, "HOLDERS", "DECODED", slot, facts)
        self.report.holder_reads += 1
        unknown = sum(1 for owner in owners if owner is None)
        return (
            "DONE" if not unknown else "PARTIAL",
            None if not unknown else "OWNERS_UNKNOWN",
            {"accounts": len(accounts), "owners_unknown": unknown},
        )

    async def _snapshot(
        self,
        record: LaunchRecord,
        kind: str,
        status: str,
        slot: int | None,
        facts: dict[str, Any],
    ) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                account_snapshots.insert().values(
                    id=uuid4(),
                    launch_id=record.id,
                    kind=kind,
                    purpose="DEPTH_HOLDERS",
                    status=status,
                    slot=slot,
                    read_at=self._wall(),
                    provider="HELIUS_FREE",
                    sampled=False,
                    facts=facts,
                )
            )

    async def _latest_reserves(
        self, launch_id: UUID, since: datetime | None
    ) -> tuple[int, int] | None:
        """The virtual reserves of the latest decoded curve read (at or after `since`)."""
        query = (
            select(account_snapshots.c.facts, account_snapshots.c.read_at)
            .where(account_snapshots.c.launch_id == launch_id)
            .where(account_snapshots.c.kind == "CURVE")
            .where(account_snapshots.c.status == "DECODED")
            .order_by(account_snapshots.c.read_at.desc())
            .limit(1)
        )
        async with self.sessions() as session:
            row = (await session.execute(query)).first()
        if row is None or (since is not None and _aware(row.read_at) < since):
            return None
        facts = row.facts or {}
        try:
            return (
                int(facts["virtual_quote_reserves"]),
                int(facts["virtual_token_reserves"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    async def _recent_curve(self, item: Followed) -> dict[str, Any] | None:
        """v3: a decoded curve read at most `window_curve_max_age_seconds` old."""
        limit = self.config.window_curve_max_age_seconds
        if not limit:
            return None
        query = (
            select(
                account_snapshots.c.status,
                account_snapshots.c.slot,
                account_snapshots.c.read_at,
                account_snapshots.c.facts,
            )
            .where(account_snapshots.c.launch_id == item.launch_id)
            .where(account_snapshots.c.kind == "CURVE")
            .where(account_snapshots.c.status == "DECODED")
            .order_by(account_snapshots.c.read_at.desc())
            .limit(1)
        )
        async with self.sessions() as session:
            row = (await session.execute(query)).first()
        if row is None or (self._wall() - _aware(row.read_at)).total_seconds() > limit:
            return None
        facts = row.facts or {}
        self.report.window_curve_reads["REUSED"] += 1
        return {
            "status": row.status,
            "reused": True,
            "slot": row.slot,
            "read_at": _aware(row.read_at).isoformat(),
            "is_mayhem_mode": facts.get("is_mayhem_mode"),
            "virtual_quote_reserves": facts.get("virtual_quote_reserves"),
            "virtual_token_reserves": facts.get("virtual_token_reserves"),
            "real_quote_reserves": facts.get("real_quote_reserves"),
            "real_token_reserves": facts.get("real_token_reserves"),
        }

    async def _window_curve(self, task: DepthTask, item: Followed) -> dict[str, Any]:
        """v2: the curve read right before a trade window's signature page.

        It is the observed state between the previous window's trades and this
        one's: the post-state of the one, a pre-state candidate of the other.
        A failed read is recorded as such; it never stands for "unchanged"."""
        recent = await self._recent_curve(item)
        if recent is not None:
            return recent
        record = await self._launch(item.launch_id)
        if record is None:
            self.report.window_curve_reads["NO_LAUNCH"] += 1
            return {"status": "NO_LAUNCH"}
        asked = self._wall()
        try:
            report = await self._call(
                task,
                "getMultipleAccounts",
                self.enricher.read_curves([record], purpose="DEPTH_WINDOW_CURVE"),
            )
        except RpcError as error:
            if error.fatal:
                raise
            self.report.window_curve_reads["PROVIDER_ERROR"] += 1
            return {"status": "PROVIDER_ERROR", "error": error.code[:40]}
        query = (
            select(
                account_snapshots.c.status,
                account_snapshots.c.slot,
                account_snapshots.c.read_at,
                account_snapshots.c.facts,
            )
            .where(account_snapshots.c.launch_id == item.launch_id)
            .where(account_snapshots.c.kind == "CURVE")
            .where(account_snapshots.c.purpose == "DEPTH_WINDOW_CURVE")
            .order_by(account_snapshots.c.read_at.desc())
            .limit(1)
        )
        async with self.sessions() as session:
            row = (await session.execute(query)).first()
        if row is None or _aware(row.read_at) < asked:
            status = report.errors[0][:40] if report.errors else "NOT_STORED"
            self.report.window_curve_reads[status] += 1
            return {"status": status}
        facts = row.facts or {}
        self.report.window_curve_reads[str(row.status)] += 1
        return {
            "status": row.status,
            "slot": row.slot,
            "read_at": _aware(row.read_at).isoformat(),
            "is_mayhem_mode": facts.get("is_mayhem_mode"),
            "virtual_quote_reserves": facts.get("virtual_quote_reserves"),
            "virtual_token_reserves": facts.get("virtual_token_reserves"),
            "real_quote_reserves": facts.get("real_quote_reserves"),
            "real_token_reserves": facts.get("real_token_reserves"),
        }

    async def _trades(self, task: DepthTask) -> tuple[str, str | None, dict[str, Any]]:
        item = self.followed[task.launch_id]
        now = self._wall()
        start = item.last_trade_end or item.detected_at - timedelta(seconds=60)
        curve_before: dict[str, Any] | None = None
        if self.config.window_curve_reads:
            curve_before = await self._window_curve(task, item)
        reserves = await self._latest_reserves(item.launch_id, item.last_trade_end)
        # v2: "unchanged" only on this window's own decoded read; a failed read
        # is no evidence that nothing happened, so the page is read instead.
        fresh = curve_before is None or curve_before.get("status") == "DECODED"
        if (
            fresh
            and item.last_trade_end is not None
            and reserves is not None
            and item.reserves_at_last_trade is not None
            and reserves == item.reserves_at_last_trade
        ):
            await self._window(
                item,
                start,
                now,
                complete=False,
                metrics={
                    "rules": tradeflow.RULES_VERSION,
                    "basis": "DERIVED",
                    "trades": None,
                    "curve_unchanged": True,
                    "observation": OBSERVATION_NET_ZERO,
                    "note": "curve reserves unchanged since the previous window: no request; "
                    "trades UNKNOWN (not zero)",
                }
                | (
                    {}
                    if curve_before is None
                    else {"curve_before": curve_before, "window_offset_seconds": task.offset}
                ),
            )
            self.report.windows["SKIPPED_NO_CHANGE"] += 1
            self.report.observations[OBSERVATION_NET_ZERO] += 1
            return "SKIPPED_NO_CHANGE", "CURVE_RESERVES_UNCHANGED", {}
        answer = await self._call(
            task,
            "getSignaturesForAddress",
            self.rpc.get_signatures_for_address(
                item.curve,
                until=item.newest_signature,
                limit=self.config.signature_page,
                commitment=READ_COMMITMENT,
            ),
        )
        try:
            page = signature_page(answer, limit=self.config.signature_page)
        except ValueError:
            self.report.errors["SIGNATURES_MALFORMED"] += 1
            return "PROVIDER_ERROR", "SIGNATURES_MALFORMED", {}
        truncated = len(page) >= self.config.signature_page
        if page:
            item.newest_signature = page[0].signature
        ok = [entry for entry in page if not entry.failed and entry.signature not in item.fetched]
        allowed = self.transactions_allowed(task)
        record = await self._launch(item.launch_id)
        creation = None if record is None else record.first_signature
        chosen, creation_left = choose_signatures(
            ok,
            allowed,
            rule=self.config.trade_selection,
            catch_up=item.last_trade_end is None,
            creation=creation,
        )
        events: list[tradeflow.TradeEvent] = []
        notes: Counter[str] = Counter()
        details: list[dict[str, Any]] = []
        not_found = 0
        for entry in chosen:
            if not self._rate_admits({"getTransaction": 1}):
                notes["RATE_DEFERRED"] += 1
                break
            try:
                result = await self._call(
                    task,
                    "getTransaction",
                    self.rpc.get_transaction(
                        entry.signature,
                        commitment=READ_COMMITMENT,
                        max_supported_version=self.config.max_transaction_version,
                    ),
                )
            except RpcError as error:
                if error.fatal:
                    # What this window already decoded is kept before the run stops.
                    await self._store_trades(item.launch_id, events)
                    raise
                # One transaction the provider will not serve in the declared
                # version (-32015: a newer transaction version) or another
                # non-fatal refusal: that transaction is a gap of this window,
                # never asked again; the rest of the window goes on.
                item.fetched.add(entry.signature)
                if error.code == UNSUPPORTED_VERSION_CODE:
                    notes["UNSUPPORTED_TRANSACTION_VERSION"] += 1
                    named = error.refused_version
                    notes[f"REFUSED_VERSION_{'UNKNOWN' if named is None else named}"] += 1
                else:
                    notes["TRANSACTION_REFUSED"] += 1
                continue
            item.fetched.add(entry.signature)
            if result is None:
                not_found += 1
                continue
            found, decoded_notes = trades_from_transaction(
                result,
                mint=item.mint,
                received_at=self._wall(),
                is_fixture=self.is_fixture,
                max_version=self.config.max_transaction_version,
            )
            notes.update(decoded_notes)
            events.extend(found)
            if self.config.event_details and len(details) < MAX_EVENT_DETAILS:
                more = event_details_from_transaction(result, mint=item.mint)
                details.extend(more[: MAX_EVENT_DETAILS - len(details)])
                notes.update(
                    "MAYHEM_PARAMS_EVENT" for entry in more if entry["name"] == MAYHEM_PARAMS_EVENT
                )
        stored = await self._store_trades(item.launch_id, events)
        fetched = sum(1 for entry in chosen if entry.signature in item.fetched)
        complete = (
            not truncated
            and fetched == len(ok)
            and not_found == 0
            and notes["DECODE_ERROR"] == 0
            and notes["TRANSACTION_MALFORMED"] == 0
            and notes["UNSUPPORTED_TRANSACTION_VERSION"] == 0
            and notes["UNSUPPORTED_VERSION_IN_ANSWER"] == 0
            and notes["TRANSACTION_REFUSED"] == 0
        )
        version_gaps = (
            notes["UNSUPPORTED_TRANSACTION_VERSION"] + notes["UNSUPPORTED_VERSION_IN_ANSWER"]
        )
        end = self._wall()
        gaps = []
        if truncated:
            gaps.append(tradeflow.CoverageGap(start, end, "PAGE_TRUNCATED"))
        if not complete and not truncated:
            gaps.append(tradeflow.CoverageGap(start, end, "SAMPLED"))
        if version_gaps and self.config.market_first:
            # v4: the version gap is named apart (a v1–v3 window keeps its gaps).
            gaps.append(tradeflow.CoverageGap(start, end, "UNSUPPORTED_VERSION"))
        flow = tradeflow.normalize(
            await self._trade_events(item.launch_id), covered_from=start, covered_to=end, gaps=gaps
        )
        metrics = tradeflow.window_metrics(
            flow, start, end, known_at=end, creator=None if record is None else record.creator
        )
        metrics |= {
            "signatures": {
                "basis": "MEASURED",
                "seen": len(page),
                "failed": sum(1 for entry in page if entry.failed),
                "successful_new": len(ok),
                "page_limit": self.config.signature_page,
                "page_truncated": truncated,
                "note": "signatures touching the curve account (trades and any other "
                "instruction); a full page means earlier ones may be missing",
            },
            "transactions": {
                "allowed_by_budget": allowed,
                "fetched": fetched,
                "not_found": not_found,
                "decode": dict(sorted(notes.items())),
                "coverage_ratio": None if not ok else str(Decimal(fetched) / Decimal(len(ok))),
            },
            "window_offset_seconds": task.offset,
        }
        observation = window_observation(complete=complete, successful=len(ok))
        mix = trade_mix(
            events, creation=creation, creator=None if record is None else record.creator
        )
        variant = curve_variant_of(curve_before)
        metrics |= {
            "observation": observation,
            "curve_variant": variant,
            "trade_mix": dict(sorted(mix.items())),
            "selection": {
                "rule": self.config.trade_selection,
                "catch_up": task.label == CATCH_UP,
                "creation_in_page": creation is not None
                and any(entry.signature == creation for entry in ok),
                "creation_left_out": creation_left,
                "chosen": len(chosen),
            },
            "versions": {
                "decodable": [
                    str(item) for item in decodable_versions(self.config.max_transaction_version)
                ],
                "decoded": {
                    key.removeprefix("TX_VERSION_"): value
                    for key, value in sorted(notes.items())
                    if key.startswith("TX_VERSION_")
                },
                "refused": {
                    key.removeprefix("REFUSED_VERSION_"): value
                    for key, value in sorted(notes.items())
                    if key.startswith("REFUSED_VERSION_")
                },
                "unsupported_in_answer": notes["UNSUPPORTED_VERSION_IN_ANSWER"],
            },
        }
        self.report.observations[observation] += 1
        self.report.trade_mix.update(
            f"{variant}:{kind}" for kind, n in mix.items() for _ in range(n)
        )
        if curve_before is not None:
            metrics["curve_before"] = curve_before
        if self.config.event_details:
            metrics["events"] = {
                "basis": "MEASURED",
                "note": "pump.fun events of the fetched transactions, in order; trade "
                "details from the full TradeEvent layout; an event the pinned layouts do "
                "not decode keeps its name, digest and (mayhem parameters) raw body",
                "items": details,
                "truncated": len(details) >= MAX_EVENT_DETAILS,
            }
        await self._window(item, start, end, complete=complete, metrics=metrics)
        item.last_trade_end = end
        item.reserves_at_last_trade = await self._latest_reserves(item.launch_id, None)
        self.report.trades_stored += stored
        self.report.trade_decode.update(notes)
        self.report.windows["COMPLETE" if complete else "INCOMPLETE"] += 1
        state = "DONE" if complete else "PARTIAL"
        reason = None
        if not complete:
            reason = (
                "PAGE_TRUNCATED"
                if truncated
                else "SAMPLED"
                if fetched < len(ok)
                else "UNSUPPORTED_VERSION"
                if version_gaps and self.config.market_first
                else "DECODE"
            )
        return state, reason, {"signatures": len(page), "fetched": fetched, "trades": stored}

    async def _latest_curve(
        self, launch_id: UUID, since: datetime
    ) -> tuple[tuple[int, int], datetime] | None:
        """v5: the virtual reserves of the newest decoded curve read at or after
        `since`, with the instant of that read."""
        query = (
            select(account_snapshots.c.facts, account_snapshots.c.read_at)
            .where(account_snapshots.c.launch_id == launch_id)
            .where(account_snapshots.c.kind == "CURVE")
            .where(account_snapshots.c.status == "DECODED")
            .order_by(account_snapshots.c.read_at.desc())
            .limit(1)
        )
        async with self.sessions() as session:
            row = (await session.execute(query)).first()
        if row is None or _aware(row.read_at) < since:
            return None
        facts = row.facts or {}
        try:
            reserves = (int(facts["virtual_quote_reserves"]), int(facts["virtual_token_reserves"]))
        except (KeyError, TypeError, ValueError):
            return None
        return reserves, _aware(row.read_at)

    def _allowed_contiguous(self, task: DepthTask) -> int:
        """v5: transactions this window may read now: the paced headroom (this
        window's own reservation included, what it already spent excluded), the
        request cap and the per-window bound."""
        credits, requests = self.available(task)
        share = max(0, credits) // HELIUS_RESERVED_CREDITS["getTransaction"]
        return max(0, min(self.config.max_transactions, share, requests))

    async def _trades_contiguous(self, task: DepthTask) -> tuple[str, str | None, dict[str, Any]]:
        """depth-runner-v5: read the curve's signatures in chain order, completely.

        The window starts where the launch's proven coverage ends (the catch-up
        60 s before its detection). With nothing listed and unread, it asks for
        one page since the newest signature seen (`until`); the page's
        successful signatures not read yet join the backlog, in chain order.
        Then it reads the backlog from its oldest signature, as many as the
        paced budget admits, ending at a slot boundary. What was read is one
        COMPLETE window up to the proven end; whatever stays listed and unread
        is a gap (`BACKLOG`) up to now, read first by the next window without a
        new page. Nothing is sampled, nothing skipped, nothing read twice.

        The launch is dropped (no trade window any more, `FOCUS_DROPPED_*`)
        when its page is full (earlier signatures unlisted), when its backlog
        exceeds `focus_backlog_transactions`, or when a transaction of its chain
        cannot be read and decoded (a hole: the flow since detection can never
        be complete again). Every decision uses only what this window has read.
        """
        item = self.followed[task.launch_id]
        if item.focus is not None:
            return "NOT_APPLICABLE", item.focus, {}
        start = item.covered_to or item.detected_at - timedelta(seconds=60)
        curve_before: dict[str, Any] | None = None
        if self.config.window_curve_reads:
            curve_before = await self._window_curve(task, item)
        record = await self._launch(item.launch_id)
        creation = None if record is None else record.first_signature
        creator = None if record is None else record.creator
        variant = curve_variant_of(curve_before)
        # Net flow zero: nothing listed is unread and our own decoded curve read
        # after the proven end shows the reserves of the previous window's end.
        # Trades are UNKNOWN (a round trip leaves the reserves as they were);
        # the proven end does not move, so the next read window covers it again.
        fresh = curve_before is None or curve_before.get("status") == "DECODED"
        if fresh and not item.backlog and item.covered_to is not None:
            latest = await self._latest_curve(item.launch_id, item.covered_to)
            if (
                latest is not None
                and item.reserves_at_last_trade is not None
                and latest[0] == item.reserves_at_last_trade
                and latest[1] > start
            ):
                await self._window(
                    item,
                    start,
                    latest[1],
                    complete=False,
                    metrics={
                        "rules": tradeflow.RULES_VERSION,
                        "basis": "DERIVED",
                        "trades": None,
                        "curve_unchanged": True,
                        "observation": OBSERVATION_NET_ZERO,
                        "curve_variant": variant,
                        "note": "curve reserves unchanged since the previous window, up to "
                        "our curve read: no request; trades UNKNOWN (not zero)",
                        "contiguous": {"covered_to": item.covered_to.isoformat()},
                    }
                    | ({} if curve_before is None else {"curve_before": curve_before}),
                )
                self.report.windows["SKIPPED_NO_CHANGE"] += 1
                self.report.observations[OBSERVATION_NET_ZERO] += 1
                return "SKIPPED_NO_CHANGE", "CURVE_RESERVES_UNCHANGED", {}
        page_info: dict[str, Any] | None = None
        if not item.backlog:
            asked = self._wall()
            answer = await self._call(
                task,
                "getSignaturesForAddress",
                self.rpc.get_signatures_for_address(
                    item.curve,
                    until=item.newest_signature,
                    limit=self.config.signature_page,
                    commitment=READ_COMMITMENT,
                ),
            )
            try:
                page = signature_page(answer, limit=self.config.signature_page)
            except ValueError:
                self.report.errors["SIGNATURES_MALFORMED"] += 1
                return "PROVIDER_ERROR", "SIGNATURES_MALFORMED", {}
            truncated = len(page) >= self.config.signature_page
            if page:
                item.newest_signature = page[0].signature
            item.backlog, repeated = merge_backlog(item.backlog, page, item.fetched)
            late = [
                entry
                for entry in item.backlog
                if item.covered_to is not None
                and entry.block_time is not None
                and entry.block_time < item.covered_to
            ]
            if late:
                # Listed only now, though older than a proven end: this window
                # starts that early again (counted, never skipped).
                self.report.late_confirmed += len(late)
                start = min(start, min(entry.block_time for entry in late if entry.block_time))
            bound = max(asked - CONFIRMATION_MARGIN, start)
            if page and page[0].block_time is not None:
                bound = max(bound, page[0].block_time)
            item.backlog_bound = bound
            page_info = {
                "basis": "MEASURED",
                "seen": len(page),
                "failed": sum(1 for entry in page if entry.failed),
                "listed_new": len(item.backlog),
                "listed_again": repeated,
                "late_confirmed": len(late),
                "page_limit": self.config.signature_page,
                "page_truncated": truncated,
                "asked_at": asked.isoformat(),
            }
            if truncated:
                self._drop(item, FOCUS_DROPPED_PAGE_TRUNCATED)
            elif len(item.backlog) > self.config.focus_backlog_transactions:
                self._drop(item, FOCUS_DROPPED_BACKLOG)
        listed = list(item.backlog)
        allowed = 0 if item.focus is not None else self._allowed_contiguous(task)
        planned = contiguous_prefix(listed, allowed)
        events: list[tradeflow.TradeEvent] = []
        notes: Counter[str] = Counter()
        read = 0
        hole: str | None = None
        for entry in listed[:planned]:
            if not self._rate_admits({"getTransaction": 1}):
                notes["RATE_DEFERRED"] += 1
                break
            item.fetched.add(entry.signature)
            try:
                result = await self._call(
                    task,
                    "getTransaction",
                    self.rpc.get_transaction(
                        entry.signature,
                        commitment=READ_COMMITMENT,
                        max_supported_version=self.config.max_transaction_version,
                    ),
                )
            except RpcError as error:
                if error.fatal:
                    await self._store_trades(item.launch_id, events)
                    raise
                if error.code == UNSUPPORTED_VERSION_CODE:
                    named = error.refused_version
                    notes[f"REFUSED_VERSION_{'UNKNOWN' if named is None else named}"] += 1
                    hole = "UNSUPPORTED_VERSION"
                else:
                    notes["TRANSACTION_REFUSED"] += 1
                    hole = "TRANSACTION_REFUSED"
                break
            if result is None:
                notes["NOT_FOUND"] += 1
                hole = "NOT_FOUND"
                break
            found, decoded_notes = trades_from_transaction(
                result,
                mint=item.mint,
                received_at=self._wall(),
                is_fixture=self.is_fixture,
                max_version=self.config.max_transaction_version,
            )
            notes.update(decoded_notes)
            unreadable = [name for name in CHAIN_HOLE_NOTES if decoded_notes[name]]
            if unreadable:
                hole = unreadable[0]
                break
            events.extend(found)
            read += 1
        if page_info is None:
            self.report.backlog_reads += read
        item.backlog = listed[read + (1 if hole else 0) :]
        if hole is not None:
            self._drop(item, FOCUS_DROPPED_HOLE)
        stored = await self._store_trades(item.launch_id, events)
        end = self._wall()
        everything = read == len(listed) and hole is None and item.focus is None
        proven = item.backlog_bound if everything else proven_end(listed, read)
        if proven is not None and proven > end:
            proven = end
        all_events = await self._trade_events(item.launch_id)
        details: dict[str, Any] = {
            "rule": TRADE_SELECTION_CONTIGUOUS,
            "catch_up": task.label == CATCH_UP,
            "start": start.isoformat(),
            "listed_before": len(listed),
            "allowed_by_budget": allowed,
            "planned": planned,
            "read": read,
            "backlog_after": len(item.backlog),
            "hole": hole,
            "proven_end": None if proven is None else proven.isoformat(),
            "proven_end_basis": "PAGE" if everything else "FIRST_UNREAD_BLOCK_TIME",
            "focus": item.focus,
            "creation_in_listing": creation is not None
            and any(entry.signature == creation for entry in listed),
        }
        versions = {
            "decodable": [
                str(value) for value in decodable_versions(self.config.max_transaction_version)
            ],
            "decoded": {
                key.removeprefix("TX_VERSION_"): value
                for key, value in sorted(notes.items())
                if key.startswith("TX_VERSION_")
            },
            "refused": {
                key.removeprefix("REFUSED_VERSION_"): value
                for key, value in sorted(notes.items())
                if key.startswith("REFUSED_VERSION_")
            },
            "unsupported_in_answer": notes["UNSUPPORTED_VERSION_IN_ANSWER"],
        }
        mix = trade_mix(events, creation=creation, creator=creator)
        common: dict[str, Any] = {
            "curve_variant": variant,
            "trade_mix": dict(sorted(mix.items())),
            "contiguous": details,
            "transactions": {
                "allowed_by_budget": allowed,
                "fetched": read + (1 if hole else 0),
                "decode": dict(sorted(notes.items())),
            },
            "versions": versions,
            "window_offset_seconds": task.offset,
        }
        if page_info is not None:
            common["signatures"] = page_info
        if curve_before is not None:
            common["curve_before"] = curve_before
        complete_part = proven is not None and proven > start
        if complete_part:
            assert proven is not None
            flow = tradeflow.normalize(all_events, covered_from=start, covered_to=proven)
            metrics = (
                tradeflow.window_metrics(
                    flow, start, proven, known_at=self._wall(), creator=creator
                )
                | common
            )
            observation = OBSERVATION_COMPLETE if read else OBSERVATION_NO_ACTIVITY
            metrics["observation"] = observation
            # Known when it was proven (now), not at its proven end: the chain
            # up to `proven` was read after it, and the export must not date
            # the coverage earlier than the reads that established it.
            await self._window(
                item, start, proven, complete=True, metrics=metrics, known_at=self._wall()
            )
            item.covered_to = proven
            self.report.observations[observation] += 1
            self.report.windows["COMPLETE"] += 1
        rest_from = proven if complete_part and proven is not None else start
        # Listed and not read (or no longer to be read): a gap up to now. A
        # listing read completely whose proven end is not past the start yet
        # leaves no row: the next window covers that time.
        unread = bool(item.backlog) or hole is not None or item.focus is not None
        if unread and end > rest_from:
            reason: tradeflow.GapReason = (
                "PAGE_TRUNCATED"
                if page_info is not None and page_info["page_truncated"]
                else "UNSUPPORTED_VERSION"
                if hole == "UNSUPPORTED_VERSION"
                else "CHAIN_HOLE"
                if hole is not None
                else "BACKLOG"
            )
            gaps = [tradeflow.CoverageGap(rest_from, end, reason)]
            flow = tradeflow.normalize(all_events, covered_from=start, covered_to=end, gaps=gaps)
            metrics = (
                tradeflow.window_metrics(
                    flow, rest_from, end, known_at=self._wall(), creator=creator
                )
                | common
            )
            metrics["observation"] = OBSERVATION_PARTIAL
            await self._window(
                item, rest_from, end, complete=False, metrics=metrics, known_at=self._wall()
            )
            self.report.observations[OBSERVATION_PARTIAL] += 1
            self.report.windows["INCOMPLETE"] += 1
        item.last_trade_end = end
        item.reserves_at_last_trade = await self._latest_reserves(item.launch_id, None)
        self.report.trades_stored += stored
        self.report.trade_decode.update(notes)
        self.report.trade_mix.update(
            f"{variant}:{kind}" for kind, n in mix.items() for _ in range(n)
        )
        if item.focus is not None:
            return "PARTIAL", item.focus, {"read": read, "trades": stored}
        if unread:
            return "PARTIAL", GAP_BACKLOG, {"read": read, "trades": stored}
        return "DONE", None, {"read": read, "trades": stored}

    async def _store_trades(self, launch_id: UUID, events: list[tradeflow.TradeEvent]) -> int:
        if not events:
            return 0
        async with self.sessions.begin() as session:
            for event in events:
                await session.execute(
                    insert(schema_v4.trade_observations).values(
                        id=uuid4(),
                        launch_id=launch_id,
                        run_id=self.run_id,
                        signature=event.signature,
                        event_index=event.event_index,
                        slot=event.slot,
                        side=event.side,
                        trader=event.trader,
                        base_raw=event.base_raw,
                        quote_raw=event.quote_raw,
                        virtual_quote_reserves=event.virtual_quote_reserves,
                        virtual_token_reserves=event.virtual_token_reserves,
                        occurred_at=event.occurred_at,
                        occurred_at_basis=event.occurred_at_basis,
                        received_at=event.received_at,
                        source=event.source,
                        basis=event.basis,
                        commitment=event.commitment,
                        payload_sha256=event.payload_sha256,
                        is_fixture=self.is_fixture,
                    )
                )
        return len(events)

    async def _trade_events(self, launch_id: UUID) -> list[tradeflow.TradeEvent]:
        table = schema_v4.trade_observations
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(table)
                    .where(table.c.launch_id == launch_id)
                    .where(table.c.run_id == self.run_id)
                )
            ).mappings()
            out = []
            for row in rows:
                out.append(
                    tradeflow.TradeEvent(
                        launch_key=str(launch_id),
                        signature=row["signature"],
                        event_index=row["event_index"],
                        slot=row["slot"],
                        side=row["side"],
                        trader=row["trader"],
                        base_raw=int(row["base_raw"]),
                        quote_raw=None if row["quote_raw"] is None else int(row["quote_raw"]),
                        occurred_at=None
                        if row["occurred_at"] is None
                        else _aware(row["occurred_at"]),
                        received_at=_aware(row["received_at"]),
                        source=row["source"],
                        basis=row["basis"],
                        commitment=row["commitment"],
                        payload_sha256=row["payload_sha256"],
                        virtual_quote_reserves=None
                        if row["virtual_quote_reserves"] is None
                        else int(row["virtual_quote_reserves"]),
                        virtual_token_reserves=None
                        if row["virtual_token_reserves"] is None
                        else int(row["virtual_token_reserves"]),
                        occurred_at_basis=row["occurred_at_basis"],
                    )
                )
        return out

    async def _window(
        self,
        item: Followed,
        start: datetime,
        end: datetime,
        *,
        complete: bool,
        metrics: dict[str, Any],
        known_at: datetime | None = None,
    ) -> None:
        # Two windows of one launch run in the same second (a deferred window
        # and the next one due) derive the same unchanged window: it is one
        # window, recorded once. (Under PILOT02's rules the second insert broke
        # the unique key and ended the run; found by the load simulation.)
        identity = (item.launch_id, start, end)
        if identity in self._windows_recorded:
            self.report.windows["SAME_WINDOW_ONCE"] += 1
            return
        self._windows_recorded.add(identity)
        async with self.sessions.begin() as session:
            await session.execute(
                insert(schema_v4.trade_windows).values(
                    id=uuid4(),
                    launch_id=item.launch_id,
                    window_start=start,
                    window_end=end,
                    known_at=end if known_at is None else known_at,
                    rules_version=tradeflow.RULES_VERSION,
                    complete=complete,
                    metrics=metrics,
                    computed_at=self._wall(),
                )
            )

    async def _wallet(self, task: DepthTask) -> tuple[str, str | None, dict[str, Any]]:
        wallet = task.subject
        depth = task.depth or 0
        if wallet is None or not _is_address(wallet):
            return "NOT_APPLICABLE", "NO_WALLET", {}
        if wallet in self._expanded:
            self.report.funding["ALREADY_EXPANDED"] += 1
            return "NOT_APPLICABLE", "ALREADY_EXPANDED_IN_THIS_RUN", {"wallet": wallet}
        self._expanded.add(wallet)
        answer = await self._call(
            task,
            "getSignaturesForAddress",
            self.rpc.get_signatures_for_address(
                wallet, until=None, limit=self.config.signature_page, commitment=READ_COMMITMENT
            ),
        )
        try:
            page = signature_page(answer, limit=self.config.signature_page)
        except ValueError:
            self.report.errors["SIGNATURES_MALFORMED"] += 1
            return "PROVIDER_ERROR", "SIGNATURES_MALFORMED", {}
        complete = len(page) < self.config.signature_page
        row: dict[str, Any] = {
            "history_signatures": len(page),
            "history_failed": sum(1 for entry in page if entry.failed),
            "history_complete": complete,
            "oldest_signature": page[-1].signature if page else None,
            "oldest_block_time": page[-1].block_time if page else None,
            "newest_block_time": page[0].block_time if page else None,
        }
        funding: dict[str, Any] | None = None
        coverage = "HISTORY_TRUNCATED"
        read: list[str] = []
        refused: list[str] = []
        if complete and page:
            coverage = "NO_FUNDING_IN_OLDEST"
            for entry in list(reversed(page))[: self.config.funding_transactions]:
                if entry.failed:
                    continue
                try:
                    result = await self._call(
                        task,
                        "getTransaction",
                        # Version 0 here in every runner: the wallet decoder
                        # (funding edges) is not verified for version 1, so a
                        # version-1 funding stays FUNDING_UNREADABLE, never
                        # NO_FUNDING_IN_OLDEST.
                        self.rpc.get_transaction(entry.signature, commitment=READ_COMMITMENT),
                    )
                except RpcError as error:
                    if error.fatal:
                        raise
                    # Unreadable (e.g. a newer transaction version): the
                    # funding search over the oldest transactions is incomplete.
                    refused.append(error.code[:40])
                    coverage = "FUNDING_UNREADABLE"
                    continue
                read.append(entry.signature)
                if result is None:
                    continue
                funding = funding_from_transaction(
                    result, wallet=wallet, received_at=self._wall(), is_fixture=self.is_fixture
                )
                if funding is not None:
                    coverage = "FUNDING_FOUND"
                    break
            if funding is None and refused:
                coverage = "FUNDING_UNREADABLE"
        elif complete:
            coverage = "NO_HISTORY"
        self.report.funding[coverage] += 1
        async with self.sessions.begin() as session:
            await session.execute(
                insert(schema_v4.wallet_funding).values(
                    id=uuid4(),
                    run_id=self.run_id,
                    launch_id=task.launch_id,
                    wallet=wallet,
                    depth=depth,
                    role="CREATOR" if depth == 0 else "FUNDER",
                    funder=None if funding is None else funding["funder"],
                    funding_signature=None if funding is None else funding["signature"],
                    funding_slot=None if funding is None else funding["slot"],
                    funding_block_time=None if funding is None else funding["block_time"],
                    funding_lamports=None if funding is None else funding["lamports"],
                    relation=None if funding is None else funding["relation"],
                    coverage=coverage,
                    basis="MEASURED",
                    recorded_at=self._wall(),
                    detail={
                        "transactions_read": read,
                        "transactions_refused": refused,
                        "page_limit": self.config.signature_page,
                        "note": "a full page is a truncated history: its oldest entry is not "
                        "the first transaction, so no funding is searched",
                    },
                    **row,
                )
            )
        if (
            funding is not None
            and depth < self.config.creator_depth
            and funding["funder"] not in self._expanded
        ):
            item = self.followed[task.launch_id]
            await self._enqueue(self._wallet_task(item, funding["funder"], depth + 1))
        state = "DONE" if coverage in ("FUNDING_FOUND", "NO_HISTORY") else "PARTIAL"
        return state, None if state == "DONE" else coverage, {"wallet": wallet, "depth": depth}

    # -- the end -------------------------------------------------------------------------

    async def finalize(self) -> None:
        """Database only: every task still queued is recorded as never run."""
        now = self._wall()
        self._finalizing = True
        if self.config.contiguous:
            for item in self.followed.values():
                if item.focus is None:
                    self.report.focus["FOCUS_KEPT_TO_END"] += 1
        for task in sorted(self.queue, key=lambda item: item.priority):
            if task.due_at >= self.window_end or now < task.due_at:
                await self._finish(task, "WINDOW_CLOSED", "DUE_AFTER_PROVIDER_WINDOW", {})
            else:
                await self._finish(task, "MISSED_DEADLINE", "NOT_STARTED_BEFORE_STOP", {})
        self.queue.clear()


__all__ = [
    "DECODABLE_TRANSACTION_VERSIONS",
    "VERIFIED_TRANSACTION_VERSIONS",
    "decodable_versions",
    "OBSERVATION_COMPLETE",
    "OBSERVATION_NET_ZERO",
    "OBSERVATION_NO_ACTIVITY",
    "OBSERVATION_PARTIAL",
    "RUNNER_VERSION",
    "RUNNER_VERSION_V4",
    "SELECTION_RULE",
    "TRADE_DISCRIMINATOR",
    "TRADE_SELECTION_MARKET_FIRST",
    "TRADE_SELECTION_OLDEST_FIRST",
    "DepthCollector",
    "DepthConfig",
    "DepthRefused",
    "DepthReport",
    "DepthTask",
    "Followed",
    "SignatureInfo",
    "choose_signatures",
    "curve_variant_of",
    "funding_from_transaction",
    "signature_page",
    "spread",
    "trade_mix",
    "trades_from_transaction",
    "window_observation",
]
