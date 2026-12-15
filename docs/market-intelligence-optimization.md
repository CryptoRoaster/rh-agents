# Market intelligence optimization (RH-MARKET-INTELLIGENCE-OPTIMIZATION-01)

Status: **implemented, validated offline; PILOT03 open for its one run.**
The operator gave the concrete start approval on 2026-12-15:
`RH_SOLANA_CONTINUOUS_PILOT_03` is the only approval in `DISCOVERY_APPROVALS`,
for the database `solana_continuous_pilot03` only, with the limits digest
below (pinned by a test). The run still needs green main CI for exactly the
activation commit and a ledger approval activated at most 300 s before the
start (section 7).

Every number below carries its origin:

- **HISTORICAL**: read (read-only) from the PILOT02 database
  `solana_continuous_pilot02`, its pilot directory or its analyst files;
- **SIMULATED**: the real observer run in virtual time on a labelled synthetic
  stream (`src/solana/live/load_fixture.py`), no provider;
- **REPLAYED**: the live analyst replaying a recorded bundle offline.

## 1. What PILOT02 showed (HISTORICAL)

PILOT02 (2026-12-15, 6 900 s) detected 391 launches, made 4 485 decisions,
sealed 315 hypotheses and reserved 1 436 credits in 977 requests, but captured
**0 trades**. The causes, each from the run's own rows:

| Finding | Evidence | Cause |
| --- | --- | --- |
| 30/30 `EARLY_OBSERVATION` missed | due +5 s, deadline +35 s; launches were selected on average ~330 s after detection | the depth plan was built for first-come selection; under the ladder a launch is promoted after its 300 s check, so the early window had always passed |
| every depth task `NOT_RUN_BUDGET` until ~10:00 CET | 134 tasks `NOT_RUN_BUDGET`; trade windows fetched 0 transactions on pages of 33–1 000 signatures | `committed()` reserved 30 × 79 credits for follow slots not yet taken plus a fixed 700-credit/700-request floor: the available budget was negative |
| 170 `CURVE_BATCH_BUDGET` | refused while 564 credits stayed unused | the same fixed 700 floor; the refusal was counted again on every 2 s tick |
| 3 508 reproduction mismatches | all in `ATLAS.data_gaps` | the export's `wallet.available` was bundle-wide: once the first funding history was recorded (09:01:30Z), every earlier decision recomputed differently |
| 2 285 `ATLAS_STALE` | all `MINT_READ_STALE` | the mint was read only at the probe; ATLAS accepts a snapshot for 10 min, decisions ran at 10–30 min |
| ~197 redundant curve calls | all 710 `LADDER_CHECK` reads had an `OUTCOME` read of the same curve within 60 s | the ladder read in the same pass after the enricher, which updated its tracks only on the next tick |
| 1 200 credits/h | ladder paced 2 000 credits over 6 000 s | the DISCOVERY day plan (10 400/24 h = 433/h) was enforced nowhere in the live code |
| analysis latency p50 53.5 s | snapshot every 60 s, settle 20 s, poll 5 s | cadence, not computation (cycle max 2.3 s) |
| status file: `stopped_at` null | `local_drain_seconds`, `drain_within_deadline` null | the final status was written before those fields were set |

## 2. What changed

### Budget and scheduling (`paced-budget-v1`, `src/solana/live/pacing.py`)

One budget for the whole run. It releases credits by the DISCOVERY day plan
(10 400 per 24 h, a 150-credit burst, never above the run cap of 2 000) and
holds **reservations at their due time**: a planned trade window keeps its
minimum for the moment it is due, not from the start. Headroom now is the
smallest margin over now and every later due time, after a baseline share for
the routine reads (150 credits/h). Routine work (finality batches) keeps a
floor that critical work may use. There is no fixed floor and nothing is
reserved for follow slots not yet taken.

### Ladder (`frugal-ladder-v2`; v1 unchanged for PILOT01/02)

- paces probes by the day plan through the run's budget;
- reads every probe early (90 s): a moving curve is watched at once
  (`ACTIVE_EARLY`), a quiet early read releases nothing;
- promotes to a deep follow only when the follow's own plan (its windows'
  reservations, from the depth collection) fits the pace (`DEEP_PACED`
  otherwise: it waits, it is not dropped).

### Depth collection (`depth-runner-v3`; v1/v2 unchanged)

- plans only what is still reachable at the promotion; an early observation
  whose deadline passed before the selection is recorded `WINDOW_CLOSED`
  (`WINDOW_PASSED_BEFORE_SELECTION`), never planned, missed or counted as
  timely;
- gives every followed launch a **catch-up trade window at once**: one
  signature page back to the curve's creation, oldest first;
- folds holder/trade offsets that passed into that catch-up
  (`COVERED_BY_CATCH_UP`) instead of re-planning expired tasks;
- reserves each later window's minimum (signature page, one transaction) at
  its due time, waits for budget while its deadline is still ahead
  (`budget_waits`), and records `NOT_RUN_BUDGET` only when it is not;
- reads followed curves in the enricher's pass and reuses a curve read at most
  35 s old for a window.

A defect found by the load simulation was fixed for every runner: two windows
of one launch in the same second derived the same "unchanged" window, and the
second insert broke the unique key and **ended the run** (`ERROR:IntegrityError`
under PILOT02's rules). The window is now recorded once (`SAME_WINDOW_ONCE`).

### Reads (`merged-pass-read-v1`)

All curve and mint reads of a pass go into one batched `getMultipleAccounts`
(≤ 100 accounts): outcome snapshots, the ladder's due checks and the followed
curves, a launch due twice read once. A mint older than 240 s rides along only
when it adds no call, so ATLAS sees a fresh mint for free. Finality batches run
every 120 s as routine reads.

### Reproducibility

The export names when the wallet memory became available
(`wallet.available_since`, the first recorded funding history); the
point-in-time index and the live analyst's cut use it, and its onset is an
ATLAS event (`FUNDING_EVIDENCE`) so later decisions are recomputed, not
carried. Bundles without the field keep their earlier meaning.

### Status file

`stopped_at`, `local_drain_seconds`, `drain_within_deadline` and
`socket_closed_at` are set before the final status is written (one atomic
replace, as before). The status names the run's state (`STARTING`, `RUNNING`,
`DRAINING`, `STOPPED`) and the paced budget.

### Analyst latency

PILOT03 snapshots every 15 s; the analyst runs with `--poll 1 --settle 10`.
Every decision records its latency by part (settle, snapshot cadence,
pickup/poll, computation); the status gives each part's spread and the trades'
capture latency (receipt after on-chain time). Settle 10 s: the recorded write
lag of a trade window (`computed_at - known_at`) is at most 0.89 s (p99 0.88 s)
over LIVE04, LIVE05 and PILOT02 (HISTORICAL); a v3 window makes at most 12
requests at 5/s (≈ 2.4 s); evidence later than the settle is counted
(`late_evidence`), never silently dropped.

### Strategy evaluation

`evaluate` writes one record per sealed hypothesis and horizon
(`analysis/evaluations.jsonl`): the hypothesis's ledger hash, token, decision
instant, offset, horizon and result. Several horizons of one hypothesis and
several hypotheses of one token are counted openly (they are not independent
samples). The hypothetical round trip is given for the whole fee grid (0, 1,
2 % per side, ASSUMPTION) with the curve's own constant-product impact.
`strategy-hypotheses-v1` is unchanged and frozen; it already carries the
trade-flow signals (buyers, buy share, net flow, activity, creator), which stay
UNKNOWN where coverage does not support them. No outcome of PILOT03 may change
it.

### Cockpit

The pilot view (light RobinHood design, unchanged) shows for any pilot: the
run's state, the paced budget (day plan, released, spent, reserved for later
windows, headroom, deferrals), the trade flow (decoded trades, followed
launches, windows, task states per need), the missing evidence the recent
decisions name, and the latency by part. The history table gains decoded
trades (`—` where a run reported none: unknown, never zero). Earlier pilots
stay apart in the history; a synthetic run is never shown as live.

### Test flake

`test_a_claim_that_times_out_still_spends_its_place`: the step timeout bounds
the claim as well as the handler. With a 1.1 s delay injected into
`claim_next_task` it failed deterministically at the 1 s timeout (no case was
attributable). The test now uses 5 s; every assertion is unchanged.

## 3. Offline validation (SIMULATED)

`uv run python -m tests.solana.pilot_simulation --out result.json` runs the
real observer under PILOT02's run limits on one synthetic stream at PILOT02's
launch rate (390 launches over 5 400 s; 70 % quiet, 22 % active, 8 % hot),
6 900 s of virtual time, once with PILOT02's rules and once with PILOT03's.

| Metric | PILOT02 rules | PILOT03 rules |
| --- | ---: | ---: |
| Stop | `DURATION_REACHED` | `DURATION_REACHED` |
| Reserved credits (day plan at end: 980) | 1 586 | 955 |
| Requests | 1 001 | 379 |
| `EARLY_OBSERVATION` missed | 30 | 0 (10 recorded closed before selection) |
| `CURVE_BATCH_BUDGET` refusals | 188 | 0 |
| Curve reads of one launch twice within 30 s | 824 | 1 |
| Deep follows | 30 | 10 |
| Decoded trades | 7 | 20 |
| Share of the followed launches' trades captured | 0.5 % | 3.4 % |
| Trade tasks `NOT_RUN_BUDGET` | 58 | 0 |
| Trade windows complete / sampled | 0 / 26 | 1 / 15 |

The PILOT02 rules reproduce PILOT02's failure signature on this stream (all
early observations missed, 188 vs. 170 curve batch refusals, most trade windows
not run, single-digit trades), which is why the stream is used as the
reference. Before the window fix, 3 of 4 short runs (60 launches, 1 500 s)
under PILOT02's rules ended with `ERROR:IntegrityError` (section 2); after it,
every run reached its duration.

**The economic limit.** `getTransaction` is reserved at 10 credits (a
documentation conflict; no per-method billing proof exists, so the reservation
is not lowered). At the day plan, about 830 credits over the run, complete
trade capture of an active launch (tens to hundreds of trades) is not
affordable. PILOT03 will capture decoded trades for its followed launches, but
most windows will be **sampled (PARTIAL)**: counts are lower bounds, and
VECTOR, which needs COMPLETE or NET_FLOW_ONLY coverage, will mostly stay
insufficient. This is a stated expectation, not an outcome to optimize for.

## 4. Reproducibility (REPLAYED, HISTORICAL)

The PILOT02 database was re-exported read-only with the new export
(`available_since` 2026-12-15T09:01:30Z) and replayed:

- replay of the re-export: **0 reproduction mismatches**, 4 566 decisions, all
  reproduced post hoc (91 more than live: the wallet memory's onset is now an
  event and recomputes the decisions after it);
- against the decisions PILOT02 recorded live: 30 differ, all in
  `ATLAS.data_gaps`, all with a decision instant **before** the wallet memory
  existed, where the live run had already used it (a look-ahead the fix
  removes). No unexplained difference remains.

## 5. Latency (REPLAYED on PILOT02's data)

| | 60 s snapshots, settle 20 s (PILOT02) | 15 s snapshots, settle 10 s (PILOT03) |
| --- | ---: | ---: |
| p50 | 49.2 s | 16.7 s |
| p90 | 74.3 s | 23.2 s |
| max | 80.0 s | 25.0 s |
| cadence part p50 | 29.2 s | 6.7 s |
| late evidence | 0 | 0 |
| analyst CPU over the run | 48.8 s | 88.1 s |

The live run adds the poll (≤ 1 s) and the computation (cycle max 2.3 s in
PILOT02). PILOT02's live p50 was 53.5 s.

## 6. PILOT03 (open for its one run)

`PILOT03` in `src/solana/live/run.py`: approval
`RH_SOLANA_CONTINUOUS_PILOT_03`, database `solana_continuous_pilot03`, PILOT02's
limits unchanged (6 900 s including the drain, 1 500 Helius requests, 2 000
reserved credits, 5 attempts/s, 2 000 credits/5 min, 10 000 PumpPortal
messages, 20 MB, 20 reconnects, 10 concurrent and 30 total deep follows),
PILOT02's start contract (3 attempts before the first event, activation at
most 300 s old, green main CI of the activation commit). The day limits are
unchanged (20 000/day, 600 000/month, 13 000 DISCOVERY/day, 10 400/24 h
pacing) and the stricter of them applies. Its limits digest (rules frozen
before any outcome) is `0cd774c9e20b17dea7354041c65de5236e3389e6416cb4cf5d82e31382e4e553`.

## 7. Before any live run

Each of these is the operator's decision; none is implied by this work:

1. merge approval for this PR, after its CI;
2. an activation commit that opens `PILOT03` (and nothing else), its PR CI
   and merge, and the **main CI of that commit** green;
3. the concrete start approval;
4. current Helius plan and usage, key exclusivity and budgets;
5. a fresh, isolated database `solana_continuous_pilot03`;
6. clock attestation (SNTP) right before the ledger activation;
7. a PumpPortal WebSocket pre-check (PILOT01's lesson), then the ledger
   activation just before the start;
8. the watchdog and kill switch armed; one run, no resume, no repeat;
9. the analyst started with `--poll 1 --settle 10`.

It stops at the first 429, 401, 403 or redirect, at a hard budget refusal, at
its deadline or on any safety issue. Afterwards the approval is closed and a
deactivated closing version is made. `trade_release` stays `NOT_GRANTED`; no
order, signature, fill or executable trade intent exists anywhere in this path.
