"""The frugal observation ladder (`frugal-ladder-v1`): who is read, how often, how deeply.

The continuous pilot's admission policy, derived from the offline simulation
`frugal-observation-sim-v1` (src/offline/frugal.py, which stays the baseline).
It decides; the observer reads. Pure and deterministic: every decision uses
only reads already made (`CurveRead.read_at <= now`) and the run's own spend,
never a later outcome.

    CLAIM_ONLY -> PROBE -> WATCH -> DEEP_FOLLOW -> RELEASED
                                               \\-> STATE_UNKNOWN

- CLAIM_ONLY: the PumpPortal creation claim, no Helius request. Never read as
  inactive, quiet or safe: not observed is not observed. A claim stays here
  when the paced budget has no room for its probe (`PACED`), when the ladder
  already tracks `max_active` launches (`BACKPRESSURE`), or when its probe
  window has passed (`PROBE_WINDOW_PASSED`).
- PROBE: the launch is admitted to the base reads (one batched account read
  of mint and curve, then the outcome snapshot due at `check_at_seconds`).
- WATCH: the check read moved the price by at least `unchanged` (or the
  launch was drawn for exploration): the snapshots at `watch_at_seconds`
  continue. A watch read without change ends the watch (adaptive interval).
- DEEP_FOLLOW: the strongest WATCH launches by quote-reserve growth since the
  probe, at most `max_concurrent_deep` at once, each only while the paced
  budget has room for `deep_estimate_credits`. The depth collector follows it.
- RELEASED: inactive at a read (`RELEASED_INACTIVE`), curve complete, watch or
  follow-up done.
- STATE_UNKNOWN: a due read was not made in time (budget, rate, deadline), or
  the run ended while the launch was still observed. Never inactive.

Pacing: the budget is spread over the pacing horizon,
`paced(now) = min(budget, burst + budget * elapsed / horizon)`; nothing is
admitted that would put the run's spend above it. The run's hard caps (run
credits and requests, the 5-minute credit rate, the day and month ledger)
are enforced elsewhere and stay the backstop.

`frugal-ladder-v2` (PILOT03, after PILOT02's findings) changes three rules and
nothing else; v1 stays exactly as PILOT01 and PILOT02 ran:

- **Paced by the day plan.** With `pace_credits_per_day`, the rate is the
  DISCOVERY plan (10 400 credits a day) per second, not the run cap over the
  run: PILOT02 spent at 1 200 credits an hour, about 2.8 times a rate the day
  plan could carry for 24 hours.
- **An early activity check.** With `early_check_at_seconds`, a probed launch
  is read once more early (90 s); a price that moved by `unchanged` or more
  makes it WATCH at once (`ACTIVE_EARLY`), so a strong early mover can be
  promoted minutes before the 300 s check. A quiet early read releases
  nothing: the 300 s check still decides.
- **Promotion against the paced budget with reservations** (`src.solana.live
  .pacing`): a launch is promoted only if its whole depth plan (each task's
  minimum cost at its due time) still fits; probes are admitted only within
  the headroom those reservations leave.

Every transition is journalled once, in order, with the evidence it used.
"""

import hashlib
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from src.solana.live.pacing import DAY_SECONDS, PacedBudget

VERSION: Final = "frugal-ladder-v1"
VERSION_V2: Final = "frugal-ladder-v2"
# frugal-ladder-v3 (PILOT05, prepared): v2 plus two rules for a focused follow.
# - A WATCH launch is promoted only while at least `min_follow_remaining_seconds`
#   of its follow-up lie ahead (PILOT04 promoted 3 of its 13 deep follows after
#   their follow-up had ended: each one's trade windows were MISSED_DEADLINE,
#   their reservations taken for nothing). Detection time and now only.
# - The depth collector hands a launch back when it will not read its trades
#   any more (`release`, FOCUS_DROPPED_*): the slot goes to the next candidate.
VERSION_V3: Final = "frugal-ladder-v3"
# The depth collection's selection rule: the ladder chooses (both versions).
LADDER_RULE: Final = "frugal-ladder-v1"
# A read due at an instant counts from this long before it (the outcome
# snapshot's own early bound, src.solana.outcomes.SNAPSHOT_EARLY).
READ_EARLY: Final = timedelta(seconds=15)


class LadderRefused(ValueError):
    """A ladder configuration outside its bounds."""


class Stage(StrEnum):
    CLAIM_ONLY = "CLAIM_ONLY"
    PROBE = "PROBE"
    WATCH = "WATCH"
    DEEP_FOLLOW = "DEEP_FOLLOW"
    RELEASED = "RELEASED"
    STATE_UNKNOWN = "STATE_UNKNOWN"


OBSERVED: Final = frozenset({Stage.PROBE, Stage.WATCH, Stage.DEEP_FOLLOW})
FINAL: Final = frozenset({Stage.RELEASED, Stage.STATE_UNKNOWN})


@dataclass(frozen=True)
class LadderConfig:
    budget_credits: int
    horizon_seconds: float
    deep_follow_seconds: float
    burst_credits: int = 150
    probe_credits: int = 1
    deep_estimate_credits: int = 150
    max_active: int = 300
    max_concurrent_deep: int = 10
    # Promotions in all: never more than the depth collection can follow, so a
    # promoted launch is always followed (CombinedConfig checks the pairing).
    max_deep_total: int = 30
    probe_window_seconds: float = 180.0
    check_at_seconds: int = 300
    watch_at_seconds: tuple[int, ...] = (900, 1_800)
    read_grace_seconds: float = 120.0
    unchanged: Decimal = Decimal("0.01")
    deep_promote_growth: Decimal = Decimal("0.10")
    explore_share: Decimal = Decimal("0.10")
    seed: str = VERSION
    # frugal-ladder-v2 (PILOT03); the defaults keep v1 exactly as PILOT02 ran.
    pace_credits_per_day: int | None = None
    early_check_at_seconds: int | None = None
    # Credits of headroom a promotion leaves free (v2, with a paced budget).
    promote_floor_credits: int = 0
    # frugal-ladder-v3: the follow-up still ahead at a promotion (None: v1/v2).
    min_follow_remaining_seconds: int | None = None

    @property
    def v3(self) -> bool:
        return self.min_follow_remaining_seconds is not None

    @property
    def v2(self) -> bool:
        return (
            self.pace_credits_per_day is not None
            or self.early_check_at_seconds is not None
            or self.promote_floor_credits != 0
        )

    @property
    def version(self) -> str:
        if self.v3:
            return VERSION_V3
        return VERSION_V2 if self.v2 else VERSION

    def __post_init__(self) -> None:
        if self.budget_credits <= 0 or self.horizon_seconds <= 0:
            raise LadderRefused("a positive budget over a positive horizon")
        if not 0 < self.max_concurrent_deep <= 10:
            raise LadderRefused("at most 10 concurrent deep follows")
        if not 0 < self.max_deep_total <= 60:
            raise LadderRefused("at most 60 deep follows in a run")
        if not 0 < self.max_active <= 400:
            raise LadderRefused("at most 400 launches observed at once")
        if not 0 < self.probe_window_seconds < self.check_at_seconds:
            raise LadderRefused("a probe is admitted before its check is due")
        if list(self.watch_at_seconds) != sorted(set(self.watch_at_seconds)) or (
            self.watch_at_seconds and self.watch_at_seconds[0] <= self.check_at_seconds
        ):
            raise LadderRefused("watch reads are distinct, ascending and after the check")
        if not Decimal(0) <= self.explore_share < Decimal(1):
            raise LadderRefused("the exploration share lies in [0, 1)")
        if self.deep_estimate_credits <= 0 or self.probe_credits <= 0:
            raise LadderRefused("read estimates are positive")
        if not self.check_at_seconds < self.deep_follow_seconds <= 1_800:
            raise LadderRefused("a deep follow ends after the check, within 30 minutes")
        if self.pace_credits_per_day is not None and not 0 < self.pace_credits_per_day <= 20_000:
            raise LadderRefused("a daily pace within the shared ledger's day cap")
        if self.early_check_at_seconds is not None and not (
            0 < self.early_check_at_seconds < self.check_at_seconds
        ):
            raise LadderRefused("the early check lies before the check")
        if self.promote_floor_credits < 0:
            raise LadderRefused("a non-negative promotion floor")
        if self.min_follow_remaining_seconds is not None and not (
            0 < self.min_follow_remaining_seconds < self.deep_follow_seconds
        ):
            raise LadderRefused("the follow-up ahead at a promotion lies within the follow-up")

    def document(self) -> dict[str, Any]:
        v2 = (
            {
                "pace_credits_per_day": self.pace_credits_per_day,
                "early_check_at_seconds": self.early_check_at_seconds,
                "promote_floor_credits": self.promote_floor_credits,
            }
            if self.v2
            else {}
        )
        v3 = {"min_follow_remaining_seconds": self.min_follow_remaining_seconds} if self.v3 else {}
        return (
            v2
            | v3
            | {
                "version": self.version,
                "budget_credits": self.budget_credits,
                "horizon_seconds": self.horizon_seconds,
                "deep_follow_seconds": self.deep_follow_seconds,
                "burst_credits": self.burst_credits,
                "probe_credits": self.probe_credits,
                "deep_estimate_credits": self.deep_estimate_credits,
                "max_active": self.max_active,
                "max_concurrent_deep": self.max_concurrent_deep,
                "max_deep_total": self.max_deep_total,
                "probe_window_seconds": self.probe_window_seconds,
                "check_at_seconds": self.check_at_seconds,
                "watch_at_seconds": list(self.watch_at_seconds),
                "read_grace_seconds": self.read_grace_seconds,
                "unchanged": str(self.unchanged),
                "deep_promote_growth": str(self.deep_promote_growth),
                "explore_share": str(self.explore_share),
                "seed": self.seed,
            }
        )


@dataclass(frozen=True)
class CurveRead:
    """One decoded curve read, as the observer stored it."""

    launch_id: UUID
    read_at: datetime
    quote: int
    token: int
    complete: bool

    def price(self) -> Decimal | None:
        if self.quote <= 0 or self.token <= 0:
            return None
        return Decimal(self.quote) / Decimal(self.token)


@dataclass(frozen=True)
class Transition:
    seq: int
    at: datetime
    launch_id: UUID
    from_stage: Stage | None
    to_stage: Stage
    reason: str
    evidence: dict[str, Any]

    def as_json(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at.isoformat(),
            "launch_id": str(self.launch_id),
            "from": None if self.from_stage is None else self.from_stage.value,
            "to": self.to_stage.value,
            "reason": self.reason,
            "evidence": self.evidence,
        }


@dataclass
class Track:
    launch_id: UUID
    detected_at: datetime
    stage: Stage
    reason: str
    reads: list[CurveRead] = field(default_factory=list)
    probe: CurveRead | None = None
    watched_through: int = 0  # the last due offset whose read was judged
    explore: bool = False
    deep_since: datetime | None = None
    handed_to_depth: bool = False
    waiting_reason: str | None = None
    reached: set[Stage] = field(default_factory=set)
    early_judged: bool = False

    def growth(self) -> Decimal | None:
        if self.probe is None or not self.reads or self.probe.quote <= 0:
            return None
        return (Decimal(self.reads[-1].quote) - Decimal(self.probe.quote)) / Decimal(
            self.probe.quote
        )


def _change(earlier: CurveRead, later: CurveRead) -> Decimal | None:
    before, after = earlier.price(), later.price()
    if before is None or after is None or before == 0:
        return None
    return abs(after / before - 1)


class Ladder:
    def __init__(
        self,
        config: LadderConfig,
        *,
        started_at: datetime,
        journal: Callable[[Transition], None] | None = None,
        budget: "PacedBudget | None" = None,
        deep_plan: Callable[[datetime, datetime], tuple[tuple[datetime, int], ...]] | None = None,
    ) -> None:
        if (budget is None) != (deep_plan is None):
            raise LadderRefused("a paced budget and the depth plan it reserves go together")
        self.config = config
        self.started_at = started_at
        self._journal = journal
        # v2 with the run's paced budget: reservations for planned depth work.
        self.budget = budget
        self.deep_plan = deep_plan
        self.tracks: dict[UUID, Track] = {}
        self.seen_reads: set[tuple[UUID, datetime]] = set()
        self.seq = 0
        self.duplicates = Counter[str]()
        self.closed = False

    # -- journal ----------------------------------------------------------------------

    def _emit(self, item: Transition) -> None:
        if self._journal is not None:
            self._journal(item)

    def _move(self, track: Track, to: Stage, reason: str, now: datetime, **evidence: Any) -> None:
        if track.stage == to and track.reason == reason:
            return
        self.seq += 1
        item = Transition(
            seq=self.seq,
            at=now,
            launch_id=track.launch_id,
            from_stage=track.stage,
            to_stage=to,
            reason=reason,
            evidence={key: _plain(value) for key, value in sorted(evidence.items())},
        )
        track.stage, track.reason = to, reason
        track.reached.add(to)
        self._emit(item)

    # -- pacing -----------------------------------------------------------------------

    def paced(self, now: datetime) -> int:
        if self.budget is not None:
            return self.budget.paced(now)
        elapsed = max(0.0, (now - self.started_at).total_seconds())
        if self.config.pace_credits_per_day is not None:
            return min(
                self.config.budget_credits,
                self.config.burst_credits
                + int(self.config.pace_credits_per_day * elapsed / DAY_SECONDS),
            )
        share = min(1.0, elapsed / self.config.horizon_seconds)
        return min(
            self.config.budget_credits,
            self.config.burst_credits + int(self.config.budget_credits * share),
        )

    def _explore(self, launch_id: UUID) -> bool:
        value = hashlib.sha256(f"{self.config.seed}:{launch_id}".encode()).digest()
        return (
            Decimal(int.from_bytes(value[:4], "big")) / Decimal(2**32) < self.config.explore_share
        )

    # -- inputs -----------------------------------------------------------------------

    def claim(self, launch_id: UUID, detected_at: datetime, now: datetime) -> None:
        """A creation claim; idempotent (a repeated claim is counted, not re-tracked)."""
        if self.closed:
            self.duplicates["AFTER_CLOSE"] += 1
            return
        if launch_id in self.tracks:
            self.duplicates["CLAIM"] += 1
            return
        track = Track(
            launch_id, detected_at, Stage.CLAIM_ONLY, "CLAIMED", reached={Stage.CLAIM_ONLY}
        )
        self.tracks[launch_id] = track
        self.seq += 1
        self._emit(
            Transition(
                self.seq,
                now,
                launch_id,
                None,
                Stage.CLAIM_ONLY,
                "CLAIMED",
                {"detected_at": detected_at.isoformat()},
            )
        )

    def observe(self, reads: Iterable[CurveRead], now: datetime) -> int:
        """Decoded curve reads; only those already made count, each once."""
        added = 0
        for read in sorted(reads, key=lambda item: (item.read_at, str(item.launch_id))):
            if read.read_at > now:
                self.duplicates["FUTURE_READ_REFUSED"] += 1
                continue
            key = (read.launch_id, read.read_at)
            track = self.tracks.get(read.launch_id)
            if key in self.seen_reads or track is None:
                self.duplicates["READ" if track is not None else "UNTRACKED_READ"] += 1
                continue
            self.seen_reads.add(key)
            track.reads.append(read)
            added += 1
        return added

    # -- the step ---------------------------------------------------------------------

    def admitted(self, launch_id: UUID) -> bool:
        track = self.tracks.get(launch_id)
        return track is not None and track.stage in OBSERVED

    def deep_active(self) -> int:
        return sum(1 for track in self.tracks.values() if track.stage == Stage.DEEP_FOLLOW)

    def active(self) -> int:
        return sum(1 for track in self.tracks.values() if track.stage in {Stage.PROBE, Stage.WATCH})

    def step(self, now: datetime, spent: int) -> None:
        """Judge the reads made so far, then admit within the paced budget."""
        if self.closed:
            return
        for track in sorted(
            self.tracks.values(), key=lambda item: (item.detected_at, str(item.launch_id))
        ):
            if track.stage == Stage.PROBE:
                self._judge_probe(track, now)
            elif track.stage == Stage.WATCH:
                self._judge_watch(track, now)
            elif track.stage == Stage.DEEP_FOLLOW:
                self._judge_deep(track, now)
        self._admit_probes(now, spent)
        self._promote(now, spent)

    def _due(self, track: Track, offset: int) -> datetime:
        return track.detected_at + timedelta(seconds=offset)

    def _read_for(self, track: Track, offset: int) -> CurveRead | None:
        due = self._due(track, offset)
        grace = timedelta(seconds=self.config.read_grace_seconds)
        found = [item for item in track.reads if due - READ_EARLY <= item.read_at <= due + grace]
        return found[0] if found else None

    def _early_offset(self, track: Track) -> int | None:
        """The early check still to judge for this probe (v2), else None."""
        early = self.config.early_check_at_seconds
        if early is None or track.early_judged or track.probe is None:
            return None
        if track.probe.read_at >= self._due(track, early) - READ_EARLY:
            track.early_judged = True  # probed late: the probe is the early read
            return None
        return early

    def _judge_early(self, track: Track, now: datetime) -> bool:
        """v2: an early move makes the launch WATCH at once; True when it moved."""
        early = self._early_offset(track)
        if early is None:
            return False
        read = self._read_for(track, early)
        if read is None or read is track.probe:
            if now > self._due(track, early) + timedelta(seconds=self.config.read_grace_seconds):
                track.early_judged = True  # not read in time: the check still decides
            return False
        track.early_judged = True
        assert track.probe is not None
        change = _change(track.probe, read)
        if read.complete:
            self._move(track, Stage.RELEASED, "CURVE_COMPLETE", now, read_at=read.read_at)
            return True
        if change is not None and change >= self.config.unchanged:
            track.watched_through = early
            self._move(
                track,
                Stage.WATCH,
                "ACTIVE_EARLY",
                now,
                read_at=read.read_at,
                change=change,
                growth=track.growth(),
            )
            return True
        return False  # quiet early: never released on it, the check decides

    def _judge_probe(self, track: Track, now: datetime) -> None:
        if track.probe is None and track.reads:
            track.probe = track.reads[0]
        if track.probe is not None and track.probe.complete:
            self._move(track, Stage.RELEASED, "CURVE_COMPLETE", now, read_at=track.probe.read_at)
            return
        if self._judge_early(track, now):
            return
        check = self.config.check_at_seconds
        overdue = now > self._due(track, check) + timedelta(seconds=self.config.read_grace_seconds)
        if track.probe is None:
            if overdue:
                self._move(track, Stage.STATE_UNKNOWN, "PROBE_NOT_READ", now)
            return
        read = self._read_for(track, check)
        if read is None or read is track.probe:
            if overdue:
                self._move(track, Stage.STATE_UNKNOWN, "CHECK_NOT_READ", now)
            return
        track.watched_through = check
        change = _change(track.probe, read)
        evidence = {"read_at": read.read_at, "change": change, "growth": track.growth()}
        if read.complete:
            self._move(track, Stage.RELEASED, "CURVE_COMPLETE", now, **evidence)
        elif change is None:
            self._move(track, Stage.STATE_UNKNOWN, "PRICE_UNREADABLE", now, **evidence)
        elif change < self.config.unchanged:
            if self._explore(track.launch_id):
                track.explore = True
                self._move(track, Stage.WATCH, "EXPLORE_UNCHANGED", now, **evidence)
            else:
                self._move(track, Stage.RELEASED, "RELEASED_INACTIVE", now, **evidence)
        else:
            self._move(track, Stage.WATCH, "ACTIVE_AT_CHECK", now, **evidence)

    def _judge_watch(self, track: Track, now: datetime) -> None:
        grace = timedelta(seconds=self.config.read_grace_seconds)
        for offset in self.config.watch_at_seconds:
            if offset <= track.watched_through:
                continue
            read = self._read_for(track, offset)
            if read is None:
                if now > self._due(track, offset) + grace:
                    self._move(
                        track, Stage.STATE_UNKNOWN, "WATCH_READ_NOT_MADE", now, due_offset=offset
                    )
                return
            previous = [item for item in track.reads if item.read_at < read.read_at]
            change = None if not previous else _change(previous[-1], read)
            track.watched_through = offset
            evidence = {"read_at": read.read_at, "change": change, "due_offset": offset}
            if read.complete:
                self._move(track, Stage.RELEASED, "CURVE_COMPLETE", now, **evidence)
                return
            if change is None:
                self._move(track, Stage.STATE_UNKNOWN, "PRICE_UNREADABLE", now, **evidence)
                return
            if change < self.config.unchanged:
                self._move(track, Stage.RELEASED, "RELEASED_INACTIVE", now, **evidence)
                return
        if (
            self.config.watch_at_seconds
            and track.watched_through >= self.config.watch_at_seconds[-1]
        ):
            self._move(track, Stage.RELEASED, "WATCH_COMPLETE", now)

    def _judge_deep(self, track: Track, now: datetime) -> None:
        # The depth collector follows until detection + its follow-up (`follow_until`).
        if now >= track.detected_at + timedelta(seconds=self.config.deep_follow_seconds):
            self._move(track, Stage.RELEASED, "FOLLOW_COMPLETE", now)

    def _admit_probes(self, now: datetime, spent: int) -> None:
        window = timedelta(seconds=self.config.probe_window_seconds)
        waiting = sorted(
            (
                item
                for item in self.tracks.values()
                if item.stage == Stage.CLAIM_ONLY
                and item.reason in {"CLAIMED", "PACED", "BACKPRESSURE"}
            ),
            key=lambda item: (item.detected_at, str(item.launch_id)),
        )
        committed = spent
        admitted = 0
        for track in waiting:
            if track.detected_at > now:
                continue  # not yet known at this instant
            if now - track.detected_at > window:
                self._move(track, Stage.CLAIM_ONLY, "PROBE_WINDOW_PASSED", now)
                continue
            if self.active() + self.deep_active() >= self.config.max_active:
                self._move(track, Stage.CLAIM_ONLY, "BACKPRESSURE", now)
                continue
            if self.budget is not None:
                cost = (admitted + 1) * self.config.probe_credits
                if not self.budget.admits(now, cost):
                    self._move(
                        track,
                        Stage.CLAIM_ONLY,
                        "PACED",
                        now,
                        paced=self.paced(now),
                        spent=spent,
                        headroom=self.budget.headroom(now),
                    )
                    continue
                admitted += 1
                self._move(track, Stage.PROBE, "ADMITTED", now, paced=self.paced(now), spent=spent)
                continue
            if committed + self.config.probe_credits > self.paced(now):
                self._move(
                    track, Stage.CLAIM_ONLY, "PACED", now, paced=self.paced(now), spent=spent
                )
                continue
            committed += self.config.probe_credits
            self._move(track, Stage.PROBE, "ADMITTED", now, paced=self.paced(now), spent=spent)

    def _promote(self, now: datetime, spent: int) -> None:
        candidates = [
            (growth, track)
            for track in self.tracks.values()
            if track.stage == Stage.WATCH
            and (growth := track.growth()) is not None
            and growth >= self.config.deep_promote_growth
        ]
        candidates.sort(key=lambda pair: (-pair[0], pair[1].detected_at, str(pair[1].launch_id)))
        committed = spent
        planned: tuple[tuple[datetime, int], ...] = ()
        promoted = sum(1 for track in self.tracks.values() if Stage.DEEP_FOLLOW in track.reached)
        for growth, track in candidates:
            plan: tuple[tuple[datetime, int], ...] = ()
            if self.budget is not None and self.deep_plan is not None:
                plan = self.deep_plan(track.detected_at, now)
            remaining = (
                track.detected_at + timedelta(seconds=self.config.deep_follow_seconds) - now
            ).total_seconds()
            if promoted >= self.config.max_deep_total:
                reason = "DEEP_TOTAL_REACHED"
            elif (
                self.config.min_follow_remaining_seconds is not None
                and remaining < self.config.min_follow_remaining_seconds
            ):
                reason = "DEEP_TOO_LATE"
            elif self.deep_active() >= self.config.max_concurrent_deep:
                reason = "DEEP_SLOTS_FULL"
            elif self.budget is not None and not self.budget.admits(
                now, 0, extra=planned + plan, floor=self.config.promote_floor_credits
            ):
                reason = "DEEP_PACED"
            elif self.budget is None and committed + self.config.deep_estimate_credits > self.paced(
                now
            ):
                reason = "DEEP_PACED"
            else:
                committed += self.config.deep_estimate_credits
                planned += plan
                promoted += 1
                track.deep_since = now
                self._move(
                    track,
                    Stage.DEEP_FOLLOW,
                    "PROMOTED",
                    now,
                    growth=growth,
                    paced=self.paced(now),
                    spent=spent,
                )
                continue
            if track.waiting_reason != reason:
                track.waiting_reason = reason
                self.seq += 1
                self._emit(
                    Transition(
                        self.seq,
                        now,
                        track.launch_id,
                        track.stage,
                        track.stage,
                        reason,
                        {"growth": _plain(growth)},
                    )
                )

    def release(self, launch_id: UUID, reason: str, now: datetime) -> bool:
        """v3: the depth collector no longer reads this deep follow's trades; its
        slot is free again (journalled once). False when it was not followed."""
        track = self.tracks.get(launch_id)
        if track is None or track.stage != Stage.DEEP_FOLLOW:
            return False
        self._move(track, Stage.RELEASED, reason, now)
        return True

    def due_reads(self, now: datetime) -> list[UUID]:
        """Observed launches whose check or next watch read is due now and not made yet."""
        due: list[tuple[datetime, UUID]] = []
        grace = timedelta(seconds=self.config.read_grace_seconds)
        for track in self.tracks.values():
            if track.stage == Stage.PROBE and track.probe is not None:
                early = self._early_offset(track)
                offsets: tuple[int, ...] = (
                    (early,) if early is not None else (self.config.check_at_seconds,)
                )
            elif track.stage == Stage.WATCH:
                offsets = tuple(
                    o for o in self.config.watch_at_seconds if o > track.watched_through
                )[:1]
            else:
                continue
            for offset in offsets:
                at = self._due(track, offset)
                if not at - READ_EARLY <= now <= at + grace:
                    continue
                if any(item.read_at >= at - READ_EARLY for item in track.reads):
                    continue
                due.append((at, track.launch_id))
        return [launch_id for _, launch_id in sorted(due, key=lambda pair: (pair[0], str(pair[1])))]

    def to_follow(self) -> list[UUID]:
        """DEEP_FOLLOW launches not yet handed to the depth collector, in promotion order."""
        chosen = [
            track
            for track in self.tracks.values()
            if track.stage == Stage.DEEP_FOLLOW and not track.handed_to_depth
        ]
        chosen.sort(key=lambda track: (track.deep_since or track.detected_at, str(track.launch_id)))
        for track in chosen:
            track.handed_to_depth = True
        return [track.launch_id for track in chosen]

    def close(self, now: datetime, reason: str = "RUN_ENDED") -> None:
        """The run ends: whatever is still observed becomes STATE_UNKNOWN; claims stay claims."""
        if self.closed:
            return
        for track in sorted(
            self.tracks.values(), key=lambda item: (item.detected_at, str(item.launch_id))
        ):
            if track.stage in OBSERVED:
                self._move(track, Stage.STATE_UNKNOWN, reason, now)
        self.closed = True

    def summary(self) -> dict[str, Any]:
        stages = Counter(track.stage.value for track in self.tracks.values())
        reasons = Counter(f"{track.stage.value}:{track.reason}" for track in self.tracks.values())
        reached = Counter(stage.value for track in self.tracks.values() for stage in track.reached)
        return {
            "version": self.config.version,
            "launches": len(self.tracks),
            "stages": dict(sorted(stages.items())),
            "stage_reasons": dict(sorted(reasons.items())),
            "reached": dict(sorted(reached.items())),
            "deep_active": self.deep_active(),
            "observed_active": self.active(),
            "transitions": self.seq,
            "duplicates": dict(sorted(self.duplicates.items())),
            "closed": self.closed,
            "label": "CLAIM_ONLY is not observed: never inactive, quiet or safe",
        }


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value
