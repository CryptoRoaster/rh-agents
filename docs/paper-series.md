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
