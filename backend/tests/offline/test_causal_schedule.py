"""RH-TRADE-FLOW-RECOVERY-01: the event schedule decides from what each instant knows.

SYNTHETIC bundles only (tests/offline/builder.py). A live analyst rebuilds the
schedule on every snapshot; a trigger already due must therefore never change
when later knowledge arrives. v1 (`offline-event-replay-v1`) broke that twice,
both reproduced here: its queue exempted a case's *last* batch from folding,
and it resolved the creator once with a day's hindsight. PILOT03's 36
reproduction mismatches and its latency spikes up to 297 s came from those two
(docs/trade-flow-recovery.md). v2 (`Plan(causal=True)`) is the live default.
"""

import hashlib
from datetime import datetime, timedelta
from typing import Any

import pytest

from src.agents.atlas.offline import SNAPSHOT_VALIDITY
from src.offline import events, liveanalyst
from src.offline.contract import Bundle
from src.offline.pointintime import Index, KnowledgeMode
from tests.offline import builder as b

V = SNAPSHOT_VALIDITY.total_seconds()


def _due(schedule: events.Schedule, bundle: Bundle, cut: datetime) -> dict[Any, Any]:
    detected = {launch.launch_id: launch.first_detected_at for launch in bundle.launches}
    return {
        (case, trigger.offset): (trigger.roles, trigger.events)
        for case, triggers in schedule.triggers.items()
        for trigger in triggers
        if detected[case] + trigger.offset <= cut
    }


def _stable(bundle: Bundle, plan: events.Plan, cuts: list[datetime]) -> list[datetime]:
    """The cuts at which a trigger already due differs from the final schedule's."""
    final = events.build(bundle, plan)
    broken = []
    for cut in cuts:
        early = _due(events.build(liveanalyst.truncate(bundle, cut), plan), bundle, cut)
        if early != _due(final, bundle, cut):
            broken.append(cut)
    return broken


def _queue_case() -> Bundle:
    """A's snapshot timer is its last batch while B's decision fills the queue;
    A's second mint read, known only later, gives that batch a successor."""
    a = b.launch("qa", observations=[b.claim(), b.mint(5), b.mint(V + 200)])
    other = b.launch("qb", detected=V - 50, observations=[b.claim(creator="B"), b.mint(5)])
    return b.bundle([a, other])


def _creator_case() -> Bundle:
    """The claim names CreatorA, who launched before; our own curve read at
    90 s names CreatorY. At 60 s CreatorA was the case's creator."""
    earlier = b.launch("prior", detected=-300, observations=[b.claim(), b.curve()])
    case = b.launch("switch", observations=[b.claim(), b.curve(90, creator="CreatorY")])
    return b.bundle([earlier, case])


def _of(bundle: Bundle, label: str):
    return next(item for item in bundle.launches if item.curve_account == f"Curve{label}")


def _triggers(bundle: Bundle, plan: events.Plan, label: str, cut: datetime | None = None):
    source = bundle if cut is None else liveanalyst.truncate(bundle, cut)
    case = _of(bundle, label).launch_id
    return [(t.offset.total_seconds(), t.events) for t in events.build(source, plan).triggers[case]]


def test_v1_queue_decides_a_batch_that_later_knowledge_folds_away():
    bundle = _queue_case()
    cut = _of(bundle, "qa").first_detected_at + timedelta(seconds=V + 60)
    v1 = events.Plan(queue_capacity=1, service=timedelta(seconds=30))
    # Recorded live at the cut: the timer batch at 620 s, as A's last batch.
    assert (620.001, ("SNAPSHOT_EXPIRED",)) in _triggers(bundle, v1, "qa", cut)
    # Rebuilt later: the same batch is folded into the next one: the decision
    # already recorded no longer exists (a reproduction mismatch).
    assert (620.001, ("SNAPSHOT_EXPIRED",)) not in _triggers(bundle, v1, "qa")
    assert _stable(bundle, v1, [cut]) == [cut]


def test_v2_queue_folds_by_what_the_instant_knows():
    bundle = _queue_case()
    cut = _of(bundle, "qa").first_detected_at + timedelta(seconds=V + 60)
    v2 = events.Plan(queue_capacity=1, service=timedelta(seconds=30), causal=True)
    early, final = _triggers(bundle, v2, "qa", cut), _triggers(bundle, v2, "qa")
    assert all(offset > 620 for offset, _ in final[len(early) :])
    assert early == final[: len(early)]
    # The folded timer joins the successor once it exists: nothing dropped.
    assert (815.0, ("RISK_INFO", "SNAPSHOT_EXPIRED")) in final
    counted = events.build(liveanalyst.truncate(bundle, cut), v2).counts["queue"]
    assert counted["deferred_without_successor"] == 1
    assert _stable(bundle, v2, [cut]) == []


def test_v1_creator_hindsight_removes_evidence_of_the_creator_then_known():
    bundle = _creator_case()
    cut = _of(bundle, "switch").first_detected_at + timedelta(seconds=75)
    v1, v2 = events.Plan(), events.Plan(causal=True)
    assert _triggers(bundle, v1, "switch", cut)[0] == (
        60.0,
        ("CREATOR_EVIDENCE", "DISCOVERY_UPDATE"),
    )
    assert _triggers(bundle, v1, "switch")[0] == (60.0, ("DISCOVERY_UPDATE",))
    assert _stable(bundle, v1, [cut]) == [cut]
    # v2: CreatorA's evidence stays where CreatorA was the case's creator.
    for knowing in (cut, None):
        assert _triggers(bundle, v2, "switch", knowing)[0] == (
            60.0,
            ("CREATOR_EVIDENCE", "DISCOVERY_UPDATE"),
        )
    assert _stable(bundle, v2, [cut]) == []


def test_creator_periods_follow_point_in_time_attribution():
    bundle = _creator_case()
    launch = _of(bundle, "switch")
    end = launch.first_detected_at + timedelta(days=1)
    periods = events.creator_periods(launch, end)
    assert [(address, since - launch.first_detected_at) for address, since, _ in periods] == [
        ("CreatorA", timedelta(seconds=0.2)),
        ("CreatorY", timedelta(seconds=90)),
    ]
    assert periods[0][2] == periods[1][1] and periods[1][2] is None
    index = Index(bundle)
    for address, since, until in periods:
        for probe in (since, (until or end) - timedelta(milliseconds=1)):
            assert index.view(launch, probe, KnowledgeMode.STRICT).creator.address == address
    # One identity throughout when read and claim agree.
    same = b.bundle([b.launch("same", observations=[b.claim(), b.curve(30)])])
    assert [p[0] for p in events.creator_periods(same.launches[0], end)] == ["CreatorA"]


def _u(*parts: object) -> float:
    return int(hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:8], 16) / 2**32


def _busy(count: int = 16) -> Bundle:
    """Overlapping launches whose reads stop at different times, curve changes,
    mint reads whose timers expire late, and creators our reads correct."""
    launches = []
    for number in range(count):
        claimed = f"C{number % 4}"
        measured = claimed if _u("who", number) < 0.6 else f"M{number % 3}"
        items = [b.claim(creator=claimed), b.finality()]
        quote, seconds = 30_000_000_000, 40 + 60 * _u("first", number)
        stop = 120 + 400 * _u("stop", number)
        while seconds < stop:
            if _u("change", number, seconds) < 0.4:
                quote += 1_000_000_000
            item = b.curve(seconds, creator=measured)
            item["facts"]["virtual_quote_reserves"] = str(quote)
            items.append(item)
            seconds += 15 + 60 * _u("gap", number, seconds)
        for k in range(3):
            if _u("mint", number, k) < 0.6:
                items.append(b.mint(30 + 900 * _u("mintat", number, k)))
        launches.append(b.launch(f"busy{number}", detected=number * 31, observations=items))
    return b.bundle(launches)


@pytest.mark.parametrize("capacity,service", [(1, 20), (2, 45), (32, 0.05)])
def test_v2_triggers_already_due_never_change_with_later_knowledge(capacity, service):
    bundle = _busy()
    start = min(launch.first_detected_at for launch in bundle.launches)
    cuts = [start + timedelta(seconds=29 * step) for step in range(1, 80)]
    spent = timedelta(seconds=service)
    # The same bundle breaks v1: the property is sensitive to the defect.
    assert _stable(bundle, events.Plan(queue_capacity=capacity, service=spent), cuts)
    causal = events.Plan(queue_capacity=capacity, service=spent, causal=True)
    assert _stable(bundle, causal, cuts) == []


def test_no_event_joins_a_decision_before_it_was_known():
    bundle = _busy()
    index = Index(bundle)
    plan = events.Plan(causal=True)
    for launch in bundle.launches:
        found, _ = events.events_of(launch, index, KnowledgeMode.STRICT, causal=True)
        for offset, items in events._batches(launch, found, plan):
            assert all(event.at <= launch.first_detected_at + offset for event in items)
            assert all(event.at >= launch.first_detected_at for event in items)


def test_plans_name_their_version_and_v1_stays_the_offline_default():
    assert events.Plan().as_json()["version"] == events.EVENTS_VERSION
    assert "causal" not in events.Plan().as_json()
    causal = events.Plan(causal=True).as_json()
    assert causal["version"] == events.EVENTS_VERSION_CAUSAL and causal["causal"] is True
    assert liveanalyst.Analyst.__dataclass_fields__["plan"].default_factory().causal is True
    assert liveanalyst.VERSION == "live-analyst-v2"
