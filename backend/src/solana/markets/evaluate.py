"""One market as of one moment: figures, classes, score, risk and stage. Pure.

`Facts` may hold anything the database knows. `evaluate` uses only what was
known at `as_of` (`known_at <= as_of`), so an evaluation of the past gives the
same result however much was recorded later.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.markets import activity, classes, groups, money, risk, rules, score, stages
from src.solana.markets.activity import Bar, Change, Coverage, Grid, Slot, State, Trade
from src.solana.programs import WRAPPED_SOL_MINT

PROVEN_BASES: Final = ("BLOCK_TIME", "EVENT_TIMESTAMP", "DIRECTORY_POOL")


@dataclass(frozen=True)
class Reading:
    """One reading of the reserves. `value` is what the liquidity counts as: the
    real quote reserve of a curve, both sides of a pool."""

    at: datetime
    known_at: datetime
    venue: str
    value: int
    basis: str


@dataclass(frozen=True)
class Snapshot:
    observed_at: datetime
    known_at: datetime
    pool: str
    liquidity_usd: float | None
    price_usd: float | None
    windows: Mapping[str, Mapping[str, Any]]
    source_key: str


@dataclass
class Facts:
    mint: str
    first_seen_at: datetime
    created_at: datetime | None = None
    created_basis: str | None = None
    pool_created_at: datetime | None = None
    migrated_at: datetime | None = None
    creator: str | None = None
    curve_kind: str = "UNKNOWN"
    watching: bool = False
    pools: int = 0
    main_pool_share: float | None = None
    trades: list[Trade] = field(default_factory=list)
    coverage: list[Coverage] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    bars: list[Bar] = field(default_factory=list)
    readings: list[Reading] = field(default_factory=list)
    snapshots: list[Snapshot] = field(default_factory=list)
    security: list[risk.Security] = field(default_factory=list)
    looks: list[datetime] = field(default_factory=list)  # point readings
    signals: int = 0
    signals_priced: int = 0


@dataclass(frozen=True)
class Context:
    """What all markets of one pass share."""

    prices: money.Prices = field(default_factory=money.Prices)
    hints: Sequence[Mapping[str, Any]] = ()
    observed: frozenset[str] = frozenset()
    bots: frozenset[str] = frozenset()


@dataclass
class Evaluation:
    values: dict[str, Any]
    components: list[dict[str, Any]]
    classes: dict[str, bool | None]
    security: dict[str, Any]
    risk: dict[str, Any]
    grid: Grid
    quote_mint: str
    liquidity: dict[datetime, float]
    digest: str


def main_quote(trades: Sequence[Trade]) -> str:
    counts: dict[str, int] = {}
    for trade in trades:
        counts[trade.quote_mint] = counts.get(trade.quote_mint, 0) + 1
    if not counts:
        return WRAPPED_SOL_MINT
    return max(sorted(counts), key=lambda key: counts[key])


def _latest[T: (Reading, Snapshot)](items: Sequence[T], as_of: datetime, when: str) -> T | None:
    known = [i for i in items if i.known_at <= as_of]
    return max(known, key=lambda i: (getattr(i, when), i.known_at)) if known else None


def _drop(values: Sequence[float]) -> float | None:
    """The deepest fall from an earlier high."""
    if len(values) < 2:
        return None
    peak, worst = values[0], 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, 1 - value / peak)
    return round(worst, 4)


def _change(slots: Sequence[Slot]) -> float | None:
    priced = [s for s in slots if s.close is not None]
    if len(priced) < 2 or not priced[0].first:
        return None
    return round(float(priced[-1].close or 0) / float(priced[0].first) - 1, 6)


def _rediscovered(times: Sequence[datetime], as_of: datetime) -> tuple[bool | None, float | None]:
    recent = [t for t in times if t > as_of - timedelta(days=1)]
    if not recent:
        return None, None
    ordered = sorted(times)
    gap = 0.0
    for before, after in zip(ordered, ordered[1:], strict=False):
        if after > as_of - timedelta(days=1):
            gap = max(gap, (after - before).total_seconds())
    return gap >= rules.REDISCOVERY_GAP, gap or None


def _silent_end(coverage: Sequence[Coverage], times: Sequence[datetime]) -> float | None:
    """Proven silence at the end of the newest observation period."""
    if not coverage:
        return None
    last = activity.merged((c.start, c.end) for c in coverage)[-1]
    inside = [t for t in times if last[0] <= t <= last[1]]
    later = [t for t in times if t > last[1]]
    if later:
        return None
    return (last[1] - (max(inside) if inside else last[0])).total_seconds()


def evaluate(facts: Facts, context: Context, as_of: datetime) -> Evaluation:
    trades = [t for t in facts.trades if t.known_at <= as_of and t.at <= as_of]
    coverage = [c for c in facts.coverage if c.known_at <= as_of]
    changes = [c for c in facts.changes if c.known_at <= as_of and c.at <= as_of]
    quote_mint = main_quote(trades)
    own = [t for t in trades if t.quote_mint == quote_mint]
    # A trade in another quote asset proves activity; its amount and price are
    # in another unit and are left out of every sum.
    foreign = [
        Trade(t.at, t.side, 0, t.tokens, t.trader, t.known_at, t.quote_mint, None, t.slot)
        for t in trades
        if t.quote_mint != quote_mint
    ]
    grid = activity.build(
        [*own, *foreign], coverage, changes, facts.bars, as_of=as_of, created_at=facts.created_at
    )
    known_quote = quote_mint in money.QUOTES
    unit = 10 ** money.QUOTES[quote_mint][1] if known_quote else None

    def quote_units(raw: int | None) -> float | None:
        return None if raw is None or unit is None else raw / unit

    # --- liquidity ---------------------------------------------------------------------
    pool_only = [r for r in facts.readings if r.venue != "CURVE"] or facts.readings
    reading = _latest(pool_only, as_of, "at")
    snapshot = _latest(facts.snapshots, as_of, "observed_at")
    fresh_snapshot = (
        snapshot
        if snapshot is not None
        and (as_of - snapshot.observed_at).total_seconds() <= rules.PRICE_MAX_AGE
        else None
    )
    liquidity_usd: float | None = None
    liquidity_at: datetime | None = None
    reason = "NOT_READ"
    if reading is not None:
        liquidity_at = reading.at
        if (as_of - reading.at).total_seconds() > rules.LIQUIDITY_MAX_AGE:
            reason = "READING_TOO_OLD"
        else:
            converted = context.prices.convert(reading.value, quote_mint, as_of)
            reason = converted.reason
            liquidity_usd = None if converted.usd is None else float(converted.usd)
    if liquidity_usd is None and snapshot is not None and snapshot.liquidity_usd is not None:
        if (as_of - snapshot.observed_at).total_seconds() <= rules.LIQUIDITY_MAX_AGE:
            liquidity_usd, reason = snapshot.liquidity_usd, "DIRECTORY"
            liquidity_at = snapshot.observed_at
    day = as_of - timedelta(days=1)
    history = sorted((r for r in pool_only if r.known_at <= as_of), key=lambda r: r.at)
    fallen = _drop([float(r.value) for r in history if r.at > day])

    # --- activity ----------------------------------------------------------------------
    steps, hours, days = grid.steps(rules.STEPS_PER_HOUR), grid.hours(), grid.days()
    hour_slots = grid.last(rules.STEPS_PER_HOUR)
    day_slots = grid.last(rules.STEPS_PER_HOUR * rules.HOURS_PER_DAY)
    volume_1h, complete_1h = activity.volume_of(hour_slots)
    volume_24h, complete_24h = activity.volume_of(day_slots)
    # Nothing recorded in a window that was not fully observed is unknown, not zero.
    usd_1h = usd_24h = None
    if volume_1h or complete_1h:
        usd_1h = context.prices.convert(volume_1h, quote_mint, as_of).usd
    if volume_24h or complete_24h:
        usd_24h = context.prices.convert(volume_24h, quote_mint, as_of).usd
    volume_1h_usd = None if usd_1h is None else float(usd_1h)
    volume_24h_usd = None if usd_24h is None else float(usd_24h)
    counted = activity.windows(trades, as_of)
    volume_1h_known, volume_24h_known = complete_1h, complete_24h
    if fresh_snapshot is not None:
        stated_1h = fresh_snapshot.windows.get("h1", {}).get("volume_usd")
        stated_24h = fresh_snapshot.windows.get("h24", {}).get("volume_usd")
        if not complete_1h and stated_1h is not None:
            volume_1h_usd, volume_1h_known = float(stated_1h), True
        if not complete_24h and stated_24h is not None:
            volume_24h_usd, volume_24h_known = float(stated_24h), True
    times = [t.at for t in trades] + [c.at for c in changes]
    rediscovered, trade_gap = _rediscovered(times, as_of)
    ends = [min(c.end, as_of) for c in coverage]
    bar_times = [b.start for b in facts.bars if b.known_at <= as_of]
    looked = [
        *(t for t in facts.looks if t <= as_of),
        *(r.at for r in facts.readings if r.known_at <= as_of),
        *(s.observed_at for s in facts.snapshots if s.known_at <= as_of),
    ]
    last_seen = max([*times, *ends, *bar_times], default=None)
    last_observed = max([*times, *ends, *bar_times, *looked], default=None)
    seen_end = None
    seen_slots: list[Slot] = []
    if last_seen is not None:
        # The last hour that says something: an interval a brief look only grazed is
        # no observed hour, and would hide the trades recorded before it.
        decided = [
            start
            for start in grid.slots
            if start < grid.end and grid.slot(start).state in (State.ACTIVE, State.SILENT)
        ]
        seen_end = max(decided, default=activity.floor(last_seen)) + rules.STEP
        seen_end = min(seen_end, grid.end)
        seen_slots = grid.last(rules.STEPS_PER_HOUR, seen_end)
    seen = activity.tally([s.state for s in seen_slots])
    top3 = activity.strongest_share(hour_slots)

    # --- people -------------------------------------------------------------------------
    recent = [t for t in trades if t.at > as_of - timedelta(hours=1)]
    today = [t for t in trades if t.at > day]
    hints = [h for h in context.hints if h["known_at"] <= as_of]
    merged = groups.clusters([h["members"] for h in hints if h["kind"] in groups.JOINT_KINDS])
    traders_1h, traders_24h = {t.trader for t in recent}, {t.trader for t in today}
    observed = traders_24h & context.observed
    here = groups.present(traders_24h, [h for h in hints if h["kind"] in groups.JOINT_KINDS])
    participants, independent = len(traders_1h), groups.independent(traders_1h, merged)
    if fresh_snapshot is not None and not complete_1h:
        window = fresh_snapshot.windows.get("h1", {})
        stated = max(int(window.get("buyers") or 0), int(window.get("sellers") or 0))
        if stated > participants:  # a directory counts, but names no one: no groups to merge
            participants = independent = stated

    # --- age ----------------------------------------------------------------------------
    created = facts.created_at if facts.created_at and facts.created_at <= as_of else None
    age = None if created is None else (as_of - created).total_seconds()
    starts = [facts.first_seen_at, *(p for p in (facts.pool_created_at,) if p is not None)]
    age_min = max(0.0, (as_of - min(starts)).total_seconds())
    traders_known = max(participants, len(traders_1h))
    figures = classes.Figures(
        age=age,
        age_min=age_min,
        liquidity_usd=liquidity_usd,
        volume_1h_usd=volume_1h_usd,
        volume_1h_complete=volume_1h_known,
        traders_1h=traders_known,
        steps=steps,
        hours=hours,
        days=days,
        rediscovered=rediscovered,
    )
    found = classes.classify(figures)

    # --- score --------------------------------------------------------------------------
    reference = []
    for index in range(1, rules.VOLUME_REFERENCE_HOURS + 1):
        slots = grid.last(rules.STEPS_PER_HOUR, grid.end - timedelta(hours=index))
        volume, complete = activity.volume_of(slots)
        if complete and not all(s.state is State.BEFORE_START for s in slots):
            reference.append(volume)
    use_bars = not own and bool(facts.bars)
    priced = [s for s in hour_slots if s.close is not None]
    if use_bars:
        shown = [s.bar for s in hour_slots if s.bar is not None]
        highs, lows, count = [b.high for b in shown], [b.low for b in shown], len(shown)
    else:
        highs = [s.high for s in priced if s.high is not None]
        lows = [s.low for s in priced if s.low is not None]
        count = len(priced)
    span = max(highs) / min(lows) - 1 if highs and min(lows) > 0 else None
    covered = sum(
        1
        for s in day_slots
        if s.state in (State.ACTIVE, State.SILENT)
        and (s.covered >= rules.STEP.total_seconds() - activity.TOLERANCE or s.bar is not None)
    )
    inputs = score.Inputs(
        liquidity_usd=liquidity_usd,
        liquidity_reason=reason,
        liquidity_age=None if liquidity_at is None else (as_of - liquidity_at).total_seconds(),
        steps=steps,
        hours=hours,
        volume_1h=volume_1h,
        volume_1h_complete=complete_1h,
        reference_hours=reference,
        top3_share=top3,
        participants=participants,
        independent=independent,
        participants_known=participants > 0,
        observed_independent=groups.independent(observed, merged),
        observed_known=bool(traders_24h),
        range_1h=span,
        priced_steps=count,
        price_usable=facts.curve_kind != "MAYHEM",
        covered_steps=covered,
    )
    parts = score.components(inputs)
    points = score.total(parts)

    # --- security and risk ----------------------------------------------------------------
    known = [s for s in facts.security if s.known_at <= as_of]
    newest = max(known, key=lambda s: s.known_at) if known else None
    secured = risk.security_status(newest, as_of)
    # Against the largest reserve of the day: a drained market has no turnover to speak of.
    peak = max((r.value for r in history if r.at > day), default=0)
    turnover = None
    if fresh_snapshot is not None and volume_24h_usd is not None and liquidity_usd:
        turnover = volume_24h_usd / liquidity_usd
    elif own and peak > 0 and (volume_24h or complete_24h):
        turnover = volume_24h / peak
    assessed = risk.assess(
        reading=newest,
        trades=[t for t in today if t.quote_mint == quote_mint],
        creator=facts.creator,
        bots=context.bots,
        groups=here,
        top3_share=top3,
        liquidity_drop=fallen,
        pools=facts.pools,
        main_pool_share=facts.main_pool_share,
        turnover=turnover,
        on_curve=pool_only is facts.readings,
    )
    shape = classes.pattern(
        figures,
        top3_share=top3,
        hints={"strong": assessed["behaviour_strong"]},
        ratio=score.volume_ratio(inputs),
    )

    # --- stage and need -------------------------------------------------------------------
    liquidity_quote = None if reading is None else quote_units(reading.value)
    last_trade = max(times, default=None)
    silent_looks = sum(
        1
        for start, _ in activity.merged((c.start, c.end) for c in coverage)
        if last_trade is None or start > last_trade
    )
    first_look = min([*(c.start for c in coverage), *looked, *times], default=None)
    stage, stage_reason = stages.stage(
        stages.Seen(
            watching=facts.watching,
            looks=len(coverage) + len(looked) + len(times),
            silent_looks=silent_looks,
            seconds_since_trade=None
            if last_trade is None
            else (as_of - last_trade).total_seconds(),
            seconds_since_first_look=None
            if first_look is None
            else (as_of - first_look).total_seconds(),
            ended_silent_seconds=_silent_end(coverage, times),
            liquidity_quote=liquidity_quote,
            active_steps=seen.active,
            rediscovered=rediscovered,
            score=points,
        )
    )
    need = observation_need(figures, stage, liquidity_quote)
    price_slot = max(
        (s for s in grid.slots.values() if s.close is not None), key=lambda s: s.start, default=None
    )
    price_raw = None if price_slot is None else price_slot.close
    price_usd = None
    if fresh_snapshot is not None:
        price_usd = fresh_snapshot.price_usd
    elif price_raw is not None and price_slot is not None:
        reference_price = context.prices.at(quote_mint, as_of)
        if (
            reference_price is not None
            and (as_of - reference_price.at).total_seconds() <= rules.PRICE_MAX_AGE
        ):
            price_usd = price_raw * float(reference_price.usd)
    change = _change(hour_slots)
    if change is None and fresh_snapshot is not None:
        stated_change = fresh_snapshot.windows.get("h1", {}).get("price_change")
        change = None if stated_change is None else float(stated_change)
    spark_slots = grid.last(24, seen_end) if seen_end is not None else []
    spark = [
        s.close if s.close is not None else s.bar.close if s.bar and use_bars else None
        for s in spark_slots
    ]
    quality = score.data_quality(parts, steps, covered)
    values: dict[str, Any] = {
        "last_observed_at": last_observed,
        "last_trade_at": last_trade,
        "quote_mint": quote_mint if trades or facts.readings else None,
        "liquidity_raw": None if reading is None else reading.value,
        "liquidity_quote": liquidity_quote,
        "liquidity_usd": liquidity_usd,
        "liquidity_at": liquidity_at,
        "liquidity_reason": reason,
        "price_quote": price_raw,
        "price_usd": price_usd,
        "price_at": None if price_slot is None else price_slot.start + rules.STEP,
        "price_change_1h": change,
        "volume_1h": quote_units(volume_1h) if complete_1h or volume_1h else None,
        "volume_1h_usd": volume_1h_usd,
        "volume_1h_complete": volume_1h_known,
        "volume_24h": quote_units(volume_24h) if complete_24h or volume_24h else None,
        "volume_24h_usd": volume_24h_usd,
        "volume_24h_complete": volume_24h_known,
        "active_1h": steps.active,
        "unknown_1h": steps.unknown,
        "active_24h": hours.active,
        "unknown_24h": hours.unknown,
        "active_7d": days.active,
        "unknown_7d": days.unknown,
        "seen_end": seen_end,
        "seen_active": seen.active if seen_slots else None,
        "seen_unknown": seen.unknown if seen_slots else None,
        "seen_volume": quote_units(sum(s.quote for s in seen_slots)) if seen_slots else None,
        "seen_change": _change(seen_slots),
        "traders_1h": participants,
        "traders_24h": len(traders_24h),
        "observed_wallets": len(observed),
        "observed_independent": groups.independent(observed, merged),
        "security_verdict": None if newest is None else newest.verdict,
        "security_at": None if newest is None else newest.known_at,
        "risk_level": assessed["level"],
        "score": points,
        "score_possible": score.possible(parts),
        "data_quality": quality,
        "evaluability": evaluability(facts),
        "observation_need": need,
        "older_liquid": found["OLDER_LIQUID"],
        "steady": found["STEADY"],
        "steady_strict": found["STEADY_STRICT"],
        "persistent": found["PERSISTENT"],
        "established": found["ESTABLISHED"],
        "volume_spike": found["VOLUME_SPIKE"],
        "rediscovered": found["REDISCOVERED"],
        "pattern": shape,
        "stage": stage,
        "stage_reason": stage_reason,
        "spark": spark if any(v is not None for v in spark) else None,
        "detail": {
            "tallies": {
                "steps": steps.as_dict(),
                "hours": hours.as_dict(),
                "days": days.as_dict(),
                "seen": seen.as_dict() if seen_slots else None,
            },
            "windows": counted,
            "pauses": activity.pauses(trades, coverage, as_of),
            "rediscovery_gap_seconds": trade_gap,
            "groups": here,
            "independent_24h": groups.independent(traders_24h, merged),
            "top3_share": top3,
            "liquidity_drop_24h": fallen,
            "liquidity_basis": None if reading is None else reading.basis,
            "volume_ratio": score.volume_ratio(inputs),
            "turnover_24h": None if turnover is None else round(turnover, 4),
            "foreign_quote_trades": len(foreign),
            "age_min_seconds": round(age_min),
            "score": parts,
            "risk": assessed,
            "signals": {"total": facts.signals, "priced": facts.signals_priced},
        },
        "next_evaluation_at": next_evaluation(last_seen, as_of),
    }
    digest = hashlib.sha256(
        json.dumps(
            [rules.VERSION, parts, found, secured["status"], assessed["level"]],
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()
    liquidity = {}
    for item in history:
        amount = quote_units(item.value)
        if amount is not None:
            liquidity[activity.floor(item.at)] = amount
    return Evaluation(values, parts, found, secured, assessed, grid, quote_mint, liquidity, digest)


def next_evaluation(last_seen: datetime | None, as_of: datetime) -> datetime | None:
    """Windows move with the clock: a market observed today is looked at again
    soon, one of this week hourly, an older one only when something new arrives."""
    if last_seen is None:
        return None
    age = as_of - last_seen
    if age <= timedelta(hours=26):
        return as_of + rules.STEP
    return as_of + timedelta(hours=1) if age <= timedelta(days=8) else None


def evaluability(facts: Facts) -> str:
    if facts.signals == 0:
        return "NO_SIGNALS"
    return "PRICED" if facts.signals_priced else "SIGNALS_ONLY"


def observation_need(figures: classes.Figures, stage: str, liquidity: float | None) -> str:
    """How much one more look would tell, apart from how good the market is."""
    if stage == "DEEP_WATCH":
        return "RUNNING"
    if stage == "ARCHIVED":
        return "LOW"
    older = classes.age_at_least(figures, rules.OLDER_MIN_AGE)
    liquid = classes.liquidity_at_least(figures, rules.OLDER_MIN_LIQUIDITY)
    unknown = figures.steps.unknown > 0
    if older and liquid and unknown:
        return "HIGH"
    if stage in ("REDISCOVERY", "WATCHLIST") and unknown:
        return "HIGH" if older else "MEDIUM"
    if (liquidity or 0) >= stages.MIN_QUOTE and unknown:
        return "MEDIUM"
    return "LOW"
