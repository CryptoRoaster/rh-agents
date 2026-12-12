"""Evidence depth: trade flow, holders, creators, rug signals and budgeted collection.

Offline and pure: nothing here opens a connection, reads a key or writes an
operative table. Capture paths that would need a provider call or a schema
migration are prepared and refused until an operator approves them
(`src.solana.evidence.collection`, `src.solana.evidence.schema_v4`).
"""
