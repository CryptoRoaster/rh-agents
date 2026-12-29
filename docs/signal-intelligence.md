# Signal Intelligence (RH-SIGNAL-INTELLIGENCE-01)

Which potential signals arose, why each was kept or refused, and what it would
have earned after costs. It observes, computes, documents and simulates. It
places no order, signs nothing, asks no provider and grants no release;
`trade_release` stays `NOT_GRANTED`. "Nothing qualifies" is a valid state.

| | |
| --- | --- |
| Code | `backend/src/solana/signals/` |
| Store | own database, `SOLANA_SIGNAL_DATABASE_URL`, schema `solana_signal_intel` **v1** |
| Source | wallet memory, `SOLANA_WALLET_DATABASE_URL`, READ ONLY transactions |
| CLI | `python -m src.solana.signals` |
| API | `GET /api/solana/signal-intelligence/*` (read only) |
| Page | `/solana/signal-intelligence` |

## Place in the system

```text
wallet memory (trades, watches, security, hints) --+
strategy research (frozen A, B, C)  ---------------+--> run --> signal store --> API --> page
Market Intelligence (contract 1, optional) --------+
```

- The store is its own database. No migration of the wallet memory, no lock a
  capture uses, no write to a source. If this part fails, the captures go on.
- **Market Intelligence** is read through `rh-market-intel-contract/1`
  (`marketport.py`), as merged with PR #198. Where its tables are missing, have
  another version, hold no evaluation from before the signal, or one older than 15
  minutes, the checks that need them stay `UNKNOWN`. There is no second registry
  here.
- Every candidate carries its provenance: source, block time, moment it became
  available, moment it was computed.

## Strategies

| | Rule | Origin |
| --- | --- | --- |
| **A** | first buy of a wallet with at least 3 closed positions and a positive net | frozen research, unchanged |
| **B** | 3 presumably independent buyer groups in 60 s | frozen research, unchanged |
| **C** | first of the patterns C1 to C6, never who trades | frozen research, unchanged |
| **D** | 3 groups in 10 min, 2 of them with a proven record, rising volume, established market | new hypothesis |
| **E** | repeated buys of independent groups over 60 min, moderate price move, established market | new hypothesis |

"Established" means at least 24 h old, 100,000 USD liquidity, active in 20 of 24
hours and 10 of 12 five-minute intervals. A value that is not proven is unknown,
not false.

B is also computed on a grid (2, 3, 5 groups; 60 to 900 s), and with the
conspicuous group counted once, by wallet, or left out. The grid is exploratory.

The grid groups wallets by the relation hints known **today**, not by those known
at the signal. It compares ways of counting; it proves nothing.

## From trigger to state

`OBSERVED → UNDER_REVIEW → WAITING_FOR_EVIDENCE → PAPER_SIGNAL → PAPER_OPEN →
PAPER_CLOSED`, or `REJECTED`, `EXPIRED`, `INVALIDATED`, `UNRESOLVED`.

- **Mandatory checks** (`gates.py`) fail closed: anything but `PASS` keeps a
  signal from qualifying. No score lifts one.
- **Score** (`scoring.py`): 15 market, 20 wallets, 15 consensus, 15 confirmation,
  15 history, 10 reward, 10 execution. A part that does not apply to a strategy
  leaves the maximum; missing evidence earns nothing. It orders signals and is
  not a probability.
- **Expected value** (`expectancy.py`): the mean net result of earlier cases of
  the same strategy that had *ended* before the decision, winners and losers
  alike, with a 90 % interval resampled by token.
- **Known at the time.** A decision reads only what had become available by then:
  trades, launch, creator, security readings. Something imported later cannot
  improve it, and cannot move the entry of a signal that was already decided.
- **In time.** A signal whose evidence is complete only after `valid_until` is
  `EXPIRED`, not a paper signal.
- **Decisions are immutable.** Later evidence adds a row; it never edits one.
- **Ten agents** (`agents.py`) are fixed rules over the same evidence, not a
  language model. SENTINEL blocks; COMMANDER decides; none of them can release.

## Outcomes and costs

Entry after the delay, at the then proven market state; exit by one of 15 rules.
A price counts only where the recorded reserves prove it. Where they do not, the
result is `UNRESOLVED`: counted, shown, and also priced as a total loss, never as
zero. Deducted once each: trading fee, creator fee, impact, slippage, network and
priority fee, failed attempts. Slippage (1 %, stress 2 %), failed attempts and the
adverse case (tip, account rent, wider slippage) are assumptions; the reserves
and fees are recorded.

Primary case, fixed beforehand: 30 s, 0.10 SOL, standard costs, exit after 60 s.
Everything else is sensitivity.

**Refused signals are followed as well** (`rejections.py`): loss avoided,
possibly missed, professionally required, undecidable, no data. A later rise does
not make a failed security check wrong.

**Books** (`portfolio.py`): 1 SOL per strategy, at most 10 open positions, one per
token. The combined portfolio is its own simulation, never the sum.

## Statistics

- One case per token and 15 minutes; intervals resample tokens, not signals.
- Overlapping cases (shared wallets or groups) form one cluster, however they are
  connected.
- Two samples that are never mixed: `secure` (security proven at the moment the
  entry counts from) and `research` (all).
- Baselines: no entry, random entry, momentum, unfiltered copying, weak wallets,
  first secure moment. Benjamini-Hochberg over everything looked at.
- Stages: insufficient data, exploratory, candidate, forward testing, validated,
  failed, degraded. Only the forward sample can validate: 150 positions in 60
  tokens on 20 days, at most 20 % unresolved, interval above zero and better than
  the comparison group of the same span. A to C keep the forward sample of Strategy
  Research; D and E start theirs with `freeze`.
- **Planned looks.** D and E are judged 24 h, 7 days and 30 days after the freeze,
  each time once and stored in `si_verdicts`. Only the last look decides. Only
  signals that passed every mandatory check and were recorded live count. A decision
  written more than ten minutes after its moment is a reconstruction, also when the
  signal itself was seen live. A look waits up to a day for markets that failed to
  compute, and stores how many it went without.
- After a confirmation each further 30 days are looked at once. They can only take
  the confirmation back.
- A hypothesis is identified by the digest of everything that decides it, the rules
  version included. Changed rules are another hypothesis with its own sample.

## A change that was made after looking at data

The manipulation check first used the strategy's own window (60 s for A and B). A
test fixture showed that a single buyer is always "dominant" there. The window
became `MANIPULATION_WINDOW = 300` s, before any hypothesis was frozen on the
operating database.

On the recorded copy this changed the picture: with the short window four signals
had qualified (A 2, B 1, C 1), all four with a loss; with 300 s none qualifies,
because the five minutes before a signal are rarely proven without a gap. The rule
was not chosen for its result, but whoever reads the zero should know this.

## Findings of the independent review

Two reviewers read the code without the author's conclusions. What they found and
what was corrected before the first deployment, each with a regression test in
`test_signal_review.py` or `solana-signals.test.tsx`: validation counted cases that
had not passed the checks; it could be repeated until it fitted; security was taken
from the signal instead of the entry; a live decision could use trades imported
later; one broken market stopped all others; creator checks passed without proof;
signals qualified after their validity. In the page: hidden filters, a search that
swallowed characters, comparisons of mixed samples.

A third reader checked these corrections and found twelve more points, also
corrected and tested: a creator who sold between the trigger and a later decision
was overlooked; a creator sale imported after the entry removed the case from the
sample, which selects by the outcome; a decision made up after an outage counted as
live; a planned look could be taken without markets that had just failed; results of
earlier rules were shown as current; a service started during a pass by hand stayed
away. None of this changed a figure on the recorded copy. `rules.REVISION` is 3
since.

## Differences from Strategy Research

Over the 856 recorded research signals of A, B and C, the replay reproduces all 433
entries the research had proven, and 263 of 264 exits. Here a recorded account
reading may also prove a state, as in the exit research. That explains the one
other exit, and why 46 entries and 56 exits the research leaves open are proven
here.

## Limits

- The recording covers a selection of markets, mostly new launches on the bonding
  curve. PumpSwap trades, social data and USD references are largely missing, so
  D and E can hardly pass their checks today.
- Wallet groups are presumed. No hint is no proof of independence.
- Market phase is mostly unknown, for lack of trades.

## Operation

The passive observation is permanent, revocable and **off until an operator
activates it**. Nothing here is installed or started by a merge.

```bash
cd backend
uv run python -m src.solana.signals migrate                 # creates the store's schema
uv run python -m src.solana.signals run                     # one pass
uv run python -m src.solana.signals freeze --operator NAME  # D and E: forward sample begins
uv run python -m src.solana.signals activate --operator NAME --confirm DIGEST
uv run python -m src.solana.signals serve --stop-file PATH
uv run python -m src.solana.signals revoke --operator NAME
```

`status` names the digest to confirm. An activation binds the rules: changed rules
need a new one. `ops/signal-intelligence/` holds a launchd template and its start
script; the script passes the two database settings on and no provider key.

The service holds one lock (a second instance ends), beats every 30 s, works from
checkpoints per market, waits with 5 to 300 s pauses when a database is away, and
ends on `revoke`, a STOP file or SIGTERM. It recomputes only markets with new
evidence. Times are stored in UTC and shown in Europe/Berlin.

Without `SOLANA_SIGNAL_DATABASE_URL` the API answers "not set up" and the page
shows exactly that, with no sample values.

## Performance

Measured on 2026-12-29 on an Apple computer with 18 cores and a native PostgreSQL
17, through the API without a network, median of five reads. The rows are copies of
recorded signals under new keys, in databases of their own.

| Page or step | 10,770 signals | 101,238 signals | 1,001,610 signals (list only) |
| --- | --- | --- | --- |
| Overview | 17 ms | 98 ms | 587 ms |
| Table, any sorting | 4 ms | 26 ms | 122 ms |
| Table, last page | 9 ms | 70 ms | refused, offset above 1,000,000 |
| Table, filtered | 2 ms | 12 ms | 109 ms |
| Search | 4 ms | 19 ms | 119 ms |
| Radar | 5 ms | 26 ms | 131 ms |
| Pipeline | 4 ms | 12 ms | 70 ms |
| Refused signals | 10 ms | 33 ms | 136 ms |
| Detail | 3 ms | 3 ms | 3 ms |
| Scenario | 9 ms | 15 ms | 8 ms |
| Performance, stored period | 1 ms | 1 ms | 1 ms |
| Database size | 207 MB | 1.7 GB | 1.0 GB, list table only |
| Full evaluation | 18 s, 1.0 GB memory | 125 s, 3.3 GB memory | not measured |

The evaluation takes at most the newest 20,000 cases per strategy and says so when it
cuts. In the third column only the list table was filled, so its detail and scenario
rows say nothing about a full store of that size.

**Extrapolated, not measured:** a full store with a million signals would take about
17 GB. The recorded copy produced about 135 signals a day; at that rate 10,000 are
reached after some ten weeks and 100,000 after two years. Before that point the
evaluation should become incremental.
