"""Cohort comparison of two sealed offline runs on the same recorded bundle.

A cohort is a grouping for reading results, never an input to a decision.
Membership is taken from the bundle's own evidence after the fact (a launch
was followed by the depth runner, a launch had recorded trades) and is named
as such: nothing a decision could have known at its instant. The one
point-in-time grouping, "trades known at decision", counts only trades whose
receipt time is at or before the decision instant.

The comparison refuses runs that do not share the same bundle, knowledge mode
and offsets, and refuses unverified runs. It reports per cohort and offset how
dispositions, reasons, gates and agent verdicts moved from the baseline to the
new run, and the outcome description of both, split into comparable and
unassessed windows exactly as `evaluation` does. It never tunes anything: the
output is a description, digested so a re-run can show it is identical.
"""

import argparse
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from src.offline import evaluation, store
from src.offline.boundary import network_locked
from src.offline.contract import Bundle, BundleRefused, Launch, load

COHORTS_VERSION: Final = "offline-cohorts-v1"
DEPTH_MARK: Final = ":DEPTH_"
ROLES: Final = ("ORBIT", "VECTOR", "PULSE", "SIGNAL", "ATLAS", "ANCHOR", "FUSE")
MEMBERSHIP_BASIS: Final = (
    "retrospective: read from the whole recorded bundle after the run; a grouping for "
    "reading results, never known to or used by a decision"
)


class CohortRefused(ValueError):
    """The two runs cannot be compared on identical inputs."""


def _followed(launch: Launch) -> list[str]:
    return sorted(
        item.known_at.isoformat() for item in launch.observations if DEPTH_MARK in item.source
    )


def _trades(launch: Launch) -> list[datetime]:
    return sorted(item.known_at for item in launch.observations if item.kind == "TRADE")


def membership(bundle: Bundle) -> dict[str, Any]:
    """Which launches belong to which cohort, and the evidence that says so."""
    labels = {run.run_id: run.label for run in bundle.runs}
    depth_present = any(
        DEPTH_MARK in item.source for launch in bundle.launches for item in launch.observations
    )
    cohorts: dict[str, list[str]] = defaultdict(list)
    evidence: dict[str, dict[str, Any]] = {}
    for launch in bundle.launches:
        lid = launch.launch_id
        cohorts["ALL"].append(lid)
        cohorts[f"RUN_{labels.get(launch.run_id or '', 'UNLABELLED')}"].append(lid)
        followed = _followed(launch)
        trades = _trades(launch)
        if depth_present:
            cohorts["FOLLOWED" if followed else "NOT_FOLLOWED"].append(lid)
        if trades:
            cohorts["WITH_TRADES"].append(lid)
        evidence[lid] = {
            "depth_reads": len(followed),
            "first_depth_read_known_at": followed[0] if followed else None,
            "trades": len(trades),
            "first_trade_known_at": trades[0].isoformat() if trades else None,
        }
    return {
        "basis": MEMBERSHIP_BASIS,
        "rules": {
            "FOLLOWED": f"at least one observation whose source contains {DEPTH_MARK!r}",
            "NOT_FOLLOWED": "no such observation, in a bundle where the depth runner ran",
            "WITH_TRADES": "at least one recorded TRADE observation",
            "RUN_<label>": "the observation run the launch was detected in",
            "TRADES_KNOWN_AT_DECISION": (
                "point in time: decisions with at least one TRADE received at or before "
                "the decision instant"
            ),
        },
        "depth_runner_present": depth_present,
        "sizes": {name: len(ids) for name, ids in sorted(cohorts.items())},
        "launches": {name: sorted(ids) for name, ids in sorted(cohorts.items())},
        "evidence": evidence,
    }


def _records(base: Path, run_id: str) -> list[dict[str, Any]]:
    path = base / run_id / "decisions.jsonl"
    return [json.loads(line)["record"] for line in path.read_text().splitlines() if line]


def _verified(base: Path, run_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not store.RUN_ID.fullmatch(run_id):
        raise CohortRefused(f"Invalid run id {run_id!r}")
    report = store.integrity(base, run_id)
    if not report.get("verified"):
        raise CohortRefused(f"Run {run_id} does not verify: {report.get('problems')}")
    return store.load(base, run_id, "manifest.json"), _records(base, run_id)


def _same_inputs(bundle: Bundle, baseline: dict[str, Any], new: dict[str, Any]) -> None:
    for name, manifest in (("baseline", baseline), ("new", new)):
        if manifest["bundle"]["content_sha256"] != bundle.content_sha256:
            raise CohortRefused(f"The {name} run was not made from this bundle")
    keys = ("knowledge_mode", "evaluation_offsets_seconds", "kill_switch", "open_after_seconds")
    for key in keys:
        if baseline["config"].get(key) != new["config"].get(key):
            raise CohortRefused(f"The runs differ in {key}; inputs are not identical")


def _counts(values: Iterable[Any]) -> dict[str, int]:
    return dict(sorted(Counter(str(item) for item in values).items()))


def _moves(pairs: Iterable[tuple[Any, Any]]) -> dict[str, int]:
    return _counts(f"{a} -> {b}" for a, b in pairs if a != b)


def _verdicts(record: dict[str, Any]) -> dict[str, str]:
    return {role: item["verdict"] for role, item in record.get("agents", {}).items()}


def _codes(record: dict[str, Any], role: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    item = record.get("agents", {}).get(role, {})
    return tuple(sorted(item.get("reason_codes", []))), tuple(sorted(item.get("data_gaps", [])))


def _flow_coverage(record: dict[str, Any]) -> str:
    fuse = record.get("agents", {}).get("FUSE", {}).get("detail", {})
    value = fuse.get("flow_coverage")
    if isinstance(value, dict):
        return str(value.get("status", "NOT_RECORDED"))
    return "NOT_RECORDED" if value is None else str(value)


def _side(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "dispositions": _counts(item["disposition"] for item in records),
        "primary_reasons": _counts(item["primary_reason"] for item in records),
        "workflow": _counts(item.get("workflow", {}).get("status") for item in records),
        "commander": _counts(item.get("commander", {}).get("disposition") for item in records),
        "sentinel": _counts(item.get("sentinel", {}).get("outcome") for item in records),
        "risk_completeness": _counts(
            item.get("risk_request", {}).get("completeness") for item in records
        ),
        "executable": _counts(item.get("risk_request", {}).get("executable") for item in records),
        "forwarded": sum(1 for item in records if item.get("execution") != "NOT_FORWARDED"),
        "verdicts": {
            role: _counts(_verdicts(item).get(role, "ABSENT") for item in records) for role in ROLES
        },
        "flow_coverage": _counts(_flow_coverage(item) for item in records),
    }


def _trades_known(launch: Launch | None, decided: datetime) -> bool:
    return launch is not None and any(at <= decided for at in _trades(launch))


def _pair_key(record: dict[str, Any]) -> tuple[str, int]:
    return record["launch_id"], int(record["offset_seconds"])


def _compare_group(
    base_records: list[dict[str, Any]], new_records: list[dict[str, Any]]
) -> dict[str, Any]:
    old = {_pair_key(item): item for item in base_records}
    new = {_pair_key(item): item for item in new_records}
    if old.keys() != new.keys():
        raise CohortRefused("The runs did not decide the same launches at the same offsets")
    pairs = [(old[key], new[key]) for key in sorted(old)]
    changed_verdicts = {
        role: _moves(
            (_verdicts(a).get(role, "ABSENT"), _verdicts(b).get(role, "ABSENT")) for a, b in pairs
        )
        for role in ROLES
    }
    return {
        "decisions": len(pairs),
        "baseline": _side(base_records),
        "new": _side(new_records),
        "changed": {
            "disposition": _moves((a["disposition"], b["disposition"]) for a, b in pairs),
            "primary_reason": _moves((a["primary_reason"], b["primary_reason"]) for a, b in pairs),
            "sentinel": _moves(
                (a.get("sentinel", {}).get("outcome"), b.get("sentinel", {}).get("outcome"))
                for a, b in pairs
            ),
            "workflow": _moves(
                (a.get("workflow", {}).get("status"), b.get("workflow", {}).get("status"))
                for a, b in pairs
            ),
            "verdicts": {role: moves for role, moves in changed_verdicts.items() if moves},
            "reasons_or_gaps_changed": {
                role: sum(1 for a, b in pairs if _codes(a, role) != _codes(b, role))
                for role in ROLES
            },
            "decisions_with_any_verdict_change": sum(
                1 for a, b in pairs if _verdicts(a) != _verdicts(b)
            ),
            "decisions_with_disposition_change": sum(
                1 for a, b in pairs if a["disposition"] != b["disposition"]
            ),
        },
    }


def _outcomes(bundle: Bundle, records: list[dict[str, Any]], head: str) -> list[dict[str, Any]]:
    if not records:
        return []
    rows: list[dict[str, Any]] = evaluation.evaluate(bundle, records, sealed_head=head)["rows"]
    return rows


def compare(
    bundle: Bundle,
    base: Path,
    baseline_id: str,
    new_id: str,
    new_base: Path | None = None,
) -> dict[str, Any]:
    """The cohort comparison of two runs, deterministic for the same inputs.

    Both runs normally live in one directory; `new_base` names another one
    for the new run (a baseline kept where it was made).
    """
    base_manifest, base_records = _verified(base, baseline_id)
    new_manifest, new_records = _verified(new_base or base, new_id)
    _same_inputs(bundle, base_manifest, new_manifest)
    members = membership(bundle)
    launches = {item.launch_id: item for item in bundle.launches}
    groups: dict[str, set[str]] = {name: set(ids) for name, ids in members["launches"].items()}
    offsets = sorted({int(item["offset_seconds"]) for item in new_records})
    cohorts: dict[str, Any] = {}

    def selector(name: str) -> Any:
        if name == "TRADES_KNOWN_AT_DECISION":
            return lambda record: _trades_known(
                launches.get(record["launch_id"]),
                datetime.fromisoformat(record["decision_at"]),
            )
        ids = groups[name]
        return lambda record: record["launch_id"] in ids

    for name in [*sorted(groups), "TRADES_KNOWN_AT_DECISION"]:
        keep = selector(name)
        b_sel = [item for item in base_records if keep(item)]
        n_sel = [item for item in new_records if keep(item)]
        by_offset = {}
        for offset in offsets:
            b_off = [item for item in b_sel if int(item["offset_seconds"]) == offset]
            n_off = [item for item in n_sel if int(item["offset_seconds"]) == offset]
            by_offset[str(offset)] = _compare_group(b_off, n_off)
        cohorts[name] = {
            "launches": len({item["launch_id"] for item in n_sel}),
            "decisions": len(n_sel),
            "all_offsets": _compare_group(b_sel, n_sel),
            "by_offset": by_offset,
            "outcomes": {
                "baseline": _outcomes(bundle, b_sel, base_manifest["decisions_head"]),
                "new": _outcomes(bundle, n_sel, new_manifest["decisions_head"]),
                "note": (
                    "descriptive only, read after both protocols were sealed; COMPARABLE "
                    "and UNASSESSED windows are reported apart, NOT_COMPARABLE never "
                    "described; nothing here tunes a rule"
                ),
            },
        }
    content = {
        "format": "rh-agent-offline-cohorts-v1",
        "version": COHORTS_VERSION,
        "bundle": {
            "content_sha256": bundle.content_sha256,
            "runs": [run.label for run in bundle.runs],
            "launches": len(bundle.launches),
        },
        "knowledge_mode": new_manifest["config"]["knowledge_mode"],
        "offsets": offsets,
        "baseline": {
            "run_id": baseline_id,
            "code_version": base_manifest.get("code_version"),
            "pipeline": base_manifest["config"].get("pipeline"),
            "decisions_head": base_manifest["decisions_head"],
        },
        "new": {
            "run_id": new_id,
            "code_version": new_manifest.get("code_version"),
            "pipeline": new_manifest["config"].get("pipeline"),
            "decisions_head": new_manifest["decisions_head"],
        },
        "membership": {key: value for key, value in members.items() if key != "launches"},
        "cohorts": cohorts,
    }
    return {**content, "content_sha256": digest(content)}


def digest(content: dict[str, Any]) -> str:
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def save(out: Path, result: dict[str, Any]) -> Path:
    """Write one comparison, owner-only, never inside the repository."""
    target = store.root(out)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = (
        f"cohorts-{result['knowledge_mode']}-{result['bundle']['content_sha256'][:8]}-"
        f"{result['content_sha256'][:12]}.json"
    )
    path = target / name
    if path.exists():
        if (
            digest(
                {
                    k: v
                    for k, v in json.loads(path.read_text()).items()
                    if k not in {"content_sha256", "written_at"}
                }
            )
            != result["content_sha256"]
        ):
            raise CohortRefused(f"{path} exists with other content")
        return path
    stamped = {**result, "written_at": datetime.now(UTC).isoformat()}
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(stamped, indent=2, sort_keys=True, default=str) + "\n")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline cohort comparison of two sealed runs")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--runs", required=True, help="directory holding the baseline run")
    parser.add_argument("--new-runs", help="directory holding the new run (default: --runs)")
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        with network_locked():
            bundle = load(Path(args.bundle))
            result = compare(
                bundle,
                store.root(args.runs),
                args.baseline,
                args.new,
                None if args.new_runs is None else store.root(args.new_runs),
            )
            path = save(Path(args.out), result)
    except (BundleRefused, store.StoreRefused, CohortRefused) as error:
        print(f"COHORTS_REFUSED: {error}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "path": str(path),
                "content_sha256": result["content_sha256"],
                "sizes": result["membership"]["sizes"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
