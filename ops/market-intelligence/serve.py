"""The one place where the evaluation meets a network port (RH-MARKET-INTELLIGENCE-SCREENER-01).

Nothing outside `src.solana` imports it and `src.solana` imports no network module,
so the two are joined here, outside the package. The collector uses the port only
while the operator's `directory` activation is in force, and counts every request
before it is sent.

    python ops/market-intelligence/serve.py serve [--stop-file PATH]
"""

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from src.markets.geckoterminal.solana_port import open_port  # noqa: E402
from src.solana.markets import cli  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(asyncio.run(cli.run(sys.argv[1:], os.environ, port_factory=open_port)))
