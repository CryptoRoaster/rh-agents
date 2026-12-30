# Local backup of the intelligence databases

An automatic, local, free backup whose restore is proven in an isolated server.
Implemented and tested; **not installed**. Installing the agent, and the first backup
of the live databases, each need the operator's approval.

| | |
| --- | --- |
| Code | `backend/src/solana/backup/` |
| CLI | `python -m src.solana.backup`, or `ops/intelligence-backup/run.sh <config> <command>` |
| Agent | `com.rh-agents.intelligence-backup`, daily at 04:40 local time |
| Configuration | `ops/intelligence-backup/backup.toml.example`, to be copied |
| Proposed target | `~/.local/share/rh-intelligence-backup` (the status API reads `SOLANA_BACKUP_DIR`) |

**It never deletes a backup.** There is no rotation and no pruning. A failed run stays
as `<id>.incomplete` and never counts as a backup. `retention` only computes a preview.

## What is saved

Physical databases, each dumped once, and the logical modules in them:

| Data set | Database or files | Modules | How often |
| --- | --- | --- | --- |
| `wallet-memory` | `solana_wallet_intel_wglive01`, 521 MB (55438) | Wallet Memory, Wallet Intelligence, Strategy Research, Exit Comparison, forward validations, Market Intelligence | 24 h |
| `signal-store` | `solana_signal_intel_wglive01`, 53 MB (55438) | signals, decisions, hypotheses D and E, verdicts, checkpoints | 24 h |
| `provider-budget` | `solana_budget_wglive01`, 14 MB (55438) | budget ledger, approvals | 24 h |
| `operating-state` | journals, status, monitor state, service env files | wallet operation, monitor | 24 h |
| `configuration` | `pg_hba.conf`, `pg_ident.conf`, `postgresql*.conf`, start scripts, launchd definitions | what no checkout can reproduce | 24 h |
| `paper-runs` | finished paper series, pilots and probes | Paper Trading | once |
| `agent-evidence` | evidence, runs and studies of the agents and the local model, 5.1 GB | Agent Intelligence | once |
| `observer-*` | 8 finished observer databases, 8 to 51 MB each (55433) | Discovery | once |

"Once" means that later backups refer to the one that holds it. `run --only <key>`
saves such a set again.

Not saved: the servers' data directories (a copy of a running one is not consistent),
everything git holds, model files, logs, and the older manual dumps in
`rh-solana-intelligence/backups` and `rh-solana-runtime/backups`, which stay as they are.

**Secrets stay out.** A file whose name or content looks like a key, token, password,
seed phrase or URL with credentials is left out and named in the manifest as
`SKIPPED_SECRET`. The check fails closed: names such as `3000_solana_token.png` are
left out too (5 rendered pages of `agent-evidence` at the time of writing).

## How a run works

1. The target is checked: absolute, mode 700, outside every git worktree and every
   source, not on a network file system unless `allow_network = true`.
2. An exclusive `flock` keeps out a second run and a restore check. The kernel frees
   it if the process dies.
3. Space: free space minus the uncompressed size of what is due must stay above the
   reserve (the larger of 40 GiB and 5 %). Otherwise the state is
   `SUSPENDED_LOW_SPACE` and only the status is written. The same limit is checked
   every second during the run.
4. Per database: one `REPEATABLE READ READ ONLY` transaction exports its snapshot,
   counts every table, and hashes the content of critical tables and of all tables up
   to 32 MiB. `pg_dump -Fc` reads the same snapshot, with low CPU and disk priority, a
   lock timeout and a time limit. Only `ACCESS SHARE` locks are held.
5. `pg_restore --list` must name exactly the counted tables. Files are hashed and
   synced, the manifest is written last, and the directory is renamed from
   `<id>.incomplete` to `<id>`.

If one data set fails, the whole run fails. What it had finished stays in the
incomplete directory, and `failure.json` names it.

### The manifest

Format version, times (UTC), commit, Python, tool and server versions; per data set the
database's identity, schema versions, bytes, SHA-256, rows per table, digests, snapshot
time, modules and dependencies; the consistency limits and the redundancy statement.
`restore-checks.jsonl` records restore checks, because a manifest is never changed.

## Limits

- **No physical redundancy.** Every internal volume is on one physical disk. The backup
  helps against mistakes, a bad migration or a damaged database. It does not help
  against loss of the disk or the machine. The manifest, the status and the dashboard
  say so. An external disk as `target` would change that. The SMB share was not
  verified and has 8 GB free, so it is not used.
- **No common moment across databases.** Each has its own snapshot, seconds apart. The
  signal store refers to the wallet memory: after a restore, signals may exist whose
  newest source rows are missing, or the reverse. The signal service resumes from its
  own checkpoints; that was not tested on a restored pair.
- The last line of a growing journal may be incomplete.
- Roles and rights are not in a dump. The access rules are in `configuration`.
- Tables above 32 MiB are compared by exact row count and through their constraints,
  not by content. Raise `digest_mib` to change that.
- While a dump runs, its snapshot keeps `VACUUM` from removing newer dead rows.
- launchd starts a run missed during sleep after waking. A run missed while the machine
  was off is lost; the status shows it as overdue after 30 hours.
- Backups are not encrypted. They are as private as the databases (mode 600).

## Space

Measured on copies of the real databases: 356 MB and 43 MB become 65.5 MB and 4.1 MB.

The manual dumps of the wallet memory grew from 22.1 MB (27 December, 16:50) to 59.5 MB
(29 December, 10:46): about 21 MB more each day. If that continues, daily backups need:

| After | Together |
| --- | --- |
| 30 days | about 11 GB |
| 65 days | about 47 GiB, the space that is free above the reserve today |

This assumes that nothing else fills the disk. The growth of the databases themselves is
not included. The first run needs more, because it also saves the finished sets: up to
about 6 GB is checked, and much less is written (JSON samples shrank to 5 and 12 %).
`status` recomputes the forecast from the real backups.

## Commands

`C=~/.local/share/rh-solana-intelligence/backup.toml`, `B=ops/intelligence-backup/run.sh`:

| Command | Effect | Exit |
| --- | --- | --- |
| `$B $C check` | tools, access, place and space; creates nothing | 0 ready, 1 not |
| `$B $C run [--only KEY]` | one backup of what is due | 0 done, 1 failed, 2 refused, 3 low space, 4 locked |
| `$B $C verify ID` | recomputes all checksums | 0 valid, 1 damaged |
| `$B $C restore-check ID --into DIR` | complete restore into a new server | 0 passed, 1 failed |
| `$B $C status` | what the dashboard shows | 0 good, 1 overdue, failed, suspended or none |
| `$B $C retention` | preview of 7 daily, 4 weekly, 6 monthly; deletes nothing | 0 |

`DIR` must be new or empty, and short: a socket path has at most 103 bytes. The command
accepts no database address. It creates a server in `DIR` that listens on no network
address, restores there, compares tables, rows, digests, schema versions, keys and
indexes, asks this code whether it can read the result, and stops the server. `DIR`
stays (about 0.8 GB); remove it by hand. A check once a month, and after each
migration, is sensible; the status reminds after 35 days.

## Restoring for real

Nothing switches over by itself. Each step is the operator's decision.

1. `verify ID`, then `restore-check ID --into DIR`. Stop if either fails.
2. As the server's administrator, create a **new, empty** database beside the old one,
   for example `solana_wallet_intel_restored`, with the owner named in the manifest.
   Never restore into the operating one.
3. `pg_restore --exit-on-error --single-transaction --no-owner --role=<owner> --dbname=<new> <target>/<held_by>/<key>.dump`
   with the PostgreSQL 17 tools.
4. Admit the user to the new name in `pg_hba.conf`, stop the affected services, point
   their env files to it, start them, and compare the dashboards.
5. Keep the old database until the new one is proven.

Files: `tar -xzf <key>.tar.gz -C <empty directory>`, then copy what is needed by hand.
A finished dump in an incomplete directory can be restored the same way; it has no
manifest, so nothing proves it.

## Activation

Each step needs approval. Run them from a clean runtime checkout.

| Step | What it changes on the machine |
| --- | --- |
| 1. `cp ops/intelligence-backup/backup.toml.example $C && chmod 600 $C`, put the account name in place of `OPERATOR`, review it | one new file |
| 2. `$B $C check` | nothing; it opens short read-only connections to 55438 and 55433 |
| 3. `$B $C run`, attended | creates the target; reads all sources once |
| 4. `$B $C verify ID` and `restore-check ID --into /tmp/rh-restore-1` | a throw-away server for less than a minute; the directory stays |
| 5. `ops/intelligence-backup/install.sh install $C --confirm-install` | one new launchd definition, loaded; nothing starts before 04:40 |
| 6. `SOLANA_BACKUP_DIR=<target>` for the dashboard API, which must be restarted | the API's environment |

Before: both servers run, and step 2 reports `ready`. If 55433 is not running, remove
the `observer-*` sets: a set that cannot be read fails every run until it is saved once.
No change of `pg_hba.conf` is expected on 55438, because each user already has access to
its own database; step 2 proves it. The access of `solana_observer` on 55433 was not
checked.

**Rollback:** `install.sh uninstall $C --confirm-uninstall` unloads the agent and moves
its definition to the log directory. Backups, databases and other agents stay
untouched. A run in progress ends as failed. Then unset `SOLANA_BACKUP_DIR`.

## Proof

29 December 2026, on copies of the real databases, on a separate server:

| | |
| --- | --- |
| Backup | 2 databases, 95 tables, 439,944 rows; 69.6 MB in 7.5 s |
| Restore check | passed in 11.5 s; 92 of 95 tables also equal in content; 0.8 GB used |
| Through references | a second backup that refers to the first: passed in 11.1 s |
| One changed bit | `CHECKSUM_DIFFERS`; nothing was restored |
| Reserve out of reach | `SUSPENDED_LOW_SPACE`; no backup directory was created |
| Target or source without permission | refused or failed, with the path named; nothing published |

The copies held no frozen hypotheses and no verdicts. Those, a concurrent writer, a
locked table, a role without rights, a row changed after the restore and a cancelled
restore are covered by `backend/tests/solana/test_backup_postgres.py` with synthetic
rows. That file needs a server over a socket and that server's tools. Where the role may
not create databases, as in CI, it starts a server of its own in a short directory and
removes it afterwards, so no role is given another right. Everything else is in
`test_backup.py`.

Not proven: a run against the live servers, a run started by launchd, the files of the
example configuration, and a real switch to a restored database.
