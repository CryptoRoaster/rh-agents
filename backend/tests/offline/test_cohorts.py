"""Cohort comparison: membership from evidence, isolation, no lookahead, digests."""

import json
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from src.offline import cohorts, replay, store
from src.offline.contract import parse
from src.offline.pipeline import ReplayConfig
from src.offline.pointintime import KnowledgeMode, offsets
from tests.offline import builder as b
from tests.offline.test_evidence_gaps import Curve, window


def _followed_with_trades() -> dict[str, Any]:
    """Followed by the depth runner, trades received at 201 s and later."""
    curve = Curve().read(5)
    curve.trade(200, "BUY", "B1", 1_000_000_000).trade(220, "BUY", "B2", 1_000_000_000)
    depth = b.curve(250)
    depth["source"] = "solana_account_snapshots:DEPTH_CURVE:SYNTHETIC"
    return b.launch(
        "followed",
        observations=[
            b.claim(),
            b.mint(),
            b.finality(),
            b.score(),
            *curve.items,
            window(230, 0, 225),
            depth,
        ],
    )


def _raw(*, depth: bool = True, extra: str | None = None) -> dict[str, Any]:
    launches = [b.launch("plain", detected=10)]
    if depth:
        launches.append(_followed_with_trades())
    if extra:
        launches.append(b.launch(extra, detected=20))
    return b.raw(launches)


def _write(tmp_path: Path, name: str, raw: dict[str, Any]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(raw))
    return path


def _replay(bundle: Path, out: Path, **config: Any) -> dict[str, Any]:
    config.setdefault("evaluations", offsets((60, 360)))
    return replay.execute(bundle, out, ReplayConfig(**config), code_version="test")


def _pair(tmp_path: Path, **config: Any) -> tuple[Path, Path, str, str]:
    bundle = _write(tmp_path, "bundle.json", _raw())
    runs = tmp_path / "runs"
    first = _replay(bundle, runs, **config)
    time.sleep(1.1)  # run ids carry the second
    second = _replay(bundle, runs, **config)
    return bundle, runs, first["run_id"], second["run_id"]


def test_membership_is_read_from_evidence_and_named_retrospective() -> None:
    members = cohorts.membership(parse(_raw()))
    assert members["sizes"] == {
        "ALL": 2,
        "FOLLOWED": 1,
        "NOT_FOLLOWED": 1,
        "RUN_SYNTHETIC": 2,
        "WITH_TRADES": 1,
    }
    assert "never known to or used by a decision" in members["basis"]
    followed = members["launches"]["FOLLOWED"][0]
    assert members["evidence"][followed]["depth_reads"] == 1
    assert members["evidence"][followed]["trades"] == 2
    # Without any depth evidence the followed split does not exist at all,
    # instead of calling every launch "not followed".
    plain = cohorts.membership(parse(_raw(depth=False, extra="other")))
    assert "FOLLOWED" not in plain["sizes"] and "NOT_FOLLOWED" not in plain["sizes"]
    assert plain["depth_runner_present"] is False


def test_identical_runs_compare_without_change_and_digest_reproducibly(tmp_path: Path) -> None:
    bundle_path, runs, first, second = _pair(tmp_path)
    bundle = parse(json.loads(bundle_path.read_text()))
    result = cohorts.compare(bundle, runs, first, second)
    again = cohorts.compare(bundle, runs, first, second)
    assert result["content_sha256"] == again["content_sha256"]
    every = result["cohorts"]["ALL"]["all_offsets"]
    assert every["decisions"] == 4
    assert every["changed"]["decisions_with_any_verdict_change"] == 0
    assert every["changed"]["decisions_with_disposition_change"] == 0
    assert every["new"]["forwarded"] == 0
    assert every["new"]["executable"] == {"False": 4}
    assert set(result["cohorts"]["ALL"]["by_offset"]) == {"60", "360"}
    assert result["baseline"]["decisions_head"] == result["new"]["decisions_head"]
    assert result["cohorts"]["FOLLOWED"]["decisions"] == 2
    assert result["cohorts"]["NOT_FOLLOWED"]["decisions"] == 2


def test_trades_known_at_decision_never_looks_ahead(tmp_path: Path) -> None:
    bundle_path, runs, first, second = _pair(tmp_path)
    bundle = parse(json.loads(bundle_path.read_text()))
    result = cohorts.compare(bundle, runs, first, second)
    known = result["cohorts"]["TRADES_KNOWN_AT_DECISION"]
    # The first trade arrives at 201 s: the 60 s decision did not know it,
    # the 360 s decision did. The retrospective cohort holds both.
    assert known["decisions"] == 1
    assert known["by_offset"]["60"]["decisions"] == 0
    assert known["by_offset"]["360"]["decisions"] == 1
    assert result["cohorts"]["WITH_TRADES"]["decisions"] == 2


def test_runs_on_other_inputs_are_refused(tmp_path: Path) -> None:
    bundle_path, runs, first, _ = _pair(tmp_path)
    bundle = parse(json.loads(bundle_path.read_text()))
    onchain = _replay(bundle_path, runs, mode=KnowledgeMode.ONCHAIN_RECONSTRUCTED)
    with pytest.raises(cohorts.CohortRefused, match="knowledge_mode"):
        cohorts.compare(bundle, runs, first, onchain["run_id"])
    other_path = _write(tmp_path, "other.json", _raw(extra="third"))
    other = _replay(other_path, runs)
    with pytest.raises(cohorts.CohortRefused, match="not made from this bundle"):
        cohorts.compare(bundle, runs, first, other["run_id"])
    wider = _replay(bundle_path, runs, evaluations=offsets((60, 120)))
    with pytest.raises(cohorts.CohortRefused, match="evaluation_offsets_seconds"):
        cohorts.compare(bundle, runs, first, wider["run_id"])


def test_an_unverifiable_run_is_refused(tmp_path: Path) -> None:
    bundle_path, runs, first, second = _pair(tmp_path)
    (runs / second / "summary.json").write_text("{}")
    with pytest.raises(cohorts.CohortRefused, match="does not verify"):
        cohorts.compare(parse(json.loads(bundle_path.read_text())), runs, first, second)


def test_no_cohort_reaches_a_decision() -> None:
    # The decision path never imports the cohort module or reads a cohort.
    root = Path(__file__).resolve().parents[2] / "src"
    for folder in ("agents", "risk", "orchestration"):
        for path in (root / folder).rglob("*.py"):
            assert "cohort" not in path.read_text().lower(), path
    for name in ("pipeline", "pointintime", "evidence", "market", "flowscore", "consistency"):
        assert "cohort" not in (root / "offline" / f"{name}.py").read_text().lower(), name


def test_a_comparison_is_stored_owner_only_outside_the_repository(tmp_path: Path) -> None:
    bundle_path, runs, first, second = _pair(tmp_path)
    result = cohorts.compare(parse(json.loads(bundle_path.read_text())), runs, first, second)
    path = cohorts.save(tmp_path / "evaluations", result)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert cohorts.save(tmp_path / "evaluations", result) == path  # same content: kept
    stored = json.loads(path.read_text())
    assert stored["content_sha256"] == result["content_sha256"]
    with pytest.raises(store.StoreRefused):
        cohorts.save(store.REPOSITORY / "evaluations", result)


def test_the_cli_refuses_and_reports_without_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle_path, runs, first, second = _pair(tmp_path)
    args = ["--bundle", str(bundle_path), "--runs", str(runs), "--out", str(tmp_path / "ev")]
    assert cohorts.main([*args, "--baseline", first, "--new", second]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["sizes"]["FOLLOWED"] == 1
    assert cohorts.main([*args, "--baseline", "bad", "--new", second]) == 2
    assert "COHORTS_REFUSED" in capsys.readouterr().err
