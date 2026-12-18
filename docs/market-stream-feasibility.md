# Market stream feasibility (RH-MARKET-STREAM-FEASIBILITY-01, RH-MARKET-STREAM-VALIDATION-02)

Status: **offline feasibility positive; live proof `RH_SOLANA_STREAM_PROBE_01`
run once on 2026-12-17 (approval CONSUMED, section 8): decoding, freshness and
cost confirmed; the reserve-chain gap detector is NOT yet validated live.
`RH_SOLANA_STREAM_PROBE_02` ran once on 2026-12-17 (approval CONSUMED and
retired in code, section 9): every chain break it saw is explained (a Mayhem
curve resets its virtual SOL reserve within each trade); chained on real
reserves, both curves were continuous (244 trades, 0 breaks), fresh (p90 1.4 s)
and confirmed by every account state and control read. A stream-based paper
pilot is prepared, not approved (9.5).**
PILOT05 stays prepared and not approved. No budget raised, no runtime switched.

Every number carries its origin: **REAL** (the four public pump.fun
transactions `RH_SOLANA_VERSION_PROBE_01` recorded,
`backend/tests/solana/fixtures/transaction_version_probe_01.json`),
**HISTORICAL** (PILOT04 / PILOT05 documents), **DOCUMENTED** (Helius pages read
2026-12-17), **DERIVED** (arithmetic on the above). Nothing here is measured
live.

## 1. Provider terms (DOCUMENTED)

| Item | Helius | Source |
| --- | --- | --- |
| Standard WebSocket (`logsSubscribe`, `accountSubscribe`, ...) | all plans, Free included | helius.dev/docs/rpc/websocket |
| Billing | **2 credits per 0.1 MB** uncompressed streamed data, **1 credit per connection** | same; helius.dev/docs/billing/credits |
| Free plan limits | 1 M credits/month, 10 RPC req/s, 5 WebSocket connections, 1 000 subscriptions/connection | helius.dev/docs/billing/plans, /rate-limits |
| `logsSubscribe` filter | `mentions` takes **one** pubkey per subscription; `processed`/`confirmed`/`finalized` | api-reference/rpc/websocket/logssubscribe |
| Connection | 10 min inactivity timer; "missed messages often indicate disconnections"; reconnect is the client's job, **no replay** | rpc/websocket |
| Enhanced WebSocket (`transactionSubscribe`) | Developer plan and up, **not** Free | rpc/websocket, rate-limits |
| `getTransaction` | 1 credit (our ledger reserves 10) | billing/credits; `costs.py` |

WebSocket traffic is not free: it is metered by volume. A program-wide stream
was measured in LIVE01 at 34.9 MB/min (≈ 700 credits/min, HISTORICAL) and stays
excluded. A **targeted** subscription per followed curve is what is assessed.

## 2. What the logs alone carry (REAL, offline)

The four recorded pump.fun trades (legacy, v0, v1; standard and Mayhem) were
reduced to what a `logsNotification` carries (signature, error, logs; no
accounts, no block time) and decoded with the existing extractor
(`src/solana/transactions.py`) and the pinned `TradeEvent` layout:

| Check | Result |
| --- | --- |
| `TradeEvent` as `Program data:` log line | 4 / 4 |
| Same event as self-CPI (`emit_cpi!`) in `getTransaction` | 4 / 4, **identical payload digest** |
| Log-only decode equals full `getTransaction` decode (mint, side, trader, amounts, post reserves, fees, Mayhem, slot) | 4 / 4 |
| Equals the trade stored by LIVE (side, trader, raw amounts, slot) | 4 / 4 |
| Fees = ceil(amount × bps / 10 000), protocol 95 bps, creator 30 bps | 4 / 4 |
| Sales: constant product on virtual reserves, exact to the lamport | 3 / 3 (incl. 1 Mayhem) |
| Buy (`buy_exact_sol_in`): tokens = ⌊vt·(s−1)/(vs+s−1)⌋ | 1 / 1 (exact) |
| Notification size | 2 067 – 3 965 bytes per trade (5 752 for a non-trade tx) |

So the log line holds everything the trade flow needs **without a
`getTransaction` call**: mint, side, trader, SOL and token amounts, the
curve's virtual and real reserves after the trade, fee basis points and
amounts, Mayhem flag, instruction name and the program clock's second.
Missing from a notification: block time (the event's own `timestamp` stands
in, 1 s resolution), instruction accounts, balances.

**Failure modes** (all handled fail-closed by `tradestream`, tested):

- failed transaction: delivered with `err`, reverted, no event (`FAILED`, counted);
- truncated log (`Log truncated`), unbalanced invocation stack, undecodable
  `Program data:`: `GAP` (the self-CPI copy is not in the notification);
- event of another mint in the same transaction: `FOREIGN`, ignored;
- duplicate delivery: de-duplicated by (signature, payload digest);
- **missed notification** (disconnect, provider drop, reordering): every
  `TradeEvent` carries the post-trade virtual reserves, and its own amounts
  restore the pre-trade state exactly (integer additions, no rounding). Each
  trade's pre-state must equal the previous post-state; otherwise
  `CHAIN_BREAK`. This is a **deterministic gap detector without any RPC**.
  The three REAL trades of one mint (other trades in between) are correctly
  flagged as two chain breaks.

Coverage is `CONTINUOUS` only while no gap was seen; once `GAPPED` it stays
gapped (a gap is never read as inactivity). A chain break can be repaired by
a bounded `getSignaturesForAddress` + `getTransaction` read of that interval
(path A's machinery, used only for the gap).

## 3. Cost: A (PILOT05 data path) against B (targeted stream)

| | A: `getSignaturesForAddress` + `getTransaction` (depth-runner-v5) | B: `logsSubscribe` per followed curve + sparse RPC check |
| --- | --- | --- |
| Billed per trade | ≈ 1 credit (`getTransaction`) + page share | ≈ 0.04–0.08 credit (2–4 KB at 2 credits/0.1 MB) |
| Reserved per trade (our ledger) | 10 | volume-reserved up front (1 MB = 20 credits) |
| Busy curve, 536 successful trades in a window (HISTORICAL PILOT04) | 5 360 reserved / ≈ 536 billed | ≈ 1.6 MB ≈ 32 credits (+ failed tx share, unmeasured) |
| PILOT04 actual | 40.8 credits per market trade (HISTORICAL) | – |
| PILOT05 simulation | 27.0 credits per complete active window, 52.4 per usable verdict (SIMULATED) | – |
| Completeness | complete only up to the paced budget; busy curves dropped (`BACKLOG`) | complete while connected; gaps proven by the reserve chain |
| Selection bias | drops the busiest curves first | none from cost up to the byte budget |

DERIVED: B is ≈ 12–25× cheaper than A in billed credits and ≈ 120–250× in
reserved credits per trade. The `paced-budget-v1` pace (433 credits/h) that
bound PILOT04/05 would cover ≈ 5 000–10 000 streamed trades an hour.
Unknowns that only a live measurement settles: the share and size of failed
transactions on a busy curve, the account-notification volume, and whether
the provider delivers every notification.

## 4. Freshness

| | A | B |
| --- | --- | --- |
| HISTORICAL PILOT04 capture latency | p50 64 s, p90 653 s, max 783 s | – |
| SIMULATED PILOT05 trade data age | p50 115 s, p90 765 s | – |
| Expected (not measured) | page + read per window, ≥ cadence | push at `confirmed`, ≈ 1–2 s after the slot |

VECTOR's 120 s horizon and PULSE's 120 s observation age are unchanged; B
could meet them for followed curves, A met them for at most one or two
moderately active launches per run.

## 5. ANCHOR / indicative quote

The REAL trades show: standard curves execute on the constant product of the
virtual reserves (sales exact, the buy within one lamport), fees are taken
outside the reserves at the basis points the event itself reports, rounded
up. With a continuously streamed state this gives a **conservative indicative
paper quote** (`tradestream.indicative_quote`, `indicative-curve-quote-v1`):
newest streamed state ≤ 120 s old, fee bps from the curve's own newest trade,
one-lamport rounding margin, 1 % haircut, bounded by the real reserves;
network fee, priority fee, tips, token-account rent and trades before
execution are excluded and named. It is labelled `INDICATIVE`,
`executable: false`, `guaranteed: false`. It refuses a gapped stream, a stale
state, a curve without an observed trade and every **Mayhem** curve
(`MAYHEM_NOT_MODELLED_RESERVE_ADJUSTMENT`; Mayhem stays separate).

ANCHOR is **not changed**: its verdict stays `QUOTE_UNKNOWN`, SENTINEL is
untouched. Wiring the indicative quote into a paper-only ANCHOR capability is
a separate, reviewed step.

Trader SOL deltas of the four REAL transactions match
`sol_amount ∓ (fee + creator_fee)` up to 0.12–0.47 mSOL (sales) and 2.86 mSOL
(buy, incl. ≈ 2.04 mSOL token-account rent): the residuals are outside the
curve (tips/priority/rent) and are why those inputs stay excluded.

## 6. The live proof

`src.solana.live.stream_probe`, one run, hard bounds pinned by the plan
digest and the ledger approval (`MARKET_STREAM_FEASIBILITY`):

| Bound | Value |
| --- | --- |
| Run time | 300 s (discovery ≤ 90 s inside it) |
| Launches | 2 (first new curves from **one** free PumpPortal connection, `subscribeNewToken` only) |
| Helius WebSocket | 1 connection, never reopened |
| Subscriptions | 4: `logsSubscribe` + `accountSubscribe` per curve, `confirmed` |
| Messages / bytes | 500 / 1 000 000 (stop at 1 MB − one 64 KiB frame; frames capped at 64 KiB) |
| Control reads | 6 `getTransaction` (per launch: first, last, failed-or-middle) |
| Reserved credits | 21 (connection + 1 MB) + 6 × 10 = **81** ≤ 100 |
| Retries / reconnects | 0 / 0 |

Order of contact: PumpPortal (free) first; Helius only after two launches
were found. A failed discovery leaves Helius uncontacted and locks the
approval. Any halt locks it; a clean end consumes it.

What it reports: per curve trades, buys/sells, duplicates, failed
transactions, gaps by kind, coverage, receipt latency (receipt − event
second), account states matched by streamed states, volume, the WebSocket
credit estimate, each control read's match and carrier agreement, and the
indicative quotes. **A 300 s sample proves no general completeness.**

Runbook (operator, after explicit approval; same environment as the version
probe: `SOLANA_BUDGET_DATABASE_URL`, `SOLANA_BUDGET_LEDGER_ID`, the Helius key
file, `SOLANA_STREAM_PROBE_STATE_DIR` owner-only, external watchdog):

```sh
cd backend
uv run python -m src.solana.live.stream_probe plan --out ~/rh-private/stream-probe-plan.json
uv run python -m src.solana.live.stream_probe issue --plan ~/rh-private/stream-probe-plan.json \
  --approval-id RH_SOLANA_STREAM_PROBE_01 --starts-at <UTC> --ends-at <UTC+30min> --issued-by <operator>
uv run python -m src.solana.live.stream_probe activate --plan ~/rh-private/stream-probe-plan.json \
  --approval-id RH_SOLANA_STREAM_PROBE_01 --confirm-approval-id RH_SOLANA_STREAM_PROBE_01 --operator <operator>
SOLANA_STREAM_PROBE_APPROVAL=RH_SOLANA_STREAM_PROBE_01 \
uv run python -m src.solana.live.stream_probe run --plan ~/rh-private/stream-probe-plan.json \
  --approval-id RH_SOLANA_STREAM_PROBE_01 --confirm-live-provider-calls RH_SOLANA_STREAM_PROBE_01 \
  --identity-file <watchdog identity> --out ~/rh-private/stream-probe-result.json \
  --stated-utc <independent UTC> --clock-source <source> --operator <operator>
```

PILOT01 lost its run to 21 PumpPortal handshake timeouts: check that PumpPortal
answers a handshake shortly before `activate`, and activate just before `run`.

## 7. Decision

| | A (PILOT05 as prepared) | B (targeted stream + sparse RPC) |
| --- | --- | --- |
| Correctness of decoded trades | proven (REAL, version probe) | proven offline on the same REAL trades; live sample pending |
| Cost per trade | ≈ 1 billed / 10 reserved | ≈ 0.04–0.08 |
| Freshness | minutes (HISTORICAL) | seconds (expected) |
| Gap detection | page bounds, labelled windows | reserve chain, deterministic |
| Infrastructure | existing | one WebSocket on the Free plan; no paid service |

**Recommendation:** do not start PILOT05 as prepared. Path B is confirmed for
decoding, freshness and cost (section 8). Before it replaces PILOT05's trade
path, one more bounded probe (same limits, now storing the compact trade and
account-state lists) must explain the chain breaks of section 8; until then a
`CHAIN_BREAK` stays a gap and coverage stays `GAPPED`, fail-closed. Then run a
stream-based paper pilot with path A used only to repair proven breaks, and
the indicative quote shown to ANCHOR as analytical evidence only (verdict
unchanged until a separate review).

**Update (section 9.4):** PROBE_02 explained the breaks (Mayhem virtual SOL
reset, not missed trades) and the link chain is continuous on both curves.
The stream-based paper pilot is prepared (9.5), not approved.

## 8. Live result (MEASURED, RH_SOLANA_STREAM_PROBE_01, 2026-12-17)

Code `85c5ead`, ledger `wglive01`, host clock confirmed by SNTP
(`time.apple.com`, offset < 0.1 ms), external watchdog bound to the run
(`observer_gone`, no signal). 13:48:28–13:51:32 UTC (184 s). Approval
`CONSUMED`, 3 HTTP attempts, no halt, no retry, no reconnect.

| Bound | Limit | Used |
| --- | ---: | ---: |
| Run time | 300 s | 184 s |
| PumpPortal connections | 1 | 1 (2 launches from 3 frames) |
| Helius WebSocket connections | 1 | 1 |
| Subscriptions | 4 | 4 |
| Messages | 500 | **500** (stream end `MESSAGE_CAP`) |
| Bytes | 1 000 000 | 845 549 |
| `getTransaction` | 6 | 3 |
| Reserved credits | 100 | 51 (21 + 3 × 10) |
| WebSocket credits (estimate, 2 / 0.1 MB + 1) | – | 19 |

| | Launch `5ViyFGMt…` | Launch `6FGmB24d…` |
| --- | ---: | ---: |
| Log notifications | 2 | 354 |
| Failed transactions | 0 | **195 (55 %)** |
| Trades (buy / sell) | 0 | 159 (83 / 76) |
| Duplicates / foreign events | 0 / 0 | 0 / 0 |
| Account notifications | 2 | 138 |
| Receipt − event second p50 / p90 / max | – | **0.92 / 1.30 / 1.53 s** |
| Chain breaks | 0 | **109** |
| Coverage | `NO_TRADE_YET` | `GAPPED` |

Control reads (`confirmed`, version ≤ 1): the first and the last streamed
trade decode from the stream exactly as from `getTransaction` (all compared
fields, log copy = self-CPI copy); received 0.24 s and 0.98 s after the block
time. The streamed failed transaction is failed in RPC too, with no event on
either side. Indicative quotes were refused as designed
(`FEES_UNKNOWN_NO_TRADE_OBSERVED`, `STREAM_GAPPED`).

**Cost, measured volume:** 837 049 bytes for 159 trades on the busy curve =
5.3 KB per trade *including* the failed transactions (2.4 KB per
notification): ≈ 0.105 credits per trade, against ≈ 1 billed / 10 reserved per
`getTransaction` (≈ 10× / ≈ 95× cheaper). At this launch's pace (≈ 0.9 trades
per second) one curve costs ≈ 210 credits an hour; the 500-message cap was
reached after 3 minutes. Billed credits were not read from the provider
dashboard (estimate only).

**Open: the chain breaks.** 109 of 159 trades did not chain to the previous
streamed state. The run kept only counts, not the trades, so the cause cannot
be decided after the fact: candidates are delivery order within a slot,
Mayhem reserve adjustment, notifications the provider did not deliver, or an
instruction variant whose reserve movement differs from its amounts. The
reported "138 of 138 account states matched" compared against post- *and*
pre-trade states and therefore does not exclude missed trades. The adapter now
matches against post-trade states only, diagnoses each break (same slot,
Mayhem, instruction) and the probe stores the compact trades and account
states (public chain data) in its private result file; a second bounded run
needs a new approval (`RH_SOLANA_STREAM_PROBE_02`; `_01` is retired in code).

## 9. Validation 02: what PROBE_01 could not tell, and how PROBE_02 tells it

`RH-MARKET-STREAM-VALIDATION-02`. Code: `tradestream` (`curve-trade-stream-v3`),
`stream_probe` (`market-stream-probe-v2`), `streamdiag` (offline),
`tests/solana/stream_agent_eval.py` (harness).

### 9.1 Found offline before any new provider call

- **Receipt order is not chain order.** PROBE_01 compared each trade with the
  previously *received* one. Two trades of one slot delivered in reverse
  order count as a break, as does a predecessor from an earlier slot
  delivered a moment late. `tradestream` now chains by reserves only (a
  trade follows the head when its pre-state equals the head's post-state
  exactly and its slot is not earlier) and lets a trade wait for its
  predecessor within a **hold** (4 s after receipt, or until the curve's
  notifications are 10 slots further; PROBE_01's receipt latency was p90
  1.3 s, max 1.5 s). At the hold's end it starts a new section after a
  `CHAIN_BREAK`. A predecessor arriving after the deadline is never spliced
  in (`LATE_DELIVERY`, a gap; the break records `filled_late_by`); two
  waiting trades from one state are `ORDER_AMBIGUOUS`; a trade whose reserves
  follow the head while its slot precedes it is `SLOT_REGRESSION`. While a
  trade waits, coverage is `PENDING` (fail-closed: not proven), and the
  quote refuses `STREAM_PENDING`. The receipt-order count is still reported
  (`receipt_order_breaks`).
- **An account state is the end-of-slot state.** If the account notification
  of slot S arrives before S's logs, PROBE_01's adapter anchored the chain on
  the state *after* S's trades, so S's first trade broke against it. An
  account anchor now holds only for later slots; a trade of slot ≤ S
  withdraws it (`ANCHOR_WITHDRAWN`, the state stays a checkpoint).
- **Real reserves separate a missed trade from a reserve adjustment.** Each
  break records the virtual and the real reserve delta between the head and
  the next trade's restored pre-state. A missed trade moves both alike; a
  Mayhem or other reserve adjustment moves the virtual reserves alone.
- **The curve account keeps part of a sale's fees.** In the two REAL standard
  sales the curve's lamport change is `-(sol_amount - buyback_fee -
  holder_rewards)` (±1 lamport); the Mayhem sale and the buy match
  `sol_amount` exactly. The control reads report this residual
  (`lamport_residual`) as a diagnostic, not a match criterion; the virtual
  reserves the chain uses are unaffected (sales stay exact on the constant
  product).

### 9.2 PROBE_02: same caps, recorded notifications, aimed reads

| Bound | Value (unchanged unless marked) |
| --- | --- |
| Run time / launches / Helius WebSocket / subscriptions | 300 s / 2 / 1 / 4 |
| Messages / bytes | 500 / 1 000 000 |
| HTTP control reads | 6 in all, **at most 2 of them `getSignaturesForAddress`** (new) |
| Reserved credits | 21 + 6 × 10 = 81 (each read reserves 10, either method) |
| PumpPortal | 1 free connection, `subscribeNewToken` only |
| Retries / reconnects | 0 / 0 |

Every received logs and account notification is kept in the private result
file (`journal`): receipt sequence and time, slot, signature, error, the log
lines as received, the instructions they name, decode status and gap flags,
each decoded trade (side, amounts, pre/post virtual and real reserves, fees,
Mayhem, instruction, event second), and each account state (raw base64,
decoded reserves, lamports). Failed and non-trade transactions included.
No key, no URL, no header is written: notifications carry none.

Control reads, in this order, until six are sent:

1. for up to two unresolved breaks received ≥ 40 s before the stream ended
   (so their interval is finalized; first the earliest whose deltas agree,
   then the earliest whose deltas differ): a `getSignaturesForAddress` of the
   curve between the two trades (`before` = the trade after the break,
   `until` = the head, `finalized`, ≤ 100), set against every signature the
   stream delivered; then a `getTransaction` of the oldest successful
   signature the stream lacked (does it lead from the head to the next
   trade?), or, if none, of the trade after the break;
2. the busiest launch's creation transaction (does the first streamed trade
   start at the state the creation buy left? Only then can the stream's
   coverage start at detection);
3. decoder checks: first trade, a failed transaction, the other launch's
   creation and first trade, last and middle trades.

### 9.3 Offline: `streamdiag`

Three replays of the recorded notifications through `tradestream`:
**RECEIPT** (no hold: PROBE_01's count), **LIVE** (the probe's hold: what was
known at each instant) and **OFFLINE** (unbounded hold: all evidence; never
available in time). Remaining OFFLINE breaks are classified
(`MAYHEM_RESERVE_ADJUSTMENT`, `VIRTUAL_RESERVE_ADJUSTMENT`, `LOG_GAP`,
`MISSING_TRANSACTION_CONFIRMED`, `MISSING_TRANSACTION_LIKELY`,
`NO_MISSING_TRANSACTION_LISTED`, `UNEXPLAINED`); account states are
attributed to the chain state at their slot; the indicative quote is
backtested on every chained pair (`quote_backtest`: the quote on the
previous trade's post-state, with the fees *it* carried, for the next
trade's actual input, against what that trade actually got).

Agents: a grid of instants (15 s) over the LIVE replay. An instant is
**eligible** only with an open section, no waiting trade, the newest chained
state ≤ 120 s old by receipt *and* by event second, and a frame within 30 s.
Only eligible instants are shown to VECTOR and PULSE (STRICT point-in-time
views over an `rh-solana-evidence-v1` bundle; TRADE known when chained,
CURVE_READ = account state on receipt, TRADE_COVERAGE = the open section up
to the instant less the hold). ANCHOR and SENTINEL are not touched.

### 9.4 Live result (MEASURED, RH_SOLANA_STREAM_PROBE_02, 2026-12-17)

Code `e8b2a12` (PR #166, CI green), ledger `wglive01`, host clock confirmed by
SNTP (`time.apple.com`, offset −0.7 ms), external watchdog bound to the run
(`observer_gone`, no signal). Run 17:46:03–17:47:24 UTC; stream 17:46:19–17:47:19
(60 s), ended by `BYTE_CAP`. Approval `CONSUMED`, no halt, no retry, no
reconnect; then retired in code (`RETIRED_APPROVALS`).

| Bound | Limit | Used |
| --- | ---: | ---: |
| Run time | 300 s | 81 s (stream 60 s) |
| PumpPortal connections (free) | 1 | 1 (2 launches from 3 frames) |
| Helius WebSocket connections / subscriptions | 1 / 4 | 1 / 4 |
| Messages | 500 | 491 (265 logs, 222 account, 4 confirmations) |
| Bytes | 1 000 000 | 935 310 (stream end `BYTE_CAP`) |
| HTTP control reads | 6 (≤ 2 `getSignaturesForAddress`) | 6 (2 `getSignaturesForAddress`, 4 `getTransaction`) |
| Reserved credits | 81 | 81 (21 + 6 × 10) |

Both launches were **Mayhem** curves; 79 % of their trades (192 of 244) came
from one fee-free account (`BwWK17cb…`, 0 bps), the rest paid 95 + 30 bps.

| | Launch `FwGYdX6a…` | Launch `HM4u57sk…` |
| --- | ---: | ---: |
| Trades / failed transactions | 126 / 20 | 118 / 1 |
| Trades per second | 2.1 | 2.0 |
| Receipt − event second p50 / p90 / max | 0.95 / 1.40 / 1.54 s | 0.96 / 1.35 / 1.55 s |
| Breaks, chained on the virtual reserves (v2) | 101 | 90 |
| Breaks, chained on the link (v3: real reserves + virtual token) | **0** | **0** |
| Sections (v3) | 1 (126 trades) | 1 (118 trades) |
| Account states = chain state at their slot | 115 / 115 | 107 / 107 |
| … of them received before their slot's logs | 2 | 4 |
| Receipt order = chain order | yes (0 reorders) | yes (0 reorders) |

**Cause of the chain breaks.** In every break the real reserves and the
virtual token reserve continued exactly (`delta_real = [0, 0]`); only the
virtual SOL reserve jumped, with the trade's sign. Recomputed on the constant
product, every Mayhem trade priced *exactly* against its predecessor's
reported post-state (buys: difference 0 raw tokens; sells: rounding); its own
reported post-state then differed from "pre + amount". The program resets a
Mayhem curve's virtual SOL reserve within each trade, after the swap. So
`pre = post ∓ amount` is wrong for the virtual SOL reserve on Mayhem curves
and right for the real reserves and the virtual token reserve. Independent
confirmation: the two `getSignaturesForAddress` reads over two break
intervals listed **no** transaction between the trades (`finalized`), the two
break trades read by `getTransaction` matched the stream in every compared
field, and every account state equals the chain state at its slot.

| Candidate cause (order) | Finding |
| --- | --- |
| Delivery order within a slot | none: receipt order equals chain order in all 244 trades |
| Late events | none: no trade waited for a predecessor |
| Mayhem reserve adjustment | **all 191 breaks** (virtual SOL reserve reset within the trade) |
| Other instruction variants | none: `buy`, `sell`, `buy_exact_quote_in`, `buy_exact_sol_in` chain alike |
| Missing or truncated logs | none (no `LOG_*` gap) |
| Transactions actually missing | none (2 of 2 listed intervals empty; 0 link breaks) |
| Wrong attribution of account updates | none: 222 of 222 at the chain state of their slot |

PROBE_01's 109 breaks were counted the same way; its result kept no trades
and no Mayhem flag, so the same cause is **likely but not provable** there.

**Fix (`curve-trade-stream-v3`).** A trade chains on its `Link`: the real
SOL and token reserves and the virtual token reserve, plus the virtual SOL
reserve outside Mayhem mode (unchanged strictness there). A missed trade
still breaks the chain (it moves the real reserves); a reset outside Mayhem
mode is still a break (tests). The reset is counted (`virtual_resets`), never
hidden; no reordering is involved.

**Creation join.** The creation read showed the first streamed trade does
*not* start at the state the creation left: the subscription began about 2 s
after detection and the trades in between were not streamed. Coverage from
detection is therefore not proven (`first_section_starts_at_creation =
false`), and stays partial.

**Indicative quote, backtested on the chain** (on Mayhem curves; standard
curves were not in this sample). The fee tier is now the newest *fee-paying*
trade's (`fee_tier`; a fee-free trade said nothing about a paper trade's fee
and would have overstated a buy); trades of another tier are counted apart.
Of the 50 fee-paying trades priced on their predecessor's state: 49 expected
exact, 1 off by 114 913 raw tokens (low), **50 conservative**, minimum below
actual by the 1 % haircut. The live quote still refuses Mayhem curves
(`MAYHEM_NOT_MODELLED_RESERVE_ADJUSTMENT`); lifting that is a separate review.

**Agents (causal, STRICT, eligible instants only).** On a 15 s grid, 6 of 8
instants were eligible (complete and fresh; the others: no section yet, or
after the stream's end). VECTOR: 6 × `INSUFFICIENT_MARKET_HISTORY` (class A:
60 s observed < 120 s needed, flow coverage `PARTIAL` because of the
creation join). PULSE: 6 fresh observations, 6 × `NOT_TRIGGERED` (no earlier
VECTOR setup). No usable verdict — for these two named reasons, not for
stream quality.

**Resources (ESTIMATE: 2 credits per started 0.1 MB + 1 per connection; not
a billed figure).** 3.8 KB per trade including failed transactions and
account states = **≈ 0.08 credits per trade** (0.079 / 0.085); the stream
cost ≈ 21 credits, the control reads ≈ 6 billed (60 reserved): ≈ 27 in all.
A curve this busy (2 trades/s) costs ≈ 560–580 credits an hour. Within the
daily cap (20 000) less discovery at its pace (433/h ≈ 10 392/day) 9 608 a
day remain: ≈ 0.7 such curves all day, or ≈ 16 curve-hours. Within the
existing `MONITORING` allotment (1 000/day) it is ≈ 1.7 busy curve-hours, or
≈ 1.4 curves all day at 0.1 trades/s (≈ 29 credits an hour each). Shifting
allotments is a budget decision and was not made.

### 9.5 Stream-based paper pilot (prepared, NOT approved, NOT started)

PILOT05 stays disabled. A stream pilot needs its own order, approval and
watchdog run; nothing below is enabled in code.

```json
{
  "approval_id": "RH_SOLANA_STREAM_PAPER_PILOT_01 (not issued)",
  "mode": "PAPER",
  "trade_release": "NOT_GRANTED",
  "consumer": "MONITORING (existing 1 000 credits/day; no raise)",
  "discovery": {"provider": "PUMPPORTAL", "method": "subscribeNewToken", "paid": false},
  "stream": {
    "transport": "Helius Standard WebSocket, 1 connection, 0 reconnects",
    "per_curve": ["logsSubscribe mentions=curve (confirmed)", "accountSubscribe base64"],
    "max_concurrent_curves": 2,
    "follow_seconds_per_curve": 600,
    "skip_mayhem_curves": true,
    "subscribe_on_detection": "before any other work; the creation read checks the join",
    "chain": "curve-trade-stream-v3 link; hold 4 s / 10 slots",
    "caps": {"run_seconds": 3600, "bytes": 25000000, "credits_estimate": 520}
  },
  "control_reads": {
    "creation_getTransaction": "1 per curve (join to detection)",
    "repair": "only for a proven break: getSignaturesForAddress over the interval, then getTransaction of what it lists (path A), at most 2 per break, at most 20 per run",
    "reserved_credits_per_read": 10
  },
  "agents": {
    "evaluated": "only eligible instants: open section, nothing waiting, newest state <= 120 s old by receipt and by event second, a frame within 30 s",
    "grid_seconds": 15,
    "VECTOR": "needs >= 120 s and coverage from detection (creation joined, else PARTIAL)",
    "PULSE": "fresh CURVE_READ from accountSubscribe; watches a VECTOR setup from an earlier instant",
    "ANCHOR": "unchanged; indicative quote as analytical evidence only",
    "SENTINEL": "unchanged"
  },
  "quote": "indicative, non-executable, standard curves only, fee tier of the newest fee-paying trade, 100 bps haircut",
  "fail_closed": ["CHAIN_BREAK", "PENDING", "LATE_DELIVERY", "ORDER_AMBIGUOUS", "SLOT_REGRESSION", "LOG_*", "stale state", "silent connection"]
}
```

Budget check of this configuration (estimates): two standard curves at 0.1–0.5
trades/s for 10 minutes each cost ≈ 5–25 credits per curve; 520 credits an
hour leave the `MONITORING` day's 1 000 for about two such hours. The
`skip_mayhem_curves` default follows from 9.4: Mayhem curves are dominated by
one fee-free account and refused by the quote. Open before approval: the
creation join under a faster subscription (measure the detection-to-subscribe
gap), and a first run that proves VECTOR receives ≥ 120 s of
detection-covered flow.

## 10. Stream paper pilot RH-STREAM-PAPER-PILOT-01 (implemented; approval `RH_SOLANA_STREAM_PAPER_PILOT_01` pending)

The first integrated paper pilot on live trade data: discovery, trade stream,
all ten roles, indicative quotes, virtual decisions and their evaluation.
**PAPER only**: no order, no intent, no wallet, no signature anywhere;
`trade_release` stays `NOT_GRANTED`; SENTINEL and every operational release
are unchanged. It narrows the draft of 9.5 to the order's caps (30 min instead
of 60, 10 MB instead of 25, 12 reads instead of 20, 321 reserved credits
instead of 520).

### 10.1 Shape

```
PumpPortal subscribeNewToken ─┐            (free, 1 connection)
Helius WS logs+account per curve ─┼─> PilotFeed (src/solana/live/pilotfeed.py)
Helius getTransaction / getSignatures ─┘     journal · snapshots · joins · bundle
                                                   │  private result file (0600)
                                                   ▼
             src/offline/streampaper.py  (network locked, no provider, no model)
             pipeline.run: ORBIT ATLAS SIGNAL VECTOR PULSE ANCHOR FUSE COMMANDER SENTINEL LEDGER
             virtual book: entries / exits / costs, hash-chained paper ledger
```

`src.solana` may not import the agents and `src.offline` may not import
`src.solana` (isolation tests), so the live run only *collects* evidence and
the roles judge it afterwards **as if live**: at exactly the instants the
stream judged eligible, each on a STRICT point-in-time view (nothing known
after the instant). `stream_pilot replay` re-feeds the journal through a
fresh `PilotFeed` and must reproduce the feed digest, the bundle digest and
the instants (`replay_check`); the evaluation is deterministic (decision log
head, paper ledger head).

### 10.2 Configuration (fixed before the approval)

`config_digest()` = **`bb22147398b31719c1b25b2653b9967d50b4979e72af3c48c42377de81d16a6c`**
(sha256 of `config_document()`; a test pins this value to this section, the
plan adds only its run id, and `verify_plan` refuses any other key or value).

| Item | Value |
|---|---|
| Run | ≤ 1 800 s; approval window ≤ 2 400 s; 30 s local drain |
| Discovery | PumpPortal `subscribeNewToken`, 1 connection, free; first frame within 15 s or Helius is never contacted |
| Stream | 1 Helius Standard WebSocket, 0 reconnects, `confirmed`; per curve `logsSubscribe(mentions)` + `accountSubscribe(base64)` sent on detection, before anything else |
| Curves | ≤ 2 concurrent, ≤ 4 followed in all, ≤ 600 s each; released early on Mayhem (trade or account), completed curve, 150 s without trade; none followed with < 240 s run left |
| Caps | ≤ 10 000 messages, ≤ 10 MB (stream ends one 64 KiB frame below), ≤ 8 subscriptions |
| HTTP reads | ≤ 12 in all (creation, join and repair), ≤ 4 of them listings (`finalized`, page 100), ≤ 2 fetches per gap, ≥ 1 s apart, no retry |
| Credits (reserved) | WS 1 + 2 per started 0.1 MB of 10 MB = 201; reads 12 × 10 = 120; **321 ≤ 350**; consumer `MONITORING` (1 000/day, unchanged) |
| Grid | decision every 15 s, fill snapshot 5 s later |

Paper terms (`PAPER_TERMS`, rules `paper-stream-pilot-v1`, virtual lamports):

| Term | Value |
|---|---|
| Virtual capital | 1 000 000 000 (1 SOL) |
| Entry | 100 000 000 (0.1 SOL) per position; ≤ 2 open, ≤ 1 per curve, ≤ 4 in all; stop after 200 000 000 realized loss |
| Entry requires (all) | eligible instant; PULSE `TRIGGERED` on a VECTOR setup from an earlier instant; ATLAS not `BLOCKED` and not `RISK_EVIDENCED_HARD`; FUSE direction not `ADVERSE`; COMMANDER (analytical) not `REJECT_ANALYTICAL` / `RELEASE_FROM_INTENSIVE_WATCH`; standard curve; a proven, quotable fill state 5 s later; the limits above |
| Fill | the indicative BUY quote of the fill snapshot (fees of the newest fee-paying trade, constant product, 1 lamport rounding margin, 100 bps haircut); never the decision's price, never an unproven state |
| Exit (first that holds, on a later eligible state) | +25 % mid (take profit), −20 % mid (stop), VECTOR invalidation level, 300 s hold, follow end; filled at the next fill snapshot's SELL quote |
| Costs | curve fees and impact (quote); 105 000 network fee per side and 2 039 280 token-account rent on entry, not recovered (**ASSUMPTION**) |
| Results | before costs (mid), after curve fees, after all costs; a position without a proven exit state is `UNEVIDENCED` and excluded |

### 10.3 Creation join (`pilotfeed`)

20 s after the subscription the creation transaction is read: the creator's
first buy and the state it left (evidence from that read on). If the first
streamed trade starts exactly there: `JOINED_DIRECT`. Otherwise, once that
trade is 40 s old (finalized), one listing between creation and that trade:
nothing missing after the window start (detection − 1 s, 3 s block-time
margin) → `JOINED_LISTED`; one or two missing → read and chained into the
first streamed trade → `JOINED_REPAIRED`; anything else (more missing, a full
page, a failed or skipped read, a release before the proof) stays
`PARTIAL:<reason>`. A join counts only from the instant it was proven: earlier
instants keep their section coverage (never re-labelled). Breaks inside the
follow are bridged the same way or stay `UNBRIDGED`; a gap inside the current
section (`GAP_IN_SECTION`) makes every later instant ineligible.

### 10.4 Procedure

1. This PR (code, tests, this section) merged after green CI; `OPEN_APPROVALS`
   is empty in it: no run is possible.
2. Activation PR: `OPEN_APPROVALS = {"RH_SOLANA_STREAM_PAPER_PILOT_01"}`;
   merged only after green CI and the operator's start approval.
3. `plan` → `issue` (window ≤ 40 min) → `confirm-clock` if the ledger
   watermark asks for it → `activate` → `run` (watchdog identity, SNTP
   statement, Helius key exclusivity, `SOLANA_STREAM_PILOT_APPROVAL`).
4. `stream_pilot replay --result …` (must be equivalent), then
   `python -m src.offline.streampaper --result … --out …`.
5. Deactivation PR: the id into `RETIRED_APPROVALS`, `OPEN_APPROVALS` empty.

### 10.5 Live result (MEASURED, RH_SOLANA_STREAM_PAPER_PILOT_01, 2026-12-18)

One run, code `8310e5a` (activation merge), ledger `wglive01`, 07:13:00–07:14:03Z,
SNTP offset +0.002 s, watchdog armed; approval **CONSUMED**, then retired in
code. `stream_pilot replay`: feed, bundle and instants **equivalent**
(feed `8a871060…`, bundle `c0c32a9a…`).

| Measure | Value |
|---|---|
| End | `MESSAGE_CAP` (10 000 frames) after **62 s** |
| Discovery | 11 frames: 8 new pump curves (2 followed, 6 `CONCURRENCY_FULL`), 2 claims whose curve was not the mint's pump curve, 1 without curve |
| Curve 1 (standard) | 9 870 notifications in 54 s: **6 819 failed transactions**, 2 758 without a trade, 287 with trades (288 trades), 124/124 account states matched, 0 chain breaks, 0 Mayhem |
| Curve 2 (standard) | 0 trades (account anchor only) |
| Latency (receipt − event second) | p50 0.93 s, p90 1.31 s, max 1.43 s |
| Creation join, curve 1 | subscribed at detection (07:13:09.03Z), first streamed trade the next slot after the creation; the listing showed **12 successful transactions** (and 32 failed) between creation and the first streamed trade → `PARTIAL:MISSING_IN_WINDOW_EXCEEDS_LIMIT` (launch-block buyers before the subscription existed) |
| Gaps, curve 1 | 3 × `DECODE_FAILED` (a 413-byte pump.fun TradeEvent next to the usual 411 bytes, routed through another program), 1 × `LOG_TRUNCATED` → `GAP_IN_SECTION` |
| Eligible instants | **0** of 8 (curve 1: gap in section; curve 2: stale, no trade) |
| Agents / paper | 0 decisions; 0 VECTOR setups, 0 PULSE triggers, 0 quotes usable, 0 entries, 0 exits; hypothetical result 0 before and after costs |
| Resources | 8.79 MB, 3 HTTP reads (2 creations, 1 listing); estimate 177 WS + 3 read credits; reserved 231 ≤ 321 |

Technical: the path works end to end (subscribe on detection, join check,
fail-closed eligibility, replay, ten-role evaluation, virtual book), and it
failed closed exactly where the evidence was incomplete. Economic: nothing to
assess — no instant was eligible, so no paper trade, and no statement about
profitability.

What it shows for the next step (no change made here):

- `logsSubscribe(mentions curve)` delivers **failed** transactions too; a
  fresh launch drew ~126 failed per second, ~24 × the trades. Messages, not
  bytes, bind: 10 000 frames last about a minute on a busy launch.
- A subscription on detection is still a slot late for the launch block: a
  join from detection is not provable on a sniped launch with ≤ 2 fetches.
- The decoder refuses the 413-byte TradeEvent variant; a decoder extension
  (offline, from the recorded raw logs) is needed before such trades chain.

## 11. Post-launch paper pilot RH-POST-LAUNCH-PAPER-PILOT-02 (ran once 2026-12-18; approval `RH_SOLANA_STREAM_PAPER_PILOT_02` retired)

PILOT_01 (10.5) was a launch follow: subscribed at detection, flooded by the
launch's failed transactions, unable to prove its join, and blind to 413-byte
TradeEvents. PILOT_02 keeps every cap of section 10 and changes **what** is
followed and **when**: curves are chosen *after* their launch, by their
current market and their security, one at a time. **PAPER only**: no order,
no intent, no wallet, no signature; `trade_release` stays `NOT_GRANTED`;
SENTINEL unchanged; no new data source, no new paid method class (two Helius
read methods inside the same 12 reads and 321 reserved credits).

### 11.1 Data basis (`tradestream` v4, quote v2)

- **The 413-byte TradeEvent** (and its 399-byte sibling) is the current
  pump.fun layout for trades **quoted in another token** (`quote_mint` not
  SOL, `sol_*` fields zero, amounts in `quote_*`, `ix_name`
  `buy_exact_quote_in` / `sell`). Re-read from PILOT_01's raw logs: all of
  them were trades of *other* mints, which failed the reserve check before
  the mint check and became `DECODE_FAILED`. Now a well-formed event of
  another mint is `foreign` (no gap); one of our own mint decodes with its
  `quote_mint` and is never quoted (`NON_SOL_QUOTE_NOT_MODELLED`); the
  selection refuses such curves (`NON_SOL_QUOTE`). PILOT_01 curve 1 re-fed
  through v4: 288 trades, 5 foreign, 1 gap (`LOG_TRUNCATED`), closed by the
  chain → 0 gaps in its section (v1: every instant `GAP_IN_SECTION`).
- **Notification gaps closed by the chain**: a truncated, malformed or
  undecodable notification hides at most its own transaction. When the
  current section (one unbroken reserve chain) holds trades from a slot
  before *and* a slot after the gap's slot, every state between them chained,
  so that transaction did not touch this curve: `CLOSED_BY_CHAIN`. Same slot
  never closes (order within a slot unknown). A quote needs no open gap in
  its section (`STREAM_GAP_IN_SECTION`); a gap before the section no longer
  refuses (every TradeEvent reports the state after it).
- **Observation sections, not completeness**: a post-launch follow has no
  creation join. Its coverage is `SECTION_COMPLETE` with
  `history_before_observation: UNKNOWN` (`market.coverage`); flow facts
  (buy pressure, participation, concentration, activity, net flow) are exact
  *within* the section; creator "no sell" and launch totals still need a
  complete history and stay UNKNOWN. VECTOR (`solana-setup-offline-v5`)
  accepts a section of ≥ 120 s like a complete window.

### 11.2 Candidate selection (`pilotfeed` v2, `post-launch-selection-v1`)

Discovery stays PumpPortal `subscribeNewToken` (free). Every launch (and up
to 24 detections of earlier runs, `plan --history-result`, bound by the plan
digest) goes into a **pool**; nothing is subscribed at detection. Token age
is a floor (≥ 120 s, past the launch flood), never a signal.

1. **Screen** (`getMultipleAccounts`, mint + curve of ≤ 50 candidates, one
   read, ≥ 60 s apart, ≤ 5 per run): refused in this order — below the age
   floor; mint or curve missing / undecodable / curve not the mint's PDA;
   non-SOL quote; Mayhem; curve complete; **mint authority present; freeze
   authority present; restrictive or unrecognised token extension**; real
   SOL < 1 SOL (exit liquidity ≥ 10 × the entry); no baseline; net inflow
   since the baseline < one entry (0.1 SOL). Baseline: an earlier screen
   30–900 s before (MEASURED) or PumpPortal's `vSolInBondingCurve` at
   detection (PROVIDER_STATED). The highest net inflow per minute is chosen;
   permanent refusals leave the pool.
2. **Holders** (`getTokenLargestAccounts`, ≤ 4 per run) for the chosen one:
   the curve's vault and the creator's account are recognised by their
   associated-token-account address (no owner read). Top-10 share outside
   the curve ≤ **0.35** (`RiskLimits.max_top_ten_holder_fraction`, not a new
   limit) → `CHOSEN`; above, vault not among the largest, or the read failed
   or skipped → rejected. No follow without this read.
3. **Follow**: `logsSubscribe` + `accountSubscribe` for that curve only; 1
   concurrent, ≤ 4 in all, ≤ 600 s, ≤ 2 400 notifications each (a busy
   curve cannot take the run's 10 000), released as in 10.2. No creation or
   join reads; ≤ 3 reads stay for break repair.

The screen and holder answers enter the bundle as `MINT_READ` and
`HOLDER_READ` at their receipt; ATLAS judges them like any other evidence.

### 11.3 Security before any paper entry (`paper-stream-pilot-v2`)

v1's entry condition `ATLAS_NOT_BLOCKED_NO_HARD_RISK` let **ATLAS
`INSUFFICIENT_DATA`** through: PILOT_01's bundle carried no mint or holder
read, so ATLAS could never be `CLEAR`, and an entry would still have passed.
Not blocked is not checked. v2 requires, at the decision instant:

| Required (gates) | Source |
|---|---|
| `SECURITY_VERIFIED`: ATLAS `CLEAR`, contract integrity `PASS` (mint/freeze authority revoked, no restrictive/unknown extension), holder integrity `PASS` (fresh holder read), no hard risk | `MINT_READ`, `HOLDER_READ` |
| `HOLDER_CONCENTRATION_WITHIN_LIMIT`: top-10 outside the curve ≤ 0.35 | `HOLDER_READ` |
| `LIQUIDITY_SUFFICIENT`: real SOL on the fill state ≥ 1 SOL | fill snapshot |

Optional analysis (creator history, funders, sentiment) is reported
separately (`security.optional_analysis_missing`) and never gates nor
replaces a required check. No wallet forensics beyond the two reads.

### 11.4 Hypotheses on the same evidence

The agents' book (`AGENTS`) and two fixed rules run the same instants,
security, fills, exits and costs (only one entry per curve, 1 open):

| Rule | Entry |
|---|---|
| `AGENTS` | VECTOR setup earlier, PULSE `TRIGGERED` now, FUSE not adverse, COMMANDER not rejecting |
| `FLOW_MOMENTUM` | ORBIT: net flow positive, buy pressure positive, price move up |
| `FIRST_SECURE_INSTANT` | the first instant with the security established (no market signal: the baseline) |

Each reports entries, evidenced exits, result before costs / after curve
fees / after all costs, curve fees and impact vs. haircut+network+rent,
wins and losses after all costs, worst and best trade, mean hold. One run is
a sample, not a proof: no rule is called profitable from it.

### 11.5 Configuration (fixed before the approval)

`config_digest()` = **`813bd1c5399c2ac07e78e0894c312dfeb02227aaee254658bef9b569e11c6204`**

Caps unchanged from 10.2 except: **1** concurrent curve (was 2); reads may be
`getMultipleAccounts` (screen) and `getTokenLargestAccounts` (holders) inside
the same 12 (screens ≤ 5, holders ≤ 4), each reserved at 10 credits like the
rest: WS 201 + 12 × 10 = **321**; consumer `MONITORING`; 1 Helius WS,
1 PumpPortal connection, 0 reconnects, 10 MB, 10 000 messages, 1 800 s,
≤ 4 follows of ≤ 600 s. Paper terms as 10.2 with `max_open_positions` 1 and
the entry conditions of 11.3.

### 11.6 Procedure

As 10.4, with `RH_SOLANA_STREAM_PAPER_PILOT_02`, and the plan made with
`plan --out … --history-result <PILOT_01 result>` (its detections are older
than 900 s at the start: they enter as `HISTORY` candidates screened like the
rest). `OPEN_APPROVALS` stays empty in this PR.

### 11.7 Live result (MEASURED, RH_SOLANA_STREAM_PAPER_PILOT_02, 2026-12-18)

One run, code `1b516be` (activation merge), ledger `wglive01`,
11:30:50–11:34:53Z, SNTP offset −0.003 s (clock confirmation not needed),
watchdog armed; plan `adf00bb1…` with 8 history detections (PILOT_01);
approval **CONSUMED**, then retired in code. `stream_pilot replay`: feed,
bundle and instants **equivalent** (feed `1741e07a…`, bundle `abf38448…`).

| Measure | Value |
|---|---|
| End | `SELECTION_EXHAUSTED` after **243 s**: the 5 screens spent, nothing chosen |
| Discovery | 48 frames: 38 new pump curves pooled, 10 claims whose curve was not the mint's pump curve; pool 46 (38 run + 8 history) |
| Screens | 5 × `getMultipleAccounts` at 60 s intervals, 8 / 4 / 11 / 21 / 26 candidates; 0 passed |
| Refusals (last per curve) | Mayhem 15 (permanent), non-SOL quote 1 (permanent), liquidity below 1 SOL on every other judged curve, the rest below the 120 s age floor |
| Security | mint and freeze authority revoked on **all 37** screened mints (0 refusals there); no holder read needed (nothing reached it) |
| Liquidity (every screened curve, decoded offline from the recorded answers) | 37 curves: real SOL ≥ 1 SOL **1** (1.46 SOL at 93 s, below the age floor, never screened again), ≥ 0.1 SOL 7, Mayhem **22 of 37**; the 8 PILOT_01 launches after ~4.3 h: max 0.57 SOL |
| Stream | Helius WS connected, **0 subscriptions**, 0 messages, 0 bytes |
| Agents / paper | 0 eligible instants, 0 decisions; `AGENTS`, `FLOW_MOMENTUM`, `FIRST_SECURE_INSTANT`: 0 entries each, result 0 before and after costs |
| Resources | 5 HTTP reads; estimate 1 WS + 5 read credits; reserved 251 ≤ 321 |

Economic: no trade opportunity met the entry floor in this window. Of ~9.4
launches per minute, one reached 1 SOL of real liquidity within its first
minutes; more than half were Mayhem curves (not modelled, excluded); four
hours later none of PILOT_01's launches held even 0.6 SOL. The security
filter never bound: pump.fun mints arrive with both authorities revoked.
No strategy can be compared or called profitable from this run.

Technical (no change made here): the screen budget was spent in the first
four minutes. A history candidate below the liquidity floor stays pooled and
makes every later screen "ready", so screens ran every 60 s while most run
candidates were still below the age floor, and the run ended with 26 of its
30 minutes unused. The one curve that had the liquidity was screened at
93 s and never again. A next version should pace screens over the run
(e.g. ≥ run / screens apart), screen only when a run candidate has crossed
the age floor, and drop history candidates that fail the liquidity floor
after their first screen.

## 12. Liquid-market paper pilot RH-LIQUID-MARKET-PAPER-PILOT-03 (ran once 2026-12-18; approval `RH_SOLANA_STREAM_PAPER_PILOT_03` retired)

Goal: paper trading on curves that already trade, hold liquidity and are
security-checked. Any edge has to come from the decision, not from speed.
**PAPER only**, as section 11: no order, no intent, no wallet, no signature;
`trade_release` stays `NOT_GRANTED`; SENTINEL unchanged; the entry conditions
of 11.3 (`SECURITY_VERIFIED`, `HOLDER_CONCENTRATION_WITHIN_LIMIT`,
`LIQUIDITY_SUFFICIENT`) and every floor are unchanged. No new data source,
DEX, method or provider; every cap of 11.5 is kept.

### 12.1 Candidate sources checked (offline, no provider contact)

| Source | Finding | Used |
|---|---|---|
| GeckoTerminal adapter (`src/markets/geckoterminal`) | EVM-only: addresses must be `0x…` (40 hex) and are lower-cased; Solana base58 mints and curves are refused by `address()` / `token_address()`. Discovery reads `new_pools` (fresh pools, the PILOT_02 problem again); reuse would need a Solana rewrite and a provider contact that is not approved | no |
| PumpPortal `subscribeTokenTrade` / `subscribeAccountTrade` | metered (`pumpportal.PAID_METHODS`), refused by the client | no |
| PumpPortal `subscribeMigration` | free, but a migrated token trades on PumpSwap: a new DEX, no validated decoder or quote | no |
| Wallet-intelligence database `wglive01` (`wi_launches`) | 464 launches, all first known 2026-12-06 (12 days old), 207+1 Mayhem, 25 UNKNOWN; reserves only at their time, nothing current | no |
| PILOT_01 / PILOT_02 results | 46 detections, 37 decoded screen answers (MEASURED); PILOT_01's launches held ≤ 0.57 SOL after 4.3 h, unchanged over PILOT_02's 4 minutes | yes, filtered (12.2) |
| PumpPortal `subscribeNewToken` | free; ~9.4 launches per minute; `vSolInBondingCurve` at detection (PROVIDER_STATED) | yes, unchanged, pre-selection hint only |

Onchain evidence stays required: every candidate is judged on the screen
(`getMultipleAccounts`, MEASURED) and the holder read; the PumpPortal claim
only orders unscreened launches and gives the first baseline (as in v1).
Only standard SOL pump.fun curves (decoder and quote validated); Mayhem stays
excluded.

### 12.2 Selection v2 (`pilotfeed` `post-launch-selection-v2`)

`_judge` (the order and content of every refusal) is v1's; v2 changes only
when a screen is taken and whom it reads:

- **Pacing.** First screen at 180 s (the run's first launches are a minute
  past the 120 s floor); the screens left are spread evenly up to 600 s (one
  full follow) before the end, never closer than 60 s, and re-spread after a
  follow: for a 1 800 s run without a follow at 180, 435, 690, 945 and 1 200 s.
  A screen is sent only when a candidate past the age floor is due; young
  launches alone never spend one.
- **Targeted re-check.** A launch a screen found with ≥ 1 SOL while below the
  age floor (PILOT_02: 1.46 SOL at 93 s) is re-screened as soon as it crosses
  the floor and a minute has passed since the last screen, ahead of the
  schedule, while at least two screens are left.
- **Priority** (≤ 50 candidates per screen): measured ≥ 1 SOL (most first);
  unscreened past the floor (history first, then PumpPortal's stated
  liquidity, then newest); measured below 1 SOL (most first); young launches
  (≥ 60 s) to fill spare places.
- **Leaving the pool** (not read again; no security meaning): past the floor
  less real SOL than one entry (0.1 SOL, `ILLIQUID`); reserves unchanged over
  ≥ 120 s between screens (`INACTIVE`); a history candidate below 1 SOL on its
  first screen (`HISTORY_BELOW_LIQUIDITY`). A young launch whose screen
  already shows a permanent refusal (Mayhem, non-SOL quote, an authority, a
  restrictive or unknown extension) is refused at once; a missing account
  below the floor still waits (it may lag).
- **History in the plan** (`plan --history-result`): only earlier detections
  whose newest recorded screen showed a standard SOL curve, not complete,
  both authorities revoked, ≥ 0.1 SOL real SOL and moving; most liquid first.
  Never-screened old launches are not carried. From PILOT_01 + PILOT_02:
  4 of 46 (`Ewy2A3Kk…` 1.46 SOL, `3vqyXBZd…` 0.71, `3oyjvXGo…` 0.26,
  `8rXyFJg8…` 0.16; all measured on 2026-12-18 ~11:34Z, hours old by a run).

`replay` drives the rules the plan recorded: PILOT_02's result still replays
equivalent under this code (feed `1741e07a…`, bundle `abf38448…`).

### 12.3 PILOT_02 reproduced offline (`stream_pilot reproduce`, no market data invented)

Pacing on PILOT_02's recorded detection timeline (38 launches + 8 history,
observed 242 s), screens left unanswered offline:

| Rules | Screens requested (s after start) | Left after 242 s | Next |
|---|---|---|---|
| v1 (recorded) | 0, 60, 120, 180, 240 (recorded: 0, 61, 121, 183, 242) | 0 | none → `SELECTION_EXHAUSTED` |
| v2 | 180 | 4 | 435 s |

The recorded five screen answers judged at their recorded instants:

| Rules | Pool after the fifth screen |
|---|---|
| v1 | 30 pooled, Mayhem 15, non-SOL quote 1 |
| v2 | 14 pooled; Mayhem 22 (young Mayhem refused at once), non-SOL quote 1, `ILLIQUID` 6, `HISTORY_BELOW_LIQUIDITY` 3 |

Under v2 the 1.46 SOL curve is first in the next screen and due for the
targeted re-check (it was 124 s old 30 s after the fifth screen). Whether it
would then have passed (net inflow, holders) is **UNKNOWN**: PILOT_02 never
read it again and no later state is invented.

### 12.4 Evaluation additions (`src.offline.streampaper`)

Per rule (`AGENTS`, `FLOW_MOMENTUM`, `FIRST_SECURE_INSTANT`, same fills,
exits, costs): hit rate and maximum drawdown of the realized result after all
costs, hold range (min/max) beside mean hold; `candidates`: pool, screens,
holder reads, curves screened, screen passes, eligible (followed) candidates,
last refusal per curve, pool exits, follows, eligible instants, stream end:
the reasons no trade happened. No closed trade gives `None`, never a zero.
One run is a sample: no rule is called profitable from it.

### 12.5 Configuration (fixed before the approval)

`config_digest()` = **`9d9e1d8a4e28124016256f724252c8939ba993f8d500bd115545bd63465b1624`**

Section 11.5 unchanged except the selection keys of 12.2 (`stream-paper-pilot-v3`,
plan schema 3, feed `stream-pilot-feed-v3`): 1 800 s, 1 Helius WS + 1
PumpPortal connection, 0 reconnects, 10 MB, 10 000 messages, 1 concurrent
curve, ≤ 4 follows of ≤ 600 s, ≤ 12 HTTP reads (screens ≤ 5, holders ≤ 4),
reserved WS 201 + 12 × 10 = **321** credits, consumer `MONITORING`.

### 12.6 Procedure

As 11.6, with `RH_SOLANA_STREAM_PAPER_PILOT_03`, the plan made with
`plan --out … --history-result <PILOT_02 result> --history-result <PILOT_01 result>`,
`OPEN_APPROVALS` empty in this PR; opened only by its own activation commit
after the operator's approval, retired after its one run. If no candidate
qualifies again, the causes are recorded and no further comparable pilot is
started without a new order.

### 12.7 Live result (MEASURED, RH_SOLANA_STREAM_PAPER_PILOT_03, 2026-12-18)

One run, code `3b321f9` (activation merge, main CI green), ledger `wglive01`,
16:46:51–17:16:52Z (`RUN_TIME_REACHED`), SNTP offset +0.002 s (clock
confirmation not needed), watchdog armed; plan `f2487aee…` with 4 history
candidates (12.2); approval **CONSUMED**, then retired in code. A first run
attempt was refused before any claim, reservation or provider contact (the
run's state directory did not exist; approval stayed ACTIVE, 0
reservations); the run step was then started once. `stream_pilot replay`:
feed, bundle and instants **equivalent** (feed `d7442db1…`, bundle `82d06148…`).

| Measure | Value |
|---|---|
| Discovery | 529 frames, 420 new pump curves pooled (+ 4 history): pool 424 |
| Screens (s after start) | 181 / 436 / 691 / 946 / 1 297 (the fifth waited for follow 2), 28 / 50 / 50 / 50 / 50 candidates, 211 curves screened |
| Refusals (last per curve) | liquidity below 1 SOL 101, Mayhem 84, age floor 10, non-SOL quote 5, no net inflow 5, inflow below 0.1 SOL 1; passed 5 |
| Pool exits | `ILLIQUID` 67, `HISTORY_BELOW_LIQUIDITY` 4 (all four history curves), `INACTIVE` 1, young Mayhem 7 |
| Holder reads | 4: one rejected (56.6 SOL curve, top-10 0.487 > 0.35), three chosen (top-10 0.056 / 0.311 / 0.279) |
| Follows | 1: 1.64 SOL, 692–866 s, 2 trades, quiet; 2: 12.7 SOL, 947–1 297 s, 16 trades, quiet; 3: 16.4 SOL, 1 298–1 799 s, 136 trades, stream end |
| Stream | 6 subscriptions, 2 489 messages, 1.81 MB, coverage CONTINUOUS on all three |
| Instants | 46 eligible (32 / 12 / 2 per follow); security verified on 46 of 46 |
| Agents | ATLAS CLEAR 46; VECTOR setup 17, no setup 9, insufficient history 20; PULSE TRIGGERED 4; ORBIT usable 20; FUSE INSUFFICIENT 46; ANCHOR quote UNKNOWN 46; SIGNAL UNKNOWN 46; COMMANDER OBSERVE_MODE 46; 0 executions forwarded |
| Resources | 9 HTTP reads (5 screens, 4 holders, 0 listings); reserved 291 ≤ 321; estimate 39 WS + 9 read credits |

Paper books (same instants, security, fills, exits, costs; 0.1 SOL entry):

| Rule | Entries | Exit | Hold | Result before costs | After all costs | Hit rate | Max drawdown |
|---|---|---|---|---|---|---|---|
| `AGENTS` | 1 (follow 3, 17:12:37Z) | `TAKE_PROFIT` (+30.7 % mid) | 45 s | +0.0307 SOL | **+0.0222 SOL** | 1/1 | 0 |
| `FLOW_MOMENTUM` | 1 (follow 3, 17:10:07Z) | `TAKE_PROFIT` (+24.8 % mid) | 150 s | +0.0248 SOL | **+0.0166 SOL** | 1/1 | 0 |
| `FIRST_SECURE_INSTANT` | 1 (follow 1, 16:58:52Z) | no proven exit state (2 trades, quiet release) | – | not evidenced | excluded | – | – |

Costs on the agents' trade: curve fees and impact 0.0037 SOL, haircut,
network and rent 0.0048 SOL (28 % of the gross result). Why the agents
did not trade more often (per decision, several reasons each): no PULSE
trigger on an earlier VECTOR setup 42, FUSE adverse or insufficient 18,
COMMANDER rejecting 3, paper limits (one open, one per curve) 3.

Economic: with the pacing fixed, the selection found tradeable curves
(three followed, 1.6–16.4 SOL of real liquidity, security verified) and
both signal rules made one positive trade after all costs on the same
curve. **This is one trade per rule on one curve in one half hour: a sample,
not a proof of profitability.** FIRST_SECURE_INSTANT entered the
thinnest curve, which then went quiet; the exit could not be proven and is
excluded, not counted as zero.
