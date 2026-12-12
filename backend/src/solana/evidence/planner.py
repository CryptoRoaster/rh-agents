"""Adaptive, budgeted evidence collection: what to read, when, and what to give up.

Each agent states what evidence it needs (`AGENT_NEEDS`). For every launch the
planner turns those needs into tasks with a due time, a deadline after which
the read is worthless, a priority and a call plan (`METHOD_CALLS`). It then
admits tasks under hard limits that are never exceeded:

- reserved credits for the whole run (`max_reserved_credits`), reserved at the
  conservative per-method reservation before a call, never at the expected
  bill;
- a credit rate (credits reserved per rolling `rate_window`);
- requests per second, concurrent requests, total requests;
- the run's time window (nothing starts after `window_end`);
- a bounded queue: beyond `max_queue` the lowest priority work is shed.

Under pressure the planner never bends a limit. It decides, and records why:
`DEFERRED_RATE` / `DEFERRED_CONCURRENCY` (retried while still useful),
`EXPIRED` (its deadline passed while waiting), `SHED_BACKPRESSURE`,
`NOT_RUN_BUDGET` (the run's reservation would be exceeded) and a controlled
`STOPPED_BUDGET` for the run once nothing more fits.

`simulate` replays this on recorded launches. It sends nothing; every figure
is labelled SIMULATED and is never a provider bill.
"""

import heapq
from collections import Counter, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from src.solana.evidence.holders import EARLY_SCHEDULE
from src.solana.live.costs import HELIUS_EXPECTED_CREDITS, HELIUS_RESERVED_CREDITS

POLICY_VERSION: Final = "evidence-planner-v1"
Need = Literal[
    "EARLY_OBSERVATION", "DUE_WINDOW", "HOLDER_CAPTURE", "TRADE_ACTIVITY", "WALLET_DEEPENING"
]
NEEDS: Final[tuple[Need, ...]] = (
    "EARLY_OBSERVATION",
    "DUE_WINDOW",
    "HOLDER_CAPTURE",
    "TRADE_ACTIVITY",
    "WALLET_DEEPENING",
)
# Lower is more urgent. Early evidence is gone once missed; wallet history keeps.
NEED_PRIORITY: Final[dict[Need, int]] = {
    "EARLY_OBSERVATION": 0,
    "HOLDER_CAPTURE": 1,
    "TRADE_ACTIVITY": 2,
    "DUE_WINDOW": 3,
    "WALLET_DEEPENING": 4,
}
# Which agent asks for which evidence, and why. SIGNAL's social side has no
# source at all and is not planned.
AGENT_NEEDS: Final[dict[str, tuple[Need, ...]]] = {
    "ORBIT": ("EARLY_OBSERVATION", "TRADE_ACTIVITY"),
    "VECTOR": ("EARLY_OBSERVATION", "TRADE_ACTIVITY"),
    "PULSE": ("DUE_WINDOW", "EARLY_OBSERVATION"),
    "SIGNAL": ("TRADE_ACTIVITY",),
    "ATLAS": ("HOLDER_CAPTURE", "WALLET_DEEPENING"),
    "ANCHOR": ("EARLY_OBSERVATION",),
    "FUSE": (),
    "COMMANDER": (),
    "SENTINEL": ("HOLDER_CAPTURE",),
    "LEDGER": (),
}
# Helius calls per task. TRADE_ACTIVITY: one signature page of the curve, then
# one transaction per signature (capped per task by `max_transactions`).
METHOD_CALLS: Final[dict[Need, dict[str, int]]] = {
    "EARLY_OBSERVATION": {"getMultipleAccounts": 1},
    "DUE_WINDOW": {"getMultipleAccounts": 1},
    "HOLDER_CAPTURE": {"getTokenLargestAccounts": 1, "getMultipleAccounts": 1},
    "TRADE_ACTIVITY": {"getSignaturesForAddress": 1},
    "WALLET_DEEPENING": {"getSignaturesForAddress": 1, "getTransaction": 5},
}
# How long after its due time a read is still worth taking.
USEFUL_FOR: Final[dict[Need, timedelta]] = {
    "EARLY_OBSERVATION": timedelta(seconds=30),
    "DUE_WINDOW": timedelta(seconds=60),
    "HOLDER_CAPTURE": timedelta(seconds=45),
    "TRADE_ACTIVITY": timedelta(seconds=120),
    "WALLET_DEEPENING": timedelta(minutes=30),
}


@dataclass(frozen=True)
class Limits:
    max_reserved_credits: int
    credit_rate: int  # credits reserved per `rate_window`
    rate_window: timedelta
    max_rps: int
    max_concurrency: int
    max_requests: int
    window_start: datetime
    window_end: datetime
    max_queue: int = 500
    max_transactions: int = 25  # getTransaction calls per TRADE_ACTIVITY task
    request_seconds: float = 0.4  # assumed latency of one call (simulation)

    def __post_init__(self) -> None:
        for name in (
            "max_reserved_credits",
            "credit_rate",
            "max_rps",
            "max_concurrency",
            "max_requests",
            "max_queue",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.window_end <= self.window_start or self.rate_window <= timedelta(0):
            raise ValueError("window and rate window must be positive")


@dataclass(frozen=True)
class Task:
    launch_id: str
    need: Need
    due_at: datetime
    deadline: datetime
    calls: tuple[tuple[str, int], ...]

    @property
    def priority(self) -> tuple[int, datetime, str]:
        return (NEED_PRIORITY[self.need], self.deadline, self.launch_id)

    def reserved(self) -> int:
        return sum(HELIUS_RESERVED_CREDITS[method] * count for method, count in self.calls)

    def requests(self) -> int:
        return sum(count for _, count in self.calls)


def tasks_for(
    launch_id: str,
    detected_at: datetime,
    *,
    windows: Sequence[int] = (300, 900, 1800),
    expected_signatures: int | None = None,
    creator_known: bool = True,
    limits: Limits,
) -> list[Task]:
    """Every task one launch's evidence needs would create."""
    out: list[Task] = []

    def add(need: Need, due: datetime, calls: dict[str, int]) -> None:
        out.append(Task(launch_id, need, due, due + USEFUL_FOR[need], tuple(sorted(calls.items()))))

    add("EARLY_OBSERVATION", detected_at + timedelta(seconds=5), METHOD_CALLS["EARLY_OBSERVATION"])
    for offset in EARLY_SCHEDULE:
        add(
            "HOLDER_CAPTURE",
            detected_at + timedelta(seconds=offset),
            METHOD_CALLS["HOLDER_CAPTURE"],
        )
    for window in windows:
        add("DUE_WINDOW", detected_at + timedelta(seconds=window), METHOD_CALLS["DUE_WINDOW"])
    # Trade activity is read once per outcome window, from the curve's signatures.
    for window in windows:
        # Unknown trade counts are planned at the cap: the worst case is reserved.
        transactions = (
            limits.max_transactions
            if expected_signatures is None
            else min(limits.max_transactions, max(0, expected_signatures))
        )
        calls = dict(METHOD_CALLS["TRADE_ACTIVITY"])
        if transactions:
            calls["getTransaction"] = transactions
        add("TRADE_ACTIVITY", detected_at + timedelta(seconds=window), calls)
    if creator_known:
        add(
            "WALLET_DEEPENING",
            detected_at + timedelta(seconds=60),
            METHOD_CALLS["WALLET_DEEPENING"],
        )
    return out


@dataclass
class Outcome:
    states: Counter[str] = field(default_factory=Counter)
    by_need: dict[str, Counter[str]] = field(default_factory=dict)
    reserved_credits: int = 0
    expected_credits: int = 0
    expected_unknown_calls: int = 0
    requests: int = 0
    peak_rps: int = 0
    peak_concurrency: int = 0
    peak_rate_window_credits: int = 0
    stopped: str | None = None
    stopped_at: datetime | None = None

    def mark(self, task: Task, state: str) -> None:
        self.states[state] += 1
        self.by_need.setdefault(task.need, Counter())[state] += 1


def run(tasks: Iterable[Task], limits: Limits) -> Outcome:
    """Admit tasks second by second under the limits; never exceed one."""
    pending = sorted(tasks, key=lambda item: (item.due_at, item.priority))
    outcome = Outcome()
    queue: list[tuple[tuple[int, datetime, str], int, Task]] = []
    in_flight: list[datetime] = []
    reservations: deque[tuple[datetime, int]] = deque()
    window_credits = 0
    # Requests placed per second: a task's calls are spread at most `max_rps` a second.
    scheduled: Counter[datetime] = Counter()
    serial = 0
    index = 0
    tick = limits.window_start
    step = timedelta(seconds=1)
    while tick <= limits.window_end and (index < len(pending) or queue):
        while index < len(pending) and pending[index].due_at <= tick:
            task = pending[index]
            index += 1
            if task.due_at < limits.window_start:
                outcome.mark(task, "OUTSIDE_WINDOW")
                continue
            serial += 1
            heapq.heappush(queue, (task.priority, serial, task))
        while len(queue) > limits.max_queue:
            # Shed the least urgent: the largest priority tuple.
            worst = max(queue)
            queue.remove(worst)
            heapq.heapify(queue)
            outcome.mark(worst[2], "SHED_BACKPRESSURE")
        in_flight = [end for end in in_flight if end > tick]
        while reservations and reservations[0][0] <= tick - limits.rate_window:
            window_credits -= reservations.popleft()[1]
        deferred: list[tuple[tuple[int, datetime, str], int, Task]] = []
        while queue:
            item = heapq.heappop(queue)
            task = item[2]
            if task.deadline < tick:
                outcome.mark(task, "EXPIRED")
                continue
            cost, calls = task.reserved(), task.requests()
            if (
                outcome.reserved_credits + cost > limits.max_reserved_credits
                or outcome.requests + calls > limits.max_requests
            ):
                outcome.mark(task, "NOT_RUN_BUDGET")
                if outcome.stopped is None:
                    outcome.stopped, outcome.stopped_at = "STOPPED_BUDGET", tick
                continue
            if window_credits + cost > limits.credit_rate:
                deferred.append(item)
                outcome.states["DEFERRED_RATE_EVENTS"] += 1
                continue
            if scheduled[tick] >= limits.max_rps:
                deferred.append(item)
                outcome.states["DEFERRED_RPS_EVENTS"] += 1
                continue
            if len(in_flight) >= limits.max_concurrency:
                deferred.append(item)
                outcome.states["DEFERRED_CONCURRENCY_EVENTS"] += 1
                continue
            # One call at a time per task (sequential), each second filled up to max_rps.
            second, left = tick, calls
            while left:
                room = limits.max_rps - scheduled[second]
                placed = min(room, left)
                scheduled[second] += placed
                outcome.peak_rps = max(outcome.peak_rps, scheduled[second])
                left -= placed
                if left:
                    second += step
            in_flight.append(second + timedelta(seconds=limits.request_seconds))
            reservations.append((tick, cost))
            window_credits += cost
            outcome.reserved_credits += cost
            outcome.requests += calls
            for method, count in task.calls:
                expected, _ = HELIUS_EXPECTED_CREDITS.get(method, (None, None))
                if expected is None:
                    outcome.expected_unknown_calls += count
                else:
                    outcome.expected_credits += expected * count
            outcome.mark(task, "DONE")
            outcome.peak_concurrency = max(outcome.peak_concurrency, len(in_flight))
            outcome.peak_rate_window_credits = max(outcome.peak_rate_window_credits, window_credits)
        for item in deferred:
            heapq.heappush(queue, item)
        tick += step
    for _, _, task in queue:
        outcome.mark(task, "NOT_RUN_WINDOW_END")
    for task in pending[index:]:
        outcome.mark(task, "NOT_RUN_WINDOW_END")
    return outcome


def report(outcome: Outcome, limits: Limits, *, label: str) -> dict[str, Any]:
    done = {need: counts.get("DONE", 0) for need, counts in outcome.by_need.items()}
    total = {need: sum(v for v in counts.values()) for need, counts in outcome.by_need.items()}
    return {
        "policy": POLICY_VERSION,
        "label": label,
        "basis": "SIMULATED",
        "note": "nothing was sent; figures are a simulation, never a provider bill",
        "limits": {
            "max_reserved_credits": limits.max_reserved_credits,
            "credit_rate": limits.credit_rate,
            "rate_window_seconds": limits.rate_window.total_seconds(),
            "max_rps": limits.max_rps,
            "max_concurrency": limits.max_concurrency,
            "max_requests": limits.max_requests,
            "max_queue": limits.max_queue,
            "max_transactions": limits.max_transactions,
        },
        "states": dict(sorted(outcome.states.items())),
        "by_need": {
            need: dict(sorted(counts.items())) for need, counts in sorted(outcome.by_need.items())
        },
        "coverage": {
            need: None if not total.get(need) else round(done.get(need, 0) / total[need], 4)
            for need in NEEDS
        },
        "agent_coverage": {
            agent: {
                need: None if not total.get(need) else round(done.get(need, 0) / total[need], 4)
                for need in needs
            }
            for agent, needs in AGENT_NEEDS.items()
        },
        "reserved_credits": outcome.reserved_credits,
        "expected_credits_known_methods": outcome.expected_credits,
        "expected_unknown_calls": outcome.expected_unknown_calls,
        "requests": outcome.requests,
        "peak_rps": outcome.peak_rps,
        "peak_concurrency": outcome.peak_concurrency,
        "peak_rate_window_credits": outcome.peak_rate_window_credits,
        "stopped": outcome.stopped,
        "stopped_at": None if outcome.stopped_at is None else outcome.stopped_at.isoformat(),
        "limits_held": outcome.reserved_credits <= limits.max_reserved_credits
        and outcome.requests <= limits.max_requests
        and outcome.peak_rps <= limits.max_rps
        and outcome.peak_concurrency <= limits.max_concurrency
        and outcome.peak_rate_window_credits <= limits.credit_rate,
    }


def simulate(
    launches: Sequence[tuple[str, datetime, int | None, bool]],
    limits: Limits,
    *,
    label: str,
) -> dict[str, Any]:
    """Plan and admit the tasks of recorded launches: (id, detected, signatures, creator)."""
    tasks = [
        task
        for launch_id, detected, signatures, creator in launches
        for task in tasks_for(
            launch_id,
            detected,
            expected_signatures=signatures,
            creator_known=creator,
            limits=limits,
        )
    ]
    outcome = run(tasks, limits)
    result = report(outcome, limits, label=label)
    result["launches"] = len(launches)
    result["tasks"] = len(tasks)
    return result


__all__ = [
    "AGENT_NEEDS",
    "METHOD_CALLS",
    "NEEDS",
    "NEED_PRIORITY",
    "POLICY_VERSION",
    "Limits",
    "Outcome",
    "Task",
    "report",
    "run",
    "simulate",
    "tasks_for",
]
