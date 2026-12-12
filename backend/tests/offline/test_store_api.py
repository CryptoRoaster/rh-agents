"""Protected run storage, the post-seal outcome description and the read-only agents API."""

import json
import stat
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.api import agents as agents_api
from src.api.agents_app import create_app
from src.offline import evaluation, replay, store
from src.offline.pipeline import ReplayConfig, run
from tests.offline import builder as b


def _replay(tmp_path: Path, **config: Any) -> dict[str, Any]:
    launch = b.launch(
        "a", observations=[b.claim(), b.curve(), b.mint(), b.finality(), b.score(), b.holders(310)]
    )
    outcomes = [
        b.outcome(launch["launch_id"], 300, change="-0.60"),
        b.outcome(launch["launch_id"], 900, change="0.10", quality={"comparable": True}),
        b.outcome(launch["launch_id"], 1800, status="PENDING", change=None),
    ]
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(b.raw([launch, b.launch("b", detected=20)], outcomes=outcomes)))
    return replay.execute(path, tmp_path / "runs", ReplayConfig(**config), code_version="test")


def test_a_run_is_stored_protected_and_verifies(tmp_path: Path) -> None:
    outcome = _replay(tmp_path)
    target = Path(outcome["path"])
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    for item in target.iterdir():
        assert stat.S_IMODE(item.stat().st_mode) == 0o600
    report = store.integrity(tmp_path / "runs", outcome["run_id"])
    assert report == {
        "verified": True,
        "problems": [],
        "decisions": 4,
        "head": outcome["decisions_head"],
    }
    manifest = store.load(tmp_path / "runs", outcome["run_id"], "manifest.json")
    assert manifest["network"] == "LOCKED" and manifest["execution"]["forwarded"] == 0
    assert manifest["models"] == {"external_calls": 0, "test_doubles_used": 0}


def test_tampering_is_detected(tmp_path: Path) -> None:
    outcome = _replay(tmp_path)
    decisions = Path(outcome["path"]) / "decisions.jsonl"
    lines = decisions.read_text().splitlines()
    entry = json.loads(lines[0])
    entry["record"]["disposition"] = "APPROVED"
    lines[0] = json.dumps(entry)
    decisions.write_text("\n".join(lines) + "\n")
    report = store.integrity(tmp_path / "runs", outcome["run_id"])
    assert report["verified"] is False
    assert any("decisions.jsonl" in item for item in report["problems"])


def test_offline_evidence_never_goes_into_the_repository() -> None:
    with pytest.raises(store.StoreRefused):
        store.root(store.REPOSITORY / "runs")
    assert replay.main(["--bundle", "x", "--out", str(store.REPOSITORY / "runs")]) == 2


def test_outcomes_need_a_sealed_protocol_and_count_only_windows_still_ahead(tmp_path: Path) -> None:
    launch = b.launch("a")
    bundle = b.bundle(
        [launch],
        outcomes=[
            b.outcome(launch["launch_id"], 300, change="-0.60"),
            b.outcome(launch["launch_id"], 900, change="0.10", quality={"comparable": False}),
        ],
    )
    result = run(bundle)
    with pytest.raises(evaluation.NotSealed):
        evaluation.evaluate(bundle, result.records, sealed_head=None)
    described = evaluation.evaluate(bundle, result.records, sealed_head=result.log.head)
    rows = {(row["offset_seconds"], row["window_seconds"]): row for row in described["rows"]}
    assert rows[(60, 300)]["quality"] == {"UNASSESSED": 1}  # no stored DQ entry: labelled
    assert rows[(60, 300)]["drops_at_or_below_watch"] == 1
    assert rows[(60, 900)]["quality"] == {"NOT_COMPARABLE": 1}
    assert rows[(60, 900)]["price_change_samples"] == 0  # not comparable: not counted
    assert rows[(360, 300)]["elapsed_before_decision"] == 1  # due before the decision
    assert rows[(360, 300)]["price_change_samples"] == 0
    assert "not a realisable trading result" in described["label"]


def test_comparable_and_unassessed_windows_are_reported_apart(tmp_path: Path) -> None:
    # Three launches, the same 300 s window: one checked comparable, one never
    # assessed, one checked and found not comparable.
    launches = [b.launch(name) for name in ("a", "b", "c")]
    bundle = b.bundle(
        launches,
        outcomes=[
            b.outcome(launches[0]["launch_id"], 300, change="0.20", quality={"comparable": True}),
            b.outcome(launches[1]["launch_id"], 300, change="-0.70"),
            b.outcome(launches[2]["launch_id"], 300, change="5.00", quality={"comparable": False}),
        ],
    )
    result = run(bundle)
    described = evaluation.evaluate(bundle, result.records, sealed_head=result.log.head)
    assert described["evaluation_version"] == 2
    assert "NOT_COMPARABLE excluded" in described["price_basis"]
    row = next(
        item
        for item in described["rows"]
        if item["offset_seconds"] == 60 and item["window_seconds"] == 300
    )
    assert row["quality"] == {"COMPARABLE": 1, "NOT_COMPARABLE": 1, "UNASSESSED": 1}
    split = row["by_quality"]
    assert split["COMPARABLE"]["samples"] == 1 and split["COMPARABLE"]["median"] == "0.20"
    assert split["COMPARABLE"]["drops_at_or_below_watch"] == 0
    assert split["UNASSESSED"]["samples"] == 1 and split["UNASSESSED"]["median"] == "-0.70"
    assert split["UNASSESSED"]["drops_at_or_below_watch"] == 1
    assert set(split) == {"COMPARABLE", "UNASSESSED"}  # NOT_COMPARABLE is never described
    # The pooled figures are exactly the two groups together, nothing else.
    assert row["price_change_samples"] == 2
    assert row["drops_at_or_below_watch"] == 1
    assert row["price_change_median"] == str((Decimal("0.20") + Decimal("-0.70")) / 2)


def test_the_api_serves_registry_runs_cases_and_decisions_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = _replay(tmp_path)
    _replay(tmp_path, kill_switch=True)
    monkeypatch.setenv(agents_api.EVIDENCE_ENV, str(tmp_path / "runs"))
    client = TestClient(create_app())
    data = client.get("/api/agents").json()
    assert data["roles"] == list(agents_api.TEN) and len(data["agents"]) == 10
    assert (
        data["offline_evidence"]["reference_run"] == outcome["run_id"]
    )  # never the kill-switch run
    assert data["live_activity"]["state"] == "NONE"
    for agent in data["agents"]:
        assert agent["state"]["runtime"]["state"] == "NO_RUNTIME_EVIDENCE"
        assert agent["state"]["offline_validation"]["state"] == "OFFLINE_VALIDATED_REAL_DATA"
    runs = client.get("/api/agents/offline/runs").json()["runs"]
    assert len(runs) == 2 and all(item["integrity"]["verified"] for item in runs)
    detail = client.get(f"/api/agents/offline/runs/{outcome['run_id']}").json()
    assert detail["summary"]["decisions"] == 4 and detail["evaluation"]["rows"]
    cases = client.get(f"/api/agents/offline/runs/{outcome['run_id']}/cases?limit=1").json()
    assert cases["total"] == 4 and len(cases["cases"]) == 1
    one = client.get(f"/api/agents/offline/runs/{outcome['run_id']}/decisions/0").json()
    assert one["sequence"] == 0 and one["record"]["execution"] == "NOT_FORWARDED"
    assert client.get("/api/agents/atlas").json()["name"] == "ATLAS"
    assert client.get("/api/agents/EXECUTOR").status_code == 404
    assert client.get("/api/agents/offline/runs/../../etc").status_code == 404
    assert (
        client.get("/api/agents/offline/runs/20990101T000000Z-STRICT-00000000").status_code == 404
    )
    for method in ("post", "put", "delete", "patch"):
        assert getattr(client, method)("/api/agents").status_code == 405


def test_without_evidence_nothing_is_called_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(agents_api.EVIDENCE_ENV, raising=False)
    data = TestClient(create_app()).get("/api/agents").json()
    assert data["offline_evidence"] == {"configured": False, "reference_run": None}
    for agent in data["agents"]:
        assert agent["state"]["offline_validation"]["state"] == "NOT_VALIDATED"
        assert agent["state"]["implementation"]["state"] == "IMPLEMENTED"


def test_an_unverifiable_run_is_reported_and_its_cases_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = _replay(tmp_path)
    (Path(outcome["path"]) / "summary.json").write_text("{}")
    agents_api._integrity.cache_clear()
    monkeypatch.setenv(agents_api.EVIDENCE_ENV, str(tmp_path / "runs"))
    client = TestClient(create_app())
    assert client.get("/api/agents").json()["offline_evidence"]["reference_run"] is None
    detail = client.get(f"/api/agents/offline/runs/{outcome['run_id']}").json()
    assert detail["integrity"]["verified"] is False and "summary" not in detail
    assert client.get(f"/api/agents/offline/runs/{outcome['run_id']}/cases").status_code == 409
