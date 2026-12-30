# Intelligence efficiency and realtime

What the observation gets for its credits, when a signal could be known, decided and acted
on, and what other rules would change. Everything operative here is **off**. Merging changes no
running process: the discovery takes a policy, a proof store or an extension only from a
caller, the ledger gate a plan only from a caller, and no caller gives one.

Every figure carries its class. MEASURED: recorded by the operation. REPLAYED: the recorded
arrivals run again through the same strategy code. SIMULATED: days drawn from recorded
watches under other rules. ESTIMATED: a bound put in place of a moment nobody recorded.
UNKNOWN stays UNKNOWN.

Recording: 28 December 2026 08:31 UTC (first watch ever recorded) to 30 December 10:00 UTC,
49.5 hours. Windows of 72 hours and 7 days hold only these hours and say so.

Data: [`data/intelligence-efficiency.json`](data/intelligence-efficiency.json) (all aggregates),
[`data/intelligence-efficiency-scenarios.csv`](data/intelligence-efficiency-scenarios.csv)
(every scenario, variant and sensitivity). No wallet, mint or signal key is in them.

## Result in short

- **Fast detection is the clear gain.** Replayed, all signals of A to D are stored within their
  validity (median 3.2 s after the event); in operation 12.6 % of A, 6.7 % of B, 11.5 % of C.
- **More of the day can be watched for the same credits**, 80 % instead of 36 % simulated. It is
  **not** more evidence: usable trades fall by 16 %, full windows before a signal fall, and
  none of the few complete candidates survives the rule. Such a rule needs its own trial.
- **No signal qualifies**, in operation or in any replay, at any delay. After costs A to D are
  negative on average from every starting point with more than two cases.
- D and E cannot be decided from local data: no SOL/USD, no 24 hours of one market.

## Parts

| Part | Module | Runs today |
| --- | --- | --- |
| Observation states, coverage, baseline | `efficiency/observation.py`, `baseline.py` | command, hub view |
| Windows before a signal | `efficiency/windows.py` | command |
| Time model, executability | `signals/timing.py` | hub view, signal page |
| Way T0 to T8 | `efficiency/stages.py` | command |
| Event-driven detection A to E, its replay | `efficiency/detect.py`, `replay.py` | nowhere / command |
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
python -m src.solana.efficiency.cli report --hours 72 --out FILE --csv FILE   # 2.5 minutes
```

Every connection of the command is read only twice: by the session default and by each
transaction. `--out` never overwrites. With `SOLANA_EFFICIENCY_REPORT=FILE` the hub shows the
stored report; without it the hub says that there is none.

## Definitions

| Word | Meaning |
| --- | --- |
| Time coverage | share of the time with a connection to at least one market, also a silent one |
| Market coverage | markets watched, of those registered |
| Trade coverage | share of all trades: UNKNOWN, how many there were is recorded nowhere |
| Full window | one unbroken stretch: confirmed subscription and no missing trade (WATCH), or every trade continues the reserves of the one before (CHAIN) |
| Window of a signal | the stretch that ends with its trigger. A full window at another time does not count |
| Provable at the decision | the rows of the proof had been written, plus one second for the commit, strictly before the decision. In operation the moment of reading is not recorded: the stamp of the decision is its upper bound |
| Complete | every check answered; `refused` is a valid answer |
| In time | decided and stored within the validity (A to C 120 s, D 600 s, E 900 s) |
| Temporally possible | an entry 30 s after storing lies in the validity and the market was still watched. Price and safety are not checked |
| Reachable | in addition a proven price and a valid safety reading |
| Independent | signals that share a wallet, group or token are one case |

## Baseline (measured)

| Window | Time | Market hours, with trades | Markets | 300 s | Credits | Budget pause |
| --- | --- | --- | --- | --- | --- | --- |
| 1 h | 6.5 % | 0.3, 0.1 | 10 | 0 | 82 | 52 min |
| 6 h | 27.9 % | 5.8, 2.1 | 146 | 1 | 492 | 4.2 h |
| 24 h | 33.2 % | 27.6, 10.7 | 571 | 16 | 1,968 | 15.6 h |
| 72 h and 7 d (49.5 h recorded) | 34.6 % | 57.9, 22.2 | 1,210 | 31 | 4,305 | 31.3 h |

- 24 hours by markets at once: none 66.8 %, one 1.8 %, two 1.6 %, three 9.0 %, four 20.7 %.
- 571 of 77,552 registered markets were watched (0.7 %): 470 first seen that day, 101 known,
  225 watched more than once. Technical breaks: 15 s.
- **What stops the discovery** is the hourly release (23 pauses, 54,000 s) and once a rest of 32
  credits, too few for a connection of 41. Month, billing period and ledger day never bind.
  The status `WAITING_FOR_BUDGET / BUDGET:WORST_CASE_GUARD` of the controller belongs to the
  wallet enrichment, not to the discovery.
- 1,107 of 4,305 credits went to connections that ended by silence (26 %).

Windows by market (72 h): 30 s 1,123, 60 s 1,042, 120 s 770, 300 s 31, 600 s 7, 900 s 2, 1,800 and
3,600 s none of 1,210.

Signals with the 300 seconds directly before them (72 h):

| | Operated: signals, full, provable | Replayed fast: signals, full, provable at decision |
| --- | --- | --- |
| A | 588, 7, 7 | 312, 7, 7 |
| B | 250, 9, 9 | 164, 9, 8 |
| C | 92, 6, 6 | 68, 6, 6 |
| D | 265, 2, 2 | 169, 2, 1 |

600 s: 3, 2, 3, 1. 3,600 s: none. The usual cause is that the watch began inside the window, not
that a proof was late.

Per 1,000 reserved credits (24 h, signals received live): 161.6 candidates in 44.7 markets, 1.5
with every check answered, **0 complete and in time**, 40.1 decided in time, 7.1 with safety in
time, 0 qualified. Per credit: 0.84 market minutes, 0.008 full 300 s windows, 0.46 new
wallets, 1.14 usable trades.

## Running watches as evidence

Today a watch is recorded when it ends. So the answers for the running system are:

1. A running watch is not evidence before it ends. 2. Its row is the only proof of silence.
3. Decisions of A to C do not wait for it: they ask the reserve chain of the trades. 4. D and E
read watch rows for hours and steps; 156 of 180 D signals used rows written only after the
signal. 5. None of their checks changes when those rows are left out: every D signal fails on
other grounds. 6. A stored verdict is never changed by a later proof. 7. Two transactions
with equal stamps have no provable order; equal counts as not yet there.

`watchproof` writes, for a running watch, the time up to its last received frame. Nothing is
proven before the subscription is confirmed, by the clock alone, over a gap, or after a trade
that could not be decoded. The stamp is taken after the trades it speaks of were written. A
decision may use it only strictly after stamp plus one second. Its table exists only in test
databases: **no migration of an operative store is part of this.**

Effect on the recording: at the first decision it adds little (of 33 full 60 s windows of B
signals, 27 instead of 24 are provable), and no 300 s window, because the fast decision
comes before the next flush. It helps with a second decision inside the validity
(`redecision` in the proposed protocols): then every full window is provable.

## Time model

An entry starts at the latest of: evidence available, decision made, decision stored. A row
is available when a read returned it; else at the end of the run that wrote it; else at its
stamp plus the longest its writer takes; else UNKNOWN. A moment exactly at the end of the
validity still counts.

`ON_TIME`, `LATE`, `EXPIRED_BEFORE_DECISION`, `EXPIRED_BEFORE_PERSISTENCE`,
`INSUFFICIENT_TIMESTAMP_EVIDENCE`, `UNEXECUTABLE`, `RECONSTRUCTED` stand beside the stored mode,
which is never changed.

Look-ahead found in the stored data (audit of 896 signals): the market evaluation of 6 of 181
signals became readable only after the trade was received, because its stamp is the start of
its run; watch rows as above; safety 0 of 121; launch records not used. **Verdicts changed by
leaving it out: 0.** The stored rows stay as they are.

A planted reading from the future is found: the control passes up to a lag of 4 s and turns
UNKNOWN after it. Under added delays of 0 to 120 s no signal qualifies at any lag.

## Detection

| T0 to T6, live signals | Operated n, P50, P95, in validity | Fast (simulated) n, P50, P95, in validity |
| --- | --- | --- |
| A | 119, 437 s, 923 s, 12.6 % | 354, 3.2 s, 4.2 s, 100 % |
| B | 60, 441 s, 861 s, 6.7 % | 191, 3.2 s, 4.2 s, 100 % |
| C | 26, 439 s, 882 s, 11.5 % | 80, 3.2 s, 4.2 s, 100 % |
| D | 64, 29 s, 57 s, 100 % | 196, 3.2 s, 4.2 s, 100 % |
| E | no signal | no signal |

The wait is the research run every 900 seconds, which stays as it is. The replay assumes 0.5 s
until a row can be read, a poll every 0.5 s and 0.15 s of computing. T7 and T8 (interface,
screen) are recorded nowhere. It uses the strategy code unchanged; every difference to a full
look back has a named cause. A shadow run has to confirm it under load.

## Entry and results after costs (exploratory)

Reachable 30 s after storing (802 of 1,546 stored signals, those the replay also found):
operated A 2, B 0, C 1, D 8; fast A 33, B 22, C 9, D 20 of 354, 191, 80, 196. In the way stand a
missing safety reading and a missing price.

Mean net result, entry 30 s after the start, exit 60 s later, primary costs:

| | Existing calculation | Fast decision, 90 % interval | Actual decision |
| --- | --- | --- | --- |
| A | -9.9 % (93) | -8.1 % (92), -15.0 to -1.3 | 2 cases of one token |
| B | -10.6 % (81) | -9.7 % (83), -13.6 to -5.9 | 2 cases |
| C | -11.8 % (30) | -12.3 % (30), -21.5 to -5.3 | 1 case |
| D | -11.3 % (79) | -11.2 % (84), -15.6 to -7.1 | -10.1 % (33), -14.8 to -5.8 |

Counting unresolved exits as lost, the fast decision comes to -15 to -18 %. **Speed makes
signals checkable in time; it does not make them profitable.** A, B and D share trades and
wallets. No delay and no threshold was chosen by these figures.

## Scenarios (simulated)

One day at the unchanged 2,000 credits, 40 days each, drawn from the later half of the
recording. Parameters come from the earlier half alone.

| | Rules | Credits, connections | Time, 90 % of days | Hours, with trades | Usable trades | 300 s watches, wholly recorded | Signal windows, provable | Decided in time, per 1,000 | Complete in time | Temporally possible |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S0 | as it runs | 1,968, 48 | 36 % (31–41) | 34, 10 | 1,766 | 15, 11 | 5.6, 0.2 | 91, 46 | 0 | 30 |
| S1 | refill after silence | 1,968, 48 | 37 % (33–43) | 35, 11 | 1,904 | 16, 12 | 4.2, 0.1 | 103, 52 | 0 | 34 |
| S2 | connections of 1 MB | 1,995, 95 | 42 % (36–49) | 39, 11 | 1,833 | 12, 9 | 3.0, 0.1 | 103, 51 | 0 | 30 |
| S3 | release spread over the day | 1,968, 48 | 36 % (31–41) | 34, 10 | 1,766 | 15, 11 | 5.6, 0.2 | 91, 46 | 0 | 30 |
| S4 | low-yield markets make room | 1,968, 48 | 65 % (54–74) | 60, 17 | 1,474 | 52, 14 | 3.7, 0 | 113, 57 | 0 | 50 |
| S5 | two markets | 1,968, 48 | 27 % (22–32) | 13, 4 | 820 | 8, 6 | 4.2, 0.2 | 38, 20 | 0 | 14 |
| S6 | safety by urgency | as S0 | as S0 | as S0 | 1,766 | 15, 11 | 5.6, 0.2 | 91, 46 | 0 | 30 |
| S7 | fast detection | as S0 | as S0 | as S0 | 1,766 | 15, 11 | 5.6, 4.9 | 218, 111 | 2.9 | 110 |
| S8 | half for known pools | 1,974 | n/a | 43 | n/a | n/a | n/a | n/a | n/a | n/a |
| S9 | S1, S2, S4, S7 | 1,906, 91 | 80 % (75–84) | 56, 17 | 1,481 | 42, 12 | 2.2, 2.2 | 393, 206 | 0 | 157 |
| S10 | S9 with a reserve | 1,677, 80 | 70 % (64–74) | 49, 15 | 1,321 | 37, 10 | 1.9, 1.9 | 346, 206 | 0 | 138 |
| S11 | running proofs | as S0 | as S0 | as S0 | 1,766 | 15, 11 | 5.6, 0.2 | 91, 46 | 0 | 30 |
| S12 | S7, proofs, true availability | as S0 | as S0 | as S0 | 1,766 | 15, 11 | 5.6, 5.6 | 218, 111 | 2.9 | 110 |
| S13 | S9, proofs, safety by urgency | as S9 | as S9 | as S9 | 1,481 | 42, 12 | 2.2, 2.2 | 393, 206 | 0 | 157 |

S3 halves the longest pause (54 to 29 minutes) and changes nothing else. S13 stops a market whose
first 75 messages hold under 10 % trades, three slots, refill after 90 s, 1 MB.

**The model is optimistic** by 1.11 in time coverage (S0 against the same hours) and too low by
0.8 to 0.87 in usable trades. The targets use the lower end of the days divided by 1.11: 50 % and
60 % SIMULATED_REACHED (S9, S13), 70 % only by the mean, 80 % not reached. None is an
operative value.

### What the choice of S13 is worth

- It was chosen by time coverage and full windows, as the order asks. By the same recording it
  loses the complete candidates: 7 signals in 6 watches; the rule ends 4 of these watches
  before the signal, among them all of the later half.
  Neighbours keep some (`Y75_5_S3` 5.1, `Y150_10_S3` 5.6 a day, at 79 and 73 % time). Seven signals are
  too few to choose by, and choosing by them would be choosing the outcome. **So S13 is a
  candidate for a trial, no recommendation to switch.**
- **The rule of choice was changed after both halves had been seen**, from usable trades to
  coverage and windows: heavy tails made the first one follow chance. The old one is kept as
  the variant `goal:TRADES` (55 % time, 2,038 usable trades, 43 windows).
- 30 % more bytes per message: 68 %; 30 % fewer: 84 %; three times the breaks: 74 %; the earlier
  half: 76 %. Four slots: 73 %.
- Release: hourly, quarter-hourly, five-minute, continuity, carry-over within 1 point; even,
  reserve and adaptive release 7 to 20 points less. Today's hourly release is as good as any.
- Guaranteed 300, 600 or 900 s from the start: 52 to 59 % time. They fill windows mostly of
  silent markets. After three trades: 73 to 74 %.
- One to four slots, sizes 0.25 to 2 MB with and without extensions: see the table file.

### What an independent review corrected in this model

An independent review of the code found that the draw by chance was recognised by age. It
spares too few watches from the rule. Why a market was picked is not recorded, but that draw
always takes the smallest hash of all markets, so its watches lie in the lowest 0.5 % of the
keys: 25.1 % of all watches, where the rotation gives 25 %. The review also removed windows made
of assumed time from the choice, proofs known only later, and unpaid messages between the end
of a watch and its last message. S13 fell from 84 to 80 % of the time and from 2,118 to 1,481
usable trades.

### Limits

Watches are drawn repeatedly. Supply: about 19,500 new markets a day against about 1,500 fresh
watches, and 1,053 rested ones ready; that further watches are as good is not shown. Messages are
spread evenly over a watch; bursts are not recorded. The single slot for Mayhem markets and
the rest after a low yield are not modelled. A signal keeps its distance to the start of its
watch, so longer holding cannot make new windows before signals here.

### Selection bias

The rules see only what the connection showed, never a result. The draw by chance keeps its
place in every rotation and is ended only by today's rules (`WatchPolicy.spares`), in the
capture and in the model. Its share falls from 25 to 17 % of the watches. Results of the
other watches hold for watched markets, not for all launches. The refill after silence
ends all slots alike.

## Budget safety

- One reservation covers the whole byte limit of its connection. An extension is a further
  reservation asked for **before** the bytes are used up, under every cap of a new connection.
- The approval of a day counts requests as well: `2,000 // 41 + 1 = 49`. Extensions of 11 credits
  would have stopped there, long before the credits. `DiscoveryLedger(smallest=...)` raises
  the number of requests, never the credits. Activation needs an approval that says so.
- A plan can only refuse earlier than the day limit. Contradicting or missing ledger: no release.
  A new UTC day starts from its own reservations; nothing is carried over a day.
- Each reservation is settled on its own; a fault with one leaves no other open.
- `margin_bytes` ends a connection 16 KB early. One larger frame could still pass, as today.

## Safety readings

88 readings in 72 h (80 PASS, 8 FAIL), 4 repeated, 30 used by a signal. Of 1,546 stored signals 98
had a valid one before them, 33 got one within the validity, 6 too late, 20 had an expired one,
1,389 none. Simulated at 100 credits a day for the 170 undecided signals:

| Order | Credits | Before the signal | In the validity |
| --- | --- | --- | --- |
| newest first (today), by urgency | 300 | 63 | 96 |
| newest, spread over the day | 242 | 47 | 70 |
| by urgency, spread | 242 | 43 | 82 |
| only for an open signal | 96 | 18 | 96 |

On demand reaches as many in time for a third of the credits. None of them becomes complete by the
reading alone.

## What each strategy lacks

| | Complete | Bottleneck | Credits for one window |
| --- | --- | --- | --- |
| A | 1 of 354 | safety, program, limits (89 % unknown) | 8 |
| B | 3 of 191 | the same (85 %) | 8 |
| C | 3 of 80 | the same (83 %) | 8 |
| D | 0 of 196 | USD values and volume, all unknown; every market too young | 2,381 |
| E | no signal | not determinable | 2,381 |

SOL/USD: NOT_DERIVABLE. Four markets traded against a dollar token, none also against SOL. It
stays UNKNOWN and is never filled in. Established pools over 24 h: 5 pools 4,434 credits, 10 8,869,
20 17,738, 50 44,345; half of today's budget carries one pool. Their accounts show prices, not
traders.

## Resources

| | Measured on the live store, read only |
| --- | --- |
| Idle poll | 3 queries, 1 ms |
| Last hour | 4 markets, 0.14 s |
| Backlog of 24 hours | 245 markets in 9.6 s, 25 a second, 6.4 s CPU, 48 MB more memory |
| One market | 18 queries, 20 ms median, 155 ms at most |
| Queue | 500 markets, then the mark waits; nothing is skipped |
| Writes | none; findings stay in memory |
| Report command | 2.5 minutes, 4 processes |

A shadow store would take about 39 MB per 1,000 signals. Running proofs: at most one row a watch
and 60 s, more with trades. Free disk was 50 GiB; the reserve is 40 GiB. The forecast of PR #204
has to be repeated before any change of the capture.

## Activation, one approval each

No step is taken here. **An uninterrupted switch of the controller is not proven**: launches are
missed for the seconds of a restart. In a budget pause no watch is open, so none is cut off. Two
controllers must never run at once: both would reserve and write.

| # | Mechanism | Needs | Benefit | Cost, worst case | Switch | Way back |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Refill after silence | trial phase | small, simulated | none, day limit | controller | old checkout |
| 2 | Reservation size, extensions | trial phase, approval with more requests | with 4 | none, day limit | controller | old checkout |
| 3 | Other release | nothing gained | shorter pauses | none | controller | old checkout |
| 4 | Market selection | trial phase, comparison kept | time doubled, usable trades -16 %, simulated | none, day limit | controller | old checkout |
| 5 | Running proofs | migration of the wallet store | few windows, simulated | none; rows | controller | leave table unused |
| 6 | Fast detection | own store and sink | 2.4 times decided in time | none; under 0.2 % of a core | none, a new process | stop it |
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
  the free disk nears the reserve.
- **Proof of success** after seven days: coverage, credits, in-time share and usable trades against
  the same figures of the week before, by the measured baseline and not by the simulation.

## Research integrity

The seven digests in force are unchanged (`verify`, and a test). `wi-research-2`, `wi-exit-2` and
`si-rules-2` are proposals, not frozen; they differ only in moments, never in a threshold. No
look was taken, moved or repeated, no stored verdict changed, no filter loosened.

## Tests for the mandatory cases

Files: E `test_efficiency.py`, V `test_efficiency_evidence.py`, W `test_watch_proofs.py`, D
`test_wallet_discovery.py`, S `test_signal_review.py`, H `test_intelligence_hub.py`, R
`test_signal_rules.py`, `test_signal_store.py`.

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

Counter-proofs: each of these fails when its fault is put back: budget exceeded, gap accepted, future
evidence, early market evaluation, double count, safety in hindsight, changed strategy, wrong
LIVE class, impossible entry, changed default.
