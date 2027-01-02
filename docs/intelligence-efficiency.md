# Intelligence efficiency and realtime

What the observation gets for its credits, when a signal could be known, decided and acted
on, and what other rules would change. Everything operative here is **off**. Merging changes no
running process: the discovery takes a policy, a proof store or an extension only from a
caller, the ledger gate a plan only from a caller, and no caller gives one.

Every figure carries its class. MEASURED: recorded by the operation. REPLAYED: the recorded
arrivals run again through the same strategy code. SIMULATED: days drawn from recorded
watches under other rules. ESTIMATED: a bound put in place of a moment nobody recorded.
UNKNOWN stays UNKNOWN.

Recording: 28 December 2026 08:31 UTC (first watch ever recorded) to 30 December 08:22 UTC,
47.9 hours with 1,727 watches of 1,200 markets and 12,665 received trades. Coverage and budget
over 72 hours and 7 days hold only these hours and say so. **The signals reach further back**: of
the 1,535 stored ones 1,184 lie in these hours and 351 before them, and the groups below start on
26 December 15:05 UTC. Nothing written later enters a figure of this document, with one exception
that can only make a figure smaller: a row whose stamp was put right later counts from the later
stamp. **That was not so from the start**: reports of the first round reached to 30 December 10:00:49 UTC, 98 minutes
further, and were read. Unseen data is counted from there (see the holdout), and the hub goes on
showing the measured figures of the running system.

Data: [`data/intelligence-efficiency.json`](data/intelligence-efficiency.json) (the aggregates; some variants
are rows of the CSV only),
[`data/intelligence-efficiency-scenarios.csv`](data/intelligence-efficiency-scenarios.csv)
(every scenario, variant, approval case and stress case). No wallet, mint or signal key is in them.
In both, `long_watches` counts watches of a length, whatever they missed; `signal_windows` counts signals
with an unbroken stretch of it right before them; `provable_windows` those of them in time whose stretch
could be proven at the decision, and with running proofs (S12, S13) within the validity, which only a
decision made again can use.

## Result in short

- **No signal qualifies**: not in operation, not in the replay, not at any delay, not when a
  signal is judged again later. **No signal was executable with proof**, in any group.
- **Fast detection is the one clear gain.** The same signals are stored 3 to 4 s after the event
  instead of minutes. Counted only since the signal service runs, proven in time become A 109 of 109
  instead of 7, B 58 instead of 1, C 24 instead of 1. **D gains nothing in time**, it is only
  sooner: 64 of 64 fast, 62 of 64 running, and for the other two no run before the limit proves
  when they were stored. It is simulated: a shadow run has to confirm it. The store for one is built and
  tested, not started.
- **It does not make signals profitable.** In 22 cases, all of D, both sides could have
  entered in time and have a proven price for entry and exit. Their mean after costs is -4.7 %
  running and -12.1 % fast. A, B and C have no such case.
- **More of the day can be watched for the same credits**, all simulated. Within the approved 49
  requests S4, where low-yield markets make room, reaches 67 % instead of 36 %, with 8 % fewer
  usable trades. S13 reaches 77 %, but only with up to 173 requests a day. **Held to the approved
  requests S13 watches less than today**: 24 % of the time, for 27 % of the credits, with 77 % fewer
  usable trades. None is a recommendation.
- **The main obstacles are not speed.** Of 1,060 fast signals 954 lack a safety reading, 858 a
  known creator, 852 are refused on their merits. Speed alone makes 1 more fully checkable, that the
  service runs now 4.
- The measure that should decide between procedures, complete and causally sound candidates per
  1,000 credits, **cannot decide yet**: the later half of the recording, the one the scenarios are
  judged on, holds 0 (running) and 3 (fast), the whole recording 7 (fast); 30 are needed.

## Parts

| Part | Module | Runs today |
| --- | --- | --- |
| Observation states, coverage, baseline | `efficiency/observation.py`, `baseline.py` | command, hub view |
| Windows before a signal | `efficiency/windows.py` | command |
| Time model, executability | `signals/timing.py` | hub view, signal page |
| Way T0 to T8 | `efficiency/stages.py` | command |
| Event-driven detection A to E, its replay | `efficiency/detect.py`, `replay.py` | nowhere / command |
| Store and guards of a shadow run | `efficiency/shadow.py`, `shadowsql.py`, `room.py` | nowhere, no store created |
| Later evidence, groups, obstacles | `efficiency/lookahead.py`, `cohorts.py`, `obstacles.py` | command, hub view |
| Limits, stress, holdout | `efficiency/register.py`, `stress.py`, `holdout.py` | command |
| Delayed information, planted control | `efficiency/sensitivity.py` | command |
| Order of the safety readings | `efficiency/priority.py`, `safety.py` | nowhere / command |
| Feasibility of each strategy, pools, SOL/USD | `efficiency/feasible.py`, `reference.py` | command |
| Which market keeps its slot | `wallets/watchpolicy.py` | nowhere |
| How the day's credits are released | `wallets/dayplan.py` | nowhere |
| More credits for a running connection | `DiscoveryLedger.extend_session` | nowhere |
| Proofs of a running watch | `wallets/watchproof.py` | nowhere, table not created |
| Scenarios S0 to S13 | `efficiency/scenarios.py`, `report.py`, `study.py` | command |
| Proposed protocol versions | `efficiency/protocols.py` | nowhere, not frozen |

```
python -m src.solana.efficiency.cli verify
python -m src.solana.efficiency.cli report --out FILE --csv FILE   # about 8 minutes
```

Every connection of the command is read only twice: by the session default and by each
transaction. The report ends at the limit of the data above, whenever it is started, and refuses
a later one. `--out` never overwrites. With `SOLANA_EFFICIENCY_REPORT=FILE` the hub shows the
stored report; without it the hub says that there is none.

## Definitions

| Word | Meaning |
| --- | --- |
| Time coverage | share of the time with a connection to at least one market, also a silent one |
| Market coverage | markets watched, of those registered |
| Trade coverage | share of all trades: UNKNOWN, how many there were is recorded nowhere |
| Full window | one unbroken stretch: confirmed subscription and no missing trade (WATCH), or every trade continues the reserves of the one before (CHAIN) |
| Window of a signal | the stretch that ends with its trigger. A full window at another time does not count |
| Provable at the decision | the rows of the proof were there, by proof, before the decision |
| Complete | every check answered; `refused` is a valid answer |
| In time | decided and stored within the validity (A to C 120 s, D 600 s, E 900 s), by proof |
| Uncertain | the end of the validity lies within the bounds of the storing. Counted on its own, never as in time |
| Executable | in time, evidence there before the decision, a valid safety reading, every check passed, a proven market state at the entry, the entry within the validity |
| Exploratively priced | in time, evidence there before the decision, entry within the validity, entry and exit have a price. Its checks may be open or refused: nobody could have followed it |
| Independent | signals that share a wallet, group or token are one case |

## Baseline (measured)

| Window | Time | Note |
| --- | --- | --- |
| 1 h | 33.5 % | |
| 6 h | 33.6 % | |
| 24 h | 35.2 % | |
| 72 h and 7 d (47.9 h recorded) | 35.6 % | 57.5 market hours, 22.0 with trades |

- Markets at once: none 64.4 % of the time, one 2.2 %, two 2.6 %, three 10.6 %, four 20.2 %.
- 1,200 of 75,521 registered markets were watched (1.6 %). 511 of them were watched again, which
  makes the other 527 of the 1,727 watches.
- 102 connections reserved 4,182 credits; 1,107 of them (26 %) went to connections that ended by
  silence. The bill of the provider is not recorded.
- **What stops the discovery** is its budget: 107,130 s of pause, the longest 55 minutes; technical
  breaks took 15 s.
- 671 signals were received live, 69 decided in time by proof, 7 had every check answered, **none
  of these in time**, 0 qualified.

Markets with an unbroken watch: 30 s 1,114, 60 s 1,037, 120 s 765, 300 s 31, 600 s 7, 900 s 2, 1,800
and 3,600 s none.

## Running watches as evidence

Today a watch is recorded when it ends. So the answers for the running system are:

1. A running watch is not evidence before it ends. 2. Its row is the only proof of silence.
3. Decisions of A to C do not wait for it: they ask the reserve chain of the trades. 4. D and E
read watch rows for hours and steps; of 143 D signals that used such rows, 118 used rows written
only after the signal. 5. No check that reads them changes when those rows are left out: every D
signal fails on other grounds. 6. A stored verdict is never changed by a later proof. 7. Two transactions
with equal stamps have no provable order; equal counts as not yet there.

`watchproof` writes, for a running watch, the time up to 3 s before its last received frame. A frame
read after a pause of our own may have waited, with others behind it: then only up to 3 s before the
moment when nothing was last found to be there. That is the beginning of a wait for a frame after which
the process had read its socket and still had none. How long the wait took says nothing: another task
may have blocked the process, with frames in the socket nobody had looked at. And an empty socket
alone is not enough: after any pause the rest may still wait at the sender. So that moment counts only
right after a whole second without a frame, and a frame that lay here before it was read is no news.
On a connection with a frame in every second the proofs stand still. Every simulation with proofs
here takes each received trade for a proof. On such a connection that is too many, and proofs by other
frames are missing in it: how often either happens was not recorded, so its figures are an assumption.
Switching proofs on takes nothing from what is recorded today. The row of a watch stays as it is, to
its last frame, and the readers of today see no proofs. How far a watch that ended is proven is
written beside it, also if that is nothing, and so is anything that was lost; only a reader that asks
for it (`finals`) goes by that. One exception: if that end cannot be stored, the row ends where the
watch was proven, or is not written, since without it `finals` would take the whole row for proven. So
the table of the proofs has to exist before they are switched on.
Nothing is proven before the subscription is confirmed, by the clock alone, or over a gap. It ends
for good, also 3 s earlier, at the first thing received that was lost: a trade that could not be
decoded, a log the node cut off, a message that was no JSON or said nothing usable. What cannot be
told to belong to one market ends the proofs of all. A host clock that leaps by more than a second
between two frames ends them too; one that was wrong all along is not noticed. The stamp is taken
after the trades it speaks of were written. A decision may use it only strictly after stamp plus
one second, and a row whose commit took longer gets the later stamp; so does one whose write was
reported as failed and that stands all the same. What is still owed when the capture stops, in
order or not, is never written. A second in which the process itself was blocked for more than a
tenth of it does not count as one without a frame. A message that takes about a second or longer to
arrive can still hide that something waits; whether the provider ever sends one was not measured. Its table exists only in test
databases: **no migration of an operative store is part of this.**

## Time model

**Availability is an interval.** The stamp a row carries is the earliest it can have been there.
The latest is, in this order: a read that returned it; the end of the run that wrote it; the
beginning of any later run, because runs exclude each other (this rests on the lock of the
service and on a clock that is not set back; neither is recorded); the stamp plus the longest its
writer takes, called ESTIMATED; else UNKNOWN. These bounds fade: the signal store keeps its last 500
runs, a few hours, and later stamps in it move on with every update. The same report asked later finds
wider ones. On 2 January one more signal of D had lost its close bound within an hour, and the P90 of D went
from 180.6 to 188.3 s. The figures here are those of the earlier run; only the count of the stored
safety readings is from a later one, and so are the rows for fewer markets, which do not hang on it. An upper bound can
prove that something came *before* a moment, never that it came after. An estimate never
proves anything. Two transactions with equal stamps have no provable order.

**A decision is made when it is judged.** The operation judges in runs. A stored signal was judged
at the start of its run at the earliest and stored at its end at the latest. The moment a trade
was received is no decision and is not used as one. Nothing is moved: evidence that came later
makes a stored decision inadmissible, it never makes the decision later.

**An entry** starts at the latest proven moment of storing, plus the delay. A trade in the same
second leaves the price open.

`ON_TIME`, `LATE`, `END_WITHIN_BOUNDS`, `EXPIRED_BEFORE_DECISION`, `EXPIRED_BEFORE_PERSISTENCE`,
`ORDER_NOT_PROVEN`, `DECIDED_BEFORE_EVIDENCE`, `CONTRADICTORY_TIMESTAMPS`,
`INSUFFICIENT_TIMESTAMP_EVIDENCE`, `IN_TIME_BY_ASSUMPTION`, `UNEXECUTABLE` and `RECONSTRUCTED`
stand beside the stored mode, which is never changed.

### Three faults of the first version, reproduced and closed

| Fault | What it did | Now |
| --- | --- | --- |
| Decision before its evidence | a decision was moved to the moment its evidence was there, and so became admissible | stays where it was made; `ORDER_NOT_PROVEN` or `DECIDED_BEFORE_EVIDENCE` |
| Estimate taken for proof | a moment put in place of a missing one could make a case reachable | an estimate never yields yes |
| One moment for a whole run | storing was taken as the start of its run | start and end; the end counts |

Each has a test that fails on the first version (`test_causal_time.py`).

### Later evidence in stored signals

1,185 stored signals of markets with live trades were examined for every kind of evidence they used. A signal stands once, in the
first row that fits; one signal can have several kinds of later evidence.

| Strongest finding | Signals | Where it comes from |
| --- | --- | --- |
| Proven later | 362 | history of the wallets written after the moment the decision states: A 133, B 66, D 59 signals; rows of watches that had not ended: D 118 |
| Possibly later | 59 | the same history (A 18, B 15, D 26), market evaluations, safety readings |
| No proof | 0 | |
| In time | 764 | every relation of wallets a signal used (A 129, B 46, D 52) was written in time, by the recorded end of its pass |

**The history was missing in the first two rounds**, which named 118 signals. The trades a wallet had
made elsewhere were read by the checks without asking when they had been imported. They are a
source of their own now.

Each signal is judged again at two moments, without what was not provably there: at the moment it
states and at the moment it was judged. Only the trades of its own market stay up to the row of its
own trade, without which there is nothing to judge. At the stated moment a check of 50 signals changes and the trigger of 72
is not there yet (A 64, B 8); at the judged one no check changes and 25 lack their trigger (A 18,
B 7). 7 lack it at both (A 2, B 5): what raised them is shown by the rows of neither moment.
**No verdict changes**, none becomes qualified and none loses it. The order of evidence and decision
is admissible for 1,179, not proven for 4 (D) and without an answer for 2. That order covers three sources: the
row of the signal's own trade, where the moment is uncertain for the 4, the market evaluation and the
safety reading. Histories, rows of watches and relations are judged in the table above only, so a signal
without proof there can be admissible here. Judged anew at a sound moment, none of the 4
qualifies. The stored rows stay as they are.

A planted reading from the future is found: written 4 s before the decision, the control still passes
at a lag of 3 s and is UNKNOWN at the next one tried, 5 s. Under added delays of 0 to 120 s no signal qualifies at any lag.

A check whose source is not replayed (the USD value of the liquidity) is never read as a changed
verdict: such a verdict counts as not comparable. There was none.

The first decision counts. 534 further decisions of 520 signals were made later; 14 of them changed
a check, none qualified.

## Groups that can be compared

| | Group | Signals | Side |
| --- | --- | --- | --- |
| G0 | found by any side, received live | 1,032 | both together |
| G1 | the running detection | 956 | running |
| G2 | the fast replay | 987 | fast |
| G3 | the same signal on both sides | 911 | both |
| G4 | only the running detection | 45 | running |
| G5 | only the fast replay | 76 | fast |
| G6 | the same, every check answered on both | 7 | both |
| G7 | the same, an entry and an exit price on both | 70 | both |

Left out of all groups: 579 stored signals that read a trade which was not received live: their own
or an older one of their window. 73 of them the fast replay finds too, by what it had at once. Only G3 and G7 compare the procedures: everything else compares different
signals. G3 holds at most 69 independent cases, G7 at most 14: signals that share a wallet or a
token are one case.

**Executable with proof: 0 in every group.** Exploratively priced: G1 25 (11 uncertain), G2 256 (29
uncertain). The larger number counts prices, not chances: 506 of the fast signals trade at a venue
the calculation does not support (Mayhem), 169 have no entry.

A full look back finds 1,120 signals. The fast replay found 938 of them, missed 182 and found 122
others. Every one of these has a known cause; most were raised by trades imported later.

## Detection

Event to storing for the same signals (G3), P50 and P95 in seconds:

| Whole time | Running, at most | Fast (simulated) | In time, running to fast |
| --- | --- | --- | --- |
| A | 64,408, 224,155 | 3.2, 4.2 | 7 to 374 |
| B | 63,965, 248,801 | 3.2, 4.2 | 1 to 213 |
| C | 93,185, 249,017 | 3.2, 4.2 | 1 to 101 |
| D | 57,794, 247,943 | 3.2, 4.2 | 62 to 223 |
| E | no signal | no signal | |

The end of a stored run is known only within bounds, so the running side is a span; the table shows
its upper end, and the count holds only what is proven. 15 more (A 8, B 3, C 2, D 2) are uncertain.

**Most of this table is not the gain of a faster detection.** 656 of these signals were received
before the signal service ran at all; nothing could have stored them in time. What counts is the
time since its start, 29 December 15:00:28 UTC:

| Since the service runs | Signals | Running P50, between | Fast P50, P95 | In time, running to fast |
| --- | --- | --- | --- | --- |
| A | 109 | 446, 622 | 3.2, 4.2 | 7 to 109 |
| B | 58 | 450, 576 | 3.2, 4.2 | 1 to 58 |
| C | 24 | 500, 620 | 3.2, 4.7 | 1 to 24 |
| D | 62 | 29, 117 | 3.2, 4.2 | 62 to 64 |

The running side waits for the research run every 900 seconds, which stays as it is. 58 of the 62 of
D are surely not stored later by the fast side, for 4 the bounds leave it open. 2 more of D have no
proof of their storing before the limit; they count as in time on the fast side only.

The replay assumes 0.5 s until a row can be read, a poll every 0.5 s, 0.15 s of computing and 0.05 s
of storing. **The gain does not hang on that**: with every step five times slower the P95 is 8.5 s,
ten times 14.0 s, and with a look only every 30 s 31.2 s. In each case all 1,060 are found and
stored within the validity. Interface and screen (T7, T8) are recorded nowhere.

## Results after costs (exploratory)

Entry 30 s after storing, exit 60 s later. Only an entry within the validity could have been made.
A case without a proven price for entry and exit is left out, and so is one whose price hangs on the
order of trades within one second. An entry was within the validity on both sides in 64 cases (D 58,
A 5, B 1); both sides had both prices, too, in 22 of them, all of D:

| | Cases | Tokens | Running | Fast |
| --- | --- | --- | --- | --- |
| A, B, C | 0 | | | |
| D | 22 | 21 | -4.7 % (-8.5 to -0.8) | -12.1 % (-22.9 to -2.2) |

The spans are 90 % intervals, drawn anew by token. Signals that share a wallet count there as
independent, which by the rule of G7 they are not. Where such signals move together the true spans are
wider; by how much is not known.

Every case with a price on both sides, whether or not the running side was still in time. The 22 above
are in it, so this is hindsight and no comparison:

| | Cases | Running | Fast |
| --- | --- | --- | --- |
| A | 27 | -12.7 % | -7.5 % |
| B | 17 | -20.2 % | -19.1 % |
| C | 3 | -4.7 % | +1.3 % |
| D | 23 | -4.8 % | -11.8 % |

Priced on the fast side only: A 49, -6.2 %; B 56, -5.4 %; C 27, -13.2 %; D 54, -10.7 %. Three cases
are no evidence of a gain. **Speed makes signals checkable in time; it does not make them
profitable.** No delay and no threshold was chosen by these figures.

**These means leave out who could not get out.** An entry in time whose exit has no proven price may be
a stake that was lost. Each side for itself, and what the mean would be if it was. Entries with another
trade in the second of their exit are in neither mean: which of the two came first is not known.

| Entry in time at a proven price | Entries | Order at the exit open | Without a proven exit | Mean | Mean if those stakes are lost |
| --- | --- | --- | --- | --- | --- |
| D running | 26 | 0 | 1 | -4.8 % | -8.5 % |
| A fast | 92 | 5 | 7 | -8.0 % | -15.4 % |
| B fast | 87 | 5 | 7 | -9.6 % | -17.3 % |
| C fast | 34 | 1 | 2 | -11.4 % | -16.7 % |
| D fast | 89 | 5 | 7 | -11.1 % | -18.5 % |

## What stands in the way

Every obstacle of a signal is counted; rows overlap and must not be added.

| Obstacle | Way out | Running, of 1,185 | Fast, of 1,060 |
| --- | --- | --- | --- |
| Safety reading missing | data at hand, read in time | 1,087 | 954 |
| Creator unknown | better observation | 973 | 858 |
| Refused on its merits | none | 931 | 852 |
| Received before the service started | the service runs now | 922 | 0 |
| Stored too late | faster processing | 178 | 0 |
| Storing known only as a span | faster processing | 10 | 0 |
| Venue not supported (Mayhem) | none here | 567 | 541 |
| No full window before | better observation | 532 | 448 |
| History of the wallet | data at hand | 423 | 253 |
| SOL/USD | new source | 303 | 262 |
| Volume of a day | better observation | 303 | 262 |
| No entry price | better observation | 249 | 188 |
| An older trade of the window was imported later | do not wait for it | 229 | 0 |
| Price not settled: span not over, or a trade in the same second | better observation | 49 | 43 |
| No exit price | better observation | 20 | 16 |
| Pool reserve or fee tier missing | better observation | 16 | 17 |
| Observation ended before the exit | better observation | 7 | 7 |
| Order of evidence and decision open | faster processing | 6 | 0 |
| Market moved to a pool | new source | 2 | 2 |
| Too late when it was received | none | 0 | 0 |

At most these become fully checkable, counted from the running side: the service that runs now 4,
faster processing 1, both and data at hand 77, all without a new source 881. From the fast side: data at hand 71, better
observation 73, all without a new source 790. That is an upper bound: it takes every obstacle of
that kind as gone. 254 of the 881 would then have no refusal. Checkable is not qualified.

## Scenarios (simulated)

One day at the unchanged 2,000 credits, 40 days each, drawn from the later half of the recording.
The parameters come from the earlier half. **Every figure is exploratory**: the rule that
chooses S13 was changed after both halves had been seen, so neither half is independent.

| | Rules | Credits | Requests | Time | Usable trades | Decided in time, certain to at most | Complete, certain to at most |
| --- | --- | --- | --- | --- | --- | --- | --- |
| S0 | as it runs | 1,968 | 48 | 36 % | 1,893 | 80 | 0 |
| S1 | refill after silence | 1,968 | 48 | 37 % | 2,044 | 91 to 94 | 0 to 12 |
| S2 | connections of 0.5 MB, extended by 0.5 MB at a time | 1,991 | **181** | 37 % | 1,947 | 86 to 88 | 0 to 13 |
| S3 | release spread over the day | 1,968 | 48 | 36 % | 1,893 | 80 to 83 | 0 to 9 |
| S4 | low-yield markets make room | 1,967 | 48 | 67 % | 1,747 | 99 | 0 to 20 |
| S5 | two markets | 1,968 | 48 | 27 % | 806 | 35 to 36 | 0 to 5 |
| S6 | safety by urgency | 1,968 | 48 | 36 % | 1,893 | 80 to 83 | 0 to 6 |
| S7 | fast detection | 1,968 | 48 | 36 % | 1,893 | 217 | 3.23 |
| S9 | S1 to S4, S7 | 1,765 | **173** | 77 % | 1,484 | 339 to 398 | 0 to 298 |
| S10 | S9 with a reserve | 1,697 | **164** | 75 % | 1,413 | 326 to 383 | 0 to 286 |
| S12 | S7, proofs, true availability | 1,968 | 48 | 36 % | 1,893 | 217 | 3.23 |
| S13 | S9, proofs, safety by urgency | 1,765 | **173** | 77 % | 1,484 | 339 to 398 | 0 to 298 |
| **S13@49** | S13 within the approved requests | 539 | 49 | **24 %** | 441 | 101 to 120 | 0 to 89 |
| PLAN@49 | the frozen rule of the holdout, as it is | 539 | 49 | 24 % | 381 | 95 to 113 | 0 to 83 |
| goal:TRADES | the earlier rule of choice, 20 days | 1,964 | **181** | 66 % | 1,985 | 328 to 428 | 0 to 308 |
| goal:TRADES@49 | the same within the approved requests, 20 days | 539 | 49 | 18 % | 552 | 90 to 118 | 0 to 85 |

**Certain to at most.** A procedure that watches other markets, or longer, or reads safety in
another order, would have known other things at the decision. The recording does not say what.
Such checks are open: they count as 0 at least and as all at most, and are never answered with
the knowledge of the running system. Only S0, S7, S11 and S12 keep that knowledge. A check whose
window begins before the watch is open as well: what lies before came from an earlier watch or the
history of a wallet. The check for late trades always is, because a decision waits for the trade
before its window, too. What raised a signal is taken over from the recording in every row.

**The requests.** The approval of a day is 2,000 credits *and* 49 requests. Connections of 1 MB need
up to 95, those of 0.5 MB up to 181, the smallest among the variants 285. Switched on without a new approval they
would stop the discovery after 1,029 credits (1 MB) or 539 (0.5 MB); merging alone switches nothing
on. S13 is therefore shown both ways.

**S13@49 is worse than today.** Small connections use up the 49 requests after 539 credits. What
remains are 16.7 market hours a day against 33.9, 4.8 with trades against 10.0, 441 usable trades
against 1,893.

**No procedure beats the others in everything.** Only rows within 49 requests were compared, without
the variants of the size of a connection, of the number of markets and of the release under today's
rules; the releases under the chosen rule are 8 of the 25 cases below. Rows of 20 days stand beside
rows of 40. Not outdone by another of them on coverage, quality of the windows, usable trades, complete candidates, credits and
requests: S1, S3 to S7, S12 and 25 cases within 49 requests, some of which are the same day by another
name: under that limit S9 and S13 do not differ. **The comparison separates almost nothing**: of all 101
rows on the later half, with those left out and those that need more requests, only S0 and S11 are outdone, by S7 and
S12. An open check counts as 0 for the one side and as all for the other. No weights are given.

**The choice is not stable.** Which markets stay came out the same in the plan, in the last version
of this report and now. The size of a connection, its release and how long a market is held did not: 0.5 MB in the plan, 1 MB
in the last version, now 0.5 MB extended by 0.5 MB at a time, released evenly, with watches near
their full length kept. The rule keeps every size and release that watches at least 95 % as much as the best, here
73.46 % of the time, and takes of those the one with the most watches that saw at least 300 s and a
trade; whether a trade is missing in them is not asked here. The one chosen has 13.3 a day
at 73.89 %. Connections of 1 MB have 14.2 and miss the bound with 73.29 %. 0.5 MB without an extension
watches most, 77.33 %, with 12.9. So a small correction decides between them, and with it whether S13
needs 95 or 173 requests. These figures come from the report's own step `steps.size_and_release`, which
the reduced file in `data/` leaves out.

**The plan was chosen with a fault.** Its rule ends markets with many messages and few trades. Until
the review at `e84802d` the simulation spread the messages of a watch over the silence at its end as
well, so that rule came too late or not at all. With that and the other fault found there corrected, the same markets are chosen, and the plan's
row moved from 23 to 24 % of the time and from 384 to 381 usable trades. The plan keeps its rule: a new
choice would be a new plan.

When the messages of a watch came is not recorded. Those without a trade are spread evenly, and of a
watch that ended in silence it is **assumed** that none came in its last 150 s: how soon the rule for
low yield ends a market (S4, S9, S10, S13, the plan) rests on that.

How well the model meets what the same hours really were, S0 per day, simulated divided by measured:

| | Later half | Earlier half |
| --- | --- | --- |
| Time coverage | 1.04 | 1.06 |
| Time connected | 1.00 | 1.01 |
| Market hours | 1.18 | 1.23 |
| Watches | 1.17 | 1.20 |
| Connections | 1.00 | 0.89 |
| Usable trades | **0.83** | **0.80** |
| Share of connections that end by silence | **0.42** | **0.35** |

It meets the time and misses the trades and the silence. Differences between two procedures smaller
than these errors say nothing. Time coverage divided by its larger factor of 1.06, **on the second
worst of the 40 days**: 50 % is reached by S4 within today's approval, 60 % only by S9, S10 and S13 with
up to 173 requests, 70 and 80 % by none. In the mean of the days S4 reaches 60 % too (63.1 %), and the
other three 70 %.

### Worse conditions

20 days each, like every variant. The scenarios S0 to S13, the plan and the three of S13 with another
choice of markets have 40, within 49 requests as well, and so have the two checks on the earlier
half.

| Time coverage | S0 | S13 (up to 181 requests) |
| --- | --- | --- |
| 30 % fewer, 30 % more bytes per message | 49 %, 29 % | 82 %, 69 % |
| twice the bytes without trades | 23 % | 60 % |
| three times the breaks | 33 % | 73 % |
| longer silence before a market ends | 12 % | 36 % |
| fewer markets | 47 % | 79 % |

With the longer silence both have fewer usable trades: S13 1,227 against 1,590, S0 691 against 1,863,
each against its own 20 days.

Each of these changes what would have been seen, so the checks that rest on it are open in every
row, those of S0 and S7 too. With fewer markets, which are gone with all their watches, those are
the history of the wallets and the safety reading. Only without the proofs of the windows they are not: then no procedure has one
complete candidate.

### Reuse and choice

Watches are drawn repeatedly: S13 draws each recorded watch about 106 times in 40 days, S0 47
times. That further markets are as good is not shown. A market is chosen by the rotation, never by a result; the
draw by chance keeps its place. Results hold for watched markets, not for all launches.

### Holdout

A plan for an independent check is written down and has a digest (`7cec7514b829`). It names one rule
with every parameter (`v3/S13@49:8f72fd3a7dac`), so nothing on new data has to choose, and says
NOT_RUN when the code no longer has these parameters. It asks for 14 days of unseen data and for 30
complete candidates on each side. The plan is frozen and was not changed.

- **Unseen begins at 30 December 10:00:49 UTC**, where the last report read ended, not at the 08:22:56
  the plan names. The earliest look is therefore 13 January 2027, 10:00:49 UTC.
- **A day with a long outage does not count.** A UTC day on which the recording was away for more
  than two hours counts for neither side; if the outages are not known, the answer is NOT_RUN.
- **The rule needs its own recording.** The running system records as S0. What S13 would have seen in
  those days can only be simulated, and a simulation confirms nothing. The holdout can be judged
  only after an approved trial of the rule.
- **On the data it was chosen on it already misses a criterion.** It brings 707 usable trades per
  1,000 credits, S0 962: 27 % fewer, where the plan allows 10 %. That is exploratory and decides
  nothing, but a trial of this rule would most likely fail the plan.

## Budget safety

- One reservation covers the whole byte limit of its connection. An extension is a further
  reservation asked for **before** the bytes are used up, under every cap of a new connection.
- Four limits are checked for each scenario by itself: credits of a day, requests of a day,
  credits of a month with the other consumers, and markets at once. The bytes of a connection are
  stated, and keeping them is NOT_PROVEN for every one.
- **Bytes have no hard limit on our side below the read-ahead.** The program stops reading at the
  limit, but asyncio reads 256 KiB at a time and over TLS up to four such reads can be under way:
  1,048,576 bytes. With a limit for one frame this is a bound *on this side*. What the provider
  sent and bills beyond it is NOT_PROVEN. A connection of 0.5 or 1 MB with a frame limit
  therefore needs more than its own bytes; it is not started (`FRAME_LIMIT_NEEDS_MORE_BYTES`) and
  reserves nothing. The bound counts two messages. By calculation a third can be under way, and
  above a limit of about 262,000 bytes for one message that is more than the bound; it was never
  measured, and no plan here sets such a limit.
- **A message above the frame limit ends the connection at once.** The library alone would go on
  reading and drop the rest: of a message of 5 MB 5,050,124 bytes came in and 40,070 were
  counted. Now 239,419 come in, and what was taken from the socket is what is settled.
- A plan that spreads the day keeps its distance between extensions as well, and a restart
  remembers what the step had reserved and when. Without that a market that turned loud took 1,559
  of 2,000 credits within an hour of a simulated day.
- The requests of a day are counted over every connection and restart of that day, so small
  reservations never add up to more than its credits allow as requests.
- Each reservation is settled on its own and once; reserved credits are never used twice, not
  after a restart and not over midnight. A missing or contradicting ledger releases nothing.

Without a policy none of this is reached and the running path is as before.

## Safety readings

Readings are loaded for markets with live trades only. There: 85 readings (77 PASS, 8 FAIL), 4
repeated, 30 used by a signal. Of the 1,185 stored signals of these markets 98 had a valid one
before them, 33 got one within the validity, 6 too late, 20 had an expired one, 1,028 none. For the
350 signals of other markets nothing was looked up: open. Simulated at 100 credits a day for the 208 signals still open:

| Order | Credits | Before the signal | In the validity |
| --- | --- | --- | --- |
| newest first (today), by urgency | 300 | 62 | 95 |
| newest, spread over the day | 238 | 47 | 70 |
| by urgency, spread | 238 | 43 | 82 |
| only for an open signal | 96 | 18 | 96 |

On demand reaches one more in time for a third of the credits. None of them becomes complete by the
reading alone.

## What each strategy lacks

| | Complete, replayed | Bottleneck | Unknown |
| --- | --- | --- | --- |
| A | 1 of 427 | safety, program, limits | 91 % |
| B | 3 of 257 | the same | 89 % |
| C | 3 of 114 | the same | 88 % |
| D | 0 of 262 | USD values and volume; every market too young | all |
| E | no signal | not determinable | |

SOL/USD: NOT_DERIVABLE. No market traded against both a dollar token and SOL. It stays UNKNOWN
and is never filled in.

## Shadow run: built, not started

`shadow.py` keeps the findings of the fast detection in a database of its own, so that they can be
compared with the operation. No service, no command and no process uses it. **No database was
created outside tests.**

- **Isolation.** The name of its database must hold `solana` and `shadow` and must not be the
  address of any other store. The source is only read. Its tables lie in a schema of their own.
- **Nothing is lost unnoticed.** A mark says up to where every event was gone through. An event
  that failed holds the mark; after a stop or a crash the run continues there. Findings are stored
  once, whatever is repeated. A market that cannot be read is tried again ever later and given up
  by name 4 minutes after its first failure, with what it had by its last try; what came since is
  tried anew. It holds up the others no longer than a read may last, and ends neither this run nor
  a later one. A store that is away
  is no fault of a market that was read: it is kept until the store is back, or ends the run
  after 5 minutes.
- **Honest moments.** Seen, judged and confirmed after the commit are three stamps, the last one
  for every decision by itself: a signal is in time by its own storing, not by that of the first
  decision to wait. What was open when a run ended is ended by the next one.
- **Room first.** The reserve is the one of the backup: 40 GiB or five percent of the volume, or
  what the operator wrote for the backup where that is stricter, never less. It is asked for at
  each place by itself: the two data directories of PostgreSQL, the target of the backup, and the
  directories for state, logs and temporary files. A start also needs room for what the run may
  still grow by: its store up to its limit, and 1 GiB beside it. A place that is missing, cannot be
  read or is no database directory refuses the start and ends a run. So does one that has not
  answered after 2 s, as a network share that hangs: it is not waited for.
- **One writer**, by a lease of 60 s. **Guards** end only this run: memory, size of the store,
  room, slow source, faults in a row, backlog, store away. A read that never returns is cancelled,
  and a store that hangs, at the start, during a beat or at the end, keeps the process no longer
  than its limit.
- **Clock.** A clock that is set back never makes a moment of the run earlier than one before it;
  more than 30 s end the run. Waiting and the age of a fault are measured by time that passed,
  so a machine that slept ends nothing by itself. A lease is measured by the clock: after a minute
  asleep another run may take it, and the first one then ends. A clock set back while no run lives
  is noticed by the next start with enough room, which is refused and writes it down. One refused for
  room writes nothing at all: if the clock has passed the last lease by the next one, nobody knows of
  it, and what an earlier run did not note counts as lost. To when it was set back nobody
  knows, and a row written since may carry any stamp. So the next run names all time before the 17
  minutes it reads again as not looked at, without a beginning, and a row an earlier run did not note
  is open, not lost. If nobody starts until the clock is within 90 s of the last lease, nobody can
  know: a run that lives may look the same. A set-back during a later run leaves open what it reaches
  of an earlier one, by as much as that run saw. A row that by its stamp was read before it was
  there has it from such another clock: it is named (`of_another_clock`) and is in no latency, and its
  signal is not called in time.
- **Slow source.** One slow read ends nothing. Twenty reads whose slowest twentieth is over the
  limit, or a minute spent in such reads, within ten minutes end the run. A poll that took long
  rests as long as it worked. A fault with fewer than three markets is theirs, not the run's.
- **The source cannot be written**: every transaction is read only and every statement has a limit,
  whatever the connection that is handed in allows. One that cannot be held to it, as in
  autocommit, is not read.
- **Evaluation** over 1, 6, 24, 48, 72 hours and 7 days against the operation. A window longer than
  the run is NOT_RUN. What an earlier run had
  found is named apart, not missed. Lost are trades and safety readings the source holds and the run never noted;
  what was stamped so shortly before its last look that a row may have been committed after it is
  open, and no later run changes the answer.

### Measured on synthetic load

A private PostgreSQL cluster, synthetic trades. One times is the busiest recorded minute: 305
trades over 5 markets. The recorded P50 is 5 trades a minute, the P95 66.

| Load | Event readable to stored, P50, P95 | One core |
| --- | --- | --- |
| idle | | 0.3 % |
| 1 | 0.59 s, 0.62 s | 2.4 % |
| 2 | 0.65 s, 0.73 s | 6.4 % |
| 5 | 0.39 s, 0.66 s | 31 % |
| 10 | up to 1.0 s, 8.7 s | 78 to 88 % |

Memory 83 to 103 MB. After a kill 0 of 500 events were lost, none was stored twice, caught up in
1.5 s. One signal with its decision takes 6 to 6.6 KB, one event about 0.5 KB: 46 to 57 MB for
100,000 trades. On the recorded trades one market takes 27.2 ms on average and 198.0 ms at most, on a
machine that was busy. These
are no figures of a live run.

Before a shadow run: an approval, a database, an entry for it in the access file of PostgreSQL, a
service, and more free disk: on 31 December less was free than the reserve asks for, and on
1 January 12 GiB.

**Corrected on 1 January 2027.** The guard for the free disk stood at 20 GB and looked only at `/`.
20 GB are 18.6 GiB, less than half of the reserve in force, and it was asked for only after the
start. A run begun on 31 December, with 23 GiB free, would have gone on until 18.6 GiB were left. It is now 40 GiB (or
more, see above), 2.1 times as much, on every place, before the start. No figure of this document
rests on it.

## Activation, one approval each

No step is taken here. **An uninterrupted switch of the controller is not proven**: launches are
missed for the seconds of a restart. In a budget pause no watch is open, so none is cut off. Two
controllers must never run at once: both would reserve and write.

| # | Mechanism | Needs | Benefit | Cost, worst case | Switch | Way back |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Refill after silence | trial phase | small, simulated | none, day limit | controller | old checkout |
| 2 | Reservation size, extensions | trial phase, **approval of up to 181 requests** | with 4 | none, day limit | controller | old checkout |
| 3 | Other release | nothing gained | shorter pauses | none | controller | old checkout |
| 4 | Market selection | trial phase, comparison kept, with 2 | time doubled, usable trades -22 %, simulated | none, day limit | controller | old checkout |
| 5 | Running proofs | migration of the wallet store, readers that ask for them | few windows, simulated; fewer on busy connections | none; rows | controller | leave table unused |
| 6 | Fast detection | shadow database, service, free disk | A to C in time, D only sooner; 2.7 times decided in time, simulated | none; 0.3 to 6 % of a core | none, a new process | stop it |
| 7 | True availability (`si-rules-2`) | freeze, new sample from zero | correct moments; 0 verdicts change | none | signal service | close the protocol |
| 8 | Realistic entry | with 7 | honest results | none | signal service | with 7 |
| 9 | Safety on demand | 6 | as many in time for a third | 100 credits a day, unchanged | controller | old checkout |
| 10 | Established markets | budget decision | not enough at this budget | 887 a day for one pool | controller | old checkout |
| 11 | SOL/USD | an outside source | opens D and E | new source, new approval | market service | off |
| 12 | Dashboard | report file | visibility | none | API and web | old checkout |

- **Influence.** 1 to 5 and 9 to 10 change what is observed. They start a new observation phase with
  its own mark; samples before and after are never added. 6 and 12 change nothing that is
  recorded. 7 and 8 start an empty forward sample.
- **Resources.** 6 as measured above; 4 brings no more trades than today; 5 some rows a minute.
- **Stop when** the credits of a day exceed the plan, a digest differs, the usable trades of a day
  fall below those of the week before by more than a fifth, a backlog lasts over a minute, or
  the free disk nears the reserve. By its own simulation number 4 would trip the rule on usable
  trades: that has to be decided before, not after.
- **Proof of success** after seven days: coverage, credits, in-time share and usable trades against
  the same figures of the week before, by the measured baseline and not by the simulation.

## Research integrity

The seven digests in force are unchanged (`verify`, and a test). No look was taken, moved or
repeated, no stored verdict changed, no filter loosened. Proposed, **not frozen**, with no
threshold changed: `wi-research-2:fc039810eafb`, `wi-exit-2:6b689878ea18` and
`si-rules-2:bbf064121d82`. Their earlier digests are void.

All three carry the same five guards: against back-dated decisions, later evidence, safety known
only afterwards, better entries afterwards, and exploratory mixed with confirming research. Each
names the field that states it and the function that asks for it; a test checks that both exist.

What the results in force may still be read for:

| Protocol | Usable for | Not for |
| --- | --- | --- |
| `wi-research-1` | order of rules on one clock | reachable entries: the delay counts from the block |
| `wi-exit-1` | exits after the same entry | the entry itself |
| `mi-rules-1` | classes of markets | evidence before the end of its run |
| `si-rules-1` | triggers, checks, refusals | when a decision was made |
| `si-d1`, `si-e1` | run on unchanged | D: the share of watches written later belongs beside the result |

### Corrected in the third round, 1 January 2027

An independent review of the second round found these. Each has a test that fails without its
correction. All figures of this document were made anew after them.

| What was wrong | Now |
| --- | --- |
| Reports read to the moment they were started, past the limit of the holdout | every read ends at the limit, and a later end is refused |
| The cost of following pools was measured up to today | up to the limit |
| The price of a byte and the breaks came from the whole recording, the later half included | from the earlier half alone |
| The history of a wallet was no source of its own, so trades imported later went unnoticed | named, per strategy |
| A trigger missing at both moments was counted once and told nowhere | told by itself |
| Stress cases let S0 and S7 keep answers they could not have under those conditions | open, except without proofs |
| `executable` stood for what at most could have been complete and in time | renamed `timely_possible`; executable is only what is proven |
| An entry whose price depends on the order within one second counted as priced | open |
| The holdout would have been ready by the calendar, whatever was recorded | it needs days without long outages and a recording of its own rule |
| The plan was compared through the rule a report chose, not through its own | its own rule is a row of every report (`PLAN@49`) |
| The running capture counted a proof to the last frame; a frame can arrive late | 3 s less |
| Guards of a shadow run: failures long over counted as going on | only what goes on |

A second review of the third round, by four reviewers at one commit, found these:

| What was wrong | Now |
| --- | --- |
| The gain of the fast detection was counted against hours before the signal service ran | told for the time since its start as well, and an obstacle of its own |
| The price of a market hour held credits spent before the first recorded watch, so a window of A to C seemed twice as dear | credits and hours of the same stretch |
| A window counted as whole although the watch that saw both neighbours of its first trade had missed one | a gap |
| A replay used records of launches, pools and markets as they were changed later | only what was there by then |
| A rule whose checks are open was beaten by one that is certain | compared with what it may be at most |
| The holdout would have accepted cases of one side alone, and a second look | each side by name, one look |
| A shadow run trusted a clock that was set back, and ended after one slow read or one unreadable market | its moments never go back; what lasts is measured apart from the clock; one fault ends nothing |
| Proofs reached over a lost message, a leap of the clock and a slow commit | see Running watches as evidence |
| A running shadow store was measured at every beat, through all its files | every five minutes |
| Extensions and restarts got around a plan that spreads the day | see Budget safety |
| An extended connection counted as one of the usual bytes | left out of the price of a byte |
| The hub listed every registered market for each request, and showed bounds as measured values | not read; named as bounds |

The review of the whole state at `eb85c8e` found these:

| What was wrong | Now |
| --- | --- |
| A run or a stamp after the limit could prove an earlier storing, and a counter that grew later named a limit | nothing after the limit proves anything; a counter that changed later is UNKNOWN |
| Of two prices only the entry was asked whether its second holds several trades, and the comparisons in hindsight asked neither | both, everywhere |
| 60 % of the time was told without saying that it speaks of a bad day | said (it is the second worst of 40), with the one that reaches it in the mean |
| A shadow run that had lost its lease still wrote its end | it writes nothing |
| What a later run confirmed, or a gap after a window, counted for that window | only what lies in it |
| The moment between a clock that was set back and the right one was not read | read |
| The two sides of a comparison were dated by different moments | both by the last trade they used |
| The signal page called a bound one for all evidence | it names what is not checked here |
| The hub counted signals received before the service started as late | a class of their own |
| A window that was checked and not proven read as not checked | said as it is |
| The requests of a day were counted per approval where reservations are small | per day |
| The end of a watch, written slowly, could be read as a proof too early | stamped when it is written, and owed until it is |

The review of the whole state at `1b94094` found these:

| What was wrong | Now |
| --- | --- |
| A relation of wallets that a later pass dropped was missing from replayed decisions before that pass | it counts until a pass within the recording is proven to have dropped it |
| Two published samples asked only the entry whether its second holds several trades | both ends, there too |
| "Priced on the fast side only" held cases the running side had a price for | only those without |
| The cases in hindsight were told as too late on the running side, and some were in time | told as every case with two prices |
| The second worst of 40 days was called the worst, 7,195 steps of the replay arrivals of trades, 2 signals without an order admissible | said as they are |
| What a start left out was forgotten when it broke off before its first beat | stored with the mark |
| A window of the shadow run counted signals in imported history as found, and dated the two sides before matching them | told apart; matched by their key first |
| A short outage early in a run ended it, and no guard was asked while the store was away | failures have to last; the guards are asked all the same |
| The page showed more signals in time than signals, since one column counted only those with a known end | all of them, and how many are uncertain |
| The signal page said of every one in time that its price was not proven | that the price is not checked there |
| The page named no median, no weakest day, no whole watches and no proven entry where it showed one | named |
| Twelve swapped or mislabelled figures passed every test | each makes one fail |
| A busy reader could prove silence past a trade that waited in its queue | see Running watches as evidence |
| Time spent on putting older stamps right, a clock put back while a watch ends, and a log that breaks off without saying so were not noticed by a proof | they are |
| A process blocked while it waited could prove silence past a trade that had arrived | the proof counts from the beginning of the wait |
| A row whose write was reported as failed kept its early stamp when it stood | it gets the moment after the look that found it |
| A frame that could not be used was dated when it was read, though it may have waited in the queue | dated by when it can have come at the earliest |
| A signal counted as too late at its receipt because an older trade of its window was imported later | judged by its own trade; the other is an obstacle of its own |
| Checks that read trades from before a drawn watch counted as answered whatever the rule | open where other rules would have had other trades |
| A store that failed right after a decision let a later look reverse it | decided is decided; only the end of a signal not proven in time may follow |
| A signal that older trades made one later counted as found slowly | counted by itself (`arisen_later`), outside of every latency |
| One market whose reads ran into their limit ended a shadow run as if the source were slow | fewer than three such markets are their own fault |
| A window held on to for its last minute ended 3 s before it could be proven | held until 5 s after its end, here and in the simulation |
| The signal page gave reconstructed signals a modelled entry the evaluation never used, and called an entry proven whose storing was only assumed | the entry the evaluation prices; none where nothing is proven |
| The hub called a simulated comparison one with the operation, and a report without a simulation unreadable | said as simulated; the rest of the report is shown |

The review of the whole state at `ef7419f` found these:

| What was wrong | Now |
| --- | --- |
| A relation of wallets counted in the replay from the start of the pass that found it, before that pass had written it | from the recorded end of the pass; one that ended after the limit is left out. No figure of the fast side changed by it |
| The same end was called not recorded, so every use of a relation stood without proof | it is the bound of its moment |
| Worse conditions were said to be 40 days and compared with means of 40 | 20 days, compared with their own |
| A long wait for a frame was taken for an empty queue, though the process had only been blocked with frames in its socket | the socket is read first; what then is still awaited was not there |
| A busy market with an open signal could keep every other market of a shadow run from its turn | after a turn out of order the one that waited longest is next |
| A paper signal confirmed after its end stayed one when the process died just then | the next run ends it |
| The signal page named the storing as the longest proven part, and only its upper bound is known | it is never named; another part is, when it took longer than that bound |
| The signal page said evidence was readable until the moment from which it was | "spätestens lesbar ab" |
| The most requests of any day stood unnamed among means | named |

The review of the whole state at `b9c5282` found these:

| What was wrong | Now |
| --- | --- |
| The history of a wallet counted as readable from the receipt of its trades, though their rows were written later: 343 signals instead of 362 with later evidence | from the newest row of its positions; a row without a stamp leaves it open |
| After a long stall the socket was empty for milliseconds while older frames still waited at the sender, and a proof reached over them | only a whole second without a frame ends a stall |
| A signal the shadow run missed counted as imported history when an older trade it reads was imported later; one the operation missed counted as a difference | both by the receipt of the signal's own trade |
| Two markets that could not be read ended a shadow run as if the source failed | fewer than three are their own fault there, too |
| A market was given up after one try when the store had hung for more than 4 minutes | the 4 minutes run from the failure on |
| A relation written after the signal, by a pass begun before it, stood as "unexplained" among the causes | dated by the end of its pass |
| A start by a clock that had been set back was refused as if another run wrote | the clock is named |
| Today's release plan, written out, counted as a changed capture, so its checks stood as not verified | it is today's plan |
| The page printed the P95 of the signals with a known end as the most for all of them, and an assumed end counted as known | an assumed end counts as missing, and the number behind the durations stands beside them |
| The page showed the signals since the start of the service beside those of the whole recording without saying so | both say what they cover |
| Tests said to check every figure of the page, and figures could be swapped without one failing | each has a value of its own |

The review of the whole state at `4000b2a` found these:

| What was wrong | Now |
| --- | --- |
| A signal judged again "without what was not provably there" kept what was written in one batch with its own trade, and what only possibly was there: 48 and 71 signals instead of 50 and 72 | both are left out; no verdict changes |
| The list of scenarios named delays of 0 to 900 s, and 0 to 120 s were tried | taken from the delays themselves |
| The age of a market in the simulation of pools could come from a record written after the limit. No figure changed by it | from the records there were by then |
| A look that ended a long pause during a beat was written down without the pause, so a process killed just then left a window called whole | the gap is always written with the look |
| A relation the source had dropped was used for up to a minute more and could hide a signal from a shadow run | the relations are read with every market |
| A store that could be read but not written counted as there, and markets were given up | asked by writing |
| A stall before the first read of a connection was taken for an empty queue, only with proofs on | counted from before the first subscription |
| A connection of another size, or one that kept bytes free, would have counted as one of 2,000,000 bytes. None has run so far | told apart by its credits and its outcome |
| A signal proven stored in time stood in one table as in time and in the next as "the end lies within the span", because that one judges the entry after it | the texts speak of the entry |
| The page called only the signals since the start of the service "received live" and did not say so | it says so, with the number before it |
| The page called a trigger missing at both moments independent of later evidence, and a row written during the run can be the reason | said without the conclusion |
| Tests were said to check every figure of the page, and 20 of 28 swaps passed them | one test writes down for every figure the field it comes from; all 28 fail now |

The review of the whole state at `05732dc` found these:

| What was wrong | Now |
| --- | --- |
| The 22 cases with a result on both sides were called those "both sides could have entered in time". Those are 64; the 22 also have a proven price for entry and exit. Entries without a proven exit were left out of the means without a word | both are said, and what the means would be if those stakes were lost |
| A clock set back while the first markets of a connection were subscribed was not noticed, and a proof could reach past the present, only with proofs on | the clock is watched from before the first subscription |
| A pause of up to 2 s and a slow trade together could be longer than the 3 s a proof keeps away, only with proofs on | only a whole second without a frame ends a pause, however short |
| An extended connection whose extension was never settled counted as one of 2,000,000 bytes. None has run so far | its own outcome says that it was extended |
| A shadow run kept counting an outage that was over when its last open signal was closed another way; one short fault later could end the run | over when nothing is left to end |
| A row written while the last look of a shadow run was being answered counted as lost | open: the look counts from its beginning |
| A clock set back while no shadow run lived left a time nobody read and nobody named | the first refused start writes it down, and the next one names the time |
| The page called the receipt of the last trade a check used the receipt of the signal | called what it is |
| 1,171 signals were said to be missing from the table of the steps, and 1,277 are | both groups are named |
| The median of the storing was given as a span between two different sets of signals and could run backwards | both of the same signals |

The review of the whole state at `0b61e94` found these:

| What was wrong | Now |
| --- | --- |
| 16 entries in time with another trade in the second of their exit were missing from the table of those who could not get out, without a word | counted, with a column of their own |
| Two pauses of less than a second and a slow trade together were longer than the 3 s, only with proofs on; so was a large frame of which half had come | no length of a pause is allowed for any more: a whole second without a frame, and the next wait right after it |
| The page called evidence stamped after the stated moment "after the decision", though all of it was there when the run began | called after the stated moment |
| The page called a window "proven in time" when it was proven by the decision, also by one after the validity had ended | called proven by the decision |
| A row written after the last look of a shadow run whose clock had been set back counted as lost, and a finished evaluation changed | open: what was set back is taken off the last look |
| The time a start names as left out began at the last mark, and a row stamped just before it and committed later lay outside | it begins 2 minutes earlier |
| The simulated orders of safety readings stopped with the last watch, and signals still waiting then were not read. No figure changed by it | they go on until the last signal is read or over |
| The list of what each strategy needs, in the data beside this document, asked for the history of wallets for C, which never looks at it, and not for A and D, which do | as the checks ask; a test ties the two |

The review of the whole state at `7829a99` found these:

| What was wrong | Now |
| --- | --- |
| The check for late trades reads trades from before the watch, and the simulation of another rule kept its recorded answer; windows were counted back from the receipt, not from the block. "Complete, at most" could be too low | open, and counted from the block. No figure changed: the check was open for 792 stored signals, and each of them had another open one |
| The list of procedures nobody outdoes did not say that only rows within 49 requests were compared | said, with those that need more |
| The page called "with a safety proof in time" what had been stored in time with an answer of the safety check, also a refusal | called what it is |
| The page set the number of compared signals above two tables, and only one of them holds these | says that the other counts every replayed signal |
| With several safety readings between two looks, a restart of the shadow run stored a decision a second time, and some made with less | only what follows the decision stored last is added |
| A start of the shadow run while another one ended was taken for a clock set back, and the next run named minutes as not watched that had been | told by the time it is then |
| A test said to cover every figure of the method left out the effect of a slower detection and the number of requests allowed | both are in it |
| Two of "four limits checked for each scenario" were never checked | the four that are |

The review of the whole state at `e84802d` found these:

| What was wrong | Now |
| --- | --- |
| The simulation sent all messages of a watch before the silence at its end, and let the rule for low yield count the same messages spread over that silence. It ended markets too late or never; the rows of S4, S9, S10, S13 and the plan moved, in both directions. The storm limit of a held market had the same fault | one course of messages for both; every row was simulated again |
| A watch cut off with its connection was continued like others with a similar flow over their whole time, silence included | over the same time |
| The list of procedures nobody outdoes did not name all rows it leaves out | named |
| When the first start after a clock set back came late, the next shadow run named a beginning for the time nobody watched that was too late | no beginning is named: nobody knows it |
| Rows written after a shadow run under a clock set back counted as lost by it | open |
| A start of the shadow run that was refused and tried again minutes later ended at its first beat | counted from the start that worked |
| After another period was chosen, the page showed the figures of the old one under the new button until the answer came, and for good when none came. Delays, data quality and inflow did so before this work, too | an answer stands only under the period it names |
| The page of a signal called a safety check that was read and refused a missing proof | called refused |
| A test did not notice when the storing of a later decision was taken for that of the first one | it does |

The review of the whole state at `067af20` found these:

| What was wrong | Now |
| --- | --- |
| The list of procedures nobody outdoes still said it left out the variants of the release, and had eight of them under the chosen rule in it | said as it is, and held to the data by a test |
| A clock set back during a later shadow run made rows written since count as lost by an earlier one that had ended whole | open |
| After a run was killed and the clock set back, a start in the last two minutes of the old lease took it for a living run and wrote nothing down | told down to 90 s, as far as a living run can have it |
| The page said the simulation spreads the messages of a watch evenly. It assumes that none came in the last 150 s of one that ended in silence | said on the page and above, as an assumption |
| The page called a group all candidates recorded or found, and did not say that 579 stored signals are in no group | named by what it holds; the number stands above the table |
| A second leap of the clock in one connection was ignored: after one forward and one back, proofs could name silence that lay ahead | every leap ends them at its own moment |
| A second in which the process itself was blocked counted as one without a frame, so a large message on its way could hide a trade behind it | it does not count |
| A connection still open was shown from its last extension and with the credits of that alone | from its first reservation, with all of them |

The review of the whole state at `5291953` found these:

| What was wrong | Now |
| --- | --- |
| The window of a simulated signal was counted back from its receipt in two figures of the data, and could begin before its watch. In the data only windows of 30 to 120 s moved, and no figure of this document | counted from the block |
| All rows that can be compared were said to be 98 | 101, held to the data by a test; the result is the same |
| A clock set back while a shadow run lived, which that run had told itself, was taken for an unknown one when the next start came too early: a proven loss became open, and the next run named no beginning for time that had been watched | what the run told is taken off; only more than that is unknown |
| The pages rounded a duration that is a bound to the nearest minute: 95 s left stood there as at least 2 min, and 626.7 s as at most 10 min | rounded towards its side, with its seconds |
| The page named the slowest stage of a signal "from there to the run", without saying from where | from the receipt of the last trade used |

The review of the whole state at `fb8180f` found this:

| What was wrong | Now |
| --- | --- |
| Of 1,535 stored signals 1,378 were said to have no safety reading. Readings are loaded for markets with live trades only, so for 350 of them nothing had been looked up | 1,028 of 1,185, the 350 named as not looked up; the same on the page |
| With proofs on, the recorded row of a watch ended where it was proven. On a connection with a frame in every second that was after seconds, with the messages of the whole watch: its length and every rate taken from it became wrong | the row stays as it is without proofs; the proven end stands beside it. Only if that cannot be stored is the row cut still |
| With proofs on, a frame counted as new although it had lain here unread for up to a second. Behind a large message that took 0.4 s, a waiting trade could lie in time called silent | only a frame read as it came is new |
| A simulation was said to give the least that running proofs would bring | an assumption with an error to both sides |
| The page left out a condition of two of its figures: the entry has to lie within the validity | named |
| A start refused for a clock that was set back could write over the last status of a run that ended in the same moment: a proven loss became open | it takes hold of the lease first, as every write of a run does |

The review of the whole state at `17f38bc` found these:

| What was wrong | Now |
| --- | --- |
| The worse condition "fewer markets" left out every second watch, not every second market: a market could stay without its earlier watches, and the checks that rest on them kept their answer | half of the markets that traded, with all their watches: S0 47 % instead of 49 % |
| With proofs on, a lost message or a leap of the clock still shortened the recorded row of a watch, or removed it | noted apart; the row stays as it is without proofs |
| The comparison of a shadow run with the operation called a signal missed that the operation stored long after: the history of a wallet, read later, had made one of an old trade. The number grew with time though it was called settled | stored more than 30 minutes after its trades were here: counted by itself (`stored_much_later`), missed by nobody |
| A signal a shadow run held to its end without a decision was stored as ended while nobody looked | `NEVER_DECIDED` |
| The page called a market watched for five minutes without a break one with a full window, though trades could be missing in it | says what was counted, and that it says nothing about missing trades |
| The page defined "within reach" without two of its conditions: the evidence was there before, and the entry falls within the validity | named, as in the two other definitions |

The review of the whole state at `1d2db49` found these:

| What was wrong | Now |
| --- | --- |
| A rule that watches otherwise was credited with unbroken windows that began before its own watch, from trades only an earlier watch had received (`signal_windows`, `provable_windows` at 30 seconds in the data, S10 within 49 requests 31.2 a day; no figure of this text) | its windows come from the trades since the start of the watch it drew; a market whose first trade of all came within it lacks nothing. S10 27.1 a day; from 60 seconds on nothing changed |
| In the evaluation of a shadow run a signal that arose later counted as found slowly if its trade was received just before the end of the window and written after it | what the run went through after the end counts for that as well |
| A clock put back between two readings at the confirmation of a subscription let a proof begin in the new time and go on in the old one | compared there too |
| The text said without exception that proofs take nothing from what is recorded | if the proven end cannot be stored, the row is cut there: said |

The review of the whole state at `6cd7934` found these:

| What was wrong | Now |
| --- | --- |
| A watch that ended with nothing proven, after its clock had been put back by more than its age, left the larger proofs written before in force | its last proof takes them back |
| A shadow run that read rows stamped before a clock was set back gave them latencies below zero and called their signals in time | told by the moments themselves and named apart |
| The text said that the next start always notices such a clock | not one that is refused for want of room: said |
| The page rounded shares that are at least so much to the nearest tenth: 96.875 % stood there as at least 96.9 %. So did the quantiles of bounds in seconds, before the page rounded them to their side | each to its side: 96.8 %. The bounds in the data of this report were computed before and are to the nearest tenth, and this text gives the nearest figure |
| A simulated window before a signal counted as full by the age of its watch, also with a trade missing in it | goes by the rule of the recorded ones. In the recorded data that changed no figure |
| When a connection ended for silence, 30 s in which nobody looked any more counted as recorded | assumed. Watches of 300 s with a trade: 13.3 instead of 15.9 a day for the size chosen, 14.2 instead of 16.7 and 12.9 instead of 15.4 for the two beside it. The choice is the same |
| Watches of a length were called full windows, here and in the data, though nobody had asked for missing trades | called long watches: `long_watches`, `recorded_long_watches`, `long_watches_300` |

**Known and left as it is.** These faults are in the capture that runs today and were there before
this work. Changing it needs an approval of its own:

- When the store refuses the trades of a running watch, the capture loses them and still records
  the watch without a gap, with proofs switched on as well. The same holds for a log that was cut
  off and for a message that cannot be read, but with proofs these are noticed.
- When the store fails while a connection ends, the connection is not closed and its reservation
  not settled. Its credits stay counted, so no limit is exceeded.
- A watch that ends before its subscription is confirmed is never unsubscribed. Its messages are
  paid for until the connection ends.
- A program that logs the bare word "success", or "failed: " and a text, is read as the end of an
  invocation. The trade of that message is lost, and the watch is recorded without a gap. How often
  this happens is not known.
- A recorded watch ends at the last frame, without the 3 s a trade may still be on its way.

## Tests for the mandatory cases

Files: C `test_causal_time.py`, M `test_evaluation_method.py`, B `test_connection_limits.py`, O
`test_shadow_run.py`, E `test_efficiency.py`, V `test_efficiency_evidence.py`, W
`test_watch_proofs.py`, D `test_wallet_discovery.py`, S `test_signal_review.py`, H
`test_intelligence_hub.py`, R `test_signal_rules.py`, `test_signal_store.py`, G
`test_shadow_guards.py`, K `test_capture_guards.py`, L `test_evaluation_guards.py`.

| Cases | Covered by |
| --- | --- |
| 1–5 silence, one active market, repeated silence, refused subscription, break | W repeated silence, dead connection, refused subscription; V nearly full window |
| 6–8 load, bytes used up, no further reservation | E every recorded message is paid for; W a connection goes on only with credits; V a held market ends by the yield rule |
| 9–12 day, month, UTC change, contradicting ledger | D an extension is bound by every cap, a contradicting ledger; V a new UTC day, the limit of a pause, without the ledger |
| 13–16 just before and at 300 s, a gap, a running watch | V a window is full at its length, the smallest gap; W a running watch proves its window |
| 17–20 decoder fault, late, double and unordered trades | W a trade that could not be decoded, the order of the rows; V a missing trade; E a row committed late |
| 21–23 safety missing, expired, later | V a reading counts only while it holds; E a reading is asked once |
| 24–26 SOL/USD missing, stale, later | E a dollar price needs markets traded against both; V what a strategy lacks |
| 27–28 dependent wallets, high score with a refusal | S cases that share a wallet; H refused and expired stay apart |
| 29–30 validity, LIVE and RECONSTRUCTED | E the boundaries of the validity; S a decision written long after |
| 31–33 look without news, restart, overload | S a look is taken when it is due; E a waiting signal survives a restart, a full queue |
| 34–36 digests, results, defaults | E the protocols in force; W by default nothing is written; E the watcher changes only with a policy |
| 37–40 run around the trigger, late commit, register, later class | E a market evaluation counts from the end of its run; S a creator learned later |
| 41–45 stored late, after validity, safety late, entry unreachable, window elsewhere | V reachable needs time, price and safety; E a signal stored after its end; V a full window elsewhere |
| 46–50 proven late, day change, planted control, same moment, no reference | V a window written after the decision; V the planted reading; E the same stamp in two sources, nothing is counted that nobody recorded |

Counter-proofs: each of these fails when its fault is put back: budget exceeded, gap accepted,
future evidence, early market evaluation, double count, safety in hindsight, changed strategy,
wrong LIVE class, impossible entry, changed default.

Added in the second round:

| Cases | Covered by |
| --- | --- |
| decision before evidence, estimate, bounds of a run, equal stamps | C |
| later evidence, planted cases, judging again | C, M |
| groups that add up, executable against priced, obstacles | M |
| scenario within the approved requests, open checks | E, V |
| reservations: settled once, not reused, midnight, restart, contradicting ledger | B, D, W, `test_provider_budget.py`, `test_wallet_operation.py` |
| frames: limit, fragments, a cut connection, bytes read ahead | B |
| frames: a refused message, closing in a flood, a limit that cannot be set | B |
| shadow: isolation, restart, lease, failing store, guards, one row each | O |
| shadow: a market never readable, faults in a row, a hung read, the storing of each decision, late readings, the end of a window | O |
| shadow: one failure after a long wait, a market that fails while it trades, one end for each signal, a hung store | O |
| the rule of the holdout and its parameters, wide bounds, unknown venue, a trade between two watches | M, E |
| what the reviews found in the evaluation, one test each | M, C |
| third round: the limit of the data, outages, prices of the earlier half, histories, the frozen rule | M, V, E |
| third round: proofs to the last frame, credits saved up, a lost market, limits of a connection | W, D, B, `test_wallet_operation.py` |
| third round: room, failures that are over, late decisions in a shadow run | O |
| second review of the third round: clock, slow source, one market alone, the end of a shadow run | G |
| second review of the third round: lost messages, leaps, slow commits, distance of extensions, restart | K |
| second review of the third round: limits of each read, halves, requests, time since the service, the hub | L, M, V |
| the figures of this document against its data | M |
