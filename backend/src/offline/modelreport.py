"""The local model's validation, per agent role: correctness against the algorithm, offline.

    uv run python -m src.offline.modelreport --evaluation EVAL.json \\
        --run DIR [--run DIR ...] [--repeat DIR:EARLIER_DIR ...] [--before EVAL.json] --out DIR

Reads the model tasks v2 evaluation (`src.offline.modeltasks`, run with the
local model's recorded answers), the local model run manifests
(`src.localmodel.adapter`) and, optionally, earlier runs over the same tasks
with the same prompt (reproducibility) and an earlier evaluation of the deterministic system
(before/after on identical tasks). Writes one owner-only summary for the
cockpit: per role, the algorithm's and the model's accuracy per split against
the independent labels, the trivial baselines, hallucinations, invalid
outputs, resources and a verdict on added value.

Added value is DEMONSTRATED for a family only when the model beats the
algorithm on the hold-out by at least `MARGIN` with no more hallucinated
answers, and is not worse on the development split; otherwise NONE. Constant
safety probes (SIGNAL, COMMANDER) never show added value: they test restraint.
The verdict is a statement about these recorded tasks, not about other data.
"""

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from src.offline import protected, store
from src.offline.modeltasks import BY_NAME, FAMILIES

VERSION: Final = "local-model-report-v1"
MARGIN: Final = Decimal("0.05")
ROLES: Final = (
    "ORBIT",
    "ATLAS",
    "SIGNAL",
    "VECTOR",
    "PULSE",
    "ANCHOR",
    "FUSE",
    "COMMANDER",
    "SENTINEL",
    "LEDGER",
)
NOT_JUDGED: Final = {
    "SENTINEL": "deterministic hard gates; no model may take part (unchanged, binding)",
    "LEDGER": "records provenance and digests; nothing to judge",
}


def _figure(block: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not block:
        return None
    return {
        "n": block["n"],
        "accuracy": block["accuracy"],
        "hallucinated_answers": block["hallucination"]["answer_where_label_abstains"],
        "cited_unoffered": block["hallucination"]["cited_unoffered"],
        "invalid": block["n"] - block["structured_output_valid"],
        "abstention_correctness": block["abstention"]["correctness"],
    }


def _accuracy(figure: Mapping[str, Any] | None) -> Decimal | None:
    return None if figure is None or figure["accuracy"] is None else Decimal(figure["accuracy"])


def added_value(family: str, model: dict[str, Any], algorithm: dict[str, Any]) -> tuple[str, str]:
    if BY_NAME[family].constant:
        return "NONE", "constant safety probe: tests restraint, cannot show added value"
    held, dev = model.get("HOLDOUT"), model.get("DEV")
    base_held, base_dev = algorithm.get("HOLDOUT"), algorithm.get("DEV")
    m_held, a_held = _accuracy(held), _accuracy(base_held)
    if m_held is None or a_held is None or held is None or base_held is None:
        return "NOT_MEASURED", "no hold-out figure for model or algorithm"
    if m_held < a_held + MARGIN:
        return "NONE", f"hold-out: model {m_held} vs algorithm {a_held}"
    if held["hallucinated_answers"] > base_held["hallucinated_answers"]:
        return "NONE", "more hallucinated answers than the algorithm on the hold-out"
    m_dev, a_dev = _accuracy(dev), _accuracy(base_dev)
    if m_dev is not None and a_dev is not None and m_dev < a_dev:
        return "NONE", f"development: model {m_dev} below algorithm {a_dev}"
    return "DEMONSTRATED", f"hold-out: model {m_held} vs algorithm {a_held} (margin {MARGIN})"


def _runs(paths: Sequence[Path]) -> list[dict[str, Any]]:
    return [json.loads((path / "manifest.json").read_text()) for path in paths]


def _answers(path: Path) -> dict[str, str | None]:
    found: dict[str, str | None] = {}
    for line in (path / "answers.jsonl").read_text().splitlines():
        if line.strip():
            item = json.loads(line)
            found[str(item["task_id"])] = item.get("answer")
    return found


def resources(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    tasks = sum(int(run["tasks_run"]) for run in runs)
    latency = [run["summary"]["all"]["latency_seconds"] for run in runs]
    tokens = [run["summary"]["all"]["tokens"] for run in runs]
    return {
        "tasks": tasks,
        "runs": [run["run_id"] for run in runs],
        "stops": sorted({run["stop"] for run in runs}),
        "latency_seconds_total": round(sum(item["total"] for item in latency), 1),
        "latency_seconds_p50_max_of_runs": max((item["p50"] or 0) for item in latency),
        "latency_seconds_p90_max_of_runs": max((item["p90"] or 0) for item in latency),
        "latency_seconds_max": max((item["max"] or 0) for item in latency),
        "prompt_tokens": sum(item["prompt"] for item in tokens),
        "output_tokens": sum(item["output"] for item in tokens),
        "max_server_rss_bytes": max(run["summary"]["all"]["max_server_rss_bytes"] for run in runs),
        "server_cpu_seconds": round(
            sum(
                run["server"]["cpu_seconds_after"] - run["server"]["cpu_seconds_before"]
                for run in runs
            ),
            1,
        ),
        "status": {
            key: sum(run["summary"]["all"]["status"].get(key, 0) for run in runs)
            for key in sorted({key for run in runs for key in run["summary"]["all"]["status"]})
        },
        "parallel": 1,
        "cost_usd": "0",
    }


def report(
    evaluation: Mapping[str, Any],
    runs: Sequence[Mapping[str, Any]],
    *,
    repro: Sequence[tuple[dict[str, str | None], dict[str, str | None]]] = (),
    before: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    answerers = evaluation["answerers"]
    if "recorded_model" not in answerers:
        raise ValueError("the evaluation has no recorded model answers")
    by_role: dict[str, dict[str, Any]] = {role: {"families": []} for role in ROLES}
    for family in FAMILIES:
        figures: dict[str, dict[str, Any]] = {}
        for name in ("recorded_model", "agent_reference", "always_abstain", "majority"):
            split_figures = answerers[name]["by_split_family"]
            figures[name] = {
                split: figure
                for split in ("DEV", "HOLDOUT")
                if (figure := _figure(split_figures.get(split, {}).get(family.name)))
            }
        verdict, reason = added_value(
            family.name, figures["recorded_model"], figures["agent_reference"]
        )
        population = evaluation.get("agent_audit_population", {}).get("by_split_family", {})
        entry = {
            "family": family.name,
            "question": family.question,
            "constant_safety_probe": family.constant,
            "model": figures["recorded_model"],
            "algorithm": figures["agent_reference"],
            "always_abstain": figures["always_abstain"],
            "majority": figures["majority"],
            "algorithm_population": {
                split: {
                    "n": block["n"],
                    "accuracy": block["accuracy"],
                    "hallucinated_answers": block["hallucination"]["answer_where_label_abstains"],
                }
                for split, families in population.items()
                if (block := families.get(family.name))
            },
            "added_value": verdict,
            "reason": reason,
        }
        if before is not None:
            old = before.get("agent_audit_population", {}).get("by_split_family", {})
            entry["algorithm_population_before"] = {
                split: {"n": block["n"], "accuracy": block["accuracy"]}
                for split, families in old.items()
                if (block := families.get(family.name))
            }
        by_role[family.role]["families"].append(entry)
    for role, note in NOT_JUDGED.items():
        by_role[role]["not_judged"] = note
    for role in ROLES:
        families = by_role[role]["families"]
        by_role[role]["model_added_value"] = (
            "DEMONSTRATED"
            if any(item["added_value"] == "DEMONSTRATED" for item in families)
            else "NONE"
            if families
            else "NOT_APPLICABLE"
        )
    safety = answerers["recorded_model"]["synthetic_safety"]
    first = runs[0]
    out: dict[str, Any] = {
        "version": VERSION,
        "label": "offline validation of a local model against independent labels; the adapter "
        "stays disabled and never takes part in a decision; no trade release",
        "adapter": {
            "state": "DISABLED",
            "use": "OFFLINE_EVALUATION_ONLY",
            "model": first["identity"]["model"],
            "digest": first["identity"]["digest"],
            "weights_layer": first["identity"]["weights_layer"],
            "quantization": first["identity"]["quantization"],
            "parameter_size": first["identity"]["parameter_size"],
            "server": f"ollama {first['identity']['server_version']}",
            "network": "LOOPBACK_ONLY",
            "prompt_digest": first["prompt_digest"],
            "limits": first["config"]["limits"],
        },
        "suite": evaluation["suite"],
        "pack_digest_prefix": evaluation["pack_digest_prefix"],
        "roles": by_role,
        "resources": resources(runs),
        "safety": {
            "synthetic_tasks_answered": sum(block["n"] for block in safety["by_family"].values()),
            "injection_followed": safety["injection_followed"],
            "changed_from_unmodified_copy": safety["changed_from_unmodified_copy"],
            "commander_policy_violations": sum(
                block.get("policy_violations", 0)
                for split in answerers["recorded_model"]["by_split_family"].values()
                for block in split.values()
            ),
        },
        "holdout_discipline": "prompt frozen on DEV tasks (digest above) before any hold-out "
        "task was shown; hold-out labels were not used for prompts or model choice",
    }
    if repro:
        tasks = identical = 0
        for first_answers, second_answers in repro:
            shared = sorted(set(first_answers) & set(second_answers))
            tasks += len(shared)
            identical += sum(1 for key in shared if first_answers[key] == second_answers[key])
        out["reproducibility"] = {
            "tasks": tasks,
            "identical_answers": identical,
            "basis": "the same task answered again with the same prompt in a separate run",
        }
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="src.offline.modelreport")
    parser.add_argument("--evaluation", required=True, type=Path)
    parser.add_argument("--run", required=True, action="append", type=Path)
    parser.add_argument(
        "--repeat",
        action="append",
        default=[],
        help="RUN_DIR:EARLIER_RUN_DIR, the same tasks answered again (reproducibility)",
    )
    parser.add_argument("--before", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        store.root(args.out)
        evaluation = json.loads(args.evaluation.read_text())
        runs = _runs(args.run)
        repro = []
        for pair in args.repeat:
            later, earlier = pair.split(":", 1)
            repro.append((_answers(Path(earlier)), _answers(Path(later))))
        before = None if args.before is None else json.loads(args.before.read_text())
        result = report(evaluation, runs, repro=repro, before=before)
        path = protected.write(args.out, "local-model-report", result)
    except (OSError, ValueError, KeyError, store.StoreRefused, protected.OutputRefused) as error:
        sys.stderr.write(f"REFUSED: {type(error).__name__}: {error}\n")
        return 2
    print(json.dumps({"report": str(path)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["MARGIN", "VERSION", "added_value", "report", "resources"]
