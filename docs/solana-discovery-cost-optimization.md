# Solana discovery — cost-optimised 24/7 observation (prepared, not run live)

Order `RH_SOLANA_DISCOVERY_COST_OPTIMIZATION_01`, stacked on Stage 02 (PR #127).
Goal: a discovery system that can run around the clock at **0 EUR provider
cost**, without an own Solana node and without any paid plan. Observation
only: no trade, buy, sell, approval or signing path exists, and none was
added. No provider was called while building this stage; every provider fact
below was read from official documentation on 2026-12-06 and is marked where
it is not confirmed.

> Follow-up: `docs/solana-discovery-data-quality.md` (launch mode, price and
> liquidity quality, outcome comparability, the expected / reserved / billed
> credit model confirmed by LIVE02, the approved-window enforcement, and the
> consumption of approval `RH_SOLANA_LIVE_OBSERVATION_02`).

## Boundaries (unchanged, enforced in code and tests)

- No signing, no wallet, no transaction building, no PAPER or LIVE trade
  (`tests/solana/test_isolation.py`).
- PumpPortal: only `subscribeNewToken` and `subscribeMigration` can ever be
  sent (`ALLOWED_METHODS` in `src/solana/live/pumpportal.py`). The metered
  `subscribeTokenTrade` / `subscribeAccountTrade` and the trading API are not
  reachable: the outgoing-frame allowlist refuses them, the URL is a constant
  without an API key, and tests assert both.
- Every Helius HTTP attempt (including retries) is charged to a persistent
  day / month / run budget **before** it is sent; an unknown method has no
  documented cost and is refused (`UnknownMethodCost`).
- A budget key, once exhausted, stays exhausted. There is no reset command.
  `RH_SOLANA_LIVE_OBSERVATION_01` is consumed: its ledger row stays exhausted
  and the `live` command refuses it in code on any database. The next live
  run needs the new key `RH_SOLANA_LIVE_OBSERVATION_02` and an explicit
  operator approval.
- UNKNOWN stays UNKNOWN: provider claims are never shown as on-chain facts,
  missing score dimensions are never filled, missing outcomes never invented.

## Architecture (Phases A–C)

| Part | Module | What it does |
|---|---|---|
| Free discovery | `live/pumpportal.py` | One WebSocket to `wss://pumpportal.fun/api/data`, the two free subscriptions, bounded backed-off reconnects, defensive parser (64 KiB frame cap, every field optional and validated), duplicate suppression, gap recording while disconnected. |
| Claims | `live/claims.py` | A `NEW_TOKEN` claim becomes a launch flagged `PROVIDER_CLAIM_PUMPPORTAL`, `UNVERIFIED_ON_CHAIN`, `SLOT_UNKNOWN`; provider numbers stay provider text in `solana_provider_claims`. A `MIGRATION` claim only adds `MIGRATION_CLAIMED` and prioritises a curve read; the phase moves only on on-chain evidence. One claim per (provider, kind, signature), one launch per curve. |
| Selective enrichment | `live/enrichment.py`, `accounts.py` | Batched Helius reads by priority: accounts (mint + curve, 50 launches per `getMultipleAccounts`), curve snapshots at outcome due times (100 per call), holder reads (signals + deterministic 2 % sample), latency samples (0.5 %, `getTransaction`). Decoders for SPL mint, Token-2022 extensions and the pump.fun `BondingCurve` (owner and discriminator checked, trailing fields tolerated as documented). |
| Finality | `live/backfill.py`, `live/state.py` | `getSignatureStatuses`, 256 per call, every pass, bounded; `PROCESSED → CONFIRMED → FINALIZED`, `DROPPED`, `UNVERIFIED` (never checked before expiry). Missing finality stays UNKNOWN. |
| Budget ledger | `live/costs.py`, `live/ledger.py` | Per provider and period (`DAY`, `MONTH`, `RUN`) rows; admission is one conditional `UPDATE … WHERE used + cost <= limit` per row inside one transaction (atomic on SQLite and PostgreSQL, restart-safe, UTC day / calendar-month periods). |
| Combined observer | `live/combined.py`, `live/run.py` | Discovery loop and Helius loop. A Helius exhaustion **pauses** enrichment and finality; discovery continues within its own PumpPortal limits. A PumpPortal exhaustion stops the run (fail closed). No other provider is tried. |
| Schema v2 | `persistence.py`, `discovery/sql.py` | Additive: `solana_provider_claims`, `solana_provider_budgets`, `solana_account_snapshots`. v1 data untouched; the read-only API serves v1 and v2 databases. |

## Provider matrix

| Provider / method | Cost (official) | Rate / limits (official) | Auth | Used here | Status |
|---|---|---|---|---|---|
| PumpPortal `subscribeNewToken` | free: "There is no charge for data received from the subscribeNewToken and subscribeMigration methods." | one WebSocket at a time; ≤ 200 subscription messages/s; ≤ 5000 addresses per message; bans expire hourly | **unverified** (see below) | discovery | adopted |
| PumpPortal `subscribeMigration` | free (same sentence) | same connection | **unverified** | migration claims | adopted |
| PumpPortal `subscribeTokenTrade` / `subscribeAccountTrade` | metered, 0.01 SOL per 10,000 events/messages | needs API key + wallet funded with ≥ 0.02 SOL | API key | **never** | excluded in code |
| PumpPortal trading API (Local 0.5 %, Lightning 1 %) | fee per trade | 25 req/s | key | **never** | excluded |
| Helius Free RPC | 1,000,000 credits / month, no documented daily cap | 10 req/s RPC, DAS 2 req/s, 5 concurrent WS | API key (operator's, never in git) | enrichment, finality | adopted (1-credit methods) |
| `getMultipleAccounts` (≤ 100) / `getSignatureStatuses` (≤ 256) / `getTokenLargestAccounts` / `getAccountInfo` | 1 credit | shared 10 req/s | key | yes | adopted |
| `getTransaction` / `getSignaturesForAddress` | docs conflict: 1 (credits page) vs 10 (method reference) — **charged as 10** | batch ≤ 100 | key | latency sample only | adopted, conservative |
| `getProgramAccounts`, DAS (`getAsset`, `getTokenAccounts`) | 10 credits | 5/s, DAS 2/s | key | no | not needed |
| Helius WebSocket (`logsSubscribe`) | 2 credits / 0.1 MB + 1 per connect | 5 connections | key | not in this stage (LIVE01 full stream: 34.9 MB/min ≈ 700 credits/min) | **not** the default source any more |
| GeckoTerminal public API | free | 10 calls/min (paid ×25) | not stated | no | evaluated, see Phase F |
| DexScreener API | free | 60 req/min for profile endpoints; pair/token endpoint limits not stated in fetched docs | not stated | no | evaluated, see Phase F |

Sources: pumpportal.fun/data-api/real-time/, /fees/, /FAQ/, /legal;
helius.dev/docs/billing/credits, /plans, /rate-limits, RPC method reference;
geckoterminal.com/dex-api; docs.dexscreener.com/api/reference and API terms.

### PumpPortal properties that are **not verified**

1. **Keyless use of the free methods.** The documented endpoint is
   `wss://pumpportal.fun/api/data?api-key=…`. The docs say subscribing "to
   tokens or accounts requires a PumpPortal API key and linked wallet funded
   with at least 0.02 SOL" and (Fees, from 2026-05-01) "Trading data is only
   available to users who subscribe with a PumpPortal API key". Whether
   `subscribeNewToken` / `subscribeMigration` work **without** a key is not
   stated. The adapter connects without a key. If the provider refuses, the
   run records the refusal and stops: no key, no wallet and no funding are
   ever added (that would be a paid prerequisite and is out of scope).
2. **Event schema.** No payload schema is documented. Fields read
   (`signature`, `mint`, `traderPublicKey`, `txType`, `bondingCurveKey`,
   `vTokensInBondingCurve`, `vSolInBondingCurve`, `marketCapSol`, `name`,
   `symbol`, `uri`, `pool`) are each optional and validated; anything absent or
   malformed stays UNKNOWN and the message is counted, not guessed at.
3. **Completeness.** No sequence numbers: messages lost while connected, or
   never sent by the provider, are undetectable from the stream. Disconnected
   intervals are recorded as discovery gaps. **No market coverage is claimed.**
4. **Latency.** "typically … less than 100 msec delayed behind gRPC data if you
   run a server in New York" — a provider statement; here latency is measured
   only on a 0.5 % `getTransaction` sample.
5. **Commitment.** Stated as `processed`. Claims are therefore stored as
   `processed`, never as `confirmed` or `finalized`; a reorged-out create is
   caught by finality (`DROPPED`) or by `NOT_FOUND` account reads.
6. **Incoming message limits** and whether non-trade messages count toward
   the trade meter: not stated. Irrelevant while no trade subscription exists,
   but our own caps bound messages, bytes and reconnects anyway.

## LIVE01 findings and fixes (Phase D)

| Finding | Root cause | Fix |
|---|---|---|
| `QUOTE_MINT_UNSET` on 18 / 25 launches | The current pump.fun IDL (pump-public-docs `e244b35`, pinned hash unchanged) documents `quote_mint = Pubkey::default()` **for SOL-paired coins**. | Default pubkey → WSOL **by the documented IDL rule**, flagged `QUOTE_MINT_SOL_BY_IDL_DEFAULT` (visible, not silent). Custom quotes use the `quote_*` fields (the `sol_*` fields disagree for them, flagged `SOL_FIELDS_DIFFER_FROM_QUOTE_FIELDS`); 7 launches without price now priced from evidence. Decimals stay UNKNOWN until a mint account is read. |
| 141 undecoded events | Real IDL events the decoder had no layout for (admin, fee, volume events). | All 32 IDL event names pinned (`tests/solana/idl/excerpt.json`); known-but-ignored events are counted as `ignored_events`, only truly unknown discriminators as `undecoded_events`. |
| 0 RPC requests in 60 s, finality unchecked | Finality tracking started at the **pass** time instead of the detection time, so the first check needed a second 30-s pass; the run ended first. | Tracking uses `first_detected_at`; status cache 90 s; bounded per pass (256 signatures, one call); unchecked signatures expire as `UNVERIFIED`, seen-then-null as `DROPPED`. Drain stays bounded (15 s). |
| Outcome windows `PENDING` after stop | Only a running observer settles windows. | Views derive `INCOMPLETE_OBSERVATION` (reason `OBSERVER_NOT_RUNNING_AT_DUE_TIME` / `NOT_MEASURED_BY_DUE_TIME`, marked `derived`) for overdue windows without a measurement — read-only, nothing written, no value invented. The next observer run persists it. |

### Known test flakes (not masked)

The two timing-sensitive Robinhood tests documented in
`docs/solana-discovery-stage-02.md` ("Known test flake") are unchanged. Full
suites for this stage were therefore run **sequentially**, never two at once.
The `entryhalt` failure seen once in a worktree without `.env` was
environmental (`DATABASE_URL` unset), not a flake; with the test database URL
set it passes.

## 5D score supply paths (Phase E)

Equal weights, `min_coverage = 0.6`: a total needs at least 3 of 5 known
dimensions. Thresholds unchanged (no market data to calibrate them).

| Dimension | Evidence needed | Supply in cost-optimised mode | Expected coverage |
|---|---|---|---|
| **GAP** | phase + detection latency (creation time) | Phase from curve account (`complete`). Creation time only from a sampled `getTransaction` block time (0.5 %, 10 credits) of a successful transaction naming the pump program, the mint and its curve; otherwise `CREATION_TIME_UNKNOWN`. Post-curve launches: LOW by phase. | ≈ 0.5 % of bonding-curve launches. **Open:** a cheaper creation-time source (e.g. `created_at_slot` from the curve + slot time) needs a documented-cost method; not added. |
| **LIQUIDITY** | quote held by the curve + bands for the quote mint | `ACCOUNTS` read: `real_quote_reserves` from the `BondingCurve` account, batched (50 launches / credit). Bands exist for WSOL only. | ≈ all WSOL-quoted launches the budget reads (720 credits/day at 36k launches); custom quotes → `QUOTE_MINT_WITHOUT_BANDS`. |
| **SPEED** | observed trade rate | No trade stream in free mode (trade subscriptions are paid; the Helius log stream costs ≈ 700 credits/min). | **UNKNOWN** (`TRADES_NOT_OBSERVED_FOR_CLAIM_DISCOVERY`). |
| **WHALES** | flow concentration of observed buys | same | **UNKNOWN**. Holder concentration (`getTokenLargestAccounts`) is a separate fact, shown apart, never mapped into WHALES. |
| **PULSE** | distinct traders | same | **UNKNOWN**. |

Consequence, stated plainly: in scenarios A and B **no launch reaches a 5D
total** (at most GAP + LIQUIDITY = 0.4 coverage). Launches appear unscored in
the watch list with their completeness (`n/5`) and evidence quality. Safety is
shown separately (`NOT_ASSESSED`) — mint/freeze authority and Token-2022
extensions are reported as facts, not as a safety verdict. Because holder
reads for "signals" key on a score total, they currently run on the 2 %
deterministic sample only (low and unscored launches included — the sample is
not biased toward high scores).

Supply path for SPEED / WHALES / PULSE (open, next stage, needs its own
budget approval): a targeted per-curve `logsSubscribe` (mentions the curve)
for a bounded, sampled set of launches, charged at 2 credits / 0.1 MB.

## Outcome data sources (Phase F)

| Source | Bonding-curve phase | After AMM migration | Free terms | Decision |
|---|---|---|---|---|
| Helius `getMultipleAccounts` curve snapshot | **yes** (reserves → price, liquidity, `complete`) | curve frozen; PumpSwap pool not read in this stage | 1 credit / 100 curves | **adopted**: point samples at each window's due time |
| Helius `getSignatureStatuses` | finality only | — | 1 credit / 256 | adopted |
| Helius `getTokenLargestAccounts` | holder snapshot | yes | 1 credit | adopted, selective |
| PumpPortal `subscribeMigration` | migration claim | — | free | adopted (claim, verified by curve `complete`) |
| GeckoTerminal | pump.fun pools before migration: **not verified** (endpoint docs not retrievable; apiguide redirects to CoinGecko docs) | pools / OHLCV after migration (documented generally, not verified for PumpSwap) | 10 calls/min | **not adopted**; 14,400 calls/day cannot follow 36k launches; candidate for a sampled post-migration check |
| DexScreener | not verified | pairs by token (limits for pair endpoints not stated) | 60 req/min on profile endpoints; non-compete clause | **not adopted**; same reason |
| Free real-time trade data | **does not exist** at 0 EUR among the evaluated sources | — | — | stated as open |

No scraping, no undocumented endpoints, no rate-limit evasion.

| Window | 5 min | 15 min | 30 min | 1 h | 6 h | 24 h | 72 h |
|---|---|---|---|---|---|---|---|
| Supply | curve snapshot | curve snapshot | curve snapshot | curve snapshot | curve snapshot | curve snapshot | curve snapshot |
| Measures | price / liquidity / `complete` at due time | same | same | same | same (often migrated → post-curve price **UNKNOWN**) | same | same |
| Not supplied | volume, trader activity, max drawdown between samples (no trade stream) | same | same | same | + PumpSwap pool price after migration (open) | same | same |

A window whose due time passed while no observer ran is
`INCOMPLETE_OBSERVATION`; a snapshot that failed or was not found stays
UNKNOWN with its reason.

## Cost and capacity model (Phase H)

Basis: LIVE01 measured **25 launches per minute** (60 s, one sample — not a
proven long-run average). Everything below is a **model**, not measured
consumption.

| Quantity | Value |
|---|---|
| Launches / hour | 1,500 |
| Launches / day | 36,000 |
| Launches / 30 days | 1,080,000 |

### Helius credits per day at 36,000 launches (model)

| Task | Rule | Credits / day |
|---|---|---|
| Accounts (mint + curve) | 36,000 / 50 per call | 720 |
| Curve snapshots, 7 windows | 252,000 samples / 100 per call = 2,520 minimum; with 30-s passes ≈ 1 partial batch per pass | 2,520 – 2,880 |
| Finality | 36,000 / 256 = 141 minimum; re-checks until finalized, ≤ 1 call per pass | 141 – 2,880 |
| Holder reads | 2 % sample = 720 launches × 2 credits | 1,440 (more only if signals exist — none in free mode) |
| Latency sample | 0.5 % = 180 × 10 credits | 1,800 |
| Retries | bounded per run (≤ 500 retries); charged per attempt | ≤ 500 |
| **Expected total** | | **≈ 7,100 – 10,200** |
| Theoretical per-pass ceiling | caps: 4 + 4 + 10 + 10 + finality ≈ 30 credits × 2,880 passes | ≈ 86,000 → **cut by the 20,000 daily cap**; enrichment then pauses for the rest of the UTC day, discovery continues |

Requests stay far below 10 req/s (≈ 1 – 2 calls per 30-s pass; run guard
300 req/min, concurrency 2).

### Budget proposal (implemented in `live/costs.py`)

| Limit | Value | Reasoning |
|---|---|---|
| **Helius daily** | **20,000 credits**, 25,000 requests | 31 × 20,000 = 620,000 ≤ 800,000 (1M minus 20 % reserve) in any billing cycle, whatever day it starts |
| **Helius monthly** | **600,000 credits**, 700,000 requests | 60 % of the free 1M; 40 % untouched reserve (≥ 20 % required). The reserve is a planning margin, not a permission to spend. |
| PumpPortal daily | 0 credits, 250,000 messages, 500 MB, 200 reconnects | bounds the stream and the reconnect-ban risk |
| PumpPortal monthly | 0 credits, 6,000,000 messages, 12 GB, 3,000 reconnects | same |

Expected month: ≈ 210,000 – 310,000 credits (model) — inside the 600,000 cap.

### Storage (model from measured row sizes)

Average row sizes measured with `pg_column_size` on a restored LIVE01 copy and
a fixture database: claim ≈ 720 B, launch ≈ 650 – 760 B, score ≈ 1.2 KB,
outcome window ≈ 64 B, account snapshot ≈ 300 B. Per launch in free mode:
claim + launch + score + 7 windows + ≈ 8 snapshots ≈ 5.6 KB raw; with an
assumed ×2 for indexes and tuple overhead (not measured) ≈ 11 KB.
→ ≈ 0.2 – 0.4 GB/day, ≈ 6 – 12 GB / 30 days. Passes read only active launches
(young, recently evidenced or due), so pass cost does not grow with the table.
Retention is not implemented (open; no cleanup in this order).

### Scenarios

| | A — 0 EUR, free discovery only | B — 0 EUR, free discovery + selective Helius | C — optional later (no purchase, no registration here) |
|---|---|---|---|
| Discovery | PumpPortal free | PumpPortal free | same |
| Enrichment | none | Helius Free within 20k / day, 600k / month | e.g. a paid Helius tier or a trade stream — **only after a separate decision** |
| Launches visible | all received (≈ 36k/day model) | same | same |
| On-chain verified | 0 (all `UNVERIFIED_ON_CHAIN`) | accounts read for ≈ all (budget permitting) | — |
| Finality | UNKNOWN | checked, batched | — |
| GAP / LIQUIDITY | UNKNOWN / UNKNOWN | ≈ 0.5 % / ≈ all WSOL-quoted | GAP for all (creation time per launch) |
| SPEED / WHALES / PULSE | UNKNOWN | UNKNOWN | from a trade stream |
| Fully scored (5D total) | 0 % | 0 % | possible |
| Outcomes | INCOMPLETE / UNKNOWN | point samples at all 7 windows | + volume / activity |
| Provider cost | 0 EUR | 0 EUR | not estimated (no plan selected) |

## Cockpit (Phase G)

`/solana` keeps the Stage 02 layout and adds: discovery provider and
enrichment provider (with mode label `FIXTURE`, `LIVE`, `OFFLINE_REPLAY`),
launches per minute and hour, discovery latency (sampled), observation status,
provider day and month budgets (used / limit, paused state), data quality,
5D completeness per launch, the enrichment queue, finality counts, discovery
gaps and outcome status (derived values marked `derived`). A schema-v1
database (LIVE01) is served read-only with `providers: SCHEMA_V1` — its 25
launches stay visible unchanged. No trade, buy, sell, approve or sign control
exists (`frontend/tests/solana-cockpit.test.tsx`).

## Runbook: `RH_SOLANA_LIVE_OBSERVATION_02` (Phase I — prepared, **not** approved)

This order made no provider call and started nothing. The run below needs a
**new explicit operator approval** naming `RH_SOLANA_LIVE_OBSERVATION_02`.

### Proposed limits for this single run

| Limit | Value |
|---|---|
| Duration | **60 minutes** (`--duration 3600`, the command's maximum) |
| Helius credits (whole approval, all its runs) | **5,000** (`LIVE02_RUN_LIMITS`) = 0.5 % of the free month, 25 % of one day's cap |
| Helius requests | 4,000; ≤ 300 / min; concurrency 2 |
| PumpPortal | 0 credits; ≤ 20,000 messages; ≤ 50 MB; ≤ 20 reconnects (min 5 s apart) |
| Daily / monthly caps | 20,000 / 600,000 Helius credits apply on top |
| Expected Helius use (model) | ≈ 30 accounts + ≈ 120 – 480 snapshots + ≈ 120 – 240 finality + ≈ 60 holders + ≈ 75 latency ≈ **400 – 900 credits** |
| Expected cost | **0 EUR** |

### Database (isolated, new)

Do **not** point the run at `solana_discovery_live` (LIVE01, schema v1): it
would be migrated. Create a new database in the observer cluster, e.g.
`solana_discovery_live02`, owned by `solana_observer`, then
`uv run python -m src.solana.live.run migrate` against it. LIVE01 stays as is.
Every observer command refuses a database that is not at the current schema
version (`run migrate first`), so LIVE01 is never migrated implicitly; only
an explicit `migrate` against it would change it — do not run one.

### Start (only after approval; operator's terminal)

```zsh
# terminal 1 — read-only API on loopback, pointing at the LIVE02 database
cd /Volumes/Coding/rh-agents-Direktkopie/rh-agents.worktrees/solana-discovery-cost-optimization/backend
export SOLANA_DISCOVERY_DATABASE_URL='postgresql+asyncpg://solana_observer@/solana_discovery_live02?host=/Users/kai/.local/share/rh-solana-observer/pgsock&port=55433'
uv run --locked uvicorn src.solana.api:app --host 127.0.0.1 --port 8100

# terminal 2 — cockpit (after npm ci && npm run build)
cd /Volumes/Coding/rh-agents-Direktkopie/rh-agents.worktrees/solana-discovery-cost-optimization/frontend
npm run start            # http://127.0.0.1:3000/solana

# terminal 3 — the observer, key from the keychain / 0600 file into the environment only
cd /Volumes/Coding/rh-agents-Direktkopie/rh-agents.worktrees/solana-discovery-cost-optimization/backend
export SOLANA_DISCOVERY_DATABASE_URL='postgresql+asyncpg://solana_observer@/solana_discovery_live02?host=/Users/kai/.local/share/rh-solana-observer/pgsock&port=55433'
export SOLANA_LIVE_OBSERVATION_APPROVAL=RH_SOLANA_LIVE_OBSERVATION_02
# SOLANA_RPC_HTTP_URL (https Helius URL with the key) set by a launcher like
# run-live.sh, never typed into argv, history or logs
uv run --locked python -m src.solana.live.run discovery-live --duration 3600
```

Check before starting: ports 3000 / 8100 free
(`lsof -nP -iTCP:3000 -iTCP:8100 -sTCP:LISTEN`), the observer PostgreSQL
cluster running, `uv run python -m src.solana.live.run budgets` showing the
02 key unused.

### Stop

```zsh
cd /Volumes/Coding/rh-agents-Direktkopie/rh-agents.worktrees/solana-discovery-cost-optimization/backend
uv run --locked python -m src.solana.live.run stop     # stop file; drain ≤ 15 s
```

`Ctrl-C` (SIGINT) in terminal 3 has the same effect. The run also stops by
itself at 60 minutes, or with `BUDGET_EXHAUSTED:<code>` on any PumpPortal
limit; a Helius limit only pauses enrichment.

### Measurement concept

| Question | Measure | Source |
|---|---|---|
| Does keyless free discovery work? | connect result, first claim time, refusal text | run row, logs |
| Discovery volume | claims / min, launches / min and / h vs LIVE01's 25 / min | `solana_provider_claims`, cockpit |
| Discovery gaps | disconnected seconds, reconnects | run stats |
| Latency | sampled `getTransaction` block time vs detection time (median / P90 of the sample, with sample size) | latency snapshots |
| Verification | share of claims with a decoded curve + mint; `NOT_FOUND` / `OWNER_MISMATCH` count | `solana_account_snapshots` |
| Finality | PROCESSED / CONFIRMED / FINALIZED / DROPPED / UNVERIFIED counts | `solana_signature_finality` |
| Credits | Helius credits used vs model (400 – 900) and vs 5,000 cap | `budgets`, `solana_provider_budgets` |
| 5D | completeness distribution; expected: GAP rare, LIQUIDITY frequent, activity UNKNOWN | scores |
| Outcomes | 5 / 15 / 30 min windows measured from snapshots | outcome windows |

### Go / no-go

- **Go** only with: written approval naming `RH_SOLANA_LIVE_OBSERVATION_02`,
  60 min, Helius Free with the limits above, 0 EUR, PumpPortal without key /
  wallet, the new isolated database, loopback-only cockpit.
- **No-go** if: PumpPortal demands an API key or wallet for the free methods;
  any paid plan, wallet or funding would be needed; the 02 budget key is not
  fresh; LIVE01's database would be the target.

## Fixture runs (no network)

```zsh
export SOLANA_DISCOVERY_DATABASE_URL='postgresql+asyncpg://…/solana_discovery_fixture?host=…'
uv run python -m src.solana.live.run migrate
uv run python -m src.solana.live.run discovery-fixture --duration 120 --speed 1
uv run python -m src.solana.live.run budgets
```

The labelled synthetic PumpPortal stream (`live/pumpportal_fixture.py`)
includes duplicates, a reconnect, malformed frames, a migration claim, a
custom-quote launch and a fake Helius port answering account, signature and
transaction reads. Fixture runs are marked `FIXTURE` everywhere.

## Security review (independent, before commit) and fixes

No critical or high finding; no reachable paid-subscription or trading path.
Findings and their resolution:

| # | Finding | Fix |
|---|---|---|
| M1 | A hostile provider number (`1e50000000`) expanded into a 50-million-character string (memory, DB bloat) | Provider numbers bounded: exponent ≤ 30, ≤ 40 digits; otherwise dropped with `<FIELD>_OUT_OF_RANGE` |
| M2 | NUL / control characters / lone surrogates in `name`, `symbol`, `uri`, `pool` would make PostgreSQL reject the claim and end the run | Such text is refused (`<FIELD>_INVALID`, `pool_invalid`) before storage |
| M3 | A claim could become "verified" from the mint alone, and a claim could pair one token's curve with another's mint; a sampled transaction's block time was not checked to belong to the launch | Claims whose curve is not the pump.fun PDA `["bonding-curve", mint]` are refused (`curve_not_derived_from_mint`; checked against all 25 real LIVE01 launches); claim flags are removed only when mint **and** its own curve decode in one read; a block time counts only from a successful transaction naming the pump program, the mint and the curve (`NOT_THIS_LAUNCH` otherwise) |
| L1 | Approval 01 was refused only by its exhausted DB ledger row; a fresh database would have opened a fresh budget | `live` now refuses approval 01 in code (`CONSUMED_APPROVALS`) |
| L2 | An operator can still open fresh budgets with a new database or a forward-set clock | Not closable in software without an external authority; documented. Mitigation: approval 02 carries its own lifetime run cap (5,000 credits), runs need the explicit approval, and the Helius dashboard is the cross-check |
| L3 | The allowlist was enforced where frames are composed, not where they leave | `GuardedConnection` checks every outgoing frame (exactly `{"method": <free method>}`) |
| L4 | Provider text became counter keys (`unexpected_tx_type:<text>`) | Fixed counter keys |
| L5 | `verified_on_chain` ignored a `DROPPED` / `FAILED` signature | Verified requires the claim flags gone **and** finality not `DROPPED` / `FAILED` |

### Delta review of the fixes (independent)

| # | Finding | Fix |
|---|---|---|
| D1 (medium) | Exponents beyond `Decimal`'s range raise `InvalidOperation` (an `ArithmeticError`, not `ValueError`) while the JSON is parsed: one 30-byte frame would end the run | Caught in `parse_message` (`frame_not_json`); negative provider numbers are dropped too |
| D2 (low) | Any successful transaction naming program, mint and curve was accepted — a later trade would date the creation too late | A block time counts only for a pump.fun `create` / `create_v2` instruction (top level or inner, discriminators from the pinned IDL) whose mint and curve accounts are the launch's |
| D3 (low) | A claim whose mint read failed once stayed unproven for good | Unproven claims get their accounts read again, at most 3 mint attempts |
| D4 (info) | Any bump is accepted, so a hostile provider could register up to 256 non-canonical curve addresses per mint (duplicate, never-verified launches; mint lookup for migrations then ambiguous → unmatched) | Accepted: such launches can never become verified (no account exists there) and stay visibly `UNVERIFIED_ON_CHAIN`. Canonical-bump selection would need an ed25519 on-curve check |
| D5 (info) | PDA test was circular | A real LIVE01 mint / curve pair is now a fixed test vector |
| D6 (info) | Guard compared parsed JSON | The guard compares the exact frame text built for the two free methods |

Final delta review of D1–D6: D1, D3, D6 confirmed. It found that real
`create` data (~200 bytes) exceeded the 128-character base58 limit used for
addresses, so D2 would have rejected every real launch (fail closed, but
useless), and that malformed `instructions` / `innerInstructions` /
`loadedAddresses` shapes could raise. Fixed: instruction data up to 1,700
base58 characters (a transaction is ≤ 1,232 bytes), malformed shapes and
boolean indices are "not this launch", loaded addresses are never filtered
(index shift); tests use realistically long data and malformed shapes.
Remaining info: retries after an RPC error do not count as mint attempts —
the same pattern as the existing curve path, bounded per pass and by budget.

## Open points

- Keyless PumpPortal access and its event schema are unverified (see above).
- GAP coverage ≈ 0.5 %; SPEED / WHALES / PULSE UNKNOWN; no 5D totals in free
  mode. Next supply path: sampled per-curve `logsSubscribe` (separate budget).
- PumpSwap pool reads after migration not implemented.
- GeckoTerminal / DexScreener endpoint coverage of pump.fun pools unverified.
- Helius Admin usage API availability on Free unknown; our own ledger is the
  authority, the provider dashboard should be compared after LIVE02.
- 25 launches/min is a 60-s sample; the model must be re-based on LIVE02.
- No retention policy (≈ 6 – 12 GB / 30 days modelled).
