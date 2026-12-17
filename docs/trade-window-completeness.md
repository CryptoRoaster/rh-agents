# Trade window completeness (RH-TRADE-WINDOW-COMPLETENESS-01)

Status: **PILOT05 prepared, not approved.** `RH_SOLANA_CONTINUOUS_PILOT_05` is
defined in `backend/src/solana/live/run.py` with its selection rule frozen and
its limits digest pinned by a test
(`708ca928f20768b862e198e8a4049ae4677ec4e94e838a17abe93cacb0a11176`). It is
not in `DISCOVERY_APPROVALS`; a separate order opens it. No provider was
called, no run was started, no budget was raised.

Every number below carries its origin:

- **HISTORICAL**: read (read-only) from PILOT04's database
  `solana_continuous_pilot04`, its pilot directory and its replay result
  (`docs/trade-flow-recovery.md`, section 10);
- **SIMULATED**: the real observer in virtual time on the labelled synthetic
  stream (`src/solana/live/load_fixture.py`, `pilot-load-fixture-v2`), no
  provider, and the live analyst replaying each simulated run's final
  snapshot as if live (`liveanalyst.simulate`, 60 s cadence);
- **SYNTHETIC**: unit tests on hand-built bundles and windows.

Nothing simulated is presented as observed, and no trade PILOT04 did not store
is reconstructed.

## 1. Why PILOT04 completed one window in 26 (HISTORICAL)

PILOT04 spent 897 reserved credits of its 2 000 cap. The cap was never the
limit: the **pace** was. `paced-budget-v1` admits at most
`min(cap, 150 + 10 400 / 86 400 × elapsed)` credits, which is 980 after
6 900 s (433.3 credits an hour). At the end 980 were admitted, 897 spent and
83 left as headroom. The ladder refused 70 promotions as `DEEP_PACED` and none
as `DEEP_SLOTS_FULL`: 13 deep follows of 30 possible.

| Where the credits went | Credits |
| --- | ---: |
| Routine (probes, checks, watches, mint and holder reads) | ≈ 270 |
| Depth: 36 `getTransaction` (33 trade windows, 3 wallet) | 360 |
| Depth: 22 `getSignaturesForAddress` (15 trade windows, 7 wallet) | 220 |
| Depth: 27 `getMultipleAccounts`, 20 `getTokenLargestAccounts` | 47 |
| **Total** | **897** |

The 26 trade windows:

| Class | Windows | Why |
| --- | ---: | --- |
| `COMPLETE` | 1 | one signature in the window, read |
| `PARTIAL` | 14 | the page listed up to 599 successful signatures (536 in one window, pages of 1 000 truncated); the budget admitted 1–2 transactions a window (at most 10) |
| `NET_ZERO_NOT_READ` | 11 | curve unchanged since the last trade window: no page asked; two of them overlap (same start, the start never moved) |

Completeness under `market-first-v1` would have meant reading every
successful signature: 536 × 10 credits for one window, more than the run's
whole budget. Selection added to it: a launch was promoted 107–1 495 s after
its detection, and three (ranks 8, 12, 13) only after their follow-up had
ended (`MISSED_DEADLINE` windows). The fixed offsets 600 s and 1 200 s left
every window's horizon minutes behind the decision instant, beyond VECTOR's
120 s, so VECTOR could not have used even a complete one.

**Conclusion:** budget exhaustion did not happen; pacing, sampling a few
signatures of very active curves, late promotion and sparse windows did.

## 2. Focused, contiguous reading (`depth-runner-v5`, `frugal-ladder-v3`)

`depth-runner-v5` (`trade_selection = contiguous-complete-v1`) reads a
followed curve's successful signatures **in chain order, without sampling**:

1. The first window starts 60 s before detection. Its page (`until` = the
   newest signature already listed) is merged into the launch's backlog:
   failed signatures dropped, nothing read or listed twice, stable chain order.
2. The prefix of the backlog that the paced budget admits is read, cut back
   to a slot boundary. That part is one `COMPLETE` window up to the proven
   end: the block second of the first unread signature, or, when everything
   listed was read, the page's bound (request time minus a 10 s confirmation
   margin, or the newest listed block second, whichever is later).
3. What stays listed and unread is a `PARTIAL` window (`BACKLOG`) up to now.
   The next window reads the backlog first, without asking for the page again.
4. The next window is planned when one ends: `window_cadence_seconds` later,
   only one reserved at a time.
5. Net-unchanged curves keep their `NET_ZERO_NOT_READ` window (they may hold
   trades; never `COMPLETE`), now without moving the proven chain.

A launch stops being read for trades (`FOCUS_DROPPED_*`, its slot goes back
to the ladder) when its page is full (earlier signatures unlisted:
`PAGE_TRUNCATED`), when its backlog exceeds `focus_backlog_transactions`
(`BACKLOG`), or when a transaction of its chain cannot be read and decoded
(`CHAIN_HOLE`, `UNSUPPORTED_VERSION`). Every such window is a labelled gap: a
gap is never read as inactivity, and the coverage of that launch stays
partial for every agent from then on.

`frugal-ladder-v3` promotes a watched launch only if at least
`min_follow_remaining_seconds` of its follow-up are ahead (`DEEP_TOO_LATE`
otherwise), and `release` hands a dropped focus's slot back. The ranking is
v2's, on reads made before the decision instant only.

**Selection bias (stated):** a bounded backlog drops the busiest curves
first. What is complete is skewed to moderately active launches. The report
counts every drop by reason; a busy launch dropped is a gap, not a quiet one.

## 3. Freshness (HISTORICAL causes, SIMULATED effect)

PILOT04's 25 trades were received 64 s (p50), 653 s (p90) and 783 s (max)
after their block time. The causes were the late promotions (a catch-up reads
early trades long after), the 600/1 200 s offsets and sampling spread over the
window. Its continuation windows had 2–57 s. The analyst's own latency is a
different quantity: p50 21.2 s, p90 29.4 s, max 31.9 s (snapshot cadence p50
10.1 s, settle 10 s, compute 0.42 s, pickup 0.65 s).

The simulation reports both separately: capture latency (received minus block
time) split into trades before the selection (backfill, old by nature) and
after it, and the **trade data age** (at every 15 s of a follow-up, now minus
the coverage horizon known by then). No freshness rule was loosened: VECTOR's
120 s horizon lag and PULSE's 120 s observation age are unchanged.

A further bound — dropping a focus whose proven chain lags more than
`focus_max_lag_seconds` behind — was simulated at 180, 300 and 600 s and
**rejected**: each drop wasted the credits already spent on that launch and
removed every VECTOR-ready instant (section 7).

## 4. What VECTOR, PULSE and ANCHOR need (rules unchanged)

| Role | Minimal contiguous evidence | Can the focus deliver it? |
| --- | --- | --- |
| VECTOR | flow coverage from detection `COMPLETE` or `NET_FLOW_ONLY`, horizon ≤ 120 s behind the instant; ≥ 1 curve state ≤ 120 s old, path span ≥ 120 s; for a setup ≥ 5 states, rise ≥ 10 %, near the high (0.9), drawdown ≥ −30 %, positive net flow, ≥ 3 buyers, no creator sale, not Mayhem / reserve-adjusted | for one or two moderately active launches a run at most (section 7: one at the low rate, none at the high): a complete window a minute costs ≥ 10 credits (the page) plus 10 a trade, against a pace of 7.2 credits a minute for everything |
| PULSE | a VECTOR analytical setup from an earlier instant, then a trigger on a state ≤ 120 s old | only where VECTOR has a setup; none in the simulation |
| ANCHOR | an executable quote | **no**: there is no quote source; the verdict stays `QUOTE_UNKNOWN`. The analytical constant-product assessment (Standard and Mayhem curves separated; Mayhem's round trip `NOT_MODELLED_RESERVE_ADJUSTMENT`) is never a quote and never executable |

ANCHOR class C is structurally impossible until a quote source exists; that
is outside this order (no new infrastructure).

## 5. Look-ahead

- A v5 window's `known_at` is the instant it was computed, not its proven
  end: the reads that prove it come after the end (a test pins that every
  trade a complete window holds was received by its `known_at`).
- The ladder ranks and promotes on reads made before the instant; a launch
  with too little follow-up left is refused, not ranked by its future.
- The simulation's flow metric only counts windows known by each instant.

## 6. Two small fixes

**Stop label.** PILOT02 and PILOT04 ended `STOPPED`: the pilot loop returned
at the window end before the deadline task set `DURATION_REACHED`. The pilot
and depth loops now set `DURATION_REACHED` when they find the window ended,
and so does the main loop before its generic `STOPPED`; the first reason
still wins (`_stop` keeps it). The stop bounds are unchanged.

**8 745 live and 8 726 post-hoc decisions (PILOT04).** The replay
`liveanalyst.simulate` (15 s cadence, 20 s settle) stops at the last synthetic
snapshot instant minus the settle: 17:51:35Z. Exactly 19 live decisions lie
after it (17:51:37–17:53:54Z), timer decisions the live analyst made while
the run went on to its final snapshot at 17:54:08Z. All 8 726 earlier ones
were reproduced, 0 mismatches. No evidence is missing.

## 7. PILOT04 rules against PILOT05 rules at identical limits (SIMULATED)

Identical synthetic stream (`pilot-load-fixture-v2`, `--creation-trade`),
the observer in virtual time, PILOT04's run limits, pace and reservations;
each run's final snapshot replayed by the live analyst as if live (60 s).
Low rate: 391 launches in 5 400 s of discovery (PILOT04's rate was ≈ 473/h);
high rate: 2 777 (PILOT03's count). A/B/C as in `docs/trade-flow-recovery.md`:
(A) the role abstained, data missing; (B) assessed, no usable verdict; (C) a
usable verdict. For the replay the copy of the snapshot marks its synthetic
launches as `tests/offline/builder` does (COMMANDER refuses fixture markets);
the observer's own snapshot is unchanged.

**391 launches** (low rate):

| | PILOT04 | PILOT05 | PILOT05, backlog 40 (not chosen) |
| --- | ---: | ---: | ---: |
| Reserved credits | 953 | 891 | 910 |
| of them depth | 670 | 600 | 617 |
| Helius requests | 377 | 369 | 361 |
| Launches detected | 389 | 389 | 389 |
| Probes missed | 0 | 0 | 0 |
| Deep follows | 9 | 10 | 7 |
| Trade windows | 18 | 82 | 89 |
| Complete active windows | 0 | 33 | 41 |
| Consecutive chains / windows in them / longest | 0 / 0 / 0 | 6 / 33 / 8 | 7 / 41 / 8 |
| Launches with a complete window | 1 | 5 | 6 |
| Launches with market trades | 7 | 5 | 6 |
| Market trades | 28 | 39 | 47 |
| Credits per complete active window | – | 27.0 | 22.2 |
| VECTOR-ready instants / follow instants | 0 / 388 | 29 / 649 | 0 / 441 |
| Trade data age p50 / p90 (s) | 244.0 / 463.0 | 115.0 / 765.0 | 72.0 / 386.0 |
| Capture latency p50 before / after selection (s) | 56.0 / 29.0 (n 12) | 473.0 / 599.0 (n 7) | 654.0 / 599.0 (n 7) |
| VECTOR A / B / C (launches) | 3131 / 999 / **0** (0) | 3162 / 944 / **17** (1) | 3113 / 985 / **0** (0) |
| PULSE A / B / C (launches) | 3520 / 610 / **0** (0) | 3547 / 576 / **0** (0) | 3502 / 596 / **0** (0) |
| ANCHOR A / B / C (launches) | 1862 / 2268 / **0** (0) | 1891 / 2232 / **0** (0) | 1842 / 2256 / **0** (0) |
| Credits per usable verdict (VECTOR+PULSE+ANCHOR) | – (no usable verdict) | 52.4 | – (no usable verdict) |
| Replay mismatches | 0 | 0 | 0 |
| Stop | DURATION_REACHED | DURATION_REACHED | DURATION_REACHED |

**2777 launches** (high rate):

| | PILOT04 | PILOT05 | PILOT05, backlog 40 (not chosen) |
| --- | ---: | ---: | ---: |
| Reserved credits | 944 | 908 | 914 |
| of them depth | 608 | 566 | 568 |
| Helius requests | 413 | 431 | 410 |
| Launches detected | 2 772 | 2 772 | 2 772 |
| Probes missed | 369 | 236 | 261 |
| Deep follows | 17 | 14 | 8 |
| Trade windows | 12 | 69 | 81 |
| Complete active windows | 0 | 28 | 37 |
| Consecutive chains / windows in them / longest | 0 / 0 / 0 | 6 / 28 / 6 | 8 / 37 / 6 |
| Launches with a complete window | 0 | 5 | 7 |
| Launches with market trades | 6 | 5 | 7 |
| Market trades | 17 | 33 | 40 |
| Credits per complete active window | – | 32.4 | 24.7 |
| VECTOR-ready instants / follow instants | 0 / 223 | 0 / 729 | 0 / 407 |
| Trade data age p50 / p90 (s) | 253.0 / 478.0 | 174.0 / 626.0 | 72.0 / 181.0 |
| Capture latency p50 before / after selection (s) | 83.0 / 20.0 (n 1) | 644.0 / 699.0 (n 5) | 729.0 / 699.0 (n 5) |
| VECTOR A / B / C (launches) | 7998 / 3905 / **0** (0) | 7628 / 3987 / **0** (0) | 7642 / 3980 / **0** (0) |
| PULSE A / B / C (launches) | 10139 / 1764 / **0** (0) | 9841 / 1774 / **0** (0) | 9799 / 1823 / **0** (0) |
| ANCHOR A / B / C (launches) | 4694 / 7209 / **0** (0) | 4524 / 7091 / **0** (0) | 4553 / 7069 / **0** (0) |
| Credits per usable verdict (VECTOR+PULSE+ANCHOR) | – (no usable verdict) | – (no usable verdict) | – (no usable verdict) |
| Replay mismatches | 0 | 0 | 0 |
| Stop | DURATION_REACHED | DURATION_REACHED | DURATION_REACHED |

Reproduce (no provider; `--work` keeps the snapshots):

```
uv run python -m tests.solana.pilot_simulation --rules PILOT04 \
  --launches 391 --creation-trade --agents --work <dir> --out <file>
```

and `--rules PILOT05`, `--rules PILOT05:depth.focus_backlog_transactions=40`,
`--launches 2777`.

**What the focus achieves (SIMULATED):**

- **Complete windows:** 0 → 33 (low) and 0 → 28 (high) complete active
  windows, all in contiguous chains of up to 8, at 27–32 reserved credits a
  window and with fewer reserved credits in total.
- **Coverage horizon:** its age at the follow-up instants falls at p50
  (244 → 115 s low, 253 → 174 s high).
- **Breadth:** no probe is lost at the low rate. At the high rate fewer are
  lost than under PILOT04's rules (369 → 236), because the windows leave 30
  credits of the headroom to the routine.

**What it does not achieve:**

- **Trades after the selection arrive later:** capture latency p50
  29 → 599 s (low, n = 7). Under a pace of 7.2 credits a minute for
  everything, a window can mostly afford one transaction. Read oldest-first
  without gaps, a busy chain falls behind. PILOT04's sampling read a few
  recent trades sooner, but never completely.
- **VECTOR:** usable on one launch at the low rate (17 `ANALYTICAL_SETUP`
  decisions, 29 VECTOR-ready instants of 649) and on none at the high rate.
  Its coverage from detection is complete only while the backlog has caught
  up; every unread backlog is a gap at that instant.
- **PULSE:** no trigger, because there is no setup to trigger on.
- **ANCHOR:** C is structurally 0, since there is no quote source.
- **Selection bias:** what is complete is skewed toward moderately active
  launches, because the backlog bound drops the busiest first (5–7 drops a
  run).

**Variants simulated and not chosen** (identical limits, low rate unless
stated, PILOT05 otherwise unchanged; PILOT05 itself: 33 complete active
windows, 29 VECTOR-ready instants, VECTOR C 17):

| Variant | Complete active windows | VECTOR-ready instants | VECTOR C (launches) | Probes missed | Why not |
| --- | ---: | ---: | ---: | ---: | --- |
| routine floor 5 (PILOT04's) | 34 | 21 | 12 (1) | **140** | the windows starve the probes: breadth lost |
| routine floor 20 | 37 | 9 | 7 (1) | 0 | more windows, fewer of them current from detection |
| backlog bound 15 | 28 | 29 | 17 (1) | 0 | fewer windows than 25 for the same readiness |
| backlog bound 40 | 41 (high 37) | 0 (high 0) | 0 | 0 | longer backlogs never catch up: no VECTOR-ready instant |
| cadence 90 s | 33 | 29 | 17 (1) | 0 | identical: the pace, not the cadence, spaces the windows |
| 2 deep at once | 33 | 29 | 17 (1) | 0 | identical: the pace binds, not the slots |
| lag bound 180 / 300 / 600 s | 4 / 13 / 27 | 0 / 0 / 0 | 0 | 0 | each drop wastes the credits spent; removes every ready instant |

Earlier runs before the `known_at` fix also tried floors 45 and 60 (13 and 12
complete active windows), a backlog bound of 8 (4), and 5 deep at once
(identical to 3). Their window counts do not depend on that fix. Every
variant that reaches VECTOR C does so on the same single synthetic launch.
The choice between them is therefore weakly supported, which is why PILOT05
is a prospective validation and not a confirmation.

**Economics.** A run's pace admits ≈ 980 credits, ≈ 270 of them taken by the
routine. A 60 s window costs at least 10 credits (the page) plus 10 a trade.
So one active launch read completely and currently already exceeds the pace.
Complete and current flow for VECTOR is affordable for one or two launches a
run, and only while they are moderately active. More is not reachable
without a larger budget, which this order excludes.

## 8. PILOT05 (prepared, not approved)

`PILOT05` is `PILOT04` with only its key, database
(`solana_continuous_pilot05`), order, depth and ladder changed:

| | PILOT04 | PILOT05 |
| --- | --- | --- |
| Run limits | 6 900 s, 1 500 Helius requests, 2 000 reserved credits | **same** |
| Day plan, burst, pace, promotion floor | 10 400 / day, 150, 433.3 / h, 20 | **same** |
| Per-method reservations | `getTransaction` 10, `getSignaturesForAddress` 10, … | **same** |
| Depth runner | `depth-runner-v4`, `market-first-v1`, offsets 600/1 200 s | `depth-runner-v5`, `contiguous-complete-v1`, a window every 60 s |
| Backlog bound | – | 25 transactions |
| Routine floor in the paced headroom | 5 credits | 30 credits |
| Ladder | `frugal-ladder-v2`, ≤ 10 deep at once, ≤ 30 a run, no remaining bound | `frugal-ladder-v3`, ≤ 3 deep at once, ≤ 30 a run, ≥ 600 s of follow-up ahead |

Frozen before any run; the digest is pinned. What a PILOT05 run would
validate prospectively: complete active windows and consecutive chains per
launch, distinct launches with market trades, credits per complete window,
trade data age, and A/B/C per role, against section 7's simulated values.
