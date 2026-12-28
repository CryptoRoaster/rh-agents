"""Command line of the observation and the exits: thin, everything is in `observe.cli`."""

if __name__ == "__main__":
    from src.solana.wallets.observe import cli

    cli.main()
