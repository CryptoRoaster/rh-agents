"""Read-only agent registry and offline-replay evidence.

GET only. The registry comes from `src.agents.registry`; offline runs from the
protected directory named by `AGENT_OFFLINE_EVIDENCE_DIR` (never the repository,
never a database). A run is served only after its manifest digests and its
decision chain verify; an unverifiable run is reported as such, not hidden.
Nothing here can start, stop or configure an agent.
"""

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from fastapi import APIRouter, HTTPException, Query

from src.agents.registry import AGENTS, AUXILIARY, TEN, definition, public
from src.offline import store

EVIDENCE_ENV: Final = "AGENT_OFFLINE_EVIDENCE_DIR"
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


@lru_cache(maxsize=32)
def _integrity(base: str, run_id: str, manifest_digest: str) -> dict[str, Any]:
    # Keyed by the manifest's own content, so a changed run is verified again.
    return store.integrity(Path(base), run_id)


def _verified_runs(base: Path) -> list[dict[str, Any]]:
    found = []
    for manifest in store.runs(base):
        run_id = manifest.get("run_id", "")
        integrity = _integrity(str(base), run_id, str(manifest.get("decisions_head")))
        found.append({**manifest, "integrity": integrity})
    return found


def _reference_run(base: Path | None) -> dict[str, Any] | None:
    """The newest verified STRICT run without the kill switch: the validation basis."""
    if base is None:
        return None
    for run in _verified_runs(base):
        config = run.get("config") or {}
        if (
            run["integrity"].get("verified")
            and config.get("knowledge_mode") == "STRICT"
            and not config.get("kill_switch")
        ):
            return {**run, "summary": store.load(base, run["run_id"], "summary.json")}
    return None


@router.get("")
async def agents() -> dict[str, Any]:
    base = evidence_dir()
    run = _reference_run(base)
    return {
        "source": "backend registry (src/agents/registry.py)",
        "roles": list(TEN),
        "auxiliary": AUXILIARY,
        "agents": [public(item, run) for item in AGENTS],
        "offline_evidence": {
            "configured": base is not None,
            "reference_run": None if run is None else run["run_id"],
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


@router.get("/{name}")
async def agent(name: str) -> dict[str, Any]:
    item = definition(name.upper())
    if item is None:
        raise HTTPException(status_code=404, detail="Unknown agent role")
    return public(item, _reference_run(evidence_dir()))
