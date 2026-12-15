# Continuous observation pilot 02 (RH-CONTINUOUS-OBSERVATION-PILOT-02)

Status: **consumed**. The run took place on 2026-12-15 (section 6); the
approval is closed in code and in the shared ledger, and
`DISCOVERY_APPROVALS` is empty again.

The operator gave the concrete start approval on 2026-12-15. The approval
`RH_SOLANA_CONTINUOUS_PILOT_02` (`PILOT02` in `src/solana/live/run.py`) was
accepted only for the database `solana_continuous_pilot02`, and the run
started only after the main CI of its activation commit was green.

The pilot itself is unchanged from
[PILOT01](continuous-observation-pilot.md). It keeps the same frugal ladder,
live analyst, limits and cockpit. What changes is how it starts. PILOT01 spent
its approval on a stream that never connected; this document covers the
diagnosis of that failure and the corrected start.

## 1. The PumpPortal connection diagnosis (2026-12-15)

PILOT01 (2026-12-14, 20:58Z) made 21 opening handshakes and every one timed
out (`disconnect:TimeoutError`, with `open_timeout` 15 s). It received
0 messages.

The diagnosis was authorised by the order: at most 3 WebSocket connections,
5 minutes, 1 subscription per connection, 10 messages, and no Helius.

### Without a WebSocket connection

| Check | Finding |
| --- | --- |
| DNS | One A record (`216.155.134.164`) and no AAAA, so IPv6 plays no part. |
| Proxy | No system proxy; the client sets `proxy=None`. |
| Routing | Two active interfaces in one subnet, each with a default route. TCP is unaffected. |
| TLS (system OpenSSL) | TLS 1.3, Let's Encrypt chain, verify return code 0, 0.19 s. |
| TLS (the observer's Python, same `env -i`) | TCP 0.09 s and TLS 0.09 s; the CA file is `/private/etc/ssl/cert.pem`. |
| Client | `websockets` 17.1, unchanged since LIVE05, which connected. |

### Against the documentation

The documented endpoint is `wss://pumpportal.fun/api/data`, and the
documentation now shows an `api-key` query parameter. Whether the free
`subscribeNewToken` and `subscribeMigration` streams need that key is left
open. The probe below shows that they do not, from this machine, today.

No acknowledgement is documented. One rule applies to clients that
"repeatedly attempt to open many websocket connections at once": they "may be
timed out", and the ban lasts about an hour.

### The probe

`python -m src.solana.live.probe pumpportal`, authorisation
`RH_PUMPPORTAL_DIAGNOSIS_PILOT02`, made one series at 06:04:59Z with
**one connection**:

- `HTTP/1.1 101 Switching Protocols` (nginx) after 0.28 s;
- the acknowledgement "Successfully subscribed to token creation events.";
- the first `create` event 34.7 s after the subscription, which ended the
  series with `SUBSCRIPTION_PROVEN`;
- 2 messages, 0 Helius requests, 0 paid subscriptions.

The report is owner-only and outside the repository (with SHA256SUMS). The
authorisation is consumed both by code (`CONSUMED_PROBES`) and by its marker.

### What caused PILOT01's failure

**NOT_VERIFIED.** The same URL, client and environment connect now, so the
failure was not in the code or the configuration. What stopped the handshake
at 20:58Z on 2026-12-14 cannot be established after the fact: an outage at the
provider, a time-out of this client by the provider, or the network path. No
connection was made then to tell these apart.

### Defects found and fixed

These are real defects, but none of them was the cause:

- **Redirects were followed.** `websockets` follows up to ten redirects on its
  own, so a 3xx answer to the handshake was obeyed. `net.WebsocketsPort` now
  reports it and never follows it.
- **A refused handshake was retried.** A 401, 403 or 429 answer became an
  ordinary disconnect and ran into the reconnect loop. Such an answer, and any
  redirect, now ends the run at once (`PROVIDER_FATAL:PUMPPORTAL_HTTP_<n>` or
  `…_REDIRECT_<n>`).

## 2. The corrected start

These steps happen in order, and each one is its own gate:

1. **Diagnosis**, separately authorised. It is the probe above, and it is
   done.
2. **Proof of a protocol-conformant handshake and subscription.**
   - Only an event counts as proof: a parsed `create` claim.
   - An acknowledgement is counted but never taken as proof, because
     PumpPortal documents none.
   - The probe report holds the proof.
3. **Main CI green before the start**, enforced by the code.
   - `discovery-live` for PILOT02 needs `--main-ci-evidence`, the
     `gh run view --json` output of the main CI run.
   - That run must be for **exactly this commit** (`SOLANA_LIVE_CODE_SHA`), a
     push on `main`, completed, conclusion `success`, with every CI job
     successful (`MAIN_CI_JOBS`).
   - A tree identical to an earlier green commit does not count.
4. **The operator's concrete start approval**, which opens `PILOT02` in an
   activation commit (with its own CI and main CI).
5. **Activation right before the run.**
   - `check_ledger_approval` refuses an approval activated more than 300 s
     before the start (`max_activation_age_seconds`).
   - The ledger window (activation plus `max_duration`) therefore cannot run
     out while the run is still being prepared.
   - The launcher issues the approval early but activates it last.
6. **Exactly one run.**
   - It claims its identity before any capture: ledger claim, database claim
     and machine marker, as before.
   - Then the start gate applies (`start_attempts=3`). Until the first
     protocol-conformant event, at most 3 consecutive PumpPortal connections
     are made. If none delivers an event, the run stops early with
     `START_CONNECTION_FAILED` instead of spending 20 reconnects, as PILOT01
     did.
   - After the first event, the ordinary reconnect policy applies (20 in the
     run, at least 5 s apart).

No resume and no repeat: a run that stopped consumes its approval.

The limits digest of PILOT02 carries the start rules. PILOT01's digest is
unchanged (`b5c6d76…`), because its record stays as it ran.

## 3. Limits (as ordered; PILOT01's, unchanged)

| Limit | Value |
| --- | --- |
| Total | 120 min including shutdown (window 6900 s, drain 30 s, TERM +60 s, KILL +90 s) |
| Helius | ≤ 1500 requests; ≤ 2000 reserved credits; 5 attempts/s; ≤ 2000 credits / 300 s |
| Discovery pacing | 10 400 credits / 24 h (ledger plan); the 2000 are a cap, not a target |
| Shared ledger | day 20 000, month 600 000, DISCOVERY day share 13 000 (unchanged) |
| PumpPortal | ≤ 10 000 messages, 20 MB, 20 reconnects; ≤ 3 connections before the first event |
| Deep follows | ≤ 10 at once, ≤ 30 in all |

## 4. Cockpit

The pilot section now shows two more things:

- **The data connection:**
  - WebSocket state;
  - the first market event;
  - connections that ended before it, against the start gate;
  - messages per connection;
  - reconnects;
  - the last message.
- **Every earlier pilot** in a history table: origin, stop reason, launches,
  messages, credits and decisions.

PILOT01 thus stays visible next to the newest pilot. Nothing is merged
across runs.

## 5. Verification

`tests/solana/test_pilot02_start.py` covers:

- the probe: proof, acknowledgement only, timeouts, refusal and redirect, the
  message cap, its limits, and the refusals that come before the network
  module is imported;
- the start gate: alone, after the first event, and in a combined run;
- fatal handshakes, and that redirects are not followed;
- the main-CI evidence and the activation age;
- that PILOT02 is consumed after its one run and keeps PILOT01's limits.

`tests/solana/test_isolation.py` admits the probe as the network module's
fifth importer, after all of its checks.

## 6. The run (2026-12-15)

Run `58bb9e15-6ecc-48f9-bf04-238a01b4ca71`, runtime `c66bee9`, database
`solana_continuous_pilot02`. The approval was activated in the shared ledger
at 08:10:15Z, after an SNTP clock confirmation (the ledger watermark was
hours old and refused the first activation as `CLOCK_FORWARD_JUMP`, before
any provider contact). Main CI 49490707869 on `c66bee9` was green before the
start.

| | |
| --- | --- |
| Window | 08:10:16Z – 10:05:16Z (6900 s): discovery until 09:40:16Z, then deep follows only |
| Stop | `STOPPED` at 10:05:18.5Z; local drain 2.5 s of 30 s; watchdog saw the observer exit at 10:05:19Z |
| PumpPortal | 1 connection, subscribed on the first attempt, first event 08:10:28Z; 474 messages, 277 kB, 0 reconnects, 0 failed starts |
| Claims | 391 `NEW_TOKEN` (≈ 261 / h), 31 `MIGRATION` (11 matched, 20 for tokens created before the run), 0 duplicates, 0 gaps |
| Helius | 977 requests, 1436 reserved credits (caps 1500 / 2000); 0 refused, 0 after the window, 0 rate limited |
| Shared ledger | day 1436 / 20 000, month 8599 / 600 000; approval `CONSUMED`, 0 open reservations |
| Deep follows | 30 of 30 (the cap was reached; 23 more were held at `WATCH` by it) |
| trade_release | `NOT_GRANTED` for every decision |

### Stages (frugal-ladder-v1)

| Stage reached | Launches |
| --- | --- |
| CLAIM_ONLY → PROBE | 391 (none stayed claim-only: the run's budget was not tight) |
| WATCH | 293 (277 active at the 300 s check, 16 explore draws) |
| DEEP_FOLLOW | 30 |
| RELEASED | 384 (326 inactive, 30 follow complete, 19 watch complete, 9 curve complete) |
| STATE_UNKNOWN | 7 (still watched when the run ended) |

1436 credits for 391 launches is 3.67 credits per launch, against the
simulation's 3.55–4.23 at 100 launches / h and about 1.87 at 228 / h. The
simulation's lower figure at high rates came from leaving half of the
launches claim-only once the budget binds; with 2000 credits for 391
launches it never bound, so every launch was probed.

### Depth

- 194 `getMultipleAccounts`, 42 `getSignaturesForAddress`, 19
  `getTokenLargestAccounts` and 9 `getTransaction`: 723 credits.
- All 30 `EARLY_OBSERVATION` tasks missed their deadline. 134 curve batches
  ran; 170 were refused by the curve batch budget (`CURVE_BATCH_BUDGET`).
- Holder capture: 19 done, 37 not run (budget), 4 missed.
- Wallet deepening: 6 done, 7 partial, 22 not run (budget). Funding was found
  for 6 creators.
- Trade activity: 29 windows partial, 12 skipped unchanged, 75 not run
  (budget). **No trade was stored**, so every specialist that needs trade
  flow abstained.

### Analysis

The live analyst processed 115 snapshots and recorded 4485 decisions for all
391 launches, with 0 pending, 0 refused at intake and 0 late evidence.

- Latency from decision instant to recorded analysis: p50 53.5 s, p90 76.8 s,
  max 86.2 s. The simulation gave p50 50 s and p90 74 s; settle (20 s) and
  snapshot cadence dominate.
- Cycle time: max 2.27 s.
- Analyst: 51.8 CPU s, RSS ≤ 223 MiB.
- Observer: mean CPU 2.0 %, RSS ≤ 139 MiB.

Dispositions:

- 4412 `BLOCKED_INSUFFICIENT_EVIDENCE`:
  - 2285 `ATLAS_STALE`, where the mint read was older than its freshness
    bound;
  - 2127 `ATLAS_INSUFFICIENT`.
- 73 `DEFERRED` (`VECTOR_TRADE_SETUP_EVIDENCE_MISSING`, where ATLAS was
  `CLEAR`).

| Role | What it did |
| --- | --- |
| COMMANDER | 3707 assessed, 778 abstained (no specialist usable) |
| SENTINEL | gate recorded for all 4485; `MODE_NOT_EXECUTABLE` and the unknown market, sizing, routing and accounting inputs every time |
| ORBIT | 3233 assessed, 1252 abstained; always `INSUFFICIENT_DATA` (no trade flow, creation time unknown) |
| ATLAS | 4485 assessed: 73 `CLEAR`, 4412 `INSUFFICIENT_DATA` (holders not read yet, mint read stale) |
| SIGNAL | abstained for all 4485 (no social data, no trade flow) |
| VECTOR | 983 assessed, 3502 abstained; always `INSUFFICIENT_MARKET_HISTORY` (no trades) |
| PULSE | 731 assessed, 3754 abstained; always `NOT_TRIGGERED` (no setup) |
| ANCHOR | 2180 assessed, 2305 abstained; always `QUOTE_UNKNOWN` (no executable quote source) |
| FUSE | 3707 assessed, 778 abstained; `INSUFFICIENT` 4483, `NOT_SYNTHESIZED` 2 |
| LEDGER | 4485 decisions and 315 hypotheses recorded in hash chains |

Hash-chain heads:

- decisions: `416928dd…709ade`;
- hypotheses: `a105930e…cdf9d`.

The FUSE, ATLAS and PULSE review is a model reference
(`MODEL_REFERENCE_NOT_HUMAN`), not a human judgement.

### Strategy hypotheses (HYPOTHETICAL_NOT_EXECUTABLE)

`strategy-hypotheses-v1` registered and sealed 315 hypotheses during the run,
at the 60, 120 and 300 s decision instants:

- 272 `early_inflow:HIGH->UP`;
- 31 `price_move:DOWN->DOWN`;
- 12 `price_move:UP->UP`.

Outcomes were read only afterwards by `liveanalyst evaluate`:

- 70 hit, 511 missed;
- the rest had no comparable outcome: 196 incomplete observations, 121
  elapsed before the decision, 34 pending, 9 curves closed, 4 not
  comparable.

The zero-fee medians of `early_inflow:HIGH->UP` on the curve's own reserves
are negative at every horizon, for example -13.7 % at 120/300 (n = 95) and
-28.9 % at 120/900 (n = 89).

This is not evidence of any edge or loss. The sample is two hours long.
There were no executable quotes, fees, latency or exit liquidity beyond the
curve, and the selection is biased toward followed launches. Nothing here is
a profit or a loss figure, and no parameter was tuned on it.

### Findings

1. **The connection works.** It subscribed on the first attempt, with no
   reconnect and no gap. PILOT01's failure did not recur.
2. **The trade flow is missing.** No trade was stored, all early observations
   missed their deadline, and the depth tasks ran out of curve batches.
   SIGNAL, VECTOR, PULSE and ORBIT therefore had nothing to assess, and no
   decision got past `BLOCKED_INSUFFICIENT_EVIDENCE` or `DEFERRED`.
3. **Freshness binds ATLAS.** Half of all blocks were `ATLAS_STALE`: mint
   reads aged out between the ladder's reads.
4. **Reproduction check.** The analyst counted 3508 reproduction mismatches,
   where 0 was expected.
   - Cause: `wallet.available` is a bundle-wide flag, not a point-in-time
     one. It was false in snapshots 2–51 and true from snapshot 52
     (09:02Z).
   - Effect: an earlier decision recomputed from a later snapshot names the
     ATLAS gap `CREATOR_HISTORY_NOT_ANALYSED` instead of
     `WALLET_MEMORY_NOT_EXPORTED`.
   - Scope: 1809 of the 4485 recorded decisions in 194 launches, checked
     against a replay of the final snapshot. Only `ATLAS.data_gaps` differs;
     every verdict, disposition, SENTINEL code and hypothesis is unchanged.
   - The recorded decision keeps the label that was true at its instant.
     Making the flag point-in-time is left open.

The evidence is held outside the repository, read-only:

- the pilot directory;
- the database dump, restore-verified on 24 tables;
- the SHA-256 sums.

The digests of the earlier pilot and live databases are unchanged.
