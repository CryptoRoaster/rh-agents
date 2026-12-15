# Continuous observation pilot 02 (RH-CONTINUOUS-OBSERVATION-PILOT-02)

Status: **open for its one run**.

The operator gave the concrete start approval on 2026-12-15. The approval
`RH_SOLANA_CONTINUOUS_PILOT_02` (`PILOT02` in `src/solana/live/run.py`) is now
the only entry in `DISCOVERY_APPROVALS`, and it is accepted only for the
database `solana_continuous_pilot02`. The run starts only on the main CI of
this activation commit being green.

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
- that PILOT02 is defined but not open.

`tests/solana/test_isolation.py` admits the probe as the network module's
fifth importer, after all of its checks.
