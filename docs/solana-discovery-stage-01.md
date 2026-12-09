# Solana discovery, Stage 01 (observation only)

Issue #104 named Solana as the next strategic stage. Stage 01 is a working,
offline-testable discovery prototype: it detects new Solana token launches from
program events, records them with evidence, ranks them for observation with a
five-dimension score and measures discovery quality. **It cannot trade.**

## Boundaries

| Boundary | How it is held |
| --- | --- |
| Discovery, scoring and trading are separate | `src/solana/` imports nothing from risk, execution, ledger, orchestration, runner, agents, scout or API; nothing outside it imports it (`tests/solana/test_isolation.py`, AST check). |
| No BUY gate bypassed | A score is an observation priority (`LaunchScore` has no side, size, limit or approval; `evaluate` takes no score). A Solana BUY reaching SENTINEL is refused `LP_CONTROL_UNKNOWN`, since no Solana LP-control derivation exists (`test_a_solana_buy_is_refused_fail_closed_by_sentinel`). `MARKET_CHAINS` still accepts only `robinhood`/`bsc`. |
| No network | No module opens a connection. Payloads enter as already-fetched JSON-RPC answers. The request counters stay 0 because no request is made. |
| Robinhood unchanged | No existing module changed. Solana tables have their own `MetaData` and PostgreSQL schema `solana_discovery`, outside the Alembic chain: the migration head (0027) and the runtime preflight are untouched. |
| UNKNOWN fails closed | Missing facts are `None` and listed in `missing`; no decimals, price, liquidity or time is estimated. |

## Multi-chain contract (Phase A)

Only one abstraction was needed: **Solana identities**. The EVM contracts
lowercase every address (`PoolLocator`, `0x` hex). A Solana address is
case-sensitive base58 of 32 bytes; lowercasing it names another key or none.
`src/solana/address.py` adds strict, never-normalising types
(`SolanaAddress`, `AccountAddress` — non-zero, `TransactionSignature` —
64 bytes). The EVM types are left as they are and still refuse Solana keys.

What the trading path would additionally need before a Solana market could
ever be judged (not built here): a pool-locator kind for Solana accounts, a
Solana LP-control derivation, SPL/Token-2022 authority facts for ATLAS, and a
Solana market-data port. Until then every Solana BUY fails closed.

## Sources (Phase B)

Program ids and event layouts come from the official IDLs, pinned by commit
and SHA-256 in `src/solana/programs.py`. `tests/solana/idl/excerpt.json` is a
verbatim excerpt of those files; every layout is compared with it field by
field, and every discriminator equals both the IDL value and Anchor's
`sha256("event:<Name>")[:8]`.

| Source | Program id (mainnet-beta) | IDL | Status |
| --- | --- | --- | --- |
| pump.fun | `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P` | pump-fun/pump-public-docs `idl/pump.json` @ e244b35 (0.1.0) | **Complete (offline)**: `CreateEvent`, `TradeEvent`, `CompleteEvent`, `CompletePumpAmmMigrationEvent` |
| Raydium LaunchLab | `LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj` | raydium-io/raydium-idl `raydium_launchpad.json` @ e7e0c96 (0.2.0) | **Partial**: `PoolCreateEvent`, `TradeEvent`; mint only from a full transaction |
| Meteora DBC | `dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN` | MeteoraAg/dynamic-bonding-curve-sdk `idl.json` @ a13081c (0.2.2) | **Partial**: `EvtInitializePool(+TransferHook)`, `EvtCurveComplete(+TransferHook)`; no swaps, no migration |

Events are read from both carriers: `Program data:` log lines (`emit!`),
attributed by the invocation stack, and Anchor self-CPI instructions
(`emit_cpi!`, prefix `e445a52e51cb9a1d`; all three programs take an
`event_authority` account). pump.fun and LaunchLab share the `TradeEvent`
discriminator, so routing is by program id. Failed transactions yield nothing;
a truncated log or an unbalanced invocation stack stops log extraction and is
flagged; so does a failed invocation inside a transaction marked successful
(all of that transaction's events are dropped). A self-CPI event cannot be
forged by another program: Anchor's event handler requires the program's own
`event_authority` PDA as signer, so a foreign call fails the whole
transaction. Decoding is exact: a payload one byte short or long is a decode
error (a program upgrade that appends a field shows up as decode errors, not
as half-read records).

Ingest order is robust: a trade or phase that arrives before its creation is
counted as orphaned but not marked as seen, so its redelivery after the
creation still binds. A creation seen first in logs only and later as a full
transaction is enriched: UNKNOWN facts (mint, quote mint, token program,
creation time) are filled, known values are never replaced (a conflict is
flagged), and the first detection time stays the earliest receipt. A trade
naming a mint that two launches of one source share binds to neither. Launch
rows are read `FOR UPDATE` on PostgreSQL, so concurrent ingesters cannot
overwrite each other's phase or latest state.

### Recorded per launch

Chain, network, mint, curve/pool account and kind, source, launch phase
(`BONDING_CURVE` → `CURVE_COMPLETE` → `MIGRATED`, forward only), creation time
with its basis (`EVENT_TIMESTAMP` = program clock, `BLOCK_TIME`), first
detection (receipt time), evidence (signature, slot, program, carrier, event,
payload digest, block time, receipt), price as an exact raw ratio (quote base
units per token base unit), quote liquidity in raw units, supply, decimals,
the list of missing fields and quality flags.

Known gaps, each UNKNOWN rather than estimated:

- pump.fun: decimals (in no event); real quote reserves until the first trade.
  Each quote quantity is reported twice (`sol_*`, `quote_*`); their relation is
  undocumented, so a value is taken only when both agree, otherwise
  `*_DISAGREE` is flagged. Real data (Stage 02) must show how often they agree.
- LaunchLab: the event carries no mint; logs-only creations stay
  `MINT_UNRESOLVED_LOGS_ONLY` and without creation time. No price (curve
  formula not in the IDL). Trades carry no trader, so WHALES/PULSE are UNKNOWN.
- Meteora DBC: no swap or migration events decoded; activity dimensions are
  UNKNOWN, the phase stops at `CURVE_COMPLETE`.

## 5D score (Phase C)

`src/solana/scoring.py`, pure and offline. Dimensions: GAP (phase and detection
latency, bands at 30 s / 60 s), LIQUIDITY (quote reserves per configured quote
mint; WSOL bands 5 / 20 SOL), SPEED (trades per minute in a 300 s window),
WHALES (top-3 share of observed early buying — flow concentration, not holder
concentration), PULSE (distinct traders in the window). Three bands only
(0 / 50 / 100 points); exact integer/fraction arithmetic; configurable weights
and thresholds with a config fingerprint. A dimension without evidence is
UNKNOWN with a reason, never LOW. The total is over known dimensions and only
when their weight reaches `min_coverage` (0.6), else `UNSCORED`. Thresholds
are uncalibrated starting values.

## Measurement (Phase D)

`src/solana/metrics.py`: launches per window and source, detection latency
(median, P90 by nearest rank, ≤30 s, ≤60 s, unknown count), missing fields,
duplicates (replays vs. second-carrier echoes vs. duplicate launches vs. one
mint under two launches), provider errors (payload, decode, refusals, log
flags), RPC/HTTP requests, phases, score priorities, totals in ten-point
buckets and unknown dimensions. `src/solana/outcomes.py` plans outcome windows (5 min, 15 min,
1 h, 4 h after first detection) as `PENDING`; nothing measures them yet.

## Demonstration (Phase E)

The fixture stream `backend/tests/solana/fixtures/stage01_stream.json` is
**synthetic** (labelled in the file; rebuilt byte for byte by
`tests/solana/fixture_builder.py`). It covers detection by both carriers, a
replay, a logs-only creation, phase changes to migration, a quote-field
disagreement, an unresolvable LaunchLab mint, a failed transaction, a truncated
event, an undecoded event, an orphaned trade, a malformed payload and a DBC
event contradicting its instruction.

```sh
cd backend
uv run python -m src.solana.demo --stream tests/solana/fixtures/stage01_stream.json
uv run pytest tests/solana     # with TEST_DATABASE_URL: on an isolated PostgreSQL schema
```

The numbers in the demo describe the fixtures, not Solana.

## Not in this stage

Live transport (WebSocket `logsSubscribe`, `getTransaction` back-fill), any
provider call, RPC budgets, Alembic integration of the tables, outcome
measurement, threshold calibration, holder/authority reads, and anything that
trades. Real provider calls require a separate approval.
