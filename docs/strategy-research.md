# Strategy research (RH-WALLET-STRATEGY-RESEARCH-01)

The question: **do the observed decisions of successful wallets carry a
reproducible economic edge after realistic costs and delays?** A negative or an
undecided answer is a valid result. Nothing here is a trading signal, an order,
a copy function or a release; `trade_release` stays `NOT_GRANTED`.

| | |
| --- | --- |
| Code | `backend/src/solana/wallets/research/` (wallet schema **v11**, additive) |
| CLI | `python -m src.solana.wallets.researchctl` |
| API | `GET /api/solana/strategy-research/*` (read only) |
| Page | `/solana/strategy-research` |

No provider is called, by the research or by opening the page.

## Strategies

| | Primary rule | Variants |
| --- | --- | --- |
| **A** Wallet replication | A2: first buy of a wallet with at least 3 positions closed before the signal and a positive net over them; own exit | A1 full copy, A3 with market confirmation, A2_CONTROL (same record length, not positive) |
| **B** Wallet consensus | B3_60: 3 presumably independent buyers in 60 s | 2 or 5 buyers, 30/180/300 s, quality weighted, same activity without consensus |
| **C** Market patterns | first of C1 to C6; never uses who trades | each pattern alone; C7 (needs a wallet signal) apart; C8 (PumpSwap) rejected: no pool state is proven |
| Baselines | M momentum, RANDOM, FIRST_SECURE, no entry (0) | |

Rules, costs and limits live in `rules.py`. Their digest is the protocol
version: a changed rule is a new protocol with its own forward sample.

**Primary case**, fixed before the evaluation: 30 s delay, 0.10 SOL, standard
costs, exit after 60 s, proven security. All other delays (5 to 120 s), sizes
(0.01 to 0.50 SOL), costs and exits are sensitivity, not a search for the best.

## What counts as known

- **Signals** come only from market-wide recordings (`stream:`, `journal:`).
  Trades fetched for single wallets are there because the wallet looked
  interesting; they may prove a price, never trigger a signal.
- **A wallet's record** ends before the signal; a record that was imported
  later is marked.
- **A price** counts only if the reserve chain proves the curve's state at that
  moment: linked neighbouring trades, or silence while the market was
  subscribed (`wi_market_watches`). Nothing is interpolated.
- **Security** must be proven at the signal and at most 15 minutes old. Only
  later evidence, no evidence or old evidence is `UNKNOWN`, and `UNKNOWN` is
  never a permissible entry. *Theoretische Obergrenze* admits it, separately.
- **Independence** is presumed: hints (funder, creator, co-trading), the same
  transaction or the same slot make one voice. No hint is no proof.

The first time a wallet, a token and a delay are known differ; the delay runs
from the trigger's block time to the hypothetical fill and contains detection,
check and execution.

## Costs

Gross is the price movement alone. Each cost is the difference of two
calculations of the same position, so the parts add up exactly: trading fee
(the market's tier), price impact (from the reserves), slippage (assumption:
1 % per side, stress 2 %), network and priority fee (recorded median), failed
attempts (assumption: 10 %, stress 50 %). A sale never pays more than the curve
holds.

## Reading a result

- Every signal has exactly one outcome: counted, or one reason why not.
- An entry whose exit is not proven stays visible, with a scenario that writes
  it off. It never disappears from the count.
- Intervals draw whole **tokens**: positions in one token depend on each other.
- *Gemeinsame* keeps only cases that A, B, C and momentum can all judge.
- The books are separate and are never summed.

## Forward validation

`enable` freezes the rules; signals from then on are the independent sample and
are only completed, never rewritten. Horizons 24 h, 7 d and 30 d are evaluated
once, after they passed. Minimums (positions / tokens / trading days):
30/10/1, 60/25/5, 150/60/20. A strategy is `SUPPORTED` only if its interval and
its lead over momentum are both above zero; elapsed time supports nothing.

## Operation

```sh
researchctl import-evidence        # pilots' security readings and watches, once per pilot
researchctl enable --operator NAME # freezes the rules, starts the forward sample
researchctl run | status | rules | audit-follower | disable --operator NAME
```

The permanent wallet operation calls one bounded cycle after its analytics
(at most 500 markets and 60 s, every 15 min). It recomputes only markets with
new trades, watches or evidence. A fault is journaled (`RESEARCH_FAULT`) and ends
the cycle, not the controller; an analytics fault does not stop the research.
State: `status.json` → `detail.research`.

Measured on the state of 2026-12-28 (527 markets, 14,756 trades): 6 s in full,
one core, about 110 MiB. A market with 4,000 synthetic trades takes 0.6 s.

## Page and design reference

The page follows `RH-Strategy-Research (1).html` (SHA-256 `26a33db3…ee0b`) in
layout, wording and colour. Its demo data and formulas were not taken over.
Necessary deviations:

- The page lives in the console frame, so the reference's own sidebar and its
  top bar are not repeated.
- More views than the reference has (consensus, patterns, wallets, validation,
  methodology) sit in one row of buttons and open in the side panel.
- A coverage note names how many days of the period were recorded at all.
- The heatmap is coloured by the mean per position, not by the sum: otherwise a
  cell with fewer executed positions looks better.
- The prescribed series colours stay, but A and B are hard to tell apart with
  red-green blindness and the grey is weak. Letters at the line ends and in the
  legend and the dashed momentum line carry the identity as well.
- On a phone the panel fills the screen and tables scroll inside their box.

The filter state, the open panel and the chart's metric are in the URL.

## Known limits

Measuring security in operation, watching markets after a signal, and comparing
exits is described in [research-data-quality.md](research-data-quality.md).

- Security is proven for 37 markets of one trading day. Every market discovered
  since is `UNKNOWN`, so the forward sample on proven security stays empty until
  such readings are approved (`methodology` → `observation_need`).
- A market is watched only briefly (median 7 s between first and last trade), so
  most later prices are unknown.
- PumpSwap positions are counted but not priced.
- The share of failed transactions is an assumption.

## Agents

Assessed in `agents.py`, contract `rh-strategy-research-contract/1`, read only.
None is connected or activated; SENTINEL is unchanged.

Execution, should it ever matter: [copy-trading decision](architecture/copy-trading-decision.md).
