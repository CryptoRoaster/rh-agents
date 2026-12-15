"""The live analyst: incremental, event driven, no look-ahead, analytical only."""

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from src.offline import liveanalyst
from src.offline.contract import parse
from tests.offline import builder as b


def _launches() -> list[dict[str, Any]]:
    out = []
    for number, detected in enumerate((0, 40, 200, 420)):
        items = [b.claim(), b.mint(), b.finality(), b.curve(16)]
        for step, seconds in enumerate((90, 200, 330, 610)):
            items.append(
                b.observation(
                    "CURVE_READ",
                    seconds,
                    creator="CreatorA",
                    complete=False,
                    real_quote_reserves=str(1_000_000_000 + 5_000_000_000 * step * (number + 1)),
                    virtual_quote_reserves=str(
                        30_000_000_000 + 5_000_000_000 * step * (number + 1)
                    ),
                    virtual_token_reserves=str(1_073_000_000_000_000 - 5_000_000_000_000 * step),
                    token_total_supply=b.SUPPLY,
                )
            )
        out.append(b.launch(f"L{number}", detected=detected, observations=items))
    return out


def _bundle_file(tmp_path: Path, outcomes: list[dict[str, Any]] | None = None) -> Path:
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(b.raw(_launches(), outcomes=outcomes)))
    return path


def _root(tmp_path: Path, name: str = "pilot") -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700)
    (root / "snapshots").mkdir(mode=0o700)
    return root


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_live_decisions_equal_the_posthoc_event_replay(tmp_path):
    result = liveanalyst.simulate(_bundle_file(tmp_path), _root(tmp_path), every=30.0)
    assert result["live_decisions"] == result["posthoc_decisions"] > 0
    assert result["cases_identical_to_posthoc"] == result["cases"] == 4
    assert result["posthoc_decisions_reproduced"] == result["posthoc_decisions"]
    assert result["posthoc_only_decisions"] == result["live_only_decisions"] == 0
    assert result["reproduction_mismatches"] == 0
    # Event driven: later decisions carry the specialists their events do not affect.
    assert result["specialists_carried"] > 0


def test_a_snapshot_holds_nothing_known_after_its_instant():
    full = parse(b.raw(_launches()))
    at = full.launches[0].first_detected_at + timedelta(seconds=250)
    part = liveanalyst.truncate(full, at)
    assert part.exported_at == at and part.outcomes == ()
    assert all(o.known_at <= at for launch in part.launches for o in launch.observations)
    assert all(launch.first_detected_at <= at for launch in part.launches)
    assert len(part.launches) == 3  # the launch detected at 420 s is not known yet


def test_decisions_are_analytical_hash_chained_and_never_forwarded(tmp_path):
    root = _root(tmp_path)
    liveanalyst.simulate(_bundle_file(tmp_path), root, every=30.0)
    lines = _lines(root / "analysis" / "decisions.jsonl")
    previous = "GENESIS"
    for line in lines:
        assert line["previous"] == previous
        previous = line["hash"]
        record = line["record"]
        assert record["execution"] == "NOT_FORWARDED"
        assert record["trade_release"] == "NOT_GRANTED"
        assert record["analysis_latency_seconds"] >= 0
        # Decided no later than the snapshot it was analysed from.
        assert record["processed_at"] >= record["decision_at"]
    assert oct(os.stat(root / "analysis").st_mode & 0o777) == "0o700"


def test_a_forwarded_decision_stops_the_analyst(tmp_path, monkeypatch):
    analyst = liveanalyst.Analyst(_root(tmp_path), "test")
    analyst.open()
    record = {"decision_at": b.at(60), "execution": "FORWARDED", "agents": {}}
    with pytest.raises(liveanalyst.AnalystRefused):
        analyst._record(record, 1, parse(b.raw(_launches())).exported_at)


def test_the_analyst_never_resumes(tmp_path):
    root = _root(tmp_path)
    liveanalyst.Analyst(root, "test").open()
    with pytest.raises(liveanalyst.AnalystRefused):
        liveanalyst.Analyst(root, "test").open()
    loose = tmp_path / "loose"
    loose.mkdir(mode=0o755)
    with pytest.raises(liveanalyst.AnalystRefused):
        liveanalyst.Analyst(loose, "test").open()


def test_hypotheses_are_sealed_before_outcomes_and_evaluated_afterwards(tmp_path):
    launches = _launches()
    outcomes = [
        b.outcome(
            item["launch_id"],
            window,
            detected=detected,
            change="0.30",
            quality={"comparable": True},
        )
        for item, detected in zip(launches, (0, 40, 200, 420), strict=True)
        for window in (300, 900, 1800)
    ]
    path = _bundle_file(tmp_path, outcomes)
    root = _root(tmp_path)
    liveanalyst.simulate(path, root, every=30.0)
    hypotheses = _lines(root / "analysis" / "hypotheses.jsonl")
    assert hypotheses
    for line in hypotheses:
        record = line["record"]
        assert record["confidence"] == "UNCALIBRATED"
        assert record["invalidation"] and record["horizons_seconds"] == [300, 900, 1800]
        assert record["label"] == "HYPOTHETICAL_NOT_EXECUTABLE"
    # The final snapshot (with outcomes) appears only after the run.
    (root / "snapshots" / "bundle-00001.json").write_text(path.read_text())
    os.chmod(root / "snapshots" / "bundle-00001.json", 0o600)
    evaluation = liveanalyst.evaluate(root)
    assert evaluation["hypotheses"] == len(hypotheses)
    assert "no executable quote" in " ".join(evaluation["notes"])


def test_the_run_loop_stops_once_the_observer_is_final(tmp_path):
    root = _root(tmp_path)
    path = _bundle_file(tmp_path)
    (root / "snapshots" / "bundle-00001.json").write_text(path.read_text())
    (root / "observer-status.json").write_text(json.dumps({"final": True}))
    status = liveanalyst.run(root, "test", poll=0.01, idle_limit=5)
    assert status["stop_reason"] == "OBSERVER_FINAL"
    assert status["snapshots_processed"] == 1 and status["decisions"] > 0
    assert status["trade_release"] == "NOT_GRANTED"


def test_a_fixture_is_refused_at_intake_once_and_gets_no_hypothesis(tmp_path):
    launches = [dict(item, is_fixture=True) for item in _launches()]
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(b.raw(launches)))
    root = _root(tmp_path)
    result = liveanalyst.simulate(path, root, every=30.0)
    lines = _lines(root / "analysis" / "decisions.jsonl")
    assert len(lines) == 4  # one intake refusal per case, never re-analysed
    assert {line["record"]["primary_reason"] for line in lines} == {"FIXTURE_MARKET"}
    assert all(line["record"]["agents"] == {} for line in lines)
    assert result["hypotheses"] == 0
    assert not (root / "analysis" / "hypotheses.jsonl").exists()


def test_a_snapshot_cut_holds_no_late_evidence(tmp_path):
    result = liveanalyst.simulate(_bundle_file(tmp_path), _root(tmp_path), every=30.0)
    assert result["late_evidence"] == 0


def test_an_unreadable_final_snapshot_ends_the_analysis_as_a_failure(tmp_path):
    root = _root(tmp_path)
    broken = root / "snapshots" / "bundle-00001.json"
    broken.write_text("{not json")
    broken.chmod(0o600)
    (root / "observer-status.json").write_text(json.dumps({"final": True}))
    status = liveanalyst.run(root, "test", poll=0.01, idle_limit=5)
    assert status["stop_reason"] == "FINAL_SNAPSHOT_UNREADABLE"


def test_evidence_that_arrives_after_its_settled_instant_is_counted(tmp_path):
    full = parse(b.raw(_launches()))
    analyst = liveanalyst.Analyst(_root(tmp_path), "test", settle=timedelta(seconds=20))
    analyst.open()
    start = full.launches[0].first_detected_at
    first = liveanalyst.truncate(full, start + timedelta(seconds=150))
    # The first snapshot misses a read that was known at 90 s.
    late = full.launches[0].observations
    missing = next(
        o for o in late if o.kind == "CURVE_READ" and o.known_at > start + timedelta(seconds=80)
    )
    thinned = first.model_copy(
        update={
            "launches": tuple(
                launch.model_copy(
                    update={
                        "observations": tuple(
                            o for o in launch.observations if o is not missing and o != missing
                        )
                    }
                )
                for launch in first.launches
            )
        }
    )
    analyst.cycle(thinned, 1, wall=thinned.exported_at)
    analyst.cycle(liveanalyst.truncate(full, start + timedelta(seconds=210)), 2)
    assert analyst.counts["late_evidence"] == 1


def _wallet_bundle(tmp_path: Path, since: float | None) -> Path:
    wallet: dict[str, Any] = {"available": True, "checkpoints": [], "funding_edges": []}
    if since is not None:
        wallet["available_since"] = b.at(since)
    path = tmp_path / f"wallet-{since}.json"
    path.write_text(json.dumps(b.raw(_launches(), wallet=wallet)))
    return path


def test_a_wallet_memory_is_available_only_from_its_first_record(tmp_path):
    from src.offline.contract import load
    from src.offline.pointintime import Index

    bundle = load(_wallet_bundle(tmp_path, 300.0))
    index = Index(bundle)
    detected = min(item.first_detected_at for item in bundle.launches)
    assert not index.wallet_available(detected + timedelta(seconds=200))
    assert index.wallet_available(detected + timedelta(seconds=300))
    # A cut before it says the wallet memory was not there yet.
    assert not liveanalyst.truncate(bundle, detected + timedelta(seconds=299)).wallet.available
    assert liveanalyst.truncate(bundle, detected + timedelta(seconds=301)).wallet.available
    # A bundle without the field keeps its bundle-wide meaning (earlier exports).
    legacy = load(_wallet_bundle(tmp_path, None))
    assert Index(legacy).wallet_available(detected)


def test_decisions_before_the_wallet_memory_reproduce_after_it_arrives(tmp_path):
    """PILOT02's 3 508 mismatches: a wallet memory recorded mid-run changed every
    earlier decision on recompute. With its instant exported, they reproduce."""
    result = liveanalyst.simulate(_wallet_bundle(tmp_path, 300.0), _root(tmp_path), every=30.0)
    assert result["reproduction_mismatches"] == 0
    assert result["posthoc_decisions_reproduced"] == result["posthoc_decisions"] > 0


def test_the_latency_is_broken_down_by_its_parts(tmp_path):
    root = _root(tmp_path)
    result = liveanalyst.simulate(_bundle_file(tmp_path), root, every=30.0, settle=10.0)
    parts = result["latency_components_seconds"]
    assert {"settle", "cadence", "pickup", "compute"} <= set(parts)
    assert parts["settle"]["max"] == 10.0
    # The cadence part is bounded by the snapshot interval.
    assert parts["cadence"]["max"] <= 30.0
    decisions = _lines(root / "analysis" / "decisions.jsonl")
    breakdown = decisions[0]["record"]["latency_breakdown_seconds"]
    total = decisions[0]["record"]["analysis_latency_seconds"]
    assert abs(sum(breakdown.values()) - total) < 0.01
