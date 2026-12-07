# Solana discovery: data quality (RH_SOLANA_DISCOVERY_DATA_QUALITY_FIX_01)

Observation only. No provider was called, no WebSocket was opened, nothing was
signed or traded for this change. Every number below comes from an offline
replay of an isolated copy of the LIVE02 recording (439 launches,
2026-12-06 20:16:55 → 21:16:56 CET). LIVE01 and LIVE02 were only read.

Rules version: `dq-v1` (`backend/src/solana/quality.py`).

## 1. Launch mode: STANDARD / MAYHEM / UNKNOWN

Source: the pump.fun bonding-curve account field `is_mayhem_mode`
(`BondingCurve.is_mayhem_mode` in the public pump IDL; also
`CreateEvent.is_mayhem_mode`, `TradeEvent.mayhem_mode`, `create_v2` argument).
pump.fun documents Mayhem Mode as an AI agent trading the token during its
first 24 h, enabled only at creation, with extra supply minted to the agent and
unsold tokens burned; the starting market cap and liquidity are the same.
Mayhem curves are only allowed with SOL or USDC quotes.

| Mode | Rule |
| --- | --- |
| STANDARD | every decoded curve read has the field and it is `false` |
| MAYHEM | every decoded curve read has the field and it is `true` |
| UNKNOWN | no decoded read, the account is shorter than the field (its default is not evidence), or reads disagree |

Stored with the mode: basis, first evidence time and slot, number of reads.
Mayhem is a launch *mode*, not a verdict: no launch is labelled fraud or
manipulated, and a mayhem price is not called wrong.

LIVE02: **231 STANDARD, 208 MAYHEM, 0 UNKNOWN**, 0 conflicting reads; all 1,835
curve reads carried 21 fields. The 208 matches the earlier reference count.

## 2. Price and liquidity: what each number is

| Quantity | Meaning | Shown as |
| --- | --- | --- |
| Computed curve price | virtual quote ÷ virtual token reserves | `price.basis = CURVE_COMPUTED` |
| Virtual reserves | curve parameters | reserves block, "never exit liquidity" |
| Real reserves | quote/token actually held by the curve | `real_quote_raw`, `real_token_raw` |
| Available liquidity | **real quote reserves only** | `liquidity.basis = REAL_QUOTE_RESERVES` |
| Executable price | not assessed (no quote simulation: fees, slippage, own impact) | `executable_price.status = NOT_ASSESSED` |

### Price quality per read

Two invariants, both verified on LIVE02 standard curves (707/707 open reads):

* token offset: `virtual_token − real_token = 1,073,000,000,000,000 − 793,100,000,000,000 = 279.9e12`
* quote offset: `virtual_quote − real_quote = initial virtual quote` (30 SOL
  documented for SOL curves; taken from the account field
  `initial_virtual_quote_reserves` when present and > 0)

| Quality | When |
| --- | --- |
| VERIFIED | both offsets hold: the price follows real reserves |
| VIRTUAL_ADJUSTED | an offset diverges (virtual reserves were adjusted, e.g. mayhem `set_mayhem_virtual_params`) |
| UNVERIFIED | reserves not stored, or the initial virtual quote is unknown (custom quote without the account field) — never defaulted to WSOL |
| UNKNOWN | curve complete, or virtual token reserves zero |

Liquidity quality: `REAL_RESERVES` (SOL units, or `REAL_RESERVES_IN_CUSTOM_QUOTE_UNITS`),
`CURVE_CLOSED` (complete: liquidity left the curve; no PumpSwap price is
invented), `UNKNOWN`.

LIVE02 latest read per launch: price VERIFIED 214, VIRTUAL_ADJUSTED 201,
UNVERIFIED 19 (the custom-quote launches), UNKNOWN 5 (complete curves);
liquidity REAL_RESERVES 434, CURVE_CLOSED 5. Mayhem curves kept the token
offset in 603/605 reads but the 30 SOL quote offset in only 24/605.

## 3. Outcomes: comparable or not

The stored windows and measurements are not changed. Each window gets a
separate quality row (`solana_outcome_quality`):

* **comparable** only if the launch is STANDARD, the window is MEASURED, and
  the price evidence of the reference and end read is SUFFICIENT: both
  VERIFIED, or (custom quote) both usable with the token offset intact and the
  *same* quote offset at both reads (`QUOTE_OFFSET_STABLE_BETWEEN_READS`).
* everything else stays visible as a raw observation with its exclusion
  reasons (`MODE_MAYHEM`, `MODE_UNKNOWN`, `END_PRICE_VIRTUAL_ADJUSTED`,
  `STATUS_PENDING`, `STATUS_CURVE_CLOSED`, `TRADE_BASED_PRICE_NOT_ASSESSED`, …).
* statistics count every window (no survivorship): by status, by mode, and
  price-change distributions split into sufficient / insufficient evidence.
* rankings (`GET /api/solana/outcomes`) list comparable windows only.
* every figure keeps the note "not a realisable trading result".

### LIVE02 before / after

Before: one undifferentiated pool of MEASURED windows; max +2,357 % at
5/15/30 min came from a mayhem curve with adjusted virtual reserves.

| Window | Measured | Comparable | Excluded measured | STANDARD sufficient (n, p10 / median / p90 / max) | MAYHEM measured (sufficient / insufficient) |
| --- | --- | --- | --- | --- | --- |
| 5 min | 409 | 211 | 198 | 211: −26.2 % / −0.09 % / +0.11 % / +250.5 % | 198 (5 / 193) |
| 15 min | 320 | 186 | 134 | 186: −36.3 % / −0.46 % / 0 % / +295.9 % | 134 (2 / 132) |
| 30 min | 201 | 140 | 61 | 140: −37.4 % / −0.46 % / 0 % / +81.6 % | 61 (1 / 60) |

Mayhem windows with insufficient evidence (5 min): p10 −91.4 %, median 0 %,
p90 +3.7 %, max +2,357 % — kept, never ranked. No UNKNOWN-mode window.
Windows ≥ 1 h stay PENDING (the run lasted one hour).

The 5D score is unchanged by this order: GAP known for 7 launches, LIQUIDITY
for 420, SPEED/WHALES/PULSE for 0 (no trades observed on claim discovery).

## 4. Refused events (curve rejections)

LIVE02 refused 16 `curve_not_derived_from_mint`, 13
`new_token_without_bonding_curve` and 8 `foreign_pool` frames. Only their
counts were recorded: **the causes are UNKNOWN** (possible: foreign launch
program, new curve variant, schema change, incomplete provider data,
inconsistent or manipulated claim). The PDA check is unchanged.

From now on refused frames are sampled, bounded (`live/diagnostics.py`):
10 per class, 2 KiB per sample, 128 KiB per run, 128 characters per field,
40 keys, flat (nested values become `<array len=n>` / `<object keys=n>`),
credential-like keys redacted (api key, auth/access tokens, JWT, cookie,
password, secret, seed, mnemonic), control, zero-width and bidi characters
replaced, numbers range checked before formatting. Schema observations are
capped at 40 keys per message; a failing diagnostics write is counted and never
keeps the run from being recorded as stopped. Each sample carries a SHA-256 of the frame, its
size and structural facts (is the curve the PDA of the mint, of the swapped
pair, equal to the mint; pool; txType); the cause stays `UNDETERMINED`.

## 5. Provider schema findings

Each PumpPortal message is compared with the fields the parser knows:
`UNKNOWN_FIELD`, `MISSING_FIELD`, `TYPE_MISMATCH`, `UNKNOWN_EVENT_TYPE`,
`REFUSED_MESSAGE`, and a hash of the field set (schema change). Subjects are
plain names (`[A-Za-z][A-Za-z0-9_]{0,39}`, else `<invalid_name>`), at most 64
per finding (32 field sets), the rest counted under `<other>`. Unknown fields
are counted, never used as facts. Stored per run in
`solana_provider_schema_findings`; LIVE02 predates this (UNKNOWN).

## 6. Helius cost model: EXPECTED / RESERVED / BILLED

LIVE02 (approval `RH_SOLANA_LIVE_OBSERVATION_02`): 359 requests;
dashboard 667 → 1,026 (cycle 2026-12-06 … 2027-01-06), billed **359**;
the ledger reserved **377**.

| Method | Calls | Reserved / call | Billed / call (LIVE02) |
| --- | --- | --- | --- |
| getMultipleAccounts | 231 | 1 | 1 |
| getSignatureStatuses | 114 | 1 | 1 |
| getTokenLargestAccounts | 12 | 1 | 1 |
| getTransaction | 2 | **10** (kept, a reservation) | 1 |

* RESERVED: what the budget ledger charges before a request — conservative,
  unchanged (`HELIUS_RESERVED_CREDITS`).
* EXPECTED: per method with its basis (`PROVIDER_CONFIRMED` for the four above,
  `DOCUMENTED` for getAccountInfo, `getSignaturesForAddress` UNKNOWN because
  the documents disagree). No blanket "1 per call".
* BILLED: only where a provider record exists (`CONFIRMED_BILLING`); otherwise
  `NOT_CONFIRMED_BY_PROVIDER`.

Hard limits unchanged: 20,000 credits/day, 600,000 credits/month.

## 7. The approved window (3601.03 s vs 3600 s)

LIVE02 timeline (from the recording): last Helius charge 21:16:47.81 (7.9 s
before the deadline 21:16:55.75), last PumpPortal frame 21:16:29.10, last
snapshot 21:16:47.85, stop and last heartbeat 21:16:56.78. **No provider
request after 3600 s**; the 1.03 s were the local final database pass, budget
save and flush. The socket close time was not recorded (NOT_VERIFIED, bounded
by the stop). Causes in code: the window was measured from when the deadline
task started (after setup), and an in-flight maintenance pass could still
send an RPC after the halt.

Now:

* the window is fixed at the start of `run` (monotonic) and used by the
  deadline task and the maintenance loop;
* `RpcClient` refuses (`ProviderWindowClosed`) before admission, before every
  attempt (retries included) and again after the ledger charge, once the window
  ended or the run stops;
* the PumpPortal subscriber neither connects (checked again after the
  connection is charged) nor subscribes after the window,
  stops receiving and records `socket_closed_at` and the last frame time;
* a frame that arrives while the window closes is neither charged, parsed nor
  claimed (`frame_after_window`); a request refused after its ledger charge is
  counted as `helius_charged_not_sent` (charged conservatively, never sent);
* the run record carries a `window` timeline: started, window end, halted, last
  Helius request, requests after the window (must be 0), last frame, socket
  closed, drain start/end, final pass seconds, stopped, local drain seconds
  (limit `LOCAL_DRAIN_LIMIT_SECONDS` = 30 s, separate from the window).

## 8. Approvals

`RH_SOLANA_LIVE_OBSERVATION_02` is now consumed like approval 01: no
`discovery-live` run starts under it again, on any database (a new database
would otherwise open a new run budget for the same key). No discovery approval
is open. A future approval runs under its own key (its own run budget and,
if any, its own billing record), never under 02's.

## 9. Offline replay

`SOLANA_REPLAY_DATABASE_URL=… uv run python -m src.solana.live.run quality-replay [--dry-run]`
— database only (the network module is never loaded), on a **copy**. It reads
its own variable, never `SOLANA_DISCOVERY_DATABASE_URL`; the database name must
contain `replay` or `copy` and differ from the observer's. It refuses to store
results on a schema older than v3 ("never migrate a recording") and refuses a
database an observer is writing to; `--dry-run` reads inside READ ONLY
transactions. Procedure used here: read-only `pg_dump` of LIVE02 → restore into
a new socket-only cluster on port 55436 in the session scratchpad → dry run on
v2 → `migrate` the copy to v3 → replay with store. Dry run and stored replay
produced identical reports; launches, outcome windows and snapshots of the
copy kept the LIVE02 hashes.

## 10. Schema v3 (additive)

`solana_launch_quality`, `solana_outcome_quality`,
`solana_diagnostic_samples`, `solana_provider_schema_findings`. No existing
table changes. The cockpit computes quality from stored reads at read time, so
v2 recordings show it without migration; v1 recordings show UNKNOWN
(`SCHEMA_V1_NO_ACCOUNT_READS`).

## 11. Cockpit

Launch table: mode, price quality, real liquidity, filters for mode and price
quality. Detail: price basis and quality, real vs virtual reserves, mode
basis, executable price not assessed, per-window comparability. Status:
mode/price/liquidity counts, outcome distributions per mode and evidence,
exclusion reasons, ranking (comparable) next to raw observations, refused
events with sample availability, provider schema findings, credits expected /
reserved / billed. Names, symbols and sample values are untrusted plain text
(bounded, control and bidi characters replaced, never markup or links). No
trading control.

Open point: the listing, the status and the outcome ranking assess every
decoded curve read on each request (the detail view reads only its own). That
is fast for LIVE02 (< 0.1 s per call on the replay copy) but grows with the
recording; before 24 h operation the cockpit should read the persisted v3
quality tables, which the observer keeps current.

## 12. Wallet intelligence: evidence today

Available in LIVE02: the creator of every launch (439, from the curve account
and the claim; 171 distinct, 31 with more than one launch; one creator
accounts for 83 mayhem launches — **unclassified**, no label), mint and freeze
authority (none set on all 439), the largest holders for 12 launches.

Missing: funding edges (no transfer history read), creator history before the
run, wallet registries (exchanges, launch services, bots), trades (claim
discovery observes none), holder history over time. No rug or fraud label is
derived from what exists.

### Proposal: RH_SOLANA_WALLET_INTELLIGENCE_01

* PostgreSQL tables (no graph database): `wallets`, `wallet_labels` (source,
  evidence, confidence, correctable, expiry), `wallet_edges` (funding,
  creator-of, holder-of; signature, slot, amount), `wallet_registry_imports`.
* registries: known service wallets (exchanges, launch platforms, mayhem agent)
  imported with source and version, never inferred silently.
* creator history and funding edges read incrementally, bounded graph depth
  (≤ 2 hops), per-run and per-day provider budgets of their own, credits
  EXPECTED / RESERVED / BILLED as above.
* reputation as observations with reasons; risk ratings correctable and
  versioned; UNKNOWN is never LOW risk.
* historical imports offline first (LIVE01/LIVE02 copies), live reads only with
  a separate approval.

## 13. 24 h / continuous operation: prepared, not started

Not started; no retention, no deletion. Limits stay 20,000 credits/day and
600,000/month. Risks to close before a 24 h approval:

* budget bypass through a new database (budgets live per database; a shared
  ledger or an external counter is needed), and approval reuse (consumed keys
  are enforced in code only for known keys);
* manipulated or jumping system time (day/month periods use the wall clock;
  the run window is monotonic);
* billing periods: the Helius cycle (06 → 06) differs from calendar months;
* retention and disk growth (no deletion policy yet);
* PumpSwap gap after migration (no price after the curve closes);
* missing trade evidence: SPEED, WHALES and PULSE stay UNKNOWN with claim
  discovery; targeted account monitoring would cost credits per account;
* mayhem windows dominate extreme outcomes and stay excluded from rankings.
