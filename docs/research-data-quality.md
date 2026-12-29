# Research data quality (schema v12)

What was added on top of the wallet operation and the strategy research
(RH-RESEARCH-DATA-QUALITY-01): security measured before an entry, markets watched
after a signal, exits compared on the same entries, PumpSwap pool states, an
independent monitor, and the costs of all of it. Records and arithmetic only: no
order, no signature, no trade release. The frozen research protocol
`wi-research-1` and its samples are untouched.

## Everything that costs credits is off

| Part | Default | Hard cap per UTC day | Switched on by |
| --- | --- | --- | --- |
| Security measurements | off | 100 reserved credits | `observectl enable security …` |
| Observation and PumpSwap pools | off | 400 reserved credits | `observectl enable observation …` |
| Calibrated reservation | off (`analyticsctl cost-enable`) | same day limits | own approval, after a dashboard reading that supports it |
| Messages to an outside recipient | off | – | `alert.json` with the approval |

With both switches off the controller makes the same requests as before. An
activation names the operator and the digest of the policy
(`observectl policy`); a changed policy needs a new one. Caps are checked in the
code, in the day's approval and in the provider ledger (consumer `MONITORING`).

Each activation opens a new **epoch**. Figures before and after are shown side by
side and never pooled: a better recording is a different sample. A market that is
recorded better later does not become evidence for an earlier signal.

## Why observation was short

Two durations that are easy to confuse:

- the **subscription** of a market lasted 120 s in the median (at most 995 s);
- the span from the **first to the last trade** in it was 7–9 s.

Most watched launches simply stop trading. Of the ended watches 101 of 144 ended
because the market was quiet, 35 with the connection, 6 by the message cap per
market. The same signals show it from the other side: of 206 copy signals 116 had
proven security, 57 a proven entry after 30 s, 27 a proven exit 60 s later, and
none a gapless course of ten minutes.

`observe/` therefore adds an account subscription (`accountSubscribe`) for
markets with trades being recorded and at least the entry floor of SOL in them.
It carries every state of the curve in about 1/37 of the log stream's data, up to
an hour after the last trade. It proves price, liquidity and silence. It does
**not** say who traded, so exits that follow a wallet still need the log watch.

A market is followed for at most three hours and 1 MB per UTC day, across
connections. An interval starts with its first known state and ends before any
state that could not be read or stored.

Selection never looks at whether a price rose: newest launches, followed markets
and a seeded comparison draw. Watches that end are kept with their reason.

## Security evidence

One stored reading per market and time: `getMultipleAccounts` (mint, curve, fee
configuration) and `getTokenLargestAccounts`, judged by the existing rules, which
were not loosened. States: `SECURITY_VERIFIED`, `REJECTED`, `INCOMPLETE`, `STALE`,
`UNKNOWN`. A reading counts for an entry only if it was **available** before it,
and only as long as it is valid. Vaults, programs and token accounts are told
apart from owners; what could not be read is listed as missing, never assumed.

## PumpSwap pools

`observe/pools.py` derives a coin's pool, both vaults and the fee configuration
from the official IDL and reads the pool with its vaults in one slot. States:
`POOL_STATE_VERIFIED`, `PARTIAL`, `STALE`, `UNKNOWN`, `POOL_LAYOUT_UNSUPPORTED`.
Checked against recorded swaps: 45 of 45 sells exact, 18 of 18 buys after
rounding up; addresses and fee configuration 63 of 63. The price must use the
pool's effective reserves: with raw vault balances none of 63 matched.

A pool whose answer cannot be used (`NOT_READABLE:<code>`) is tried again on its own
schedule; it holds back neither the security readings nor the screens. The monitor
reports it after three attempts (`POOLS_UNREAD`).

## Exits

`exits/` prices 27 fixed rules (time, profit, loss, trailing, staged, wallet,
market, security) on the same entries, for delays of 5, 15, 30, 60 and 120 s. The
rules are frozen as their own protocol (`wi-exit-1:<digest>`) with one primary
question per strategy written down before its forward sample starts.

- **Identical cases** (the default) are entries whose course is proven for 300 s,
  so every rule has an answer. Otherwise rules that wait look better, because the
  exits they miss are exactly the ones nobody saw.
- Rules that need to know who sold (`needs_traders`) are compared separately when
  only account states cover the time.
- A missing exit is missing, not zero; `worst_case_net` shows the result if every
  one of them were a total loss.
- The best and worst moment of a case (MFE, MAE) are hindsight. No rule uses them.

The states of a signal: `SIGNAL_DETECTED`, `SECURITY_PENDING`,
`SECURITY_VERIFIED`, `ENTRY_OBSERVABLE`, `ENTRY_UNAVAILABLE`, `POSITION_OBSERVED`,
`EXIT_OBSERVABLE`, `EXIT_UNAVAILABLE`, `MARKET_MIGRATED`, `MARKET_INACTIVE`,
`DATA_GAP`, `RESEARCH_COMPLETE`, each with the cause of its gap.

## Independent monitor

A launchd agent of its own (`com.rh-agents.wallet-monitor`) looks every minute at
the controller's files, its process and both databases, read only. It notices a
controller that is gone, which the controller cannot report itself.

```sh
ops/wallet-enrichment/monitor.sh install RUNTIME SERIES ENV_FILE --confirm-install
ops/wallet-enrichment/monitor.sh status SERIES
python -m src.solana.wallets.monitor.run preview   # the German texts, nothing is sent
```

A fault is announced after two passes in a row (a degraded part after 30
minutes), repeated after 30 minutes, 2 h, 6 h and then daily, and closed by
exactly one all-clear after three healthy passes. Planned work is announced with
`MAINTENANCE` (an ISO time, at most two hours ahead).

Without an approval texts only go to `outbox.jsonl`. An approval is a private file
`alert.json` in the monitor's state directory:

```json
{"enabled": true, "approved_by": "NAME", "approved_at": "ISO TIME",
 "recipient": "WHO", "transport": "command", "command": ["/absolute/path", "arg"]}
```

The command gets the text on its standard input and none of the database
settings. `daily_report` is a second switch in it, off by default. An optional `heartbeat_command`
gets one line every five minutes, so a second host can report that this one is
gone: a monitor on the same machine cannot.

## Operation

```sh
observectl policy | status
observectl exits-rules | exits-freeze --operator NAME | exits-run
observectl enable security --operator NAME --confirm-policy DIGEST
observectl readings            # proven cost between two dashboard readings
```

After `exits-freeze` the controller computes the exits after each research cycle,
bounded in time; an error there is journaled and stops nothing else.
A market that cannot be computed or stored fails alone: it keeps its stored outcomes,
is tried again after six hours and counts as failed. A run that breaks off is reported
by the monitor (`RUN_FAILED`), also for the analytics and the strategy research.

## After a reboot

Three launchd agents start at login: the database (55438), the controller and the
monitor. The first real reboot (2026-12-28 13:35 CET) stopped the capture until it
was repaired by hand, for two reasons, both fixed in the templates:

- launchd passes no locale, and postgres on macOS then ends with `postmaster
  became multithreaded during startup`. The agent now sets `LC_ALL`.
- The agents were faster than the volume the checkout is on. They now wait for
  their script (at most 10 minutes) and name no `WorkingDirectory` there.

The dashboard's processes (55433, 8100, 8103, 8120, 3000, 3003) have no agent and
are started by hand; no data is lost while they are down.

## Migration and rollback

v12 only adds tables (`wi_market_states`, `wi_state_watches`, `wi_market_screens`,
`wi_market_pools`, `wi_exit_outcomes`, `wi_exit_mints`). A process of the previous
version that is already running goes on working, but it **cannot start again** on
v12: its start wants exactly its own schema version. So migrate while the
controller is stopped, right before the new version starts.

Back to the previous version:

1. `observectl disable security …` and `observectl disable observation …` (it does
   not know their day approvals and would refuse to start beside an open one)
2. stop the controller, back up
3. `delete from solana_wallet_intel.wi_schema_version where version = 12;`
4. `bind-code` and start with the previous version

The six tables stay where they are, unused. A later `cli migrate` finds them and
only sets the version again. All of this was rehearsed on a restored copy.

## Page

Strategy Research → *Exit-Vergleich*, *Datenqualität*, *Kosten*, *Systemstatus*;
Wallet Intelligence shows the system status and a short form of the data quality.
All of it reads stored records.
