# Intelligence efficiency and timing

What the observation gets for its credits, how many signals come in time, and what other
rules would change. Everything operative here is **off**. Merging this changes no running
process: the discovery takes a policy only from a caller, the ledger gate a plan only from a
caller, and no caller gives one.

Figures: recording of 28 December 08:31 UTC to 30 December 08:00 UTC (47 hours; watches were
not recorded before). Measured, replayed and simulated figures are never mixed.

## Parts

| Part | Module | Runs today |
| --- | --- | --- |
| Observation states, coverage | `efficiency/observation.py` | hub view |
| Baseline: coverage, credits, latency | `efficiency/baseline.py` | command, hub view |
| Time model, classes of executability | `efficiency/timing.py` | hub view |
| Event-driven detection of A to E | `efficiency/detect.py` | nowhere |
| Replay of that detection from stored arrivals | `efficiency/replay.py` | command |
| Which market keeps its slot | `wallets/watchpolicy.py` | nowhere |
| How the day's credits are released | `wallets/dayplan.py` | nowhere |
| Order of the safety readings | `efficiency/priority.py` | nowhere |
| Scenarios S0 to S15 | `efficiency/scenarios.py`, `report.py`, `study.py` | command |
| Proposed protocol versions | `efficiency/protocols.py` | nowhere, not frozen |

```
python -m src.solana.efficiency.cli verify
python -m src.solana.efficiency.cli report --out FILE   # about a minute, reads only
```

Every connection of the command is read only twice: by the session default and by each
transaction. `--out` never overwrites. With `SOLANA_EFFICIENCY_REPORT=FILE` the hub shows the
simulated comparison; without it the hub says that there is none.

## Baseline (measured)

| Window | Time with a market | Market hours, with trades | Markets | Usable trades | Credits per market hour |
| --- | --- | --- | --- | --- | --- |
| 1 h | 24.7 % | 0.9, 0.4 | 26 | 121 | 90 |
| 6 h | 30.0 % | 6.4, 2.2 | 155 | 991 | 76 |
| 24 h | 35.2 % | 28.9, 11.4 | 600 | 2,358 | 68 |
| 72 h, 7 days | 35.2 % of the recorded 47 h | 56.4, 21.7 | 1,183 | 5,014 | 73 |

- How many trades the markets had is recorded nowhere: the share of all trades is UNKNOWN.
- Nearly the whole rest of the day is budget pause: 15.0 of 24 hours, in pauses up to 57 minutes.
- 53 % of the bytes went to 86 watches flooded by failed transactions (5 % of the watches).
- 27 of 100 connections ended in silence and used 27 % of the credits.

Signals received live in 24 hours, and stored before their validity ended:

| Strategy | Live | In time | Receipt to stored, P50 / P95 |
| --- | --- | --- | --- |
| A | 112 | 15 | 452 s / 922 s |
| B | 57 | 4 | 453 s / 875 s |
| C | 24 | 3 | 499 s / 881 s |
| D | 60 | 60 | 28 s / 55 s |
| E | 0 | 0 | no case |

The cause for A to C is the wait for the research run every 900 seconds, not computing time.

## Detection (replayed)

The arrivals of 893 markets were replayed in the order in which they were stored, with a poll
every 0.5 s, the measured commit delay and 0.15 s of computing. Measured on the live store,
reading and checking one market takes 23 ms in the median and 152 ms at most.

| | P50 | P95 | Max | Goal |
| --- | --- | --- | --- | --- |
| Receipt to stored decision | 2.1 s | 3.2 s | 3.9 s | detection 2 / 5 s and decision 2 / 5 s |
| Event to stored decision | 3.2 s | 4.2 s | 5.2 s | 5 / 10 s |

All signals the replay found were stored before their end. That is a replay without load from
other processes; a shadow run has to show it. Of 1,097 signals the full look back finds, the
replay finds 924. Every difference has a named cause: trades imported later (the trigger was
not there yet), another trigger of the same case, a group or wallet history known later. The
opposite also occurs: 120 signals exist only at the moment itself and not in hindsight.

## Time model

An entry starts at the latest of: evidence available, decision made, decision stored. A row is
available when a read returned it, else at the end of the run that wrote it, else at its stamp
plus the longest its writer takes; without any of these its availability is unknown. Two
sources with the same stamp have no provable order, so the row counts as not yet there. A
moment exactly at the end of the validity still counts.

`ON_TIME`, `LATE`, `EXPIRED_BEFORE_DECISION`, `EXPIRED_BEFORE_PERSISTENCE`,
`INSUFFICIENT_TIMESTAMP_EVIDENCE`, `UNEXECUTABLE`, `RECONSTRUCTED` stand beside the stored
mode LIVE or RECONSTRUCTED, which is never changed.

Found in the stored data: market evaluations carry the start of their run as their stamp but
can be read only after its end. In 5 of 174 signals that used one, the run ended after the
trade was received. No stored verdict changes by it. The stored rows stay as they are;
`si-rules-2` (proposed) would count an evaluation from the end of its run.

## Results after costs (exploratory)

Entry 30 seconds after the starting point, exit after 60 seconds, primary costs, the same
signals on both sides:

| Strategy | Cases | From the block time | From the fast decision, 90 % interval |
| --- | --- | --- | --- |
| A | 89 | -9.0 % | -8.3 % (-15.3 to -1.3) |
| B | 83 | -10.2 % | -9.3 % (-13.3 to -5.5) |
| C | 32 | -11.4 % | -11.8 % (-20.3 to -5.1) |
| D | 81 | -10.9 % | -10.2 % (-14.7 to -6.0) |

Every delay from 5 to 120 seconds is negative on common cases. **Speed makes signals
checkable in time; it does not make these strategies profitable.** No signal qualified, in the
operation or in the replay. No threshold and no delay was chosen by these results.

A, B and D share trades and wallets, so their rows are not independent evidence.

## Why signals do not qualify

- D: every one lacks the market value in USD, 24 hours of volume and hours of activity, and
  every market is too young. Faster detection changes none of that.
- A to C: safety, program and limits are open in nine of ten cases, creator and
  manipulation in most. A reading at once would have been affordable for all 154 undecided
  signals of two days, but none had only the reading missing. So an order of the readings by
  urgency (S6) gains nothing alone.
- A quarter to three quarters are refused on their merits: liquidity, venue, exit, costs.

SOL in USD cannot be derived locally: four markets traded against USDC, none of them also
against SOL. It stays UNKNOWN.

## Scenarios (simulated)

One day at the unchanged 2,000 credits, drawn from the later half of the recording;
parameters from the earlier half only, chosen by usable trades per credit, never by results.

| | Rules | Time | Market hours, with trades | Usable trades | Decided in time |
| --- | --- | --- | --- | --- | --- |
| S0 | as it runs | 41 % | 38, 11 | 2,045 | 75 |
| S1 | refill free slots after silence | 43 % | 40, 11 | 2,306 | 90 |
| S2 | connections of half the size | 48 % | 45, 12 | 2,178 | 91 |
| S3 | credits evenly over the day | 41 % | 38, 11 | 2,043 | 75 |
| S4 | low-yield markets make room, productive ones stay | 75 % | 69, 21 | 2,813 | 119 |
| S5 | two markets, longer | 24 % | 11, 3 | 805 | 27 |
| S6 | safety readings by urgency | 41 % | 38, 11 | 2,045 | 75 |
| S7 | fast detection | 41 % | 38, 11 | 2,045 | 225 |
| S8 | half the credits for known pools | n/a | 40 | n/a | n/a |
| S9 | S1, S3, S4 and S7 together | 77 % | 71, 22 | 3,390 | 454 |
| S10 | S9 with 10 % held back until 18:00 UTC | 74 % | 68, 22 | 3,266 | 435 |
| S11 to S13 | time model, realistic entry, late evidence | see the two sections above | | | |
| S14 | S15 with three times the disconnects | 61 % | 57, 18 | 2,584 | 371 |
| S15 | everything | 77 % | 71, 22 | 3,390 | 454 |

**The model is optimistic.** For the same hours S0 gives 1.17 times (evaluation) and 1.28
times (tuning) the measured time coverage, and 1.3 to 1.5 times the market hours. Real
connections fall silent more often and slots are sometimes empty. The targets are therefore
judged by the lower end of the simulated days divided by 1.28:

| Target | State |
| --- | --- |
| 50 % | reached in the simulation (S4, S9, S10, S15) |
| 60 % | not reached |
| 70 % | not reached |
| 80 % | not reached |

- With 30 % more bytes per message S15 falls to 64 %, with 30 % fewer it rises to 86 %.
- Time coverage counts a quiet market. The hours with trades double (11 to 22), they do not
  reach most of the day.
- Watches are drawn repeatedly. Whether the market offers that many equal ones is not shown.
- A watch cut off early loses its later trades; time beyond the recording counts without any.

Selection bias: the policy prefers markets by what they have shown, so research that compares
strategies must stay on the comparison draw. It keeps its slot in every rotation, and each
watch keeps its reason.

## Budget safety

- One reservation still covers the whole byte limit of its connection. A cheaper one exists
  only as a smaller connection (S2). No average lowers a maximum.
- A plan can only refuse earlier than the day limit, never allow more. Every other cap stands
  beside it. Storm, graduation and watch-time limits end a watch under any policy.
- `margin_bytes` ends a connection below its limit, because one last frame can exceed it.
- After a restart an even plan does not know the last start and may open one connection
  early. The day limit holds; repeated restarts cost evenness, not credits.

## Resources

| | Measured or derived |
| --- | --- |
| Poll for changes | 2 queries, 1 to 2.5 ms |
| One changed market | about 8 queries, 23 ms median, 152 ms at most |
| Load at the busiest measured rate | about 7,100 arrivals in 47 hours: under 0.2 % of one core for the checks, plus the polls |
| Capacity of one worker | about 40 markets per second at the median, 6 at the slowest |
| Queue | 500 markets, then the mark waits |
| Memory | fingerprints and keys of at most 50,000 markets and signals |
| Writes | none; the sinks keep detections in memory |
| Storage of a later shadow store, per 1,000 signals | about 39 MB at the present size of a stored signal with its indexes |
| Hub view | 0.3 s for 30 days, kept for two minutes |

More trades mean more storage in the wallet store. S15 would bring about 1.7 times the trades
of S0. The space forecast of the retention work (PR #204) has to be repeated with that before
stage 6 below; this work assumes none of its options.

## Activation, one approval each

| Stage | What | Controller switch | Way back |
| --- | --- | --- | --- |
| 1 | Merge | no | revert |
| 2 | API and web show the measured view | no, API and web restart | old checkout |
| 3 | Store for shadow detections, own schema or database | no | leave unused |
| 4 | Detector as a shadow beside the signal service, 48 hours, compared with the replay | no, a new process | stop it |
| 5 | Freeze `si-rules-2`, then its own forward sample from zero | no | close the protocol |
| 6 | Refill and the low-yield rule in the discovery | **yes** | old checkout |
| 7 | Even release of the credits | **yes**, can go with stage 6 | old checkout |
| 8 | Smaller connections, only if stage 6 does not suffice | **yes** | old checkout |
| 9 | Safety readings by urgency | signal service restart | old checkout |
| 10 | Review after seven days: coverage, credits, in-time share, differences | no | |

Stages 6 to 8 change code inside the controller. **An uninterrupted switch of the controller is
not proven.** In a budget pause no watch is open, so none is cut off, but launches are missed
for the seconds of the restart. Stop a stage when: credits of the day exceed the plan, a digest
differs, the trades per hour fall below the week before, or a backlog lasts over a minute.

Open before stage 4: a sink that writes. It is left out on purpose, because the running
signal service is the only writer of its store.

## Proposed protocols (not frozen)

`wi-research-2`, `wi-exit-2` and `si-rules-2` differ from those in force only in the moment an
entry may start and an evaluation counts. They would need their own freeze and an empty forward
sample. The seven digests in force are checked by `verify` and by a test.
