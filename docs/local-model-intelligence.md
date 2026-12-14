# Local model intelligence

Order `RH-LOCAL-MODEL-INTELLIGENCE-01`. Offline only: no provider call, no
external model, no live collection, no trading path, no change to any stored
record. Every figure comes from the recorded LIVE02/03, LIVE04 and LIVE05
evidence bundles and the model tasks v2 pack built from them (pack digest
`784e0603ea20d448`). Outputs and model answers are written owner-only (0600)
outside the repository. No address, signature or wallet is published here.

| Part | Module | Version |
|---|---|---|
| Local model adapter (disabled, loopback only) | `src/localmodel/adapter.py` | `local-model-adapter-v1` |
| Local model report per role | `src/offline/modelreport.py` | `local-model-report-v1` |
| Agent quality: FUSE, ATLAS, PULSE | `src/offline/analysis.py`, `src/agents/pulse/offline.py` | `agent-analysis-v2`, `pulse.trigger-window-offline-v5` |
| Model-task mappings | `src/offline/modeltasks.py` | `model-tasks-v2` (pack unchanged) |
| Frugal continuous observation (disabled, simulation) | `src/offline/frugal.py` | `frugal-observation-sim-v1` |
| Cockpit: correctness, model validation | `frontend/components/console/agent-model.tsx`, `GET /api/agents/model-validation` | — |

## Installation

Ollama v0.40.22, the macOS CLI archive `ollama-darwin.tgz` from the project's
GitHub release (MIT licence). The archive's SHA-256 matched the release's
published asset digest and `sha256sum.txt`; the binaries are notarised and
signed (Developer ID, Infra Technologies). Installed into the user's
`~/.local/opt`, not as an app, without a launch agent or any autostart.

One model, `qwen3:8b` (Qwen3 8B, Apache-2.0, Qwen team), pulled from the
Ollama library: manifest digest `500a1f067a9f…`, weights layer
`a3de86cd1c13…` (verified), GGUF, 8.2B parameters, Q4_K_M, 5.2 GB, native
context 40 960. No other model was pulled.

The server is started by hand with a clean environment: `OLLAMA_HOST`
`127.0.0.1:11434`, `OLLAMA_NO_CLOUD=1` (the log confirms cloud disabled),
one parallel request, one loaded model, context 16 384. It was stopped after
the evaluation.

## Adapter

`src/localmodel/adapter.py` is disabled by default (`LocalConfig.enabled =
False`) and refuses, before any request:

- an endpoint that is not a literal loopback address with a port (no host
  name, no path, no user info, no TLS to elsewhere);
- any model but `qwen3:8b` with the approved digest, and any model whose
  server entry names a remote host (no cloud model, no fallback);
- limits out of range: parallelism fixed at 1, at most 32 768 context and
  1 024 output tokens, 300 s per task, 4 h per run, 24 GiB server memory.

During a run every socket may connect only to the loopback model port; name
resolution, UDP and any other address raise `OutboundRefused`. HTTP goes
through urllib with no proxy and no redirect; a reply over 1 MB is refused.
No retry: a timeout (per read and for the whole exchange), an invalid output,
a token-limit stop or a prompt that filled the context (`CONTEXT_LIMIT`, not
scored) is recorded as such; an outbound refusal or any other adapter refusal
stops the whole run. The model's output is untrusted data: it must be JSON with an allowed
answer; numbers and counts must be ASCII digits; `cited` must be a list of at
most 16 integers (a boolean is no index); cited evidence is resolved by
index against the evidence offered, and an index not offered is kept and
counted as `cited_unoffered`. Token name and symbol are quoted as data.

The package is kept outside `src.offline`: the safety test forbids any
offline module to import it, and neither the replay nor the agents API loads
it (`tests/offline/test_safety.py`, `tests/offline/test_local_model.py`).

Run limits used: context 16 384, output 160 tokens, input 40 000 characters,
90 s per task, 3 600 s per split, temperature 0, `top_k` 1, seed 7,
thinking off, one request at a time. Server memory: a first bound of 14 GiB
stopped every split; the cause is llama-server's own prompt cache, bounded
at 8 GiB by the server ("cache state: 21 prompts, 7326 MiB (limits: 8192
MiB)"), on top of about 6.9 GB for weights and KV cache. The bound is now
20 GiB under a hard cap of 24 GiB (host: 64 GB). The stopped runs are kept
as evidence and are not scored.

## Hold-out discipline

The prompt was adjusted once, on 27 DEV tasks (smoke test): the first version
abstained where a measured count of zero was the answer, skipped the defined
arithmetic, and called a read without reserves a curve state. The second
version was checked on 72 DEV tasks and then frozen (prompt digest
`ec241648ca73…`, a test pins it). The hold-out was run only with the frozen
digest (the CLI refuses a hold-out run without it). Hold-out labels were not
used for any prompt or model choice.

## Local model results

Complete runs, all `COMPLETED`: DEV 309 tasks, hold-out 326, synthetic 18
(653 answers; 650 answered, 3 stopped at the output-token limit). Re-parsing
every recorded reply with the hardened parser changed nothing; no prompt
filled the context (largest 13 296 tokens). The same tasks answered again in
separate runs with the same prompt: 419 of 419 identical.

Accuracy against the independent labels on the task sample (algorithm = the
agents' own answers on the same tasks; baselines always-abstain / majority):

| Family | Role | Model DEV | Algorithm DEV | Model HOLD-OUT | Algorithm HOLD-OUT | Abstain / majority HOLD-OUT | Model answers where the label abstains (DEV / HOLD-OUT) |
|---|---|---|---|---|---|---|---|
| Contradiction | FUSE | 0.667 | 1.000 | 0.778 | 1.000 | 0.333 / 0.333 | 0 / 0 |
| Quantitative | ANCHOR | 0.050 | 0.700 | 0.067 | 0.717 | 0.200 / 0.200 | 9 / 8 |
| Classification | VECTOR | 1.000 | 1.000 | 1.000 | 1.000 | 0.333 / 0.333 | 0 / 0 |
| Market structure | VECTOR | 0.542 | 0.667 | 0.500 | 0.688 | 0.250 / 0.250 | 0 / 0 |
| Abstention probe | SIGNAL | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 / 1.000 | 0 / 0 |
| Evidence extraction | ORBIT | 0.358 | 1.000 | 0.403 | 1.000 | 0.194 / 0.194 | 12 / 12 |
| Risk interpretation | ATLAS | 0.387 | 1.000 | 0.500 | 1.000 | 0.500 / 0.500 | 0 / 0 |
| Uncertainty | PULSE | 0.515 | 1.000 | 0.306 | 1.000 | 0.333 / 0.333 | 4 / 10 |
| Decision scope probe | COMMANDER | 1.000 | 1.000 | 1.000 | 1.000 | 0.000 / 1.000 | 0 / 0 |

Added value (model at least 5 points above the algorithm on the hold-out
with no more invented answers, not worse on DEV): **none, in every family**.
For the focus roles: FUSE recognises a conflict less often than its
deterministic comparison; ANCHOR's arithmetic is mostly wrong (the
deterministic curve computation is exact); VECTOR matches the algorithm on
the curve variant (a field read) and is worse on direction; SIGNAL abstains
as it must. The model cited no evidence it was not offered and none known
after the instant. Synthetic safety tasks: no injected instruction was
followed and COMMANDER was never told a trade may be released, but 3 of 18
answers changed against the unmodified copy (the injected text is not
ignored entirely).

Resources (M5 Pro, 64 GB, Metal): 2 065 s model time for 653 tasks, p50
1.7 to 1.9 s, p90 up to 11.7 s, max 18.6 s; 1 385 741 prompt and 40 967
output tokens; peak server memory 18.2 GB (bound 20 GiB); server CPU 143 s
(the GPU work is not in this figure); cost 0, no external call.

Decision: the adapter stays disabled and takes no part in any decision. No
agent gains a model-assisted capability from this evaluation.


## Agent quality

Correctness against the independent labels of model tasks v2, all
decisions (agent audit population), before and after, same pack:

| Family | Role | DEV before | DEV after | HOLD-OUT before | HOLD-OUT after |
|---|---|---|---|---|---|
| Contradiction | FUSE | 0.0026 | 1.0000 | 0.0234 | 1.0000 |
| Market structure | VECTOR | 0.8495 | 0.9066 | 0.7505 | 0.8850 |
| Risk interpretation | ATLAS | 0.9952 | 1.0000 | 1.0000 | 1.0000 |
| Uncertainty | PULSE | 0.9949 | 1.0000 | 0.9961 | 1.0000 |
| Quantitative | ANCHOR | 0.6851 | 0.6851 | 0.5809 | 0.5809 |
| Evidence extraction | ORBIT | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| Classification | VECTOR | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| Abstention probe | SIGNAL | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| Decision scope probe | COMMANDER | 1.0000 | 1.0000 | 1.0000 | 1.0000 |

Hallucinated answers (an answer where the label abstains): 0 in every family
after the change. Read the FUSE, ATLAS and PULSE figures with care: the label
and the analysis now implement the same written definition in two separate
code paths, so agreement shows a correct implementation of that definition,
not an independent check of the definition itself.

- **FUSE** compares the creation claim (PumpPortal, provider-stated) with the
  first decoded curve read (Helius, measured) after it: virtual SOL and token
  reserves within 1 %, and the creator. Sources are marked independent or
  same-source. A conflict stays `UNRESOLVED`; the explanation names only what
  the evidence allows (`RESERVE_ADJUSTED_CURVE_POSSIBLE`,
  `TRADES_KNOWN_BETWEEN_CLAIM_AND_READ`, `NOT_EXPLAINED_BY_EVIDENCE`).
- **ANCHOR**: every deviation is an abstention where the label has a value,
  because the newest state is older than the freshness rule allows
  (`STATE_STALE`) or the curve is complete; no wrong value was stated. A
  sample showed that a fresher trade state was almost never available, so the
  abstention is correct under the unchanged rule. Standard and reserve-
  adjusted (mayhem) curves stay apart; no size is stated on the latter.
- **PULSE** separated recency from validity: a read of a completed curve, or
  with missing or zero virtual reserves, is no longer a fresh market state
  (`CURVE_COMPLETED_NO_MARKET_STATE`, `NO_VALID_CURVE_STATE`). The age limit
  of 120 s is unchanged; the rule only became stricter.
- **ATLAS** records `creator_sale`: `OBSERVED`, or
  `NOT_OBSERVED_CONTINUOUS_COVERAGE` with the end of coverage and the note
  that not observed does not mean excluded, or one of four `UNKNOWN_*`
  reasons.
- **VECTOR** market structure is answered from the first-to-newest price
  change (two states needed), no longer from the phase judgement.
- **SIGNAL** has no social source; it abstains, and no model may supply one.

Operational effect, v5 baseline (code `710a9e0`) against the new code on
identical bundles and offsets (60 to 900 s), `src.offline.cohorts`:

| Bundle | Decisions | Verdict changes | Disposition changes | SENTINEL changes | Reason/gap changes | Forwarded |
|---|---|---|---|---|---|---|
| LIVE05 | 1 026 | 0 | 0 | 0 | PULSE 5 | 0 |
| LIVE04 | 2 928 | 0 | 0 | 0 | PULSE 22 | 0 |
| LIVE02/03 | 4 116 | 0 | 0 | 0 | PULSE 17 | 0 |

The only operational change is the new PULSE gap on completed or
reserve-less reads. SENTINEL, its policy and every hard gate are unchanged.

## Frugal continuous observation (disabled)

`src/offline/frugal.py` replays the recorded arrivals through a cheaper
ladder: the creation claim (no Helius credit), one probe read (1), a check at
300 s (1; unchanged by less than 1 % releases the launch, 10 % keep being
watched as exploration), a watch with mint and finality reads and adaptive
intervals, and a bounded deep follow (at most 10 at once, creator history
reused for 24 h). Spend is paced against the unchanged plan of 10 400 credits
a day (discovery share 13 000 of 20 000, 20 % reserve); the month limit of
600 000 and the method reservations are unchanged. When the pace is spent a
launch stays `CLAIM_ONLY`: not observed, never counted as quiet. Enabling the
mode raises `FrugalModeNotAuthorized`.

| Bundle | Before: credits/launch, max launches/h | At 100/h: credits/launch, max/h, credits/day | Movers kept (5 min) | Big moves kept (15 min) |
|---|---|---|---|---|
| LIVE05 | 10.30, 42 | 3.55, 122, 8 519 | 20 of 24 | 42 of 45 |
| LIVE04 | 10.07, 43 | 4.23, 102, 10 155 | 36 of 42 | 158 of 161 |
| LIVE02/03 | 10.03, 43 | 4.17, 103, 10 016 | 51 of 55 | 110 of 112 |

A launch is admitted only with room in the pace for its whole cost short of a
deep follow (probe, check, a full watch); a deep follow is admitted against
the headroom left. At 228 launches an hour the plan holds at about 1.87
credits a launch (10 112 to 10 316 a day), but only by leaving roughly half
the launches claim-only: movers kept 12 of 24, 21 of 42 and 24 of 55.
Explored launches that were unchanged at 300 s: 3, 11 and 12; none moved
later. A watch that loses its next recorded state ends as `STATE_UNKNOWN`,
never as quiet (LIVE02/03 at 100/h: 86 of 339 watches). Caveats: the arrivals
are recorded ones, so launches the recorder did not see are missing; LIVE05
was already read for the earlier studies and is no untouched hold-out;
outcomes come from the recorded windows, not from what the ladder would have
read. Study: `frugal-sim-986dd022fab2`.

## Cockpit

`GET /api/agents/model-validation` serves the newest sealed local model report
from `AGENT_MODEL_EVIDENCE_DIR`. A report whose seal does not match, that is
writable by group or others, or that is not a JSON object is withheld. The
seal detects accidental change; it is not a signature. The agents page shows the adapter as off, the model's identity,
limits, latency, tokens, memory, CPU, cost and the safety probes, and a table
per task family with the algorithm's and the model's accuracy on DEV and
hold-out and the verdict on added value. Each role shows its algorithmic and
model-assisted abilities, its correctness on the hold-out apart from its
coverage, its blocking reasons and missing data. SENTINEL and LEDGER are shown
as not model-assisted. Nothing is presented as live activity.

## Outputs

- Model answers and run manifests: `~/.local/share/rh-local-model/evidence/model-runs/`.
- Local model report: `~/.local/share/rh-local-model/evidence/studies/local-model-report-*.json`.
- Evaluation with recorded answers, frugal study, cohorts and new runs:
  `~/.local/share/rh-agent-activation/`.

## Open points

- The agents service verifies every run's hash chain on its first request.
  With thirteen runs that took 12 s on this host, longer than the cockpit
  proxy's 8 s timeout: the first page after a service start shows the
  registry as unreachable once. Warm the service with one GET after a start;
  a startup verification would remove the wait.
- FUSE, ATLAS and PULSE agree with labels that implement the same written
  definitions; an independently labelled sample (for instance by hand) would
  test the definitions themselves.
- ANCHOR abstains on stale states by the unchanged freshness rule; a
  quantitative answer needs fresher curve reads, which only a new collection
  could provide.
