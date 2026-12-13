# Agent intelligence foundation

The ten roles (COMMANDER, SENTINEL, ORBIT, VECTOR, PULSE, SIGNAL, ATLAS, ANCHOR,
FUSE, LEDGER) now have one authoritative description and one offline decision
process that runs on recorded Solana observations. Nothing here activates an
agent, calls a model or a provider, or reaches an executor.

## 1. One registry

`backend/src/agents/registry.py` is the only description of the roles. Each
entry gives the role, engine, workflow evidence type, dependencies, inputs and
outputs, capabilities (module, scope `EVM_RUNTIME` / `SOLANA_OFFLINE` / `SHARED`,
model use), tests, interface test doubles, operation flags, gaps and the
relation to Solana Intelligence.

States are derived, never declared:

| State | Source |
| --- | --- |
| `implementation` | every capability module is importable (`importlib.util.find_spec`) |
| `offline_validation` | `OFFLINE_VALIDATED_REAL_DATA` only when a verified replay run (digests, hash chain, head) on recorded data contains a finding of the role; otherwise `NOT_VALIDATED` |
| `tests` | every listed test path exists |
| `interface_test_doubles` | listed doubles are interface checks only, never evidence of a model judgement |
| `activation` | always `DISABLED_BY_DEFAULT`: the worker flags default to false |
| `runtime` | always `NO_RUNTIME_EVIDENCE`: there is no telemetry channel from workers, so nothing is ever shown as running |

The workflow slot (`required`, `safety_critical`) is read from
`CURRENT_WORKFLOW`, not repeated. `ARCHITECTURE.md`'s component table is checked
against the registry (`tests/agents/test_registry.py`). `/api/system` keeps its
component list, derived from the same entries.

The registry is served read-only by `src/api/agents.py`:

| Route | Content |
| --- | --- |
| `GET /api/agents` | the ten roles with states, the reference run, `live_activity: NONE` |
| `GET /api/agents/{name}` | one role |
| `GET /api/agents/offline/runs` | stored runs with manifest and integrity |
| `GET /api/agents/offline/runs/{id}` | manifest, integrity, summary, post-seal description |
| `GET /api/agents/offline/runs/{id}/cases` | case index (`disposition`, `offset`, `limit ≤ 200`) |
| `GET /api/agents/offline/runs/{id}/decisions/{seq}` | one protocol entry |

The router is mounted in `src.api.main` and, without a database, in
`src.api.agents_app` (used locally on port 8120). `AGENT_OFFLINE_EVIDENCE_DIR`
names the protected run directory; unset, every role is `NOT_VALIDATED`. The
reference run is the newest verified `STRICT` run without kill switch. A run
whose integrity fails is listed with its problems; its cases are refused (409).

The frontend keeps no registry of its own (`frontend/lib/agent-status.ts` is
gone). `frontend/lib/agents-api.ts` has the types and the path allow-list; the
GET-only proxy `app/api/agents/[[...path]]` forwards to `AGENT_API_BASE_URL`
(default `http://127.0.0.1:8120`).

## 2. Data bridge

`src/solana` and the trading side stay import-isolated
(`tests/solana/test_isolation.py`). The bridge is a file:

- `src/solana/intelligence/export.py` writes `rh-solana-evidence-v1` from a
  database whose name contains `copy` or `replay`, in `READ ONLY`
  transactions, to a path outside the repository (mode 0600, atomic).
- `src/offline/contract.py` reads it with frozen, `extra="forbid"` models and
  checks `content_sha256`.

Every observation carries `event_time`, `known_at`, `basis`
(`MEASURED` / `PROVIDER_STATED` / `DERIVED`), source and status. Outcomes are a
separate list; their `quality` is `null` where no DQ entry was stored and is
reported as `UNASSESSED`.

Excluded on purpose, because they would leak the future:

- launch columns filled after detection (`creator`, `quote_mint`, `decimals`,
  `supply`, `token_program`, `created_at`; the observer lists them in
  `missing_at_detection` for every launch). The creator is taken point-in-time
  from the curve read (measured) or the creation claim (provider-stated);
- latest-state columns and `launch_quality` (assessed after the fact).

## 3. Point in time

`src/offline/pointintime.py` builds a `CaseView` at a decision time `T`. Two
knowledge modes:

- `STRICT`: only what was known by `T` (`known_at ≤ T`), including wallet
  funding edges and creator history.
- `ONCHAIN_RECONSTRUCTED`: funding edges admitted by `occurred_at`, i.e. what a
  full chain reader could have known. Labelled in every record.

Each record counts the observations withheld because they arrived later.
Truncating the bundle at `T` gives the same decision (tested).

## 4. Capabilities

| Role | Offline capability | Basis |
| --- | --- | --- |
| ORBIT | candidate reading from the observer's discovery score (priority, dimension coverage) | deterministic; the model-backed EVM path is not run (`NOT_RUN_OFFLINE`) |
| ATLAS | contract integrity (mint/freeze authority, restrictive or unknown extensions, freshness), holder concentration, creator history, shared funders, creator's initial buy | deterministic; thresholds equal the Solana rug signals; origin is not required (ATLAS_POLICY_V2) |
| SIGNAL | states that no social data exists; never invents sentiment | deterministic |
| VECTOR | sufficiency gate: no price history, no trades → no setup | deterministic (VECTOR_SETUP_V1 bar count) |
| PULSE | trigger only after a setup; freshness per PULSE_TRIGGER_V1 | deterministic |
| ANCHOR | quote only after a trigger; curve reserves as facts | deterministic |
| FUSE | the real `synthesize` on the evidence envelopes: provenance, freshness, contradictions | deterministic, advisory |
| COMMANDER | real intake gates (`eligibility`) under the live policy and the offline policy (only `enabled_chains` differs), real context assembly and `decide()` | deterministic |
| SENTINEL | `src/risk/admission.py`: the real engine when a market and size exist, otherwise fail-closed in engine order, kill switch first | deterministic; issue #114 reasons only labelled |
| LEDGER | `src/ledger/decisions.py`: hash-chained decision protocol, refuses fill, position and PnL keys | deterministic |

## 5. Process

`src/offline/pipeline.py`, per launch: intake → one TradeCase (opened at
detection + 60 s) → evaluations at +60 s and +360 s → specialists → evidence
envelopes → `TradeCaseEvaluator` (`trade-case-v2`) → PULSE, ANCHOR → FUSE →
COMMANDER (controls OBSERVE, so `OBSERVE_MODE`; a paper reading is recorded as
hypothetical) → SENTINEL admission → disposition → LEDGER.

Dispositions: `HALTED_KILL_SWITCH`, `REJECTED_INTAKE`, `REJECTED` (hard
finding), `BLOCKED_INSUFFICIENT_EVIDENCE`, `DEFERRED` (evidence pending). Every
record has `execution: "NOT_FORWARDED"`. There is no order, signature,
transaction or simulated fill, and no import path to `src.execution` (AST and
transitive import tests).

## 6. Validation

`src/offline/replay.py` runs a whole replay under `network_locked()`: only
Unix sockets work; TCP sockets, `create_connection` and name resolution raise.
Then:

1. the protocol head is sealed;
2. only then `src/offline/evaluation.py` describes what happened afterwards, per
   offset, disposition and window (300/900/1800 s), counting only windows due
   after the decision. Each window carries a quality: `COMPARABLE` (checked
   and comparable), `NOT_COMPARABLE` (checked and not comparable) or
   `UNASSESSED` (no stored quality entry, never checked). Median, quartiles and
   drops ≤ −50 % are taken over every measured window that is **not**
   `NOT_COMPARABLE`, so over `COMPARABLE` and `UNASSESSED` windows together.
   It is a description, not a hit rate or a return.

   **Correction.** Before evaluation version 2 this section said "of comparable
   windows". That was wrong: the code has always pooled `COMPARABLE` with
   `UNASSESSED` and excluded only `NOT_COMPARABLE`, and so did the recorded
   runs of 2026-12-11 (§7). An `UNASSESSED` window was never checked and is no
   evidence of comparability. Since evaluation version 2
   (`evaluation_version: 2`) every row also reports the two groups separately
   under `by_quality.COMPARABLE` and `by_quality.UNASSESSED` (samples, median,
   quartiles, drops), and the cockpit shows them in separate columns. The
   pooled `price_change_*` fields keep their version-1 meaning so older runs
   stay comparable; `tests/offline/test_store_api.py` pins the split.

`src/offline/store.py` writes the run (directory 0700, files 0600, refused
inside the repository): `decisions.jsonl`, `summary.json`, `evaluation.json`,
`cases.json`, and `manifest.json` last with file digests and the head.
`integrity()` checks digests, chain, head and count.

```zsh
cd backend
uv run python -m src.solana.intelligence.export --out <protected>/bundle.json   # marked copies only
uv run python -m src.offline.replay --bundle <protected>/bundle.json \
  --out <protected>/runs --mode STRICT --code-version <sha>
```

## 7. What the recorded data shows

On LIVE02 and LIVE03 (686 launches, two evaluations each):

- the observer's discovery scores are all `UNSCORED`, so ORBIT cannot rank;
- holder reads exist for a small subset only, at about five minutes, so ATLAS
  is mostly `INSUFFICIENT_DATA` and the case is blocked;
- there are no trades and no market history, so VECTOR proposes nothing and no
  case reaches a trigger or a quote;
- wallet checkpoints are all `HISTORY_PARTIAL`; creator history and shared
  funders are cautions, not verdicts.

These are data gaps of the recordings, not tuning targets. No case reaches
SENTINEL approval, and none could: the trading mode is OBSERVE and no size or
market snapshot exists.

## 8. Cockpit

- Dashboard Agent Overview: same cards and order; each card shows the
  validation state and the offline counts of the reference run (cases assessed,
  usable findings, most frequent finding), labelled `OFFLINE-REPLAY`. Without a
  verified run there are no figures. The Solana panel and its six areas are
  unchanged.
- `/agents`: registry per role (capabilities with scope and model use,
  evidence and dependencies, operation, gaps, offline evidence, Solana
  relation), the offline process (stages, dispositions per offset, reasons,
  post-seal description) and a case explorer down to one protocol entry.

## 9. Gaps

- No model-backed judgement was validated: ORBIT, SIGNAL and VECTOR models are
  not run offline.
- The recordings lack trades, market history, social data and early holder
  reads; the process can only block or defer on them.
- Runtime state of workers is not observable; the cockpit says so.
- The open watchdog finding still blocks any future live collection.

**Follow-up.** `docs/agent-evidence-depth.md` builds the collection and
analysis basis for these gaps (trade flow, holder series, creator and funding
links, rug-v2, budgeted planner, model interface, offline pipeline v2) and
`docs/solana-observer-watchdog.md` §3a closes the watchdog finding. Model
judgements remain unvalidated; the recordings still lack trades until a new
collection is authorised.

**Pipeline v3.** `docs/agent-evidence-gaps.md` lets the agents read the
LIVE04 trade flow: one SOL price basis, ORBIT flow scoring, VECTOR/PULSE
analytical setups and triggers, ATLAS holder series and relations, ANCHOR
impact model, FUSE conflict causes, cohort comparison and a selectable
reference run in the cockpit. The Helius cost review is
`docs/helius-cost-review-live04.md`.

