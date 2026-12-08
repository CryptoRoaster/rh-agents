# Wallet funding pilot: live readiness (RH_SOLANA_WALLET_GRAPH_LIVE_READY_01)

This order makes the first wallet funding pilot, **RH_SOLANA_WALLET_GRAPH_LIVE_01**,
executable — and does not start it. Everything below was built and proven
**offline**: no Helius request, no live RPC or WebSocket, no real key loaded, no
live approval issued, no operational ledger initialised. The pilot needs the
operator's written approval and the steps of §9, in that order.

Stacked on `feat/solana-wallet-graph` (RH_SOLANA_WALLET_GRAPH_01, PR #131).

## 1. Components

| Module | Role |
| --- | --- |
| `wallets/helius.py` | The live `ProviderPort` over the existing `RpcClient`: three read methods, Helius Free only, guarded transport, key handling |
| `wallets/simulated.py` | A SIMULATED Helius JSON-RPC transport (in process, synthetic data, fault injection) for tests and the offline proof |
| `wallets/pilot.py` | The pilot selection (20 priority + 5 sampled), its manifest, digest and checks |
| `wallets/live.py` | The pilot launcher: `manifest`, `preflight`, `run`, `stop`, `close-run` |
| `providerbudget/cli.py` | Ledger commands, now with the controlled pilot approval (`issue-wallet-pilot-approval`, `activate`), `approval`, `confirm-clock`, `record-statement` |
| `providerbudget/ledger.py` | Approval claim, clock hardening, plan digest in `status` |
| `wallets/analysis.py`, `views.py` | Run window, audit per request, address cap, slot check, evidence parts, funding semantics |

The network module `src.solana.live.net` is imported by the launcher only on
the real path, after every check (manifest, memory, ledger, approval,
exclusivity, key file), and is pinned by `tests/solana/test_isolation.py`.
The launcher may start exactly two programs, `ps` and `lsof`, with fixed
argument lists (also pinned).

## 2. Provider port (`helius.py`)

* **Allowlist**: `getSignaturesForAddress`, `getTransaction`,
  `getMultipleAccounts`; any other method is refused before anything is built
  (`TransportRefused: METHOD_NOT_ALLOWED`), and the approval must name exactly
  these three. One provider (`HELIUS_FREE`), one endpoint
  (`https://mainnet.helius-rpc.com/`), no fallback, no WebSocket.
* **Parameters**: canonical base58 addresses and signatures, 1..1000 per page,
  `finalized` listings, `confirmed`/`finalized` transactions, 1..100 distinct
  accounts read without data (`dataSlice` length 0) and with `minContextSlot`.
* **One reservation, one HTTP attempt**: `BudgetedPort` reserves in the shared
  ledger, arms the transport with that method, sends once, settles. The
  transport refuses an unarmed attempt (`UnbudgetedAttempt`), a second arm, a
  different URL or a body whose method is not the reserved one. The client's
  retries are off (`retry=False`): attempts = requests.
* **Answers**: the JSON-RPC id must match (else the run halts), per-method size
  caps (listing 2 MiB, transaction 1 MiB, accounts 256 KiB), shape checks per
  method (a transaction for another signature, a listing weaker than
  `finalized`, an account read from a context older than one already seen are
  refused as evidence), and the provider's `Date` header within 120 s of the
  host clock (else the run halts).
* **Timeouts**: 10 s per read, 20 s for the whole exchange, the run window
  (§5) and the client's own caps (450 requests, 120 per minute, one at a time).
* **Halts** (the run stops, nothing retried): 401/403, 429, a redirect, a wrong
  response id, a missing or skewed `Date`, a client cap. Transport failures and
  5xx are the wallet's failed attempt; their send status is unknown, so their
  credits stay settled as spent (`SEND_STATUS_UNKNOWN`).

## 3. Secrets

* The key lives in `~/.config/rh-solana-observer/helius-api-key` (override:
  `SOLANA_HELIUS_KEY_FILE`). `load_key` refuses a relative path, a directory
  not owned by the user or writable by others, a link (opened with
  `O_NOFOLLOW`; every check is made on the open descriptor), a non-regular
  file, a file of another user, any group/other permission bit, a file over
  512 bytes or a malformed key; no error carries file content.
* The key is never an argument, an environment value, a log line, an API or
  cockpit field. It lives only in `HeliusEndpoint`, whose `repr`/`str` redact it
  and which refuses to be pickled.
* `httpx`/`httpcore` request logging (it prints URLs, and Helius takes the key
  in the URL) is set to WARNING and detached before the network is imported.
* A transport exception leaves as `HttpTransportError(<type name>)` raised
  outside the original `except` block: no message, no cause, no context chain
  that could carry the URL. Regression tests check `str`, `repr` and
  `traceback.format_exception` with a dummy key for every fault.
* Redirects are never followed (`follow_redirects=False` in the transport, and
  a 3xx halts the run); only the one HTTPS endpoint is accepted.

## 4. Shared budget, approval and clock

* **Before every attempt** a reservation in the pinned ledger (`SOLANA_BUDGET_LEDGER_ID`):
  getTransaction 10, getSignaturesForAddress 10, getMultipleAccounts 1
  (RESERVED); expected billing 1/1 (getSignaturesForAddress 1 or 10, not yet
  confirmed); billed figures only from a provider record or operator statement
  (BILLED). Plan: 20,000 a day, 600,000 a month, 1,000,000 per billing period;
  shares DISCOVERY 13,000, WALLET_INTEL 5,000, ATLAS 1,000, MONITORING 1,000.
  Default plan digest: `995e2cfd6013e850f174b178f56778c55c64c5c57475a4b2c91b2303bad2f1c8`.
* **Audit as it happens**: each request is written to the run's audit
  `IN_FLIGHT` before its attempt and its outcome over it afterwards; a crash
  leaves the request on the wire visible; one row per request (upserted by
  its id), its outcome bounded to the column's 40 characters (the run's stop
  reason keeps the full code). An audit that cannot be written stops the run
  (`AUDIT_UNAVAILABLE`, the request unsent). After the
  reservation, settling is guaranteed on every error path (only the death or
  cancellation of the process leaves it RESERVED, i.e. counted); clock events
  commit in the reservation's own transaction.
* **Release only when provably unsent**: the transport's attempt counter tells
  sent from not sent. A refused or unarmed attempt is released; a timeout, a
  reset or a crash with a request on the wire keeps its reservation (settled,
  or left RESERVED by a crash — counted, never given back).
* **Approval claim**: a run claims its ACTIVE approval once (an event with the
  run token); every reservation must carry that token
  (`APPROVAL_CLAIMED_BY_ANOTHER_RUN`, `APPROVAL_ALREADY_CLAIMED`). The run
  consumes the approval when it closes, however it ends (outside the local
  closing time bound); a crashed run — or one that could not consume its
  approval — is closed by `close-run` (FAILED, approval consumed), which takes
  both pilot locks first and so never closes a live run. The launcher also
  requires the approval's scope `WALLET_GRAPH_PILOT`. No approval is reused;
  LIVE01 and LIVE02 stay CONSUMED in every ledger and are refused by name.
* **Clock**:
  * the run deadline is monotonic: `min(30 min, approval effective end − now)`,
    fixed at the claim; nothing is reserved or sent after it;
  * the ledger keeps a persistent watermark: a clock behind it is refused
    (`CLOCK_REGRESSION`);
  * a forward step over 6 h is refused (`CLOCK_FORWARD_JUMP`) unless this
    process's monotonic clock watched the time pass or an operator states the
    time (`confirm-clock`, within 120 s of the host clock) — so a clock set
    forward opens no new day or month;
  * wall clock against monotonic clock drifting over 30 s inside a process
    (`CLOCK_DRIFT`) refuses that process for good;
  * UTC day, month and billing-period changes follow the watermark; a restart
    resumes from it.

## 5. Pilot selection and limits (`pilot.py`)

* **20 + 5**: the top 20 verified (`VERIFIED_ONCHAIN`) signing-key creators by
  priority (ties by address), plus 5 from the rest ordered by
  `sha256(seed|address)`, seed `wg01-pilot-sample`. A real selection takes no
  synthetic wallet, a fixture selection only synthetic ones; no duplicates; no
  padding when fewer are eligible.
* **Manifest**: per creator its rank, PRIORITY or COMPARISON_SAMPLE, priority
  and reasons, address kind, verification, launches, history status; the seed,
  the limits, a sha256 digest over exactly these (not over time, database or
  queue batch). The run reads the manifest once and uses only addresses from
  a manifest that verifies (version, kind, limits, digest, size, order,
  kinds), still matches the memory, and equals the queue batch written with
  it — address, sample flag, and on every queued row the tag
  `PILOT_MANIFEST:<digest>:<rank>` (in `reasons`, which no run rewrites). An
  edited manifest with a recomputed digest, a reordered one, or one pointed
  at another batch (e.g. from `build-queue`) is refused
  (`MANIFEST_DOES_NOT_MATCH_THE_QUEUE`).
* **Limits, enforced in code**: ≤ 25 primaries; 1 funder per creator; 1 hop
  (no funders of funders); ≤ 50 distinct addresses (`max_total_addresses`,
  primaries and funders together); ≤ 450 requests (client cap and approval);
  ≤ 5,000 reserved credits (approval); 30 min; 0 EUR (Helius Free only).
* **Worst case** (`hard_maximum`, every path included): per creator 1 listing,
  10 transactions, 1 account check, its funder's 1 listing and 5 transactions
  = 18 requests, 171 reserved credits; 25 creators = **450 requests, 4,275
  reserved credits, 50 wallets**. There is no retry inside a run (the audit of
  the offline runs shows at most 4 requests per address); a wallet that failed
  is tried again only in a later run, up to `max_attempts_per_wallet`.
* **Expected billing**: at most 450 if getSignaturesForAddress bills 1, at
  most 900 if it bills 10 (50 listings × 10 + 400 × 1).

On a fresh copy of `solana_wallet_intel_wi04` (cluster 55437, system id
7716556141299777835) the real manifest selects **124 eligible → 20 + 5**,
all `ANALYSIS_PENDING`, digest
`d7212f27913e59e9e07d7103b8e6c471f5ee36a8d6eed05e2d64b4d00e320e09`
(reproducible on any unchanged copy of wi04). No real creator was analysed.

## 6. Funding evidence

* `FUNDING_PROVEN` is a **deposit into an empty wallet**, not the original
  funding: a zero balance can follow a full withdrawal.
* The funding view separates: transfers and deposits (`incoming`), deposits at
  a zero balance (`zero_balance_deposits`), the earliest observed inflow
  (`earliest_observed_inflow`, of what was read), the earliest listed funding
  (`first_listed_funding`, status `EARLIEST_LISTED_FUNDING` — only on a complete
  listing, never with a failed transaction at or before it, never when the
  order within the earliest slot is unknown), and the original funding, which
  is always `NOT_VERIFIED` (an exhausted RPC listing is not proof of a
  wallet's whole life: archive gaps exist, and an empty next page is not an
  absolute proof). Otherwise `UNKNOWN` with reasons.
* A transaction answered at another slot than its listing named is no
  evidence (neither answer is kept).
* Evidence per transaction is stored in bounded parts (≤ 32 parts of ≤ 3.5 KB);
  every edge points at the part holding its movement; each part carries the
  sha256 of the provider's answer (`provider_answer_sha256`) instead of the
  raw answer.

## 7. Fixtures and real data

* The transaction cache key (`chain, signature, finality, decoder_version`)
  has no `is_fixture`. A run reads only rows of its own kind; when the other
  kind holds the key, the fetched answer is used but not cached and the
  collision is counted (`cache_collisions`) — never silent, never mixed.
* A real run refuses a memory holding any synthetic analysis data
  (`FIXTURE_DATA_IN_REAL_MEMORY`) and a fixture manifest; a simulated run
  refuses a real manifest. The pilot memory must be a fresh copy of wi04.

## 8. Offline proof

* `tests/solana/test_wallet_live_port.py`, `test_wallet_pilot.py` and the new
  tests in `test_wallet_funding.py` / `test_provider_budget.py`: the real
  adapter path (`GuardedTransport` → `RpcClient` → `HeliusProviderPort` →
  `BudgetedPort` → ledger) against the simulated transport — allowlist, key
  file, redaction, redirects, size caps, unbudgeted attempts, every fault,
  release vs keep, request cap, rate window, 20 + 5, manifest tampering,
  exclusivity, stop, crash and `close-run`, claim, deadline, address cap,
  slot contradiction, zero-balance deposits, cache collisions.
* On PostgreSQL 55437 (fresh test databases, real advisory locks), with the
  command line: ledger migrate/init/status, wrong ledger id, unreachable
  ledger, refused live approval without operator approval, issue/activate a
  `FIXTURE_` approval, manifest, preflight, a simulated run of 25 synthetic
  creators (146 requests, 1,244 reserved credits, 48 addresses), the second
  start refused; and a driver for the fault paths (timeout, 429, wrong id,
  oversized, malformed, redirect, skew, missing date, unknown send status, 5xx,
  too small an approval, an expired approval, a concurrent pilot, a stop file,
  a clock set back, a crash (its request audited `IN_FLIGHT`), its close and
  the refused restart, `close-run` refused while a pilot lock is held, a
  manifest forged with a recomputed digest refused).

## 9. Runbook (operator; every step NOT EXECUTED by this order)

Placeholders: `<SOCK>` = the 55437 cluster's socket directory,
`<STATE>` = an empty absolute directory for this pilot's files,
`<OP>` = the operator's name. Run from the reviewed `backend/` checkout;
first `git rev-parse HEAD` must equal the reviewed PR head.

1. **Exclusivity**: stop no service, but confirm none runs: no observer, no
   `run-live*.sh`, no discovery live run, no other Helius consumer on any
   machine using this key. `preflight` and the run check it again
   (`/bin/ps -A -ww`, `lsof` on the key file — fixed absolute paths, never
   PATH; re-scan every 30 s; a lost or unverifiable scan stops the run with
   `EXCLUSIVITY_LOST`).
2. **Integrity before**: record row counts and digests of wi04, LIVE01, LIVE02.
3. **Databases and role** (as `postgres` on 55437):
   ```
   psql -h <SOCK> -p 55437 -U postgres -d postgres -v ON_ERROR_STOP=1 -c \
     "CREATE ROLE solana_budget_pilot LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
   createdb -h <SOCK> -p 55437 -U postgres -O solana_budget_pilot solana_budget_wglive01
   createdb -h <SOCK> -p 55437 -U postgres -O solana_wi solana_wallet_intel_wglive01
   psql -h <SOCK> -p 55437 -U postgres -d postgres -v ON_ERROR_STOP=1 \
     -c "REVOKE CONNECT ON DATABASE solana_budget_wglive01 FROM PUBLIC" \
     -c "GRANT CONNECT ON DATABASE solana_budget_wglive01 TO solana_budget_pilot" \
     -c "REVOKE CONNECT ON DATABASE solana_wallet_intel_wglive01 FROM PUBLIC" \
     -c "GRANT CONNECT ON DATABASE solana_wallet_intel_wglive01 TO solana_wi"
   pg_dump -h <SOCK> -p 55437 -U solana_wi -d solana_wallet_intel_wi04 --no-owner \
     | psql -h <SOCK> -p 55437 -U solana_wi -d solana_wallet_intel_wglive01 -q -v ON_ERROR_STOP=1
   ```
   (Role and grants were checked on test databases inside a rolled-back
   transaction: the ledger role can connect to its ledger, not to the memory.
   `pg_dump` must be the server's major version (17): an older one refuses
   with "server version mismatch" and the pipe leaves an empty database —
   check the copy's wallet count before step 5.)
4. **Environment** (this shell only; no `.env` is changed):
   ```
   export SOLANA_WALLET_DATABASE_URL='postgresql+asyncpg://solana_wi@/solana_wallet_intel_wglive01?host=<SOCK>&port=55437'
   export SOLANA_BUDGET_DATABASE_URL='postgresql+asyncpg://solana_budget_pilot@/solana_budget_wglive01?host=<SOCK>&port=55437'
   export SOLANA_WALLET_PILOT_STATE_DIR=<STATE>
   ```
5. **Schemas and ledger** (once):
   ```
   uv run --locked python -m src.solana.wallets.cli migrate
   uv run --locked python -m src.solana.providerbudget.cli migrate
   uv run --locked python -m src.solana.providerbudget.cli init --label wglive01 --confirm-new-ledger
   export SOLANA_BUDGET_LEDGER_ID=<ledger_id printed by init>
   uv run --locked python -m src.solana.providerbudget.cli status
   ```
   Check: `plan_sha256` = `995e2cfd…f1c8` (§4), the billing period
   2026-12-06/2027-01-06 running, the historical statement 1,026
   (OPERATOR_STATEMENT, LIVE02) recorded — a record, not a counter.
6. **Dashboard before**: read the Helius dashboard and record it (an added
   record; it never replaces or adds to the 1,026, so nothing counts twice):
   ```
   uv run --locked python -m src.solana.providerbudget.cli record-statement \
     --credits-used <N> --basis PROVIDER_DASHBOARD --as-of-utc <ISO time read> --operator <OP>
   ```
7. **Manifest**:
   ```
   uv run --locked python -m src.solana.wallets.live manifest --out <STATE>/manifest-wglive01.json
   ```
   Expect 124 eligible, 20 + 5, digest `d7212f27…0e09` on an unchanged copy.
8. **Approval** (only with the operator's written approval of LIVE_01):
   ```
   export SOLANA_WALLET_GRAPH_OPERATOR_APPROVAL=RH_SOLANA_WALLET_GRAPH_LIVE_01
   uv run --locked python -m src.solana.providerbudget.cli issue-wallet-pilot-approval \
     --approval-id RH_SOLANA_WALLET_GRAPH_LIVE_01 --confirm-approval-id RH_SOLANA_WALLET_GRAPH_LIVE_01 \
     --operator <OP> --order RH_SOLANA_WALLET_GRAPH_LIVE_01 --valid-minutes 120
   uv run --locked python -m src.solana.providerbudget.cli activate \
     --approval-id RH_SOLANA_WALLET_GRAPH_LIVE_01 --confirm-approval-id RH_SOLANA_WALLET_GRAPH_LIVE_01 --operator <OP>
   ```
   The caps are fixed (50 wallets, 450 requests, 5,000 credits, 30 min, the
   three methods); activation starts the 30-minute window — activate right
   before the start.
9. **Preflight** (reads the key file's permissions; sends nothing):
   ```
   uv run --locked python -m src.solana.wallets.live preflight \
     --manifest <STATE>/manifest-wglive01.json --approval-id RH_SOLANA_WALLET_GRAPH_LIVE_01 --transport helius
   ```
10. **Start**:
    ```
    SOLANA_WALLET_GRAPH_LIVE_APPROVAL=RH_SOLANA_WALLET_GRAPH_LIVE_01 \
    uv run --locked python -m src.solana.wallets.live run \
      --manifest <STATE>/manifest-wglive01.json --approval-id RH_SOLANA_WALLET_GRAPH_LIVE_01 \
      --transport helius --confirm-live-provider-calls RH_SOLANA_WALLET_GRAPH_LIVE_01 \
      | tee <STATE>/run-wglive01.json
    ```
    Bounds: ≤ 30 min (monotonic, never past the approval's end), ≤ 450
    requests, ≤ 5,000 reserved credits, ≤ 50 addresses; local closing work
    separately ≤ 60 s and measured (`local_finish_seconds`).
11. **Stop** (any time, from another shell with the same `<STATE>`):
    `uv run --locked python -m src.solana.wallets.live stop` — or SIGINT/SIGTERM.
    The run closes in order: audit kept, checkpoints kept, open work marked,
    approval consumed. No automatic repetition.
12. **After a crash** (process gone, run RUNNING):
    `uv run --locked python -m src.solana.wallets.live close-run --run-id <run_id> --approval-id RH_SOLANA_WALLET_GRAPH_LIVE_01`
    (FAILED, approval consumed; a restart is refused).
13. **Close and reconcile**: `providerbudget.cli approval --approval-id …`
    (CONSUMED), `status` (WALLET_INTEL reserved ≤ 5,000, open reservations),
    `record-statement` with the dashboard after the run; billed for the pilot
    = after − before (≤ 450 or ≤ 900, §5; only valid with exclusivity).
14. **Evaluation**: `wallets.cli analysis` and `wallets.cli funding <creator>`
    on the pilot memory; a cockpit on it needs a separate API instance pointed
    at `solana_wallet_intel_wglive01` (the running API on 8100 stays as it is).
15. **Integrity after**: wi04, LIVE01 and LIVE02 unchanged.

## 10. Residual risks

* The discovery runtime still books its budget in the observation database:
  exclusivity is the absence of its processes (scan at start and every 30 s,
  key file holders), not a shared lock. A consumer on another machine with
  the same key, or under another command line, is not seen; the dashboard
  reconciliation shows it only afterwards.
* A clock set forward by less than 6 h between two processes is not detected,
  and repeated before each restart it moves the watermark on step by step
  (future day rows would be spent early; month, billing period and the
  approval window are not widened). Summing unvouched steps is a follow-up.
  The monotonic clock stops while the host sleeps (macOS, Linux): a process
  kept over a sleep refuses itself with `CLOCK_DRIFT` (fail closed, not a
  bypass) — start the pilot fresh, keep the host awake.
* The run token that binds a claimed approval is derived from the run id: it
  prevents a second run by mistake, not a deliberate misuser with ledger
  access. A pilot's PostgreSQL session lock is released silently if its
  connection drops; `close-run` could then close a run still sending (fail
  closed: its reservations are refused once the approval is consumed).
* The process scan uses `ps -A -ww` (POSIX; macOS verified, Linux procps
  not yet run here): verify it on the VPS before a pilot there.
* Also on clocks:
  an operator can confirm a wrong time within the host clock's tolerance; a
  database superuser or the ledger owner can edit rows (the plan digest makes
  plan edits visible, not impossible).
* A crash with a request on the wire leaves a RESERVED reservation counted for
  good (deliberate: unknown send status).
* getSignaturesForAddress billing (1 or 10) is unconfirmed; the provider's
  real answers, limits and archive completeness are NOT_VERIFIED until the
  pilot; original funding stays NOT_VERIFIED by design.
* Cluster 55437 currently lives in a temporary directory that a reboot or a
  cleanup can clear: move the pilot databases to a durable cluster first, or
  accept that risk explicitly.
* The key travels in the URL query (Helius's scheme): nothing here logs it,
  but a proxy, a crash dump or the process memory could.
