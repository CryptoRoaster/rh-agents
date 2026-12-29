# Market Intelligence

Older, liquid, steadily traded Solana tokens beside the fresh launches: which markets
exist, which of them are worth observing, which wallets trade there and what the
frozen strategies did in each market class. Dashboard: `/solana/market-intelligence`.

Nothing here trades, signs, or calls a provider by itself. `trade_release` stays
`NOT_GRANTED`.

## Layout

| Part | Where |
| --- | --- |
| Rules, classes, score, risk, evaluation (pure) | `backend/src/solana/markets/` |
| Tables, schema `solana_market_intel` v1 (additive, own version table) | `markets/sql.py`, `markets/persistence.py` |
| Register of tokens and pools from existing data | `markets/register.py` |
| One local pass, resumable, one lock; one unreadable market stops no other | `markets/runner.py` |
| Continuous service, own process, own lifetime lock taken before anything is sent | `markets/service.py`, `ops/market-intelligence/` |
| Read-only API, nine GET routes | `markets/views.py`, `solana/api.py` |
| Market directory adapter and its only network port | `markets/adapters/geckoterminal.py`, `src/markets/geckoterminal/solana_port.py`, joined in `ops/market-intelligence/serve.py` |
| Observation simulation and cost scenarios | `markets/simulate.py`, `measure.py`, `scenarios.py` |
| Strategies per market class | `markets/segments.py`, `hypotheses.py` |

The new schema lives in the wallet database because every figure is derived from it.
The wallet schema stays at its own version: the running controller insists on exactly
that version. There are no foreign keys between the two.

## Data rules

- A 5-minute interval is ACTIVE (a trade is recorded), SILENT (observed throughout, no
  trade), PARTIAL (observed for a part, no trade), UNOBSERVED, or BEFORE_START. Only
  SILENT is proven inactivity.
- Every class test answers yes, no or open. `10 of 12` is open while unobserved
  intervals could still make it true.
- Evaluation is as-of: a value counts from the moment it was known. Late data changes
  later evaluations, never stored decisions.
- Token age, pool age and own observation time are three fields. Tokens are merged by
  mint, never by symbol.
- USD needs an attested reference at most 15 minutes old. Without one USD liquidity is
  unknown and the page shows SOL.
- A liquidity reading counts for 60 minutes, a passed security check for 15 minutes.
  A market is judged again when such a value ends, also without new data.
- A token traded in several pools is never silent because one of them is, and one
  pool's directory volume is then a lower bound. Our own reading of a pool wins over a
  directory's statement about it.
- The page marks lower bounds with `≥` and unobserved values with `–`, never with zero.

## Classes (`mi-rules-1`)

Older and liquid: >= 24 h, >= 100,000 USD. Steady: >= 10 of the last 12 completed
intervals. Persistent: older and liquid, >= 20 of 24 hours, steady. Established: >= 7
days, >= 250,000 USD, >= 6 of 7 days, currently active. Volume spike: >= 50,000 USD in
the hour within <= 4 active intervals. A stricter steady variant also asks for 10,000
USD and a minimum of participants. The version carries a digest of every threshold.

## Score

Liquidity 20, steadiness 20, volume development 15, participants 15, observed wallets
15, price stability 10, coverage 5. A missing input earns nothing and is not scaled up;
the reachable maximum is stored beside the score. Weights and thresholds were set from
their rationale, not fitted to returns. The page shows formula, inputs, rationale,
uncertainty and the measured correlation between components. Top 3 needs a current
evaluation, 40 points, a valid security pass, no strong risk finding and sufficient
data; it is never filled up.

## Sources

Documentation only, read 2026-12-29. No data endpoint was called.

| Source | Older markets | Complete list | Series | Traders | Limits and terms | Use |
| --- | --- | --- | --- | --- | --- | --- |
| Own launches, trades, pools | few, follows fresh launches | own feed only | where observed | yes, signed | no cost | register, all figures |
| GeckoTerminal | yes | top pages by volume or trades, not by liquidity | 5-min bars, up to 1,000 | last 300 trades | keyless, about 5 to 10 requests/min; attribution; caching restricted | adapter built, not activated |
| DexScreener | by address or search | no | no | no | 60/min; terms exclude competing products | not used |
| Jupiter Tokens v2 | yes | by category | no | counts | keyless 0.5/s | possible cross-check |
| Birdeye | yes, sorts by liquidity | yes | yes | yes | paid units; terms exclude storing | not used |
| Raydium, Orca, Meteora | own pools | yes | no | no | public pool lists, limits partly undocumented | possible later |
| Helius RPC/WS | by known address | program accounts | while subscribed | from transactions | credits | existing operation, unchanged |

Directories list what is popular now: tokens that died are missing (survivorship) and
volume ranking favours artificial volume. The random comparison sample is therefore
drawn from the own register, before any outcome is known. Pool reserves stay
verifiable on-chain; directory volume is not.

**Terms.** Whether storing bars is allowed under GeckoTerminal's public terms is not
settled. `enable directory` therefore demands `--terms-confirmed`.

## Observation efficiency

`marketctl <env> simulate` reads the ledger and the recorded watches. On 2026-12-29:
146 connections since 2026-12-26, a third of them (2,050 of 5,986 reserved credits)
ended after two minutes in which all four markets were silent. The rule that frees a
silent slot waits 150 seconds, so the connection ends before a slot can change.

Refilling silent slots within the same budget (`refill_on_idle`) gave about a quarter
to two fifths more market hours and new traders in the simulation. The comparison
between variants is usable, the absolute level is not: the simulation counts a slot's
whole occupation, the measurement ends at the last message. The flag is off; the
running operation is unchanged.

## Operation

    ops/market-intelligence/marketctl <env> migrate     # creates the additive schema
    ops/market-intelligence/marketctl <env> sync        # one local pass, repeatable
    ops/market-intelligence/marketctl <env> segments
    ops/market-intelligence/marketctl <env> simulate
    ops/market-intelligence/marketctl <env> status

Continuous evaluation needs an activation and its own process:

    ops/market-intelligence/marketctl <env> policy      # shows the digest to confirm
    ops/market-intelligence/marketctl <env> enable service --operator NAME --confirm-policy DIGEST
    ops/market-intelligence/serve.sh <env>

`disable service` or the STOP file ends it. The launchd file is a template; no script
installs it. The service shares nothing with the wallet controller but the database:
it holds no long transaction, waits at most two seconds for a lock, and its failure
does not reach the controller.

Faults: a broken connection backs off up to 15 minutes and resumes from checkpoints; a
market that fails is retried on its own; a second process leaves at once; a stale or
missing pass is shown as such on the page.

Rollback: stop the service, switch API and web back. The schema can stay; nothing
else reads it.

## Open approvals

| | Decision |
| --- | --- |
| E | directory requests, or an attested SOL/USD source |
| F | refilling silent slots, or an own budget for established markets |
| G | the continuous local evaluation under launchd |
| H | restarting the controller, needed for F |
| I | a paid directory plan |
