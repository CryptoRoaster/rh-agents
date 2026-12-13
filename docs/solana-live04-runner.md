# LIVE04: the evidence-depth runner (`depth-runner-v1`)

`RH_SOLANA_LIVE_OBSERVATION_04` is one bounded live collection that follows a
small number of new pump.fun launches in depth: real buys and sells, curve
price path, holder series, creator histories and funding to two hops. It
carries out the plan of `docs/solana-evidence-depth-collection-proposal.md`
with the operator decisions `TRADE_SOURCE = A_HELIUS`,
`SCHEMA_V4 = NEW_DATABASE`, `ISSUE_114 = KEEP_PENDING`.

It never trades, signs, orders or activates an agent. It reads public chain
data and records it; the offline replay evaluates it later.

## 1. Code

| Part | Module |
| --- | --- |
| approval, binding, claim, CLI | `backend/src/solana/live/run.py` (`LIVE04`, `discovery-live`) |
| code version proof (read-only `git`) | `backend/src/solana/live/codeversion.py` |
| depth collector | `backend/src/solana/live/depth.py` (`DepthCollector`, `DepthConfig`) |
| transport, budget, deadlines | `backend/src/solana/live/combined.py`, `rpc.py`, `deadlines.py` |
| watchdog v2 | `backend/src/solana/live/watchdog.py` |
| schema v4 (fresh databases only) | `backend/src/solana/evidence/schema_v4.py` |
| synthetic stream | `backend/src/solana/live/depth_fixture.py` (`run depth-fixture`) |

## 2. Limits (enforced in code, not configurable at start)

| Limit | Value | Where |
| --- | --- | --- |
| runs | exactly one | host marker (O_EXCL) + `solana_depth_approval_claims` (unique key) + fresh database |
| provider window | ≤ 4 560 s | `LIVE04.max_duration_seconds`, monotonic and wall clock |
| discovery | ≤ 2 700 s | `DepthConfig.discovery_seconds`; PumpPortal closes after it |
| follow-up per launch | ≤ 1 800 s after detection | `DepthConfig.follow_seconds` |
| followed launches | ≤ 60, paced over the discovery window | `DepthConfig.max_followed`, `allowance` |
| Helius reserved credits | ≤ 18 000 per run | RUN ledger row, charged before every attempt |
| Helius requests | ≤ 6 000 per run, every attempt and retry counted | RUN ledger row |
| credit rate | ≤ 2 000 reserved credits per rolling 300 s | `helius_credit_rate` |
| attempts per second | ≤ 5 | `helius_attempts_per_second` |
| concurrent requests | ≤ 2 | Helius run guard |
| task queue | ≤ 400; beyond: least urgent shed (`SHED_BACKPRESSURE`) | `DepthConfig.max_queue` |
| transactions per trade window | ≤ 10 | `DepthConfig.max_transactions` |
| creator funding depth | ≤ 2 hops | `DepthConfig.creator_depth` |
| methods | `getMultipleAccounts`, `getSignatureStatuses`, `getTokenLargestAccounts`, `getTransaction`, `getSignaturesForAddress` | allow-list at the transport |
| HTTP 429 | the first one ends the run (`PROVIDER_FATAL:HTTP_429`), no retry | `stop_on_rate_limited` |
| PumpPortal | `subscribeNewToken` + `subscribeMigration` only; ≤ 10 000 messages, ≤ 2 000/min, ≤ 20 MB, ≤ 20 reconnects, ≥ 5 s between connects | PumpPortal run guard |

Reservations per call: `getMultipleAccounts` 1, `getTokenLargestAccounts` 1,
`getSignatureStatuses` 1, `getTransaction` 10, `getSignaturesForAddress` 10.
These are conservative reservations, not bills. Billing is only what the
provider dashboard shows.

## 3. Before anything is sent

`discovery-live` with `SOLANA_LIVE_OBSERVATION_APPROVAL=RH_SOLANA_LIVE_OBSERVATION_04`
refuses (exit 2, no database or network touched) unless:

1. the approval is open in code (`DISCOVERY_APPROVALS`) and not consumed;
2. the Helius URL is HTTPS and the database URL names `solana_discovery_live04`;
3. the duration is at most 4 560 s;
4. `SOLANA_LIVE_CODE_SHA` names the commit, `git rev-parse HEAD` of the
   checkout equals it and no tracked file differs;

and then, against the database, before the network module is imported:

5. `current_database()` is `solana_discovery_live04`, at schema 4, holding
   no observation (no launch, no observer run);
6. no other provider consumer runs on this machine (observer, launcher,
   wallet pilot; an unreadable process list refuses);
7. the host marker `~/.local/state/rh-solana-observer/approvals/RH_SOLANA_LIVE_OBSERVATION_04`
   is created exclusively, holding the claim record;
8. the claim row is inserted into `solana_depth_approval_claims` (unique key):
   run id, code version, database identity (name, oid, server version,
   port, cluster system identifier), provider hosts, limits digest, limits,
   duration.

A second start fails at 5, 7 or 8, whatever happened to the first.

## 4. What is recorded

| Table | Content |
| --- | --- |
| `solana_depth_followed` | followed launches, rank, rule, detection and follow-up end |
| `solana_depth_tasks` | every planned task and its fate (`DONE`, `PARTIAL`, `SKIPPED_NO_CHANGE`, `NOT_RUN_BUDGET`, `NOT_RUN_RATE`, `SHED_BACKPRESSURE`, `MISSED_DEADLINE`, `PROVIDER_ERROR`, `WINDOW_CLOSED`) with requests and reserved credits |
| `solana_trade_observations` | decoded pump.fun trade events (`MEASURED`, source `HELIUS_GET_TRANSACTION`) |
| `solana_trade_windows` | per-window counts; incomplete windows carry their gaps (`SAMPLED`, `PAGE_TRUNCATED`, …) and lower-bound flags |
| `solana_account_snapshots` | `DEPTH_CURVE` reads, `DEPTH_HOLDERS` reads with the schedule offset |
| `solana_wallet_funding` | creator and funder histories to depth 2: coverage, funder, funding transfer |
| `solana_depth_approval_claims` | the approval's one claim |
| provider claims, launches, ledger | as in LIVE02/LIVE03 |

Missing trades are never zero: a window not read is `None`, a window whose
curve did not move is `SKIPPED_NO_CHANGE` with trades unknown, and a sampled
or truncated window is marked as a lower bound.

## 5. Stop conditions

`DURATION_REACHED` (provider window), `STOP_REQUESTED` (stop file, SIGINT,
SIGTERM, watchdog), `BUDGET_EXHAUSTED:*` (any run limit), `PROVIDER_FATAL:*`
(first 429, authentication, fatal provider errors). After the provider
deadline no request starts; the local drain (≤ 30 s) writes only to the
database. Open tasks are recorded as `WINDOW_CLOSED` or `MISSED_DEADLINE`.

## 6. Synthetic run

```sh
cd backend
uv run python -m src.solana.live.run depth-fixture --duration 260
```

Runs the whole collection against `depth_fixture` (fixture rows,
`is_fixture = true`), no provider. Tests: `tests/solana/test_live04_depth.py`,
`tests/solana/test_live04_approval.py`.

## 7. After the run

The approval moves to `CONSUMED_APPROVALS` in a deactivation PR; the host
marker and the claim row stay. A further collection needs a new approval and
a new database.

### The one LIVE04 run (2026-12-12)

The run ended `DURATION_REACHED` after the full provider window; no 429, no
HTTP error, no request after the provider deadline. Aggregates only (the run
evidence itself is kept outside the repository):

| | value |
| --- | --- |
| launches detected / followed | 488 / 60 |
| Helius requests / reserved credits / billed credits | 1 894 / 8 788 / 1 893 (dashboard) |
| PumpPortal messages / bytes / reconnects | 571 / 339 252 / 0 |
| decoded trades | 184 on 28 launches |
| holder reads | 300 (60 × 5 offsets) |
| trade windows | 63 complete, 94 curve unchanged (trades unknown), 16 incomplete |

Billing confirms one credit per answered request for every method, including
`getTransaction` and `getSignaturesForAddress` (reserved at 10); the
reservation was about 4.6 times the bill.

Two defects showed in the run, both fixed for future code only:

- 69 trade tasks met a transaction of a newer version (`RPC_-32015`); the
  run's code dropped the task's other trades. Now that transaction is a gap
  and the rest is kept.
- The 60 trade windows at 1 800 s were planned due exactly at the end of the
  follow-up, so their deadline equalled their start and a tick a second late
  missed them (`MISSED_DEADLINE`). A task due at the end of the follow-up now
  starts `FINAL_START_SLACK` (30 s) earlier; the follow-up still ends at
  30 minutes. A launch whose last window still started early is reported as
  `follow_up_end: SHORT` (`/api/solana/depth`, per followed launch and as a
  count), never as full 1 800 s coverage; `REACHED` needs a window ending at
  the follow-up end. The LIVE04 run's 60 missed windows stay a documented gap.

## 8. Cockpit

LIVE04 has its own database (schema 4); LIVE02 and LIVE03 stay in
`solana_discovery_live02` (schema 3). The read-only cockpit API reads both:

```sh
SOLANA_DISCOVERY_DATABASE_URL=<…/solana_discovery_live02>        # primary
SOLANA_DISCOVERY_EXTRA_DATABASE_URLS=<…/solana_discovery_live04>  # further, whitespace separated
```

Each further URL is validated like the first (`postgresql+asyncpg`, name
contains `solana`, never migrated). Databases are never mixed:

- `/api/solana/runs` lists the runs of every database, newest first, each with
  `database` and `schema_version`; `databases` and `all_runs_scope` say which
  database `all` covers;
- a `run` id is answered by the one database that holds it (every answer then
  names its `database`); an id held by none is 404;
- no `run`: the newest run over all databases; `run=all`: every run of the
  primary database only;
- a launch id is looked up in each database in turn.

`/api/solana/depth?run=<id>` (one run, never `all`) and
`/api/solana/launches/{id}/depth` show the depth collection: followed launches,
task outcomes, trade windows, holder series, curve reads and the funding chain.
A schema-3 run answers `available: false` (`NO_DEPTH_COLLECTION`). In the web
cockpit they appear under Token Discovery (run panel and token detail).

## 9. Offline export

`src.solana.intelligence.export` reads schema 4 into the agent bundle:
`TRADE` observations (known at their receipt), `TRADE_COVERAGE` (the
contiguous span of complete windows, known when the window was written) and
`TRADE_COVERAGE_GAP` (incomplete windows with their reasons). Depth funding
becomes the bundle's wallet section (`DEPTH_RUN_MEASURED`); a bundle never
combines it with a wallet database (`ExportRefused`). As before, the export
reads only a marked copy, never the operative database.
