"""Run the offline replay on an evidence bundle and store it protected.

    uv run python -m src.offline.replay --bundle /protected/bundle.json \
        --out ~/.local/share/rh-solana-runtime/agent-offline [--mode STRICT] [--kill-switch]

Network access is locked for the whole run (`boundary.network_locked`). The
decision protocol is sealed (head hash) before the outcome section is read.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.offline import evaluation, pipeline, pointintime, store
from src.offline.boundary import network_locked
from src.offline.contract import BundleRefused, load
from src.offline.pointintime import KnowledgeMode


def execute(
    bundle_path: Path, out: Path, config: pipeline.ReplayConfig, *, code_version: str
) -> dict[str, Any]:
    started = datetime.now(UTC)
    with network_locked():
        bundle = load(bundle_path)
        result = pipeline.run(bundle, config)
        head = result.log.head  # sealed: nothing below can change a decision
        lines = list(result.log.lines())
        summary = pipeline.summary(result.records)
        described = evaluation.evaluate(bundle, result.records, sealed_head=head)
        tag = "KILL_SWITCH" if config.kill_switch else config.mode.value
        if config.schedule is not None:
            tag = f"{tag}_EVENTS"
        run_id = f"{started:%Y%m%dT%H%M%SZ}-{tag}-{head[:8]}"
        manifest = {
            "format": "rh-agent-offline-run-v1",
            "created_at": started.isoformat(),
            "code_version": code_version,
            "bundle": {
                "format": bundle.format,
                "content_sha256": bundle.content_sha256,
                "exported_at": bundle.exported_at.isoformat(),
                "discovery_schema": bundle.source.discovery_schema,
                "wallet_schema": bundle.source.wallet_schema,
                "runs": [
                    {"label": run.label, "mode": run.mode, "is_fixture": run.is_fixture}
                    for run in bundle.runs
                ],
                "launches": len(bundle.launches),
                "outcome_windows": len(bundle.outcomes),
                "excluded": list(bundle.source.excluded),
            },
            "config": config.as_json(),
            "counts": {"decisions": len(result.records), "cases": summary["cases"]},
            "execution": {
                "forwarded": summary["executions_forwarded"],
                "boundary": "NOT_FORWARDED",
            },
            "network": "LOCKED",
            "models": {"external_calls": 0, "test_doubles_used": 0},
            "label": (
                "Offline replay of recorded observations. No live activity, no orders, no trades."
            ),
        }
        target = store.save(
            out,
            run_id,
            lines=lines,
            head=head,
            summary=summary,
            evaluation=described,
            cases=store.case_index(result.records),
            manifest=manifest,
        )
    return {"run_id": run_id, "path": str(target), "decisions_head": head, "decisions": len(lines)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline agent replay")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--mode", choices=[item.value for item in KnowledgeMode], default="STRICT")
    parser.add_argument("--kill-switch", action="store_true")
    parser.add_argument("--code-version", default="unknown")
    parser.add_argument(
        "--offsets",
        default="60,360",
        help="decision offsets after first detection, seconds, comma-separated (>= 60)",
    )
    args = parser.parse_args(argv)
    try:
        out = store.root(args.out)
        offsets = tuple(int(item) for item in str(args.offsets).split(","))
        config = pipeline.ReplayConfig(
            mode=KnowledgeMode(args.mode),
            kill_switch=args.kill_switch,
            evaluations=pointintime.offsets(offsets),
        )
        outcome = execute(Path(args.bundle), out, config, code_version=args.code_version)
    except (BundleRefused, store.StoreRefused, evaluation.NotSealed, ValueError) as error:
        print(f"REPLAY_REFUSED: {error}", file=sys.stderr)
        return 2
    print(json.dumps(outcome))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
