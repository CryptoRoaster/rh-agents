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
from src.solana.live.run import PILOT01_CAPS, PILOT02, PILOT03, PILOT04
from src.solana.persistence import MIGRATIONS, migrate
from tests.solana.live_support import SimulatedClock

RULES = {"PILOT02": PILOT02, "PILOT03": PILOT03, "PILOT04": PILOT04}


def _config(name: str, duration: float, discovery: float) -> CombinedConfig:
    approval = RULES[name]
    assert approval.depth is not None and approval.ladder is not None
    depth = approval.depth
    if discovery != depth.discovery_seconds:  # a shorter stream: the same rules, scaled window
        depth = replace(depth, discovery_seconds=discovery)
    return CombinedConfig(
        mode=CombinedMode.FIXTURE,
        approval_key=f"SIMULATION-{name}",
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
    engine, sessions = await _sessions(work / f"{name}.db")
    ws = LoadPumpPortalPort(scenario, monotonic=clock.monotonic, sleep=clock.sleep)
    http = LoadHeliusFixturePort(
        scenario,
        ws,
        delay_seconds=delay_seconds,
        sleep=clock.sleep,
        creation_trade=creation_trade,
        refused_share=refused_share,
    )
    (work / name).mkdir(mode=0o700)
    run = CombinedObserver(
        _config(name, duration, discovery),
        sessions=clock.track(sessions),
        pilot=PilotOutput.create(work / name / "run"),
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
            for key in ("trades_stored", "trade_decode", "windows", "budget_waits", "requests")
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
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as work:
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
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True, default=str))
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
