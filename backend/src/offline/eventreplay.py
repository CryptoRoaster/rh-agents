"""Run the event-driven replay and compare it with the fixed-offset baseline.

    uv run python -m src.offline.eventreplay --bundle <protected>/live05.json \
        --out <protected dir> [--mode STRICT] [--debounce 15] \
        [--baseline-offsets 60,120,240,360,600,900,1200,1800]

Three replays of the same bundle, network locked:

1. the event schedule with carried findings (`events.build`), stored as a run
   (`<stamp>-STRICT_EVENTS-<head>`);
2. the same instants with every specialist recomputed (`events.full`): the
   carried findings must equal the recomputed ones, else the dependency map
   is wrong; every difference is counted per role;
3. the fixed offsets, the existing baseline.

The study (counts only, no address) is written owner-only outside the
repository. Coverage is coverage: a role judging more often is not shown to
judge better by this comparison.
"""

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from src.offline import events, pipeline, pointintime, protected, replay, store
from src.offline.boundary import network_locked
from src.offline.contract import BundleRefused, load
from src.offline.pointintime import KnowledgeMode

STUDY_VERSION: Final = "offline-event-study-v1"
BASELINE: Final = (60, 120, 240, 360, 600, 900, 1200, 1800)


def _key(record: dict[str, Any]) -> tuple[str, float]:
    return record["case_id"], float(record["offset_seconds"])


def _role_view(record: dict[str, Any], role: str) -> tuple[Any, ...]:
    finding = (record.get("agents") or {}).get(role) or {}
    judged = ((record.get("analysis") or {}).get("roles") or {}).get(role) or {}
    return (
        finding.get("verdict"),
        tuple(finding.get("reason_codes") or ()),
        tuple(finding.get("data_gaps") or ()),
        judged.get("status"),
        judged.get("judgement"),
    )


def equivalence(carried: list[dict[str, Any]], recomputed: list[dict[str, Any]]) -> dict[str, Any]:
    """Per role: decisions whose carried finding differs from the recomputed one."""
    by_key = {_key(record): record for record in recomputed}
    differ = {role: 0 for role in pipeline.SPECIALISTS}
    downstream = 0
    compared = 0
    for record in carried:
        other = by_key.get(_key(record))
        if other is None or "agents" not in record:
            continue
        compared += 1
        for role in pipeline.SPECIALISTS:
            if _role_view(record, role) != _role_view(other, role):
                differ[role] += 1
        if (record["disposition"], record["sentinel"]["reason_codes"]) != (
            other["disposition"],
            other["sentinel"]["reason_codes"],
        ):
            downstream += 1
    return {
        "decisions_compared": compared,
        "specialist_differences": differ,
        "disposition_or_sentinel_differences": downstream,
        "equivalent": not any(differ.values()) and downstream == 0,
    }


def coverage(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Usable operational verdicts and assessed analytical judgements, per decision and case."""
    summary = pipeline.summary(records)
    totals: Counter[str] = Counter()
    for item in summary["dispositions_by_offset"].values():
        totals.update(item)
    cases: dict[str, dict[str, set[str]]] = {"operational": {}, "analytical": {}}
    for record in records:
        agents = record.get("agents") or {}
        for role, finding in agents.items():
            if finding["verdict"] in pipeline.USABLE.get(role, ()):
                cases["operational"].setdefault(role, set()).add(record["case_id"])
        for role, item in ((record.get("analysis") or {}).get("roles") or {}).items():
            if item["status"] == "ASSESSED":
                cases["analytical"].setdefault(role, set()).add(record["case_id"])
    return {
        "decisions": summary["decisions"],
        "cases": summary["cases"],
        "operational_usable": summary["agent_usable"],
        "operational_usable_cases": {k: len(v) for k, v in sorted(cases["operational"].items())},
        "analytical_assessed": {
            role: value["assessed"] for role, value in summary["analysis"]["roles"].items()
        },
        "analytical_assessed_cases": {k: len(v) for k, v in sorted(cases["analytical"].items())},
        "vector_verdicts": summary["agent_verdicts"].get("VECTOR", {}),
        "dispositions": dict(sorted(totals.items())),
        "executions_forwarded": summary["executions_forwarded"],
        "time_share": time_share(records),
    }


def time_share(records: list[dict[str, Any]], horizon: float = 1830.0) -> dict[str, Any]:
    """Share of case time (opening to `horizon`) during which the newest decision held a
    usable operational verdict / an assessed analytical judgement, per role."""
    by_case: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if "agents" in record:
            by_case.setdefault(record["case_id"], []).append(record)
    total = 0.0
    operational: dict[str, float] = {}
    analytical: dict[str, float] = {}
    for items in by_case.values():
        items.sort(key=lambda record: float(record["offset_seconds"]))
        starts = [float(record["offset_seconds"]) for record in items]
        total += max(horizon - starts[0], 0.0)
        for record, start, end in zip(items, starts, [*starts[1:], horizon], strict=True):
            held = max(min(end, horizon) - start, 0.0)
            for role, finding in record["agents"].items():
                if finding["verdict"] in pipeline.USABLE.get(role, ()):
                    operational[role] = operational.get(role, 0.0) + held
            for role, item in ((record.get("analysis") or {}).get("roles") or {}).items():
                if item["status"] == "ASSESSED":
                    analytical[role] = analytical.get(role, 0.0) + held
    return {
        "case_seconds": round(total, 3),
        "operational_usable": {k: round(v / total, 4) for k, v in sorted(operational.items())}
        if total
        else {},
        "analytical_assessed": {k: round(v / total, 4) for k, v in sorted(analytical.items())}
        if total
        else {},
        "label": "share of observed case time with a current judgement; not correctness",
    }


def _work(records: list[dict[str, Any]]) -> dict[str, int]:
    recomputed = sum(
        len((record.get("trigger") or {}).get("recomputed") or []) for record in records
    )
    carried = sum(len((record.get("trigger") or {}).get("carried") or {}) for record in records)
    return {
        "specialist_evaluations_computed": recomputed,
        "specialist_evaluations_carried": carried,
    }


def study(
    bundle_path: Path,
    out: Path,
    *,
    mode: KnowledgeMode,
    plan: events.Plan,
    baseline: Sequence[int],
    code_version: str,
) -> dict[str, Any]:
    with network_locked():
        bundle = load(bundle_path)
        schedule = events.build(bundle, plan)
        config = pipeline.ReplayConfig(
            mode=mode, schedule=schedule.triggers, schedule_digest=schedule.digest
        )
        started = time.perf_counter()
        carried = pipeline.run(bundle, config)
        carried_seconds = time.perf_counter() - started
        reference = events.full(schedule)
        started = time.perf_counter()
        recomputed = pipeline.run(
            bundle,
            pipeline.ReplayConfig(
                mode=mode, schedule=reference.triggers, schedule_digest=reference.digest
            ),
        )
        recomputed_seconds = time.perf_counter() - started
        started = time.perf_counter()
        fixed = pipeline.run(
            bundle,
            pipeline.ReplayConfig(mode=mode, evaluations=pointintime.offsets(list(baseline))),
        )
        fixed_seconds = time.perf_counter() - started
    stored = replay.execute(bundle_path, out, config, code_version=code_version)
    if stored["decisions_head"] != carried.log.head:
        raise RuntimeError("The stored event replay is not reproducible")
    content = {
        "version": STUDY_VERSION,
        "label": "OFFLINE replay of recorded observations; no provider, model or order",
        "bundle": {"content_sha256": bundle.content_sha256, "launches": len(bundle.launches)},
        "code_version": code_version,
        "schedule": {**schedule.counts, "digest": schedule.digest},
        "event_run": {
            "run_id": stored["run_id"],
            "decisions_head": carried.log.head,
            "reproduced": True,
            "seconds": round(carried_seconds, 3),
            **_work(carried.records),
            **coverage(carried.records),
            "derived_events": events.derived(carried.records),
        },
        "equivalence_with_full_recompute": {
            **equivalence(carried.records, recomputed.records),
            "full_recompute_seconds": round(recomputed_seconds, 3),
        },
        "fixed_offsets": {
            "offsets_seconds": list(baseline),
            "decisions_head": fixed.log.head,
            "seconds": round(fixed_seconds, 3),
            **coverage(fixed.records),
        },
        "notes": [
            "coverage counts what could be judged, not whether it was judged correctly",
            "freshness rules are the agents' own and unchanged",
            "a decision recomputes only the specialists its events affect; FUSE, COMMANDER, "
            "SENTINEL and LEDGER always run",
        ],
    }
    path = protected.write(out, "event-replay", content)
    return {"path": str(path), "run_id": stored["run_id"], "decisions_head": carried.log.head}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Event-driven offline replay")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--mode", choices=[item.value for item in KnowledgeMode], default="STRICT")
    parser.add_argument("--debounce", type=float, default=15.0)
    parser.add_argument("--baseline-offsets", default=",".join(str(item) for item in BASELINE))
    parser.add_argument("--code-version", default="unknown")
    args = parser.parse_args(argv)
    try:
        mode = KnowledgeMode(args.mode)
        plan = events.Plan(debounce=timedelta(seconds=args.debounce), mode=mode)
        outcome = study(
            Path(args.bundle),
            store.root(args.out),
            mode=mode,
            plan=plan,
            baseline=[int(item) for item in str(args.baseline_offsets).split(",")],
            code_version=args.code_version,
        )
    except (BundleRefused, store.StoreRefused, protected.OutputRefused, ValueError) as error:
        print(f"EVENT_REPLAY_REFUSED: {error}", file=sys.stderr)
        return 2
    print(json.dumps(outcome))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
