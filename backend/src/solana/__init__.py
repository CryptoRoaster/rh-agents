"""Solana launch discovery, Stage 01: observation only.

This package discovers new Solana token launches from program events,
records them with their evidence, ranks them for observation with a
five-dimension score and measures how well discovery works.

It is deliberately separate from the trading pipeline. Nothing here imports
the risk engine, the executor, the ledger, the runner or the orchestration
layer, and nothing there imports this package: a Solana discovery can never
become a trade request by itself. A score is an observation priority, never a
BUY signal and never an input to SENTINEL.

No module here opens a network connection. Payloads enter as already-fetched
JSON-RPC answers (`getTransaction`, `logsNotification`), so every behaviour is
reproducible offline. A live transport is a later, separately approved stage.
"""
