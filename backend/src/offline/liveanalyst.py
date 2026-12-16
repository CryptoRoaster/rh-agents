"""The continuous pilot's analyst: the agents decide while the run observes.

    uv run python -m src.offline.liveanalyst run --pilot-dir DIR --code-version SHA
    uv run python -m src.offline.liveanalyst evaluate --pilot-dir DIR

The observer (`src.solana.live.pilot`) writes point-in-time evidence snapshots
into its pilot directory while it runs. This process, network locked like every
offline replay, takes each new snapshot as it appears and decides with the
unchanged agent pipeline (`src.offline.pipeline`, event schedule
`src.offline.events`):

- **Event driven, affected cases only.** The event schedule of the snapshot
  names, per launch, the decisions whose instant has settled (instant <=
  snapshot time - `settle`). Only launches with a new settled decision run, and
  within them each decision recomputes only the specialists its events affect;
  FUSE, COMMANDER, SENTINEL and LEDGER always run. No permanent full recompute.
- **No look-ahead.** A decision at instant t sees only observations known at t
  (STRICT), the snapshot holds nothing after its own time, and no outcome is
  read while deciding. A case's earlier decisions are recomputed with it and
  must reproduce exactly (`reproduction_mismatches`, expected 0).
- **Analytical only.** Every record keeps the pipeline's own SENTINEL verdict
  and execution field; `trade_release` is NOT_GRANTED, nothing is forwarded.
- **LEDGER.** Decisions and hypotheses are appended as hash-chained lines
  (`analysis/decisions.jsonl`, `analysis/hypotheses.jsonl`).

Strategy hypotheses (`strategy-hypotheses-v1`, fixed before the pilot): at each
launch's decision instants 60, 120 and 300 s after detection, the signals known
then are read (`strategy.read_case`); every signal band with a direction stated
a priori (`strategy.EXPECTED`) is registered as a hypothesis with its
invalidation and horizons, sealed before any outcome exists. `evaluate` reads
the outcomes only afterwards, from the final snapshot, and values standard
curves on the assumption grid: HYPOTHETICAL_NOT_EXECUTABLE.
"""

import argparse
import hashlib
import json
import os
import resource
import signal
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median, quantiles
from typing import Any, Final

from src.offline import events, pipeline, strategy
from src.offline.boundary import network_locked
from src.offline.contract import Bundle, BundleRefused, load
from src.offline.pointintime import Index, KnowledgeMode
from src.offline.protected import digest

# v2 (RH-TRADE-FLOW-RECOVERY-01): the event schedule's queue decides from what
# each instant knows (`events.Plan.causal`). v1's queue read the future
# (whether a batch was a case's last), which PILOT03's 36 reproduction
# mismatches and its 283 s cadence spikes came from (docs/trade-flow-recovery.md).
VERSION: Final = "live-analyst-v2"
UNREADABLE_ATTEMPTS: Final = 3
LABEL: Final = "PILOT_ANALYSIS: decided during the run, analytical only, no trade release"
HYPOTHESIS_OFFSETS: Final = strategy.OFFSETS
HYPOTHESIS_WINDOWS: Final = strategy.WINDOWS
INVALIDATION: Final = {
    "UP": "the newest known price falls 10 % below the decision price, or the creator sells",
    "DOWN": "the price rises 25 % above the decision price before the horizon",
}


# The one field of a decision record that depends on how much the evidence file
# holds beyond the decision instant (an audit count of withheld observations):
# a live snapshot holds less than the final export. Everything else must match.
SNAPSHOT_EXTENT_FIELDS: Final = frozenset({"withheld_later_observations"})


def decision_digest(record: dict[str, Any]) -> str:
    """The decision as decided: independent of how far the evidence file reaches."""
    return digest({k: v for k, v in record.items() if k not in SNAPSHOT_EXTENT_FIELDS})


class AnalystRefused(RuntimeError):
    """The pilot directory is unsafe or the analysis cannot go on."""


def _owner_only(path: Path) -> None:
    status = path.lstat()
    if status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise AnalystRefused(f"{path} must be owned by this user, mode 0700/0600")


def _append(path: Path, item: dict[str, Any], previous: str) -> str:
    body = {"previous": previous, "record": item}
    line_hash = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a") as handle:
        handle.write(json.dumps(body | {"hash": line_hash}, sort_keys=True, default=str) + "\n")
    return line_hash


def _write(path: Path, content: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(content, handle, sort_keys=True, default=str)
    os.replace(temporary, path)


def _compact(record: dict[str, Any]) -> dict[str, Any]:
    agents = record.get("agents") or {}
    roles = ((record.get("analysis") or {}).get("roles")) or {}
    return {
        "case_id": record["case_id"],
        "launch_id": record["launch_id"],
        "decision_at": record["decision_at"],
        "offset_seconds": record["offset_seconds"],
        "trigger": record.get("trigger"),
        "agents": {
            role: {
                "verdict": item.get("verdict"),
                "reason_codes": item.get("reason_codes"),
                "data_gaps": item.get("data_gaps"),
            }
            for role, item in sorted(agents.items())
        },
        "analysis": {
            role: {"status": item.get("status"), "judgement": item.get("judgement")}
            for role, item in sorted(roles.items())
        },
        "disposition": record.get("disposition"),
        "primary_reason": record.get("primary_reason"),
        "sentinel_reason_codes": (record.get("sentinel") or {}).get("reason_codes"),
        "execution": record.get("execution"),
        "trade_release": "NOT_GRANTED",
    }


@dataclass
class Analyst:
    root: Path
    code_version: str
    plan: events.Plan = field(default_factory=lambda: events.Plan(causal=True))
    settle: timedelta = timedelta(seconds=20)
    # launch -> decision offset (seconds) -> decision digest. Keyed by instant, not
    # by position: the post-hoc queue may fold a low-priority batch into a later
    # one once that later batch exists; live, not knowing it, decided it already.
    processed: dict[str, dict[float, str]] = field(default_factory=dict)
    superseded: set[tuple[str, float]] = field(default_factory=set)
    # Cases COMMANDER refused at intake (a fixture is never a market): recorded
    # once, never analysed again.
    refused: dict[str, str] = field(default_factory=dict)
    hypotheses: set[tuple[str, int]] = field(default_factory=set)
    decisions_head: str = "GENESIS"
    hypotheses_head: str = "GENESIS"
    snapshots: list[int] = field(default_factory=list)
    latencies: list[float] = field(default_factory=list)
    cycles: list[float] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)
    roles: dict[str, Counter[str]] = field(default_factory=dict)
    pending: int = 0
    last_snapshot: dict[str, Any] | None = None
    last_cutoff: datetime | None = None
    last_known: int = 0
    # Latency components (seconds): settle (fixed), cadence (a snapshot covering
    # the settled instant did not exist yet), pickup (export to the analyst
    # taking the file: write and poll), compute (taking it to recording).
    components: dict[str, list[float]] = field(default_factory=dict)
    capture: list[float] = field(default_factory=list)
    _bundle_at: datetime | None = None
    _picked_at: datetime | None = None

    @property
    def out(self) -> Path:
        return self.root / "analysis"

    def open(self) -> None:
        _owner_only(self.root)
        if self.out.exists():
            raise AnalystRefused("the analysis directory exists: an analyst never resumes")
        self.out.mkdir(mode=0o700)

    # -- one snapshot ---------------------------------------------------------------

    def cycle(
        self,
        bundle: Bundle,
        seq: int,
        *,
        wall: datetime | None = None,
        picked_at: datetime | None = None,
    ) -> None:
        started = time.perf_counter()
        instant = bundle.exported_at
        self._bundle_at, self._picked_at = instant, picked_at or wall
        # Capture latency: a trade's receipt after its own on-chain time.
        self.capture = sorted(
            (item.known_at - item.event_time).total_seconds()
            for launch in bundle.launches
            for item in launch.observations
            if item.kind == "TRADE" and item.event_time is not None
        )
        cutoff = instant - self.settle
        schedule = events.build(bundle, self.plan)
        # Evidence that arrived after an earlier snapshot although it was known
        # before that snapshot's settled instant: what `settle` must absorb.
        if self.last_cutoff is not None:
            before = sum(
                1
                for launch in bundle.launches
                for item in launch.observations
                if item.known_at <= self.last_cutoff
            )
            if before > self.last_known:
                self.counts["late_evidence"] += before - self.last_known
        self.last_cutoff = cutoff
        self.last_known = sum(
            1
            for launch in bundle.launches
            for item in launch.observations
            if item.known_at <= cutoff
        )
        detected = {launch.launch_id: launch.first_detected_at for launch in bundle.launches}
        settled: dict[str, tuple[pipeline.Trigger, ...]] = {}
        for case, triggers in schedule.triggers.items():
            if case in self.refused:
                continue
            kept = tuple(item for item in triggers if detected[case] + item.offset <= cutoff)
            known = self.processed.get(case, {})
            offsets = {item.offset.total_seconds() for item in kept}
            for offset in known:
                if offset not in offsets and offset < max(offsets, default=0.0):
                    self.superseded.add((case, offset))
            if any(offset not in known for offset in offsets):
                settled[case] = kept
        self.pending = sum(
            1
            for case, triggers in schedule.triggers.items()
            for item in triggers
            if detected[case] + item.offset > cutoff
        )
        if settled:
            config = pipeline.ReplayConfig(
                mode=KnowledgeMode.STRICT,
                schedule=settled,
                schedule_digest=digest({"live": seq, "cases": sorted(settled)}),
            )
            result = pipeline.run(bundle, config)
            by_case: dict[str, list[dict[str, Any]]] = {}
            now = wall or datetime.now(UTC)
            for record in result.records:
                if record["launch_id"] not in settled:
                    continue
                if "agents" in record:
                    by_case.setdefault(record["launch_id"], []).append(record)
                elif record.get("disposition") == "REJECTED_INTAKE":
                    self._refuse(record, seq, now)
            for case in sorted(settled):
                if case in self.refused:
                    continue
                records = sorted(by_case.get(case, []), key=lambda r: r["offset_seconds"])
                known = self.processed.setdefault(case, {})
                for record in records:
                    offset = float(record["offset_seconds"])
                    mark = decision_digest(record)
                    if offset in known:
                        if known[offset] != mark:
                            self.counts["reproduction_mismatches"] += 1
                        continue
                    known[offset] = mark
                    self._record(record, seq, now)
        self._hypotheses(bundle, cutoff, seq)
        self.snapshots.append(seq)
        self.cycles.append(time.perf_counter() - started)
        self.last_snapshot = {
            "seq": seq,
            "exported_at": instant.isoformat(),
            "content_sha256": bundle.content_sha256,
            "launches": len(bundle.launches),
            "schedule_digest": schedule.digest,
        }

    def _breakdown(self, decided: datetime, now: datetime) -> dict[str, float] | None:
        if self._bundle_at is None:
            return None
        settle = self.settle.total_seconds()
        parts = {
            "settle": settle,
            "cadence": max(0.0, (self._bundle_at - decided).total_seconds() - settle),
            "pickup": None
            if self._picked_at is None
            else max(0.0, (self._picked_at - self._bundle_at).total_seconds()),
            "compute": None
            if self._picked_at is None
            else max(0.0, (now - self._picked_at).total_seconds()),
        }
        out = {key: round(value, 3) for key, value in parts.items() if value is not None}
        for key, value in out.items():
            self.components.setdefault(key, []).append(value)
        return out

    def _record(self, record: dict[str, Any], seq: int, now: datetime) -> None:
        decided = datetime.fromisoformat(record["decision_at"])
        latency = (now - decided).total_seconds()
        self.latencies.append(latency)
        breakdown = self._breakdown(decided, now)
        self.counts["decisions"] += 1
        trigger = record.get("trigger") or {}
        self.counts["specialists_recomputed"] += len(trigger.get("recomputed") or [])
        self.counts["specialists_carried"] += len(trigger.get("carried") or {})
        for role, item in (record.get("agents") or {}).items():
            usable = item.get("verdict") in pipeline.USABLE.get(role, ())
            self.roles.setdefault(role, Counter())[
                "usable" if usable else "abstain_or_unusable"
            ] += 1
        for role, item in ((record.get("analysis") or {}).get("roles") or {}).items():
            self.roles.setdefault(role, Counter())[f"analysis:{item.get('status')}"] += 1
        if record.get("execution") != "NOT_FORWARDED":
            raise AnalystRefused("a live decision was forwarded: the pilot is analytical only")
        compact = _compact(record) | {
            "snapshot_seq": seq,
            "processed_at": now.isoformat(),
            "analysis_latency_seconds": round(latency, 3),
            "latency_breakdown_seconds": breakdown,
            "decision_digest": decision_digest(record),
            "withheld_later_observations": record.get("withheld_later_observations"),
        }
        self.decisions_head = _append(self.out / "decisions.jsonl", compact, self.decisions_head)

    def _refuse(self, record: dict[str, Any], seq: int, now: datetime) -> None:
        if record.get("execution") != "NOT_FORWARDED":
            raise AnalystRefused("a live decision was forwarded: the pilot is analytical only")
        reason = str(record.get("primary_reason"))
        self.refused[record["launch_id"]] = reason
        self.counts["refused_at_intake"] += 1
        self.counts[f"refused_at_intake:{reason}"] += 1
        entry = {
            "launch_id": record["launch_id"],
            "case_id": record.get("case_id"),
            "decision_at": record["decision_at"],
            "offset_seconds": record["offset_seconds"],
            "disposition": "REJECTED_INTAKE",
            "primary_reason": reason,
            "agents": {},
            "analysis": {},
            "execution": "NOT_FORWARDED",
            "trade_release": "NOT_GRANTED",
            "snapshot_seq": seq,
            "processed_at": now.isoformat(),
            "analysis_latency_seconds": round(
                (now - datetime.fromisoformat(record["decision_at"])).total_seconds(), 3
            ),
        }
        self.decisions_head = _append(self.out / "decisions.jsonl", entry, self.decisions_head)

    def _hypotheses(self, bundle: Bundle, cutoff: datetime, seq: int) -> None:
        index = Index(bundle)
        for launch in sorted(
            bundle.launches, key=lambda item: (item.first_detected_at, item.launch_id)
        ):
            # A fixture is no market: no hypothesis about its price.
            if launch.is_fixture:
                continue
            for offset in HYPOTHESIS_OFFSETS:
                at = launch.first_detected_at + timedelta(seconds=offset)
                if at > cutoff or (launch.launch_id, offset) in self.hypotheses:
                    continue
                self.hypotheses.add((launch.launch_id, offset))
                case = strategy.read_case(index, launch, offset)
                for signal_name, band in sorted(case.signals.items()):
                    target = strategy.EXPECTED.get((signal_name, band))
                    if target is None:
                        continue
                    self.counts["hypotheses"] += 1
                    item = {
                        "study": strategy.STUDY,
                        "launch_id": launch.launch_id,
                        "decision_at": case.decision_at.isoformat(),
                        "offset_seconds": offset,
                        "evidence": {
                            "signals": case.signals,
                            "variant": case.variant,
                            "phase": case.phase,
                            "state": None if case.state is None else [str(v) for v in case.state],
                        },
                        "signal": f"{signal_name}:{band}",
                        "expected": target,
                        "threshold": str(
                            strategy.UP_MOVE if target == "UP" else strategy.DOWN_MOVE
                        ),
                        "rationale": "a-priori direction of strategy-hypotheses-v1 (EXPECTED)",
                        "confidence": "UNCALIBRATED",
                        "uncertainty": [
                            note
                            for note, holds in (
                                ("MAYHEM_ADJUSTED_PATH", case.variant != "STANDARD"),
                                (
                                    "FLOW_COVERAGE_" + case.signals.get("flow_coverage", "UNKNOWN"),
                                    case.signals.get("flow_coverage") != "COMPLETE",
                                ),
                                ("SINGLE_STATE", case.phase == "SINGLE_STATE"),
                            )
                            if holds
                        ],
                        "invalidation": INVALIDATION[target],
                        "horizons_seconds": list(HYPOTHESIS_WINDOWS),
                        "snapshot_seq": seq,
                        "label": strategy.LABEL,
                    }
                    self.hypotheses_head = _append(
                        self.out / "hypotheses.jsonl", item, self.hypotheses_head
                    )

    # -- status -------------------------------------------------------------------

    def status(self, *, final: bool) -> dict[str, Any]:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        latencies = sorted(self.latencies)
        return {
            "version": VERSION,
            "label": LABEL,
            "code_version": self.code_version,
            "final": final,
            "written_at": datetime.now(UTC).isoformat(),
            "plan": self.plan.as_json(),
            "settle_seconds": self.settle.total_seconds(),
            "snapshots_processed": len(self.snapshots),
            "last_snapshot": self.last_snapshot,
            "cases": len(set(self.processed) | set(self.refused)),
            "decisions": self.counts["decisions"],
            "pending_decisions": self.pending,
            "specialists_recomputed": self.counts["specialists_recomputed"],
            "specialists_carried": self.counts["specialists_carried"],
            "reproduction_mismatches": self.counts["reproduction_mismatches"],
            # Decided live, later folded by the queue into a following batch.
            "decisions_folded_later": len(self.superseded),
            "late_evidence": self.counts["late_evidence"],
            "refused_at_intake": {
                key.split(":", 1)[1]: value
                for key, value in sorted(self.counts.items())
                if key.startswith("refused_at_intake:")
            },
            "hypotheses": self.counts["hypotheses"],
            "roles": {
                role: dict(sorted(items.items())) for role, items in sorted(self.roles.items())
            },
            "latency_seconds": None
            if not latencies
            else {
                "p50": round(median(latencies), 3),
                "p90": round(quantiles(latencies, n=10)[-1], 3)
                if len(latencies) > 1
                else latencies[0],
                "max": round(latencies[-1], 3),
                "label": "decision instant to recorded analysis (settle, snapshot cadence)",
            },
            "latency_components_seconds": {
                key: _spread(values) for key, values in sorted(self.components.items())
            },
            "capture_latency_seconds": None
            if not self.capture
            else _spread(self.capture)
            | {"label": "TRADE: receipt after its on-chain time (MEASURED trades only)"},
            "cycle_seconds": None
            if not self.cycles
            else {"last": round(self.cycles[-1], 3), "max": round(max(self.cycles), 3)},
            "process": {
                "cpu_seconds": round(usage.ru_utime + usage.ru_stime, 3),
                "max_rss_bytes": usage.ru_maxrss
                if sys.platform == "darwin"
                else usage.ru_maxrss * 1024,
            },
            "decisions_head": self.decisions_head,
            "hypotheses_head": self.hypotheses_head,
            "trade_release": "NOT_GRANTED",
        }


def _spread(values: Sequence[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50": round(median(ordered), 3),
        "p90": round(quantiles(ordered, n=10)[-1], 3) if len(ordered) > 1 else ordered[0],
        "max": round(ordered[-1], 3),
    }


def _snapshots(root: Path) -> list[tuple[int, Path]]:
    found = []
    for path in (root / "snapshots").glob("bundle-*.json"):
        try:
            found.append((int(path.stem.split("-")[1]), path))
        except (IndexError, ValueError):
            continue
    return sorted(found)


def _observer_final(root: Path) -> bool:
    try:
        return bool(json.loads((root / "observer-status.json").read_text()).get("final"))
    except (OSError, ValueError):
        return False


def run(
    root: Path,
    code_version: str,
    *,
    poll: float = 5.0,
    settle: float = 20.0,
    idle_limit: float = 900.0,
) -> dict[str, Any]:
    analyst = Analyst(root, code_version, settle=timedelta(seconds=settle))
    analyst.open()
    stop = {"requested": False}
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stop.__setitem__("requested", True))
    idle_since = time.monotonic()
    reason = "IDLE_LIMIT"
    attempts: Counter[int] = Counter()
    given_up: set[int] = set()
    with network_locked():
        while True:
            fresh = [(seq, path) for seq, path in _snapshots(root) if seq not in analyst.snapshots]
            if fresh:
                seq, path = fresh[-1]  # the newest holds everything the older ones did
                picked = datetime.now(UTC)
                try:
                    bundle = load(path)
                except (BundleRefused, OSError):
                    # Retried on the next polls; given up only after that, and
                    # a final snapshot given up ends the run as a failure.
                    analyst.counts["snapshot_unreadable"] += 1
                    attempts[seq] += 1
                    if attempts[seq] >= UNREADABLE_ATTEMPTS:
                        given_up.add(seq)
                        analyst.snapshots.append(seq)
                else:
                    analyst.cycle(bundle, seq, picked_at=picked)
                    analyst.snapshots.extend(s for s, _ in fresh[:-1])
                _write(analyst.out / "status.json", analyst.status(final=False))
                idle_since = time.monotonic()
            elif _observer_final(root) and not any(
                seq not in analyst.snapshots for seq, _ in _snapshots(root)
            ):
                newest = max((seq for seq, _ in _snapshots(root)), default=None)
                reason = "FINAL_SNAPSHOT_UNREADABLE" if newest in given_up else "OBSERVER_FINAL"
                break
            if stop["requested"]:
                reason = "STOP_REQUESTED"
                break
            if time.monotonic() - idle_since > idle_limit:
                break
            time.sleep(poll)
    status = analyst.status(final=True) | {"stop_reason": reason}
    _write(analyst.out / "status.json", status)
    return status


def evaluate(root: Path) -> dict[str, Any]:
    """Outcomes of the sealed hypotheses, from the final snapshot (after the run)."""
    snapshots = _snapshots(root)
    if not snapshots:
        raise AnalystRefused("no snapshot to read outcomes from")
    with network_locked():
        bundle = load(snapshots[-1][1])
        index = Index(bundle)
        launches = {launch.launch_id: launch for launch in bundle.launches}
        outcomes = {(item.launch_id, item.window_seconds): item for item in bundle.outcomes}
        path = root / "analysis" / "hypotheses.jsonl"
        lines = (
            [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        )
        results: Counter[str] = Counter()
        excluded: Counter[str] = Counter()
        economics: dict[str, dict[str, list[str]]] = {}
        per_signal: dict[str, Counter[str]] = {}
        # One record per (hypothesis, horizon): which sealed hypothesis (its
        # ledger line hash), which token, which instant, which horizon, which
        # result. A hypothesis is evaluated once per horizon, and one token
        # carries hypotheses at several instants: both are counted openly.
        evaluations: list[dict[str, Any]] = []
        per_hypothesis: Counter[str] = Counter()
        per_launch: dict[str, set[str]] = {}
        for line in lines:
            item = line["record"]
            hypothesis = str(line.get("hash"))
            launch = launches.get(item["launch_id"])
            if launch is None:
                excluded["LAUNCH_NOT_IN_FINAL_SNAPSHOT"] += 1
                continue
            per_launch.setdefault(item["launch_id"], set()).add(hypothesis)
            case = strategy.read_case(index, launch, int(item["offset_seconds"]))
            for window in item["horizons_seconds"]:
                unit = strategy.forward(case, window, outcomes.get((launch.launch_id, window)))
                key = f"{item['signal']}->{item['expected']}@{item['offset_seconds']}/{window}"
                tally = per_signal.setdefault(key, Counter())
                entry: dict[str, Any] = {
                    "hypothesis_hash": hypothesis,
                    "launch_id": item["launch_id"],
                    "signal": item["signal"],
                    "expected": item["expected"],
                    "decision_at": item["decision_at"],
                    "offset_seconds": item["offset_seconds"],
                    "horizon_seconds": window,
                    "label": strategy.LABEL,
                }
                if unit.excluded is not None:
                    excluded[unit.excluded] += 1
                    tally["MISSING_OUTCOME"] += 1
                    evaluations.append(entry | {"result": "EXCLUDED", "reason": unit.excluded})
                    continue
                hit = unit.hit(item["expected"])
                results["HIT" if hit else "MISS"] += 1
                tally["HIT" if hit else "MISS"] += 1
                per_hypothesis[hypothesis] += 1
                trips: dict[str, str] = {}
                if strategy.exit_state(unit) is None:
                    # Fees as an ASSUMPTION grid per side; the entry and exit
                    # move the curve (constant-product impact of ENTRY_SOL).
                    for fee in strategy.FEE_LEVELS:
                        trip = str(strategy.round_trip(unit, fee))
                        trips[str(fee)] = trip
                        economics.setdefault(key, {}).setdefault(str(fee), []).append(trip)
                evaluations.append(
                    entry
                    | {
                        "result": "HIT" if hit else "MISS",
                        "forward_change": None if unit.change is None else str(unit.change),
                        "round_trip_by_fee": trips or None,
                        "economics": "VALUED" if trips else strategy.exit_state(unit),
                    }
                )
        evaluation_path = root / "analysis" / "evaluations.jsonl"
        descriptor = os.open(evaluation_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            for entry in evaluations:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
    content = {
        "version": VERSION,
        "label": strategy.LABEL,
        "hypotheses": len(lines),
        "evaluated": dict(results),
        "missing_outcomes": dict(sorted(excluded.items())),
        "per_hypothesis": {key: dict(value) for key, value in sorted(per_signal.items())},
        "evaluations": {
            "records": len(evaluations),
            "file": "analysis/evaluations.jsonl",
            "evaluated_hypotheses": len(per_hypothesis),
            "evaluations_per_hypothesis": dict(sorted(Counter(per_hypothesis.values()).items())),
            "launches_with_hypotheses": len(per_launch),
            "launches_with_several_hypotheses": sum(
                1 for hashes in per_launch.values() if len(hashes) > 1
            ),
            "note": "a hypothesis is evaluated once per horizon and a token carries "
            "hypotheses at several instants: evaluations are not independent samples",
        },
        "hypothetical_round_trips": {
            key: {
                fee: {
                    "n": len(values),
                    "median": str(sorted(values, key=float)[len(values) // 2]),
                }
                for fee, values in sorted(by_fee.items())
            }
            for key, by_fee in sorted(economics.items())
        },
        "economics_basis": "constant-product entry of ENTRY_SOL on the decision state and "
        "exit on the end state (impact included), fees per side as an ASSUMPTION grid",
        "economics_missing": list(strategy.ECONOMICS_MISSING),
        "selection_bias": list(strategy.SELECTION_BIAS),
        "notes": [
            "hypotheses were sealed during the run; outcomes read only here, afterwards",
            "a pilot of two hours is far below the minimum sample for any claim",
            "no executable quote, fee or latency was observed: nothing here is a profit",
        ],
    }
    _write(root / "analysis" / "evaluation.json", content)
    return content


def truncate(bundle: Bundle, at: datetime) -> Bundle:
    """What a snapshot taken at `at` would have held: nothing known later, no outcome."""
    launches = tuple(
        launch.model_copy(
            update={"observations": tuple(o for o in launch.observations if o.known_at <= at)}
        )
        for launch in bundle.launches
        if launch.first_detected_at <= at
    )
    runs = tuple(
        run.model_copy(update={"stopped_at": None, "stop_reason": None})
        if run.stopped_at is not None and run.stopped_at > at
        else run
        for run in bundle.runs
        if run.started_at <= at
    )
    wallet = bundle.wallet.model_copy(
        update={
            "available": bundle.wallet.available
            and (bundle.wallet.available_since is None or bundle.wallet.available_since <= at),
            "funding_edges": tuple(
                e for e in bundle.wallet.funding_edges if e.known_at is None or e.known_at <= at
            ),
            "creator_roles": tuple(
                r for r in bundle.wallet.creator_roles if r.known_at is None or r.known_at <= at
            ),
            "checkpoints": tuple(
                c for c in bundle.wallet.checkpoints if c.known_at is None or c.known_at <= at
            ),
        }
    )
    return bundle.model_copy(
        update={
            "launches": launches,
            "runs": runs,
            "outcomes": (),
            "wallet": wallet,
            "exported_at": at,
        }
    )


def simulate(
    bundle_path: Path, root: Path, *, every: float = 60.0, settle: float = 20.0
) -> dict[str, Any]:
    """Replay a recorded bundle AS IF live: one snapshot every `every` seconds, each
    analysed incrementally, then compared with the post-hoc event replay of the
    whole bundle at the same settled instants. SIMULATION: no provider, no run."""
    with network_locked():
        full = load(bundle_path)
        start = min(launch.first_detected_at for launch in full.launches)
        end = max(
            [o.known_at for launch in full.launches for o in launch.observations]
            + [launch.first_detected_at for launch in full.launches]
        ) + timedelta(seconds=every)
        analyst = Analyst(root, "simulation", settle=timedelta(seconds=settle))
        analyst.open()
        at, seq = start + timedelta(seconds=every), 0
        while at <= end:
            seq += 1
            analyst.cycle(truncate(full, at), seq, wall=at)
            at += timedelta(seconds=every)
        cutoff = (at - timedelta(seconds=every)) - analyst.settle
        schedule = events.build(full, analyst.plan)
        detected = {launch.launch_id: launch.first_detected_at for launch in full.launches}
        settled = {
            case: kept
            for case, triggers in schedule.triggers.items()
            if (kept := tuple(t for t in triggers if detected[case] + t.offset <= cutoff))
        }
        posthoc = pipeline.run(
            full,
            pipeline.ReplayConfig(
                mode=KnowledgeMode.STRICT, schedule=settled, schedule_digest=digest({"posthoc": 1})
            ),
        )
        reference: dict[str, dict[float, str]] = {}
        for record in posthoc.records:
            if "agents" in record:
                reference.setdefault(record["launch_id"], {})[float(record["offset_seconds"])] = (
                    decision_digest(record)
                )
        live_marks = analyst.processed
        cases = sorted(set(reference) | set(live_marks))
        equal = sum(1 for case in cases if reference.get(case) == live_marks.get(case))
        reproduced = sum(
            1
            for case, marks in reference.items()
            for offset, mark in marks.items()
            if live_marks.get(case, {}).get(offset) == mark
        )
        posthoc_only = sum(
            1
            for case, marks in reference.items()
            for offset in marks
            if offset not in live_marks.get(case, {})
        )
        live_only = {
            (case, offset)
            for case, marks in live_marks.items()
            for offset in marks
            if offset not in reference.get(case, {})
        }
        # Every post-hoc decision reproduced exactly; live extras only where the
        # post-hoc queue folded a batch it knew would be followed by another.
        consistent = sum(
            1
            for case in cases
            if all(
                live_marks.get(case, {}).get(offset) == mark
                for offset, mark in reference.get(case, {}).items()
            )
            and all(
                (case, offset) in analyst.superseded
                for offset in live_marks.get(case, {})
                if offset not in reference.get(case, {})
            )
        )
        status = analyst.status(final=True)
    return {
        "version": VERSION,
        "label": "SIMULATION: recorded bundle replayed as if live; no provider, no run",
        "bundle": {"content_sha256": full.content_sha256, "launches": len(full.launches)},
        "snapshot_every_seconds": every,
        "snapshots": seq,
        "cases": len(cases),
        "cases_identical_to_posthoc": equal,
        "cases_consistent_with_posthoc": consistent,
        "posthoc_decisions_reproduced": reproduced,
        "posthoc_only_decisions": posthoc_only,
        "live_only_decisions": len(live_only),
        "live_only_folded_posthoc": len(live_only & analyst.superseded),
        "live_decisions": status["decisions"],
        "posthoc_decisions": sum(len(v) for v in reference.values()),
        "reproduction_mismatches": status["reproduction_mismatches"],
        "late_evidence": status["late_evidence"],
        "specialists_recomputed": status["specialists_recomputed"],
        "specialists_carried": status["specialists_carried"],
        "cycle_seconds": status["cycle_seconds"],
        "cycle_seconds_mean": round(sum(analyst.cycles) / len(analyst.cycles), 3)
        if analyst.cycles
        else None,
        "latency_seconds": status["latency_seconds"],
        "latency_components_seconds": status["latency_components_seconds"],
        "process": status["process"],
        "hypotheses": status["hypotheses"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The continuous pilot's live analyst")
    commands = parser.add_subparsers(dest="command", required=True)
    live = commands.add_parser("run")
    live.add_argument("--pilot-dir", required=True, type=Path)
    live.add_argument("--code-version", required=True)
    live.add_argument("--poll", type=float, default=5.0)
    live.add_argument("--settle", type=float, default=20.0)
    live.add_argument("--idle-limit", type=float, default=900.0)
    later = commands.add_parser("evaluate")
    later.add_argument("--pilot-dir", required=True, type=Path)
    replayed = commands.add_parser("simulate")
    replayed.add_argument("--bundle", required=True, type=Path)
    replayed.add_argument("--work-dir", required=True, type=Path)
    replayed.add_argument("--every", type=float, default=60.0)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            result = run(
                args.pilot_dir.expanduser().resolve(),
                args.code_version,
                poll=args.poll,
                settle=args.settle,
                idle_limit=args.idle_limit,
            )
        elif args.command == "simulate":
            result = simulate(args.bundle, args.work_dir.expanduser().resolve(), every=args.every)
        else:
            result = evaluate(args.pilot_dir.expanduser().resolve())
    except (AnalystRefused, BundleRefused, OSError) as error:
        print(f"ANALYST_REFUSED: {error}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {k: result[k] for k in sorted(result) if k not in {"roles", "per_hypothesis"}},
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
