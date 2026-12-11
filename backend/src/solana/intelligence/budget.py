"""System & budget: approval limits, technical guards, usage and reservations, apart.

Four things that earlier views mixed up are kept separate here:

- APPROVAL limits: what an operator approved for one run (the ledger's RUN row
  of that approval key: credits and requests, e.g. 1 500 / 1 500 for LIVE03);
- TECHNICAL guard limits: the observer's in-memory safety caps (e.g. 25 000
  RPC requests, 30 000 HTTP attempts, 5 attempts/s, a credit rate window).
  They are a backstop above any approval, never the approved budget;
- USAGE: requests and HTTP attempts counted by the ledger, and credits
  RESERVED before each request (the conservative cost model);
- BILLING: credits EXPECTED from the confirmed per-method cost model, and
  credits BILLED only where a provider record confirms them.

Shared periods (DAY, MONTH) are reported as shared: they hold every run of
that day or month, never one run alone.
"""

from typing import Any, Final

from src.solana.intelligence.dataset import Dataset
from src.solana.intelligence.runs import RunWindow
from src.solana.live.costs import (
    HELIUS_EXPECTED_CREDITS,
    HELIUS_FREE_MONTHLY_CREDITS,
    HELIUS_FREE_RPS,
    HELIUS_RESERVED_CREDITS,
    credit_report,
)

GUARD_FIELDS: Final = (
    "max_rpc_requests",
    "max_http_attempts",
    "max_rpc_per_minute",
    "max_retries",
    "max_concurrency",
    "max_ws_messages",
    "max_ws_bytes",
    "max_reconnects",
    "max_ws_messages_per_minute",
    "max_duration_seconds",
)


def reservation_model() -> list[dict[str, Any]]:
    rows = []
    for method, reserved in sorted(HELIUS_RESERVED_CREDITS.items()):
        expected, basis = HELIUS_EXPECTED_CREDITS.get(method, (None, None))
        rows.append(
            {
                "method": method,
                "reserved": reserved,
                "expected": expected,
                "expected_basis": basis.value if basis is not None else "UNKNOWN",
                "conservative": expected is None or reserved >= expected,
            }
        )
    return rows


def _approval(dataset: Dataset, run: RunWindow) -> list[dict[str, Any]]:
    found = []
    for row in dataset.budgets:
        if row["period"] != "RUN" or row["period_start"] != run.approval_key:
            continue
        found.append(
            {
                "provider": row["provider"],
                "credits_limit": row["credits_limit"],
                "requests_limit": row["requests_limit"],
                "ws_messages_limit": row["ws_messages_limit"],
                "ws_bytes_limit": row["ws_bytes_limit"],
                "reconnects_limit": row["reconnects_limit"],
                "usage": {
                    "requests": row["requests"],
                    "http_attempts": row["http_attempts"],
                    "credits_reserved": row["credits_used"],
                    "ws_messages": row["ws_messages"],
                    "ws_bytes": row["ws_bytes"],
                    "reconnects": row["reconnects"],
                    "by_method": row["by_method"],
                    "exhausted": row["exhausted"],
                },
                "credits": credit_report(
                    row["provider"],
                    row["period"],
                    row["period_start"],
                    row["credits_used"],
                    row["by_method"],
                ),
            }
        )
    return sorted(found, key=lambda item: item["provider"])


def _guards(dataset: Dataset, run: RunWindow) -> list[dict[str, Any]]:
    found = []
    for key, value in sorted(dataset.guards.items()):
        if key != run.approval_key and not key.startswith(f"{run.approval_key}:"):
            continue
        limits = value["limits"]
        found.append(
            {
                "guard": key,
                "applies_to": "HELIUS (enrichment)"
                if key.endswith(":HELIUS")
                else "DISCOVERY (PumpPortal stream)",
                "limits": {name: limits.get(name) for name in GUARD_FIELDS if name in limits},
                "counters": {
                    name: value["counters"].get(name)
                    for name in (
                        "rpc_requests",
                        "http_attempts",
                        "retries",
                        "rate_limited",
                        "ws_messages",
                        "ws_bytes",
                        "reconnects",
                    )
                },
                "exhausted": value["exhausted"],
            }
        )
    return found


def budget_report(dataset: Dataset, run: RunWindow | None) -> dict[str, Any]:
    shared = [
        {**row, "shared": True, "note": "Shared period: every run of this day or month."}
        for row in sorted(
            (r for r in dataset.budgets if r["period"] in {"DAY", "MONTH"}),
            key=lambda r: (r["provider"], r["period"], r["period_start"]),
        )
    ]
    runs = [run] if run is not None else list(dataset.runs)
    return {
        "provider_plan": {
            "provider": "HELIUS_FREE",
            "monthly_credits": HELIUS_FREE_MONTHLY_CREDITS,
            "requests_per_second": HELIUS_FREE_RPS,
            "basis": "Provider documentation (src.solana.live.costs); not read from the provider",
        },
        "runs": [
            {
                "run": item.as_json(),
                "approval": _approval(dataset, item),
                "technical_guards": _guards(dataset, item),
                "run_guards": item.stats.get("guards"),
            }
            for item in runs
        ],
        "shared_periods": shared,
        "reservation_model": reservation_model(),
        "reservation_decision": {
            "getTransaction_reserved": HELIUS_RESERVED_CREDITS["getTransaction"],
            "kept": True,
            "why": "The provider documentation states 1 and 10 credits; two dashboard "
            "reconciliations (LIVE02: 2 calls, LIVE03: 1 call) fit 1 credit, but three "
            "calls under unchanged conditions are no general price model. The reservation "
            "stays 10 until the provider documents one price or a broader billing record "
            "confirms it.",
        },
        "note": "Approval limits are the approved budget; technical guards are safety caps "
        "above it. RESERVED is what the ledger counted before each request; BILLED only "
        "where a provider record confirms it.",
    }


__all__ = ["GUARD_FIELDS", "budget_report", "reservation_model"]
