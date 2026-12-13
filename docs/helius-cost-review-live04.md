# Helius cost review after LIVE04 (decision memo, nothing changed)

Order `RH-AGENT-EVIDENCE-GAPS-01`, section H. This memo reviews the cost model
against the LIVE04 billing reading. It changes nothing: the reservations
(`getTransaction` and `getSignaturesForAddress` at 10 credits), the expected
costs and the day and month caps in `backend/src/solana/live/costs.py` stay as
they are, and `backend/tests/solana/test_cost_review.py` fails if any of them
moves. No provider was called for this memo. Every figure comes from the
operator's dashboard readings and from the run's own budget ledger, read with a
read-only transaction.

## What is proven

| | Value | Source |
|---|---:|---|
| Dashboard before / after | 1,384 / 3,277 | operator, Helius dashboard (Usage) |
| Billed (difference) | **1,893** | the two readings |
| HTTP attempts / RPC requests | 1,894 / 1,894 | budget ledger `RH_SOLANA_LIVE_OBSERVATION_04:HELIUS` |
| `getMultipleAccounts` | 731 | ledger |
| `getTransaction` | 534 | ledger |
| `getTokenLargestAccounts` | 308 | ledger |
| `getSignaturesForAddress` | 232 | ledger |
| `getSignatureStatuses` | 89 | ledger |
| Rate limited (429) / retries / transport errors | 0 / 0 / 0 | ledger |
| JSON-RPC errors answered (`RPC_-32015`) | 69 | ledger |
| Reserved | **8,788** | ledger (= 534×10 + 232×10 + 731 + 89 + 308) |
| Run window | 21:38:10–22:54:10 CET, 76 min | run record |

Every attempt got an answer: there was no 429, no transport error and no retry.
The reservation was about 4.6 times what was billed.

## The one-credit difference

There were 1,894 answered requests, but the dashboard rose by only 1,893. If
every answered request cost at least one credit, the rise would be at least
1,894. So at least one of these is true:

1. **The dashboard reading was early.** The reading after the run did not yet
   include the last request or requests. This is the simplest explanation, and
   it cannot be checked without a later reading.
2. **At least one answered request was not billed.** The provider may skip some
   requests (for example cached or deduplicated ones). We have no record of
   which.
3. **Unbilled requests and dearer requests cancel out.** For example, u requests
   unbilled and m requests billed at 10 instead of 1 give a rise of
   1,894 − u + 9m. That equals 1,893 whenever u = 9m + 1. The aggregate alone
   allows up to **m = 189** ten-credit calls (10m ≤ 1,893). It cannot tell this
   case apart from case 1 or 2.

**The aggregate is not a per-method proof.** The totals fit "every method costs
one credit, and one request is unaccounted for". But they do not prove that
`getSignaturesForAddress` or `getTransaction` costs one credit per call. Earlier
readings have the same limit:

- LIVE02 was +359 for 359 requests.
- LIVE03 was +321 for 321 answered requests and one unanswered transport error.
- The wallet graph run was +36 for 36 answers and one 429, with the reading
  taken about four minutes after the run.

All of them fit one credit per answered request, but only if every answered
request is billed. LIVE04 shows that this assumption does not hold exactly, or
that the reading was early. The `RPC_-32015` answers were most likely billed:
if they had not been, the gap would be 69 rather than 1, unless case 3 applies.

Decision consequence: `HELIUS_EXPECTED_CREDITS` correctly keeps
`getSignaturesForAddress` as `DOCUMENTATION_CONFLICT` (cost unknown). The
`getTransaction` entry (`PROVIDER_CONFIRMED`, 1) rests on the LIVE02 and LIVE03
aggregates under the same assumption. It is not changed here. A reviewer should
know that it is an aggregate inference, not a per-call bill.

## Hypothetical reservations (illustration only, not applied)

These are the LIVE04 volumes priced under other reservations. Each row is
judged against the unchanged daily cap of 20,000 credits.

| Reservation (gTx / gSFA) | LIVE04 reserved | Minutes of LIVE04-pace work per day | LIVE04-size runs per day |
|---|---:|---:|---:|
| 10 / 10 (current, kept) | 8,788 | 173 | 2.3 |
| 10 / 1 | 6,700 | 227 | 3.0 |
| 1 / 10 | 3,982 | 382 | 5.0 |
| 1 / 1 | 1,894 | 803 | 10.6 |

## Day and month impact

| | Per minute | 24 h at LIVE04 pace | Daily cap | Monthly cap |
|---|---:|---:|---:|---:|
| Billed (dashboard) | 24.9 | ≈ 35,900 | 20,000 | 600,000 |
| Reserved (ledger) | 115.6 | ≈ 166,500 | 20,000 | 600,000 |

- At the current reservations, the daily cap stops LIVE04-pace work after about
  2 h 53 min of a day. Under the 1-credit hypothesis it would stop after about
  13 h 23 min.
- The monthly cap of 600,000 (60 % of the free 1,000,000) allows about 68
  LIVE04-size runs at the current reservations.
- The 20 % reserve stays untouched because 31 × 20,000 = 620,000 ≤ 800,000.
- **Safety margin.** Over-reserving is the safe direction: the gate reserves
  4.6 times the bill, so a mistake in the cost model cannot overspend the free
  plan. It can only stop work early.
- **The cost of that safety** is capacity. A 24-hour LIVE04-pace observation
  does not fit the daily cap under any of the reservations above, including
  1 / 1 (≈ 35,900 > 20,000).

## What evidence a decision needs

Each item below is a separate decision, and none is authorized by this order.

1. **A settled dashboard reading for LIVE04.** A later reading with no usage in
   between would settle case 1. It needs no provider call by this system; the
   operator reads the dashboard.
2. **A per-method calibration.** For example, an isolated, approved run that
   calls only `getSignaturesForAddress` N times. Readings would be taken before
   and at least 10 minutes after, with no other usage. This is a new live
   collection and needs its own approval and budget.
3. **A provider usage breakdown by method or by request,** if the plan offers
   one. Only that would be a per-method bill.

Until then, the reservations stay at 10 / 10 and the caps stay unchanged.
