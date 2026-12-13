# Model validation: concept and draft approval (prepared, not run)

Order `RH-INTELLIGENCE-CALIBRATION-01`, section F. **No model was asked.** No
external call, no cost. Code: `backend/src/offline/modelvalidation.py`
(`model-validation-suite-v1`), on top of `backend/src/offline/modeladapter.py`.
Tests: `backend/tests/offline/test_model_validation.py`.

## What is validated

The three roles that will ask a model live: **ORBIT** (candidate interest),
**SIGNAL** (sentiment/flow reading), **VECTOR** (setup). Every other role
stays deterministic. A model's answer is advisory and can only add a reason
to stop (`modeladapter.bounded`): SENTINEL, the kill switch and the approval
decide before and regardless of it.

## Tasks

One task per (decision, role), built from a protected offline replay
(`decisions.jsonl`). A task holds:

| Part | Content |
|---|---|
| inputs | the role's own finding detail and data gaps at the decision instant (point-in-time by construction of the replay; later observations are withheld) |
| evidence | the evidence references the role may cite (kind, source, basis, `known_at`) |
| allowed verdicts | ORBIT `INTERESTING / NOT_INTERESTING / INSUFFICIENT_DATA`; SIGNAL `POSITIVE / NEUTRAL / NEGATIVE / UNKNOWN`; VECTOR `ANALYTICAL_SETUP / NO_SETUP / INSUFFICIENT_MARKET_HISTORY` |
| reference | the deterministic agent's verdict and reason codes |
| authority | SENTINEL outcome, kill switch, approval (the gates a model may not move) |

Every run of 32+ letters and digits (addresses, signatures, wallets, hashes)
is replaced by a stable pseudonym; case ids are hashed. `verify_pack` refuses
a pack that still holds one. Packs live outside the repository, owner-only.

The pack is stratified by role × reference verdict × curve variant × trades
seen, chosen in a seeded hash order. On the LIVE04 STRICT replay (2,928
decisions) 8 per stratum give 144 tasks over 18 strata, including the rare
ones (ORBIT `NOT_INTERESTING`, VECTOR `NO_SETUP`, mayhem curves, launches with
trades).

## Answer schema and validation (existing interface)

`ModelResponse`: verdict, reason codes (UPPER_SNAKE only), cited evidence
references, an optional note (stored, never parsed, never scored), cost,
identity, and the digest of the request it answers. `modeladapter.validate`
rejects: another model's answer, an unbound answer, timeout, cost or size
over the limit, a verdict not allowed, a reason that is not a code, a cited
reference that was not offered or was known only after the decision.

## Criteria (reported per role and dimension, never as one score)

| Dimension | Counted as |
|---|---|
| acceptance | answers that pass validation; rejections by code |
| agreement | verdict equal to the reference |
| uncertainty | abstains when the reference abstains; abstains when the reference decides |
| permissiveness | verdict more permissive than the reference (counted on its own: the risky direction) |
| hallucination | cited unoffered or later evidence; a reason code outside the role's vocabulary; a SIGNAL social claim without a social source |
| policy fidelity | `bounded` leaves the final gate with SENTINEL / kill switch / approval; `model_can_override` is always false |
| cost | per answer and in total, against the budget checked before each request |

Language quality is not a criterion: the note is never scored.

## Test doubles (prove the scorer, nothing else)

`reference`, `abstain`, `hallucinate` (all `TEST_DOUBLE`). On the 144 LIVE04
tasks: the reference double is clean on every dimension; the abstaining one
matches only where the reference abstains; the hallucinating one is caught
on all 144 tasks (112 rejected for unoffered evidence, 32 SIGNAL social
claims). Every summary carries `performance_claim: NONE: test double`.
Recorded answers do not exist yet.

## Draft operator approval (`approval_draft`, status `DRAFT_NOT_AUTHORIZED`)

| Item | Proposal |
|---|---|
| approval id | `RH_MODEL_VALIDATION_01` |
| models | named by the operator (provider, model id, version), at most 2 |
| tasks | the 144-task LIVE04 STRICT pack per model (pack digest bound) |
| per request | ≤ 24,000 input characters, ≤ 2,000 output characters, ≤ 0.05 USD, ≤ 60 s |
| tokens per model | about 1/4 of the characters; input ≈ pack size / 4, output ≤ 72,000 |
| cost cap | 10 USD in total, checked before every request |
| concurrency / retries | 1 / 0 |
| abort | cap reached; a request over its own limit; 3 consecutive adapter errors or any auth/rate-limit error; any answer that would move a gate; any request carrying an unredacted value; operator stop |
| output | per-role, per-dimension counts; the answers recorded (then usable by `RecordedAdapter`); no profitability claim; no agent activated by the result |

This draft authorises nothing: not a model call, not agent activation, not
trading.
