"""Holders, creators and funding, rug-v2, the budget planner and the disabled collection.

SYNTHETIC inputs only: every address, read and edge is made up for one rule.
"""

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.solana.evidence import collection, creators, holders, planner, rugdepth
from src.solana.evidence.creators import Edge, ExpansionLimits, expand
from src.solana.live.costs import HELIUS_DAILY_CREDITS

T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


# -- holders ------------------------------------------------------------------------------


def read(seconds: float, top10: str, *, creator: bool | None = False) -> holders.HolderRead:
    return holders.from_facts(
        {
            "top10_share_excl_curve": top10,
            "top1_share_excl_curve": "0.05",
            "curve_held_share": "0.80",
            "creator_among_top": creator,
            "owners_unknown": 0,
            "accounts_seen": 20,
            "scope": "largest token accounts only (<= 20)",
            "slot": int(seconds),
        },
        known_at=at(seconds),
        source_ref=f"HOLDER_READ:synthetic:{seconds}",
    )


def test_concentration_at_detection_and_its_change():
    reads = [read(20, "0.20"), read(180, "0.34", creator=True)]
    result = holders.series(reads, detected_at=at(0), at=at(200))
    assert result["at_detection"]["top10_share"] == "0.20"
    assert result["top10_change"] == "0.14" and result["top10_direction"] == "RISING"
    assert result["creator_among_top"] == "ENTERED_TOP"
    assert "LARGEST_ACCOUNTS_ONLY" in result["gaps"]


def test_a_late_first_read_is_never_presented_as_the_state_at_detection():
    result = holders.series([read(300, "0.20")], detected_at=at(0), at=at(400))
    assert result["at_detection"] is None
    assert {"FIRST_READ_LATE", "SINGLE_READ"} <= set(result["gaps"])
    assert result["top10_direction"] == "UNKNOWN"


def test_reads_after_the_instant_are_not_seen():
    reads = [read(20, "0.20"), read(500, "0.90")]
    result = holders.series(reads, detected_at=at(0), at=at(100))
    assert result["reads"] == 1 and result["latest_top10_share"] == "0.20"
    empty = holders.series(reads, detected_at=at(0), at=at(10))
    assert empty["gaps"] == ["NO_HOLDER_READ_KNOWN"]


def test_the_early_schedule_is_a_proposal_of_due_times():
    assert holders.schedule(at(0))[0] == at(holders.EARLY_SCHEDULE[0])
    assert list(holders.EARLY_SCHEDULE) == sorted(holders.EARLY_SCHEDULE)


# -- creators and funding -------------------------------------------------------------------


def edge(source: str, target: str, known: float, *, relation: str = "SOL_TRANSFER", **kw) -> Edge:
    return Edge(source, target, relation, at(known - 30), at(known), **kw)


def graph(edges: list[Edge]):
    incoming: dict[str, list[Edge]] = {}
    outgoing: dict[str, list[Edge]] = {}
    for item in edges:
        incoming.setdefault(item.target, []).append(item)
        outgoing.setdefault(item.source, []).append(item)
    return incoming, outgoing


def test_direct_and_indirect_funders_are_evidenced_and_shared_funders_are_hypotheses():
    incoming, outgoing = graph(
        [
            edge("FunderF", "CreatorA", 10),
            edge("RootR", "FunderF", 5),
            edge("FunderF", "CreatorB", 8),
        ]
    )
    result = expand(
        "CreatorA",
        incoming,
        outgoing,
        at=at(100),
        coverage={"CreatorA": "HISTORY_PARTIAL"},
        known_creators={"CreatorA", "CreatorB"},
    ).report()
    assert [(link["funder"], link["status"]) for link in result["direct"]] == [
        ("FunderF", "EVIDENCED")
    ]
    assert [(link["funder"], link["depth"]) for link in result["indirect"]] == [("RootR", 2)]
    assert result["hypotheses"][0]["status"] == "HYPOTHESIS"
    assert result["hypotheses"][0]["other_creators"] == ["CreatorB"]
    assert result["coverage"] == "PARTIAL" and result["complete_history_claimed"] is False


def test_unanalysed_history_is_unknown_never_no_funder():
    result = expand("CreatorA", {}, {}, at=at(100)).report()
    assert result["coverage"] == "UNKNOWN" and result["direct"] == []
    assert result["complete_history_claimed"] is False


def test_strict_mode_admits_only_what_was_known_reconstruction_what_happened():
    late = Edge("FunderF", "CreatorA", "SOL_TRANSFER", at(50), at(500))
    incoming, outgoing = graph([late])
    strict = expand("CreatorA", incoming, outgoing, at=at(100), mode="STRICT").report()
    rebuilt = expand(
        "CreatorA", incoming, outgoing, at=at(100), mode="ONCHAIN_RECONSTRUCTED"
    ).report()
    assert strict["direct"] == [] and len(rebuilt["direct"]) == 1
    assert rebuilt["knowledge_mode"] == "ONCHAIN_RECONSTRUCTED"


def test_fee_payments_fixtures_and_unevidenced_relations_are_never_funding():
    incoming, outgoing = graph(
        [
            edge("Payer", "CreatorA", 10, relation="FEE_PAYER"),
            edge("Fixture", "CreatorA", 10, is_fixture=True),
        ]
    )
    assert expand("CreatorA", incoming, outgoing, at=at(100)).report()["direct"] == []


def test_expansion_stops_at_every_limit_and_says_so():
    edges = [edge(f"F{i}", "CreatorA", 10) for i in range(5)]
    edges += [edge(f"G{i}", f"F{i}", 5) for i in range(5)]
    edges += [edge(f"H{j}", "F0", 4) for j in range(40)]  # F0 is a hub
    incoming, outgoing = graph(edges)
    hubbed = expand(
        "CreatorA",
        incoming,
        outgoing,
        at=at(100),
        limits=ExpansionLimits(max_depth=2, max_nodes=60, max_fanout=10, max_edges=200),
    ).report()
    assert hubbed["hubs"] == ["F0"]  # shown, never expanded
    assert not any(link["target"] == "F0" for link in hubbed["indirect"])
    crowded = expand(
        "CreatorA",
        incoming,
        outgoing,
        at=at(100),
        limits=ExpansionLimits(max_depth=2, max_nodes=4, max_fanout=10, max_edges=200),
    ).report()
    assert "MAX_NODES" in crowded["truncated"] and crowded["nodes"] == 4
    capped = expand(
        "CreatorA", incoming, outgoing, at=at(100), limits=ExpansionLimits(max_edges=3)
    ).report()
    assert capped["edges_read"] == 3 and "MAX_EDGES" in capped["truncated"]
    with pytest.raises(ValueError):
        ExpansionLimits(max_depth=3)


def test_a_cycle_is_walked_once_and_services_are_never_expanded():
    incoming, outgoing = graph(
        [edge("F", "CreatorA", 10), edge("CreatorA", "F", 9), edge("Exchange", "F", 8)]
    )
    result = expand("CreatorA", incoming, outgoing, at=at(100), services={"Exchange"}).report()
    assert result["nodes"] <= 3
    assert any(link["funder_is_service"] for link in result["indirect"])


def test_nodes_outside_memory_need_a_fetch_and_the_fetch_budget_is_bounded():
    incoming, outgoing = graph([edge("F", "CreatorA", 10), edge("G", "F", 5)])
    result = expand(
        "CreatorA",
        incoming,
        outgoing,
        at=at(100),
        in_memory={"CreatorA"},
        limits=ExpansionLimits(max_fetches=0),
    ).report()
    assert result["fetches_needed"] == [] and "FETCH_BUDGET:F" in result["truncated"]


def test_creator_history_counts_only_launches_known_by_the_instant():
    launches = [
        ("L1", at(0), at(1)),
        ("L2", at(300), at(301)),
        ("L3", at(400), at(900)),  # attributed only later
    ]
    result = creators.history("CreatorA", launches, at=at(500))
    assert result["launches_known"] == 2 and result["min_seconds_between_launches"] == 300
    assert result["coverage"] == "OBSERVED_RUNS_ONLY"


def test_funding_just_before_a_launch_is_listed_with_its_lead():
    edges = [edge("F", "CreatorA", 100), edge("Old", "CreatorA", -7200)]
    found = creators.funded_before_launch(edges, at(600), at=at(700))
    assert [item["funder"] for item in found] == ["F"]


# -- rug-v2 -------------------------------------------------------------------------------


def test_rug_signals_carry_provenance_and_never_a_verdict():
    window = {
        "start": at(0).isoformat(),
        "end": at(60).isoformat(),
        "complete": False,
        "patterns": ["ONE_SIDED_SELLING", "DOMINANT_BUYER"],
        "creator_sells": 2,
        "top_buyer_share": "0.7",
        "max_drawdown": "-0.85",
    }
    series = {
        "reads": 2,
        "top10_change": "0.12",
        "latest_top10_share": "0.55",
        "creator_among_top": "ENTERED_TOP",
        "gaps": ["LARGEST_ACCOUNTS_ONLY"],
        "evidence": ["HOLDER_READ:x"],
    }
    funding = {"coverage": "PARTIAL", "hypotheses": [{"funder": "F", "other_creators_total": 3}]}
    result = rugdepth.signals(
        trade_window=window,
        holder_series=series,
        creator_history={"creator": "C", "min_seconds_between_launches": 120},
        funding=funding,
    )
    codes = {item["code"]: item for item in result["signals"]}
    assert result["verdict"] is None
    assert codes["CREATOR_SOLD_EARLY"]["level"] == "REVIEW"
    assert codes["SHARED_FUNDER"]["status"] == "HYPOTHESIS"
    assert all(item["provenance"]["rules"] == "rug-v2" for item in result["signals"])
    assert all(item["limit"] for item in result["signals"])
    assert {"TRADE_WINDOW_INCOMPLETE", "FUNDING_HISTORY_PARTIAL"} <= set(result["limits"])
    assert [item["level"] for item in result["signals"]] == sorted(
        (item["level"] for item in result["signals"]),
        key=["REVIEW", "WATCH", "CONTEXT"].index,
    )
    for item in result["signals"]:
        assert "probab" not in str(item).lower() and "score" not in item


def test_missing_evidence_is_a_limit_never_a_signal():
    result = rugdepth.signals(
        trade_window=None, holder_series=None, creator_history=None, funding=None
    )
    assert result["signals"] == []
    assert result["limits"] == [
        "CREATOR_NOT_KNOWN",
        "FUNDING_NOT_ANALYSED",
        "HOLDERS_NOT_READ",
        "TRADE_FLOW_NOT_CAPTURED",
    ]


# -- the budget planner -------------------------------------------------------------------


def limits(**overrides) -> planner.Limits:
    values = {
        "max_reserved_credits": 2_000,
        "credit_rate": 400,
        "rate_window": timedelta(seconds=300),
        "max_rps": 5,
        "max_concurrency": 2,
        "max_requests": 1_000,
        "window_start": at(-1),
        "window_end": at(3_600),
        "max_queue": 200,
        "max_transactions": 5,
    }
    values.update(overrides)
    return planner.Limits(**values)


def launches(count: int, spacing: float = 10) -> list[tuple[str, datetime, int | None, bool]]:
    return [(f"L{i}", at(i * spacing), None, True) for i in range(count)]


def test_hard_limits_hold_under_any_load():
    rng = random.Random(7)
    for _ in range(8):
        chosen = limits(
            max_reserved_credits=rng.choice([300, 2_000, 9_000]),
            credit_rate=rng.choice([120, 400, 1_500]),
            max_rps=rng.choice([1, 3, 5]),
            max_concurrency=rng.choice([1, 2]),
            max_requests=rng.choice([100, 700, 5_000]),
            max_queue=rng.choice([20, 200]),
        )
        result = planner.simulate(
            launches(rng.choice([5, 40]), rng.choice([1, 15])), chosen, label="t"
        )
        assert result["limits_held"], result
        assert result["reserved_credits"] <= chosen.max_reserved_credits
        assert result["requests"] <= chosen.max_requests
        assert result["peak_rps"] <= chosen.max_rps
        assert result["peak_concurrency"] <= chosen.max_concurrency
        assert result["peak_rate_window_credits"] <= chosen.credit_rate


def test_budget_pressure_stops_in_a_controlled_way_and_says_what_was_given_up():
    result = planner.simulate(launches(30), limits(max_reserved_credits=500), label="t")
    assert result["stopped"] == "STOPPED_BUDGET"
    assert result["states"]["NOT_RUN_BUDGET"] > 0
    assert result["basis"] == "SIMULATED" and "never a provider bill" in result["note"]


def test_a_full_queue_sheds_the_least_urgent_work_first():
    outcome = planner.run(
        [
            task
            for launch_id, detected, _, creator in launches(20, 0)
            for task in planner.tasks_for(
                launch_id, detected, creator_known=creator, limits=limits(max_queue=10)
            )
        ],
        limits(max_queue=10, max_concurrency=1, max_rps=1),
    )
    shed = outcome.by_need
    assert sum(item.get("SHED_BACKPRESSURE", 0) for item in shed.values()) > 0
    # Early observation is the most urgent need: it is never shed before wallet deepening.
    assert shed.get("EARLY_OBSERVATION", {}).get("SHED_BACKPRESSURE", 0) <= shed.get(
        "WALLET_DEEPENING", {}
    ).get("SHED_BACKPRESSURE", 0)


def test_work_that_waits_past_its_usefulness_expires():
    result = planner.simulate(launches(40, 1), limits(max_rps=1, max_concurrency=1), label="t")
    assert result["states"].get("EXPIRED", 0) > 0


def test_a_task_larger_than_the_rate_is_spread_over_seconds():
    task = planner.Task("L", "WALLET_DEEPENING", at(0), at(600), (("getTransaction", 7),))
    outcome = planner.run([task], limits(max_rps=2, credit_rate=1_000))
    assert outcome.states["DONE"] == 1 and outcome.peak_rps == 2


def test_unknown_trade_counts_reserve_the_worst_case():
    task = next(
        item
        for item in planner.tasks_for("L", at(0), limits=limits(max_transactions=7))
        if item.need == "TRADE_ACTIVITY"
    )
    assert dict(task.calls)["getTransaction"] == 7


def test_every_agent_need_is_a_planned_need():
    for needs in planner.AGENT_NEEDS.values():
        assert set(needs) <= set(planner.NEEDS)
    assert set(planner.AGENT_NEEDS) == {
        "COMMANDER",
        "ORBIT",
        "ATLAS",
        "SIGNAL",
        "VECTOR",
        "PULSE",
        "ANCHOR",
        "FUSE",
        "SENTINEL",
        "LEDGER",
    }


# -- the disabled collection -------------------------------------------------------------


def test_the_collection_is_disabled_and_cannot_start():
    assert collection.ENABLED is False and collection.APPROVAL_KEY is None
    with pytest.raises(collection.CollectionDisabled):
        collection.start()
    plan = collection.proposal()
    assert plan["authorized"] is False and plan["status"] == "PREPARED_DISABLED"
    assert plan["limits"]["pumpportal"]["paid_methods_used"] == []
    assert plan["required_migrations"][0]["version"] == 4


def test_the_proposal_never_reserves_more_than_the_day_cap():
    proposed = collection.proposed_limits(at(0))
    assert proposed.max_reserved_credits <= HELIUS_DAILY_CREDITS
    collection.check_limits(proposed)
    with pytest.raises(ValueError):
        collection.check_limits(limits(max_reserved_credits=HELIUS_DAILY_CREDITS + 1))
    with pytest.raises(ValueError):
        collection.check_limits(limits(max_rps=10))


def test_the_cost_model_keeps_reserved_and_expected_apart():
    rows = {row["method"]: row for row in collection.cost_model()}
    assert rows["getTransaction"]["reserved_credits"] == 10
    assert rows["getTransaction"]["expected_credits"] == 1
    assert rows["getSignaturesForAddress"]["expected_credits"] is None  # documented conflict


def test_the_simulation_on_a_recorded_style_bundle_is_labelled():
    raw = {
        "runs": [{"run_id": "r", "label": "SYNTHETIC"}],
        "launches": [
            {
                "launch_id": f"L{i}",
                "run_id": "r",
                "first_detected_at": at(i * 20).isoformat(),
                "is_fixture": False,
                "observations": [{"facts": {"creator": "C"}}],
            }
            for i in range(5)
        ],
    }
    results = collection.simulate_runs(raw)
    assert [item["label"] for item in results] == [
        "SIMULATED:SYNTHETIC:PROPOSED",
        "SIMULATED:SYNTHETIC:PRESSURE_ALL_LAUNCHES",
    ]
    assert all(item["limits_held"] for item in results)
    assert Decimal(results[0]["reserved_credits"]) <= 18_000
