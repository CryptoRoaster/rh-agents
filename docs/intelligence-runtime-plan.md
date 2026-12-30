# Runtime consolidation plan

Prepared, not carried out. Nothing here may run without an approval for that step.

## What runs (29 December 2026, 19:50 CET)

| Process | Checkout | Writes to |
| --- | --- | --- |
| Wallet operation (controller) and monitor | `solana-runtime-8deb95b` | wallet database, budget |
| Market Intelligence service | `solana-runtime-6f486fa` | `mi_*` in the wallet database |
| Signal Intelligence service | `solana-runtime-230a9c7` | signal database |
| API on 8103 | `solana-runtime-230a9c7` | nothing |
| Web on 3003 | `solana-runtime-6f486fa` | nothing |
| PostgreSQL agent script, API on 8100 and 8120, web on 3000 | `solana-runtime-4765024` | nothing of these stores |

## Why they differ, and what matters

Each part was switched when it changed, so that nothing else had to stop. Between the
three main versions the backend differs little:

- `8deb95b` to `715a20d` (`main`): one line, the exit code of the signal command.
- `6f486fa` lacks the exit repair of `8deb95b` (`KeyError '30'`). It affects the exit
  comparison, which only the controller runs.
- `230a9c7` lacks the two corrections of planned looks. **This is the only difference that
  can change a result.**
- `4765024` is far behind, but serves other pages.

Only the signal service needs an update for its own sake. API and web need one for the
hub. The controller and the market service need none.

## What is shared

- One wallet database: the controller writes `wi_*`, the market service `mi_*`. Each has
  its own lock, the signal service has a third in its own database.
- Budget database: only the controller reserves credits.
- The API imports the rules of all modules. Its digests must equal those of the services.
  They are the same in all versions above and in this branch:
  `si-rules-1:477d4c353b3a`, `si-operation-1:6af9872e2ea9`, `wi-research-1:42f38abfb434`,
  `wi-exit-1:a643a096daed`, `mi-rules-1:b2004e627baf`, hypotheses `si-d1:3ae61e0ffd5f` and
  `si-e1:30a48d7c4b04`.

Activations, freezes and checkpoints lie in the databases, not in a checkout. A new
version continues them. No `freeze`, `enable`, `migrate` or `activate` is part of any step.

## Steps

One runtime directory from the merged commit, prepared beside the others. Old ones stay.

| | Step | Interrupts | Check | Way back |
| --- | --- | --- | --- | --- |
| 0 | Create the checkout, install locked packages, compare all digests, run the read-only status commands from it | nothing | digests equal, status readable | leave it unused |
| 1 | Signal service: stop through its stop file, wait for the lock to be free, start from the new checkout | signal evaluation for under a minute; it resumes from its checkpoints | one writer, heartbeat, same freeze time, signal count not lower, digests | start the old checkout the same way |
| 2 | API on 8103, then web on 3003 | the dashboard for seconds | all six pages, `/operations` names the new version | start the old ones |
| 3 | Market service, at its next own change | market evaluation for one pass | run COMPLETED, 0 failed | old checkout |
| 4 | Controller and monitor, at their next own change, in a budget pause | trades of the open watches, launches for seconds | same series, credits used not lower, no second controller | old checkout |

Steps 3 and 4 bring nothing today. The controller is the collection itself, so it is only
switched together with a change that needs it.

## Conditions that stop a step

- A digest, freeze time or activation differs from the values above.
- The old process still holds its lock: never start a second writer.
- Credits used today are lower after the switch than before.
- The forward sample is smaller after the switch than before.
- The monitor already reports a fault before the step.

## Worth adding later

The market and signal services should store their commit with each heartbeat, as the
controller does. Then `/operations` can show all versions instead of naming two as silent.
