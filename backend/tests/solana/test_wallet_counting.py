"""Counting after RH_SOLANA_WALLET_GRAPH_LIVE_02 (offline, F3).

The accepted states (RH_SOLANA_WALLET_GRAPH_PROVIDER_DATE_FIX_01, F): SELECTED,
ATTEMPTED, ANALYZED, PARTIALLY_ANALYZED, STOPPED, PENDING; a request alone is
no analysis, and an empty history read completely is told apart. Summary
version 2 (LIVE02) counted partial histories inside "analysed" (LIVE02 showed
"analysed 5" with none complete) and the cockpit mixed populations (followed
funders in "analysed", eligible creators only in "pending").

Held here, per run (summary version 3) and in the cockpit:

- analysed = history read completely (empty included, also counted apart);
- partially analysed = read in part; disjoint from analysed;
- attempted = a request was made; overlaps both and the stopped ones;
- the cockpit's progress counts eligible creators over all runs; every
  analysed address (followed funders too) is counted apart; pending there is
  "no history read yet", a run's not_reached is its own.
"""

from typing import Any
from uuid import uuid4

from sqlalchemy import select

from src.solana.wallets.analysis import RunReport, WalletResult
from src.solana.wallets.simulated import register_synthetic_creators, synthetic_key
from src.solana.wallets.sql import analysis_checkpoints
from src.solana.wallets.views import WalletViews
from tests.solana.test_provider_budget import Clock
from tests.solana.test_wallet_tx_versions import _run


def _report(planned: int, results: list[WalletResult], not_reached: int) -> RunReport:
    return RunReport(
        run_id=uuid4(),
        profile="LEAN_PILOT",
        approval_id="FIXTURE",
        planned=[f"p{i}" for i in range(planned)],
        results=results,
        not_reached=[f"n{i}" for i in range(not_reached)],
    )


def _wallet(name: str, hop: int = 0, **values: Any) -> WalletResult:
    return WalletResult(address=name, hop=hop, **values)


def test_live01_one_attempt_no_analysis():
    report = _report(
        25,
        [
            _wallet(
                "a", coverage="ANALYSIS_PENDING", requests=1, interrupted="PROVIDER_DATE_MISSING"
            )
        ],
        24,
    )
    summary = report.summary()
    assert summary["summary_version"] == 3
    picked = {k: summary[k] for k in ("attempted", "analysed", "partially_analysed", "stopped")}
    assert picked == {"attempted": 1, "analysed": 0, "partially_analysed": 0, "stopped": 1}
    assert summary["not_reached"] == 24 and summary["primaries"]["attempted"] == 1


def test_live02_partial_histories_are_not_analysed_and_funders_are_apart():
    primaries = [
        _wallet("2Q8f", coverage="HISTORY_PARTIAL", requests=12, read_now=True),
        _wallet("2U3D", coverage="HISTORY_PARTIAL", requests=11, read_now=True),
        _wallet(
            "2jzG",
            coverage="HISTORY_PARTIAL",
            requests=3,
            read_now=True,
            error="ProviderUnavailable",
        ),
        _wallet(
            "3mj7",
            coverage="HISTORY_PARTIAL",
            requests=6,
            read_now=True,
            error="ProviderUnavailable",
        ),
    ]
    funder = _wallet(
        "2FM6",
        hop=1,
        coverage="HISTORY_PARTIAL",
        requests=5,
        read_now=True,
        interrupted="PROVIDER_RATE_LIMITED",
    )
    summary = _report(25, [*primaries, funder], 21).summary()
    assert (summary["attempted"], summary["analysed"], summary["partially_analysed"]) == (5, 0, 5)
    assert (summary["stopped"], summary["failed"], summary["not_reached"]) == (1, 2, 21)
    assert summary["primaries"] == {
        "planned": 25,
        "attempted": 4,
        "analysed": 0,
        "analysed_empty_history": 0,
        "partially_analysed": 4,
        "stopped": 0,
        "failed": 2,
    }
    assert summary["funders"]["attempted"] == 1 and summary["funders"]["stopped"] == 1


def test_complete_and_empty_histories_are_analysed_and_told_apart():
    summary = _report(
        3,
        [
            _wallet(
                "full", coverage="HISTORY_COMPLETE", requests=4, read_now=True, signatures_seen=9
            ),
            _wallet("empty", coverage="HISTORY_COMPLETE", requests=1, read_now=True),
            _wallet("cut", coverage="HISTORY_TRUNCATED", requests=1, read_now=True),
        ],
        0,
    ).summary()
    assert (summary["analysed"], summary["analysed_empty_history"]) == (2, 1)
    assert summary["partially_analysed"] == 1  # truncated: read in part


def test_coverage_from_an_earlier_run_is_not_this_run_s_analysis():
    summary = _report(
        1,
        [
            _wallet(
                "old",
                coverage="HISTORY_COMPLETE",
                requests=1,
                read_now=False,
                interrupted="TIME_LIMIT",
            )
        ],
        0,
    ).summary()
    assert (summary["attempted"], summary["analysed"], summary["stopped"]) == (1, 0, 1)


async def test_the_cockpit_counts_creators_and_addresses_apart(wallet_sessions, ledger_db):
    """A real-shaped memory: one creator read in part (one transaction set
    aside), its funder followed and read completely. The creator is partially
    analysed, not analysed; the funder is counted among the addresses only."""
    from src.solana.wallets.simulated import SimulatedScenario

    creator = synthetic_key("count:creator")
    other = synthetic_key("count:other-creator")
    funder = synthetic_key("count:funder")  # one of the two senders
    await register_synthetic_creators(wallet_sessions, [creator, other], now=Clock()())
    scenario = SimulatedScenario()
    scenario.add_transfer("count:a", funder, creator, 2_000_000_000, slot=100, target_empty=True)
    scenario.add_transfer(
        "count:b", synthetic_key("count:x"), creator, 1, slot=200, target_empty=False
    )
    report, _, _ = await _run(wallet_sessions, ledger_db, scenario, creator, faults=1)
    assert report.summary()["funders"]["attempted"] == 1
    async with wallet_sessions.begin() as session:  # as a real run leaves it
        await session.execute(analysis_checkpoints.update().values(is_fixture=False))
        hops = dict(
            (
                await session.execute(
                    select(analysis_checkpoints.c.address, analysis_checkpoints.c.hop)
                )
            ).all()
        )
    # The creator, and the one funder its readable transaction names (hop 1).
    assert hops[creator] == 0 and sorted(hops.values()) == [0, 1]
    view = await WalletViews(wallet_sessions).analysis_summary()
    progress, addresses = view["progress"], view["addresses"]
    assert progress["scope"] == "ELIGIBLE_CREATORS" and progress["eligible"] == 2
    assert (progress["attempted"], progress["analysed"], progress["partially_analysed"]) == (
        1,
        0,
        1,
    )
    assert progress["pending"] == 1  # the other creator: no history read yet
    assert addresses["scope"] == "EVERY_ANALYSED_ADDRESS"
    assert (addresses["attempted"], addresses["analysed"], addresses["partially_analysed"]) == (
        2,
        1,
        1,
    )
    assert addresses["funders_followed"] == 1
    assert (view["analysed"], view["partially_analysed"]) == (1, 1)
    assert (view["analysed_eligible"], view["partially_analysed_eligible"]) == (0, 1)
    assert view["not_analysed"] == 1
