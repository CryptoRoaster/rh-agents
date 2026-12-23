"""Command line of the continuous trade history enrichment.

    python -m src.solana.wallets.enrichctl <command>   (preview, prepare, plan, budget,
                                                     issue, revoke, start, stop, status)

Thin on purpose: `python -m` runs this file as `__main__`, a second copy of
whatever it defines. Everything lives in `enrichseries`, imported once, so the
controller catches exactly the classes its parts raise (the lesson of
SERIES_03's ClockUnavailable, RH-PAPER-OPERATION-RECOVERY-01).
"""

if __name__ == "__main__":
    from src.solana.wallets import enrichseries

    enrichseries.main()
