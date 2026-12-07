"""The command line refuses a live run without approval, before any connection."""

import sys

import pytest

from src.solana.live.run import (
    APPROVED_ORDER,
    CONSUMED_APPROVALS,
    DISCOVERY_APPROVED_ORDER,
    Refused,
    approve_discovery,
    check_discovery_duration,
    main,
    provider_host,
)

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
        # Approval 01 is consumed (LIVE01): no run starts under it again, on
        # any database, whatever its URLs or duration.
        (DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER}, ["live"], "consumed"),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER},
            ["live", "--duration", "60"],
            "consumed",
        ),
        # discovery-live: approval 02 is consumed (LIVE02) and no other is open.
        (DB | URLS, ["discovery-live"], "not approved"),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": APPROVED_ORDER},
            ["discovery-live"],
            "consumed",
        ),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": "RH_SOLANA_LIVE_OBSERVATION_03"},
            ["discovery-live"],
            "not approved",
        ),
        # Consumed whatever else the call carries: a fresh database, a shorter
        # run or other URLs never reopen its budget.
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": DISCOVERY_APPROVED_ORDER},
            ["discovery-live"],
            "consumed",
        ),
        (
            DB | URLS | {"SOLANA_LIVE_OBSERVATION_APPROVAL": DISCOVERY_APPROVED_ORDER},
            ["discovery-live", "--duration", "60"],
            "consumed",
        ),
        (
            DB
            | {
                "SOLANA_LIVE_OBSERVATION_APPROVAL": DISCOVERY_APPROVED_ORDER,
                "SOLANA_RPC_HTTP_URL": "http://x",
            },
            ["discovery-live"],
            "consumed",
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


def test_a_future_discovery_approval_still_needs_https_and_the_duration_cap():
    # The guards a new, separately approved order would pass through.
    future = frozenset({"RH_SOLANA_FUTURE_ORDER"})
    environ = {"SOLANA_LIVE_OBSERVATION_APPROVAL": "RH_SOLANA_FUTURE_ORDER"}
    with pytest.raises(Refused, match="https"):
        approve_discovery(environ | {"SOLANA_RPC_HTTP_URL": "http://x"}, future)
    assert approve_discovery(environ | URLS, future) == URLS["SOLANA_RPC_HTTP_URL"]
    for duration in (0, -1, 3601):
        with pytest.raises(Refused, match="at most 3600"):
            check_discovery_duration(duration)
    check_discovery_duration(3600)


def test_both_live_approvals_are_consumed_and_never_accepted_again():
    assert {APPROVED_ORDER, DISCOVERY_APPROVED_ORDER} <= CONSUMED_APPROVALS
    for key in (APPROVED_ORDER, DISCOVERY_APPROVED_ORDER):
        with pytest.raises(Refused, match="consumed"):
            approve_discovery({"SOLANA_LIVE_OBSERVATION_APPROVAL": key} | URLS, frozenset({key}))
