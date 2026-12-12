"""Read models of the six cockpit areas, per selected run.

Every method reads the observation database once (`dataset.load`, READ ONLY
transactions) and, where configured, the wallet memory (READ ONLY, bounded).
A request names a run (`run=<uuid>`), or `run=all` for every run at once
(explicitly labelled as mixed); without one, the latest run is shown, so
historical and new data are never mixed silently.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.store import LaunchRecord
from src.solana.evidence import collection
from src.solana.intelligence import budget as budget_module
from src.solana.intelligence import monitoring, rug
from src.solana.intelligence.dataset import Dataset, load
from src.solana.intelligence.dq import run_quality
from src.solana.intelligence.funding import FundingMemory, load_funding
from src.solana.intelligence.runs import RunWindow, Selection, attribute, overlaps, select_run
from src.solana.live.costs import credit_report
from src.solana.live.views import Views


class Context:
    def __init__(self, dataset: Dataset, selection: Selection) -> None:
        self.dataset = dataset
        self.selection = selection
        self.owner: dict[UUID, RunWindow | None] = {
            record.id: attribute(record.first_detected_at, dataset.runs)
            for record in dataset.launches
        }

    def launches(self, run: RunWindow | None = None) -> list[LaunchRecord]:
        wanted = run or self.selection.run
        if wanted is None:
            return list(self.dataset.launches)
        return [r for r in self.dataset.launches if self.owner.get(r.id) == wanted]

    def scoped_runs(self) -> list[RunWindow]:
        return [self.selection.run] if self.selection.run else list(self.dataset.runs)

    def unattributed(self) -> list[LaunchRecord]:
        return [r for r in self.dataset.launches if self.owner.get(r.id) is None]


class IntelligenceViews:
    def __init__(
        self,
        views: Views,
        wallet_sessions: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self.views = views
        self.wallet_sessions = wallet_sessions

    async def context(self, run: str | None) -> Context:
        dataset = await load(self.views.sessions, self.views.schema_version)
        return Context(dataset, select_run(run, dataset.runs))

    async def _funding(self) -> FundingMemory | None:
        if self.wallet_sessions is None:
            return None
        return await load_funding(self.wallet_sessions)

    # --- runs ---------------------------------------------------------------------

    async def runs(self) -> dict[str, Any]:
        found = await self.context("all")
        items = []
        for item in reversed(found.dataset.runs):  # newest first
            launches = found.launches(item)
            ids = {r.id for r in launches}
            stored = sum(1 for i in ids if i in found.dataset.launch_quality)
            approval = next(
                (
                    row
                    for row in found.dataset.budgets
                    if row["period"] == "RUN"
                    and row["period_start"] == item.approval_key
                    and row["provider"] == "HELIUS_FREE"
                ),
                None,
            )
            items.append(
                {
                    **item.as_json(),
                    "launches": len(launches),
                    "dq_records": "STORED" if stored else "HISTORICAL_NO_DQ_RECORDS",
                    "launch_quality_records": stored,
                    "approval_credits_limit": approval["credits_limit"] if approval else None,
                    "approval_requests_limit": approval["requests_limit"] if approval else None,
                    "credits_reserved": approval["credits_used"] if approval else None,
                    "requests": approval["requests"] if approval else None,
                }
            )
        return {
            "runs": items,
            "default_run_id": items[0]["run_id"] if items else None,
            "unattributed_launches": len(found.unattributed()),
            "overlaps": overlaps(found.dataset.runs),
            "attribution": "A launch belongs to the run whose window (scope start to stop) "
            "contains its first detection.",
        }

    # --- data quality ---------------------------------------------------------------

    async def quality(self, run: str | None, *, now: datetime) -> dict[str, Any]:
        found = await self.context(run)
        _, derived, outcomes = await self.views._assess_all(now)
        entries = [
            run_quality(found.dataset, item, found.launches(item), derived, outcomes, found.owner)
            for item in found.scoped_runs()
        ]
        if found.selection.run is None and found.unattributed():
            entries.append(
                run_quality(
                    found.dataset, None, found.unattributed(), derived, outcomes, found.owner
                )
            )
        return {
            "now": now.isoformat(),
            "selection": found.selection.as_json(),
            "schema_version": found.dataset.schema_version,
            "runs": entries,
        }

    # --- rug intelligence -----------------------------------------------------------

    async def rug(
        self, run: str | None, *, level: str | None, limit: int, offset: int
    ) -> dict[str, Any]:
        found = await self.context(run)
        funding = await self._funding()
        launches = found.launches()
        signals = rug.launch_signals(
            found.dataset, launches, funding.funders if funding is not None else None
        )
        by_code: Counter[str] = Counter()
        by_level: Counter[str] = Counter()
        for item in signals:
            for signal in item.signals:
                by_code[signal["code"]] += 1
                by_level[signal["level"]] += 1
        flagged = [s for s in signals if s.counts().get("REVIEW") or s.counts().get("WATCH")]
        if level == "REVIEW":
            listed = [s for s in signals if s.counts().get("REVIEW")]
        elif level == "WATCH":
            listed = [s for s in signals if s.counts().get("WATCH")]
        elif level == "CONTEXT":
            listed = [s for s in signals if s.signals]
        else:
            listed = flagged
        runs = found.scoped_runs()
        run_ids = {r.run_id for r in runs} if found.selection.run is not None else None
        creators = rug.creators(found.dataset, launches)
        return {
            "selection": found.selection.as_json(),
            "rules_version": rug.RULES_VERSION,
            "levels": list(rug.LEVELS),
            "thresholds": {k: str(v) for k, v in rug.THRESHOLDS.items()},
            "catalog": [rule.as_json() for rule in rug.CATALOG],
            "summary": {
                "launches_assessed": len(signals),
                "launches_review": sum(1 for s in signals if s.counts().get("REVIEW")),
                "launches_watch_only": sum(
                    1 for s in signals if s.counts().get("WATCH") and not s.counts().get("REVIEW")
                ),
                "launches_without_signal": sum(1 for s in signals if not s.signals),
                "by_code": dict(sorted(by_code.items())),
                "by_level": dict(sorted(by_level.items())),
            },
            "launches": {
                "total": len(listed),
                "items": [s.as_json() for s in listed[offset : offset + limit]],
            },
            "stream": rug.stream_signals(
                run_ids, [r.stats for r in runs], found.dataset.samples, found.dataset.findings
            ),
            "coverage": {
                "holders_read": sum(
                    1
                    for r in launches
                    if any(
                        s.launch_id == r.id and s.kind == "HOLDERS" for s in found.dataset.snapshots
                    )
                ),
                "mint_read": len(
                    {
                        s.launch_id
                        for s in found.dataset.snapshots
                        if s.kind == "MINT" and s.status == "DECODED"
                    }
                    & {r.id for r in launches}
                ),
                "launches": len(launches),
                "wallet_funding": funding.coverage(creators)
                if funding is not None
                else {
                    "available": False,
                    "reason": "WALLET_DATABASE_NOT_CONFIGURED",
                },
            },
            "disclaimer": "Signals are observations for review, not a rug classification and "
            "not a probability. MAYHEM mode, missing data and provider errors are no fraud "
            "evidence.",
        }

    # --- monitoring -----------------------------------------------------------------

    async def monitoring(self, run: str | None) -> dict[str, Any]:
        found = await self.context(run)
        funding_free = rug.launch_signals(found.dataset, found.launches(), None)
        review = {s.record.id for s in funding_free if s.counts().get("REVIEW")}
        reports = []
        for item in found.scoped_runs():
            launches = found.launches(item)
            ids = {r.id for r in launches}
            windows = [w for w in found.dataset.windows if w.launch_id in ids]
            reports.append(
                {
                    "coverage": monitoring.coverage(found.dataset, item, launches),
                    "windows": monitoring.window_classes(
                        windows,
                        [q for q in found.dataset.outcome_quality if q.launch_id in ids],
                        found.owner,
                    ),
                    "replay": monitoring.replay(
                        item,
                        launches,
                        windows,
                        review_ids=review & ids,
                        recorded=monitoring.recorded_numbers(
                            found.dataset, item, launches, windows
                        ),
                    )
                    if item.finished
                    else {"kind": "SIMULATION", "available": False, "reason": "RUN_NOT_FINISHED"},
                }
            )
        return {
            "selection": found.selection.as_json(),
            "runs": reports,
            "active_monitoring": "NONE: the cockpit starts no process and calls no provider.",
        }

    async def collection_plan(self, run: str | None) -> dict[str, Any]:
        """The prepared, disabled next collection, simulated on the recorded runs.

        Nothing here starts, approves or reserves anything: the figures are a
        planner simulation on recorded detection times, never a provider bill.
        Fixture launches are left out.
        """
        found = await self.context(run)
        simulation: list[dict[str, Any]] = []
        for item in found.scoped_runs():
            launches = [
                (str(r.id), r.first_detected_at, None, r.creator is not None)
                for r in found.launches(item)
                if not r.is_fixture
            ]
            simulation.extend(collection.simulate_launches(item.label, launches))
        return {"selection": found.selection.as_json(), **collection.proposal(simulation)}

    # --- system & budget ------------------------------------------------------------

    async def budget(self, run: str | None) -> dict[str, Any]:
        found = await self.context(run)
        return {
            "selection": found.selection.as_json(),
            **budget_module.budget_report(found.dataset, found.selection.run),
        }

    # --- overview -------------------------------------------------------------------

    async def overview(self, run: str | None, *, now: datetime) -> dict[str, Any]:
        found = await self.context(run)
        launches = found.launches()
        funding = await self._funding()
        signals = rug.launch_signals(
            found.dataset, launches, funding.funders if funding is not None else None
        )
        _, derived, outcomes = await self.views._assess_all(now)
        quality = [
            run_quality(found.dataset, item, found.launches(item), derived, outcomes, found.owner)
            for item in found.scoped_runs()
        ]
        values: Counter[str] = Counter()
        for entry in quality:
            values.update(entry["windows"]["value_classes"])
        stats = [item.stats for item in found.scoped_runs()]
        claims: Counter[str] = Counter()
        for item in stats:
            for key in ("migrations_matched", "migrations_unmatched", "launches_created"):
                claims[key] += int(((item.get("claims") or {}).get(key)) or 0)
        top = [s.as_json() for s in signals if s.counts().get("REVIEW")][:5]
        latest = found.dataset.runs[-1] if found.dataset.runs else None
        modes: Counter[str] = Counter()
        bases: Counter[str] = Counter()
        for record in launches:
            stored = found.dataset.launch_quality.get(record.id)
            if stored is not None:
                modes[str(stored.get("launch_mode"))] += 1
                bases["STORED"] += 1
            elif record.id in derived:
                modes[derived[record.id].mode.value] += 1
                bases["DERIVED_AT_READ_TIME"] += 1
        mode_basis = "MIXED" if len(bases) > 1 else next(iter(bases), "NONE")
        return {
            "now": now.isoformat(),
            "selection": found.selection.as_json(),
            "observation": {
                "latest_run": latest.as_json() if latest else None,
                "running": bool(latest and not latest.finished),
                "runs": len(found.dataset.runs),
                "active_processes": "NONE started by the cockpit",
            },
            "discovery": {
                "launches": len(launches),
                "phases": dict(sorted(Counter(r.phase.value for r in launches).items())),
                "modes": dict(sorted(modes.items())),
                "mode_basis": mode_basis,
                "migrations_matched": claims["migrations_matched"] if stats else None,
                "migrations_unmatched": claims["migrations_unmatched"] if stats else None,
            },
            "coverage": {
                "dq_records": [
                    {"run": e["run"]["label"] if e["run"] else None, "dq_records": e["dq_records"]}
                    for e in quality
                ],
                "value_classes": dict(sorted(values.items())),
                "creation_time_unknown": sum(1 for r in launches if r.created_at is None),
                "holders_read": len(
                    {s.launch_id for s in found.dataset.snapshots if s.kind == "HOLDERS"}
                    & {r.id for r in launches}
                ),
            },
            "anomalies": {
                "launches_review": sum(1 for s in signals if s.counts().get("REVIEW")),
                "launches_watch": sum(1 for s in signals if s.counts().get("WATCH")),
                "by_code": dict(
                    sorted(Counter(x["code"] for s in signals for x in s.signals).items())
                ),
                "top_review": top,
                "note": "Signals for review, not a rug classification.",
            },
            "budget": _budget_line(found.dataset, found.scoped_runs()),
        }


def _budget_line(dataset: Dataset, runs: Sequence[RunWindow]) -> list[dict[str, Any]]:
    lines = []
    for item in runs:
        row = next(
            (
                r
                for r in dataset.budgets
                if r["period"] == "RUN"
                and r["provider"] == "HELIUS_FREE"
                and r["period_start"] == item.approval_key
            ),
            None,
        )
        if row is None:
            continue
        report = credit_report(
            row["provider"],
            row["period"],
            row["period_start"],
            row["credits_used"],
            row["by_method"],
        )
        lines.append(
            {
                "run": item.label,
                "approval_credits_limit": row["credits_limit"],
                "credits_reserved": row["credits_used"],
                "credits_billed": report.get("billed"),
                "billed_basis": report.get("billed_basis"),
            }
        )
    return lines


__all__ = ["Context", "IntelligenceViews"]
