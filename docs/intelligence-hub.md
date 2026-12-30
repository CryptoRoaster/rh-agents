# Intelligence hub (RH-INTELLIGENCE-INTEGRATION-01)

One control centre at `/solana/intelligence` over Market, Wallet, Strategy and Signal
Intelligence, and one view of operation and budget at `/solana/operations`. Both only
read. They start nothing, compute no strategy, call no provider and no language model,
and release no trade.

Related: [backup](intelligence-backup.md), [runtime consolidation](intelligence-runtime-plan.md),
[Market Intelligence](market-intelligence.md), [Signal Intelligence](signal-intelligence.md),
[Strategy Research](strategy-research.md).

## Architecture

```
wallet database ──┐
 (wi_*, mi_*)     ├─ src/solana/hub ── GET /api/solana/intelligence/* ── Next.js proxy ── pages
signal database ──┤     (read-only sessions, short memory per route)     (allowlist)
 (si_*)           │
monitor file, backup status files, git files
```

| Module | Answers |
| --- | --- |
| `hub/overview.py` | the four areas, the five books, the alerts |
| `hub/flow.py` | trades over time, pauses and gaps, activities |
| `hub/quality.py` | coverage, and why signals did not pass |
| `hub/latency.py` | each step from the chain event to the decision |
| `hub/forward.py` | every planned look of A to E and of the exit comparison |
| `hub/operations.py` | services, versions, budget, backup |
| `hub/links.py` | market ↔ wallet ↔ signal, the wallet group, the agent record |
| `hub/parts.py` | partial answers, the short memory, percentiles |

There is no second engine. Rules, gates, costs, looks and verdicts are imported from the
modules that own them, or read as those modules stored them. The hub has no table.

**Partial availability.** Each source is read on its own. One that is missing or does not
answer becomes `{"available": false, "reason": ...}`: a `..._NOT_CONFIGURED`, `UNREACHABLE`,
`TOO_SLOW` or a schema reason. The rest of the answer stays. Statements end after five
seconds. What an answer can do without, such as market figures beside the list of signal
markets, has two seconds of its own and never takes the answer with it. The page names what is away and shows no substitute.

**Freshness.** Routes keep their last answer for 20 to 60 seconds, so many open pages cost
one read. The pages ask again every 30 to 120 seconds and keep the last answer, marked as
such, while a read fails.

**Time.** Everything is stored and exchanged in UTC with an offset. Only the page
converts to Europe/Berlin. The budget day is the UTC day, and the page says so.

## Sources and contracts

| Route (`/api/solana/intelligence`) | Parameters | Sources |
| --- | --- | --- |
| `` | | all |
| `/inflow` | `hours` 2, 6, 24 | `wi_trades`, `wi_market_watches`, `wi_discovery_markets` |
| `/activity` | `kind`, `before`, `skip`, `limit` | watches, security readings, lifecycle changes, `si_current` |
| `/agents` | `limit` | the role register of `signals/agents.py`, `si_decisions` |
| `/quality` | `hours` 1, 6, 24, 168 | the same, and the gates stored with each decision |
| `/latency` | `hours` 1, 6, 24, 168 | stored moments of trades, research runs, signals, decisions |
| `/forward` | | frozen hypotheses, stored verdicts |
| `/operations` | | monitor state file, service states, budget state, backup status, git files |
| `/groups` | | `wi_relation_hints` |
| `/markets` | `filter`, `q`, `sort`, `limit`, `offset` | `si_current`, `mi_markets` |
| `/market/{mint}`, `/wallet/{address}` | | the same |

Only GET exists. `/activity` pages by moment plus the number of events already shown at
that moment, so events with one time are neither lost nor repeated.

**References.** A market is its mint, a wallet its address, a group its hint, a strategy
its letter with the rules version, a signal its key, a decision the key plus its number.
A token symbol is shown and searched but never joined on.

## Figures

| Figure | Counts | Period |
| --- | --- | --- |
| Signal markets | mints with at least one candidate of the current rules | whole signal store |
| Persistently active markets | markets of class PERSISTENT by `mi-rules-1`; undecidable ones apart | now |
| Data coverage | share of the time in which at least one market was watched | 24 h |
| Involved wallets | addresses attached to a candidate; strategy C uses none | whole store |
| Active across markets | such wallets with candidates in two or more mints | whole store |
| Independent groups | groups after linked wallets are joined, as far as hints exist | whole store |
| Closed simulations | hypothetical entries with a proven exit in the pattern case, refused candidates included | whole store |
| Forward check passed | strategies whose stored verdict confirms them; met minimums alone do not count | after the freeze |
| Forward positions | the first qualified signal of an opportunity (mint and episode), as in the verdict | after the freeze |
| Qualified paper signals | candidates that passed every mandatory check | whole store |
| Refused / expired | two states, never one number | whole store |

The five books bet on the same tokens. They are never added up, and nothing in them is a
profit that was made.

**A trade chart without invented values.** A step is `OBSERVED`, `QUIET` (watched, no
trade), `PAUSED` (nothing watched while launches kept arriving) or `NO_RECORDING` (nothing
arrived at all). The last two have no trade count, not zero. The average is trades per
watched time. A gap that ends at the hourly release of credits is a planned pause; one
that is still open is one only if the capture says so.

## Status and evidence

- *Works* needs a fresh success, not only a process. An old monitor report makes a
  service `UNKNOWN`. `RUN_FAILED` and overdue evaluations are shown as faults.
- A budget pause is planned. It has its own state and names the time it ends.
- A module that is switched off is *not released*, which is no fault.
- Signals keep the repository's words: `LIVE` (decided within 600 s) and `RECONSTRUCTED`.
  The latency view splits the latter into *received live, decided late* and *imported
  history*, because only the first says something about speed.
- Exploration (all candidates) and the prospective check (only qualified signals after the
  freeze) stand in separate columns. A refused live signal never counts ahead.
- Each criterion shows its own progress: 150 positions, 60 tokens, 20 days, at most 20 %
  unresolved, and a lower bound above zero. None stands in for another.
- A wallet group is a statistical hint. The page shows the rule, how it grew, and what
  speaks against it. It accuses nobody.

## Planned looks

The end of a window is not the look. The last hypothetical exits need 26 hours
(`FINAL_AFTER`) and one hour to settle (`SETTLED`). If markets could not be computed, the
look waits at most one more day (`PATIENCE`).

| Strategies | Frozen | Window | Window ends | Earliest look (CET) |
| --- | --- | --- | --- | --- |
| D, E | 29 Dec 2026, 16:01:06 | 24 h | 30 Dec 2026, 16:01 | **31 Dec 2026, 19:01** |
| D, E | | 7 days | 5 Jan 2027, 16:01 | **6 Jan 2027, 19:01** |
| D, E | | 30 days | 28 Jan 2027, 16:01 | **29 Jan 2027, 19:01** |
| A, B, C | 28 Dec 2026, 09:31:07 | 24 h / 7 d / 30 d | 29 Dec / 4 Jan / 27 Jan, 09:31 | window end + 1 h |

Two faults were found in the running signal service (230a9c7) and corrected here:

1. A due look was only taken when a new signal had arrived since the last computation.
2. The number of markets that failed was not passed on, so the extra day was never used
   and missing evidence could not be told from a technical fault.

The correction changes no hypothesis, no digest and no stored verdict. **It is not in the
running service.** Until it is deployed, a look at 19:01 happens with the next signal or
new outcome after that moment. A verdict is stored once: primary key, insert only, one
writer lock. The database itself does not forbid an update.

## Delays

Measured on the live store on 29 December 2026, 24 hours:

| Step | Median | P95 | Maximum |
| --- | --- | --- | --- |
| Chain event to receipt | 0.9 s | 1.4 s | 1.7 s |
| Chain event to storage | 2.1 s | 3.3 s | 4.2 s |
| Between two strategy runs | 15 min | 15 min | 16 min |

| Event to signal, live | A | B | C | D |
| --- | --- | --- | --- | --- |
| Median | 314 s | 444 s | 571 s | 13 s |

A to C wait for the strategy run, which starts every 900 seconds. D and E are found by the
signal service, which looks every 60 seconds. Receiving and storing are not the problem.
One B (824 s) and one C (882 s) passed the 600-second limit and became `RECONSTRUCTED`.
Display time is not measured: the page asks every 30 seconds and an answer may be up to
60 seconds old. The storage row is from the copy of that morning, the others are live.

Prepared, not applied: the interval is a parameter of the research activation
(`--interval`, default 900). 300 seconds would cut the wait to a third with local
computing only. It changes a running activation, so it needs its own approval and a
measurement of the run time first.

## Data quality: open problems

From a copy of the live store, 24 hours up to 29 December 2026, 10:20 CET, 368 signals:

| Why they did not pass | Signals |
| --- | --- |
| Only on the merits | 4 |
| On the merits, and evidence was missing too | 290 |
| Only because evidence was missing | 74 |
| Passed | 0 |

| Coverage | Value |
| --- | --- |
| Launch feed, minutes with a report | 1,426 of 1,440 |
| Time with a watched market | 34 % |
| New markets that were watched | 499 of about 19,996 (2.5 %) |
| Watched for 300 s without a break, at any time | 13 of 597 |
| Active wallets analysed | 5 of 1,618 |
| PumpSwap pools read | 11 of 11 |
| SOL/USD price | 0 of 24 hours |

1. **The daily credits for discovery are released hourly and used up within the hour.**
   About 24 pauses a day, 15.6 hours together. No technical outage was found.
2. The two most common gaps are a security reading in time (321 signals) and an unbroken
   watch before the signal (318). Only the watch was ever the single thing missing, for 14. With the same credits, watching fewer markets longer
   would help more than watching more. That is a change of operation and was not made. It
   would not have made any signal pass by itself.
3. Without a SOL/USD price, liquidity in USD stays unknown. The filters in USD are closed
   and say why; those in SOL work.
4. Security readings are too late or missing for most candidates.
5. Market and signal services do not report their code version.

## Performance

Synthetic signals in a separate database on the development machine; markets, trades and
wallets from a copy of the real store. The short memory of the hub's routes was switched
off, so each figure is a first call. Milliseconds, median and P95 of 10 to 20 calls, of 5
to 20 at 1,000,000.

| Route | 10,000 | 100,000 | 1,000,000 | Goal |
| --- | --- | --- | --- | --- |
| Overview | 60 / 95 | 242 / 397 | **3,148 / 3,223** | 1,000 |
| Signal markets | 14 / 17 | 55 / 70 | **1,598 / 1,665** | 500 |
| Signal markets, searched | 33 / 69 | 224 / 253 | **3,371 / 3,514** | 500 |
| Wallet in signals | 46 / 127 | 15 / 24 | 330 / **638** | 500 |
| Activities | 41 / 45 | 41 / 44 | 44 / 48 | 500 |
| Agent record | 2 / 5 | 1 / 6 | 2 / 10 | 500 |
| Delays | 52 / 350 | 62 / 294 | 97 / 428 | 500 |
| Signals: overview | 20 / 23 | 102 / 109 | **623 / 691** | 500 |
| Signals: archive, first page | 7 / 17 | 26 / 33 | 122 / 128 | 500 |
| Signals: archive, page 400 | 13 / 17 | 63 / 68 | **575 / 638** | 500 |
| Signals: archive, filtered | 4 / 8 | 16 / 54 | 118 / 120 | 500 |
| Signals: archive, searched | 5 / 7 | 19 / 21 | 121 / 123 | 500 |
| Signals: radar | 6 / 7 | 26 / 27 | 132 / 137 | 500 |
| Signals: detail | 4 / 11 | 4 / 9 | 3 / 12 | 500 |
| Market overview | 8 / 30 | 7 / 15 | 7 / 19 | 500 |
| Wallet overview | 31 / 62 | 27 / 55 | 26 / 45 | 500 |
| 44 requests at once | 0.37 s | 0.64 s | 5.0 s | – |

**The goals hold up to 100,000 signals and are missed at 1,000,000.** The first three
figures there, and a filtered list of signal markets (3.5 s), count the whole store for
each answer. The store held about 1,200 signals on 29 December and gains some hundred a
day, so a million is years away and safe operation today does not depend on it. Beyond
100,000, counting has to give way to stored totals, which would be a new table in the
signal store and is not part of this change. No index and no schema was changed.

Other loads, on the 100,000 store:

| Load | Result |
| --- | --- |
| First visible view, production build, browser cache off, median of three | 0.1 to 0.35 s on all six pages; all data after 0.1 to 0.45 s, on the wallet page 2.0 s |
| The same wallet page before | 3.5 s: four older routes take 0.2 to 0.7 s each on their own, and three of them were asked twice at once. Parts of a page now share one read in flight; the routes themselves were left as they are |
| 20 pages at once, 200 requests | all answered in 0.6 s, each route computed once; median 0.3 s |
| Signal store missing | every route answers; the other areas stay complete |
| Signal store 6 s late | every answer comes within 5 s, below the 8 s of the proxy; its parts say `TOO_SLOW`, the rest stays |
| Backup of both stores on copies | 7.5 s, low priority, beside other reads |
| 57,000 markets, 24,000 trades, 4,700 wallets | the size behind every figure above |

## Function matrix

Pictures of all six pages and of an open signal: `docs/design/intelligence-hub/`, from an isolated copy, with
made-up addresses.

The two binding mockups, `RH-Intelligence-Hub.html` and `RH-Signal-Intelligence.html`,
were not on this machine: not under the given paths and not under another name with the
given checksums, on 29 and again on 30 December. **Conformity with them could not be
checked.** Six deviations that were named in words were removed: two navigation columns,
tall cards, little density, operation and budget above the signals, a signal overview
that began too low, and a page of 3,582 px at a width of 1,440 (now about 2,000). The functions below follow
the order's text; the look follows the existing cockpit and the two related mockups that
were available. `T` = `frontend/tests/solana-hub.test.tsx`, `S` =
`solana-signals.test.tsx`, `B` = `backend/tests/solana/test_intelligence_hub.py`.

| Function | Where | Source | Use | Test | Status |
| --- | --- | --- | --- | --- | --- |
| Header, state, passive, trade locked | `hub/area.tsx` | overview | opens operations | T, B | done |
| Alerts | `hub/area.tsx` | `overview.alerts` | each opens its detail | T, B | done |
| Four cards | `hub/area.tsx` | overview | every figure is a link | T, B | done |
| Data inflow | `hub/inflow.tsx` | `/inflow` | 2, 6, 24 h; pointer, arrow keys, table | T, B | done |
| Priority list | `hub/area.tsx` | signal radar | six signals, period, strategy; opens the signal | T | done |
| Radar and focus | `signals/radar.tsx` | signal radar | click, keys, period, strategy; on the page of the signals only | S | done; names only where they cover nothing |
| Pipeline | `hub/area.tsx` | overview | each phase opens the archive | T, B | done; unknown states are added |
| Five books | `hub/books.tsx` | overview | two samples | T, B | done; no total on purpose |
| Activities | `hub/feed.tsx` | `/activity` | four filters, older, newest | T, B | done |
| Agent record | `hub/feed.tsx` | `/agents` | choose a signal | T, B | done |
| Operation in brief | `hub/brief.tsx` | `/operations` | opens details | T | done |
| Screener, whole stock | `market/area.tsx` | market routes | as before | `solana-market` | kept |
| Markets with candidates | `hub/signal-markets.tsx` | `/markets` | four filters, search, sorting, pages | T, B | done; the USD filter is closed, with its reason, while no price is proven |
| Signals in the market detail | `hub/linked.tsx` | `/market` | links to signal and wallet | T, B | done |
| Search by wallet or token | `hub/linked.tsx` | – | two buttons | T | done |
| Wallet: markets, signals, links | `hub/linked.tsx` | `/wallet` | links both ways | T, B | done |
| Conspicuous group | `hub/linked.tsx` | `/groups` | members, growth, counter-evidence | T, B | done; 20 members on 29 December, 17 before |
| Strategies A to E | `hub/strategies.tsx` | overview, signal research | choice, four influences | T, B | done |
| Research on A, B, C | `strategy/area.tsx` | research routes | as before | `solana-strategy` | kept |
| Signal page, four tabs, scenario, watchlist | `signals/*` | signal routes | as before | S | kept |
| Scenario choices | `signals/detail.tsx` | stored outcomes | only combinations that were computed | S | 300 s too; no linear substitute |
| Back with filter and place | `lib/scroll.ts` | – | browser back, page links | T, browser run | done |
| Data quality | `hub/quality.tsx` | `/quality` | 1, 6, 24 h, 7 days | T, B | done |
| Delays | `hub/latency.tsx` | `/latency` | the same | T, B | done; display not measured |
| Planned looks | `hub/forward.tsx` | `/forward` | – | T, B | done |
| Services and budget | `hub/operations.tsx` | `/operations` | by module | T, B | done |
| Backup | `hub/backup.tsx` | backup status files | – | T, B, `test_backup_*` | built; not installed |

### The named situations

| | Situation | Proven by |
| --- | --- | --- |
| 1 | Normal operation | B `test_every_route_answers_and_nothing_is_written`; browser run |
| 2, 3 | Budget pause, gap | B `test_a_planned_pause_a_quiet_watch_and_a_gap_are_three_things`; T |
| 4 | Stale source | B `test_a_planned_pause_is_no_fault_and_an_old_report_no_proof` |
| 5 | One source not reachable | B `test_an_unreadable_store_is_a_named_fault_not_an_error`; T |
| 6 | No qualified signal | B `test_no_qualified_signal_is_said_and_never_filled_up`; T |
| 7, 8 | High score refused, expired | B `test_refused_and_expired_stay_apart_and_a_high_score_passes_nothing` |
| 9, 10 | No security reading, no USD price | B `test_a_missing_price_or_security_reading_is_unknown_not_zero` |
| 11 | No forward evidence | B `test_only_qualified_signals_after_the_freeze_count_ahead` |
| 12 | Look due without new signals | B `test_a_look_is_dated_after_its_last_exits_and_needs_no_signal`; `test_signal_review.py` |
| 13 | Broken market during a look | B `test_a_market_that_failed_is_named_and_does_not_hide_the_look`; `test_signal_review.py` |
| 14, 15 | Backup good, failed | T; `test_backup*.py` |
| 16, 17, 18 | Damaged backup, no space, restore | `test_backup*.py`; the run on copies in [backup](intelligence-backup.md) |
| 19 | Different versions | B `test_versions_that_differ_are_said`; T |
| 20 | Optional modules off | B `test_optional_parts_that_are_off_are_not_faults` |

## Together with the retention strand

`feat/market-intelligence-retention-01` (pull request #204, 0f731fb) measures the storage
of Market Intelligence and simulates retention. It was only read. Both branches change
`backend/src/solana/api.py` and `frontend/lib/solana.ts` in different places and merge
without a conflict. Nothing of it is repeated here: the hub shows free space and the
backup forecast, not the growth per table. Order: #204 first or second, either works;
whichever comes second runs the full tests again. No retention rule may delete anything
before a backup is active and its restore check has passed.

## Approvals that are open

Each stands alone. None follows from another.

| | Approval | Changes |
| --- | --- | --- |
| 1 | Merge | `main` only |
| 2 | Deploy the corrected signal service | restarts that service once; worth having before 31 December, 19:01 |
| 3 | Deploy API and web | restarts both; the services keep running |
| 4 | First backup | reads all stores once |
| 5 | Daily backup | one new launchd agent |
| 6 | Shorter research interval | changes a running activation |

## Rollback

The change adds routes and pages and no schema. Going back is starting API and web from
the previous checkout; the signal service likewise. Stored data is the same in both
versions. Before that, an unset `SOLANA_BACKUP_DIR` only makes the backup view say that
none is set up.
