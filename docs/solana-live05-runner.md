# LIVE05: the deeper evidence run (`depth-runner-v2`, shared ledger)

`RH_SOLANA_LIVE_OBSERVATION_05` is one bounded live collection, order
`RH-LIVE05-AGENT-VALIDATION-01`. It carries out `docs/live05-proposal.md`
with the LIVE04 runner (`docs/solana-live04-runner.md`), extended where
LIVE04 left gaps. It never trades, signs, orders or activates an agent: it
reads public chain data and records it; the offline replay evaluates it.

## 1. What changed against LIVE04

| LIVE04 gap | LIVE05 (code) |
| --- | --- |
| 60 followed, most windows `SKIPPED_NO_CHANGE` on a 30 s old curve read | 40 followed, deeper: trade windows at 60/120/180/300/600/900/1 200/1 800 s, each **preceded by its own curve read** (`DEPTH_WINDOW_CURVE`), which decides "unchanged" and is kept with the window (`metrics.curve_before`) |
| 30 trades without an observed pre-state | the window read is the observed state between two windows; a failed read is recorded (`PROVIDER_ERROR`, `NOT_STORED`) and never counts as "unchanged" |
| mayhem adjustment rule unknown (7 mayhem launches with trades) | up to **10 mayhem launches followed on purpose** (`mayhem-targeted-v1`: decoded curve read says `is_mayhem_mode`, detected ≤ 120 s ago, in the discovery window); every fetched transaction keeps its pump.fun events (`metrics.events`): the full `TradeEvent` (real reserves, fees, mode, instruction) and the raw body of `UpdateMayhemVirtualParamsEvent` (≤ 512 bytes; the pinned layouts do not decode it) |
| first holder read at the first offset, creator late | holder reads at 30/120/300/900/1 800 s with the creator's own holding (`creator_holding`, `creator_held_share`; outside the largest 20 accounts it stays unknown, never zero); creator history due at + 30 s |
| `RPC_-32015` dropped a window's other trades | fixed after LIVE04 (that transaction is a gap, the rest kept); unchanged here |
| all 1 800 s windows `MISSED_DEADLINE` | fixed after LIVE04 (`FINAL_START_SLACK`); unchanged here |
| answers without a provider `Date` (LIVE04 unchecked; calibration 01 stopped on one) | every answer's provider clock judged against a **host clock attested by the run itself** (below) |
| own-database ledger only (a fresh database = a fresh day budget) | every attempt also booked in the **shared budget ledger** (below) |

`DepthConfig` keeps v1 exactly as LIVE04 ran (its limits digest is unchanged,
`bb53bdf1…`); v2 is switched on only by the LIVE05 approval.

## 2. Limits (code, not configurable at start)

| Limit | Value | Where |
| --- | --- | --- |
| runs | exactly one | host marker (O_EXCL) + claim row (unique) + fresh database + shared-ledger claim |
| provider window | ≤ 4 560 s (45 min discovery + 30 min follow-up + 1 min) | `LIVE05.max_duration_seconds` |
| followed launches | ≤ 40, of them ≤ 10 taken for their mayhem mode | `LIVE05_DEPTH` |
| Helius requests / reserved credits | ≤ 3 500 / ≤ 12 500 per run | RUN row **and** shared-ledger APPROVAL counter |
| credit rate / attempts | ≤ 2 000 reserved credits per 300 s / ≤ 5 per s, 2 at a time | as LIVE04 |
| shared ledger | day ≤ 20 000, month ≤ 600 000, DISCOVERY day share ≤ 13 000 reserved, billing period | `LedgerPlan` (unchanged, not raised) |
| reservations | `getTransaction` 10, `getSignaturesForAddress` 10, others 1 | `helius-cost-model-v1` (unchanged) |
| PumpPortal | ≤ 10 000 messages, ≤ 20 MB, ≤ 20 reconnects (plus the stricter 2 000/min, ≥ 5 s between connects) | as LIVE04 |
| stop | first HTTP 429; 401/403; any redirect or other non-200 (strict); budget or ledger refusal; provider clock untrusted; deadline; stop file / SIGTERM / watchdog; lost exclusivity at the start | `rpc.py`, `sharedguard.py`, `combined.py` |

Bounds are caps, not targets: windows whose curve did not move are skipped
(`SKIPPED_NO_CHANGE`, trades unknown), and the budget pacing gives each
window only its share of what is left.

## 3. Shared ledger and provider clock (`src.solana.live.sharedguard`)

Every Helius attempt, retries included, passes `SharedLedgerPort` below the
`RpcClient` (so the run's own guards come first):

1. `SharedBudget.reserve(consumer=DISCOVERY, approval=LIVE05, claim=run token)`:
   day, month, billing period, DISCOVERY share and the approval's caps, with the
   ledger's clock checks (watermark, no unvouched jump, monotonic drift ≤ 30 s).
   A refusal ends the run (`BUDGET_EXHAUSTED:SHARED_LEDGER:<code>`), nothing sent.
2. If the run window closed while the ledger was asked, nothing is sent and
   the reservation is released as proven unsent (`WINDOW_CLOSED`).
   Otherwise the attempt; then `settle(sent=True)`: a transport failure is not
   proof that nothing was sent, so no credit ever comes back. The settlement
   is shielded from the client's exchange timeout; a timeout that fires after
   the answer arrived halts the port, so the client's retry is refused rather
   than sending (and billing) the request twice.
3. On a 200: `Date` valid and within 120 s → `VERIFIED`; skewed, malformed or
   ambiguous → `PROVIDER_FATAL`; missing → accepted as `UNKNOWN` only while the
   run's own attestation holds, else `PROVIDER_FATAL:PROVIDER_DATE_MISSING`.

Before the claim the run attests the host clock (`host_clock_evidence`,
`--stated-utc --clock-source --operator`): the stated time from an
independent source must match the host clock within 60 s; the attestation
then carries the run's window plus 300 s on the run's own monotonic clock.
After the run the ledger approval is `CONSUMED`; after a crash it is locked
(`REVOKED`). This holds for every way out once the approval is claimed:
a failure while setting up the observer, in the run, or while closing the
provider port. It is never left claimed and active.

`depth-runner-v1` (LIVE04) output stays as before. The window offset, the
window-curve and mayhem counters and the creator-holding facts appear only
under v2.

## 4. Lifecycle (operator)

```sh
cd backend
# the shared ledger: SOLANA_BUDGET_DATABASE_URL, SOLANA_BUDGET_LEDGER_ID
uv run python -m src.solana.providerbudget.cli confirm-clock --stated-utc ISO --operator NAME  # only after a > 6 h gap
SOLANA_LIVE_CODE_SHA=<merged sha> uv run python -m src.solana.live.run ledger-issue \
  --approval-id RH_SOLANA_LIVE_OBSERVATION_05 --confirm-approval-id RH_SOLANA_LIVE_OBSERVATION_05 \
  --operator NAME --window-start ISO --window-end ISO          # ≤ 6 h window, bound to sha + limits digest
uv run python -m src.solana.live.run ledger-activate --approval-id … --confirm-approval-id … --operator NAME
# then the launcher (outside the repository): discovery-live --duration 4560 --identity-file …
#   --stated-utc <independent time> --clock-source <source> --operator NAME
uv run python -m src.solana.live.run ledger-status --approval-id RH_SOLANA_LIVE_OBSERVATION_05
```

`discovery-live` refuses (exit 2, nothing sent) unless everything of LIVE04
§3 holds **and** the ledger approval is `ACTIVE`, unclaimed, carries exactly
the approval's methods and caps, was issued for this code version and limits
digest, and lasts at least the run; and the host clock attestation is made.
The database `solana_discovery_live05` is created empty by the operator and
migrated to schema 4 (`run migrate`); no existing database is migrated.

## 5. After the run

LIVE05 is in `CONSUMED_APPROVALS` in the runner and in the shared ledger (and
so in its retired list); a new ledger records it as consumed with its caps
(3 500 requests, 12 500 credits). `DISCOVERY_APPROVALS` is empty: no approval
is open. The host marker (mode 0400), claim row and ledger rows stay. The
cockpit reads `solana_discovery_live05` as a further read-only database
(`SOLANA_DISCOVERY_EXTRA_DATABASE_URLS`), never migrated by the API.

### The one LIVE05 run (2026-12-14)

Run `39c9cd7c-3d51-4af0-b6ca-18c21ddf8d0c`, code `724d384`, 06:41:57Z to
07:57:59Z, ended `DURATION_REACHED`: no 429/401/403/redirect, no ledger
refusal, no settle failure, no request after the provider window. The shared
ledger approval ended `CONSUMED`; a second start was refused (the database
already holds observations). Aggregates only (the evidence itself stays
outside the repository):

| | value |
| --- | --- |
| provider messages claimed / claims stored / launches / followed (mayhem targeted) | 196 / 188 (171 new, 17 migrations) / 171 / 40 (10, the cap) |
| Helius requests / reserved credits | 1 733 / 6 791 (all settled `ANSWERED`) |
| PumpPortal messages / bytes / reconnects | 211 / 119 415 / 0 |
| decoded trades | 201 on 34 launches |
| holder reads | 200 (40 × 5 offsets) |
| trade windows | 29 complete, 223 curve unchanged (each with a decoded pre-read), 68 incomplete |
| window curve reads | 320 (all decoded) |

No answer carried a `Date` header (1 733 × `MISSING`); the run went on under
the operator's host clock attestation (SNTP `time.apple.com`, offset +0.004 s).
Historical databases (LIVE02, LIVE04, wallet intelligence) are byte-identical
by table digest before and after; the ledger only gained rows.

Most followed launches went quiet fast: of 40, 6 showed no trade at all and 19
had their last seen trade within 2 minutes of detection; only 2 still moved
their curve in the last 15 minutes. Selection was first come (plus mayhem
targeting), with nothing known about early activity; selecting on activity
known at selection time is a candidate for a future, separately approved run.

## 6. Tests

`tests/solana/test_live05_approval.py` (limits, bindings, ledger lifecycle,
shared-ledger port: reservation, refusal, caps, Date/attestation, skew,
429/403/redirect, transport failure) and `tests/solana/test_live05_depth.py`
(window curve reads, event details, mayhem selection within its cap,
creator holding, v1 unchanged), all SYNTHETIC.
