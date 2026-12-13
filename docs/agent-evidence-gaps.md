# Agent evidence gaps: the offline agents on recorded trade flow (pipeline v3)

This document covers order `RH-AGENT-EVIDENCE-GAPS-01`. It builds on
`docs/agent-intelligence-foundation.md` and `docs/agent-evidence-depth.md`.

LIVE04 recorded what LIVE02 and LIVE03 lacked: trades, trade windows, holder
series and curve reads over 30 minutes for 60 followed launches. This order
lets the offline agents read that evidence and builds nothing else.

It adds no live collection, no provider or model call, no order, no
TradeIntent, no fill and no new path to execution. SENTINEL is unchanged, so
`src/risk` has no diff. Issue #114 stays open. Solana stays disabled for
trading.

## 1. One price basis (VECTOR, PULSE, ANCHOR)

`src/offline/market.py` (`offline-market-evidence-v1`) builds one price series
per launch from two sources:

- **trades:** at their chain time, known when their window was read;
- **decoded curve reads:** at their read time.

Both sources are put on the same basis: virtual quote reserves (lamports) over
virtual token reserves (raw units). The mint decimals convert it to SOL per
token. A USD price is `NOT_AVAILABLE`, and no exchange rate is invented.

The earlier `MARKET_HISTORY_PRICE_BASIS_MISMATCH` compared a USD-per-base-unit
gate with SOL-basis reserves. That gate is not applied offline
(`live_gate: NOT_APPLIED`); the analytical setup is stated in SOL.

Consecutive equal states are merged. The merged state keeps the newest time
it was seen, so an unchanged curve is not mistaken for a stale one.

`coverage()` classifies every trade window:

| Class | Meaning |
| --- | --- |
| `COMPLETE` | covered window |
| `QUIET_NET_ZERO` | curve unchanged, not read: no net flow |
| `SAMPLED` | provider sample or a skipped transaction (`RPC_-32015`) |
| `TRUNCATED` | page limit reached |
| `GAP_OTHER` | any other gap |
| `UNCOVERED` | time no window spans |

The launch-level status is one of:

- `NOT_CAPTURED`
- `COVERAGE_UNKNOWN`
- `COMPLETE`
- `NET_FLOW_ONLY` (complete or quiet windows only)
- `PARTIAL`

A missing window is never read as zero trades.

## 2. ORBIT: scoring from trade flow (`orbit-flow-rules-v1`)

`src/offline/flowscore.py` scores seven components. Each one is scored only
where the coverage carries it:

| Component | Needs | Bands |
| --- | --- | --- |
| buy pressure | COMPLETE | ≥ 0.60 buys / ≤ 0.40 |
| net flow | COMPLETE or NET_FLOW_ONLY | sign |
| participation | any (≥ 5 is a lower bound) | BROAD / NARROW / SINGLE (the last two only if COMPLETE) |
| concentration | COMPLETE | top buyer ≥ 0.50 |
| activity | COMPLETE, ≥ 4 trades | late/early ≥ 1.5 / ≤ 0.67 |
| price move | price series | ± 0.10 |
| creator | trades | CREATOR_SOLD / NO_CREATOR_SELL |

The reading depends on how much is scored:

- **TOTAL:** only on COMPLETE coverage with every component scored. The reading
  is SUPPORTIVE, ADVERSE or MIXED.
- **PARTIAL:** everywhere else. The reading is ADVERSE when at least two
  components are negative or the creator sold. It is NO_ORGANIC_ACTIVITY when
  the net flow is complete, no trade is from anyone but the creator, and at
  least 120 s were observed.

A partial reading is never SUPPORTIVE. The observer's discovery priority still
decides where it exists; otherwise the flow decides. The verdict basis is
recorded (`verdict_basis`).

## 3. VECTOR and PULSE (`vector-solana-curve-setup-v1`, `pulse` v3)

A setup is only judged on sufficient history:

- at least one state;
- at least 120 s observed;
- the newest state at most 2 min old (PULSE_TRIGGER_V1's freshness);
- coverage COMPLETE or NET_FLOW_ONLY, with a horizon lag of at most 120 s.

Anything else is `INSUFFICIENT_MARKET_HISTORY`, with the gap named.

On sufficient history an `ANALYTICAL_SETUP` (BREAKOUT_LONG) needs all of these
(thresholds unchanged from the setup policy):

- at least 5 states;
- a rise of at least 10 %;
- the last state at least 90 % of the high;
- a drawdown no worse than −30 %;
- positive net flow;
- at least 3 buyers;
- no creator sale;
- the curve not complete.

Otherwise the verdict is `NO_SETUP`, with the failed rules as reasons.

A setup is analytical only: `filed_as_trade_setup: false`, no size.

PULSE watches a setup only from a later offset, on states after the setup's
instant and before the decision's instant. It reports one of:

- `TRIGGERED`
- `SETUP_INVALIDATED`
- `TRIGGER_OBSERVATION_STALE`
- `SETUP_EXPIRED`
- `TRIGGER_CONDITION_NOT_MET`
- `NO_SETUP_TO_WATCH`

A setup from the same instant raises an error: no lookahead.

## 4. ATLAS

ATLAS keeps its verdict rules (ATLAS_POLICY_V2) and adds two readings:

- **Holder timeline:** points per scheduled offset, the maximum top-10 share,
  the largest step rise and fall, and whether the creator was ever among the
  top holders.
- **Relations:** how much creator history was covered, evidenced links counted
  by kind, and hypotheses kept apart.

`common_control` is always `NOT_ESTABLISHED`: one link never establishes
common control or fraud. A step rise in concentration is a caution
(`HOLDER_CONCENTRATION_STEP_RISE_WATCH`), not a verdict. CLEAR means "no
integrity finding in the evidence read". It does not mean safe, and it is not
SENTINEL approval.

## 5. ANCHOR: analytical impact (`anchor-analytical-impact-v1`)

ANCHOR models 0.1, 0.5 and 1 SOL on the newest state, using the constant
product on virtual reserves. For each size it reports:

- tokens out, capped by the real token reserves;
- the average and marginal price;
- the impact;
- the round trip, gross of fees.

`model_check` tests the invariant on every recorded trade (pre against post).
On LIVE04, 64 of 184 trades violate it with their own fields. The affected
cases carry `CURVE_MODEL_NOT_VALIDATED_FOR_CASE`. They are reported, not fixed
by guessing.

The verdict stays `QUOTE_UNKNOWN`. There is no executable quote, and fees,
slippage beyond the curve, other trades and latency stay unknown.

## 6. FUSE, COMMANDER, SENTINEL, SIGNAL, LEDGER

**FUSE.** The finding is annotated (`fuse-offline-provenance-v1`) with:

- provenance per role;
- flow coverage;
- conflicts;
- agreements;
- a cause per conflict: `WINDOW_MISMATCH`, `TIME_OFFSET`, `PARTIAL_COVERAGE`,
  `GENUINE_CONTRADICTION`, `UNRESOLVED` or `NOT_COMPARABLE`.

Price normalization and virtual reserves are checked and named `NOT_A_CAUSE`.
The synthesis disposition remains the runtime code's.

**COMMANDER** records the analytical path and where it stopped, for example:

- `ANALYTICAL_SETUP_NOT_FILED_USD_CONTRACT`
- `LIVE_INTAKE_*`
- `SENTINEL_*`

**SENTINEL** and the risk engine are unchanged. **SIGNAL** names the on-chain
flow reading; social data stays `UNKNOWN`.

**LEDGER.** The decision chain is reproducible. The same bundle and code give
the same head (the LIVE02/03 STRICT head `f9862440…` was reproduced across
days).

## 7. Cohorts (`src/offline/cohorts.py`, `offline-cohorts-v1`)

Two sealed runs on the same bundle, mode and offsets can be compared per
cohort:

| Cohort | Rule |
| --- | --- |
| `ALL`, `RUN_<label>` | every launch, or those of one observation run |
| `FOLLOWED` / `NOT_FOLLOWED` | an observation from the depth runner (`:DEPTH_`), only where the depth runner ran |
| `WITH_TRADES` | at least one recorded trade |
| `TRADES_KNOWN_AT_DECISION` | point in time: a trade received at or before the decision |

Membership is read from the bundle after the run and is labelled
retrospective. No decision module reads a cohort; a test scans the decision
path for it.

The comparison refuses a run when any of these holds:

- it is unverified;
- it was made from another bundle;
- it differs in mode, offsets, kill switch or opening delay.

For each cohort and offset the comparison reports:

- dispositions, primary reasons, workflow, COMMANDER, SENTINEL, risk
  completeness, executable and forwarded counts, verdicts and flow coverage,
  for both runs;
- every move from baseline to new, and the reason or gap changes per role;
- the outcome description of both runs, with comparable and unassessed windows
  reported apart.

The output carries a content digest and is written owner-only outside the
repository:

```zsh
uv run python -m src.offline.cohorts --bundle <protected>/live04.json \
  --runs <protected>/runs --baseline <run> [--new-runs <dir>] --new <run> \
  --out <protected>/evaluations
```

## 8. Model validation

No recorded model answers exist. The runtime directories hold none, and every
stored run reports `external_calls: 0, test_doubles_used: 0`. The
model-backed judgements of ORBIT, SIGNAL and VECTOR therefore stay
unvalidated. `src/offline/modeladapter.py` accepts only `RECORDED` or labelled
`TEST_DOUBLE` adapters, and the live adapter refuses.

## 9. Collection defects and test stability

- **`RPC_-32015`:** a transaction of a newer version is a gap. The window
  becomes SAMPLED and the window's other trades are kept. The 69 tasks of the
  LIVE04 run remain a documented partial gap of that run.
- **The 1 800 s windows:** a followed launch whose last depth window started
  early is `follow_up_end: SHORT`. It is not counted as full 1 800 s coverage
  (`/api/solana/depth`, `docs/solana-live04-runner.md`).
- **Runner flake:** real `asyncio.wait_for` timeouts were derived from the
  virtual test clock. `real_seconds()` now maps a virtual budget to real
  seconds, and a test pins it.
- **Wallet flake:** the invalid-address test now waits for the four initial
  reads before counting.

Neither flake fix adds a skip, a retry or a weaker assertion.

## 10. Cockpit

- **Solana status.** With more than one database, `/api/solana/status` lists
  each one:
  - its role: `PRIMARY` or `EXTRA`;
  - its schema;
  - its newest run.

  It also adds `observer_now`: `CONNECTED` or `NO_ACTIVE_OBSERVER`, from the
  heartbeat. The banner lists the databases, and a finished historical run is
  never shown as live.
- **Agents.** `/api/agents` lists every verified run with:
  - data;
  - mode;
  - pipeline;
  - code version;
  - schema;
  - export time;
  - size;
  - eligibility.

  The reference is chosen in this order:
  1. the request (`?run=`);
  2. the operator's pin (`AGENT_REFERENCE_RUN`, eligible runs only);
  3. the rule: newest data first (discovery schema, then export time), then the
     newest replay.

  So a later replay of LIVE02/03 never displaces LIVE04. `/agents` shows a
  selector, and the choice lives in the URL. The page also shows the pipeline
  v3 counts: conflict causes, flow readings, ORBIT basis and PULSE states.
- **Layout.** Agent Overview, Agent Network, the ten agents and the six Solana
  areas keep their layout.
