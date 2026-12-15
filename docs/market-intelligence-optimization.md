# Market intelligence optimization (RH-MARKET-INTELLIGENCE-OPTIMIZATION-01)

Status: **consumed.** PILOT03 had its one run on 2026-12-15 (section 8); the
approval is closed in code and in the shared ledger, and `DISCOVERY_APPROVALS`
is empty again. The limits digest
`0cd774c9e20b17dea7354041c65de5236e3389e6416cb4cf5d82e31382e4e553` stays
pinned by a test as the record of what the run was allowed to do.

Every number below carries its origin:

- **HISTORICAL**: read (read-only) from the PILOT02 database
  `solana_continuous_pilot02`, its pilot directory or its analyst files;
- **LIVE**: measured by PILOT03 itself (section 8);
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

## 6. PILOT03 (consumed after its one run)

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

## 8. The run (LIVE, 2026-12-15)

Run `649a1dfb-04c9-4cf7-bfb3-77ea3a3c1ff2`, runtime `0833f79` (activation
merge of #160; main CI 49597209437 green before the start), database
`solana_continuous_pilot03` (fresh, schema 4). The ledger approval was issued
at 17:04:14Z, the clock confirmed by SNTP (offset +0.0005 s) and the approval
activated at 17:29:14.7Z, 0.7 s before the start.

| | |
| --- | --- |
| Window | 17:29:15Z – 19:24:15Z (6 900 s): discovery until 18:59:15Z, then deep follows only |
| Stop | `DURATION_REACHED`, `STOPPED` at 19:24:19.5Z; local drain 4.1 s of 30 s; watchdog saw the observer exit at 19:24:20Z (no TERM, no KILL) |
| PumpPortal | 1 connection, subscribed on the first attempt, 0 failed starts, 0 reconnects; 3 244 messages, 1.9 MB |
| Claims | 2 777 `NEW_TOKEN` (≈ 1 850 / h, about 7 × PILOT02's rate), 77 `MIGRATION` (20 matched), 0 duplicates, 0 gaps |
| Helius | 426 attempts: 424 answered, 2 transport errors (retried); 858 reserved credits (caps 1 500 / 2 000); 0 × 429, 0 refused, 0 after the window |
| Billing | Helius dashboard (operator) 5 983 → 6 407 = **+424**, exactly the 424 answered requests: 1 credit each, `getTransaction` and the 14 `-32015` answers included |
| Shared ledger | approval `CONSUMED`, 0 open reservations; day 2 294 / 20 000, DISCOVERY day 2 294 / 13 000 (PILOT02 + PILOT03) |
| trade_release | `NOT_GRANTED` for all 29 160 decisions; `execution: NOT_FORWARDED` throughout |

By method: `getMultipleAccounts` 277, `getTokenLargestAccounts` 56,
`getSignatureStatuses` 43, `getTransaction` 27, `getSignaturesForAddress` 21.

### Pacing and ladder (`paced-budget-v1`, `frugal-ladder-v2`)

The day plan bound the run as intended: 858 credits spent against 981
released at the end (433 credits/h), one refusal (`FINALITY_DEFERRED`), no
`CURVE_BATCH_BUDGET` refusal. Every one of the 2 777 launches was probed
(merged reads: 202 batched passes); 876 reached `WATCH`, 12 `DEEP_FOLLOW`
(of 30 allowed), 2 695 were released inactive, 3 ended `STATE_UNKNOWN`
(`RUN_ENDED`).

### Trades captured (LIVE)

| | PILOT02 | PILOT03 | Simulation, PILOT03 rules |
| --- | ---: | ---: | ---: |
| Decoded trades stored | 0 | **9** (9 buys, 0 sells) | 20 |
| of which the creator's own first buy | – | 8 | – |
| Launches with a trade | 0 | 8 | – |
| Trade windows | 0 stored (75 not run) | 25 (12 incomplete, 13 unchanged); 0 complete | 1 complete / 15 sampled |
| `EARLY_OBSERVATION` missed | 30 | 0 (12 `WINDOW_CLOSED` before selection) | 0 |
| `TRADE_ACTIVITY` `NOT_RUN_BUDGET` | 75 | 0 (2 missed, 9 closed) | 0 |
| `getTransaction` answered `-32015` | – | 14 of 27 | – |

Trades were captured, but almost only the creation transaction: the
catch-up window reads oldest first, and its first transaction is the
creator's buy. Of the later transactions, about half were refused by the
provider as a transaction version newer than `maxSupportedTransactionVersion:
0` (`RPC_-32015`, a window gap, `SAMPLED`). Capture latency (receipt after
on-chain time) p50 285 s, max 627 s (n = 9). Trade flow therefore stayed
`UNKNOWN` for the market: no sell was observed, and nothing here says there
was none.

### Analysis during the run (LIVE)

The analyst processed 329 snapshots (every 15 s) and recorded 29 160
decisions for 2 777 launches (0 refused at intake, 0 late evidence, 2 pending
at the end, 91 folded later). Hash-chain heads: decisions `9365bdcb…c428`,
hypotheses `9ba0a854…481a`.

| | PILOT02 (live) | PILOT03 (live) | Replay, PILOT03 cadence |
| --- | ---: | ---: | ---: |
| Latency p50 | 53.5 s | **23.8 s** | 16.7 s |
| Latency p90 | 76.8 s | **32.2 s** | 23.2 s |
| Latency max | 86.2 s | 296.7 s | 25.0 s |
| Parts p50: settle / cadence / pickup / compute | – | 10.0 / 10.6 / 1.1 / 2.0 s | – |
| Cycle max | 2.27 s | 8.54 s | – |
| Analyst CPU / RSS | 51.8 s / 223 MiB | 618.6 s / 870 MiB | 88.1 s / – |
| Reproduction mismatches | 3 508 | 36 | 0 |
| `ATLAS_STALE` (share of blocks) | 2 285 (51 %) | 5 540 (20 %) | – |

The p50/p90 improvement is the cadence change (60 s → 15 s, settle 20 s →
10 s). The live figures stay above the replay because the run had about 7 ×
PILOT02's launches: computation (p90 3.1 s) and occasional cadence spikes
(max 283 s) set the tail.

| Role | What it did (29 160 decisions) |
| --- | --- |
| COMMANDER | 17 954 assessed (8 558 `WATCH`, 5 495 `REJECT_ANALYTICAL`, 3 884 release, 17 `WATCH_HYPOTHESIS`), 11 206 deferred |
| SENTINEL | gate recorded for all; hard gates unchanged |
| ORBIT | 11 300 assessed (6 946 `NET_OUTFLOW`, 3 570 `INACTIVE`, 784 `NET_INFLOW`, curve flow), 17 860 abstained; trade-flow evidence for 10 launches only |
| ATLAS | 29 052 assessed: 431 `CLEAR`, the rest `INSUFFICIENT_DATA` (holders not read for unfollowed launches, creator history) |
| SIGNAL | 260 assessed (226 `CREATOR_ONLY_ACTIVITY`), 28 900 abstained (`TRADE_FLOW_NOT_CAPTURED`) |
| VECTOR | 3 235 assessed (reserve-adjusted price path, dormant), 25 925 abstained; verdict always `INSUFFICIENT_MARKET_HISTORY` |
| PULSE | 1 282 assessed (phase held dormant/fading, transitions), 27 878 abstained; always `NOT_TRIGGERED` |
| ANCHOR | 12 353 assessed (curve liquidity bounds), 16 807 abstained (state stale); always `QUOTE_UNKNOWN` |
| FUSE | 17 954 assessed (9 337 convergent adverse, 7 312 single-source adverse, 26 divergent) |
| LEDGER | 29 160 decisions and 616 hypotheses in hash chains |

Dispositions: 28 055 `BLOCKED_INSUFFICIENT_EVIDENCE` (22 515
`ATLAS_INSUFFICIENT`, 5 540 `ATLAS_STALE`), 1 105 `DEFERRED` (431
`VECTOR_TRADE_SETUP_EVIDENCE_MISSING`, 404 `ORBIT_UNKNOWN`, 270
`ATLAS_ONCHAIN_EVIDENCE_MISSING`).

### Strategy hypotheses (HYPOTHETICAL_NOT_EXECUTABLE)

`strategy-hypotheses-v1` (unchanged, frozen) sealed 616 hypotheses during the
run: 338 `early_inflow:HIGH->UP`, 214 `price_move:DOWN->DOWN`, 63
`price_move:UP->UP`, 1 `top10:CONCENTRATED->DOWN`. `evaluate` read the
outcomes afterwards: 1 848 evaluation records for 563 hypotheses (not
independent), 94 hit, 1 055 missed; no comparable outcome for 375 incomplete
observations, 229 elapsed before the decision, 45 closed curves, 28 not
comparable, 22 pending.

| Rule | Hit | Miss | Excluded |
| --- | ---: | ---: | ---: |
| `early_inflow:HIGH->UP` | 57 | 603 | 354 |
| `price_move:DOWN->DOWN` | 21 | 350 | 271 |
| `price_move:UP->UP` | 16 | 102 | 71 |

Zero-fee medians on the curve's own reserves, e.g. `early_inflow:HIGH->UP`
−12.7 % at 120/300 (n = 93) and −40.1 % at 60/900 (n = 133);
`price_move:DOWN->DOWN` about 0 % at 300/900 (n = 115). As in PILOT02 this
is no evidence of an edge or a loss: two hours, no executable quote, fee,
latency or exit liquidity, selection biased. Nothing was tuned on it.

### Findings

1. **The pacing works.** The day plan held the run at 433 credits/h with no
   batch refusal and no unrun trade window, at 7 × PILOT02's launch rate.
2. **Trades are captured, but not the market.** 9 trades, 8 of them the
   creator's first buy; 0 sells. ORBIT, VECTOR, PULSE and SIGNAL stayed
   without trade flow for all but 10 launches.
3. **`-32015` is the next limit.** 14 of 27 `getTransaction` calls were
   refused as a newer transaction version; with `maxSupportedTransactionVersion:
   0` those transactions cannot be decoded. A fix needs its own order.
4. **Freshness improved.** `ATLAS_STALE` fell from 51 % to 20 % of the
   blocks; the remaining ATLAS gaps are holders not read for unfollowed
   launches.
5. **Reproduction.** 36 mismatches against 3 508 in PILOT02, where 0 was
   expected; their cause is not yet traced.
6. **Billing.** 1 credit per answered request again, this time exactly
   (+424 for 424).

The evidence is held outside the repository, read-only: the pilot directory
(10 files with SHA-256 sums), the database dump (restore-verified on 24
tables) and the launcher artefacts.

