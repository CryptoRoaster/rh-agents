"""Wallet strategy research (RH-WALLET-STRATEGY-RESEARCH-01): local, read-only on markets.

Hypothetical signals of three strategies (wallet replication, wallet consensus,
market patterns) and their baselines are priced on recorded, proven market
states. Nothing here can trade: no order, no TradeIntent, no signature, no
provider call. `trade_release` stays NOT_GRANTED.
"""
