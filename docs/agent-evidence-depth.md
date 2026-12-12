# Agent evidence depth

The first offline replay (686 launches, 1 372 decisions, 1 353 blocked, 19
deferred) showed where the evidence was thin: no trades, one holder read per
launch at most, one to five curve reads, partial funding histories. This change
builds the collection and analysis basis for those gaps and the offline
pipeline that uses them. It activates nothing, calls no provider or model, and
leaves every SENTINEL rule as it was. No decision became more positive.

## 1. Two sides, one bundle

| Side | Package | May import |
| --- | --- | --- |
| Solana collection and analysis | `backend/src/solana/evidence/` | no trading code (`tests/solana/test_isolation.py`) |
| Offline agents | `backend/src/offline/`, `backend/src/agents/*/offline.py` | no `src.solana` (`tests/offline/test_safety.py`) |

They meet only in the bundle format `rh-solana-evidence-v1`. New observation
kinds: `TRADE`, `TRADE_COVERAGE`, `TRADE_COVERAGE_GAP`.

## 2. Trade flow (`tradeflow.py`)

- `TradeEvent`: signature, event index, slot, side, trader, raw amounts,
  occurred and **received** time, basis `MEASURED` (confirmed transaction) or
  `PROVIDER_STATED` (stream claim), payload digest, reserves when stated.
- `normalize`: duplicates dropped by (signature, event index) as a group
  decision, independent of arrival order; a confirmation replaces a claim
  (`as_known_at` still returns the claim before the confirmation arrived);
  conflicting copies of the same basis are excluded and reported; malformed
  events are refused, never repaired; out-of-order arrivals counted.
- Coverage: a flow is complete only inside a recorded coverage span without
  gaps (`DISCONNECTED`, `RATE_LIMITED`, ...). Otherwise every count is a lower
  bound and the reasons are named.
- `window_metrics`: counts, volumes, trades per minute, unique buyers and
  sellers, top buyer shares, price path, drawdown, halves, creator sells, and
  patterns (`BURST`, `ONE_SIDED_SELLING`, `DOMINANT_BUYER`, `ACCELERATING`,
  `DECELERATING`, `CREATOR_SELLING`, `SAME_TRADER_BOTH_SIDES`) — observations,
  never verdicts.

## 3. Holders, creators, funding

- `holders.series`: concentration at detection (a read within 60 s, else
  `FIRST_READ_LATE`, never back-dated), change and direction (threshold 0.05),
  creator entering or leaving the top holders; scope gaps
  (`LARGEST_ACCOUNTS_ONLY`, `OWNERS_PARTLY_UNRESOLVED`). Proposed schedule
  20/60/180/420/900 s.
- `creators.expand`: bounded breadth-first walk over funding edges (depth ≤ 2,
  nodes, fan-out, edges and fetches capped; hubs shown, not expanded; cycles
  walked once; services not expanded). Direct and indirect funders are
  `EVIDENCED`; a funder shared with other creators is a `HYPOTHESIS`. Coverage
  is `UNKNOWN`, `PARTIAL` or `COMPLETE`; full history is never claimed from a
  partial checkpoint. STRICT admits what was known at the instant,
  ONCHAIN_RECONSTRUCTED what had happened.
- `creators.history`: launches known by the instant; `OBSERVED_RUNS_ONLY`.
- `funded_before_launch`: funding within an hour before a launch, with lead.

## 4. Rug intelligence (`rugdepth.py`, rules `rug-v2`)

Signals with level, basis, status, provenance and limit: creator sold early,
one-sided selling, dominant buyer, same trader both sides, deep drawdown,
holder concentration rising or high, creator entered the top holders, fast
repeat creator, shared funder (hypothesis), funding just before launch.
Missing evidence is a limit, never a signal. `verdict` is always `None`; there
is no probability and no fraud label.

## 5. Budgeted monitoring (`planner.py`)

Needs (`EARLY_OBSERVATION` > `DUE_WINDOW` > `HOLDER_CAPTURE` >
`TRADE_ACTIVITY` > `WALLET_DEEPENING`) are tied to the agents that use them.
The planner enforces reserved credits, a credit rate window, requests per
second, concurrency, total requests, queue length and the observation window.
Under pressure it defers, sheds the least urgent work, lets work expire past
its usefulness, or stops (`STOPPED_BUDGET`) and reports what it gave up.
Reports are labelled `SIMULATED`: never a provider bill. The disabled next
collection is in `docs/solana-evidence-depth-collection-proposal.md`.

## 6. Offline agents (pipeline `offline-pipeline-v2`)

| Agent | New evidence (capability) | Verdict rules |
| --- | --- | --- |
| ORBIT | trade flow and curve net flow as reasons (`orbit.trade-flow`) | unchanged |
| VECTOR | price path from curve reads (`vector.price-path`) | unchanged |
| PULSE | windows 300/900/1800 s, cadence, next due window | unchanged |
| SIGNAL | on-chain flow only (`signal.onchain-flow`) | stays `UNKNOWN` |
| ATLAS | holder series and creator links (`atlas.holder-series`, `atlas.creator-links`); watch codes | domain rules unchanged |
| ANCHOR | analytical size check on virtual reserves (`anchor.size-check`) | unchanged |
| FUSE | consistency check and look-ahead guard (`fuse.consistency`) | — |
| SENTINEL | complete analytical risk request (`sentinel.analytical-request`); Issue #114 diagnosis | policy unchanged |
| COMMANDER, LEDGER | record `risk_request` and `consistency` per decision | unchanged |

- **Analytical risk request** (`analytical_request.py`): size, price,
  liquidity, holder domain and metrics, fees, slippage, tradability, routing,
  FDV, portfolio and data age, each with the engine reason code it would
  raise when missing. `executable: false`, `trade_intent: null`, `order: null`.
- **Look-ahead**: `consistency.check` raises `LookAheadError` if any finding
  cites evidence known after the instant; the replay stops instead of
  recording it. Tests show that later observations cannot change an earlier
  decision.
- **Model interface** (`modeladapter.py`): structured request and response,
  evidence references, model identity, cost, size and time limits. Only
  `RECORDED` and `TEST_DOUBLE` adapters exist; `live_adapter()` raises
  `ModelCallsNotAuthorized`. Every answer is validated (allowed verdicts,
  reason-code pattern, cited evidence offered and not later than the instant,
  binding to the request digest) and stays advisory: kill switch, SENTINEL and
  approval are checked first and no model answer can pass a closed gate.
  Untrusted text is carried as data only.
- **Replay offsets**: `--offsets` (default `60,360`), e.g.
  `60,120,240,360,600,900`.

## 7. Thresholds shared by both sides

`DETECTION_READ_WITHIN` (60 s) and `TREND_THRESHOLD` (0.05) exist on both
sides, as do ATLAS's watch thresholds and rug-v2's; the offline side may not
import the Solana side, so `tests/offline/test_evidence_depth.py` pins them
equal.
