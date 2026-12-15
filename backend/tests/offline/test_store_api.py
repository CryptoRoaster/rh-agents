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
from src.offline import evaluation, pipeline, replay, store
from src.offline.pipeline import ReplayConfig, run
from src.offline.pointintime import KnowledgeMode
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
    evidence = data["offline_evidence"]
    assert evidence["configured"] is False and evidence["reference_run"] is None
    assert evidence["reference_selected_by"] == "NONE" and evidence["runs"] == []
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


def _replay_data(
    tmp_path: Path, name: str, *, schema: int, exported: float, **config: Any
) -> dict[str, Any]:
    """A replay of a bundle with its own discovery schema and export time."""
    from src.offline.contract import content_digest

    raw = b.raw([b.launch(name)])
    content = {k: v for k, v in raw.items() if k not in {"exported_at", "content_sha256"}}
    content["source"] = {**content["source"], "discovery_schema": schema}
    data = {**content, "exported_at": b.at(exported), "content_sha256": content_digest(content)}
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(data))
    return replay.execute(path, tmp_path / "runs", ReplayConfig(**config), code_version="test")


def test_a_later_replay_of_older_data_never_displaces_the_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    newer = _replay_data(tmp_path, "live04", schema=4, exported=90_000)
    time.sleep(1.1)  # run ids carry the second: the older data is replayed later
    older = _replay_data(tmp_path, "live0203", schema=3, exported=10_000)
    onchain = _replay_data(
        tmp_path, "live04b", schema=4, exported=90_000, mode=KnowledgeMode.ONCHAIN_RECONSTRUCTED
    )
    agents_api._integrity.cache_clear()
    monkeypatch.setenv(agents_api.EVIDENCE_ENV, str(tmp_path / "runs"))
    monkeypatch.delenv(agents_api.REFERENCE_ENV, raising=False)
    client = TestClient(create_app())
    evidence = client.get("/api/agents").json()["offline_evidence"]
    assert evidence["reference_run"] == newer["run_id"]
    assert evidence["reference_selected_by"] == "RULE"
    listed = {item["run_id"]: item for item in evidence["runs"]}
    assert set(listed) == {newer["run_id"], older["run_id"], onchain["run_id"]}
    assert listed[onchain["run_id"]]["eligible_as_reference"] is False
    assert listed[newer["run_id"]]["discovery_schema"] == 4
    assert listed[newer["run_id"]]["pipeline"] == pipeline.PIPELINE_VERSION == "offline-pipeline-v5"

    # A reader may pick any verified run, also a reconstruction, on purpose.
    picked = client.get("/api/agents", params={"run": older["run_id"]}).json()
    assert picked["offline_evidence"]["reference_run"] == older["run_id"]
    assert picked["offline_evidence"]["reference_selected_by"] == "REQUESTED"
    one = client.get("/api/agents/orbit", params={"run": onchain["run_id"]}).json()
    assert one["reference_selected_by"] == "REQUESTED"
    assert one["state"]["offline_validation"]["knowledge_mode"] == "ONCHAIN_RECONSTRUCTED"
    assert client.get("/api/agents", params={"run": "nope"}).status_code == 404
    assert (
        client.get("/api/agents", params={"run": "20990101T000000Z-STRICT-00000000"}).status_code
        == 404
    )

    # An operator pin wins over the rule, but only for an eligible run.
    monkeypatch.setenv(agents_api.REFERENCE_ENV, older["run_id"])
    pinned = client.get("/api/agents").json()["offline_evidence"]
    assert (pinned["reference_run"], pinned["reference_selected_by"]) == (
        older["run_id"],
        "CONFIGURED",
    )
    monkeypatch.setenv(agents_api.REFERENCE_ENV, onchain["run_id"])
    assert client.get("/api/agents").json()["offline_evidence"]["reference_run"] == newer["run_id"]


def test_the_model_validation_is_served_only_sealed_and_never_switches_anything_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.offline import protected

    client = TestClient(create_app())
    monkeypatch.delenv(agents_api.MODEL_EVIDENCE_ENV, raising=False)
    off = client.get("/api/agents/model-validation").json()
    assert off["state"] == "NOT_RUN" and off["adapter"] == "DISABLED"
    monkeypatch.setenv(agents_api.MODEL_EVIDENCE_ENV, str(tmp_path))
    assert client.get("/api/agents/model-validation").json()["state"] == "NOT_RUN"
    # SYNTHETIC report: exercises sealing, not a real evaluation.
    path = protected.write(tmp_path, "local-model-report", {"version": "x", "roles": {}})
    served = client.get("/api/agents/model-validation").json()
    assert served["state"] == "EVALUATED_OFFLINE" and served["adapter"] == "DISABLED"
    assert served["integrity"] == "SEALED_DIGEST_MATCHES"
    assert served["report"] == {"version": "x", "roles": {}}
    content = json.loads(path.read_text())
    content["roles"] = {"FUSE": {"model_added_value": "DEMONSTRATED"}}
    path.chmod(0o600)
    path.write_text(json.dumps(content))
    tampered = client.get("/api/agents/model-validation").json()
    assert tampered["state"] == "UNVERIFIED" and "report" not in tampered
    for method in ("post", "put", "delete", "patch"):
        assert getattr(client, method)("/api/agents/model-validation").status_code == 405


def test_a_shared_or_malformed_model_report_is_not_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.offline import protected

    monkeypatch.setenv(agents_api.MODEL_EVIDENCE_ENV, str(tmp_path))
    client = TestClient(create_app())
    path = protected.write(tmp_path, "local-model-report", {"version": "x"})
    path.chmod(0o620)
    assert client.get("/api/agents/model-validation").json()["state"] == "UNVERIFIED"
    path.chmod(0o600)
    path.write_text("[1, 2]")
    assert client.get("/api/agents/model-validation").json()["state"] == "UNREADABLE"
    path.write_bytes(b"\xff\xfe")
    assert client.get("/api/agents/model-validation").json()["state"] == "UNREADABLE"


def test_the_registry_verifies_every_run_once_ahead_of_the_first_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replay(tmp_path)
    _replay(tmp_path, kill_switch=True)
    monkeypatch.setenv(agents_api.EVIDENCE_ENV, str(tmp_path / "runs"))
    agents_api._integrity.cache_clear()
    assert agents_api.warm() == 2
    before = agents_api._integrity.cache_info()
    TestClient(create_app()).get("/api/agents")
    after = agents_api._integrity.cache_info()
    assert after.misses == before.misses and after.hits > before.hits
    monkeypatch.delenv(agents_api.EVIDENCE_ENV)
    assert agents_api.warm() == 0


# -- the continuous pilot -------------------------------------------------------------


def _pilot(parent: Path, name: str = "pilot-1", *, final: bool = True) -> Path:
    from src.offline import liveanalyst

    parent.mkdir(mode=0o700, exist_ok=True)
    root = parent / name
    root.mkdir(mode=0o700)
    status = root / "observer-status.json"
    status.write_text(
        json.dumps(
            {
                "mode": "FIXTURE",
                "final": final,
                "written_at": b.at(300),
                "ladder": {"launches": 3, "stages": {"RELEASED": 3}},
                "trade_release": "NOT_GRANTED",
            }
        )
    )
    status.chmod(0o600)
    (root / "analysis").mkdir(mode=0o700)
    head = "GENESIS"
    for number in range(3):
        head = liveanalyst._append(
            root / "analysis" / "decisions.jsonl",
            {"decision_at": b.at(60 + number), "agents": {"PULSE": {"verdict": "NOT_TRIGGERED"}}},
            head,
        )
    return root


def test_no_pilot_is_reported_as_none(monkeypatch):
    monkeypatch.delenv(agents_api.PILOT_ENV, raising=False)
    data = TestClient(create_app()).get("/api/agents/pilot").json()
    assert data["state"] == "NONE" and data["trade_release"] == "NOT_GRANTED"


def test_a_finished_fixture_pilot_is_served_as_synthetic(tmp_path, monkeypatch):
    _pilot(tmp_path / "pilots")
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    data = TestClient(create_app()).get("/api/agents/pilot").json()
    assert data["state"] == "FINISHED"
    assert data["kind"] == "SYNTHETIC_FIXTURE"
    assert data["integrity"]["decisions_chain"] == "VERIFIED"
    assert data["integrity"]["hypotheses_chain"] == "EMPTY"
    assert len(data["recent_decisions"]) == 3
    assert data["recent_decisions"][0]["decision_at"] == b.at(62)  # newest first


def test_a_tampered_or_shared_pilot_is_not_served_as_verified(tmp_path, monkeypatch):
    root = _pilot(tmp_path / "pilots")
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    journal = root / "analysis" / "decisions.jsonl"
    lines = journal.read_text().splitlines()
    lines[1] = lines[1].replace("NOT_TRIGGERED", "TRIGGERED")
    journal.write_text("\n".join(lines) + "\n")
    data = TestClient(create_app()).get("/api/agents/pilot").json()
    assert data["integrity"]["decisions_chain"] == "UNVERIFIED"
    assert data["recent_decisions"] == []  # nothing unverified is served
    (root / "observer-status.json").chmod(0o644)
    data = TestClient(create_app()).get("/api/agents/pilot").json()
    assert data["state"] == "UNREADABLE"


def test_a_pilot_without_fresh_status_is_stalled_not_running(tmp_path, monkeypatch):
    root = _pilot(tmp_path / "pilots", final=False)
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    status = root / "observer-status.json"
    assert agents_api.pilot_report(now=status.stat().st_mtime + 5)["state"] == "RUNNING"
    assert agents_api.pilot_report(now=status.stat().st_mtime + 600)["state"] == "STALLED"


def test_the_pilot_endpoint_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path))
    client = TestClient(create_app())
    for method in ("post", "put", "delete", "patch"):
        assert getattr(client, method)("/api/agents/pilot").status_code == 405


def test_a_pilot_journal_cut_short_or_malformed_does_not_verify(tmp_path, monkeypatch):
    root = _pilot(tmp_path / "pilots")
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    status = root / "analysis" / "status.json"
    status.write_text(json.dumps({"final": True, "decisions": 4, "hypotheses": 0}))
    status.chmod(0o600)
    data = TestClient(create_app()).get("/api/agents/pilot").json()
    assert data["integrity"]["decisions_chain"] == "UNVERIFIED"  # 3 lines, 4 claimed
    status.write_text(json.dumps({"final": True, "decisions": 3, "hypotheses": 0}))
    assert agents_api.pilot_report()["integrity"]["decisions_chain"] == "VERIFIED"
    with (root / "analysis" / "decisions.jsonl").open("a") as handle:
        handle.write("[]\n")
    assert agents_api.pilot_report()["integrity"]["decisions_chain"] == "UNVERIFIED"


def test_a_pilot_of_unknown_mode_is_never_shown_as_live(tmp_path, monkeypatch):
    root = _pilot(tmp_path / "pilots")
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    status = root / "observer-status.json"
    status.write_text(json.dumps({"final": True, "written_at": b.at(300)}))
    assert agents_api.pilot_report()["kind"] == "UNKNOWN"


def test_a_foreign_directory_never_hides_the_pilot(tmp_path, monkeypatch):
    _pilot(tmp_path / "pilots")
    foreign = tmp_path / "pilots" / "zz-foreign"
    foreign.mkdir(mode=0o755)
    (foreign / "observer-status.json").write_text("{}")
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    assert agents_api.pilot_report()["pilot_id"] == "pilot-1"


def test_an_earlier_pilot_stays_in_the_history_beside_the_newest(tmp_path, monkeypatch):
    import os

    first = _pilot(tmp_path / "pilots", "pilot01")
    status = first / "observer-status.json"
    status.write_text(
        json.dumps(
            {
                "mode": "LIVE_OBSERVE",
                "final": True,
                "approval_key": "RH_SOLANA_CONTINUOUS_PILOT_01",
                "stop_reason": "BUDGET_EXHAUSTED:RECONNECTS_EXHAUSTED",
                "ladder": {"launches": 0},
                "pumpportal": {"guard": {"ws_messages": 0, "ws_connections": 21}},
            }
        )
    )
    os.utime(status, (1_000, 1_000))
    second = _pilot(tmp_path / "pilots", "pilot02", final=False)
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    data = agents_api.pilot_report()
    assert data["pilot_id"] == "pilot02"  # the newest in detail
    assert [item["pilot_id"] for item in data["history"]] == ["pilot02", "pilot01"]
    earlier = data["history"][1]
    assert earlier["kind"] == "LIVE_OBSERVATION" and earlier["final"]
    assert earlier["stop_reason"] == "BUDGET_EXHAUSTED:RECONNECTS_EXHAUSTED"
    assert (earlier["launches"], earlier["ws_messages"], earlier["ws_connections"]) == (0, 0, 21)
    assert second.exists()


def test_the_history_names_decoded_trades_and_none_when_unreported(tmp_path, monkeypatch):
    import os

    first = _pilot(tmp_path / "pilots", "pilot02")
    status = first / "observer-status.json"
    status.write_text(
        json.dumps(
            {
                "mode": "LIVE_OBSERVE",
                "final": True,
                "ladder": {"launches": 391},
                "depth": {"report": {"trades_stored": 0}},
            }
        )
    )
    os.utime(status, (1_000, 1_000))
    second = _pilot(tmp_path / "pilots", "pilot03")
    os.utime(second / "observer-status.json", (2_000, 2_000))
    monkeypatch.setenv(agents_api.PILOT_ENV, str(tmp_path / "pilots"))
    history = {item["pilot_id"]: item for item in agents_api.pilot_report()["history"]}
    assert history["pilot02"]["trades"] == 0  # reported: zero decoded trades
    assert history["pilot03"]["trades"] is None  # no depth report: unknown, never zero
