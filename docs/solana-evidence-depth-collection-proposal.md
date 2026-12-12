# Next collection: evidence depth (prepared, disabled)

> **Superseded for LIVE04.** The operator decided `TRADE_SOURCE = A_HELIUS`,
> `SCHEMA_V4 = NEW_DATABASE`, `ISSUE_114 = KEEP_PENDING`
> (order RH-SOLANA-LIVE-OBSERVATION-04). The executable runner is
> `backend/src/solana/live/depth.py` under approval
> `RH_SOLANA_LIVE_OBSERVATION_04`; its limits, checks and stop conditions are
> in `docs/solana-live04-runner.md`. Where this proposal differs, the runner
> document applies (e.g. the first HTTP 429 ends the run; schema v4 is
> registered, fresh databases only). The plan below stays as the record of
> what was proposed.

Plan `evidence-depth-collection-v1` in `backend/src/solana/evidence/collection.py`.
**Disabled and not authorised:** `ENABLED = False`, `APPROVAL_KEY = None`, and
`start()` raises `CollectionDisabled`. No approval was created, nothing was
started, no credit was reserved. The cockpit shows the plan read-only under
Monitoring → "Nächste Datenerhebung (vorbereitet)"
(`GET /api/solana/collection-plan`).

## 1. Goals per agent

| Agent | Evidence needed | Planner needs |
| --- | --- | --- |
| ORBIT | trade flow in the first windows: buys/sells, unique buyers, acceleration | `EARLY_OBSERVATION`, `TRADE_ACTIVITY` |
| VECTOR | a price path from curve reads every window, plus trade prices | `EARLY_OBSERVATION`, `TRADE_ACTIVITY` |
| PULSE | reads at each due window, so triggers can be timed | `EARLY_OBSERVATION`, `DUE_WINDOW` |
| SIGNAL | on-chain flow only; no social source exists (stays a gap) | `TRADE_ACTIVITY` |
| ATLAS | holder reads at 20/60/180/420/900 s; creator funding to two hops, bounded | `HOLDER_CAPTURE`, `WALLET_DEEPENING` |
| ANCHOR | curve reserves at each read for the analytical size check | `EARLY_OBSERVATION` |
| SENTINEL | holder metrics fresh enough for the holder domain | `HOLDER_CAPTURE` |
| FUSE, COMMANDER, LEDGER | consume the above; no collection of their own | — |

## 2. Scope and providers

- Mainnet; launches from PumpPortal `subscribeNewToken` (free); migrations from
  `subscribeMigration` (free). No paid PumpPortal method.
- Helius free tier for reads: `getMultipleAccounts` (curves),
  `getTokenLargestAccounts` (holders), trade source per decision `TRADE_SOURCE`.
- 60 followed launches, 45 minutes observation, follow-ups until 30 minutes
  after detection; window 76 minutes including follow-ups.

## 3. Cost model and limits

| Method | Reserved credits | Expected credits | Basis |
| --- | --- | --- | --- |
| `getMultipleAccounts` | 1 | 1 | provider-confirmed |
| `getTokenLargestAccounts` | 1 | 1 | provider-confirmed |
| `getTransaction` | 10 | 1 | provider-confirmed (LIVE02 billed 1) |
| `getSignaturesForAddress` | 10 | unknown | documentation conflict |

The ledger reserves conservatively (10 for both history methods). Unknown
expected costs stay unknown; they are counted as `expected_unknown_calls`,
never guessed.

| Limit | Value |
| --- | --- |
| reserved credits, whole run | 18 000 (day cap 20 000) |
| credit rate | 2 000 per 300 s |
| requests per second | 5 |
| concurrent requests | 2 |
| requests, whole run | 6 000 |
| queue | 400 (beyond: least urgent shed, `SHED_BACKPRESSURE`) |
| transactions per trade window | 10 (unknown counts reserve this worst case) |
| PumpPortal | 10 000 messages, 2 000/min, 20 MB, 20 reconnects, ≥ 5 s between connects |

`check_limits` refuses any plan above the day cap, above 5 rps or above 2
concurrent requests.

## 4. Simulation on the recorded runs (SIMULATED, not a bill)

The planner (`evidence-planner-v1`) on the recorded detection times of LIVE02
and LIVE03 (bundle `live02-live03-wallet`, 686 launches). Trade counts are
unknown for these runs, so every trade window reserves the cap.

| Scenario | Launches | Reserved | Expected (known methods) | Unknown-cost calls | Requests | Early | Due windows | Holders | Trades | Wallet | Stop |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| LIVE02 proposed | 60 of 439 | 15 976 | 2 176 | 165 | 2 341 | 1.00 | 0.92 | 1.00 | 0.58 | 1.00 | — |
| LIVE03 proposed | 60 of 247 | 17 530 | 2 330 | 179 | 2 509 | 1.00 | 1.00 | 1.00 | 0.66 | 1.00 | — |
| LIVE02 all launches | 439 | 18 000 | 5 085 | 180 | 5 265 | 0.76 | 0.46 | 0.66 | 0.05 | 0.26 | `STOPPED_BUDGET` |
| LIVE03 all launches | 247 | 18 000 | 3 790 | 197 | 3 987 | 0.83 | 0.53 | 0.74 | 0.10 | 0.49 | `STOPPED_BUDGET` |

Limits held in every scenario (peak 5 rps, 2 concurrent, 2 000 credits per
window). The pressure scenarios show the controlled stop: the planner refuses
further work once the reservation would exceed the cap, and reports what it
gave up (`NOT_RUN_BUDGET` 2 420 and 1 121 tasks). Trade coverage of 0.58–0.66
in the proposed scenario is the honest consequence of the transaction cap and
the rate window; incomplete windows are marked, never filled.

## 5. Abort conditions

- reserved credits would exceed the run cap (controlled stop, `STOPPED_BUDGET`)
- credit rate window full for longer than the most urgent task's useful life
- HTTP 429 from Helius three times within 60 s (stop; no retry storm)
- more than 20 provider responses failing schema validation
- any PumpPortal cap reached
- provider deadline reached (no request starts after it; drain 30 s, then stop)
- watchdog identity v2 cannot be written or claimed
- database not at schema version 4 or failing the isolation check
- kill switch, stop file or SIGTERM

## 6. Migrations

Discovery schema version 4 (`backend/src/solana/evidence/schema_v4.py`) adds
`solana_trade_observations`, `solana_trade_coverage` and
`solana_trade_windows`. It is **prepared, not registered**: the runtime
`MIGRATIONS` stay at version 3, and a v3 runtime refuses a v4 database
(`SchemaTooNew`). Tests apply it only to throwaway SQLite files and throwaway
PostgreSQL schemas. Decision `SCHEMA_V4`: a new database
`solana_discovery_live04` (recommended; LIVE02/03 untouched) or a migration of
the existing database after a backup.

## 7. Procedure

1. Backup: protected read-only `pg_dump -Fc` of discovery, wallet and budget
   databases; restore into scratch databases and compare table digests;
   `SHA256SUMS`, files 0400, directory 0700.
2. Activation (operator only): decide the open decisions, create one new
   approval key, create the v4 database, start the watchdog with identity v2,
   then the observer with that approval.
3. Deactivation: stop file or SIGTERM; provider deadline; drain 30 s; the
   approval is marked consumed and never reused; export the bundle.
4. Offline evaluation: export `rh-solana-evidence-v1` with `TRADE`,
   `TRADE_COVERAGE` and `TRADE_COVERAGE_GAP` observations; replay STRICT and
   ONCHAIN_RECONSTRUCTED at offsets 60/120/240/360/600/900 s; report comparable
   and unassessed windows apart; no forced positive rate.

## 8. Open operator decisions

| Id | Question | Options | Risk |
| --- | --- | --- | --- |
| `TRADE_SOURCE` | which trade source | A Helius `getSignaturesForAddress` + `getTransaction` (recommended); B PumpPortal `subscribeTokenTrade` (paid, needs key and funded wallet; not authorised); C Helius `logsSubscribe` (needs a metered pilot) | A misses trades beyond the cap; B adds a key and a wallet; C has no measured volume |
| `SCHEMA_V4` | where to apply v4 | new database (recommended) or migrate after backup | the read-only cockpit at v3 refuses a v4 database until it reads v4 |
| `ISSUE_114` | SELL block | see `docs/issue-114-sell-block-diagnosis.md` | none for this collection (no trading) |
