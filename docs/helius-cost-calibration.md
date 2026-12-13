# Helius cost calibration (one time, two method blocks)

Order `RH-INTELLIGENCE-CALIBRATION-01`, sections C–E. Code:
`backend/src/solana/live/calibration.py` (`helius-cost-calibration-v1`).
Counter-tests: `backend/tests/solana/test_cost_calibration.py` (offline,
SYNTHETIC provider, no network import).

## Why

LIVE02, LIVE03, LIVE04 and the wallet graph pilot all billed about one credit
per answered request **in aggregate** (see `helius-cost-review-live04.md`). An
aggregate is no per-method proof: the LIVE04 totals still allow up to 189
ten-credit calls. The reservation for `getTransaction` and
`getSignaturesForAddress` therefore stays 10 credits. This calibration
measures each of the two methods **alone**, so its billing can be attributed.

## Limits (all enforced before the transport)

| Limit | Value | Where |
|---|---:|---|
| Requests per method | ≤ 50 (plan default 40) | plan, approval, ledger |
| Requests in all | ≤ 100 | plan, approval request cap |
| Reserved credits | ≤ 1,000 (10 per request) | approval credit cap, ledger |
| Window | ≤ 60 min from activation, incl. billing checks | ledger `effective_end` |
| One block | ≤ 15 min, ends 30 s before the window | in-process gate + watchdog |
| Concurrency | 1, serial | block runner, client `max_concurrency=1` |
| Pace | ≤ 8/s, ≤ 120/min (unchanged) | wallet transport `SendPacer` |
| HTTP 429 | first one stops the block; approval locked | transport halt → `lock` |
| Failed requests | 5 stop the block | block runner |
| Retries | none | client `retry=False` |
| Consumer | `MONITORING` (day share 1,000) | shared ledger plan (unchanged) |

Failures count: every sent request keeps its reservation; only a request
proven unsent is released.

## Targets

Only values that already exist in the LIVE04 evidence: trade signatures
(`solana_trade_observations.signature`: decoded trades, read before at version ≤ 0) for `getTransaction`, curve accounts
(`solana_launches.curve_account`) for `getSignaturesForAddress`. They are
chosen in a seeded hash order — reproducible, never at random, never
discovered. Parameters are the production ones (`getTransaction`:
`json`, `finalized`, `maxSupportedTransactionVersion: 0`;
`getSignaturesForAddress`: `limit 1000`, `finalized`). The plan file holds
real values and therefore lives **outside the repository**, owner-only.

## The approval

One approval `RH_SOLANA_COST_CALIBRATION_NN`, scope `COST_CALIBRATION`, in
the shared provider ledger. Its provenance binds the code commit, the run id,
the plan digest, both blocks and every limit; `check_approval` refuses any
mismatch. It is claimed once (run token from the run id), and either consumed
(`finish`) or locked (`lock` = REVOKED). A locked or consumed approval never
reserves again; reservations are never rewritten.

## Procedure

1. **Before** (operator): Helius plan, dashboard usage, remaining day and
   month budget, prior reservations; the key is used by nothing else (no
   observer, no wallet pilot, no other process). Missing → no start.
2. `plan` (read-only on the LIVE04 database), `issue`, `activate` (this
   module's command; the wallet-pilot CLI refuses calibration ids). From
   activation on the 60-minute window runs.
3. Two dashboard readings at least 3 minutes apart that agree:
   `reading --phase BEFORE_getTransaction` (twice).
4. `block --method getTransaction --stated-utc T --clock-source S --operator O`
   (the block attests the host clock: Helius answers do not always carry an
   HTTP `Date`), then attach the watchdog to the identity file it writes.
5. At least 10 minutes after the block's last request: two agreeing readings
   (`AFTER_getTransaction`), ≥ 3 minutes apart. `report` shows the
   attribution. Only if it is `ATTRIBUTED` may the next block start
   (`block_allowed` enforces this).
6. `block --method getSignaturesForAddress`, then step 5 again for it.
7. `finish`: consumes the approval if every attribution is clear, otherwise
   locks it. Then `stop` and check that no calibration process is left.

If anything is unclear (a reading that moves, a reading missing, another
consumer, a gap too short): stop, `lock`, leave the reservations as they are.

## How a cost counts as verified

`attribute` needs settled readings on both sides (two equal readings ≥ 3 min
apart), the first reading after the block at least 10 minutes after its last
request, no open reservation and the key exclusive. Then the delta is the
block's billing (`ATTRIBUTED`). The cost per request is **VERIFIED** only
when every sent request was answered alike (no error variant) and the delta
is an exact multiple of the requests sent; otherwise it is **BOUNDED**.

## Cost model decision

`cost_decision` keeps the 10-credit reservation unless the cost is VERIFIED.
A verified cost *c* allows at most `min(10, max(2, 2c))`, for the measured
variant only (answered requests, the plan's parameters). The decision is
written into a versioned cost model; historical approvals and ledgers are not
touched, and no cap rises.

## Results

See `helius-cost-calibration-result.md`: approval 01 stopped after its first
request; the cost model is unchanged.
