"""Command line of the wallet intelligence analytics (local; never a provider).

    python -m src.solana.wallets.analyticsctl <command>   (status, run, enable, disable,
                                                         cost-model, contract, benchmark)

Thin on purpose, like `enrichctl`: everything lives in `analytics.cli`, imported
once, so `python -m` does not load a second copy of the classes it raises.
"""

if __name__ == "__main__":
    from src.solana.wallets.analytics import cli

    cli.main()
