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
  refused as evidence). The HTTP status is judged first (§11): only a 200
  answer has its size, JSON and `Date` read; the `Date` is a plausibility
  check against the host clock (120 s), not a time source.
* **Timeouts**: 10 s per read, 20 s for the whole exchange, the run window
  (§5) and the client's own caps (450 requests, 120 per minute, one at a time).
* **Pace** (§13): at most 8 HTTP attempts in any rolling second, at most 120
  in any rolling minute, at least 125 ms between two starts, on one monotonic
  clock over the attempts actually sent. The caller waits before it reserves;
  the transport records each start and refuses one the pace does not admit
  (`TRANSPORT_GUARD:PaceViolation`, not sent).
* **Halts** (the run stops, nothing retried): 401/403
  (`PROVIDER_AUTH_REFUSED`), 429 (`PROVIDER_RATE_LIMITED`), a redirect
  (`PROVIDER_REDIRECT_REFUSED`), a wrong response id, a malformed, ambiguous
  or skewed `Date` (`PROVIDER_DATE_MALFORMED`, `PROVIDER_DATE_AMBIGUOUS`,
  `PROVIDER_CLOCK_SKEW`), a missing `Date` without a fresh host clock
  attestation (`PROVIDER_DATE_MISSING`), a client cap, an unpaced attempt.
  `Retry-After` never schedules anything. Transport failures and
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
    resumes from it;
  * a real run **attests the host clock itself** (§11): the operator passes
    the UTC time read from an independent source; the run process checks it
    against the host clock (60 s), records it in the pinned ledger and binds
    it to its own monotonic clock; without it the run is refused
    (`HOST_CLOCK_NOT_ATTESTED`).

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
* The host clock attestation (§11) is an operator's reading of an
  independent source, checked to 60 s: an operator who copies the host's own
  clock (e.g. `$(date -u …)`), or misreads the source, attests nothing (the
  record names the source; it is evidence, not proof, and no second person
  confirms it). After the attestation the run process holds the host clock
  with its own monotonic clock (drift over 30 s refuses, deadline monotonic)
  for at most 35 min; a clock moved by less than the drift threshold inside
  that window is not seen. Without a provider `Date` the provider's clock is UNKNOWN for that
  answer, and the cockpit and the run report say so.

## 11. After LIVE01: status first, provider clock, diagnostics (RH_SOLANA_WALLET_GRAPH_PROVIDER_DATE_FIX_01)

**What LIVE01 showed.** Run `28489b9c…` stopped after its first request
(`getSignaturesForAddress`) with `PROVIDER_DATE_MISSING`; 1 request, 10
credits reserved, settled as sent. The transport then read the `Date` header
before the HTTP status, and folded a missing, an unparseable and a zoneless
`Date` into that one code; httpx also joins repeated headers into one value,
so two `Date` lines would have read as one unparseable value. Nothing of the
answer was kept, so its **HTTP status is UNKNOWN**: whether Helius answered
200 without a `Date`, or refused (401/403/429/5xx/3xx) without one, cannot
be told afterwards. No claim is made that Helius sends no `Date`.

**Billing (one sample, operator Kai).** Dashboard before 1,026, after 1,027
(exclusive use): one `getSignaturesForAddress` billed **1** credit, expected
1, reserved 10. The reservation table (getTransaction 10,
getSignaturesForAddress 10, getMultipleAccounts 1) stays as it is: one
sample does not settle a billing rule, and the cap is a bound, not a bill.

**Status first.** `GuardedTransport.post` reads the status before anything
else. Not 200: no `Date`, size or JSON check; `RpcClient` (retries off)
classifies it — 401/403 → `PROVIDER_AUTH_REFUSED`, 429 →
`PROVIDER_RATE_LIMITED`, 3xx → `PROVIDER_REDIRECT_REFUSED` (never followed),
5xx and other statuses → the wallet's failed attempt. A missing `Date`
never hides an HTTP error.

**The provider's `Date`** (200 only), read from every header line apart
(`HttpReply.header_items`):

| Reading | Status | Without attestation | With a fresh attestation |
|---|---|---|---|
| one value, RFC 5322 with zone | `VALID` | checked ±120 s (`PROVIDER_CLOCK_SKEW`) | the same |
| identical repeated values | `VALID` | as above | as above |
| none | `MISSING` | halt `PROVIDER_DATE_MISSING` | accepted, provider clock `UNKNOWN` |
| unparseable, zoneless, over 64 characters, control characters | `MALFORMED` | halt `PROVIDER_DATE_MALFORMED` | the same |
| different or partly unreadable repeated values; one value holding two dates | `AMBIGUOUS` | halt `PROVIDER_DATE_AMBIGUOUS` | the same |

`UNKNOWN` is not "confirmed": each 200 answer's provider clock (`VERIFIED`,
`UNKNOWN`, `SKEWED`, `UNTRUSTED`) is counted in the run report
(`provider_clock`); every request's diagnostic keeps it, `NOT_CHECKED` for
an answer that was not 200.

**Independent time evidence.** The HTTP `Date` is not a trustworthy time
source; the run's time rules rest on the host clock, guarded by the ledger
(§4). What the fix adds is an independent check of that host clock before a
real run: `providerbudget.cli attest-clock --stated-utc <time read> --source
<what it was read from> --operator <OP>` records one (a check the
operator may make first), but a real run **attests by itself**:
`wallets.live run … --stated-utc <time read> --clock-source <source>
--operator <OP>`. The operator reads UTC from a source outside this host (a
phone's carrier time, a radio clock, `sntp` run by the operator elsewhere —
no query is made by this code, nothing sets the clock); the run process
compares it with the host clock (60 s), runs the ledger's clock checks
(watermark, forward jump, drift), records it as a clock event
(`CLOCK_ATTESTED`; a mismatch as `CLOCK_ATTESTATION_REFUSED`) and notes its
own monotonic time. An attestation by another process is not enough: it
cannot be bound to the run's monotonic clock (a host that slept or stood
still in between would go unseen). Until 35 min after the attestation
(monotonic: the run's 30 min and 5 for its start) answers without `Date`
are accepted; after that they halt the run again. The run's queue rows are
checked again under its locks, so a manifest made after the preflight
cannot be run superseded. A simulated run needs no statement (it then halts on a missing
`Date`, as before).

**Diagnostics (schema 3, additive).** Every request that reached the
transport leaves a row in `wi_transport_diagnostics` (keyed by the audit's
call id), also when the answer was refused: method, request id, HTTP status,
response size, elapsed ms, number of `Date` lines, their reading, the
provider clock and skew (only when verified), a category (the status, the
clock halt, or the client's refusal of an answer the transport let through,
e.g. `RESPONSE_ID_MISMATCH`), the header names
(lower-case tokens of at most 40 characters, at most 32; any other name, or
one containing the key, is dropped and counted) and whether the host clock
was attested. Never kept: header values, the URL, the body, cookies,
authorization values, the key.

**Counting (cockpit and run summary; corrected in §13, F3).** Selected
(distinct addresses in queue rows not superseded, all batches) · attempted (a
request was made) · analysed (history read completely; an empty history read
completely is a result and shown apart) · partially analysed (read in part:
`HISTORY_PARTIAL`, `HISTORY_TRUNCATED`; never inside analysed) · stopped
(distinct addresses) · pending (no history read yet). Summary version 2 and
this section as first written counted partial histories inside analysed;
version 3 does not (§13). In a run summary, attempted counts primaries and
followed funders with a request in that run (it can exceed `planned`; version
3 also gives both apart), and analysed only histories that run read. A pass stopped
before its first page (`ANALYSIS_PENDING`) is an attempt, not an analysis,
and keeps the wallet's `NOT_ANALYSED` priority; an unavailable history or a
budget stop counts as `LOW_COVERAGE`, as before.
Stored version 1 summaries (LIVE01) are not rewritten: the view shows their
old "analysed" as attempted and recounts analysed from coverage (LIVE01:
planned 25 · attempted 1 · analysed 0, marked legacy).

**Run summary stopped/failed vs. cockpit stopped.** They count different
things and need not add up. A run summary counts the wallets that run
reached (primaries and followed funders): `stopped` = its pass was
interrupted by the run's stop or a budget stop; `failed` = its pass ended
with an error (e.g. the provider unavailable for it). The cockpit's
`progress.stopped` counts eligible creators whose latest queue row (not
superseded) is `STOPPED`, over all runs; a queue row becomes `STOPPED` for
an interruption, a budget stop **and** an error (`ERROR:…`), so a run's
failed wallets show there as stopped. LIVE02 (as counted by the RL01 final
review): run summary stopped 1 and failed 2; cockpit stopped 2.

**Resuming after a stop.** A new manifest on the same memory (built under
the memory lock, so never while a pilot runs) supersedes the open `QUEUED`
rows of earlier batches (`SUPERSEDED`, with the new digest); `STOPPED` rows
and every run, audit row and checkpoint stay as they were. A superseded
manifest is refused (`MANIFEST_SUPERSEDED`), and a run's closing never
turns a superseded row back.
On an offline copy of `solana_wallet_intel_wglive01` the new code selects
the same 25 wallets (digest `d7212f27…0e09`, entries identical to LIVE01's
manifest); the old code would have dropped the stopped wallet.

**Offline proof.** `tests/solana/test_wallet_transport.py`: the real
`HttpxPort` over `httpx.MockTransport` through the guard, the RPC client,
the provider port, the budgeted port, the ledger, the analysis and the
view; all header constellations synthetic. On fresh `pg_dump` copies of the
operational wallet memory and ledger: migration to schema 3, LIVE01 refused
(`APPROVAL_CONSUMED`), the manifest above, an attestation refused at +5 min
and accepted at 0 s, the cockpit counts attempted 1 · analysed 0. The old
cockpit code reads a schema 3 memory unchanged; the old launcher refuses it
(`WALLET_SCHEMA_NOT_CURRENT`).

## 12. Runbook RH_SOLANA_WALLET_GRAPH_LIVE_02 (operator; NOT EXECUTED)

Same limits as LIVE01: 25 primaries (20 + 5), ≤ 50 addresses, 1 hop,
≤ 30 min, ≤ 450 requests, ≤ 5,000 reserved credits, 0 EUR. The cluster and
ledger of LIVE01 are reused (no new ledger, no new contingent; LIVE01's 10
reserved credits stay counted). Placeholders: `<SOCK>` = the LIVE01
cluster's socket directory (port 55438), `<STATE>` = the LIVE01 state
directory, `<OP>` = the operator. Run from the reviewed `backend/` checkout
of this change (`git rev-parse HEAD` = the reviewed head).

Requires separate approval before it is done: the schema migration of the
operational wallet memory (step 4), a restart of the cockpit API on the new
code (step 13), and LIVE02 itself (steps 7–10).

1. **Exclusivity** as in §9 step 1.
2. **Integrity before**: digests of `solana_wallet_intel_wglive01`,
   `solana_budget_wglive01`, wi04, the observation LIVE01/LIVE02 databases.
3. **Environment** (this shell only): `SOLANA_WALLET_DATABASE_URL`,
   `SOLANA_BUDGET_DATABASE_URL` (role `solana_budget_pilot`),
   `SOLANA_BUDGET_LEDGER_ID=2837aec1-1274-49c4-8b1d-fd64c177e893`,
   `SOLANA_WALLET_PILOT_STATE_DIR=<STATE>` — as for LIVE01, port 55438.
4. **Wallet schema 2 → 3** (additive: one new table; nothing rewritten):
   `uv run --locked python -m src.solana.wallets.cli migrate` →
   `wallet_schema_version: 3`. The budget schema is unchanged.
5. **Ledger check**: `providerbudget.cli status` — ledger id as above, plan
   `995e2cfd…f1c8`, `RH_SOLANA_WALLET_GRAPH_LIVE_01` CONSUMED, no open
   reservation, WALLET_INTEL reserved 10.
6. **Dashboard before**: `record-statement --basis PROVIDER_DASHBOARD` with
   the figure read (a record; it adds to nothing).
7. **Manifest**: `wallets.live manifest --out <STATE>/manifest-wglive02.json`.
   Expect 124 eligible, 20 + 5, digest `d7212f27…0e09`; the 24 open rows of
   LIVE01's batch become `SUPERSEDED`, its `STOPPED` row stays.
8. **Approval** (only with the operator's written approval of LIVE_02):
   `SOLANA_WALLET_GRAPH_OPERATOR_APPROVAL=RH_SOLANA_WALLET_GRAPH_LIVE_02`,
   then `issue-wallet-pilot-approval` and `activate` with
   `RH_SOLANA_WALLET_GRAPH_LIVE_02` (caps fixed). `RH_SOLANA_WALLET_GRAPH_LIVE_01`
   is refused by code in every ledger.
9. **Preflight** as in §9 step 9 with `RH_SOLANA_WALLET_GRAPH_LIVE_02` and
   `manifest-wglive02.json` (it reports that the run will attest the clock).
   Optionally check the host clock first:
   `providerbudget.cli attest-clock --stated-utc … --source … --operator <OP>`.
10. **Start**, reading UTC from the independent source right before:
    ```
    SOLANA_WALLET_GRAPH_LIVE_APPROVAL=RH_SOLANA_WALLET_GRAPH_LIVE_02 \
    uv run --locked python -m src.solana.wallets.live run \
      --manifest <STATE>/manifest-wglive02.json --approval-id RH_SOLANA_WALLET_GRAPH_LIVE_02 \
      --transport helius --confirm-live-provider-calls RH_SOLANA_WALLET_GRAPH_LIVE_02 \
      --stated-utc <UTC time read, e.g. 2026-12-09T10:15:30Z> \
      --clock-source "<independent source, e.g. phone (carrier time)>" --operator <OP> \
      | tee <STATE>/run-wglive02.json
    ```
    Refused beyond 60 s (`CLOCK_ATTESTATION_MISMATCH`): find out why; do not
    retry until it passes. The report shows `provider_clock` and
    `host_clock_attested`.
11. **Stop / crash**: as in §9 steps 11–12.
12. **Close and reconcile**: approval CONSUMED, `status`, dashboard after;
    per-request diagnostics in `wi_transport_diagnostics`.
13. **Cockpit**: the running API reads schema 3 with the old counting
    ("analysed" = attempted). For the corrected counts restart it on this
    code (with approval); nothing else changes. (Done after LIVE02; the
    counting was corrected once more in §13, F3.)
14. **Integrity after**: everything of step 2 except the two pilot databases
    unchanged.

## 13. After LIVE02: send pace, transaction versions, counting (RH-SOLANA-WALLET-GRAPH-RATE-LIMIT-FIX-01)

**LIVE02 (2026-12-08, run `17a51cb5-056c-497d-9a8d-800c0af3d28c`).** 37
HTTP requests: 34 answered, 2 answered HTTP 200 with JSON-RPC error -32015,
1 answered HTTP 429; the run stopped `PROVIDER_RATE_LIMITED`. 17 requests
started in the first second, 20 in the second. No answer carried a `Date`
header (37 of 37); the host clock had been attested (offset −6.2 s), so the
date fix of §11 held live: the run went on under the attested host clock
instead of stopping `PROVIDER_DATE_MISSING` as LIVE01 did. Provider dashboard
1027 → 1063: +36 dashboard credits for 37 requests; whether the HTTP 429 was
billed is NOT_VERIFIED (one sample, the dashboard read about 4 min after the
run). Ledger: 37 requests, 352 credits reserved at the conservative tariffs
(LIVE01 and LIVE02 together 362; all 38 reservations SETTLED, none open).
Approval `RH_SOLANA_WALLET_GRAPH_LIVE_02` is CONSUMED. Of 25 primaries 4 were
attempted (all read in part, none completely), 1 funder was followed, 21 were
not reached.

### F1: the burst (cause and fix)

*Cause.* The client's only pace was `BudgetLimits.max_rpc_per_minute=120`, a
rolling-minute window: it admits a whole minute's requests at once. One
request at a time (`max_concurrency=1`) orders them, it does not space them;
back to back the pilot reached 17 and 20 per second against Helius Free's
documented 10. The comment beside the cap ("Helius Free allows 10/s;
the pilot stays far below") was wrong: a minute's cap says nothing about a
second. It now reads "a minute's cap only; the per-second pace is the
SendPacer".

*Fix* (`wallets/pacing.py`). A `SendPacer` holds three rules at once on one
monotonic clock, over the instants HTTP attempts actually start: ≤ 8 in any
rolling second (below the provider's 10), ≤ 120 in any rolling minute (as
before), ≥ 125 ms between two starts. Nothing accumulates while idle, so there
is no burst at the start, after a pause, at a second or minute boundary, or
after a late scheduler (the next start is measured from starts that happened,
never from a schedule). The three methods share one pacer; a failed attempt
counts (recorded before it is sent).

* *Wait.* `BudgetedPort` waits before it reserves (`HeliusProviderPort.pace`),
  and `HeliusProviderPort._rpc` waits again for callers without a ledger. The
  wait sleeps in chunks of at most 1 s and asks the run's gate (stop request,
  lost exclusivity, run window, approval end) before each chunk and once more
  when the pace admits the send. The reservation that follows checks the
  approval, its window and the request and credit limits again. A gate that
  closes during the wait ends the run (`RunStop`): nothing reserved, nothing
  sent. A clock that does not move ends the wait after 200 rounds
  (`SEND_PACE_STALLED`), never a busy loop. Cancelling during the wait leaves
  no reservation; cancelling once the reservation is made (e.g. during the
  audit write) can leave it `RESERVED`: counted, not released (conservative,
  unchanged).
* *Stop reason.* The gate's own reason (`STOP_REQUESTED`, `EXCLUSIVITY_LOST`,
  `TIME_LIMIT`, ...) is kept at every check up to the transport, in the
  provider port and its RPC client too: a request refused there is audited
  `NOT_SENT:<reason>` and the run stops with that reason, never relabelled
  `TIME_LIMIT`. Only a plain upper-case code travels; free text from a gate
  becomes `STOP_REQUESTED` (RL01-FINAL-REVIEW P2-02).
* *Enforce.* `GuardedTransport.post` records each start immediately before
  the attempt goes to the network and refuses one the pace does not admit
  (`PaceViolation` → `ProviderHalt TRANSPORT_GUARD:PaceViolation`, released
  as `NOT_SENT`). A path that skips the wait is refused, never sent. The RPC
  client's 20 s exchange timeout wraps the transport only, so the wait is never
  inside it.
* *429* stays a hard stop: no retry, `Retry-After` is not read for
  scheduling, the request's credits stay settled.
* *Report.* The run report gains `send_pace` (limits, starts, the highest
  count seen in a rolling second and minute, the smallest gap, seconds waited,
  refused attempts); the preflight's `effective_limits` gains the pace.
* *Scope.* One pacer per transport, in one process. It is **not** a
  cross-process limit. The pilot's aggregate rate rests on it together with
  the pilot's exclusivity (the launcher refuses to start while another process
  holds the key and re-scans while running) and the ledger and memory locks
  held for the whole run. A second process on the same key (another tool, an
  operator's manual call) is outside this pace; that stays a runbook rule
  (§9 step 1), not code.
* Unchanged: `Budget`/`BudgetLimits` and every observation client;
  `pilot_client_limits` (450 requests, 120 per minute, no retries, one at a
  time); the pilot caps; the ledger; the tariffs.

*Why the earlier tests missed it.* The simulated provider had no rate limit,
and no test measured when attempts started: virtual-time tests asserted
request counts and the minute cap, never spacing. `max_concurrency=1` was
read as a pace. The new simulated provider can answer 429 above a per-second
limit on a test clock, and the tests measure the starts.

### F2: JSON-RPC -32015 (transaction version)

*Facts.* The reader sends `maxSupportedTransactionVersion: 0`; the decoder
reads `"legacy"` and `0` only. -32015 is the error a node gives for a
transaction newer than the version the request declares. That version 1
transactions (SIMD-0385) are active on mainnet since 2026-09-15 (Agave 4.2.2)
is **NOT_VERIFIED**: one secondary source only (the solana-dev-skill notes
`transactions-v1.md`); solana.com's `getTransaction` and versions pages
answered 429 twice, and the independent review did not confirm it either.
LIVE02 did not keep the error text of the two answers, so **which version
those two transactions were is not known**; version 1 is a hypothesis only.
Before this fix the error became a generic `ProviderUnavailable` and stopped
the wallet's pass as if the provider were down.

*Decision.* Version 1 is **not** supported. Its answer's structure (account
keys, loaded addresses, the new `transactionConfig`, the `version` value) is
not proven by a source read here, and no real answer may be fetched; reading
it on a guess could invent or miss transfers. Instead:

* -32015 is typed `UNSUPPORTED_TRANSACTION_VERSION`
  (`UnsupportedTransactionVersion`, a subclass of `ProviderUnavailable`), in
  the audit, the call outcome and the transport diagnostics; it is not shown
  as a provider outage. The request was sent and answered: its credits stay
  settled.
* The transaction is set aside like an undecodable one (`processed_at`,
  `decode_error = UNSUPPORTED_TRANSACTION_VERSION`): a coverage gap. The
  wallet's history stays `HISTORY_PARTIAL`, never complete; no edge, no
  funding evidence, no first funding rests on it. The rest of the wallet is
  read within the same limits (safe: each edge rests on one decoded
  transaction; first funding needs a complete history, which a gap prevents).
* A transaction this code set aside is never asked again with another
  version, neither in the run nor later; the run summary counts
  `transactions_unsupported_version`.
* The two LIVE02 -32015 signatures predate this code and were **not** set
  aside by it (per the RL01 final review their `processed_at` is still
  NULL). A future, separately authorised pilot may ask them once more
  (conservatively 2 × 10 reserved credits). Their data is not changed here
  and they are not asked again here.
* The decoder refuses every version except `"legacy"` and the integer `0`
  (also `0.0`, `"0"`, booleans, `1`, any future version).

Supporting version 1 is a separate change: sources for the answer's shape,
decoder rules for the new fields, synthetic and then reviewed real fixtures,
and a declared `maxSupportedTransactionVersion: 1`.

### F3: counting

PR #133 counted partial histories inside "analysed" (LIVE02: "analysed 5",
none complete), against the states accepted in §11 (ANALYZED and
PARTIALLY_ANALYZED apart). The cockpit also mixed populations: attempted and
analysed over every address (followed funders included), pending over
eligible creators only. Now:

* run summary version 3: analysed = read completely (empty histories also
  counted apart), partially analysed apart, attempted, stopped, failed; the
  same for `primaries` (hop 0) and `funders` (hop ≥ 1); `not_reached` is the
  run's own;
* cockpit `progress` (scope `ELIGIBLE_CREATORS`, over all runs): selected,
  attempted, analysed, of which empty, partially analysed, stopped, pending
  (no history read yet); `addresses` (scope `EVERY_ANALYSED_ADDRESS`):
  attempted, analysed, partially analysed, followed funders;
* stored summaries are never rewritten: version 1 (LIVE01) and version 2
  (LIVE02) are recounted on display and marked (LIVE02: planned 25 ·
  attempted 5 · analysed 0 · partially 5 · not reached 21, "summary v2,
  recounted"). No migration.

### F4: budget (documented, offline only; unchanged)

One reservation per HTTP attempt, reserved after the pace admits it; a wait
reserves nothing. Not sent (gate closed, unpaced, refused before sending):
released. Sent: settled at the conservative tariff whatever the answer (OK,
-32015, 429, 5xx, transport failure with unknown send status). LIVE02's
dashboard (+36 dashboard credits for 37 requests) fits an unbilled 429, but
whether the HTTP 429 was billed is NOT_VERIFIED (one sample, read about
4 min after the run); the ledger keeps counting it (conservative). No ledger
change, no tariff change, no new dashboard statement.

### Guarantees now held (offline tests)

`tests/solana/test_wallet_rate_limit.py`: the old path reproduced (the
client's minute window admits 120 at once; the RPC client over a provider
limited to 10/s gets 429 on the 11th attempt in one instant); the new path
over 30, 40 and 130 attempts, every method mixed, after an hour idle, at a
second boundary and under a scheduler 0.4 s late: ≤ 8 per rolling second,
≤ 120 per rolling minute, ≥ 125 ms apart, no 429; an unpaced path refused and
not sent; deadline, stop, approval end and cancellation during the wait: no
reservation, no send; a stalled clock ends the wait; 429: one attempt, no
wait, credits settled; reservations = sends. Readiness scenario (LIVE02 end
to end through the real `HttpxPort`, the guard, the ledger and the analysis
on a provider limited to 10/s): the old pace stops on 429 within its first
second, the pilot pace runs through. The simulated pilot reports its
`send_pace`. `tests/solana/test_wallet_tx_versions.py`: the version declared,
the decoder's versions, -32015 typed and set aside, the wallet goes on, no
edge from the gap, not asked again. `tests/solana/test_wallet_stop_reason.py`:
the gate closing at each of the seven checks on one send (before the
reservation, in the pace's wait, after it, during the audit write, in the
RPC client's minute wait, just before the transport) with `STOP_REQUESTED`,
`EXCLUSIVITY_LOST` or `TIME_LIMIT`: nothing sent, the reservation released
`NOT_SENT:<reason>`, the run's report, run row and audit keep that reason;
free text is never passed on. `tests/solana/test_wallet_counting.py`:
LIVE01 and LIVE02 shapes, complete, empty, partial, earlier coverage, the
cockpit's two scopes.

### Remaining risks

* The pace is per process (see Scope). Another client on the same key is
  not paced by it.
* 8 per second is below the documented 10; Helius may count differently
  (per IP, per key, bursts) — not proven. A 429 still stops the run.
* -32015 transactions leave gaps; wallets with version 1 activity stay
  partial and cannot get a proven first funding until version 1 is read.
* The two LIVE02 -32015 transactions are unidentified.
* Run duration: ~3 min 45 s for 450 requests is a planning figure
  (450 ÷ 120 per minute), not a hard minimum of the rolling window: the
  pace lets up to 120 start within the first 15 s of each minute, so on a
  virtual clock the 450th start comes at about 3 min 11 s at the earliest,
  answer times excluded. The 30 min window is unchanged.

### Possible follow-up (not authorised here)

A pilot LIVE03 on this code could check the pace live. It would need its own
written order and approval, a new approval id (LIVE01 and LIVE02 are
consumed and refused), the runbook of §12 adapted, and the cockpit restarted
on the merged code. Nothing of it is prepared here: no approval, no manifest.
