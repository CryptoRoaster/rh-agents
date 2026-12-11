"""Protected offline run storage, outside the repository and the operative databases.

One directory per run (mode 0700, files 0600):

- `decisions.jsonl` — the LEDGER protocol (hash chain);
- `summary.json`    — counts per disposition, reason, role verdict and gap;
- `evaluation.json` — the post-seal outcome description;
- `cases.json`      — a bounded, compact index for the cockpit's case explorer;
- `manifest.json`   — written last: inputs, configuration, digests, counts.

A run without a manifest is incomplete and is never listed. Readers verify the
chain before serving a run's decisions.
"""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Final

from src.ledger.decisions import ChainBroken, read, verify

RUN_ID: Final = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[A-Z_]+-[0-9a-f]{8}$")
REPOSITORY: Final = Path(__file__).resolve().parents[3]


class StoreRefused(RuntimeError):
    pass


def _write(path: Path, text: str) -> str:
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    os.replace(temporary, path)
    return hashlib.sha256(text.encode()).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def root(value: str | Path) -> Path:
    path = Path(value).expanduser().resolve()
    if path == REPOSITORY or REPOSITORY in path.parents:
        raise StoreRefused("Offline evidence is operational data; keep it outside the repository")
    return path


def case_index(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "sequence": number,
            "case_id": record["case_id"],
            "launch_id": record["launch_id"],
            "run_label": record.get("run_label"),
            "offset_seconds": record["offset_seconds"],
            "decision_at": record["decision_at"],
            "disposition": record["disposition"],
            "primary_reason": record["primary_reason"],
            "workflow_status": record.get("workflow", {}).get("status"),
            "verdicts": {role: item["verdict"] for role, item in record.get("agents", {}).items()},
        }
        for number, record in enumerate(records)
    ]


def save(
    base: Path,
    run_id: str,
    *,
    lines: list[str],
    head: str,
    summary: dict[str, Any],
    evaluation: dict[str, Any],
    cases: list[dict[str, Any]],
    manifest: dict[str, Any],
) -> Path:
    if not RUN_ID.fullmatch(run_id):
        raise StoreRefused(f"Invalid run id {run_id!r}")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = base / run_id
    target.mkdir(mode=0o700)
    digests = {
        "decisions.jsonl": _write(target / "decisions.jsonl", "\n".join(lines) + "\n"),
        "summary.json": _write(target / "summary.json", _json(summary)),
        "evaluation.json": _write(target / "evaluation.json", _json(evaluation)),
        "cases.json": _write(target / "cases.json", _json(cases)),
    }
    _write(
        target / "manifest.json",
        _json({**manifest, "run_id": run_id, "decisions_head": head, "files": digests}),
    )
    return target


def runs(base: Path) -> list[dict[str, Any]]:
    if not base.is_dir():
        return []
    found = []
    for item in sorted(base.iterdir(), reverse=True):
        if not RUN_ID.fullmatch(item.name) or not (item / "manifest.json").is_file():
            continue
        try:
            found.append(json.loads((item / "manifest.json").read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    return found


def load(base: Path, run_id: str, name: str) -> Any:
    if not RUN_ID.fullmatch(run_id) or name not in {
        "summary.json",
        "evaluation.json",
        "cases.json",
        "manifest.json",
    }:
        raise StoreRefused("Unknown run or file")
    return json.loads((base / run_id / name).read_text())


def integrity(base: Path, run_id: str) -> dict[str, Any]:
    """Verify every file digest and the decision chain against the manifest."""
    manifest = load(base, run_id, "manifest.json")
    problems = []
    for name, expected in manifest.get("files", {}).items():
        actual = hashlib.sha256((base / run_id / name).read_bytes()).hexdigest()
        if actual != expected:
            problems.append(f"{name}: digest mismatch")
    try:
        count, head = verify(read(base / run_id / "decisions.jsonl"))
    except ChainBroken as error:
        return {"verified": False, "problems": [*problems, str(error)]}
    if head != manifest.get("decisions_head"):
        problems.append("decision head differs from manifest")
    if count != manifest.get("counts", {}).get("decisions"):
        problems.append("decision count differs from manifest")
    return {"verified": not problems, "problems": problems, "decisions": count, "head": head}


def decision(base: Path, run_id: str, sequence: int) -> dict[str, Any] | None:
    if not RUN_ID.fullmatch(run_id) or sequence < 0:
        return None
    with (base / run_id / "decisions.jsonl").open() as handle:
        for number, line in enumerate(handle):
            if number == sequence:
                entry: dict[str, Any] = json.loads(line)
                return entry
    return None
