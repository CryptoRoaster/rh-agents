# Market stream feasibility (RH-MARKET-STREAM-FEASIBILITY-01)

Status: **offline feasibility positive; live proof prepared, not run.**
`RH_SOLANA_STREAM_PROBE_01` is defined (`backend/src/solana/live/stream_probe.py`),
bound to the plan and code by the shared provider ledger, and not issued.
PILOT05 stays prepared and not approved. No provider was called, no budget
raised, no runtime switched.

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

## 6. The live proof (prepared, not run)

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

**Recommendation:** do not start PILOT05 as prepared. Run the bounded live
proof `RH_SOLANA_STREAM_PROBE_01` once. If it confirms decoder equality,
volume and latency, replace PILOT05's trade path for followed curves with the
targeted stream (path A kept only to repair proven chain breaks), then run a
stream-based paper pilot with the indicative quote shown to ANCHOR as
analytical evidence only (verdict unchanged until a separate review).
