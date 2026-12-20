# Paper Trading in the cockpit

Order: RH-PAPER-TRADING-COCKPIT-01. Route: `/solana/paper-trading` (main
navigation entry "Paper Trading").

## What it shows

One stream paper pilot at a time (`stream-paper-pilot-NN`), newest first in the
pilot history; books of different pilots are never added up.

- **Strategy books**, separate: `AGENTS`, `FLOW_MOMENTUM`,
  `FIRST_SECURE_INSTANT`. Start capital, portfolio value where provable,
  realized and unrealized result, net after all costs, closed and unresolved
  trades, hit rate, maximum drawdown, costs.
- **Equity curve**: realized capital per book (start, then each evidenced exit
  after all costs). No price is assumed between two recorded points; a position
  without a proven exit has no value and the line says so.
- **Positions and trade history**: token, book, status, entry and exit (fill
  times, curve mid prices), size, holding time, gross and net result, costs
  (curve fees and impact; haircut, network fees and rent split only when they
  add up to the recorded total), entry and exit reason, agents at entry,
  security and SENTINEL state. A position without a proven exit is shown
  unresolved: no sale, no result and no value are made up.
- **Strategy comparison** with an explicit small-sample note.
- **Bot status and activity**: runner phase (completed, running, stale, failed,
  prepared), approval state, start, duration, last data change, candidates,
  screened curves, followed tokens, candidate liquidity and inflow, rejection
  reasons, security checks, agent decisions, resources against their limits.
- **Why no trade** for runs without an entry (PILOT01, PILOT02).
- **Data source and checks**: study version, replay check, the books read again
  and compared with the study, the files read.

## Data and boundaries

- Read-only API on the Solana cockpit API: `GET /api/solana/paper-trading` and
  `GET /api/solana/paper-trading/{stream-paper-pilot-NN}`
  (`backend/src/solana/papertrading.py`). No database, no provider call, no
  file written, no route that starts, approves or executes anything.
- Source: the pilots' own run directories under
  `SOLANA_PAPER_PILOT_ROOT` (default `~/.local/share/rh-solana-intelligence`):
  `plan.json`, `plan.out`, `issue.json`, `run.out`, `result.json`,
  `exit-code`, `watchdog.out`, `replay.json`, `eval.out`,
  `eval/studies/stream-paper-*.json`; of `identity.json` only the deadlines.
- The study keeps only the AGENTS book whole. The single positions of the two
  other books are read again from the recorded `result.json` with the same
  offline code (`streampaper.books`) and shown only when every recorded total
  of every book matches the study exactly (`MATCH`); otherwise they are
  withheld and the page says why.
- A running pilot is recognised from its identity and watchdog journal (no
  exit code yet, watchdog kill deadline not passed); its runtime progress comes
  from the recorded deadlines. Past its deadline without a recorded end, a run
  is shown as stale.
- `trade_release` stays `NOT_GRANTED`; every figure is
  `HYPOTHETICAL_NOT_EXECUTABLE`.

## Live interim state (RH-LIVE-PAPER-TRADING-01)

A pilot started by code with the live journal writes, beside its result, a
local interim state every 5 s: `live/journal.jsonl` (the feed rows it took in,
append-only) and `live/progress.json` (row count, journal length, its own time,
the runner's counters). It costs no provider request; a write problem never
reaches the run.

- The cockpit plays the rows back through the same feed code, cut at the
  state's own time, and evaluates the books with the existing strategy and cost
  rules (`streampaper.study_and_books`). Only evidence up to that instant is
  used: no later trade, no estimated price, no fill that did not happen.
- The figures are marked provisional (`recompute.status = LIVE`). A position
  on a curve still followed is **open, exit pending**
  (`EXIT_PENDING_RUN_ONGOING`) and the book's portfolio value is not provable;
  a position whose curve was released without a proven exit is unresolved.
  Neither is ever a zero.
- Only after the run: replay check, study, comparison of the books with the
  study. The final evaluation reads `result.json` as before and is unchanged.
- The page re-reads a running pilot every 5 s. An interim state older than
  `max(30 s, 6 × interval)` is shown as stale; an unreadable or inconsistent
  journal (`JOURNAL_ROWS_DIFFER`, `JOURNAL_SHORTER_THAN_PROGRESS`, …) is named
  and nothing is shown in its place.
- Offline playback of a recorded run, step by step, for the cockpit without a
  live run (never into the pilots' own root):

      uv run python -m src.solana.live.livereplay \
        --result ~/.local/share/rh-solana-intelligence/stream-paper-pilot-03/result.json \
        --into /tmp/replay-root/stream-paper-pilot-03 --step-seconds 60 --pace-seconds 5

## Operational main dashboard (RH-OPERATIONAL-DASHBOARD-01)

The main dashboard (`/`) is the operational overview of one paper pilot
(`?pilot=stream-paper-pilot-NN`, default: the running one, else the newest).
All its figures come from the same read-only API; there is no demo data left.

- KPI row: runner status, AGENTS portfolio and net after costs (and FLOW / FSI
  net beside it, never added up), trades per book, hit rate, market
  observation, paper mode, reserved credits against the per-run limit.
- Equity per book, recent paper buys and sells, open and unresolved
  positions, market observation (pool, screened curves, refusals, liquidity of
  the followed curves), resources against the run's hard limits.
- All ten roles: task, state in the pilot, decision instants, newest evidenced
  finding, most frequent verdict, evidence (and what was missing), how often
  the role blocked a virtual entry (`backend/src/solana/operations.py`). Cards
  link to `/agents#name` and to the pilot's paper-trading view; the offline
  registry findings stay below.
- Agent network: the architecture unchanged, each role's decision count in the
  pilot. The flows are highlighted only while a pilot runs and its interim
  state is fresh. The ten roles are steps of one evaluation per decision
  instant, not ten processes.
- Activity feed, newest first: token discovered, candidates screened, security
  confirmed / rejected, curve followed, setup detected, trigger, agent verdict,
  virtual buy, virtual sell, run ended. Labelled "recorded" for a finished
  pilot and "LIVE · provisional" for a running one.


## Continuous paper series (RH-CONTINUOUS-PAPER-TRADING-01)

The main dashboard shows the continuous paper series above the KPI row: controller
state, next window, remaining budget and the books summed over evidenced windows
(`GET /api/solana/paper-series`). Each window is an ordinary `stream-paper-pilot-NN`
directory. See `docs/paper-series.md`.
