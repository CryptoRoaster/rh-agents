"""A versioned Helius cost model with its evidence, a safety reserve and a fallback.

Model only: nothing here changes what the ledger reserves. The wallet enrichment
keeps reserving the conservative costs (`src.solana.live.costs.HELIUS_RESERVED_CREDITS`)
until an operator activates the calibrated model with its own approval (order
option E, `analytics.tariff`), and only while the evidence suffices. Every other
consumer stays conservative.

Evidence per method is kept apart by kind:

- DOCUMENTED: the provider's credits page (read 2026-12-28: getTransaction,
  getSignaturesForAddress and getSignatureStatuses 1 credit, every other
  standard call 1; standard WebSockets 2 credits per 0.1 MB). The earlier
  conflict (the method reference said 10 for the history calls) is no longer
  on the method pages: they state no cost.
- BILLED_DIRECT: a dashboard delta equal to a run's requests where the method's
  cost is pinned down (LIVE02, LIVE03: getTransaction billed 1).
- BILLED_AGGREGATE: a delta over mixed methods. With every answered call
  costing at least 1 credit, a delta equal to the answered requests means
  every method in it cost 1 — unless answered calls went unbilled and cancel
  dearer ones; LIVE04 showed one answered request unaccounted, so an aggregate
  alone is strong, not conclusive (PILOT03: 21 getSignaturesForAddress inside
  424/424).

Two readings with a single call between them settle that call's cost: on
2026-12-08 one getSignaturesForAddress moved the counter by 1, and it still
stood there hours later (`billing_intervals`). What stays open is only whether
the tariff is still the same: one current reading answers that, because the
ledger has counted every call since the newest one.

A calibrated reservation keeps a safety reserve over the billed cost
(`SAFETY_FACTOR`), and a worst-case guard keeps the plan safe even if the
dearer documented cost were true: the requests per day must stay within the
plan's daily share at the worst-case cost (`worst_case_requests_per_day`).
An unknown or changed method falls back to the conservative reservation.

Calibration without new provider calls: the operator reads the Helius
dashboard's credit counter twice (no API call); the ledger counts every
answered request per method in between. The two hypotheses predict clearly
different deltas (`calibration_report`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import product
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.live.costs import HELIUS_FREE_MONTHLY_CREDITS, HELIUS_RESERVED_CREDITS

MODEL_VERSION: Final = "helius-cost-model-1"
DOCS_READ_AT: Final = "2026-12-28"
DOCS_URL: Final = "https://www.helius.dev/docs/billing/credits"
SAFETY_FACTOR: Final = 2
CONSERVATIVE_UNKNOWN: Final = 10
PLAN_DAYS: Final = 31
# Day limits of the ledger's other consumers, set aside before the worst-case guard.
OTHER_CONSUMERS_DAY: Final = 4_000
HISTORY_METHODS: Final = ("getTransaction", "getSignaturesForAddress")
ANSWERED: Final = frozenset(
    {"OK", "ANSWERED", "UNSUPPORTED_TRANSACTION_VERSION", "SENT_ANSWER_REFUSED"}
)
UNBILLED: Final = frozenset({"HTTP_429", "TRANSPORT_ERROR"})

EVIDENCE: Final[dict[str, dict[str, Any]]] = {
    "getTransaction": {
        "documented": 1,
        "worst_case": 10,
        "kind": "BILLED_DIRECT",
        "status": "CONFIRMED",
        "sources": [
            "LIVE02 2026-12-06: +359 credits = 359 requests incl. 2 getTransaction",
            "LIVE03 2026-12-11: +321 = 321 answered incl. 1 getTransaction",
            "PILOT03 2026-12-15: +424 = 424 answered incl. 27 getTransaction",
            f"{DOCS_URL} ({DOCS_READ_AT}): 1 credit",
        ],
    },
    "getSignaturesForAddress": {
        "documented": 1,
        "worst_case": 10,
        "kind": "BILLED_DIRECT",
        "status": "CONFIRMED",
        "sources": [
            "2026-12-08 13:07-13:13: +1 for this call alone, unchanged at 16:42 (dashboard)",
            "2026-12-08 16:42-17:06: +36 = 36 answered incl. 5 getSignaturesForAddress",
            "PILOT03 2026-12-15: +424 = 424 answered incl. 21 getSignaturesForAddress",
            "LIVE04 2026-12-12: +1893 for 1894 answered incl. 232 (one request unaccounted)",
            f"{DOCS_URL} ({DOCS_READ_AT}): 1 credit; the method page states no cost",
        ],
    },
    "getMultipleAccounts": {
        "documented": 1,
        "worst_case": 1,
        "kind": "BILLED_AGGREGATE",
        "status": "CONFIRMED",
        "sources": ["LIVE02, LIVE03, PILOT03 aggregates", f"{DOCS_URL}: standard call 1"],
    },
    "getSignatureStatuses": {
        "documented": 1,
        "worst_case": 1,
        "kind": "BILLED_AGGREGATE",
        "status": "CONFIRMED",
        "sources": ["LIVE02, LIVE03, PILOT03 aggregates", f"{DOCS_URL}: 1 credit"],
    },
    "getTokenLargestAccounts": {
        "documented": 1,
        "worst_case": 1,
        "kind": "BILLED_AGGREGATE",
        "status": "CONFIRMED",
        "sources": ["LIVE02, LIVE03, PILOT03 aggregates", f"{DOCS_URL}: standard call 1"],
    },
    "getAccountInfo": {
        "documented": 1,
        "worst_case": 1,
        "kind": "DOCUMENTED",
        "status": "DOCUMENTED_ONLY",
        "sources": [f"{DOCS_URL}: standard call 1"],
    },
    "getTokenAccountsByOwner": {
        "documented": 1,
        "worst_case": 10,
        "kind": "DOCUMENTED",
        "status": "DOCUMENTED_ONLY",
        "sources": [f"{DOCS_URL}: standard call 1 (catch-all row)"],
    },
    "websocket": {
        "documented": "2 credits per 0.1 MB uncompressed",
        "worst_case": "2 credits per 0.1 MB",
        "kind": "DOCUMENTED",
        "status": "RESERVED_BY_BYTES",
        "sources": [f"{DOCS_URL}: LaserStream WSS standard methods, 2 per 0.1 MB"],
    },
}


@dataclass(frozen=True)
class CostModel:
    version: str
    reserved: Mapping[str, int]
    basis: str
    safety_factor: int = 1
    fallback: str = "unbekannte oder geänderte Methoden reservieren den konservativen Wert"
    notes: tuple[str, ...] = field(default_factory=tuple)

    def reservation(self, method: str) -> int:
        """The credits to reserve for one call; conservative when unknown."""
        if method in self.reserved:
            return int(self.reserved[method])
        return int(HELIUS_RESERVED_CREDITS.get(method, CONSERVATIVE_UNKNOWN))

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "reserved": dict(self.reserved),
            "basis": self.basis,
            "safety_factor": self.safety_factor,
            "fallback": self.fallback,
            "notes": list(self.notes),
        }


CONSERVATIVE: Final = CostModel(
    "conservative-2026-12-06",
    dict(HELIUS_RESERVED_CREDITS),
    "bei widersprüchlicher Dokumentation der höhere Wert (in Kraft)",
)
CALIBRATED: Final = CostModel(
    f"{MODEL_VERSION}-calibrated",
    {
        **dict(HELIUS_RESERVED_CREDITS),
        **{method: 1 * SAFETY_FACTOR for method in HISTORY_METHODS},
    },
    "1 Credit je Historien-Aufruf mal Sicherheitsfaktor 2",
    safety_factor=SAFETY_FACTOR,
    notes=(
        "activation needs its own operator approval (order option E)",
        "the worst-case guard caps requests per day at the plan's daily share",
    ),
)


def worst_case_requests_per_day(
    mix: Mapping[str, float], *, plan_month: int = HELIUS_FREE_MONTHLY_CREDITS
) -> int:
    """Requests a day that stay within the plan's daily share, less the other
    consumers' day limits, even if every method cost its worst-case documented
    price (mix: request shares)."""
    total = sum(mix.values()) or 1.0
    per_request = sum(share / total * float(_worst(method)) for method, share in mix.items())
    day = max(0.0, plan_month / PLAN_DAYS - OTHER_CONSUMERS_DAY)
    return int(day // max(per_request, 1.0))


def _worst(method: str) -> int:
    value = (EVIDENCE.get(method) or {}).get("worst_case", CONSERVATIVE_UNKNOWN)
    return int(value) if isinstance(value, int) else CONSERVATIVE_UNKNOWN


def worst_cost(method: str) -> int:
    """The dearest documented price of one call; conservative when unknown."""
    return _worst(method)


def usage_by_method(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Ledger reservations grouped by method: answered, unbilled, other, reserved."""
    found: dict[str, dict[str, int]] = {}
    for row in rows:
        method = str(row["method"])
        slot = found.setdefault(
            method, {"answered": 0, "unbilled": 0, "other": 0, "reserved": 0, "billed_known": 0}
        )
        outcome = str(row.get("outcome") or "")
        count = int(row.get("count") or 1)
        if not row.get("request_sent", True):
            slot["other"] += count
        elif outcome in ANSWERED or outcome.startswith("RPC_"):
            slot["answered"] += count
        elif outcome in UNBILLED:
            slot["unbilled"] += count
        else:
            slot["other"] += count
        slot["reserved"] += int(row.get("reserved") or 0)
        slot["billed_known"] += int(row.get("billed_count") or 0)
    return found


def calibration_report(
    usage: Mapping[str, Mapping[str, int]],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    dashboard_delta: int | None = None,
    websocket_credits: int = 0,
) -> dict[str, Any]:
    """What each hypothesis predicts for the interval, and — given an operator's
    dashboard reading — which one the bill supports."""
    answered = {m: v["answered"] for m, v in usage.items() if m != "websocket"}
    h1 = sum(answered.values()) + websocket_credits
    h10 = sum(n * _worst(m) for m, n in answered.items()) + websocket_credits
    verdict = "AWAITING_DASHBOARD_READING"
    if dashboard_delta is not None:
        tolerance = max(5, int(0.02 * h1))
        if abs(dashboard_delta - h1) <= tolerance:
            verdict = "SUPPORTS_BILLED_1"
        elif abs(dashboard_delta - h10) <= max(5, int(0.02 * h10)):
            verdict = "SUPPORTS_WORST_CASE"
        else:
            verdict = "INCONCLUSIVE"
    history = sum(answered.get(m, 0) for m in HISTORY_METHODS)
    per_method = method_hypotheses(answered, websocket_credits, dashboard_delta)
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "answered_by_method": answered,
        "history_calls": history,
        "predicted_if_billed_1": h1,
        "predicted_if_worst_case": h10,
        "separation": h10 - h1,
        "per_method": per_method,
        "dashboard_delta": dashboard_delta,
        "verdict": verdict,
        "rule": (
            "Ein Dashboard-Wert innerhalb von 2 % einer Vorhersage stützt genau diese; der "
            "Abstand zwischen den Vorhersagen muss größer sein als der Ablesefehler."
        ),
        "plan": [
            "Credit-Zähler im Helius-Dashboard zu einem Zeitpunkt T1 ablesen",
            "den genehmigten Betrieb mindestens 24 h ohne andere Nutzung des Keys laufen lassen",
            "zu T2 erneut ablesen; kein Provider-Aufruf nötig",
            "T2 − T1 mit diesem Bericht für denselben Zeitraum vergleichen",
        ],
    }


def method_hypotheses(
    answered: Mapping[str, int], websocket_credits: int, dashboard_delta: int | None
) -> dict[str, Any]:
    """Which cost per history method a single total can tell apart.

    One dashboard figure is one equation: with two methods of unknown cost it
    decides only when every combination predicts a clearly different total. The
    documentation leaves two candidates per method (1 and the worst case), so the
    combinations are finite; `identifiable` says whether their totals are further
    apart than twice the reading error. Any use of the key outside the ledger
    adds to the figure and is shown as `unexplained`, never assumed away."""
    fixed = websocket_credits + sum(
        n * _documented(m) for m, n in answered.items() if m not in HISTORY_METHODS
    )
    open_methods = [m for m in HISTORY_METHODS if answered.get(m, 0) > 0]
    options: list[dict[str, Any]] = []
    for costs in product(*((1, _worst(m)) for m in open_methods)):
        total = fixed + sum(answered[m] * cost for m, cost in zip(open_methods, costs, strict=True))
        options.append({"costs": dict(zip(open_methods, costs, strict=True)), "predicted": total})
    options.sort(key=lambda o: o["predicted"])
    tolerance = max(5, int(0.02 * (options[0]["predicted"] if options else 0)))
    gaps = [b["predicted"] - a["predicted"] for a, b in zip(options, options[1:], strict=False)]
    identifiable = bool(gaps) and min(gaps) > 2 * tolerance
    matches: list[dict[str, Any]] = []
    if dashboard_delta is not None:
        matches = [o for o in options if abs(dashboard_delta - o["predicted"]) <= tolerance]
    return {
        "options": options,
        "tolerance": tolerance,
        "identifiable": identifiable,
        "match": matches[0]["costs"] if identifiable and len(matches) == 1 else None,
        "unexplained": (
            None
            if dashboard_delta is None or not options
            else dashboard_delta - options[0]["predicted"]
        ),
    }


def _documented(method: str) -> int:
    value = (EVIDENCE.get(method) or {}).get("documented", CONSERVATIVE_UNKNOWN)
    return int(value) if isinstance(value, int) else CONSERVATIVE_UNKNOWN


def model_to_use(
    calibration: Mapping[str, Any] | None,
    *,
    approved: bool,
    documented: Mapping[str, int] | None = None,
) -> tuple[CostModel, str]:
    """The model a reservation may use, with the reason; conservative by default.

    The calibrated one needs all of: an operator approval, a per-method match at
    1 credit from a dashboard reading, and a documentation that still says so. A
    changed tariff, contradictory evidence or a missing reading falls back. An
    unknown method is conservative in either model (`CostModel.reservation`)."""
    if not approved:
        return CONSERVATIVE, "NOT_APPROVED"
    match = ((calibration or {}).get("per_method") or {}).get("match")
    if match is None:
        return CONSERVATIVE, "NO_UNIQUE_READING"
    if any(int(cost) != 1 for cost in match.values()) or set(match) != set(HISTORY_METHODS):
        return CONSERVATIVE, "READING_CONTRADICTS"
    if documented is not None and any(documented.get(m) != 1 for m in HISTORY_METHODS):
        return CONSERVATIVE, "TARIFF_CHANGED"
    return CALIBRATED, "SUPPORTED_AND_APPROVED"


def projection(
    item_costs: Mapping[str, Any],
    *,
    open_items: int,
    items_per_wallet: float,
    evaluable_share: float | None,
    budgets: tuple[int, ...] = (8_000, 12_000, 16_000),
) -> list[dict[str, Any]]:
    """Items, wallets, credits per wallet and queue days per model and day budget
    (SIMULATED from the measured per-item request mix)."""
    count = int(item_costs.get("items") or 0)
    if not count:
        return []
    new = item_costs["new"]
    requests = {
        "getSignaturesForAddress": new["listing"]
        / CONSERVATIVE.reservation("getSignaturesForAddress"),
        "getTransaction": new["fetch"] / CONSERVATIVE.reservation("getTransaction"),
        "getMultipleAccounts": new["accounts"] / CONSERVATIVE.reservation("getMultipleAccounts"),
    }
    per_item_requests = sum(requests.values()) / count
    guard = worst_case_requests_per_day(requests)
    rows = []
    for model in (CONSERVATIVE, CALIBRATED):
        per_item = sum(n * model.reservation(m) for m, n in requests.items()) / count
        for budget in budgets:
            items = budget / per_item
            capped = False
            if model is CALIBRATED and items * per_item_requests > guard:
                items, capped = guard / per_item_requests, True
            wallets = items / items_per_wallet if items_per_wallet else None
            rows.append(
                {
                    "model": model.version,
                    "day_credits_reserved": budget,
                    "reserved_per_item": round(per_item, 1),
                    "requests_per_item": round(per_item_requests, 1),
                    "items_per_day": round(items, 1),
                    "wallets_per_day": round(wallets, 1) if wallets else None,
                    "reserved_per_wallet": round(per_item * items_per_wallet, 1)
                    if items_per_wallet
                    else None,
                    "reserved_per_evaluable_wallet": round(
                        per_item * items_per_wallet / evaluable_share, 1
                    )
                    if items_per_wallet and evaluable_share
                    else None,
                    "days_to_clear_queue": round(open_items / items, 1) if items else None,
                    "worst_case_guard_applied": capped,
                    "basis": "SIMULATED",
                    "needs_approval": model is CALIBRATED or budget > 8_000,
                }
            )
    return rows


def model_document(
    usage: Mapping[str, Mapping[str, int]] | None = None,
    *,
    report: Mapping[str, Any] | None = None,
    projections: list[dict[str, Any]] | None = None,
    measured: Mapping[str, Any] | None = None,
    period: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    activation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    active = bool(
        activation and activation.get("enabled") and activation.get("model") == CALIBRATED.version
    )
    return {
        "version": MODEL_VERSION,
        "generated_at": now.isoformat() if now else None,
        "in_force": (CALIBRATED if active else CONSERVATIVE).as_dict(),
        "activation": dict(activation) if activation else None,
        "proposal": CALIBRATED.as_dict(),
        "evidence": EVIDENCE,
        "worst_case_guard": {
            "rule": "Anfragen je Tag mal ungünstigste Kosten höchstens Monatskontingent durch 31",
            "plan_month_credits": HELIUS_FREE_MONTHLY_CREDITS,
        },
        "usage_by_method": usage,
        "calibration": report,
        "projections": projections,
        "measured_throughput": measured,
        "period": period,
        "decision": (
            "Das kalibrierte Modell ist für die Wallet-Anreicherung freigegeben. Jedes Fenster "
            "prüft die neueste Dashboard-Ablesung erneut und reserviert wieder konservativ, "
            "sobald sie den Tarif nicht mehr stützt."
            if active
            else "Beide Historien-Methoden wurden im Dezember 2026 mit 1 Credit abgerechnet, "
            "getSignaturesForAddress auch einzeln gemessen. Das kalibrierte Modell bleibt ein "
            "Vorschlag, bis eine aktuelle Dashboard-Ablesung denselben Tarif zeigt und die "
            "Umstellung freigegeben ist."
        ),
    }


def discovery_measured(
    wallet_sessions: async_sessionmaker[AsyncSession],
) -> Callable[[datetime, datetime], Awaitable[int]]:
    from src.solana.wallets import sql as t

    async def measured_bytes(start: datetime, end: datetime) -> int:
        """The discovery's credits from received bytes: a lower bound, so only the
        UTC days that lie wholly between the two readings count."""
        dd = t.discovery_days
        first = (start + timedelta(days=1) - timedelta(microseconds=1)).date()
        async with wallet_sessions() as session:
            value = await session.scalar(
                select(func.sum(dd.c.credits_estimated)).where(
                    dd.c.day >= first, dd.c.day < end.date()
                )
            )
        return int(value or 0)

    return measured_bytes


async def ledger_usage(
    budget_sessions: async_sessionmaker[AsyncSession],
    *,
    since: datetime,
    until: datetime,
) -> tuple[dict[str, dict[str, int]], int]:
    """Reservations per method and outcome between two moments (read only)."""
    from src.solana.providerbudget.sql import reservations as r

    async with budget_sessions() as session:
        rows = (
            await session.execute(
                select(
                    r.c.method,
                    r.c.outcome,
                    r.c.request_sent,
                    func.count().label("count"),
                    func.sum(r.c.reserved).label("reserved"),
                    func.sum(r.c.expected).label("expected"),
                    func.count(r.c.billed).label("billed_count"),
                )
                .where(r.c.created_at >= since, r.c.created_at < until)
                .group_by(r.c.method, r.c.outcome, r.c.request_sent)
            )
        ).all()
    mapped = [dict(row._mapping) for row in rows]
    websocket = sum(int(m["expected"] or 0) for m in mapped if m["method"] == "websocket")
    return usage_by_method(mapped), websocket


def _tolerance(predicted: int) -> int:
    return max(5, int(0.02 * predicted))


def judge_interval(
    usage: Mapping[str, Mapping[str, int]],
    delta: int | None,
    *,
    websocket: tuple[int, int] = (0, 0),
) -> dict[str, Any]:
    """One interval between two readings: what a cost of 1 and the worst case predict.

    WebSocket credits are known only as a range (measured bytes .. reserved), so
    both predictions are ranges. `method` names the one method of an interval
    that held no other: its cost is then measured, not inferred."""
    answered = {m: int(v["answered"]) for m, v in usage.items() if m != "websocket"}
    answered = {m: n for m, n in answered.items() if n}
    calls = sum(answered.values())
    worst = sum(n * _worst(m) for m, n in answered.items())
    low, high = websocket
    one, dear = [calls + low, calls + high], [worst + low, worst + high]
    verdict = "NO_CALLS" if not calls and not high else "AWAITING_DASHBOARD_READING"
    if delta is not None and not calls and not high and delta > _tolerance(0):
        verdict = "USAGE_OUTSIDE_LEDGER"
    if delta is not None and (calls or high):
        near = one[0] - _tolerance(one[0]) <= delta <= one[1] + _tolerance(one[1])
        far = dear[0] - _tolerance(dear[0]) <= delta <= dear[1] + _tolerance(dear[1])
        if near and far:
            verdict = "NOT_SEPARABLE"
        else:
            verdict = (
                "SUPPORTS_BILLED_1"
                if near
                else "SUPPORTS_WORST_CASE"
                if far
                else "USAGE_OUTSIDE_LEDGER"
                if delta > one[1]
                else "INCONCLUSIVE"
            )
        if len(answered) == 1 and not high:
            verdict = "MEASURED_SINGLE_METHOD"
    single = verdict == "MEASURED_SINGLE_METHOD"
    return {
        "answered": answered,
        "calls": calls,
        "delta": delta,
        "if_billed_1": one,
        "if_worst_case": dear,
        "verdict": verdict,
        "method": next(iter(answered)) if single else None,
        "cost": round(delta / calls, 3) if single and delta is not None else None,
    }


async def billing_intervals(
    budget_sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    websocket_measured: Callable[[datetime, datetime], Awaitable[int]] | None = None,
) -> dict[str, Any]:
    """Every pair of consecutive dashboard readings against the ledger (read only),
    and what a reading taken now should show."""
    from src.solana.providerbudget.sql import billing_periods, billing_records

    br, bp = billing_records, billing_periods
    async with budget_sessions() as session:
        rows = (
            await session.execute(
                select(br).where(br.c.as_of.is_not(None)).order_by(br.c.as_of, br.c.recorded_at)
            )
        ).all()
        running = (
            await session.execute(
                select(bp.c.period_id, bp.c.ends_at)
                .where(bp.c.starts_at <= now, bp.c.ends_at > now)
                .limit(1)
            )
        ).first()

    def aware(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    async def between(start: datetime, end: datetime, delta: int | None) -> dict[str, Any]:
        usage, reserved = await ledger_usage(budget_sessions, since=start, until=end)
        measured = reserved
        if reserved and websocket_measured is not None:
            measured = min(await websocket_measured(start, end), reserved)
        return {
            "from": start.isoformat(),
            "to": end.isoformat(),
            **judge_interval(usage, delta, websocket=(measured, reserved)),
        }

    intervals = []
    for before, after in zip(rows, rows[1:], strict=False):
        if before.period_id != after.period_id or before.provider != after.provider:
            continue
        intervals.append(
            await between(
                aware(before.as_of),
                aware(after.as_of),
                int(after.credits_used) - int(before.credits_used),
            )
        )
    newest = rows[-1] if rows else None
    expected = None
    if newest is not None and running is not None and newest.period_id == running.period_id:
        since = await between(aware(newest.as_of), now, None)
        base = int(newest.credits_used)
        expected = {
            **since,
            "last_reading": base,
            "last_reading_at": aware(newest.as_of).isoformat(),
            "dashboard_if_billed_1": [base + v for v in since["if_billed_1"]],
            "dashboard_if_worst_case": [base + v for v in since["if_worst_case"]],
        }
    measured = {
        i["method"]: {"cost": i["cost"], "calls": i["calls"], "from": i["from"], "to": i["to"]}
        for i in intervals
        if i["method"] is not None
    }
    return {
        "readings": len(rows),
        "intervals": intervals,
        "measured_single_method": measured,
        "now": expected,
        "period": None if running is None else running.period_id,
        "need": "eine aktuelle Ablesung des Credit-Zählers (Uhrzeit, Credits, Zeitraum, Tarif, "
        "andere Nutzung des Keys); eine zweite nach mindestens 24 h bestätigt sie",
    }


async def usage_by_consumer(
    budget_sessions: async_sessionmaker[AsyncSession], *, now: datetime, days: int = 7
) -> list[dict[str, Any]]:
    """Reserved and expected credits per consumer, method and UTC day."""
    from src.solana.providerbudget.sql import reservations as r

    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    async with budget_sessions() as session:
        rows = await session.execute(
            select(r.c.created_at, r.c.consumer, r.c.method, r.c.reserved, r.c.expected).where(
                r.c.created_at >= since, r.c.created_at < now, r.c.state != "RELEASED"
            )
        )
        for row in rows.all():
            at = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
            day = at.astimezone(UTC).date().isoformat()
            slot = found.setdefault(
                (day, row.consumer, row.method),
                {"day": day, "consumer": row.consumer, "method": row.method, "requests": 0,
                 "reserved": 0, "expected": 0},
            )  # fmt: skip
            slot["requests"] += 1
            slot["reserved"] += int(row.reserved)
            slot["expected"] += int(row.expected)
    return [found[key] for key in sorted(found)]


async def refresh(
    wallet_sessions: async_sessionmaker[AsyncSession],
    budget_sessions: async_sessionmaker[AsyncSession] | None,
    *,
    now: datetime,
    since: datetime | None = None,
    until: datetime | None = None,
    dashboard_delta: int | None = None,
    store: bool = True,
) -> dict[str, Any]:
    """The cost model document from the ledger (read only) and the measured
    enrichment items; stored in `wi_analytics_state` for the dashboard."""
    from src.solana.wallets import sql as t
    from src.solana.wallets.analytics import tariff
    from src.solana.wallets.throughput import throughput_figures

    until = until or now
    since = since or until - timedelta(days=7)
    usage: dict[str, dict[str, int]] | None = None
    report = None
    if budget_sessions is not None:
        usage, websocket = await ledger_usage(budget_sessions, since=since, until=until)
        report = calibration_report(
            usage,
            since=since,
            until=until,
            dashboard_delta=dashboard_delta,
            websocket_credits=websocket,
        )
    async with wallet_sessions() as session:
        figures = await throughput_figures(session, now)
        evaluable = (
            await session.execute(
                select(func.count())
                .select_from(t.wallet_analytics)
                .where(t.wallet_analytics.c.positions_closed >= 1)
            )
        ).scalar()
        analysed = (
            await session.execute(select(func.count()).select_from(t.wallet_analytics))
        ).scalar()
    share = (int(evaluable or 0) / int(analysed)) if analysed else None
    projections = projection(
        figures["replay"],
        open_items=int(figures["open_items"]),
        items_per_wallet=float(figures["items_per_wallet"]),
        evaluable_share=share,
    )
    document = model_document(
        usage,
        report=report,
        projections=projections,
        measured={
            "items_worked": figures["items_worked"],
            "wallets_worked": figures["wallets_worked"],
            "items_per_wallet": figures["items_per_wallet"],
            "open_items": figures["open_items"],
            "evaluable_share_of_analysed": None if share is None else round(share, 4),
        },
        period={"since": since.isoformat(), "until": until.isoformat()},
        now=now,
        activation=await tariff.activation(wallet_sessions),
    )
    if budget_sessions is not None:
        document["readings"] = await billing_intervals(
            budget_sessions, now=until, websocket_measured=discovery_measured(wallet_sessions)
        )
        document["by_consumer"] = await usage_by_consumer(budget_sessions, now=until)
    if store:
        from src.solana.wallets.analytics.runner import set_state

        async with wallet_sessions.begin() as session:
            await set_state(session, "cost_model", document, now)
    return document


__all__ = [
    "billing_intervals",
    "judge_interval",
    "ledger_usage",
    "usage_by_consumer",
    "refresh",
    "CALIBRATED",
    "CONSERVATIVE",
    "CostModel",
    "discovery_measured",
    "worst_cost",
    "EVIDENCE",
    "MODEL_VERSION",
    "calibration_report",
    "method_hypotheses",
    "model_to_use",
    "model_document",
    "projection",
    "usage_by_method",
    "worst_case_requests_per_day",
]
