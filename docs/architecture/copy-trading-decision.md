# Copy trading: external bots first, no engine of our own

Status: accepted, 2026-12-28 (RH-WALLET-STRATEGY-RESEARCH-01)

## Context

Strategy research measures whether following wallets would leave anything after
delay, security check and costs. So far nothing is validated: every result is
exploratory (see [strategy research](../strategy-research.md)).

If replication ever proves viable, somebody has to execute it. Commercial
copy-trading bots already solve fast detection, submission and retries.

## Decision

1. If forward validation supports wallet replication, existing external
   copy-trading bots are examined **first**.
2. An own copy-trading bot is not a goal at present.
3. This project keeps to data collection, wallet intelligence, independent
   analysis, strategy detection, risk assessment and validation.
4. A later execution integration stays exchangeable: it would consume the
   versioned read-only contract (`rh-strategy-research-contract/1`), and no
   research module may depend on a provider's API or terms.

## Not part of this decision

No provider is chosen. Nothing of the following is implemented or prepared:
connection to an external bot, trading API keys, wallet linking, automatic
signal forwarding, order execution, an own copy-trading engine.

## Consequences

- An external bot would act outside SENTINEL. Before any integration it must be
  settled how its limits, custody and stop are controlled; the architectural
  invariants (every trade passes the deterministic risk engine, only the
  executor reaches signing) apply unchanged.
- The research delay grid (5 to 120 s) covers what such a bot could reach;
  launch sniping and millisecond competition stay out of scope.
- `trade_release` stays `NOT_GRANTED`.
