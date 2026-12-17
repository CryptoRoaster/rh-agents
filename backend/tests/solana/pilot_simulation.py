"""Offline validation: pilot rule sets against each other on one synthetic stream.

PILOT02 against PILOT03 (RH-MARKET-INTELLIGENCE-OPTIMIZATION-01), and PILOT03
against PILOT04 (RH-TRADE-FLOW-RECOVERY-01, `--rules PILOT03,PILOT04` with
`--creation-trade --refused-share 0.52`: the creation carries the creator's
first buy and that share of market transactions is refused as version 1,
both stated ASSUMPTIONS from PILOT03's own counts).

SIMULATED (`load_fixture.LABEL`): the real observer (`CombinedObserver`, FIXTURE
mode) runs both rule sets under PILOT02's run limits on the identical made-up
stream, in virtual time. No provider, no network, no approval. The numbers say
how the scheduler and the budget behave, never anything about the market.

    uv run python -m tests.solana.pilot_simulation --out result.json
"""

import argparse
import asyncio
import json
import sys
import tempfile
import traceback
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.discovery.sql import SCHEMA, account_snapshots, launches
from src.solana.evidence import schema_v4
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.load_fixture import (
    LABEL,
    PILOT02_DISCOVERY_SECONDS,
    PILOT02_LAUNCHES,
    LoadHeliusFixturePort,
    LoadPumpPortalPort,
    activity,
    build_load_scenario,
)
from src.solana.live.pilot import PilotOutput
from src.solana.live.pumpportal import PUMPPORTAL_URL
from src.solana.live.run import PILOT01_CAPS, PILOT02, PILOT03, PILOT04, PILOT05
from src.solana.persistence import MIGRATIONS, migrate
from tests.solana.live_support import SimulatedClock

RULES = {"PILOT02": PILOT02, "PILOT03": PILOT03, "PILOT04": PILOT04, "PILOT05": PILOT05}
# VECTOR's flow requirement (`src.agents.vector.offline`): coverage from the
# detection COMPLETE or NET_FLOW_ONLY, its horizon at most 120 s behind.
FLOW_LAG_SECONDS = 120.0
GRID_SECONDS = 15.0


def _variant(name: str) -> tuple[str, dict[str, dict[str, Any]]]:
    """`PILOT05` or an explored variant `PILOT05:depth.focus_backlog_transactions=10`
    (exploration only: the frozen rules are the ones in `run.py`)."""
    base, *changes = name.split(":")
    fields: dict[str, dict[str, Any]] = {"depth": {}, "ladder": {}}
    for change in changes:
        target, value = change.split("=", 1)
        part, field = target.split(".", 1)
        fields[part][field] = type(getattr(getattr(RULES[base], part), field))(float(value))
    return base, fields


def _config(name: str, duration: float, discovery: float) -> CombinedConfig:
    base, fields = _variant(name)
    approval = RULES[base]
    assert approval.depth is not None and approval.ladder is not None
    approval = replace(
        approval,
        depth=replace(approval.depth, **fields["depth"]),
        ladder=replace(approval.ladder, **fields["ladder"]),
    )
    assert approval.depth is not None and approval.ladder is not None
    depth = approval.depth
    if discovery != depth.discovery_seconds:  # a shorter stream: the same rules, scaled window
        depth = replace(depth, discovery_seconds=discovery)
    return CombinedConfig(
        mode=CombinedMode.FIXTURE,
        approval_key=f"SIMULATION-{name}"[:60],
        duration_seconds=duration,
        run_limits=dict(approval.run_limits),
        stop_on_helius_exhausted=True,
        allowed_methods=approval.allowed_methods,
        helius_attempts_per_second=approval.helius_attempts_per_second,
        helius_credit_rate=approval.helius_credit_rate,
        single_run=True,
        run_scope=True,
        stop_on_rate_limited=True,
        depth=depth,
        ladder=approval.ladder,
        caps=approval.caps or PILOT01_CAPS,
        **({} if approval.pilot_options is None else approval.pilot_options.combined()),
    )


async def _sessions(path: Path) -> Any:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}",
        connect_args={"timeout": 30},
        execution_options={"schema_translate_map": {SCHEMA: None}},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection: Any, _: Any) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    async def no_isolation(connection: Any) -> None:
        del connection

    async with engine.begin() as connection:
        await migrate(connection, before=no_isolation)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _rows(sessions: Any, table: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(select(table))).mappings())


async def simulate(
    name: str,
    work: Path,
    *,
    launches_n: int = PILOT02_LAUNCHES,
    discovery: float = PILOT02_DISCOVERY_SECONDS,
    duration: float = 6_900,
    delay_seconds: float = 0.0,
    creation_trade: bool = False,
    refused_share: float = 0.0,
) -> dict[str, Any]:
    clock = SimulatedClock()
    scenario = build_load_scenario(clock.start, launches=launches_n, discovery_seconds=discovery)
    engine, sessions = await _sessions(work / f"{name.replace(':', '_')}.db")
    ws = LoadPumpPortalPort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = LoadHeliusFixturePort(
        scenario,
        ws,
        delay_seconds=delay_seconds,
        sleep=clock.sleep,
        creation_trade=creation_trade,
        refused_share=refused_share,
    )
    folder = name.replace(":", "_").replace("=", "-")
    (work / folder).mkdir(mode=0o700)
    run = CombinedObserver(
        _config(name, duration, discovery),
        sessions=clock.track(sessions),
        pilot=PilotOutput.create(work / folder / "run"),
        schema=len(MIGRATIONS),
        ws_port=ws,
        ws_url=PUMPPORTAL_URL,
        http_port=http,
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    failures: list[str] = []
    fail = run._fail

    def record(error: BaseException) -> None:  # the cause stays in the result
        failures.append("".join(traceback.format_exception(error)[-6:]))
        fail(error)

    run._fail = record  # type: ignore[method-assign]
    try:
        result = await run.run(asyncio.Event())
        metrics = await _metrics(name, run, result.stop_reason, sessions, scenario, http, clock)
        return metrics | {"failures": failures}
    finally:
        await engine.dispose()


async def _metrics(
    name: str,
    run: CombinedObserver,
    stop: str,
    sessions: Any,
    scenario: Any,
    http: Any,
    clock: SimulatedClock,
) -> dict[str, Any]:
    tasks = await _rows(sessions, schema_v4.depth_tasks)
    trades = await _rows(sessions, schema_v4.trade_observations)
    followed = await _rows(sessions, schema_v4.depth_followed)
    reads = await _rows(sessions, account_snapshots)
    launch_rows = await _rows(sessions, launches)
    by_mint = {row["mint"]: row["id"] for row in launch_rows}
    label_of = {by_mint.get(launch.mint): launch.label for launch in scenario.launches}
    classes = {
        launch.label: activity(launch.label, "pilot-load-fixture-v1")
        for launch in scenario.launches
    }
    states: dict[str, Counter[str]] = defaultdict(Counter)
    for row in tasks:
        states[row["need"]][
            row["state"] if not row["reason"] else f"{row['state']}:{row['reason']}"
        ] += 1
    decoded = [row for row in trades if row["source"] != "PUMPPORTAL_STREAM"]
    traded = {row["launch_id"] for row in decoded}
    followed_ids = {row["launch_id"] for row in followed}
    followed_class = Counter(
        classes[label_of[launch_id]] for launch_id in followed_ids if launch_id in label_of
    )
    truth = {
        launch_id: len(http.trades[label_of[launch_id]])
        for launch_id in followed_ids
        if launch_id in label_of
    }
    captured = Counter(row["launch_id"] for row in decoded)
    # Curve reads of one launch for two purposes within 30 s (merged reads remove them).
    by_launch: dict[Any, list[Any]] = defaultdict(list)
    for row in reads:
        if row["kind"] == "CURVE":
            by_launch[row["launch_id"]].append((row["read_at"], row["purpose"]))
    twice = 0
    for items in by_launch.values():
        items.sort()
        twice += sum(
            1
            for (a, pa), (b, pb) in zip(items, items[1:], strict=False)
            if pa != pb and b - a < timedelta(seconds=30)
        )
    early = [row for row in tasks if row["need"] == "EARLY_OBSERVATION"]
    # Trades by kind (RH-TRADE-FLOW-RECOVERY-01): the creation's creator buy
    # apart from the market's buys and sells; windows by what they observed.
    first_signature = {row["id"]: row["first_signature"] for row in launch_rows}
    creator_of = {row["id"]: row["creator"] for row in launch_rows}
    mix: Counter[str] = Counter()
    for row in decoded:
        if row["signature"] == first_signature.get(row["launch_id"]):
            mix["CREATOR_FIRST_BUY"] += 1
        elif row["trader"] == creator_of.get(row["launch_id"]):
            mix[f"CREATOR_{row['side']}"] += 1
        else:
            mix[f"MARKET_{row['side']}"] += 1
    windows = await _rows(sessions, schema_v4.trade_windows)
    observed = Counter(str((row["metrics"] or {}).get("observation")) for row in windows)
    market = mix["MARKET_BUY"] + mix["MARKET_SELL"]
    with_market = {
        row["launch_id"]
        for row in decoded
        if row["signature"] != first_signature.get(row["launch_id"])
        and row["trader"] != creator_of.get(row["launch_id"])
    }
    windows_quality = window_quality(windows, launch_rows, followed, decoded, run.helius_reserved)
    depth_report = run.depth.report.as_dict() if run.depth is not None else {}
    ladder = run.ladder.summary() if run.ladder is not None else {}
    end = clock.wall()
    return {
        "label": f"SIMULATED ({LABEL})",
        "rules": name,
        "stop_reason": stop,
        "launches_in_stream": len(scenario.launches),
        "launches_detected": len(launch_rows),
        "ladder_reached": ladder.get("reached"),
        "deep_follows": len(followed_ids),
        "deep_follows_by_activity_class": dict(sorted(followed_class.items())),
        "depth_task_states": {need: dict(sorted(c.items())) for need, c in sorted(states.items())},
        "early_observation_missed": sum(1 for row in early if row["state"] == "MISSED_DEADLINE"),
        "decoded_trades": len(decoded),
        "launches_with_decoded_trades": len(traded),
        "followed_trades_in_stream": sum(truth.values()),
        "followed_trade_capture_share": None
        if not truth
        else round(
            sum(min(captured[k], v) for k, v in truth.items()) / max(1, sum(truth.values())), 3
        ),
        "trade_mix": dict(sorted(mix.items())),
        "market_trades": market,
        "launches_with_market_trades": len(with_market),
        "window_observations": dict(sorted(observed.items())),
        "transactions_refused_unsupported_version": len(getattr(http, "refused", [])),
        "reserved_credits_per_market_trade": None
        if not market
        else round(run.helius_reserved / market, 1),
        "requests_per_market_trade": None if not market else round(run.helius_attempts / market, 1),
        "curve_batch_budget_refusals": depth_report.get("errors", {}).get("CURVE_BATCH_BUDGET", 0),
        "curve_reads": sum(1 for row in reads if row["kind"] == "CURVE"),
        "curve_reads_twice_within_30s": twice,
        "helius_reserved_credits": run.helius_reserved,
        "helius_requests": run.helius_attempts,
        "simulated_seconds": round(clock.now, 1),
        "paced_at_end_by_day_plan": 150 + int(10_400 / 86_400 * clock.now),
        "pacing": None if run.budget is None else run.budget.document() | run.budget.status(end),
        "depth_report": {
            key: depth_report.get(key)
            for key in (
                "trades_stored",
                "trade_decode",
                "windows",
                "budget_waits",
                "requests",
                "focus",
                "backlog_reads",
                "late_confirmed",
            )
        },
        "depth_reserved_credits": depth_report.get("reserved_credits"),
        "ladder_stage_reasons": ladder.get("stage_reasons"),
        "window_quality": windows_quality,
    }


def _percentiles(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)

    def at(share: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(share * len(ordered)))], 1)

    return {"n": len(ordered), "p50": at(0.5), "p90": at(0.9), "max": round(ordered[-1], 1)}


def _flow_status(
    rows: list[tuple[Any, Any, str, Any]], detected: Any, at: Any
) -> tuple[str, float | None]:
    """`market.coverage` on the windows known at `at`: status and horizon lag."""
    known = [(start, end, kind) for start, end, kind, seen in rows if seen <= at]
    if not known:
        return "NOT_CAPTURED", None
    rank = {"COMPLETE": 3, "QUIET": 2, "GAP": 1}
    lo = min(start for start, _, _ in known)
    hi = max(end for _, end, _ in known)
    cuts = sorted({lo, hi, *(t for s, e, _ in known for t in (s, e))})
    kinds: set[str] = set()
    for left, right in zip(cuts, cuts[1:], strict=False):
        over = [kind for start, end, kind in known if start <= left and end >= right]
        kinds.add(max(over, key=lambda k: rank[k]) if over else "UNCOVERED")
    if kinds & {"GAP", "UNCOVERED"} or lo > detected:
        status = "PARTIAL"
    elif "QUIET" in kinds:
        status = "NET_FLOW_ONLY"
    else:
        status = "COMPLETE"
    return status, (at - hi).total_seconds()


def window_quality(
    windows: list[Any],
    launch_rows: list[Any],
    followed: list[Any],
    decoded: list[Any],
    reserved: int,
) -> dict[str, Any]:
    """RH-TRADE-WINDOW-COMPLETENESS-01: what the windows prove, per followed launch.

    - complete active windows: complete, with at least one signature read;
    - consecutive: complete windows each starting where the previous ended
      (the export's coverage chain), counted per chain of two or more;
    - flow-ready instants: every 15 s of a followed launch's follow-up at which
      its coverage from detection (windows known by then) is COMPLETE or
      NET_FLOW_ONLY with a horizon at most 120 s old (VECTOR's flow rule);
    - trade data age: at those 15 s instants, now minus the coverage horizon;
    - capture latency: receipt minus on-chain time of each decoded trade.
    """
    detected = {row["id"]: row["first_detected_at"] for row in launch_rows}
    by_launch: dict[Any, list[Any]] = defaultdict(list)
    for row in windows:
        by_launch[row["launch_id"]].append(row)
    complete_active = complete_quiet = 0
    chains: list[int] = []
    launches_complete = 0
    ready = instants = 0
    ages: list[float] = []
    ready_launches = 0
    for launch_id, items in by_launch.items():
        items.sort(key=lambda row: (row["window_end"], row["window_start"]))
        rows: list[tuple[Any, Any, str, Any]] = []
        chain, previous = 0, None
        any_complete = False
        for row in items:
            metrics = row["metrics"] or {}
            observation = metrics.get("observation")
            if row["complete"]:
                any_complete = True
                if observation == "COMPLETE":
                    complete_active += 1
                else:
                    complete_quiet += 1
                chain = chain + 1 if previous is not None and row["window_start"] == previous else 1
                previous = row["window_end"]
                rows.append((row["window_start"], row["window_end"], "COMPLETE", row["known_at"]))
            else:
                if chain >= 2:
                    chains.append(chain)
                chain, previous = 0, None
                kind = "QUIET" if metrics.get("curve_unchanged") else "GAP"
                rows.append((row["window_start"], row["window_end"], kind, row["known_at"]))
        if chain >= 2:
            chains.append(chain)
        launches_complete += any_complete
        follow = [row for row in followed if row["launch_id"] == launch_id]
        if not follow or launch_id not in detected:
            continue
        at = follow[0]["selected_at"]
        end = follow[0]["follow_until"]
        launch_ready = False
        while at <= end:
            status, lag = _flow_status(rows, detected[launch_id], at)
            instants += 1
            if lag is not None:
                ages.append(lag)
            if status in {"COMPLETE", "NET_FLOW_ONLY"} and lag is not None:
                if lag <= FLOW_LAG_SECONDS:
                    ready += 1
                    launch_ready = True
            at += timedelta(seconds=GRID_SECONDS)
        ready_launches += launch_ready
    complete = complete_active + complete_quiet
    # Backfill: trades that happened before the launch was selected (inevitably
    # old when read); live: trades after the selection (the capture's freshness).
    catch_up, later = [], []
    selected = {row["launch_id"]: row["selected_at"] for row in followed}
    for row in decoded:
        if row["occurred_at"] is None or row["launch_id"] not in selected:
            continue
        latency = (row["received_at"] - row["occurred_at"]).total_seconds()
        if row["occurred_at"] < selected[row["launch_id"]]:
            catch_up.append(latency)
        else:
            later.append(latency)
    return {
        "windows": len(windows),
        "complete_windows": complete,
        "complete_active_windows": complete_active,
        "complete_no_activity_windows": complete_quiet,
        "consecutive_chains": len(chains),
        "windows_in_consecutive_chains": sum(chains),
        "longest_chain": max(chains, default=0),
        "launches_with_complete_window": launches_complete,
        "reserved_credits_per_complete_active_window": None
        if not complete_active
        else round(reserved / complete_active, 1),
        "flow_ready_instants": ready,
        "follow_instants": instants,
        "launches_flow_ready_at_some_instant": ready_launches,
        "trade_data_age_seconds": _percentiles(ages),
        "capture_latency_seconds": {
            "all": _percentiles(catch_up + later),
            "before_selection": _percentiles(catch_up),
            "after_selection": _percentiles(later),
        },
    }


async def compare(
    work: Path, *, rules: tuple[str, ...] = ("PILOT02", "PILOT03"), **kwargs: Any
) -> dict[str, Any]:
    out = {name: await simulate(name, work, **kwargs) for name in rules}
    return {
        "label": "SIMULATED: identical synthetic stream, PILOT02's run limits, virtual time",
        "parameters": kwargs,
        "results": out,
    }


AGENT_ROLES = ("VECTOR", "PULSE", "ANCHOR")


def agent_coverage(run_dir: Path, every: float = 60.0) -> dict[str, Any]:
    """A/B/C per role over the run's final snapshot, replayed AS IF live.

    `liveanalyst.simulate` (causal, settled) on the last bundle the simulated
    observer wrote; classes as in docs/trade-flow-recovery.md: (A) the role
    abstained, data missing; (B) assessed, no usable verdict; (C) a usable
    verdict (`pipeline.USABLE`). Counts are decisions and distinct launches.
    """
    from src.offline import liveanalyst
    from src.offline.contract import content_digest
    from src.offline.pipeline import USABLE

    bundles = sorted((run_dir / "snapshots").glob("bundle-*.json"))
    if not bundles:
        return {"status": "NO_SNAPSHOT"}
    # COMMANDER's intake refuses fixture markets, rightly: a synthetic market
    # never starts a workflow. To see what the roles WOULD read, the copy marks
    # its launches as tests/offline/builder's synthetic launches are marked (the
    # run stays a fixture run). Test harness only; the observer's snapshot stays.
    raw = json.loads(bundles[-1].read_text())
    for launch in raw["launches"]:
        launch["is_fixture"] = False
    raw["content_sha256"] = content_digest(raw)
    root = run_dir.parent / f"{run_dir.parent.name}-analyst"
    root.mkdir(mode=0o700)
    copy = root / "bundle-final-synthetic.json"
    copy.write_text(json.dumps(raw))
    replay = liveanalyst.simulate(copy, root, every=every)
    counts: dict[str, Counter[str]] = {role: Counter() for role in AGENT_ROLES}
    launches: dict[str, dict[str, set[str]]] = {role: defaultdict(set) for role in AGENT_ROLES}
    verdicts: dict[str, Counter[str]] = {role: Counter() for role in AGENT_ROLES}
    for line in (root / "analysis" / "decisions.jsonl").read_text().splitlines():
        entry = json.loads(line)
        record = entry.get("record") or entry
        agents = record.get("agents") or {}
        analysis = record.get("analysis") or {}
        for role in AGENT_ROLES:
            if role not in agents:
                continue
            verdict = agents[role].get("verdict")
            status = (analysis.get(role) or {}).get("status")
            if verdict in USABLE[role]:
                klass = "C"
            elif status == "ABSTAINED":
                klass = "A"
            else:
                klass = "B"
            counts[role][klass] += 1
            launches[role][klass].add(record["launch_id"])
            verdicts[role][str(verdict)] += 1
    return {
        "label": "SIMULATED: final synthetic snapshot replayed as if live",
        "replay": {
            key: replay.get(key)
            for key in ("live_decisions", "posthoc_decisions", "reproduction_mismatches")
        },
        "classes": {
            role: {
                klass: {"decisions": counts[role][klass], "launches": len(launches[role][klass])}
                for klass in ("A", "B", "C")
            }
            for role in AGENT_ROLES
        },
        "verdicts": {role: dict(verdicts[role]) for role in AGENT_ROLES},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--launches", type=int, default=PILOT02_LAUNCHES)
    parser.add_argument("--discovery", type=float, default=PILOT02_DISCOVERY_SECONDS)
    parser.add_argument("--duration", type=float, default=6_900)
    parser.add_argument("--delay", type=float, default=0.0)
    parser.add_argument("--rules", default="PILOT02,PILOT03")
    parser.add_argument("--creation-trade", action="store_true")
    parser.add_argument("--refused-share", type=float, default=0.0)
    parser.add_argument(
        "--work", type=Path, default=None, help="keep the runs' outputs (snapshots) here"
    )
    parser.add_argument(
        "--agents", action="store_true", help="A/B/C per role on each run's final snapshot"
    )
    args = parser.parse_args(argv)
    if args.work is not None:
        args.work.mkdir(mode=0o700)
    with (
        tempfile.TemporaryDirectory() if args.work is None else nullcontext(str(args.work))
    ) as work:
        result = asyncio.run(
            compare(
                Path(work),
                launches_n=args.launches,
                discovery=args.discovery,
                duration=args.duration,
                delay_seconds=args.delay,
                rules=tuple(args.rules.split(",")),
                creation_trade=args.creation_trade,
                refused_share=args.refused_share,
            )
        )
        if args.agents:
            for name in result["results"]:
                folder = name.replace(":", "_").replace("=", "-")
                result["results"][name]["agent_coverage"] = agent_coverage(
                    Path(work) / folder / "run"
                )
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True, default=str))
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
