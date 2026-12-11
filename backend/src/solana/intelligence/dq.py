"""Data Quality Intelligence per run: stored records apart from read-time derivations.

For each run the report says which data-quality records the observer STORED
(schema v3: launch quality, outcome quality, diagnostic samples, schema
findings) and, separately, what the cockpit DERIVES at read time from the
stored curve reads (the same rules, `src.solana.quality`). A run recorded
before schema v3 (LIVE02) has no stored records: it is labelled
HISTORICAL_NO_DQ_RECORDS, and its derived values are shown as derived, never
as stored. Nothing is re-measured or written.

Every outcome window falls in exactly one value class: MEASURED (comparable),
MEASURED_NOT_COMPARABLE, MEASURED_NO_DQ_RECORD, PENDING (due after the run:
not measurable without a new run; or overdue inside the run: a gap), or a
stored terminal status (CURVE_CLOSED, NO_REFERENCE, …).
"""

from collections import Counter
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from src.solana.discovery.store import LaunchRecord
from src.solana.intelligence.dataset import Dataset
from src.solana.intelligence.monitoring import window_classes
from src.solana.intelligence.runs import RunWindow
from src.solana.intelligence.timesources import summarise as time_summary
from src.solana.quality import LaunchQuality, OutcomeQuality, outcome_statistics, summarise_launches

VALUE_CLASSES = {
    "MEASURED_COMPARABLE": "MEASURED",
    "MEASURED_NOT_COMPARABLE": "NOT_COMPARABLE",
    "MEASURED_NO_DQ_RECORD": "MEASURED_WITHOUT_DQ",
    "DUE_AFTER_RUN": "PENDING",
    "PENDING_OVERDUE": "MISSING",
    "INCOMPLETE_OBSERVATION": "MISSING",
}


def _counter(values: Sequence[Any]) -> dict[str, int]:
    return dict(sorted(Counter(str(v) for v in values).items()))


def run_quality(
    dataset: Dataset,
    run: RunWindow | None,
    launches: Sequence[LaunchRecord],
    derived_launches: dict[UUID, LaunchQuality],
    derived_outcomes: Sequence[OutcomeQuality],
    owner: dict[UUID, RunWindow | None],
) -> dict[str, Any]:
    ids = {record.id for record in launches}
    stored_launch = [dataset.launch_quality[i] for i in ids if i in dataset.launch_quality]
    stored_outcome = [row for row in dataset.outcome_quality if row.launch_id in ids]
    run_ids = {run.run_id} if run is not None else None
    samples = [s for s in dataset.samples if run_ids is None or s.run_id in run_ids]
    findings = [f for f in dataset.findings if run_ids is None or f.run_id in run_ids]
    windows = [w for w in dataset.windows if w.launch_id in ids]
    keyed = {(row.launch_id, row.window_seconds) for row in stored_outcome}
    classes = window_classes(windows, stored_outcome, owner)
    values: Counter[str] = Counter()
    for by_class in classes.values():
        for name, count in by_class.items():
            values[VALUE_CLASSES.get(name, "TERMINAL_STATUS")] += count
    has_records = bool(stored_launch or stored_outcome)
    claimed = sum(1 for c in dataset.claims if c.kind == "NEW_TOKEN" and c.launch_id in ids)
    return {
        "run": run.as_json() if run is not None else None,
        "launches": len(ids),
        "dq_records": "STORED" if has_records else "HISTORICAL_NO_DQ_RECORDS",
        "dq_records_note": None
        if has_records
        else "This run was recorded before the data-quality tables existed (or outside "
        "their scope): no record was stored, none is back-filled. Values below are "
        "derived at read time.",
        "stored": {
            "available": has_records or dataset.schema_version >= 3,
            "launch_quality": len(stored_launch),
            "launches_without_record": len(ids) - len(stored_launch),
            "by_mode": _counter([r.get("launch_mode") for r in stored_launch]),
            "price_quality": _counter([r.get("price_quality") for r in stored_launch]),
            "liquidity_quality": _counter([r.get("liquidity_quality") for r in stored_launch]),
            "outcome_quality": len(stored_outcome),
            "outcome_by_status": _counter([r.values.get("stored_status") for r in stored_outcome]),
            "outcome_pending": sum(
                1 for r in stored_outcome if r.values.get("stored_status") == "PENDING"
            ),
            "outcome_comparable": sum(1 for r in stored_outcome if r.values.get("comparable")),
            "outcome_by_price_evidence": _counter(
                [r.values.get("price_evidence") for r in stored_outcome]
            ),
            "diagnostic_samples": len(samples),
            "samples_by_class": _counter([s.event_class for s in samples]),
            "schema_findings": len(findings),
            "findings_by_kind": _counter([f.finding for f in findings]),
        },
        "derived": {
            "basis": "DERIVED_AT_READ_TIME from stored curve reads (rules dq-v1)",
            "launches": summarise_launches(
                derived_launches[i] for i in ids if i in derived_launches
            ),
            "outcomes": outcome_statistics(o for o in derived_outcomes if o.launch_id in ids),
        },
        "windows": {
            "total": len(windows),
            "with_dq_record": sum(1 for w in windows if (w.launch_id, w.window_seconds) in keyed),
            "without_dq_record": sum(
                1 for w in windows if (w.launch_id, w.window_seconds) not in keyed
            ),
            "by_window": classes,
            "value_classes": dict(sorted(values.items())),
        },
        "time_sources": time_summary(list(launches), claimed),
    }


__all__ = ["VALUE_CLASSES", "run_quality"]
