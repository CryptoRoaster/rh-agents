# Solana wallet intelligence (RH_SOLANA_WALLET_INTELLIGENCE_01)

Offline and read-only. For this change no provider was called, no WebSocket
was opened, nothing was signed, bought or traded, and no model API was used.
The wallet memory was filled only from isolated copies of the LIVE01 and LIVE02
recordings, read through READ ONLY transactions. The originals were read only
for integrity hashes before and after.

Rules version: `wi-v1` (`backend/src/solana/wallets/rules.py`).
Code: `backend/src/solana/wallets/` (address, rules, sql, persistence, store,
importer, external, graph, views, costs, cli).

## 1. What the memory is

The memory is a separate PostgreSQL database (`SOLANA_WALLET_DATABASE_URL`,
schema `solana_wallet_intel`, its own version table `wi_schema_version`). It
grows with every import and changes nothing that came before:

| Table | Holds | Mutation |
| --- | --- | --- |
| `wi_sources`, `wi_import_runs` | every source (recording, dataset, fixture) with fingerprint and licence; every import with counts | append |
| `wi_evidence` | one row per statement: type, source, subject, observation and known time, slot, signature, finality, sha256, quality, verification, rules version | **never updated** |
| `wi_evidence_status` | later status changes (CONTRADICTED, RETRACTED, …) with reason and actor | append |
| `wi_wallets` | register: chain, address, address kind, first/last seen, first/last known, roles, verification, last verified slot, last analysis, sources | summary recomputed from roles |
| `wi_wallet_roles` | each observed role with its evidence | append (idempotent) |
| `wi_launches`, `wi_launch_sources`, `wi_launch_outcomes` | creator history: one row per mint, every source that saw it, its outcome windows | merge, all sources kept |
| `wi_incidents`, `wi_incident_history`, `wi_incident_wallets`, `wi_incident_evidence` | rug incident registry | status changes are history rows |
| `wi_reputation` | assessments, corrections and retractions | append; `supersedes_id` |
| `wi_service_labels`, `wi_external_labels` | service roles; external dataset labels (claims) | append |
| `wi_edges` | evidenced relations (funding graph) | append (idempotent) |

The memory refuses a database that is not clearly its own: the name must
contain `solana` and `wallet`, the driver must be `postgresql+asyncpg`, and it
must hold neither Robinhood state (`public.alembic_version`) nor an observation
schema. An import source must be a marked copy (`copy` or `replay` in its name),
must differ from the target, and is only read in READ ONLY transactions
(`SHOW transaction_read_only = on` is checked).

## 2. Addresses: wallet, mint, program and PDA are different things

* `canonical()` keeps an address exactly as given and refuses anything that is
  not the canonical base58 spelling of 32 bytes (alphabet, length, leading
  `1`s). Case is identity; nothing is normalised.
* `curve_point()` decides whether the 32 bytes are a point on ed25519
  (mirrors `curve25519-dalek` decompression). Off the curve means a PDA, which
  has no private key and therefore cannot sign.
* `address_kind()`: PROGRAM (known program IDs), TOKEN_MINT (known mints, every
  imported mint), CURVE_ACCOUNT (every imported bonding curve), PDA (off curve),
  SIGNING_KEY (on curve, not otherwise known). **Only SIGNING_KEY can hold a
  risk level.** An on-curve address is only *possibly* a wallet: nobody's
  ownership of it is claimed.

On the real copies: all 439 LIVE02 curves are off curve, all 439 mints are on
curve (a mint is a keypair account), and 60 of the curve creator fields are PDAs
(see §4).

## 3. Evidence

| Type | Example | Quality |
| --- | --- | --- |
| ONCHAIN_ACCOUNT_READ | decoded curve or mint account (`getMultipleAccounts`) | HIGH at CONFIRMED/FINALIZED, else MEDIUM |
| ONCHAIN_TRANSACTION | decoded CreateEvent / TradeEvent of a transaction | HIGH at CONFIRMED/FINALIZED, else MEDIUM |
| PROVIDER_CLAIM | PumpPortal `newToken` message | LOW |
| HISTORICAL_DATASET | a row of an external dataset | LOW |
| DERIVED_OBSERVATION, MANUAL_ASSESSMENT | an analysis or a person's documented judgement | LOW |
| UNKNOWN | anything else | UNKNOWN |

Each row carries `observed_at` (on chain or at the provider), `known_at` (when
this system had it), slot, signature, finality, the sha256 of its content and
the rules version. The `evidence_key` (source, type, subject, signature, slot,
content hash) makes a re-import a no-op. Corrections never overwrite: a status
row says CONTRADICTED or RETRACTED, and from then on that evidence no longer
supports a confirmation.

**No look-ahead:** every assessment, incident classification and view takes a
moment; evidence known after that moment is refused (`evidence_refs(as_of=…)`)
or not shown. `/wallets/{address}?as_of=…` rebuilds the wallet's verification
and sightings, each launch's creator status and relation, and each incident's
status from what was known then; launch mode, price quality and mint/freeze
authorities are masked until the read that established them; labels and edges
known later are left out.

When two sources read different mint/freeze authorities, the launch is
`CONFLICTING_SOURCES` (a NULL read means revoked, never a gap to fill).

## 4. Creator history

| Creator status | Meaning |
| --- | --- |
| VERIFIED_ONCHAIN_ACCOUNT | the creator field of the decoded bonding-curve account |
| VERIFIED_ONCHAIN_EVENT | the creator field of a decoded CreateEvent |
| CREATOR_FIELD_IS_PDA | the on-chain creator field is a PDA: no signing wallet is established |
| PROVIDER_CLAIM_ONLY | only a provider said who created it |
| CONFLICTING | on-chain reads disagree (all values kept; counted as no one's verified launch) |
| UNKNOWN | no evidence |

PumpPortal's `creator` is its `traderPublicKey`, the signer of the create
transaction. It is kept as the role CREATE_SIGNER_CLAIMED, never as a verified
creator.

**Finding:** in LIVE02, 59 of the 63 launches whose claimed signer differs from
the on-chain creator have a creator field that is a PDA (off curve: a
fee-sharing or program-owned account, not a person). Counting those claims as
creators would have invented 59 creator attributions.

## 5. Rug incident registry

Types: LIQUIDITY_REMOVAL_SUSPECTED, CREATOR_DUMP_SUSPECTED, MINT_EXPANSION,
TRADING_BLOCKED, COORDINATED_SELL_SUSPECTED, OTHER, UNKNOWN. Statuses:
REPORTED_EXTERNAL → UNDER_REVIEW → SUSPECTED / CONFIRMED_RUG / REJECTED.

* SUSPECTED needs on-chain evidence.
* **CONFIRMED_RUG needs** a rationale, a named rule, and at least one on-chain
  transaction at CONFIRMED or FINALIZED that is neither contradicted nor
  retracted. A dataset label, a provider claim or an account read does not
  confirm anything.
* Symptoms alone are refused: price loss, missing real reserves, Mayhem mode,
  a repeat creator or a wallet connection are never a rug.
* Every status change is a history row (who, when, why, which evidence).

Today: **0 incidents**. Nothing in LIVE01/LIVE02 documents a rug.

## 6. Reputation

Levels: UNKNOWN, CLEAN_HISTORY, WATCHLIST, SUSPICIOUS, LINKED_RISK,
CONFIRMED_RUG. Service roles (exchange, bridge, router, …) are labels beside
the level, never a level.

Every assessment carries evidence, rationale, confidence, time, rules version,
scope, validity (`valid_until`) and the row it corrects or retracts. Rules:

* The address must be in the register (registered by evidence) and a
  SIGNING_KEY.
* CLEAN_HISTORY needs a scope with period and sources; it means "nothing found
  in this scope", not "safe".
* SUSPICIOUS needs on-chain evidence; CONFIRMED_RUG needs the wallet's
  participation in a CONFIRMED_RUG incident.
* LINKED_RISK passes exactly **one** evidenced, value-moving edge, only from a
  CONFIRMED_RUG or SUSPICIOUS wallet, never from LINKED_RISK, never through a
  service. Inheritance is not unlimited.
* An assessment is recorded with `known_at` = the time it is written, so it
  cannot be back-dated into an earlier `as_of`; an assessment time in the
  future is refused.
* History is linear: an assessment time before the wallet's last recorded
  assessment is refused. A wallet has at most one standing assessment: a new
  one is refused while one stands; a correction or retraction must supersede
  exactly the standing row (superseded rows never count again).
* Every rule input must hold at the assessment time (no look-ahead) and still
  hold when it is recorded: evidence withdrawn, an incident rejected or a
  linked wallet's level changed in between makes the assessment fail.
* Times without a time zone are refused.
* Contradicted or retracted evidence carries no level, and LINKED_RISK needs
  its edge's own evidence to still stand. Withdrawing evidence recomputes the
  register and the creator status of the launches resting on it.
* CONFIRMED_RUG checks the incident's status *at the assessment time* (from
  its history). When an incident leaves CONFIRMED_RUG, every CONFIRMED_RUG
  level resting on it is retracted by an appended RETRACTION row.
* An expired assessment is UNKNOWN again. A retraction leaves UNKNOWN.
* **UNKNOWN is not risk-free, and no level approves a trade.** The memory has
  no link to the risk engine or to execution.

Today: all 461 wallets are UNKNOWN (no assessment was recorded).

## 7. Funding graph

Edges: SOL_TRANSFER, TOKEN_TRANSFER, FUNDING_PROVEN, FEE_PAYER,
COMMON_CONTROL_SUSPECTED. Fields: source, target, relation, asset, amount,
signature, instruction and inner-instruction index, slot, time, source,
finality, evidence quality, fixture flag.

* A transfer or fee-payer edge needs ONCHAIN_TRANSACTION evidence with the
  same signature, and a positive amount (fee payer excepted). Suspected common
  control needs a documented manual or derived assessment.
* Value-moving edges register both ends (roles FUNDER / FUNDED). Only real
  value-moving edges (SOL_TRANSFER, TOKEN_TRANSFER, FUNDING_PROVEN) count as
  funding evidence; fee payers and suspected common control do not.
* Queries (`graph.py`): neighbourhood (in/out/both), directed paths of ≤ 2
  hops in time order, common funders / targets of 2–10 wallets, time windows,
  `as_of`.
* Hard limits: depth ≤ 2, ≤ 200 nodes, ≤ 500 edges, ≤ 100 edges per node,
  ≤ 20 paths, 2 s (`asyncio.wait_for` and PostgreSQL `statement_timeout`).
  Larger limits are refused; a truncated result says why, and only edges
  whose both ends are returned are returned. A timed-out query says that
  nothing can be concluded from it.
* Cycles are walked once (visited set). Service wallets are not expanded and
  are excluded from common funders/targets: a shared exchange is not shared
  control.

Update (RH_SOLANA_WALLET_GRAPH_01): the decoder, incremental analysis and
graph extensions are in `docs/solana-wallet-graph.md`; still **0 real
edges** — only synthetic fixture runs on a copy.

At the end of this order: **0 real edges, 0 fixture edges** in the memory. The recordings hold no
transfer history (no `getSignaturesForAddress` / `getTransaction` was ever
run), so no funding edge exists and none was invented. The API and cockpit say
"Funding evidence: NONE … missing evidence, not evidence of no funding".
Synthetic graphs exist only in tests and are flagged `is_fixture`.

## 8. Historical datasets

| Dataset | Licence | Format | Content | Fit | Status |
| --- | --- | --- | --- | --- | --- |
| SolRPDS (DeFiLabX, CODASPY'25) | CC BY 4.0 | CSV per year (35.2 MB), JSON | Raydium-style pools 2021-02 → 2024-11: liquidity adds/removes, last activity, label Active/Inactive | pool inactivity heuristic, **not** rug proof (authors say so); no creator, no pump.fun curves; counts inconsistent in the paper | adapter built (bounded); **not downloaded** |
| SolRugDetector (arXiv 2603.24625) | none stated | NOT_VERIFIED (no data link found) | 117 manually labelled tokens, Orca/Raydium/Meteora 2025-01 → 06 | small, unlicensed | not used |
| MELT (arXiv 2602.13480) | CC BY-NC 4.0 | > 1 TB raw | pump.fun migrated tokens 2024-12 → 2025-03 | non-commercial, huge | not used |
| Dune spellbook labels | BSL 1.1 (non-production) | SQL | address labels | licence excludes production | not used |
| Flipside `dim_labels` | NOT_VERIFIED | warehouse | labels (lowercased addresses reported) | needs an account | not used |
| SlowMist, Chainabuse, DeFiLlama hacks | all rights reserved / NOT_VERIFIED | HTML | incident reports | manual reading only | not used |

No open, maintained list of Solana exchange/bridge wallets was found, so the
memory has **0 service labels**.

`import-external --dataset solrpds` reads at most 64 MiB and 20,000 rows per
run (default 1,000), checks the exact 12-column header, skips quote mints
(wSOL, USDC, USDT) and invalid addresses, and stores HISTORICAL_DATASET
evidence plus `SOLRPDS_ACTIVE` / `SOLRPDS_INACTIVE` external labels with
verification EXTERNAL_UNVERIFIED. It never creates an incident, a wallet or a
risk level. The file is read once (the digest is of exactly the parsed bytes);
non-UTF-8 or malformed CSV is refused; `--fixture` declares a synthetic file. It was tested on a small synthetic fixture file only; no
registration, payment or large download happened.

## 9. Offline import of LIVE01 and LIVE02

Sources were dumps of the originals restored into an isolated cluster
(port 55437, own PGDATA) as `solana_wi_live01_copy` and `solana_wi_live02_copy`;
the dumps hash-matched the originals. Target: `solana_wallet_intel_wi04` (a fresh
database imported with the final code; earlier test targets are kept, not
deleted).

| Run | Schema | Created |
| --- | --- | --- |
| LIVE02 | v2 | 439 launches, 3,073 outcome windows, 891 account-read evidence rows (440 curve creators + 439 mints + 12 holder aggregates), 439 provider claims, 440 CURVE_CREATOR and 439 CREATE_SIGNER_CLAIMED roles |
| LIVE01 | v1 | 25 launches, 175 outcome windows, 705 transaction evidence rows, 25 EVENT_CREATOR and 680 TRADER roles |
| both again | | **0 rows** (all known: idempotent) |

The source key is a digest of the recording's observer run IDs, so a copy and
its original are one source and can never be imported twice. Evidence content
holds only facts fixed by the first observation (e.g. the first read's slot),
so a later, longer copy of the same recording adds nothing already known.
Imports are refused before anything is written when the source exceeds the row
limits (launches, trades, snapshots, claims, windows, events, finality rows,
runs). Database size after both imports: 13 MB.

Result: 461 wallets (393 SIGNING_KEY, 68 PDA); 464 launches (231 STANDARD,
208 MAYHEM, 25 UNKNOWN because LIVE01 is schema v1 without account reads);
creators: 124 verified on chain, 66 PDA creator fields, 30 provider-claim-only;
36 verified repeat creators; 3,248 outcome windows of which 537 are comparable.

Cross-check with the reference: LIVE02 has **171 distinct creators**, 31 with
more than one launch, matching the earlier count. There are 172 CURVE_CREATOR
roles because one launch's creator field changed during observation
(`7b6qBN1h…pump`, now CONFLICTING). LIVE01 and LIVE02 share no mint and no
wallet. The most active creator (83 launches, all MAYHEM) is UNKNOWN: activity
and Mayhem are not risk evidence.

## 10. API and cockpit

Read-only routes (GET only; others answer 405):

| Route | Bounds |
| --- | --- |
| `/api/solana/wallets/summary` | aggregates; `available: false` without a wallet database |
| `/api/solana/wallets?limit≤200&offset&role&kind&creators_only` | paginated, `has_more` |
| `/api/solana/wallets/{address}?as_of` | 422 for an invalid address or a naive time; capped lists |
| `/api/solana/wallets/{address}/graph?depth=1..2&direction&since&until` | the graph limits above |
| `/api/solana/wallet-incidents?status&limit≤200&offset` | paginated |

The Next.js proxy allows only these paths (address = base58 32–44) and only
validated query values. The cockpit panel "Wallet intelligence" shows counts,
missing evidence, a paginated wallet list and a wallet detail (roles, creator
history with mode and price quality, evidence, assessment history, incidents,
labels, connections, a bounded star graph). It states "Funding evidence: NONE"
explicitly, marks fixture graphs, renders every external string as bounded
plain text and has no trading, labelling or assessment control. It polls every
30 s.

Every list query filters on an indexed column and is bounded (limit + 1); every
cockpit read runs with a 5 s `statement_timeout`, graph reads with 2 s.
Measured on the imported memory: summary 5 ms, list 2–3 ms, wallet detail
7 ms (83 launches), graph 3 ms; the creator list uses `ix_wi_wallets_creator`
(0.05 ms). The summary aggregates are full counts; at millions of rows they
should be cached or kept as counters.

## 11. Cost model for later wallet analysis (`cost-model`)

Credits per call, from the Helius documentation (2026-12-07, undated pages):
`getSignaturesForAddress`, `getTransaction`, `getMultipleAccounts` 1 each;
`accountSubscribe` 2 per 0.1 MB. The LIVE02 bill confirmed `getTransaction` at
1 billed credit; the local ledger **reserves 10** per `getTransaction` and per
`getSignaturesForAddress` by decision (documentation conflict 1 vs 10), so the
reserved figure binds the internal limits (20,000/day, 600,000/month; provider
plan 1,000,000/month; no limit raised). Corrected in RH_SOLANA_WALLET_GRAPH_01:
this model had reserved 1 for `getSignaturesForAddress`; it now reads the
ledgers' own table. The pilot model per 10/25/50/100 wallets is in
`docs/solana-wallet-graph.md` §9.

Plans (assumptions, not facts): **LEAN** = 1,000 signatures and 10 transactions
per new wallet, depth 1, 1 funder, 50 % already known, 50 % services; **DEEP** =
2,000 signatures, 50 transactions, depth 2, 3 funders per hop, 30 % known,
30 % services, 100 subscriptions. Both re-check 2 % / 5 % of the 461 known
wallets per day and add 5 % / 10 % retries.

| Plan | New wallets/day | Billed/day | Reserved/day | Billed/month | Fits 20k/day (reserved) | Fits 600k/month (reserved) | Within 1M plan (billed) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| LEAN | 100 | 1,475 | 14,730 | 44,250 | yes | yes | yes |
| LEAN | 1,000 | 14,480 | 144,679 | 434,400 | no | no | yes |
| LEAN | 10,000 | 144,536 | 1,444,172 | 4,336,080 | no | no | no |
| DEEP | 100 | 32,945 | 320,388 | 988,350 | no | no | yes (barely) |
| DEEP | 1,000 | 319,074 | 3,181,187 | 9,572,220 | no | no | no |
| DEEP | 10,000 | 3,180,368 | 31,789,173 | 95,411,040 | no | no | no |

A projection is not guaranteed free capacity: prices, plans and history sizes
change, and the per-wallet transaction cap is what bounds the cost.

## 12. Hardening blockers (not changed here)

These remain from the discovery work and block continuous operation; they were
documented, not migrated:

1. The provider budget lives in the observation database: a reset database
   resets the budget.
2. The budget day/month boundaries follow the host clock, which can be changed.
3. No retention: recordings and the wallet memory grow without bound.
4. The cockpit status still reads all curve reads of a run for some aggregates.
5. No PumpSwap coverage after migration.
6. No trade evidence in LIVE02 (no trade subscription was recorded).
7. No 24 h observation has been run; nothing here starts one.

New wallet queries were bounded from the start (limits, indexes, timeouts).

Status after RH_SOLANA_WALLET_GRAPH_01: blockers 1–2 have a replacement — the
shared provider budget ledger on its own database with a clock watermark —
but the running discovery runtime was not migrated to it. The current list is
in `docs/solana-wallet-graph.md` §14.

## 13. RH_SOLANA_WALLET_GRAPH_01 (done offline: see `docs/solana-wallet-graph.md`)

The original proposal, kept for reference:

Fill the funding graph for creator wallets only, within the LEAN plan:

* for each new SIGNING_KEY creator: `getSignaturesForAddress` (1 page, until the
  creation slot), `getTransaction` for at most 10 earliest SOL transfers into
  it, decode System/Token transfers into SOL_TRANSFER / TOKEN_TRANSFER edges
  with their own transaction evidence;
* 100 new wallets/day at most (≈ 13.5k reserved credits/day), one hop,
  services not expanded, budget reserved before every call;
* needs an explicit approval for live provider calls, its own budget key, and
  the hardening of blockers 1–2 first.

## 14. Observed curve trades (schema v4, RH-WALLET-DATA-FOUNDATION-01)

The wallet memory is the project's foundation. Schema v4 adds, additively, the
trades the stream pilots already recorded. There is no new database and no
provider call.

**Tables.**

- `wi_trades`: one row per decoded pump.fun `TradeEvent` of a successful
  transaction.
  - Key: `(chain, signature, event_index)`. A trade seen by two journals is one
    row.
  - Contents: slot, program time, wallet, mint, side, quote and token amounts,
    the protocol and creator fee, the reserves after the trade, curve kind,
    decoder, source and `known_at` (first received).
- `wi_trade_import_progress`: per journal, the bytes and lines done, a sha256
  over the bytes done, and the counts. It is committed together with each
  batch.
- `wi_trade_rejects`: every unusable line or event, with its reason and the
  line's sha256.

**Import.**

```
uv run python -m src.solana.wallets.cli import-trades [--root DIR | --journal FILE …] \
    [--batch-lines 500] [--max-batches N]
uv run python -m src.solana.wallets.cli trade-summary
```

The importer reads `stream-paper-pilot-*/live/journal.jsonl`. It decodes with
`transactions.from_logs_notification`, `extract_events` and
`tradestream.decode_trade`, so no decoder is re-implemented.

- **Resumable.** A batch's trades, rejects and progress are one transaction.
  After an interruption the import resumes after the last committed line and
  never reprocesses a line.
- **Refused journals.** The import refuses a journal whose processed bytes
  changed (`SOURCE_CHANGED`) or whose identity line changed
  (`SOURCE_KEY_CONFLICT`). Two concurrent imports of one journal cannot both
  commit (`CONCURRENT_IMPORT`).
- **Error isolation.** Bad JSON, an invalid envelope or an undecodable event
  becomes a reject, and the import goes on. Failed transactions are counted and
  never stored. A refused journal does not stop the others.
- **Unfinished lines.** A trailing line without a newline (still being written)
  waits for the next run.
- **Migration.** The `import-trades` command migrates the target memory to v4
  first. Run it only on an approved target.

**Performance** (`performance.py`) is FIFO per wallet and mint.

- A BUY costs the curve input plus both fees. A SELL returns the curve output
  less both fees.
- A sell without an observed earlier buy has an **unknown** cost basis. It is
  never valued at 0: it is counted as `sells_without_buy` and its proceeds as
  `proceeds_unknown_basis`.
- Open positions keep their cost basis and are not valued.
- Network, priority and tip fees are not in the event and are always listed as
  missing.
- Verdict:
  - `INSUFFICIENT_DATA` below 10 closed positions or below 90 % of sold tokens
    matched to observed buys.
  - Otherwise only `OBSERVED_ONLY`, never a profitability verdict.

**API and cockpit.**

- `GET /api/solana/wallets/trades/summary`: import state, coverage, quality,
  and the most active wallets. The list is ordered by trade count, never by
  result.
- `GET /api/solana/wallets/{address}/trades`: the wallet's trades and
  performance with its gaps.
- The Wallet Intelligence view shows both: a panel *Beobachtete Trades und
  Datenqualität*, and a *Trade-Historie* in the wallet detail.
- Before migration the views answer `WALLET_SCHEMA_BELOW_4`.

**First import** (isolated copy of `wglive01`, 2026-12-22):

- 16 pilot directories hold 13 journals with 80,179 lines and 75,823 log frames.
- 21,515 failed transactions were excluded.
- **3,887 trades**, with 0 duplicates and 0 rejects.
- 1,835 wallets and 85 mints; 11 of these wallets are already in the memory.
- 328 wallets are evaluable (at least one closed position), but only 2 meet
  the sufficiency rule. 871 have sells without an observed buy.

The data covers one day (2026-12-21) and only the followed curves. It is a
foundation, not evidence of any wallet's skill.

## 15. Continuous trade history enrichment (schema v5, RH-WALLET-CONTINUOUS-ENRICHMENT-01)

The recorded trades (section 14) show a wallet only while a stream pilot
followed a curve. The enrichment extends the histories of a bounded set of
wallets from their **associated token account** of each traded mint. That is
the account every curve trade of that wallet and mint moves its tokens
through, and its signature listing is short.

**Selection** (`enrichctl preview` reads only; `enrichctl prepare` queues):

- 20 wallets, chosen by named reasons:
  - closed positions (≥ 5: +3, ≥ 2: +1)
  - mints (≥ 5: +2, ≥ 3: +1)
  - sells without an observed buy (+3)
  - open positions (+1)
- Spread round robin over trading patterns: bot-like, short hold, long hold,
  no closed position.
- 4 of the 20 are a comparison sample drawn by a seeded hash
  (`wce01-comparison-sample`).
- Realized PnL is never a reason.
- The batch lives in the existing `wi_analysis_queue`. Its work items, one per
  wallet and mint, live in `wi_enrichment_items`, ordered by what they can fill:
  a sell without a buy first, then an open position, then a closed one.

**History**, per item:

1. One `getMultipleAccounts` per wallet reads the mints' token programs (SPL
   Token or Token-2022). The token account is derived from it
   (`address.associated_token_address`).
2. `getSignaturesForAddress` walks the account's listing back to its start.
   Listings go into `wi_wallet_signatures`; failed transactions are listed but
   never fetched.
3. `getTransaction` fetches only signatures that are not already a trade of
   that wallet and mint in `wi_trades`, nor in `wi_trade_tx`. There is no
   double capture: the journal decoder and the transaction reader give one
   trade the same key (signature, log event index) and digest.
4. Each fetched transaction stores:
   - new curve trades in `wi_trades`
   - in `wi_trade_tx`:
     - network fee and whether the wallet paid it
     - tips to Jito's eight tip accounts
     - the wallet's token delta
     - a class: `TRADE`, `TRANSFER_IN`/`TRANSFER_OUT` (only token, system,
       compute-budget and memo programs), `NO_TOKEN_CHANGE`, `UNSUPPORTED`
       (another program moved the tokens, e.g. after migration, or a truncated
       log) or `FAILED`
   - the decoder document in the transaction cache
5. An item is `DONE` when its listing reached the start and nothing listed is
   open:
   - `account_confirmed` if the listing holds a known trade of the wallet and
     mint.
   - Otherwise it is named `TOKEN_ACCOUNT_NOT_CONFIRMED`.
   - A mint without a token program is `SKIPPED`.

**Performance**:

- `wallet_performance` takes `wi_trade_tx`:
  - Known network fees and tips enter cost basis and proceeds.
  - Transfers in are lots with an unknown basis, never 0.
  - Transfers out leave without a result.
  - Unsupported movements make the history `INCOMPLETE`.
- Network fees of trades known only from the journals stay unobserved
  (`NETWORK_FEES_PARTIAL`). They are not fetched again.

**Continuous operation** (`enrichseries`, CLI `python -m src.solana.wallets.enrichctl`):

- **Series.** The operator issues one ledger record (`issue`, typed confirmation;
  scope `WALLET_ENRICHMENT_SERIES`, caps 0). It is bound to the code commit,
  the batch, the 7-day end and the caps: ≤ 20 wallets, ≤ 1,000 reserved credits
  per UTC day, ≤ 7,000 in total. Higher values are refused.
- **Windows.** The controller issues and activates its own window approvals
  (`<series>_W<NNN>`, ≤ 1,800 s, the three read methods). A window's credits
  are the lowest of:
  - the series' day and total remainders
  - the ledger's day, `WALLET_INTEL`, month and billing remainders

  The existing ledger limits stay unchanged and bind when lower.
- **States** in `wi_enrichment_state`, `status.json` and the journal:
  - `RUNNING`
  - `WAITING_FOR_BUDGET`: until the next UTC day, then on.
  - `COOLDOWN`: 429 → 15, 30, 60 min, at most 3 a day.
  - `RECOVERING`:
    - Three provider failures in a row → backoff 1–30 min, then the next day.
    - A window left open by a crash is waited out, never reused.
  - `STOPPED`:
    - STOP file
    - `stop`
    - SIGTERM
    - revoked or expired series
    - batch complete
    - credits spent
    - billing period over
  - `ERROR`: refused credentials, a redirect, a wrong answer id, an untrusted
    provider clock, a host clock more than 1 s off SNTP, an audit fault or an
    unexpected fault. It never restarts itself; `start --acknowledge-error`.
- **Isolation.** A failing item counts attempts; after 3 it is `FAILED` and the
  other items go on.
- **Checkpoints.** Every page and every transaction commits with its item's
  progress. A stopped pass resumes there and never pays twice.
- **Clock.**
  - SNTP before every window: an offset over 1 s ends the operation.
  - A fresh ledger view per window resets the drift anchor after a sleep.
  - A watermark older than ~6 h is confirmed with the SNTP reading.
  - The window attests the host clock for 35 min, so an answer without a
    provider `Date` is accepted within it (the earlier `PROVIDER_DATE_MISSING`).
- **One consumer.**
  - a file lock per series
  - advisory locks on the ledger and the wallet memory
  - the ledger claim per window
  - the process and key-file scan before each window and every 30 s within it
    (`WALLET_ENRICHMENT` is a consumer pattern)
- **Detached start.** `ops/wallet-enrichment/start.sh <series> <env-file>`
  (setsid, `env -i`, `uv run --locked --offline`). The kill switch is
  `ops/wallet-enrichment/stop.sh <series>`.

**Cost model.** The ledger reserves per request: `getMultipleAccounts` 1,
`getSignaturesForAddress` and `getTransaction` 10 each (the higher of two
documented figures). Billed so far ≈ 1 per answered request.

- The first batch (2026-12-23, read only on `wglive01`) has 20 wallets and
  130 items.
- It expects about 291 requests: 20 + 130 + ~141. That is ≈ 2,730 reserved and
  ≈ 291 billed credits.
- At 1,000 reserved credits per day (= the existing `WALLET_INTEL` share), that
  is about 3 days.

**Dashboard.** `GET /api/solana/wallets/enrichment` shows:

- the controller state (stale over 5 min → `NOT_REPORTING`) and the
  pause or error reason
- processed and remaining wallets, the current wallet and mint
- data quality
- credits from the request audit

The panel *Historien-Anreicherung* in the Wallet Intelligence view shows the
same. Before migration v5 it answers `WALLET_SCHEMA_BELOW_5`.
