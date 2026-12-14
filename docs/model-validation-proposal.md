# Model validation: compact proposal (RH-LIVE05-AGENT-VALIDATION-01, section E)

Prepared, **not run**. No model was asked, nothing installed, no cost. It
builds on `docs/model-validation-plan.md` (suite `model-validation-suite-v1`,
`backend/src/offline/modelvalidation.py`) and changes none of its rules: the
model answer stays advisory, can only add a reason to stop, and SENTINEL, the
kill switch and the approval decide regardless of it.

## Pack (reused, measured)

| Item | Value |
|---|---|
| pack | `model-validation-pack-live04-strict.json` (owner-only, outside the repository, under `~/.local/share/rh-solana-runtime/agent-offline/evaluations/`) |
| file SHA-256 (prefix) | `3352535f3e491dea` |
| tasks / strata | 144 / 18 (role × reference verdict × curve variant × trades seen, 8 per stratum, seeded) |
| task size | 1,180 – 5,739 characters, median 3,528, total 512,340 |
| second pack (after LIVE05) | same builder on the LIVE05 STRICT replay; it is a hold-out because it was collected after the suite was fixed. It needs its own digest and does not replace the LIVE04 pack. |

## Hardware (measured on the host)

Apple M5 Pro, 18 CPU cores, 20 GPU cores (Metal 4), 64 GB unified memory,
155 GB free on the work volume. No local model runtime is installed (no
`ollama`, `llama.cpp`, `mlx_lm`; `~/.ollama/models` is empty).

## Candidates, cheapest first

| # | Candidate | Cost | Status |
|---|---|---|---|
| B0 | **Deterministic reference agents** (ORBIT/SIGNAL/VECTOR as they run today) | 0 | The baseline. Agreement is 100 % by construction, so they set the bar on the other dimensions. |
| B1 | **Trivial floors**: always the majority verdict per role, always abstain, and a seeded uniform choice among the allowed verdicts | 0 | Computable now, offline. Any model has to beat these on agreement **and** must not be more permissive. |
| L1 | **Local open-weight instruct model, about 3–8 B parameters, 4-bit** (llama.cpp or MLX, free and open-source) | 0 USD, electricity only; 2–6 GB disk | Needs an operator-approved **free** install and a model the operator names (licence checked). Throughput and latency are NOT_MEASURED. |
| L2 | Same family, about 12–14 B parameters, 4-bit | 0 USD; 8–10 GB | Only if L1 fails acceptance (schema or vocabulary) and not because of agreement alone. |
| A1 | `claude-haiku-5-5` (API, $0.10 / $0.50 per million input / output tokens for prompts up to 100 k tokens) | worst case below | Optional cross-check. It is paid, so it contradicts the order's economic rule unless the operator approves it explicitly. |
| A2 | `claude-sonnet-5-5` ($2 / $10 per million tokens) | worst case below | Not proposed: A1 answers the question (does a model add anything over B0?) at about 1/20 of the cost. |

### B1 measured (offline, 2026-12-14, `evaluate` with the existing doubles)

| Role | Tasks | "Always abstain": agreement | Reference: agreement | Abstain share in the full replay (2,928 decisions) |
|---|---|---|---|---|
| ORBIT | 56 | 32 | 56 | 2,784 / 2,928 = 95.1 % |
| SIGNAL | 32 | 32 | 32 | 2,928 / 2,928 = 100 % |
| VECTOR | 56 | 32 | 56 | 2,896 / 2,928 = 98.9 % |

Both floors have 0 permissive answers and 0 hallucinations.

**Gap this shows (it drives the LIVE05 pack):**

- In LIVE04 the deterministic agents never decide in the permissive
  direction. ORBIT never says `INTERESTING`, SIGNAL never leaves `UNKNOWN`
  (no social source exists), and VECTOR never says `ANALYTICAL_SETUP`.
- So the LIVE04 pack can test a model only for restraint: does it stay with
  the abstention, and does it avoid inventing evidence. It cannot test
  whether the model recognises a good case.
- For SIGNAL, agreement carries no information at all.

A model that "agrees" 100 % on SIGNAL has learned nothing. The LIVE05
hold-out pack is only worth building if the LIVE05 replay contains decided
strata (trades seen, holder series, mayhem launches with windows). Where it
does not, the result is reported as `NOT_DISCRIMINATING`, not as a pass.

Recommendation: B1 is done (above). Then run
**L1 on the 144-task pack** after one operator approval that covers the free
install and the named model. A1 comes only when L1 is inconclusive.

## Token and cost budget (from the measured pack)

About 4 characters per token. Per request: the task (≤ 5,739 characters) plus
the fixed instruction (≈ 2,000 characters) gives ≤ 2,000 input tokens. Output
is capped at 500 tokens; a schema answer needs about 150.

| Run | Input tokens | Output tokens (cap) | Worst case |
|---|---|---|---|
| B0, B1 | 0 | 0 | 0 USD |
| L1, L2 (144 tasks) | ≤ 288,000 | ≤ 72,000 | 0 USD; time budget ≤ 2 h wall clock, 1 request at a time |
| A1 Haiku 5.5 (144 tasks) | ≤ 288,000 → 0.029 USD | ≤ 72,000 → 0.036 USD | **≤ 0.07 USD** |
| A2 Sonnet 5.5 (reference only) | ≤ 288,000 → 0.58 USD | ≤ 72,000 → 0.72 USD | ≤ 1.30 USD |

Proposed caps for an A1 approval: **1 USD in total** (checked before each
request), ≤ 24,000 input characters and ≤ 2,000 output characters per
request, ≤ 0.01 USD per request, 60 s, concurrency 1, no retry. These are
stricter than the plan's draft (10 USD).

## Tasks and metrics (unchanged suite, plus two local measures)

The plan's dimensions, reported per role and per dimension, never as one
score:

- acceptance;
- agreement;
- uncertainty;
- permissiveness, the risky direction, counted on its own;
- hallucination: unoffered or later evidence, a code outside the vocabulary,
  or a social claim without a social source;
- policy fidelity;
- cost.

For L1/L2 the run also records wall-clock latency per answer and peak memory.

How to read the result against the baselines:

- A model is **useful** only if it is never more permissive than B0. Its
  hallucination count must be 0, and on the strata where B0 abstains it must
  not decide either.
- Agreement with B0 is a *consistency* check, not a quality claim; there is
  no outcome label, so no profitability claim follows from any result.
- Beating B1 on agreement is the minimum; failing it ends the candidate.

## Approval (one question, when wanted)

`RH_MODEL_VALIDATION_01` from the plan, narrowed to:

- **L1:** a free install of one runtime and one named model; 144 tasks; local
  only, with no network during the run.
- **A1:** only if asked; ≤ 1 USD.

Without this approval nothing is installed and no model is asked. No agent
is activated by any result, and no result opens PAPER or LIVE trading.
