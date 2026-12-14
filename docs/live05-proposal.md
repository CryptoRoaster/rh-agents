# LIVE05: proposal

Order `RH-INTELLIGENCE-CALIBRATION-01`, section G, written while LIVE05 was
disabled. **Implemented** by order `RH-LIVE05-AGENT-VALIDATION-01`: see
`docs/solana-live05-runner.md` for what the code enforces (the depth plan
became `depth-runner-v2`; every attempt is also booked in the shared budget
ledger; the run attests the host clock). The proposal below is kept as written.

## Why another run

LIVE04 (60 followed launches, 184 decoded trades on 28 launches) left these
gaps, each documented in `agent-evidence-gaps.md`,
`solana-live04-runner.md` and `curve-model-v2.md`:

| Gap | LIVE04 | What LIVE05 should change |
|---|---|---|
| trade windows | 63 complete, 94 curve unchanged (trades unknown), 16 incomplete | denser windows early, adaptive later (below) |
| `RPC_-32015` | 69 tasks lost their other trades | fixed in code: the one transaction is a gap, the rest kept |
| 1,800 s window | all 60 final windows `MISSED_DEADLINE` | fixed: final start 30 s early; `follow_up_end: SHORT` reported |
| curve pre-states | 30 trades without an observed pre-state | a curve read with each trade window, so every trade has one |
| mayhem curves | adjustment rule unknown | follow mayhem launches on purpose; read the curve before and after each window |
| holder / creator evidence | first holder read at the first offset | holder and creator reads at detection + 30 s and + 120 s |
| risk / setup basis | most VECTOR verdicts `INSUFFICIENT_MARKET_HISTORY` | longer price paths on launches that trade |

## Proposal

| Item | Proposal |
|---|---|
| approval | `RH_SOLANA_LIVE_OBSERVATION_05`, one run, bound to the merged code commit, a fresh database, the limits below |
| database | `solana_discovery_live05` (created by the operator; schema 4 as LIVE04, or a reviewed schema 5 if the curve-read-per-window needs a column — decided then, not now) |
| duration | 45 min discovery + 30 min follow-up + 1 min margin = 4,560 s (as LIVE04) |
| followed launches | ≤ 40 (LIVE04: 60): fewer, deeper |
| selection | as LIVE04, plus up to 10 mayhem-mode launches on purpose |
| windows | trades + curve read at 60, 120, 180, 300, 600, 900, 1,200, 1,800 s; between them only when the curve moved (adaptive: `SKIPPED_NO_CHANGE` stays) |
| holder / creator | detection + 30 s and + 120 s, then 300 / 900 / 1,800 s |
| sources | Helius Free (RPC), PumpPortal (stream); no new provider |
| stop | the first HTTP 429; any 401/403/redirect; budget refusal; deadline; operator stop; lost exclusivity |
| exclusivity | no wallet pilot, no calibration, no other observer; watchdog on the run identity |

## Budget

On the proven cost model: if the calibration verifies a method's cost, the
versioned cost model may lower its reservation; otherwise the reservations
stay (10 for `getTransaction` and `getSignaturesForAddress`, 1 for the rest).

Estimate from LIVE04 (1,894 requests, 8,788 reserved for 60 launches, about
32 requests and 146 reserved credits per launch): denser windows and extra
curve reads about 1.6× per launch, 40 launches → about 2,000 requests and
9,400 reserved credits.

| Cap | Proposal |
|---|---:|
| Helius requests | 3,500 |
| Helius reserved credits | 12,500 (inside the DISCOVERY day share of 13,000) |
| per second / per 5 min | 5 attempts / 2,000 reserved credits (as LIVE04) |
| PumpPortal | 10,000 messages, 20 MB, 20 reconnects |

The day and month caps (20,000 / 600,000 reserved) and the consumer shares
are not raised.

## Agent evaluation after the run

The same offline pipeline and cohorts as LIVE04 (`offline-pipeline-v4`,
STRICT and ONCHAIN_RECONSTRUCTED, cohorts ALL / FOLLOWED / WITH_TRADES /
TRADES_KNOWN / per run), compared on identical bundles with LIVE04; the curve
model checked on every trade with an observed pre-state; no look-ahead, no
forced positives, no profitability claim.

## What is not decided here

The approval itself, the database, any schema change, any code change to
the depth plan. Each needs its own order.
