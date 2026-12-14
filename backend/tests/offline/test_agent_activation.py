"""Agent intelligence activation: analytical layer, event replay, candidate selection.

SYNTHETIC bundles only (tests/offline/builder.py and the constant-product
`Curve` of test_evidence_gaps): every value is made up to exercise one rule.
"""

import copy
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from src.offline import analysis, eventreplay, events, pipeline, selection
from src.offline.pipeline import ReplayConfig, run
from src.offline.pointintime import Index, KnowledgeMode
from tests.offline import builder as b
from tests.offline.test_evidence_gaps import Curve, covered, rising, window


def bundle_of(*launches: dict[str, Any]):
    return b.bundle(list(launches))


def launch_with(items: list[dict[str, Any]], label: str = "act", **kw: Any) -> dict[str, Any]:
    return b.launch(label, observations=[b.claim(), b.mint(), b.finality(), *items], **kw)


def roles_at(result, seconds: float) -> dict[str, dict[str, Any]]:
    for record in result.records:
        if "analysis" in record and record["offset_seconds"] == seconds:
            return record["analysis"]["roles"]
    raise AssertionError(f"no decision at {seconds}s")


EVALS = (timedelta(seconds=60), timedelta(seconds=180), timedelta(seconds=360))


# ------------------------------------------------------------ analytical layer


def test_every_role_is_analysed_and_none_grants_a_trade():
    result = run(bundle_of(launch_with(covered(rising()))), ReplayConfig(evaluations=EVALS))
    decided = [record for record in result.records if "analysis" in record]
    assert decided
    for record in decided:
        roles = record["analysis"]["roles"]
        assert set(roles) == set(analysis.ROLES)
        for item in roles.values():
            assert item["trade_release"] == "NOT_GRANTED"
        assert roles["SENTINEL"]["facts"]["analysis_can_override"] is False
        assert roles["LEDGER"]["facts"]["provider_calls"] == 0
        assert roles["LEDGER"]["facts"]["model_calls"] == 0


def test_the_analytical_layer_changes_no_operational_outcome():
    data = bundle_of(launch_with(covered(rising())))
    on = run(data, ReplayConfig(evaluations=EVALS))
    off = run(data, ReplayConfig(evaluations=EVALS, analysis=False))

    def operational(records):
        return [
            (
                record.get("disposition"),
                record.get("sentinel"),
                {k: v.get("verdict") for k, v in (record.get("agents") or {}).items()},
            )
            for record in records
        ]

    assert operational(on.records) == operational(off.records)
    assert all("analysis" not in record for record in off.records)


def test_kill_switch_keeps_every_decision_rejected_whatever_the_analysis():
    data = bundle_of(launch_with(covered(rising())))
    killed = run(data, ReplayConfig(evaluations=EVALS, kill_switch=True))
    decided = [record for record in killed.records if "analysis" in record]
    assert decided
    for record in decided:
        assert record["disposition"] != "FORWARDED"
        assert record["analysis"]["roles"]["SENTINEL"]["status"] == "GATE_RECORDED"
    assert all(
        item["trade_release"] == "NOT_GRANTED" for item in decided[0]["analysis"]["roles"].values()
    )


def test_creator_only_activity_is_judged_as_such():
    curve = Curve().read(5)
    curve.trade(20, "BUY", "CreatorA", 1_000_000_000).read(25)
    result = run(
        bundle_of(launch_with([*curve.items, window(60, -60, 60)])),
        ReplayConfig(evaluations=(timedelta(seconds=60),)),
    )
    orbit = roles_at(result, 60)["ORBIT"]
    assert orbit["status"] == "ASSESSED"
    assert orbit["judgement"] == "CREATOR_ONLY_ACTIVITY"


def test_signal_never_reports_social_sentiment():
    result = run(bundle_of(launch_with(covered(rising()))), ReplayConfig(evaluations=EVALS))
    for record in result.records:
        if "analysis" not in record:
            continue
        signal = record["analysis"]["roles"]["SIGNAL"]
        assert "SOCIAL_DATA_NOT_COLLECTED" in signal["evidence_missing"]
        assert "SENTIMENT" not in signal["judgement"]


def test_a_stale_market_state_is_abstained_on_not_judged():
    # One read at 5 s, a decision at 360 s: the state is far older than 120 s.
    curve = Curve().read(5)
    result = run(
        bundle_of(launch_with(curve.items)),
        ReplayConfig(evaluations=(timedelta(seconds=360),)),
    )
    roles = roles_at(result, 360)
    assert roles["VECTOR"]["status"] == "ABSTAINED"
    assert roles["ANCHOR"]["status"] == "ABSTAINED"


def test_a_single_adverse_source_is_not_called_convergent():
    result = run(bundle_of(launch_with(covered(rising()))), ReplayConfig(evaluations=EVALS))
    for record in result.records:
        if "analysis" not in record:
            continue
        roles = record["analysis"]["roles"]
        fuse = roles["FUSE"]
        if fuse["judgement"].startswith("CONVERGENT_"):
            direction = fuse["judgement"].removeprefix("CONVERGENT_")
            agreeing = [
                name
                for name in pipeline.SPECIALISTS
                if roles[name]["status"] == "ASSESSED" and roles[name]["direction"] == direction
            ]
            assert len(agreeing) >= 2


def test_evidence_known_after_the_decision_does_not_change_its_analysis():
    base = covered(rising())
    later = copy.deepcopy(base)
    # A holder read and an extra trade known only after the 180 s decision.
    later.append(b.holders(400, top10="0.95", creator_among_top=True))
    extra = Curve()
    extra.trade(150, "SELL", "CreatorA", 500_000_000, known=500)
    later.extend(extra.items)
    first = run(bundle_of(launch_with(base)), ReplayConfig(evaluations=EVALS))
    second = run(bundle_of(launch_with(later)), ReplayConfig(evaluations=EVALS))
    assert roles_at(first, 180) == roles_at(second, 180)


def test_summary_reports_coverage_capabilities_and_model_status_not_correctness():
    result = run(bundle_of(launch_with(covered(rising()))), ReplayConfig(evaluations=EVALS))
    summary = pipeline.summary(result.records)["analysis"]
    assert summary["trade_release"] == "NOT_GRANTED"
    assert summary["model"]["state"] == "ADAPTER_DISABLED"
    assert summary["model"]["model_calls"] == 0
    assert summary["resources"] == {"provider_calls": 0, "model_calls": 0, "reserved_credits": 0}
    assert set(summary["roles"]) == set(analysis.ROLES)
    for name, item in summary["roles"].items():
        assert item["capabilities"] == analysis.CAPABILITIES[name]
        assert item["assessed"] <= item["evaluated"]


# --------------------------------------------------------------- event replay


def test_event_schedule_is_deterministic_bounded_and_opens_with_every_role():
    data = bundle_of(launch_with(covered(rising())))
    one = events.build(data)
    two = events.build(data)
    assert one.digest == two.digest
    (triggers,) = one.triggers.values()
    assert triggers[0].roles is None
    offsets = [item.offset for item in triggers]
    assert offsets == sorted(set(offsets))
    assert offsets[0] >= events.Plan().open_after
    assert len(triggers) <= events.Plan().max_decisions


def test_duplicate_observations_produce_one_event():
    curve = Curve().read(5).trade(70, "BUY", "B1", 1_000_000_000)
    duplicate = copy.deepcopy(curve.items[-1])
    data = bundle_of(launch_with([*curve.items, duplicate]))
    found, dropped = events.events_of(data.launches[0], Index(data), KnowledgeMode.STRICT)
    assert dropped >= 1
    assert len({(event.kind, event.key) for event in found}) == len(found)


def test_trades_within_the_debounce_share_one_decision():
    curve = Curve().read(5)
    for second in (100, 103, 106, 109):
        curve.trade(second, "BUY", f"B{second}", 500_000_000, known=second)
    data = bundle_of(launch_with(curve.items))
    (triggers,) = events.build(data).triggers.values()
    trade_batches = [item for item in triggers if "NEW_TRADES" in item.events]
    # Four trades 3 s apart: one trailing-debounce batch, not four decisions.
    assert len(trade_batches) == 1


def test_decision_cap_merges_the_rest_into_the_last_decision():
    curve = Curve().read(5)
    for number in range(30):
        second = 70 + number * 30
        curve.trade(second, "BUY", f"B{number}", 100_000_000, known=second)
    data = bundle_of(launch_with(curve.items))
    schedule = events.build(data, events.Plan(max_decisions=5))
    (triggers,) = schedule.triggers.values()
    assert len(triggers) == 5
    assert schedule.counts["capped_batches_merged"] > 0


def test_a_full_queue_defers_low_priority_work_and_never_drops_high_priority():
    launches = []
    for number in range(6):
        curve = Curve().read(5)
        curve.trade(70, "BUY", f"B{number}", 100_000_000, known=70)
        launches.append(launch_with(curve.items, label=f"q{number}"))
    data = b.bundle(launches)
    schedule = events.build(data, events.Plan(queue_capacity=1, service=timedelta(seconds=30)))
    queue = schedule.counts["queue"]
    assert queue["label"].startswith("SIMULATION")
    assert queue["max_depth"] >= 1
    # Trades are HIGH priority: they wait, they are never folded away.
    for triggers in schedule.triggers.values():
        assert any("NEW_TRADES" in item.events for item in triggers)


def test_event_replay_with_carried_roles_equals_full_recompute_and_is_reproducible():
    data = bundle_of(launch_with(covered(rising())))
    schedule = events.build(data)
    carried = ReplayConfig(schedule=schedule.triggers, schedule_digest=schedule.digest)
    reference = events.full(schedule)
    full = ReplayConfig(schedule=reference.triggers, schedule_digest=reference.digest)
    first = run(data, carried)
    again = run(data, carried)
    assert first.decisions_digest == again.decisions_digest
    compared = eventreplay.equivalence(first.records, run(data, full).records)
    assert compared["decisions_compared"] > 0
    assert compared["equivalent"], compared


def test_schedule_rejects_a_first_trigger_that_skips_roles():
    with pytest.raises(ValueError):
        ReplayConfig(
            schedule={"x": (pipeline.Trigger(timedelta(seconds=60), frozenset({"ORBIT"})),)},
            schedule_digest="d",
        )
    with pytest.raises(ValueError):
        ReplayConfig(schedule={"x": (pipeline.Trigger(timedelta(seconds=60)),)})


# ----------------------------------------------------------- candidate selection


def candidate(
    label: str, *, detected: float, inflow_sol: str | None, authority: bool = False
) -> dict[str, Any]:
    claim = b.claim()
    claim["facts"]["sol_amount"] = "0.5"
    read = b.curve(10)
    if inflow_sol is not None:
        read["facts"]["real_quote_reserves"] = str(
            int((Decimal("0.5") + Decimal(inflow_sol)) * 1_000_000_000)
        )
    mint = b.mint(5, mint_authority="Auth" if authority else None)
    return b.launch(
        label, detected=detected, observations=[claim, read, mint, b.finality(), b.score()]
    )


def test_priority_reads_only_evidence_known_at_selection_time():
    early = candidate("p1", detected=0, inflow_sol="2")
    late = copy.deepcopy(early)
    late["observations"].append(
        b.observation("MINT_READ", 3000, decimals=6, mint_authority="Late", freeze_authority=None)
    )
    for raw in (early, late):
        data = bundle_of(raw)
        view = Index(data).view(
            data.launches[0], b.T0 + timedelta(seconds=30), KnowledgeMode.STRICT
        )
        scored = selection.priority(view)
        assert scored["inflow_band"] == "HIGH"
        assert scored["excluded"] is False


def test_authority_excludes_and_unknown_activity_is_flagged_not_zero():
    data = bundle_of(
        candidate("auth", detected=0, inflow_sol="2", authority=True),
        candidate("unk", detected=10, inflow_sol=None),
    )
    index = Index(data)
    at = timedelta(seconds=30)
    by_label = {item.symbol: item for item in data.launches}
    authority = selection.priority(
        index.view(by_label["AUTH"], by_label["AUTH"].first_detected_at + at, KnowledgeMode.STRICT)
    )
    assert authority["excluded"] is True
    raw = candidate("unk", detected=0, inflow_sol=None)
    raw["observations"] = [o for o in raw["observations"] if o["kind"] != "CURVE_READ"]
    data2 = bundle_of(raw)
    unknown = selection.priority(
        Index(data2).view(
            data2.launches[0], data2.launches[0].first_detected_at + at, KnowledgeMode.STRICT
        )
    )
    # No curve read: activity is unknown, never a zero inflow, and data quality is low.
    assert unknown["inflow_band"] == "UNKNOWN"
    assert {"ACTIVITY_UNKNOWN", "DATA_QUALITY_LOW"} <= set(unknown["flags"])


def test_budget_caps_the_followed_minutes_and_is_reported():
    launches = [
        candidate(f"c{number}", detected=number * 60, inflow_sol="2") for number in range(8)
    ]
    data = b.bundle(launches)
    policy = selection.Policy(follows=2, burst=Decimal(1))
    chosen = selection.select(data, policy)
    assert Decimal(chosen["used_minutes"]) <= Decimal(chosen["budget_minutes"])
    assert chosen["reasons"].get("BUDGET_EXHAUSTED", 0) > 0
    assert all(item["how"].startswith("TAKEN") for item in chosen["selected"].values())


def test_selection_is_deterministic_and_excludes_risk():
    data = b.bundle(
        [
            candidate("r0", detected=0, inflow_sol="2", authority=True),
            candidate("r1", detected=60, inflow_sol="2"),
        ]
    )
    one = selection.select(data, selection.Policy(follows=4, burst=Decimal(1)))
    two = selection.select(data, selection.Policy(follows=4, burst=Decimal(1)))
    assert one == two
    excluded = data.launches[0].launch_id
    assert excluded not in one["selected"]
    assert one["reasons"]["EXCLUDED_RISK"] == 1


def test_an_inactive_follow_is_released_at_review_and_returns_its_minutes():
    # One read at 10 s and nothing after: at the 5-minute review the curve has
    # not moved for > 120 s, but the newest read is older than 120 s too, so
    # the follow is not called inactive on stale evidence.
    data = b.bundle([candidate("i0", detected=0, inflow_sol="2")])
    chosen = selection.select(data, selection.Policy(follows=2, burst=Decimal(1)))
    (item,) = chosen["selected"].values()
    assert item["released"] in {None, "PRIORITY_FELL"}

    # Fresh reads that show no change: released as INACTIVE, 5 minutes spent.
    raw = candidate("i1", detected=0, inflow_sol="2")
    for second in (100, 200, 300, 320):
        read = copy.deepcopy(next(o for o in raw["observations"] if o["kind"] == "CURVE_READ"))
        read["known_at"] = b.at(second)
        raw["observations"].append(read)
    raw["observations"].sort(key=lambda item: item["known_at"])
    chosen = selection.select(b.bundle([raw]), selection.Policy(follows=2, burst=Decimal(1)))
    (item,) = chosen["selected"].values()
    assert item["released"] == "INACTIVE"
    assert Decimal(item["minutes"]) == Decimal(5)


# ------------------------------------------- findings of the model-task audit


def test_no_impact_size_is_stated_on_a_reserve_adjusted_curve():
    curve = Curve().read(5)
    curve.trade(40, "BUY", "B1", 1_000_000_000).read(50)
    for item in curve.items:
        if item["kind"] == "CURVE_READ":
            item["facts"]["is_mayhem_mode"] = True
    result = run(
        bundle_of(launch_with([*curve.items, window(60, -60, 60)])),
        ReplayConfig(evaluations=(timedelta(seconds=60),)),
    )
    anchor = roles_at(result, 60)["ANCHOR"]
    assert anchor["status"] == "ASSESSED"
    assert anchor["judgement"] == "ENTRY_BOUNDS_ONLY_RESERVE_ADJUSTED"
    assert anchor["basis"] == "PARTIAL"
    assert anchor["facts"]["size_for_impact"] is None
    assert anchor["facts"]["impact"] == "NOT_MODELLED_RESERVE_ADJUSTMENT"


def test_a_completed_curve_is_not_read_as_a_live_market():
    curve = Curve().read(5)
    curve.trade(20, "BUY", "B1", 1_000_000_000).read(50)
    curve.items[-1]["facts"]["complete"] = True
    result = run(
        bundle_of(launch_with([*curve.items, window(60, -60, 60)])),
        ReplayConfig(evaluations=(timedelta(seconds=60),)),
    )
    roles = roles_at(result, 60)
    assert roles["VECTOR"]["judgement"] == "CURVE_COMPLETED"
    assert roles["ANCHOR"]["judgement"] == "CURVE_COMPLETED"


def test_a_lagging_trade_coverage_triggers_a_flow_reassessment():
    curve = Curve().read(5).trade(20, "BUY", "B1", 1_000_000_000).read(25)
    data = bundle_of(launch_with([*curve.items, window(70, -60, 70)]))
    found, _ = events.events_of(data.launches[0], Index(data), KnowledgeMode.STRICT)
    lag = [event for event in found if event.kind == "FLOW_LAG_EXCEEDED"]
    assert lag
    assert lag[0].at == b.T0 + timedelta(seconds=70) + events.FLOW_LAG + events.TICK
    assert "VECTOR" in lag[0].roles
