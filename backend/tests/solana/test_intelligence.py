"""Cockpit intelligence (RH_SOLANA_COCKPIT_INTELLIGENCE_01): run attribution, data
quality per run, Rug Intelligence V1, time sources, budget separation and the
offline adaptive-monitoring replay. Synthetic data only."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil
from uuid import UUID, uuid4

import pytest

from src.solana.discovery.models import TimeBasis
from src.solana.intelligence import monitoring, rug
from src.solana.intelligence.budget import budget_report, reservation_model
from src.solana.intelligence.dataset import (
    ClaimRow,
    Dataset,
    FindingRow,
    QualityRow,
    SampleRow,
    Snapshot,
    Window,
)
from src.solana.intelligence.dq import run_quality
from src.solana.intelligence.funding import FundingMemory
from src.solana.intelligence.runs import (
    ALL_RUNS,
    UnknownRun,
    attribute,
    overlaps,
    run_label,
    select_run,
    window,
    windows,
)
from src.solana.intelligence.timesources import summarise, time_sources
from src.solana.live.costs import HELIUS_RESERVED_CREDITS
from src.solana.live.state import RunRecord
from tests.solana.test_cost_optimization import _record

T0 = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)


def _run(key: str, start: datetime, seconds: int = 3600, **stats) -> RunRecord:
    return RunRecord(
        run_id=uuid4(),
        mode="LIVE_OBSERVE",
        is_fixture=False,
        budget_key=key,
        provider_host="fixture://test",
        program_id="pump",
        commitment="processed",
        started_at=start,
        heartbeat_at=start + timedelta(seconds=seconds),
        stopped_at=start + timedelta(seconds=seconds),
        stop_reason="DURATION_REACHED",
        ws_state="STOPPED",
        stats=stats,
    )


OLD = _run("RH_SOLANA_LIVE_OBSERVATION_02", T0 - timedelta(days=5))
NEW = _run(
    "RH_SOLANA_LIVE_OBSERVATION_03",
    T0,
    guards={"scope_since": (T0 - timedelta(milliseconds=6)).isoformat()},
)


def _launch(label: str, at: datetime, **changes):
    return _record(label, detected=at).model_copy(update=changes)


# --- runs -----------------------------------------------------------------------------


def test_runs_are_labelled_and_launches_attributed_by_their_first_detection():
    found = windows([NEW, OLD])
    assert [item.label for item in found] == ["LIVE02", "LIVE03"]
    assert run_label("SOMETHING_ELSE") == "SOMETHING_ELSE"
    new = found[1]
    # The observer's scope began 6 ms before the run row: that gap belongs to the run.
    assert new.scope_start == T0 - timedelta(milliseconds=6)
    assert attribute(T0 - timedelta(milliseconds=3), found) == new
    assert attribute(T0 + timedelta(seconds=3600), found) == new
    assert attribute(T0 + timedelta(seconds=3601), found) is None
    assert attribute(OLD.started_at + timedelta(minutes=1), found) == found[0]
    assert overlaps(found) == []


def test_a_later_scope_marker_never_moves_the_run_start():
    late = _run("K", T0, guards={"scope_since": (T0 + timedelta(minutes=1)).isoformat()})
    assert window(late).scope_start == T0


def test_overlapping_runs_are_reported_and_go_to_the_earlier_run():
    first = _run("RH_SOLANA_LIVE_OBSERVATION_04", T0)
    second = _run("RH_SOLANA_LIVE_OBSERVATION_05", T0 + timedelta(minutes=30))
    found = windows([first, second])
    assert overlaps(found) == [(str(first.run_id), str(second.run_id))]
    assert attribute(T0 + timedelta(minutes=40), found).run_id == first.run_id


def test_the_default_selection_is_the_latest_run_never_a_silent_mix():
    found = windows([OLD, NEW])
    assert select_run(None, found).run.label == "LIVE03"
    every = select_run(ALL_RUNS, found)
    assert every.run is None and every.mixed and every.as_json()["scope"] == "ALL"
    assert select_run(str(OLD.run_id), found).run.label == "LIVE02"
    for bad in (str(uuid4()), "not-a-uuid"):
        with pytest.raises(UnknownRun):
            select_run(bad, found)


# --- time sources -------------------------------------------------------------------------


def test_observation_time_is_an_upper_bound_never_the_creation_time():
    unknown = _launch("u", T0)
    shown = time_sources(unknown, claim_received_at=T0)
    assert shown["creation"] == {
        "at": None,
        "basis": None,
        "quality": "UNKNOWN",
        "reason": "NO_BLOCK_TIME_READ",
    }
    assert shown["created_no_later_than"] == T0.isoformat()
    assert shown["observed_at"] == T0.isoformat()
    created = T0 - timedelta(seconds=2)
    known = _launch("k", T0, created_at=created, created_at_basis=TimeBasis.BLOCK_TIME)
    shown = time_sources(known)
    assert shown["creation"]["at"] == created.isoformat()
    assert shown["creation"]["quality"] == "ON_CHAIN"
    assert shown["created_no_later_than"] is None
    summary = summarise([unknown, known], claimed=2)
    assert (summary["creation_on_chain"], summary["creation_unknown"]) == (1, 1)


# --- data quality per run -------------------------------------------------------------------


def _dataset(launches, **parts) -> Dataset:
    return Dataset(schema_version=3, runs=windows([OLD, NEW]), launches=launches, **parts)


def test_a_historical_run_is_labelled_and_never_given_stored_records():
    old = _launch("old", OLD.started_at + timedelta(minutes=1))
    new = _launch("new", T0 + timedelta(minutes=1))
    data = _dataset(
        [old, new],
        windows=[
            Window(new.id, 300, new.first_detected_at + timedelta(seconds=300), "MEASURED"),
            Window(new.id, 3600, new.first_detected_at + timedelta(seconds=3600), "PENDING"),
            Window(new.id, 900, new.first_detected_at + timedelta(seconds=900), "PENDING"),
            Window(old.id, 300, old.first_detected_at + timedelta(seconds=300), "MEASURED"),
        ],
        launch_quality={new.id: {"launch_mode": "STANDARD", "price_quality": "VERIFIED"}},
        outcome_quality=[
            QualityRow(new.id, 300, {"stored_status": "MEASURED", "comparable": True}),
            QualityRow(new.id, 3600, {"stored_status": "PENDING", "comparable": False}),
        ],
        samples=[SampleRow(NEW.run_id, "foreign_pool", T0, {}, {})],
        findings=[FindingRow(NEW.run_id, "PUMPPORTAL_FREE", "UNKNOWN_FIELD", "x", 4)],
    )
    owner = {old.id: data.runs[0], new.id: data.runs[1]}
    fresh = run_quality(data, data.runs[1], [new], {}, [], owner)
    assert fresh["dq_records"] == "STORED"
    assert fresh["stored"]["launch_quality"] == 1
    assert fresh["stored"]["outcome_pending"] == 1
    assert fresh["stored"]["diagnostic_samples"] == 1 and fresh["stored"]["schema_findings"] == 1
    assert fresh["windows"]["with_dq_record"] == 2 and fresh["windows"]["without_dq_record"] == 1
    # Due after the run (3600 s for a launch 1 min into a 1 h run): PENDING, not
    # measurable without a new run. Due inside the run and never measured: MISSING.
    assert fresh["windows"]["by_window"]["3600"] == {"DUE_AFTER_RUN": 1}
    assert fresh["windows"]["by_window"]["900"] == {"PENDING_OVERDUE": 1}
    assert fresh["windows"]["value_classes"] == {"MEASURED": 1, "MISSING": 1, "PENDING": 1}
    historical = run_quality(data, data.runs[0], [old], {}, [], owner)
    assert historical["dq_records"] == "HISTORICAL_NO_DQ_RECORDS"
    assert historical["stored"]["launch_quality"] == 0
    assert historical["stored"]["diagnostic_samples"] == 0  # LIVE03's samples stay LIVE03's
    assert historical["windows"]["value_classes"] == {"MEASURED_WITHOUT_DQ": 1}
    assert historical["derived"]["basis"].startswith("DERIVED_AT_READ_TIME")


# --- rug intelligence -----------------------------------------------------------------------


def _claim(record, **facts) -> ClaimRow:
    return ClaimRow("NEW_TOKEN", record.id, record.mint, record.first_detected_at, facts)


def test_each_signal_needs_its_evidence_and_names_origin_and_limit():
    quiet = _launch("quiet", T0, decimals=6)
    loud = _launch("loud", T0, decimals=6)
    mayhem = _launch("mayhem", T0, decimals=6)
    serial = [_launch(f"s{i}", T0, decimals=6) for i in range(3)]
    data = _dataset(
        [quiet, loud, mayhem, *serial],
        claims=[
            _claim(quiet, creator="A", initial_buy_tokens="100"),
            _claim(loud, creator="B", initial_buy_tokens="600000000"),  # 60 % of 10^9
            _claim(mayhem, creator="C"),
            *(_claim(item, creator="SERIAL") for item in serial),
        ],
        snapshots=[
            Snapshot(
                loud.id, "HOLDERS", "HOLDERS", "DECODED", T0, {"top10_share_excl_curve": "0.35"}
            ),
            Snapshot(
                loud.id,
                "MINT",
                "DISCOVERY",
                "DECODED",
                T0,
                {"mint_authority": "AUTH", "freeze_authority": None, "unknown_extensions": ["X"]},
            ),
            Snapshot(
                quiet.id, "HOLDERS", "HOLDERS", "DECODED", T0, {"top10_share_excl_curve": None}
            ),
        ],
        launch_quality={mayhem.id: {"launch_mode": "MAYHEM", "mode_basis": "CURVE_ACCOUNT"}},
        outcome_quality=[
            QualityRow(loud.id, 300, {"comparable": True, "price_change": "-0.85"}),
            QualityRow(quiet.id, 300, {"comparable": False, "price_change": "-0.99"}),
        ],
        finality={quiet.id: "FINALIZED"},
    )
    found = {s.record.id: s for s in rug.launch_signals(data, data.launches, None)}
    assert found[quiet.id].signals == []  # small buy, no holders evidence, not comparable
    codes = {s["code"]: s for s in found[loud.id].signals}
    assert codes["LARGE_CREATOR_INITIAL_BUY"]["level"] == "REVIEW"
    assert codes["LARGE_CREATOR_INITIAL_BUY"]["value"] == "0.6000"
    assert codes["HOLDER_CONCENTRATION"]["level"] == "WATCH"
    assert codes["ACTIVE_AUTHORITY"]["value"] == "MINT_AUTHORITY"
    assert codes["RESTRICTIVE_EXTENSION"]["level"] == "WATCH"
    assert codes["PRICE_DROP_OBSERVED"]["level"] == "REVIEW"
    assert all(s["limit"] and s["basis"] and s["evidence"]["source"] for s in codes.values())
    # MAYHEM is context only, never a finding that asks for review.
    assert [(s["code"], s["level"]) for s in found[mayhem.id].signals] == [
        ("MAYHEM_MODE", "CONTEXT")
    ]
    # Serial creation is at most WATCH: launch services create many tokens.
    assert {s["level"] for item in serial for s in found[item.id].signals} == {"WATCH"}
    assert all(
        set(signal) >= {"code", "level", "basis", "evidence", "limit"}
        for item in found.values()
        for signal in item.signals
    )
    assert not any(
        "probab" in key or "score" in key
        for item in found.values()
        for s in item.signals
        for key in s
    )


def test_shared_funding_is_a_watch_signal_and_missing_history_stays_unknown():
    launch = _launch("f", T0, decimals=6)
    data = _dataset([launch], claims=[_claim(launch, creator="CREATOR")])
    edge = {"funder": "FUNDER", "relation": "FUNDING_PROVEN", "funded_creators": 2}
    found = rug.launch_signals(data, [launch], {"CREATOR": [edge]})
    assert [(s["code"], s["level"]) for s in found[0].signals] == [
        ("SHARED_FUNDING_SOURCE", "WATCH")
    ]
    alone = rug.launch_signals(data, [launch], {"CREATOR": [{**edge, "funded_creators": 1}]})
    assert alone[0].signals == []
    memory = FundingMemory(known_creators={"CREATOR"}, analysed=set())
    coverage = memory.coverage({"CREATOR", "OTHER"})
    assert coverage["history_analysed"] == 0 and coverage["unknown"] == 2


def test_stream_signals_are_counted_per_selected_run_with_bounded_samples():
    stats = [{"ws_events": {"curve_not_derived_from_mint": 15, "foreign_pool": 2}}]
    samples = [
        SampleRow(
            NEW.run_id,
            "curve_not_derived_from_mint",
            T0,
            {"mint": "M", "symbol": "S"},
            {"cause": "UNDETERMINED"},
        ),
        SampleRow(OLD.run_id, "curve_not_derived_from_mint", T0, {"mint": "O"}, {}),
    ]
    findings = [
        FindingRow(NEW.run_id, "P", "UNKNOWN_FIELD", "is_mayhem_mode", 268),
        FindingRow(NEW.run_id, "P", "FIELD_SET", "create:x", 9),
        FindingRow(OLD.run_id, "P", "UNKNOWN_FIELD", "other", 5),
    ]
    found = {s["code"]: s for s in rug.stream_signals({NEW.run_id}, stats, samples, findings)}
    curve = found["CURVE_NOT_DERIVED_FROM_MINT"]
    assert (curve["count"], curve["samples_kept"]) == (15, 1)
    assert curve["samples"][0] == {
        "received_at": T0.isoformat(),
        "mint": "M",
        "symbol": "S",
        "name": None,
        "cause": "UNDETERMINED",
    }
    assert found["FOREIGN_POOL"]["level"] == "CONTEXT"
    deviation = found["PROVIDER_SCHEMA_DEVIATION"]
    assert deviation["count"] == 268 and deviation["level"] == "CONTEXT"


# --- adaptive monitoring, offline -------------------------------------------------------


def _replay_launches(count: int, spacing: int = 60):
    found, due = [], []
    for index in range(count):
        record = _launch(f"r{index}", T0 + timedelta(seconds=spacing * index))
        found.append(record)
        for seconds in (300, 900, 1800, 3600):
            due.append(
                Window(
                    record.id,
                    seconds,
                    record.first_detected_at + timedelta(seconds=seconds),
                    "PENDING",
                )
            )
    return found, due


def test_the_replay_reads_every_due_window_and_is_deterministic():
    run = windows([NEW])[0]
    launches, due = _replay_launches(20)
    first = monitoring.replay(run, launches, due)
    assert first == monitoring.replay(run, launches, due)
    simulated = first["simulated"]
    inside = sum(1 for w in due if w.due_at <= run.end)
    assert simulated["due_windows_in_run"] == inside
    assert simulated["due_windows_read_on_time"] == inside
    assert first["kind"] == "SIMULATION" and "no provider was called" in first["note"]
    # One pass every 30 s from the scope start, plus a final pass at the run's end.
    duration = (run.end - run.scope_start).total_seconds()
    assert simulated["passes"] == len(first["timeline"]) == ceil(duration / 30) == 121
    assert first["timeline"][-1]["at"] == run.end.isoformat()


def test_a_tight_credit_cap_drops_warm_then_holders_then_hot_but_reads_due_windows_first():
    run = windows([NEW])[0]
    launches, due = _replay_launches(40, spacing=30)
    policy = monitoring.Policy(credit_cap=2, credit_cap_seconds=300)
    result = monitoring.replay(run, launches, due, policy=policy)
    degraded = result["simulated"]["degraded_passes"]
    assert degraded["WARM_SKIPPED"] + degraded["HOLDERS_SKIPPED"] + degraded["HOT_SKIPPED"] > 0
    window_credits = []
    for index, item in enumerate(result["timeline"]):
        window_credits.append(item["credits"])
        assert sum(window_credits[max(0, index - 9) : index + 1]) <= 2  # 10 passes = 300 s
    assert result["simulated"]["credits"] <= 2 * 13


def test_policy_values_are_validated():
    with pytest.raises(ValueError):
        monitoring.Policy(pass_seconds=0)
    with pytest.raises(ValueError):
        monitoring.Policy(hot_age_seconds=4000, warm_age_seconds=100)


# --- budget ---------------------------------------------------------------------------------


def _budget_row(provider: str, period: str, start: str, used: int, limit: int | None) -> dict:
    return {
        "provider": provider,
        "period": period,
        "period_start": start,
        "credits_used": used,
        "credits_limit": limit,
        "requests": used,
        "requests_limit": limit,
        "http_attempts": used,
        "ws_messages": 0,
        "ws_messages_limit": None,
        "ws_bytes": 0,
        "ws_bytes_limit": None,
        "reconnects": 0,
        "reconnects_limit": None,
        "by_method": {"getMultipleAccounts": used},
        "exhausted": None,
    }


def test_approval_limits_guards_usage_and_billing_stay_apart():
    key = NEW.budget_key
    data = _dataset(
        [],
        budgets=[
            _budget_row("HELIUS_FREE", "RUN", key, 331, 1500),
            _budget_row("HELIUS_FREE", "RUN", OLD.budget_key, 377, 5000),
            _budget_row("HELIUS_FREE", "MONTH", "2026-12", 708, 600_000),
        ],
        guards={
            f"{key}:HELIUS": {
                "limits": {"max_rpc_requests": 25_000, "max_http_attempts": 30_000},
                "counters": {"rpc_requests": 321},
                "exhausted": None,
            },
            "OTHER_KEY": {"limits": {"max_rpc_requests": 1}, "counters": {}, "exhausted": None},
        },
    )
    report = budget_report(data, data.runs[1])
    run = report["runs"][0]
    assert [a["credits_limit"] for a in run["approval"]] == [1500]
    assert run["approval"][0]["usage"]["credits_reserved"] == 331
    assert [g["limits"]["max_rpc_requests"] for g in run["technical_guards"]] == [25_000]
    assert run["approval"][0]["credits"]["billed"] == 321  # the LIVE03 dashboard record
    assert report["shared_periods"][0]["shared"] is True
    assert report["reservation_decision"]["getTransaction_reserved"] == 10
    assert HELIUS_RESERVED_CREDITS["getTransaction"] == 10
    assert all(row["conservative"] for row in reservation_model())


def test_selected_ids_are_uuids():
    assert isinstance(NEW.run_id, UUID)
    assert Decimal(rug.THRESHOLDS["initial_buy_share_review"]) == Decimal("0.50")
