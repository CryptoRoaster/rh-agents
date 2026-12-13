# Curve model v2: observed pre-states and mayhem-mode curves

Order `RH-INTELLIGENCE-CALIBRATION-01`, section A. Offline only: no provider
call, no change to any stored record. The figures below come from the LIVE04
and LIVE02/03 evidence bundles, read read-only; no address, signature or wallet
is published here.

Code: `backend/src/offline/market.py` (`offline-curve-model-v2`),
`backend/src/offline/curvevalidation.py` (`offline-curve-validation-v1`).
Tests: `backend/tests/offline/test_curve_model.py`.

## What a trade record holds

A stored Pump.fun `TradeEvent` keeps the base amount, the quote amount
(`sol_amount`), the **post-trade** virtual quote and token reserves, the slot,
the side, the trader, the time and the payload digest. The raw event payload
is not stored. So the fee fields and the real reserves *per trade* are not
recoverable from the trade record. The curve reads (`CURVE_READ` facts) hold
the reserves at a slot, `is_mayhem_mode`, the initial virtual quote reserves,
the real reserves and the token supply.

## What v1 got wrong

v1 checked every trade on its own fields: it rebuilt the pre-trade state from
the post-trade reserves and the trade amounts, then asked whether that state
keeps the constant product. **64 of the 184 LIVE04 trades failed.** v1 left
the cause open.

## What the evidence shows

| Finding | Trades / launches | Status |
|---|---|---|
| All 64 v1 failures are on curves whose newest curve read says `is_mayhem_mode = true` | 64 of 82 mayhem trades, 7 launches | proven (every failing trade) |
| No trade on a standard curve fails | 0 of 102 | proven |
| Where no trade is missing in between, the token reserves chain exactly: the derived pre-token reserve of a trade equals the post-token reserve of the one before | every such pair | proven |
| Executed on the **observed** pre-state (the previous post-state or a curve read at or before the slot whose token reserve matches exactly), every trade follows the constant product exactly (executed/expected = 1.000000) | 59 mayhem trades with an observed pre-state, 88 standard | proven |
| After a mayhem trade the virtual quote reserve moves further, by about *m* times the quote moved; *m* is nearly constant per launch (1 to ~500) while the real reserves move by exactly the quote moved | 49 trades | observed, mechanism **not modelled** |

So the cause is a **curve variant**, not decimals, fees, rounding, direction,
timing or bad data. On mayhem-mode curves the program adjusts the virtual
reserves after the swap; the swap itself is the ordinary constant product on
the state it found. We do not know the adjustment rule and do not claim it.

Ruled out as causes (checked against the 64): decimal scaling (the token
reserves chain exactly to the unit), the side (buys and sells fail alike),
rounding (the deviations, 1e-5 to 4e-2 relative, are orders of magnitude above
one unit and above the 1e-6 tolerance), timing (pre-states are matched by
exact token reserve, not by time), transaction boundaries (trades in one slot
chain exactly once the pre-state is observed). Fees: the fee fields are not
stored, so a variant-specific fee is not excluded directly; but a fee cannot
explain a virtual quote reserve that moves *m* times further than the real
quote reserve, which moves by exactly the trade.

## v2 classification of the 184 LIVE04 trades

| Variant | Result | Trades |
|---|---|---:|
| STANDARD | `EXECUTION_CONSISTENT` | 88 |
| STANDARD | `OWN_FIELDS_CONSISTENT_PRE_STATE_NOT_OBSERVED` | 14 |
| MAYHEM_MODE | `EXECUTION_CONSISTENT` | 10 |
| MAYHEM_MODE | `EXECUTION_CONSISTENT_RESERVES_ADJUSTED` | 49 |
| MAYHEM_MODE | `OWN_FIELDS_CONSISTENT` | 7 |
| MAYHEM_MODE | `UNVERIFIED_PRE_STATE_NOT_OBSERVED` | 16 |
| any | `INCONSISTENT` / `RESERVES_MOVED_BEYOND_TRADE_UNEXPLAINED` | 0 |

Per launch: standard 21 consistent; mayhem 1 consistent, 5 consistent with
reserve adjustment, 1 partially verified. The 16 unverified mayhem trades
stay unverified: without an observed pre-state the adjustment cannot be told
apart from the trade.

An adjustment counts as explained **only on a mayhem-mode curve**. The same
pattern on a standard or unknown curve is `RESERVES_MOVED_BEYOND_TRADE_UNEXPLAINED`
and makes the case `INCONSISTENT`. The tolerance (relative 1e-6) is unchanged.

## Held-out validation (no trades used)

Calibration and validation are kept apart: the trades above were the
development set. The validation uses only curve reads of launches **without**
trades, plus the LIVE02/03 bundle. Rule: a curve read keeps
`k = initial virtual quote × 1.073e15` within 1e-6.

| Bundle | Variant | Reads keeping k | Launches leaving k | Excluded |
|---|---|---:|---:|---|
| LIVE04 untraded | STANDARD | 2,409 / 2,409 (323 launches) | 0 | 28 reads incomplete |
| LIVE04 untraded | MAYHEM_MODE | 174 / 1,384 | 127 / 136 (worst 5.696×) | — |
| LIVE02/03 | STANDARD | 558 / 561 | 1 (2.8e-6 off: 20 lamports at a custom initial quote; **unverified**) | 770 reads without initial reserves |
| LIVE02/03 | MAYHEM_MODE | 19 / 236 | 67 / 72 | 603 reads without initial reserves |

The standard curve model holds on independent data. Mayhem-mode curves leave
the constant product on independent data too, which confirms the variant
split; it does not validate any adjustment model (there is none).

## What follows for the agents

* **Price basis:** the marginal price `vq / vt` stays valid on mayhem curves:
  execution follows the constant product on the current state.
* **ANCHOR** (`anchor-analytical-impact-v2`): impact of a buy of *x* is
  `x / q`, so the size for impact *p* is `p · q` (capped by the real token
  reserves); sale proceeds at impact *p* are capped by the real quote. On
  mayhem or adjusted curves the round trip and the post-trade marginal price
  are `NOT_MODELLED_RESERVE_ADJUSTMENT`.
* **ORBIT / SIGNAL:** a price move on a mayhem curve is not explained by flow
  and is not scored as such.
* **VECTOR / PULSE:** setups on adjusted price paths fail
  `SETUP_PRICE_PATH_RESERVE_ADJUSTED` / invalidate
  `SETUP_INVALIDATED_RESERVE_ADJUSTED`.
* **FUSE:** every conflict carries an origin; a variant adjustment is a
  `MODEL` origin, never a genuine contradiction.

## Remaining limits

* The mayhem adjustment rule is unknown; nothing predicts the next virtual
  reserves on such a curve.
* 30 trades (14 standard, 16 mayhem) had no observed pre-state.
* Fees per trade are not stored; the model never needs them (it works on the
  reserves) but cannot report them.
* One LIVE02/03 standard launch is off by 2.8e-6 and stays unverified.
