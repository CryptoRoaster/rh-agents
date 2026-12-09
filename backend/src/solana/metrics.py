"""How well discovery works, measured from what was recorded — never assumed.

Every figure is computed from stored launches, the ingest counters and the
scores of one run. Latency percentiles use the nearest-rank method on whole
milliseconds; a launch whose creation time is UNKNOWN (or whose clocks
disagree) is counted as such and kept out of the latency figures instead of
being given one.

Creation times have one-second resolution (program clock or block time), so a
latency is precise to about a second, whatever its millisecond digits say.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from math import ceil

from pydantic import AwareDatetime, Field

from src.core.models import Contract
from src.solana.discovery.ingest import IngestStats
from src.solana.discovery.store import LaunchRecord
from src.solana.scoring import LaunchScore


class LatencySummary(Contract):
    measured: int
    unknown: int
    median_ms: int | None
    p90_ms: int | None
    under_30s: int
    under_60s: int


class TokenWindow(Contract):
    start: AwareDatetime
    end: AwareDatetime
    launches: int


class DiscoveryMetrics(Contract):
    window_start: AwareDatetime
    window_end: AwareDatetime
    launches: int
    tokens_per_window: tuple[TokenWindow, ...]
    by_source: dict[str, int]
    latency: LatencySummary
    missing_fields: dict[str, int]
    phases: dict[str, int]
    duplicates: dict[str, int]
    provider_errors: dict[str, int]
    requests: dict[str, int]
    score_priorities: dict[str, int]
    score_totals: dict[str, int]
    unknown_dimensions: dict[str, int]
    fixture_launches: int = Field(ge=0)


def nearest_rank(values: Sequence[int], percentile: int) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, ceil(percentile * len(ordered) / 100))
    return ordered[rank - 1]


def _windows(
    launches: Sequence[LaunchRecord], start: datetime, end: datetime, bucket: timedelta
) -> tuple[TokenWindow, ...]:
    windows: list[TokenWindow] = []
    cursor = start
    while cursor < end:
        stop = min(cursor + bucket, end)
        count = sum(1 for item in launches if cursor <= item.first_detected_at < stop)
        windows.append(TokenWindow(start=cursor, end=stop, launches=count))
        cursor = stop
    return tuple(windows)


def _total_band(score: LaunchScore) -> str:
    """Ten-point buckets of the total, independent of any priority thresholds."""
    if score.total is None:
        return "UNSCORED"
    low = min(score.total // 10 * 10, 90)
    return f"{low}-{low + 9 if low < 90 else 100}"


def discovery_metrics(
    launches: Sequence[LaunchRecord],
    stats: IngestStats,
    scores: Sequence[LaunchScore],
    *,
    window_start: datetime,
    window_end: datetime,
    bucket: timedelta = timedelta(minutes=1),
) -> DiscoveryMetrics:
    if window_end <= window_start or bucket <= timedelta(0):
        raise ValueError("A metrics window must be a positive interval with positive buckets")
    inside = [item for item in launches if window_start <= item.first_detected_at < window_end]
    latencies = [latency for item in inside if (latency := item.detection_latency_ms) is not None]
    missing: Counter[str] = Counter()
    for item in inside:
        missing.update(item.missing_at_detection)
    unknown: Counter[str] = Counter()
    for score in scores:
        unknown.update(dimension.value for dimension in score.unknown)
    return DiscoveryMetrics(
        window_start=window_start,
        window_end=window_end,
        launches=len(inside),
        tokens_per_window=_windows(inside, window_start, window_end, bucket),
        by_source=dict(sorted(Counter(item.source.value for item in inside).items())),
        latency=LatencySummary(
            measured=len(latencies),
            unknown=len(inside) - len(latencies),
            median_ms=nearest_rank(latencies, 50),
            p90_ms=nearest_rank(latencies, 90),
            under_30s=sum(1 for value in latencies if value <= 30_000),
            under_60s=sum(1 for value in latencies if value <= 60_000),
        ),
        missing_fields=dict(sorted(missing.items())),
        phases=dict(sorted(Counter(item.phase.value for item in inside).items())),
        duplicates={
            "duplicate_events": stats.duplicate_events,
            "carrier_echoes": stats.carrier_echoes,
            "duplicate_launches": stats.duplicate_launches,
            "cross_launch_mints": stats.cross_launch_mints,
        },
        provider_errors={
            "payload_errors": stats.payload_errors,
            "decode_errors": sum(stats.decode_errors.values()),
            "refusals": sum(stats.refusals.values()),
            "log_flags": sum(stats.log_flags.values()),
        },
        requests={"rpc_requests": stats.rpc_requests, "http_requests": stats.http_requests},
        score_priorities=dict(sorted(Counter(score.priority.value for score in scores).items())),
        score_totals=dict(sorted(Counter(_total_band(score) for score in scores).items())),
        unknown_dimensions=dict(sorted(unknown.items())),
        fixture_launches=sum(1 for item in inside if item.is_fixture),
    )


__all__ = ["DiscoveryMetrics", "LatencySummary", "TokenWindow", "discovery_metrics", "nearest_rank"]
