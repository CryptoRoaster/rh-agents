# Helius cost calibration 01: result

Approval `RH_SOLANA_COST_CALIBRATION_01` (code `bcfa73d`, plan 40 + 40 requests,
800 credits reserved at most), 2026-12-13.

| Step | Value |
| --- | --- |
| Baseline readings (dashboard, operator) | 3,277 at 17:14:40 UTC and 17:30:10 UTC: settled |
| Block `getTransaction` | 1 request sent at 17:30:44 UTC, HTTP 200, answer without an HTTP `Date` |
| Stop | `PROVIDER_DATE_MISSING` (no attested host clock in the block): approval locked (`REVOKED`) |
| Block `getSignaturesForAddress` | not run |
| Ledger | 1 reservation of 10 credits, settled; nothing rewritten |
| Reading after | 3,278 at 17:37:10 UTC (one reading, 6.5 min after the request) |

## Decision

No method cost is verified: one request, one unsettled reading after it, an
answer variant that stopped the block. The reading (+1) agrees with ~1 credit
per answered request seen before, but it is no proof. **Reservations stay at
10 credits for every method; the cost model is unchanged (`helius-cost-model-v1`).**

## What changed afterwards

- `RH_SOLANA_COST_CALIBRATION_01` is retired (`RETIRED_APPROVALS`): it never
  reserves, activates or claims again.
- A real block now attests the host clock first, as the wallet pilot does
  (`block --stated-utc --clock-source --operator`); an answer without `Date`
  then counts as provider clock unknown while the attestation holds, instead
  of stopping the block.
- `activate` is a calibration command (the wallet-pilot CLI accepts no
  calibration id); 01 was activated through the same `SharedBudget.activate`.

A new measurement needs a new approval (`RH_SOLANA_COST_CALIBRATION_02`) and
a new order.
