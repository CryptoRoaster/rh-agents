"""Command line of the wallet strategy research (local; never a provider or an order).

    python -m src.solana.wallets.researchctl <command>   (status, run, freeze, enable,
                                                        disable, import-evidence,
                                                        audit-follower, rules)

Thin on purpose, like `enrichctl`: everything lives in `research.cli`, imported
once, so `python -m` does not load a second copy of the classes it raises.
"""

if __name__ == "__main__":
    from src.solana.wallets.research import cli

    cli.main()
