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
  from the recorded deadlines. Counts arrive only with the result at the end of
  the run; nothing is interpolated. Past its deadline without a recorded end, a
  run is shown as stale.
- `trade_release` stays `NOT_GRANTED`; every figure is
  `HYPOTHETICAL_NOT_EXECUTABLE`.
