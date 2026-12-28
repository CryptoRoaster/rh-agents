# Wallet intelligence analytics (RH-WALLET-INTELLIGENCE-ANALYTICS-01)

The question: **which wallets show a repeatedly positive trading result after
costs, and which of their decisions could our infrastructure reproduce?**
A negative answer is a valid result. Nothing here is a trading signal, an
order, a copy function or a release: `trade_release` stays `NOT_GRANTED`,
SENTINEL is unchanged, no agent consumes the results yet.

Code: `backend/src/solana/wallets/analytics/` (wallet schema **v10**, additive).
CLI: `python -m src.solana.wallets.analyticsctl`. Dashboard:
`/solana/wallets` (panel "Wallet-Intelligence"). No provider is called by the
analytics; opening the dashboard only reads persisted tables.

## Data and labels

Input: the recorded curve trades (`wi_trades`, stream, journals, enrichment),
the wallets' own transaction costs (`wi_trade_tx`), funding edges, the
discovery's market list (launch times). Every figure carries one of
`MEASURED` (recorded), `RECONSTRUCTED` (derived exactly from recorded data,
e.g. curve states from linked reserves), `ESTIMATED` (assumptions, e.g.
detection latency, network fee of a follower) or `UNKNOWN`.

Rules of money (exact integers in lamports):

- FIFO per (wallet, mint); a BUY costs quote + protocol fee + creator fee + the
  wallet's own network/priority fee and tip where `wi_trade_tx` holds them
  (never twice); a SELL yields quote − fees − its transaction cost.
- Bonding curve and PumpSwap AMM trades of one mint form one position; only
  SOL-quoted trades are valued (WSOL is SOL; other quotes are named, not priced).
- A sale without an observed buy has an **unknown basis**: excluded from
  realized PnL, never counted at zero cost. Tokens received by transfer have an
  unknown basis; tokens sent away end a position as `TRANSFERRED_OUT` (no sale
  is invented).
- Open positions stay at cost and are **not valued** (no executable price is
  proven); they are never marked worthless.
- `net_realized` = every matched sale (equals the trader table's
  `realized_observed`); `net_closed` = completed round trips only, the base of
  every position figure and of the ranking.
- ROI = `net_closed / cost basis of the sold tokens of closed positions`.
  Profit factor = gains / |losses|, "not computable" without a loss.

Windows 24 h / 7 d / 30 d / 90 d / all carry their real coverage
(`covered_share`, `missing_before`): recording started 2026-12-21, so longer
windows are partial.

## Luck versus stability

Per wallet: top-1 and top-3 share of the net, net without the largest one and
three positions, profitable mints, distinct close days and positive days,
first-half/second-half result, phase dependence (EARLY_CURVE < 5 SOL in the
curve, MID < 30, LATE, AMM), possibly untradeable tokens (no recorded trade
of the mint for 24 h) and a missing-data scenario range.

Uncertainty: a **cluster bootstrap over mints** (B = 2000, seed from rules +
address, so deterministic) gives a 90 % interval and a one-sided p-value of
the closed net; positions of one mint are dependent and resampled together.
At least 3 mints are needed. Across wallets the p-values are corrected with
**Benjamini–Hochberg (q = 0.10)**: with 58 tested wallets a lone p = 0.0055 is
not significant. Survivorship: every recorded trader is analysed, including
the losing and the silent ones; selection by the enrichment is avoided in the
forward validation (market-wide recordings only).

## Ranking (`wi-rank-v1`)

Seven separate dimensions, no total score; each stores level, value, basis,
inputs, coverage, uncertainty and missing evidence:

| Dimension | STRONG | MODERATE | otherwise |
|---|---|---|---|
| PERFORMANCE | interval low > 0 and significant after BH | net without top-1 > 0 | WEAK / NEGATIVE; < 5 closed: INSUFFICIENT_EVIDENCE |
| CONSISTENCY | both halves > 0, net without top-3 > 0, ≥ 60 % positive days, ≥ 5 profitable mints | part of it | WEAK / INSUFFICIENT |
| RISK | flags: drawdown share, loss streaks, concentration, untradeable share | | LOW … HIGH |
| REPRODUCIBILITY | follower at 30 s and 60 s (0.1 SOL) positive | 30 s positive | REPRODUCIBILITY_UNKNOWN when < 5 priced positions or < 50 % of closed priced |
| DATA_QUALITY | matched sells ≥ 90 % and fee coverage ≥ 50 % | | |
| NETWORK_RISK | from relation hints | | UNKNOWN while funding is not analysed (never neutral) |
| ACTIVITY | ACTIVE (24 h) | RECENT (7 d) | DORMANT |

**Qualified** needs every minimum: ≥ 20 closed positions, ≥ 8 closed mints,
≥ 3 close days, matched sells ≥ 90 %, fee coverage ≥ 50 %, net without top-3
> 0, interval low > 0, significant after BH. The qualified list is ordered by
the interval's lower bound (a single big win cannot lead) and stays **empty**
when nobody qualifies; preliminary views stay visible.

Views: all, qualified, economic, consistent, reproducible, post_check,
early, active, new, risk, groups, needs_analysis (`ranking.VIEWS`).

## Watch states

`NEW, PRELIMINARY, WATCHLIST, DEEP_ANALYSIS, QUALIFIED, VALIDATION_PENDING,
VALIDATED, DETERIORATING, INACTIVE, INSUFFICIENT_DATA` — the business state,
separate from the enrichment's technical lifecycle. Every change is written to
`wi_watch_history` with reason and changed figures. A wallet with new trades
is marked stale and recomputed in the next pass.

## Behaviour profiles (`wi-behaviour-v1`)

At least 5 entries per rule: EARLY_LAUNCH, POST_CHECK_ENTRY (≥ 60 % of entries
at token age ≥ 120 s), MOMENTUM, BREAKOUT, PULLBACK (pre-entry windows only
when the chain proves every trade in them), SCALPING (median hold ≤ 60 s),
STAGED_ENTRY, LONGER_HOLD (≥ 1 h), CREATOR_RELATED, AUTOMATED_PATTERN.
Several profiles per wallet are allowed; each names its rule and count.

## Relations (`wi-relations-v1`)

SAME_SLOT_BUYS / SELLS (same mint, same slot, ≥ 3 distinct mints; slots with
more than 4 buyers ignored), DIRECT_FUNDING, SHARED_FUNDER (funders with a
fan-out > 100 and known services excluded), CREATOR_SELF_TRADE,
CREATOR_EARLY_REPEAT. Each hint is MEASURED, STATISTICAL or HYPOTHESIS, lists
its evidence and a counter-argument. Shared funding is not proof of control;
no person is identified.

## Delayed follower (`wi-replication-v1`, HYPOTHETICAL)

Delays 5/15/30/60/120 s counted from when the trade would be known
(detection 1 s measured, checks 2 s and landing 1 s estimated: a delay below
4 s is infeasible). Sizes 0.01–0.50 SOL. The follower buys at the first buy +
delay and sells the wallet's share at each sale + delay, **only on proven
curve states** (the reserve chain links the newest trade before the moment to
a recorded successor after it). Fees from the curve's tier, network fee
estimated from the median of recorded fees, failures from the recorded
failure rate, impact flagged above 1 % of the curve's SOL, AMM legs not
priced. An unknown intermediate price is never assumed: such positions count
as unpriced with their reason. Original and hypothetical results stay apart.

Snapshot 2026-12-27: most entries had no proven successor (enrichment-sourced
trades lack the surrounding market trades), so REPRODUCIBILITY is mostly
`REPRODUCIBILITY_UNKNOWN` — a data-coverage result, not a model failure.

## Validation (`wi-validation-v1`)

Once per UTC day after a complete pass, an immutable snapshot stores time,
data cutoff, rules, parameters (digest), coverage, counts and the groups,
fixed before any outcome: TOP (25 best by interval low among QUALIFIED /
WATCHLIST / VALIDATION_PENDING / VALIDATED; **exploratory** from
DEEP_ANALYSIS / PRELIMINARY while none qualifies), ACTIVE, RANDOM
(deterministic draw), same-QUALITY and same-PHASE controls. Horizons 24 h,
7 d, 30 d (+ 1 h settle), never shortened; until due: VALIDATION_PENDING.
Only positions opened after the snapshot and recorded by market-wide sources
(`stream:`, `journal:`) count. VALIDATED: `runner.VALIDATED_RULE`.
Historic rankings are never rewritten.

## Helius cost model (`helius-cost-model-1`)

In force (unchanged): the conservative reservation (`getTransaction` and
`getSignaturesForAddress` 10, standard calls 1, WebSocket by bytes).

Evidence: docs (credits page read 2026-12-27: history calls 1 credit, the old
1-vs-10 conflict is gone from the method pages), LIVE02/LIVE03/PILOT03 dashboard
deltas equal to answered requests (`getTransaction` billed 1: CONFIRMED;
`getSignaturesForAddress` only inside aggregates: STRONG, NOT CONCLUSIVE).

Calibrated model (off until an operator activates it, order option **E**):
reserve 2 per history call (billed 1 × safety factor 2), in the permanent
operation's enrichment windows only. Day limits do not change.

- `analyticsctl cost-enable --operator NAME --confirm-model VERSION` is refused
  unless the newest reading over at least 200 history calls supports a cost of 1
  **and** leaves no average above the 2 credits reserved: everything not explained
  by standard calls and measured WebSocket bytes is charged to the history calls.
- Every window asks again and is bound to its model in its approval's provenance.
  A contradicting reading, a changed model version or an unreadable state means
  the conservative 10 again, by itself. `cost-disable` does it by hand;
  `cost-status` shows the model and its evidence.
- Worst-case guard: even at 10 credits per history call a day stays within
  plan / 31, less the other consumers' day limits. It caps the requests of each
  window's approval, so the ledger enforces it (`BUDGET:WORST_CASE_GUARD`).

First reading used: 2026-12-28 19:59 UTC, 14,810 credits (+8,403 since
2026-12-15) for 4,259 answered requests plus WebSocket bytes. At 10 per history
call it would have been more than 41,000.

Calibration without provider calls: read the Helius dashboard counter at two
window boundaries ≥ 24 h apart; `analyticsctl cost-model --since T1 --until T2
--dashboard-delta N` compares with the ledger's answered requests per method
(verdict SUPPORTS_BILLED_1 / SUPPORTS_WORST_CASE / INCONCLUSIVE).

## Agent data contract (`rh-wallet-intel-contract/1`)

`GET /api/solana/wallets/intelligence/contract`: READ_ONLY, NOT_ACTIVE; lists
only VALIDATED wallets with their separate dimensions, profiles, closed
positions, net, interval low and timestamps; per consumer (ORBIT, ATLAS,
SIGNAL, VECTOR, PULSE, ANCHOR, FUSE, COMMANDER, SENTINEL unchanged, LEDGER)
what it may read. No field grants or approves anything.

## Operation

- `analyticsctl run` — one pass (bounded: 1500 wallets, 120 s, batches of 100
  in a worker thread). Incremental: a watermark over trades, transactions and
  mint context marks changed wallets stale; a rules change marks all.
- `analyticsctl enable --operator NAME` / `disable` — the audited activation
  (rows ENABLED / DISABLED in `wi_analytics_runs`); limits: max wallets
  1–20000, time budget 5–900 s, interval 300–86400 s. The permanent controller
  runs the cycle as a side task beside the discovery and does nothing without
  an activation; faults are journaled (`ANALYTICS_FAULT`) and retried with
  backoff, never touching the windows or the ledger.
- `analyticsctl cost-model`, `cost-status`, `cost-enable`, `cost-disable`, `contract`, `status`, `benchmark --wallets N`.

## Scalability (SYNTHETIC benchmark, one core, no database)

| wallets | trades | compute | rate | peak RSS |
|---|---|---|---|---|
| 10 000 | 120 000 | 8.5 s | 1175 wallets/s | 93 MiB |
| 100 000 | 1 200 000 | 84 s | 1191 wallets/s | 92 MiB |
| 1 000 000 | — | ≈ 14 min (EXTRAPOLATED, linear) | | bounded by one batch |

Real snapshot (3136 wallets, 13 620 trades, PostgreSQL): a full pass 7–9 s.
Normal operation recomputes only stale wallets; the dashboard never computes.

## Populations

The page and the API use one definition per word:

| Term | Meaning |
| --- | --- |
| registered | every address the memory knows, traders or not |
| traders | addresses with at least one recorded trade |
| active | traders with a trade in the last 24 h |
| analysed | traders with a computed profile |
| evaluable | analysed with at least one closed position |
| FIFO sufficient | at least 10 closed positions, at least 90 % of the sales matched |
| lifecycle sufficient | FIFO sufficient **and** no open enrichment work for the wallet |
| qualified | meets every minimum of the ranking |
| validated | qualified, and confirmed by later data |

Activation, last check and last real computation are three different times: a
check without changed wallets computes nothing.
