"""VECTOR and PULSE on a stream probe's evidence, replayed AS IF live (harness).

    uv run python -m tests.solana.stream_agent_eval BUNDLE_WITH_INSTANTS.json

The bundle and its instants come from `src.solana.live.streamdiag --bundle`
(the writer may not import `src.offline`, so the harness lives here, like
`pilot_simulation`). At each instant the stream judged eligible (a
proven-complete, fresh section), both roles read a point-in-time view
(`KnowledgeMode.STRICT`: nothing known after the instant); PULSE watches only
a setup VECTOR proposed at an *earlier* instant. Ineligible instants are not
evaluated at all: an incomplete or stale stream is never shown to the roles.

Classes as in `pilot_simulation.agent_coverage`: (A) data missing, (B)
assessed, no usable verdict, (C) a usable verdict (`pipeline.USABLE`).
"""

import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from src.agents.pulse import offline as pulse
from src.agents.vector import offline as vector
from src.offline.contract import parse
from src.offline.pipeline import USABLE
from src.offline.pointintime import Index, KnowledgeMode


def _vector_class(verdict: str) -> str:
    if verdict in USABLE["VECTOR"]:
        return "C"
    return "A" if verdict == "INSUFFICIENT_MARKET_HISTORY" else "B"


def _pulse_class(verdict: str, gaps: tuple[str, ...]) -> str:
    if verdict in USABLE["PULSE"]:
        return "C"
    return "A" if "NO_SETUP_TO_WATCH" in gaps else "B"


def evaluate(document: dict[str, Any]) -> dict[str, Any]:
    bundle = parse(document["bundle"])
    index = Index(bundle)
    launches = {launch.launch_id: launch for launch in bundle.launches}
    instants = sorted(document["instants"], key=lambda item: (item["at"], item["launch_id"]))
    setups: dict[str, dict[str, Any]] = {}
    classes: dict[str, Counter[str]] = {"VECTOR": Counter(), "PULSE": Counter()}
    verdicts: dict[str, Counter[str]] = {"VECTOR": Counter(), "PULSE": Counter()}
    vector_gaps: Counter[str] = Counter()
    flow: Counter[str] = Counter()
    fresh = 0
    skipped: Counter[str] = Counter()
    decisions: list[dict[str, Any]] = []
    for item in instants:
        if not item["eligible"]:
            for reason in item["reasons"]:
                skipped[reason] += 1
            continue
        launch = launches[item["launch_id"]]
        at = datetime.fromisoformat(item["at"])
        view = index.view(launch, at, KnowledgeMode.STRICT)
        found = vector.assess(view)
        watched = setups.get(launch.launch_id)
        signal = pulse.assess(view, setup=watched)
        if found.detail.get("setup") is not None:
            setups[launch.launch_id] = found.detail["setup"]  # watched from the next instant
        classes["VECTOR"][_vector_class(found.verdict)] += 1
        classes["PULSE"][_pulse_class(signal.verdict, signal.data_gaps)] += 1
        verdicts["VECTOR"][found.verdict] += 1
        verdicts["PULSE"][signal.verdict] += 1
        vector_gaps.update(found.data_gaps)
        flow[str(found.detail["flow_coverage"]["status"])] += 1
        fresh += bool(signal.detail.get("observation_fresh"))
        decisions.append(
            {
                "mint": launch.mint,
                "at": item["at"],
                "vector": found.verdict,
                "pulse": signal.verdict,
                "flow": found.detail["flow_coverage"]["status"],
            }
        )
    evaluated = sum(classes["VECTOR"].values())
    return {
        "label": "REAL stream evidence replayed AS IF live (STRICT point-in-time views)",
        "instants": len(instants),
        "evaluated": evaluated,
        "not_evaluated_reasons": dict(skipped),
        "classes": {role: dict(counter) for role, counter in classes.items()},
        "verdicts": {role: dict(counter) for role, counter in verdicts.items()},
        "vector_data_gaps": dict(vector_gaps.most_common(8)),
        "vector_flow_coverage": dict(flow),
        "pulse_observation_fresh": fresh,
        "decisions": decisions,
    }


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    document = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    result = evaluate(document)
    result.pop("decisions")
    sys.stdout.write(json.dumps(result, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
