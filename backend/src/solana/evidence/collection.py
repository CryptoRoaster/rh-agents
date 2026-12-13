"""The next targeted collection, as a complete and DISABLED package.

This module describes the proposed run and can simulate it on recorded
launches. It cannot start anything: `ENABLED` is False, `start` always
refuses, and no approval key exists for it. Activating it needs, in this
order: an operator decision on the open points (`OPEN_DECISIONS`), a new
approval (never a reused one), the schema-v4 migration on a backed-up
database, and a code change that wires a runner to it. None of that happens
here.

Every credit figure is a plan: RESERVED at the conservative per-method
reservation, EXPECTED from the confirmed per-method bill where one exists.
Nothing is a provider bill, and no dashboard usage is assumed.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from src.solana.evidence import holders, planner, schema_v4
from src.solana.live.costs import (
    COST_MODEL_VERSION,
    HELIUS_DAILY_CREDITS,
    HELIUS_EXPECTED_CREDITS,
    HELIUS_RESERVED_CREDITS,
    cost_calibration_status,
)

PLAN_VERSION: Final = "evidence-depth-collection-v1"
ENABLED: Final = False
APPROVAL_KEY: Final = None  # none exists; one would be created by the operator only

OBSERVATION_MINUTES: Final = 45
# Launches admitted to follow-up evidence, in detection order; the rest are only listed.
MAX_FOLLOWED_LAUNCHES: Final = 60


class CollectionDisabled(RuntimeError):
    """The prepared collection is not authorised: nothing starts."""


def start(*_: Any, **__: Any) -> None:
    raise CollectionDisabled(
        f"{PLAN_VERSION} is disabled: no approval exists and schema v4 is not applied"
    )


def proposed_limits(window_start: datetime) -> planner.Limits:
    """The hard limits the proposal asks for (never more than these)."""
    return planner.Limits(
        # Below the internal Helius day cap (HELIUS_DAILY_CREDITS, 20 000 reserved),
        # with room for the day's other consumers.
        max_reserved_credits=18_000,
        credit_rate=2_000,
        rate_window=timedelta(seconds=300),
        max_rps=5,
        max_concurrency=2,
        max_requests=6_000,
        window_start=window_start,
        window_end=window_start + timedelta(minutes=OBSERVATION_MINUTES + 31),
        max_queue=400,
        max_transactions=10,
    )


PUMPPORTAL_LIMITS: Final = {
    "methods": ["subscribeNewToken", "subscribeMigration"],
    "paid_methods_used": [],
    "max_messages": 10_000,
    "max_bytes": 20_000_000,
    "max_messages_per_minute": 2_000,
    "max_reconnects": 20,
    "min_seconds_between_connects": 5,
}

ABORT_CONDITIONS: Final = (
    "reserved credits would exceed max_reserved_credits (controlled stop, STOPPED_BUDGET)",
    "credit rate window full for longer than the useful life of the most urgent task",
    "HTTP 429 from Helius three times within 60 s (stop; no retry storm)",
    "any provider response that fails schema validation more than 20 times (stop)",
    "PumpPortal message, byte, rate or reconnect cap reached",
    "provider deadline reached (no request starts after it; drain 30 s, then stop)",
    "watchdog identity v2 cannot be written or claimed (refused before the approval is used)",
    "the database is not at schema version 4 or fails the isolation check",
    "kill switch, stop file or SIGTERM",
)

OPEN_DECISIONS: Final = (
    {
        "id": "TRADE_SOURCE",
        "question": "Which trade source for TRADE_ACTIVITY?",
        "options": [
            "A: Helius getSignaturesForAddress on the curve + getTransaction per signature "
            "(confirmed, MEASURED; reserved 10 credits each, LIVE02 billed 1; capped at "
            "10 transactions per window) — recommended",
            "B: PumpPortal subscribeTokenTrade (PROVIDER_STATED, processed commitment; paid "
            "0.01 SOL per 10 000 events, needs an API key and a funded wallet) — not authorised",
            "C: Helius logsSubscribe per curve account (WebSocket, 2 credits per 0.1 MB; volume "
            "unknown until measured) — needs a metered pilot first",
        ],
        "risk": "A misses trades beyond the cap per window (windows then incomplete); "
        "B adds a key and a wallet to the system; C has no measured volume yet",
    },
    {
        "id": "SCHEMA_V4",
        "question": "Apply discovery schema version 4 to a new observation database?",
        "options": [
            "new database solana_discovery_live04 at v4 (recommended: LIVE02/03 stay untouched)",
            "migrate the existing database to v4 after a backup",
        ],
        "risk": "the read-only cockpit at v3 refuses a v4 database until its code reads v4",
    },
    {
        "id": "ISSUE_114",
        "question": "SELL-block reasons (HOLDERS_UNKNOWN, HOLDER_METRICS_UNKNOWN, TOKEN_UNKNOWN)",
        "options": ["see docs/issue-114-sell-block-diagnosis.md"],
        "risk": "no effect on this collection (no trading); listed so it is not forgotten",
    },
)


def cost_model() -> list[dict[str, Any]]:
    rows = []
    for method in sorted(
        {m for calls in planner.METHOD_CALLS.values() for m in calls} | {"getTransaction"}
    ):
        expected, basis = HELIUS_EXPECTED_CREDITS.get(method, (None, None))
        rows.append(
            {
                "method": method,
                "reserved_credits": HELIUS_RESERVED_CREDITS[method],
                "expected_credits": expected,
                "expected_basis": None if basis is None else basis.value,
            }
        )
    return rows


def check_limits(limits: planner.Limits) -> None:
    """The proposal may never reserve more than the internal Helius day cap."""
    if limits.max_reserved_credits > HELIUS_DAILY_CREDITS:
        raise ValueError("a run may not reserve more than the Helius day cap")
    if limits.max_rps > 5 or limits.max_concurrency > 2:
        raise ValueError("rate and concurrency stay at the established guard limits")


def proposal(simulation: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    limits = proposed_limits(datetime(2026, 1, 1, tzinfo=UTC))
    check_limits(limits)
    return {
        "plan": PLAN_VERSION,
        "enabled": ENABLED,
        "approval_key": APPROVAL_KEY,
        "authorized": False,
        "status": "PREPARED_DISABLED",
        "evidence_goals": {agent: list(needs) for agent, needs in planner.AGENT_NEEDS.items()},
        "goals_detail": {
            "ORBIT": "trade flow in the first windows: buys/sells, unique buyers, acceleration",
            "VECTOR": "a price path from curve reads every window, plus trade prices",
            "PULSE": "reads at each due window, so triggers can be timed",
            "SIGNAL": "on-chain flow only; no social source exists (stays a gap)",
            "ATLAS": f"holder reads at {list(holders.EARLY_SCHEDULE)} s; creator funding "
            "deepened to two hops, bounded",
            "ANCHOR": "curve reserves at each read for the analytical size check",
            "SENTINEL": "holder metrics fresh enough for the holder domain",
            "FUSE": "consumes the above; no collection of its own",
            "COMMANDER": "consumes the above; no collection of its own",
            "LEDGER": "consumes the above; no collection of its own",
        },
        "scope": {
            "network": "mainnet",
            "launch_source": "PumpPortal subscribeNewToken (free)",
            "followed_launches": MAX_FOLLOWED_LAUNCHES,
            "observation_minutes": OBSERVATION_MINUTES,
            "follow_up_until_minutes_after_detection": 30,
            "providers": ["PUMPPORTAL_FREE", "HELIUS_FREE"],
            "trade_source": "pending decision TRADE_SOURCE (A recommended)",
        },
        "cost_model": cost_model(),
        "cost_model_version": COST_MODEL_VERSION,
        "cost_calibration": cost_calibration_status(),
        "limits": {
            "helius": {
                "max_reserved_credits": limits.max_reserved_credits,
                "day_cap_reserved_credits": HELIUS_DAILY_CREDITS,
                "credit_rate_per_300s": limits.credit_rate,
                "max_rps": limits.max_rps,
                "max_concurrency": limits.max_concurrency,
                "max_requests": limits.max_requests,
                "max_queue": limits.max_queue,
                "max_transactions_per_window": limits.max_transactions,
            },
            "pumpportal": PUMPPORTAL_LIMITS,
        },
        "abort_conditions": list(ABORT_CONDITIONS),
        "required_migrations": [
            {
                "database": "discovery",
                "version": schema_v4.VERSION,
                "description": schema_v4.DESCRIPTION,
            }
        ],
        "procedure": {
            "backup": [
                "protected read-only pg_dump -Fc of discovery, wallet and budget databases",
                "restore into scratch databases and compare table digests (54/54)",
                "SHA256SUMS, files 0400, directory 0700",
            ],
            "activation": [
                "operator decides OPEN_DECISIONS and creates one new approval key",
                "create the v4 database and apply migrations 1..4 there",
                "start the watchdog with identity v2, then the observer with the approval",
            ],
            "deactivation": [
                "stop file or SIGTERM; provider deadline ends requests; drain 30 s",
                "approval marked consumed; never reused",
                "export the bundle (marked copy), then offline replay",
            ],
        },
        "offline_evaluation": [
            "export rh-solana-evidence-v1 with TRADE and TRADE_COVERAGE_GAP observations",
            "replay STRICT and ONCHAIN_RECONSTRUCTED at offsets 60/120/240/360/600/900 s",
            "report comparable and unassessed windows apart; no forced positive rate",
        ],
        "open_decisions": list(OPEN_DECISIONS),
        "simulation": simulation,
    }


def launches_from_bundle(raw: dict[str, Any]) -> list[tuple[str, datetime, int | None, bool]]:
    """Recorded launches for the simulation: detection time and whether a creator is known.

    Trade counts are unknown for the recorded runs (no trade was captured), so
    every TRADE_ACTIVITY task is planned at the per-window transaction cap: the
    simulation reserves the worst case.
    """
    out: list[tuple[str, datetime, int | None, bool]] = []
    for launch in raw.get("launches", []):
        if launch.get("is_fixture"):
            continue
        creator = any(
            isinstance((item.get("facts") or {}).get("creator"), str)
            for item in launch.get("observations", [])
        )
        out.append(
            (
                launch["launch_id"],
                datetime.fromisoformat(launch["first_detected_at"]),
                None,
                creator,
            )
        )
    return sorted(out, key=lambda item: (item[1], item[0]))


def simulate_runs(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """The proposal's limits on each recorded run, launches capped as proposed."""
    by_run: dict[str, list[tuple[str, datetime, int | None, bool]]] = {}
    labels = {run["run_id"]: run["label"] for run in raw.get("runs", [])}
    run_of = {launch["launch_id"]: launch.get("run_id") for launch in raw.get("launches", [])}
    for item in launches_from_bundle(raw):
        by_run.setdefault(labels.get(run_of.get(item[0]) or "", "UNATTRIBUTED"), []).append(item)
    results: list[dict[str, Any]] = []
    for label, launches in sorted(by_run.items()):
        results.extend(simulate_launches(label, launches))
    return results


def simulate_launches(
    label: str, launches: Sequence[tuple[str, datetime, int | None, bool]]
) -> list[dict[str, Any]]:
    """One recorded run under the proposal's limits: as proposed and under pressure.

    As proposed follows the first MAX_FOLLOWED_LAUNCHES; under pressure every
    recorded launch competes for the same limits, to show what they give up.
    """
    ordered = sorted(launches, key=lambda item: (item[1], item[0]))
    if not ordered:
        return []
    start_at = ordered[0][1] - timedelta(seconds=1)
    results = []
    for scenario, chosen in (
        ("PROPOSED", ordered[:MAX_FOLLOWED_LAUNCHES]),
        ("PRESSURE_ALL_LAUNCHES", ordered),
    ):
        result = planner.simulate(
            chosen, proposed_limits(start_at), label=f"SIMULATED:{label}:{scenario}"
        )
        result["launches_recorded"] = len(ordered)
        results.append(result)
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the disabled collection proposal")
    parser.add_argument("--bundle", type=Path, help="simulate on a recorded evidence bundle")
    args = parser.parse_args(argv)
    simulation = None
    if args.bundle is not None:
        simulation = simulate_runs(json.loads(args.bundle.read_text()))
    json.dump(proposal(simulation), sys.stdout, indent=2, sort_keys=True, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
