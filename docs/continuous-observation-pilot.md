# Continuous observation pilot (RH-CONTINUOUS-OBSERVATION-PILOT-01)

Status: **ran once, consumed, disabled**. The approval
`RH_SOLANA_CONTINUOUS_PILOT_01` (`PILOT01` in `src/solana/live/run.py`) was opened
by its own activation commit (#154) after the operator's start approval. It had
its one run on 2026-12-14 (see "The one pilot run" below) and is now in
`CONSUMED_APPROVALS`, in the runner and in the shared ledger. `DISCOVERY_APPROVALS`
is empty: `discovery-live` refuses every approval. No resume, no repeat.

Phase 0 rules hold throughout: no order, no signature, no TradeIntent. Every
analysis record carries `execution: NOT_FORWARDED` and
`trade_release: NOT_GRANTED`; the analyst stops if one ever does not.

## What runs

There are two processes. Each writes only its own owner-only files under one
pilot directory (`0700`, outside the repository, never reused):

```
<pilot-dir>/
  ladder.jsonl              observer: every ladder transition (seq-numbered)
  observer-status.json      observer: status every 15 s, final=true at the end
  snapshots/bundle-NNNNN.json  observer: evidence bundle every 60 s (3 kept)
  analysis/decisions.jsonl  analyst: hash-chained compact decisions
  analysis/hypotheses.jsonl analyst: hash-chained strategy hypotheses
  analysis/status.json      analyst: latency, queue, CPU/RSS, counts
  analysis/evaluation.json  analyst (after the run): hypothesis outcomes
```

1. **Observer** (`python -m src.solana.live.run discovery-live --pilot-dir …`).
   It is the LIVE04/05 combined observer (PumpPortal discovery, Helius base
   reads, deep follows, shared ledger, exclusivity, watchdog identity). The
   frugal ladder decides who is read and who is followed.
2. **Analyst** (`python -m src.offline.liveanalyst run --pilot-dir …`).
   It polls the newest snapshot, builds the event schedule (`src.offline.events`)
   and runs the multi-agent pipeline only for launches with new *settled*
   decisions (instant ≤ snapshot − 20 s). Only the specialists an event touches
   are recomputed. The flow is specialists → FUSE → COMMANDER → SENTINEL →
   LEDGER. The analyst runs under the network lock: it makes no provider or
   model call.

The import boundary stays intact: `src.solana` never imports `src.offline`, and
the offline layer never imports `src.solana`. The two processes meet only
through the owner-only bundle file (`rh-solana-evidence-v1`).

## The frugal ladder (`src/solana/live/ladder.py`, `frugal-ladder-v1`)

`CLAIM_ONLY → PROBE → WATCH → DEEP_FOLLOW → RELEASED`, or `STATE_UNKNOWN`.

- Every claim enters `CLAIM_ONLY`. **CLAIM_ONLY means not observed. It never
  means inactive, quiet or safe.**
- `PROBE` admission is paced against the credit budget:
  `paced(now) = min(budget, burst + budget × elapsed / horizon)`. Under load
  (`max_active`, pacing, or a passed probe window) launches stay `CLAIM_ONLY`
  and the reason is journalled.
- At `check_at` (300 s) a check read judges the launch: unchanged reserves are
  `RELEASED_INACTIVE` (with a seeded exploration share kept in `WATCH`), a
  completed curve is released, and active launches go to `WATCH`.
- Watch reads at 900 s and 1800 s. Promotion to `DEEP_FOLLOW` goes by measured
  growth, with at most **10 concurrent deep follows** and never more promotions
  in all (`max_deep_total`) than the depth collection can follow
  (`max_followed`). `CombinedConfig` refuses any other pairing.
- A missed read (probe, check or watch, after the grace period) gives
  `STATE_UNKNOWN`, never an inference. At run end every observed launch becomes
  `STATE_UNKNOWN` (`RUN_ENDED`).
- There is no look-ahead: reads after `now` are refused (`FUTURE_READ_REFUSED`),
  and claims detected after `now` are not admitted. Reads are deduplicated, and
  claims are idempotent.

The earlier frugal *simulation* (`src/offline/frugal.py`) remains the baseline
against which the pilot's measured capacity is compared.

## PILOT01 limits (as ordered)

| Limit | Value |
|---|---|
| Database | `solana_continuous_pilot01` (fresh; no existing database is migrated) |
| Duration | provider window ≤ 6 900 s; kill at ≤ 7 080 s (≤ 120 min including shutdown) |
| Helius | 2 000 reserved credits, 1 500 requests, 5 attempts/s, 2 000 credits per 300 s |
| PumpPortal | 10 000 messages, 20 MB, 20 reconnects |
| Ladder | budget 2 000, max 300 active, max 10 concurrent and 30 total deep follows, deep follow 1 200 s |
| Depth | ladder selection only, no mayhem slots, discovery ≤ 5 400 s |
| Internal hard limits | unchanged (20 000/day, 600 000/month, discovery share 13 000) |

The run stops at once, under control, on: HTTP 429, 401 or 403, or a redirect; a
budget refusal; the deadline; loss of exclusivity; an unsafe process or run
identity; or an operator stop. There is no resume and no second run. The
approval is consumed by its claim (marker file and DB claim row).

The `limits_digest` values of LIVE04 and LIVE05 are pinned by
`tests/solana/test_pilot01_approval.py`: adding the pilot changed nothing an
earlier run was bound to.

## Operator sequence (after explicit approvals only)

1. Merge approval, then main CI green.
2. A concrete pilot start approval that names the SHA, database, time window and
   budget. The operator confirms the Helius plan and current usage, the budget,
   and that the key is used by nothing else.
3. An activation commit puts `PILOT01` into `DISCOVERY_APPROVALS` (reviewed, CI
   green).
4. Create the fresh database `solana_continuous_pilot01` and migrate it. Prove
   isolation: no other run, no shared tables. Attest the time source. Check the
   watchdog and the kill switch.
5. Start the observer with `--pilot-dir` and `--identity-file`, then the analyst
   on the same pilot directory.
6. After the stop:
   - run `liveanalyst evaluate`;
   - add the key to `CONSUMED_APPROVALS` and remove it from
     `DISCOVERY_APPROVALS` (disabled final version);
   - secure the evidence (pilot directory and database dump, owner-only).

## The one pilot run (2026-12-14)

Run `eb531452-d344-42e1-ad2b-7e461ef63b49`, code `0a57b86`, database
`solana_continuous_pilot01` (fresh, schema 4).

- **Window.** Started 20:58:31Z. The provider deadline was 22:53:31Z and the
  watchdog kill would have come at 22:56:31Z.
- **End.** 21:12:16Z, `BUDGET_EXHAUSTED:RECONNECTS_EXHAUSTED`, after 13 min 45 s.
- **Ledger.** The shared-ledger approval ended `CONSUMED`. The watchdog saw the
  observer end on its own (`observer_gone`), and the analyst ended `final`.

What happened:

- **The PumpPortal discovery stream never connected.** There were 21
  connection attempts, every one a `disconnect:TimeoutError`, and 20 reconnects,
  which is the ordered cap. Not one subscription was acknowledged.
- **No data, no provider request.** 0 WebSocket messages and 0 bytes were
  received, so there were 0 claims and 0 launches. The ladder admitted nobody,
  so no Helius request was sent: 0 attempts, 0 reserved credits.
- **The guard behaved as designed.** It stopped the run on the reconnect cap
  instead of waiting out the window.
- **The cause is unverified.** Before the run, a plain TCP connect to
  `pumpportal.fun:443` succeeded, and DNS resolved. The WebSocket handshake
  timed out inside the run. Whether the cause was a provider outage, a ban, or
  the network path is NOT_VERIFIED: diagnosing it would need further provider
  contact, which the order does not allow.
- **One launcher refusal before the run.** The first launcher attempt (20:56Z)
  stopped before any provider contact: its one SNTP reading timed out. The
  approval was not claimed. The launcher now tries SNTP up to five times; the
  second attempt started the run.

The run leaves no basis for evaluating the pilot:

- capacity against the simulation;
- credits per stage;
- coverage and freshness;
- agent correctness on live data;
- ANCHOR with fresher data;
- the hypotheses.

The analyst recorded 0 cases, 0 decisions and 0 hypotheses (`evaluate`:
nothing to evaluate). The capacity figures in "Verification without a provider"
remain the only evidence, and they come from replays and simulation, not from
live data.

Integrity:

- **Historical databases unchanged.** LIVE02, LIVE04, LIVE05 and wallet
  intelligence have byte-identical table digests before and after the run.
- **Shared ledger only gained rows.** It gained the approval, its events and two
  clock events (the operator clock confirmation after the gap of more than 6 h).
  Day and month counters are unchanged: 0 credits.
- **Evidence is owner-only and outside the repository:**
  - the database dump;
  - the pilot directory;
  - the logs;
  - the analyst and evaluate output.

## Cockpit

`GET /api/agents/pilot` (read-only; `AGENT_PILOT_DIR` names the parent of the
pilot directories) serves the newest pilot as its own files say:

- `state` is one of NONE, RUNNING, STALLED (no status for 60 s), FINISHED,
  UNVERIFIED or UNREADABLE;
- `kind` is `SYNTHETIC_FIXTURE` or `LIVE_OBSERVATION`;
- the response holds ladder stages, budget, queue, analysis latency and
  resources, the newest verdicts per agent, intake refusals, hypotheses, and
  chain integrity (VERIFIED / EMPTY / UNVERIFIED).

Files that are not owner-only, and broken hash chains, are not served as
verified. The agents page shows this in the light design. A fixture is labelled
SYNTHETIC and never shown as live. Without a pilot, the page says plainly that
there is no live observation.

## Robustness

- The status and snapshot writes share one lock, so a late write from a
  cancelled worker thread never races the final status.
- A failure of the pilot loop ends the run as a failure, never as a quiet stop.
- A snapshot's export instant is taken *after* its database read, so the
  snapshot holds nothing known after its own instant.
- The analyst counts `late_evidence`: observations that appear in a snapshot
  although they were known before the previous snapshot's settled instant.
  This is what the 20-s settle must absorb, and it is measured in the pilot,
  not assumed.
- An unreadable snapshot is retried three times. If the final snapshot cannot
  be read, the analysis ends `FINAL_SNAPSHOT_UNREADABLE`.
- `pilot-fixture` refuses every database an approved run is bound to, so
  synthetic rows never reach `solana_continuous_pilot01`.
- The cockpit serves no unverified journal content. A finished analysis must
  match its own totals. A pilot whose mode is not known is never shown as live.

Limitations:

- A launch is re-analysed only when it gets a new settled decision. Its earlier
  decisions are checked again only then.
- The hash chains detect accidental change. They are not signatures.

## Verification without a provider

**Fixture pilot, end to end.** The observer runs as `pilot-fixture` (synthetic
stream, own scratch PostgreSQL cluster) and the analyst runs concurrently as its
own process:

- the ladder took 8 launches to PROBE, 5 to WATCH and 3 to DEEP_FOLLOW; 6 were
  released and 2 ended STATE_UNKNOWN (`PROBE_NOT_READ`);
- 444 of 2 000 credits were used, 93 requests;
- the analyst stopped on `OBSERVER_FINAL`;
- COMMANDER refused all 8 fixture cases at intake (`FIXTURE_MARKET`: a fixture
  is never a market) and recorded each refusal once;
- no hypothesis was made about a fixture.

**Live-as-if simulation** (`liveanalyst simulate`). A recorded bundle is cut
into 60-s snapshots (no observation after the cut) and analysed incrementally.
The result is then compared with the post-hoc event replay of the whole bundle:

| Bundle | Cases | Post-hoc decisions reproduced live | Mismatches | Live-only |
|---|---|---|---|---|
| LIVE05 | 171 | 3 636 / 3 636 | 0 | 1 |
| LIVE04 | 488 | 7 951 / 7 951 | 0 | 5 |
| LIVE02/03 | 682 | 6 049 / 6 049 | 0 | 0 |

Every post-hoc decision is reproduced exactly, with the same digest, at the same
instant. The live-only decisions are low-priority batches (freshness or dormancy
expiry). The post-hoc queue folds such a batch into a following one because it
knows that one will come; a live system cannot know this, so it decides the
batch when it is due. The earlier positional comparison hid this and would have
dropped the later, important decision. Decisions are now keyed by instant.

Analysis latency (decision instant to record) was p50 50 s and p90 74 s. This
is the 20-s settle time plus the 60-s snapshot cadence; snapshot cadence in the
pilot is the same. A cycle took 0.1–1.7 s on average and at most 3.2 s; the analyst's resident memory peaked at 0.47–0.84 GB.

## Quality review (blind, MODEL_REFERENCE_NOT_HUMAN)

The review covered 30 stratified cases each for FUSE, ATLAS, PULSE and ANCHOR,
drawn from the LIVE02–05 event replays (seed `rh-quality-review-blind-v1`,
private files outside the repository). The reference judgement was made blind
from point-in-time evidence and the role contracts alone. **The reference was
made by a model, not a human**, so it is a second reading, not ground truth.

| Agent | Agreement before | After fixes | Remaining differences |
|---|---|---|---|
| PULSE | 30/30 | 30/30 | trigger part untestable: VECTOR filed no setup |
| FUSE (claim vs read) | 30/30 | 30/30 | — |
| FUSE (explanation) | 27/30 | 30/30 | resolution kept conservative (see below) |
| ANCHOR (fresh/stale) | 26/30 | 30/30 | curve variant outside the standard without a mayhem flag (definition) |
| ATLAS (integrity) | 27/30 | 29/30 | disposal evidenced only by balances (definition) |
| ATLAS (creator sale) | 21/30 | 22/30, no false "no sale" left | sales evidenced only by balances (definition) |

Implementation errors fixed:

- **ANCHOR** measured state age from the *first* read of an unchanged state.
  A fresh read that repeats the state is now current, as PULSE already measured
  it. `state_unchanged_since_seconds` is kept as a separate fact.
- **FUSE** explained a claim/read gap with "reserve-adjusting curve possible"
  even when known trades between claim and read reach the read exactly. Known
  trades now come first, and `known_trades_reach_read` is recorded. The
  resolution stays `UNRESOLVED`, because the claim's own pre-trade state is not
  proven.
- **ATLAS** answered "not observed under continuous coverage" while the evidence
  contradicted it: the creator's holding fell to zero or decreased, or the claim
  and our read named different creators. The answer is now
  `UNKNOWN_COVERAGE_CONTRADICTED` (fail closed: sale and transfer are not told
  apart).
- **ATLAS** reported "no risk found in the evidence read" (in full) while the
  claim and our read named different creators. Such cases are now
  `NO_RISK_FOUND_PARTIAL`, with the uncertainty `CREATOR_CONFLICT_CLAIM_VS_READ`.
- The **model task wording** for ANCHOR said "marginal price 2 %", but the
  computation (0.02 × virtual quote) is a 2 % *average-price* impact. The
  wording is corrected.

Definition gaps, recorded but not decided here:

- curves outside the standard parameters without a mayhem flag;
- FUSE has no label for "trades evidenced but not captured", and "COVERED"
  windows that are contradicted by reserve changes;
- ATLAS has no label for disposal evidenced only by balances, no materiality
  threshold for "among top holders", and the denominator for mayhem tokens;
- ANCHOR's `buy_bounded_by_real_token_reserves` has ambiguous polarity.

## Strategy observation

From 60, 120 and 300 s after detection, the analyst seals every signal band
that `strategy-hypotheses-v1` maps to an expected move. It does this *before*
any outcome exists. Each hypothesis records:

- the evidence available at the instant;
- the expected direction and threshold, and the rationale;
- confidence `UNCALIBRATED`, the uncertainty and the invalidation;
- the horizons 300, 900 and 1 800 s;
- the label `HYPOTHETICAL_NOT_EXECUTABLE`.

`liveanalyst evaluate` reads the outcomes only after the run. It reports hit or
miss per horizon, missing outcomes, and zero-fee round trips (fee levels as in
the strategy study; no executable quote, no profitability claim). No parameter
is tuned on pilot outcomes.
