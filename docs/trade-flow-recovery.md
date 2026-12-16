# Trade flow recovery (RH-TRADE-FLOW-RECOVERY-01)

Status: **PILOT04 open for its one run.** The operator gave the concrete
start approval on 2026-12-16 (order RH-CONTINUOUS-OBSERVATION-PILOT-04):
`RH_SOLANA_CONTINUOUS_PILOT_04` is the only approval in `DISCOVERY_APPROVALS`,
for the database `solana_continuous_pilot04` only, with the limits digest
`b4adf273eb78634bf5ef38deb284962a5ce0007d2affe270ce1a99520a73cd6e` (pinned by
a test). The run still needs green main CI for exactly the activation commit
and a ledger approval activated at most 300 s before the start. The budget
limits are PILOT03's, unchanged. No provider was called for RH-TRADE-FLOW-RECOVERY-01; the
follow-up RH-TRANSACTION-VERSION-RECOVERY-01 made one approved diagnostic of
six `getTransaction` requests (section 2).

Every number below carries its origin:

- **HISTORICAL**: read (read-only) from the PILOT03 database
  `solana_continuous_pilot03`, from LIVE04/LIVE05/PILOT02 databases, or from
  PILOT03's pilot directory;
- **REPLAYED**: the live analyst replaying PILOT03's final bundle offline
  (`liveanalyst.simulate`, 15 s cadence, 10 s settle, as the run);
- **SIMULATED**: the real observer in virtual time on the labelled synthetic
  stream (`src/solana/live/load_fixture.py`), no provider;
- **PROBED**: the answers of the one-time diagnostic `RH_SOLANA_VERSION_PROBE_01`
  (2026-12-16, six historical signatures, recorded in
  `backend/tests/solana/fixtures/transaction_version_probe_01.json`).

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
MAYHEM curves; the other 2 in the funding search of launch 88224cfb's
creator wallet, whose two oldest history entries were both refused:
`solana_wallet_funding.coverage = FUNDING_UNREADABLE`, `transactions_refused =
[RPC_-32015, RPC_-32015]`; the observer's total `RPC_-32015 = 14` is the sum). The share rose over the runs: PILOT02 1/9, LIVE04 69/534,
LIVE05 150/413, PILOT03 14/27.

## 2. Transaction versions

`RpcClient.get_transaction` sent `{"encoding": "json", "commitment": …,
"maxSupportedTransactionVersion": 0}` in every run so far. `-32015` is the node
refusing a transaction newer than the requested maximum. No database kept the
error text (`RpcClient` recorded only `RPC_-32015`) and no refused signature
of a trade window was stored, so the version could not be read back from
PILOT03 itself.

**Documentation (no request).** Transaction v1 (SIMD-0385, version byte
0x81, up to 4 096 bytes, no address lookup tables, compute budget in the
message header) is active on mainnet since epoch 1035 (2026-09-15, Chainstack;
feature `txv1aq4pp281K9um3tnPgkfX8UqtFT6wcVW3hNezGLL`). Helius documents that
a request with `maxSupportedTransactionVersion` 0 or absent fails with
`-32015` on a v1 transaction. Agave refuses exactly the versions above the
requested maximum, so at 0 only version 1 can have been refused; the docs did
not show a complete `json` answer (`header`, `loadedAddresses`).

**Diagnostic (PROBED, `RH_SOLANA_VERSION_PROBE_01`).** One approval in the
shared provider ledger (scope `TRANSACTION_VERSION_DIAGNOSTIC`,
`getTransaction` only, 6 requests, 60 reserved credits, consumer MONITORING),
run by `src.solana.live.version_probe` under the cost calibration's guards
(guarded transport, no retries, ≥ 1 s between requests, exclusivity, host
clock attested by SNTP, external watchdog, approval locked on any halt).
Targets were historical signatures only:

| # | Target | Asked | Answer |
| --- | --- | --- | --- |
| 1 | `5DcU4P…7doo`: the oldest entry of 88224cfb's creator wallet, refused by PILOT03 | version 0, as PILOT03 | `-32015`, **version 1** named |
| 2 | the same signature | version 1 | `version: 1` (a Jupiter USDC→SOL swap funding the wallet) |
| 3–6 | four pump.fun trades the LIVE observation logged on 2026-12-06 (version-blind `logsSubscribe`), seeded order | version 1 | `1`, `0`, `0`, `legacy` |

6 requests sent, 6 answered, 60 credits reserved, 0 retries, approval
`CONSUMED`. **The refused version is 1.**

The real version-1 answer in `json`: `version: 1` (integer); `transaction.message`
keeps `accountKeys`, `header`, `instructions`, `recentBlockhash`; it has no
`addressTableLookups` and a new `transactionConfig` (`computeUnitLimit`,
`heapSize`, `loadedAccountsDataSizeLimit`, `priorityFee`); `meta` keeps
`innerInstructions`, `logMessages` and `loadedAddresses` (empty). The decoder
reads none of the new fields. Decoded with version 1 allowed, the v1 trade
(`3VVrS9w6…`) gives exactly the TradeEvent its log recorded (side, trader,
token and SOL amounts, slot); so do the v0 (one with a lookup table) and
legacy ones, unchanged.

What changed (RH-TRADE-FLOW-RECOVERY-01, then RH-TRANSACTION-VERSION-RECOVERY-01):

- `RpcError.refused_version`: the number in the node's message, parsed from
  the first 512 characters only. `-32015` windows note `REFUSED_VERSION_<N>`
  or `REFUSED_VERSION_UNKNOWN`.
- `DECODABLE_TRANSACTION_VERSIONS = ("legacy", 0)` stays what every runner
  up to v3 asks for and decodes. `VERIFIED_TRANSACTION_VERSIONS = ("legacy",
  0, 1)`; `DepthConfig.max_transaction_version` (0 or 1, 1 only in
  depth-runner-v4) sets both the request's `maxSupportedTransactionVersion`
  and what the trade decoder accepts. An answer above the asked version, or
  one claiming version 1 with lookup tables or loaded addresses, is not
  decoded (`UNSUPPORTED_VERSION_IN_ANSWER`). Version 2 or later is refused by
  the node and stays a labelled gap.
- depth-runner-v4 gives refused transactions their own gap reason,
  `UNSUPPORTED_VERSION`, which `market.py` classes as SAMPLED: partial, never
  inactivity.
- The wallet funding search keeps asking at version 0 in every runner: the
  wallet decoder (funding edges) is not verified for version 1, so a v1
  funding stays `FUNDING_UNREADABLE`, never `NO_FUNDING_IN_OLDEST`.
- `PILOT04.depth.max_transaction_version = 1`: the same requests at the same
  reservation, now answered instead of refused.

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

**Decision counts: 29 160 live, 28 816 reproduced.** The 344 decisions are
not lost evidence; they are the difference between two schedules of the same
evidence:

| Step | Decisions | Why |
| --- | ---: | --- |
| PILOT03 live analyst (HISTORICAL, v1) | 29 160 | 329 snapshots at irregular instants (cadence spikes to 283 s); 2 pending at the stop, 91 folded later |
| v1 replay, decided live (REPLAYED) | 29 161 | 456 snapshots exactly every 15 s; under v1 the count depends on what each snapshot knew, so live and replay differ by one |
| v1 replay, post-hoc on the final bundle | 29 067 | −94: decisions that existed only live; a case's last low-priority batch became a decision, then was folded once a successor appeared (the queue look-ahead) |
| v2, live = post-hoc = reproduced | 28 816 | −251: v2 folds a low-priority batch meeting a full queue whether or not a successor exists (`deferred_low_priority_batches` 3 918 → 4 169 on the final bundle, 278 of them `deferred_without_successor`, −27 knock-on); the creator-period change moves triggers but no count (queue-only v2: also 28 816) |

Under v2 the count no longer depends on snapshot timing: every decision a
snapshot plans stays planned (`test_causal_schedule.py`). The final bundle
planned directly gives 29 071 (v1) and 28 820 (v2); the replay's post-hoc
counts stop 4 decisions earlier, at the replay's horizon.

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

| SIMULATED | PILOT03, refused 0 | PILOT04, refused 0 | PILOT03, refused 0.52 | PILOT04, refused 0.52 | PILOT04 + v1, refused 0.52 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Reserved credits / requests | 953 / 377 | 955 / 379 | 953 / 377 | 953 / 377 | 953 / 377 |
| Deep follows | 9 | 10 | 9 | 9 | 9 |
| Decoded trades | 28 | 27 | 14 | 11 | 28 |
| Creator first buys among them | 7 | 0 | 7 | 0 | 0 |
| **Market buys / sells** | 18 / 3 | **24 / 3** | 5 / 2 | **9 / 2** | **25 / 3** |
| Launches with market trades | 6 | 7 | 3 | 5 | 7 |
| Windows COMPLETE_NO_ACTIVITY / PARTIAL / NET_ZERO_NOT_READ | 1 / 15 / 2 | 1 / 15 / 2 | 1 / 15 / 2 | 1 / 15 / 2 | 1 / 15 / 2 |
| Transactions refused (`-32015`) | 0 | 0 | 14 | 17 | 0 (17 answered as version 1) |
| **Reserved credits per market trade** | 45.4 | **35.4** | 136.1 | **86.6** | **34.0** |
| Requests per market trade | 18.0 | 14.0 | 53.9 | 34.3 | 13.5 |
| Stop | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` |

At PILOT03's own launch rate (`--launches 2777`, 2 772 detected), same
stream per column pair:

| SIMULATED, 2 777 launches | PILOT03, refused 0 | PILOT04, refused 0 | PILOT03, refused 0.52 | PILOT04, refused 0.52 | PILOT04 + v1, refused 0.52 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Reserved credits / requests | 937 / 415 | 948 / 417 | 938 / 416 | 941 / 410 | 935 / 395 |
| Deep follows | 17 | 16 | 14 | 10 | 16 |
| Decoded trades (creator first buys) | 15 (5) | 16 (0) | 12 (6) | 12 (0) | 15 (0) |
| **Market buys / sells** | 9 / 1 | **13 / 3** | 5 / 1 | **11 / 1** | **12 / 3** |
| Launches with market trades | 2 | 5 | 3 | 6 | 3 |
| Windows PARTIAL / NET_ZERO_NOT_READ | 6 / 4 | 7 / 4 | 9 / 5 | 13 / 5 | 5 / 4 |
| Transactions refused (`-32015`) | 0 | 0 | 6 | 11 | 0 (8 answered as version 1) |
| **Reserved credits per market trade** | 93.7 | **59.2** | 156.3 | **78.4** | **62.3** |
| Requests per market trade | 41.5 | 26.1 | 69.3 | 34.2 | 26.3 |
| Stop | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` | `DURATION_REACHED` |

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

**With version 1 (RH-TRANSACTION-VERSION-RECOVERY-01, last column).** The
fixture answers a request for version 1 with the transactions it otherwise
refuses (`served_v1`). At the same budget and PILOT03's refusal share, every
refusal becomes a read: 0 transactions refused; on the reference stream 28
market trades instead of 11 (34.0 instead of 86.6 reserved credits per
market trade, the level of no refusals at all), at PILOT03's rate 15 instead
of 12 (62.3 instead of 78.4). The rate stream's launches with market trades
fell (3 vs 6): a different read result changes which launches the ladder
follows later (16 vs 10 deep follows), and the counts are small. Direction,
not yield.

## 8. Budget and cost (unchanged)

PILOT04's run limits, ladder, credit reservations and pacing are PILOT03's
(`tests/solana/test_trade_flow_recovery.py` compares them field by field);
only `depth.trade_selection` and `depth.max_transaction_version` differ (a
version-1 answer is one request at the same 10-credit reservation). `getTransaction` keeps its 10-credit
reservation. PILOT03 billed +424 credits for 424 answered requests
(HISTORICAL): one credit per answered request in aggregate, **not** a
per-method cost proof; no recalibration was made.

## 9. Before a PILOT04 run

1. A separate order approves `RH_SOLANA_CONTINUOUS_PILOT_04` (database
   `solana_continuous_pilot04`) and opens it in `DISCOVERY_APPROVALS`.
2. Pre-check the PumpPortal WebSocket and confirm the clock before the ledger
   is activated (PILOT01/02 lessons). The pre-check is one series of
   `src.solana.live.probe` under `RH_PUMPPORTAL_PRECHECK_PILOT04` (PILOT02's
   diagnosis limits: at most 3 connections, 300 s, 10 messages, no Helius
   request); it is used once and then consumed.
3. Version 1 is asked for and decoded in PILOT04's trade windows (section 2).
   Read the run's `versions` metrics: `REFUSED_VERSION_2` or later, or
   `UNSUPPORTED_VERSION_IN_ANSWER`, means a newer format, to be probed again
   before it is decoded; never a blanket release.

The cockpit's pilot section shows a depth-runner-v4 run's decoded trades split
into the creator's first buy, later creator trades and market buys/sells, and
the transaction versions read and refused (`trade_mix`, `trade_decode` of the
status file); nothing else of the UI changes.
