# Solana discovery — Stage 02: operational observation (prepared, not run live)

Stage 02 turns the Stage 01 offline prototype into an observation system that
can run against a real Solana provider, with a read-only cockpit. **No real
provider call has been made.** The first live run (`RH_SOLANA_LIVE_OBSERVATION_01`)
needs a separate budget approval and an API key supplied by the operator.

## Boundaries (unchanged from Stage 01, enforced in code and tests)

- Observation only. No wallet, key, signing, transaction, PAPER BUY or trading
  route exists for Solana. The cockpit API is GET-only and opens its database
  transactions `READ ONLY` on PostgreSQL.
- `src/solana/live/net.py` is the only module that imports a network library
  (`httpx`, `websockets`); only the `live` command imports it, lazily, after
  the approval check (`tests/solana/test_isolation.py`).
- The observation database is separate from the trading runtime:
  `SOLANA_DISCOVERY_DATABASE_URL` (never `DATABASE_URL`), a database name that
  contains `solana`, and no Robinhood `alembic_version` table in it
  (`src/solana/persistence.py`, checked before every command).
- Fixture and live data never share a database: the observer refuses to start
  on a database holding the other kind.
- A high score is not a BUY approval. UNKNOWN is not a safety PASS: safety is
  `NOT_ASSESSED` (mint/freeze authority, holders and LP control are not read).

## Discovery transport (Phase A) — `src/solana/live/`

| Part | File | What it does |
| --- | --- | --- |
| WebSocket | `ws.py` | `logsSubscribe` with `{"mentions": [<pump.fun program>]}` at `confirmed` (or `finalized`); subscription confirmation, idle timeout (90 s), malformed/foreign frames counted, reconnect with capped backoff |
| RPC | `rpc.py` | JSON-RPC over an injected HTTP port: `getTransaction` (json, v0), `getSignaturesForAddress` (`until`, limit ≤ 1000), `getSignatureStatuses` (≤ 256); 429/5xx/-32005/-32004/-32603 retried within budget, 401/403 fatal, response size cap 8 MiB, id check |
| Backfill | `backfill.py` | after a reconnect (or a restart with a checkpoint): list signatures since the persisted checkpoint, skip failed and already-seen ones, fetch the rest (capped), record `unbounded` when the gap exceeds the cap |
| Finality | `backfill.py`, `state.py` | launches seen at `confirmed` are re-checked after 20 s: `FINALIZED`, `FAILED`, or `DROPPED` (no status after 120 s → reorg suspect, evidence quality LOW) |
| Enrichment | `observer.py` | `getTransaction` for launches known from logs only (`*LOGS_ONLY` flags), capped |
| Checkpoints | `state.py` | per stream (`network:program:commitment`), forward-only slot, persisted every heartbeat |

Duplicates (same signature twice, replayed backfill) are idempotent; failed
transactions are skipped; out-of-order frames are fine because state is keyed
by signature and the checkpoint only moves forward. Raydium and Meteora stay
out of the live path in this stage.

## Provider and budget control (Phase B) — `budget.py`

Every RPC request, HTTP attempt, retry, WebSocket message and byte, and
reconnect counts against a hard cap; reaching one stops the run fail-closed
(`BUDGET_EXHAUSTED:<code>`). Counters persist per budget key
(`solana_budget_ledger`): a restart continues from them, an exhausted key stays
exhausted, and limits cannot be changed under an existing key. The `live`
command always uses the key `RH_SOLANA_LIVE_OBSERVATION_01` (it cannot be
chosen, so a fresh key cannot reset the caps), and a run holds the key's lease
while it heartbeats: a second observer on the same key is refused. RPC
admission to the rolling minute is serialised, each HTTP exchange has a total
timeout, and the run duration is enforced by its own deadline task, independent
of any request or pass in flight (then a bounded drain, a bounded final pass,
and exit). No provider is ever switched automatically.

| Limit | Default |
| --- | --- |
| RPC requests / HTTP attempts / retries | 300 / 400 / 40 |
| RPC per rolling minute (throttle) | 30 |
| Concurrent RPC requests | 2 |
| WebSocket messages / bytes | 400 000 / 1.5 GB |
| WebSocket messages per minute (hard stop) | 30 000 |
| Reconnects | 10 |
| Backoff | 0.5 s doubling, max 30 s; `Retry-After` honoured up to 60 s, longer → stop |
| Backfill: signatures listed / transactions fetched | 200 / 50 |
| Enrichment `getTransaction` | 50 |
| Duration | 1 800 s (the `live` command refuses more) |

## Persistence (Phase C) — `persistence.py`

Schema `solana_discovery`, versioned in `solana_schema_version` with sequential
migrations (v1 creates every table: launches, events, trades, scores, outcome
windows, checkpoints, budget ledger, observer runs, signature finality).
`migrate` refuses a database newer than the code. No Robinhood/Alembic table is
touched; no existing database is migrated.

## 5D score (Phase D)

GAP, LIQUIDITY, SPEED, WHALES and PULSE are stored and shown one by one, each
with band, reason and inputs, plus total, completeness (coverage), freshness
(seconds since the latest evidence), evidence quality (`HIGH`/`MEDIUM`/`LOW`
with reasons) and the UNKNOWN reason of every unscored dimension. A snapshot
is written only when something changed, so the history shows the score's
evolution. Missing inputs stay UNKNOWN: nothing is filled in.

## Outcome tracking (Phase F) — `src/solana/outcomes.py`

Windows 5 min, 15 min, 30 min, 1 h, 6 h, 24 h, 72 h after first detection, for
**every** launch. Statuses: `PENDING`, `MEASURED` (reference/end price, change,
max rise, max drawdown, liquidity, trades, buys/sells, traders, score start →
end), `NO_ACTIVITY` (fully observed, never traded — kept, not hidden),
`NO_REFERENCE`, `CURVE_CLOSED` (curve completed/migrated: the end price is
UNKNOWN, not the last curve price), `INCOMPLETE_OBSERVATION` (no observer run
covered the window). A price change is an observed curve price change, **not a
realisable trading result** (fees, slippage, own price impact, latency, exit
liquidity excluded).

## Cockpit (Phase E)

- Backend: `src/solana/api.py`, a separate FastAPI app with three GET routes
  (`/api/solana/status`, `/api/solana/launches`, `/api/solana/launches/{id}`),
  no docs/OpenAPI, read-only transactions.
- Frontend: `/solana` page (`components/solana/*`), proxied by
  `app/api/solana/[...path]/route.ts` (GET only, path allowlist, validated
  query values, `SOLANA_API_BASE_URL`, default `http://127.0.0.1:8100`).
- Shows per token: symbol, mint, discovery time, age, platform, phase,
  liquidity, price (raw ratio; per-token SOL price only with evidenced
  decimals), FDV (price × total supply, SOL, no USD), total score, five band
  chips, a 5D radar (UNKNOWN axes dashed, never drawn as zero), evidence
  quality, UNKNOWN fields, safety `NOT_ASSESSED`, score history, outcomes,
  recent trades. Sorted by age or score; filtered by phase and data quality;
  auto-refresh every 5 s (can be paused).
- Status: WebSocket state, heartbeat, RPC/HTTP/WS/reconnect usage against
  limits, rate limits, retries, provider errors, tokens per minute/hour,
  detection latency median and P90.
- The banner always names the data: `FIXTURE` (purple), `LIVE OBSERVE`
  (green, only with a subscribed socket and a heartbeat younger than 20 s),
  otherwise `DISCONNECTED` (red) — including when the API itself fails.
- No trade, buy, sell, approve or sign control exists (`tests/solana-cockpit.test.tsx`).

## Operational runbook for `RH_SOLANA_LIVE_OBSERVATION_01` (Phase G)

> **Consumed.** LIVE01 ran under this approval and exhausted its budget key
> (`BUDGET_EXHAUSTED:WS_MESSAGE_RATE_EXCEEDED`). Since the cost-optimisation
> stage the `live` command refuses `RH_SOLANA_LIVE_OBSERVATION_01` on any
> database; see `docs/solana-discovery-cost-optimization.md` for the
> `RH_SOLANA_LIVE_OBSERVATION_02` runbook.

### Provider recommendation

**Helius, Free plan** (checked against official docs, 2026-12): 1 M credits per
month, 10 RPS, standard WebSocket `logsSubscribe` on all plans, 5 concurrent
WebSocket connections. Billing: standard RPC 1 credit per call; WebSocket
2 credits per 0.1 MB received (≈ 20 credits/MB) plus 1 credit per connection
open. The socket closes after 10 min of inactivity (the client pings every
20 s). Fallbacks, not switched automatically: Chainstack Developer (3 M request
units, 1 RU per WS message), the public mainnet endpoint (rate-limited, "not
intended for production"). Alchemy (contradictory WS pricing in its docs) and
QuickNode (trial only) are not recommended for the first test.

To verify at sign-up before the run: that the Free plan's WebSocket meter is as
documented above, and the current credit balance.

### Cost and volume

| | Value |
| --- | --- |
| Expected cost | **$0** (Free plan; no payment method needed) |
| pump.fun launches (unofficial, Aug 2026) | ≈ 26/min ≈ 780 per 30 min |
| WebSocket volume (trade logs; unverified) | 10–200 msg/s × ≈ 2 KB ≈ 36–720 MB per 30 min ≈ 720–14 400 credits |
| RPC | ≤ 300 requests ≈ 300 credits |
| Hard credit ceiling of one run | 1.5 GB × 20 + 300 + 11 ≈ **30 300 credits ≈ 3 % of the monthly free credits** |
| Hard request limit | 300 RPC requests, 400 HTTP attempts, 400 000 WS messages, 1.5 GB |
| Duration | 30 min (1 800 s, hard) |

If the stream is larger than planned, the run stops at the cap
(`WS_BYTES_EXHAUSTED`/`WS_MESSAGE_RATE_EXCEEDED`); it does not continue on a
paid tier.

### Database (isolated)

Use a dedicated database on a dedicated, Unix-socket-only PostgreSQL cluster —
never the trading runtime's database. Example, after approval:

```sh
initdb -D <dir>/pgdata -U solana_observer --auth=trust
pg_ctl -D <dir>/pgdata -o "-p 55433 -k <dir>/pgsock -c listen_addresses=''" start
createdb -h <dir>/pgsock -p 55433 -U solana_observer solana_discovery_live
export SOLANA_DISCOVERY_DATABASE_URL='postgresql+asyncpg://solana_observer@/solana_discovery_live?host=<dir>/pgsock&port=55433'
cd backend && uv run python -m src.solana.live.run migrate
```

Isolation proof: `migrate` and every other command fail unless the database
name contains `solana` and `public.alembic_version` does not exist; `\dn` shows
only `solana_discovery`.

### Start, observe, stop

```sh
# terminal 1 — read-only API on loopback
cd backend && uv run uvicorn src.solana.api:app --host 127.0.0.1 --port 8100
# terminal 2 — cockpit on loopback (after npm ci && npm run build)
cd frontend && npm run start            # http://127.0.0.1:3000/solana
# terminal 3 — the observer (only with the approval and the operator's key)
cd backend
export SOLANA_LIVE_OBSERVATION_APPROVAL=RH_SOLANA_LIVE_OBSERVATION_01
export SOLANA_RPC_HTTP_URL='https://mainnet.helius-rpc.com/?api-key=<KEY>'
export SOLANA_RPC_WS_URL='wss://mainnet.helius-rpc.com/?api-key=<KEY>'
uv run python -m src.solana.live.run live --duration 1800
```

Stop early with `uv run python -m src.solana.live.run stop` (a stop file in a
per-user directory with mode 0700 under the temp directory),
Ctrl-C or SIGTERM; the observer drains, writes a final heartbeat, checkpoint
and budget, and exits. The key never leaves the environment: only scheme and
host are stored and printed. Before starting, check that ports 3000 and 8100
are free (`lsof -nP -iTCP:3000 -iTCP:8100 -sTCP:LISTEN`); nothing else is
stopped or changed.

### Result check

1. `uv run python -m src.solana.live.run status` — stop reason
   `DURATION_REACHED`, budget below every limit, provider errors listed.
2. Cockpit: banner `LIVE OBSERVE` during the run, `DISCONNECTED` after;
   tokens per minute plausible against ≈ 26/min; latency median/P90.
3. SQL in the observation database: launches, events by kind, finality counts
   (`DROPPED` share), outcome windows by status (5/15/30 min measured or
   `INCOMPLETE_OBSERVATION` at the end of the run).
4. Compare the Helius dashboard's credit use with the expected 720–14 400.

### Go / no-go

**NO-GO until** the budget approval for `RH_SOLANA_LIVE_OBSERVATION_01` is
given and the operator has created the Helius key. Technically ready: the
fixture run exercises the same transport, budget, persistence, scoring,
outcome and cockpit code end to end.

## Fixture smoke run (local, no network)

```sh
export SOLANA_DISCOVERY_DATABASE_URL='postgresql+asyncpg://…/solana_discovery_fixture?host=…'
uv run python -m src.solana.live.run migrate
uv run python -m src.solana.live.run fixture --duration 480 --speed 4
```

The labelled synthetic stream (`src/solana/live/fixture.py`) includes a socket
drop and refused reconnects, a 429 with `Retry-After`, a duplicate frame, a
malformed frame, two failed transactions, a migrated curve, an untraded launch
and a signature that never finalizes.

## Observer tests run in simulated time

The observer tests used to run on a `ScaledClock`: real time sped up 60×, so
a 60-s run lasted one real second. How much of the synthetic stream a run
processed before its deadline therefore depended on the machine.
`test_a_restart_resumes_budget_and_checkpoint_and_records_no_duplicates`
failed once in CI (SQLite job, run 48537404617, `assert 4 == 0` on
`launches_new`). A stall during the first run had cut it short, and the
faster second run then ingested four creations as new. The production code
was right: the test asserted on a race.

The tests now use `SimulatedClock` (`tests/solana/live_support.py`):

- Virtual time moves only when nothing can run. Every task must wait on the
  clock or an event, and no database session may be open. The subscriber's
  0.5 s real poll is the only real timer left. It can at most swap two
  wake-ups due at the same virtual moment. No assertion depends on that
  order.
- Time then jumps to the earliest sleeper and wakes that one alone.
- A run processes the same frames before its deadline on any machine.
- `park_at(t)` stops time at `t` with no transaction open, so a test can
  "kill" a run between two steps.

Evidence:

- Holding the database 30 ms per statement during the first run only fails
  the old test on both backends: `3 == 0` on SQLite, `2 == 0` on PostgreSQL.
  The new test passes under the same disturbance.
- Twenty loaded repetitions (16 busy CPU processes, background priority,
  PostgreSQL and SQLite) passed with no failure.

The restart test now also checks:

- the first run's counters for frames, connection attempts, reconnects,
  RPC requests and 429s are carried on, and the second run adds exactly its
  own;
- the stored ledger equals the in-memory one;
- no launch, event or trade is stored twice;
- the checkpoint never moves back to the replayed slots;
- both runs record `DURATION_REACHED`.

A loaded rerun of the new tests found two further defects. Both are fixed
and covered by tests that fail without the fix:

- **Product: an orphaned timer.** `_pause()` in `observer.py` and
  `combined.py` cancelled its helper sleep only when it returned normally.
  The run cancels its deadline task at the end. If the deadline was still
  inside `_pause` at that moment, for example after a budget stop, its sleep
  outlived the run. With `asyncio.sleep` that leaves a pending task until the
  process exits. Both now cancel in a `finally`
  (`test_a_cancelled_pause_leaves_no_timer_behind`).
- **Test clock: two clocks waited for each other.** Each clock treated the
  other clock's advance step on the ready queue as pending work, so neither
  moved. A clock now ignores clock steps when it checks for runnable work
  (`test_simulated_clock.py`).

`tests/solana/test_observer_restart.py` covers the cost-optimised observer
that `discovery-live` runs:

- **Clean restart.** A restart under the same approval key counts on: every
  Helius request is in the run ledger exactly once, sent or charged-not-sent.
- **Crash.** A run killed mid-way keeps its lease, so a second process is
  refused before it connects or sends. Once the heartbeat is stale, the next
  run resumes the same budget, and only launches after the crash are new.
- **Exhausted budget.** An exhausted run budget refuses the restart before
  anything is sent.

## Known test flake (Stage 01, not masked)

`backend/tests/runner/test_exit_phase.py::test_a_run_that_runs_out_of_time_keeps_what_it_already_counted`
(Robinhood PAPER exit runner, not Solana code) runs against a real 4 s
wall-clock `Deadline` with 1 s delayed reads and 2.5 s attempts. On a loaded
machine the number of attempts that fit before the deadline varies, and the
test has failed intermittently. It is left unchanged: the deadline behaviour
it checks is real, and loosening its bounds would hide a regression. A
deterministic clock for the runner deadline would be the proper fix (separate
issue).

A second timing-sensitive test was seen failing once during Stage 02 while two
full suites ran in parallel on one machine:
`backend/tests/ops/test_jobs_linux.py::test_a_stop_during_the_preflight_never_starts_the_entry_run`
(the stand-in preflight sends `SIGINT` to its parent and sleeps 0.2 s; under
load the job script finished before the signal was handled, exit 0 instead of
130). The ops scripts are untouched by this stage; the test passed 10/10 in
isolation and in `tests/ops` (343 passed). It is left unchanged as well.
