# Solana Intelligence cockpit (RH-SOLANA-COCKPIT-INTELLIGENCE-01)

Read only. No provider was called, no observer was started, nothing was signed
or traded for this change. All numbers below were read from an isolated copy of
the post-LIVE03 backups in a scratch PostgreSQL cluster; the operative
databases were only digested (row counts and checksums) before and after.

The cockpit is a German, high-contrast web UI at `/solana` with six areas. Every
area reads the same run selection (`?lauf=<run id>` or `?lauf=all`); without a
selection the latest run is shown. Runs are never mixed silently: `all` is an
explicit choice and the UI says that values of several runs are combined.

Since RH-MASTER-COCKPIT-INTEGRATION-01 the six areas live inside the main
console frame (sidebar, light theme) as tabs; see `docs/master-cockpit.md`.

| Area | Route | API |
| --- | --- | --- |
| Übersicht | `/solana` | `GET /api/solana/overview` |
| Token Discovery | `/solana/token` | `GET /api/solana/quality`, `/launches`, `/launches/{id}`, `/outcomes` |
| Wallet Intelligence | `/solana/wallets` | `GET /api/solana/wallets/*` (wallet memory, not per run) |
| Strategy Research | `/solana/strategy-research` | `GET /api/solana/strategy-research/*` (wallet memory, not per run; see [strategy research](strategy-research.md)) |
| Rug Intelligence | `/solana/rug` | `GET /api/solana/rug` |
| Monitoring | `/solana/monitoring` | `GET /api/solana/monitoring`, `GET /api/solana/collection-plan` (prepared, disabled next collection; simulated) |
| System & Budget | `/solana/system` | `GET /api/solana/budget` |

All routes are GET. `run` accepts `all` or a run UUID (else 422); an unknown run
is 404. The Next.js proxy (`frontend/lib/solana.ts`) allows exactly these paths
and validates `run`, `search` (letters, digits, ` ._-`, ≤ 64) and `level`
(`REVIEW|WATCH|CONTEXT`). The data-mode banner reads `/status` every 30 s:
fixture data is labelled as such, a stopped run is "keine Live-Verbindung".

Behaviour change: `/api/solana/launches` and `/api/solana/outcomes` now default
to the latest run (before: every launch). `run=all` restores the union and
returns a `selection` object saying so.

## 1. Runs and attribution (`backend/src/solana/intelligence/runs.py`)

Launches carry no run id. A launch belongs to the run whose window
`[scope_start, stopped_at or heartbeat]` contains its `first_detected_at`;
`scope_start` is the earliest of `started_at`, the run's recorded window start
and its claim scope, used only when not after `started_at`. Overlapping windows
give the launch to the earlier run. Launches outside every window are counted as
`unattributed_launches` and only appear under `run=all`.

Run labels come from the approval key (`…_LIVE_OBSERVATION_03` → `LIVE03`).

## 2. Data quality per run (`intelligence/dq.py`)

LIVE03 was recorded with schema v3 and has stored DQ rows; LIVE02 predates them
and is marked `HISTORICAL_NO_DQ_RECORDS`: its launch and outcome quality is
derived at read time with the same rules (`dq-v1`) and labelled "abgeleitet".
Nothing is re-measured.

| Value class | Meaning | UI evidence |
| --- | --- | --- |
| `MEASURED` | measured and comparable | gemessen |
| `NOT_COMPARABLE` | measured, excluded with a reason | nicht vergleichbar |
| `MEASURED_WITHOUT_DQ` | measured, no stored DQ row | gemessen, ohne DQ-Eintrag |
| `PENDING` | due after the run ended; not measurable without a new run | ausstehend |
| `MISSING` | due inside the run, not measured (coverage gap) | fehlend |
| `TERMINAL_STATUS` | curve closed or no reference price | ohne Messung abgeschlossen |

Verification against the isolated copy (references, not UI constants):

| | LIVE03 | LIVE02 |
| --- | --- | --- |
| launches | 247 | 439 |
| stored launch-quality rows | 246 | — |
| stored outcome-quality rows | 1722 | — |
| outcome windows (with DQ row) | 1729 (1722) | derived |
| due after run (`PENDING`) | 1164 | derived |
| diagnostic samples / schema findings | 28 / 13 | — |

## 3. Time sources (`intelligence/timesources.py`)

A creation time is shown only from an on-chain block time (`BLOCK_TIME`,
quality `ON_CHAIN`). Otherwise it is `UNKNOWN` (reason `NO_BLOCK_TIME_READ`)
and the UI shows "unbekannt, spätestens <first detection>": the first
observation is an upper bound (`created_no_later_than`), never a creation time.
The provider's create-message time is kept apart as `claim_received_at`. In
LIVE03, 246 of 247 launches have no block time; filling it would need
`getBlockTime`/`getTransaction` calls, which this change does not make.

## 4. Rug Intelligence V1 (`intelligence/rug.py`, rules `rug-v1`)

Signals, not verdicts: levels `REVIEW`, `WATCH`, `CONTEXT`; no probability, no
score, no "rug" classification. Every rule states its origin (table or read),
basis (`MEASURED` / `PROVIDER_STATED`) and statement limit; the UI shows them in
German (`RULE_TEXT` in `frontend/lib/cockpit.ts`).

| Signal | Basis | Levels |
| --- | --- | --- |
| `SERIAL_CREATOR` | provider claim | WATCH ≥ 3 launches (never REVIEW alone) |
| `LARGE_CREATOR_INITIAL_BUY` | provider claim vs mint supply | WATCH ≥ 20 %, REVIEW ≥ 50 % |
| `HOLDER_CONCENTRATION` | holders read, curve excluded | WATCH ≥ 30 % top 10, REVIEW ≥ 50 % |
| `ACTIVE_AUTHORITY` | mint read | REVIEW |
| `RESTRICTIVE_EXTENSION` | mint read | REVIEW / WATCH (unknown) |
| `PRICE_DROP_OBSERVED` | comparable outcome window | WATCH ≤ −50 %, REVIEW ≤ −80 % |
| `SHARED_FUNDING_SOURCE` | wallet memory, proven edges | WATCH ≥ 2 funded creators |
| `CLAIM_NOT_CONFIRMED` | finality / unverified flag | CONTEXT |
| `MAYHEM_MODE` | curve account | CONTEXT |
| stream: `CURVE_NOT_DERIVED_FROM_MINT`, `NEW_TOKEN_WITHOUT_BONDING_CURVE` | refused messages | WATCH |
| stream: `FOREIGN_POOL`, `PROVIDER_SCHEMA_DEVIATION` | provider stream | CONTEXT |

MAYHEM, missing data and provider errors are context, never fraud evidence. A
launch without signal is "ohne Befund", not "unbedenklich". Funding signals are
limited by wallet coverage (LIVE03: 115 creators, 4 known to the wallet memory,
0 with analysed history), which the area states next to the counts.

## 5. Monitoring and the offline adaptive policy (`intelligence/monitoring.py`)

Per run: timeline (window end, provider deadline, halt, drain, stop),
measurement windows by class, coverage gaps, reconnects, provider errors,
diagnostic samples and stop reason. Nothing here starts a process.

`adaptive-v1` is a deterministic **simulation** on the recorded launches of a
finished run: a pass every 30 s; tiers DUE (an outcome window is due) → HOT
(age < 5 min, every pass) → WARM (< 30 min, every 4th pass) → COLD (only when
due); holder reads at age 5 min, at most 2 per pass; a credit cap of 100 per
300 s. When the cap is reached WARM, then holder reads, then HOT give way; due
windows are read first. Costs use the expected credits per method.

| | LIVE03 simulated | LIVE03 recorded | LIVE02 simulated | LIVE02 recorded |
| --- | --- | --- | --- | --- |
| credits (expected / reserved) | 461 | 331 | 495 | 377 |
| due windows read on time | 558 / 558 | 550 / 558 | 938 / 938 | 930 / 938 |
| holder reads | 218 | 5 | 222 | 12 |
| curve accounts read | 5351 | 806 | 9323 | 1381 |

The simulation is not a measurement and changes no runtime setting.

## 6. Budget: approval, guards, usage, billing (`intelligence/budget.py`)

The System area keeps apart:

- **Approval limits** of the run (`provider_budgets`, period `RUN`): LIVE03
  Helius 1,500 credits / 1,500 requests. This is the binding limit.
- **Technical guard limits** of the observer (`budget_ledger`): e.g. Helius
  25,000 RPC requests. A backstop, never the approved budget.
- **Usage** (reserved credits, attempts, answered requests per method).
- **Expected / reserved / billed** credits. Billed only with a provider record.
- **Shared periods** (day, month): always all runs of that period.

LIVE03 billing record (`LIVE03_HELIUS_BILLING` in `live/costs.py`): Helius
dashboard 1,063 → 1,384 = 321 credits for 321 answered requests
(getMultipleAccounts 214, getSignatureStatuses 101, getTokenLargestAccounts 5,
getTransaction 1); the ledger reserved 331 for 322 attempts (one transport
error, unbilled).

**getTransaction reservation stays at 10.** The provider documentation names 1
and 10; the two reconciliations (LIVE02: 2 calls, LIVE03: 1 call) fit 1 credit
per call but cover three calls of one shape. That is not a robust cost model,
so the conservative reservation is kept; expected cost stays 1.

## 7. Watchdog and deadlines

See [solana-observer-watchdog.md](solana-observer-watchdog.md):
`RunDeadlines` fixes, at the start of a run, observation end = provider
deadline, the drain deadline 30 s later, watchdog TERM 60 s after that and KILL
another 90 s later; no provider request starts after the deadline (the RPC
client refuses it and the timeline counts any as a defect). The
watchdog signals only a process whose self-written identity (pid, start time,
command marker) still matches.

## 8. Visual acceptance

Checked headless (Chromium) against an isolated API on `127.0.0.1:8190` and
`next dev` on `127.0.0.1:3190`: desktop 1440 px and mobile 390 px for all six
areas, keyboard order (skip link, navigation, run picker, filters, row buttons),
visible 3 px focus outline, loading / error / unknown-run / empty states, no
horizontal overflow, no untranslated codes, no trade control. Measured text
contrast ≥ 5.6 : 1 everywhere (WCAG AA needs 4.5 : 1). Screenshots are kept
outside the repository because they show operational data.
