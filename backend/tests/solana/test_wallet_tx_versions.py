"""Transaction versions after RH_SOLANA_WALLET_GRAPH_LIVE_02 (offline, F2).

LIVE02 got two HTTP 200 answers to `getTransaction` carrying JSON-RPC error
-32015, the code Solana nodes give a transaction newer than the request's
`maxSupportedTransactionVersion` (the pilot declares 0; that version 1
transactions, SIMD-0385, are on mainnet since 2026-09-15 is NOT_VERIFIED, one
secondary source). LIVE02 did not keep the answers' error text, so which
version those two were is not known. Each stopped its
wallet as a provider failure ("ProviderUnavailable").

Held here: the reader declares version 0 only and never asks again with
another one; -32015 is typed `UNSUPPORTED_TRANSACTION_VERSION`, sets that one
transaction aside as a coverage gap (the history stays partial, no edge rests
on it) and the wallet goes on within the same limits; the decoder refuses any
version it does not read. All answers are SYNTHETIC (`wallets.simulated`).
"""

from typing import Any

import pytest
from sqlalchemy import select

from src.solana.live.net import HttpxPort
from src.solana.wallets.analysis import (
    UNSUPPORTED_TRANSACTION_VERSION,
    BudgetedPort,
    ProviderUnavailable,
    UnsupportedTransactionVersion,
    WalletAnalyzer,
)
from src.solana.wallets.decoder import DecodeError
from src.solana.wallets.helius import GuardedTransport, HeliusEndpoint, HeliusProviderPort
from src.solana.wallets.history import LEAN_PILOT
from src.solana.wallets.live import bind_window
from src.solana.wallets.simulated import (
    SimulatedHelius,
    SimulatedScenario,
    register_synthetic_creators,
    synthetic_key,
)
from src.solana.wallets.sql import (
    analysis_checkpoints,
    edges,
    provider_calls,
    transport_diagnostics,
    wallet_signatures,
)
from tests.solana.test_provider_budget import Clock
from tests.solana.test_wallet_funding import (
    SYSTEM_PROGRAM,
    _decode,
    funding,
    key,
    system_transfer,
    tx,
)
from tests.solana.test_wallet_rate_limit import (
    APPROVAL,
    DUMMY_KEY,
    VirtualTime,
    _ledger,
    _reservations,
    _rig,
)
from tests.solana.test_wallet_transport import SOURCE, _mock

# --- the parameter sent, and the decoder ----------------------------------------------------


async def test_the_reader_declares_version_0_and_nothing_else(ledger_db):
    rig = await _rig(ledger_db)
    signature = rig.sim.scenario.add_transfer(
        "v:decl", synthetic_key("v:f"), rig.creator, 5, slot=10, target_empty=True
    )
    await rig.budgeted.transaction(signature, rig.creator, commitment="finalized")
    [(method, params)] = rig.sim.requests
    assert method == "getTransaction"
    assert params[1] == {
        "encoding": "json",
        "commitment": "finalized",
        "maxSupportedTransactionVersion": 0,
    }


def test_legacy_and_version_0_are_read_alike():
    funder, creator = key("ver-funder"), key("ver-creator")
    legacy = _decode(funding("ver-legacy", funder, creator, 7))
    zero = _decode(funding("ver-zero", funder, creator, 7, version=0))
    assert (legacy.version, zero.version) == ("legacy", "0")
    assert [(t.source, t.target, t.amount_raw) for t in legacy.transfers] == [
        (t.source, t.target, t.amount_raw) for t in zero.transfers
    ]


@pytest.mark.parametrize("version", [1, 2, 127, 0.0, "0", "1", None, True, False, [0], {"v": 0}])
def test_any_other_version_is_refused(version):
    funder, creator = key("ver-bad-funder"), key("ver-bad-creator")
    with pytest.raises(DecodeError, match="unsupported transaction version"):
        _decode(funding(f"ver-{version!r}", funder, creator, 1, version=version))


def test_a_malformed_versioned_answer_is_refused_not_guessed():
    payer = key("ver-malformed")
    raw = tx(
        "ver-malformed",
        [payer, SYSTEM_PROGRAM],
        [{"programIdIndex": 1, "accounts": [0, 5], "data": system_transfer(1)}],
        version=0,
    )
    with pytest.raises(DecodeError):
        _decode(raw)  # an account index outside the static and loaded keys
    del raw["transaction"]["message"]
    with pytest.raises(DecodeError):
        _decode(raw)


# --- -32015 through the port, typed ----------------------------------------------------------


async def test_32015_is_an_unsupported_version_not_a_provider_outage(ledger_db):
    rig = await _rig(ledger_db, provider_limit=None)
    rig.sim.queue_fault("getTransaction", "unsupported_version")
    signature = rig.sim.scenario.add_transfer(
        "v:new", synthetic_key("v:f2"), rig.creator, 5, slot=11, target_empty=True
    )
    with pytest.raises(UnsupportedTransactionVersion, match=UNSUPPORTED_TRANSACTION_VERSION):
        await rig.budgeted.transaction(signature, rig.creator, commitment="finalized")
    assert len(rig.sim.requests) == 1  # never asked again, with no other version
    assert rig.sim.requests[0][1][1]["maxSupportedTransactionVersion"] == 0
    [call] = rig.budgeted.calls
    assert call.outcome == UNSUPPORTED_TRANSACTION_VERSION
    assert call.transport is not None
    assert (call.transport["http_status"], call.transport["category"]) == (
        200,
        UNSUPPORTED_TRANSACTION_VERSION,
    )
    # Sent and answered: its credits stay counted (settled, not released).
    assert await _reservations(rig.budget) == [("SETTLED", True, UNSUPPORTED_TRANSACTION_VERSION)]


async def test_other_provider_errors_still_say_which_one(ledger_db):
    rig = await _rig(ledger_db, provider_limit=None)
    rig.sim.queue_fault("getTransaction", "malformed")
    signature = rig.sim.scenario.add_transfer(
        "v:other", synthetic_key("v:f3"), rig.creator, 5, slot=12, target_empty=True
    )
    with pytest.raises(ProviderUnavailable) as raised:
        await rig.budgeted.transaction(signature, rig.creator, commitment="finalized")
    assert not isinstance(raised.value, UnsupportedTransactionVersion)
    assert str(raised.value) == "getTransaction failed: SENT_ANSWER_REFUSED"


# --- in the analysis: one gap, the wallet goes on ---------------------------------------------


async def _run(
    wallet_sessions: Any,
    ledger_db: Any,
    scenario: SimulatedScenario,
    creator: str,
    *,
    faults: int,
    approval_id: str = APPROVAL,
) -> tuple[Any, SimulatedHelius, Any]:
    clock = Clock()
    time_ = VirtualTime(clock)
    sim = SimulatedHelius(scenario, clock=clock, monotonic=time_.monotonic)
    for _ in range(faults):
        sim.queue_fault("getTransaction", "unsupported_version")
    http = HttpxPort(transport=_mock(sim))  # the real httpx reading path
    endpoint = HeliusEndpoint(DUMMY_KEY)
    transport = GuardedTransport(http, endpoint, clock=clock, monotonic=time_.monotonic)
    port = HeliusProviderPort(
        transport,
        endpoint,
        max_requests=450,
        duration_seconds=1800,
        sleep=time_.sleep,
        monotonic=time_.monotonic,
    )
    budget = await _ledger(ledger_db, clock, claim=False, approval_id=approval_id)
    budgeted = BudgetedPort(port, budget, approval_id=approval_id, clock=clock)
    bind_window(port, budgeted)
    analyzer = WalletAnalyzer(
        wallet_sessions,
        budgeted,
        profile=LEAN_PILOT,
        source=SOURCE,
        ledger_id=budget.ledger_id,
        clock=clock,
        monotonic=time_.monotonic,
    )
    try:
        report = await analyzer.run([creator])
    finally:
        await http.aclose()
    return report, sim, budget


async def test_an_unsupported_transaction_is_a_gap_and_the_wallet_goes_on(
    wallet_sessions, ledger_db
):
    creator = synthetic_key("v:analysis-creator")
    funder, other, buyer = (synthetic_key(f"v:{name}") for name in ("funder", "other", "buyer"))
    await register_synthetic_creators(wallet_sessions, [creator], now=Clock()())
    scenario = SimulatedScenario()
    first = scenario.add_transfer(
        "v:a", funder, creator, 2_000_000_000, slot=100, target_empty=True
    )
    scenario.add_transfer("v:b", other, creator, 300_000_000, slot=200, target_empty=False)
    scenario.add_transfer("v:c", creator, buyer, 100_000_000, slot=300, target_empty=False)
    report, sim, _ = await _run(wallet_sessions, ledger_db, scenario, creator, faults=1)
    summary = report.summary()
    asked = [params[0] for method, params in sim.requests if method == "getTransaction"]
    set_aside = asked[0]  # the first transaction read was answered -32015
    assert len(asked) == 3 and report.stop_reason is None
    assert (summary["failed"], summary["stopped"]) == (0, 0)
    assert summary["transactions_unsupported_version"] == 1
    primary, funders = summary["primaries"], summary["funders"]
    assert (primary["analysed"], primary["partially_analysed"]) == (0, 1)
    assert funders["attempted"] == 1  # its funder was followed as usual
    async with wallet_sessions() as session:
        [checkpoint] = (
            await session.execute(
                select(analysis_checkpoints).where(analysis_checkpoints.c.address == creator)
            )
        ).all()
        rows = {
            row.signature: row
            for row in (await session.execute(select(wallet_signatures))).all()
            if row.address == creator
        }
        edge_signatures = {row.signature for row in (await session.execute(select(edges))).all()}
        calls = (await session.execute(select(provider_calls.c.outcome))).scalars().all()
        categories = (
            (await session.execute(select(transport_diagnostics.c.category))).scalars().all()
        )
    # A gap, not an outage: the history is partial, never complete.
    assert checkpoint.coverage == "HISTORY_PARTIAL" and checkpoint.error is None
    assert rows[set_aside].decode_error == UNSUPPORTED_TRANSACTION_VERSION
    assert rows[set_aside].processed_at is not None  # set aside: not asked again
    assert set_aside not in edge_signatures  # no edge rests on it
    assert len(edge_signatures) >= 2  # the other two were read and gave edges
    assert sorted(calls).count(UNSUPPORTED_TRANSACTION_VERSION) == 1
    assert categories.count(UNSUPPORTED_TRANSACTION_VERSION) == 1
    assert first in rows


async def test_a_set_aside_transaction_is_not_asked_again_in_a_later_run(
    wallet_sessions, ledger_db
):
    creator = synthetic_key("v:again-creator")
    await register_synthetic_creators(wallet_sessions, [creator], now=Clock()())
    scenario = SimulatedScenario()
    scenario.add_transfer(
        "v:again", synthetic_key("v:again-f"), creator, 5, slot=50, target_empty=True
    )
    _, first_sim, _ = await _run(wallet_sessions, ledger_db, scenario, creator, faults=1)
    [set_aside] = [p[0] for m, p in first_sim.requests if m == "getTransaction"]
    _, second_sim, _ = await _run(
        wallet_sessions,
        ledger_db,
        scenario,
        creator,
        faults=0,
        approval_id="FIXTURE_RATE_LIMIT_SECOND",
    )
    asked_again = [p[0] for m, p in second_sim.requests if m == "getTransaction"]
    assert set_aside not in asked_again
