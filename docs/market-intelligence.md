# Market Intelligence

Older, liquid, steadily traded Solana tokens beside the fresh launches: which markets
exist, which of them are worth observing, which wallets trade there and what the
frozen strategies did in each market class. Dashboard: `/solana/market-intelligence`.

Nothing here trades, signs, or calls a provider by itself. `trade_release` stays
`NOT_GRANTED`.

## Layout

| Part | Where |
| --- | --- |
| Rules, classes, score, risk, evaluation (pure) | `backend/src/solana/markets/` |
| Tables, schema `solana_market_intel` v1 (additive, own version table) | `markets/sql.py`, `markets/persistence.py` |
| Register of tokens and pools from existing data | `markets/register.py` |
| One local pass, resumable, one lock; one unreadable market stops no other | `markets/runner.py` |
| Continuous service, own process, own lifetime lock taken before anything is sent | `markets/service.py`, `ops/market-intelligence/` |
| Read-only API, nine GET routes | `markets/views.py`, `solana/api.py` |
| Market directory adapter and its only network port | `markets/adapters/geckoterminal.py`, `src/markets/geckoterminal/solana_port.py`, joined in `ops/market-intelligence/serve.py` |
| Observation simulation and cost scenarios | `markets/simulate.py`, `measure.py`, `scenarios.py` |
| Strategies per market class | `markets/segments.py`, `hypotheses.py` |

The new schema lives in the wallet database because every figure is derived from it.
The wallet schema stays at its own version: the running controller insists on exactly
that version. There are no foreign keys between the two.

## Data rules

- A 5-minute interval is ACTIVE (a trade is recorded), SILENT (observed throughout, no
  trade), PARTIAL (observed for a part, no trade), UNOBSERVED, or BEFORE_START. Only
  SILENT is proven inactivity.
- Every class test answers yes, no or open. `10 of 12` is open while unobserved
  intervals could still make it true.
- Evaluation is as-of: a value counts from the moment it was known. Late data changes
  later evaluations, never stored decisions.
- Token age, pool age and own observation time are three fields. Tokens are merged by
  mint, never by symbol.
- USD needs an attested reference at most 15 minutes old. Without one USD liquidity is
  unknown and the page shows SOL.
- A liquidity reading counts for 60 minutes, a passed security check for 15 minutes.
  A market is judged again when such a value ends, also without new data.
- A token traded in several pools is never silent because one of them is, and one
  pool's directory volume is then a lower bound. Our own reading of a pool wins over a
  directory's statement about it.
- The page marks lower bounds with `≥` and unobserved values with `–`, never with zero.

## Classes (`mi-rules-1`)

Older and liquid: >= 24 h, >= 100,000 USD. Steady: >= 10 of the last 12 completed
intervals. Persistent: older and liquid, >= 20 of 24 hours, steady. Established: >= 7
days, >= 250,000 USD, >= 6 of 7 days, currently active. Volume spike: >= 50,000 USD in
the hour within <= 4 active intervals. A stricter steady variant also asks for 10,000
USD and a minimum of participants. The version carries a digest of every threshold.

## Score

Liquidity 20, steadiness 20, volume development 15, participants 15, observed wallets
15, price stability 10, coverage 5. A missing input earns nothing and is not scaled up;
the reachable maximum is stored beside the score. Weights and thresholds were set from
their rationale, not fitted to returns. The page shows formula, inputs, rationale,
uncertainty and the measured correlation between components. Top 3 needs a current
evaluation, 40 points, a valid security pass, no strong risk finding and sufficient
data; it is never filled up.

## Sources

Documentation only, read 2026-12-29. No data endpoint was called.

| Source | Older markets | Complete list | Series | Traders | Limits and terms | Use |
| --- | --- | --- | --- | --- | --- | --- |
| Own launches, trades, pools | few, follows fresh launches | own feed only | where observed | yes, signed | no cost | register, all figures |
| GeckoTerminal | yes | top pages by volume or trades, not by liquidity | 5-min bars, up to 1,000 | last 300 trades | keyless, about 5 to 10 requests/min; attribution; caching restricted | adapter built, not activated |
| DexScreener | by address or search | no | no | no | 60/min; terms exclude competing products | not used |
| Jupiter Tokens v2 | yes | by category | no | counts | keyless 0.5/s | possible cross-check |
| Birdeye | yes, sorts by liquidity | yes | yes | yes | paid units; terms exclude storing | not used |
| Raydium, Orca, Meteora | own pools | yes | no | no | public pool lists, limits partly undocumented | possible later |
| Helius RPC/WS | by known address | program accounts | while subscribed | from transactions | credits | existing operation, unchanged |

Directories list what is popular now: tokens that died are missing (survivorship) and
volume ranking favours artificial volume. The random comparison sample is therefore
drawn from the own register, before any outcome is known. Pool reserves stay
verifiable on-chain; directory volume is not.

**Terms.** Whether storing bars is allowed under GeckoTerminal's public terms is not
settled. `enable directory` therefore demands `--terms-confirmed`.

## Observation efficiency

`marketctl <env> simulate` reads the ledger and the recorded watches. On 2026-12-29:
146 connections since 2026-12-26, a third of them (2,050 of 5,986 reserved credits)
ended after two minutes in which all four markets were silent. The rule that frees a
silent slot waits 150 seconds, so the connection ends before a slot can change.

Refilling silent slots within the same budget (`refill_on_idle`) gave about a quarter
to two fifths more market hours and new traders in the simulation. The comparison
between variants is usable, the absolute level is not: the simulation counts a slot's
whole occupation, the measurement ends at the last message. The flag is off; the
running operation is unchanged.

## Operation

    ops/market-intelligence/marketctl <env> migrate     # creates the additive schema
    ops/market-intelligence/marketctl <env> sync        # one local pass, repeatable
    ops/market-intelligence/marketctl <env> segments
    ops/market-intelligence/marketctl <env> simulate
    ops/market-intelligence/marketctl <env> status

Continuous evaluation needs an activation and its own process:

    ops/market-intelligence/marketctl <env> policy      # shows the digest to confirm
    ops/market-intelligence/marketctl <env> enable service --operator NAME --confirm-policy DIGEST
    ops/market-intelligence/serve.sh <env>

`disable service` or the STOP file ends it. The launchd file is a template; no script
installs it. The service shares nothing with the wallet controller but the database:
it holds no long transaction, waits at most two seconds for a lock, and its failure
does not reach the controller.

Faults: a broken connection backs off up to 15 minutes and resumes from checkpoints; a
market that fails is retried on its own; a second process leaves at once; a stale or
missing pass is shown as such on the page.

Rollback: stop the service, switch API and web back. The schema can stay. The Signal
Intelligence reads it through `rh-market-intel-contract/1` and shows it as stale or
missing when the evaluation stops.

## Storage

`marketctl` measures, forecasts and simulates. All four commands open the database
read-only at the server, with ten seconds for a statement and half a second for a lock.
There is no command that deletes, archives or converts, and no option for one.

    ops/market-intelligence/marketctl <env> storage            [--file FILE] [--json]
    ops/market-intelligence/marketctl <env> storage-measure     --file FILE
    ops/market-intelligence/marketctl <env> storage-forecast   [--file FILE]
    ops/market-intelligence/marketctl <env> retention-simulate [--file FILE] [--rows N]

`FILE` is an absolute path outside every Git checkout. `storage-measure` adds one line
of sizes and counters, `retention-simulate --file` one line of results; earlier lines
are never touched. Nothing measures by itself: growth over 24 hours is known 24 hours
after the first of two calls, not before. The API reads the same file when
`SOLANA_MARKET_STORAGE_FILE` names it, and the page shows it under
Bewertungsmodell → Speicher. Without it the page says that nothing was measured.

Figures carry their basis. MEASURED is a size read now or the difference of two
measurements. ESTIMATED is everything about the future, SIMULATED is what a layout would
take. UNKNOWN stays UNKNOWN. Sizes are decimal (1 GB = 10^9 bytes).

| Level | free below | days left below |
| --- | --- | --- |
| WARNING | 50 GB | 90 |
| CRITICAL | 25 GB | 30 |
| EMERGENCY | 10 GB | 7 |

`--free-gb` and `--days` change the limits. Days left assume that every day grows like
the last measured one, until the disk is full. They need two measurements a day or more
apart, the newer one at most 36 hours old; otherwise they are UNKNOWN and only free
space counts. If the role may not see the size of every other database, their growth is
missing and the figure is an upper bound ("at most"). In the first week it says too
much. What other programs write to the same disk is in no figure but free space. The
scenarios never raise a level. A level informs; nothing acts on it.

### Why it grows

Measured on 2026-12-29, four hours after continuous evaluation began, so early figures:

- `mi_score_history` stores the whole result, about 1.8 kB of JSON, with every row.
  17,599 rows held 1,981 different results. PostgreSQL does not compress a row below
  about 2 kB; a lower `toast_tuple_target` and LZ4 changed nothing.
- A result is only confirmed, not stored again, while the passes are at most 15 minutes
  apart. From 26 hours to 8 days after its last look a market is judged hourly, so each
  of these passes adds a row, usually with the same result. A quarter of all rows was
  such a repetition, and their share grows for a week after observation starts.
- `mi_markets` is rewritten with every evaluation, with 17 indexes. That costs write
  volume and about 20 MB of reusable space, not lasting growth.

A straight line through the first hours is therefore wrong in both directions. The
forecast follows the number of markets that are judged hourly. It uses only hours with
at least 45 service passes that follow another such hour, so the backlog after a start
or an interruption stays out, and it needs three of them.

### What depends on the history

| Data | Written by | Read by | Can it be computed again |
| --- | --- | --- | --- |
| `mi_score_history` | `runner.write` | `segments.assignments`, page series, Signal Intelligence (`marketport`) | no: security and coverage as known then are gone |
| `mi_markets` | `runner.write` | page, Signal Intelligence (figures of the last 15 minutes) | the newest state only |
| `mi_decisions` | `runner` | page (why a market was or was not observed) | no |
| `mi_intervals` | `runner` | evaluation, page series | yes, from recorded trades and watches, as long as these stay |
| `mi_snapshots`, `mi_bars`, `mi_prices` | directory requests (off) | evaluation | no, and empty today |
| `mi_runs` | `runner` | service state, storage forecast | no; small |
| `mi_state`, `mi_checkpoints` | `runner`, operator | service | newest state only |

Never to be condensed: the three moments of a history row (`as_of`, `confirmed_at`,
`recorded_at`), its rules version, the gaps between rows, UNKNOWN results, frozen
hypotheses, and everything that recorded signals and their forward validation refer to.
A missing row means "not evaluated", never "unchanged".

Known limit, unchanged here: `as_of` and `recorded_at` are the start of a pass. A
reader could see its rows only at the commit, usually 2 to 8 seconds later. A replay may
therefore place a reading that much too early. `segments.assignments` does not test
`recorded_at` at all; today both moments are equal in every row the service writes.

### Ways to keep it

`retention-simulate` compares them on whole market histories. LOSSLESS is printed only
if that very run packed the sample, unpacked it and found every column of every row
again; otherwise it prints NOT_VERIFIED.

| | Way | Result |
| --- | --- | --- |
| R0 | as today | baseline |
| R1 | each result once, rows refer to it (`compact.py`) | lossless, 78 % less freshly written, about 76 % with the space that updates cost |
| R2 | rows older than 30 days in a compressed file with a digest | lossless, but readers must know the archive |
| R3 | older rows thinned to one an hour | loses changes and their duration |
| R4 | rows removed after 7 to 365 days | loses evidence; below 30 days shorter than the forward validation |
| R5 | rows only when the result changes | loses confirmed time: an unchanged market looks unobserved |

Other measures, measured on an isolated copy:

| Measure | Effect | Verdict |
| --- | --- | --- |
| each score component once | about 87 % less | possible later, one more join level |
| texts of the components left out | 28 % less | contained in R1 |
| LZ4, lower TOAST threshold | none | no |
| less rewriting of unchanged JSON in `mi_markets` | up to 30 % of the write volume of a pass | separate change of the write path |
| indexes without a scan so far | about 8.5 MB | observe for weeks first; the page sorts by some |
| a fifth of each page left free (`fillfactor` 80) for R1 | half the write volume of a confirmation, no growth by updates, 15 % larger at first | decide with R1 |

R1 is a prototype. `compact.py` has its own table definitions; no migration creates
them, no running code imports them, and the write path is unchanged. The tests replace
`mi_score_history` by a view over the compact tables and let `marketport`,
`segments.assignments` and a whole signal run work on it: readings, segments and stored
decisions are equal. The page's market history was not run over the view.

The saving depends on repetition. With a proven SOL/USD price more results differ, and
if no result ever repeated, R1 would take slightly more than today. The simulator prints
that worst case. A small sample finds fewer repetitions and so understates the saving.
Repeat the simulation after a week of continuous evaluation, before deciding.

## Open approvals

| | Decision |
| --- | --- |
| E | directory requests, or an attested SOL/USD source |
| F | refilling silent slots, or an own budget for established markets |
| G | the continuous local evaluation under launchd |
| H | restarting the controller, needed for F |
| I | a paid directory plan |
| storage | any use of R1 to R5, a scheduled measurement, any deletion: each on its own |
