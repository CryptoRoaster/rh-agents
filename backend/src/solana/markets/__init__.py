"""Market Intelligence: which existing Solana markets are worth observing.

A layer beside the wallet memory, never inside it: it reads the `wi_` tables,
writes only its own schema (`solana_market_intel`), calls no provider unless an
operator activated a source, and has no path to an order, a key or a signature.
"""
