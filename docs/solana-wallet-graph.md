# Solana wallet graph (RH_SOLANA_WALLET_GRAPH_01)

Offline development only. Nothing in this order called a provider, opened an
RPC or WebSocket connection, created a wallet, signed or sent a transaction,
or traded. Every analysis below ran against **synthetic fixtures** served by a
fixture port; the real wallet memory still holds **0 real funding edges**.

Code: `backend/src/solana/wallets/{decoder,history,analysis,priority,services,graph,views,costs,external}.py`,
`backend/src/solana/providerbudget/` (shared ledger). Tests:
`backend/tests/solana/test_wallet_{funding,graph_bounds,services}.py`,
`backend/tests/solana/test_provider_budget.py`.

## 1. Transaction decoder (`decoder.py`, version `wd2`)

Reads a `getTransaction` answer (`json` encoding, legacy and v0) as the
existing `src.solana.transactions` parser does, then classifies value
movements per instruction — outer instructions and inner instructions (CPI)
with their position (outer index, inner index, stack height).

| Program | Instruction | Result |
| --- | --- | --- |
| System | Transfer (2), TransferWithSeed (11) | `SOL_TRANSFER` |
| System | CreateAccount (0), CreateAccountWithSeed (3) | `SOL_TRANSFER` if the new account is system-owned, else `ACCOUNT_CREATION` (rent for a program account) |
| System | Assign (1), AllocateWithSeed (9), AssignWithSeed (10) | `ACCOUNT_CREATION` without value: the account is handed to a program here (Assign to the System Program excepted) |
| SPL Token, Token-2022 | Transfer (3), TransferChecked (12) | `TOKEN_TRANSFER` between the **owners** named by pre/post token balances |
| Token-2022 | TransferFee extension (26) | listed as unsupported, no movement |
| System | WithdrawNonceAccount (5) | listed as unsupported, no movement |

Rules that keep categories apart:

* **Transfer ≠ proven funding.** `FUNDING_PROVEN` is the **first** SOL
  transfer in a transaction (in instruction order, decided before any edge is
  left out — a program account paying first means no later sender is the
  funder) into an account whose pre-balance was 0 (the
  account came into being with it). Any other SOL transfer — a second inflow
  in the same transaction included — is `SOL_TRANSFER`. An account the same
  transaction created for another program (a wrapped-SOL token account from a
  fresh keypair, say), or assigned to one, is that program's account: no edge
  starts or ends there (`PROGRAM_ACCOUNT_CREATED_HERE`).
* **Fee payer ≠ funder.** The fee payer paying for other signers is a
  `FEE_PAYER` edge without amount; it is never funding evidence.
* **Token account ≠ wallet.** A token transfer moves between token accounts;
  its owners come only from the transaction's own token balances. If an owner
  is not stated, or changes within the transaction (an authority change), no
  edge is made (`TOKEN_ACCOUNT_OWNER_UNKNOWN`); the rest of the transaction
  is still decoded.
* **Shared counterparty ≠ common control.** A shared funder is reported as a
  relation; `COMMON_CONTROL_SUSPECTED` needs a documented assessment.
* A **failed** transaction moved nothing (only its fee). Edges are made only
  from successful transactions at CONFIRMED/FINALIZED, and only between
  addresses that can be wallets (on-curve, not a known program or mint).
* Address lookup tables (v0): loaded addresses are appended in the node's
  order (writable, then read-only) and counted.

## 2. History coverage (`history.py`)

`getSignaturesForAddress` lists newest first, page by page. One page is never
"the history". Per wallet:

| Coverage | Meaning |
| --- | --- |
| `HISTORY_COMPLETE` | walked back to the start, no known gap, every listed successful transaction decoded |
| `HISTORY_TRUNCATED` | older history exists that was not read (page limit) |
| `HISTORY_PARTIAL` | a known gap between newer and older pages, or listed transactions not decoded yet |
| `HISTORY_UNAVAILABLE` | not readable (provider error), attempts used |
| `ANALYSIS_PENDING` | not analysed |
| `ANALYSIS_BUDGET_EXHAUSTED` | stopped by the shared budget or the approval |

The **original (first) funding** is named only for `HISTORY_COMPLETE`: the
earliest successful listed transaction must carry a `FUNDING_PROVEN` edge into
the wallet. Within one slot only the node's listing order says which came
first: the oldest listed signature decides, and if it is not among the
successful ones the order stays unknown (`FIRST_TRANSACTION_ORDER_UNKNOWN`).
Otherwise the funding view says `UNKNOWN`, `NOT_IN_FIRST_TRANSACTION` or
`FIRST_TRANSACTION_EVIDENCE_WITHDRAWN`, with the reasons. A view `as_of` a
time before the stored analysis says so (`CHECKPOINT_AFTER_AS_OF`) instead of
"not analysed".

## 3. Incremental analysis (`analysis.py`)

Per wallet a checkpoint (`wi_analysis_checkpoints`) holds: profile, hop,
analysis time, newest/oldest signature and slot, reached start, known gaps,
read windows (last 50), signatures seen, transactions pending/fetched, cache
hits, coverage, stop reason, error, attempts, requests and reserved/expected
credits.

A run reads only what is new or missing:

1. older signatures `before` the oldest read, toward the start — where the
   funding came from is what a page budget is for;
2. newer signatures `until` the newest known, once the start is reached and
   no gap is open (with one page per run a gap is filled first, so gaps
   cannot starve), or when the profile allows more than one page (a full page means a gap,
   recorded and filled later with `before`/`until`; at most 20 gaps are kept,
   beyond that the two newest merge into one wider gap). An empty history is
   asked again (`until` nothing);
3. known gaps.

Signatures are stored idempotently (`wi_wallet_signatures`, key
chain/address/signature). Up to the profile's number of listed transactions
are decoded — oldest and newest alternately (where funding came from, where
proceeds went), failed ones never. The **global transaction cache**
(`wi_tx_cache`, key chain/signature/finality/decoder version) means a
transaction in several wallets' histories is fetched once. Each decoded
transaction becomes one `ONCHAIN_TRANSACTION` evidence row (content bounded
to 3.5 KB: a 120-transfer batch keeps as many transfers as fit and the
total count) and the edges it proves.

Restart-safe: every row has a deterministic key; the checkpoint is written
after each wallet. No retry loop: a provider error counts an attempt
(consecutive: a clean pass resets the count); after the profile's attempts
the wallet is not asked again — `HISTORY_UNAVAILABLE` if nothing was ever
read, otherwise it keeps the coverage it had, its read time stays and the
view adds `LAST_READ_FAILED` (the read time moves only when the pass read
something). A transaction that cannot be decoded is set aside (`decode_error`,
never fetched again) and the history stays `HISTORY_PARTIAL`; the wallet goes
on. An answer for another signature than asked is a provider fault: nothing
of it is kept, the transaction stays open and the wallet counts an attempt.
Transactions are asked at the analysis' own commitment (`finalized` by
default) and cached under it. There is one provider port per run — no
fallback provider. Every sent request is written to the run's audit before
it is settled; an unexpected error ends the run as `FAILED` with every call
recorded, then is raised. A run consumes its ledger approval when it ends
(one approval, one run — also a database constraint in the memory), so no
other memory can spend what is left of it. Queue entries become `DONE` only
for a clean pass; a wallet stopped by the budget, the time limit or an error
is `STOPPED` with the reason, a skipped one `SKIPPED`.

Real and fixture data never steer each other: a run skips wallets and
checkpoints of the other kind (`FIXTURE_REAL_MISMATCH`), reads only its own
kind of listed signatures and cached transactions, and a real run ignores
synthetic service labels and roles.

Funders are followed **one hop**, at most `max_funders_followed` per primary,
earliest first, after a `getMultipleAccounts` check (system-owned, not
executable; its cost is booked to the primary's checkpoint). Services and
potential hubs (> 100 outgoing value edges) are passed over; an earliest
funder already analysed keeps its place without being asked again, so a
later sender never moves up in its stead. Funders of funders are never
followed.

### Profiles and effective limits

| Profile | Primaries | Hops | Pages | Page size | Tx/wallet | Funders | Funder pages/tx | Duration | Attempts |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `LEAN_PILOT` | 25 | 1 | 1 | 1,000 | 10 | 1 | 1 / 5 | 30 min | 2 |
| `LEAN` | 100 | 1 | 1 | 1,000 | 10 | 1 | 1 / 5 | 60 min | 2 |
| `DEEP` | disabled (planning only) | 2 | 5 | 1,000 | 50 | 3 | 2 / 20 | 120 min | 3 |

The binding limit is always the smallest of approval (wallets, requests,
credits, duration), shared budget, profile, wallet, transaction and time
limits (`effective_limits`). The **hard maximum** of a run assumes every cap
used and no cache hit: per primary 1 page × 10 + 10 tx × 10 + 1 account
check × 1, per funder 1 page × 10 + 5 tx × 10 → **171 reserved credits per
primary**, 4,275 for 25.

## 4. Prioritisation (`priority.py`)

Eligible: on-chain verified creators that are signing keys. Each queue entry
stores its reasons: `NOT_ANALYSED`, `VERIFIED_CREATOR`, `REPEAT_CREATOR`,
`NEW_CREATOR`, `HIGH_LAUNCH_RATE`, `NEW_FUNDING_EDGE`, `RISK_EVIDENCE`,
`STALE_CHECKPOINT`, `LOW_COVERAGE`. **Launch mode is not a reason**: Mayhem
alone indicates nothing, and the creator with 83 Mayhem launches is a
reference to examine, not a risk wallet. A deterministic comparison sample
(sha256 of seed and address) is drawn from wallets outside the priority
picks, so the analysis never looks only at conspicuous wallets.

## 5. Graph (`graph.py`)

Paths: creator → funder, funder → other creators, creator → proceeds target,
risk wallet → new wallet (directed, time-ordered, ≤ 2 hops). `LINKED_RISK`
stays a separate, documented assessment: nothing is inherited along an edge.
Cycles are walked once.

Hard limits: depth ≤ 2, ≤ 200 nodes, ≤ 500 edges, ≤ 100 edges per node,
≤ 20 paths. A node above the per-node edge cut without a service role is a
**potential hub**: shown, not expanded, never a path middle, never a shared
funder — whether or not it is labelled.

Bounds (delta review of PR #130, fixed here): a slot (≤ 3 concurrent graph
queries per process) and the connection (pool wait, connect,
`SET LOCAL statement_timeout`) must be had within 1 s, else `BUSY` /
`CONNECTION_TIMEOUT`; the query work is bounded by 2 s client-side and by
PostgreSQL `statement_timeout` (SQLSTATE 57014), else `TIMEOUT`. Other errors
propagate. Close is bounded; a connection that cannot be closed in time is
invalidated, never returned to the pool. The API's wallet engine waits at
most 2 s for a pooled connection and 3 s to connect.

## 6. Service wallets (`services.py`)

Kinds: `EXCHANGE`, `BRIDGE`, `ROUTER`, `PROGRAM`, `CUSTODY`,
`PAYMENT_SERVICE`, `LAUNCHPAD`, `MARKET_MAKER`, `AGGREGATOR`,
`OTHER_SERVICE`, `UNKNOWN`. A role (`wi_service_roles`) has a source, origin
(`MANUAL` / `EXTERNAL_DATASET` / `FIXTURE`), provenance, an evidence row, a
verification status and a validity window. It is corrected by a new row that
supersedes the old one (`CORRECTED`), or retracted (`RETRACTED`); rows are
never rewritten except to end them, so `as_of` queries see what was known.
A service role is an attribute, never a risk level. No service label was
imported in this order (none is evidenced).

## 7. External datasets (SolRPDS preparation)

`import-external --dataset solrpds` (existing) stays bounded and turns rows
into unverified mint labels only. Added: `external-summary` (labels per file,
distinct rows, rows present in several files, labelled mints that are
launches of this memory, incidents from external data = 0 by rule) and
`retract-external` (each row's evidence gets `RETRACTED`; nothing deleted; a
backtest before the retraction still sees the claim). No dataset was
downloaded; tests use synthetic CSV files.

## 8. Shared provider budget (`src/solana/providerbudget/`)

* **Dedicated database** (`SOLANA_BUDGET_DATABASE_URL`, PostgreSQL only, name
  must contain `solana` and `budget`, never `wallet`/`copy`/`replay`; no
  Robinhood, observation or wallet schema in it). `DATABASE_URL` is never
  used.
* **Identity**: a singleton row with the ledger id, the plan and its sha256;
  every process pins the id (`SOLANA_BUDGET_LEDGER_ID`). A missing ledger, an
  unmigrated schema, a different ledger (database switch) or an edited plan
  refuses — **fail closed**. `init` creates a ledger once and never again.
* **Atomic reservation**: one transaction books the day, month, billing
  period, consumer-day and approval counters with conditional `UPDATE`s; a
  refusal books nothing. Shares per day: DISCOVERY 13,000, WALLET_INTEL 5,000,
  ATLAS 1,000, MONITORING 1,000 (day 20,000; month 600,000).
* **Clock**: a watermark row (`FOR UPDATE`) refuses a clock that runs
  backwards beyond 5 s (`CLOCK_REGRESSION`) — for reservations and for
  approval activation alike. A forward step over 6 h is refused
  (`CLOCK_FORWARD_JUMP`) unless the process's monotonic clock watched the time
  pass or an operator confirmed the time (`confirm-clock`); a wall clock
  drifting from the monotonic clock by over 30 s refuses the process
  (`CLOCK_DRIFT`). The host clock is never set; tests simulate all of it with
  test clocks (LIVE_READY_01, `docs/solana-wallet-graph-live-ready.md` §4).
* **Billing period**: only a registered period can be charged
  (`BILLING_PERIOD_UNREGISTERED` otherwise). Registered: HELIUS_FREE
  2026-12-06 → 2027-01-06, plan 1,000,000, internal cap 600,000; operator
  statement 1,026 used (provenance: operator confirmation after LIVE02).
* **Approvals**: id, scope, provider, methods, max duration, wallet / request
  / credit limits, start/end, state `ISSUED → ACTIVE → CONSUMED / EXPIRED /
  REVOKED`. A consumed, expired or revoked approval is never reused;
  `RH_SOLANA_LIVE_OBSERVATION_01` and `_02` are recorded as CONSUMED at init
  and refused by name. The only approval the command line can issue is a
  wallet graph pilot approval with fixed caps, under a synthetic `FIXTURE_`
  id or, with the operator's written approval, `RH_SOLANA_WALLET_GRAPH_LIVE_NN`
  (LIVE_READY_01); a run claims its approval once.
* **Settlement**: a reservation is settled after the call; it is released
  only if the request was provably not sent.

Residual risks: a database superuser or the ledger owner can edit rows,
counters or the plan digest (the digest makes plan edits visible, not
impossible); a second ledger on another database can be pinned by changing
the environment; the host clock can be set forward by less than the 6 h
threshold between two processes unnoticed; an operator can confirm a wrong
time within the host clock's tolerance (there is no reset command:
deliberately, a reset would be a way around the watermark). The running discovery runtime was **not migrated** to this ledger
(its budget still lives in the observation database).

## 9. Cost model (`costs.py`, `pilot-cost-model`)

Reservation per call from the one table every ledger uses
(`HELIUS_RESERVED_CREDITS`): getTransaction 10, getSignaturesForAddress 10
(documentation conflict 1 vs 10), getMultipleAccounts 1. Expected billing:
getTransaction and getMultipleAccounts 1 (LIVE02 confirmed),
getSignaturesForAddress 1 or 10 (both shown). Assumptions (unverified): no
cache hit, a funder found for 60 % and followable for half of those,
10 / 5 transactions listed.

| Wallets | Profile | Requests (exp.) | Expected credits | Reserved (exp.) | Hard maximum (reserved) | Fits WALLET_INTEL day share | Discovery room left today |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 10 | LEAN_PILOT | 134 | 134–251 | 1,286 | 1,710 | yes | 13,000 |
| 25 | LEAN_PILOT | 335 | 335–628 | 3,215 | 4,275 | yes | 13,000 |
| 50 | LEAN | 670 | 670–1,255 | 6,430 | 8,550 | no (two days) | 9,450 |
| 100 | LEAN | 1,340 | 1,340–2,510 | 12,860 | 17,100 | no (four days) | 900 |

The hard maximum is what the ledger must allow; the expectation is what the
bill is likely to show. A cache never raises a cap. The billing-period block
keeps reserved and billed credits apart: internal cap 600,000 reserved (other
consumers' reservations are read from the ledger, unknown offline); provider
plan 1,000,000 billed, 1,026 billed per the operator statement.

## 10. API and cockpit

Read-only GET routes: `/api/solana/wallets/analysis` (progress, coverage,
open work, provider use, cache, funding relations, runs, cost model; real and
fixture figures apart), `/api/solana/wallets/analysis/queue` (paginated),
`/api/solana/wallets/{address}/funding` (`as_of`: timeline in/out, coverage,
first funding, proofs, UNKNOWN reasons, service and flagged counterparties).
Confirmed billing is always `UNKNOWN` there: the cockpit holds no budget
credentials. The cockpit's wallet panel shows these sections; flagged
counterparties read "a relation, not proof of fraud"; fixtures are badged.
No control starts, approves or pays for anything.
Progress is counted as selected · attempted · analysed (history read
completely; empty histories shown apart) · partially analysed (never inside
analysed) · stopped · pending, over eligible creators; every analysed address
(followed funders included) is counted apart. A request that was stopped or
refused is an attempt, not an analysis (see
`docs/solana-wallet-graph-live-ready.md` §11 and §13).

## 11. Offline proof (phase N)

On `solana_wallet_intel_wg01d`, a fresh `pg_dump` copy of
`solana_wallet_intel_wi04` run with the committed code (wi04 unchanged before
and after, row digests compared; the earlier copies `…_wg01`, `…_wg01b` and
`…_wg01c` were left in place — `…_wg01c` gave the same figures before the
last review fixes), migrated to schema 2, with a test ledger
`solana_budget_wg01d_offline`:

* queue from **real** creators: 124 eligible signing-key creators → 25 by
  priority + 5 comparison sample (deterministic: identical on all four
  copies);
  the real creators were not analysed (no provider).
* fixture runs on **synthetic** wallets only: direct funding, indirect chain,
  SPL token, Token-2022, fee payer, inner instruction, v0 with lookup table,
  failed transaction, truncated history, a signature in two histories (one
  fetch, cache hit), a 120-transfer hub, a shared funder, a cycle, and a
  contradicted proof.
* results: real funding edges 0, real checkpoints 0; fixture edges 142,
  fixture checkpoints 24; incremental re-run fetched only the one new
  transaction; the hub was not followed, not expanded and not a shared
  funder; the cycle returned 3 nodes; the contradicted proof withdrew the
  edge and the first funding; ledger and wallet memory agree (52 requests,
  439 reserved credits, 0 open reservations); every run consumed its own
  approval; a second `init` and a wrong ledger pin were refused.
* found and fixed: a 120-transfer transaction exceeded the 4 KB evidence
  bound and aborted the run without closing it (first attempt on
  `solana_wallet_intel_wg01`, left in place as evidence).

## 12. Pilot RH_SOLANA_WALLET_GRAPH_LIVE_01 (run, stopped after one request)

Run on 2026-12-08: stopped after its first request with
`PROVIDER_DATE_MISSING` (HTTP status not recorded, UNKNOWN); one
`getSignaturesForAddress` billed 1 credit (operator's dashboard, one
sample). The approval is CONSUMED and refused by code. The cause in the
transport, the fix and the runbook for LIVE02 are in
`docs/solana-wallet-graph-live-ready.md` §11–§12.

Made executable by RH_SOLANA_WALLET_GRAPH_LIVE_READY_01: provider port,
launcher, selection manifest, approval issuance, runbook and the offline proof
are in `docs/solana-wallet-graph-live-ready.md`. The original planning notes:

* ≤ 25 primaries, `LEAN_PILOT`, ≤ 30 min, Helius Free, ≤ 5,000 reserved
  credits (hard maximum 4,275; ≤ 450 requests; ≤ 50 wallets incl. funders).
* Selection: the queue's top 20 by priority plus 5 from the comparison sample.
* Prerequisites: an explicit approval for live provider calls, recorded in a
  freshly initialised ledger on a dedicated database; a `ProviderPort` adapter
  over the existing RPC client with fixture tests; the wallet memory copy to
  write into.
* Feasible within the WALLET_INTEL day share (5,000) and leaving the
  discovery share (13,000) untouched.

## 13. Adaptive monitoring (RH_SOLANA_ADAPTIVE_MONITORING_01, documentation only)

| Tier | Accounts | Method | Cadence | Credits/day (assumption) |
| --- | --- | --- | --- | --- |
| DISCOVERY | new launches | PumpPortal (free) + selective Helius | event | ≤ 13,000 reserved (existing) |
| WATCHLIST | ≤ 100 | `getMultipleAccounts` (≤ 100 per call, 1 credit) | every 5 min | 288 |
| HOT_WATCHLIST | ≤ 20 | `accountSubscribe` (2 credits / 0.1 MB, 1 per connection) | push | ≈ 576 at 1 KB per notification, 1 per minute per account |
| POSITION_MONITOR | open positions only (none in Phase 0) | `accountSubscribe` on pool/curve + `logsSubscribe` (mentions) | push | bandwidth-bound; to be measured |

WATCHLIST + HOT_WATCHLIST ≈ 864/day fit the MONITORING share (1,000). The
notification sizes and rates are assumptions to be measured before any tier
runs; nothing here opens a subscription.

## 14. Blockers for continuous operation

1. The discovery runtime still books its budget in the observation database;
   the shared ledger exists but the runtime is not migrated.
2. The discovery runtime's day/month boundaries still follow the host clock
   (the shared ledger's watermark is not yet in its path).
3. No retention for recordings, the wallet memory or the transaction cache.
4. No PumpSwap coverage after migration; no recorded trade evidence.
5. No 24 h observation has been run.
6. getSignaturesForAddress billing is unconfirmed (1 vs 10).
7. ~~No live `ProviderPort` adapter yet~~ — done offline in LIVE_READY_01
   (adapter, launcher, controlled pilot approval); its real behaviour against
   Helius is NOT_VERIFIED until the pilot runs.
8. Real funding coverage is 0: no real creator history has been read.
9. The pilot's exclusivity is the absence of other consumers' processes (scan
   at start and every 30 s), not a shared lock with the discovery runtime.
