# Issue #114: SELL blocked by unknown holder or token data

Status: **open, operator decision pending.** The SENTINEL policy is unchanged:
every reason below still refuses a SELL, fail-closed. This document is the
diagnosis and the decision basis; `backend/src/risk/exitblock.py` adds the
classification and an escalation, nothing that approves, overrides or relaxes.

## 1. The three reasons

| Reason | Raised in `src/risk/engine.py` when | Class | Resolved by |
| --- | --- | --- | --- |
| `HOLDERS_UNKNOWN` | the holder domain's `concentration_check` is `UNKNOWN` | entry-quality data | a fresh holder-concentration check of the snapshot |
| `HOLDER_METRICS_UNKNOWN` | `holder_count` or `top_ten_fraction` is missing | entry-quality data | a measured holder count and top-ten fraction |
| `TOKEN_UNKNOWN` | `token.tradable` is `UNKNOWN` | sale-feasibility data | established tradability (contract check; later executor min-out and a simulated transfer, not in Phase 0) |

For a sale the engine already ignores a *measured* concentration `FAIL` and the
minimum-liquidity bar: those are entry verdicts. What remains is the
*unestablished* data: the engine cannot tell whether the holder picture is
good or bad, so it fails closed for both sides.

The admission fallback (`src/risk/admission.py`) labels the same three codes as
`ISSUE_114_REASONS` when no snapshot exists at all; it refuses the same way.

## 2. Effects

| Path | Effect today |
| --- | --- |
| Entry (BUY) | refused on any of the three; correct, entry needs the data |
| Exit (SELL) | refused on any of the three; the position stays open as `EXIT_BLOCKED` and is judged again on every run |
| Escalation | none before this change; a blocked exit was visible only as `exit_blocked` counts |
| Kill switch | unaffected: `KILL_SWITCH` pauses the system for every side (`PAUSE_SYSTEM`), before and independent of these reasons |
| Blocked positions | carry market risk for as long as the data stays missing; losses can run until the data returns or the operator acts |

## 3. What changed (diagnosis only)

- `classify(reasons)`: each refusal reason with its class, `issue_114_reasons`,
  `only_issue_114` and `entry_quality_only`, and `policy:
  BLOCKING_UNCHANGED_PENDING_OPERATOR_DECISION`.
- `escalation(history, now)`: consecutive blocked runs of one position give
  `BLOCKED` → `WATCH` (≥ 3 runs) → `CRITICAL` (≥ 10 runs or ≥ 10 minutes).
  `CRITICAL` with an Issue #114 reason sets `operator_decision_required`.
  `automatic_override` is always `false`.
- Registry capability `sentinel.exit-block-diagnosis` (scope `SHARED`).

Tests (`backend/tests/test_exitblock.py`) pin that the engine still refuses a
sale on each reason, that the admission fallback still refuses, that the kill
switch still pauses first, and that the diagnosis module contains no approval
path.

## 4. Alternatives for the operator

| Id | Proposal | Risk |
| --- | --- | --- |
| `A_KEEP` | keep all three blocking for SELL; add the escalation above | a position can stay open indefinitely while holder data is missing |
| `B_SPLIT` | holder reasons stop blocking SELL; `TOKEN_UNKNOWN` keeps blocking until the executor can bound a sale | a sale proceeds on a market whose holder picture is unknown; acceptable only because holder data is an entry bar, and only with liquidity, routing, token and accounting still binding |
| `C_ESCALATE_THEN_DECIDE` | keep blocking; on `CRITICAL` the operator decides per position, recorded in the ledger | needs an operator in time; until then identical to A |

No alternative is implemented. Choosing B would be a SENTINEL policy change and
needs an explicit operator decision, its own change and its own tests. The
issue stays open until that decision is made.
