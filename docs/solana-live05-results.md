# LIVE05: curve model and agent results (offline, 2026-12-14)

Everything below was computed offline from the LIVE05 export bundle
(`content_sha256` `80de7639…`, 171 launches, from an isolated restored copy of
`solana_discovery_live05`). No provider, no model call, no tolerance or policy
change. The run itself is recorded in `docs/solana-live05-runner.md` §5.

## 1. Curve model: LIVE05 as a true hold-out

The model (`curve-model-v2`) was formed on LIVE04 and applied unchanged.

Reads (`src.offline.curvevalidation --bundle live04 --holdout live05`):

| variant | reads judged | keep the initial product | leave it | launches with a read leaving it |
| --- | --- | --- | --- | --- |
| STANDARD | 2 338 | 2 338 (100 %) | 0 | 0 of 145 |
| MAYHEM_MODE | 943 | 74 (7.9 %) | 869 | 21 of 22 |

Trades (201, the model's per-trade check on LIVE05):

| result | STANDARD | MAYHEM_MODE |
| --- | --- | --- |
| `EXECUTION_CONSISTENT` | 67 | 16 |
| `EXECUTION_CONSISTENT_RESERVES_ADJUSTED` | 0 | 48 |
| `OWN_FIELDS_CONSISTENT_PRE_STATE_NOT_OBSERVED` | 36 | 12 |
| `UNVERIFIED_PRE_STATE_NOT_OBSERVED` | 0 | 22 |

No trade contradicts the model. Launch status: STANDARD 22 `CONSISTENT`;
MAYHEM 9 `CONSISTENT_WITH_RESERVE_ADJUSTMENT`, 3 `PARTIALLY_VERIFIED`. The
reserve adjustment per quote moved lies in 8.5 … 505.7 (LIVE04: 4.3 … 505.6).

Unexplained, shown as such:

- 70 of 201 trades (35 %) have no observed pre-state (LIVE04: 37 of 184,
  20 %). The window pre-reads are per window, not per trade: several trades in
  one window share one pre-read, so only the first is checkable.
- The Mayhem rule is still not derived. The order's assumption was that
  `UpdateMayhemVirtualParamsEvent` explains the adjustment: in the 196
  transactions read, no such event occurs. Events seen: `TradeEvent` 201,
  `SweepBondingCurveFeeEvent` 47 (41 on standard launches), `CreateEvent` 34,
  and a few fee/creator events. The adjustment happens inside the trade
  instruction, without a separate event in the transactions we read. The
  model therefore keeps classifying (variant, adjustment observed) and never
  reconstructs the adjusted reserves.

## 2. Agents: STRICT and ONCHAIN_RECONSTRUCTED

Identical bundle, identical offsets as the LIVE04 runs (60, 120, 240, 360,
600, 900 s after detection). The two modes are kept apart in separate runs.

| | LIVE04 STRICT | LIVE05 STRICT | LIVE05 RECONSTRUCTED |
| --- | --- | --- | --- |
| decisions (cases × offsets) | 2 928 (488 × 6) | 1 026 (171 × 6) | 1 026 |
| ATLAS usable | 10.8 % | 19.9 % | 19.9 % |
| ORBIT usable | 4.9 % | 7.5 % | 7.5 % |
| VECTOR usable | 1.1 % | 2.6 % | 2.6 % |
| SIGNAL / PULSE / ANCHOR / FUSE usable | 0 | 0 | 0 |
| measurement conflicts | 68 | 126 | 126 |
| SENTINEL `REJECT` / forwarded | all / 0 | all / 0 | all / 0 |

ONCHAIN_RECONSTRUCTED differs from STRICT only in indirect funders found (54
against 48 decisions); no verdict differs. Runtime: about 1 s per replay.

Code cohorts (`src.offline.cohorts`, baseline `c6d4e59`, new `724d384`, same
bundle): 0 decisions with any verdict, disposition, reason or gap change. The
decision chain heads are identical.

Coverage and gaps (followed launches, STRICT):

- Usable verdicts rose because LIVE05 followed fewer launches deeper; per
  followed launch the gain is real, overall coverage stays low: 131 of 171
  launches were never followed (`TRADE_FLOW_NOT_CAPTURED`, holders not read).
- VECTOR, decision 600–1 200 s: 12–13 of 40 followed launches carry
  `MARKET_PATH_HORIZON_LAG` (newest window older than 120 s at decision time).
  With decisions 30 s after each window (90, 150, 210, 330, 630, 930, 1 230,
  1 830 s) VECTOR is usable in 86 of 1 368 decisions against 39 at the plain
  offsets. This is the freshness rule doing its job, not a defect: no
  threshold was changed.
- Conflicts (126): 125 measurement conflicts (`PARTIAL_COVERAGE` 102,
  `WINDOW_MISMATCH` 23) and one model conflict
  (`MODEL_VARIANT_RESERVE_ADJUSTMENT`, a Mayhem curve); all stay unresolved
  and shown, none is overridden.
- Missing information, structural and unchanged: no executable quote, fees,
  slippage or USD liquidity (ANCHOR), no social data (SIGNAL), no setup to
  watch (PULSE), so FUSE has nothing to synthesise.

No agent change is justified by these results: every gap is missing data, not
a wrong rule. No verdict ever turned permissive.

## 3. Model validation

LIVE05 again has no permissive reference: ORBIT never `INTERESTING`, VECTOR
never a setup. A LIVE05 pack would test restraint only, like LIVE04, and is
reported `NOT_DISCRIMINATING` (see `docs/model-validation-proposal.md`). No
model was called.
