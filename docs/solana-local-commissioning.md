# Solana cockpits on main: local commissioning runbook

The Solana chain (#126–#134) is integrated in `main`. The two local, read-only
cockpits still run from the feature worktrees they were piloted on. This
runbook moves them to one runtime checkout of `main`. Every step was rehearsed
on 2026-12-10 against restored copies of the operational databases in an
isolated PostgreSQL cluster. That rehearsal is described in §7.

Nothing here starts an observer, a wallet pilot or any provider request. The
cockpits only read: every PostgreSQL transaction they open is `READ ONLY`
(`src/solana/api.py`). The switch itself needs the operator's approval.

## 1. Current state and target

| Cockpit | API | Web | Runs from today | Reads |
| --- | --- | --- | --- | --- |
| Discovery | `127.0.0.1:8100` | `127.0.0.1:3000` | `feat/solana-discovery-cost-optimization` (#128) | discovery DB |
| Wallet | `127.0.0.1:8103` | `127.0.0.1:3003` | `fix/solana-wallet-graph-provider-date` (#133) | discovery DB, wallet DB |

Each API is `uvicorn src.solana.api:app --host 127.0.0.1 --port <api>`.
`SOLANA_DISCOVERY_DATABASE_URL` is always set, and `SOLANA_WALLET_DATABASE_URL`
is set for the wallet cockpit. Each web process is
`next start --hostname 127.0.0.1 -p <web>`, with `SOLANA_API_BASE_URL` pointing
at its API (the default is `:8100`).

**Target.** Both cockpits run from one runtime worktree on the `main` commit
that is approved for commissioning, with the same ports, URLs and databases.

## 2. Schema matrix

| Database | Operational version | `main` knows | Readable by `main` | Migration needed |
| --- | --- | --- | --- | --- |
| discovery (`solana_schema_version`) | 2 | 3 | yes (1..3) | optional, additive |
| wallet (`wi_schema_version`) | 3 | 3 | yes | none |
| provider budget (`pb_schema_version`) | 1 | 1 | — (cockpits don't read it) | none |

Discovery version 3 only adds four empty tables:

- `solana_launch_quality`
- `solana_outcome_quality`
- `solana_diagnostic_samples`
- `solana_provider_schema_findings`

No earlier table, column or row changes.

Code compatibility, as measured in the rehearsal:

| Code | Discovery v2 | Discovery v3 |
| --- | --- | --- |
| `main` | reads (`schema_version: 2`) | reads |
| #133 wallet cockpit (`e7485a4`) | reads | reads |
| #128 discovery cockpit (`b47a6d0`) | reads | **refuses to start**: `Schema version 3 is not readable (1..2)` |

That last row decides the order. Switch the code first (phase A); it can be
undone by a restart. Migrate the discovery database only afterwards, and only
when something needs version 3 (phase B). The cockpits do not. The observer
does: `live.run` writes only to a database at the newest version.

## 3. Prerequisites

1. The approved `main` commit has completed `main` CI (`completed` / `success`).
2. No observer, wallet pilot or other writer runs against these databases
   (`ps`, and `lsof` on the PostgreSQL sockets).
3. Both PostgreSQL servers are up. You have the owner role of each database,
   which phase B needs.
4. The commands below set `STATE` to the local state root. They read the
   database URLs from the running processes' environments and never print a
   key.

## 4. Backup (before either phase)

```zsh
B=$(brew --prefix postgresql@17)/bin
DUMP=$STATE/backups/pre-commissioning-$(date -u +%Y%m%dT%H%M%SZ)
umask 077; mkdir -p $DUMP
export PGOPTIONS='-c default_transaction_read_only=on'   # a dump only reads
$B/pg_dump -h <discovery-socket> -p <port> -U <role> -d <discovery-db> -Fc -f $DUMP/discovery.dump
$B/pg_dump -h <wallet-socket>    -p <port> -U <role> -d <wallet-db>    -Fc -f $DUMP/wallet.dump
$B/pg_dump -h <wallet-socket>    -p <port> -U <role> -d <budget-db>    -Fc -f $DUMP/budget.dump
(cd $DUMP && shasum -a 256 *.dump > SHA256SUMS && shasum -a 256 -c SHA256SUMS)
for f in $DUMP/*.dump; do $B/pg_restore --list $f > /dev/null || echo "UNREADABLE $f"; done
```

Also record a per-table digest of every Solana schema, as row count plus md5
of the ordered rows. Use the same query as `digest.sh` in §7, so a later
restore can be proven identical.

## 5. Phase A — switch the code (no database change)

1. **Runtime worktree.** Create a detached checkout of the approved commit and
   build it there. Do not use a feature worktree.

   ```zsh
   git worktree add --detach <runtime-path> <approved-main-sha>
   (cd <runtime-path>/backend && uv sync --locked)
   (cd <runtime-path>/frontend && npm ci && npm run build)
   ```

2. **Wallet cockpit first**, because it already reads all the same versions.
   1. Stop the web process on 3003, then the API on 8103.
   2. Start the API from `<runtime-path>/backend` with the same two URLs.
   3. Start the web process from `<runtime-path>/frontend` with
      `SOLANA_API_BASE_URL=http://127.0.0.1:8103`.
3. **Discovery cockpit.** Repeat for 3000/8100 with the discovery URL only.
4. **Smoke checks.** All of these must return HTTP 200:
   - `GET :8103/api/solana/status`
   - `GET :8103/api/solana/wallets/summary`
   - `GET :8100/api/solana/status`
   - `GET :3003/solana`
   - `GET :3000/solana`

   In addition:
   - `status.schema_version` stays 2, since no migration has happened yet.
   - The wallet summary matches the one taken before the switch.
   - The database digests are unchanged.

**Rollback A.** Stop the new processes. Start the old ones again from their
unchanged feature worktrees, with the same command lines. No database was
touched, so nothing else is needed.

## 6. Phase B — discovery schema v3 (only when needed)

1. Take a fresh backup as in §4 and check its digests.
2. Stop the discovery writers, if any. The cockpits may keep running: `main`
   reads both 2 and 3.
3. From `<runtime-path>/backend`, with only the discovery URL in the
   environment:

   ```zsh
   env -i PATH=/usr/bin:/bin HOME=$HOME SOLANA_DISCOVERY_DATABASE_URL=<owner URL> \
     .venv/bin/python -m src.solana.live.run migrate     # → {"schema_version": 3}
   ```

   Running it again is a no-op that prints the same result.
4. **Restart both APIs (8100, 8103).** An API reads the schema version once,
   when it starts. An API that was already running before the migration keeps
   reporting `schema_version` 2 and leaves the data-quality views off, even
   though the database is at 3. Restart each API with `stop.sh` and
   `cockpit.sh` (§5); the web servers can keep running. Commissioning-A
   needed this step on 2026-12-10: the status reported 2 until both APIs were
   restarted at 22:32:40–43.
5. **Verify.**
   - Version rows are 1, 2 and 3.
   - The four new tables exist and are empty.
   - Every earlier table's digest is unchanged.
   - The smoke checks from §5 pass.
   - `status.schema_version` is 3 on 8100 and on 8103 (after step 4).

**Rollback B.** Only needed if the #128 code must run again, because it
refuses version 3. Nothing is ever downgraded or dropped in place:

1. Restore the backup from step 1 into a new database whose name contains
   `solana`: `createdb` followed by `pg_restore --no-owner --exit-on-error`.
2. Check that its digests equal those recorded before the migration.
3. Point every `SOLANA_DISCOVERY_DATABASE_URL` that the old code uses at that
   database, and restart.

Data written after the migration exists only in the migrated database, which
stays as it is.

## 7. Rehearsal (2026-12-10)

**Isolation**

- A separate PostgreSQL 17.11 cluster on port 55460, listening on a Unix
  socket in a `0700` directory only, with no TCP listener.
- Separate data, dump and log paths.
- Every process ran under `env -i` with only `PATH`, `HOME` and the
  rehearsal URLs. No provider variable, key or RPC URL was present, and no
  outgoing connection existed beyond `127.0.0.1`.
- The test ports were 18100/18101/18103/18110/18111/18113 for APIs and
  13000/13003 for web.
- The operational databases were only read: `pg_dump` with
  `default_transaction_read_only=on`.

**Results**

| Step | Result |
| --- | --- |
| Fresh read-only dumps (discovery, wallet, budget) | SHA-256 recorded; `pg_restore --list` readable |
| Restore into the rehearsal cluster | 50 of 50 tables digest-identical to the operational databases |
| Discovery migrate 2 → 3 with `main` (twice) | `{"schema_version": 3}` both times; 12 earlier tables unchanged; 4 new tables empty |
| Wallet and budget migrate with `main` | already 3 / 1; no table changed |
| Existing backup `pre-live02` (wallet v2), checksums OK → migrate | 2 → 3; only `wi_transport_diagnostics` (empty) and the version row added |
| Budget and approvals after migration | 4 approvals `CONSUMED`; 38 reservations `SETTLED`, 362 credits |
| `main` API on v3, on v2, and with the wallet DB | `status` 200 (`schema_version` 3 / 2); `wallets/summary` 200, field-identical to the operational cockpit |
| `main` web (`next build` + `start`) on 13000/13003 | `/solana` 200; the proxied wallet summary is byte-identical to its API |
| #128 code on migrated v3 | refuses to start (fail closed), as the matrix predicts |
| Rollback B: restore the pre-migration dump, then #128 code | digests equal the operational ones; `status` 200, `schema_version` 2 |
| #133 code on migrated v3 | `status` and `wallets/summary` 200, identical to the operational cockpit |

All rehearsal processes were stopped in order afterwards. The cluster's data,
dumps, digests and logs were kept.

## 8. Readiness

Phase A ran on 2026-12-10 (RH-SOLANA-LOCAL-COMMISSIONING-A). Phase B is ready, but it
is not needed until an observer runs on `main`. Before any future observer or
pilot run, the provider-budget and approval procedures of
`solana-wallet-graph-live-ready.md` still apply unchanged.

## 9. Observer stop, restart and crash recovery

These rules apply to any `discovery-live` observer. Each is covered by a
test (`tests/solana/test_observer_restart.py`, `tests/solana/test_live03_guards.py`).
An approved live run (a `DiscoveryApproval`, LIVE03 onwards) is stricter:
its approval allows **one run**, so the restart rules below apply to
fixture runs and to the code path, never to a live approval (§10).

- **Stop.** `python -m src.solana.live.run stop` or SIGTERM. The run drains
  within `DRAIN_SECONDS`, writes its final heartbeat, budget and stop reason,
  and sends nothing after its window.
- **Live approvals: no restart at all.** Any run recorded under the key in
  its database (stopped, crashed or running) refuses the next start before
  it connects. A run that ended early stays ended; its approval is used.
- **Restart under the same key (fixture runs).** Use the same database. The run budget
  is counted on, not reset, and every Helius request appears once in the
  ledger. Replayed PumpPortal messages are duplicates. Launches during the
  downtime are not recovered: PumpPortal has no replay, and the gap is
  recorded.
- **After a crash.** The dead run keeps the approval's lease until its
  heartbeat is older than `LEASE_SECONDS` (30 s). A restart before then is
  refused before it connects. Wait, then start again. The run row of the
  crashed process stays without `stopped_at`. That is evidence and is never
  edited.
- **Never a fresh database for the same approval.** The day and month
  budgets live per database. A fresh one would open fresh periods.
- **Exhausted budget.** An exhausted PumpPortal run budget refuses the
  restart. An exhausted Helius budget pauses enrichment in a fixture run and
  ends a live run.
- **Sleep.** The window ends on the monotonic clock or on the wall clock,
  whichever comes first. On macOS the monotonic clock stops while the
  machine sleeps; the wall clock then ends the window within one heartbeat
  of waking. Keep the machine awake anyway (`caffeinate -ims`), or the run
  loses the sleeping time.

## 10. LIVE03: one approved run (`RH_SOLANA_LIVE_OBSERVATION_03`)

**Status: consumed.** LIVE03 had its one run on 2026-12-11. The key is in
`CONSUMED_APPROVALS` (`src/solana/live/run.py` and the provider budget ledger),
and `DISCOVERY_APPROVALS` is empty: `discovery-live` refuses every key until a
new order adds its own. The table stays as the record of the run's limits.

The approval is code: `LIVE03` in `src/solana/live/run.py`. It held for
exactly one run, and every limit was enforced before a request was sent:

| Guard | LIVE03 | On reaching it |
|---|---|---|
| Database | `solana_discovery_live02` only: the URL's name (with no parameter but `host` and `port`), the server's `current_database()`, and a stopped LIVE02 run in it | refused before any provider is touched |
| Duration | ≤ 3600 s, monotonic and wall clock | `DURATION_REACHED` |
| Helius run budget | 1500 credits, 1500 requests (every attempt, retries included) | `BUDGET_EXHAUSTED:HELIUS_FREE_RUN_…` |
| Helius day / month | 20 000 / 600 000 credits (no extra permission) | `BUDGET_EXHAUSTED:…` |
| Helius pace | ≤ 5 attempts in any second, ≤ 2 at a time, ≤ 300 a minute | waits (never past the window) |
| Helius credit rate | ≤ 100 reserved credits in any 300 s; each pass plans only what the window admits | a retry that would cross it: `BUDGET_EXHAUSTED:HELIUS_CREDIT_RATE_EXCEEDED` |
| Provider refusals | any HTTP status but 200, 429, 5xx; ten 429s in a row | `PROVIDER_FATAL:<code>` |
| Helius methods | `getMultipleAccounts`, `getSignatureStatuses`, `getTokenLargestAccounts`, `getTransaction` | `UNEXPECTED_METHOD:<name>` |
| PumpPortal | 10 000 messages, 20 MB, 20 reconnects, ≤ 2000 messages a minute, ≥ 5 s between connects | `BUDGET_EXHAUSTED:…` |
| Runs | one, ever: no earlier run under the key in its database, and no marker `~/.local/state/rh-solana-observer/approvals/<key>` on this machine (created with `O_EXCL` before the provider is touched) | refused |

Reservation: each Helius attempt is charged to the day, month and run rows
in one transaction before it is sent, at the higher documented cost
(`getTransaction` 10). A charge that would cross a limit is refused and
nothing is sent. Two tasks cannot spend past a limit together.

Scope: the run reads, scores, measures and assesses only launches it first
detected itself. The LIVE02 rows (launches, open outcome windows, finality,
snapshots, scores) stay as they are; a migration claim about a LIVE02 launch
is stored as a claim only (`migrations_out_of_scope`).

The marker is created just before the provider is touched, after the
database checks. A start that is refused after that point, or that fails,
also uses the approval on this machine. Deleting the marker would reopen it.
That is never done: a new run needs a new approval.

What the guards cannot see: a copy of the database restored on another
machine before LIVE03 ran would pass every check there. The change that moves
the key to `CONSUMED_APPROVALS` closes that gap for good, so it follows the
run at once.

After the run the key moved to `CONSUMED_APPROVALS` in a separate change, as
it would have after a failed or refused run.



## Agent registry API (port 8120)

Since the agent intelligence foundation both web processes also read the agent
registry. It is a separate, database-free process:

```zsh
cd <runtime-path>/backend
AGENT_OFFLINE_EVIDENCE_DIR=<protected run directory> \
  uv run uvicorn src.api.agents_app:app --host 127.0.0.1 --port 8120
```

Start both web processes with `AGENT_API_BASE_URL=http://127.0.0.1:8120` in
addition to `SOLANA_API_BASE_URL`. The process reads only the protected run
directory (mode 0700, outside the repository), opens no database and starts no
agent. Smoke check: `GET :8120/health` and `GET :3000/api/agents` return 200.
The reference run follows the rule "newest data first" (see
`docs/agent-evidence-gaps.md` §10); `AGENT_REFERENCE_RUN=<run id>` pins an
eligible STRICT run instead, and `/agents?run=<id>` shows any verified run.
If it is down, the cockpits show "Agenten-Registry nicht erreichbar" and no
figures; the Solana pages are unaffected. Rollback: stop it; the previous web
processes never read it.
