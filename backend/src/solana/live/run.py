"""Command line for the Solana observer.

    uv run python -m src.solana.live.run migrate
    uv run python -m src.solana.live.run fixture --duration 600 --speed 1
    uv run python -m src.solana.live.run live --duration 1800     # needs approval 01
    uv run python -m src.solana.live.run discovery-fixture --duration 120 --speed 1
    uv run python -m src.solana.live.run discovery-live --duration 4560  # needs approval 04
    uv run python -m src.solana.live.run depth-fixture --duration 260
    uv run python -m src.solana.live.run stop
    uv run python -m src.solana.live.run status
    uv run python -m src.solana.live.run budgets
    uv run python -m src.solana.live.run quality-replay [--dry-run]  # offline, a DB copy

`quality-replay` re-assesses launch and outcome quality of a recorded database
**copy** (no network module is loaded, no provider is called) and prints the
before/after report. It reads its own variable `SOLANA_REPLAY_DATABASE_URL`,
never the observer's: the database name must mark it as a copy (contain
`replay` or `copy`) and differ from `SOLANA_DISCOVERY_DATABASE_URL`. It writes
only the schema-v3 quality tables; a recording at an older schema (LIVE01 v1,
LIVE02 v2) is refused for writing, and `--dry-run` reads it inside READ ONLY
transactions instead.

Every command uses `SOLANA_DISCOVERY_DATABASE_URL` (a Solana-named database
without Robinhood migration state; see `src.solana.persistence`).

`fixture` replays the labelled synthetic pump.fun stream through the live code
path; it opens no network connection. `live` is the only command that can
reach a provider, and it refuses to start unless

- `SOLANA_LIVE_OBSERVATION_APPROVAL` equals the approved order id
  (`RH_SOLANA_LIVE_OBSERVATION_01`), and
- `SOLANA_RPC_HTTP_URL` (https) and `SOLANA_RPC_WS_URL` (wss) are set.

`discovery-live` (cost-optimised discovery) ran once, under
`RH_SOLANA_LIVE_OBSERVATION_02` (LIVE02, 2026-12-06). That approval is
**consumed** like approval 01: no further run starts under it, on any
database (a fresh database would otherwise open a fresh run budget for the
same key, multiplying one approval).

A live discovery approval is a `DiscoveryApproval`: one run, fixed in code
with everything it may do. `RH_SOLANA_LIVE_OBSERVATION_03` (LIVE03) was open
for exactly one run of at most 3600 s on `solana_discovery_live02`, with a
run budget of 1500 Helius credits and 1500 Helius requests (every attempt,
retries included), at most 5 attempts per second and 2 at a time, at most
100 reserved credits in any 300 s, only the four enrichment methods, and
PumpPortal at most 10 000 messages, 20 MB and 20 reconnects. Reaching any
of them ends the run. The approval refuses before any database or network
is touched when the key, the database name, the duration or the https URL
do not match; the run itself refuses (before anything is sent) when its
database already recorded a run under the key. That run took place on
2026-12-11, and LIVE03 is consumed: no approval is open for `discovery-live`
now, and a new run needs a new order with its own key.

`RH_SOLANA_LIVE_OBSERVATION_04` (LIVE04) is the evidence-depth collection
(`src.solana.live.depth`): one run of at most 4560 s on the fresh database
`solana_discovery_live04` (schema 4, holding no observation before), with
PumpPortal discovery for 2700 s and follow-ups of at most 1800 s per launch,
at most 60 followed launches, a run budget of 18 000 reserved Helius credits
and 6 000 requests (every attempt counted), at most 2 000 reserved credits in
any 300 s, 5 attempts per second, 2 at a time, five read methods (the four
enrichment methods and `getSignaturesForAddress`), and the first HTTP 429
ends the run. Before anything is sent it also requires: the code it runs is
the commit the operator names (`SOLANA_LIVE_CODE_SHA`, equal to `git HEAD`,
no tracked change), no other provider consumer runs on this machine, and a
claim of the approval that exists nowhere yet — a marker file on this machine
(created exclusively) and a row in the database's
`solana_depth_approval_claims` (unique key), both naming the run id, code
version, database identity, provider hosts, limits digest and duration.

Approval keys are never reused; each approval has its own run budget on top
of the Helius/PumpPortal day and month budgets in `src.solana.live.costs`.

`discovery-live --identity-file PATH` makes the observer write its own
identity (pid, process start, approval key, `RunDeadlines`) to PATH as soon as
its window starts, for `python -m src.solana.live.watchdog` (see
docs/solana-observer-watchdog.md). PATH must not exist yet; it is never
overwritten.

URLs are never printed or stored beyond scheme and host (they may carry an
API key). A run stops at its duration, on SIGINT/SIGTERM, when the stop file
appears (`stop` creates it) or when any budget limit is reached.
"""

import argparse
import asyncio
import hashlib
import json
import os
import pwd
import signal
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.live.budget import BudgetLimits
from src.solana.live.codeversion import CodeVersionRefused
from src.solana.live.codeversion import code_version as _code_version
from src.solana.live.combined import (
    CombinedConfig,
    CombinedMode,
    CombinedObserver,
    CombinedRefused,
)
from src.solana.live.costs import PeriodLimits, Provider
from src.solana.live.deadlines import RunDeadlines
from src.solana.live.depth import (
    TRADE_SELECTION_CONTIGUOUS,
    TRADE_SELECTION_MARKET_FIRST,
    DepthConfig,
)
from src.solana.live.depth_fixture import DepthHeliusFixturePort
from src.solana.live.enrichment import EnrichmentCaps
from src.solana.live.fixture import FixtureHttpPort, FixtureWsPort, build_scenario
from src.solana.live.ladder import LADDER_RULE, LadderConfig
from src.solana.live.ledger import ledger_rows
from src.solana.live.observer import Observer, ObserverConfig, ObserverMode
from src.solana.live.pilot import PilotOutput, PilotRefused
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.pumpportal_fixture import HeliusFixturePort, PumpPortalFixturePort
from src.solana.live.pumpportal_fixture import build_scenario as build_discovery_scenario
from src.solana.live.sharedguard import SHARED_LEDGER_VERSION
from src.solana.live.state import LedgerRefused
from src.solana.live.views import Views
from src.solana.live.watchdog import (
    IdentityError,
    ProcessReader,
    check_identity_target,
    read_process,
    write_identity,
)
from src.solana.persistence import (
    MIGRATIONS,
    IsolationError,
    MigrationRefused,
    assert_isolated,
    create_engine,
    database_url,
    holds_observations,
    migrate,
    schema_version,
)

APPROVAL_ENV: Final = "SOLANA_LIVE_OBSERVATION_APPROVAL"
APPROVED_ORDER: Final = "RH_SOLANA_LIVE_OBSERVATION_01"
HTTP_URL_ENV: Final = "SOLANA_RPC_HTTP_URL"
WS_URL_ENV: Final = "SOLANA_RPC_WS_URL"
STOP_DIR: Final = Path(tempfile.gettempdir()) / f"rh-solana-observer-{os.getuid()}"
MAX_LIVE_DURATION: Final = 1_800
DISCOVERY_APPROVED_ORDER: Final = "RH_SOLANA_LIVE_OBSERVATION_02"
# The longest provider window any discovery approval may have (LIVE04: 45 min
# discovery, 30 min follow-up, 1 min margin).
MAX_DISCOVERY_LIVE_DURATION: Final = 4_560
# Approval 02's own caps for its whole lifetime (all its runs together).
LIVE02_RUN_LIMITS: Final = {
    Provider.HELIUS_FREE: PeriodLimits(credits=5_000, requests=4_000),
    Provider.PUMPPORTAL_FREE: PeriodLimits(
        credits=0, ws_messages=20_000, ws_bytes=50_000_000, reconnects=20
    ),
}
LIVE03_APPROVAL: Final = "RH_SOLANA_LIVE_OBSERVATION_03"
LIVE04_APPROVAL: Final = "RH_SOLANA_LIVE_OBSERVATION_04"
LIVE05_APPROVAL: Final = "RH_SOLANA_LIVE_OBSERVATION_05"
# The shared-ledger approval of a discovery run lasts its window plus this
# margin for the start (activation, claim, checks); the run's own deadlines
# end every request long before.
LEDGER_START_MARGIN_SECONDS: Final = 900
# How long the host clock attestation a run makes carries answers without a
# provider `Date`: its window plus a start margin, on its own monotonic clock
# (the shared ledger refuses a wall clock that drifts from it by > 30 s).
ATTESTATION_START_MARGIN_SECONDS: Final = 300


@dataclass(frozen=True)
class PilotOptions:
    """How a continuous pilot reads and reports (PILOT03 onwards; part of its digest).

    The defaults are what PILOT01 and PILOT02 ran with (their digests carry no
    such document)."""

    snapshot_seconds: float = 60.0
    status_seconds: float = 15.0
    merged_reads: bool = False
    mint_refresh_seconds: float | None = None
    finality_seconds: float | None = None
    baseline_credits_per_hour: float = 0.0
    routine_floor_credits: int = 0

    def document(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in sorted(self.__dataclass_fields__)}

    def combined(self) -> dict[str, Any]:
        """As CombinedConfig fields (the same names)."""
        return self.document()


@dataclass(frozen=True)
class DiscoveryApproval:
    """One approved live discovery run, and everything it may do."""

    key: str
    database: str  # the one database the run may write (its name)
    max_duration_seconds: float
    run_limits: Mapping[Provider, PeriodLimits]  # the approval's whole budget
    allowed_methods: frozenset[str]
    helius_attempts_per_second: int
    helius_credit_rate: tuple[int, float]  # (credits, seconds), trailing window
    # The database must already hold a stopped run under this key: it names
    # the one database the approval was given for, not merely its name.
    predecessor_key: str | None = None
    # The evidence-depth collection this run carries (None: discovery only).
    depth: DepthConfig | None = None
    # The database's exact schema version, and whether it must hold no
    # observation at all before the run (a fresh database).
    schema_version: int | None = None
    fresh_database: bool = False
    # The first HTTP 429 ends the run (no retry series).
    stop_on_rate_limited: bool = False
    # No other provider consumer may run on this machine.
    exclusive: bool = False
    # The run claims the approval in its database too, bound to the code
    # version (`SOLANA_LIVE_CODE_SHA` = git HEAD), database identity, provider
    # hosts, limits and duration.
    bind_claim: bool = False
    # Every Helius attempt also books the shared budget ledger (consumer
    # DISCOVERY, an approval of the same key there, claimed by the run) and
    # every answer's provider clock is judged against an attested host clock
    # (`src.solana.live.sharedguard`).
    shared_ledger: bool = False
    # The continuous pilot: the frugal ladder chooses what is read and followed,
    # and the run writes its pilot directory (`src.solana.live.pilot`).
    ladder: LadderConfig | None = None
    caps: EnrichmentCaps | None = None
    # At most this many consecutive PumpPortal connections before the first
    # protocol-conformant event (None: no start gate, the reconnect cap only).
    start_attempts: int | None = None
    # The shared-ledger approval must have been activated at most this many
    # seconds before the run starts (None: no bound).
    max_activation_age_seconds: int | None = None
    # The run starts only on code whose main CI run finished green: the
    # launcher saves `gh run view` JSON for that run, `--main-ci-evidence`.
    require_main_ci: bool = False
    # The order the shared-ledger approval names in its provenance.
    order: str = "RH-LIVE05-AGENT-VALIDATION-01"
    # PILOT03 onwards: snapshot cadence, merged reads, refreshes, pacing shares.
    pilot_options: PilotOptions | None = None


LIVE03: Final = DiscoveryApproval(
    key=LIVE03_APPROVAL,
    database="solana_discovery_live02",
    max_duration_seconds=3_600,
    run_limits=MappingProxyType(
        {
            Provider.HELIUS_FREE: PeriodLimits(credits=1_500, requests=1_500),
            Provider.PUMPPORTAL_FREE: PeriodLimits(
                credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
            ),
        }
    ),
    allowed_methods=frozenset(
        {"getMultipleAccounts", "getSignatureStatuses", "getTokenLargestAccounts", "getTransaction"}
    ),
    helius_attempts_per_second=5,
    helius_credit_rate=(100, 300.0),  # more than 20 credits a minute over 5 minutes
    predecessor_key="RH_SOLANA_LIVE_OBSERVATION_02",  # LIVE03 continues LIVE02's database
)
LIVE04: Final = DiscoveryApproval(
    key=LIVE04_APPROVAL,
    database="solana_discovery_live04",
    max_duration_seconds=4_560,
    run_limits=MappingProxyType(
        {
            Provider.HELIUS_FREE: PeriodLimits(credits=18_000, requests=6_000),
            Provider.PUMPPORTAL_FREE: PeriodLimits(
                credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
            ),
        }
    ),
    allowed_methods=frozenset(
        {
            "getMultipleAccounts",
            "getSignatureStatuses",
            "getTokenLargestAccounts",
            "getTransaction",
            "getSignaturesForAddress",
        }
    ),
    helius_attempts_per_second=5,
    helius_credit_rate=(2_000, 300.0),
    predecessor_key=None,
    depth=DepthConfig(),
    schema_version=4,
    fresh_database=True,
    stop_on_rate_limited=True,
    exclusive=True,
    bind_claim=True,
)
# LIVE05: fewer launches, followed deeper (docs/solana-live05-runner.md).
LIVE05_DEPTH: Final = DepthConfig(
    max_followed=40,
    discovery_seconds=2_700,
    follow_seconds=1_800,
    holder_offsets=(30, 120, 300, 900, 1_800),
    trade_offsets=(60, 120, 180, 300, 600, 900, 1_200, 1_800),
    max_mayhem_targeted=10,
    mayhem_max_age_seconds=120,
    window_curve_reads=True,
    event_details=True,
    creator_due_seconds=30,
)
LIVE05: Final = DiscoveryApproval(
    key=LIVE05_APPROVAL,
    database="solana_discovery_live05",
    max_duration_seconds=4_560,
    run_limits=MappingProxyType(
        {
            Provider.HELIUS_FREE: PeriodLimits(credits=12_500, requests=3_500),
            Provider.PUMPPORTAL_FREE: PeriodLimits(
                credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
            ),
        }
    ),
    allowed_methods=LIVE04.allowed_methods,
    helius_attempts_per_second=5,
    helius_credit_rate=(2_000, 300.0),
    predecessor_key=None,
    depth=LIVE05_DEPTH,
    schema_version=4,
    fresh_database=True,
    stop_on_rate_limited=True,
    exclusive=True,
    bind_claim=True,
    shared_ledger=True,
)
# The continuous observation pilot (docs/continuous-observation-pilot.md): one
# run of at most 115 minutes of provider window (120 with drain, TERM and KILL
# grace), PumpPortal discovery for 90 minutes, the frugal ladder deciding who
# is probed, watched and followed deeply (at most 10 at once), 2 000 reserved
# Helius credits and 1 500 requests for the whole run, 5 attempts a second, at
# most 2 000 reserved credits in any 300 s, and the shared ledger's day plan on
# top. CONSUMED: it had its one run on 2026-12-14 (run
# eb531452-d344-42e1-ad2b-7e461ef63b49, BUDGET_EXHAUSTED:RECONNECTS_EXHAUSTED:
# PumpPortal never connected, no Helius request was sent).
PILOT01_APPROVAL: Final = "RH_SOLANA_CONTINUOUS_PILOT_01"
MAX_PILOT_DURATION: Final = 6_900
PILOT01_DEPTH: Final = DepthConfig(
    max_followed=30,
    discovery_seconds=5_400,
    follow_seconds=1_200,
    holder_offsets=(300, 900),
    trade_offsets=(300, 600, 900, 1_200),
    max_transactions=6,
    creator_depth=1,
    window_curve_reads=True,
    event_details=True,
    creator_due_seconds=330,
    reserve_credits=700,
    reserve_requests=700,
    selection=LADDER_RULE,
)
PILOT01_LADDER: Final = LadderConfig(
    budget_credits=2_000,
    horizon_seconds=6_000,
    deep_follow_seconds=1_200,
    burst_credits=150,
    deep_estimate_credits=120,
    max_active=300,
    max_concurrent_deep=10,
    max_deep_total=30,
)
# The baseline reads of the pilot: no latency samples (getTransaction), two
# holder reads a pass, only for launches the ladder admitted.
PILOT01_CAPS: Final = EnrichmentCaps(holder_reads=2, latency_samples=0)
PILOT01: Final = DiscoveryApproval(
    key=PILOT01_APPROVAL,
    database="solana_continuous_pilot01",
    max_duration_seconds=MAX_PILOT_DURATION,
    run_limits=MappingProxyType(
        {
            Provider.HELIUS_FREE: PeriodLimits(credits=2_000, requests=1_500),
            Provider.PUMPPORTAL_FREE: PeriodLimits(
                credits=0, ws_messages=10_000, ws_bytes=20_000_000, reconnects=20
            ),
        }
    ),
    allowed_methods=LIVE04.allowed_methods,
    helius_attempts_per_second=5,
    helius_credit_rate=(2_000, 300.0),
    predecessor_key=None,
    depth=PILOT01_DEPTH,
    schema_version=4,
    fresh_database=True,
    stop_on_rate_limited=True,
    exclusive=True,
    bind_claim=True,
    shared_ledger=True,
    ladder=PILOT01_LADDER,
    caps=PILOT01_CAPS,
    order="RH-CONTINUOUS-OBSERVATION-PILOT-01",
)
# Order RH-CONTINUOUS-OBSERVATION-PILOT-02: the same pilot on a fresh database,
# with the start corrected after PILOT01 (which never connected): at most 3
# consecutive PumpPortal connections before the first protocol-conformant
# event, the shared-ledger approval activated at most 300 s before the start,
# and the start only on code whose main CI run finished green. The limits are
# PILOT01's. CONSUMED: it had its one run on 2026-12-15 (run
# 58bb9e15-6ecc-48f9-bf04-238a01b4ca71).
PILOT02_APPROVAL: Final = "RH_SOLANA_CONTINUOUS_PILOT_02"
PILOT02: Final = replace(
    PILOT01,
    key=PILOT02_APPROVAL,
    database="solana_continuous_pilot02",
    start_attempts=3,
    max_activation_age_seconds=300,
    require_main_ci=True,
    order="RH-CONTINUOUS-OBSERVATION-PILOT-02",
)
# Order RH-MARKET-INTELLIGENCE-OPTIMIZATION-01 (docs/market-intelligence-
# optimization.md): the continuous pilot after PILOT02's findings, on a fresh
# database, with PILOT02's limits and start contract unchanged. What changes:
# - the ladder (frugal-ladder-v2) paces by the DISCOVERY day plan (10 400
#   credits a day, not the run cap over the run), reads every probe early
#   (90 s) and promotes against the run's paced budget with reservations;
# - the depth collection (depth-runner-v3) plans only what is still reachable
#   at the promotion, with a catch-up trade window at once, and reserves each
#   later window's minimum at its due time (no fixed baseline share, nothing
#   for launches not followed yet);
# - every curve and mint read of a pass is one batched call (ladder checks,
#   outcome snapshots, followed curves); a mint older than 240 s rides along
#   for free, so ATLAS sees a fresh mint; finality batches every 120 s as a
#   routine read; evidence snapshots every 15 s.
# CONSUMED: it had its one run on 2026-12-15 (run
# 649a1dfb-04c9-4cf7-bfb3-77ea3a3c1ff2).
PILOT03_APPROVAL: Final = "RH_SOLANA_CONTINUOUS_PILOT_03"
PILOT03_DEPTH: Final = DepthConfig(
    max_followed=30,
    discovery_seconds=5_400,
    follow_seconds=1_200,
    holder_offsets=(300, 900),
    trade_offsets=(600, 1_200),
    max_transactions=10,
    creator_depth=1,
    window_curve_reads=True,
    event_details=True,
    creator_due_seconds=330,
    reserve_credits=0,
    reserve_requests=50,
    selection=LADDER_RULE,
    late_plan=True,
    catch_up_min_gap_seconds=60,
    reserve_transactions=1,
    curve_in_pass=True,
    window_curve_max_age_seconds=35,
    task_floor_credits=5,
)
PILOT03_LADDER: Final = replace(
    PILOT01_LADDER,
    pace_credits_per_day=10_400,
    early_check_at_seconds=90,
    promote_floor_credits=20,
)
PILOT03_OPTIONS: Final = PilotOptions(
    snapshot_seconds=15,
    status_seconds=10,
    merged_reads=True,
    mint_refresh_seconds=240,
    finality_seconds=120,
    baseline_credits_per_hour=150,
    routine_floor_credits=10,
)
PILOT03: Final = replace(
    PILOT02,
    key=PILOT03_APPROVAL,
    database="solana_continuous_pilot03",
    depth=PILOT03_DEPTH,
    ladder=PILOT03_LADDER,
    order="RH-MARKET-INTELLIGENCE-OPTIMIZATION-01",
    pilot_options=PILOT03_OPTIONS,
)
# Order RH-TRADE-FLOW-RECOVERY-01 (docs/trade-flow-recovery.md). CONSUMED: it
# had its one run on 2026-12-16 (run 11fa0520-fee9-4288-9f40-ff1aacf1d15c,
# order RH-CONTINUOUS-OBSERVATION-PILOT-04). PILOT03's limits, start contract,
# ladder and pilot options unchanged; one change in the depth collection
# (depth-runner-v4): a trade window whose budget does not cover every signature
# of its page spends it on market transactions (newest included, spread evenly)
# instead of the curve's creation, whose creator buy the NEW_TOKEN claim
# already states. The live analyst for it is live-analyst-v2 (causal event
# queue).
PILOT04_APPROVAL: Final = "RH_SOLANA_CONTINUOUS_PILOT_04"
# RH-TRANSACTION-VERSION-RECOVERY-01: trade windows ask for and decode
# version-1 transactions (verified by RH_SOLANA_VERSION_PROBE_01); the same
# requests, the same credits.
PILOT04_DEPTH: Final = replace(
    PILOT03_DEPTH, trade_selection=TRADE_SELECTION_MARKET_FIRST, max_transaction_version=1
)
PILOT04: Final = replace(
    PILOT03,
    key=PILOT04_APPROVAL,
    database="solana_continuous_pilot04",
    depth=PILOT04_DEPTH,
    order="RH-TRADE-FLOW-RECOVERY-01",
)
# Order RH-TRADE-WINDOW-COMPLETENESS-01 (docs/trade-window-completeness.md):
# PREPARED, NOT APPROVED. PILOT04's limits, pace, start contract and pilot
# options unchanged (6 900 s, 1 500 requests, 2 000 reserved credits, the
# DISCOVERY day plan of 10 400 credits, the same per-method reservations).
# Two changes, both in what is followed and how (chosen in the simulation of
# docs/trade-window-completeness.md, section 7, at PILOT04's budget):
# - depth-runner-v5 (`contiguous-complete-v1`): a followed curve's signatures
#   are read in chain order, completely, one window a minute after the
#   catch-up; nothing is sampled. A launch whose unread backlog exceeds 25
#   transactions (or whose page is full, or whose chain has a hole) is no
#   longer read for trades and frees its slot. Windows leave 30 credits of the
#   paced headroom to the routine (PILOT04: 5), so probes keep their breadth;
# - frugal-ladder-v3: at most 3 deep follows at once, each promoted only with
#   at least 10 minutes of its follow-up ahead.
# The selection rule is frozen here before PILOT05's run (its limits digest is
# pinned by a test); it is not in DISCOVERY_APPROVALS: a separate order opens it.
PILOT05_APPROVAL: Final = "RH_SOLANA_CONTINUOUS_PILOT_05"
PILOT05_DEPTH: Final = replace(
    PILOT04_DEPTH,
    trade_offsets=(),
    trade_selection=TRADE_SELECTION_CONTIGUOUS,
    window_cadence_seconds=60,
    focus_backlog_transactions=25,
    task_floor_credits=30,
)
PILOT05_LADDER: Final = replace(
    PILOT03_LADDER, max_concurrent_deep=3, min_follow_remaining_seconds=600
)
PILOT05: Final = replace(
    PILOT04,
    key=PILOT05_APPROVAL,
    database="solana_continuous_pilot05",
    depth=PILOT05_DEPTH,
    ladder=PILOT05_LADDER,
    order="RH-TRADE-WINDOW-COMPLETENESS-01",
)
# Every database an approved run is (or was) bound to: no fixture writes there.
APPROVED_RUN_DATABASES: Final = frozenset(
    {
        "solana_discovery_live",  # the first discovery run's (LIVE02)
        LIVE03.database,
        LIVE04.database,
        LIVE05.database,
        PILOT01.database,
        PILOT02.database,
        PILOT03.database,
        PILOT04.database,
        PILOT05.database,  # prepared: no fixture writes there either
    }
)
# Only these URL parameters may accompany an approved run's database: one
# such as `database=` or `dbname=` would connect elsewhere than the URL names.
APPROVED_URL_PARAMETERS: Final = frozenset({"host", "port"})
# One marker file per used approval, on this machine, outside any database: a
# fresh or restored database cannot reopen an approval that already ran here.
APPROVAL_MARKERS: Final = Path(".local/state/rh-solana-observer/approvals")
FIXTURE_RUN_LIMITS: Final = {
    Provider.HELIUS_FREE: PeriodLimits(credits=2_000),
    Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=5_000),
}
# The depth collection on the synthetic stream, its windows scaled to minutes.
FIXTURE_DEPTH: Final = DepthConfig(
    max_followed=6,
    discovery_seconds=40,
    follow_seconds=200,
    holder_offsets=(20, 60),
    trade_offsets=(30, 90, 180),
    curve_seconds=10,
    signature_page=20,
    tick_seconds=1,
    reserve_credits=50,
    reserve_requests=10,
)


# The continuous pilot on the synthetic stream, its windows scaled to minutes.
FIXTURE_PILOT_DEPTH: Final = DepthConfig(
    max_followed=6,
    discovery_seconds=40,
    follow_seconds=200,
    holder_offsets=(60, 120),
    trade_offsets=(60, 120, 180),
    curve_seconds=10,
    signature_page=20,
    tick_seconds=1,
    reserve_credits=50,
    reserve_requests=10,
    selection=LADDER_RULE,
)
FIXTURE_PILOT_LADDER: Final = LadderConfig(
    budget_credits=2_000,
    horizon_seconds=200,
    deep_follow_seconds=200,
    burst_credits=150,
    deep_estimate_credits=50,
    probe_window_seconds=30,
    check_at_seconds=60,
    watch_at_seconds=(120, 180),
    read_grace_seconds=25,
    max_concurrent_deep=3,
    max_deep_total=6,
    deep_promote_growth=Decimal("0.0001"),
)

# PILOT03's rules on the synthetic stream (minutes, not hours): the same
# late plan, catch-up window, merged reads and paced budget, by a horizon.
FIXTURE_PILOT03_DEPTH: Final = replace(
    FIXTURE_PILOT_DEPTH,
    max_transactions=10,
    reserve_credits=0,
    late_plan=True,
    catch_up_min_gap_seconds=15,
    reserve_transactions=1,
    curve_in_pass=True,
    window_curve_max_age_seconds=10,
    task_floor_credits=2,
)
FIXTURE_PILOT03_LADDER: Final = replace(
    FIXTURE_PILOT_LADDER, early_check_at_seconds=20, promote_floor_credits=5
)
# PILOT04's rules on the synthetic stream: PILOT03's with the market-first selection.
FIXTURE_PILOT04_DEPTH: Final = replace(
    FIXTURE_PILOT03_DEPTH, trade_selection=TRADE_SELECTION_MARKET_FIRST, max_transaction_version=1
)
# PILOT05's rules on the synthetic stream: PILOT04's with the contiguous
# windows (every 30 s) and the focused ladder (3 at once, 60 s ahead at least).
FIXTURE_PILOT05_DEPTH: Final = replace(
    FIXTURE_PILOT04_DEPTH,
    trade_offsets=(),
    trade_selection=TRADE_SELECTION_CONTIGUOUS,
    window_cadence_seconds=30,
    focus_backlog_transactions=15,
    task_floor_credits=30,
)
FIXTURE_PILOT05_LADDER: Final = replace(
    FIXTURE_PILOT03_LADDER, max_concurrent_deep=3, min_follow_remaining_seconds=60
)
FIXTURE_PILOT03_OPTIONS: Final = PilotOptions(
    snapshot_seconds=10,
    status_seconds=5,
    merged_reads=True,
    mint_refresh_seconds=60,
    finality_seconds=30,
    baseline_credits_per_hour=60,
    routine_floor_credits=5,
)


class Refused(RuntimeError):
    """The command will not run; the message says why."""


def provider_host(url: str) -> str:
    """Scheme and host only: paths and queries may carry API keys."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or 'unknown'}"


def provider_url(environ: Mapping[str, str], name: str, scheme: str) -> str:
    value = environ.get(name, "").strip()
    parts = urlsplit(value)
    if parts.scheme != scheme or not parts.hostname or parts.username or parts.password:
        raise Refused(f"{name} must be a {scheme}:// URL with a host")
    return value


# Approval 01 was used by LIVE01 and its budget key is exhausted for good; no
# further run may start under it, whatever database is configured (a fresh
# database would otherwise open a fresh budget for the same key).
# Approval 02 (LIVE02), approval 03 (LIVE03, 2026-12-11) and approval 04
# (LIVE04, 2026-12-12, run 0dd37948-a6c7-4018-a141-f2511183bdee) and approval
# 05 (LIVE05, 2026-12-14, run 39c9cd7c-3d51-4af0-b6ca-18c21ddf8d0c) likewise:
# each had its one run, and so had the continuous pilots PILOT01 (2026-12-14,
# run eb531452-d344-42e1-ad2b-7e461ef63b49), PILOT02 (2026-12-15, run
# 58bb9e15-6ecc-48f9-bf04-238a01b4ca71), PILOT03 (2026-12-15, run
# 649a1dfb-04c9-4cf7-bfb3-77ea3a3c1ff2) and PILOT04 (2026-12-16, run
# 11fa0520-fee9-4288-9f40-ff1aacf1d15c).
CONSUMED_APPROVALS: Final = frozenset(
    {
        APPROVED_ORDER,
        DISCOVERY_APPROVED_ORDER,
        LIVE03_APPROVAL,
        LIVE04_APPROVAL,
        LIVE05_APPROVAL,
        PILOT01_APPROVAL,
        PILOT02_APPROVAL,
        PILOT03_APPROVAL,
        PILOT04_APPROVAL,
    }
)
# No approval is open: PILOT04 ran its one run on 2026-12-16. LIVE03, LIVE04,
# LIVE05, PILOT01, PILOT02, PILOT03 and PILOT04 stay defined above as the
# record of what their runs were allowed to do.
DISCOVERY_APPROVALS: Final[Mapping[str, DiscoveryApproval]] = MappingProxyType({})


def approve_live(environ: Mapping[str, str]) -> tuple[str, str]:
    if environ.get(APPROVAL_ENV) in CONSUMED_APPROVALS:
        raise Refused(
            f"{environ.get(APPROVAL_ENV)} is consumed: its budget key stays exhausted and no "
            "further run starts under it. A new run needs a new, explicit approval."
        )
    if environ.get(APPROVAL_ENV) != APPROVED_ORDER:
        raise Refused(
            "Live observation is not approved: the Stage 02 observer ran only under "
            f"{APPROVED_ORDER}, which is consumed. Cost-optimised discovery runs with "
            "`discovery-live` under its own approval."
        )
    return (
        provider_url(environ, HTTP_URL_ENV, "https"),
        provider_url(environ, WS_URL_ENV, "wss"),
    )


def stop_file(directory: Path = STOP_DIR) -> Path:
    """The stop file, in a directory only this user can write (mode 0700)."""
    directory.mkdir(mode=0o700, exist_ok=True)
    status = directory.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise Refused(f"{directory} must be a directory owned by this user with mode 0700")
    return directory / "stop"


async def _database(url: str, *, require_schema: bool = True) -> async_sessionmaker:  # type: ignore[type-arg]
    engine = create_engine(url)
    async with engine.connect() as connection:
        await assert_isolated(connection)
        if require_schema and await schema_version(connection) != len(MIGRATIONS):
            raise Refused("The observation database is not migrated: run `migrate` first")
    return async_sessionmaker(engine, expire_on_commit=False)


async def _watch_stop(stop: asyncio.Event, path: Path) -> None:
    while not stop.is_set():
        if await asyncio.to_thread(path.exists):
            await asyncio.to_thread(path.unlink, missing_ok=True)
            stop.set()
            return
        await asyncio.sleep(1)


async def _observe(observer: Observer) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stop.set)
    path = stop_file()
    path.unlink(missing_ok=True)
    watcher = asyncio.create_task(_watch_stop(stop, path))
    try:
        result = await observer.run(stop)
    finally:
        watcher.cancel()
    summary = {
        "run_id": str(result.run_id),
        "mode": observer.config.mode.value,
        "stop_reason": result.stop_reason,
        "ingest": result.stats["ingest"],
        "budget": result.stats["budget"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if result.stop_reason in {"DURATION_REACHED", "STOP_REQUESTED"} else 3


REPLAY_URL_ENV: Final = "SOLANA_REPLAY_DATABASE_URL"
COPY_MARKERS: Final = ("replay", "copy")


def replay_url(environ: Mapping[str, str]) -> str:
    """The replay copy's URL: a variable of its own, a name marked as a copy,
    and never the observer's database."""
    value = database_url(environ, variable=REPLAY_URL_ENV)
    name = make_url(value).database or ""
    if not any(marker in name for marker in COPY_MARKERS):
        raise Refused(
            f"{REPLAY_URL_ENV} must name a database copy (its name contains "
            f"{' or '.join(COPY_MARKERS)}); a recording is never replayed in place"
        )
    observer = environ.get("SOLANA_DISCOVERY_DATABASE_URL", "").strip()
    try:
        same = bool(observer) and make_url(observer).database == name
    except ArgumentError:
        same = observer == value
    if same or (observer and observer == value):
        raise Refused(f"{REPLAY_URL_ENV} names the observer's own database")
    return value


async def _quality_replay(url: str, *, dry_run: bool) -> int:
    from src.solana.api import read_only
    from src.solana.live.replay import replay_report
    from src.solana.live.state import ObserverState
    from src.solana.live.views import HEARTBEAT_STALE_SECONDS

    engine = create_engine(url)
    if dry_run:
        read_only(engine)  # every transaction READ ONLY: nothing can be written
    try:
        async with engine.connect() as connection:
            await assert_isolated(connection)
            version = await schema_version(connection)
        readable = version is not None and 2 <= version <= len(MIGRATIONS)
        if not readable or (not dry_run and version != len(MIGRATIONS)):
            raise Refused(
                f"quality-replay needs schema {len(MIGRATIONS)} to store results "
                f"(found {version}); use --dry-run on an older copy, never migrate a recording"
            )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(UTC)
        runs = await ObserverState(sessions).runs(limit=1)
        if (
            runs
            and runs[0].stopped_at is None
            and ((now - runs[0].heartbeat_at).total_seconds() <= HEARTBEAT_STALE_SECONDS)
        ):
            raise Refused("An observer is writing to this database: replay only a stopped copy")
        report = await replay_report(sessions, now=now, store=not dry_run)
    finally:
        await engine.dispose()
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


def approve_discovery(
    environ: Mapping[str, str],
    approvals: Mapping[str, DiscoveryApproval] = DISCOVERY_APPROVALS,
) -> tuple[str, DiscoveryApproval]:
    """The Helius URL and the approval, or Refused: nothing is touched before."""
    given = environ.get(APPROVAL_ENV)
    if given in CONSUMED_APPROVALS:
        raise Refused(
            f"{given} is consumed: its run budget belongs to its one run and no further "
            "run starts under it, on any database. A new run needs a new, explicit approval."
        )
    approval = approvals.get(given or "")
    if approval is None:
        raise Refused(
            "Cost-optimised live discovery is not approved: no approval is open for "
            f"`discovery-live` under {given or 'no key'} ({DISCOVERY_APPROVED_ORDER} is "
            "consumed). Real provider calls need a new, separately approved order."
        )
    url = provider_url(environ, HTTP_URL_ENV, "https")
    try:
        parsed = make_url(database_url(environ))
    except ArgumentError:
        parsed = None
    if parsed is None or parsed.database != approval.database:
        raise Refused(
            f"{approval.key} is bound to the database {approval.database}: "
            "it never runs on another one"
        )
    if extra := sorted(set(parsed.query) - APPROVED_URL_PARAMETERS):
        raise Refused(
            f"{approval.key} is bound to the database {approval.database}: its URL takes "
            f"only {', '.join(sorted(APPROVED_URL_PARAMETERS))}, not {', '.join(extra)}"
        )
    return url, approval


async def check_bound_database(
    sessions: async_sessionmaker,  # type: ignore[type-arg]
    approval: DiscoveryApproval,
) -> None:
    """After connecting: the server's own database name, and the predecessor run."""
    from sqlalchemy import select, text

    from src.solana.discovery.sql import observer_runs

    async with sessions() as session:
        if session.get_bind().dialect.name == "postgresql":
            name = (await session.execute(text("select current_database()"))).scalar_one()
        else:  # SQLite (tests): the file's name
            name = Path(session.get_bind().url.database or "").stem
        if name != approval.database:
            raise Refused(
                f"{approval.key} is bound to the database {approval.database}, connected to {name}"
            )
        if approval.schema_version is not None:
            version = await schema_version(await session.connection())
            if version != approval.schema_version:
                raise Refused(
                    f"{approval.key} runs on schema {approval.schema_version} only "
                    f"(the database is at {version})"
                )
        if approval.fresh_database and await holds_observations(await session.connection()):
            raise Refused(
                f"{approval.key} runs only on a fresh database: {approval.database} "
                "already holds observations"
            )
        if approval.predecessor_key is not None:
            earlier = (
                await session.execute(
                    select(observer_runs.c.run_id).where(
                        observer_runs.c.budget_key == approval.predecessor_key,
                        observer_runs.c.stopped_at.is_not(None),
                    )
                )
            ).first()
            if earlier is None:
                raise Refused(
                    f"{approval.key} runs only on the database that holds the stopped run "
                    f"of {approval.predecessor_key}"
                )


def claim_approval(home: Path, key: str, record: Mapping[str, Any] | None = None) -> Path:
    """Mark the approval used on this machine, once (O_EXCL), or refuse."""
    directory = home / APPROVAL_MARKERS
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    status = directory.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise Refused(f"{directory} must be a directory owned by this user with mode 0700")
    path = directory / key
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise Refused(
            f"{key} was already used on this machine ({path}): an approval allows one run"
        ) from None
    with os.fdopen(descriptor, "w") as marker:
        if record is None:
            marker.write(f"{key} {datetime.now(UTC).isoformat()}\n")
        else:
            marker.write(json.dumps(dict(record), sort_keys=True, default=str) + "\n")
    return path


# The jobs of the CI workflow: every one must have succeeded on main.
MAIN_CI_JOBS: Final = frozenset(
    {"backend (PostgreSQL)", "backend (SQLite)", "backend (ruff, mypy)", "frontend"}
)
MAX_CI_EVIDENCE_BYTES: Final = 256 * 1024


def check_main_ci(path: Path | None, code: str) -> dict[str, Any]:
    """The main CI run of exactly this code finished, every job green, or Refused.

    `path` holds `gh run view RUN --json databaseId,headSha,headBranch,event,
    status,conclusion,jobs`, saved by the launcher. Identical trees on another
    commit do not count: the run must be for this commit, on main, a push.
    """
    if path is None:
        raise Refused("this approval starts only after a green main CI: --main-ci-evidence")
    try:
        status = path.lstat()
    except OSError:
        raise Refused(f"main CI evidence {path} cannot be read") from None
    if (
        not stat.S_ISREG(status.st_mode)
        or status.st_uid != os.getuid()
        or status.st_size > MAX_CI_EVIDENCE_BYTES
    ):
        raise Refused(f"main CI evidence {path} must be a small regular file of this user")
    try:
        run = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Refused(f"main CI evidence {path} is not JSON") from None
    if not isinstance(run, dict):
        raise Refused("main CI evidence is not one run")
    jobs = run.get("jobs")
    if (
        run.get("headSha") != code
        or run.get("headBranch") != "main"
        or run.get("event") != "push"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or not isinstance(jobs, list)
    ):
        raise Refused(f"main CI evidence: no completed, green push run on main for {code}")
    finished = {item.get("name"): item.get("conclusion") for item in jobs if isinstance(item, dict)}
    if not MAIN_CI_JOBS <= set(finished) or any(
        finished[name] != "success" for name in MAIN_CI_JOBS
    ):
        raise Refused("main CI evidence: not every CI job succeeded")
    return {"run_id": run.get("databaseId"), "head_sha": code, "jobs": sorted(MAIN_CI_JOBS)}


def code_version(environ: Mapping[str, str]) -> str:
    try:
        return _code_version(environ)
    except CodeVersionRefused as error:
        raise Refused(str(error)) from None


def limits_document(approval: DiscoveryApproval) -> dict[str, Any]:
    return (
        {
            "key": approval.key,
            "database": approval.database,
            "max_duration_seconds": approval.max_duration_seconds,
            "run_limits": {
                provider.value: {
                    name: getattr(limits, name)
                    for name in ("credits", "requests", "ws_messages", "ws_bytes", "reconnects")
                }
                for provider, limits in sorted(approval.run_limits.items())
            },
            "allowed_methods": sorted(approval.allowed_methods),
            "helius_attempts_per_second": approval.helius_attempts_per_second,
            "helius_credit_rate": list(approval.helius_credit_rate),
            "depth": None if approval.depth is None else approval.depth.document(),
            "schema_version": approval.schema_version,
            "fresh_database": approval.fresh_database,
            "stop_on_rate_limited": approval.stop_on_rate_limited,
        }
        | ({"shared_ledger": SHARED_LEDGER_VERSION} if approval.shared_ledger else {})
        | (
            {}
            if approval.ladder is None
            else {
                "ladder": approval.ladder.document(),
                "caps": None if approval.caps is None else _caps_document(approval.caps),
                "order": approval.order,
            }
        )
        | (
            {}
            if approval.pilot_options is None
            else {"pilot_options": approval.pilot_options.document()}
        )
        | (
            {}
            if approval.start_attempts is None
            and approval.max_activation_age_seconds is None
            and not approval.require_main_ci
            else {
                "start": {
                    "attempts_before_first_event": approval.start_attempts,
                    "max_activation_age_seconds": approval.max_activation_age_seconds,
                    "main_ci_required": approval.require_main_ci,
                }
            }
        )
    )


def _caps_document(caps: EnrichmentCaps) -> dict[str, Any]:
    return {
        name: getattr(caps, name)
        if not isinstance(getattr(caps, name), timedelta)
        else getattr(caps, name).total_seconds()
        for name in sorted(caps.__dataclass_fields__)
    }


def _pilot_kwargs(approval: DiscoveryApproval) -> dict[str, Any]:
    """The pilot options as CombinedConfig fields (none: CombinedConfig's defaults)."""
    return {} if approval.pilot_options is None else approval.pilot_options.combined()


def limits_digest(approval: DiscoveryApproval) -> str:
    canonical = json.dumps(limits_document(approval), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def database_identity(sessions: async_sessionmaker) -> dict[str, Any]:  # type: ignore[type-arg]
    """What names this database beyond its name (PostgreSQL); the file name on SQLite."""
    async with sessions() as session:
        if session.get_bind().dialect.name != "postgresql":
            return {"database": Path(session.get_bind().url.database or "").stem}
        row = (
            await session.execute(
                text(
                    "select current_database(), "
                    "(select oid from pg_database where datname = current_database()), "
                    "current_setting('server_version_num'), current_setting('port')"
                )
            )
        ).one()
        identity: dict[str, Any] = {
            "database": row[0],
            "oid": int(row[1]),
            "server_version_num": row[2],
            "port": row[3],
        }
    async with sessions() as session:
        try:
            system = (
                await session.execute(text("select system_identifier from pg_control_system()"))
            ).scalar_one()
            identity["system_identifier"] = str(system)
        except Exception:  # noqa: BLE001 - a role without the right: recorded as unknown
            identity["system_identifier"] = None
    return identity


def check_exclusive(own_pid: int, *, listing: str | None = None) -> None:
    """No other provider consumer (observer, launcher, wallet pilot) on this machine."""
    from src.solana.wallets.live import process_consumers

    others = process_consumers(own_pid, listing)
    if others is None:
        raise Refused("the process list cannot be read: exclusivity is not proven")
    if others:
        kinds = ", ".join(sorted({item["kind"] for item in others}))
        raise Refused(f"another provider consumer runs on this machine ({kinds})")


async def claim_in_database(
    sessions: async_sessionmaker,  # type: ignore[type-arg]
    approval: DiscoveryApproval,
    record: Mapping[str, Any],
) -> None:
    """The approval's one claim in its database (the key is unique there)."""
    from src.solana.evidence.schema_v4 import approval_claims

    try:
        async with sessions.begin() as session:
            await session.execute(
                insert(approval_claims).values(
                    approval_key=approval.key,
                    run_id=UUID(str(record["run_id"])),
                    claimed_at=datetime.fromisoformat(str(record["claimed_at"])),
                    code_version=str(record["code_version"]),
                    database_identity=dict(record["database_identity"]),
                    provider_hosts=str(record["provider_hosts"]),
                    limits_digest=str(record["limits_digest"]),
                    limits=dict(record["limits"]),
                    duration_seconds=int(record["duration_seconds"]),
                )
            )
    except IntegrityError:
        raise Refused(f"{approval.key} is already claimed in this database") from None


def check_discovery_duration(
    duration: float,
    limit: float = MAX_DISCOVERY_LIVE_DURATION,
    ceiling: float = MAX_DISCOVERY_LIVE_DURATION,
) -> None:
    """Within the approval's own limit and the kind's ceiling (the pilot's is
    MAX_PILOT_DURATION, every other discovery run's MAX_DISCOVERY_LIVE_DURATION)."""
    bound = min(limit, ceiling, MAX_PILOT_DURATION)
    if not 0 < duration <= bound:
        raise Refused(f"A live discovery run lasts at most {bound:g} s under its approval")


def duration_ceiling(approval: DiscoveryApproval) -> float:
    return MAX_PILOT_DURATION if approval.ladder is not None else MAX_DISCOVERY_LIVE_DURATION


def check_identity_file(path: Path, *, read: ProcessReader = read_process) -> None:
    """Before the approval is claimed: the identity file can be written later."""
    try:
        check_identity_target(path, read=read)
    except IdentityError as error:
        raise Refused(f"--identity-file: {error}") from None


def identity_hook(
    path: Path, approval_key: str, *, read: ProcessReader = read_process
) -> Callable[[RunDeadlines], None]:
    """The observer's own identity, written once its deadlines are fixed."""

    def write(deadlines: RunDeadlines) -> None:
        try:
            write_identity(path, deadlines, approval_key, read=read)
        except IdentityError as error:  # before anything is opened or sent
            raise Refused(f"--identity-file: {error}") from None

    return write


async def _observe_combined(
    observer: CombinedObserver, extra: Callable[[], dict[str, Any]] | None = None
) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stop.set)
    path = stop_file()
    path.unlink(missing_ok=True)
    watcher = asyncio.create_task(_watch_stop(stop, path))
    try:
        result = await observer.run(stop)
    except (LedgerRefused, CombinedRefused) as error:  # refused before anything was sent
        raise Refused(str(error)) from None
    except IntegrityError:  # a second process opened the same approval at the same moment
        raise Refused("another run opened this approval at the same moment") from None
    finally:
        watcher.cancel()
    summary = {
        "run_id": str(result.run_id),
        "mode": observer.config.mode.value,
        "stop_reason": result.stop_reason,
        "claims": result.stats["claims"],
        "helius_paused": result.stats["helius_paused"],
        "gaps": len(result.stats["gaps"]),
    } | ({} if extra is None else extra())
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 0 if result.stop_reason in {"DURATION_REACHED", "STOP_REQUESTED"} else 3


# -- the shared budget ledger (LIVE05 on) ------------------------------------------


@dataclass
class SharedLedger:
    """The pinned shared ledger as one discovery run uses it."""

    budget: Any  # SharedBudget
    engine: Any  # AsyncEngine
    attestation: dict[str, Any] | None = None


def clock_statement(args: argparse.Namespace) -> Any:
    """The operator's (or the launcher's independent source's) UTC time, or Refused."""
    from src.solana.wallets.live import OPERATOR_NAME, ClockStatement

    stated, source, operator = (
        getattr(args, "stated_utc", None),
        getattr(args, "clock_source", None),
        getattr(args, "operator", None),
    )
    if not stated or not source or not operator:
        raise Refused(
            "HOST_CLOCK_NOT_ATTESTED: a run on the shared ledger states the UTC time read "
            "from an independent source (--stated-utc, --clock-source, --operator)"
        )
    try:
        when = datetime.fromisoformat(stated)
    except ValueError:
        raise Refused("--stated-utc is not an ISO time") from None
    if when.tzinfo is None:
        raise Refused("--stated-utc needs a time zone (UTC)")
    if not OPERATOR_NAME.fullmatch(operator):
        raise Refused("--operator is 1..60 letters, digits, '_.@ -'")
    return ClockStatement(stated=when.astimezone(UTC), source=source, operator=operator)


async def open_shared_ledger(environ: Mapping[str, str]) -> SharedLedger:
    """The pinned shared ledger (its own URL and id variables), checked; or Refused."""
    from sqlalchemy.ext.asyncio import create_async_engine as create_budget_engine

    from src.solana.providerbudget.ledger import SharedBudget
    from src.solana.providerbudget.persistence import (
        BudgetIsolationError,
        LedgerUnavailable,
        assert_budget_database,
        budget_url,
        pinned_ledger,
    )
    from src.solana.providerbudget.persistence import schema_version as budget_schema

    try:
        engine = create_budget_engine(budget_url(environ), pool_pre_ping=True)
    except (BudgetIsolationError, LedgerUnavailable) as error:
        raise Refused(f"shared ledger: {error}") from None
    try:
        async with engine.connect() as connection:
            await assert_budget_database(connection)
            if await budget_schema(connection) is None:
                raise Refused("shared ledger: the ledger schema is missing")
        budget = SharedBudget(
            async_sessionmaker(engine, expire_on_commit=False), ledger_id=pinned_ledger(environ)
        )
        await budget.check()
    except (BudgetIsolationError, LedgerUnavailable) as error:
        await engine.dispose()
        raise Refused(f"shared ledger: {error}") from None
    except BaseException:
        await engine.dispose()
        raise
    return SharedLedger(budget=budget, engine=engine)


def ledger_spec(
    approval: DiscoveryApproval,
    *,
    code: str,
    starts_at: datetime,
    ends_at: datetime,
    operator: str,
) -> Any:
    """The shared-ledger approval of a discovery approval: its caps, methods, window,
    bound to the code version and the limits digest."""
    from src.solana.providerbudget.ledger import HELIUS_FREE, ApprovalSpec

    limits = approval.run_limits[Provider.HELIUS_FREE]
    assert limits.credits is not None and limits.requests is not None
    return ApprovalSpec(
        approval_id=approval.key,
        scope="DISCOVERY_LIVE_OBSERVATION",
        provider=HELIUS_FREE,
        methods=sorted(approval.allowed_methods),
        max_duration_seconds=int(approval.max_duration_seconds) + LEDGER_START_MARGIN_SECONDS,
        wallet_limit=0,
        request_limit=int(limits.requests),
        credit_limit=int(limits.credits),
        starts_at=starts_at,
        ends_at=ends_at,
        issued_by=operator,
        provenance={
            "order": approval.order,
            "code_version": code,
            "database": approval.database,
            "limits_digest": limits_digest(approval),
            "consumer": "DISCOVERY",
        },
    )


def check_ledger_approval(
    info: Mapping[str, Any] | None,
    approval: DiscoveryApproval,
    *,
    now: datetime,
    duration: float,
    expect_state: str = "ACTIVE",
) -> None:
    """The shared-ledger approval matches the code's approval exactly, or Refused."""
    if info is None:
        raise Refused(f"shared ledger: {approval.key} is not issued there")
    if info["state"] != expect_state:
        raise Refused(f"shared ledger: {approval.key} is {info['state']}, not {expect_state}")
    limits = approval.run_limits[Provider.HELIUS_FREE]
    if (
        info["scope"] != "DISCOVERY_LIVE_OBSERVATION"
        or set(info["methods"]) != set(approval.allowed_methods)
        or info["request_limit"] != limits.requests
        or info["credit_limit"] != limits.credits
        or info["wallet_limit"] != 0
    ):
        raise Refused(f"shared ledger: {approval.key} does not carry the approval's limits")
    if info.get("claimed"):
        raise Refused(f"shared ledger: {approval.key} is already claimed by a run")
    if expect_state == "ACTIVE":
        end = info.get("effective_end")
        if end is None or end < now + timedelta(seconds=duration):
            raise Refused(f"shared ledger: {approval.key} ends before the run would end")
        if approval.max_activation_age_seconds is not None:
            # Activated right before the start: the run's window is not spent
            # while the run is still being prepared.
            activated = info.get("activated_at")
            if activated is None or not (
                now - timedelta(seconds=approval.max_activation_age_seconds)
                <= activated
                <= now + timedelta(seconds=60)
            ):
                raise Refused(
                    f"shared ledger: {approval.key} was not activated within "
                    f"{approval.max_activation_age_seconds} s before the run"
                )


async def ledger_provenance(shared: SharedLedger, approval_id: str) -> dict[str, Any]:
    from sqlalchemy import select

    from src.solana.providerbudget.sql import approvals

    async with shared.budget.sessions() as session:
        row = (
            await session.execute(
                select(approvals.c.provenance).where(approvals.c.approval_id == approval_id)
            )
        ).one_or_none()
    return {} if row is None or row.provenance is None else dict(row.provenance)


async def ledger_command(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    """`ledger-issue`, `ledger-activate`, `ledger-status`, `ledger-finish` for a
    discovery approval that runs on the shared ledger. Nothing here is sent."""
    approval = DISCOVERY_APPROVALS.get(args.approval_id)
    if args.approval_id in CONSUMED_APPROVALS:
        raise Refused(f"{args.approval_id} is consumed")
    if approval is None or not approval.shared_ledger:
        raise Refused(f"{args.approval_id} is no open discovery approval on the shared ledger")
    if args.command in ("ledger-issue", "ledger-activate", "ledger-finish") and (
        args.confirm_approval_id != args.approval_id
    ):
        raise Refused("--confirm-approval-id must repeat the approval id")
    shared = await open_shared_ledger(environ)
    try:
        budget = shared.budget
        if args.command == "ledger-status":
            info = await budget.approval(approval.key)
            print(
                json.dumps(
                    {
                        "approval": None
                        if info is None
                        else {
                            k: v.isoformat() if isinstance(v, datetime) else v
                            for k, v in info.items()
                        },
                        "provenance": await ledger_provenance(shared, approval.key),
                        "limits_digest": limits_digest(approval),
                    },
                    indent=2,
                    sort_keys=True,
                    default=str,
                )
            )
            return 0
        from src.solana.providerbudget.ledger import BudgetRefused

        try:
            if args.command == "ledger-issue":
                code = code_version(environ)
                starts = datetime.fromisoformat(args.window_start)
                ends = datetime.fromisoformat(args.window_end)
                if starts.tzinfo is None or ends.tzinfo is None:
                    raise Refused("--window-start/--window-end need a time zone")
                if not timedelta(0) < ends - starts <= timedelta(hours=6):
                    raise Refused("the approval window is positive and at most 6 h")
                await budget.issue(
                    ledger_spec(
                        approval, code=code, starts_at=starts, ends_at=ends, operator=args.operator
                    )
                )
            elif args.command == "ledger-activate":
                info = await budget.approval(approval.key)
                check_ledger_approval(
                    info,
                    approval,
                    now=datetime.now(UTC),
                    duration=0,
                    expect_state="ISSUED",
                )
                provenance = await ledger_provenance(shared, approval.key)
                if provenance.get("limits_digest") != limits_digest(approval):
                    raise Refused("shared ledger: the issued approval has another limits digest")
                await budget.activate(approval.key, actor=args.operator)
            else:  # ledger-finish: CONSUMED after the run, REVOKED if it never ran
                from src.solana.providerbudget.ledger import ApprovalState

                state = ApprovalState.REVOKED if args.revoke else ApprovalState.CONSUMED
                await budget.finish(approval.key, actor=args.operator, state=state)
        except BudgetRefused as refused:
            raise Refused(f"shared ledger: {refused.code}") from None
        info = await budget.approval(approval.key)
        print(json.dumps(info, indent=2, sort_keys=True, default=str))
        return 0
    finally:
        await shared.engine.dispose()


async def prepare_shared_run(
    environ: Mapping[str, str],
    approval: DiscoveryApproval,
    args: argparse.Namespace,
    *,
    code: str | None,
) -> SharedLedger:
    """Before the claim: the ledger approval matches, and the host clock is
    attested by this process (`host_clock_evidence`, its lifetime the run's
    window plus a start margin). Nothing is sent."""
    from src.solana.wallets.live import Refused as PilotRefused
    from src.solana.wallets.live import host_clock_evidence

    statement = clock_statement(args)
    shared = await open_shared_ledger(environ)
    try:
        info = await shared.budget.approval(approval.key)
        check_ledger_approval(info, approval, now=datetime.now(UTC), duration=args.duration)
        provenance = await ledger_provenance(shared, approval.key)
        if provenance.get("code_version") != code or provenance.get(
            "limits_digest"
        ) != limits_digest(approval):
            raise Refused(
                f"shared ledger: {approval.key} was issued for another code version or limits"
            )
        try:
            shared.attestation = await host_clock_evidence(
                shared.budget,
                required=True,
                statement=statement,
                lifetime_seconds=float(args.duration) + ATTESTATION_START_MARGIN_SECONDS,
            )
        except PilotRefused as error:
            raise Refused(str(error)) from None
    except BaseException:
        await shared.engine.dispose()
        raise
    return shared


async def close_shared_run(shared: SharedLedger, approval_id: str, *, crashed: bool) -> str:
    """After the run: the approval is consumed (one run), or locked after a crash."""
    from src.solana.live.calibration import finish, lock

    if crashed:
        return await lock(shared.budget, approval_id, actor="discovery-run-crash")
    return await finish(shared.budget, approval_id, actor="discovery-run-end")


async def _discovery_live(
    args: argparse.Namespace,
    sessions: async_sessionmaker[AsyncSession],
    approval: DiscoveryApproval,
    *,
    helius_url: str,
    code: str | None,
    shared: SharedLedger | None,
) -> int:
    """The approved run after its checks: claim once, observe, then close the claim.

    Once the shared-ledger approval is claimed, every way out (a crash in setup,
    in the run or in closing the port) ends it: consumed after a run that
    returned, locked otherwise. It is never left claimed and active.
    """
    run_id = uuid4()
    hosts = f"{provider_host(PUMPPORTAL_URL)}+{provider_host(helius_url)}"
    pilot: PilotOutput | None = None
    if approval.ladder is not None:  # refused before the claim: a fresh directory only
        try:
            pilot = PilotOutput.create(args.pilot_dir)
        except PilotRefused as error:
            raise Refused(str(error)) from None
    record: dict[str, Any] | None = None
    if approval.bind_claim:
        record = {
            "approval_key": approval.key,
            "run_id": str(run_id),
            "claimed_at": datetime.now(UTC).isoformat(),
            "code_version": code,
            "database_identity": await database_identity(sessions),
            "provider_hosts": hosts,
            "limits_digest": limits_digest(approval),
            "limits": limits_document(approval),
            "duration_seconds": int(args.duration),
        }
    # The account's own home (from the password database), not $HOME: a
    # changed environment never finds a fresh marker directory.
    claim_approval(Path(pwd.getpwuid(os.getuid()).pw_dir), approval.key, record)
    if record is not None:
        await claim_in_database(sessions, approval, record)
    if shared is not None:
        from src.solana.live.sharedguard import claim_token
        from src.solana.providerbudget.ledger import BudgetRefused

        try:
            await shared.budget.claim(
                approval.key, run_token=claim_token(run_id), actor="discovery-live"
            )
        except BudgetRefused as refused:
            raise Refused(f"shared ledger: {refused.code}") from None
    crashed = True
    helius: Any = None
    try:
        from src.solana.live import net  # the only network import, after the approval

        helius = net.HttpxPort()
        port: Any = helius
        if shared is not None:
            from src.solana.live.sharedguard import SharedLedgerPort, claim_token

            assert shared.attestation is not None
            port = SharedLedgerPort(
                helius,
                shared.budget,
                approval_id=approval.key,
                claim=claim_token(run_id),
                allowed_methods=approval.allowed_methods,
                attested_until=float(shared.attestation["attested_until"]),
            )
        combined = CombinedObserver(
            CombinedConfig(
                mode=CombinedMode.LIVE_OBSERVE,
                # Its own key: a run budget (and any billing) belongs to one approval.
                approval_key=approval.key,
                duration_seconds=args.duration,
                run_limits=dict(approval.run_limits),
                stop_on_helius_exhausted=True,
                allowed_methods=approval.allowed_methods,
                helius_attempts_per_second=approval.helius_attempts_per_second,
                helius_credit_rate=approval.helius_credit_rate,
                single_run=True,
                run_scope=True,
                stop_on_rate_limited=approval.stop_on_rate_limited,
                depth=approval.depth,
                ladder=approval.ladder,
                caps=approval.caps or EnrichmentCaps(),
                start_attempts=approval.start_attempts,
                **_pilot_kwargs(approval),
            ),
            sessions=sessions,
            pilot=pilot,
            schema=approval.schema_version if pilot is not None else None,
            ws_port=net.WebsocketsPort(),
            ws_url=PUMPPORTAL_URL,
            http_port=port,
            http_url=helius_url,
            provider_hosts=hosts,
            on_deadlines=None
            if args.identity_file is None
            else identity_hook(args.identity_file, approval.key),
            run_id=run_id,
        )
        if shared is not None:
            port.closed = combined.window_closed
        code_exit = await _observe_combined(
            combined,
            extra=None
            if shared is None
            else lambda: {
                "shared_ledger": port.stats(),
                "host_clock_attestation": {
                    k: v
                    for k, v in (shared.attestation or {}).items()
                    if k in ("event_id", "attested_at", "age_seconds")
                },
            },
        )
        crashed = False
        return code_exit
    finally:
        try:
            if shared is not None:
                state = await close_shared_run(shared, approval.key, crashed=crashed)
                print(json.dumps({"shared_ledger_approval_state": state}), file=sys.stderr)
        finally:
            if helius is not None:
                await helius.aclose()


async def command(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.command == "live":  # refused before any database or network is touched
        approve_live(environ)
        if not 0 < args.duration <= MAX_LIVE_DURATION:
            raise Refused(f"A live observation lasts at most {MAX_LIVE_DURATION} s in this stage")
    if args.command == "discovery-live":  # likewise refused before anything is touched
        _, approval = approve_discovery(environ)
        ceiling = duration_ceiling(approval)
        check_discovery_duration(args.duration, approval.max_duration_seconds, ceiling)
        if approval.ladder is not None and args.pilot_dir is None:
            raise Refused(f"{approval.key} writes its pilot directory: --pilot-dir is required")
        if approval.bind_claim:
            code_version(environ)
        if approval.require_main_ci:
            check_main_ci(args.main_ci_evidence, code_version(environ))
        if approval.shared_ledger:
            clock_statement(args)
        if args.identity_file is not None:
            check_identity_file(args.identity_file)
    if args.command.startswith("ledger-"):  # the shared ledger only: no observer database
        return await ledger_command(args, environ)
    if args.command == "pilot-fixture":
        if not FIXTURE_PILOT_DEPTH.discovery_seconds <= args.duration <= 900:
            raise Refused("pilot-fixture lasts 40–900 s")
        try:
            target = make_url(database_url(environ)).database
        except (ArgumentError, Refused, IsolationError, ValueError):
            target = None
        # Synthetic rows never go into a database an approved run is bound to
        # (the pilot's own needs to be fresh when its one run starts).
        if target is None or target in APPROVED_RUN_DATABASES:
            raise Refused(
                "pilot-fixture writes synthetic rows: never into an approved run's database"
            )
        if args.identity_file is not None:
            check_identity_file(args.identity_file)
    if args.command == "depth-fixture":
        if not FIXTURE_DEPTH.discovery_seconds <= args.duration <= MAX_DISCOVERY_LIVE_DURATION:
            raise Refused(
                f"depth-fixture lasts {FIXTURE_DEPTH.discovery_seconds:g}"
                f"–{MAX_DISCOVERY_LIVE_DURATION} s"
            )
        if args.identity_file is not None:
            check_identity_file(args.identity_file)
    if args.command == "quality-replay":  # its own URL: never the observer's database
        return await _quality_replay(replay_url(environ), dry_run=args.dry_run)
    url = database_url(environ)
    if args.command == "migrate":
        engine = create_engine(url)
        try:
            async with engine.begin() as connection:
                version = await migrate(connection)
        except MigrationRefused as error:
            raise Refused(str(error)) from None
        finally:
            await engine.dispose()
        print(json.dumps({"schema_version": version}))
        return 0
    if args.command == "stop":
        path = stop_file()
        path.touch()
        print(json.dumps({"stop_file": str(path)}))
        return 0
    sessions = await _database(url)
    if args.command == "status":
        print(json.dumps(await Views(sessions).status(now=datetime.now(UTC)), indent=2))
        return 0
    if args.command == "budgets":
        print(json.dumps(await ledger_rows(sessions), indent=2))
        return 0
    started = datetime.now(UTC)
    if args.command == "discovery-fixture":
        discovery = build_discovery_scenario(started, speed=args.speed)
        pumpportal = PumpPortalFixturePort(discovery)
        return await _observe_combined(
            CombinedObserver(
                CombinedConfig(
                    mode=CombinedMode.FIXTURE,
                    approval_key=f"FIXTURE-{started:%Y%m%dT%H%M%S}",
                    duration_seconds=args.duration,
                    run_limits=dict(FIXTURE_RUN_LIMITS),
                    pass_seconds=10,
                    min_reconnect_seconds=1,
                ),
                sessions=sessions,
                ws_port=pumpportal,
                ws_url=PUMPPORTAL_URL,
                http_port=HeliusFixturePort(discovery, pumpportal),
                http_url="fixture://in-process",
                provider_hosts="fixture://pumpportal+fixture://helius",
            )
        )
    if args.command == "depth-fixture":
        discovery = build_discovery_scenario(started, speed=1.0)
        pumpportal = PumpPortalFixturePort(discovery)
        return await _observe_combined(
            CombinedObserver(
                CombinedConfig(
                    mode=CombinedMode.FIXTURE,
                    approval_key=f"FIXTURE-DEPTH-{started:%Y%m%dT%H%M%S}",
                    duration_seconds=args.duration,
                    run_limits=dict(FIXTURE_RUN_LIMITS),
                    pass_seconds=10,
                    min_reconnect_seconds=1,
                    run_scope=True,
                    allowed_methods=LIVE04.allowed_methods,
                    helius_attempts_per_second=5,
                    helius_credit_rate=(2_000, 300.0),
                    stop_on_rate_limited=True,
                    depth=FIXTURE_DEPTH,
                ),
                sessions=sessions,
                ws_port=pumpportal,
                ws_url=PUMPPORTAL_URL,
                http_port=DepthHeliusFixturePort(discovery, pumpportal),
                http_url="fixture://in-process",
                provider_hosts="fixture://pumpportal+fixture://helius",
                # The watchdog's acceptance on this platform runs against a
                # fixture observer: same identity file, no provider.
                on_deadlines=None
                if args.identity_file is None
                else identity_hook(args.identity_file, f"FIXTURE-DEPTH-{started:%Y%m%dT%H%M%S}"),
            )
        )
    if args.command == "pilot-fixture":
        try:
            pilot = PilotOutput.create(args.pilot_dir)
        except PilotRefused as error:
            raise Refused(str(error)) from None
        discovery = build_discovery_scenario(started, speed=1.0)
        pumpportal = PumpPortalFixturePort(discovery)
        key_ = f"FIXTURE-PILOT-{started:%Y%m%dT%H%M%S}"
        return await _observe_combined(
            CombinedObserver(
                CombinedConfig(
                    mode=CombinedMode.FIXTURE,
                    approval_key=key_,
                    duration_seconds=args.duration,
                    run_limits=dict(FIXTURE_RUN_LIMITS),
                    pass_seconds=10,
                    min_reconnect_seconds=1,
                    run_scope=True,
                    allowed_methods=LIVE04.allowed_methods,
                    helius_attempts_per_second=5,
                    helius_credit_rate=(2_000, 300.0),
                    stop_on_rate_limited=True,
                    depth=FIXTURE_PILOT_DEPTH,
                    ladder=FIXTURE_PILOT_LADDER,
                    caps=PILOT01_CAPS,
                    status_seconds=5,
                    snapshot_seconds=20,
                ),
                sessions=sessions,
                pilot=pilot,
                schema=len(MIGRATIONS),
                ws_port=pumpportal,
                ws_url=PUMPPORTAL_URL,
                http_port=DepthHeliusFixturePort(discovery, pumpportal),
                http_url="fixture://in-process",
                provider_hosts="fixture://pumpportal+fixture://helius",
                on_deadlines=None
                if args.identity_file is None
                else identity_hook(args.identity_file, key_),
            )
        )
    if args.command == "discovery-live":
        helius_url, approval = approve_discovery(environ)
        ceiling = duration_ceiling(approval)
        check_discovery_duration(args.duration, approval.max_duration_seconds, ceiling)
        code = code_version(environ) if approval.bind_claim else None
        await check_bound_database(sessions, approval)
        if approval.exclusive:
            check_exclusive(os.getpid())
        shared = (
            await prepare_shared_run(environ, approval, args, code=code)
            if approval.shared_ledger
            else None
        )
        try:
            return await _discovery_live(
                args, sessions, approval, helius_url=helius_url, code=code, shared=shared
            )
        finally:
            if shared is not None:
                await shared.engine.dispose()
    if args.command == "fixture":
        scenario = build_scenario(started, speed=args.speed)
        ws = FixtureWsPort(scenario)
        observer = Observer(
            ObserverConfig(
                mode=ObserverMode.FIXTURE,
                budget_key=f"FIXTURE-{started:%Y%m%dT%H%M%S}",
                provider_host="fixture://in-process",
                duration_seconds=args.duration,
                idle_timeout=float(args.duration) + 60,
                pass_seconds=10,
            ),
            sessions=sessions,
            limits=BudgetLimits(),
            ws_port=ws,
            ws_url="fixture://in-process",
            http_port=FixtureHttpPort(scenario, ws),
            http_url="fixture://in-process",
        )
        return await _observe(observer)
    http_url, ws_url = approve_live(environ)
    from src.solana.live import net  # the only network import, after the approval

    http_port = net.HttpxPort()
    try:
        observer = Observer(
            ObserverConfig(
                mode=ObserverMode.LIVE_OBSERVE,
                budget_key=APPROVED_ORDER,  # one budget per approved order, never a fresh key
                provider_host=provider_host(ws_url),
                duration_seconds=args.duration,
            ),
            sessions=sessions,
            limits=BudgetLimits(),
            ws_port=net.WebsocketsPort(),
            ws_url=ws_url,
            http_port=http_port,
            http_url=http_url,
        )
        return await _observe(observer)
    finally:
        await http_port.aclose()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="python -m src.solana.live.run")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create or upgrade the observation schema")
    fixture = commands.add_parser("fixture", help="replay the labelled synthetic stream")
    fixture.add_argument("--duration", type=float, default=600)
    fixture.add_argument("--speed", type=float, default=1.0)
    live = commands.add_parser("live", help="observe a real provider (approval required)")
    live.add_argument("--duration", type=float, default=MAX_LIVE_DURATION)
    discovery_fixture = commands.add_parser(
        "discovery-fixture", help="replay the synthetic PumpPortal + Helius stream"
    )
    discovery_fixture.add_argument("--duration", type=float, default=120)
    discovery_fixture.add_argument("--speed", type=float, default=1.0)
    depth_fixture = commands.add_parser(
        "depth-fixture", help="the depth collection on the synthetic PumpPortal + Helius stream"
    )
    depth_fixture.add_argument("--duration", type=float, default=260)
    depth_fixture.add_argument(
        "--identity-file",
        type=Path,
        default=None,
        help="write this run's identity for the watchdog (a new file, mode 0600)",
    )
    discovery_live = commands.add_parser(
        "discovery-live", help="free PumpPortal discovery + selective Helius (approval 04)"
    )
    discovery_live.add_argument("--duration", type=float, default=MAX_DISCOVERY_LIVE_DURATION)
    discovery_live.add_argument(
        "--identity-file",
        type=Path,
        default=None,
        help="write this run's identity for the watchdog (a new file, mode 0600)",
    )
    discovery_live.add_argument(
        "--main-ci-evidence",
        type=Path,
        default=None,
        help="`gh run view --json` of the green main CI run of this code",
    )
    # A run on the shared ledger attests the host clock itself (independent source).
    discovery_live.add_argument("--stated-utc", default=None)
    discovery_live.add_argument("--clock-source", default=None)
    discovery_live.add_argument("--operator", default=None)
    # The continuous pilot's own directory (a new, owner-only directory).
    discovery_live.add_argument("--pilot-dir", type=Path, default=None)
    pilot_fixture = commands.add_parser(
        "pilot-fixture", help="the continuous pilot on the synthetic stream (no provider)"
    )
    pilot_fixture.add_argument("--duration", type=float, default=300)
    pilot_fixture.add_argument("--pilot-dir", type=Path, required=True)
    pilot_fixture.add_argument("--identity-file", type=Path, default=None)
    for name, text_ in (
        ("ledger-issue", "issue the discovery approval in the shared ledger (ISSUED)"),
        ("ledger-activate", "activate it (ACTIVE): its effective end starts now"),
        ("ledger-status", "print it as the shared ledger holds it"),
        ("ledger-finish", "consume it after its run (or --revoke it unused)"),
    ):
        sub = commands.add_parser(name, help=text_)
        sub.add_argument("--approval-id", required=True)
        if name != "ledger-status":
            sub.add_argument("--confirm-approval-id", required=True)
            sub.add_argument("--operator", required=True)
        if name == "ledger-issue":
            sub.add_argument("--window-start", required=True)
            sub.add_argument("--window-end", required=True)
        if name == "ledger-finish":
            sub.add_argument("--revoke", action="store_true")
    commands.add_parser("stop", help="ask a running observer to stop")
    commands.add_parser("status", help="print the cockpit status as JSON")
    commands.add_parser("budgets", help="print the provider day/month/run budgets as JSON")
    replay = commands.add_parser(
        "quality-replay", help="re-assess data quality of a recorded database copy (offline)"
    )
    replay.add_argument("--dry-run", action="store_true", help="read only, store nothing")
    return root


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return asyncio.run(command(args, environ if environ is not None else os.environ))
    except (Refused, IsolationError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
