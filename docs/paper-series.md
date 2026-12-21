# Continuous paper series

Order: RH-CONTINUOUS-PAPER-TRADING-01. Code: `backend/src/solana/live/paperseries.py`
(series record, schedule, budget check, controller), `backend/src/solana/seriesview.py`
(read-only view), dashboard panel `frontend/components/console/series-panel.tsx`.

Paper only. No order, no wallet, no signing; `trade_release` stays `NOT_GRANTED`;
SENTINEL, the security, entry, exit and cost rules of the stream paper pilot are
unchanged (`stream_pilot.PAPER_TERMS`, `limits_document()`).

## What it does

The operator approves a series once. A controller then runs the existing stream paper
runner once per observation window, on its own, until the series ends:

1. waits for the next slot (05:00, 13:00, 21:00 UTC; each slot usable once, within one
   hour of its start);
2. reads the ledger's caps (day, month, running billing period, MONITORING day share;
   all unchanged) and waits with `WAITING_FOR_BUDGET` if fewer than 321 credits are left;
3. reads the time from SNTP (`time.apple.com`). If it gets no answer, it skips the slot.
   If the host clock is off by 1 s or more, it stops with ERROR;
4. runs the steps the single pilots' `launch.zsh` ran, unchanged: `confirm-clock`,
   `stream_pilot plan` (history: the two newest results), `issue`, `activate`, `run`
   with the watchdog, then `stream_pilot replay` and `offline.streampaper`;
5. writes everything into a new `stream-paper-pilot-NN` directory, which the existing
   paper-trading view reads like any pilot.

## Series approval in the ledger

- `paperseries issue` records the series (scope `STREAM_PAPER_SERIES`, state ISSUED).
  It is bound to one commit, the runner's rules, limits and paper terms, and at most
  7 days, 3 windows a day and 21 windows. The series record itself reserves nothing:
  it has zero caps and no provider method.
- Each window is its own one-time approval `<series>_W<NNN>`. Its caps are those of a
  single pilot: 1800 s, 321 reserved credits, 12 HTTP reads, 10 MB, 10 000 messages,
  one curve. A window is issued only as the series' next number, one at a time.
- A consumed, locked or abandoned window id is never issued again, by the series
  check or by the ledger's primary key.
- `paperseries revoke` sets the series to REVOKED. The controller then stops; a
  running window is stopped through its STOP file.
- The code opens only `RH_SOLANA_STREAM_PAPER_SERIES_01` (`OPEN_SERIES`).

## States (dashboard)

| State | Meaning |
|---|---|
| `RUNNING` | a window runs; its figures are provisional and not in the cumulative books |
| `WAITING_FOR_NEXT_WINDOW` | between slots |
| `WAITING_FOR_BUDGET` | a ledger cap leaves less than 321 credits; next check at the next slot after the cap resets |
| `STOPPED` | kill switch, series revoked, expired or complete |
| `ERROR` | anything unexpected; also a controller silent for more than 180 s |

The controller never restarts by itself. A start after ERROR, or after a window that
never ended, needs `--acknowledge-error`; a window left open is then locked.

## Across windows

`GET /api/solana/paper-series` counts only evidenced windows: COMPLETED and evaluated.
A book counts only when its positions are shown and add up to its own total.

- Each run is counted once, by run id, and each position once.
- Unresolved positions are counted but never valued. No exit is made up at a window
  boundary.
- Drawdown is measured over the realized results in exit order.
- A running window is shown apart.

## Operation

```bash
# once, by the operator (code at the approved commit, ledger env sourced)
uv run python -m src.solana.live.paperseries issue --series-id RH_SOLANA_STREAM_PAPER_SERIES_01 \
  --confirm-series-id RH_SOLANA_STREAM_PAPER_SERIES_01 --days 7 --operator <name>
# start detached (independent of the shell / Claude session), one controller per series
ops/paper-series/start.sh RH_SOLANA_STREAM_PAPER_SERIES_01 <pilot.env>
# kill switch                     # revoke (permanent)
ops/paper-series/stop.sh <id>     uv run python -m src.solana.live.paperseries revoke ...
```

A second controller for the same series is refused (`flock` on `controller.lock`). The
runner's own exclusivity check still refuses a parallel provider user.

After a host reboot nothing starts by itself: not PostgreSQL, not the controller. The
operator starts them again.

## Event-driven operation (RH-EVENT-DRIVEN-PAPER-TRADING-01)

The operator rejected the fixed slots. `RH_SOLANA_STREAM_PAPER_SERIES_02` is an
event-driven operation (`src/solana/live/paperevent.py`) that replaces the slot series
once that series is revoked. It reuses the runner, the window approvals, the watchdog,
the replay and the evaluation unchanged.

- **Free discovery, around the clock** (`src/solana/live/eventwatch.py`).
  - Runs between segments as its own process.
  - Uses one PumpPortal connection with `subscribeNewToken` only: no key, 0 credits.
  - Daily limits from the repository's adopted PumpPortal bounds: 250 000 messages,
    500 MB and 200 reconnects per UTC day, at least 30 s between reconnects. When a limit
    is reached, discovery pauses until the next UTC day.
  - Every new curve is written with PumpPortal's stated `vSolInBondingCurve`
    (`PROVIDER_STATED`). Nothing is screened from it.
- **Trigger, no clock.** A segment starts when a curve detected in the last 10 minutes has
  a provider-implied real SOL of at least 1 SOL (`pilotfeed.MIN_LIQUIDITY_LAMPORTS`).
  This is the same liquid-first order the runner's selection already uses. The segment's
  plan carries those candidates first (`stream_pilot plan --candidates`). The runner
  screens each of them and selects by its unchanged rules, security first.
- **One segment** is one run of the existing runner: 1800 s and 321 reserved credits,
  every cap unchanged, under its own one-time window `<series>_W<NNN>`.
- **Free discovery and a segment never run at once.** The watcher process is ended and
  its exit awaited before a segment opens its own connections. A second controller of
  any series is refused (`OTHER_CONTROLLER_RUNNING`).
- **Budget.** The ledger's caps are read before every segment and are unchanged.
  - A discovery segment needs one more segment's credits in reserve, so that an open
    position can always be watched.
  - Discovery segments are spread over the rest of the UTC day (`PACING_V1`: the gap is
    the time left in the day divided by the segments the day's caps still pay for).
  - Short of budget, the state is `WAITING_FOR_BUDGET`: no paid call is made and free
    discovery goes on. The operation resumes when the caps allow again.
- **Open paper positions.** A segment's plan always names its `carry`, so its stream end
  is a technical boundary.
  - A follow released by `STREAM_END` triggers no `FOLLOW_END` exit, and a position
    still open at the end is marked `OPEN_AT_SEGMENT_END`. It is not closed and not
    valued.
  - The next segment starts as soon as the budget allows, with no trigger needed. It
    follows that curve first (origin `CARRY`, never judged for an entry). Its evaluation
    continues the position on the states it proves, under the same exit rules
    (take-profit, stop-loss, invalidation, max hold, follow end).
  - If a gap made an exit due, the position exits at the first proven state after the
    gap, never at an invented one.
- **Across segments** a position counts once: by book, mint and entry fill, in the newest
  window that shows it.
- **Bounds of the approval.** The approval is limited in time (at most 7 days) and money:
  a credit ceiling of at most 963 credits per day of the approval, the slot series'
  equivalent, less what the superseded series already reserved. The ceiling counts each
  segment's reserved credits, an upper bound of what was paid. When it is reached, the
  operation stops.
- **Dashboard states:** `DISCOVERY`, `SCANNING`, `FOLLOWING` (from the running segment's
  live follows), `PAPER_POSITION_OPEN`, `WAITING_FOR_BUDGET`, `STOPPED` and `ERROR`. No
  next trading time is shown.

```bash
# the switch, after approval: stop and revoke the slot series, then
uv run python -m src.solana.live.paperseries revoke --series-id RH_SOLANA_STREAM_PAPER_SERIES_01 \
  --confirm-series-id RH_SOLANA_STREAM_PAPER_SERIES_01 --operator paper-series
uv run python -m src.solana.live.paperseries issue --series-id RH_SOLANA_STREAM_PAPER_SERIES_02 \
  --confirm-series-id RH_SOLANA_STREAM_PAPER_SERIES_02 --days 7 --credit-ceiling <N> \
  --supersedes RH_SOLANA_STREAM_PAPER_SERIES_01 --operator paper-series
ops/paper-series/start.sh RH_SOLANA_STREAM_PAPER_SERIES_02 <pilot.env>
```

## Budget optimisation (RH-PAPER-BUDGET-OPTIMIZATION-01)

The first event-driven operation stopped for its budget, not for the market. The
MONITORING share of the Helius day (1000 of 20000) paid for about three segments a
day, one of them held back for open positions. The other consumers' shares
(DISCOVERY 13000, WALLET_INTEL 5000, ATLAS 1000) were last used on 2026-12-16,
2026-12-08 and never.

- **Reallocate, don't raise.** `providerbudget.cli reallocate-shares` names every
  consumer's new day share.
  - The shares are validated as a plan is: none negative, together within the
    unchanged day cap. The day, month and billing caps never change.
  - A share is never set below what its consumer already reserved today.
  - Today's share rows take the new shares at once; a raised share's exhausted row
    reopens.
  - Every change is recorded in `pb_plan_changes` (budget schema 2,
    `providerbudget.cli migrate`) with actor, order and the plan before and after.
- **Segments per day are a term of the approval** (`issue --segments-per-day`,
  1..48, default 8). The credit ceiling is at most days × segments × 321.
- **A succession loses nothing.**
  - An event-driven operation may replace another (`--supersedes`). It never
    outlasts it (`SERIES_OUTLASTS_SUPERSEDED`; issue with `--starts-at` and `--days`
    so that it ends with the replaced one).
  - On its first step it takes over the open positions of the replaced operation's
    `carry.json` (`CARRY_TAKEN_OVER`); the old file is left as it was.
  - The dashboard follows the chain of replaced event-driven operations, so their
    windows and books stay in one view.
- **Pilot numbers** run to 999 (`stream-paper-pilot-100` on), ordered by number.

```bash
# the switch, after approval (controller of the running operation stopped first)
uv run python -m src.solana.providerbudget.cli migrate
uv run python -m src.solana.providerbudget.cli reallocate-shares --discovery 2000 \
  --wallet-intel 1000 --atlas 1000 --monitoring 16000 --confirm-ledger-id <id> \
  --operator paper-series --order RH-PAPER-BUDGET-OPTIMIZATION-01
uv run python -m src.solana.live.paperseries issue --series-id RH_SOLANA_STREAM_PAPER_SERIES_03 \
  --confirm-series-id RH_SOLANA_STREAM_PAPER_SERIES_03 --starts-at <02's start> --days 6 \
  --segments-per-day 48 --credit-ceiling <N> --supersedes RH_SOLANA_STREAM_PAPER_SERIES_02 \
  --operator paper-series
```

## Recovery (RH-PAPER-OPERATION-RECOVERY-01)

On 2026-12-21 12:46 UTC SERIES_03's controller ended on one lost SNTP answer
(`ClockUnavailable: NO_VALID_ANSWER`). The clock retry existed but never caught
it: `python -m src.solana.live.paperseries` ran the module as `__main__`, a second
copy beside the one `paperevent` imports, so the reader raised another
`ClockUnavailable` class than the one the controller catches. The command now
hands over to the imported module.

- **Temporary faults between segments** (ledger database or network not
  answering, the host clock not answering) no longer end the operation. The
  controller reports `RECOVERING` (`TRANSIENT:<fault>`), waits 30, 60, 120, 240,
  480 s and then runs its full check again: series approval, windows, ceiling,
  every budget cap. More than 5 faults in a row or 24 in a UTC day end it as
  `ERROR RECOVERY_EXHAUSTED:<fault>`. Journal: `RECOVERY`, `RECOVERED`.
- **Never retried**: refusals, inconsistent data and any other fault
  (`ERROR CONTROLLER_FAILED:<fault>`), and any fault while a segment is in hand,
  up to the saving of its carry (`ERROR SEGMENT_FAILED:<fault>`). Kill switch,
  revocation, expiry, the ceiling and the host clock offset stop as before.
- **A regular segment end** goes on by itself: discovery resumes, the next
  liquid candidate (or an open position) starts the next segment under a new
  one-time window approval. A runner's own network fault (`CONNECT_FAILED`,
  `DISCOVERY_FAILED`) ends its segment regularly.
- **Dashboard**: `RECOVERING` with attempt, day count, next check and the fault;
  an `ERROR` names its fault (`failure`). A controller that stopped reporting is
  `ERROR CONTROLLER_NOT_REPORTING`, its log's last fault since its last start is
  named (`crash`), and its discovery is shown as not live (`discovery.live`).
- **Not covered**: the controller process itself dying (power, reboot,
  `kill -9`). Nothing restarts it; a start after such an end passes the start
  check only when no window was left open (else `--acknowledge-error`).
- **Succession for the fixed code.** An approval binds exactly its code
  (`check_series`), so SERIES_03 (bound to `f44dd38`) cannot run the recovered
  controller. `RH_SOLANA_STREAM_PAPER_SERIES_04` is opened in code to succeed it
  under the same terms: same start and end (`--starts-at <03's start> --days 6`),
  48 segments a day, credit ceiling 03's ceiling less what 03 reserved, its open
  positions taken over (`CARRY_TAKEN_OVER`).
