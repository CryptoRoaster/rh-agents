# Trade flow recovery (RH-TRADE-FLOW-RECOVERY-01)

Status: **PILOT04 PREPARED, NOT APPROVED.** `run.PILOT04` exists so that its
limits can be reviewed and tested; `DISCOVERY_APPROVALS` stays empty, no
approval is opened, no run was made. The budget limits are PILOT03's,
unchanged. No provider was called for this work.

Every number below carries its origin:

- **HISTORICAL**: read (read-only) from the PILOT03 database
  `solana_continuous_pilot03`, from LIVE04/LIVE05/PILOT02 databases, or from
  PILOT03's pilot directory;
- **REPLAYED**: the live analyst replaying PILOT03's final bundle offline
  (`liveanalyst.simulate`, 15 s cadence, 10 s settle, as the run);
- **SIMULATED**: the real observer in virtual time on the labelled synthetic
  stream (`src/solana/live/load_fixture.py`), no provider.

## 1. What PILOT03 captured (HISTORICAL)

PILOT03 (2026-12-15) recorded 9 trades: 9 buys, 0 sells. 8 are the creation
transaction's own buy (the creator's first buy, which the `NEW_TOKEN_CLAIM`
already states as `PROVIDER_STATED`); one is a market buy (97134585, slot
481891041). Its 12 fetched trade windows:

| Curve | Windows | Signatures seen (successful) | Read | Decoded |
| --- | --- | --- | --- | --- |
| MAYHEM (8 launches) | 8 catch-ups | 5–214 per window (5, 14, 38, 68, 72, 82, 93, 213) | 1 each (2 for 97134585) | the creation each time, 1 market buy |
| STANDARD 46fa0ebb | 2 | 332 (page of 1 000, truncated) + 67 | 10 + 1 | 10 × `-32015`, 1 non-trade |
| STANDARD 511091c7 | 2 | 752 (page truncated) + 33 | 1 + 2 | 2 × `-32015`, 1 non-trade |

Every later window of these launches was `SKIPPED_NO_CHANGE` (curve reserves
unchanged, no request, trades UNKNOWN). Six Mayhem curves were at 1–2 lamports
of real quote reserves by then, so those quiet windows are plausibly real
inactivity; the trading before it lay in the catch-up windows (130c64eb: our
curve reads show the virtual SOL reserves falling from 92 to 7.8 SOL inside
its window, 213 successful signatures), of which one transaction was read.

**Cause 1, selection.** The catch-up window took its `transactions_allowed`
(mostly 1) oldest-first; the oldest signature of a new curve is its creation.
The one read per window therefore duplicated what the claim already stated.
576 of the 585 successful signatures of the Mayhem catch-ups were never read.

**Cause 2, versions.** 14 of PILOT03's 27 `getTransaction` calls answered
`-32015` (12 in trade windows, all on the two STANDARD curves; 0 of 9 on
MAYHEM curves). The share rose over the runs: PILOT02 1/9, LIVE04 69/534,
LIVE05 150/413, PILOT03 14/27.

## 2. Transaction versions

`RpcClient.get_transaction` sends `{"encoding": "json", "commitment": …,
"maxSupportedTransactionVersion": 0}`. `-32015` is the node refusing a
transaction newer than the requested maximum. No database kept the error
text: `RpcClient` recorded only `RPC_-32015`, so **the refused version is not
recoverable for any past run**.

The decoder reads pump.fun's TradeEvent from the `Program data` log or from
the Anchor self-CPI inner instruction, and resolves v0 address-table accounts
from `meta.loadedAddresses`; token and SOL balances are not decoder input.
That is proven for `legacy` and `0` (tests with ALT and inner-CPI carriers).
A version-1 (SIMD-0385) transaction has never been seen in an answer, so its
envelope is **not verified** and version 1 is **not requested**: requesting it
without a recorded answer would accept an unverified layout.

What changed:

- `RpcError.refused_version`: the number in the node's message
  (`Transaction version (N) is not supported …`), parsed from the first 512
  characters only; nothing else of the message is kept. `-32015` windows now
  note `REFUSED_VERSION_<N>` or `REFUSED_VERSION_UNKNOWN`.
- `DECODABLE_TRANSACTION_VERSIONS = ("legacy", 0)`: an answer carrying any
  other version is refused before decoding (`UNSUPPORTED_VERSION_IN_ANSWER`),
  never decoded on hope. Decoded answers note `TX_VERSION_LEGACY` / `TX_VERSION_0`.
- depth-runner-v4 gives refused transactions their own gap reason,
  `UNSUPPORTED_VERSION`, which `market.py` classes as SAMPLED: partial, never
  inactivity.

The first PILOT04 window that meets `-32015` will record which version was
refused; only with that recorded answer can a later order decide whether to
request version 1.

## 3. Trade selection (`depth-runner-v4`, `market-first-v1`)

`DepthConfig.trade_selection`:

- `oldest-first-v1` (default; PILOT01–03 unchanged, digest unchanged): as
  before, `spread(signatures, allowed, oldest_first=catch_up)`.
- `market-first-v1` (PILOT04, late plan only): when the page holds more
  signatures than may be read, the creation signature is left out (its buy is
  the claim's) and the reads are spread newest-first over the market
  signatures. When everything fits, the whole page is read in chronological
  order, the creation included.

Signature source, address, cursor (`before`/`until`), pagination (one page of
1 000), window bounds and deduplication are unchanged: the defect was the
choice within the page, not the page. The same request and credit budget buys
market transactions instead of the creation. Standard and Mayhem curves are
separated in every window's metrics (`curve_variant`), and each decoded trade
is classed: `CREATOR_FIRST_BUY`, `CREATOR_BUY`, `CREATOR_SELL`, `MARKET_BUY`,
`MARKET_SELL` (`trade_mix`).

## 4. Data quality

Each v4 window states one observation class (`metrics.observation`):

| Class | Meaning | Flow status for the agents |
| --- | --- | --- |
| `COMPLETE` | every signature read and decoded | COMPLETE |
| `COMPLETE_NO_ACTIVITY` | page read completely and empty: no trades | COMPLETE |
| `PARTIAL` | sampled, truncated, refused versions or undecodable answers | PARTIAL (counts are lower bounds) |
| `NET_ZERO_NOT_READ` | reserves unchanged, nothing requested | NET_FLOW_ONLY: no net flow, trades UNKNOWN |

A launch without a window is NOT_CAPTURED. Missing trades are never counted
as zero and never stand for inactivity; nothing missing is filled in.

## 5. Agents (HISTORICAL, SYNTHETIC tests)

PILOT03's 382 decisions of its 10 followed launches: ORBIT `INSUFFICIENT_DATA`
in all (316 × `TRADE_FLOW_INCOMPLETE`, 66 × `TRADE_FLOW_NOT_CAPTURED`); VECTOR
`MARKET_PATH_COVERAGE_PARTIAL` 316 times; PULSE never had a setup to watch;
ANCHOR always `QUOTE_UNKNOWN`; FUSE `INSUFFICIENT`. The trade flow reached the
agents and they correctly refused it as partial.

One reading was wrong: SIGNAL judged `CREATOR_ONLY_ACTIVITY` (ADVERSE) 226
times on PARTIAL coverage, i.e. on the catch-up's selection artefact. ORBIT
already required complete coverage for that reading. `agent-analysis-v3`:
SIGNAL abstains (`CREATOR_ONLY_SEEN_COVERAGE_PARTIAL`) unless coverage is
complete or net-zero. No requirement is relaxed; this one is tightened.

`tests/offline/test_trade_flow_agents.py` pins, on synthetic standard and
Mayhem curves with market buys and sells: complete flow reaches ORBIT,
SIGNAL, VECTOR, PULSE, ANCHOR and FUSE; `UNSUPPORTED_VERSION` coverage stays
partial for every role (VECTOR makes no setup); SENTINEL's outcome and reason
codes, the workflow and the disposition are identical with and without trade
flow; execution stays `NOT_FORWARDED`. SENTINEL was not changed.

## 6. Reproducibility and latency (REPLAYED)

The REPLAY of PILOT03's final bundle with v1's schedule reproduces the live
run exactly: **36 reproduction mismatches**, latency max 291.7 s (live:
36, 296.7 s). Each mismatch has one of two causes, both reads of the future
in `events.build`:

| Mismatches | Case, offset | What changed | Cause |
| --- | --- | --- | --- |
| 24 | 894304dc, 279.46 s | trigger `CREATOR_EVIDENCE + DORMANCY_THRESHOLD + FRESHNESS_EXPIRED` → `CREATOR_EVIDENCE`; ORBIT, VECTOR, ANCHOR recomputed with other carried findings | **queue**: v1 never folded a case's last batch. Whether a batch is last depends on events not yet known; once a successor appeared, the batch was folded, freeing a queue place, so another case's folded timers became a decision of their own. The schedule of already recorded decisions changed. |
| 12 | b6c5ddc1 (4) and de3e9201 (8), 60 s | trigger `CREATOR_EVIDENCE + DISCOVERY_UPDATE` → `DISCOVERY_UPDATE`; decision content identical | **creator hindsight**: v1 resolved the creator once, with a day's knowledge. Our curve read named a different creator than the claim ~90 s after detection; the claimed creator's evidence, real at 60 s, vanished from the schedule. |

The latency spikes have the queue cause: the three decisions above 60 s
(296.7, 232.5, 70.4 s) are timer batches (`SNAPSHOT_EXPIRED`,
`DORMANCY_THRESHOLD + FRESHNESS_EXPIRED`) that were folded when first
planned and reappeared as decisions with an instant minutes in the past.
Neither provider waiting nor budget pacing is in this latency: the analyst
reads recorded snapshots; analyst compute was at most 8.5 s per cycle (live
status). The remaining latency is settle (10 s) plus snapshot cadence (≤15 s).

`offline-event-replay-v2` (`events.Plan(causal=True)`, the live analyst's
default since `live-analyst-v2`):

- the queue folds a low-priority batch meeting a full queue whether or not a
  successor exists yet; its events join the successor when one comes
  (`deferred_without_successor` otherwise);
- the decision cap merges everything beyond it at the horizon's end, an
  instant fixed in advance;
- creator evidence (other launches, funding) is placed per creator identity,
  within the interval in which that identity was the case's creator
  (`events.creator_periods`, the point-in-time rule of `creator_at`).

| REPLAYED, PILOT03 final bundle | v1 | v2 queue only | v2 |
| --- | --- | --- | --- |
| reproduction mismatches | 36 | 10 (creator) | **0** |
| latency max (p50 / p90) | 291.7 s (17.9 / 23.6) | 25.0 s | **25.0 s** (17.9 / 23.6) |
| live decisions / post-hoc / reproduced | 29 161 / 29 067 / 29 064 | 28 816 / 28 816 / 28 814 | 28 816 / 28 816 / **28 816** |

v1 stays the offline default (`Plan()`), so earlier replays keep their
digests. `tests/offline/test_causal_schedule.py` reproduces both defects on
synthetic bundles and checks that, under v2, no trigger already due changes
when later knowledge arrives (a property the same bundle breaks under v1), and
that no event joins a decision before it was known.

## 7. PILOT04 compared at the same budget (SIMULATED)

`uv run python -m tests.solana.pilot_simulation --rules PILOT03,PILOT04
--creation-trade --refused-share <share> --out result.json`: the real observer
under each rule set on one synthetic stream (391 launches over 5 400 s,
6 900 s virtual time, the reference stream of
`market-intelligence-optimization.md`). New in the fixture (v2): the creation
transaction carries the creator's first buy, as on chain, and a share of
`getTransaction` calls is refused with `-32015` naming version 1.
`--refused-share 0.52` is PILOT03's measured share (14/27).

| SIMULATED | PILOT03, refused 0 | PILOT04, refused 0 | PILOT03, refused 0.52 | PILOT04, refused 0.52 |
| --- | ---: | ---: | ---: | ---: |
| Reserved credits / requests | 953 / 377 | 955 / 379 | 953 / 377 | 953 / 377 |
| Deep follows | 9 | 10 | 9 | 9 |
| Decoded trades | 28 | 27 | 14 | 11 |
| Creator first buys among them | 7 | 0 | 7 | 0 |
| **Market buys / sells** | 18 / 3 | **24 / 3** | 5 / 2 | **9 / 2** |
| Launches with market trades | 6 | 7 | 3 | 5 |
| Windows COMPLETE_NO_ACTIVITY / PARTIAL / NET_ZERO_NOT_READ | 1 / 15 / 2 | 1 / 15 / 2 | 1 / 15 / 2 | 1 / 15 / 2 |
| Transactions refused (`-32015`) | 0 | 0 | 14 | 17 |
| **Reserved credits per market trade** | 45.4 | **35.4** | 136.1 | **86.6** |
| Requests per market trade | 18.0 | 14.0 | 53.9 | 34.3 |
| Stop | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` |

At PILOT03's own launch rate (`--launches 2777`, 2 772 detected), same
stream per column pair:

| SIMULATED, 2 777 launches | PILOT03, refused 0 | PILOT04, refused 0 | PILOT03, refused 0.52 | PILOT04, refused 0.52 |
| --- | ---: | ---: | ---: | ---: |
| Reserved credits / requests | 937 / 415 | 948 / 417 | 938 / 416 | 941 / 410 |
| Deep follows | 17 | 16 | 14 | 10 |
| Decoded trades (creator first buys) | 15 (5) | 16 (0) | 12 (6) | 12 (0) |
| **Market buys / sells** | 9 / 1 | **13 / 3** | 5 / 1 | **11 / 1** |
| Launches with market trades | 2 | 5 | 3 | 6 |
| Windows PARTIAL / NET_ZERO_NOT_READ | 6 / 4 | 7 / 4 | 9 / 5 | 13 / 5 |
| Transactions refused (`-32015`) | 0 | 0 | 6 | 11 |
| **Reserved credits per market trade** | 93.7 | **59.2** | 156.3 | **78.4** |
| Requests per market trade | 41.5 | 26.1 | 69.3 | 34.2 |
| Stop | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` |

(PILOT03 itself, HISTORICAL: 9 decoded trades, 8 creator first buys, 1 market
buy, 858 reserved credits.) The deep follows differ between columns because
a different selection changes what later reads find; the counts are small.

At the same cost, market-first turns the creation reads into market reads:
on the reference stream +29 % market trades without refusals and +57 % at
PILOT03's refusal share (reserved credits per market trade −22 % / −36 %); at
PILOT03's rate +60 % and +100 % (−37 % / −50 %). Window coverage does not
improve: at ~1–2 reads per window the windows stay partial; only a larger
budget could change that, and the budget is not changed. The refused share is
the larger lever on the reference stream (28 vs. 14 decoded trades under
PILOT03's rules).
Agent coverage, latency and reproducibility are not simulated here: the
agents' use of the flow is pinned by the synthetic tests of section 5, latency
and reproducibility by the replay of section 6.

These are synthetic streams: they show the selection's effect at equal cost,
not PILOT04's yield.

## 8. Budget and cost (unchanged)

PILOT04's run limits, ladder, credit reservations and pacing are PILOT03's
(`tests/solana/test_trade_flow_recovery.py` compares them field by field);
only `depth.trade_selection` differs. `getTransaction` keeps its 10-credit
reservation. PILOT03 billed +424 credits for 424 answered requests
(HISTORICAL): one credit per answered request in aggregate, **not** a
per-method cost proof; no recalibration was made.

## 9. Before a PILOT04 run

1. A separate order approves `RH_SOLANA_CONTINUOUS_PILOT_04` (database
   `solana_continuous_pilot04`) and opens it in `DISCOVERY_APPROVALS`.
2. Pre-check the PumpPortal WebSocket and confirm the clock before the ledger
   is activated (PILOT01/02 lessons).
3. Read the refused versions the run records before deciding anything about
   version 1.
