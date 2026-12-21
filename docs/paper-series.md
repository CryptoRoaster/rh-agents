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
