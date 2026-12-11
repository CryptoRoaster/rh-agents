"""Offline agent replay: the ten roles, on recorded evidence, with no way to act.

The package reads one file (the Solana point-in-time evidence export, see
`src/solana/intelligence/export.py`), runs the agents' deterministic offline
capabilities and the real workflow evaluator, FUSE synthesis, COMMANDER
coordination and SENTINEL admission on it, and writes a hash-chained decision
protocol (LEDGER). It opens no database, no socket and no provider, and it
imports no executor, runner, paper fill or reasoning provider
(tests/offline/test_boundary.py).
"""
