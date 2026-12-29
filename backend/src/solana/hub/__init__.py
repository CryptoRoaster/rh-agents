"""The Intelligence Hub: one read-only view over the intelligence of this system.

It owns no table, starts no run and asks no provider. Every figure is read from
what Market, Wallet, Strategy and Signal Intelligence stored, each part on its own:
a source that is away is named and never takes another one with it.
"""
