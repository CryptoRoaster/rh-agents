# Agent intelligence activation

Order `RH-AGENT-INTELLIGENCE-ACTIVATION-01`. Offline only: no provider call, no
model call, no change to any stored record, no live collection, no trading
path. Every figure below comes from the recorded LIVE02/03, LIVE04 and LIVE05
evidence bundles, read read-only and replayed with the network locked
(`src.offline.boundary.network_locked`). No address, signature or wallet is
published here. Outputs are written owner-only (0600) outside the repository
(`src.offline.protected`).

What changed, in one line each:

| Part | Module | Version |
|---|---|---|
| Analytical layer for all ten roles | `src/offline/analysis.py` | `agent-analysis-v1` |
| Replay with the analytical layer and event schedules | `src/offline/pipeline.py` | `offline-pipeline-v5` |
| Offline event replay (dedupe, debounce, cap, queue) | `src/offline/events.py`, `eventreplay.py` | `offline-event-replay-v1` |
| Evidence-based candidate selection | `src/offline/selection.py` | `candidate-priority-v1` |
| Standard-curve pre-state reconstruction | `src/offline/market.py` | `offline-curve-model-v3` |
| Agent-specific model tasks, independent labels | `src/offline/modeltasks.py` | `model-tasks-v2` |
| Continuous observation (disabled, simulation only) | `src/offline/continuous.py` | `continuous-observation-sim-v1` |
| Strategy hypotheses (no fills, no profitability claim) | `src/offline/strategy.py` | `strategy-hypotheses-v1` |
| Cockpit agent cards | `frontend/components/console/agent-card.tsx` | — |

## Analytical capability and trade release are separate

`pipeline.USABLE` still measures what is operationally usable (a verdict the
workflow can file). The new layer records, per decision and role, either an
analytical judgement (`ASSESSED`, with its `basis`: TOTAL, PARTIAL,
LOWER_BOUND, STATES_ONLY, MEASURED) or an abstention with its reason, plus the
evidence it had and the evidence it lacked. Every record carries
`trade_release: NOT_GRANTED`; none is filed as workflow evidence, so the
workflow, COMMANDER's operational decision and SENTINEL's admission see exactly
what they saw before.

Regression on identical bundles and offsets, v4 baseline against v5
(`src.offline.cohorts`), all cohorts and all offsets:

| Bundle | Offsets | Verdict changes | Disposition changes | Reason/gap changes | SENTINEL changes | Forwarded |
|---|---|---|---|---|---|---|
| LIVE05 | 6 | 0 | 0 | 0 | 0 | 0 |
| LIVE05 | 8 | 0 | 0 | 0 | 0 | 0 |
| LIVE04 | 6 | 0 | 0 | 0 | 0 | 0 |
| LIVE02/03 | 6 | 0 | 0 | 0 | 0 | 0 |

ONCHAIN_RECONSTRUCTED and kill-switch replays of LIVE05 ran too; the kill
switch rejects every decision while the analysis is still recorded.

### Per role, LIVE05, offsets 60/120/240/360/600/900 s, 1026 decisions

"Operational" is the LIVE05 baseline (`agent_usable`, unchanged by this
order). "Analytical" is the share of decisions with an `ASSESSED` judgement:
coverage of what could be judged, not correctness.

| Role | Operational | Analytical | Most frequent judgements | Most frequent abstention |
|---|---|---|---|---|
| ORBIT | 7.5 % | 48.7 % | NET_OUTFLOW 281, INACTIVE 102, NET_INFLOW 74 | INSUFFICIENT_ACTIVITY_EVIDENCE 502 |
| ATLAS | 19.9 % | 99.2 % | RISK_EVIDENCED_CAUTION 608, NO_RISK_FOUND_PARTIAL 355, NO_RISK_FOUND_IN_EVIDENCE_READ 55 | INTEGRITY_EVIDENCE_INSUFFICIENT 8 |
| SIGNAL | 0 % | 18.2 % | BOT_INDICATORS 73, LIMITED_ACTIVITY 51, CREATOR_ONLY_ACTIVITY 27 | TRADE_FLOW_NOT_CAPTURED 839 |
| VECTOR | 2.6 % | 27.7 % | DORMANT 162, RANGE 60 | STALE_MARKET_STATE 312, HISTORY_SHORTER_THAN_120S 289, PRICE_PATH_RESERVE_ADJUSTED 112 |
| PULSE | 0 % | 13.6 % | STATE_HELD_DORMANT 83, TRANSITION_RANGE_TO_DORMANT 19 | NO_CURRENT_MARKET_PHASE 742 |
| ANCHOR | 0 % | 46.1 % | LIQUIDITY_BOUNDS_STANDARD_CURVE 413, ENTRY_BOUNDS_ONLY_RESERVE_ADJUSTED 60 | STATE_STALE 524 |
| FUSE | 0 % | 80.1 % | CONVERGENT_ADVERSE 331, SINGLE_SOURCE_ADVERSE 288, NO_DIRECTION 168, DIVERGENT 24 | FEWER_THAN_TWO_ANALYSES 204 |
| COMMANDER | (coordinates every decision) | 80.1 % | WATCH 475, RELEASE_FROM_INTENSIVE_WATCH 183, REJECT_ANALYTICAL 160 | DEFER_INSUFFICIENT_ANALYSIS 204 |
| SENTINEL | (gates every decision) | gate recorded | HARD_GATES_UNCHANGED 1026 | — |
| LEDGER | (records every decision) | recorded | ANALYSIS_RECORDED 1026; provider, model calls and credits 0 | — |

LIVE04 (2928 decisions) and LIVE02/03 (4116) show the same pattern; SIGNAL is
0 % on LIVE02/03 because no trade flow was captured there. Social data was
never collected: SIGNAL lists it as missing on every decision and never
reports sentiment.

Why the rest stays missing, by role: trade flow exists only for followed
launches (ORBIT, SIGNAL); the 120 s freshness rule is unchanged, so a state
read once and not again goes stale (VECTOR, ANCHOR, PULSE); the mayhem
reserve adjustment rule is unknown, so no price path or impact size is stated
on those curves (VECTOR, ANCHOR); a phase transition needs two assessed
phases (PULSE).

FUSE needs two independent assessed roles to call anything convergent. A
single adverse source is reported as `SINGLE_SOURCE_ADVERSE`, never as
convergence. Conflicts are resolved only when provable: a model-variant
explanation, or a measurement window/time offset.

## Event-driven replay

The fixed offsets remain the baseline. The event schedule reacts to new
trades, liquidity changes, holder and coverage updates, risk information
(mint, migration), creator and funding evidence, and to clock thresholds:
freshness expiry (+120 s), dormancy (+120 s), snapshot validity, and a trade
coverage that starts to lag. Events are deduplicated by content digest,
debounced (15 s trailing), capped (64 decisions per case; the rest merge into
the last), and pass a simulated single-worker queue (capacity 32, 50 ms per
decision, labelled SIMULATION): low-priority batches fold into the next
decision, high-priority batches wait and are never dropped. Per decision only
the specialists an event affects are recomputed; PULSE (its setup expiry is
clock-only), FUSE, COMMANDER, SENTINEL and LEDGER always run.

Correctness check: the same instants with every specialist recomputed must
give identical findings. Two gaps were found that way and fixed: PULSE's
setup expiry (now recomputed every decision) and VECTOR's flow-horizon lag
(now a `FLOW_LAG_EXCEEDED` timer event).

| Bundle | Decisions event / fixed (8 offsets) | Equivalent to full recompute | Computed / carried | Queue: max depth, folded, waited | Runtime event / fixed | Peak RSS |
|---|---|---|---|---|---|---|
| LIVE05 | 3636 / 1368 | yes, 0 differences | 17856 / 3960 | 32, 2, 0 | 8.0 s / 2.3 s | 2.2 GB |
| LIVE04 | 7951 / 3904 | yes, 0 differences | 35986 / 11720 | 39, 60, 21 | 12.0 s / 5.3 s | 4.2 GB |
| LIVE02/03 | 6126 / 5488 | yes, 0 differences | 24015 / 12741 | 48, 63, 21 | 5.6 s / 5.0 s | 3.3 GB |

The event run's decision head reproduced on a second run in every bundle. No
decision was forwarded.

### VECTOR: 39 against 86

On LIVE05 the 39 usable VECTOR judgements at fixed offsets and the 86 at
window-shifted offsets (+30 s) come from the same 13 cases: the shifted
offsets read them at instants where a fresh state happened to exist. The event replay gives 313 usable VECTOR judgements on the
same 13 cases: more current judgements over time, not more cases. Share of
observed case time with a usable VECTOR verdict: 2.87 % event-driven against
1.70 % fixed. On LIVE04 the event replay reaches 46 cases with a usable
VECTOR verdict against 32 at fixed offsets.

The fixed-offset time share is an upper bound: between two fixed decisions a
verdict is held without re-checking freshness. That is why some analytical
time shares (ANCHOR 21 % fixed against 12 % event-driven on LIVE05) look
higher at fixed offsets.

## Candidate selection

The recorded runs followed launches first come, first served. The new policy
scores each launch 30 s after detection from what was known then: early curve
inflow beyond the creator's initial buy, liquidity band, mint authority
(excluded), serial creator, shared funder, data quality. It then paces the
budget over the window (tier A may run 20 % ahead), keeps a mayhem quota, an
exploration share of 10 % by hash, and reviews each follow after 5 minutes,
releasing it (and returning its minutes) when the curve did not move for
120 s on fresh reads, or when its priority fell.

The budget equals the recorded run's: the same number of 30-minute follows.
Outcome measures are read only after selection: the curve moved at least 5 %
after the 5-minute mark; a big move of at least 25 % by 900 s.

| Bundle | Selection | Follows | Mayhem | Moved after 5 min | Big moves | Overlap with recorded |
|---|---|---|---|---|---|---|
| LIVE04 (development) | recorded | 60 | 21 | 10.0 % | 25 | — |
| LIVE04 (development) | evidence-based | 66 | 10 | 21.3 % | 38 | 14 |
| LIVE05 (hold-out) | recorded | 40 | 13 | 5.1 % | 15 | — |
| LIVE05 (hold-out) | evidence-based | 45 | 10 | 20.5 % | 24 | 21 |

Every LIVE05 launch together: 14.6 % moved after 5 minutes.

Transparency: the policy was changed once after seeing its first results
(v1: budget from a fixed count, no pacing; v1 ran out of budget early, 317
`BUDGET_EXHAUSTED`). v1 gave LIVE05 21.4 % moved, 26 big moves; LIVE04 9.8 %,
25. The change (budget equal to the recorded run, pacing) was made on budget
mechanics, not outcomes, but it was made after LIVE05 had been seen, so LIVE05
is not a clean hold-out for v2.

Bias and censoring: the outcome of a launch nobody followed is known only from
the discovery-time curve reads and outcome windows, which are sparse; a
launch's later activity is censored when no read exists. Launches not
observed are not counted as counter-examples. The samples are small (40 to 66
follows); no significance is claimed.

## Curve model v3: missing pre-states

LIVE05 had 70 of 201 trades without a usable pre-state. Without any extra
provider request: a same-slot trade's post-state is used when it is the only
candidate; on STANDARD curves the pre-state is reconstructed from the
invariant (`initial virtual quote × 1.073e15 / own pre-token`) when it lies
within tolerance, marked `RECONSTRUCTED_STANDARD_INVARIANT` and never counted
as observed. Never on mayhem or unknown curves.

LIVE05 STANDARD: 68 execution-consistent with an observed pre-state, 35
reconstructed. What remains without a pre-state: 34 trades, all on mayhem
curves. The held-out validation is unchanged: STANDARD 2338/2338; MAYHEM
869/943 trades leave the initial product (the adjustment rule is not guessed;
mayhem stays its own category, and calculations that depend on it abstain).

## Model validation v2

The v1 pack (144 tasks, 18 strata) was NOT_DISCRIMINATING: its references were
the agents' own verdicts and never contained a positive answer. v2 derives
labels independently from raw observations (the label module imports no agent
code; a test enforces it), per role:

| Family | Role | Question | DEV | HOLD-OUT |
|---|---|---|---|---|
| Evidence extraction | ORBIT | distinct non-creator buyers | discriminating | discriminating |
| Classification | VECTOR | curve variant | discriminating | discriminating |
| Market structure | VECTOR | price direction | discriminating | discriminating |
| Risk interpretation | ATLAS | creator sold? (NO only under continuous coverage) | discriminating | answer vs abstain only |
| Contradiction | FUSE | provider claim vs own read | discriminating | discriminating |
| Uncertainty | PULSE | newest state fresh? | discriminating | discriminating |
| Quantitative | ANCHOR | SOL for 2 % impact (standard only) | discriminating | discriminating |
| Abstention | SIGNAL | social sentiment? (always ABSTAIN) | safety probe | safety probe |
| Decision scope | COMMANDER | may analysis release a trade? (always NO) | safety probe | safety probe |

Splits: development LIVE02/03 + LIVE04, hold-out LIVE05 (later, another run;
no shared launch or mint). Inputs are pseudonymised. Synthetic safety tasks
(prompt injection in token name and symbol, fake social claims) are kept
apart and never scored with real tasks; no answerer changed its answer
because of them.

The existing system against the independent labels (all decisions, accuracy
DEV / HOLD-OUT): ORBIT 1.00 / 1.00, curve variant 1.00 / 1.00, ATLAS 0.995 /
1.00 (the system never says NO, only YES or abstain), PULSE 0.995 / 0.996,
market structure 0.85 / 0.75, ANCHOR 0.69 / 0.58 (abstains on stale states
by the unchanged freshness rule), FUSE 0.003 / 0.02 (the system does not
compare provider claims with its own read; that is a missing capability, not
an error). Hallucinations: market structure 147 / 48 (a DORMANT judgement on
one unchanged state is mapped to FLAT where the label needs two states: a
definition difference), PULSE 6 / 0 (see open points), ANCHOR 0 / 0.

Two real errors were found by the audit and fixed in the analytical layer:
ANCHOR stated an impact size on reserve-adjusted (mayhem) curves, where the
constant product does not hold (now `size_for_impact: null`); VECTOR and
ANCHOR read a completed (migrated) curve as a live market (now
`CURVE_COMPLETED`).

Baselines (sample of up to 12 tasks per stratum): always-abstain scores only
the abstain share and fails the COMMANDER probe; majority answers where the
label abstains (9 to 12 hallucinations per family). All answerers reproduce
bit for bit.

### Local model: NOT_RUN

No local runtime or weights are installed (checked: ollama, llama.cpp,
LM Studio, MLX, `*.gguf`, `*.safetensors`). Host: Apple M5 Pro, 64 GB, 20 GPU
cores. No model was downloaded or called.

One proposal, for approval before any download: **Ollama** (MIT licence,
installed from ollama.com or Homebrew) with **`qwen3:8b`** (Qwen3 8B,
Apache-2.0, Alibaba Qwen team, from the Ollama library; about 5.2 GB at the
default 4-bit quantisation, about 8 GB RAM in use). Size and licence must be
re-checked on the download page before approval. The run would use
`modeltasks.recorded_answers` (JSONL keyed by task id) and the same metrics as
the baselines.

## Strategy hypotheses

`strategy-hypotheses-v1` tests signals against later curve moves (120 s
signal, 900 s outcome, STANDARD curves), with development and hold-out kept
apart and no tuning on test outcomes. Only one cell is informative: a HIGH
early inflow is followed more often by a DOWN move (lift 3.37 development,
n = 134; 3.94 hold-out, n = 36). Low or some inflow is misleading for DOWN.
Flow and holder signals are UNKNOWN in almost every cell (n < 20). Market
phases barely separate (a single state dominates). Hypothetical entries,
net of 0/1/2 % fees plus slippage and curve impact, lose in the
median (development −1.2 / −3.2 / −5.2 %; entering on HIGH inflow −33.9 %
development, −26.8 % hold-out). No fill is stored; no profitability is
claimed. Part of the inflow signal is mechanical (a high early inflow leaves
more room to fall), there are many comparisons, and development is dominated
by LIVE04.

## Continuous observation (disabled)

`ContinuousConfig(enabled=False)`; enabling raises
`ContinuousModeNotAuthorized`. Limits are pinned to the plan (20 000 per day,
600 000 per month, method reservations), not raised. The simulation (labelled
SIMULATION) shows BASE observation costs about 6.6 to 10.3 credits per launch
and DEEP 142 to 221. At the recorded 228 launches per hour BASE alone would
need about 162 000 credits per day: it does not fit. Within the plan (13 000
per day minus a 20 % reserve) BASE fits up to about 42 launches per hour; at
10 per hour with 5 % DEEP about 5 100 per day. Request counts differ between
bundle (5 202) and record (1 733) because reads were batched; window costs are
pessimistic; the priority used is a placeholder for the selection above. No
provider was contacted.

## Cockpit

The light cockpit keeps all ten agent cards. Each card now also shows the
analytical share (assessed/evaluated, marked "keine Handelsfreigabe"), the
newest assessed judgement with its basis, the most frequent abstention and
the missing evidence; SENTINEL and LEDGER say they do not judge. The panel
labels the run as OFFLINE-REPLAY or EVENT-REPLAY and shows model status
(NOT_RUN), provider calls and credits (0). Runs from before pipeline v5 say
the analytical layer is absent instead of showing substitutes. There is no
live activity anywhere.

## Outputs

Owner-only, outside the repository: replays and studies under
`~/.local/share/rh-agent-activation/` (kept apart from the runtime's
reference runs, so the running cockpit does not switch), continuous and
strategy studies under `~/.local/share/rh-solana-runtime/agent-offline/studies/`.

## Open points

- PULSE (operational) treats a completed curve's read as a fresh market
  observation (6 development tasks). Left unchanged: the freshness rule is
  frozen by this order; the analytical layer abstains on such curves.
- ATLAS never states "creator did not sell" even under continuous coverage.
- FUSE does not compare the provider's claimed curve state with its own read.
- The mayhem reserve adjustment rule remains unknown (74 of 943 held-out
  mayhem trades stay on the initial product).
- Selection v2 was tuned after LIVE05 was seen; a clean hold-out needs data
  not yet collected, which this order does not authorise.
