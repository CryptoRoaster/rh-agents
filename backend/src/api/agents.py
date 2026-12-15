"""Read-only agent registry and offline-replay evidence.

GET only. The registry comes from `src.agents.registry`; offline runs from the
protected directory named by `AGENT_OFFLINE_EVIDENCE_DIR` (never the repository,
never a database). A run is served only after its manifest digests and its
decision chain verify; an unverifiable run is reported as such, not hidden.
Nothing here can start, stop or configure an agent.
"""

import hashlib
import json
import os
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from fastapi import APIRouter, HTTPException, Query

from src.agents.registry import AGENTS, AUXILIARY, TEN, definition, public
from src.offline import protected, store

EVIDENCE_ENV: Final = "AGENT_OFFLINE_EVIDENCE_DIR"
# Protected directory of the local model's offline validation (its `studies/`).
MODEL_EVIDENCE_ENV: Final = "AGENT_MODEL_EVIDENCE_DIR"
MODEL_NOT_RUN: Final = {
    "state": "NOT_RUN",
    "adapter": "DISABLED",
    "detail": "no verified local model validation is configured; no model takes part in "
    "any decision",
}
# An operator may pin the reference run; a request may name another one.
REFERENCE_ENV: Final = "AGENT_REFERENCE_RUN"
# Protected parent directory of continuous pilot runs (one subdirectory each).
PILOT_ENV: Final = "AGENT_PILOT_DIR"
PILOT_NONE: Final = {
    "state": "NONE",
    "detail": "no continuous pilot has run: nothing here is live",
    "trade_release": "NOT_GRANTED",
}
PILOT_STALE_SECONDS: Final = 60
PILOT_HISTORY: Final = 10
PILOT_RECENT: Final = 25
REFERENCE_RULE: Final = (
    "the newest data first (highest discovery schema, then the newest export), then the "
    "newest replay of it: verified, STRICT, kill switch off. A later replay of older "
    "data never displaces a run on newer data."
)
MAX_CASES: Final = 200

router = APIRouter(prefix="/api/agents")


def evidence_dir() -> Path | None:
    value = os.environ.get(EVIDENCE_ENV, "").strip()
    if not value:
        return None
    try:
        return store.root(value)
    except store.StoreRefused:
        return None


# Large enough for every run kept: a cache smaller than the run count would
# verify every hash chain again on every request.
@lru_cache(maxsize=1024)
def _integrity(base: str, run_id: str, manifest_digest: str) -> dict[str, Any]:
    # Keyed by the manifest's own content, so a changed run is verified again.
    return store.integrity(Path(base), run_id)


def warm() -> int:
    """Verify every run once, ahead of the first request; returns the run count."""
    base = evidence_dir()
    return 0 if base is None else len(_verified_runs(base))


def _verified_runs(base: Path) -> list[dict[str, Any]]:
    found = []
    for manifest in store.runs(base):
        run_id = manifest.get("run_id", "")
        integrity = _integrity(str(base), run_id, str(manifest.get("decisions_head")))
        found.append({**manifest, "integrity": integrity})
    return found


def _eligible(run: dict[str, Any]) -> bool:
    config = run.get("config") or {}
    return bool(
        run["integrity"].get("verified")
        and config.get("knowledge_mode") == "STRICT"
        and not config.get("kill_switch")
    )


def _data_key(run: dict[str, Any]) -> tuple[int, str, str]:
    bundle = run.get("bundle") or {}
    return (
        int(bundle.get("discovery_schema") or 0),
        str(bundle.get("exported_at") or ""),
        str(run.get("created_at") or ""),
    )


def _reference_run(
    base: Path | None, requested: str | None = None
) -> tuple[dict[str, Any] | None, str]:
    """The validation basis and how it was chosen: requested, configured or by rule.

    A requested run must exist and verify (any mode, so a reader can look at an
    ONCHAIN_RECONSTRUCTED or kill-switch run on purpose); otherwise 404/409. A
    configured run is used when it verifies. Otherwise the rule applies.
    """
    if base is None:
        return None, "NONE"
    runs = _verified_runs(base)
    if requested is not None:
        if not store.RUN_ID.fullmatch(requested):
            raise HTTPException(status_code=404, detail="Unknown offline run")
        found = next((run for run in runs if run.get("run_id") == requested), None)
        if found is None:
            raise HTTPException(status_code=404, detail="Unknown offline run")
        if not found["integrity"].get("verified"):
            raise HTTPException(status_code=409, detail="Offline run does not verify")
        chosen, how = found, "REQUESTED"
    else:
        pinned = os.environ.get(REFERENCE_ENV, "").strip()
        configured = next(
            (run for run in runs if pinned and run.get("run_id") == pinned and _eligible(run)),
            None,
        )
        eligible = [run for run in runs if _eligible(run)]
        if configured is not None:
            chosen, how = configured, "CONFIGURED"
        elif eligible:
            chosen, how = max(eligible, key=_data_key), "RULE"
        else:
            return None, "NONE"
    return {**chosen, "summary": store.load(base, chosen["run_id"], "summary.json")}, how


def _choice(run: dict[str, Any]) -> dict[str, Any]:
    """What a reader needs to pick a run: data, mode, code, evidence quality."""
    config = run.get("config") or {}
    bundle = run.get("bundle") or {}
    return {
        "run_id": run.get("run_id"),
        "created_at": run.get("created_at"),
        "code_version": run.get("code_version"),
        "pipeline": config.get("pipeline"),
        "knowledge_mode": config.get("knowledge_mode"),
        "kill_switch": bool(config.get("kill_switch")),
        "data": [item.get("label") for item in bundle.get("runs") or []],
        "discovery_schema": bundle.get("discovery_schema"),
        "exported_at": bundle.get("exported_at"),
        "decisions": (run.get("counts") or {}).get("decisions"),
        "verified": bool(run["integrity"].get("verified")),
        "eligible_as_reference": _eligible(run),
    }


@router.get("")
async def agents(
    run_id: str | None = Query(default=None, alias="run", max_length=80),
) -> dict[str, Any]:
    base = evidence_dir()
    run, how = _reference_run(base, run_id)
    return {
        "source": "backend registry (src/agents/registry.py)",
        "roles": list(TEN),
        "auxiliary": AUXILIARY,
        "agents": [public(item, run) for item in AGENTS],
        "offline_evidence": {
            "configured": base is not None,
            "reference_run": None if run is None else run["run_id"],
            "reference_selected_by": how,
            "reference_rule": REFERENCE_RULE,
            "runs": [] if base is None else [_choice(item) for item in _verified_runs(base)],
        },
        "live_activity": {
            "state": "NONE",
            "note": (
                "Das Cockpit startet und beobachtet keine Agenten; "
                "alle Befunde stammen aus Offline-Replays."
            ),
        },
    }


@router.get("/offline/runs")
async def offline_runs() -> dict[str, Any]:
    base = evidence_dir()
    if base is None:
        return {"configured": False, "runs": []}
    return {
        "configured": True,
        "runs": [
            {
                key: run.get(key)
                for key in (
                    "run_id",
                    "created_at",
                    "code_version",
                    "bundle",
                    "config",
                    "counts",
                    "execution",
                    "network",
                    "models",
                    "label",
                    "decisions_head",
                    "integrity",
                )
            }
            for run in _verified_runs(base)
        ],
    }


def _run(run_id: str) -> tuple[Path, dict[str, Any]]:
    base = evidence_dir()
    if base is None or not store.RUN_ID.fullmatch(run_id):
        raise HTTPException(status_code=404, detail="Unknown offline run")
    manifests = {item.get("run_id"): item for item in store.runs(base)}
    if run_id not in manifests:
        raise HTTPException(status_code=404, detail="Unknown offline run")
    return base, manifests[run_id]


@router.get("/offline/runs/{run_id}")
async def offline_run(run_id: str) -> dict[str, Any]:
    base, manifest = _run(run_id)
    integrity = _integrity(str(base), run_id, str(manifest.get("decisions_head")))
    if not integrity.get("verified"):
        return {"manifest": manifest, "integrity": integrity}
    return {
        "manifest": manifest,
        "integrity": integrity,
        "summary": store.load(base, run_id, "summary.json"),
        "evaluation": store.load(base, run_id, "evaluation.json"),
    }


@router.get("/offline/runs/{run_id}/cases")
async def offline_cases(
    run_id: str,
    disposition: str | None = Query(default=None, max_length=40),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=MAX_CASES),
) -> dict[str, Any]:
    base, manifest = _run(run_id)
    if not _integrity(str(base), run_id, str(manifest.get("decisions_head"))).get("verified"):
        raise HTTPException(status_code=409, detail="Offline run does not verify")
    cases: list[dict[str, Any]] = store.load(base, run_id, "cases.json")
    if disposition:
        cases = [item for item in cases if item["disposition"] == disposition]
    return {"total": len(cases), "offset": offset, "cases": cases[offset : offset + limit]}


@router.get("/offline/runs/{run_id}/decisions/{sequence}")
async def offline_decision(run_id: str, sequence: int) -> dict[str, Any]:
    base, manifest = _run(run_id)
    if not _integrity(str(base), run_id, str(manifest.get("decisions_head"))).get("verified"):
        raise HTTPException(status_code=409, detail="Offline run does not verify")
    entry = store.decision(base, run_id, sequence)
    if entry is None:
        raise HTTPException(status_code=404, detail="Unknown decision")
    return entry


def model_report() -> dict[str, Any]:
    """The newest sealed local model report, verified; never a substitute."""
    value = os.environ.get(MODEL_EVIDENCE_ENV, "").strip()
    if not value:
        return {**MODEL_NOT_RUN, "configured": False}
    try:
        folder = store.root(value) / "studies"
    except store.StoreRefused:
        return {**MODEL_NOT_RUN, "configured": False}
    files = sorted(folder.glob("local-model-report-*.json")) if folder.is_dir() else []
    if not files:
        return {**MODEL_NOT_RUN, "configured": True}
    newest = max(files, key=lambda path: path.stat().st_mtime)
    # Owner-only, as protected outputs are written: a report others could
    # rewrite is not served.
    if newest.stat().st_mode & 0o022:
        return {**MODEL_NOT_RUN, "configured": True, "state": "UNVERIFIED"}
    try:
        content = json.loads(newest.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {**MODEL_NOT_RUN, "configured": True, "state": "UNREADABLE"}
    if not isinstance(content, dict):
        return {**MODEL_NOT_RUN, "configured": True, "state": "UNREADABLE"}
    body = {k: v for k, v in content.items() if k not in {"content_sha256", "written_at"}}
    if protected.digest(body) != content.get("content_sha256"):
        return {**MODEL_NOT_RUN, "configured": True, "state": "UNVERIFIED"}
    return {
        "state": "EVALUATED_OFFLINE",
        "adapter": "DISABLED",
        "configured": True,
        # The seal detects accidental change; it is no signature. The file is
        # owner-only outside the repository.
        "integrity": "SEALED_DIGEST_MATCHES",
        "report_id": newest.stem,
        "written_at": content.get("written_at"),
        "report": body,
    }


def _owner_only(path: Path) -> bool:
    status = path.lstat()
    return status.st_uid == os.getuid() and not status.st_mode & 0o077


def _json(path: Path) -> dict[str, Any] | None:
    try:
        if not _owner_only(path):
            return None
        content = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return content if isinstance(content, dict) else None


def _chain(path: Path) -> tuple[list[dict[str, Any]], bool]:
    """The hash-chained lines of a pilot journal, and whether the chain verifies."""
    if not path.exists():
        return [], True  # nothing written yet: an empty chain
    try:
        if not _owner_only(path):
            return [], False
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return [], False
    records: list[dict[str, Any]] = []
    previous = "GENESIS"
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            return records, False
        if not isinstance(item, dict) or not isinstance(item.get("record"), dict):
            return records, False
        body = {"previous": item.get("previous"), "record": item.get("record")}
        expected = hashlib.sha256(
            json.dumps(body, sort_keys=True, default=str).encode()
        ).hexdigest()
        if item.get("previous") != previous or item.get("hash") != expected:
            return records, False
        previous = item["hash"]
        records.append(item["record"])
    return records, True


def _integrity_label(records: list[dict[str, Any]], ok: bool) -> str:
    return "UNVERIFIED" if not ok else "VERIFIED" if records else "EMPTY"


def _pilot_kind(observer: dict[str, Any]) -> str:
    return {"FIXTURE": "SYNTHETIC_FIXTURE", "LIVE_OBSERVE": "LIVE_OBSERVATION"}.get(
        str(observer.get("mode")), "UNKNOWN"
    )


def _trades_stored(observer: dict[str, Any]) -> int | None:
    report = (observer.get("depth") or {}).get("report") or {}
    value = report.get("trades_stored")
    return int(value) if isinstance(value, int) else None


def _pilot_summary(directory: Path) -> dict[str, Any]:
    """One pilot, as its own final or latest status says (history: never merged)."""
    observer = _json(directory / "observer-status.json")
    if observer is None:
        return {"pilot_id": directory.name, "state": "UNREADABLE"}
    ladder = observer.get("ladder") or {}
    helius = observer.get("helius") or {}
    stream = observer.get("pumpportal") or {}
    guard = stream.get("guard") or {}
    analysis = _json(directory / "analysis" / "status.json") or {}
    return {
        "pilot_id": directory.name,
        "kind": _pilot_kind(observer),
        "final": bool(observer.get("final")),
        "approval_key": observer.get("approval_key"),
        "run_id": observer.get("run_id"),
        "stop_reason": observer.get("stop_reason"),
        "written_at": observer.get("written_at"),
        "launches": int(ladder.get("launches") or 0),
        "helius_reserved_credits": int(helius.get("reserved_credits") or 0),
        "helius_attempts": int(helius.get("attempts") or 0),
        "ws_messages": int(guard.get("ws_messages") or 0),
        "ws_connections": int(guard.get("ws_connections") or 0),
        "reconnects": int(guard.get("reconnects") or 0),
        "stream_started_at": stream.get("stream_started_at"),
        "decisions": int(analysis.get("decisions") or 0),
        "hypotheses": int(analysis.get("hypotheses") or 0),
        # Decoded trades the depth collection stored (None: no depth report,
        # never zero for a run that could not say).
        "trades": _trades_stored(observer),
    }


def pilot_report(now: float | None = None) -> dict[str, Any]:
    """The newest continuous pilot, as its own files say; never a substitute."""
    value = os.environ.get(PILOT_ENV, "").strip()
    if not value:
        return {**PILOT_NONE, "configured": False}
    try:
        parent = store.root(value)
    except store.StoreRefused:
        return {**PILOT_NONE, "configured": False}
    # Only owner-only pilot directories compete for "newest": a foreign one never
    # hides the real pilot.
    runs = [
        item
        for item in parent.iterdir()
        if item.is_dir() and _owner_only(item) and (item / "observer-status.json").exists()
    ]
    if not runs:
        return {**PILOT_NONE, "configured": True}
    runs.sort(key=lambda item: (item / "observer-status.json").stat().st_mtime, reverse=True)
    newest = runs[0]
    history = [_pilot_summary(item) for item in runs[:PILOT_HISTORY]]
    observer = _json(newest / "observer-status.json")
    if observer is None:
        return {**PILOT_NONE, "configured": True, "state": "UNREADABLE"}
    age = (now or time.time()) - (newest / "observer-status.json").stat().st_mtime
    state = (
        "FINISHED"
        if observer.get("final")
        else "RUNNING"
        if age <= PILOT_STALE_SECONDS
        else "STALLED"
    )
    analysis = _json(newest / "analysis" / "status.json")
    decisions, decisions_ok = _chain(newest / "analysis" / "decisions.jsonl")
    hypotheses, hypotheses_ok = _chain(newest / "analysis" / "hypotheses.jsonl")
    # A finished analysis names its own totals: a journal cut short does not verify.
    if analysis is not None and analysis.get("final"):
        written = int(analysis.get("decisions") or 0) + sum(
            int(value) for value in (analysis.get("refused_at_intake") or {}).values()
        )
        decisions_ok = decisions_ok and written == len(decisions)
        hypotheses_ok = hypotheses_ok and int(analysis.get("hypotheses") or 0) == len(hypotheses)
    # Nothing unverified is served as content.
    if not decisions_ok:
        decisions = []
    if not hypotheses_ok:
        hypotheses = []
    signals: dict[str, int] = {}
    for item in hypotheses:
        key = f"{item.get('signal')}->{item.get('expected')}"
        signals[key] = signals.get(key, 0) + 1
    return {
        "state": state,
        "configured": True,
        "kind": _pilot_kind(observer),
        "pilot_id": newest.name,
        "history": history,
        "status_age_seconds": round(age, 1),
        "observer": observer,
        "analysis": analysis,
        "integrity": {
            "decisions_chain": _integrity_label(decisions, decisions_ok),
            "hypotheses_chain": _integrity_label(hypotheses, hypotheses_ok),
        },
        "recent_decisions": decisions[-PILOT_RECENT:][::-1],
        "hypotheses": {
            "registered": len(hypotheses),
            "by_signal": dict(sorted(signals.items())),
            "recent": hypotheses[-10:][::-1],
            "evaluation": _json(newest / "analysis" / "evaluation.json"),
        },
        "trade_release": "NOT_GRANTED",
    }


@router.get("/pilot")
async def pilot() -> dict[str, Any]:
    """The continuous pilot: live observation and its analysis, read from its files."""
    return pilot_report()


@router.get("/model-validation")
async def model_validation() -> dict[str, Any]:
    """The local model's offline validation per role (read-only; the adapter stays off)."""
    return model_report()


@router.get("/{name}")
async def agent(
    name: str, run_id: str | None = Query(default=None, alias="run", max_length=80)
) -> dict[str, Any]:
    item = definition(name.upper())
    if item is None:
        raise HTTPException(status_code=404, detail="Unknown agent role")
    run, how = _reference_run(evidence_dir(), run_id)
    return {**public(item, run), "reference_selected_by": how}
