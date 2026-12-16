"""Event-driven offline replay: decide when new information arrives, not on a clock.

The fixed-offset replay (60, 120, ... s after detection) stays the baseline.
This module turns a launch's recorded observations into the events a live
system would have seen, at the instant it knew them (`known_at`), and plans
one decision per debounced batch of events:

- **Events** (`DEPENDS`): new trades, coverage updates, a curve read that
  changed the reserves (liquidity change) or confirmed them (freshness
  renewed), holder reads, mint reads and migration claims (risk information),
  discovery facts, and creator funding evidence. Timers are events too: the
  newest state turning stale (`FRESHNESS_EXPIRED`, PULSE's own age bound), the
  curve unchanged for 120 s (`DORMANCY_THRESHOLD`) and a mint or holder read
  leaving ATLAS's snapshot validity (`SNAPSHOT_EXPIRED`). Freshness rules are
  the agents' own and are not changed here.
- **Deduplication:** one event per (kind, observation); a repeated copy of
  an observation is dropped and counted.
- **Debouncing:** a batch opens with its first event and is decided
  `debounce` later, with every event known by then; events before the case
  opens join the opening decision.
- **Affected roles only:** a decision recomputes the specialists its events
  affect (VECTOR also brings PULSE and ANCHOR); every other specialist finding
  is carried from the case's previous decision. FUSE, COMMANDER, SENTINEL and
  LEDGER always run (`pipeline.Trigger`).
- **Bounds and backpressure:** at most `max_decisions` per case; a bounded
  queue (`queue_capacity`) served at an assumed per-decision cost: when it is
  full, a batch of only low-priority events (confirmations, timers) is folded
  into the case's next batch (`deferred`), a high-priority batch waits
  (`waited`). Nothing is dropped silently; every count is reported.
- **Causal schedule** (`Plan.causal`, `offline-event-replay-v2`). Queue: v1 never
  folds a case's *last* batch and merges every batch beyond the cap into the
  then-last batch's instant. Both read the future: whether a batch is the
  last one depends on events not known at its instant. A live analyst
  rebuilds the schedule on every snapshot, so a batch decided as "last" could
  later be folded, which freed queue places and made other cases' folded
  batches reappear with an instant minutes in the past (PILOT03: latency up
  to 297 s) and changed the triggers of decisions already recorded
  (reproduction mismatches). v2 decides from what is known at the instant
  only: a low-priority batch meeting a full queue is folded whether or not a
  later batch exists yet; its events join the case's next batch when one
  comes, and are counted as `deferred_without_successor` when none does. The
  cap puts everything beyond it into one decision at the horizon's end, an
  instant fixed in advance. Creator: v1 resolves the case's creator once,
  with everything known a day after detection, and places that creator's
  evidence (other launches, funding) on the whole case. When our own curve
  read later names a different creator than the provider's claim, the
  earlier evidence of the claimed creator vanished from triggers already
  recorded (PILOT03: 10 reproduction mismatches, two cases, offset 60 s). v2
  follows the creator as it was known: each identity's evidence is placed
  within the interval in which that identity was the case's creator.

Derived events (a setup emerging or being invalidated, a phase transition, a
conflict) are produced *inside* a decision and run its downstream chain at
once; they are counted from the decisions afterwards (`derived`).

The schedule is a pure function of the bundle and the parameters, so a replay
on it is reproducible to the decision chain head.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from src.agents.atlas.offline import SNAPSHOT_VALIDITY
from src.agents.pulse.policy import PULSE_TRIGGER_V1
from src.agents.vector.offline import MAX_FLOW_LAG
from src.offline.contract import Bundle, Launch, Observation
from src.offline.pipeline import SPECIALISTS, Trigger
from src.offline.pointintime import Index, KnowledgeMode, admitted
from src.offline.protected import digest

EVENTS_VERSION: Final = "offline-event-replay-v1"
EVENTS_VERSION_CAUSAL: Final = "offline-event-replay-v2"
ALL: Final = frozenset(SPECIALISTS)
DEPENDS: Final[dict[str, frozenset[str]]] = {
    "NEW_TRADES": frozenset({"ORBIT", "SIGNAL", "VECTOR", "PULSE", "ANCHOR", "ATLAS"}),
    "COVERAGE_UPDATE": frozenset({"ORBIT", "SIGNAL", "VECTOR", "PULSE"}),
    "LIQUIDITY_CHANGE": frozenset({"ORBIT", "SIGNAL", "VECTOR", "PULSE", "ANCHOR", "ATLAS"}),
    "CURVE_CONFIRMED": frozenset({"ORBIT", "VECTOR", "PULSE", "ANCHOR", "ATLAS"}),
    "HOLDER_UPDATE": frozenset({"ATLAS"}),
    "RISK_INFO": ALL,
    "DISCOVERY_UPDATE": frozenset({"ORBIT", "SIGNAL", "ATLAS"}),
    "FUNDING_EVIDENCE": frozenset({"ATLAS"}),
    "CREATOR_EVIDENCE": frozenset({"ATLAS"}),
    "FRESHNESS_EXPIRED": frozenset({"ORBIT", "VECTOR", "PULSE", "ANCHOR"}),
    "DORMANCY_THRESHOLD": frozenset({"ORBIT", "VECTOR", "PULSE"}),
    "SNAPSHOT_EXPIRED": frozenset({"ATLAS"}),
    # The trade-flow coverage now ends more than VECTOR's MAX_FLOW_LAG before
    # the instant: the flow reading turns lagging by the clock alone.
    "FLOW_LAG_EXCEEDED": frozenset({"ORBIT", "SIGNAL", "VECTOR", "PULSE"}),
}
HIGH: Final = frozenset(
    {
        "NEW_TRADES",
        "LIQUIDITY_CHANGE",
        "HOLDER_UPDATE",
        "RISK_INFO",
        "FUNDING_EVIDENCE",
        "CREATOR_EVIDENCE",
    }
)
LOW: Final = frozenset(
    {
        "CURVE_CONFIRMED",
        "FRESHNESS_EXPIRED",
        "DORMANCY_THRESHOLD",
        "SNAPSHOT_EXPIRED",
        "FLOW_LAG_EXCEEDED",
    }
)
FRESH: Final = PULSE_TRIGGER_V1.max_observation_age
FLOW_LAG: Final = MAX_FLOW_LAG
DORMANT_AFTER: Final = timedelta(seconds=120)
TICK: Final = timedelta(milliseconds=1)
KIND: Final = {
    "TRADE": "NEW_TRADES",
    "TRADE_COVERAGE": "COVERAGE_UPDATE",
    "TRADE_COVERAGE_GAP": "COVERAGE_UPDATE",
    "HOLDER_READ": "HOLDER_UPDATE",
    "MINT_READ": "RISK_INFO",
    "MIGRATION_CLAIM": "RISK_INFO",
    "NEW_TOKEN_CLAIM": "DISCOVERY_UPDATE",
    "FINALITY_CHECK": "DISCOVERY_UPDATE",
    "DISCOVERY_SCORE": "DISCOVERY_UPDATE",
}


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: str
    key: str

    @property
    def roles(self) -> frozenset[str]:
        return DEPENDS[self.kind]


@dataclass(frozen=True)
class Plan:
    debounce: timedelta = timedelta(seconds=15)
    open_after: timedelta = timedelta(seconds=60)
    horizon: timedelta = timedelta(seconds=1830)
    max_decisions: int = 64
    queue_capacity: int = 32
    # Assumed cost of one decision for the queue simulation (the offline
    # replay measured about 2 ms; a live system would be slower).
    service: timedelta = timedelta(milliseconds=50)
    mode: KnowledgeMode = KnowledgeMode.STRICT
    # v2: fold, cap and attribute creator evidence from what is known at the
    # instant only (see the module doc); False keeps v1 exactly as every
    # earlier replay ran.
    causal: bool = False

    def __post_init__(self) -> None:
        if self.debounce <= timedelta(0) or self.max_decisions < 1 or self.queue_capacity < 1:
            raise ValueError("debounce, decision cap and queue capacity must be positive")

    def as_json(self) -> dict[str, Any]:
        causal = {"causal": True} if self.causal else {}
        return causal | {
            "version": EVENTS_VERSION_CAUSAL if self.causal else EVENTS_VERSION,
            "debounce_seconds": self.debounce.total_seconds(),
            "open_after_seconds": self.open_after.total_seconds(),
            "horizon_seconds": self.horizon.total_seconds(),
            "max_decisions_per_case": self.max_decisions,
            "queue_capacity": self.queue_capacity,
            "assumed_service_seconds": self.service.total_seconds(),
            "knowledge_mode": self.mode.value,
        }


@dataclass
class Schedule:
    triggers: dict[str, tuple[Trigger, ...]]
    digest: str
    counts: dict[str, Any] = field(default_factory=dict)


def _instant(value: Any) -> datetime | None:
    try:
        return None if value is None else datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _reserves(item: Observation) -> tuple[Decimal, Decimal] | None:
    try:
        quote = Decimal(str(item.facts.get("virtual_quote_reserves")))
        token = Decimal(str(item.facts.get("virtual_token_reserves")))
    except ArithmeticError:
        return None
    return (quote, token) if quote > 0 and token > 0 else None


def creator_periods(launch: Launch, end: datetime) -> list[tuple[str, datetime, datetime | None]]:
    """Each creator identity of a case with the interval it held (from, until).

    `pointintime.creator_at` in time: the provider's claim names a creator
    first; our own first decoded curve read overrides it from its instant on.
    """
    observations = admitted(launch.observations, end)
    stated = next(
        (
            item
            for item in observations
            if item.kind == "NEW_TOKEN_CLAIM"
            and isinstance(item.facts.get("creator"), str)
            and item.facts["creator"]
        ),
        None,
    )
    measured = next(
        (
            item
            for item in observations
            if item.kind == "CURVE_READ"
            and item.status == "DECODED"
            and isinstance(item.facts.get("creator"), str)
            and item.facts["creator"]
        ),
        None,
    )
    periods: list[tuple[str, datetime, datetime | None]] = []
    if stated is not None and (measured is None or stated.known_at < measured.known_at):
        if measured is None or measured.facts["creator"] != stated.facts["creator"]:
            periods.append(
                (
                    stated.facts["creator"],
                    stated.known_at,
                    None if measured is None else measured.known_at,
                )
            )
        else:
            return [(stated.facts["creator"], stated.known_at, None)]
    if measured is not None:
        periods.append((measured.facts["creator"], measured.known_at, None))
    return periods


def events_of(
    launch: Launch, index: Index, mode: KnowledgeMode, *, causal: bool = False
) -> tuple[list[Event], int]:
    """Every event of one launch at the instant it was known; duplicates counted."""
    found: list[Event] = []
    seen: set[tuple[str, str]] = set()
    duplicates = 0
    last_state: tuple[Decimal, Decimal] | None = None

    def add(at: datetime, kind: str, key: str) -> None:
        nonlocal duplicates
        if (kind, key) in seen:
            duplicates += 1
            return
        seen.add((kind, key))
        found.append(Event(at, kind, key))

    ordered = sorted(launch.observations, key=lambda item: (item.known_at, item.kind))
    for item in ordered:
        key = digest(
            {
                "kind": item.kind,
                "source": item.source,
                "facts": item.facts,
                "known_at": item.known_at.isoformat(),
            }
        )
        if item.kind == "CURVE_READ":
            if item.status != "DECODED":
                continue
            state = _reserves(item)
            changed = state is not None and state != last_state
            add(item.known_at, "LIQUIDITY_CHANGE" if changed else "CURVE_CONFIRMED", key)
            if changed:
                last_state = state
                add(item.known_at + DORMANT_AFTER + TICK, "DORMANCY_THRESHOLD", key)
            add(item.known_at + FRESH + TICK, "FRESHNESS_EXPIRED", key)
            continue
        kind = KIND.get(item.kind)
        if kind is None:
            continue
        add(item.known_at, kind, key)
        if item.kind == "TRADE":
            state = _reserves(item)
            if state is not None:
                last_state = state
            happened = item.event_time or item.known_at
            add(max(happened + DORMANT_AFTER, item.known_at) + TICK, "DORMANCY_THRESHOLD", key)
            add(item.known_at + FRESH + TICK, "FRESHNESS_EXPIRED", key)
        if item.kind in {"TRADE_COVERAGE", "TRADE_COVERAGE_GAP"}:
            end = _instant(item.facts.get("end"))
            if end is not None:
                add(max(end + FLOW_LAG, item.known_at) + TICK, "FLOW_LAG_EXCEEDED", key)
        if item.kind in {"HOLDER_READ", "MINT_READ"}:
            add(item.known_at + SNAPSHOT_VALIDITY + TICK, "SNAPSHOT_EXPIRED", key)
    # Creator funding evidence, as admissible in the mode (STRICT: when we knew it).
    end = launch.first_detected_at + timedelta(days=1)
    # The wallet memory itself became available mid-run (a schema-4 database's
    # first funding history): ATLAS's gap changes then, so that instant is an
    # event of every launch observed across it. Without it, a decision after
    # the onset carried ATLAS's earlier "not exported" (PILOT02: 17 decisions).
    since = index.bundle.wallet.available_since
    if index.bundle.wallet.available and since is not None:
        if launch.first_detected_at < since <= end:
            add(since, "FUNDING_EVIDENCE", digest({"wallet_memory_since": since.isoformat()}))
    if causal:
        periods = creator_periods(launch, end)
    else:
        creator = index.view(launch, end, mode).creator
        periods = [] if creator is None else [(creator.address, launch.first_detected_at, None)]

    def place(
        period: tuple[str, datetime, datetime | None],
        at: datetime,
        kind: str,
        payload: dict[str, Any],
    ) -> None:
        # v1: the case's final creator, on the whole case. v2: only while this
        # identity was the case's creator, never before it was known.
        address, since, until = period
        at = max(at, launch.first_detected_at, since)
        if until is not None and at >= until:
            return
        add(at, kind, digest({"creator": address} | payload) if causal else digest(payload))

    for period in periods:
        address = period[0]
        for edge in index.incoming.get(address, []):
            at = edge.known_at if mode == KnowledgeMode.STRICT else edge.occurred_at
            if at is not None and not edge.is_fixture:
                place(period, at, "FUNDING_EVIDENCE", {"edge": edge.model_dump(mode="json")})
        # The creator's history checkpoints (coverage of the funding analysis),
        # and the creator roles of other wallets the creator's funders funded
        # (ATLAS's shared-funder count), each when it was known.
        for checkpoint in index.checkpoints.get(address, []):
            if checkpoint.known_at is not None and not checkpoint.is_fixture:
                place(
                    period,
                    checkpoint.known_at,
                    "FUNDING_EVIDENCE",
                    {"checkpoint": checkpoint.model_dump(mode="json")},
                )
        funders = {edge.source for edge in index.incoming.get(address, [])}
        for funder in sorted(funders):
            for edge in index.outgoing.get(funder, []):
                for known in index.creator_roles.get(edge.target, []):
                    if known is not None and edge.target != address:
                        place(
                            period,
                            known,
                            "FUNDING_EVIDENCE",
                            {"role_of": edge.target, "known_at": known.isoformat()},
                        )
        # Another launch attributed to the same creator (ATLAS's serial-creator
        # count): one event per other launch, when its first attribution and its
        # own detection were both known.
        first: dict[str, datetime] = {}
        for other, known in index.by_creator.get(address, []):
            if other.launch_id != launch.launch_id:
                at = max(known, other.first_detected_at + TICK)
                first[other.launch_id] = min(first.get(other.launch_id, at), at)
        for other_id, at in sorted(first.items()):
            place(period, at, "CREATOR_EVIDENCE", {"launch": other_id})
    found.sort(key=lambda event: (event.at, event.kind, event.key))
    return found, duplicates


def _batches(
    launch: Launch, events: Iterable[Event], plan: Plan
) -> list[tuple[timedelta, list[Event]]]:
    """Debounced batches as (offset after detection, events), in order."""
    detected = launch.first_detected_at
    opening = detected + plan.open_after
    end = detected + plan.horizon
    batches: list[tuple[datetime, list[Event]]] = [(opening, [])]
    for event in events:
        if event.at > end:
            break
        if event.at <= opening:
            batches[0][1].append(event)
            continue
        due, items = batches[-1]
        if event.at <= due:
            items.append(event)
        else:
            batches.append((min(event.at + plan.debounce, end), [event]))
    return [(due - detected, items) for due, items in batches]


def build(bundle: Bundle, plan: Plan | None = None) -> Schedule:
    """The event schedule of every launch, bounded, with the queue simulated across launches."""
    plan = plan or Plan()
    index = Index(bundle)
    per_case: dict[str, list[tuple[timedelta, list[Event]]]] = {}
    counts: Counter[str] = Counter()
    duplicates = 0
    capped = 0
    for launch in sorted(
        bundle.launches, key=lambda item: (item.first_detected_at, item.launch_id)
    ):
        found, dropped = events_of(launch, index, plan.mode, causal=plan.causal)
        duplicates += dropped
        counts.update(event.kind for event in found)
        batches = _batches(launch, found, plan)
        if len(batches) > plan.max_decisions or (
            plan.causal and len(batches) == plan.max_decisions
        ):
            capped += len(batches) - plan.max_decisions
            keep = batches[: plan.max_decisions - 1]
            rest = [event for _, items in batches[plan.max_decisions - 1 :] for event in items]
            # v2: the instant of the merged decision is the horizon's end, known
            # in advance; v1 took the then-last batch's, which moves as more come.
            keep.append((plan.horizon if plan.causal else batches[-1][0], rest))
            batches = keep
        per_case[launch.launch_id] = batches
    # The queue: decisions in global due order, one worker at `service` each.
    detected = {launch.launch_id: launch.first_detected_at for launch in bundle.launches}
    order = sorted(
        (
            (detected[case] + offset, case, number)
            for case, items in per_case.items()
            for number, (offset, _) in enumerate(items)
        ),
    )
    folded: set[tuple[str, int]] = set()
    orphaned = 0
    finished: list[datetime] = []
    depth_max = 0
    waited = 0
    wait_max = timedelta(0)
    free_at: datetime | None = None
    for due, case, number in order:
        finished = [item for item in finished if item > due]
        items = per_case[case][number][1]
        is_last = number == len(per_case[case]) - 1
        # v1 exempts a case's last batch, which only the future can tell; v2
        # folds by what the instant knows (a successor, if any, takes the events).
        foldable = plan.causal or not is_last
        if len(finished) >= plan.queue_capacity and number > 0 and foldable:
            if items and all(event.kind in LOW for event in items):
                folded.add((case, number))
                if is_last:
                    orphaned += 1
                else:
                    per_case[case][number + 1][1].extend(items)
                continue
            waited += 1
        start = due if free_at is None or free_at <= due else free_at
        wait_max = max(wait_max, start - due)
        free_at = start + plan.service
        finished.append(free_at)
        depth_max = max(depth_max, len(finished))
    triggers: dict[str, tuple[Trigger, ...]] = {}
    decisions = 0
    for case, batches in per_case.items():
        kept: list[Trigger] = []
        for number, (offset, items) in enumerate(batches):
            if (case, number) in folded:
                continue
            kinds = tuple(sorted({event.kind for event in items}))
            roles = frozenset().union(*(event.roles for event in items)) if items else frozenset()
            kept.append(Trigger(offset, None if not kept else roles, kinds))
        triggers[case] = tuple(kept)
        decisions += len(kept)
    body = {
        "plan": plan.as_json(),
        "triggers": {
            case: [
                [item.offset.total_seconds(), sorted(item.roles or ["*"]), list(item.events)]
                for item in items
            ]
            for case, items in sorted(triggers.items())
        },
    }
    return Schedule(
        triggers=triggers,
        digest=digest(body),
        counts={
            "plan": plan.as_json(),
            "cases": len(triggers),
            "decisions": decisions,
            "events": dict(sorted(counts.items())),
            "duplicates_dropped": duplicates,
            "capped_batches_merged": capped,
            "queue": {
                "max_depth": depth_max,
                "deferred_low_priority_batches": len(folded),
                **({"deferred_without_successor": orphaned} if plan.causal else {}),
                "high_priority_batches_waited": waited,
                "max_wait_seconds": wait_max.total_seconds(),
                "label": "SIMULATION at the assumed per-decision cost",
            },
        },
    )


def full(schedule: Schedule) -> Schedule:
    """The same instants with every specialist recomputed: the equivalence reference."""
    return Schedule(
        triggers={
            case: tuple(Trigger(item.offset, None, item.events) for item in items)
            for case, items in schedule.triggers.items()
        },
        digest=digest({"full_of": schedule.digest}),
        counts={**schedule.counts, "recompute": "ALL"},
    )


def derived(records: list[dict[str, Any]]) -> dict[str, int]:
    """Events the decisions themselves produced, counted after the replay."""
    found: Counter[str] = Counter()
    for record in records:
        agents = record.get("agents") or {}
        if (agents.get("VECTOR") or {}).get("verdict") == "ANALYTICAL_SETUP":
            found["SETUP_EMERGED"] += 1
        for code in (agents.get("PULSE") or {}).get("reason_codes") or []:
            if code.startswith("SETUP_INVALIDATED") or code == "SETUP_EXPIRED":
                found["SETUP_INVALIDATED_OR_EXPIRED"] += 1
        pulse = ((record.get("analysis") or {}).get("roles") or {}).get("PULSE") or {}
        if str(pulse.get("judgement", "")).startswith("TRANSITION_"):
            found["PHASE_TRANSITION"] += 1
        if (record.get("consistency") or {}).get("conflicts"):
            found["EVIDENCE_CONFLICT"] += 1
    return dict(sorted(found.items()))


__all__ = [
    "DEPENDS",
    "EVENTS_VERSION",
    "EVENTS_VERSION_CAUSAL",
    "Event",
    "Plan",
    "Schedule",
    "build",
    "derived",
    "full",
]
