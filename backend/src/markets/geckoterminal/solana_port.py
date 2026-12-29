"""The one way from the Solana Market Intelligence to a network: GeckoTerminal, bounded.

`src.solana` imports no network module. This entry point hands its command line a
port factory; the collector calls it only while the operator's `directory`
activation is in force and counts every request before it is sent. There is no
retry inside a request, so one counted request is one HTTP attempt.

    python -m src.markets.geckoterminal.solana_port serve
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

import httpx

from src.core.config import Settings
from src.markets.geckoterminal.transport import GeckoTerminalTransport

BASE_URL: Final = "https://api.geckoterminal.com/api/v2"
ALLOWED_PATHS: Final = re.compile(
    r"networks/solana/pools(/[1-9A-HJ-NP-Za-km-z]{32,44}/ohlcv/minute)?"
)
MAX_REQUESTS: Final = 4  # of one collector round


class PathRefused(ValueError):
    """Not one of the two documented reads."""


class SolanaPort:
    def __init__(self, transport: GeckoTerminalTransport) -> None:
        self._transport = transport

    async def get(self, path: str, params: dict[str, str | int]) -> object:
        clean = path.strip("/")
        if not ALLOWED_PATHS.fullmatch(clean):
            raise PathRefused("PATH_NOT_ALLOWED")
        return await self._transport.get(clean, params)


def settings() -> Settings:
    """Fixed bounds: nothing of the environment widens them."""
    return Settings.model_construct(
        geckoterminal_base_url=BASE_URL,
        geckoterminal_api_version="20230203",
        geckoterminal_max_requests=MAX_REQUESTS,
        geckoterminal_max_http_attempts=MAX_REQUESTS,
        geckoterminal_max_concurrency=1,
        geckoterminal_connect_timeout_seconds=5,
        geckoterminal_read_timeout_seconds=10,
        geckoterminal_total_timeout_seconds=20,
        geckoterminal_retries=0,
        geckoterminal_retry_delay_seconds=0,
        geckoterminal_max_retry_after_seconds=0,
    )


@asynccontextmanager
async def open_port(
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[SolanaPort]:
    async with GeckoTerminalTransport(settings(), transport=transport) as bounded:
        yield SolanaPort(bounded)


def main() -> None:
    from src.solana.markets import cli

    raise SystemExit(asyncio.run(cli.run(sys.argv[1:], os.environ, port_factory=open_port)))


if __name__ == "__main__":
    main()
