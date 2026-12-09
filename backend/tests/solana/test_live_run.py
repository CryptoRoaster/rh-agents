"""The command line refuses a live run without approval, before any connection."""

import sys

import pytest

from src.solana.live.run import APPROVED_ORDER, main, provider_host

DB = {
    "SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@/solana_never_reached?host=/nonexistent"
}
URLS = {
    "SOLANA_RPC_HTTP_URL": "https://rpc.example.invalid/?api-key=secret",
    "SOLANA_RPC_WS_URL": "wss://rpc.example.invalid/?api-key=secret",
}


@pytest.mark.parametrize(
    ("environ", "argv", "message"),
    [
        (DB | URLS, ["live"], "not approved"),
        (DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": "yes"}, ["live"], "not approved"),
        (
            DB
            | {
                "SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER,
                "SOLANA_RPC_HTTP_URL": "http://x",
            },
            ["live"],
            "https",
        ),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER},
            ["live", "--duration", "3600"],
            "at most 1800",
        ),
        ({"SOLANA_RPC_HTTP_URL": "x"}, ["status"], "not set"),
        (
            {"SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@h/rh_agents"},
            ["migrate"],
            "solana",
        ),
    ],
)
def test_refusals_happen_before_any_connection(environ, argv, message, capsys):
    sys.modules.pop("src.solana.live.net", None)
    assert main(argv, environ) == 2
    assert message in capsys.readouterr().err
    assert "src.solana.live.net" not in sys.modules  # the network module was never loaded


def test_provider_urls_are_reduced_to_scheme_and_host():
    assert provider_host(URLS["SOLANA_RPC_WS_URL"]) == "wss://rpc.example.invalid"
