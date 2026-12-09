"""Offline demonstration: ingest a recorded stream, score it, measure it.

    uv run python -m src.solana.demo --stream tests/solana/fixtures/stage01_stream.json

Reads a JSON file of already-fetched JSON-RPC payloads, runs them through the
discovery ingest into an in-memory store, scores every launch at the stream's
stated `now`, plans outcome windows and prints one JSON report. It opens no
network connection and touches no database: the report's request counters are
zero because no request is made.

Persistence is demonstrated by the test suite against an isolated PostgreSQL
schema (`tests/solana/test_offline_demo.py`), never by this command.
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from src.solana.discovery.ingest import DiscoveryIngest
from src.solana.discovery.store import LaunchRecord, LaunchStore, MemoryStore
from src.solana.metrics import DiscoveryMetrics, discovery_metrics
from src.solana.outcomes import OutcomeWindow, plan_outcome_windows
from src.solana.scoring import LaunchScore, ScoreConfig, score_launch
from src.solana.transactions import EnvelopeKind


class StreamError(ValueError):
    """A stream file that is not a list of labelled JSON-RPC payloads."""


def load_stream(path: Path) -> dict[str, Any]:
    stream = json.loads(path.read_text())
    if not isinstance(stream, dict) or not isinstance(stream.get("items"), list):
        raise StreamError("A stream is an object with an `items` list")
    return stream


async def run_stream(
    stream: dict[str, Any], store: LaunchStore, *, is_fixture: bool
) -> DiscoveryIngest:
    ingest = DiscoveryIngest(store)
    for item in stream["items"]:
        await ingest.ingest_payload(
            EnvelopeKind(item["kind"]),
            item["payload"],
            received_at=datetime.fromisoformat(item["received_at"]),
            is_fixture=is_fixture,
        )
    return ingest


async def score_all(
    store: LaunchStore, *, now: datetime, config: ScoreConfig
) -> tuple[Sequence[LaunchRecord], list[LaunchScore]]:
    launches = await store.launches()
    scores = [
        score_launch(record, await store.trades(record.id), now=now, config=config)
        for record in launches
    ]
    return launches, scores


def report(
    launches: Sequence[LaunchRecord],
    scores: Sequence[LaunchScore],
    metrics: DiscoveryMetrics,
    windows: Sequence[OutcomeWindow],
    ingest: DiscoveryIngest,
    *,
    label: str,
) -> dict[str, Any]:
    by_launch = {score.launch_id: score for score in scores}
    return {
        "label": label,
        "launches": [
            {
                "source": record.source.value,
                "mint": record.mint,
                "curve_account": record.curve_account,
                "phase": record.phase.value,
                "created_at": record.created_at.isoformat() if record.created_at else None,
                "first_detected_at": record.first_detected_at.isoformat(),
                "detection_latency_ms": record.detection_latency_ms,
                "missing_at_detection": list(record.missing_at_detection),
                "flags": list(record.flags),
                "score": by_launch[record.id].model_dump(mode="json", exclude={"launch_id"}),
            }
            for record in launches
        ],
        "ingest": ingest.stats.as_dict(),
        "metrics": metrics.model_dump(mode="json"),
        "outcome_windows_planned": len(windows),
    }


async def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stream", type=Path, required=True)
    args = parser.parse_args(argv)
    stream = load_stream(args.stream)
    now = datetime.fromisoformat(stream["now"])
    t0 = datetime.fromisoformat(stream["t0"])
    store = MemoryStore()
    ingest = await run_stream(stream, store, is_fixture=True)
    launches, scores = await score_all(store, now=now, config=ScoreConfig())
    metrics = discovery_metrics(
        launches,
        ingest.stats,
        scores,
        window_start=t0,
        window_end=now,
        bucket=timedelta(minutes=2),
    )
    windows = [window for record in launches for window in plan_outcome_windows(record)]
    label = str(stream.get("fixture", "UNLABELLED STREAM"))
    json.dump(report(launches, scores, metrics, windows, ingest, label=label), sys.stdout, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
