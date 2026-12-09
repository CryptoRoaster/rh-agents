"""Discovery metrics are computed from records, with UNKNOWN latencies kept apart."""

from datetime import timedelta
from uuid import UUID

import pytest

from src.solana.discovery.ingest import IngestStats
from src.solana.metrics import discovery_metrics, nearest_rank
from tests.solana.test_scoring import T0, record


def test_nearest_rank_percentiles():
    assert nearest_rank([], 50) is None
    assert nearest_rank([7], 90) == 7
    values = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert nearest_rank(values, 50) == 5 and nearest_rank(values, 90) == 9
    assert nearest_rank(list(reversed(values)), 90) == 9


def test_latency_counts_thresholds_and_unknowns():
    launches = [
        record(id=UUID(int=n), first_detected_at=T0 + timedelta(seconds=s))
        for n, s in enumerate((5, 30, 45, 60, 61, 200), start=1)
    ]
    launches.append(record(id=UUID(int=99), created_at=None, created_at_basis=None))
    metrics = discovery_metrics(
        launches, IngestStats(), [], window_start=T0, window_end=T0 + timedelta(minutes=10)
    )
    latency = metrics.latency
    assert (latency.measured, latency.unknown) == (6, 1)
    assert latency.median_ms == 45_000 and latency.p90_ms == 200_000
    assert (latency.under_30s, latency.under_60s) == (2, 4)
    assert sum(window.launches for window in metrics.tokens_per_window) == 7
    assert len(metrics.tokens_per_window) == 10


def test_launches_outside_the_window_are_not_counted():
    inside = record()
    outside = record(id=UUID(int=2), first_detected_at=T0 - timedelta(hours=1))
    metrics = discovery_metrics(
        [inside, outside], IngestStats(), [], window_start=T0, window_end=T0 + timedelta(minutes=5)
    )
    assert metrics.launches == 1


def test_an_empty_or_inverted_window_is_refused():
    with pytest.raises(ValueError):
        discovery_metrics([], IngestStats(), [], window_start=T0, window_end=T0)
